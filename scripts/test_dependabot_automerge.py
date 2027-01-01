"""Policy, safety, and real CLI-parser contracts for repository-based automation."""

import base64
import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dependabot_alerts as alerts
import dependabot_automerge as bot

REPO = "example/tools"
CONFIG = {
    "enabled": True,
    "organizations": ["example"],
    "repositories": ["other/one"],
    "exclude_repositories": ["example/frozen"],
}


def pull():
    return {
        "number": 7,
        "title": "Bump package from 1.0.0 to 2.0.0",
        "body": "",
        "user": {"login": bot.BOT, "type": "Bot"},
        "state": "open",
        "draft": False,
        "head": {"sha": "abc123", "repo": {"full_name": REPO}},
        "base": {"sha": "base123", "repo": {"full_name": REPO}},
        "mergeable": True,
        "mergeable_state": "clean",
        "html_url": "https://github.com/example/tools/pull/7",
        "auto_merge": None,
    }


class FakeGitHub:
    def __init__(self):
        self.pr = pull()
        self.reviews = []
        self.comments = []
        self.inline_comments = []
        self.checks = [
            {"head_sha": "abc123", "status": "completed", "conclusion": "success"}
        ]
        self.statuses = []
        self.writes = []
        self.merge_response = {"merged": True}
        self.comparison_base = None
        self.files = []

    def request(self, method, path, payload=None, expression="."):
        if method != "GET":
            self.writes.append((method, path, payload))
            return self.merge_response if path.endswith("/merge") else {}
        if "/compare/" in path:
            return {
                "merge_base": self.comparison_base or self.pr["base"]["sha"],
                "files": copy.deepcopy(self.files),
            }
        return copy.deepcopy(self.pr)

    def pages(self, path, expression="."):
        if "/check-runs?" in path:
            return copy.deepcopy(self.checks)
        if path.endswith("/statuses"):
            return copy.deepcopy(self.statuses)
        if path.endswith("/reviews"):
            return copy.deepcopy(self.reviews)
        if path.endswith("/comments"):
            return copy.deepcopy(
                self.inline_comments if "/pulls/" in path else self.comments
            )
        raise AssertionError(path)


class ConfigTests(unittest.TestCase):
    def load(self, content):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yml"
            path.write_text(content)
            return bot.load_config(path)

    def test_exact_repository_and_future_organization_repositories(self):
        config = self.load(
            "enabled: false\norganizations: [Example]\nrepositories: [Other/One]\n"
            "exclude_repositories: [example/frozen]\n"
        )
        for name in ("example/new-repo", "other/one", "EXAMPLE/UPPER"):
            self.assertTrue(bot.in_scope(name, config))
        for name in ("example-extra/tools", "other/two", "example/frozen"):
            self.assertFalse(bot.in_scope(name, config))

    def test_dot_prefixed_repository_can_be_included_and_excluded(self):
        included = self.load("enabled: true\nrepositories: [example/.github]\n")
        self.assertTrue(bot.in_scope("example/.github", included))
        excluded = self.load(
            "enabled: true\norganizations: [example]\n"
            "repositories: [example/.github]\n"
            "exclude_repositories: [Example/.GitHub]\n"
        )
        self.assertFalse(bot.in_scope("example/.github", excluded))
        self.assertTrue(bot.in_scope("example/future-repo", excluded))
        client = mock.Mock()
        client.pages.return_value = [
            {"full_name": "example/.github", "archived": False},
            {"full_name": "example/tools", "archived": False},
        ]
        self.assertEqual(["example/tools"], bot.discover(client, excluded))

    def test_dot_repository_support_does_not_allow_traversal_or_dot_owners(self):
        for name in (
            "example/.",
            "example/..",
            "example/../other",
            "example/.github/other",
            ".example/tools",
            "example/.*",
            "example/.github?ref=main",
        ):
            for key in ("repositories", "exclude_repositories"):
                with (
                    self.subTest(name=name, key=key),
                    self.assertRaises(bot.AutomationError),
                ):
                    self.load(
                        f"enabled: true\norganizations: [example]\n{key}: ['{name}']\n"
                    )
        with self.assertRaises(bot.AutomationError):
            self.load("enabled: true\norganizations: [.example]\n")

    def test_missing_empty_malformed_or_unknown_config_never_broadens_scope(self):
        for content in (
            "",
            "[]",
            "enabled: true",
            "enabled: 'false'\norganizations: [example]",
            "enabled: true\nrepositories: ['example/*']",
            "enabled: true\norganizations: example",
            "enabled: true\norganizations: [example]\nrepository: [other/one]",
        ):
            with self.subTest(content=content), self.assertRaises(bot.AutomationError):
                self.load(content)

    def test_repair_settings_are_optional_off_and_inside_scan_scope(self):
        config = self.load("enabled: true\norganizations: [example]\n")
        self.assertFalse(config["repair"]["enabled"])
        target = (
            "  repositories:\n    Example/Tools:\n"
            "      machine: basicLinux32gb\n      image: img@sha256:" + "a" * 64 + "\n"
            "      commands: [make test]\n"
            "      regression: python -m pytest --junitxml={report} {tests}\n"
            "      checkout: /operator/tools\n"
        )
        config = self.load(
            "enabled: true\norganizations: [example]\nrepair:\n  enabled: true\n"
            + target
        )
        self.assertEqual(
            ["make test"], config["repair"]["repositories"][REPO]["commands"]
        )
        with self.assertRaises(bot.AutomationError):
            self.load(
                "enabled: true\norganizations: [example]\nrepair:\n  enabled: 1\n"
            )
        # A complete target still fails when the scan excludes its repository.
        with self.assertRaisesRegex(bot.AutomationError, "inside the scan scope"):
            self.load(
                "enabled: true\norganizations: [example]\n"
                "exclude_repositories: [example/tools]\nrepair:\n" + target
            )

    def test_discovery_includes_exact_repos_and_filters_archived_and_foreign(self):
        client = mock.Mock()
        client.pages.return_value = [
            {"full_name": name, "archived": archived}
            for name, archived in [
                (REPO, False),
                ("example/frozen", False),
                ("example/old", True),
                ("foreign/repo", False),
            ]
        ]
        self.assertEqual([REPO, "other/one"], bot.discover(client, CONFIG))

    def test_disabled_config_stops_before_github(self):
        with (
            mock.patch.object(
                bot, "load_config", return_value={**CONFIG, "enabled": False}
            ),
            mock.patch.object(bot, "GitHub") as client,
        ):
            self.assertEqual(0, bot.main([]))
        client.assert_not_called()


def action_allow(name, old_sha, new_sha, changes=None):
    """Allow verdict whose evidence is one direct Action pair."""
    dependency = {
        "ecosystem": "actions",
        "name": name,
        "old_sha": old_sha,
        "new_sha": new_sha,
        "references": [{"selector": "jobs.build.steps[0].uses"}],
        **(changes or {}),
    }
    return {
        "decision": "allow",
        "summary": "Reviewed",
        "evidence": {"dependencies": [dependency]},
    }


