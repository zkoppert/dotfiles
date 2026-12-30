"""A release must hold everything it needs and start before anyone pauses the job."""

import contextlib
import errno
import io
import json
import os
import plistlib
import re
import resource
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dependabot_strict
import install_dependabot_release as installer
from install_dependabot_release import (
    FILES,
    install,
    pinned_versions,
    prepare_runtime,
    preview_runtime,
    prove_start,
    runtime_files,
    seal_runtime,
)
from test_dependency_sources import ENV as GIT_ENV

ROOT = Path(__file__).resolve().parents[1]


def write(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def commit(root):
    env = {**GIT_ENV, "GIT_CONFIG_GLOBAL": os.devnull}
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "source"]):
        subprocess.run(["git", *command], cwd=root, env=env, check=True)


def export_committed_release(destination):
    archive = subprocess.check_output(
        ["git", "archive", "HEAD", *runtime_files(ROOT)], cwd=ROOT
    )
    destination.mkdir(parents=True)
    subprocess.run(["tar", "-x", "-C", str(destination)], input=archive, check=True)


def write_python(path, preamble=""):
    write(
        path,
        f'#!/bin/sh\n{preamble}exec {shlex.quote(sys.executable)} "$@"\n',
        0o755,
    )


def write_cli(path, version):
    write(path, f"#!/bin/sh\necho {version}\n", 0o755)


class RuntimePackagingTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for relative in FILES:
            write(self.root / relative, "")

    def test_committed_runtime_modules_are_included_without_tests_or_private_files(
        self,
    ):
        for relative in (
            "scripts/dependency_context.py",
            "scripts/dependency_actions.py",
            "scripts/test_dependency_context.py",
            "scripts/dependency_notes.md",
            "scripts/dependency_helpers/private.py",
            "scripts/unrelated_tool.py",
            ".copilot/private/assignments.py",
        ):
            write(self.root / relative, "")
        commit(self.root)
        self.assertEqual(
            {*FILES, "scripts/dependency_context.py", "scripts/dependency_actions.py"},
            set(runtime_files(self.root)),
        )

    def test_absent_optional_modules_are_not_invented_for_older_snapshots(self):
        commit(self.root)
        self.assertEqual(FILES, runtime_files(self.root))

    def test_imported_modules_are_included_whatever_their_name_or_import_form(self):
        skill = ".copilot/skills/triage-dependabot"
        for relative, source in {
            "scripts/dependabot_scope.py": "import json, plain_guard as guard\n",
            "scripts/plain_guard.py": "def check():\n    from late_policy import RULES\n",
            "scripts/late_policy.py": "import skill_rules.names\n",
            f"{skill}/skill_rules.py": "",
            "scripts/unrelated_tool.py": "import plain_guard\n",
        }.items():
            write(self.root / relative, source)
        commit(self.root)
        self.assertEqual(
            {
                *FILES,
                "scripts/plain_guard.py",
                "scripts/late_policy.py",
                f"{skill}/skill_rules.py",
            },
            set(runtime_files(self.root)),
        )


class RuntimeStartTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = Path(directory.name) / "release"
        export_committed_release(self.runtime)
        dependencies = self.runtime / ".dependabot-runtime"
        write_python(dependencies / "python/bin/python")
        self.cli = dependencies / "node/node_modules/.bin/gh-axi"
        write_cli(self.cli, pinned_versions(self.runtime)[1])

    def test_this_commits_release_starts_with_its_pinned_packages(self):
        prepare_runtime(self.runtime)
        prove_start(self.runtime)

    def test_this_commits_release_holds_every_tool_the_repair_lane_opens(self):
        opened = dependabot_strict.bundle(self.runtime)
        self.assertEqual(dependabot_strict.TOOLS, tuple(name for name, _ in opened))

    def test_missing_module_is_refused_even_when_the_callers_path_supplies_it(self):
        (self.runtime / "scripts/repo_guards.py").unlink()
        with (
            mock.patch.dict(os.environ, {"PYTHONPATH": str(ROOT / "scripts")}),
            self.assertRaisesRegex(
                RuntimeError, "does not start(?s:.*)No module named 'repo_guards'"
            ),
        ):
            prove_start(self.runtime)

    def test_every_pinned_package_and_the_cli_must_match(self):
        wrapper = self.runtime / "bin/triage-dependabot"
        pinned = wrapper.read_text()
        packages, cli_version = pinned_versions(self.runtime)
        self.assertIn("packaging", packages)
        for name in packages:
            wrapper.write_text(re.sub(f"{name}==[0-9.]+", f"{name}==0.0.1", pinned))
            with (
                self.subTest(package=name),
                self.assertRaisesRegex(RuntimeError, "do not match the pinned"),
            ):
                prepare_runtime(self.runtime)
        wrapper.write_text(pinned)
        write_cli(self.cli, f"{cli_version}9")
        with self.assertRaisesRegex(RuntimeError, "CLI version"):
            prepare_runtime(self.runtime)

    def test_release_without_readable_pins_is_refused(self):
        write(self.runtime / "bin/triage-dependabot", "#!/bin/sh\n", 0o755)
        with self.assertRaisesRegex(RuntimeError, "does not pin"):
            prepare_runtime(self.runtime)


