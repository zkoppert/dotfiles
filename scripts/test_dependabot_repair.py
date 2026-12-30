"""Repair lane isolation, ordering, restart safety, and receipt binding."""

import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dependabot_repair as repair
import dependabot_strict as strict
import dependabot_uvlock as uvlock
import dependabot_wheels as wheels
import dependency_review
import repo_guards
import test_dependabot_uvlock as uvtests
from dependabot_api import AutomationError
from test_dependabot_wheels import PIP, LocalFeed, make_wheel
from test_dependency_sources import ENV, GitAPI

REPO = "owner/repo"
BRANCH = "dependabot/pip/lib-2"
IMAGE = "registry.example/python@sha256:" + "a" * 64
PRODUCTION = "def run(lib):\n    return lib.old()\n"
FIXED = "def run(lib):\n    return lib.new()\n"
PREAMBLE = (
    "import os\nimport sys\nimport unittest\n\n"
    "sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))\n"
    "import app\n\n\n"
)
TEST = PREAMBLE + (
    "class AppTest(unittest.TestCase):\n"
    "    def test_run_is_callable(self):\n"
    "        self.assertTrue(callable(app.run))\n"
)
# lib 2 keeps old() but changed its meaning, so only the fix returns 2.
ADDED_TEST = PREAMBLE + (
    "class NewLib:\n    def old(self):\n        return 1\n\n"
    "    def new(self):\n        return 2\n\n\n"
    "class RepairTest(unittest.TestCase):\n"
    "    def test_run_uses_the_new_library_api(self):\n"
    "        self.assertEqual(2, app.run(NewLib()))\n"
)
LOG = 'File "src/app.py", line 2, in run\nAttributeError: old\n'
# The synthetic repository's own offline runner: unittest with a JUnit report.
# Like pytest, an exception raised inside a test body is reported as a failure.
JUNIT_RUNNER = """import importlib.util, os, sys, unittest
from xml.sax.saxutils import quoteattr

report, paths = sys.argv[1], sys.argv[2:]
suite = unittest.TestSuite()
for path in paths:
    spec = importlib.util.spec_from_file_location(os.path.basename(path)[:-3], path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(module))


class Result(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.cases = []

    def addSuccess(self, test):
        self.cases.append((test, "", ""))

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.cases.append((test, "failure", f"{err[0].__name__}: {err[1]}"))

    def addError(self, test, err):
        super().addError(test, err)
        self.cases.append((test, "failure", f"{err[0].__name__}: {err[1]}"))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.cases.append((test, "skipped", reason))


result = Result()
suite.run(result)
with open(report, "w") as handle:
    handle.write("<testsuite>")
    for test, outcome, text in result.cases:
        handle.write(
            f"<testcase classname={quoteattr(type(test).__name__)} "
            f"name={quoteattr(test._testMethodName)}>"
        )
        if outcome:
            handle.write(f"<{outcome} message={quoteattr(text[:300])}/>")
        handle.write("</testcase>")
    handle.write("</testsuite>")
sys.exit(0 if result.wasSuccessful() else 1)
"""
TARGET = {
    "machine": "basicLinux32gb",
    "image": IMAGE,
    "commands": ["python3 -m unittest discover -s tests"],
    "regression": "python3 tools/junit.py {report} {tests}",
    "checkout": "/operator/checkout",
}
SETTINGS = {"enabled": True, "max_per_scan": 1, "repositories": {REPO: TARGET}}
REAL_DOCKER_IMAGE = os.environ.get("DEPENDABOT_REPAIR_DOCKER_IMAGE")

# A strict stand-in for the docker CLI: it rejects flags the real lane must not
# need, records every invocation, and emulates read-only bind mounts.
FAKE_DOCKER = """\
import json, os, shlex, shutil, subprocess, sys, tempfile
args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[:1] in (["info"], ["pull"]):
    sys.exit(1 if os.environ.get("FAKE_DOCKER_MISSING") else 0)
if args[:1] != ["run"]:
    sys.exit(125)
flags = {"--pull", "--network", "--cap-drop", "--security-opt", "--pids-limit",
    "--memory", "--user", "--tmpfs", "--env", "--workdir", "--volume", "--entrypoint"}
index, env, mounts, workdir = 1, {}, {}, None
while args[index].startswith("--"):
    flag = args[index]
    if flag in ("--rm", "--read-only"):
        index += 1
        continue
    if flag not in flags:
        sys.exit(125)
    value = args[index + 1]
    index += 2
    if flag == "--env":
        key, _, item = value.partition("=")
        env[key] = item
    elif flag == "--volume":
        source, target, mode = value.rsplit(":", 2)
        mounts[target] = (source, mode)
    elif flag == "--workdir":
        workdir = value
if args[index + 1] != "-c":
    sys.exit(125)
read_only = [source for source, mode in mounts.values() if mode == "ro"]
if not os.environ.get("FAKE_DOCKER_WRITABLE"):
    for source in read_only:
        subprocess.run(["chmod", "-R", "a-w", source], check=True)
env.update(PATH=os.environ["PATH"], HOME=os.environ["FAKE_DOCKER_HOME"])
if "/report" in mounts:
    env["REPORT"] = env["REPORT"].replace("/report", mounts["/report"][0], 1)
command = args[index + 2]
# Emulate the container's private /tmp and the bundle mount by path rewriting.
scratch = tempfile.mkdtemp()
if "/packages" in mounts:
    command = command.replace("/tmp/", shlex.quote(scratch) + "/").replace(
        "/packages", shlex.quote(mounts["/packages"][0])
    )
    env["PYTHONPATH"] = env["PYTHONPATH"].replace("/tmp/", scratch + "/")
try:
    status = subprocess.run(
        ["sh", "-c", command], cwd=mounts[workdir][0], env=env
    ).returncode
finally:
    shutil.rmtree(scratch)
    for source in read_only:
        subprocess.run(["chmod", "-R", "u+w", source], check=True)
sys.exit(status)
"""


# Treehouse's lease contract: a detached slot from the base, returned by identity,
# and `status --json` listing slots with their lease identity.
FAKE_TREEHOUSE = """#!/bin/sh
set -e
echo "$*" >> "$FAKE_TREEHOUSE_LOG"
path="$FAKE_TREEHOUSE_ROOT/slot"
if [ "$1" = get ]; then
  [ -z "$FAKE_TREEHOUSE_FAIL" ] || exit 1
  git fetch --quiet origin "$6" >/dev/null 2>&1
  git worktree add --quiet --detach "$path" "origin/$6" >/dev/null 2>&1
  printf %s "$4" > "$FAKE_TREEHOUSE_ROOT/holder"
  [ -z "$FAKE_TREEHOUSE_LOSE" ] || exit 1
  printf '{"path":"%s","lease_id":"L1","lease_holder":"%s","base_branch":"%s"}' \\
    "$path" "$4" "$6"
  exit 0
fi
if [ "$1" = status ]; then
  if [ -e "$FAKE_TREEHOUSE_ROOT/holder" ]; then
    printf '[{"name":"slot","path":"%s","status":"leased","lease_id":"L1",' "$path"
    printf '"lease_holder":"%s"}]' "$(cat "$FAKE_TREEHOUSE_ROOT/holder")"
  else
    printf '[]'
  fi
  exit 0
fi
[ "$1" = return ] && [ "$3" = L1 ] && [ ! -e "$FAKE_TREEHOUSE_ROOT/keep" ] &&
  git -C "$6" worktree remove "$6" && rm -f "$FAKE_TREEHOUSE_ROOT/holder"
"""
# ssh's contract for Git: the last argument is "git-upload-pack 'owner/repo'".
FAKE_SSH = """#!/bin/sh
for last; do :; done
exec git "$(echo "${last%% *}" | sed 's/^git-//')" "$FAKE_REMOTE"
"""
PRE_PUSH = """#!/bin/sh
cat >> "$FAKE_HOOK_LOG"
[ ! -e "$FAKE_HOOK_MOVE" ] || git --git-dir="$FAKE_REMOTE" update-ref \\
  "refs/heads/$FAKE_BRANCH" "$(cat "$FAKE_HOOK_MOVE")"
[ ! -e "$FAKE_HOOK_REFUSE" ]
"""
DESCRIPTION = "Bumps lib from 1 to 2."
# A stand-in with test-quality's JSON contract that reports an error.
FAILING_CHECKER = (
    ".copilot/skills/test-quality/check.py",
    (
        b"import json, sys\n"
        b'print(json.dumps({"status": "failed", "error_count": 1, "findings": []}))\n'
        b"sys.exit(1)\n"
    ),
)


