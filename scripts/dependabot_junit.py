#!/usr/bin/env python3
"""Judge repair regression evidence from JUnit XML written by candidate tests.

The repair supervisor runs this trusted release copy outside the container.
It proves that the same regression tests passed on the candidate and failed,
not errored, on the original production code.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import xml.etree.ElementTree as ET

MAX_REPORT = 1_000_000
MAX_CASES = 500
MAX_MESSAGE = 1_000
OUTCOMES = ("failure", "error", "skipped")
# These failures show that the test could not exercise production behavior.
STRUCTURAL = re.compile(
    r"\b(?:ImportError|ModuleNotFoundError|NameError|SyntaxError|IndentationError"
    r"|collection error|fixture '[^']*' not found)\b",
    re.IGNORECASE,
)


# Comments and CDATA are allowed; DOCTYPE and ENTITY declarations are not.
DECLARATION = re.compile(r"<!(?!--|\[CDATA\[)")


class Unproven(Exception):
    """The report does not prove a meaningful regression test."""


def read(path: str) -> bytes:
    """Read a regular report file without following a candidate's symlink."""
    try:
        # O_NONBLOCK keeps a candidate-planted FIFO from hanging the supervisor.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise Unproven("the test runner wrote no JUnit report") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REPORT:
            raise Unproven("the JUnit report is not a bounded regular file")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            return handle.read(MAX_REPORT + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def cases(data: bytes) -> dict[str, dict[str, str]]:
    """Map each testcase identity to its single outcome and bounded message."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Unproven("the JUnit report is not UTF-8") from exc
    # Checking decoded text keeps another encoding from hiding a declaration.
    if len(data) > MAX_REPORT or "\x00" in text or DECLARATION.search(text):
        raise Unproven("the JUnit report is oversized or has declarations")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise Unproven("the JUnit report is not valid XML") from exc
    result: dict[str, dict[str, str]] = {}
    for case in root.iter("testcase"):
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        outcomes = [child for child in case if child.tag in OUTCOMES]
        if name in result or len(outcomes) > 1 or len(result) >= MAX_CASES:
            raise Unproven("the JUnit report has ambiguous testcases")
        outcome = outcomes[0] if outcomes else None
        message = ""
        if outcome is not None:
            message = f"{outcome.get('message', '')}\n{outcome.text or ''}".strip()
        result[name] = {
            "outcome": outcome.tag if outcome is not None else "passed",
            "message": message[:MAX_MESSAGE],
        }
    return result


def judge(fixed: bytes, probe: bytes) -> dict[str, object]:
    """Require identical tests: all pass with the fix, some fail without it."""
    repaired, original = cases(fixed), cases(probe)
    if not repaired:
        raise Unproven("no regression testcase ran on the repaired code")
    if any(item["outcome"] != "passed" for item in repaired.values()):
        raise Unproven("a regression testcase did not pass on the repaired code")
    if set(original) != set(repaired):
        raise Unproven("the probe ran different testcases than the repaired run")
    if any(item["outcome"] in {"error", "skipped"} for item in original.values()):
        raise Unproven("a probe testcase errored or was skipped")
    failed = {
        name: item["message"]
        for name, item in sorted(original.items())
        if item["outcome"] == "failure"
    }
    if not failed:
        raise Unproven("the regression tests passed without the production change")
    if any(STRUCTURAL.search(message) for message in failed.values()):
        raise Unproven("a probe failure is an import, name, or collection error")
    return {"tests": sorted(repaired), "failed_without_fix": failed}


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 3 and argv[0] == "copy":
            data = read(argv[1])
            with open(argv[2], "xb") as handle:
                handle.write(data)
            return 0
        if len(argv) == 3 and argv[0] == "judge":
            print(json.dumps(judge(read(argv[1]), read(argv[2])), sort_keys=True))
            return 0
    except Unproven as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    print("usage: dependabot_junit.py copy SRC DEST | judge FIXED PROBE")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