class InstallTest(unittest.TestCase):
    """Runs a whole installation of this commit in a scratch home with stand-ins."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # macOS temporary folders sit behind a symlink, and installed paths are real.
        base = Path(directory.name).resolve()
        self.home = base / "home"
        self.source = base / "source"
        self.log = base / "calls.log"
        self.log.touch()
        self.output = io.StringIO()
        self.config = self.home / ".config/dependabot-automerge/config.yml"
        self.releases = self.home / ".local/share/dependabot-automerge/releases"
        self.agent = (
            self.home / "Library/LaunchAgents/com.zkoppert.triage-dependabot.plist"
        )
        self.launcher = self.home / ".local/bin/triage-dependabot"
        self.skill = self.home / ".copilot/skills/triage-dependabot"
        self.set_enabled(True)
        export_committed_release(self.source)
        write(
            self.source / "scripts/test_dependency_review.py",
            f"open({str(self.log)!r}, 'a').write('live reviewer tests\\n')\n",
        )
        commands = base / "commands"
        note = f">> {shlex.quote(str(self.log))}"
        report = {
            "dry_run": True,
            "scope_confirmed": True,
            "errors": [],
            "repositories": ["example/tools"],
            "completed_repositories": ["example/tools"],
        }
        write_python(
            commands / "python",
            f'case "$*" in *"dependabot_automerge.py --dry-run")\n'
            f"  echo preview {note}\n"
            f"  echo {shlex.quote(json.dumps(report))}\n  exit 0 ;;\nesac\n",
        )
        write_cli(commands / "gh-axi", pinned_versions(self.source)[1])
        write(
            commands / "launchctl",
            f'#!/bin/sh\necho "launchctl $1" {note}\n'
            'if [ "$1" = print ]; then echo "Could not find service" >&2; exit 113; fi\n',
            0o755,
        )
        write(
            commands / "repo-guards",
            '#!/bin/sh\necho \'{"profile": "relaxed"}\'\n',
            0o755,
        )
        write(commands / "copilot", f"#!/bin/sh\necho copilot {note}\necho 1\n", 0o755)
        write(
            commands / "gh",
            '#!/bin/sh\nwhile [ $# -gt 0 ]; do\n  if [ "$1" = --prefix ]; then\n'
            '    mkdir -p "$2/node_modules/.bin"\n'
            f'    cp {shlex.quote(str(commands / "gh-axi"))} "$2/node_modules/.bin/"\n'
            "  fi\n  shift\ndone\n",
            0o755,
        )
        write(
            commands / "shell-env",
            "function /opt/homebrew/bin/uv {\n"
            f'  mkdir -p "$4/bin" && cp {shlex.quote(str(commands / "python"))} "$4/bin/"\n'
            "}\n",
        )
        environment = {
            **GIT_ENV,
            "HOME": str(self.home),
            "PATH": f"{commands}:{os.environ['PATH']}",
            "BASH_ENV": str(commands / "shell-env"),
            "TRIAGE_DEPENDABOT_GH": str(commands / "gh"),
        }
        for patch in (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(installer, "COPILOT", commands / "copilot"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def set_enabled(self, value):
        write(self.config, f"enabled: {str(value).lower()}\n")

    def install(self, **options):
        with contextlib.redirect_stdout(self.output):
            install(self.source, **options)

    def calls(self):
        return self.log.read_text().splitlines()

    def assert_nothing_live_was_touched(self):
        self.assertEqual([], self.calls())
        for path in (self.agent, self.launcher, self.skill):
            self.assertFalse(path.exists(), path)

    def test_release_that_cannot_start_is_refused_before_the_pause_request(self):
        with (self.source / "scripts/dependabot_scope.py").open("a") as module:
            module.write("\nimport module_nobody_committed\n")
        commit(self.source)
        with self.assertRaisesRegex(
            RuntimeError, "does not start(?s:.*)module_nobody_committed"
        ):
            self.install()
        self.assert_nothing_live_was_touched()

    def test_running_job_is_asked_to_pause_only_after_the_release_started(self):
        commit(self.source)
        with self.assertRaisesRegex(RuntimeError, "Pause automation"):
            self.install()
        self.assertIn("It starts.", self.output.getvalue())
        self.assert_nothing_live_was_touched()

    def test_stage_only_command_succeeds_while_the_job_runs(self):
        commit(self.source)
        result = subprocess.run(
            [sys.executable, installer.__file__, str(self.source), "--stage-only"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("It starts.", result.stdout)
        self.assertEqual("enabled: true\n", self.config.read_text())
        self.assert_nothing_live_was_touched()

    def test_staged_release_is_installed_after_the_pause(self):
        commit(self.source)
        self.install(stage_only=True)
        self.set_enabled(False)
        self.install()
        self.assertEqual(
            [
                "launchctl print",
                "copilot",
                "live reviewer tests",
                "copilot",
                "preview",
                "launchctl disable",
            ],
            self.calls(),
        )
        (release,) = self.releases.iterdir()
        entry_point = str(release / "bin/triage-dependabot")
        agent = plistlib.loads(self.agent.read_bytes())
        self.assertEqual([entry_point], agent["ProgramArguments"])
        self.assertFalse(agent["RunAtLoad"])
        self.assertIn(entry_point, self.launcher.read_text())
        self.assertEqual(
            release / ".copilot/skills/triage-dependabot", self.skill.resolve()
        )
        self.assertEqual("enabled: false\n", self.config.read_text())

    def routes(self):
        return {
            path.name: os.readlink(path)
            if path.is_symlink()
            else (path.read_text(), path.stat().st_mode & 0o777)
            if path.exists()
            else None
            for path in (self.agent, self.launcher, self.skill)
        }

    def write_previous_routes(self):
        previous = self.releases / "previous/.copilot/skills/triage-dependabot"
        previous.mkdir(parents=True)
        plist = self.home / "checkout/agent.plist"
        write(plist, "previous agent\n")
        write(self.launcher, f"#!/bin/sh\n{installer.MARKER}\n", 0o755)
        for link, target in ((self.agent, plist), (self.skill, previous)):
            link.parent.mkdir(parents=True)
            link.symlink_to(target)

    def fail_last_switch_on_a_full_disk(self):
        """Fail the skill's rename, then refuse every later write but not renames."""
        rename = os.replace
        limits = resource.getrlimit(resource.RLIMIT_FSIZE)

        def replace(source, destination):
            if Path(destination) == self.skill:
                resource.setrlimit(resource.RLIMIT_FSIZE, (0, limits[1]))
                raise OSError(errno.ENOSPC, "No space left on device")
            rename(source, destination)

        commit(self.source)
        self.set_enabled(False)
        with self.assertRaisesRegex(OSError, "No space left"):
            try:
                with mock.patch("os.replace", replace):
                    self.install()
            finally:
                # A test that fails must still be able to write its report.
                resource.setrlimit(resource.RLIMIT_FSIZE, limits)

    def test_failed_switch_returns_every_previous_route(self):
        self.write_previous_routes()
        before = self.routes()
        self.fail_last_switch_on_a_full_disk()
        self.assertEqual(before, self.routes())
        for route in (self.agent, self.launcher, self.skill):
            self.assertEqual([route.name], os.listdir(route.parent))

    def test_failed_switch_returns_a_link_whose_target_is_gone(self):
        self.write_previous_routes()
        self.agent.resolve().unlink()
        before = self.routes()
        self.fail_last_switch_on_a_full_disk()
        self.assertEqual(before, self.routes())

    def test_failed_first_installation_leaves_no_route(self):
        self.fail_last_switch_on_a_full_disk()
        self.assertEqual({None}, set(self.routes().values()))

    def test_unwritable_folder_stops_before_any_route_changes(self):
        self.write_previous_routes()
        before = self.routes()
        commit(self.source)
        self.set_enabled(False)
        self.skill.parent.chmod(0o500)
        self.addCleanup(self.skill.parent.chmod, 0o700)
        with (
            mock.patch(
                "install_dependabot_release.os.replace", wraps=os.replace
            ) as move,
            self.assertRaises(PermissionError),
        ):
            self.install()
        self.assertEqual(before, self.routes())
        switched = {Path(call.args[1]) for call in move.call_args_list}
        self.assertFalse(switched & {self.agent, self.launcher, self.skill})

    def test_release_staged_without_a_needed_module_is_not_reused(self):
        commit(self.source)
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=self.source, text=True
        ).strip()
        write(
            self.releases / revision / "INSTALL.json",
            json.dumps({"source_commit": revision, "sha256": {}}),
        )
        with self.assertRaisesRegex(RuntimeError, "different file list"):
            self.install()
        self.assert_nothing_live_was_touched()