class RepairAPI(GitAPI):
    """Serve the GitHub API shapes used by the lane from a real Git repository."""

    def __init__(self, directory, files=None, updates=None):
        super().__init__(directory)
        self.git("init", "--quiet")
        self.git("config", "uploadpack.allowReachableSHA1InWant", "true")
        files = files or {
            "src/app.py": PRODUCTION.encode(),
            "tests/test_app.py": TEST.encode(),
            "tools/junit.py": JUNIT_RUNNER.encode(),
            "requirements.txt": b"lib==1\n",
        }
        self.base = self.commit(files)
        updates = updates or {"requirements.txt": b"lib==2\n"}
        self.head = self.commit({**files, **updates}, self.base)
        self.git("update-ref", "refs/heads/main", self.base)
        self.git("update-ref", f"refs/heads/{BRANCH}", self.head)
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.pr = {
            "number": 7,
            "state": "open",
            "draft": False,
            "title": "Bump lib from 1 to 2",
            "body": DESCRIPTION,
            "head": {"sha": self.head, "ref": BRANCH, "repo": {"full_name": REPO}},
            "base": {"sha": self.base, "ref": "main"},
        }
        self.authors = {self.head: repair.BOT}
        self.checks = [
            self.check(1, "test", "failure"),
            self.check(2, "lint", "success"),
        ]
        self.statuses = [
            {"context": "external", "state": "success", "creator": {"id": 9}}
        ]
        self.workflow = ".github/workflows/ci.yml"
        self.writes = []

    def tip(self):
        return self.git("rev-parse", f"refs/heads/{BRANCH}").decode().strip()

    def move(self, sha):
        self.git("update-ref", f"refs/heads/{BRANCH}", sha)

    def current(self):
        """The PR as GitHub reports it: its head is whatever the branch holds."""
        pr = copy.deepcopy(self.pr)
        pr["head"]["sha"] = self.tip()
        return pr

    def check(self, identifier, name, conclusion, slug="github-actions", head=None):
        return {
            "id": identifier,
            "name": name,
            "head_sha": head or (self.tip() if hasattr(self, "pr") else self.head),
            "status": "completed",
            "conclusion": conclusion,
            "app": {"slug": slug},
            "check_suite": {"id": 100 + identifier},
        }

    def pages(self, path, expression="."):
        if "/check-runs?" in path:
            return copy.deepcopy(self.checks)
        if path.endswith("/statuses"):
            return copy.deepcopy(self.statuses)
        if "/actions/runs?head_sha=" in path:
            head = path.rsplit("=", 1)[1]
            return [
                {
                    "check_suite_id": check["check_suite"]["id"],
                    "path": self.workflow,
                    "head_sha": head,
                }
                for check in self.checks
                if check["app"]["slug"] == "github-actions"
                and check["head_sha"] == head
            ]
        raise AssertionError(path)

    def failed_job_log(self, repo, job):
        return LOG

    def request(self, method, path, payload=None, expression="."):
        root = f"/repos/{REPO}"
        if method == "GET" and path == f"{root}/pulls/7":
            return self.current()
        if method == "GET" and path == f"{root}/branches/main":
            sha = self.git("rev-parse", "refs/heads/main").decode().strip()
            return {"name": "main", "commit": {"sha": sha}}
        if method == "GET" and path == "/user":
            return {"id": 5, "login": "octo", "name": "Octo Cat"}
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
            listing = self.git("ls-tree", "-r", "-t", "-z", "-l", sha)
            for record in listing.split(b"\0")[:-1]:
                meta, name = record.decode().split("\t", 1)
                mode, kind, object_sha, size = meta.split()
                entry = {"path": name, "mode": mode, "type": kind, "sha": object_sha}
                if kind == "blob":
                    entry["size"] = int(size)
                entries.append(entry)
            tree = self.git("rev-parse", f"{sha}^{{tree}}").decode().strip()
            return {"sha": tree, "tree": entries, "truncated": False}
        if method == "GET" and "/git/commits/" in path:
            value = super().request(method, path)
            body = self.git("cat-file", "commit", value["sha"]).decode()
            return {**value, "message": body.split("\n\n", 1)[1]}
        if method == "GET":
            return super().request(method, path, payload, expression)
        # The lane publishes only through git push, never through API writes.
        self.writes.append((method, path, copy.deepcopy(payload)))
        raise AssertionError((method, path))


class LocalCodespace(repair.Codespace):
    """Emulate gh codespace with a clone of the base branch and real bash."""

    def __init__(self, api, root, store):
        super().__init__(gh="gh")
        self.api = api
        self.root = root
        self.store = store
        self.commands = []
        self.ledgers = []
        self.lose_create_response = False
        self.list_fails = False
        self.delete_status = 0
        self.ssh_status = None
        self.after_ssh = None
        self.scripts = []
        self.outputs = []
        self.view = {"repository": REPO, "prebuild": False, "devcontainerPath": ""}
        self.hidden = False
        self.after_create = None
        temp = Path(root).parent
        bin_directory = temp / "codespace-bin"
        bin_directory.mkdir(exist_ok=True)
        if not REAL_DOCKER_IMAGE:
            script = bin_directory / "docker.py"
            script.write_text(FAKE_DOCKER)
            # A "#!" line cannot hold an interpreter path that contains a space.
            interpreter = shlex.quote(sys.executable)
            (bin_directory / "docker").write_text(
                f'#!/bin/sh\nexec {interpreter} {shlex.quote(str(script))} "$@"\n'
            )
            (bin_directory / "docker").chmod(0o755)
        for name in ("container-home", "codespace-home", "work"):
            (temp / name).mkdir(exist_ok=True)
        (temp / "codespace-gitconfig").write_text("")
        self.work = str(temp / "work")
        self.docker_log = temp / "docker.jsonl"
        # No private profile assignment exists here, so pr-marker resolves strict.
        self.env = {
            **ENV,
            "PATH": f"{bin_directory}:{os.environ['PATH']}",
            "HOME": str(temp / "codespace-home"),
            "GIT_CONFIG_GLOBAL": str(temp / "codespace-gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "FAKE_DOCKER_LOG": str(self.docker_log),
            "FAKE_DOCKER_HOME": str(temp / "container-home"),
            "GITHUB_TOKEN": "codespace-token",
        }

    def workspace(self):
        return Path(self.root) / "repo"

    def run(self, command, timeout, input=None):
        self.commands.append(command)
        if command[:2] == ["codespace", "create"]:
            # The cleanup obligation must already be durable.
            self.ledgers.append(
                [
                    attempt.get("codespace", {}).get("state")
                    for attempt in self.store.load(REPO, 7)["attempts"]
                ]
            )
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--branch",
                    command[command.index("--branch") + 1],
                    f"file://{self.api.directory}",
                    str(self.workspace()),
                ],
                check=True,
                env=self.env,
            )
            if self.after_create:
                self.after_create()
            if self.lose_create_response:
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0, "cs-repair\n", "")
        if command[:2] == ["codespace", "list"]:
            if self.list_fails:
                return subprocess.CompletedProcess(command, 1, "", "HTTP 502")
            listed = (
                [{"name": "cs-repair", "displayName": self.display()}]
                if self.workspace().exists() and not self.hidden
                else []
            )
            return subprocess.CompletedProcess(command, 0, json.dumps(listed), "")
        if command[:2] == ["codespace", "view"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(self.view), "")
        if command[:2] == ["codespace", "ssh"]:
            self.scripts.append(input)
            result = subprocess.run(
                ["bash", "-s"],
                input=input,
                capture_output=True,
                text=True,
                env=self.env,
                check=False,
            )
            if self.after_ssh:
                self.after_ssh()
            status = result.returncode if self.ssh_status is None else self.ssh_status
            self.outputs.append(result.stdout + result.stderr)
            return subprocess.CompletedProcess(command, status, result.stdout, "")
        if command[:2] == ["codespace", "delete"]:
            if self.delete_status:
                return subprocess.CompletedProcess(command, self.delete_status, "", "")
            shutil.rmtree(self.workspace())
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(command)

    def display(self):
        create = next(
            item for item in self.commands if item[:2] == ["codespace", "create"]
        )
        return create[create.index("--display-name") + 1]

    def docker_runs(self):
        if not self.docker_log.exists():
            return []
        calls = [json.loads(line) for line in self.docker_log.read_text().splitlines()]
        return [call for call in calls if call[:1] == ["run"]]


def security_verdict(*args, **kwargs):
    return {
        "decision": "execute",
        "summary": "ok",
        "evidence": {
            "repository": REPO,
            "consumer_patches": [{"path": "requirements.txt"}],
            "dependencies": [{"ecosystem": "pip", "manifest": "requirements.txt"}],
        },
    }


STAGES = {
    "plan": (
        repair.REVIEW_POLICY,
        ("dependency_caused", "regression_test", "safeguards_unchanged"),
    ),
    "code": (
        strict.CODE_POLICY,
        ("regression_test", "test_quality", "safeguards_unchanged"),
    ),
    "description": (strict.DESCRIPTION_POLICY, ("accurate",)),
}


class Models:
    """Fake the tool-free CLI boundary; responses bind to the real prompt hash."""

    def __init__(self, edits=None, verdicts=None):
        self.calls = []
        self.edits = edits
        self.verdicts = verdicts or {}
        self.during_author = None

    def __call__(self, prompt, model):
        self.calls.append((model, prompt))
        digest = re.search(r"Evidence hash: ([0-9a-f]{64})", prompt).group(1)
        if prompt.startswith(repair.AUTHOR_POLICY):
            if self.during_author:
                self.during_author()
            edits = self.edits or [
                {"path": "src/app.py", "content": FIXED},
                {"path": "tests/test_app_repair.py", "content": ADDED_TEST},
            ]
            return json.dumps(
                {
                    "decision": "repair",
                    "evidence_sha256": digest,
                    "cause": "lib 2 removed old()",
                    "edits": edits,
                }
            )
        stage, flags = next(
            (stage, flags)
            for stage, (policy, flags) in STAGES.items()
            if prompt.startswith(policy)
        )
        verdict = {
            "decision": "approve",
            "evidence_sha256": digest,
            "summary": "ok",
            "findings": [],
            **dict.fromkeys(flags, True),
        }
        verdict.update(self.verdicts.get(model, {}))
        verdict.update(self.verdicts.get((stage, model), {}))
        if verdict.get("fail"):
            raise dependency_review.ReviewBlocked("source reviewer failed: x")
        return json.dumps(verdict)


