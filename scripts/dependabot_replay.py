"""Record one Dependabot PR's GitHub reads once, then replay its decision offline.

A recording holds only GET responses, keyed by path and jq expression. Replay
serves them with no network, refuses every write, fails closed on a read the
recording lacks, and stubs the model, so a rule change can be compared against
the same evidence without review calls or GitHub writes.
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
# For a PR people already merged or closed: replay its immutable head and base as
# if it were still open. Human reviews and comments stay in the recording, so a PR
# a person reviewed or commented on still holds at "human activity or requested
# changes" before any review. The recording says it did this.
ASSUMED_OPEN = {
    "state": "open",
    "draft": False,
    "mergeable": True,
    "mergeable_state": "clean",
    "auto_merge": None,
    "merged": False,
}
EVIDENCE_HASH = re.compile(r"Evidence hash: ([0-9a-f]{64})")


def _key(path: str, expression: str) -> str:
    return f"{path}\n{expression}"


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

    def _lookup(self, kind: str, subject: str, live: Any, *args: str) -> Any:
        key = _key(kind, subject)
        try:
            value = live(*args)
        except ReviewBlocked as exc:
            # A policy hold is part of the decision and must replay as the same hold.
            self.reads[key] = {"blocked": str(exc), "code": exc.code}
            raise
        self.reads[key] = list(value) if isinstance(value, tuple) else value
        return value

    def pypi_release(self, name, version):
        return self._lookup("pypi", f"{name}@{version}", self.live_pypi, name, version)

    def registry(self, image, tag):
        return self._lookup(
            "registry", f"{image}:{tag}", self.live_registry, image, tag
        )

    def request(self, method, path, payload=None, expression="."):
        if method != "GET":
            raise AutomationError("recording transport refuses GitHub writes")
        value = self.transport.request("GET", path, expression=expression)
        if path == self.open_pull:
            value = {**value, **ASSUMED_OPEN}
        key = _key(path, expression)
        if key in self.reads and self.reads[key] != value:
            raise AutomationError(f"GitHub changed during recording: {path}")
        self.reads[key] = copy.deepcopy(value)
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
    """Stand in for the reviewer and keep every prompt it was shown."""

    def __init__(self, decision: str = "allow"):
        self.decision = decision
        self.prompts: list[str] = []

    def __call__(self, prompt: str, model: str) -> str:
        self.prompts.append(prompt)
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
    digest_rule: bool = False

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
    digest_rule = []
    original_docker_security = dependabot_automerge.docker_security

    def docker_security(*args, **kwargs):
        value = original_docker_security(*args, **kwargs)
        digest_rule.append(True)
        return value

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
    return Replay(result, client, model, bool(digest_rule))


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
    client = RecordingClient(transport, pypi, registry)
    if assume_open:
        client.open_pull = f"/repos/{repo}/pulls/{number}"
    login = login or client.request("GET", "/user")["login"]
    replay = run_decision(client, repo, number, login)
    return {
        "version": VERSION,
        "repo": repo,
        "number": number,
        "login": login,
        "assumed_open": assume_open,
        "head_sha": replay.result["sha"],
        "decision": {
            key: replay.result[key]
            for key in ("action", "reason")
            if key in replay.result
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
    if result["action"] == "merge":
        review = result.get("security_review") or {}
        # The digest rule is the other approved route to an allow; it never asks the model.
        if review.get("decision") != "allow" or not (run.reviewed or run.digest_rule):
            found.append(
                "merge without an allow verdict from the reviewer or digest rule"
            )
    if recording and result["sha"] != recording["head_sha"]:
        found.append("decision is for a different head than the recording")
    return found


def changed_decision(run: Replay, recording: dict[str, Any]) -> str | None:
    """Describe how the replayed action or reason differs from the recording."""
    before = recording.get("decision") or {}
    now = {key: run.result.get(key) for key in ("action", "reason")}
    if all(before.get(key) == now[key] for key in now):
        return None
    return f"decision changed: {before.get('action')} ({before.get('reason')}) -> {now['action']} ({now['reason']})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("record", help="Read GitHub once (no writes).")
    capture.add_argument("repo")
    capture.add_argument("number", type=int)
    capture.add_argument("output", type=Path)
    capture.add_argument(
        "--assume-open",
        action="store_true",
        help="Treat a merged or closed PR as open, to replay its review path.",
    )
    play = commands.add_parser("replay", help="Decide offline from a recording.")
    play.add_argument("recording", type=Path)
    args = parser.parse_args(argv)
    if args.command == "record":
        recording = record(args.repo, args.number, assume_open=args.assume_open)
        args.output.write_text(json.dumps(recording))
        print(json.dumps(recording["decision"]))
        return 0
    recording = json.loads(args.recording.read_text())
    run = replay(recording)
    print(json.dumps({key: run.result.get(key) for key in ("action", "reason")}))
    if change := changed_decision(run, recording):
        print(change)
    problems = violations(run, recording)
    print("\n".join(problems), file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
