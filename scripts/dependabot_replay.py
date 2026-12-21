"""Record one Dependabot PR's reads once, then replay its decision offline.

A recording holds the GitHub GET responses one dry-run decision read, keyed by
path and jq expression, and the raw PyPI and Docker Hub HTTP responses it read.
Recording and replay both stub the model with an allow verdict, so a recorded or
replayed merge means "merge if the reviewer allows". Replay serves the file with
no network, refuses every write and fails closed on a read the file lacks. The
PyPI and digest checks run again over the recorded bytes, so a rule change,
including a change to those checks, can be compared against the same evidence.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import dataclasses
import io
import json
import os
import re
import stat
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import urlparse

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
# The only response headers a decision reads.
RECORDED_HEADERS = ("Docker-Content-Digest",)
# PyPI metadata is read up to 1 MB and image manifests are a few KB; a larger
# body is no response a decision should depend on.
MAX_RECORDED_BODY = 8_000_000
# The anonymous pull token is a credential a replay never needs: the replayed
# manifest request is answered from the file, whatever token it carries.
TOKEN_HOST = "auth.docker.io"
REDACTED_TOKEN = json.dumps({"token": "redacted"}).encode()


def _key(path: str, expression: str) -> str:
    return f"{path}\n{expression}"


def _first_line(error: Exception) -> str:
    return (str(error).splitlines() or [type(error).__name__])[0]


def _http_key(request: Any, data: Any = None) -> tuple[str, str, str]:
    """The method and URL of an urlopen call and its key, Accept included."""
    url = getattr(request, "full_url", request)
    method = "GET" if data is None else "POST"
    accept = ""
    if isinstance(request, urllib.request.Request):
        accept = request.get_header("Accept") or ""
        method = request.get_method() if data is None else "POST"
    return method, url, _key(f"GET {url}", accept)


def _redacted_token(body: bytes) -> bytes | None:
    """The token response with its pull token replaced, or None without one."""
    try:
        value = json.loads(body)
    except ValueError:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("token"), str):
        return None
    return REDACTED_TOKEN


class Response(io.BytesIO):
    """A recorded HTTP response, read the way urlopen's callers read one."""

    def __init__(self, url: str, headers: dict[str, str], body: bytes):
        super().__init__(body)
        self.url = url
        self.headers = headers

    def geturl(self) -> str:
        return self.url


class SnapshotError(Exception):
    """No consistent, complete snapshot exists, so nothing is written."""


class RecordingClient(GitHub):
    """Forward GET reads to a transport and remember each response."""

    def __init__(self, transport: Any = None, fetch: Any = None):
        super().__init__(read_only=True)
        self.transport = transport or GitHub(read_only=True)
        # Resolved now, before run_decision swaps in the recording opener.
        self.live_fetch = fetch or urllib.request.urlopen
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

    def fetch(self, request: Any, data: Any = None, timeout: float = 30) -> Response:
        """Open a PyPI or Docker Hub URL and keep its raw response."""
        method, url, key = _http_key(request, data)
        if method != "GET":
            self.problems.append(f"write attempted: {method} {url}")
            raise AutomationError("recording transport refuses HTTP writes")
        try:
            with self.live_fetch(request, timeout=timeout) as response:
                body = response.read(MAX_RECORDED_BODY + 1)
                final = getattr(response, "geturl", lambda: url)()
                headers = {
                    name: response.headers.get(name)
                    for name in RECORDED_HEADERS
                    if response.headers.get(name) is not None
                }
        except Exception as exc:
            self.problems.append(f"read failed: GET {url}: {_first_line(exc)}")
            raise
        if len(body) > MAX_RECORDED_BODY:
            self.problems.append(f"response too large to record: GET {url}")
            raise AutomationError(f"response too large to record: {url}")
        kept = body
        if urlparse(url).hostname == TOKEN_HOST:
            kept = _redacted_token(body)
            if kept is None:
                # Saving a stand-in token here would replay as a token the live
                # lookup never had, so this read can't be recorded.
                self.problems.append(f"read failed: GET {url}: no pull token")
                raise AutomationError(f"token response has no pull token: {url}")
        self._remember(
            key,
            f"GET {url}",
            {"url": final, "headers": headers, "body": base64.b64encode(kept).decode()},
        )
        return Response(final, headers, body)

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

    def fetch(self, request: Any, data: Any = None, timeout: float = 30) -> Response:
        method, url, key = _http_key(request, data)
        if method != "GET":
            self.refused_writes.append((method, url))
            raise AutomationError("replay transport refuses HTTP writes")
        if key not in self.reads:
            self.missing_reads.append(f"GET {url}")
            raise AutomationError(f"replay has no recording for GET {url}")
        value = self.reads[key]
        return Response(
            value["url"], dict(value["headers"]), base64.b64decode(value["body"])
        )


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

        def registry(image, tag):
            return dependabot_docker.docker_hub_digest(image, tag, fetch=client.fetch)

        stack.enter_context(
            mock.patch.object(dependency_review, "run_tool_free", model)
        )
        # pypi_release itself still runs, so its checks judge the served bytes.
        stack.enter_context(
            mock.patch.object(dependency_review, "urlopen", client.fetch)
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
                registry=registry,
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
    fetch: Any = None,
    assume_open: bool = False,
) -> dict[str, Any]:
    """Record a write-blocked dry run of one PR as a replayable snapshot."""
    repo = repo.lower()  # The scan lowercases its scope, so paths must match.
    client = RecordingClient(transport, fetch)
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


