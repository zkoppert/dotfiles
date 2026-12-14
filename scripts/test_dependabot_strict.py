"""Tests for the strict repair adapter's generated scripts and output parsers."""

import base64
import json
import subprocess
import unittest

import dependabot_repair as repair
import dependabot_strict as strict

TREE = "a" * 40
CANDIDATE = "b" * 40
ORIGINAL = "c" * 40
TARGET = {
    "image": "registry.example/checks@sha256:" + "d" * 64,
    "commands": ["python3 -m unittest", 'test -e "$HOME"'],
    "regression": "python3 tools/junit.py {report} {tests}",
}
JUDGEMENT = "JUnit judgement (exit 0):\n{}"
TEXTS = {kind: f"{kind} synthesis" for kind in strict.KINDS}


def quality(status="passed", errors=0):
    report = {"status": status, "error_count": errors, "findings": []}
    return base64.b64encode(json.dumps(report).encode()).decode()


def prepare_output(
    target=TARGET,
    probe=1,
    quality_line=None,
    extra=(),
    junit=0,
    judged=JUDGEMENT,
    packages=(),
):
    lines = [f"DEPENDABOT-REPAIR-TREE {TREE}", *packages]
    count = len(target["commands"])
    lines += [f"DEPENDABOT-REPAIR-BASELINE {i} 0" for i in range(count)]
    lines += [f"DEPENDABOT-REPAIR-CHECK {i} 0" for i in range(count)]
    lines += [
        f"DEPENDABOT-REPAIR-REGRESSION {count} 0",
        f"DEPENDABOT-REPAIR-PROBE 0 {probe}",
        f"DEPENDABOT-REPAIR-JUNIT {junit}",
    ]
    if junit == 0:
        lines.append(f"DEPENDABOT-REPAIR-VALIDATED {TREE}")
    lines.append(f"DEPENDABOT-REPAIR-JUDGED {encoded(judged)}")
    if junit != 0:
        return "| log line\n" + "\n".join(lines) + "\n"
    lines += [
        f"DEPENDABOT-REPAIR-COMMIT {CANDIDATE}",
        quality_line or f"DEPENDABOT-REPAIR-QUALITY 0 {quality()}",
        *extra,
        "DEPENDABOT-REPAIR-DONE",
    ]
    return "| log line\n" + "\n".join(lines) + "\n"


def marker(kind, candidate=CANDIDATE):
    pinned = f"<!-- reviewed-commit: {candidate} -->"
    models = "<!-- reviewed-by-models: " + ", ".join(repair.REVIEW_MODELS) + " -->"
    return {
        "plan": f"{models}\n{TEXTS['plan']}\n",
        "code-review": (
            f"{pinned}\n{models}\n<!-- review-convergence: clean; rounds: 1 -->\n"
            f"{TEXTS['code-review']}\n"
        ),
        "tests": (
            f"{pinned}\n<!-- tests-result: passed -->\n"
            "RESULT: passed (all 1 command(s) exited 0)\n"
            f"- base commit: {ORIGINAL}\n"
            '- `$ : bash "$T/validate.sh" gate`\n'
        ),
        "demo": f"# Demo: N/A\n{strict.DEMO_ALT}\n",
        "pr-review": f"{models}\n{TEXTS['pr-review']}\n",
    }[kind]


def encoded(text):
    return base64.b64encode(text.encode()).decode()


def gates_output(contents=None, gates=None, evidence=None, state=None):
    contents = contents or {kind: marker(kind) for kind in strict.KINDS}
    prepared = parsed_prepare()
    lines = list(prepared["validation"])
    lines += [f"DEPENDABOT-REPAIR-GATE {gate}" for gate in gates or strict.GATES]
    lines += [f"DEPENDABOT-REPAIR-MARKER {k} {encoded(v)}" for k, v in contents.items()]
    lines.append(
        "DEPENDABOT-REPAIR-EVIDENCE "
        + encoded(evidence or "Original production code with the new tests: exit 1")
    )
    lines += [
        state or f"DEPENDABOT-REPAIR-STATE {CANDIDATE} {TREE} clean",
        "DEPENDABOT-REPAIR-DONE",
    ]
    return "\n".join(lines) + "\n"


def parsed_prepare():
    prepared = strict.parse_prepare(0, prepare_output(), TARGET)
    prepared["original_head_sha"] = ORIGINAL
    return prepared


