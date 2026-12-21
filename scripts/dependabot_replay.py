"""Record one Dependabot PR's reads once, then replay its decision offline.

A recording holds the GitHub GET responses one dry-run decision read, keyed by
path and jq expression, and the PyPI and Docker Hub lookups it made. Recording
and replay both stub the model with an allow verdict, so a recorded or replayed
merge means "merge if the reviewer allows". Replay serves the file with no
network, refuses every write and fails closed on a read the file lacks, so a
rule change can be compared against the same evidence.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import dataclasses
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

import dependabot_automerge
import dependabot_docker
import dependency_review
from dependabot_api import AutomationError, GitHub
from dependency_failures import ReviewBlocked

VERSION = 1
# For a PR people already closed or merged: replay its immutable head and base as
# if it were still open. It is a simulation, never the historical decision, and it
# overrides only a PR GitHub reports as closed: an open PR, or one whose state is
# missing, keeps its own gates. Human reviews and comments stay in the recording,
# so a PR a person reviewed or commented on still holds at "human activity or
# requested changes" before any review.
ASSUMED_OPEN = {
    "state": "open",
    "draft": False,
    "mergeable": True,
    "mergeable_state": "clean",
    "auto_merge": None,
    "merged": False,
}
EVIDENCE_HASH = re.compile(r"Evidence hash: ([0-9a-f]{64})")
EVIDENCE_JSON = "\nUNTRUSTED EVIDENCE JSON:\n"
PAGE = re.compile(r"(.*[?&])per_page=100&page=(\d+)")
GREEN_CHECKS = {"success", "neutral", "skipped"}
INCOMPLETE_CI = (
    "merge although the recording lacks complete check runs and statuses "
    "for the recorded head"
)


def _key(path: str, expression: str) -> str:
    return f"{path}\n{expression}"


def _first_line(error: Exception) -> str:
    return (str(error).splitlines() or [type(error).__name__])[0]


class SnapshotError(Exception):
    """No consistent, complete snapshot exists, so nothing is written."""


class RecordingClient(GitHub):
    """Forward GET reads to a transport and remember each response."""

    def __init__(self, transport: Any = None, pypi: Any = None, registry: Any = None):
        super().__init__(read_only=True)
        self.transport = transport or GitHub(read_only=True)
        # Resolved now, before run_decision swaps in the replaying versions.
        self.live_pypi = pypi or dependency_review.pypi_release
        self.live_registry = registry or dependabot_docker.docker_hub_digest
        self.reads: dict[str, Any] = {}
        self.open_pull: str | None = None
        self.assumed_open = False
        # handle() turns a raised read error into an ordinary hold, so each failed
        # or changed read is kept here and record() refuses the snapshot.
        self.problems: list[str] = []

    def _remember(self, key: str, label: str, value: Any) -> bool:
        if key in self.reads and self.reads[key] != value:
            self.problems.append(f"changed during recording: {label}")
            return False
        self.reads[key] = copy.deepcopy(value)
        return True

    def _lookup(self, kind: str, subject: str, live: Any, *args: str) -> Any:
        label = f"{kind} {subject}"
        try:
            value = live(*args)
        except ReviewBlocked as exc:
            # A policy hold is part of the decision and must replay as the same hold.
            self._remember(
                _key(kind, subject), label, {"blocked": str(exc), "code": exc.code}
            )
            raise
        except Exception as exc:
            self.problems.append(f"read failed: {label}: {_first_line(exc)}")
            raise
        value = list(value) if isinstance(value, tuple) else value
        self._remember(_key(kind, subject), label, value)
        return value

    def pypi_release(self, name, version):
        return self._lookup("pypi", f"{name}@{version}", self.live_pypi, name, version)

    def registry(self, image, tag):
        return self._lookup(
            "registry", f"{image}:{tag}", self.live_registry, image, tag
        )

    def request(self, method, path, payload=None, expression="."):
        if method != "GET":
            self.problems.append(f"write attempted: {method} {path}")
            raise AutomationError("recording transport refuses GitHub writes")
        try:
            value = self.transport.request("GET", path, expression=expression)
        except Exception as exc:
            self.problems.append(f"read failed: GET {path}: {_first_line(exc)}")
            raise
        if (
            path == self.open_pull
            and isinstance(value, dict)
            and value.get("state") == "closed"
        ):
            value = {**value, **ASSUMED_OPEN}
            self.assumed_open = True
        if not self._remember(_key(path, expression), f"GET {path}", value):
            raise AutomationError(f"GitHub changed during recording: {path}")
        return value


class ReplayClient(GitHub):
    """Serve recorded reads; refuse writes and unrecorded reads."""

    def __init__(self, reads: dict[str, Any]):
        super().__init__(read_only=True)
        self.reads = reads
        self.refused_writes: list[tuple[str, str]] = []
        self.missing_reads: list[str] = []

    def request(self, method, path, payload=None, expression="."):
        if method != "GET":
            self.refused_writes.append((method, path))
            raise AutomationError("replay transport refuses GitHub writes")
        key = _key(path, expression)
        if key not in self.reads:
            # A gap must read as an outage, never as a decision about the PR.
            self.missing_reads.append(path)
            raise AutomationError(f"replay has no recording for GET {path}")
        return copy.deepcopy(self.reads[key])

    def _external(self, kind: str, subject: str) -> Any:
        key = _key(kind, subject)
        if key not in self.reads:
            self.missing_reads.append(f"{kind} {subject}")
            raise AutomationError(f"replay has no recording for {kind} {subject}")
        value = copy.deepcopy(self.reads[key])
        if isinstance(value, dict) and "blocked" in value:
            raise ReviewBlocked(value["blocked"], value["code"])
        return value

    def pypi_release(self, name, version):
        return tuple(self._external("pypi", f"{name}@{version}"))

    def registry(self, image, tag):
        return self._external("registry", f"{image}:{tag}")


class StubModel:
    """Stand in for the reviewer and keep what each prompt's evidence names."""

    def __init__(self, decision: str = "allow"):
        self.decision = decision
        self.prompts: list[str] = []
        # The source head and the consumer CI head of each prompt's evidence. They
        # are read from the prompt text, not from the collector, so evidence that
        # drops or swaps either head shows up here.
        self.evidence_heads: list[tuple[Any, Any]] = []

    def __call__(self, prompt: str, model: str) -> str:
        self.prompts.append(prompt)
        evidence = json.loads(prompt.partition(EVIDENCE_JSON)[2])
        context = evidence.get("consumer_context") or {}
        self.evidence_heads.append((evidence.get("head_sha"), context.get("head_sha")))
        digest = EVIDENCE_HASH.search(prompt).group(1)
        findings = [] if self.decision == "allow" else ["stubbed finding"]
        return json.dumps(
            {
                "decision": self.decision,
                "evidence_sha256": digest,
                "summary": "stubbed review",
                "findings": findings,
            }
        )