def _checkout_above(directory: int) -> bool:
    """Whether an open folder or any folder above it holds a .git entry."""
    current = os.dup(directory)
    try:
        while True:
            try:
                os.stat(".git", dir_fd=current, follow_symlinks=False)
                return True
            except FileNotFoundError:
                pass
            parent = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=current)
            top = os.path.samestat(os.fstat(parent), os.fstat(current))
            os.close(current)
            current = parent
            if top:
                return False
    finally:
        os.close(current)


def refuse_checkout(directory: int, folder: Path) -> None:
    """Refuse an open folder that is, or sits inside, a Git checkout."""
    try:
        inside = _checkout_above(directory)
    except OSError as exc:
        raise SnapshotError(
            f"can't check the folders above {folder} for a Git checkout: {exc}"
        ) from exc
    if inside:
        raise SnapshotError(
            f"refusing to write a recording inside a Git checkout: {folder}"
        )


@contextlib.contextmanager
def output_folder(path: Path):
    """Check the output folder before any GitHub read and keep it open to write.

    The recording is written through the descriptor these checks passed, so a
    path swapped while GitHub is read can't redirect it. Only the folder is
    resolved: the file name stays the entry the caller named.
    """
    folder = path.parent.resolve()
    refusal = "refusing to write a recording inside a Git checkout"
    # Checked by path first so no folder is created inside a checkout.
    for parent in (folder, *folder.parents):
        if (parent / ".git").exists():
            raise SnapshotError(f"{refusal}: {parent}")
    stack = contextlib.ExitStack()
    # The same owner, mode and access-list checks as the review cache.
    try:
        directory = stack.enter_context(
            dependency_review.cache_directory(folder, create=True)
        )
    except dependency_review.UnsafeCache as exc:
        raise SnapshotError(f"output folder is not private: {folder}: {exc}") from exc
    with stack:
        # Checked again through the open folder: a folder above it renamed after
        # the path check can't place the recording in a checkout.
        refuse_checkout(directory, folder)
        try:
            entry = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            entry = None
        if entry is not None and not stat.S_ISREG(entry.st_mode):
            raise SnapshotError(f"output is not a regular file: {path}")
        yield directory, path.name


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
            with output_folder(args.output) as (directory, name):
                recording = record(args.repo, args.number, assume_open=args.assume_open)
                # The open folder itself can be moved during the reads, so its
                # place is checked again just before the write.
                refuse_checkout(directory, args.output.parent)
                dependency_review.write_private_json_at(directory, name, recording)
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
