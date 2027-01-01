"""Copilot review requests in Dependabot triage.

The fixtures are trimmed GitHub answers recorded from public pull requests.
"""

import copy
import datetime as dt
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dependabot_alerts as alerts
import dependabot_api as api
import dependabot_automerge as bot
import dependabot_repair

FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/dependabot-copilot"


def recorded(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def now():
    return dt.datetime.now(dt.UTC).isoformat()


def config(**changes):
    return {
        "enabled": True,
        "organizations": ["github-community-projects", "github", "zkoppert"],
        "repositories": [],
        "exclude_repositories": [],
        "copilot_review": {
            "organizations": ["github-community-projects"],
            "effort": "balanced",
        },
        **changes,
    }


def is_copilot_request(event):
    return (
        event["event"] == "review_requested"
        and event["requested_reviewer"]["login"] == "Copilot"
    )


# gh-axi 0.1.35 output for a failed `gh api` write, captured with a stand-in gh.
GH_AXI = {
    403: "error: Insufficient permissions for this action\ncode: FORBIDDEN\n",
    409: 'error: "gh: A review has already been requested (HTTP 409)"\ncode: UNKNOWN\n',
    422: "error: Validation error\ncode: VALIDATION_ERROR\n",
    429: "error: GitHub secondary rate limit hit — wait ~60s and retry\n"
    "code: RATE_LIMITED\n",
    503: 'error: "gh: Service Unavailable (HTTP 503)"\ncode: UNKNOWN\n',
    500: 'error: "gh: Server Error (HTTP 500)"\ncode: UNKNOWN\n',
}


class Recorded:
    """Serve one recorded pull request, reopened, as GitHub serves it."""

    def __init__(self, name="cleanowners-499"):
        self.data = recorded(name)
        self.pr = self.data["pr"]
        self.pr.update(
            state="open",
            mergeable=True,
            mergeable_state="clean",
            auto_merge=None,
            html_url="https://github.com/{}/pull/{}".format(
                self.repo, self.pr["number"]
            ),
        )
        self.reviews = self.data["reviews"]
        self.timeline = self.data["timeline"]
        self.checks = self.data["check_runs"]
        self.inline = []
        self.writes = []
        self.reads = []
        # None answers 201; a status or "timeout" refuses the review request.
        self.answer = None

    @property
    def repo(self):
        return self.data["pr"]["base"]["repo"]["full_name"].lower()

    @property
    def sha(self):
        return self.pr["head"]["sha"]

    def without_copilot(self):
        """Return to the recorded head before anyone asked Copilot."""
        self.timeline[:] = [
            event
            for event in self.timeline
            if not is_copilot_request(event)
            and event["event"] != "copilot_work_started"
        ]
        self.reviews[:] = []
        return self

    def add_request(self, created_at):
        event = next(
            item
            for item in recorded("cleanowners-499")["timeline"]
            if is_copilot_request(item)
        )
        self.timeline.append({**event, "created_at": created_at})

    def requests_sent(self):
        return [body for _, path, body in self.writes if "copilot-code-review" in path]

    def other_writes(self):
        return [
            (method, path)
            for method, path, _ in self.writes
            if "copilot-code-review" not in path
        ]

    def request(self, method, path, payload=None, expression="."):
        if method == "GET":
            if "/compare/" in path:
                return {"merge_base": self.pr["base"]["sha"]}
            pr = copy.deepcopy(self.pr)
            # GitHub's own merge state counts Copilot's check like any other.
            if self.copilot_check()["conclusion"] != "success":
                pr["mergeable_state"] = "unstable"
            return pr
        self.writes.append((method, path, payload))
        if path.endswith("/merge"):
            return {"merged": True}
        if not path.endswith("/copilot-code-review"):
            return {}
        if self.answer is None:
            self.add_request(now())
            return {"state": "PENDING"}
        self.refuse(path, payload)

    def refuse(self, path, payload):
        """Fail the request through the real adapter, as gh-axi reports it."""

        def run(command, **kwargs):
            if self.answer == "timeout":
                raise subprocess.TimeoutExpired(command, 90)
            return subprocess.CompletedProcess(command, 1, GH_AXI[self.answer], "")

        with mock.patch.object(api, "run_command", run):
            api.GitHub().request("POST", path, payload)

    def pages(self, path, expression="."):
        self.reads.append(path)
        if "/check-runs?" in path:
            return copy.deepcopy(self.checks)
        if "/actions/runs?" in path:
            return copy.deepcopy(self.data["workflow_runs"])
        if path.endswith("/statuses"):
            return copy.deepcopy(self.data["statuses"])
        if path.endswith("/reviews"):
            return copy.deepcopy(self.reviews)
        if path.endswith("/timeline"):
            return copy.deepcopy(self.timeline)
        if path.endswith("/comments"):
            return copy.deepcopy(self.inline if "/pulls/" in path else [])
        raise AssertionError(path)

    def copilot_check(self):
        suite = next(
            run["check_suite_id"]
            for run in self.data["workflow_runs"]
            if run["path"].startswith("dynamic/agents/copilot")
        )
        return next(c for c in self.checks if c["check_suite"]["id"] == suite)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.github = Recorded()
        self.contexts = []
        self.after_review = lambda: None

    def review(self, client, repo, pr, repair=None):
        context = bot.collect_ci_context(client, repo, pr["head"]["sha"])
        self.contexts.append(context)
        self.after_review()
        return {
            "decision": "allow",
            "summary": "Reviewed",
            "evidence": {"consumer_context": context, "dependencies": []},
        }

    def scan(self, dry_run=False, settings=None):
        with mock.patch.object(bot, "review", self.review):
            return bot.handle(
                self.github,
                settings or config(),
                self.github.repo,
                self.github.pr["number"],
                "operator",
                dry_run,
            )

    def state(self, result):
        return (result.get("copilot_review") or {}).get("state")

    def test_two_scans_send_one_request(self):
        self.github.without_copilot()
        first, second = self.scan(), self.scan()
        self.assertEqual(
            ("asked", "pending"), (self.state(first), self.state(second))
        )
        self.assertEqual([{"review_effort": "balanced"}], self.github.requests_sent())

    def test_finished_review_and_hand_made_request_send_none(self):
        self.assertEqual("reviewed", self.state(self.scan()))
        self.github = Recorded().without_copilot()
        self.github.add_request(now())
        self.assertEqual("pending", self.state(self.scan()))
        self.assertEqual([], self.github.requests_sent())

    def test_force_push_after_a_review_asks_once_for_the_new_commit(self):
        push = next(
            event
            for event in recorded("issue-metrics-873")["timeline"]
            if event["event"] == "head_ref_force_pushed"
        )
        new = push["commit_id"]
        self.github.timeline.append(push)
        self.github.pr["head"]["sha"] = new
        for check in self.github.checks:
            check["head_sha"] = new
        self.assertEqual("asked", self.state(self.scan()))
        self.scan()
        self.assertEqual(1, len(self.github.requests_sent()))

    def test_due_or_requested_rebase_sends_none(self):
        self.github.without_copilot()
        self.github.pr["mergeable_state"] = "behind"
        self.assertIsNone(self.state(self.scan(dry_run=True)))
        self.assertIsNone(self.state(self.scan()))
        self.github.pr["mergeable_state"] = "clean"
        self.github.timeline.append(
            {"event": "commented", "body": "@dependabot rebase", "created_at": now()}
        )
        self.assertIsNone(self.state(self.scan()))
        self.assertEqual([], self.github.requests_sent())

    def test_rebase_due_on_the_reread_sends_none(self):
        self.github.without_copilot()
        unknown = copy.deepcopy(self.github.pr)
        unknown["mergeable_state"] = "unknown"
        for state in ("behind", "dirty"):
            with self.subTest(state=state):
                due = {**copy.deepcopy(self.github.pr), "mergeable_state": state}
                with mock.patch.object(
                    self.github, "request", side_effect=[unknown, due, due]
                ) as request:
                    self.scan()
                self.assertEqual(
                    {"GET"}, {call.args[0] for call in request.call_args_list}
                )

    def test_unanswered_rebase_comment_stops_holding_back_the_request(self):
        self.github.without_copilot()
        old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2, minutes=1)
        self.github.timeline.append(
            {
                "event": "commented",
                "body": "@dependabot rebase",
                "created_at": old.isoformat(),
            }
        )
        self.assertEqual("asked", self.state(self.scan()))
        self.assertEqual(1, len(self.github.requests_sent()))

    def test_request_stuck_from_before_the_push_ends_the_wait(self):
        self.github.without_copilot()
        old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2, minutes=1)
        self.github.add_request(old.isoformat())
        self.github.timeline.insert(0, self.github.timeline.pop())
        self.github.answer = 409
        result = self.scan()
        self.assertEqual(("merged", "asked"), (result["action"], self.state(result)))

    def test_new_request_is_awaited_although_an_old_one_went_unanswered(self):
        self.github.without_copilot()
        old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2, minutes=1)
        self.github.add_request(old.isoformat())
        self.github.timeline.insert(0, self.github.timeline.pop())
        # GitHub accepts the request before the timeline shows it.
        with mock.patch.object(self.github, "add_request"):
            self.assertEqual("wait", self.scan()["action"])

    def test_head_that_moved_before_the_request_sends_none(self):
        self.github.without_copilot()
        moved = copy.deepcopy(self.github.pr)
        moved["head"]["sha"] = "f" * 40
        first = copy.deepcopy(self.github.pr)
        with mock.patch.object(
            self.github, "request", side_effect=[first, moved, moved]
        ) as request:
            self.scan()
        self.assertEqual({"GET"}, {call.args[0] for call in request.call_args_list})

    def test_only_open_dependabot_updates_in_listed_organizations_are_asked(self):
        for change in (
            {"draft": True},
            {"user": {"login": "zkoppert", "type": "User"}},
        ):
            with self.subTest(change=change):
                self.github = Recorded().without_copilot()
                self.github.pr.update(change)
                self.assertIsNone(self.state(self.scan()))
                self.assertEqual([], self.github.requests_sent())
        for owner in ("zkoppert", "github"):
            with self.subTest(owner=owner):
                self.github = Recorded().without_copilot()
                for side in ("head", "base"):
                    self.github.pr[side]["repo"]["full_name"] = f"{owner}/tools"
                self.github.copilot_check()["conclusion"] = "failure"
                result = self.scan()
                self.assertEqual(
                    ("hold", "CI checks failing"),
                    (result["action"], result["reason"]),
                )
                self.assertNotIn("copilot_review", result)
                self.assertEqual([], self.github.writes)

    def test_held_update_is_still_asked(self):
        self.github.without_copilot()
        self.github.checks[0]["conclusion"] = "failure"
        result = self.scan()
        self.assertEqual(("hold", "asked"), (result["action"], self.state(result)))

    def test_pending_request_conflict_counts_as_asked(self):
        self.github.without_copilot()
        self.github.answer = 409
        result = self.scan()
        self.assertEqual(("wait", "asked"), (result["action"], self.state(result)))
        self.assertEqual([], self.github.other_writes())

    def test_each_refusal_goes_on_by_todays_gates(self):
        for status in (403, 422, 429, 503):
            with self.subTest(status=status):
                self.github = Recorded().without_copilot()
                self.github.answer = status
                result = self.scan()
                self.assertEqual("unavailable", self.state(result))
                self.assertEqual("merged", result["action"])
                self.assertEqual(1, len(self.github.requests_sent()))

    def test_lost_answer_writes_nothing_more_and_the_next_scan_reads_first(self):
        for answer in ("timeout", 500):
            with self.subTest(answer=answer):
                self.github = Recorded().without_copilot()
                self.github.answer = answer
                result = self.scan()
                self.assertEqual("uncertain", self.state(result))
                self.assertEqual("wait", result["action"])
                self.assertEqual([], self.github.other_writes())
                self.assertEqual(1, len(self.github.requests_sent()))
        # The request arrived although its answer did not.
        self.github.add_request(now())
        self.github.answer = None
        self.assertEqual("pending", self.state(self.scan()))
        self.assertEqual(1, len(self.github.requests_sent()))
        # It never arrived.
        self.github.timeline.pop()
        self.assertEqual("asked", self.state(self.scan()))
        self.assertEqual(2, len(self.github.requests_sent()))

    def test_error_review_is_asked_once_more_and_never_a_third_time(self):
        error = recorded("contributors-494")["reviews"][0]
        self.github.without_copilot()

        def fail():
            self.github.reviews.append(
                {**error, "commit_id": self.github.sha, "submitted_at": now()}
            )

        self.assertEqual("asked", self.state(self.scan()))
        fail()
        self.assertEqual("asked", self.state(self.scan()))
        fail()
        result = self.scan()
        self.assertEqual("unavailable", self.state(result))
        self.assertEqual("merged", result["action"])
        self.assertEqual(2, len(self.github.requests_sent()))

    def test_pending_review_holds_back_approval_and_the_source_review(self):
        self.github.without_copilot()
        result = self.scan()
        self.assertEqual(
            ("wait", "waiting for Copilot's review of this commit"),
            (result["action"], result["reason"]),
        )
        self.assertEqual([], self.contexts)
        self.assertEqual([], self.github.other_writes())

    def test_clean_review_lets_todays_gates_merge(self):
        self.assertEqual("merged", self.scan()["action"])

    def test_failed_copilot_check_leaves_the_merge_to_branch_policy(self):
        self.github.copilot_check()["conclusion"] = "failure"
        result = self.scan()
        self.assertEqual(
            ("hold", "waiting for branch policy after approval"),
            (result["action"], result["reason"]),
        )
        self.assertEqual(
            [("POST", f"/repos/{self.github.repo}/pulls/499/reviews")],
            self.github.other_writes(),
        )

    def test_wait_ends_two_hours_after_the_first_request(self):
        self.github.without_copilot()
        old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2, minutes=1)
        self.github.add_request(old.isoformat())
        result = self.scan()
        self.assertEqual(("merged", "pending"), (result["action"], self.state(result)))
        self.assertEqual([], self.github.requests_sent())

    def comment_on_the_head_review(self):
        sample = recorded("safe-settings-1200")["comments"][0]
        review = next(r for r in self.github.reviews if r["is_copilot_code_review"])
        self.github.inline.append(
            {**sample, "pull_request_review_id": review["id"]}
        )

    def test_copilot_comment_on_the_commit_holds_the_update(self):
        self.comment_on_the_head_review()
        result = self.scan()
        self.assertEqual(
            ("hold", "Copilot commented on this commit"),
            (result["action"], result["reason"]),
        )
        self.assertEqual([], self.github.writes)

    def test_comment_from_an_earlier_commits_review_does_not_hold(self):
        # The recorded comment belongs to a review of another commit.
        self.github.inline.append(recorded("safe-settings-1200")["comments"][0])
        self.assertEqual("merged", self.scan()["action"])

    def test_comment_that_lands_during_the_source_review_stops_the_approval(self):
        self.after_review = self.comment_on_the_head_review
        self.assertEqual("hold", self.scan()["action"])
        self.assertEqual([], self.github.writes)

    def test_comment_that_lands_after_the_approval_stops_the_merge(self):
        original = self.github.request

        def request(method, path, payload=None, expression="."):
            if method == "POST" and path.endswith("/reviews"):
                self.comment_on_the_head_review()
            return original(method, path, payload, expression)

        with mock.patch.object(self.github, "request", request):
            self.assertEqual("hold", self.scan()["action"])
        self.assertEqual(
            [("POST", f"/repos/{self.github.repo}/pulls/499/reviews")],
            self.github.other_writes(),
        )

    def test_preview_says_what_it_would_ask_and_sends_nothing(self):
        self.github.without_copilot()
        result = self.scan(dry_run=True)
        self.assertEqual(
            {"state": "would_ask", "effort": "balanced"}, result["copilot_review"]
        )
        self.assertEqual("wait", result["action"])
        self.assertEqual([], self.github.writes)

    def test_without_the_setting_nobody_is_asked_and_copilot_is_not_read(self):
        self.github.without_copilot()
        result = self.scan(settings=config(copilot_review=None))
        self.assertEqual("merged", result["action"])
        self.assertNotIn("copilot_review", result)
        self.assertEqual([], self.github.requests_sent())
        self.assertFalse(
            [p for p in self.github.reads if "/timeline" in p or "/actions/" in p]
        )


