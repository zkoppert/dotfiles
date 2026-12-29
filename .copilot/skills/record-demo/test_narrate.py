"""Tests for narrate.py. The voice and check models are stood in for."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import narrate

SCRIPT = Path(__file__).with_name("narrate.py")


class ReadLinesTest(unittest.TestCase):
    """Intent: the agent cannot listen, so every line's words are checked."""

    def read(self, line: str, readings: list[str]):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)

            def speak(_text, path, take):
                path.write_text(f"take {take + 1}")
                return 5.74

            def hear(path):
                take = int(path.read_text().split()[1])
                return readings[min(take, len(readings)) - 1]

            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                differing = narrate.read_lines([line], out, speak, hear)
            files = {path.name: path.read_text() for path in out.iterdir()}
        return differing, files, printed.getvalue()

    def test_a_line_heard_differently_is_counted_and_shown(self) -> None:
        # A real reading: the check model writes "eight hundred" as digits.
        heard = (
            "Now it counts the lines that I've added compared to the base "
            "branch, and the limit is 800."
        )
        differing, files, printed = self.read(
            heard.replace("800", "eight hundred"), [heard]
        )

        self.assertEqual(differing, 1)
        self.assertIn(f"DIFFERS, heard: {heard}", printed)
        self.assertEqual(list(files), ["line1.wav"])

    def test_the_first_take_with_the_right_words_is_kept(self) -> None:
        # A real misreading of "PR number 418" from the same voice model.
        differing, files, _ = self.read(
            "PR number 418", ["PR number four and eight", "PR number 418."]
        )

        self.assertEqual(differing, 0)
        self.assertEqual(files, {"line1.wav": "take 2"})


class MissingSampleTest(unittest.TestCase):
    """Intent: only Zack's own voice, never a new recording or another voice."""

    def test_stops_when_this_computer_has_no_sample(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            script = Path(home, "script.txt")
            script.write_text("So this is the PR size guard.\n")
            out = Path(home, "out")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(script), str(out)],
                env={**os.environ, "HOME": home},
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("No voice sample", result.stderr)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