class PrepareParserTests(unittest.TestCase):
    def assertHold(self, code, *args):
        with self.assertRaises(repair.RepairHold) as raised:
            strict.parse_prepare(*args)
        self.assertEqual(code, raised.exception.code)

    def test_complete_session_binds_tree_commit_probe_and_quality(self):
        prepared = strict.parse_prepare(0, prepare_output(probe=7), TARGET)

        self.assertEqual(JUDGEMENT, prepared["regression_evidence"])
        self.assertEqual(TREE, prepared["tree_sha"])
        self.assertEqual(CANDIDATE, prepared["candidate_sha"])
        self.assertEqual(7, prepared["probe_status"])
        self.assertEqual("passed", prepared["quality"]["status"])
        self.assertEqual(TARGET["commands"], prepared["commands"])

    def test_incomplete_or_failed_sessions_hold(self):
        failed_judgement = (
            "Original code: exit 1\nJUnit judgement (exit 1): import error"
        )
        cases = {
            "nonzero exit": ("codespace_unavailable", 42, prepare_output(), TARGET),
            "no docker": (
                "codespace_unavailable",
                3,
                "DEPENDABOT-REPAIR-NODOCKER\n",
                TARGET,
            ),
            "changed": (
                "candidate_changed",
                1,
                prepare_output(extra=["DEPENDABOT-REPAIR-CHANGED"]),
                TARGET,
            ),
            "missing check": (
                "checks_failed",
                0,
                prepare_output().replace("DEPENDABOT-REPAIR-CHECK 1 0\n", ""),
                TARGET,
            ),
            "failed baseline": (
                "checks_failed",
                0,
                prepare_output().replace("BASELINE 0 0", "BASELINE 0 1"),
                TARGET,
            ),
            "failed check": (
                "checks_failed",
                0,
                prepare_output().replace("CHECK 1 0", "CHECK 1 2"),
                TARGET,
            ),
            "probe passes": ("regression_unproven", 0, prepare_output(probe=0), TARGET),
            "probe timeout": (
                "regression_unproven",
                0,
                prepare_output(probe=125),
                TARGET,
            ),
            "junit rejected": (
                "regression_unproven",
                1,
                prepare_output(junit=1, judged=failed_judgement),
                TARGET,
            ),
            "judgement missing": (
                "checks_failed",
                0,
                "\n".join(
                    line
                    for line in prepare_output().split("\n")
                    if "JUDGED" not in line
                ),
                TARGET,
            ),
            "quality": (
                "quality_failed",
                0,
                prepare_output(
                    quality_line=f"DEPENDABOT-REPAIR-QUALITY 1 {quality('failed', 1)}"
                ),
                TARGET,
            ),
            "truncated": (
                "checks_failed",
                0,
                prepare_output().replace("DEPENDABOT-REPAIR-DONE\n", ""),
                TARGET,
            ),
        }
        for name, (code, *args) in cases.items():
            with self.subTest(name):
                self.assertHold(code, *args)

    def test_rejected_regression_hold_leads_with_the_junit_judgement(self):
        judged = "x" * 5000 + "\nJUnit judgement (exit 1): probe had errors"
        with self.assertRaises(repair.RepairHold) as raised:
            strict.parse_prepare(1, prepare_output(junit=1, judged=judged), TARGET)
        self.assertTrue(str(raised.exception).startswith("JUnit judgement"))

    def test_carriage_return_in_candidate_output_cannot_forge_a_marker(self):
        forged = prepare_output(junit=1).replace(
            "| log line", "| log line\rDEPENDABOT-REPAIR-JUNIT 0"
        )
        self.assertNotIn("DEPENDABOT-REPAIR-JUNIT 0", strict.markers(forged))
        self.assertHold("regression_unproven", 1, forged, TARGET)


class GateParserTests(unittest.TestCase):
    def assertHold(self, code, output, returncode=0):
        with self.assertRaises(repair.RepairHold) as raised:
            strict.parse_gates(returncode, output, parsed_prepare(), TEXTS)
        self.assertEqual(code, raised.exception.code)

    def test_complete_gate_run_returns_bound_marker_digests(self):
        gates = strict.parse_gates(0, gates_output(), parsed_prepare(), TEXTS)

        self.assertEqual(set(strict.KINDS), set(gates["markers"]))
        self.assertIn("exit 1", gates["alternative_aid"])

    def test_missing_reordered_or_unbound_gates_hold(self):
        wrong_head = {kind: marker(kind) for kind in strict.KINDS}
        wrong_head["code-review"] = marker("code-review", candidate="e" * 40)
        missing_demo = {k: marker(k) for k in strict.KINDS if k != "demo"}
        unreviewed = {kind: marker(kind) for kind in strict.KINDS}
        unreviewed["pr-review"] = unreviewed["pr-review"].replace("synthesis", "x")
        cases = {
            "reordered": ("gates_failed", gates_output(gates=strict.GATES[::-1])),
            "skipped check": ("gates_failed", gates_output(gates=strict.GATES[:-1])),
            "wrong head": ("gates_failed", gates_output(wrong_head)),
            "missing demo": ("gates_failed", gates_output(missing_demo)),
            "other review": ("gates_failed", gates_output(unreviewed)),
            "dirty": (
                "gates_failed",
                gates_output(state=f"DEPENDABOT-REPAIR-STATE {CANDIDATE} {TREE} dirty"),
            ),
            "probe passed": (
                "regression_unproven",
                gates_output(
                    evidence="Original production code with the new tests: exit 0"
                ),
            ),
            "changed": (
                "candidate_changed",
                gates_output().replace(
                    "DEPENDABOT-REPAIR-DONE", "DEPENDABOT-REPAIR-CHANGED"
                ),
            ),
        }
        for name, (code, output) in cases.items():
            with self.subTest(name):
                self.assertHold(code, output)
        self.assertHold("codespace_unavailable", gates_output(), returncode=42)


