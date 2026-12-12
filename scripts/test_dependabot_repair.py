"""Repair lane limits, ordering, restart safety, and receipt binding."""

import base64
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import dependabot_repair as repair
import dependency_review
from dependabot_api import AutomationError
from test_dependency_sources import ENV, GitAPI

REPO = "owner/repo"
BRANCH = "dependabot/pip/lib-2"
PRODUCTION = "def run(lib):\n    return lib.old()\n"
FIXED = "def run(lib):\n    return lib.new()\n"
TEST = "import app\n"
ADDED_TEST = TEST + "\n\ndef test_new_api():\n    assert app.run(Lib()) == 2\n"
LOG = 'File "src/app.py", line 2, in run\nAttributeError: old\n'
SETTINGS = {
    "enabled": True,
    "max_attempts": 2,
    "max_per_scan": 1,
    "repositories": {REPO: {"machine": "basicLinux32gb", "commands": ["true"]}},
}


class RepairAPI(GitAPI):
    """Serve the GitHub API shapes used by the lane from a real Git repository."""

    def __init__(self, directory):
        super().__init__(directory)
        self.git("init", "--quiet")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        files = {
            "src/app.py": PRODUCTION.encode(),
            "tests/test_app.py": TEST.encode(),
            "requirements.txt": b"lib==1\n",
        }
        self.base = self.commit(files)
        self.head = self.commit({**files, "requirements.txt": b"lib==2\n"}, self.base)
        self.git("update-ref", "refs/heads/main", self.base)
        self.pr = {
            "number": 7,
            "state": "open",
            "draft": False,
            "head": {"sha": self.head, "ref": BRANCH},
            "base": {"sha": self.base, "ref": "main"},
        }
        self.authors = {self.head: repair.BOT}
        self.checks = [self.check(1, "test", "failure")]
        self.statuses = []
        self.writes = []
        self.on_patch = None
        self.patch_error = None

    def check(self, identifier, name, conclusion, slug="github-actions"):
        return {
            "id": identifier,
            "name": name,
            "head_sha": self.pr["head"]["sha"] if hasattr(self, "pr") else self.head,
            "status": "completed",
            "conclusion": conclusion,
            "app": {"slug": slug},
        }

    def pages(self, path, expression="."):
        if "/check-runs?" in path:
            return copy.deepcopy(self.checks)
        if path.endswith("/statuses"):
            return copy.deepcopy(self.statuses)
        raise AssertionError(path)

    def failed_job_log(self, repo, job):
        return LOG

    def request(self, method, path, payload=None, expression="."):
        root = f"/repos/{REPO}"
        if method == "GET" and path == f"{root}/pulls/7":
            return copy.deepcopy(self.pr)
        if method == "GET" and path.startswith(f"{root}/compare/"):
            base, head = path.rsplit("/", 1)[1].split("...")
            listed = self.git("rev-list", "--reverse", f"{base}..{head}").split()
            commits = [
                {"sha": sha.decode(), "author": self.authors.get(sha.decode(), "human")}
                for sha in listed
            ]
            return {"total": len(commits), "commits": commits}
        if method == "GET" and path.endswith("?recursive=1"):
            sha = path.split("/")[-1].split("?")[0]
            entries = []
            for record in self.git("ls-tree", "-r", "-z", "-l", sha).split(b"\0")[:-1]:
                meta, name = record.decode().split("\t", 1)
                mode, kind, object_sha, size = meta.split()
                entries.append(
                    {
                        "path": name,
                        "mode": mode,
                        "type": kind,
                        "sha": object_sha,
                        "size": int(size),
                    }
                )
            tree = self.git("rev-parse", f"{sha}^{{tree}}").decode().strip()
            return {"sha": tree, "tree": entries, "truncated": False}
        if method == "GET":
            return super().request(method, path, payload, expression)
        self.writes.append((method, path, copy.deepcopy(payload)))
        if path.endswith("/git/blobs"):
            data = base64.b64decode(payload["content"])
            return {
                "sha": self.git("hash-object", "-w", "--stdin", data=data)
                .decode()
                .strip()
            }
        if path.endswith("/git/trees"):
            env = {**ENV, "GIT_INDEX_FILE": os.path.join(self.directory, "api-index")}
            self.git("read-tree", payload["base_tree"], env=env)
            for entry in payload["tree"]:
                self.git(
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    f"{entry['mode']},{entry['sha']},{entry['path']}",
                    env=env,
                )
            return {"sha": self.git("write-tree", env=env).decode().strip()}
        if path.endswith("/git/commits"):
            parents = [arg for sha in payload["parents"] for arg in ("-p", sha)]
            sha = (
                self.git("commit-tree", payload["tree"], *parents, "-m", "repair")
                .decode()
                .strip()
            )
            return {
                "sha": sha,
                "tree": {"sha": payload["tree"]},
                "parents": [{"sha": item} for item in payload["parents"]],
            }
        if method == "PATCH":
            if self.on_patch:
                self.on_patch()
            if self.patch_error:
                raise self.patch_error
            self.pr["head"]["sha"] = payload["sha"]
            return {"object": {"sha": payload["sha"]}}
        raise AssertionError((method, path))