class RuntimePreviewTest(unittest.TestCase):
    def setUp(self):
        self.report = {
            "dry_run": True,
            "scope_confirmed": True,
            "errors": [],
            "repositories": ["example/tools"],
            "completed_repositories": ["example/tools"],
            "decisions": [{"action": "hold"}],
        }

    def preview(self, value, status=0):
        output = value if isinstance(value, str) else json.dumps(value)
        with mock.patch(
            "install_dependabot_release.subprocess.run",
            return_value=subprocess.CompletedProcess([], status, output, ""),
        ):
            return preview_runtime(Path("/example/release"))

    def test_complete_read_only_preview_accepts_normal_policy_holds(self):
        self.assertEqual(self.report, self.preview(self.report))

    def test_failed_preview_cannot_authorize_routing_even_with_a_valid_report(self):
        with self.assertRaisesRegex(RuntimeError, "preview failed"):
            self.preview(self.report, status=1)

    def test_empty_invalid_or_incomplete_previews_cannot_authorize_routing(self):
        cases = [
            "",
            "not JSON",
            {},
            {**self.report, "dry_run": False},
            {**self.report, "scope_confirmed": False},
            {**self.report, "errors": ["lookup failed"]},
            {**self.report, "completed_repositories": []},
        ]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                self.preview(value)