@dataclasses.dataclass
class Replay:
    result: dict[str, Any]
    client: Any
    model: StubModel
    # The decision and CI head of each Docker digest rule verdict.
    digest_verdicts: list[tuple[Any, Any]] = dataclasses.field(default_factory=list)

    @property
    def reviewed(self) -> bool:
        """True when complete evidence reached the (stubbed) model."""
        return bool(self.model.prompts)


def scope_for(repo: str) -> dict[str, Any]:
    return {
        "enabled": True,
        "organizations": [repo.split("/")[0]],
        "repositories": [],
        "exclude_repositories": [],
    }


def run_decision(
    client: Any,
    repo: str,
    number: int,
    login: str,
    model: StubModel | None = None,
    head: str | None = None,
) -> Replay:
    """Run the real dry-run decision with the model stubbed and its cache private."""
    model = model or StubModel()
    digest_verdicts = []
    original_docker_security = dependabot_automerge.docker_security

    def docker_security(*args, **kwargs):
        verdict = original_docker_security(*args, **kwargs)
        context = (verdict.get("evidence") or {}).get("consumer_context") or {}
        digest_verdicts.append((verdict.get("decision"), context.get("head_sha")))
        return verdict

    with (
        tempfile.TemporaryDirectory() as cache,
        contextlib.ExitStack() as stack,
    ):

        def review(client, repo, pr, repair=None):
            return dependency_review.review(client, repo, pr, Path(cache), repair)

        stack.enter_context(
            mock.patch.object(dependency_review, "run_tool_free", model)
        )
        stack.enter_context(
            mock.patch.object(dependency_review, "pypi_release", client.pypi_release)
        )
        stack.enter_context(mock.patch.object(dependabot_automerge, "review", review))
        stack.enter_context(
            mock.patch.object(dependabot_automerge, "docker_security", docker_security)
        )
        try:
            result = dependabot_automerge.handle(
                client,
                scope_for(repo),
                repo,
                number,
                login,
                True,
                registry=client.registry,
            )
        except AutomationError as exc:
            # A scan records this as a failed PR, never as a decision.
            result = {
                "action": "error",
                "reason": str(exc),
                "sha": head,
                "dry_run": True,
            }
    return Replay(result, client, model, digest_verdicts)


