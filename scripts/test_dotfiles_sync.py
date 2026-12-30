"""Exercise daily updates and additive skill installation with real Git repositories."""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from typing import Optional
from pathlib import Path
from unittest.mock import patch

from scripts import dotfiles_sync as sync
from scripts import pi_subagent_monitor as monitor

ROOT = Path(__file__).resolve().parents[1]


def snapshot(root: Path) -> dict:
    return {
        str(path.relative_to(root)): (os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }


class DotfilesSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        environment = patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "PI_CODING_AGENT_DIR": "",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.remote = self.root / "remote.git"
        self.seed = self.root / "seed"
        self.repo = self.root / "checkout"
        self.git(self.root, "init", "--bare", "--initial-branch=main", str(self.remote))
        self.git(self.root, "init", "--initial-branch=main", str(self.seed))
        (self.seed / ".github").mkdir()
        (self.seed / ".github/copilot-instructions.md").write_text("# Fixture instructions\n")
        (self.seed / ".gitignore").write_text("collision.txt\n")
        self.add_skill("example")
        self.publish()
        self.git(self.root, "clone", str(self.remote), str(self.repo))
        for repo in (self.seed, self.repo):
            self.git(repo, "config", "core.hooksPath", os.devnull)

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}", *args],
            cwd=cwd, text=True, capture_output=True, check=True,
        ).stdout.strip()

    def add_skill(self, name: str, *, declared_name: str = "") -> None:
        directory = self.seed / ".copilot/skills" / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {declared_name or name}\ndescription: Use when checking fixture skills.\n---\n# Fixture\n"
        )

    def publish(self) -> None:
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-m", "Fixture update")
        self.git(self.seed, "push", str(self.remote), "main")

    def run_sync(self, *, check: bool = False) -> dict:
        return sync.synchronize(self.repo, self.home, "main", check=check)

    def installed_runtime(self) -> Path:
        folder = self.seed / "scripts"
        folder.mkdir()
        for name in ("dotfiles_sync.py", "skill_metadata.py"):
            shutil.copy2(ROOT / "scripts" / name, folder / name)
        (self.seed / "bin").mkdir()
        (self.seed / "bin/pi-treehouse").write_text("#!/bin/sh\nexit 99\n")
        (self.seed / "bin/pi-treehouse").chmod(0o755)
        self.publish()
        self.git(self.repo, "pull", "--ff-only", "origin", "main")
        result = sync.install_runtime(self.repo, self.home, "main")
        return Path(result["runtime"]) / "dotfiles_sync.py"

    def notifier(self) -> tuple:
        capture = self.root / "notification.args"
        binary = self.root / "notifier"
        binary.write_text('#!/bin/sh\nprintf "%s\\0" "$@" >> "$NOTIFIER_CAPTURE"\n')
        binary.chmod(0o755)
        return binary, capture

    def invoke_installed(self, worker: Path, *extra: str, poison: bool = False, env: Optional[dict] = None) -> subprocess.CompletedProcess:
        binary, capture = self.notifier()
        environment = {**os.environ, "NOTIFIER_CAPTURE": str(capture), **(env or {})}
        if poison:
            environment["PYTHONPATH"] = str(self.repo)
        return subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(worker), "--repository", str(self.repo),
             "--branch", "main", "--home", str(self.home), "--pi-agent-dir", str(self.home / ".pi/agent"),
             "--notifier", str(binary), *extra],
            cwd=self.repo, env=environment, text=True, capture_output=True, timeout=120,
        )

    def test_installed_worker_skips_dirty_checkout_without_executing_initializer(self) -> None:
        worker = self.installed_runtime()
        sentinel = self.root / "untrusted-executed"
        (self.repo / "scripts/__init__.py").write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n")
        (self.repo / "sitecustomize.py").write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n")
        self.add_skill("later")
        self.publish()
        before = snapshot(self.repo)
        result = self.invoke_installed(worker, poison=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "skipped")
        self.assertEqual(payload["reason"], "dirty_checkout")
        self.assertIs(payload["notification_sent"], True)
        self.assertFalse(sentinel.exists())
        self.assertEqual(snapshot(self.repo), before)
        self.assertFalse((self.home / ".copilot").exists())
        arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
        self.assertEqual(arguments[arguments.index("-open") + 1], self.repo.as_uri())
        self.assertIn("not clean", arguments[arguments.index("-message") + 1])

    def dirty_worker(self) -> Path:
        worker = self.installed_runtime()
        (self.repo / "scripts/stray.txt").write_text("local work\n")
        return worker

    def job_alert(self, script: str, mode: int = 0o755) -> None:
        router = self.home / ".local/bin/job-alert"
        router.parent.mkdir(parents=True, exist_ok=True)
        router.write_text(script)
        router.chmod(mode)

    def test_skip_alert_goes_through_the_router_in_the_job_home_as_a_failure(self) -> None:
        worker = self.dirty_worker()
        self.job_alert('#!/bin/sh\nprintf "%s\\0" "$@" > "$ROUTER_CAPTURE"\n')
        capture = self.root / "router.args"
        result = self.invoke_installed(worker, env={"ROUTER_CAPTURE": str(capture)})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIs(json.loads(result.stdout)["notification_sent"], True)
        arguments = capture.read_bytes().decode().split("\0")
        self.assertEqual(arguments[arguments.index("--source") + 1], "dotfiles-sync")
        self.assertEqual(arguments[arguments.index("--kind") + 1], "failure")
        self.assertRegex(arguments[arguments.index("--id") + 1], r"^dirty_checkout-\d{4}-\d{2}-\d{2}$")
        native = arguments[arguments.index("--") + 1:]
        self.assertEqual(native[native.index("-open") + 1], self.repo.as_uri())
        self.assertEqual(native[native.index("-sound") + 1], "default")
        # The router owns the native call it was handed; a second one here would show the alert twice.
        self.assertFalse((self.root / "notification.args").exists())

    def test_router_that_cannot_start_falls_back_to_one_native_alert(self) -> None:
        worker = self.dirty_worker()
        self.job_alert('#!/bin/sh\ntouch "$ROUTER_CAPTURE"\n', mode=0o644)
        capture = self.root / "router.args"
        result = self.invoke_installed(worker, env={"ROUTER_CAPTURE": str(capture)})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIs(json.loads(result.stdout)["notification_sent"], True)
        self.assertFalse(capture.exists())
        arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
        self.assertEqual(arguments.count("-title"), 1)
        self.assertEqual(arguments[arguments.index("-open") + 1], self.repo.as_uri())

    def test_router_that_env_cannot_run_falls_back_to_one_native_alert(self) -> None:
        worker = self.dirty_worker()
        for status, interpreter in ((127, "no-such-python3"), (126, "/etc/hosts")):
            with self.subTest(env_exit=status):
                self.job_alert(f"#!/usr/bin/env {interpreter}\n")
                (self.root / "notification.args").unlink(missing_ok=True)
                result = self.invoke_installed(worker)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertIs(json.loads(result.stdout)["notification_sent"], True)
                arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
                self.assertEqual(arguments.count("-title"), 1)
                self.assertEqual(arguments[arguments.index("-open") + 1], self.repo.as_uri())

    def test_router_that_ran_is_not_followed_by_a_native_alert(self) -> None:
        # The router passes on its notifier's status and gives 127 when the notifier times out, so it can
        # exit like env after it showed or queued the alert. Only env's own error, before any other output,
        # proves that it never ran.
        worker = self.dirty_worker()
        for status, errors in ((127, ""), (126, "terminal-notifier: line 2: cannot execute\n"),
                               (127, "notifier failed\nenv: ruby: No such file or directory\n"),
                               (3, "env: python3: No such file or directory\n")):
            with self.subTest(router_exit=status, errors=errors):
                self.job_alert(f"#!/bin/sh\ncat >&2 <<'END'\n{errors}END\nexit {status}\n")
                result = self.invoke_installed(worker)
                self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
                self.assertIs(json.loads(result.stdout)["notification_sent"], False)
                self.assertFalse((self.root / "notification.args").exists())

    def test_router_failure_reports_the_alert_unsent_without_a_native_alert(self) -> None:
        worker = self.dirty_worker()
        self.job_alert("#!/bin/sh\nexit 3\n")
        result = self.invoke_installed(worker)
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIs(json.loads(result.stdout)["notification_sent"], False)
        self.assertFalse((self.root / "notification.args").exists())

    def test_router_timeout_reports_the_alert_unsent_without_a_native_alert(self) -> None:
        (self.repo / "stray.txt").write_text("local work\n")
        self.job_alert("#!/bin/sh\nexec sleep 30\n")
        binary, capture = self.notifier()
        output = io.StringIO()
        with patch.dict(os.environ, {"NOTIFIER_CAPTURE": str(capture)}), \
                patch.object(sync, "ROUTER_TIMEOUT_SECONDS", 1), contextlib.redirect_stdout(output):
            code = sync.main(["--repository", str(self.repo), "--branch", "main", "--home", str(self.home),
                              "--pi-agent-dir", str(self.home / ".pi/agent"), "--notifier", str(binary)])
        self.assertEqual(code, 1, output.getvalue())
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["reason"], "dirty_checkout")
        self.assertIs(payload["notification_sent"], False)
        self.assertFalse(capture.exists())

    def run_main(self, *extra: str) -> tuple:
        binary, _ = self.notifier()
        output = io.StringIO()
        with patch.dict(os.environ, {"NOTIFIER_CAPTURE": str(self.root / "notification.args"),
                                     "ROUTER_CAPTURE": str(self.root / "router.args")}), \
                patch.object(sync, "FETCH_RETRY_DELAYS_SECONDS", ()), contextlib.redirect_stdout(output):
            code = sync.main(["--repository", str(self.repo), "--branch", "main", "--home", str(self.home),
                              "--pi-agent-dir", str(self.home / ".pi/agent"), "--notifier", str(binary), *extra])
        return code, json.loads(output.getvalue())

    def test_link_conflict_in_a_scheduled_run_alerts_through_the_router_as_a_failure(self) -> None:
        # Bug: the daily job failed for weeks and only its log said so.
        conflict = self.home / ".agents/skills/example"
        conflict.parent.mkdir(parents=True)
        conflict.write_text("keep this file")
        self.job_alert('#!/bin/sh\nprintf "%s\\0" "$@" > "$ROUTER_CAPTURE"\n')
        with patch.object(sync, "skill_metadata_errors", return_value={}):
            code, payload = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "error")
        self.assertIs(payload["notification_sent"], True)
        arguments = (self.root / "router.args").read_bytes().decode().split("\0")
        self.assertEqual(arguments[arguments.index("--source") + 1], "dotfiles-sync")
        self.assertEqual(arguments[arguments.index("--kind") + 1], "failure")
        self.assertRegex(arguments[arguments.index("--id") + 1], r"^error-[0-9a-f]{8}-\d{4}-\d{2}-\d{2}$")
        message = arguments[arguments.index("--message") + 1]
        self.assertIn(f"resolve link conflicts: {conflict}", message)
        native = arguments[arguments.index("--") + 1:]
        self.assertEqual(native[native.index("-message") + 1], message)
        self.assertEqual(native[native.index("-open") + 1], self.repo.as_uri())
        self.assertFalse((self.root / "notification.args").exists())
        self.assertEqual(conflict.read_text(), "keep this file")

    def test_failed_fetch_without_a_router_shows_one_native_alert(self) -> None:
        self.remote.rename(self.root / "offline.git")
        code, payload = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "error")
        self.assertIs(payload["notification_sent"], True)
        arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
        self.assertEqual(arguments.count("-title"), 1)
        self.assertIn("git fetch failed", arguments[arguments.index("-message") + 1])

    def test_failed_fetch_shows_one_native_alert_when_env_cannot_run_the_router(self) -> None:
        self.remote.rename(self.root / "offline.git")
        for status, interpreter in ((127, "no-such-python3"), (126, "/etc/hosts")):
            with self.subTest(env_exit=status):
                self.job_alert(f"#!/usr/bin/env {interpreter}\n")
                (self.root / "notification.args").unlink(missing_ok=True)
                code, payload = self.run_main()
                self.assertEqual(code, 1)
                self.assertEqual(payload["status"], "error")
                self.assertIs(payload["notification_sent"], True)
                arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
                self.assertEqual(arguments.count("-title"), 1)
                self.assertIn("git fetch failed", arguments[arguments.index("-message") + 1])

    def test_metadata_check_that_cannot_run_alerts_with_its_own_reason(self) -> None:
        with patch("shutil.which", return_value=None):
            code, payload = self.run_main()
        self.assertEqual(code, 1)
        self.assertIs(payload["notification_sent"], True)
        arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
        self.assertIn("Pi executable is missing from PATH", arguments[arguments.index("-message") + 1])

    def test_unsent_error_alert_is_reported_in_the_result(self) -> None:
        self.remote.rename(self.root / "offline.git")
        self.job_alert("#!/bin/sh\nexit 3\n")
        code, payload = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("git fetch failed", payload["error"])
        self.assertIs(payload["notification_sent"], False)
        self.assertFalse((self.root / "notification.args").exists())

    @unittest.skipIf(os.geteuid() == 0, "root can read every folder")
    def test_unreadable_router_folder_falls_back_to_the_native_alert(self) -> None:
        self.job_alert("#!/bin/sh\nexit 0\n")
        unreadable = self.home / ".local"
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o700)
        self.remote.rename(self.root / "offline.git")
        code, payload = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("git fetch failed", payload["error"])
        self.assertIs(payload["notification_sent"], True)
        arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
        self.assertIn("git fetch failed", arguments[arguments.index("-message") + 1])

    def assert_alert_without_a_link(self, payload: dict) -> None:
        self.assertEqual(payload["status"], "error")
        self.assertIs(payload["notification_sent"], True)
        arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
        self.assertIn(payload["error"], arguments[arguments.index("-message") + 1])
        self.assertNotIn("Click to open", arguments[arguments.index("-message") + 1])
        self.assertNotIn("-open", arguments)

    def test_missing_checkout_alerts_without_a_link_to_it(self) -> None:
        self.repo.rename(self.root / "moved")
        code, payload = self.run_main()
        self.assertEqual(code, 1)
        self.assert_alert_without_a_link(payload)

    def test_relative_checkout_in_a_removed_working_directory_still_alerts(self) -> None:
        removed = self.root / "removed"
        removed.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(removed)
        removed.rmdir()
        code, payload = self.run_main("--repository", "dotfiles")
        self.assertEqual(code, 1)
        self.assert_alert_without_a_link(payload)

    def test_only_a_different_error_gets_a_new_alert_id_on_the_same_day(self) -> None:
        self.job_alert('#!/bin/sh\nprintf "%s\\0" "$@" > "$ROUTER_CAPTURE"\n')

        capture = self.root / "router.args"
        today = SimpleNamespace(today=lambda: datetime.date(2026, 12, 30))
        clock = SimpleNamespace(date=today, datetime=datetime.datetime, timezone=datetime.timezone)

        def alert_id() -> str:
            capture.unlink(missing_ok=True)
            with patch.object(sync, "dt", clock):
                self.assertEqual(self.run_main()[0], 1)
            arguments = capture.read_bytes().decode().split("\0")
            return arguments[arguments.index("--id") + 1]

        self.remote.rename(self.root / "offline.git")
        offline = alert_id()
        self.assertRegex(offline, r"^error-[0-9a-f]{8}-2026-12-30$")
        self.assertEqual(alert_id(), offline)
        self.repo.rename(self.root / "moved")
        self.assertNotEqual(alert_id(), offline)

    def test_operating_system_error_text_never_starts_the_alert(self) -> None:
        # terminal-notifier shows nothing for a message that starts with "[", as "[Errno 2]" does.
        self.repo.rename(self.root / "moved")
        code, payload = self.run_main()
        self.assertEqual(code, 1)
        self.assertTrue(payload["error"].startswith("[Errno 2]"), payload["error"])
        arguments = (self.root / "notification.args").read_bytes().decode().split("\0")
        message = arguments[arguments.index("-message") + 1]
        self.assertRegex(message, r"^\w")
        self.assertIn(payload["error"], message)

    def test_errors_in_check_and_install_runs_do_not_alert(self) -> None:
        self.job_alert('#!/bin/sh\ntouch "$ROUTER_CAPTURE"\n')
        self.repo.rename(self.root / "moved")
        for mode in ("--check", "--install-runtime"):
            with self.subTest(mode=mode):
                code, payload = self.run_main(mode)
                self.assertEqual(code, 1)
                self.assertEqual(payload["status"], "error")
                self.assertIs(payload["notification_sent"], False)
                self.assertFalse((self.root / "router.args").exists())
                self.assertFalse((self.root / "notification.args").exists())

    def test_installed_worker_does_not_execute_code_from_another_branch(self) -> None:
        worker = self.installed_runtime()
        sentinel = self.root / "branch-code-executed"
        self.git(self.repo, "checkout", "-b", "untrusted")
        for name in ("dotfiles_sync.py", "skill_metadata.py"):
            (self.repo / "scripts" / name).write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "Untrusted branch")
        before = snapshot(self.repo)
        result = self.invoke_installed(worker)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["reason"], "wrong_branch")
        self.assertFalse(sentinel.exists())
        self.assertEqual(snapshot(self.repo), before)

    def test_installed_worker_uses_trusted_helper_with_treehouse_on_path(self) -> None:
        worker = self.installed_runtime()
        sentinel = self.root / "helper-code-executed"
        (self.repo / "scripts/skill_metadata.py").write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n")
        self.git(self.repo, "update-index", "--assume-unchanged", "scripts/skill_metadata.py")
        binaries = self.root / "bin"
        binaries.mkdir()
        (binaries / "pi").symlink_to(self.repo / "bin/pi-treehouse")
        with patch.dict(os.environ, {"PATH": str(binaries) + os.pathsep + os.environ["PATH"]}):
            result = self.invoke_installed(worker)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["status"], "ok")
        self.assertFalse(sentinel.exists())
        self.assertEqual((self.home / ".agents/skills/example").resolve(), self.repo / ".copilot/skills/example")

    def test_dirty_check_is_readonly_and_does_not_notify(self) -> None:
        worker = self.installed_runtime()
        (self.repo / "local.txt").write_text("keep this work")
        before = snapshot(self.home)
        result = self.invoke_installed(worker, "--check")
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["status"], "skipped")
        self.assertFalse((self.root / "notification.args").exists())
        self.assertEqual(snapshot(self.home), before)

    def test_notification_failure_is_visible_without_touching_user_work(self) -> None:
        worker = self.installed_runtime()
        (self.repo / "local.txt").write_text("keep")
        original = self.notifier

        def failing_notifier():
            binary, capture = original()
            binary.write_text("#!/bin/sh\nexit 1\n")
            return binary, capture

        with patch.object(self, "notifier", side_effect=failing_notifier):
            result = self.invoke_installed(worker)
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIs(json.loads(result.stdout)["notification_sent"], False)
        self.assertEqual((self.repo / "local.txt").read_text(), "keep")

    def test_runtime_snapshot_matches_git_and_rejects_checkout_destination(self) -> None:
        worker = self.installed_runtime()
        current = worker.parent
        self.assertTrue(current.is_symlink())
        for name in ("dotfiles_sync.py", "skill_metadata.py"):
            expected = subprocess.check_output(["git", "show", f"HEAD:scripts/{name}"], cwd=self.repo)
            self.assertEqual((current / name).read_bytes(), expected)
        before = os.readlink(current)
        again = sync.install_runtime(self.repo, self.home, "main")
        self.assertEqual(os.readlink(Path(again["runtime"])), before)
        with self.assertRaises(sync.SyncError):
            sync.install_runtime(self.repo, self.home, "main", runtime_root=self.repo / "unsafe-runtime")
        self.assertFalse((self.repo / "unsafe-runtime").exists())

    def test_runtime_install_fails_and_keeps_the_old_runner_while_another_sync_runs(self) -> None:
        # The README upgrade puts the old job back only when the install exits nonzero.
        current = self.installed_runtime().parent
        self.add_skill("later")
        self.publish()
        self.git(self.repo, "pull", "--ff-only", "origin", "main")
        new_head = self.git(self.repo, "rev-parse", "HEAD")
        runtime_before = snapshot(current.parent)
        installer = self.repo / "scripts/dotfiles_sync.py"
        with sync.run_lock(self.home) as acquired:
            self.assertTrue(acquired)
            refused = self.invoke_installed(installer, "--install-runtime")
            scheduled = self.invoke_installed(current / "dotfiles_sync.py")
        self.assertEqual(refused.returncode, 1, refused.stderr + refused.stdout)
        payload = json.loads(refused.stdout)
        self.assertEqual(payload["status"], "error")
        self.assertIn("another sync is running", payload["error"])
        self.assertEqual(snapshot(current.parent), runtime_before)
        # A scheduled run that overlaps a manual one is harmless, so it must not start to fail.
        self.assertEqual(scheduled.returncode, 0, scheduled.stderr + scheduled.stdout)
        self.assertEqual(json.loads(scheduled.stdout)["status"], "already_running")
        installed = self.invoke_installed(installer, "--install-runtime")
        self.assertEqual(installed.returncode, 0, installed.stderr + installed.stdout)
        self.assertEqual(Path(os.readlink(current)).name, new_head)

    def install_pinned_triage(self, commit: str = "a" * 40) -> Path:
        # The release installer needs launchd and a live reviewer, so this writes the layout it leaves behind.
        release = self.home / ".local/share/dependabot-automerge/releases" / commit
        skill = release / ".copilot/skills/triage-dependabot"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: triage-dependabot\n---\n# Pinned release\n")
        (release / "INSTALL.json").write_text(json.dumps({"source_commit": commit}))
        entry = self.home / ".copilot/skills/triage-dependabot"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.symlink_to(skill, target_is_directory=True)
        return entry

    def publish_installer_skills(self) -> None:
        self.add_skill("triage-dependabot")
        self.add_skill("subagent-monitor")
        self.publish()

    def test_installer_managed_skills_are_accepted_and_left_in_place(self) -> None:
        # Bug: the daily run failed on the entries that two skills' own installers write.
        self.publish_installer_skills()
        monitor.install(self.home, self.root / "monitor-state", bootstrap=False)
        entry = self.install_pinned_triage()
        alias = self.home / ".agents/skills/triage-dependabot"
        alias.symlink_to("../../.copilot/skills/triage-dependabot")
        managed = [self.home / root / name
                   for name in ("subagent-monitor", "triage-dependabot")
                   for root in (".copilot/skills", ".agents/skills")]
        installed = [snapshot(path.parent) for path in managed]
        release, alias_link = os.readlink(entry), os.readlink(alias)
        result = self.run_sync()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["managed"], [str(path) for path in managed])
        self.assertEqual((os.readlink(entry), os.readlink(alias)), (release, alias_link))
        for path, before in zip(managed, installed):
            after = snapshot(path.parent)
            self.assertEqual({key: after[key] for key in before}, before)
        self.assertEqual((self.home / ".agents/skills/example").resolve(), self.repo / ".copilot/skills/example")

    def test_missing_alias_of_a_pinned_skill_links_to_the_release_not_the_checkout(self) -> None:
        self.publish_installer_skills()
        entry = self.install_pinned_triage()
        result = self.run_sync()
        alias = self.home / ".agents/skills/triage-dependabot"
        self.assertEqual(alias.resolve(), entry.resolve())
        self.assertIn(str(alias), result["created"])
        self.assertEqual(self.run_sync()["created"], [])

    def test_entries_that_differ_from_their_installer_layout_stay_conflicts(self) -> None:
        self.publish_installer_skills()
        self.run_sync()
        checkout = self.repo / ".copilot/skills"

        def replace(path: Path, destination: Optional[Path] = None) -> None:
            path.unlink()
            if destination is None:
                path.mkdir()
                (path / "SKILL.md").write_text("my own skill")
            else:
                path.symlink_to(destination, target_is_directory=True)

        def outside_releases(home: Path) -> Path:
            replace(home / ".copilot/skills/triage-dependabot", home / "custom")
            return home / ".copilot/skills/triage-dependabot"

        def wrong_manifest(home: Path) -> Path:
            entry = home / ".copilot/skills/triage-dependabot"
            release = entry.resolve().parents[2]
            (release / "INSTALL.json").write_text(json.dumps({"source_commit": "b" * 40}))
            return entry

        def alias_bypasses_pin(home: Path) -> Path:
            return home / ".agents/skills/triage-dependabot"

        def unmarked_folder(home: Path) -> Path:
            replace(home / ".copilot/skills/subagent-monitor")
            return home / ".copilot/skills/subagent-monitor"

        def marker_under_another_name(home: Path) -> Path:
            entry = home / ".copilot/skills/example"
            replace(entry)
            (entry / "SKILL.md").write_text("<!-- Managed by pi-subagent-monitor. -->")
            return entry

        for change in (outside_releases, wrong_manifest, alias_bypasses_pin, unmarked_folder, marker_under_another_name):
            with self.subTest(change=change.__name__), tempfile.TemporaryDirectory(dir=self.root) as temporary:
                self.home = Path(temporary)
                (self.home / "custom").mkdir()
                (self.home / "custom/SKILL.md").write_text("custom")
                if change is not unmarked_folder and change is not marker_under_another_name:
                    self.install_pinned_triage()
                self.run_sync()
                if change is alias_bypasses_pin:
                    replace(self.home / ".agents/skills/triage-dependabot", checkout / "triage-dependabot")
                target = change(self.home)
                before = snapshot(self.home)
                with self.assertRaisesRegex(sync.SyncError, "link conflicts: .*" + str(target)):
                    self.run_sync()
                self.assertEqual(snapshot(self.home), before)

    def test_fetch_is_retried_until_the_remote_answers(self) -> None:
        # Bug: runs just after a restart failed on their only fetch.
        self.add_skill("second")
        self.publish()
        offline = self.root / "offline.git"
        self.remote.rename(offline)
        waits = []

        def reconnect(seconds: float) -> None:
            waits.append(seconds)
            offline.rename(self.remote)

        with patch.object(sync, "time", SimpleNamespace(sleep=reconnect)):
            result = self.run_sync()
        self.assertEqual(result["head_after"], self.git(self.seed, "rev-parse", "HEAD"))
        self.assertEqual(waits, list(sync.FETCH_RETRY_DELAYS_SECONDS[:1]))

    def test_fast_forward_links_new_skills_and_preserves_existing_links(self) -> None:
        before = self.git(self.repo, "rev-parse", "HEAD")
        self.add_skill("second")
        self.publish()
        result = self.run_sync()
        self.assertNotEqual(before, self.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.git(self.seed, "rev-parse", "HEAD"))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["skills"], 2)
        self.assertEqual(len(result["created"]), 6)
        for root in (self.home / ".copilot/skills", self.home / ".agents/skills"):
            for name in ("example", "second"):
                self.assertEqual((root / name).resolve(), self.repo / ".copilot/skills" / name)
        again = self.run_sync()
        self.assertEqual(again["created"], [])
        self.assertEqual(result["head_after"], again["head_after"])

    def test_shared_fetch_head_cannot_select_an_unmerged_branch(self) -> None:
        self.add_skill("main-skill")
        self.publish()
        expected = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "checkout", "-b", "feature")
        self.add_skill("unmerged")
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-m", "Unmerged feature")
        self.git(self.seed, "push", str(self.remote), "feature")
        original = sync.git

        def interleave_fetch(repository, *arguments):
            output = original(repository, *arguments)
            if arguments[0] == "fetch":
                self.git(repository, "fetch", "origin", "feature")
            return output

        with patch.object(sync, "git", side_effect=interleave_fetch):
            self.run_sync()
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), expected)
        self.assertFalse((self.home / ".agents/skills/unmerged").exists())

    def test_branch_switch_during_fetch_is_detected_before_merge(self) -> None:
        before = self.git(self.repo, "rev-parse", "HEAD")
        self.add_skill("new-main-skill")
        self.publish()
        original = sync.git

        def switch_during_fetch(repository, *arguments):
            output = original(repository, *arguments)
            if arguments[0] == "fetch":
                self.git(repository, "checkout", "-b", "work")
            return output

        with patch.object(sync, "git", side_effect=switch_during_fetch), self.assertRaises(sync.SyncError):
            self.run_sync()
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "work")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), before)
        self.assertFalse((self.repo / ".copilot/skills/new-main-skill").exists())

    def test_dirty_wrong_branch_and_detached_checkouts_are_preserved(self) -> None:
        cases = ("tracked", "staged", "untracked", "branch", "detached")
        for case in cases:
            with self.subTest(case=case):
                self.git(self.repo, "reset", "--hard", "origin/main")
                self.git(self.repo, "checkout", "main")
                extra = self.repo / "new.txt"
                extra.unlink(missing_ok=True)
                if case in ("tracked", "staged"):
                    (self.repo / ".gitignore").write_text("keep this local edit\n")
                    if case == "staged":
                        self.git(self.repo, "add", ".gitignore")
                elif case == "untracked":
                    extra.write_text("keep this local file")
                elif case == "branch":
                    self.git(self.repo, "checkout", "-b", "work")
                else:
                    self.git(self.repo, "checkout", "--detach")
                head = self.git(self.repo, "rev-parse", "HEAD")
                files = snapshot(self.repo)
                with self.assertRaises(sync.SyncError):
                    self.run_sync()
                self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head)
                self.assertEqual(snapshot(self.repo), files)
                self.assertFalse((self.home / ".copilot").exists())

    def test_divergence_never_rebases_or_stashes(self) -> None:
        (self.repo / "local.txt").write_text("local")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "Local work")
        self.add_skill("second")
        self.publish()
        self.git(self.repo, "config", "pull.rebase", "true")
        self.git(self.repo, "config", "rebase.autoStash", "true")
        self.git(self.repo, "config", "merge.autoStash", "true")
        head = self.git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(sync.SyncError):
            self.run_sync()
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(self.repo, "stash", "list"), "")
        self.assertEqual((self.repo / "local.txt").read_text(), "local")
        self.assertFalse((self.home / ".copilot").exists())

    def test_ignored_user_file_cannot_be_overwritten_by_the_update(self) -> None:
        collision = self.repo / "collision.txt"
        collision.write_text("private local content")
        (self.seed / "collision.txt").write_text("upstream content")
        self.git(self.seed, "add", "--force", "collision.txt")
        self.git(self.seed, "commit", "-m", "Add tracked collision")
        self.git(self.seed, "push", str(self.remote), "main")
        before = self.git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(sync.SyncError):
            self.run_sync()
        self.assertEqual(collision.read_text(), "private local content")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), before)

    def test_only_tracked_manifests_are_installed(self) -> None:
        (self.repo / ".git/info/exclude").write_text(".copilot/skills/ignored/\n")
        ignored = self.repo / ".copilot/skills/ignored"
        ignored.mkdir()
        (ignored / "SKILL.md").write_text("not a repository-owned skill")
        result = self.run_sync()
        self.assertEqual(result["skills"], 1)
        self.assertFalse((self.home / ".copilot/skills/ignored").exists())

    def test_existing_files_directories_and_wrong_links_are_never_replaced(self) -> None:
        for kind in ("file", "directory", "wrong-link", "broken-link"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(dir=self.root) as temporary:
                home = Path(temporary)
                target = home / ".copilot/skills/example"
                target.parent.mkdir(parents=True)
                if kind == "file":
                    target.write_text("keep this file")
                elif kind == "directory":
                    target.mkdir()
                    (target / "SKILL.md").write_text("keep my custom skill")
                else:
                    destination = home / "custom"
                    if kind == "wrong-link":
                        destination.mkdir()
                    target.symlink_to(destination, target_is_directory=True)
                before = snapshot(home)
                with self.assertRaises(sync.SyncError):
                    sync.synchronize(self.repo, home, "main")
                self.assertEqual(snapshot(home), before)

    def test_existing_indirect_instruction_link_is_accepted(self) -> None:
        self.run_sync()
        target = self.home / ".pi/agent/AGENTS.md"
        target.unlink()
        target.symlink_to(self.home / ".copilot/copilot-instructions.md")
        raw_target = os.readlink(target)
        self.assertEqual(self.run_sync()["created"], [])
        self.assertEqual(os.readlink(target), raw_target)

    def test_invalid_metadata_blocks_all_new_links(self) -> None:
        self.add_skill("invalid", declared_name="wrong")
        self.publish()
        with self.assertRaises(sync.SyncError):
            self.run_sync()
        self.assertFalse((self.home / ".copilot").exists())
        self.assertFalse((self.home / ".agents").exists())

    def test_missing_tracked_instruction_source_blocks_new_links(self) -> None:
        self.git(self.seed, "rm", ".github/copilot-instructions.md")
        self.git(self.seed, "commit", "-m", "Remove instruction source")
        self.git(self.seed, "push", str(self.remote), "main")
        with self.assertRaisesRegex(sync.SyncError, "instruction source"):
            self.run_sync()
        self.assertFalse((self.home / ".copilot").exists())

    def test_unreachable_remote_preserves_head_and_leaves_links_unchanged(self) -> None:
        before = self.git(self.repo, "rev-parse", "HEAD")
        self.remote.rename(self.root / "offline.git")
        waits = []
        with patch.object(sync, "time", SimpleNamespace(sleep=waits.append)), \
                self.assertRaisesRegex(sync.SyncError, "git fetch failed"):
            self.run_sync()
        self.assertEqual(waits, list(sync.FETCH_RETRY_DELAYS_SECONDS))
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), before)
        self.assertFalse((self.home / ".copilot").exists())

    def test_custom_pi_agent_directory_is_honored(self) -> None:
        agent_dir = self.home / "custom agent"
        result = sync.synchronize(self.repo, self.home, "main", pi_agent_dir=agent_dir)
        self.assertEqual(result["status"], "ok")
        self.assertEqual((agent_dir / "AGENTS.md").resolve(), self.repo / ".github/copilot-instructions.md")
        self.assertFalse((self.home / ".pi").exists())

    def test_file_appearing_during_link_creation_is_preserved(self) -> None:
        target = self.home / ".copilot/skills/example"
        original = Path.symlink_to

        def create_race(path, source, **kwargs):
            if path == target:
                path.write_text("new user file")
            return original(path, source, **kwargs)

        with patch.object(Path, "symlink_to", create_race), self.assertRaises(sync.SyncError):
            self.run_sync()
        self.assertEqual(target.read_text(), "new user file")
        self.assertFalse(target.is_symlink())

    def test_check_does_not_fetch_pull_create_links_or_write_target_files(self) -> None:
        self.add_skill("second")
        self.publish()
        before_repo, before_home = snapshot(self.repo), snapshot(self.home)
        result = self.run_sync(check=True)
        self.assertEqual(result["status"], "attention_required")
        self.assertFalse(result["remote_checked"])
        self.assertEqual(len(result["missing"]), 4)
        self.assertEqual(snapshot(self.repo), before_repo)
        self.assertEqual(snapshot(self.home), before_home)

    def test_in_progress_operations_are_refused(self) -> None:
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "index.lock", "rebase-merge", "rebase-apply"):
            with self.subTest(name=name):
                path = self.repo / ".git" / name
                path.write_text("pending operation")
                with self.assertRaises(sync.SyncError):
                    self.run_sync()
                self.assertEqual(path.read_text(), "pending operation")
                path.unlink()

    def test_lock_excludes_a_second_run_without_removing_the_lock_file(self) -> None:
        lock_path = self.home / "Library/Caches/dotfiles-sync.lock"
        with sync.run_lock(self.home) as acquired:
            self.assertTrue(acquired)
            inode = lock_path.stat().st_ino
            with sync.run_lock(self.home) as again:
                self.assertFalse(again)
        self.assertEqual(lock_path.stat().st_ino, inode)
        with sync.run_lock(self.home) as acquired:
            self.assertTrue(acquired)
            self.assertEqual(lock_path.stat().st_ino, inode)

    def test_real_cli_check_reports_json_and_preserves_missing_links(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", "-m", "scripts.dotfiles_sync", "--repository", str(self.repo), "--home", str(self.home), "--branch", "main", "--check"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "attention_required")
        self.assertEqual(len(payload["missing"]), 4)
        self.assertFalse((self.home / ".copilot").exists())

    def test_successful_command_does_not_stop_its_background_helper(self) -> None:
        started, completed = self.root / "helper-started", self.root / "helper-completed"
        child = f"import time; from pathlib import Path; Path({str(started)!r}).touch(); time.sleep(1); Path({str(completed)!r}).touch()"
        parent = ("import subprocess,sys,time; from pathlib import Path; "
                  f"subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                  f"\nwhile not Path({str(started)!r}).exists(): time.sleep(0.01)\nprint('done')")
        output = sync.run_command([sys.executable, "-c", parent], self.repo, timeout=5)
        self.assertEqual(output, "done\n")
        deadline = time.monotonic() + 5
        while not completed.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(completed.exists(), "successful commands must not kill persistent helpers")

    def test_subprocess_timeout_stops_the_process_group(self) -> None:
        started, completed = self.root / "started", self.root / "completed"
        code = f"import time; from pathlib import Path; Path({str(started)!r}).touch(); time.sleep(5); Path({str(completed)!r}).touch()"
        parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{code!r}]); time.sleep(10)"
        with self.assertRaisesRegex(sync.SyncError, r"^\S+ -c timed out"):
            sync.run_command([sys.executable, "-c", parent], self.repo, timeout=3)
        self.assertTrue(started.exists())
        time.sleep(5.1)
        self.assertFalse(completed.exists())

    def test_actual_plist_reuses_the_existing_daily_label(self) -> None:
        plist = plistlib.loads((ROOT / "LaunchAgents/com.zkoppert.dotfiles-sync.plist").read_bytes())
        self.assertEqual(plist["Label"], "com.zkoppert.dotfiles-sync")
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 9, "Minute": 0})
        self.assertIs(plist["RunAtLoad"], True)
        self.assertEqual(plist["WorkingDirectory"], "/Users/zkoppert/Library/Application Support/dotfiles-sync")
        arguments = plist["ProgramArguments"]
        self.assertIn("/Users/zkoppert/Library/Application Support/dotfiles-sync/runtime/current/dotfiles_sync.py", arguments)
        self.assertNotIn("-m", arguments)
        self.assertIn("-I", arguments)
        self.assertIn("-S", arguments)
        for flag, expected in (
            ("--repository", "/Users/zkoppert/repos/dotfiles"),
            ("--home", plist["EnvironmentVariables"]["HOME"]),
            ("--pi-agent-dir", "/Users/zkoppert/.pi/agent"),
        ):
            self.assertEqual(arguments[arguments.index(flag) + 1], expected)
        self.assertIn("-B", arguments)
        self.assertIn("/opt/homebrew/bin", plist["EnvironmentVariables"]["PATH"])
        self.assertNotIn("-c", plist["ProgramArguments"])


if __name__ == "__main__":
    unittest.main()