class RuntimePermissionsTest(unittest.TestCase):
    def test_existing_partly_sealed_runtime_is_fully_sealed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "release"
            (root / "scripts").mkdir(parents=True)
            file = root / "scripts/worker.py"
            file.write_text("pass\n")
            file.chmod(0o644)
            try:
                seal_runtime(root)
                self.assertFalse(
                    any(
                        path.stat().st_mode & 0o222 for path in [root, *root.rglob("*")]
                    )
                )
                file.chmod(0o644)
                seal_runtime(root)
                self.assertEqual("pass\n", file.read_text())
                self.assertEqual(0, file.stat().st_mode & 0o222)
            finally:
                for path in [root, *root.rglob("*")]:
                    path.chmod(path.stat().st_mode | 0o700)

    def test_prepared_dependency_links_are_sealed_without_changing_host_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "release"
            dependencies = root / ".dependabot-runtime"
            (dependencies / "node/bin").mkdir(parents=True)
            target = dependencies / "node/cli.js"
            target.write_text("pass\n")
            (dependencies / "node/bin/gh-axi").symlink_to("../cli.js")
            (dependencies / "python/bin").mkdir(parents=True)
            python = Path(directory).resolve() / "host-python"
            write_python(python)
            before = python.stat().st_mode
            (dependencies / "python/bin/python").symlink_to(python)
            # uv names the last link after the interpreter's minor version.
            for name in ("python3", "python3.14"):
                (dependencies / "python/bin" / name).symlink_to("python")
            try:
                with mock.patch.object(installer, "PYTHON", python):
                    seal_runtime(root)
                self.assertEqual(before, python.stat().st_mode)
                self.assertEqual(0, target.stat().st_mode & 0o222)
                self.assertEqual(0, root.stat().st_mode & 0o222)
            finally:
                for path in [root, *root.rglob("*")]:
                    if not path.is_symlink():
                        path.chmod(path.stat().st_mode | 0o700)

    def test_dependency_links_cannot_escape_or_redirect_the_dependency_root(self):
        for root_link in (False, True):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "release"
                root.mkdir()
                outside = Path(directory) / "outside"
                outside.mkdir()
                target = outside / "preserve"
                target.write_text("preserve\n")
                before = target.stat().st_mode
                dependencies = root / ".dependabot-runtime"
                if root_link:
                    dependencies.symlink_to(outside, target_is_directory=True)
                else:
                    dependencies.mkdir()
                    (dependencies / "escape").symlink_to(target)
                with self.assertRaises(RuntimeError):
                    seal_runtime(root)
                self.assertEqual(before, target.stat().st_mode)
                self.assertEqual("preserve\n", target.read_text())

    def test_interpreter_links_must_be_named_for_and_reach_the_trusted_python(self):
        for name, trusted in (("python3.14", False), ("pip", True)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                base = Path(directory).resolve()
                python = base / "host-python"
                write_python(python)
                other = base / "other-python"
                write_python(other)
                link = base / "release/.dependabot-runtime/python/bin" / name
                link.parent.mkdir(parents=True)
                link.symlink_to(python if trusted else other)
                with (
                    mock.patch.object(installer, "PYTHON", python),
                    self.assertRaisesRegex(RuntimeError, "Unexpected symlink"),
                ):
                    seal_runtime(base / "release")

    def test_hard_links_cannot_change_files_outside_the_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "release"
            root.mkdir()
            target = Path(directory) / "outside"
            target.write_text("preserve\n")
            before = target.stat().st_mode
            os.link(target, root / "linked")
            with self.assertRaisesRegex(RuntimeError, "hard link"):
                seal_runtime(root)
            self.assertEqual(before, target.stat().st_mode)

    def test_preparation_failure_stops_installation(self):
        import subprocess

        with tempfile.TemporaryDirectory() as directory:
            with (
                mock.patch(
                    "install_dependabot_release.subprocess.run",
                    side_effect=subprocess.CalledProcessError(42, "prepare"),
                ),
                self.assertRaises(subprocess.CalledProcessError) as error,
            ):
                prepare_runtime(Path(directory))
            self.assertEqual(42, error.exception.returncode)

    def test_incomplete_prepared_runtime_is_not_reused_or_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".dependabot-runtime").mkdir()
            with (
                mock.patch("install_dependabot_release.subprocess.run") as run,
                self.assertRaisesRegex(RuntimeError, "incomplete"),
            ):
                prepare_runtime(root)
            run.assert_not_called()

    def test_runtime_symlinks_are_rejected_without_changing_their_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "release"
            root.mkdir()
            target = Path(directory) / "outside"
            target.write_text("preserve\n")
            (root / "link").symlink_to(target)
            before = target.stat().st_mode
            with self.assertRaises(RuntimeError):
                seal_runtime(root)
            self.assertEqual(before, target.stat().st_mode)
            self.assertEqual("preserve\n", target.read_text())


if __name__ == "__main__":
    unittest.main()