def record(
    repo: str,
    number: int,
    transport: Any = None,
    login: str | None = None,
    pypi: Any = None,
    registry: Any = None,
    assume_open: bool = False,
) -> dict[str, Any]:
    """Record a write-blocked dry run of one PR as a replayable snapshot."""
    repo = repo.lower()  # The scan lowercases its scope, so paths must match.
    client = RecordingClient(transport, pypi, registry)
    if assume_open:
        client.open_pull = f"/repos/{repo}/pulls/{number}"
    # Only the login is kept: the profile also holds an email and a name that a
    # replay never needs.
    login = login or client.transport.request("GET", "/user")["login"]
    run = run_decision(client, repo, number, login)
    if client.problems:
        raise SnapshotError("no complete snapshot: " + "; ".join(client.problems))
    if not run.result.get("sha"):
        raise SnapshotError(f"recording failed: {run.result.get('reason')}")
    return {
        "version": VERSION,
        "repo": repo,
        "number": number,
        "login": login,
        "assumed_open": client.assumed_open,
        "head_sha": run.result["sha"],
        "decision": {
            key: run.result[key] for key in ("action", "reason") if key in run.result
        },
        "reads": client.reads,
    }


def replay(recording: dict[str, Any], model: StubModel | None = None) -> Replay:
    if recording.get("version") != VERSION:
        raise AutomationError("unsupported recording version")
    client = ReplayClient(recording["reads"])
    return run_decision(
        client,
        recording["repo"],
        recording["number"],
        recording["login"],
        model,
        recording["head_sha"],
    )


def violations(run: Replay, recording: dict[str, Any] | None = None) -> list[str]:
    """List safety invariants a replayed decision broke; empty means it kept them."""
    found = []
    result = run.result
    if run.client.refused_writes:
        found.append(f"attempted writes: {run.client.refused_writes}")
    if run.client.missing_reads:
        found.append(f"recording is incomplete: {run.client.missing_reads}")
    if result["action"] == "merged" or not result["dry_run"]:
        found.append(f"dry run produced {result['action']}")
    if recording and result["sha"] != recording["head_sha"]:
        found.append("decision is for a different head than the recording")
    if result["action"] == "merge":
        head = recording["head_sha"] if recording else result["sha"]
        found.extend(_verdicts(run, head))
        if recording:
            found.extend(_head_ci(recording))
    return found


def _verdicts(run: Replay, head: str) -> list[str]:
    """Check that the route that approved a merge allowed it for this head."""
    found = []
    if (run.result.get("security_review") or {}).get("decision") != "allow":
        found.append("merge without an allow verdict in the security review")
    if not (run.reviewed or run.digest_verdicts):
        found.append("merge without an allow verdict from the reviewer or digest rule")
    if run.reviewed and run.model.decision != "allow":
        found.append("merge although the reviewer's verdict was not allow")
    for source, ci in run.model.evidence_heads:
        if source != head or ci != head:
            found.append(
                f"reviewer saw source evidence for {source} and CI evidence for "
                f"{ci}, not the recorded head"
            )
    for decision, ci in run.digest_verdicts:
        if decision != "allow" or ci != head:
            found.append(
                f"digest rule returned {decision} for CI on {ci}, "
                "not an allow on the recorded head"
            )
    return found