class LaneHarness(unittest.TestCase):
    """A real Git remote, Codespace emulation, operator checkout, and fake models."""

    def make_api(self, directory):
        return RepairAPI(directory)

    def setUp(self):
        # CI's temporary path has no space, so this name catches unquoted paths.
        directory = tempfile.TemporaryDirectory(prefix="with space ")
        self.addCleanup(directory.cleanup)
        self.root = root = Path(directory.name)
        (root / "git").mkdir()
        (root / "codespace").mkdir()
        self.api = self.make_api(str(root / "git"))
        self.store = repair.Store(root / "state")
        self.codespace = LocalCodespace(self.api, str(root / "codespace"), self.store)
        self.registry = root / "registry"
        self.models = Models()
        self.guards = root / "repo-guards.yaml"
        self.write_profile(f"version: 1\nrepositories:\n  {REPO}: standard\n")
        self.security = mock.Mock(side_effect=security_verdict)
        self.publisher = self.operator_checkout(root)
        patches = [
            mock.patch.object(dependency_review, "run_tool_free", self.models),
            mock.patch.object(dependency_review, "security_gate", self.security),
            mock.patch.object(repo_guards, "config_path", return_value=self.guards),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def operator_checkout(self, root):
        """A local clone whose real pre-push hook sees every publication."""
        bin_directory = root / "operator-bin"
        hooks = root / "operator-hooks"
        for directory in (bin_directory, hooks, root / "leases"):
            directory.mkdir()
        (bin_directory / "treehouse").write_text(FAKE_TREEHOUSE)
        (bin_directory / "fake-ssh").write_text(FAKE_SSH)
        (hooks / "pre-push").write_text(PRE_PUSH)
        for item in (
            bin_directory / "treehouse",
            bin_directory / "fake-ssh",
            hooks / "pre-push",
        ):
            item.chmod(0o755)
        gitconfig = root / "operator-gitconfig"
        # The remote is the real GitHub address; only the transport is local.
        # Git runs sshCommand through a shell, but reads hooksPath as a plain path.
        gitconfig.write_text(
            f"[core]\n\thooksPath = {hooks}\n"
            f"\tsshCommand = {shlex.quote(str(bin_directory / 'fake-ssh'))}\n"
        )
        self.gitconfig = gitconfig
        self.hook_log = root / "pre-push.log"
        self.hook_refuse = root / "refuse-push"
        self.hook_move = root / "move-branch"
        self.treehouse_log = root / "treehouse.log"
        self.operator_env = {
            **ENV,
            "PATH": f"{bin_directory}:{os.environ['PATH']}",
            "HOME": str(root),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "FAKE_HOOK_LOG": str(self.hook_log),
            "FAKE_HOOK_REFUSE": str(self.hook_refuse),
            "FAKE_HOOK_MOVE": str(self.hook_move),
            "FAKE_REMOTE": os.path.join(self.api.directory, ".git"),
            "FAKE_BRANCH": BRANCH,
            "FAKE_TREEHOUSE_LOG": str(self.treehouse_log),
            "FAKE_TREEHOUSE_ROOT": str(root / "leases"),
        }
        self.checkout = root / "checkout"
        subprocess.run(
            ["git", "clone", "--quiet", f"git@github.com:{REPO}.git", self.checkout],
            check=True,
            env=self.operator_env,
        )
        return strict.Publisher(self.operator_env)

    def write_profile(self, text):
        self.guards.write_text(text)
        self.guards.chmod(0o600)

    def lane(self, dry_run=False, downloader=None, **target):
        settings = copy.deepcopy(SETTINGS)
        settings["repositories"][REPO].update(checkout=str(self.checkout), **target)
        if REAL_DOCKER_IMAGE:
            settings["repositories"][REPO]["image"] = REAL_DOCKER_IMAGE
        return repair.Lane(
            repair.parse_settings(settings),
            dry_run,
            self.store,
            self.codespace,
            self.registry,
            self.publisher,
            downloader,
        )

    def attempt(self, lane=None, recheck=lambda current: True):
        lane = lane or self.lane()
        return lane.attempt(self.api, REPO, self.api.current(), recheck)

    def attempts(self):
        return self.store.load(REPO, 7)["attempts"]

    def assertHeld(self, code, update):
        self.assertEqual("hold", update["action"], update)
        self.assertEqual(code, update["repair"]["code"], update)

    def assertUnpublished(self):
        self.assertEqual(self.api.head, self.api.tip())
        self.assertFalse(self.hook_log.exists())

    def pushes(self):
        """Ref updates the real pre-push hook saw, one line per attempted push."""
        if not self.hook_log.exists():
            return []
        return self.hook_log.read_text().splitlines()


class LaneTests(LaneHarness):
    def test_strict_repair_runs_every_gate_then_pushes_once_through_hooks(self):
        update = self.attempt()

        self.assertEqual("repaired", update["action"], update)
        candidate = self.api.tip()
        self.assertEqual(candidate, update["repair"]["candidate_sha"])
        [line] = self.pushes()
        self.assertEqual(
            f"{candidate} refs/heads/{BRANCH} {self.api.head}".split(),
            line.split()[1:],
        )
        self.assertEqual(
            FIXED.encode(), self.api.git("show", f"{candidate}:src/app.py")
        )
        self.assertEqual(
            TEST.encode(), self.api.git("show", f"{candidate}:tests/test_app.py")
        )
        [attempt] = self.attempts()
        self.assertEqual("published", attempt["status"])
        self.assertEqual(1, attempt["prepared"]["probe_status"])
        self.assertEqual(
            ["src/app.py", "tests/test_app_repair.py"], sorted(attempt["blobs"])
        )
        message = self.api.git("cat-file", "commit", candidate).decode()
        self.assertIn("author Octo Cat <5+octo@users.noreply.github.com>", message)
        self.assertEqual(
            [
                f"Dependabot-Repair-Attempt: {attempt['id']}",
                "Signed-off-by: Octo Cat <5+octo@users.noreply.github.com>",
            ],
            message.rstrip().split("\n\n")[-1].splitlines(),
        )
        self.assertEqual("deleted", attempt["codespace"]["state"])
        self.assertEqual("returned", attempt["lease"]["state"])
        self.assertEqual([["creating"]], self.codespace.ledgers)
        # Real pr-marker files, each bound to the exact candidate commit.
        markers = attempt["gates"]["markers"]
        self.assertEqual(set(strict.KINDS), set(markers))
        pinned = f"<!-- reviewed-commit: {candidate} -->"
        for kind in ("code-review", "tests"):
            self.assertEqual(pinned, markers[kind]["content"].splitlines()[0])
        self.assertIn("RESULT: passed", markers["tests"]["content"])
        self.assertIn("# Demo: N/A", markers["demo"]["content"])
        self.assertIn("## Test quality", markers["code-review"]["content"])
        self.assertIn(
            "Original production code with the new tests: exit 1",
            attempt["gates"]["alternative_aid"],
        )
        # Three fresh reviewers per stage, none of them the author.
        stages = {}
        for model, prompt in self.models.calls[1:]:
            stage = next(k for k, (p, _) in STAGES.items() if prompt.startswith(p))
            stages.setdefault(stage, []).append(model)
        self.assertEqual(
            {stage: list(repair.REVIEW_MODELS) for stage in STAGES}, stages
        )
        self.assertNotIn(repair.AUTHOR_MODEL, repair.REVIEW_MODELS)
        self.assertEqual([], self.api.writes)

    def test_checks_run_in_locked_down_containers_without_codespace_credentials(self):
        self.attempt()

        runs = self.codespace.docker_runs()
        # Production-only baseline, checks, regression, and probe run before the
        # commit and again for run-tests.
        regression = 'python3 tools/junit.py "$REPORT" tests/test_app_repair.py'
        session = [*TARGET["commands"] * 2, regression, regression]
        self.assertEqual(session * 2, [call[-1] for call in runs])
        for call in runs:
            joined = " ".join(call)
            for flag in (
                "--read-only",
                "--cap-drop ALL",
                "--security-opt no-new-privileges",
                "--user 65534:65534",
                "--network none",
                "--pull never",
            ):
                self.assertIn(flag, joined)
            self.assertNotIn("GITHUB_TOKEN", joined)
            self.assertNotIn("docker.sock", joined)
            self.assertNotIn("--privileged", joined)
            volumes = [call[i + 1] for i, item in enumerate(call) if item == "--volume"]
            self.assertTrue(any(v.endswith(":/src:ro") for v in volumes), volumes)
            # Only the regression report directory is writable; the source never is.
            writable = [v for v in volumes if not v.endswith(":ro")]
            self.assertTrue(all(v.endswith(":/report:rw") for v in writable), volumes)
            self.assertEqual(IMAGE, call[call.index("--entrypoint") + 2])
        self.assertEqual(
            'python3 tools/junit.py "$REPORT" tests/test_app_repair.py', runs[-1][-1]
        )

    def test_check_that_rewrites_candidate_source_never_publishes(self):
        command = "printf 'different unreviewed content\\n' > src/app.py"
        # Read-only mounts make the write fail; the supervisor still sees a failure.
        self.assertHeld("checks_failed", self.attempt(self.lane(commands=[command])))
        self.assertUnpublished()

    def test_supervisor_detects_candidate_writes_even_when_mounts_are_writable(self):
        self.codespace.env["FAKE_DOCKER_WRITABLE"] = "1"
        command = "printf 'different unreviewed content\\n' > src/app.py"

        update = self.attempt(self.lane(commands=[command]))

        self.assertHeld("candidate_changed", update)
        self.assertUnpublished()

    def test_failed_codespace_session_with_complete_output_never_publishes(self):
        self.codespace.ssh_status = 42

        self.assertHeld("codespace_unavailable", self.attempt())
        self.assertUnpublished()

    def test_missing_docker_isolation_holds(self):
        self.codespace.env["FAKE_DOCKER_MISSING"] = "1"

        self.assertHeld("codespace_unavailable", self.attempt())
        self.assertUnpublished()
        self.assertEqual([], self.codespace.docker_runs())

    @unittest.skipIf(REAL_DOCKER_IMAGE, "the real Docker CLI replaces the fake")
    def test_fake_docker_starts_when_the_interpreter_path_has_a_space(self):
        interpreter = self.root / "virtual env" / "python"
        interpreter.parent.mkdir()
        interpreter.symlink_to(sys.executable)

        with mock.patch.object(sys, "executable", str(interpreter)):
            codespace = LocalCodespace(
                self.api, str(self.root / "codespace"), self.store
            )
        result = codespace.run(["codespace", "ssh"], timeout=30, input="docker info")

        self.assertEqual(0, result.returncode, codespace.outputs)

    def test_regression_test_that_passes_without_the_fix_never_publishes(self):
        trivial = PREAMBLE + (
            "class T(unittest.TestCase):\n"
            "    def test_true(self):\n        self.assertTrue(True)\n"
        )
        self.models.edits = [
            {"path": "src/app.py", "content": FIXED},
            {"path": "tests/test_app_repair.py", "content": trivial},
        ]

        update = self.attempt()

        self.assertHeld("regression_unproven", update)
        self.assertIn(
            "passed without the production change", update["repair"]["detail"]
        )
        self.assertUnpublished()

    def test_regression_failing_for_a_structural_reason_never_publishes(self):
        # Without the fix the test cannot even import what it exercises.
        production = FIXED + "\n\ndef new_api():\n    return 2\n"
        imported = (
            "class T(unittest.TestCase):\n"
            "    def test_new_api(self):\n"
            "        from app import new_api\n\n"
            "        self.assertEqual(2, new_api())\n"
        )
        cases = {
            "import error": (
                production,
                PREAMBLE + imported,
                "import, name, or collection error",
            ),
            "no report": (
                production,
                PREAMBLE + "from app import new_api\n\n\n" + imported,
                "wrote no JUnit report",
            ),
            "no testcase": (
                FIXED,
                PREAMBLE + "VALUE = 1\n",
                "no regression testcase ran",
            ),
        }
        for label, (production, test, detail) in cases.items():
            with self.subTest(label):
                self.models.edits = [
                    {"path": "src/app.py", "content": production},
                    {"path": "tests/test_app_repair.py", "content": test},
                ]
                with mock.patch.object(
                    self.store,
                    "load",
                    return_value={"repository": REPO, "number": 7, "attempts": []},
                ):
                    update = self.attempt()
                self.assertHeld("regression_unproven", update)
                self.assertIn(detail, update["repair"]["detail"])
                self.assertUnpublished()

    def test_new_test_patching_production_at_import_cannot_mask_a_broken_fix(self):
        # The production edit breaks the existing test; the new test file
        # repairs app.run at import time, so the full candidate run is green
        # and the probe still fails for the right reason.
        self.models.edits = [
            {
                "path": "src/app.py",
                "content": PRODUCTION + "\n\ndef run_v2(lib):\n    return lib.new()\n"
                "\n\nrun = None\n",
            },
            {
                "path": "tests/test_app_repair.py",
                "content": ADDED_TEST
                + "\n\napp.run = getattr(app, 'run_v2', app.run)\n",
            },
        ]
        update = self.attempt()

        self.assertHeld("checks_failed", update)
        self.assertIn("DEPENDABOT-REPAIR-BASELINE 0 1", update["repair"]["detail"])
        self.assertUnpublished()

    def test_reviewers_see_the_judged_regression_output(self):
        self.attempt()

        code = next(
            prompt
            for _, prompt in self.models.calls
            if prompt.startswith(strict.CODE_POLICY)
        )
        self.assertIn("RepairTest::test_run_uses_the_new_library_api", code)
        self.assertIn("AssertionError: 2 != 1", code)
        [attempt] = self.attempts()
        self.assertIn(
            "RepairTest::test_run_uses_the_new_library_api",
            attempt["prepared"]["regression_evidence"],
        )

    def test_failing_checks_never_publish(self):
        self.assertHeld("checks_failed", self.attempt(self.lane(commands=["exit 1"])))
        self.assertUnpublished()

    def test_dry_run_describes_repair_without_state_models_or_resources(self):
        update = self.attempt(self.lane(dry_run=True))

        self.assertTrue(update["repair"]["eligible"])
        self.assertEqual([], self.models.calls)
        self.assertEqual([], self.api.writes)
        self.assertEqual([], self.codespace.commands)
        self.assertFalse((self.root / "state").exists())

    def test_disabled_or_unconfigured_repair_returns_no_update(self):
        settings = {**copy.deepcopy(SETTINGS), "enabled": False}
        lane = repair.Lane(
            settings, False, self.store, self.codespace, self.registry, self.publisher
        )
        self.assertIsNone(self.attempt(lane))
        settings = {**copy.deepcopy(SETTINGS), "repositories": {}}
        lane = repair.Lane(
            settings, False, self.store, self.codespace, self.registry, self.publisher
        )
        self.assertIsNone(self.attempt(lane))
        self.assertEqual([], self.api.writes)

    def test_unsupported_ci_never_enters_repair(self):
        cases = {
            "pending": [{**self.api.checks[0], "status": "in_progress"}],
            "non-action failure": [self.api.check(1, "x", "failure", slug="ci")],
            "cancelled": [self.api.check(1, "test", "cancelled")],
            "none failing": [self.api.check(1, "test", "success")],
            "duplicate": [self.api.checks[0], self.api.check(3, "test", "success")],
        }
        for name, checks in cases.items():
            with self.subTest(name):
                self.api.checks = checks
                self.assertHeld("unsupported_ci", self.attempt())
        self.api.checks = [self.api.check(1, "test", "failure")]
        self.api.statuses = [{"context": "external", "state": "pending"}]
        self.assertHeld("unsupported_ci", self.attempt())
        self.assertEqual([], self.models.calls)
        self.assertEqual([], self.attempts())

    def test_branch_with_human_commits_holds_for_custody(self):
        self.api.authors = {}

        self.assertHeld("branch_custody", self.attempt())
        self.assertEqual([], self.attempts())

    def test_relaxed_profile_is_recorded_but_still_gets_every_strict_gate(self):
        self.write_profile(f"version: 1\nrepositories:\n  {REPO}: relaxed\n")

        self.assertEqual("repaired", self.attempt()["action"])
        [attempt] = self.attempts()
        self.assertEqual("relaxed", attempt["profile"])
        self.assertEqual(set(strict.KINDS), set(attempt["gates"]["markers"]))

    def test_any_failed_gate_review_holds_without_publication(self):
        for stage, code in (
            ("code", "review_declined"),
            ("description", "description_review"),
        ):
            with self.subTest(stage):
                self.setUp()
                self.models.verdicts = {
                    (stage, repair.REVIEW_MODELS[1]): {"decision": "hold"}
                }
                self.assertHeld(code, self.attempt())
                self.assertUnpublished()
                self.assertEqual("deleted", self.attempts()[0]["codespace"]["state"])

    def test_test_quality_failure_holds_before_markers(self):
        tools = [
            FAILING_CHECKER if name == FAILING_CHECKER[0] else (name, data)
            for name, data in strict.bundle()
        ]
        with mock.patch.object(strict, "bundle", return_value=tools):
            self.assertHeld("quality_failed", self.attempt())
        self.assertUnpublished()
        self.assertNotIn("gates", self.attempts()[0])

    def test_native_pipeline_custody_holds(self):
        config = self.registry / "abc" / "config"
        config.parent.mkdir(parents=True)
        config.write_text("[remote]\n\turl = https://github.com/Owner/Repo.git\n")
        self.assertHeld("native_custody", self.attempt())
        config.write_text("[remote]\n\turl = https://github.com/other/repo.git\n")
        self.assertIsNone(
            repair.native_custody(self.api, REPO, self.api.head, self.registry)
        )
        config.unlink()
        config.mkdir()
        self.assertHeld("native_custody", self.attempt())
        shutil.rmtree(self.registry)
        files = {
            "src/app.py": PRODUCTION.encode(),
            ".no-mistakes.yaml": b"x: 1\n",
        }
        (self.root / "managed").mkdir()
        api = RepairAPI(str(self.root / "managed"), files)
        self.assertEqual(
            "repository declares a native pipeline",
            repair.native_custody(api, REPO, api.head, self.registry),
        )
        self.assertEqual([], self.attempts())

    def test_one_attempt_per_pr_is_spent_before_work_and_never_repeated(self):
        self.models.verdicts = {repair.REVIEW_MODELS[1]: {"decision": "hold"}}
        self.assertHeld("review_declined", self.attempt())
        self.models.verdicts = {}
        calls = len(self.models.calls)

        self.assertHeld("already_attempted", self.attempt())
        self.assertEqual(calls, len(self.models.calls))
        [attempt] = self.attempts()
        self.assertEqual(
            ("held", "review_declined"), (attempt["status"], attempt["result"])
        )

    def test_crash_after_spending_the_attempt_holds_without_new_work(self):
        self.models.during_author = mock.Mock(side_effect=RuntimeError("crash"))
        with self.assertRaises(RuntimeError):
            self.attempt()
        self.models.during_author = None
        calls = len(self.models.calls)

        self.assertHeld("unresolved_attempt", self.attempt())
        self.assertEqual(calls, len(self.models.calls))
        self.assertEqual(["started"], [item["status"] for item in self.attempts()])
        self.assertEqual([], self.api.writes)

    def test_concurrent_workers_share_one_lock_and_one_attempt(self):
        other = repair.Lane(
            self.lane().settings,
            False,
            repair.Store(self.root / "state"),
            self.codespace,
            self.registry,
            self.publisher,
        )
        competing = []
        self.models.during_author = lambda: competing.append(self.attempt(other))

        self.assertEqual("repaired", self.attempt()["action"])
        self.assertEqual(
            [{"action": "wait", "reason": "another worker owns this PR's repair"}],
            competing,
        )
        self.assertEqual(1, len(self.pushes()))
        self.assertEqual(1, len(self.attempts()))

    def test_held_lock_makes_dry_run_and_real_run_safe(self):
        with self.store.lock(REPO, 7) as owned:
            self.assertTrue(owned)
            self.assertEqual("wait", self.attempt()["action"])
            self.assertTrue(self.attempt(self.lane(dry_run=True))["repair"]["eligible"])
        self.assertEqual([], self.attempts())
        self.assertEqual([], self.models.calls)

    def test_scan_budget_defers_additional_repairs(self):
        lane = self.lane()
        lane.remaining = 0

        self.assertEqual("wait", self.attempt(lane)["action"])
        self.assertEqual([], self.attempts())

    def test_reviewer_disagreement_or_failure_holds_before_any_write(self):
        for verdict, code in (
            ({"fail": True}, "reviewer_failed"),
            ({"findings": ["weakens a test"]}, "review_declined"),
            ({"regression_test": False}, "review_declined"),
            ({"extra": 1}, "reviewer_failed"),
        ):
            with self.subTest(verdict), mock.patch.object(
                self.store,
                "load",
                return_value={"repository": REPO, "number": 7, "attempts": []},
            ):
                self.models.verdicts = {repair.REVIEW_MODELS[2]: verdict}
                self.assertHeld(code, self.attempt())
        self.assertEqual([], self.api.writes)
        self.assertEqual([], self.codespace.commands)

    def test_pre_repair_security_gate_must_allow_execution(self):
        self.security.side_effect = lambda *a: {"decision": "hold", "summary": "bad"}
        self.assertHeld("dependency_review", self.attempt())
        self.security.side_effect = dependency_review.ReviewBlocked("incomplete")
        with mock.patch.object(
            self.store,
            "load",
            return_value={"repository": REPO, "number": 7, "attempts": []},
        ):
            self.assertHeld("dependency_evidence", self.attempt())
        self.assertEqual([], self.models.calls)
        self.assertEqual([], self.codespace.commands)

    def test_description_change_before_publication_holds(self):
        def edit():
            self.api.pr["body"] = DESCRIPTION + " Edited by a maintainer."

        self.codespace.after_ssh = edit
        self.assertHeld("pr_changed", self.attempt())
        self.assertUnpublished()

    def test_pr_or_failed_job_changes_before_publication_hold(self):
        def rerun():
            self.api.checks[0] = {**self.api.checks[0], "id": 99}

        self.codespace.after_ssh = rerun
        self.assertHeld("pr_changed", self.attempt())
        self.assertUnpublished()
        self.assertEqual("held", self.attempts()[0]["status"])

    def test_human_activity_recheck_before_publication_holds(self):
        self.assertHeld("pr_changed", self.attempt(recheck=lambda current: False))
        self.assertUnpublished()

    def test_lease_rejects_a_branch_that_moves_after_the_final_recheck(self):
        moved = self.api.commit({"x.py": b"x\n"}, self.api.head)
        self.hook_move.write_text(moved)

        self.assertHeld("publish_unknown", self.attempt())
        self.assertEqual(moved, self.api.tip())
        self.assertEqual("publishing", self.attempts()[0]["status"])
        self.hook_move.unlink()
        self.api.authors[moved] = repair.BOT
        self.api.checks = [self.api.check(9, "test", "failure")]

        self.attempt()
        self.assertEqual("diverged", self.attempts()[0]["status"])
        self.assertEqual(1, len(self.pushes()))

    def test_lost_push_result_is_recovered_without_retrying(self):
        push = self.publisher.push

        def lose_result(*args):
            push(*args)
            return False

        with mock.patch.object(self.publisher, "push", side_effect=lose_result):
            self.assertHeld("publish_unknown", self.attempt())
        [attempt] = self.attempts()
        self.assertEqual("publishing", attempt["status"])
        self.assertEqual(attempt["candidate_sha"], self.api.tip())
        self.api.checks = [self.api.check(9, "test", "failure")]

        self.assertHeld("already_attempted", self.attempt())
        self.assertEqual(1, len(self.pushes()))
        self.assertEqual("published", self.attempts()[0]["status"])
        self.assertIsNotNone(self.lane().receipt(self.api, REPO, self.api.current()))

    def test_refusing_pre_push_hook_is_recorded_without_retrying(self):
        self.hook_refuse.touch()

        self.assertHeld("publish_unknown", self.attempt())
        self.assertEqual(self.api.head, self.api.tip())
        self.attempt()
        self.assertEqual("unpublished", self.attempts()[0]["status"])
        self.assertEqual(1, len(self.pushes()))
        self.assertIsNone(self.lane().history(REPO, self.api.current()))

    def test_repository_hooks_or_rebuilt_sha_mismatch_hold_before_the_push(self):
        hook = self.checkout / ".git" / "hooks" / "pre-push"
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o755)
        self.assertHeld("hooks_unsupported", self.attempt())
        self.assertUnpublished()
        self.setUp()
        with mock.patch.object(
            self.publisher, "reconstruct", return_value=("0" * 40, "1" * 40)
        ):
            self.assertHeld("candidate_mismatch", self.attempt())
        self.assertUnpublished()
        self.assertEqual("returned", self.attempts()[0]["lease"]["state"])

    def test_receipt_binds_the_exact_published_commit(self):
        self.attempt()
        pr = self.api.current()
        lane = self.lane()

        receipt = lane.receipt(self.api, REPO, pr)

        [attempt] = self.attempts()
        self.assertEqual(
            {
                "head_sha": attempt["candidate_sha"],
                "base_sha": self.api.base,
                "original_head_sha": self.api.head,
                "blobs": attempt["blobs"],
            },
            receipt,
        )
        self.assertIsNone(
            lane.receipt(self.api, REPO, {**pr, "base": {"sha": "f" * 40}})
        )
        self.assertIsNone(
            lane.receipt(self.api, REPO, {**pr, "head": {"sha": self.api.head}})
        )
        disabled = repair.Lane(
            repair.parse_settings(None), False, self.store, self.codespace
        )
        self.assertIsNone(disabled.receipt(self.api, REPO, pr))
        self.assertIsNotNone(disabled.history(REPO, pr))
        record = self.store.load(REPO, 7)
        record["attempts"][0]["id"] = "0" * 32
        self.store.save(record)
        self.assertIsNone(lane.receipt(self.api, REPO, pr))

    def test_lost_codespace_creation_is_found_and_deleted(self):
        self.codespace.lose_create_response = True

        self.assertEqual("repaired", self.attempt()["action"])
        self.assertEqual("deleted", self.attempts()[0]["codespace"]["state"])
        self.assertFalse(self.codespace.workspace().exists())

    def test_failed_cleanup_is_retained_and_reconciled_on_a_later_scan(self):
        self.codespace.delete_status = 1
        self.attempt()
        self.assertEqual("leftover", self.attempts()[0]["codespace"]["state"])
        report = {"errors": []}
        self.codespace.delete_status = 0

        repair.Lane(
            repair.parse_settings(None), False, self.store, self.codespace
        ).reconcile(report)

        self.assertEqual("deleted", self.attempts()[0]["codespace"]["state"])
        self.assertEqual([], report["errors"])
        self.assertEqual(1, len(self.pushes()))

    def test_unavailable_or_unreturned_treehouse_lease_is_held_and_reconciled(self):
        with mock.patch.dict(self.publisher.env, {"FAKE_TREEHOUSE_FAIL": "1"}):
            self.assertHeld("publication_unsupported", self.attempt())
        self.assertUnpublished()
        # Treehouse status confirms the failed get created no slot.
        self.assertEqual("absent", self.attempts()[0]["lease"]["state"])
        self.setUp()
        keep = self.root / "leases" / "keep"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.touch()

        self.assertEqual("repaired", self.attempt()["action"])
        self.assertEqual("leftover", self.attempts()[0]["lease"]["state"])
        report = {"errors": []}
        self.lane().reconcile(report)
        [error] = report["errors"]
        self.assertIn("dependabot-repair:", error)
        keep.unlink()
        self.lane().reconcile({"errors": []})
        self.assertEqual("returned", self.attempts()[0]["lease"]["state"])
        self.assertEqual(1, len(self.pushes()))

    def test_missing_trusted_strict_tool_holds_before_any_resource(self):
        bundle = strict.bundle
        with mock.patch.object(
            strict, "bundle", side_effect=lambda: bundle(self.root / "empty")
        ):
            self.assertHeld("strict_unavailable", self.attempt())
        self.assertEqual([], self.models.calls)
        self.assertEqual([], self.codespace.commands)

    def test_unverifiable_cleanup_is_reported_without_the_repository_name(self):
        self.codespace.lose_create_response = True
        self.codespace.list_fails = True

        self.assertHeld("codespace_unavailable", self.attempt())
        self.assertEqual("leftover", self.attempts()[0]["codespace"]["state"])
        report = {"errors": []}
        self.lane().reconcile(report)
        [error] = report["errors"]
        self.assertIn("dependabot-repair-", error)
        self.assertNotIn(REPO, error)
        self.codespace.list_fails = False
        self.lane().reconcile(report)
        self.assertEqual("deleted", self.attempts()[0]["codespace"]["state"])

    def test_lost_treehouse_lease_response_is_found_by_holder_and_returned(self):
        with mock.patch.dict(self.publisher.env, {"FAKE_TREEHOUSE_LOSE": "1"}):
            self.assertHeld("publication_unsupported", self.attempt())
        self.assertUnpublished()
        # The slot exists, so the exact holder identifies it and it is returned.
        [attempt] = self.attempts()
        self.assertEqual("returned", attempt["lease"]["state"])
        self.assertEqual("L1", attempt["lease"]["id"])
        self.assertFalse((self.root / "leases" / "slot").exists())

    def test_push_destination_must_be_exactly_the_target_before_any_attempt(self):
        other = "git@github.com:other/repo.git"
        cases = {
            "pushurl": ["remote.origin.pushurl", other],
            "second url": ["--add", "remote.origin.url", other],
            "push rewrite": [
                f"url.{other}.pushInsteadOf",
                f"git@github.com:{REPO}.git",
            ],
        }
        for label, config in cases.items():
            with self.subTest(label):
                file = str(self.gitconfig) if "rewrite" in label else None
                where = ["--file", file] if file else []
                subprocess.run(
                    ["git", "-C", str(self.checkout), "config", *where, *config],
                    check=True,
                    env=self.operator_env,
                )
                update = self.attempt()
                self.assertHeld("publication_unsupported", update)
                self.assertIn("origin is not exactly the target", str(update))
                self.assertEqual([], self.attempts())
                self.assertEqual([], self.models.calls)
                self.assertEqual([], self.codespace.commands)
                key = config[-2]
                subprocess.run(
                    ["git", "-C", str(self.checkout), "config", *where]
                    + ["--unset-all", key],
                    check=True,
                    env=self.operator_env,
                )
        self.assertUnpublished()

    def test_destination_change_after_review_never_pushes(self):
        def redirect(current):
            with self.gitconfig.open("a") as config:
                config.write(
                    '[url "git@github.com:other/repo.git"]\n'
                    f"\tpushInsteadOf = git@github.com:{REPO}.git\n"
                )
            return True

        update = self.attempt(recheck=redirect)

        self.assertHeld("publication_unsupported", update)
        self.assertUnpublished()
        self.assertEqual("held", self.attempts()[0]["status"])
        self.assertEqual("returned", self.attempts()[0]["lease"]["state"])

    def test_codespace_bootstrap_must_be_the_default_configuration(self):
        files = {
            "src/app.py": PRODUCTION.encode(),
            "tests/test_app.py": TEST.encode(),
            "tools/junit.py": JUNIT_RUNNER.encode(),
            "requirements.txt": b"lib==1\n",
        }
        configured = self.api.commit(
            {**files, ".devcontainer/ci/devcontainer.json": b"{}"}, self.api.base
        )
        self.api.git("update-ref", "refs/heads/main", configured)

        update = self.attempt()

        self.assertHeld("bootstrap_unverified", update)
        self.assertEqual([], self.attempts())
        self.assertEqual([], self.codespace.commands)
        self.api.git("update-ref", "refs/heads/main", self.api.base)

        cases = {
            "prebuild": lambda: self.codespace.view.update(prebuild=True),
            "dev container": lambda: self.codespace.view.update(
                devcontainerPath=".devcontainer/devcontainer.json"
            ),
            "base moved": lambda: setattr(
                self.codespace,
                "after_create",
                lambda: self.api.git("update-ref", "refs/heads/main", configured),
            ),
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.codespace.view = {
                    "repository": REPO,
                    "prebuild": False,
                    "devcontainerPath": "",
                }
                self.codespace.after_create = None
                self.api.git("update-ref", "refs/heads/main", self.api.base)
                change()
                with mock.patch.object(
                    self.store,
                    "load",
                    return_value={"repository": REPO, "number": 7, "attempts": []},
                ):
                    update = self.attempt()
                self.assertHeld("bootstrap_unverified", update)
                self.assertFalse(self.codespace.workspace().exists())
                self.assertFalse(
                    any(c[:2] == ["codespace", "ssh"] for c in self.codespace.commands)
                )
        self.assertUnpublished()

    def test_empty_listing_after_a_lost_create_is_rechecked_before_absent(self):
        self.codespace.lose_create_response = True
        self.codespace.hidden = True

        self.assertHeld("codespace_unavailable", self.attempt())
        ledger = self.attempts()[0]["codespace"]
        self.assertEqual(("unconfirmed", 1), (ledger["state"], ledger["misses"]))
        report = {"errors": []}
        self.lane().reconcile(report)
        self.assertEqual("unconfirmed", self.attempts()[0]["codespace"]["state"])
        self.assertIn("dependabot-repair-", report["errors"][0])
        # The late resource surfaces and is deleted instead of being forgotten.
        self.codespace.hidden = False
        self.lane().reconcile({"errors": []})
        self.assertEqual("deleted", self.attempts()[0]["codespace"]["state"])
        self.assertFalse(self.codespace.workspace().exists())

    def test_repeated_empty_listings_eventually_close_the_obligation(self):
        ledger = {"display": "dependabot-repair-x", "state": "creating"}
        for expected in ("unconfirmed", "unconfirmed", "absent"):
            self.codespace.release(REPO, ledger)
            self.assertEqual(expected, ledger["state"])

    def test_failed_delete_of_an_already_gone_codespace_is_confirmed_deleted(self):
        ledger = {"display": "x", "name": "cs-repair", "state": "created"}
        # Delete reports failure, but a fresh listing shows nothing remains.
        self.codespace.delete_status = 1

        self.codespace.release(REPO, ledger)

        self.assertEqual("deleted", ledger["state"])

    @unittest.skipUnless(REAL_DOCKER_IMAGE, "set DEPENDABOT_REPAIR_DOCKER_IMAGE")
    def test_real_docker_isolation_end_to_end(self):
        """Opt-in: run the supervisor against a real local Docker engine."""
        self.assertEqual("repaired", self.attempt()["action"])
        self.setUp()
        command = "printf 'different unreviewed content\\n' > src/app.py"
        self.assertHeld("checks_failed", self.attempt(self.lane(commands=[command])))


PACKAGE_APP = "import demo_lib\n\n\ndef run():\n    return demo_lib.old()\n"
PACKAGE_FIXED = "import demo_lib\n\n\ndef run():\n    return demo_lib.new()\n"
PACKAGE_REGRESSION = PREAMBLE + (
    "class RepairTest(unittest.TestCase):\n"
    "    def test_run_uses_the_new_library_api(self):\n"
    "        self.assertEqual(2, app.run())\n"
)
OLD_WHEEL = make_wheel(
    "demo-lib", "1.0", {"demo_lib/__init__.py": "def old():\n    return 1\n"}
)
NEW_WHEEL = make_wheel(
    "demo-lib", "2.0", {"demo_lib/__init__.py": "def new():\n    return 2\n"}
)
# Version 2.0 declares a dependency that its lock below leaves out.
OPEN_WHEEL = make_wheel(
    "demo-lib",
    "2.0",
    {"demo_lib/__init__.py": "def new():\n    return 2\n"},
    requires=("helper==1.0",),
)
HELPER_WHEEL = make_wheel("helper", "1.0", {"helper.py": ""})


def lock_text(*wheel_files):
    lines = []
    for filename, data in wheel_files:
        name, version = filename.split("-")[:2]
        digest = hashlib.sha256(data).hexdigest()
        lines.append(
            f"{wheels.normalize(name)}=={version} \\\n    --hash=sha256:{digest}\n"
        )
    return "".join(lines).encode()


def container_python():
    """The validation image's interpreter version, or None without pip."""
    if REAL_DOCKER_IMAGE:
        command = [
            *("docker", "run", "--rm", "--network", "none", "--entrypoint"),
            *("python3", REAL_DOCKER_IMAGE),
        ]
    else:
        command = ["python3"]
    script = "import sys, pip; print('%d.%d' % sys.version_info[:2])"
    result = subprocess.run(
        [*command, "-c", script], capture_output=True, text=True, check=False
    )
    return result.stdout.strip() if result.returncode == 0 else None


@unittest.skipUnless(PIP, "pip is required for the real download contract")
class PackageHarness(LaneHarness):
    """Repair with an offline wheel bundle served by a local synthetic feed."""

    lock = lock_text(NEW_WHEEL)

    def make_api(self, directory):
        files = {
            "src/app.py": PACKAGE_APP.encode(),
            "tests/test_app.py": TEST.encode(),
            "tools/junit.py": JUNIT_RUNNER.encode(),
            "requirements.txt": lock_text(OLD_WHEEL),
        }
        return RepairAPI(directory, files, {"requirements.txt": self.lock})

    def setUp(self):
        self.python = container_python()
        if self.python is None:
            self.skipTest("the validation interpreter needs pip")
        super().setUp()
        self.feed = LocalFeed(self.root / "feed", self.feed_files())
        self.models.edits = [
            {"path": "src/app.py", "content": PACKAGE_FIXED},
            {"path": "tests/test_app_repair.py", "content": PACKAGE_REGRESSION},
        ]
        self.new_version = "2.0"
        self.security.side_effect = self.package_verdict
        self.downloads = []

    def feed_files(self):
        return [OLD_WHEEL, NEW_WHEEL]

    def package_verdict(self, *args, **kwargs):
        verdict = security_verdict()
        verdict["evidence"]["dependencies"][0].update(
            name="demo-lib", new_version=self.new_version
        )
        return verdict

    def downloader(self):
        real = self.feed.downloader()
        harness = self

        class Recording:
            def tools(self):
                return real.tools()

            def __call__(self, *args):
                harness.downloads.append(args[0])
                return real(*args)

        return Recording()

    def package_lane(self, dry_run=False):
        setting = {"format": wheels.FORMAT, "lock": "requirements.txt"}
        return self.lane(
            dry_run,
            self.downloader(),
            packages={**setting, "python": self.python},
        )

    def assertNoCodespace(self):
        self.assertFalse(
            [c for c in self.codespace.commands if c[:2] == ["codespace", "create"]]
        )


class PackageLaneTests(PackageHarness):
    def test_checks_run_offline_against_the_verified_new_version(self):
        update = self.attempt(self.package_lane())

        self.assertEqual("repaired", update["action"], update)
        [attempt] = self.attempts()
        digest = attempt["packages"]["digest"]
        manifest = attempt["packages"]["manifest"]
        self.assertEqual(
            [(NEW_WHEEL[0], hashlib.sha256(NEW_WHEEL[1]).hexdigest())],
            [(item["file"], item["sha256"]) for item in manifest["wheels"]],
        )
        validation = attempt["prepared"]["validation"]
        self.assertEqual(
            [f"DEPENDABOT-REPAIR-PACKAGES {digest}", "DEPENDABOT-REPAIR-INSTALL 0 0"],
            validation[:2],
        )
        # Only version 2.0 lacks old(), so this failure proves the probe imported
        # the bundled upgrade rather than an older or absent copy.
        self.assertIn("old", attempt["prepared"]["regression_evidence"])
        self.assertIn("AttributeError", attempt["prepared"]["regression_evidence"])
        # The fake Docker logs its calls; a real daemon proves the same by outcome.
        runs = self.codespace.docker_runs()
        # INSTALL, then baseline, check, regression, and probe, once per session.
        self.assertEqual(0 if REAL_DOCKER_IMAGE else 2 * (1 + 4), len(runs))
        for call in runs:
            joined = " ".join(call)
            self.assertIn("--network none", joined)
            self.assertIn(f"PYTHONPATH={wheels.TARGET}", joined)
            self.assertIn(wheels.INSTALL, call[-1])
            volumes = [call[i + 1] for i, item in enumerate(call) if item == "--volume"]
            self.assertTrue(any(v.endswith(":/packages:ro") for v in volumes), volumes)
        # Plan and code reviewers see the bound manifest digest.
        reviewed = [
            p
            for _, p in self.models.calls[1:]
            if not p.startswith(strict.DESCRIPTION_POLICY)
        ]
        self.assertTrue(all(digest in prompt for prompt in reviewed))
        self.assertEqual(1, len(self.downloads))
        self.assertNotIn(b"--index-url", self.downloads[0].encode())

    def test_the_same_update_without_a_bundle_cannot_pass_checks(self):
        """Legacy mode is unchanged: the image lacks the upgrade, so it holds."""
        update = self.attempt(self.lane())

        self.assertHeld("checks_failed", update)
        self.assertUnpublished()
        for call in self.codespace.docker_runs():
            self.assertNotIn("/packages", " ".join(call))
            self.assertNotIn("PYTHONPATH", " ".join(call))
        self.assertEqual([], self.downloads)

    def test_a_tampered_feed_file_holds_before_any_codespace(self):
        (self.feed.root / "files" / NEW_WHEEL[0]).write_bytes(NEW_WHEEL[1] + b"\0")

        update = self.attempt(self.package_lane())

        self.assertHeld("packages_rejected", update)
        self.assertNoCodespace()
        self.assertEqual("held", self.attempts()[0]["status"])
        self.assertEqual([], [c for _, c in self.models.calls])

    def test_an_update_missing_from_the_lock_holds_before_download(self):
        self.new_version = "2.1"

        update = self.attempt(self.package_lane())

        self.assertHeld("packages_unsupported", update)
        self.assertEqual([], self.downloads)
        self.assertNoCodespace()

    def test_dry_run_describes_the_bundle_without_downloading(self):
        update = self.attempt(self.package_lane(dry_run=True))

        packages = update["repair"]["packages"]
        self.assertEqual("requirements.txt", packages["lock"])
        self.assertEqual(1, packages["requirements"])
        self.assertEqual([], self.downloads)
        self.assertEqual([], self.attempts())
        self.assertNoCodespace()

    def test_gate_session_rechecks_the_transferred_bundle(self):
        def tamper():
            found = list(Path(self.codespace.work).glob("dependabot-repair-*/packages"))
            if not found:
                return
            self.codespace.after_ssh = None
            wheel = found[0] / "wheels" / NEW_WHEEL[0]
            wheel.parent.chmod(0o755)
            wheel.chmod(0o644)
            wheel.write_bytes(NEW_WHEEL[1] + b"\0")

        self.codespace.after_ssh = tamper

        update = self.attempt(self.package_lane())

        self.assertHeld("gates_failed", update)
        self.assertIn("DEPENDABOT-REPAIR-PACKAGES-MISMATCH", self.codespace.outputs[-1])
        self.assertUnpublished()


class UntrustedLockTests(PackageHarness):
    lock = b"--index-url https://example.invalid/simple\n" + lock_text(NEW_WHEEL)

    def test_a_lock_naming_another_index_holds_before_spending_the_attempt(self):
        update = self.attempt(self.package_lane())

        # Rejected while reading the lock, before an attempt or download is spent.
        self.assertHeld("packages_rejected", update)
        self.assertEqual([], self.attempts())
        self.assertEqual([], self.downloads)
        self.assertNoCodespace()


class IncompleteClosureTests(PackageHarness):
    lock = lock_text(OPEN_WHEEL)

    def feed_files(self):
        return [OLD_WHEEL, OPEN_WHEEL, HELPER_WHEEL]

    def test_an_incomplete_lock_closure_fails_the_offline_install(self):
        update = self.attempt(self.package_lane())

        # The lock omits helper, so the offline hash-checked install must fail.
        self.assertHeld("packages_failed", update)
        self.assertUnpublished()
        self.assertIn("DEPENDABOT-REPAIR-INSTALL 0 1", update["repair"]["detail"])


def container_target():
    """The validation image's uv-lock target, or None when it cannot be read."""
    script = (
        "import json, platform, pip\n"
        "print(json.dumps([platform.python_version(), platform.machine(),"
        " platform.libc_ver()[1]]))\n"
    )
    command = ["python3"]
    if REAL_DOCKER_IMAGE:
        command = [
            *("docker", "run", "--rm", "--network", "none", "--entrypoint"),
            *("python3", REAL_DOCKER_IMAGE),
        ]
    result = subprocess.run(
        [*command, "-c", script], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        return None
    python, machine, glibc = json.loads(result.stdout)
    if not REAL_DOCKER_IMAGE:
        # The host is not Linux, so the in-image check must refuse this target.
        machine, glibc = "aarch64", "2.41"
    return {"python": python, "machine": machine, "glibc": glibc}


@unittest.skipUnless(uvtests.UV and uvtests.PACKAGING, "uv and packaging project")
class UvLockHarness(PackageHarness):
    """Repair a uv-locked project with a native wheel selected for the image."""

    lock = None
    head_project = None
    requires = ("compat",)

    def setUp(self):
        self.target = container_target()
        if self.target is None or self.target["machine"] not in uvlock.MACHINES:
            self.skipTest("the validation image is not a supported uv-lock target")
        python = "cp" + "".join(self.target["python"].split(".")[:2])
        demo = uvtests.native(
            "demo-lib",
            "2.0",
            uvtests.DEMO,
            self.target["machine"],
            python,
            self.requires,
        )
        self.demo = demo[0]
        self.wheel_files = {**uvtests.WHEELS, "demo": [demo]}
        self.lock = uvtests.lock_for(self.wheel_files).encode()
        super().setUp()

    def make_api(self, directory):
        files = {
            "src/app.py": PACKAGE_APP.encode(),
            "tests/test_app.py": TEST.encode(),
            "tools/junit.py": JUNIT_RUNNER.encode(),
            "pyproject.toml": uvtests.PROJECT.encode(),
            "uv.lock": b"version = 1\n",
        }
        updates = {"uv.lock": self.lock}
        if self.head_project:
            updates["pyproject.toml"] = self.head_project.encode()
        return RepairAPI(directory, files, updates)

    def feed_files(self):
        return [OLD_WHEEL, *(w for items in self.wheel_files.values() for w in items)]

    def package_verdict(self, *args, **kwargs):
        verdict = super().package_verdict()
        verdict["evidence"]["dependencies"][0]["manifest"] = "uv.lock"
        verdict["evidence"]["consumer_patches"] = [{"path": "uv.lock"}]
        return verdict

    def package_lane(self, dry_run=False):
        setting = {"format": uvlock.FORMAT, "lock": "uv.lock", "groups": ["dev"]}
        return self.lane(
            dry_run, self.downloader(), packages={**setting, **self.target}
        )


class UvLockLaneTests(UvLockHarness):
    def test_the_native_closure_for_the_image_installs_offline(self):
        update = self.attempt(self.package_lane())

        [attempt] = self.attempts()
        manifest = attempt["packages"]["manifest"]
        self.assertEqual(
            ["compat-2.0-py3-none-any.whl", self.demo, "helper-1.0-py3-none-any.whl"],
            [item["file"] for item in manifest["wheels"]],
        )
        self.assertEqual(wheels.blob_sha(self.lock.decode()), manifest["lock_blob"])
        self.assertEqual("pyproject.toml", manifest["project"])
        if not REAL_DOCKER_IMAGE:
            # The host stand-in is not the Linux target, so the image check
            # stops the run before any check could pass on the wrong closure.
            self.assertHeld("packages_failed", update)
            self.assertIn("DEPENDABOT-REPAIR-INSTALL 0 125", update["repair"]["detail"])
            self.assertUnpublished()
            return
        self.assertEqual("repaired", update["action"], update)
        digest = attempt["packages"]["digest"]
        self.assertEqual(
            [f"DEPENDABOT-REPAIR-PACKAGES {digest}", "DEPENDABOT-REPAIR-INSTALL 0 0"],
            attempt["prepared"]["validation"][:2],
        )
        # 2.0 removed old(), so the probe failed against the bundled upgrade.
        self.assertIn("AttributeError", attempt["prepared"]["regression_evidence"])
        reviewed = [
            p
            for _, p in self.models.calls[1:]
            if not p.startswith(strict.DESCRIPTION_POLICY)
        ]
        self.assertTrue(all(digest in prompt for prompt in reviewed))

    def test_a_target_the_image_does_not_match_is_refused_in_the_image(self):
        self.target = {**self.target, "python": "3.13.0"}

        update = self.attempt(self.package_lane())

        self.assertHeld("packages_failed", update)
        self.assertIn("DEPENDABOT-REPAIR-INSTALL 0 125", update["repair"]["detail"])
        self.assertUnpublished()

    def test_dry_run_projects_the_lock_without_downloading(self):
        update = self.attempt(self.package_lane(dry_run=True))

        packages = update["repair"]["packages"]
        self.assertEqual(("uv.lock", 3), (packages["lock"], packages["requirements"]))
        self.assertEqual([], self.downloads)
        self.assertEqual([], self.attempts())
        self.assertNoCodespace()


class UvIncompleteClosureTests(UvLockHarness):
    # The upgrade's wheel declares a dependency that the lock never lists.
    requires = ("unlisted==1.0",)

    def test_an_unlisted_dependency_fails_the_offline_install(self):
        update = self.attempt(self.package_lane())

        self.assertHeld("packages_failed", update)
        self.assertIn("DEPENDABOT-REPAIR-INSTALL 0 1", update["repair"]["detail"])
        self.assertUnpublished()


class UvConfiguredIndexTests(UvLockHarness):
    head_project = uvtests.PROJECT + '\n[tool.uv]\nindex-url = "https://x.invalid"\n'

    def test_project_uv_configuration_holds_before_the_attempt(self):
        update = self.attempt(self.package_lane())

        self.assertHeld("packages_unsupported", update)
        self.assertEqual([], self.attempts())
        self.assertEqual([], self.downloads)
        self.assertNoCodespace()


class ExpectedCITests(unittest.TestCase):
    def setUp(self):
        self.head = "b" * 40
        self.workflow = ".github/workflows/ci.yml"
        self.attempt = {
            "snapshot": {
                "failed": [{"id": 1, "name": "test", "workflow": self.workflow}],
                "checks": [
                    {
                        "name": "lint",
                        "app": "github-actions",
                        "workflow": self.workflow,
                        "failed": False,
                    },
                    {
                        "name": "test",
                        "app": "github-actions",
                        "workflow": self.workflow,
                        "failed": True,
                    },
                ],
                "statuses": [{"context": "external", "creator": 9}],
            }
        }
        self.client = mock.Mock()

    def passing(
        self,
        checks,
        statuses=({"context": "external", "state": "success", "creator": {"id": 9}},),
        workflow=None,
    ):
        runs = [
            {"check_suite_id": 50, "path": workflow or self.workflow, "head_sha": h}
            for h in (self.head, "a" * 40)
        ]

        def pages(path, expression="."):
            if "/check-runs" in path:
                return copy.deepcopy(checks)
            if "/actions/runs" in path:
                return runs
            return copy.deepcopy(list(statuses))

        self.client.pages.side_effect = pages
        return repair.expected_ci_passing(self.client, REPO, self.head, self.attempt)

    def run_(self, name, conclusion, status="completed", app="github-actions"):
        return {
            "name": name,
            "app": {"slug": app},
            "check_suite": {"id": 50},
            "head_sha": self.head,
            "status": status,
            "conclusion": conclusion,
        }

    def test_every_original_check_and_status_must_pass_on_the_new_head(self):
        self.assertTrue(
            self.passing([self.run_("lint", "skipped"), self.run_("test", "success")])
        )

    def test_same_names_from_another_workflow_or_status_creator_wait(self):
        green = [self.run_("lint", "success"), self.run_("test", "success")]
        self.assertFalse(self.passing(green, workflow=".github/workflows/other.yml"))
        self.assertFalse(
            self.passing(
                green,
                statuses=(
                    {"context": "external", "state": "success", "creator": {"id": 8}},
                ),
            )
        )

    def test_early_or_partial_green_waits(self):
        cases = {
            "ancillary only": [self.run_("lint", "success")],
            "failed check now neutral": [
                self.run_("lint", "success"),
                self.run_("test", "neutral"),
            ],
            "still running": [
                self.run_("lint", "success"),
                self.run_("test", None, status="in_progress"),
            ],
            "other app": [
                self.run_("lint", "success"),
                self.run_("test", "success", app="other"),
            ],
            "duplicate": [
                self.run_("lint", "success"),
                self.run_("test", "success"),
                self.run_("test", "success"),
            ],
            "old head": [
                self.run_("lint", "success"),
                {**self.run_("test", "success"), "head_sha": "a" * 40},
            ],
        }
        for name, checks in cases.items():
            with self.subTest(name):
                self.assertFalse(self.passing(checks))
        green = [self.run_("lint", "success"), self.run_("test", "success")]
        self.assertFalse(self.passing(green, statuses=()))
        self.assertFalse(
            self.passing(
                green,
                statuses=(
                    {"context": "external", "state": "pending", "creator": {"id": 9}},
                ),
            )
        )


class EditPolicyTests(unittest.TestCase):
    def setUp(self):
        self.files = [
            {"path": "src/app.py", "mode": "100644", "content": PRODUCTION},
            {"path": "tests/test_app.py", "mode": "100644", "content": TEST},
        ]
        self.paths = {
            "src": "tree",
            "src/app.py": "blob",
            "tests": "tree",
            "tests/test_app.py": "blob",
            "tests.py": "blob",
        }

    def validate(self, edits):
        return repair.validate_edits(
            edits, self.files, self.paths, {"requirements.txt"}
        )

    def test_production_fix_with_new_regression_test_is_accepted(self):
        accepted = self.validate(
            [
                {"path": "src/app.py", "content": FIXED},
                {"path": "tests/test_app_repair.py", "content": ADDED_TEST},
            ]
        )
        self.assertEqual(
            [
                ("src/app.py", "modify", False),
                ("tests/test_app_repair.py", "create", True),
            ],
            [(e["path"], e["kind"], e["test"]) for e in accepted],
        )

    def test_policy_rejects_weakening_or_unscoped_edits(self):
        fix = {"path": "src/app.py", "content": FIXED}
        new_test = {"path": "tests/test_app_repair.py", "content": ADDED_TEST}
        cases = {
            "no test": [fix],
            "test only": [new_test],
            "existing test edited": [
                fix,
                {"path": "tests/test_app.py", "content": TEST + "\n"},
            ],
            "existing tests.py": [fix, {"path": "tests.py", "content": "x = 1\n"}],
            "conftest": [fix, {"path": "tests/conftest.py", "content": "x = 1\n"}],
            "hidden": [fix, {"path": ".github/test_x.py", "content": "x\n"}],
            "scripts": [fix, {"path": "scripts/test_x.py", "content": "x\n"}],
            "build config": [
                fix,
                new_test,
                {"path": "jest.config.js", "content": "x\n"},
            ],
            "Makefile": [fix, new_test, {"path": "Makefile", "content": "x\n"}],
            "manifest": [fix, new_test, {"path": "requirements.txt", "content": "x\n"}],
            "unsupplied production": [
                new_test,
                {"path": "src/new.py", "content": "x\n"},
            ],
            "unchanged": [{"path": "src/app.py", "content": PRODUCTION}, new_test],
            "test in new directory": [
                fix,
                {"path": "spec/test_x.py", "content": "x\n"},
            ],
            "suppression": [fix, {**new_test, "content": ADDED_TEST + "# noqa\n"}],
            "skip": [fix, {**new_test, "content": "@unittest.skip('x')\n"}],
            "duplicate": [fix, fix, new_test],
            "traversal": [fix, {"path": "tests/../x_test.py", "content": "x\n"}],
            "extra key": [{**fix, "mode": "100755"}, new_test],
        }
        for name, edits in cases.items():
            with self.subTest(name), self.assertRaises(repair.RepairHold) as caught:
                self.validate(edits)
            self.assertEqual("edit_policy", caught.exception.code)

    def test_classification_uses_supported_names_and_rejects_harness_files(self):
        expected = {
            "src/app.py": "production",
            "lib/util.ts": "production",
            "pkg/a_test.go": "test",
            "tests.py": "test",
            "web/x.spec.tsx": "test",
            "tests/helpers.py": None,
            "README.md": None,
            "src/conftest.py": None,
            "setup.py": None,
            "vite.config.ts": None,
            "vendor/x.go": None,
            ".hidden/app.py": None,
            "requirements.txt": None,
            "Rakefile": None,
        }
        self.assertEqual(
            expected, {path: repair.classify(path, set()) for path in expected}
        )


PACKAGES = {"format": wheels.FORMAT, "lock": "requirements.txt", "python": "3.13"}
UV_PACKAGES = {
    "format": uvlock.FORMAT,
    "lock": "uv.lock",
    "python": "3.13.18",
    "machine": "x86_64",
    "glibc": "2.41",
    "groups": ["dev"],
}


class SettingsTests(unittest.TestCase):
    def test_absent_settings_keep_repair_off(self):
        self.assertFalse(repair.parse_settings(None)["enabled"])

    def test_valid_settings_normalize_repository_names(self):
        parsed = repair.parse_settings(
            {"enabled": True, "repositories": {"Owner/Repo": TARGET}}
        )
        self.assertEqual({"owner/repo"}, set(parsed["repositories"]))
        self.assertEqual(TARGET, parsed["repositories"]["owner/repo"])

    def test_optional_package_bundle_setting_is_kept(self):
        target = {**TARGET, "packages": PACKAGES}
        parsed = repair.parse_settings({"repositories": {REPO: target}})
        self.assertEqual(PACKAGES, parsed["repositories"][REPO]["packages"])
        target = {**TARGET, "packages": UV_PACKAGES}
        parsed = repair.parse_settings({"repositories": {REPO: target}})
        self.assertEqual(UV_PACKAGES, parsed["repositories"][REPO]["packages"])

    def test_invalid_settings_fail_closed(self):
        cases = [
            "on",
            {"enabled": "yes"},
            {"max_attempts": 2},
            {"max_per_scan": 4},
            {"repositories": {"bad name": TARGET}},
            {"repositories": {REPO: {**TARGET, "image": "python:3.13"}}},
            {"repositories": {REPO: {**TARGET, "regression": "pytest"}}},
            {"repositories": {REPO: {**TARGET, "regression": "pytest {tests}"}}},
            {
                "repositories": {
                    REPO: {**TARGET, "regression": "x {report} {tests} {tests}"}
                }
            },
            {"repositories": {REPO: {**TARGET, "machine": "a b"}}},
            {"repositories": {REPO: {**TARGET, "commands": []}}},
            {"repositories": {REPO: {**TARGET, "commands": ["a\nb"]}}},
            # Networked setup has no verified egress boundary, so it is refused.
            {"repositories": {REPO: {**TARGET, "setup": ["pip install ."]}}},
            {"repositories": {REPO: {**TARGET, "setup_files": ["requirements.txt"]}}},
            {"repositories": {REPO: {**TARGET, "devcontainer_path": ".devcontainer"}}},
            {"repositories": {REPO: {**TARGET, "token": "x"}}},
            {"repositories": {REPO: {"machine": "m", "commands": ["true"]}}},
            {"repositories": {REPO: {**TARGET, "checkout": "relative/path"}}},
            {"repositories": {REPO: {**TARGET, "checkout": "/a/../b"}}},
            {"repositories": {REPO: {**TARGET, "checkout": "/a;rm"}}},
            {"repositories": {REPO: {**TARGET, "packages": {**PACKAGES, "x": 1}}}},
            {
                "repositories": {
                    REPO: {**TARGET, "packages": {**PACKAGES, "format": "uv"}}
                }
            },
            {
                "repositories": {
                    REPO: {**TARGET, "packages": {**PACKAGES, "lock": "../r.txt"}}
                }
            },
            {
                "repositories": {
                    REPO: {**TARGET, "packages": {**PACKAGES, "python": "3"}}
                }
            },
            {"repositories": {REPO: {**TARGET, "packages": "requirements.txt"}}},
            # A uv lock needs its full Linux target; the pip setting shape is refused.
            {
                "repositories": {
                    REPO: {**TARGET, "packages": {**PACKAGES, "format": uvlock.FORMAT}}
                }
            },
            {
                "repositories": {
                    REPO: {**TARGET, "packages": {**UV_PACKAGES, "machine": "arm64"}}
                }
            },
        ]
        for value in cases:
            with self.subTest(value), self.assertRaises(AutomationError):
                repair.parse_settings(value)


if __name__ == "__main__":
    unittest.main()