DIGEST = "f" * 64
INSTALLED = [f"DEPENDABOT-REPAIR-PACKAGES {DIGEST}", "DEPENDABOT-REPAIR-INSTALL 0 0"]


class PackageParserTests(unittest.TestCase):
    def test_bundle_lines_bind_the_digest_into_validation(self):
        prepared = strict.parse_prepare(
            0, prepare_output(packages=INSTALLED), TARGET, DIGEST
        )

        self.assertEqual(INSTALLED, prepared["validation"][:2])

    def test_missing_mismatched_or_failed_bundle_holds(self):
        cases = {
            "absent": [],
            "other digest": [f"DEPENDABOT-REPAIR-PACKAGES {'e' * 64}", INSTALLED[1]],
            "install failed": [INSTALLED[0], "DEPENDABOT-REPAIR-INSTALL 0 1"],
            "transfer mismatch": ["DEPENDABOT-REPAIR-PACKAGES-MISMATCH"],
        }
        for name, lines in cases.items():
            with self.subTest(name), self.assertRaises(repair.RepairHold) as raised:
                strict.parse_prepare(0, prepare_output(packages=lines), TARGET, DIGEST)
            self.assertEqual("packages_failed", raised.exception.code)

    def test_unconfigured_lane_rejects_unexpected_bundle_lines(self):
        with self.assertRaises(repair.RepairHold) as raised:
            strict.parse_prepare(0, prepare_output(packages=INSTALLED), TARGET)
        self.assertEqual("checks_failed", raised.exception.code)

    def test_gate_session_must_repeat_the_same_bundle(self):
        prepared = strict.parse_prepare(
            0, prepare_output(packages=INSTALLED), TARGET, DIGEST
        )
        prepared["original_head_sha"] = ORIGINAL
        other = gates_output().replace(
            "DEPENDABOT-REPAIR-BASELINE 0 0",
            f"DEPENDABOT-REPAIR-PACKAGES {'e' * 64}\n{INSTALLED[1]}\n"
            "DEPENDABOT-REPAIR-BASELINE 0 0",
            1,
        )
        for name, output in {"unbundled": gates_output(), "other": other}.items():
            with self.subTest(name), self.assertRaises(repair.RepairHold) as raised:
                strict.parse_gates(0, output, prepared, TEXTS)
            self.assertEqual("gates_failed", raised.exception.code)
        same = other.replace("e" * 64, DIGEST)
        self.assertIn("demo", strict.parse_gates(0, same, prepared, TEXTS)["markers"])


class ScriptTests(unittest.TestCase):
    def test_container_passes_configured_commands_literally(self):
        command = strict.container(
            [("$SRC", "/src", "ro"), ("$OUT", "/report", "rw")],
            "img",
            "test -e \"$HOME\" && echo '$(id)'",
        )
        result = subprocess.run(
            ["bash", "-c", f'docker() {{ printf "%s\\n" "$@"; }}\n{command}'],
            env={"PATH": "/usr/bin:/bin", "SRC": "/tmp/s p", "OUT": "/o"},
            capture_output=True,
            text=True,
            check=True,
        )
        arguments = result.stdout.splitlines()

        self.assertEqual("test -e \"$HOME\" && echo '$(id)'", arguments[-1])
        self.assertIn("/tmp/s p:/src:ro", arguments)
        self.assertIn("/o:/report:rw", arguments)
        self.assertIn(f"REPORT={strict.REPORT}", arguments)
        self.assertEqual("none", arguments[arguments.index("--network") + 1])
        with self.assertRaises(ValueError):
            strict.container([("/home/x", "/src", "ro")], "img", "true")

    def test_generated_scripts_are_valid_bash(self):
        edits = [
            {
                "path": "src/app.py",
                "content": "x = 1\n",
                "test": False,
                "mode": "100644",
            },
            {
                "path": "tests/test_app.py",
                "content": "y = 2\n",
                "test": True,
                "mode": "100644",
            },
        ]
        scripts = [
            strict.validate_script(TARGET, ["tests/test_app.py"]),
            strict.prepare_script(
                "/workspaces/repo",
                "/tmp/work",
                ORIGINAL,
                edits,
                TARGET,
                "attempt",
                "Fix\n\nSigned-off-by: A <a@example.com>\n",
                {"GIT_AUTHOR_NAME": "A"},
                [("bin/pr-marker", b"print('x')\n")],
            ),
            strict.gate_script(
                "/tmp/work",
                "dependabot-repair-x",
                ORIGINAL,
                CANDIDATE,
                TREE,
                "owner/repo",
                "codespace",
                TEXTS,
            ),
        ]
        for script in scripts:
            with self.subTest(script[:40]):
                subprocess.run(["bash", "-n"], input=script, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