class CiVerdictTests(unittest.TestCase):
    def verdicts(self, github):
        client = bot.dependabot_copilot.WithoutCopilotChecks(github, github.repo)
        context = bot.collect_ci_context(client, github.repo, github.sha)
        return (
            bot.check_state(client, github.repo, github.sha),
            bot.classify_ci(context["checks"], context["statuses"], github.sha),
            [check["name"] for check in context["checks"]],
        )

    def test_copilot_check_running_or_failed_changes_no_verdict(self):
        for name in ("cleanowners-499", "cleanowners-500", "issue-metrics-868"):
            for status, conclusion in (
                ("in_progress", None),
                ("completed", "failure"),
                ("completed", "cancelled"),
            ):
                with self.subTest(name=name, status=status, conclusion=conclusion):
                    github = Recorded(name)
                    github.copilot_check().update(
                        status=status, conclusion=conclusion
                    )
                    first, evidence, names = self.verdicts(github)
                    self.assertEqual(("passing", "passing"), (first, evidence))
                    self.assertNotIn("copilot-pull-request-reviewer", names)

    def test_copilot_check_alone_is_not_passing_ci(self):
        github = Recorded()
        copilot = github.copilot_check()
        github.checks[:] = [copilot]
        github.data["statuses"] = []
        self.assertEqual(("absent", "absent", []), self.verdicts(github))

    def test_repository_job_with_the_same_name_still_counts(self):
        github = Recorded()
        own = next(
            run
            for run in github.data["workflow_runs"]
            if run["path"].startswith(".github/workflows/")
        )
        job = next(
            c for c in github.checks if c["check_suite"]["id"] == own["check_suite_id"]
        )
        job.update(name="copilot-pull-request-reviewer", conclusion="failure")
        self.assertEqual("failing", self.verdicts(github)[0])

    def test_repair_inventory_leaves_copilot_out(self):
        github = Recorded()
        # The repair lane reads at most 20 statuses; the recording has 23.
        github.data["statuses"] = []
        client = bot.dependabot_copilot.WithoutCopilotChecks(github, github.repo)
        checks, _ = dependabot_repair.ci_state(client, github.repo, github.sha)
        self.assertNotIn(
            "dynamic/agents/copilot-pull-request-reviewer",
            [check["producer"]["workflow"] for check in checks],
        )
        self.assertEqual(len(github.checks) - 1, len(checks))