FLOW_OLD = "65a65fc" + "0" * 33
FLOW_NEW = "1a2b3c4" + "0" * 33


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeGitHub()
        self.reviewer = mock.patch.object(
            bot, "review", return_value={"decision": "allow", "summary": "Reviewed"}
        )
        self.review = self.reviewer.start()
        self.addCleanup(self.reviewer.stop)

    def handle(self, dry_run=False):
        def review_with_ci(client, repo, pr):
            verdict = copy.deepcopy(self.review(client, repo, pr))
            if isinstance(verdict, dict) and verdict.get("decision") == "allow":
                evidence = verdict.setdefault("evidence", {})
                context = evidence.setdefault("consumer_context", {})
                if not {"head_sha", "checks", "statuses"} <= context.keys():
                    for key, value in bot.collect_ci_context(
                        client, repo, pr["head"]["sha"]
                    ).items():
                        context.setdefault(key, value)
                evidence.setdefault("dependencies", [])
            return verdict

        with mock.patch.object(bot, "review", side_effect=review_with_ci):
            return bot.handle(self.client, CONFIG, REPO, 7, "operator", dry_run)

    def test_all_stable_upgrade_kinds_are_eligible_without_a_coverage_setting(self):
        for target, kind in (
            ("1.0.1", "patch"),
            ("1.1.0", "minor"),
            ("2.0.0", "major"),
        ):
            self.client.pr["title"] = f"Bump package from 1.0.0 to {target}"
            result = self.handle(dry_run=True)
            self.assertEqual(("merge", kind), (result["action"], result["bump"]))
        self.assertEqual([], self.client.writes)

    def test_commit_id_action_titles_reach_review_but_other_unknowns_hold(self):
        # A pin with no version comment has no semver to read.
        for title, name, old, new in (
            (
                "build(deps): bump peter-evans/create-issue-from-file from "
                "c7bfcaa41a0dac97aa46625b35ca8cf979ae0f90 to "
                "317443de07254248210a7c9e4ecd6633ed4822fa",
                "peter-evans/create-issue-from-file",
                "c7bfcaa41a0dac97aa46625b35ca8cf979ae0f90",
                "317443de07254248210a7c9e4ecd6633ed4822fa",
            ),
            (
                "chore(deps): bump example/flow from `65a65fc` to `08a4c22`",
                "example/flow",
                "65a65fc" + "1" * 33,
                "08a4c22" + "2" * 33,
            ),
            (
                "Bump example/flow/.github/workflows/x.yml from abcdef1234 to 0123456789ab",
                "example/flow",
                "abcdef1234" + "3" * 30,
                "0123456789ab" + "4" * 28,
            ),
            (
                "Bump actions/checkout from abcdef1 to fedcba2 in /.github/workflows",
                "actions/checkout",
                "abcdef1" + "5" * 33,
                "fedcba2" + "6" * 33,
            ),
        ):
            with self.subTest(title=title):
                self.client.pr["title"] = title
                self.review.return_value = action_allow(name, old, new)
                result = self.handle(dry_run=True)
                self.assertEqual("merge", result["action"])
        self.assertEqual([], self.client.writes)
        for title in (
            "Bump package to the latest",
            "Bump the actions group with 2 updates",
            "Bump actions/checkout from abcdef1 to fedcba2 and more",
            "build(deps): bump example/flow from `65a65fc to `08a4c22`",
            "bump example/flow from 65a65fc to 08a4c22 (rc1)",
            "Bump example/flow from abcdefg to fedcba2",
        ):
            with self.subTest(title=title):
                self.client.pr["title"] = title
                result = self.handle(dry_run=True)
                self.assertEqual(
                    ("hold", "prerelease or unknown upgrade"),
                    (result["action"], result["reason"]),
                )

    def test_commit_id_titles_keep_the_prerelease_check_and_need_action_evidence(self):
        # 1a2b3c4 reads like a prerelease suffix (digits, a, digit) in the
        # title and in the body Dependabot writes.
        title = "build(deps): bump example/flow from 65a65fc to 1a2b3c4"
        self.client.pr["title"] = title
        self.client.pr["body"] = (
            "Bumps [example/flow](https://github.com/example/flow) "
            "from 65a65fc to 1a2b3c4."
        )
        self.review.return_value = action_allow("example/flow", FLOW_OLD, FLOW_NEW)
        self.assertEqual("merge", self.handle(dry_run=True)["action"])
        self.client.pr["body"] = "Bumps example/flow from 1.0.0 to 2.0.0-rc1"
        held = self.handle(dry_run=True)
        self.assertEqual(
            ("hold", "prerelease or unknown upgrade"), (held["action"], held["reason"])
        )
        self.client.pr["body"] = ""
        wrong = {
            "other repository": {"name": "example/other"},
            "other old commit": {"old_sha": "9" * 40},
            "other new commit": {"new_sha": "9" * 40},
            "nested pair only": {"references": [{"selector": "nested:a/b.yml"}]},
            "other ecosystem": {"ecosystem": "npm"},
        }
        for name, changes in wrong.items():
            with self.subTest(name=name):
                self.review.return_value = action_allow(
                    "example/flow", FLOW_OLD, FLOW_NEW, changes
                )
                result = self.handle(dry_run=True)
                self.assertEqual(
                    ("hold", "commit-id title needs Action-only review evidence"),
                    (result["action"], result["reason"]),
                )
        self.review.return_value = {
            "decision": "allow",
            "summary": "Reviewed",
            "evidence": {"dependencies": []},
        }
        self.assertEqual("hold", self.handle(dry_run=True)["action"])

    def test_prerelease_text_is_masked_only_where_it_is_a_title_id_echo(self):
        # A title id inside a longer version token, or a hex run elsewhere in
        # the title, is not an echo of the commit id and keeps its prerelease
        # match.
        self.review.return_value = action_allow("example/flow", FLOW_OLD, FLOW_NEW)
        for title, body in (
            ("build(deps): bump example/flow from 65a65fc to 1234b12", "to 1.2.1234b12"),
            ("build(to 20251203-rc1): bump example/flow from 65a65fc to 1a2b3c4", ""),
        ):
            with self.subTest(title=title):
                self.client.pr["title"] = title
                self.client.pr["body"] = body
                result = self.handle(dry_run=True)
                self.assertEqual(
                    ("hold", "prerelease or unknown upgrade"),
                    (result["action"], result["reason"]),
                )
        self.client.pr["title"] = "build(deps): bump example/flow from 65a65fc to 1a2b3c4"
        for body in ("from 65a65fc to 1a2b3c4.", "to `1a2b3c4`"):
            with self.subTest(body=body):
                self.client.pr["body"] = body
                self.assertEqual("merge", self.handle(dry_run=True)["action"])
        # A longer value that merely starts with the title id is a different
        # token. It is never masked, so a prerelease-looking full echo holds.
        for body in ("to 1a2b3c4" + "0" * 33 + ".", "to 1a2b3c4b2"):
            with self.subTest(body=body):
                self.client.pr["body"] = body
                result = self.handle(dry_run=True)
                self.assertEqual(
                    ("hold", "prerelease or unknown upgrade"),
                    (result["action"], result["reason"]),
                )
        # A joined suffix on an exact title id is still a version, not an echo.
        for title_id, body in (
            ("12345b2", "to 12345b2+linux.1"),
            ("12345b2", "to 12345b2~1"),
            ("12345b2", "to 12345b2^1"),
            ("12345b2", "to 12345b2/x"),
            ("12345b2", "to 12345b2:1"),
            ("1234567", "to 1234567.dev1"),
        ):
            with self.subTest(joined=body):
                self.setUp()
                self.client.pr["title"] = (
                    f"Bump example/flow from 65a65fc to {title_id}"
                )
                self.client.pr["body"] = body
                self.review.return_value = action_allow(
                    "example/flow", FLOW_OLD, title_id + "0" * (40 - len(title_id))
                )
                result = self.handle()
                self.assertEqual(
                    ("hold", "prerelease or unknown upgrade"),
                    (result["action"], result["reason"]),
                )
                self.review.assert_not_called()
                self.assertEqual([], self.client.writes)
        self.client.pr["title"] = "Bump example/flow from 65a65fc to 1234567"
        self.client.pr["body"] = "to 1234567b2"
        self.review.return_value = action_allow(
            "example/flow", FLOW_OLD, "1234567" + "0" * 33
        )
        result = self.handle()
        self.assertEqual(
            ("hold", "prerelease or unknown upgrade"),
            (result["action"], result["reason"]),
        )
        self.assertEqual([], self.client.writes)

    def test_commit_id_titles_wait_without_a_write_when_not_current_and_passing(self):
        self.client.pr["title"] = (
            "build(deps): bump example/flow from 65a65fc to 1a2b3c4"
        )
        self.review.return_value = action_allow("example/flow", FLOW_OLD, FLOW_NEW)
        cases = {
            "behind": lambda: self.client.pr.update(mergeable_state="behind"),
            "dirty": lambda: self.client.pr.update(mergeable_state="dirty"),
            "failing": lambda: self.client.checks[0].update(conclusion="failure"),
            "failing on an older base": lambda: (
                self.client.checks[0].update(conclusion="failure"),
                setattr(self.client, "comparison_base", "older-base"),
            ),
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                self.setUp()
                self.client.pr["title"] = (
                    "build(deps): bump example/flow from 65a65fc to 1a2b3c4"
                )
                change()
                result = self.handle()
                self.assertEqual(
                    ("hold", bot.COMMIT_ID_WAITS), (result["action"], result["reason"])
                )
                self.assertEqual([], self.client.writes)
                self.review.assert_not_called()

    def test_commit_id_action_title_still_needs_the_review_to_allow_it(self):
        self.client.pr["title"] = (
            "build(deps): bump actions/checkout from `abcdef1` to `fedcba2`"
        )
        self.review.side_effect = bot.ReviewBlocked(
            "stable version identity is unresolved", "identity_unresolved"
        )
        result = self.handle()
        self.assertEqual("hold", result["action"])
        self.assertEqual("identity_unresolved", result["reason_code"])
        self.assertEqual([], self.client.writes)

    def test_same_head_ci_change_after_review_prevents_approval_and_merge(self):
        self.client.checks[0]["name"] = "lint"
        self.client.checks.append({**self.client.checks[0], "name": "tests"})
        proof = {
            "head_sha": "abc123",
            "checks": copy.deepcopy(self.client.checks),
            "statuses": [],
        }

        def review_then_change(*args):
            self.client.checks[0]["conclusion"] = "skipped"
            return {
                "decision": "allow",
                "summary": "Reviewed",
                "evidence": {"dependencies": [], "consumer_context": proof},
            }

        self.review.side_effect = review_then_change
        result = self.handle()
        self.assertEqual("wait", result["action"])
        self.assertIn("CI evidence changed", result["reason"])
        self.assertEqual([], self.client.writes)

    def test_same_head_ci_change_after_approval_prevents_the_merge_write(self):
        self.client.checks[0]["name"] = "lint"
        self.client.checks.append({**self.client.checks[0], "name": "tests"})
        self.review.return_value = {
            "decision": "allow",
            "summary": "Reviewed",
            "evidence": {
                "dependencies": [],
                "consumer_context": {
                    "head_sha": "abc123",
                    "checks": copy.deepcopy(self.client.checks),
                    "statuses": [],
                },
            },
        }
        request = self.client.request

        def approve_then_change(method, path, *args, **kwargs):
            result = request(method, path, *args, **kwargs)
            if method == "POST" and path.endswith("/reviews"):
                self.client.checks[0]["conclusion"] = "skipped"
            return result

        with mock.patch.object(self.client, "request", side_effect=approve_then_change):
            result = self.handle()
        self.assertEqual("wait", result["action"])
        self.assertIn("CI evidence changed", result["reason"])
        self.assertEqual(
            [("POST", f"/repos/{REPO}/pulls/7/reviews")],
            [write[:2] for write in self.client.writes],
        )

    def test_matching_but_nonpassing_reviewed_ci_never_authorizes_either_write(self):
        for conclusion in ("failure", None):
            for approved in (False, True):
                with self.subTest(conclusion=conclusion, approved=approved):
                    self.client = FakeGitHub()
                    self.client.checks[0]["name"] = "lint"
                    self.client.checks.append(
                        {**self.client.checks[0], "name": "tests"}
                    )
                    checks = copy.deepcopy(self.client.checks)
                    checks[0].update(
                        conclusion=conclusion,
                        status="in_progress" if conclusion is None else "completed",
                    )
                    producer = FakeGitHub()
                    producer.checks = copy.deepcopy(checks)
                    proof = bot.collect_ci_context(producer, REPO, "abc123")
                    self.review.return_value = {
                        "decision": "allow",
                        "summary": "Source reviewed",
                        "evidence": {"dependencies": [], "consumer_context": proof},
                    }
                    if approved:
                        self.client.reviews = [
                            {
                                "user": {"login": "operator", "type": "User"},
                                "state": "APPROVED",
                                "commit_id": "abc123",
                                "body": "<!-- dependabot-automerge:review:abc123 -->",
                            }
                        ]
                    pages = self.client.pages
                    reads = 0

                    def current_snapshot(
                        path,
                        expression=".",
                        *,
                        approved=approved,
                        checks=checks,
                        pages=pages,
                    ):
                        nonlocal reads
                        if "/check-runs?" in path:
                            reads += 1
                            if reads == (4 if approved else 3):
                                return copy.deepcopy(checks)
                        return pages(path, expression)

                    with mock.patch.object(
                        self.client, "pages", side_effect=current_snapshot
                    ):
                        result = self.handle()
                    self.assertEqual("wait", result["action"])
                    self.assertEqual([], self.client.writes)

    def test_an_allow_without_reviewed_ci_evidence_never_authorizes_a_write(self):
        self.review.return_value = {"decision": "allow", "summary": "Missing evidence"}
        with self.assertRaisesRegex(
            bot.AutomationError, "lacks current-head CI evidence"
        ):
            bot.handle(self.client, CONFIG, REPO, 7, "operator", False)
        self.assertEqual([], self.client.writes)

    def test_reports_never_publish_the_consumer_configuration_payload(self):
        self.review.return_value = {
            "decision": "allow",
            "summary": "Reviewed",
            "findings": [],
            "evidence": {
                "dependencies": [],
                "consumer_context": {
                    "files": [{"content": "private-configuration-canary"}]
                },
            },
        }
        result = self.handle(dry_run=True)
        self.assertEqual("merge", result["action"])
        self.assertNotIn("private-configuration-canary", json.dumps(result))
        self.assertNotIn("evidence", result["security_review"])
        self.assertEqual([], self.client.writes)

    def test_security_findings_or_incomplete_review_prevent_all_writes(self):
        self.review.return_value = {
            "decision": "hold",
            "summary": "New credential exfiltration",
        }
        self.assertEqual("hold", self.handle()["action"])
        for error in (
            ValueError("missing upstream source"),
            FileNotFoundError("copilot missing"),
            OSError("cache unavailable"),
        ):
            self.review.side_effect = error
            self.assertEqual("hold", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_typed_review_failure_holds_without_approval_and_records_fixed_identity(
        self,
    ):
        self.review.side_effect = bot.ReviewBlocked(
            "private source path and diagnostic", "large_review_required"
        )
        result = self.handle()
        self.assertEqual("hold", result["action"])
        self.assertEqual("large_review_required", result["reason_code"])
        self.assertEqual("size", result["review_stage"])
        self.assertIn("private source path", result["reason"])
        self.assertEqual([], self.client.writes)

    def test_reports_keep_review_identity_without_copying_source_patches(self):
        self.review.return_value = {
            "decision": "allow",
            "summary": "Reviewed",
            "evidence_sha256": "digest",
            "evidence": {
                "consumer_patches": ["sensitive_diff"],
                "dependencies": [
                    {"name": "package", "new_sha": "new", "patches": ["sensitive_diff"]}
                ],
            },
        }
        result = self.handle(dry_run=True)
        self.assertNotIn("sensitive_diff", json.dumps(result))
        self.assertEqual("digest", result["security_review"]["evidence_sha256"])
        self.assertEqual("new", result["security_review"]["dependencies"][0]["new_sha"])

    def test_merge_and_approval_use_the_evaluated_commit(self):
        result = self.handle()
        self.assertEqual("merged", result["action"])
        self.assertEqual(
            [
                (
                    "POST",
                    f"/repos/{REPO}/pulls/7/reviews",
                    {
                        "event": "APPROVE",
                        "commit_id": "abc123",
                        "body": "<!-- dependabot-automerge:review:abc123 -->",
                    },
                ),
                (
                    "PUT",
                    f"/repos/{REPO}/pulls/7/merge",
                    {"sha": "abc123", "merge_method": "squash"},
                ),
            ],
            self.client.writes,
        )

    def test_no_checks_skipped_checks_failing_pending_or_wrong_commit_never_approve(
        self,
    ):
        scenarios = [
            [],
            [{"head_sha": "abc123", "status": "completed", "conclusion": "skipped"}],
            [{"head_sha": "abc123", "status": "completed", "conclusion": "failure"}],
            [{"head_sha": "different", "status": "completed", "conclusion": "success"}],
        ]
        for checks in scenarios:
            self.client.checks = checks
            self.assertEqual("hold", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_pending_ci_waits_without_reviewing_or_approving(self):
        self.client.checks = [
            {"head_sha": "abc123", "status": "in_progress", "conclusion": None}
        ]
        self.assertEqual("wait", self.handle()["action"])
        self.review.assert_not_called()
        self.assertEqual([], self.client.writes)

    def test_known_failures_take_precedence_over_pending_checks(self):
        scenarios = [
            (
                [
                    {
                        "head_sha": "abc123",
                        "status": "completed",
                        "conclusion": "failure",
                    },
                    {"head_sha": "abc123", "status": "in_progress", "conclusion": None},
                ],
                [],
            ),
            (
                [{"head_sha": "abc123", "status": "in_progress", "conclusion": None}],
                [{"context": "integration", "state": "failure"}],
            ),
        ]
        for checks, statuses in scenarios:
            self.client.checks, self.client.statuses = checks, statuses
            result = self.handle()
            self.assertEqual("hold", result["action"])
            self.assertEqual(
                1,
                len(
                    alerts.actionable(
                        {
                            "decisions": [result],
                            "errors": [],
                            "scope_confirmed": True,
                            "scope": CONFIG,
                        }
                    )
                ),
            )
        self.review.assert_not_called()
        self.assertEqual([], self.client.writes)

    def test_inline_human_replies_stop_automation_even_without_a_new_review(self):
        self.client.inline_comments = [
            {
                "user": {"login": "human", "type": "User"},
                "in_reply_to_id": 1,
                "body": "Please wait.",
            }
        ]
        result = self.handle()
        self.assertEqual("hold", result["action"])
        self.assertIn("inline review", result["reason"])
        self.review.assert_not_called()
        self.assertEqual([], self.client.writes)

    def test_existing_auto_merge_blocks_rebases_and_pending_ci_before_actions(self):
        self.client.pr["auto_merge"] = {"enabled_by": {"login": "human"}}
        for state in ("behind", "dirty", "clean"):
            self.client.pr["mergeable_state"] = state
            self.client.checks = [
                {"head_sha": "abc123", "status": "in_progress", "conclusion": None}
            ]
            result = self.handle()
            self.assertEqual("hold", result["action"])
            self.assertIn("deferred auto-merge", result["reason"])
        self.review.assert_not_called()
        self.assertEqual([], self.client.writes)

    def test_latest_legacy_status_failure_blocks_even_with_passing_checks(self):
        self.client.statuses = [
            {"context": "tests", "state": "failure"},
            {"context": "tests", "state": "success"},
        ]
        self.assertEqual("hold", self.handle()["action"])
        self.client.statuses.reverse()
        self.assertEqual("merge", self.handle(dry_run=True)["action"])
        self.assertEqual([], self.client.writes)

    def test_unsafe_pr_states_never_mutate(self):
        for change in (
            {"draft": True},
            {"state": "closed"},
            {"title": "Bump package from 1.0.0 to 2.0.0-beta.1"},
            {"title": "Update dependencies"},
            {"auto_merge": {"enabled_by": {}}},
            {"user": {"login": bot.BOT, "type": "User"}},
            {"head": {"sha": "abc123", "repo": {"full_name": "foreign/repo"}}},
        ):
            self.client.pr = {**pull(), **change}
            self.assertEqual("hold", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_human_comment_or_own_request_for_changes_never_approve(self):
        for item in (
            {"user": {"login": "human", "type": "User"}, "body": "Please wait"},
            {
                "user": {"login": "operator", "type": "User"},
                "state": "CHANGES_REQUESTED",
            },
        ):
            self.client.reviews = [item]
            self.assertEqual("hold", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_manual_activity_from_the_automation_account_also_stops_merges(self):
        actor = {"login": "operator", "type": "User"}
        self.client.comments = [{"user": actor, "body": "Do not merge this yet."}]
        self.assertEqual("hold", self.handle()["action"])
        self.client.comments = []
        self.client.reviews = [
            {
                "user": actor,
                "state": "APPROVED",
                "commit_id": "abc123",
                "body": "Looks good",
            }
        ]
        self.assertEqual("hold", self.handle()["action"])
        self.review.assert_not_called()
        self.assertEqual([], self.client.writes)

    def test_reuses_current_approval_but_not_approval_on_an_old_commit(self):
        self.client.reviews = [
            {
                "user": {"login": "operator", "type": "User"},
                "state": "APPROVED",
                "commit_id": "abc123",
                "body": "<!-- dependabot-automerge:review:abc123 -->",
            }
        ]
        self.handle()
        self.assertEqual(1, len(self.client.writes))
        self.client.writes.clear()
        self.client.reviews[0]["commit_id"] = "old"
        self.client.reviews[0]["body"] = "<!-- dependabot-automerge:review:old -->"
        self.handle()
        self.assertEqual(2, len(self.client.writes))

    def test_base_changes_stop_actions_before_and_after_approval(self):
        for after_approval in (False, True):
            self.client = FakeGitHub()
            original = self.client.request
            reads = 0

            def request(
                method,
                path,
                *args,
                original=original,
                after_approval=after_approval,
                **kwargs,
            ):
                nonlocal reads
                value = original(method, path, *args, **kwargs)
                if method == "GET":
                    reads += 1
                    if (after_approval and self.client.writes) or (
                        not after_approval and reads == 2
                    ):
                        value["base"]["sha"] = "changed-base"
                return value

            self.client.request = request
            if after_approval:
                with self.assertRaises(bot.AutomationError):
                    self.handle()
            else:
                self.assertEqual("wait", self.handle()["action"])
            self.assertEqual(
                ["POST"] if after_approval else [],
                [method for method, _, _ in self.client.writes],
            )

    def test_head_change_between_evaluation_and_refresh_stops_all_writes(self):
        original = self.client.request
        calls = 0

        def request(*args, **kwargs):
            nonlocal calls
            calls += 1
            result = original(*args, **kwargs)
            if calls == 2:
                result["head"]["sha"] = "changed"
            return result

        self.client.request = request
        result = self.handle()
        self.assertEqual("wait", result["action"])
        self.assertEqual({}, alerts.actionable({"decisions": [result], "errors": []}))
        self.assertEqual([], self.client.writes)

    def test_title_change_between_evaluation_and_refresh_stops_all_writes(self):
        original = self.client.request
        calls = 0

        def request(*args, **kwargs):
            nonlocal calls
            calls += 1
            result = original(*args, **kwargs)
            if calls == 2:
                result["title"] = "build(deps): bump example/flow from 65a65fc to 1a2b3c4"
            return result

        self.client.request = request
        result = self.handle()
        self.assertEqual("wait", result["action"])
        self.assertEqual([], self.client.writes)

    def test_title_change_after_approval_never_reaches_merge(self):
        original = self.client.request

        def request(method, path, *args, **kwargs):
            value = original(method, path, *args, **kwargs)
            if method == "GET" and self.client.writes:
                value["title"] = "Bump something else"
            return value

        self.client.request = request
        with self.assertRaises(bot.AutomationError):
            self.handle()
        self.assertEqual(["POST"], [method for method, _, _ in self.client.writes])

    def test_pending_ci_during_review_refresh_waits_without_an_alert(self):
        original = self.client.request
        calls = 0

        def request(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.client.checks = [
                    {"head_sha": "abc123", "status": "in_progress", "conclusion": None}
                ]
            return original(*args, **kwargs)

        self.client.request = request
        result = self.handle()
        self.assertEqual("wait", result["action"])
        self.assertEqual({}, alerts.actionable({"decisions": [result], "errors": []}))
        self.assertEqual([], self.client.writes)

    def test_failed_checks_on_an_outdated_base_request_one_rebase_without_approval(
        self,
    ):
        self.client.comparison_base = "older-base"
        self.client.checks[0]["conclusion"] = "failure"
        result = self.handle()
        self.assertEqual("rebase", result["action"])
        self.assertEqual(1, len(self.client.writes))
        self.assertEqual(
            ("POST", f"/repos/{REPO}/issues/7/comments"), self.client.writes[0][:2]
        )
        self.assertEqual(
            "@dependabot rebase\n\n<!-- dependabot-automerge:abc123 -->",
            self.client.writes[0][2]["body"],
        )
        self.review.assert_not_called()
        self.client.comments = [
            {
                "user": {"login": "operator", "type": "User"},
                "body": self.client.writes[0][2]["body"],
            }
        ]
        self.client.writes.clear()
        self.assertEqual("wait", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_failed_checks_after_reaching_the_latest_base_do_not_loop_rebases(self):
        self.client.pr["head"]["sha"] = "def456"
        self.client.checks[0].update(head_sha="def456", conclusion="failure")
        result = self.handle()
        self.assertEqual(
            ("hold", "CI checks failing"), (result["action"], result["reason"])
        )
        self.assertEqual([], self.client.writes)
        self.review.assert_not_called()

    def test_stale_check_evidence_never_triggers_recovery_or_approval(self):
        self.client.comparison_base = "older-base"
        self.client.checks[0]["head_sha"] = "other-head"
        result = self.handle()
        self.assertEqual(
            ("hold", "CI checks inconsistent"), (result["action"], result["reason"])
        )
        self.assertEqual([], self.client.writes)

    def test_failed_ci_recovery_preview_makes_no_writes_and_preserves_human_stops(self):
        self.client.comparison_base = "older-base"
        self.client.checks[0]["conclusion"] = "failure"
        self.assertEqual("rebase", self.handle(dry_run=True)["action"])
        self.assertEqual([], self.client.writes)
        self.client.comments = [
            {"user": {"login": "reviewer", "type": "User"}, "body": "Please wait"}
        ]
        self.assertEqual("hold", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_incomplete_recovery_comparison_stops_without_a_rebase(self):
        self.client.checks[0]["conclusion"] = "failure"
        original = self.client.request
        with (
            mock.patch.object(
                self.client,
                "request",
                side_effect=lambda method, path, *args, **kwargs: (
                    {}
                    if "/compare/" in path
                    else original(method, path, *args, **kwargs)
                ),
            ),
            self.assertRaisesRegex(bot.AutomationError, "lacks a merge base"),
        ):
            self.handle()
        self.assertEqual([], self.client.writes)

    def test_rebase_is_requested_only_once_for_each_commit(self):
        self.client.pr["mergeable_state"] = "behind"
        self.assertEqual("rebase", self.handle()["action"])
        self.assertIn("@dependabot rebase", self.client.writes[0][2]["body"])
        self.client.comments = [
            {
                "user": {"login": "operator", "type": "User"},
                "body": self.client.writes[0][2]["body"],
            }
        ]
        self.client.writes.clear()
        self.assertEqual("wait", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_unknown_post_approval_mergeability_waits_without_an_alert(self):
        original = self.client.request

        def request(method, path, *args, **kwargs):
            value = original(method, path, *args, **kwargs)
            if method == "GET" and self.client.writes:
                value["mergeable_state"] = "unknown"
            return value

        self.client.request = request
        result = self.handle()
        self.assertEqual("wait", result["action"])
        self.assertEqual({}, alerts.actionable({"decisions": [result], "errors": []}))
        self.assertEqual(["POST"], [method for method, _, _ in self.client.writes])

    def test_ci_that_becomes_pending_after_approval_does_not_alert(self):
        original = self.client.request

        def request(method, path, *args, **kwargs):
            value = original(method, path, *args, **kwargs)
            if method == "GET" and self.client.writes:
                value["mergeable_state"] = "blocked"
                self.client.checks = [
                    {"head_sha": "abc123", "status": "in_progress", "conclusion": None}
                ]
            return value

        self.client.request = request
        result = self.handle()
        self.assertEqual("wait", result["action"])
        self.assertEqual({}, alerts.actionable({"decisions": [result], "errors": []}))
        self.assertEqual(["POST"], [method for method, _, _ in self.client.writes])

    def test_post_approval_clean_state_still_requires_passing_checks(self):
        for conclusion, expected in ((None, "wait"), ("failure", "hold")):
            self.client = FakeGitHub()
            original = self.client.request

            def request(
                method, path, *args, original=original, conclusion=conclusion, **kwargs
            ):
                value = original(method, path, *args, **kwargs)
                if method == "GET" and self.client.writes:
                    self.client.checks = [
                        {
                            "head_sha": "abc123",
                            "status": (
                                "in_progress" if conclusion is None else "completed"
                            ),
                            "conclusion": conclusion,
                        }
                    ]
                return value

            self.client.request = request
            self.assertEqual(expected, self.handle()["action"])
            self.assertEqual(["POST"], [method for method, _, _ in self.client.writes])

    def test_human_activity_during_approval_prevents_the_merge(self):
        for kind in ("comment", "review"):
            self.client = FakeGitHub()
            original = self.client.request

            def request(method, path, *args, original=original, kind=kind, **kwargs):
                value = original(method, path, *args, **kwargs)
                if method == "POST" and path.endswith("/reviews"):
                    actor = {"login": "human", "type": "User"}
                    if kind == "comment":
                        self.client.comments.append(
                            {"user": actor, "body": "Please wait."}
                        )
                    else:
                        self.client.reviews.append(
                            {
                                "user": actor,
                                "state": "CHANGES_REQUESTED",
                                "body": "Needs changes",
                            }
                        )
                return value

            self.client.request = request
            self.assertEqual("hold", self.handle()["action"])
            self.assertEqual(["POST"], [method for method, _, _ in self.client.writes])

    def test_branch_policy_is_not_bypassed_after_approval(self):
        self.client.pr["mergeable_state"] = "blocked"
        result = self.handle()
        self.assertEqual("hold", result["action"])
        self.assertEqual(["POST"], [method for method, _, _ in self.client.writes])

    def test_head_change_after_approval_never_reaches_merge(self):
        original = self.client.request

        def request(method, path, *args, **kwargs):
            value = original(method, path, *args, **kwargs)
            if method == "GET" and self.client.writes:
                value["head"]["sha"] = "new"
            return value

        self.client.request = request
        with self.assertRaises(bot.AutomationError):
            self.handle()
        self.assertEqual(["POST"], [method for method, _, _ in self.client.writes])

    def publish_advisory_after(self, writes):
        """The publisher lists the target once this many writes have happened."""
        self.review.return_value = {
            "decision": "allow",
            "summary": "Reviewed",
            "evidence": {
                "dependencies": [
                    {
                        "ecosystem": "actions",
                        "name": "example/action",
                        "repository": "example/action",
                        "new_version": "v1.2.3",
                    }
                ]
            },
        }
        request = self.client.request

        def with_advisories(method, path, payload=None, expression="."):
            if "/security-advisories?" in path:
                if len(self.client.writes) < writes:
                    return []
                return [
                    {
                        "ghsa_id": "GHSA-test-test-test",
                        "vulnerabilities": [
                            {
                                "package": {
                                    "ecosystem": "actions",
                                    "name": "example/action",
                                },
                                "vulnerable_version_range": "< 1.2.4",
                                "patched_versions": "1.2.4",
                            }
                        ],
                    }
                ]
            if path.startswith("/advisories?"):
                return []
            return request(method, path, payload, expression)

        self.client.request = with_advisories

    def test_advisory_published_during_review_stops_the_approval(self):
        self.publish_advisory_after(0)
        result = self.handle()
        self.assertEqual(
            ("hold", "advisory_found"), (result["action"], result["reason_code"])
        )
        self.assertEqual([], self.client.writes)

    def test_advisory_published_after_approval_stops_the_merge(self):
        self.publish_advisory_after(1)
        result = self.handle()
        self.assertEqual(
            ("hold", "advisory_found"), (result["action"], result["reason_code"])
        )
        self.assertEqual(
            [("POST", f"/repos/{REPO}/pulls/7/reviews")],
            [write[:2] for write in self.client.writes],
        )

    def test_merge_rejection_is_not_reported_as_completed(self):
        self.client.merge_response = {"merged": False, "message": "Branch protection"}
        with self.assertRaisesRegex(bot.AutomationError, "merge not completed"):
            self.handle()

    def test_out_of_scope_repository_stops_before_any_api_call(self):
        with self.assertRaises(bot.AutomationError):
            bot.handle(self.client, CONFIG, "other/unlisted", 7, "operator", False)
        self.assertEqual([], self.client.writes)


OLD = "a" * 64
NEW = "b" * 64


def docker_patch(old=OLD, new=NEW, tag="3.15.2-slim", image="python", tail=""):
    return (
        "@@ -1,3 +1,3 @@\n"
        f"-FROM {image}:{tag}@sha256:{old}{tail}\n"
        f"+FROM {image}:{tag}@sha256:{new}{tail}\n"
        " WORKDIR /app\n"
    )


class DockerRuleCase(unittest.TestCase):
    """A Dockerfile digest refresh PR whose source review must never run."""

    def setUp(self):
        self.client = FakeGitHub()
        self.client.pr.update(
            title="Bump python from 3.15.2-slim to 3.15.2-slim", changed_files=1
        )
        self.client.files = [
            {"filename": "Dockerfile", "status": "modified", "patch": docker_patch()}
        ]
        self.registry = {("python", "3.15.2-slim"): f"sha256:{NEW}"}
        review = mock.patch.object(bot, "review", side_effect=AssertionError("source review"))
        review.start()
        self.addCleanup(review.stop)

    def handle(self, dry_run=False):
        return bot.handle(
            self.client,
            CONFIG,
            REPO,
            7,
            "operator",
            dry_run,
            registry=lambda image, tag: self.registry.get((image, tag)),
        )

    def assert_held(self, text):
        result = self.handle()
        self.assertEqual("hold", result["action"])
        self.assertIn(text, result["reason"])
        self.assertEqual([], self.client.writes)


class DockerDigestTests(DockerRuleCase):
    """Approved Docker digest refresh rule: same tag, official image, registry digest, passing CI."""

    def test_verified_digest_refresh_is_approved_and_merged_on_the_exact_head(self):
        result = self.handle()
        self.assertEqual("merged", result["action"])
        self.assertEqual(
            ["POST", "PUT"], [method for method, *_ in self.client.writes]
        )
        self.assertEqual("abc123", self.client.writes[-1][2]["sha"])

    def test_dry_run_decides_merge_without_writing(self):
        self.assertEqual("merge", self.handle(dry_run=True)["action"])
        self.assertEqual([], self.client.writes)

    def test_registry_digest_mismatch_or_missing_holds(self):
        for value in (f"sha256:{OLD}", None, f"sha256:{'c' * 64}"):
            self.registry[("python", "3.15.2-slim")] = value
            self.assert_held("official registry")

    def test_failing_pending_or_missing_ci_holds_or_waits(self):
        self.client.checks[0]["conclusion"] = "failure"
        self.assertEqual("hold", self.handle()["action"])
        self.client.checks[0].update(status="in_progress", conclusion=None)
        self.assertEqual("wait", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_ci_for_a_different_head_never_counts(self):
        self.client.checks[0]["head_sha"] = "other"
        self.assertNotEqual("merged", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_changed_tag_or_image_or_extra_edit_holds(self):
        cases = {
            "tag": "-FROM python:3.15.2-slim@sha256:%s\n+FROM python:3.15.3-slim@sha256:%s\n",
            "image": "-FROM python:3.15.2-slim@sha256:%s\n+FROM pypy:3.15.2-slim@sha256:%s\n",
            "extra": "-FROM python:3.15.2-slim@sha256:%s\n+FROM python:3.15.2-slim@sha256:%s\n-RUN a\n+RUN b\n",
            "stage": "-FROM python:3.15.2-slim@sha256:%s\n+FROM python:3.15.2-slim@sha256:%s AS x\n",
            "same": "-FROM python:3.15.2-slim@sha256:%s\n+FROM python:3.15.2-slim@sha256:%s\n",
        }
        for name, body in cases.items():
            digests = (OLD, OLD) if name == "same" else (OLD, NEW)
            self.client.files[0]["patch"] = "@@ -1 +1 @@\n" + body % digests
            with self.subTest(name):
                self.assert_held("Docker patch")

    def test_nonofficial_unpinned_or_prerelease_sources_hold(self):
        for image, tag in (
            ("ghcr.io/acme/app", "1.0"),
            ("acme/app", "1.0"),
            ("python", "3.16.0a2-slim"),
            ("python", "3.16.0rc1"),
        ):
            self.client.pr["title"] = f"Bump {image.split('/')[-1]} from {tag} to {tag}"
            self.client.files[0]["patch"] = docker_patch(image=image, tag=tag)
            self.registry[(image, tag)] = f"sha256:{NEW}"
            with self.subTest(image=image, tag=tag):
                self.assertEqual("hold", self.handle()["action"])
        self.client.pr["title"] = "Bump python from 3.15.2-slim to 3.15.2-slim"
        self.client.files[0]["patch"] = "@@ -1 +1 @@\n-FROM python:3.15.2-slim\n+FROM python:3.15.2-slim@sha256:%s\n" % NEW
        self.assert_held("Docker patch")

    def test_prerelease_tags_are_rejected_by_the_rule_itself(self):
        for tag in ("3.16.0a2-slim", "3.16.0rc1", "1.0-beta.2", "nightly-dev"):
            with self.subTest(tag=tag), self.assertRaises(bot.ReviewBlocked):
                bot.dependabot_docker.digest_pair(docker_patch(tag=tag))
        self.assertEqual(
            ("python", "3.15.2-slim", OLD, NEW),
            bot.dependabot_docker.digest_pair(docker_patch()),
        )

    def test_mixed_files_missing_patch_or_stale_branch_hold(self):
        base = self.client.files[0]
        for files, count in (
            ([base, {"filename": "app.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b\n"}], 2),
            ([{**base, "filename": "requirements.txt"}], 1),
            ([{key: value for key, value in base.items() if key != "patch"}], 1),
            ([{**base, "status": "renamed"}], 1),
            ([base], 2),
        ):
            self.client.files, self.client.pr["changed_files"] = files, count
            with self.subTest(files=[f["filename"] for f in files], count=count):
                self.assertEqual("hold", self.handle()["action"])
        self.client.files, self.client.pr["changed_files"] = [base], 1
        self.client.comparison_base = "older"
        self.client.pr["mergeable_state"] = "clean"
        self.assertEqual("hold", self.handle()["action"])
        self.assertEqual([], self.client.writes)

    def test_ordinary_unknown_upgrades_keep_their_hold(self):
        for title in (
            "Bump python from latest to stable",
            "chore(deps): bump python from `65a65fc` to 3.15.2-slim",
            "chore(deps): bump python from `65a65` to `08a4c`",
            "chore(deps): bump python from `65A65FC` to `08A4C22`",
            "chore(deps): bump python from 65a65fc to 08a4c22",
            "chore(deps): bump python from `65a65fc` to `08a4c22` in /docker",
        ):
            self.client.pr["title"] = title
            with self.subTest(title=title):
                self.assertEqual(
                    "prerelease or unknown upgrade", self.handle()["reason"]
                )
        self.assertEqual([], self.client.writes)


# Recorded from a real digest-only refresh: one Dockerfile, one FROM line, with
# Dependabot's conventional-commit title naming the first 7 digest characters.
REAL_OLD = "65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928"
REAL_NEW = "08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e"
REAL_TITLE = "chore(deps): bump python from `65a65fc` to `08a4c22`"
REAL_BODY = (
    "Bumps python from `65a65fc` to `08a4c22`.\n\n\n"
    "[![Dependabot compatibility score](https://dependabot-badges.githubapp.com/"
    "badges/compatibility_score?dependency-name=python&package-manager=docker"
    "&previous-version=3.15.2-slim&new-version=3.15.2-slim)](https://docs.github.com/"
    "en/github/managing-security-vulnerabilities/about-dependabot-security-updates"
    "#about-compatibility-scores)\n\n"
    "Dependabot will resolve any conflicts with this PR as long as you don't alter "
    "it yourself. You can also trigger a rebase manually by commenting "
    "`@dependabot rebase`.\n"
)
REAL_PATCH = (
    "@@ -1,7 +1,7 @@\n"
    " #checkov:skip=CKV_DOCKER_2\n"
    " #checkov:skip=CKV_DOCKER_3\n"
    " #trivy:ignore:AVD-DS-0002\n"
    f"-FROM python:3.15.2-slim@sha256:{REAL_OLD}\n"
    f"+FROM python:3.15.2-slim@sha256:{REAL_NEW}\n"
    ' LABEL com.github.actions.name="stale-repos" \\\n'
    ' com.github.actions.description="Find stale repositories." \\\n'
    ' com.github.actions.icon="check-square" \\'
)


class RealDockerDigestTitleTests(DockerRuleCase):
    """Dependabot's real digest titles must reach the patch and registry checks."""

    def setUp(self):
        super().setUp()
        self.client.pr.update(title=REAL_TITLE, body=REAL_BODY)
        self.client.files[0]["patch"] = REAL_PATCH
        self.registry = {("python", "3.15.2-slim"): f"sha256:{REAL_NEW}"}

    def test_real_digest_titles_are_approved_and_merged_on_the_exact_head(self):
        for title in (
            REAL_TITLE,
            "chore(deps): Bump python from `65a65fc` to `08a4c22`",
            "Bump python from `65a65fc` to `08a4c22`",
            "chore(deps): bump python from 3.15.2-slim to 3.15.2-slim",
        ):
            self.client.pr["title"], self.client.writes = title, []
            with self.subTest(title=title):
                result = self.handle()
                self.assertEqual("merged", result["action"], result["reason"])
                self.assertEqual(
                    ["POST", "PUT"], [method for method, *_ in self.client.writes]
                )
                self.assertEqual("abc123", self.client.writes[-1][2]["sha"])
                self.assertEqual(
                    "digest-only refresh of official image python:3.15.2-slim "
                    "matches the registry",
                    result["security_review"]["summary"],
                )

    def test_real_title_reaches_the_registry_check(self):
        self.registry[("python", "3.15.2-slim")] = f"sha256:{REAL_OLD}"
        self.assert_held("new digest does not match the official registry")

    def test_real_title_reaches_the_patch_check(self):
        self.client.files[0]["patch"] = REAL_PATCH.replace(
            "3.15.2-slim@sha256:" + REAL_NEW, "3.15.3-slim@sha256:" + REAL_NEW
        )
        self.assert_held("Docker patch changes more than the digest")
        self.client.files[0]["patch"] = docker_patch(
            REAL_OLD, REAL_NEW, tag="3.16.0a2-slim"
        )
        self.assert_held("Docker tag is a prerelease")

    def test_title_must_name_the_patch_image_and_digest_prefixes(self):
        for title in (
            "Bump python from `abc1234` to `def5678`",
            "chore(deps): bump python from `08a4c22` to `65a65fc`",
            "chore(deps): bump python from `65a65fc` to `65a65fc`",
            "chore(deps): bump pypy from `65a65fc` to `08a4c22`",
            "chore(deps): bump python from 3.15.1-slim to 3.15.1-slim",
        ):
            self.client.pr["title"] = title
            with self.subTest(title=title):
                self.assert_held("Docker title does not match the patch")

    def test_every_file_must_match_the_title_ids(self):
        other = {**self.client.files[0], "filename": "tools/Dockerfile.ci"}
        other["patch"] = docker_patch("c" * 64, REAL_NEW)
        self.client.files.append(other)
        self.client.pr["changed_files"] = 2
        self.assert_held("Docker title does not match the patch")
        other["patch"] = REAL_PATCH
        self.assertEqual("merged", self.handle()["action"])


class DockerHubTests(unittest.TestCase):
    """The real resolver must reject a manifest that does not hash to its header."""

    def fetch(self, body, header):
        import io

        class Response(io.BytesIO):
            headers = {"Docker-Content-Digest": header}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fetch(request, timeout):
            url = getattr(request, "full_url", request)
            if "auth.docker.io" in url:
                return Response(b'{"token": "t"}')
            self.assertIn("/v2/library/python/manifests/3.15.2-slim", url)
            return Response(body)

        return fetch

    def test_digest_is_the_hash_of_the_served_manifest(self):
        import hashlib

        body = b'{"schemaVersion": 2}'
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        self.assertEqual(
            digest,
            bot.dependabot_docker.docker_hub_digest(
                "python", "3.15.2-slim", self.fetch(body, digest)
            ),
        )
        with self.assertRaises(bot.ReviewBlocked):
            bot.dependabot_docker.docker_hub_digest(
                "python", "3.15.2-slim", self.fetch(body, f"sha256:{OLD}")
            )

    def test_non_official_names_are_refused_before_any_request(self):
        with self.assertRaises(bot.ReviewBlocked):
            bot.dependabot_docker.docker_hub_digest("acme/app", "1", fetch=None)


class FakeLane:
    """Match dependabot_repair.Lane's worker-facing methods."""

    def __init__(self, update=None, receipt=None, history=None, target=True):
        self.update = update
        self.receipt_value = receipt
        self.history_value = history
        self.target_value = {"machine": "m"} if target else None
        self.ci_passing = True
        self.ci_checks = 0
        self.native_answers = None
        self.native_checks = 0
        self.attempts = []

    def attempt(self, client, repo, pr, recheck):
        self.attempts.append((pr["head"]["sha"], recheck(copy.deepcopy(pr))))
        return copy.deepcopy(self.update)

    def receipt(self, client, repo, pr):
        return self.receipt_value

    def history(self, repo, pr):
        return self.history_value

    def target(self, repo):
        return self.target_value

    def expected_ci_passing(self, client, repo, pr, attempt):
        self.ci_checks += 1
        return self.ci_passing

    def native(self, client, repo, head):
        self.native_checks += 1
        return next(self.native_answers) if self.native_answers else None


class RepairRoutingTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeGitHub()
        self.client.checks[0]["conclusion"] = "failure"
        self.calls = []

        def review(client, repo, pr, **kwargs):
            self.calls.append(kwargs)
            context = bot.collect_ci_context(client, repo, pr["head"]["sha"])
            return {
                "decision": "allow",
                "summary": "Reviewed",
                "evidence": {"consumer_context": context, "dependencies": []},
            }

        patcher = mock.patch.object(bot, "review", side_effect=review)
        patcher.start()
        self.addCleanup(patcher.stop)

    def handle(self, lane, dry_run=False):
        return bot.handle(self.client, CONFIG, REPO, 7, "operator", dry_run, lane)

    def repaired(self, **kwargs):
        self.client.checks[0]["conclusion"] = "success"
        return FakeLane(history={"id": "a"}, **kwargs)

    def test_failed_ci_enters_repair_only_after_existing_gates(self):
        held = {"action": "hold", "reason": "automatic repair held: x"}
        lane = FakeLane(held)
        result = self.handle(lane)
        self.assertEqual(
            ("hold", "automatic repair held: x"), (result["action"], result["reason"])
        )
        self.assertEqual([("abc123", True)], lane.attempts)
        self.assertEqual([], self.client.writes)
        self.assertEqual([], self.calls)
        for change in (
            lambda: self.client.checks[0].update(conclusion=None, status="in_progress"),
            lambda: self.client.comments.append(
                {"user": {"login": "reviewer", "type": "User"}, "body": "wait"}
            ),
            lambda: setattr(self.client, "comparison_base", "older-base"),
        ):
            self.setUp()
            change()
            lane = FakeLane(held)
            self.assertNotEqual("automatic repair held: x", self.handle(lane)["reason"])
            self.assertEqual([], lane.attempts)

    def test_commit_id_title_failing_ci_makes_no_repair_attempt(self):
        self.client.pr["title"] = (
            "build(deps): bump example/flow from 65a65fc to 1a2b3c4"
        )
        lane = FakeLane({"action": "repaired", "reason": "repair published"})
        result = self.handle(lane)
        self.assertEqual(
            ("hold", bot.COMMIT_ID_WAITS), (result["action"], result["reason"])
        )
        self.assertEqual([], lane.attempts)
        self.assertEqual([], self.client.writes)

    def test_unconfigured_repair_keeps_the_existing_failed_ci_hold(self):
        result = self.handle(FakeLane(None))
        self.assertEqual(
            ("hold", "CI checks failing"), (result["action"], result["reason"])
        )

    def test_published_repair_is_never_approved_or_merged_in_the_same_pass(self):
        lane = FakeLane({"action": "repaired", "reason": "repair published"})
        self.assertEqual("repaired", self.handle(lane)["action"])
        self.assertEqual([], self.client.writes)
        self.assertEqual([], self.calls)

    def test_repaired_head_needs_fresh_full_review_and_its_own_passing_ci(self):
        receipt = {"head_sha": "abc123", "blobs": {"src/app.py": "b"}}
        lane = FakeLane(receipt=receipt, history={"id": "a"})
        self.assertEqual("CI checks failing", self.handle(lane)["reason"])
        self.client.checks[0]["conclusion"] = "success"
        result = self.handle(lane)
        self.assertEqual("merged", result["action"])
        self.assertEqual([{"repair": receipt}], self.calls)
        # The expected inventory and native custody are rechecked before
        # approval and before merge.
        self.assertEqual(3, lane.ci_checks)
        self.assertEqual(2, lane.native_checks)
        self.calls.clear()
        self.handle(FakeLane())
        self.assertEqual([{}], self.calls)

    def test_repaired_head_waits_for_its_original_expected_checks(self):
        lane = self.repaired()
        lane.ci_passing = False
        result = self.handle(lane)
        self.assertEqual(
            ("wait", bot.REPAIR_CI_PENDING), (result["action"], result["reason"])
        )
        self.assertEqual(([], []), (self.calls, self.client.writes))

    def test_expected_checks_changing_after_review_block_approval_and_merge(self):
        # Calls: initial gate, before approval, before merge.
        for passing, writes in ((1, 0), (2, 1)):
            with self.subTest(passing=passing):
                self.setUp()
                lane = self.repaired(receipt={"head_sha": "abc123"})
                answers = iter([True] * passing + [False])
                lane.expected_ci_passing = lambda *args, it=answers: next(it)
                result = self.handle(lane)
                self.assertEqual("wait", result["action"])
                self.assertEqual(writes, len(self.client.writes))
                self.assertFalse(
                    [w for w in self.client.writes if w[1].endswith("/merge")]
                )

    def test_native_custody_appearing_on_a_repaired_head_blocks_the_next_write(self):
        # Calls: before approval, before merge.
        for clear, writes in ((0, 0), (1, 1)):
            with self.subTest(clear=clear):
                self.setUp()
                lane = self.repaired(receipt={"head_sha": "abc123"})
                lane.native_answers = iter([None] * clear + ["no-mistakes pipeline"])
                result = self.handle(lane)
                self.assertEqual("hold", result["action"])
                self.assertIn("no-mistakes pipeline", result["reason"])
                self.assertEqual(writes, len(self.client.writes))
                self.assertFalse(
                    [w for w in self.client.writes if w[1].endswith("/merge")]
                )

    def test_repaired_head_after_opt_out_holds_without_using_its_exemption(self):
        lane = self.repaired(receipt={"head_sha": "abc123"}, target=False)
        result = self.handle(lane)
        self.assertEqual(
            ("hold", bot.REPAIR_DISABLED), (result["action"], result["reason"])
        )
        self.assertEqual(([], []), (self.calls, self.client.writes))

    def test_missing_receipt_holds_instead_of_reviewing_without_it(self):
        result = self.handle(self.repaired())
        self.assertEqual("hold", result["action"])
        self.assertIn("repair receipt", result["reason"])
        self.assertEqual(([], []), (self.calls, self.client.writes))

    def test_repaired_head_preview_names_the_next_gate_without_review(self):
        result = self.handle(self.repaired(receipt={"head_sha": "abc123"}), True)
        self.assertEqual("wait", result["action"])
        self.assertIn("security review", result["repair"]["next_gate"])
        self.assertEqual(([], []), (self.calls, self.client.writes))

    def test_repaired_branch_on_an_old_base_is_not_handed_back_to_dependabot(self):
        self.client.comparison_base = "older-base"
        result = self.handle(FakeLane(history={"id": "a"}, target=False))
        self.assertEqual(
            ("hold", "repaired branch needs a manual rebase"),
            (result["action"], result["reason"]),
        )
        self.assertEqual([], self.client.writes)
        self.assertEqual("rebase", self.handle(FakeLane())["action"])

    def test_scan_keeps_repair_history_and_reconciles_only_outside_previews(self):
        config = {
            **CONFIG,
            "organizations": [],
            "repositories": [],
            "repair": bot.dependabot_repair.parse_settings(None),
        }
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                self.client.pages = mock.Mock(side_effect=[[], []])
                self.client.request = mock.Mock(return_value={"login": "operator"})
                with mock.patch.object(bot.dependabot_repair, "Lane") as lane:
                    lane.return_value.reconcile.side_effect = bot.AutomationError(
                        "list failed"
                    )
                    report = bot.scan(self.client, config, dry_run)
                lane.assert_called_once_with(config["repair"], dry_run)
                self.assertEqual(
                    0 if dry_run else 1, lane.return_value.reconcile.call_count
                )
                self.assertEqual(
                    (
                        []
                        if dry_run
                        else ["repair Codespace reconciliation failed: list failed"]
                    ),
                    report["errors"],
                )


class ClientTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(
            alerts,
            "publish_gist",
            return_value="https://gist.github.com/operator/" + "a" * 32,
        )
        patch.start()
        self.addCleanup(patch.stop)

    def test_scan_failure_is_published_before_the_scan_lock_is_released(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            published = []

            def publish_while_locked(report, destination):
                with (
                    destination.with_suffix(".lock").open("a") as probe,
                    self.assertRaises(BlockingIOError),
                ):
                    bot.fcntl.flock(probe, bot.fcntl.LOCK_EX | bot.fcntl.LOCK_NB)
                published.append(copy.deepcopy(report))

            with (
                mock.patch.object(bot, "load_config", return_value=CONFIG),
                mock.patch.object(bot, "GitHub") as client,
                mock.patch.object(bot, "publish", side_effect=publish_while_locked),
            ):
                client.return_value.request.side_effect = RuntimeError(
                    "unexpected failure"
                )
                self.assertEqual(1, bot.main(["--report", str(path)]))
            self.assertEqual(1, len(published))
            self.assertIn("unexpected failure", published[0]["errors"][0])

    def test_api_host_is_pinned_even_when_the_parent_selects_another_host(self):
        output = "api_response:\n  body: e30=\n  truncated: false\n"
        with (
            mock.patch.dict(bot.os.environ, {"GH_HOST": "unintended.example"}),
            mock.patch(
                "dependabot_api.run_command",
                return_value=subprocess.CompletedProcess([], 0, output),
            ) as run,
        ):
            self.assertEqual({}, bot.GitHub().request("GET", "/user"))
        command = run.call_args.args[0]
        self.assertEqual("github.com", command[command.index("--hostname") + 1])

    def test_startup_receipt_is_created_before_an_intentionally_disabled_run(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "started"
            with (
                mock.patch.dict(
                    bot.os.environ, {"DEPENDABOT_WORKER_STARTED": str(receipt)}
                ),
                mock.patch.object(
                    bot, "load_config", return_value={**CONFIG, "enabled": False}
                ),
            ):
                self.assertEqual(0, bot.main([]))
            self.assertTrue(receipt.is_file())

    def test_unexpected_worker_exception_still_publishes_a_help_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            with (
                mock.patch.object(bot, "load_config", return_value=CONFIG),
                mock.patch.object(bot, "GitHub") as client,
                mock.patch.object(
                    bot.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ),
                mock.patch(
                    "dependabot_alerts.shutil.which",
                    return_value="/mock/terminal-notifier",
                ),
            ):
                client.return_value.request.side_effect = RuntimeError(
                    "unexpected API contract"
                )
                self.assertEqual(1, bot.main(["--report", str(path)]))
            self.assertIn(
                "unexpected API contract", json.loads(path.read_text())["errors"][0]
            )
            self.assertFalse(json.loads(path.read_text())["notification_pending"])

    def test_later_unexpected_failure_keeps_earlier_decisions(self):
        earlier = {
            "repo": REPO,
            "number": 1,
            "sha": "abc123",
            "action": "hold",
            "reason": "manual review",
            "url": "https://github.com/example/tools/pull/1",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            with (
                mock.patch.object(bot, "load_config", return_value=CONFIG),
                mock.patch.object(bot, "GitHub") as client,
                mock.patch.object(bot, "discover", return_value=[REPO]),
                mock.patch.object(
                    bot, "handle", side_effect=[earlier, RuntimeError("later failure")]
                ),
                mock.patch.object(
                    bot.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ),
                mock.patch(
                    "dependabot_alerts.shutil.which",
                    return_value="/mock/terminal-notifier",
                ),
            ):
                client.return_value.request.side_effect = [
                    {"login": "operator"},
                    {"permissions": {"push": True}},
                ]
                client.return_value.pages.return_value = [
                    {"number": n, "user": {"login": bot.BOT}} for n in (1, 2)
                ]
                self.assertEqual(1, bot.main(["--report", str(path)]))
            saved = json.loads(path.read_text())
            self.assertEqual([earlier], saved["decisions"])
            self.assertIn("later failure", saved["errors"][0])

    def test_authentication_failure_persists_report_and_requests_a_help_alert(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            with (
                mock.patch.object(bot, "load_config", return_value=CONFIG),
                mock.patch.object(bot, "GitHub") as client,
                mock.patch.object(
                    bot.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ) as notifier,
                mock.patch(
                    "dependabot_alerts.shutil.which",
                    return_value="/mock/terminal-notifier",
                ),
            ):
                client.return_value.request.side_effect = bot.AutomationError(
                    "authentication required"
                )
                self.assertEqual(1, bot.main(["--report", str(path)]))
            self.assertIn(
                "authentication required", json.loads(path.read_text())["errors"][0]
            )
            command = notifier.call_args.args[0]
            self.assertEqual(
                "https://gist.github.com/operator/" + "a" * 32,
                command[command.index("-open") + 1],
            )
            snapshots = list((path.parent / f"{path.stem}-alerts").glob("*.json"))
            self.assertEqual(1, len(snapshots))
            self.assertIn(
                "authentication required",
                json.loads(snapshots[0].read_text())["errors"][0],
            )

    def test_dry_run_failure_does_not_save_a_report_or_send_an_alert(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            with (
                mock.patch.object(bot, "load_config", return_value=CONFIG),
                mock.patch.object(bot, "GitHub") as client,
                mock.patch.object(bot, "publish") as publish,
            ):
                client.return_value.request.side_effect = bot.AutomationError(
                    "authentication required"
                )
                self.assertEqual(1, bot.main(["--dry-run", "--report", str(path)]))
            self.assertFalse(path.exists())
            publish.assert_not_called()

    def test_overlapping_run_stops_before_api_access(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            with (
                path.with_suffix(".lock").open("a") as lock,
                mock.patch.object(bot, "load_config", return_value=CONFIG),
                mock.patch.object(bot, "GitHub") as client,
            ):
                bot.fcntl.flock(lock, bot.fcntl.LOCK_EX | bot.fcntl.LOCK_NB)
                self.assertEqual(0, bot.main(["--report", str(path)]))
            client.assert_not_called()
            self.assertFalse(path.exists())

    def test_filesystem_failure_preserves_earlier_results_and_later_repositories(self):
        client = mock.Mock()
        client.request.side_effect = [{"login": "operator"}] + [
            {"permissions": {"push": True}}
        ] * 2
        client.pages.side_effect = [
            [{"number": n, "user": {"login": bot.BOT}} for n in (1, 2)],
            [{"number": 3, "user": {"login": bot.BOT}}],
        ]
        before = {"number": 1, "action": "hold", "reason": "manual review"}
        after = {"number": 3, "action": "hold", "reason": "manual review"}
        with (
            mock.patch.object(bot, "discover", return_value=[REPO, "other/one"]),
            mock.patch.object(
                bot, "handle", side_effect=[before, OSError("cache unavailable"), after]
            ),
        ):
            result = bot.scan(client, CONFIG, False)
        self.assertEqual(
            CONFIG["exclude_repositories"], result["excluded_repositories"]
        )
        self.assertEqual(
            {
                key: CONFIG[key]
                for key in ("organizations", "repositories", "exclude_repositories")
            },
            result["scope"],
        )
        self.assertEqual([before, after], result["decisions"])
        self.assertIn(f"{REPO}#2: cache unavailable", result["errors"])
        self.assertEqual([REPO, "other/one"], result["completed_repositories"])
        self.assertEqual([f"{REPO}#2"], result["failed_prs"])

    def test_repository_error_does_not_stop_later_repositories(self):
        client = mock.Mock()
        client.request.side_effect = [
            {"login": "operator"},
            bot.AutomationError("HTTP 404"),
            {"permissions": {"push": True}},
        ]
        client.pages.return_value = []
        with mock.patch.object(bot, "discover", return_value=["example/missing", REPO]):
            report = bot.scan(client, CONFIG, True)
        self.assertEqual([REPO], report["repositories"])
        self.assertEqual(["example/missing: HTTP 404"], report["errors"])

    def test_real_gh_axi_base64_envelope_contract(self):
        encoded = base64.b64encode(json.dumps({"login": "operator"}).encode()).decode()
        for body in (encoded, json.dumps(encoded)):
            output = f"api_response:\n  body: {body}\n  truncated: false\n"
            with mock.patch(
                "dependabot_api.run_command",
                return_value=subprocess.CompletedProcess([], 0, output),
            ):
                self.assertEqual(
                    {"login": "operator"}, bot.GitHub().request("GET", "/user")
                )

    def test_cli_failure_and_bad_envelope_do_not_become_empty_success(self):
        for output in (
            "",
            "api_response:\n  body: garbage\n  truncated: false",
            "api_response:\n  body: e30=\n  truncated: true",
        ):
            with (
                mock.patch(
                    "dependabot_api.run_command",
                    return_value=subprocess.CompletedProcess([], 0, output),
                ),
                self.assertRaises((bot.AutomationError, ValueError)),
            ):
                bot.GitHub().request("GET", "/user")
        with (
            mock.patch(
                "dependabot_api.run_command",
                return_value=subprocess.CompletedProcess([], 1, "", "HTTP 404"),
            ),
            self.assertRaisesRegex(bot.AutomationError, "HTTP 404"),
        ):
            bot.GitHub().request("GET", "/user")

    def test_pagination_fetches_the_final_page(self):
        client = bot.GitHub()
        with mock.patch.object(
            client,
            "request",
            side_effect=[[{"id": n} for n in range(100)], [{"id": 100}]],
        ) as request:
            records = client.pages("/items?state=open")
        self.assertEqual(list(range(101)), [item["id"] for item in records])
        self.assertIn("page=2", request.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
