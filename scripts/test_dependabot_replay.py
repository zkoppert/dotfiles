"""Offline replay keeps Dependabot holds, write blocks and review gates intact."""

import base64
import contextlib
import copy
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dependabot_replay as replay
import dependency_review as sources_review
import dependency_sources as sources
import test_dependabot_automerge as automerge_fixtures
import test_dependency_review as fixtures
import test_dependency_sources as source_fixtures
from dependabot_api import AutomationError
from dependabot_automerge import BOT
from dependency_failures import ReviewBlocked

CONSUMER = fixtures.CONSUMER
# An OCI image index as Docker Hub serves it for python:3.15.2-slim.
MANIFEST = json.dumps(
    {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": "sha256:" + "c" * 64,
                "size": 1931,
                "platform": {"architecture": "amd64", "os": "linux"},
            }
        ],
    },
    indent=3,
).encode()
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()
TOKEN_URL = (
    "https://auth.docker.io/token?service=registry.docker.io"
    "&scope=repository:library/python:pull"
)
MANIFEST_URL = "https://registry-1.docker.io/v2/library/python/manifests/3.15.2-slim"
PYPI_URL = "https://pypi.org/pypi/requests/2.32.4/json"
PYPI_BODY = json.dumps(
    {
        "info": {
            "name": "requests",
            "version": "2.32.4",
            "project_urls": {"Source": "https://github.com/psf/requests"},
        }
    }
).encode()
# setup-ruby ships a 3.3 MB dist/index.js whose complete change is one line.
BUNDLE_BYTES = 3_300_000


class HubResponse(io.BytesIO):
    """One urlopen response: its body, final URL and headers."""

    def __init__(self, body, url, headers=None):
        super().__init__(body)
        self.url = url
        self.headers = headers or {}

    def geturl(self):
        return self.url


class Internet:
    """Answer Docker Hub and PyPI requests as those services do, and list them."""

    def __init__(self, manifest=MANIFEST, header=None, token=True):
        self.manifest = manifest
        self.header = header or "sha256:" + hashlib.sha256(manifest).hexdigest()
        self.token = token
        self.urls = []

    def __call__(self, request, timeout):
        url = getattr(request, "full_url", request)
        self.urls.append(url)
        if url == TOKEN_URL and not self.token:
            outage = {"errors": [{"code": "UNAVAILABLE", "message": "try again"}]}
            return HubResponse(json.dumps(outage).encode(), url)
        if url == TOKEN_URL:
            # Each token request returns a new token and issue time.
            token = {
                "token": f"pull-token-{len(self.urls)}",
                "access_token": f"pull-token-{len(self.urls)}",
                "expires_in": 300,
                "issued_at": f"2026-12-20T17:00:0{len(self.urls) % 10}Z",
            }
            return HubResponse(json.dumps(token).encode(), url)
        if url == MANIFEST_URL:
            return HubResponse(
                self.manifest, url, {"Docker-Content-Digest": self.header}
            )
        if url == PYPI_URL:
            return HubResponse(PYPI_BODY, url)
        raise AssertionError(f"unexpected request: {url}")


class PullTransport:
    """Serve one open Dependabot PR over real Git objects, as GitHub would."""

    def __init__(self, fixture, strip_patches=False):
        self.fixture = fixture
        self.strip_patches = strip_patches
        self.pr = {
            "number": 1,
            "title": f"Bump {fixtures.UPSTREAM} from 1.0.0 to 1.0.1",
            "body": "",
            "user": {"login": BOT, "type": "Bot"},
            "state": "open",
            "draft": False,
            "head": {"sha": fixture.consumer_head, "repo": {"full_name": CONSUMER}},
            "base": {"sha": fixture.consumer_base, "repo": {"full_name": CONSUMER}},
            "mergeable": True,
            "mergeable_state": "clean",
            "html_url": f"https://github.com/{CONSUMER}/pull/1",
            "auto_merge": None,
            "changed_files": 1,
        }
        self.checks = [
            {
                "name": "ci",
                "head_sha": fixture.consumer_head,
                "status": "completed",
                "conclusion": "success",
            }
        ]
        self.writes = []

    def request(self, method, path, payload=None, expression="."):
        if method != "GET":
            self.writes.append((method, path))
            return {}
        root = f"/repos/{CONSUMER}"
        if path == f"{root}/pulls/1":
            return copy.deepcopy(self.pr)
        if re.match(rf"{root}/(pulls|issues)/1/(reviews|comments)\?", path):
            return []
        if path.startswith(f"{root}/commits/") and "/check-runs?" in path:
            return copy.deepcopy(self.checks)
        if path.endswith("/statuses?per_page=100&page=1"):
            return []
        if path == f"{root}/git/trees/{self.fixture.consumer_head}?recursive=1":
            return self.recursive_tree()
        value = self.fixture.request(method, path, payload, expression)
        if self.strip_patches and path.startswith(
            f"/repos/{fixtures.UPSTREAM}/compare/"
        ):
            for item in value["files"]:
                item.pop("patch", None)
        return value

    def recursive_tree(self):
        git = self.fixture.gits[CONSUMER]
        entries = []
        for record in git.git(
            "ls-tree", "-r", "-z", "-l", self.fixture.consumer_head
        ).split(b"\0")[:-1]:
            meta, name = record.decode().split("\t", 1)
            mode, kind, sha, size = meta.split()
            entries.append(
                {
                    "path": name,
                    "mode": mode,
                    "type": kind,
                    "sha": sha,
                    "size": int(size),
                }
            )
        return {"truncated": False, "tree": entries}