class AlertTests(unittest.TestCase):
    def report(self, state, number=499):
        scope = {
            "organizations": ["github-community-projects"],
            "repositories": [],
            "exclude_repositories": [],
        }
        repo = "github-community-projects/cleanowners"
        return {
            "scope_confirmed": True,
            "scope": scope,
            "started_at": now(),
            "completed_repositories": [repo],
            "failed_prs": [],
            "errors": [],
            "decisions": [
                {
                    "repo": repo,
                    "number": number,
                    "sha": "a" * 40,
                    "action": "wait",
                    "reason": "waiting",
                    "url": f"https://github.com/{repo}/pull/{number}",
                    "copilot_review": {"state": state},
                }
            ],
        }

    def test_refusals_alert_once_until_a_request_goes_through(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(alerts, "publish_gist", return_value="https://gist"),
            mock.patch.object(alerts, "send_alert") as send,
        ):
            path = Path(directory) / "report.json"
            # A scan that asks nothing must not count as Copilot's return.
            for state in ("unavailable", "unavailable", "pending", "unavailable"):
                alerts.publish(self.report(state), path)
            self.assertEqual(1, send.call_count)
            alerts.publish(self.report("asked"), path)
            alerts.publish(self.report("unavailable", 500), path)
            self.assertEqual(2, send.call_count)

    def test_undelivered_alert_survives_the_merge_of_its_update(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(
                alerts, "publish_gist", return_value="https://gist"
            ) as publish_gist,
            mock.patch.object(
                alerts, "send_alert", side_effect=[OSError("offline"), None]
            ) as send,
        ):
            path = Path(directory) / "report.json"
            alerts.publish(self.report("unavailable"), path)
            # The update merged, so later scans make no decision for it.
            later = {**self.report("unavailable"), "decisions": []}
            for _ in range(2):
                alerts.publish(copy.deepcopy(later), path)
        self.assertEqual(2, send.call_count)
        delivered = alerts.report_markdown(publish_gist.call_args.args[0])
        self.assertIn(
            "(https://github.com/github-community-projects/cleanowners/pull/499)",
            delivered,
        )

    def test_refusal_after_a_late_delivered_alert_alerts_again(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(alerts, "publish_gist", return_value="https://gist"),
            mock.patch.object(
                alerts, "send_alert", side_effect=[OSError("offline"), None, None]
            ) as send,
        ):
            path = Path(directory) / "report.json"
            alerts.publish(self.report("unavailable"), path)
            # Copilot takes a request again while the first alert is still unsent.
            alerts.publish(self.report("asked", 500), path)
            alerts.publish(self.report("unavailable", 501), path)
        self.assertEqual(3, send.call_count)

    def test_undelivered_alert_drops_an_update_copilot_was_asked_about(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(
                alerts, "publish_gist", return_value="https://gist"
            ) as publish_gist,
            mock.patch.object(
                alerts,
                "send_alert",
                side_effect=[OSError("offline"), OSError("offline"), None],
            ),
        ):
            path = Path(directory) / "report.json"
            alerts.publish(self.report("unavailable"), path)
            # A scan problem keeps the delivery failing after the request went through.
            failing = {**self.report("asked"), "errors": ["scan failed"]}
            alerts.publish(failing, path)
            alerts.publish({**self.report("asked"), "decisions": []}, path)
        delivered = alerts.report_markdown(publish_gist.call_args.args[0])
        self.assertIn("## Check scan problems", delivered)
        self.assertNotIn("## Check Copilot reviews", delivered)

    def test_malformed_carried_entry_is_reported_not_raised(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(alerts, "publish_gist", return_value="https://gist"),
            mock.patch.object(alerts, "send_alert"),
        ):
            path = Path(directory) / "report.json"
            saved = {"notification_pending": True, "previous_unreviewed": ["x"]}
            path.write_text(json.dumps(saved))
            alerts.publish(self.report("asked"), path)
            errors = json.loads(path.read_text())["errors"]
        self.assertTrue(
            errors[0].startswith("previous alert report unavailable"), errors
        )

    def test_help_report_names_the_unreviewed_update(self):
        body = alerts.report_markdown(self.report("unavailable"))
        section = body.partition("## Check Copilot reviews")[2].partition("\n## ")[0]
        self.assertIn(
            "(https://github.com/github-community-projects/cleanowners/pull/499)",
            section,
        )


class SettingTests(unittest.TestCase):
    def load(self, extra):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yml"
            path.write_text(f"enabled: true\norganizations: [example]\n{extra}")
            return bot.load_config(path)

    def test_setting_is_optional(self):
        self.assertIsNone(self.load("")["copilot_review"])
        self.assertEqual(
            {"organizations": ["example"], "effort": "balanced"},
            self.load(
                "copilot_review:\n  organizations: [Example]\n  effort: balanced\n"
            )["copilot_review"],
        )

    def test_unknown_keys_or_values_stop_the_run(self):
        for section in (
            "true",
            "{organizations: [example]}",
            "{effort: balanced}",
            "{organizations: [], effort: balanced}",
            "{organizations: example, effort: balanced}",
            "{organizations: [example/tools], effort: balanced}",
            "{organizations: [example], effort: standard}",
            "{organizations: [example], effort: balanced, wait: true}",
        ):
            with self.subTest(section=section), self.assertRaises(bot.AutomationError):
                self.load(f"copilot_review: {section}\n")


if __name__ == "__main__":
    unittest.main()