class LocalCodespace(repair.Codespace):
    """Emulate gh codespace with a clone of the base branch and real bash."""

    def __init__(self, api, root):
        super().__init__(gh="gh")
        self.api = api
        self.root = root
        self.commands = []
        self.env = dict(ENV)
        self.lose_create_response = False

    def run(self, command, timeout, input=None):
        self.commands.append(command)
        if command[:2] == ["codespace", "create"]:
            workspace = Path(self.root) / "repo"
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--branch",
                    command[command.index("--branch") + 1],
                    f"file://{self.api.directory}",
                    str(workspace),
                ],
                check=True,
                env=ENV,
            )
            if self.lose_create_response:
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0, "cs-repair\n", "")
        if command[:2] == ["codespace", "list"]:
            listed = [{"name": "cs-repair", "displayName": self.display()}]
            return subprocess.CompletedProcess(command, 0, json.dumps(listed), "")
        if command[:2] == ["codespace", "ssh"]:
            result = subprocess.run(
                ["bash", "-s"],
                input=input,
                capture_output=True,
                text=True,
                env=self.env,
                check=False,
            )
            return subprocess.CompletedProcess(
                command, result.returncode, result.stdout, ""
            )
        if command[:2] == ["codespace", "delete"]:
            shutil.rmtree(Path(self.root) / "repo")
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(command)

    def display(self):
        create = next(
            item for item in self.commands if item[:2] == ["codespace", "create"]
        )
        return create[create.index("--display-name") + 1]


def evidence(api):
    return {
        "repository": REPO,
        "head_sha": api.pr["head"]["sha"],
        "consumer_patches": [{"path": "requirements.txt", "previous_path": ""}],
        "dependencies": [{"ecosystem": "pip", "manifest": "requirements.txt"}],
    }


class Models:
    """Fake the tool-free CLI boundary; responses bind to the real prompt hash."""

    def __init__(self, edits=None, verdicts=None):
        self.calls = []
        self.edits = edits
        self.verdicts = verdicts or {}

    def __call__(self, prompt, model):
        self.calls.append((model, prompt))
        digest = re.search(r"Evidence hash: ([0-9a-f]{64})", prompt).group(1)
        if prompt.startswith(repair.AUTHOR_POLICY):
            edits = self.edits or [
                {"path": "src/app.py", "content": FIXED},
                {"path": "tests/test_app.py", "content": ADDED_TEST},
            ]
            return json.dumps(
                {
                    "decision": "repair",
                    "evidence_sha256": digest,
                    "cause": "lib 2 removed old()",
                    "edits": edits,
                }
            )
        verdict = {
            "decision": "approve",
            "evidence_sha256": digest,
            "dependency_caused": True,
            "regression_test": True,
            "safeguards_unchanged": True,
            "summary": "ok",
            "findings": [],
        }
        verdict.update(self.verdicts.get(model, {}))
        if verdict.get("fail"):
            raise dependency_review.ReviewBlocked("source reviewer failed: x")
        return json.dumps(verdict)


class LaneTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "git").mkdir()
        (root / "codespace").mkdir()
        self.api = RepairAPI(str(root / "git"))
        self.store = repair.Store(root / "state")
        self.codespace = LocalCodespace(self.api, str(root / "codespace"))
        self.models = Models()
        patches = [
            mock.patch.object(dependency_review, "run_tool_free", self.models),
            mock.patch.object(
                dependency_review, "collect", side_effect=lambda *a: evidence(self.api)
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def lane(self, dry_run=False, **settings):
        return repair.Lane(
            {**copy.deepcopy(SETTINGS), **settings}, dry_run, self.store, self.codespace
        )

    def attempt(self, lane=None, recheck=lambda current: True):
        return (lane or self.lane()).attempt(
            self.api, REPO, copy.deepcopy(self.api.pr), recheck
        )

    def attempts(self):
        return self.store.load(REPO, 7)["attempts"]

    def test_tested_repair_updates_the_branch_once_without_force(self):
        receipts = []
        self.api.on_patch = lambda: receipts.append(copy.deepcopy(self.attempts()))
        result = self.attempt()
        self.assertEqual("repaired", result["action"])
        patches = [write for write in self.api.writes if write[0] == "PATCH"]
        candidate = result["repair"]["candidate_sha"]
        self.assertEqual(
            [
                (
                    "PATCH",
                    f"/repos/{REPO}/git/refs/heads/{BRANCH}",
                    {"sha": candidate, "force": False},
                )
            ],
            patches,
        )
        # The receipt was durable before the branch write.
        self.assertEqual("publishing", receipts[0][-1]["status"])
        self.assertEqual(candidate, receipts[0][-1]["candidate_sha"])
        attempt = self.attempts()[-1]
        self.assertEqual("published", attempt["status"])
        self.assertEqual(["src/app.py", "tests/test_app.py"], attempt["paths"])
        self.assertEqual(["true"], attempt["tests"]["commands"])
        self.assertEqual(attempt["tree_sha"], attempt["tests"]["tree_sha"])
        tree = self.api.git("rev-parse", f"{candidate}^{{tree}}").decode().strip()
        self.assertEqual(tree, attempt["tree_sha"])
        self.assertEqual(
            FIXED.encode(), self.api.git("show", f"{candidate}:src/app.py")
        )
        reviewers = [model for model, _ in self.models.calls[1:]]
        self.assertEqual(list(repair.REVIEW_MODELS), reviewers)
        self.assertEqual(3, len(set(reviewers)))
        self.assertNotIn(repair.AUTHOR_MODEL, reviewers)
        self.assertFalse(any("gemini" in model for model in reviewers))
        create = self.codespace.commands[0]
        self.assertEqual("main", create[create.index("--branch") + 1])
        self.assertIn("--default-permissions", create)
        self.assertEqual(
            ["codespace", "delete", "--codespace", "cs-repair", "--force"],
            self.codespace.commands[-1],
        )
        prompts = "".join(prompt for _, prompt in self.models.calls)
        self.assertIn("AttributeError: old", prompts)

    def test_dry_run_describes_repair_without_spending_or_writing(self):
        result = self.attempt(self.lane(dry_run=True))
        self.assertTrue(result["repair"]["eligible"])
        self.assertNotIn("action", result)
        self.assertEqual([], self.api.writes)
        self.assertEqual([], self.models.calls)
        self.assertEqual([], self.codespace.commands)
        self.assertFalse(self.store.root.exists())

    def test_disabled_or_unconfigured_repair_keeps_the_existing_hold(self):
        self.assertIsNone(self.attempt(self.lane(enabled=False)))
        self.assertIsNone(self.attempt(self.lane(repositories={})))
        self.assertEqual([], self.api.writes)

    def test_unsupported_ci_never_enters_repair(self):
        cases = {
            "pending": [{**self.api.check(1, "test", None), "status": "in_progress"}],
            "external app": [self.api.check(1, "test", "failure", slug="circleci")],
            "cancelled": [self.api.check(1, "test", "cancelled")],
            "too many jobs": [self.api.check(n, "t", "failure") for n in range(1, 5)],
            "nothing failed": [self.api.check(1, "test", "success")],
        }
        for name, checks in cases.items():
            with self.subTest(name):
                self.api.checks = checks
                self.assertEqual("unsupported_ci", self.attempt()["repair"]["code"])
        self.api.checks = [self.api.check(1, "test", "failure")]
        self.api.statuses = [{"context": "ext", "state": "failure"}]
        self.assertEqual("unsupported_ci", self.attempt()["repair"]["code"])
        self.assertEqual([], self.api.writes)
        self.assertEqual([], self.models.calls)
        self.assertEqual([], self.attempts())

    def test_branch_with_human_commits_holds_for_custody(self):
        self.api.authors[self.api.head] = "someone"
        result = self.attempt()
        self.assertEqual(
            ("hold", "branch_custody"), (result["action"], result["repair"]["code"])
        )
        self.assertEqual([], self.models.calls)

    def test_attempt_is_spent_before_work_and_a_crash_never_repeats_it(self):
        with (
            mock.patch.object(repair, "select_sources", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.attempt()
        self.assertEqual("started", self.attempts()[-1]["status"])
        result = self.attempt()
        self.assertEqual("unresolved_attempt", result["repair"]["code"])
        self.assertEqual([], self.models.calls)
        self.assertEqual([], self.api.writes)

    def test_same_revision_and_attempt_limit_hold_without_new_work(self):
        self.models.edits = [{"path": ".github/workflows/ci.yml", "content": "x"}]
        self.assertEqual("edit_policy", self.attempt()["repair"]["code"])
        calls = len(self.models.calls)
        self.assertEqual("already_attempted", self.attempt()["repair"]["code"])
        self.assertEqual(calls, len(self.models.calls))
        record = self.store.load(REPO, 7)
        record["attempts"][0]["original_head_sha"] = "0" * 40
        self.store.save(record)
        lane = self.lane(max_attempts=1)
        self.assertEqual("attempt_limit", self.attempt(lane)["repair"]["code"])

    def test_scan_budget_defers_additional_repairs(self):
        lane = self.lane(dry_run=True)
        lane.remaining = 0
        self.assertEqual("wait", self.attempt(lane)["action"])

    def test_reviewer_disagreement_or_failure_holds_before_any_write(self):
        for verdict, code in (
            ({"decision": "hold"}, "review_declined"),
            ({"regression_test": False}, "review_declined"),
            ({"findings": ["weakens validation"]}, "review_declined"),
            ({"evidence_sha256": "0" * 64}, "reviewer_failed"),
            ({"fail": True}, "reviewer_failed"),
        ):
            with self.subTest(verdict):
                self.store.root.joinpath(self.store.name(REPO, 7)).unlink(
                    missing_ok=True
                )
                self.models.verdicts = {repair.REVIEW_MODELS[2]: verdict}
                self.assertEqual(code, self.attempt()["repair"]["code"])
                self.assertEqual([], self.api.writes)
                self.assertEqual([], self.codespace.commands)

    def test_author_hold_or_invalid_output_holds(self):
        with mock.patch.object(
            dependency_review, "run_tool_free", return_value="not json"
        ):
            self.assertEqual("author_failed", self.attempt()["repair"]["code"])
        self.assertEqual([], self.api.writes)

    def test_failed_checks_in_the_codespace_never_update_the_branch(self):
        settings = copy.deepcopy(SETTINGS["repositories"])
        settings[REPO]["commands"] = ["echo DEPENDABOT-REPAIR-DONE; exit 3"]
        result = self.attempt(self.lane(repositories=settings))
        self.assertEqual("checks_failed", result["repair"]["code"])
        self.assertIn("| DEPENDABOT-REPAIR-DONE", result["repair"]["detail"])
        self.assertFalse(any(write[0] == "PATCH" for write in self.api.writes))
        self.assertEqual("delete", self.codespace.commands[-1][1])
        self.assertEqual("held", self.attempts()[-1]["status"])

    def test_checks_run_without_the_codespace_token(self):
        settings = copy.deepcopy(SETTINGS["repositories"])
        settings[REPO]["commands"] = ['test -z "${GITHUB_TOKEN:-}"', "git status"]
        self.codespace.env["GITHUB_TOKEN"] = "secret"
        result = self.attempt(self.lane(repositories=settings))
        self.assertEqual("repaired", result["action"])

    def test_lost_codespace_creation_response_is_recovered_and_deleted(self):
        self.codespace.lose_create_response = True
        self.assertEqual("repaired", self.attempt()["action"])
        self.assertEqual(
            ["codespace", "delete", "--codespace", "cs-repair", "--force"],
            self.codespace.commands[-1],
        )

    def test_pr_changes_before_publication_hold_without_a_branch_write(self):
        self.assertEqual(
            "pr_changed", self.attempt(recheck=lambda current: False)["repair"]["code"]
        )
        self.assertFalse(any(write[0] == "PATCH" for write in self.api.writes))

    def test_lost_branch_update_response_is_never_retried(self):
        self.api.patch_error = AutomationError("PATCH failed: timeout")
        result = self.attempt()
        self.assertEqual("publish_unknown", result["repair"]["code"])
        self.assertEqual("publishing", self.attempts()[-1]["status"])
        self.assertEqual(1, sum(write[0] == "PATCH" for write in self.api.writes))
        writes = len(self.api.writes)
        self.assertEqual("unresolved_attempt", self.attempt()["repair"]["code"])
        self.assertEqual(writes, len(self.api.writes))

    def test_receipt_binds_the_exact_published_commit(self):
        result = self.attempt()
        pr = copy.deepcopy(self.api.pr)
        receipt = repair.trusted_receipt(self.api, self.store, REPO, pr)
        self.assertEqual(
            {
                "head_sha": result["repair"]["candidate_sha"],
                "base_sha": self.api.base,
                "original_head_sha": self.api.head,
                "paths": ["src/app.py", "tests/test_app.py"],
            },
            receipt,
        )
        record = self.store.load(REPO, 7)
        record["attempts"][-1]["tree_sha"] = "0" * 40
        self.store.save(record)
        self.assertIsNone(repair.trusted_receipt(self.api, self.store, REPO, pr))
        ordinary = {**pr, "head": {**pr["head"], "sha": self.api.head}}
        self.assertIsNone(repair.trusted_receipt(self.api, self.store, REPO, ordinary))

    def test_failing_repaired_head_gets_a_bounded_second_attempt(self):
        first = self.attempt()["repair"]["candidate_sha"]
        self.api.checks = [self.api.check(2, "test", "failure")]
        self.models.edits = [
            {"path": "src/app.py", "content": FIXED + "\n"},
            {"path": "tests/test_app.py", "content": ADDED_TEST + "\n# more\n"},
        ]
        second = self.attempt()
        self.assertEqual("repaired", second["action"])
        self.assertEqual([first], self.api.writes[-2][2]["parents"])
        self.assertEqual(
            ["src/app.py", "tests/test_app.py"], self.attempts()[-1]["paths"]
        )
        self.api.checks = [self.api.check(3, "test", "failure")]
        self.assertEqual("attempt_limit", self.attempt()["repair"]["code"])


class EditPolicyTests(unittest.TestCase):
    FILES = (
        {"path": "src/app.py", "mode": "100644", "content": PRODUCTION},
        {"path": "tests/test_app.py", "mode": "100644", "content": TEST},
    )
    PATHS = types.MappingProxyType(
        {
            "src": "tree",
            "src/app.py": "blob",
            "tests": "tree",
            "tests/test_app.py": "blob",
            "README.md": "blob",
        }
    )

    def validate(self, *edits):
        return repair.validate_edits(
            [{"path": path, "content": content} for path, content in edits],
            self.FILES,
            self.PATHS,
            {"requirements.txt"},
        )

    def test_production_fix_with_appended_regression_test_is_accepted(self):
        result = self.validate(("src/app.py", FIXED), ("tests/test_app.py", ADDED_TEST))
        self.assertEqual(["modify", "modify"], [item["kind"] for item in result])
        created = self.validate(
            ("src/app.py", FIXED), ("tests/test_new.py", "def test_x():\n    pass\n")
        )
        self.assertEqual("create", created[1]["kind"])

    def test_policy_rejects_weakening_or_unscoped_edits(self):
        cases = {
            "workflow": [("src/app.py", FIXED), (".github/workflows/ci.yml", "x")],
            "lockfile": [
                ("src/app.py", FIXED),
                ("tests/test_app.py", ADDED_TEST),
                ("poetry.lock", "x"),
            ],
            "manifest": [("src/app.py", FIXED), ("requirements.txt", "lib==1\n")],
            "conftest": [("src/app.py", FIXED), ("tests/conftest.py", "x")],
            "test config": [("src/app.py", FIXED), ("pytest.ini", "x")],
            "rewritten test": [
                ("src/app.py", FIXED),
                ("tests/test_app.py", "def test_x():\n    pass\n"),
            ],
            "test only": [("tests/test_app.py", ADDED_TEST)],
            "production only": [("src/app.py", FIXED)],
            "unsupplied file": [("README.md", "x"), ("tests/test_app.py", ADDED_TEST)],
            "new production file": [
                ("src/other.py", "x"),
                ("tests/test_app.py", ADDED_TEST),
            ],
            "traversal": [("src/../x.py", "x"), ("tests/test_app.py", ADDED_TEST)],
            "file as directory": [("README.md/test_x.py", "x"), ("src/app.py", FIXED)],
            "duplicate": [
                ("src/app.py", FIXED),
                ("src/app.py", FIXED),
                ("tests/test_app.py", ADDED_TEST),
            ],
            "no change": [
                ("src/app.py", PRODUCTION),
                ("tests/test_app.py", ADDED_TEST),
            ],
            "noqa": [
                ("src/app.py", FIXED + "x = 1  # noqa\n"),
                ("tests/test_app.py", ADDED_TEST),
            ],
            "type ignore": [
                ("src/app.py", FIXED + "y = 2  # type: ignore\n"),
                ("tests/test_app.py", ADDED_TEST),
            ],
            "skip": [
                ("src/app.py", FIXED),
                ("tests/test_app.py", TEST + "@unittest.skip('x')\n"),
            ],
            "pytest skip": [
                ("src/app.py", FIXED),
                ("tests/test_app.py", TEST + "pytestmark = pytest.mark.skip\n"),
            ],
            "oversize": [
                ("src/app.py", "x" * (repair.MAX_EDIT_BYTES + 1)),
                ("tests/test_app.py", ADDED_TEST),
            ],
        }
        for name, edits in cases.items():
            with self.subTest(name), self.assertRaises(repair.RepairHold) as caught:
                self.validate(*edits)
            self.assertEqual("edit_policy", caught.exception.code)


class SettingsTests(unittest.TestCase):
    def test_absent_settings_keep_repair_off(self):
        self.assertFalse(repair.parse_settings(None)["enabled"])

    def test_invalid_settings_fail_closed(self):
        target = {"machine": "basicLinux32gb", "commands": ["make test"]}
        for value in (
            [],
            {"enabled": "true"},
            {"unknown": 1},
            {"max_attempts": 3},
            {"max_per_scan": 0},
            {"repositories": {"bad name": target}},
            {"repositories": {REPO: {"machine": "m"}}},
            {"repositories": {REPO: {**target, "commands": []}}},
            {"repositories": {REPO: {**target, "commands": ["a\nb"]}}},
            {"repositories": {REPO: {**target, "commands": ["x"] * 9}}},
            {"repositories": {REPO: {**target, "token": "x"}}},
            {"repositories": {REPO: {**target, "devcontainer_path": "../x"}}},
        ):
            with self.subTest(value), self.assertRaises(AutomationError):
                repair.parse_settings(value)


class CheckParserTests(unittest.TestCase):
    def test_only_complete_marker_sequences_for_the_candidate_tree_pass(self):
        tree = "a" * 40
        good = f"DEPENDABOT-REPAIR-TREE {tree}\nDEPENDABOT-REPAIR-CHECK 0 0\nDEPENDABOT-REPAIR-DONE\n"
        self.assertEqual(tree, repair.parse_checks(good, tree, ["x"])["tree_sha"])
        for output, code in (
            (good.replace(tree, "b" * 40), "codespace_unavailable"),
            (good.replace("CHECK 0 0", "CHECK 0 1"), "checks_failed"),
            (good.replace("DEPENDABOT-REPAIR-DONE\n", ""), "checks_failed"),
            (good, "checks_failed"),
        ):
            commands = ["x", "y"] if output == good else ["x"]
            with self.subTest(output), self.assertRaises(repair.RepairHold) as caught:
                repair.parse_checks(output, tree, commands)
            self.assertEqual(code, caught.exception.code)


if __name__ == "__main__":
    unittest.main()