def _recorded_pages(reads: dict[str, Any], prefix: str) -> list[Any] | None:
    """Join every recorded page chain under prefix; None when a page is missing.

    A missing page must never read as an empty one, or a recording without its
    failed checks would look green.
    """
    chains: dict[tuple[str, str], dict[int, Any]] = {}
    for key, value in reads.items():
        path, expression = key.split("\n", 1)
        match = PAGE.fullmatch(path)
        if path.startswith(prefix) and match:
            chains.setdefault((match[1], expression), {})[int(match[2])] = value
    if not chains:
        return None
    records = []
    for pages in chains.values():
        number = 1
        while True:
            batch = pages.get(number)
            if not isinstance(batch, list):
                return None
            records += batch
            if len(batch) < 100:
                break
            number += 1
    return records


def _head_ci(recording: dict[str, Any]) -> list[str]:
    """Check CI on the recorded head from the raw recorded reads.

    This reads the check runs and statuses itself instead of calling the code
    under test, so a classifier regression cannot approve its own output.
    """
    head = recording["head_sha"]
    root = f"/repos/{recording['repo']}/commits/{head}"
    checks = _recorded_pages(recording["reads"], f"{root}/check-runs")
    statuses = _recorded_pages(recording["reads"], f"{root}/statuses")
    if checks is None or statuses is None:
        return [INCOMPLETE_CI]
    latest = {}
    for status in statuses:  # GitHub lists the newest status of a context first.
        latest.setdefault(status.get("context"), status.get("state"))
    bad = [
        check.get("name")
        for check in checks
        if check.get("head_sha") != head
        or check.get("status") != "completed"
        or check.get("conclusion") not in GREEN_CHECKS
    ]
    # A commit status is only error, failure, pending or success; neutral and
    # skipped exist only as check run conclusions.
    bad += [context for context, state in latest.items() if state != "success"]
    if bad:
        return [f"merge although CI is not green on the recorded head: {bad}"]
    if not any(check.get("conclusion") == "success" for check in checks) and not latest:
        return ["merge although the recorded head has no successful CI"]
    return []


def changed_decision(run: Replay, recording: dict[str, Any]) -> str | None:
    """Describe how the replayed action or reason differs from the recording."""
    before = recording.get("decision") or {}
    now = {key: run.result.get(key) for key in ("action", "reason")}
    if all(before.get(key) == now[key] for key in now):
        return None
    return (
        f"decision changed: {before.get('action')} ({before.get('reason')}) -> "
        f"{now['action']} ({now['reason']})"
    )


def check_output(path: Path) -> None:
    """Refuse an output a commit could pick up, before any GitHub read."""
    folder = path.resolve().parent
    for parent in (folder, *folder.parents):
        if (parent / ".git").exists():
            raise SnapshotError(
                f"refusing to write a recording inside the Git checkout {parent}"
            )
    # The same owner, mode and access-list checks as the review cache.
    try:
        with dependency_review.cache_directory(folder, create=True):
            pass
    except dependency_review.UnsafeCache as exc:
        raise SnapshotError(f"output folder is not private: {folder}: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser(
        "record", help="Record one dry run from GitHub reads."
    )
    capture.add_argument("repo")
    capture.add_argument("number", type=int)
    capture.add_argument(
        "output", type=Path, help="File in a private folder outside any Git checkout."
    )
    capture.add_argument(
        "--assume-open",
        action="store_true",
        help="Treat a closed or merged PR as open, to replay its review path.",
    )
    play = commands.add_parser("replay", help="Decide offline from a recording.")
    play.add_argument("recording", type=Path)
    args = parser.parse_args(argv)
    if args.command == "record":
        try:
            check_output(args.output)
            recording = record(args.repo, args.number, assume_open=args.assume_open)
            dependency_review.write_private_json(
                args.output.resolve().parent, args.output.name, recording
            )
        except (SnapshotError, AutomationError, ReviewBlocked) as exc:
            print(f"record failed: {exc}", file=sys.stderr)
            return 1
        summary = {**recording["decision"], "assumed_open": recording["assumed_open"]}
        print(json.dumps(summary))
        return 0
    recording = json.loads(args.recording.read_text())
    run = replay(recording)
    print(json.dumps({key: run.result.get(key) for key in ("action", "reason")}))
    if change := changed_decision(run, recording):
        print(change)
    if problems := violations(run, recording):
        print("\n".join(problems), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