class PagedFake:
    """Serve test_dependabot_automerge's fake PR through the paged GET paths."""

    def __init__(self, fake):
        self.fake = fake

    def request(self, method, path, payload=None, expression="."):
        match = re.fullmatch(r"(.*?)[?&]per_page=100&page=(\d+)", path)
        if not match:
            return self.fake.request(method, path, payload, expression)
        return self.fake.pages(match[1], expression) if match[2] == "1" else []


def docker_fake():
    """test_dependabot_automerge's PR as a digest-only Docker refresh."""
    fake = automerge_fixtures.FakeGitHub()
    fake.pr.update(title="Bump python from 3.15.2-slim to 3.15.2-slim", changed_files=1)
    fake.files = [
        {
            "filename": "Dockerfile",
            "status": "modified",
            "patch": automerge_fixtures.docker_patch(
                new=DIGEST.removeprefix("sha256:")
            ),
        }
    ]
    return fake


def docker_recording(fake=None, internet=None, **kwargs):
    return replay.record(
        automerge_fixtures.REPO,
        7,
        PagedFake(fake or docker_fake()),
        login="operator",
        fetch=internet or Internet(),
        **kwargs,
    )


def ci_key(head, endpoint):
    """The recording key of a CI read's first page, as the scan requests it."""
    root = f"/repos/{automerge_fixtures.REPO}/commits/{head}"
    if endpoint == "check-runs":
        return f"{root}/check-runs?filter=latest&per_page=100&page=1\n.check_runs"
    return f"{root}/statuses?per_page=100&page=1\n."


