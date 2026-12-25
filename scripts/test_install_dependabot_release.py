"""Installation permission checks remain effective when a release is reused."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from install_dependabot_release import (
    FILES,
    prepare_runtime,
    preview_runtime,
    runtime_files,
    seal_runtime,
)


class RuntimePackagingTest(unittest.TestCase):
    def test_committed_runtime_modules_are_included_without_tests_or_private_files(
        self,
    ):
        tracked = (
            "scripts/dependabot_api.py\n"
            "scripts/dependency_context.py\n"
            "scripts/dependency_actions.py\n"
            "scripts/test_dependency_context.py\n"
            "scripts/dependency_notes.md\n"
            "scripts/dependency_helpers/private.py\n"
            ".copilot/private/assignments.py\n"
        )
        with mock.patch(
            "install_dependabot_release.subprocess.check_output", return_value=tracked
        ):
            files = runtime_files(Path("/example/source"))
        self.assertEqual(
            (*FILES, "scripts/dependency_context.py", "scripts/dependency_actions.py"),
            files,
        )

    def test_absent_optional_modules_are_not_invented_for_older_snapshots(self):
        with mock.patch(
            "install_dependabot_release.subprocess.check_output",
            return_value="scripts/test_dependency_context.py\n",
        ):
            self.assertEqual(FILES, runtime_files(Path("/example/source")))

    @unittest.skipUnless(
        os.environ.get("DEPENDABOT_INSTALL_TEST_SOURCE"),
        "Set a candidate checkout for live Git packaging validation",
    )
    def test_real_candidate_head_exports_the_new_context_module(self):
        root = Path(os.environ["DEPENDABOT_INSTALL_TEST_SOURCE"])
        self.assertIn("scripts/dependency_context.py", runtime_files(root))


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
            python = Path("/opt/homebrew/bin/python3").resolve()
            before = python.stat().st_mode
            (dependencies / "python/bin/python").symlink_to(python)
            try:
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
