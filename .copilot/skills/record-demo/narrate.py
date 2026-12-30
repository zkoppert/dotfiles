#!/usr/bin/env python3
"""Read a demo script in Zack's AI voice, on this computer, with no network.

Run it with the Python of the mlx-audio tool. Each line of the script becomes
line1.wav, line2.wav and so on in the output folder, and each is transcribed to
check its words. A rerun first removes the earlier lineN.wav files.
Exit codes: 0 all lines match, 1 a line differs, 2 cannot run.
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import sys
import wave
from pathlib import Path

# The one private copy, which another app on this computer also reads.
SAMPLE = Path("~/Library/Application Support/infinitary/own-voice/sample.wav")
VOICE_MODEL = "mlx-community/VoxCPM2-bf16"
CHECK_MODEL = "mlx-community/whisper-large-v3-turbo-asr-fp16"
TAKES = 4


def words(text: str) -> list[str]:
    # A sign or separator changes a number's value, so it stays in the word.
    return re.findall(
        r"(?<![a-z0-9])-?\.?\d+(?:[.,/]\d+)*|[a-z0-9']+(?:(?<=\d)[.,/]\d+)*",
        text.lower().replace("\u2019", "'"),
    )


def read_lines(lines, out: Path, speak, hear) -> int:
    """Keep the closest of several takes of each line. Return how many differ."""
    # Scene audio from an earlier script must not reach this one's demo, even if
    # this run stops part way. Other files in the folder are not ours to remove.
    for old in out.glob("line*.wav"):
        if re.fullmatch(r"line[1-9]\d*\.wav", old.name):
            old.unlink()
    differing = 0
    for number, line in enumerate(lines, 1):
        best = None
        takes = []
        for take in range(TAKES):
            path = out / f"line{number}-take{take + 1}.wav"
            takes.append(path)
            seconds = speak(line, path, take)
            heard = hear(path)
            score = difflib.SequenceMatcher(None, words(line), words(heard)).ratio()
            if best is None or score > best[0]:
                best = (score, path, seconds, heard)
            if score == 1:
                break
        score, path, seconds, heard = best
        path.replace(out / f"line{number}.wav")
        for unused in takes:
            unused.unlink(missing_ok=True)
        result = "matches" if score == 1 else f"DIFFERS, heard: {heard}"
        print(f"line {number}: {seconds:.2f}s, {result}", flush=True)
        differing += score < 1
    return differing


def load_voice(sample: Path):
    """Return the speak and hear functions backed by the local models."""
    # Must be set before mlx_audio loads, or it may reach for the network.
    os.environ["HF_HUB_OFFLINE"] = "1"
    import mlx.core as mx
    import numpy as np
    from mlx_audio.stt.utils import load as load_stt
    from mlx_audio.tts.utils import load as load_tts

    voice = load_tts(VOICE_MODEL)
    checker = load_stt(CHECK_MODEL)

    def speak(text: str, path: Path, take: int) -> float:
        mx.random.seed(11 + take)
        parts = voice.generate(text=text, ref_audio=str(sample))
        audio = np.concatenate([np.array(part.audio).reshape(-1) for part in parts])
        loud = np.where(np.abs(audio) > 0.012)[0]
        if loud.size:
            # Trim silence, but keep a short breath at each end.
            audio = audio[max(0, loud[0] - 2400) : loud[-1] + 4800]
        with wave.open(str(path), "wb") as file:
            file.setnchannels(1)
            file.setsampwidth(2)
            file.setframerate(voice.sample_rate)
            file.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
        return len(audio) / voice.sample_rate

    def hear(path: Path) -> str:
        return checker.generate(str(path), language="en").text.strip()

    return speak, hear


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("script", type=Path, help="text file, one spoken line per scene")
    parser.add_argument("out", type=Path, help="folder for the audio files")
    args = parser.parse_args(argv)

    sample = SAMPLE.expanduser()
    if not sample.is_file():
        print(
            f"No voice sample at {SAMPLE}. Stop and tell Zack. "
            "Do not use another voice or ask for a new recording.",
            file=sys.stderr,
        )
        return 2
    try:
        lines = [line.strip() for line in args.script.read_text("utf-8").splitlines()]
    except OSError as error:
        print(f"Cannot read the script: {error}", file=sys.stderr)
        return 2
    lines = [line for line in lines if line]
    if not lines:
        print(f"No lines to read in {args.script}.", file=sys.stderr)
        return 2
    try:
        args.out.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"Cannot make the output folder: {error}", file=sys.stderr)
        return 2
    try:
        speak, hear = load_voice(sample)
    except ImportError as error:
        print(
            f"Missing voice tool ({error}). Run this with "
            "~/.local/share/uv/tools/mlx-audio/bin/python.",
            file=sys.stderr,
        )
        return 2
    return 1 if read_lines(lines, args.out, speak, hear) else 0


if __name__ == "__main__":
    sys.exit(main())