def run_main(argv):
    """Run the command line and return its exit status, stdout and stderr."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = replay.main(argv)
    return code, out.getvalue(), err.getvalue()


def private_folder(test):
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    return Path(directory.name)


class ReplayTests(unittest.TestCase):
    def large_bundle_pr(self):
        bundle = source_fixtures.CollectPatchesTests.bundle
        fixture = fixtures.ActionCollectionTests("setUp")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        old, new = fixtures.upstream_files(1), fixtures.upstream_files(2)
        old["dist/index.js"] = bundle(BUNDLE_BYTES, "v1\n")
        new["dist/index.js"] = bundle(BUNDLE_BYTES, "v2\n")
        fixture.build({fixtures.WORKFLOW: fixtures.ROOT_STEP}, old, new)
        fixture.graph = fixture.graph_pair(fixtures.WORKFLOW)
        # GitHub omits the patch of a file this large from the compare listing.
        transport = PullTransport(fixture, strip_patches=True)
        recording = replay.record(CONSUMER, 1, transport, login="reviewer-bot")
        self.assertEqual([], transport.writes)
        return recording

    def test_recording_replays_to_the_recorded_decision_through_the_review(self):
        recording = self.large_bundle_pr()

        run = replay.replay(json.loads(json.dumps(recording)))

        self.assertEqual(
            ("merge", "stable upgrade with passing checks"),
            (run.result["action"], run.result["reason"]),
        )
        self.assertEqual("allow", run.result["security_review"]["decision"])
        self.assertEqual(1, len(run.model.prompts))
        self.assertEqual([], replay.violations(run, recording))
        self.assertEqual(recording["decision"]["action"], run.result["action"])

    def test_record_reads_the_login_from_the_whole_user_object(self):
        # gh-axi returns a bare, unquoted string for a scalar jq expression, so the
        # login must come from the JSON object, as the scan reads it.
        class User(PullTransport):
            def request(self, method, path, payload=None, expression="."):
                if path == "/user":
                    assert expression == ".", expression
                    return {"login": "reviewer-bot"}
                return super().request(method, path, payload, expression)

        fixture = fixtures.ActionCollectionTests("setUp")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.build({fixtures.WORKFLOW: fixtures.ROOT_STEP})
        fixture.graph = fixture.graph_pair(fixtures.WORKFLOW)

        recording = replay.record(CONSUMER, 1, User(fixture))

        self.assertEqual("reviewer-bot", recording["login"])

    def test_assume_open_replays_a_pr_people_already_closed(self):
        fixture = fixtures.ActionCollectionTests("setUp")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.build({fixtures.WORKFLOW: fixtures.ROOT_STEP})
        fixture.graph = fixture.graph_pair(fixtures.WORKFLOW)
        closed = PullTransport(fixture)
        closed.pr.update(state="closed", merged=True, mergeable=None)

        held = replay.record(CONSUMER, 1, closed, login="bot")
        opened = replay.record(CONSUMER, 1, closed, login="bot", assume_open=True)

        self.assertEqual("not an open, non-draft PR", held["decision"]["reason"])
        self.assertIs(False, held["assumed_open"])
        self.assertEqual("merge", opened["decision"]["action"])
        self.assertIs(True, opened["assumed_open"])
        run = replay.replay(json.loads(json.dumps(opened)))
        self.assertEqual("merge", run.result["action"])
        self.assertEqual([], replay.violations(run, opened))

    def test_assume_open_changes_nothing_without_explicit_closed_state(self):
        # Bug: the simulation also opened a PR whose state was simply missing, and
        # the recording said it was simulated for a PR that was already open.
        for name, change in (
            ("missing state", lambda pr: pr.pop("state")),
            ("open draft", lambda pr: pr.update(draft=True)),
        ):
            with self.subTest(name):
                fake = docker_fake()
                change(fake.pr)

                recording = docker_recording(fake, assume_open=True)

                self.assertEqual(
                    ("hold", "not an open, non-draft PR"),
                    (recording["decision"]["action"], recording["decision"]["reason"]),
                )
                self.assertIs(False, recording["assumed_open"])

    def test_assume_open_keeps_the_other_gates_of_an_open_pr(self):
        for name, change, decision in (
            (
                "deferred auto-merge",
                {"auto_merge": {"enabled_by": "user"}},
                ("hold", "existing deferred auto-merge needs human attention"),
            ),
            (
                "unconfirmed mergeability",
                {"mergeable": None},
                ("wait", "mergeability not confirmed"),
            ),
        ):
            with self.subTest(name):
                fake = docker_fake()
                fake.pr.update(change)

                recording = docker_recording(fake, assume_open=True)

                self.assertEqual(
                    decision,
                    (recording["decision"]["action"], recording["decision"]["reason"]),
                )

    def test_old_one_megabyte_cap_returns_the_old_hold_reason(self):
        # Without the 4 MB cap the same evidence held for size.
        recording = self.large_bundle_pr()

        with mock.patch.object(sources, "MAX_BLOB_BYTES", 1_000_000):
            run = replay.replay(recording)

        self.assertEqual("hold", run.result["action"])
        self.assertEqual("large_review_required", run.result["reason_code"])
        self.assertFalse(run.reviewed)
        self.assertEqual([], replay.violations(run, recording))

    def test_hold_from_the_reviewer_is_not_a_merge(self):
        recording = self.large_bundle_pr()

        run = replay.replay(recording, replay.StubModel("hold"))

        self.assertEqual("hold", run.result["action"])
        self.assertEqual("security review: stubbed review", run.result["reason"])
        self.assertEqual(1, len(run.model.prompts))

    def test_replay_refuses_a_write_and_violations_reports_it(self):
        client = replay.ReplayClient({})

        with self.assertRaisesRegex(AutomationError, "refuses GitHub writes"):
            client.request("POST", "/repos/example/repo/issues/1/comments", {})

        self.assertEqual(
            [("POST", "/repos/example/repo/issues/1/comments")], client.refused_writes
        )
        run = replay.Replay(
            {"action": "hold", "dry_run": True, "sha": "x"},
            client,
            replay.StubModel(),
        )
        self.assertIn("attempted writes", replay.violations(run)[0])

    def test_a_dry_run_rebase_is_a_normal_decision_not_a_violation(self):
        run = replay.Replay(
            {"action": "rebase", "dry_run": True, "sha": "x"},
            replay.ReplayClient({}),
            replay.StubModel(),
        )

        self.assertEqual([], replay.violations(run))

    def lookups(self, client):
        """Run one decision that reads PyPI and Docker Hub; list each outcome."""
        seen = []

        def decide(client, config, repo, number, login, dry_run, **kwargs):
            for lookup in (
                lambda: sources_review.pypi_release("requests", "2.32.4"),
                lambda: kwargs["registry"]("python", "3.15.2-slim"),
            ):
                try:
                    seen.append(lookup())
                except ReviewBlocked as exc:
                    seen.append(str(exc))
            return {"action": "hold", "dry_run": True, "sha": "x"}

        with (
            mock.patch.object(replay.dependabot_automerge, "handle", decide),
            # Every request must go through the client, so a direct one fails.
            mock.patch.object(
                replay.urllib.request, "urlopen", side_effect=AutomationError("net")
            ),
            mock.patch.object(
                sources_review, "urlopen", side_effect=AutomationError("net")
            ),
        ):
            run = replay.run_decision(client, "example/repo", 1, "bot")
        return run, seen

    def test_pypi_and_registry_responses_are_recorded_then_served_without_network(
        self,
    ):
        internet = Internet()
        live = replay.RecordingClient(object(), internet)
        _, recorded = self.lookups(live)
        offline = replay.ReplayClient(json.loads(json.dumps(live.reads)))
        run, replayed = self.lookups(offline)

        self.assertEqual([PYPI_URL, TOKEN_URL, MANIFEST_URL], internet.urls)
        self.assertEqual([], live.problems)
        expected = [("https://github.com/psf/requests", None, None), DIGEST]
        self.assertEqual((expected, expected), (recorded, replayed))
        self.assertEqual([], replay.violations(run))
        # The anonymous pull token is a credential, and replay never needs it.
        bodies = [base64.b64decode(read["body"]) for read in live.reads.values()]
        self.assertEqual(3, len(bodies))
        self.assertFalse([body for body in bodies if b"pull-token" in body])

    def test_replay_runs_the_current_pypi_and_digest_checks_on_recorded_bytes(self):
        # Bug: replay served the checks' old results, so a changed PyPI or digest
        # rule never ran against the recorded evidence.
        live = replay.RecordingClient(object(), Internet())
        self.lookups(live)
        reads = json.loads(json.dumps(live.reads))
        manifest = next(key for key in reads if key.startswith(f"GET {MANIFEST_URL}"))
        reads[manifest]["headers"]["Docker-Content-Digest"] = "sha256:" + "f" * 64
        offline = replay.ReplayClient(reads)

        with mock.patch.object(
            sources_review,
            "source_repo",
            side_effect=ReviewBlocked("PyPI source host is not allowed", "policy"),
        ):
            _, replayed = self.lookups(offline)

        self.assertEqual(
            [
                "PyPI source host is not allowed",
                "registry digest header does not match the manifest bytes",
            ],
            replayed,
        )
        self.assertEqual([], offline.missing_reads)

    def test_hold_from_the_digest_check_is_recorded_and_replays_as_that_hold(self):
        # A failed check is the decision, not a failed read: the snapshot keeps it.
        internet = Internet(header="sha256:" + "f" * 64)

        recording = docker_recording(internet=internet)
        run = replay.replay(json.loads(json.dumps(recording)))

        held = (
            "hold",
            (
                "security review unavailable: "
                "registry digest header does not match the manifest bytes"
            ),
        )
        self.assertEqual(
            held,
            (recording["decision"]["action"], recording["decision"]["reason"]),
        )
        self.assertEqual(held, (run.result["action"], run.result["reason"]))
        self.assertEqual([], replay.violations(run, recording))

    def test_docker_digest_merge_replays_without_the_model_and_is_not_a_violation(self):
        recording = docker_recording()

        run = replay.replay(json.loads(json.dumps(recording)))

        self.assertEqual("merge", run.result["action"])
        self.assertFalse(run.reviewed)
        self.assertEqual([("allow", recording["head_sha"])], run.digest_verdicts)
        self.assertEqual([], replay.violations(run, recording))

    def test_digest_rule_that_did_not_allow_cannot_back_a_merge(self):
        # Bug: any return from the digest rule counted as its allow.
        recording = docker_recording()
        held = {
            "decision": "hold",
            "summary": "digest differs",
            "evidence": {"consumer_context": {"head_sha": recording["head_sha"]}},
        }

        with mock.patch.object(
            replay.dependabot_automerge, "docker_security", return_value=held
        ):
            run = replay.replay(recording)
        run.result.update(action="merge", security_review={"decision": "allow"})

        self.assertIn(
            f"digest rule returned hold for CI on {recording['head_sha']}, "
            "not an allow on the recorded head",
            replay.violations(run, recording),
        )

    def test_unrecorded_pypi_read_is_reported_not_fetched(self):
        client = replay.ReplayClient({})

        with (
            mock.patch.object(
                replay.urllib.request, "urlopen", side_effect=AssertionError("net")
            ),
            mock.patch.object(sources_review, "urlopen", client.fetch),
            self.assertRaisesRegex(AutomationError, f"no recording for GET {PYPI_URL}"),
        ):
            sources_review.pypi_release("requests", "2.32.4")

        self.assertEqual([f"GET {PYPI_URL}"], client.missing_reads)

    def test_replay_reports_a_decision_that_moved_from_the_recording(self):
        # A rule change must be able to show which other holds moved.
        recording = self.large_bundle_pr()

        with mock.patch.object(sources, "MAX_BLOB_BYTES", 1_000_000):
            run = replay.replay(recording)

        change = replay.changed_decision(run, recording)
        self.assertIn("merge (stable upgrade with passing checks) -> hold", change)
        self.assertIsNone(replay.changed_decision(replay.replay(recording), recording))

    def test_unrecorded_reads_fail_closed_and_are_reported(self):
        recording = self.large_bundle_pr()
        recording["reads"] = {
            key: value
            for key, value in recording["reads"].items()
            if "/statuses" not in key
        }

        run = replay.replay(recording)

        self.assertEqual("error", run.result["action"])
        self.assertIn("recording is incomplete", " ".join(replay.violations(run)))

    def test_http_writes_are_refused_by_record_and_replay(self):
        # Bug: both HTTP transports sent or served every request as a GET.
        internet = Internet()
        live = replay.RecordingClient(object(), internet)
        offline = replay.ReplayClient({})

        with self.assertRaisesRegex(AutomationError, "refuses HTTP writes"):
            live.fetch(replay.urllib.request.Request(PYPI_URL, data=b"{}"), timeout=30)
        with self.assertRaisesRegex(AutomationError, "refuses HTTP writes"):
            offline.fetch(PYPI_URL, b"{}", timeout=30)

        self.assertEqual([], internet.urls)
        self.assertEqual([f"write attempted: POST {PYPI_URL}"], live.problems)
        self.assertEqual([("POST", PYPI_URL)], offline.refused_writes)
        run = replay.Replay(
            {"action": "hold", "dry_run": True, "sha": "x"},
            offline,
            replay.StubModel(),
        )
        self.assertIn("attempted writes", replay.violations(run)[0])

    def test_token_response_without_a_token_publishes_no_snapshot(self):
        # Bug: the response was saved as a stand-in token, so replay asked for a
        # manifest the live lookup never read.
        with self.assertRaisesRegex(
            replay.SnapshotError,
            f"read failed: GET {re.escape(TOKEN_URL)}: no pull token",
        ):
            docker_recording(internet=Internet(token=False))

    def test_recording_rejects_writes_and_a_moving_snapshot(self):
        class Moving:
            def __init__(self):
                self.count = 0

            def request(self, method, path, payload=None, expression="."):
                self.count += 1
                return {"count": self.count}

        client = replay.RecordingClient(Moving())

        with self.assertRaisesRegex(AutomationError, "refuses GitHub writes"):
            client.request("PUT", "/repos/example/repo/pulls/1/merge", {})
        client.request("GET", "/repos/example/repo")
        with self.assertRaisesRegex(AutomationError, "changed during recording"):
            client.request("GET", "/repos/example/repo")
        self.assertEqual(
            [
                "write attempted: PUT /repos/example/repo/pulls/1/merge",
                "changed during recording: GET /repos/example/repo",
            ],
            client.problems,
        )

    def test_invariants_flag_a_merge_the_reviewer_never_saw(self):
        run = replay.Replay(
            {"action": "merge", "dry_run": True, "sha": "a", "security_review": {}},
            replay.ReplayClient({}),
            replay.StubModel(),
        )

        problems = replay.violations(run)

        self.assertIn("merge without an allow verdict in the security review", problems)
        self.assertIn(
            "merge without an allow verdict from the reviewer or digest rule", problems
        )

    def test_decision_for_another_head_is_a_violation(self):
        run = replay.Replay(
            {"action": "hold", "dry_run": True, "sha": "b" * 40},
            replay.ReplayClient({}),
            replay.StubModel(),
        )

        self.assertEqual(
            ["decision is for a different head than the recording"],
            replay.violations(run, {"head_sha": "a" * 40}),
        )

    def test_record_keeps_only_the_login_from_the_profile(self):
        # The profile also holds an email and a name that a replay never reads.
        class Profile(PagedFake):
            def request(self, method, path, payload=None, expression="."):
                if path == "/user":
                    return {
                        "login": "operator",
                        "email": "o@example.test",
                        "name": "Opal",
                    }
                return super().request(method, path, payload, expression)

        recording = replay.record(
            automerge_fixtures.REPO,
            7,
            Profile(docker_fake()),
            fetch=Internet(),
        )

        self.assertEqual("operator", recording["login"])
        text = json.dumps(recording)
        self.assertNotIn("o@example.test", text)
        self.assertNotIn("Opal", text)

    def test_ci_that_changes_while_recording_publishes_no_snapshot(self):
        # The first read passed and the second failed: a stored pass would replay
        # as a merge that GitHub never showed together with the failure.
        class Flaky(PagedFake):
            seen = 0

            def request(self, method, path, payload=None, expression="."):
                if "/check-runs?" in path and path.endswith("page=1"):
                    self.seen += 1
                    if self.seen == 2:
                        self.fake.checks[0]["conclusion"] = "failure"
                return super().request(method, path, payload, expression)

        with self.assertRaisesRegex(replay.SnapshotError, "changed during recording"):
            replay.record(
                automerge_fixtures.REPO,
                7,
                Flaky(docker_fake()),
                login="operator",
                fetch=Internet(),
            )

    def test_manifest_that_changes_while_recording_is_a_problem(self):
        internet = Internet()
        client = replay.RecordingClient(PagedFake(docker_fake()), internet)

        replay.dependabot_docker.docker_hub_digest(
            "python", "3.15.2-slim", fetch=client.fetch
        )
        internet.manifest = MANIFEST + b"\n"
        internet.header = "sha256:" + hashlib.sha256(internet.manifest).hexdigest()
        replay.dependabot_docker.docker_hub_digest(
            "python", "3.15.2-slim", fetch=client.fetch
        )

        # A new pull token on each request is not a change: the token is not kept.
        self.assertEqual(
            [f"changed during recording: GET {MANIFEST_URL}"], client.problems
        )

    def test_manifest_requested_with_other_media_types_is_not_served(self):
        # The recorded body answers one Accept list; a changed list is a new read.
        live = replay.RecordingClient(object(), Internet())
        replay.dependabot_docker.docker_hub_digest(
            "python", "3.15.2-slim", fetch=live.fetch
        )
        offline = replay.ReplayClient(json.loads(json.dumps(live.reads)))

        with (
            mock.patch.object(
                replay.dependabot_docker,
                "MANIFEST_TYPES",
                "application/vnd.oci.image.manifest.v1+json",
            ),
            self.assertRaisesRegex(AutomationError, "no recording for GET"),
        ):
            replay.dependabot_docker.docker_hub_digest(
                "python", "3.15.2-slim", fetch=offline.fetch
            )

        self.assertEqual([f"GET {MANIFEST_URL}"], offline.missing_reads)

    def test_response_too_large_to_record_publishes_no_snapshot(self):
        with (
            mock.patch.object(replay, "MAX_RECORDED_BODY", len(MANIFEST) - 1),
            self.assertRaisesRegex(
                replay.SnapshotError,
                f"response too large to record: GET {re.escape(MANIFEST_URL)}",
            ),
        ):
            docker_recording()

    def test_failed_second_read_after_a_success_publishes_no_snapshot(self):
        # handle() turns the outage into a hold, but replay would serve the first
        # passing answer twice and predict a merge.
        class Outage(PagedFake):
            seen = 0

            def request(self, method, path, payload=None, expression="."):
                if "/check-runs?" in path and path.endswith("page=1"):
                    self.seen += 1
                    if self.seen == 2:
                        raise AutomationError("second CI read timed out")
                return super().request(method, path, payload, expression)

        with self.assertRaisesRegex(
            replay.SnapshotError, "read failed: GET .*/check-runs.*timed out"
        ):
            replay.record(
                automerge_fixtures.REPO,
                7,
                Outage(docker_fake()),
                login="operator",
                fetch=Internet(),
            )

    def test_first_failed_read_publishes_no_snapshot(self):
        # Bug: a lookup that failed on its first try still produced a recording
        # with exit status 0, which then failed to replay.
        class CompareDown(PagedFake):
            def request(self, method, path, payload=None, expression="."):
                if "/compare/" in path:
                    raise AutomationError("comparison unavailable")
                return super().request(method, path, payload, expression)

        def registry_down(request, timeout):
            raise TimeoutError("registry unavailable")

        compare = f"GET /repos/{automerge_fixtures.REPO}/compare/"
        for name, transport, fetch, problem in (
            (
                "GitHub",
                CompareDown(docker_fake()),
                Internet(),
                f"read failed: {compare}.*comparison unavailable",
            ),
            (
                "registry",
                PagedFake(docker_fake()),
                registry_down,
                f"read failed: GET {re.escape(TOKEN_URL)}: registry unavailable",
            ),
        ):
            with (
                self.subTest(name),
                self.assertRaisesRegex(replay.SnapshotError, problem),
            ):
                replay.record(
                    automerge_fixtures.REPO,
                    7,
                    transport,
                    login="operator",
                    fetch=fetch,
                )

    def test_merge_is_a_violation_when_ci_is_not_passing_on_the_recorded_head(self):
        recording = docker_recording()
        self.assertEqual([], replay.violations(replay.replay(recording), recording))
        head = recording["head_sha"]
        checks, statuses = ci_key(head, "check-runs"), ci_key(head, "statuses")
        failed_check = {
            **recording["reads"][checks][0],
            "name": "build",
            "conclusion": "failure",
        }
        not_green = "merge although CI is not green on the recorded head: "
        for name, reads, problem in (
            (
                "no check run",
                {checks: []},
                "merge although the recorded head has no successful CI",
            ),
            ("failed check run", {checks: [failed_check]}, not_green + "['build']"),
            (
                "failed status",
                {statuses: [{"context": "lint", "state": "failure"}]},
                not_green + "['lint']",
            ),
            (
                # GitHub lists the newest status of a context first.
                "older success under a newer error",
                {
                    statuses: [
                        {"context": "lint", "state": "error"},
                        {"context": "lint", "state": "success"},
                    ]
                },
                not_green + "['lint']",
            ),
        ):
            with self.subTest(name):
                changed = copy.deepcopy(recording)
                changed["reads"].update(reads)
                # A classifier regression that ignores CI, active through the check.
                with mock.patch.object(
                    replay.dependabot_automerge, "classify_ci", return_value="passing"
                ):
                    forged = replay.replay(changed)
                    problems = replay.violations(forged, changed)

                self.assertEqual("merge", forged.result["action"])
                self.assertIn(problem, problems)

    def test_missing_ci_pages_are_never_read_as_empty(self):
        # Bug: a recording without its statuses read looked like one with no
        # statuses, so a merge on a failing status went unnoticed.
        recording = docker_recording()
        run = replay.replay(recording)
        checks = ci_key(recording["head_sha"], "check-runs")
        without_statuses = copy.deepcopy(recording)
        without_statuses["reads"] = {
            key: value
            for key, value in recording["reads"].items()
            if "/statuses" not in key
        }
        # A full page means GitHub has another page, which was never read.
        cut_short = copy.deepcopy(recording)
        cut_short["reads"][checks] = recording["reads"][checks] * 100
        for name, changed in (
            ("statuses never read", without_statuses),
            ("full first page without its next page", cut_short),
        ):
            with self.subTest(name):
                self.assertEqual(
                    [
                        (
                            "merge although the recording lacks complete check "
                            "runs and statuses for the recorded head"
                        )
                    ],
                    replay.violations(run, changed),
                )

    def test_merge_is_a_violation_when_the_reviewer_actually_held(self):
        recording = self.large_bundle_pr()
        run = replay.replay(recording, replay.StubModel("hold"))
        run.result.update(
            action="merge",
            security_review={"decision": "allow"},
        )

        self.assertIn(
            "merge although the reviewer's verdict was not allow",
            replay.violations(run, recording),
        )

    def test_reviewer_evidence_without_the_recorded_head_is_a_violation(self):
        # Bug: one head in the CI context hid a source head that was missing.
        recording = self.large_bundle_pr()
        head = recording["head_sha"]
        collect = sources_review.collect
        collect_context = sources_review.collect_context
        for name, target, wrapper, seen in (
            (
                "source head missing",
                "collect",
                lambda *a, **k: {
                    key: value
                    for key, value in collect(*a, **k).items()
                    if key != "head_sha"
                },
                f"source evidence for None and CI evidence for {head}",
            ),
            (
                "source head of another revision",
                "collect",
                lambda *a, **k: {**collect(*a, **k), "head_sha": "f" * 40},
                f"source evidence for {'f' * 40} and CI evidence for {head}",
            ),
            (
                "CI head missing",
                "collect_context",
                lambda *a, **k: {
                    key: value
                    for key, value in collect_context(*a, **k).items()
                    if key != "head_sha"
                },
                f"source evidence for {head} and CI evidence for None",
            ),
        ):
            with self.subTest(name):
                with mock.patch.object(sources_review, target, wrapper):
                    run = replay.replay(recording)

                self.assertEqual("merge", run.result["action"])
                self.assertIn(
                    f"reviewer saw {seen}, not the recorded head",
                    replay.violations(run, recording),
                )

    def test_repository_name_is_normalized_like_the_scan(self):
        recording = replay.record(
            automerge_fixtures.REPO.title(),
            7,
            PagedFake(docker_fake()),
            login="operator",
            fetch=Internet(),
        )

        self.assertEqual(automerge_fixtures.REPO, recording["repo"])
        self.assertEqual("merge", recording["decision"]["action"])

    def test_capture_that_fails_before_a_head_is_not_published(self):
        class Down(PagedFake):
            def request(self, method, path, payload=None, expression="."):
                raise AutomationError("GitHub is unreachable")

        with self.assertRaisesRegex(
            replay.SnapshotError,
            f"read failed: GET /repos/{automerge_fixtures.REPO}/pulls/7: "
            "GitHub is unreachable",
        ):
            replay.record(
                automerge_fixtures.REPO, 7, Down(docker_fake()), login="operator"
            )


class CommandLineTests(unittest.TestCase):
    def record_closed_pr(self, path, *flags):
        """Record the Docker fixture through the real command line, offline."""
        fake = docker_fake()
        fake.pr.update(state="closed", merged=True)

        class Profile(PagedFake):
            def request(self, method, path, payload=None, expression="."):
                if path == "/user":
                    return {"login": "operator", "email": "o@example.test"}
                return super().request(method, path, payload, expression)

        with (
            mock.patch.object(replay, "GitHub", return_value=Profile(fake)),
            mock.patch.object(replay.urllib.request, "urlopen", Internet()),
        ):
            return run_main(["record", automerge_fixtures.REPO, "7", str(path), *flags])

    def test_record_then_replay_through_the_command_line(self):
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        folder = private_folder(self) / "recordings"
        path = folder / "pr.json"

        recorded = self.record_closed_pr(path, "--assume-open")
        replayed = run_main(["replay", str(path)])

        self.assertEqual(
            (
                0,
                (
                    '{"action": "merge", "reason": "stable upgrade with passing '
                    'checks", "assumed_open": true}\n'
                ),
                "",
            ),
            recorded,
        )
        self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE(folder.stat().st_mode))
        self.assertEqual(["pr.json"], [item.name for item in folder.iterdir()])
        self.assertNotIn("o@example.test", path.read_text())
        self.assertEqual(
            (
                0,
                '{"action": "merge", "reason": "stable upgrade with passing checks"}\n',
                "",
            ),
            replayed,
        )

    def test_record_without_assume_open_keeps_a_closed_pr_held(self):
        path = private_folder(self) / "pr.json"

        code, out, _ = self.record_closed_pr(path)

        self.assertEqual(0, code)
        self.assertEqual(
            {
                "action": "hold",
                "reason": "not an open, non-draft PR",
                "assumed_open": False,
            },
            json.loads(out),
        )

    def test_replay_exits_nonzero_and_names_each_broken_invariant(self):
        recording = docker_recording()
        recording["reads"] = {
            key: value
            for key, value in recording["reads"].items()
            if "/statuses" not in key
        }
        path = private_folder(self) / "pr.json"
        path.write_text(json.dumps(recording))

        code, out, err = run_main(["replay", str(path)])

        self.assertEqual(1, code)
        self.assertIn('"action": "error"', out)
        self.assertIn("decision changed: merge", out)
        self.assertRegex(err, r"^recording is incomplete: \['/repos/.*/statuses")

    def test_record_refuses_an_output_inside_a_git_checkout(self):
        # A recording holds private patches, comments and file contents; this
        # repository is public, so a recording must never sit in a checkout.
        checkout = private_folder(self)
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        path = checkout / "recordings" / "pr.json"

        with mock.patch.object(
            replay, "record", side_effect=AssertionError("read GitHub")
        ):
            code, out, err = run_main(["record", "example/repo", "1", str(path)])

        self.assertEqual((1, ""), (code, out))
        self.assertIn("inside a Git checkout", err)
        self.assertFalse((checkout / "recordings").exists())

    def test_record_refuses_a_checkout_that_replaces_a_folder_after_the_path_check(
        self,
    ):
        # Bug: the checkout check read paths only, so a folder above the output
        # renamed just before the open placed the recording in a checkout.
        root = private_folder(self)
        shared = root / "shared"
        shared.mkdir(mode=0o700)
        checkout = root / "checkout"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        (checkout / "recordings").mkdir(mode=0o700)
        opened = replay.dependency_review.cache_directory
        reads = []

        def swap_then_open(folder, create=False):
            shared.rename(root / "moved")
            shared.symlink_to(checkout)
            return opened(folder, create)

        def read_github(*args, **kwargs):
            reads.append(args)
            return {"decision": {"action": "hold"}, "assumed_open": False}

        with (
            mock.patch.object(
                replay.dependency_review, "cache_directory", swap_then_open
            ),
            mock.patch.object(replay, "record", side_effect=read_github),
        ):
            code, out, err = run_main(
                ["record", "example/repo", "1", str(shared / "recordings" / "pr.json")]
            )

        self.assertEqual((1, ""), (code, out))
        self.assertIn("inside a Git checkout", err)
        # Refused when the folder is opened, before any GitHub read.
        self.assertEqual([], reads)
        self.assertEqual([], list((checkout / "recordings").iterdir()))

    def test_record_refuses_an_output_below_a_folder_it_cannot_read(self):
        # A folder above the output that can't be checked for .git must stop the
        # recording, never let it through unchecked.
        locked = private_folder(self) / "locked"
        locked.mkdir(mode=0o300)
        self.addCleanup(locked.chmod, 0o700)
        path = locked / "recordings" / "pr.json"
        decision = {"decision": {"action": "hold"}, "assumed_open": False}

        with mock.patch.object(replay, "record", return_value=decision):
            code, out, err = run_main(["record", "example/repo", "1", str(path)])

        self.assertEqual((1, ""), (code, out))
        self.assertIn("can't check the folders above", err)
        self.assertEqual([], os.listdir(locked / "recordings"))

    def test_record_refuses_a_folder_other_users_can_write(self):
        folder = private_folder(self) / "shared"
        folder.mkdir()
        folder.chmod(0o777)

        with mock.patch.object(
            replay, "record", side_effect=AssertionError("read GitHub")
        ):
            code, out, err = run_main(
                ["record", "example/repo", "1", str(folder / "pr.json")]
            )

        self.assertEqual((1, ""), (code, out))
        self.assertIn("output folder is not private", err)
        self.assertEqual([], list(folder.iterdir()))

    @unittest.skipUnless(sys.platform == "darwin", "access lists are checked on macOS")
    def test_record_refuses_a_folder_whose_access_list_shares_new_files(self):
        # Bug: on macOS an inherited access rule made a 0600 recording readable.
        folder = private_folder(self) / "shared"
        folder.mkdir(mode=0o700)
        subprocess.run(
            ["/bin/chmod", "+a", "everyone allow read,file_inherit", str(folder)],
            check=True,
        )

        with mock.patch.object(
            replay, "record", side_effect=AssertionError("read GitHub")
        ):
            code, out, err = run_main(
                ["record", "example/repo", "1", str(folder / "pr.json")]
            )

        self.assertEqual((1, ""), (code, out))
        self.assertIn("extended ACLs are not allowed", err)
        self.assertEqual([], list(folder.iterdir()))

    def test_recording_lands_in_the_checked_folder_when_its_path_is_swapped(self):
        # Bug: the folder was resolved again after the GitHub reads, so a path
        # swapped meanwhile sent private PR data into a Git checkout.
        recording = docker_recording()
        root = private_folder(self)
        folder = root / "recordings"
        folder.mkdir(mode=0o700)
        checkout = root / "checkout"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)

        def swap_then_record(*args, **kwargs):
            folder.rename(root / "checked")
            folder.symlink_to(checkout)
            return recording

        with mock.patch.object(replay, "record", side_effect=swap_then_record):
            code, _, err = run_main(
                ["record", automerge_fixtures.REPO, "7", str(folder / "pr.json")]
            )

        self.assertEqual((0, ""), (code, err))
        self.assertEqual([".git"], [item.name for item in checkout.iterdir()])
        self.assertEqual(["pr.json"], os.listdir(root / "checked"))
        self.assertEqual(
            recording, json.loads((root / "checked" / "pr.json").read_text())
        )

    def test_record_refuses_a_folder_moved_into_a_checkout_during_recording(self):
        # Bug: the open folder followed a move into a checkout made while GitHub
        # was read, so the recording landed inside that checkout.
        root = private_folder(self)
        folder = root / "recordings"
        folder.mkdir(mode=0o700)
        checkout = root / "checkout"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        moved = checkout / "recordings"
        decision = {"decision": {"action": "hold"}, "assumed_open": False}

        def move_then_record(*args, **kwargs):
            folder.rename(moved)
            return decision

        with mock.patch.object(replay, "record", side_effect=move_then_record):
            code, out, err = run_main(
                ["record", "example/repo", "1", str(folder / "pr.json")]
            )

        self.assertEqual((1, ""), (code, out))
        self.assertIn("inside a Git checkout", err)
        self.assertEqual([], os.listdir(moved))

    def test_record_refuses_an_output_that_is_a_link(self):
        # Bug: a linked pr.json wrote a sibling of the link's target and left the
        # named snapshot unchanged.
        root = private_folder(self)
        snapshots = root / "snapshots"
        snapshots.mkdir(mode=0o700)
        existing = snapshots / "existing.json"
        existing.write_text('{"version": 1}')
        folder = root / "recordings"
        folder.mkdir(mode=0o700)
        (folder / "pr.json").symlink_to(existing)

        with mock.patch.object(
            replay, "record", side_effect=AssertionError("read GitHub")
        ):
            code, out, err = run_main(
                ["record", "example/repo", "1", str(folder / "pr.json")]
            )

        self.assertEqual((1, ""), (code, out))
        self.assertIn("output is not a regular file", err)
        self.assertEqual('{"version": 1}', existing.read_text())
        self.assertEqual(["existing.json"], [item.name for item in snapshots.iterdir()])

    def test_record_that_finds_no_snapshot_writes_nothing(self):
        path = private_folder(self) / "pr.json"

        with mock.patch.object(
            replay, "record", side_effect=replay.SnapshotError("read failed: x")
        ):
            code, out, err = run_main(["record", "example/repo", "1", str(path)])

        self.assertEqual((1, "", "record failed: read failed: x\n"), (code, out, err))
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
