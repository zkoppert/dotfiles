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

    def test_a_lost_minus_sign_counts_as_a_different_line(self) -> None:
        # From review: -16 and 16 are different loudness targets.
        differing, _, _ = self.read(
            "The target is -16 LUFS.", ["The target is 16 LUFS."]
        )

        self.assertEqual(differing, 1)

    def test_a_number_with_a_moved_separator_is_a_different_line(self) -> None:
        # From review: a misread number must not pass, because nobody listens.
        for script, heard in (
            ("Wait 0.5 seconds.", "Wait 0, 5 seconds."),
            ("Wait .5 seconds.", "Wait 5 seconds."),
            ("It covers 1/2 of them.", "It covers 1.2 of them."),
            ("The limit is 1,000.", "The limit is 1, 000."),
            ("We use v0.5.", "We use v0, 5."),
        ):
            with self.subTest(script=script):
                differing, _, _ = self.read(script, [heard])

                self.assertEqual(differing, 1)

    def test_the_first_take_with_the_right_words_is_kept(self) -> None:
        # A real misreading of "PR number 418" from the same voice model.
        differing, files, _ = self.read(
            "PR number 418", ["PR number four and eight", "PR number 418."]
        )

        self.assertEqual(differing, 0)
        self.assertEqual(files, {"line1.wav": "take 2"})

    def test_a_shorter_rerun_removes_only_the_earlier_scene_audio(self) -> None:
        # From review: line2.wav of an old script must not reach a new demo.
        def speak(text, path, _take):
            path.write_text(text)
            return 5.74

        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            (out / "line-intro.wav").write_text("not made by the script")
            with contextlib.redirect_stdout(io.StringIO()):
                narrate.read_lines(["One.", "Two."], out, speak, Path.read_text)
                narrate.read_lines(["Only."], out, speak, Path.read_text)
            files = {path.name: path.read_text() for path in out.iterdir()}

        self.assertEqual(
            files,
            {"line1.wav": "Only.", "line-intro.wav": "not made by the script"},
        )


def run_narrate(home: str, out: Path, **env: str):
    script = Path(home, "script.txt")
    script.write_text("So this is the PR size guard.\n")
    inherited = {k: v for k, v in os.environ.items() if k != "HF_HUB_OFFLINE"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(script), str(out)],
        env={**inherited, "HOME": home, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def add_empty_sample(home: str) -> None:
    sample = Path(home, str(narrate.SAMPLE)[2:])
    sample.parent.mkdir(parents=True)
    sample.touch()


class CommandTest(unittest.TestCase):
    """Intent: only Zack's voice, made with no network; exit 2 means cannot run."""

    def test_stops_when_this_computer_has_no_sample(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            out = Path(home, "out")
            result = run_narrate(home, out)

            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("No voice sample", result.stderr)
            self.assertFalse(out.exists())

    def test_an_output_path_that_is_a_file_cannot_run(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            add_empty_sample(home)
            out = Path(home, "out")
            out.touch()
            result = run_narrate(home, out)

            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("Cannot make the output folder", result.stderr)

    def test_the_network_is_off_before_any_model_code_loads(self) -> None:
        # Stand-ins for the voice tool print the setting at import time, which
        # is when the real libraries read it.
        report = "import os\nprint('offline', os.environ.get('HF_HUB_OFFLINE'))\n"
        load = report + "def load(_name):\n    raise SystemExit(0)\n"
        with tempfile.TemporaryDirectory() as home:
            add_empty_sample(home)
            tool = Path(home, "tool")
            for name, body in {
                "numpy.py": report,
                "mlx/__init__.py": "",
                "mlx/core.py": report,
                "mlx_audio/__init__.py": "",
                "mlx_audio/stt/__init__.py": "",
                "mlx_audio/stt/utils.py": load,
                "mlx_audio/tts/__init__.py": "",
                "mlx_audio/tts/utils.py": load,
            }.items():
                (tool / name).parent.mkdir(parents=True, exist_ok=True)
                (tool / name).write_text(body)
            result = run_narrate(home, Path(home, "out"), PYTHONPATH=str(tool))

            self.assertEqual(result.stdout.split("\n")[:-1], ["offline 1"] * 4)


if __name__ == "__main__":
    unittest.main()
