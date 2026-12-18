"""Offline replay keeps Dependabot holds, write blocks and review gates intact."""

import copy
import json
import re
import subprocess
import unittest
from unittest import mock

import dependabot_replay as replay
import dependency_sources as sources
import test_dependency_review as fixtures
from dependabot_api import AutomationError
from dependabot_automerge import BOT

CONSUMER = fixtures.CONSUMER
ONE_LINE_BUNDLE = 3_300_000


def bundle(tail):
    """Minified-bundle-like text of 3.3 MB, as setup-ruby's dist/index.js is."""
    line = "module.exports[{0}]=function(){{return {0}*{0};}};\n"
    text = "".join(line.format(index) for index in range(ONE_LINE_BUNDLE // 50))
    size = ONE_LINE_BUNDLE - len(tail)
    return (text[:size].ljust(size, "/") + tail).encode()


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


class ReplayTests(unittest.TestCase):
    def large_bundle_pr(self):
        fixture = fixtures.ActionCollectionTests("setUp")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        old, new = fixtures.upstream_files(1), fixtures.upstream_files(2)
        old["dist/index.js"], new["dist/index.js"] = bundle("v1\n"), bundle("v2\n")
        fixture.build({fixtures.WORKFLOW: fixtures.ROOT_STEP}, old, new)
        fixture.graph = fixture.graph_pair(fixtures.WORKFLOW)
        # GitHub omits the patch of a file this large from the compare listing.
        transport = PullTransport(fixture, strip_patches=True)
        recording = replay.record(CONSUMER, 1, transport, login="reviewer-bot")
        self.assertEqual([], transport.writes)
        return recording

    def test_recording_replays_to_the_recorded_decision_through_the_review(self):
        # SCR-339 shared harness: a 3.3 MB bundle with a one-line change reaches review.
        recording = self.large_bundle_pr()

        run = replay.replay(json.loads(json.dumps(recording)))

        self.assertEqual(
            ("merge", "stable upgrade with passing checks"),
            (run.result["action"], run.result["reason"]),
        )
        self.assertEqual("allow", run.result["security_review"]["decision"])
        self.assertTrue(run.reviewed)
        self.assertEqual([], replay.violations(run, recording))
        self.assertEqual(recording["decision"]["action"], run.result["action"])

    def test_old_one_megabyte_cap_returns_the_old_hold_reason(self):
        # No-op check: without the 4 MB cap the same evidence held for size.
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
        self.assertTrue(run.result["reason"].startswith("security review:"))

    def test_replay_refuses_writes_and_never_retries_them(self):
        client = replay.ReplayClient({})

        for _ in range(2):
            with self.assertRaisesRegex(AutomationError, "refuses GitHub writes"):
                client.request("POST", "/repos/example/repo/issues/1/comments", {})

        self.assertEqual(2, len(client.refused_writes))
        run = replay.Replay(
            {"action": "hold", "dry_run": True, "sha": "x"},
            client,
            replay.StubModel(),
        )
        self.assertIn("attempted writes", replay.violations(run)[0])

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

    def test_invariants_flag_a_merge_the_reviewer_never_saw(self):
        run = replay.Replay(
            {"action": "merge", "dry_run": True, "sha": "a", "security_review": {}},
            replay.ReplayClient({}),
            replay.StubModel(),
        )

        self.assertIn(
            "merge without an allow verdict from the reviewer", replay.violations(run)
        )

    def test_command_line_replays_a_saved_recording(self):
        import tempfile
        from pathlib import Path

        recording = self.large_bundle_pr()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pr.json"
            path.write_text(json.dumps(recording))
            with (
                mock.patch("sys.stdout") as out,
                mock.patch.object(replay.sys, "stderr"),
            ):
                code = replay.main(["replay", str(path)])
        self.assertEqual(0, code)
        self.assertIn(
            "merge", "".join(call.args[0] for call in out.write.call_args_list)
        )


if __name__ == "__main__":
    unittest.main()
