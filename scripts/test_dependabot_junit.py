"""Tests for the trusted JUnit regression judge."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import dependabot_junit as junit


def report(*cases):
    """Return a pytest-shaped JUnit report (testsuites > testsuite > testcase)."""
    body = "".join(
        f'<testcase classname="tests.test_app" name="{name}" time="0.01">'
        f"{outcome}</testcase>"
        for name, outcome in cases
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?><testsuites>'
        f'<testsuite name="pytest" tests="{len(cases)}">{body}</testsuite>'
        "</testsuites>"
    ).encode()


PASSED = report(("test_new_api", ""))
FAILED = report(
    ("test_new_api", '<failure message="assert 1 == 2">assert old() == 2</failure>')
)


class JudgeTests(unittest.TestCase):
    def assertUnproven(self, fixed, probe, reason):
        with self.assertRaises(junit.Unproven) as raised:
            junit.judge(fixed, probe)
        self.assertIn(reason, str(raised.exception))

    def test_same_test_passing_with_fix_and_failing_without_is_proven(self):
        result = junit.judge(PASSED, FAILED)
        self.assertEqual(["tests.test_app::test_new_api"], result["tests"])
        self.assertIn(
            "assert 1 == 2",
            result["failed_without_fix"]["tests.test_app::test_new_api"],
        )

    def test_unproven_regressions_are_rejected(self):
        error = report(("test_new_api", '<error message="boom">x</error>'))
        skipped = report(("test_new_api", '<skipped message="no dep"/>'))
        import_failure = report(
            ("test_new_api", '<failure message="ImportError: no module">x</failure>')
        )
        cases = {
            "no testcase": (report(), FAILED, "no regression testcase"),
            "fixed fails": (FAILED, FAILED, "did not pass on the repaired"),
            "other tests": (
                PASSED,
                report(("test_other", "<failure>x</failure>")),
                "different testcases",
            ),
            "probe error": (PASSED, error, "errored or was skipped"),
            "probe skip": (PASSED, skipped, "errored or was skipped"),
            "probe passes": (PASSED, PASSED, "passed without the production"),
            "structural": (PASSED, import_failure, "import, name, or collection"),
        }
        for name, (fixed, probe, reason) in cases.items():
            with self.subTest(name):
                self.assertUnproven(fixed, probe, reason)

    def test_ambiguous_or_unsafe_reports_are_rejected(self):
        duplicate = report(("test_new_api", ""), ("test_new_api", ""))
        two_outcomes = report(("test_new_api", "<failure/><error/>"))
        doctype = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]>' + PASSED[38:]
        utf16 = PASSED.decode().replace("utf-8", "utf-16").encode("utf-16")
        cases = {
            "duplicate": (duplicate, "ambiguous testcases"),
            "two outcomes": (two_outcomes, "ambiguous testcases"),
            "doctype": (doctype, "declarations"),
            "utf-16": (utf16, "not UTF-8"),
            "nul": (PASSED + b"\x00", "declarations"),
            "malformed": (b"<testsuites>", "not valid XML"),
        }
        for name, (data, reason) in cases.items():
            with self.subTest(name):
                self.assertUnproven(data, FAILED, reason)

    def test_comments_and_cdata_are_still_accepted(self):
        probe = report(
            (
                "test_new_api",
                "<!-- runner note --><failure><![CDATA[assert 1 == 2]]></failure>",
            )
        )
        result = junit.judge(PASSED, probe)
        self.assertIn("assert 1 == 2", str(result["failed_without_fix"]))


class ReadTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_symlink_fifo_and_missing_reports_are_rejected_without_hanging(self):
        target = self.root / "secret"
        target.write_bytes(PASSED)
        (self.root / "link").symlink_to(target)
        os.mkfifo(self.root / "fifo")
        for name in ("link", "fifo", "missing"):
            with self.subTest(name), self.assertRaises(junit.Unproven):
                junit.read(str(self.root / name))

    def test_cli_copies_then_judges_and_reports_the_reason(self):
        fixed, probe = self.root / "fixed.xml", self.root / "probe.xml"
        fixed.write_bytes(PASSED)
        probe.write_bytes(PASSED)
        copied = self.root / "copy.xml"
        self.assertEqual(0, junit.main(["copy", str(fixed), str(copied)]))
        self.assertEqual(PASSED, copied.read_bytes())
        # copy refuses to overwrite an existing destination.
        with self.assertRaises(FileExistsError):
            junit.main(["copy", str(fixed), str(copied)])

        output = io.StringIO()
        with redirect_stdout(output):
            status = junit.main(["judge", str(copied), str(probe)])
        self.assertEqual(1, status)
        self.assertIn("passed without", json.loads(output.getvalue())["error"])

        probe.write_bytes(FAILED)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(0, junit.main(["judge", str(copied), str(probe)]))
        self.assertEqual(
            ["tests.test_app::test_new_api"], json.loads(output.getvalue())["tests"]
        )


if __name__ == "__main__":
    unittest.main()
