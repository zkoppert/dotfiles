"""Ask Copilot once to review each Dependabot commit, and wait for the answer."""

from __future__ import annotations

import datetime as dt
import re
import subprocess
from typing import Any, NamedTuple

from dependabot_api import AutomationError

# A repository's own workflow can't use a dynamic/ path, and the check's name
# alone could belong to one of its jobs.
CHECK_WORKFLOW = "dynamic/agents/copilot-pull-request-reviewer"
EFFORTS = ("adaptive", "lite", "balanced", "max")
# The review that Copilot submits when its run fails or is cancelled.
ERROR_REVIEW = "Copilot encountered an error"
ERROR_LIMIT = 2
REVIEW_WAIT = dt.timedelta(hours=2)
ORGANIZATION = r"[a-z0-9][a-z0-9_.-]*"
# gh-axi replaces the 403 and 422 statuses with these codes and drops the number.
REFUSED = re.compile(
    r"HTTP (?:403|422|429|503)\b|^code: (?:FORBIDDEN|VALIDATION_ERROR|RATE_LIMITED)$",
    re.MULTILINE,
)
# GitHub answers 409 while a request is already pending.
ALREADY_ASKED = re.compile(r"HTTP 409\b")
COMMENTED = "Copilot commented on this commit"
WAITING = "waiting for Copilot's review of this commit"
UNCONFIRMED = "Copilot review request has no confirmed answer"


class State(NamedTuple):
    """What GitHub shows about Copilot's review of one head commit."""

    reviews: set[int]
    errors: int
    pending: bool
    first_requested: dt.datetime | None
    rebase_asked: bool


def parse_settings(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"organizations", "effort"}:
        raise AutomationError("copilot_review needs organizations and effort only")
    organizations = value["organizations"]
    if (
        not isinstance(organizations, list)
        or not organizations
        or any(
            not isinstance(name, str)
            or not re.fullmatch(ORGANIZATION, name.lower())
            for name in organizations
        )
    ):
        raise AutomationError("copilot_review organizations must contain valid names")
    if value["effort"] not in EFFORTS:
        raise AutomationError(f"copilot_review effort must be one of {EFFORTS}")
    return {
        "organizations": sorted({name.lower() for name in organizations}),
        "effort": value["effort"],
    }


def applies(settings: dict[str, Any] | None, repo: str) -> bool:
    return bool(settings) and repo.partition("/")[0] in settings["organizations"]


class WithoutCopilotChecks:
    """A client view of one repository that hides Copilot's review check.

    A review request adds a check run to the head. Every CI verdict goes
    through this view, so that asking for a review can't change the verdict.
    """

    def __init__(self, client: Any, repo: str):
        self.client = client
        self.checks_path = re.compile(
            rf"/repos/{re.escape(repo)}/commits/([^/]+)/check-runs\?filter=latest"
        )
        self.repo = repo

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def pages(self, path: str, expression: str = ".") -> list[dict[str, Any]]:
        records = self.client.pages(path, expression)
        match = self.checks_path.fullmatch(path)
        if not match or not any(
            (check.get("app") or {}).get("slug") == "github-actions"
            for check in records
        ):
            return records
        runs = self.client.pages(
            f"/repos/{self.repo}/actions/runs?head_sha={match[1]}", ".workflow_runs"
        )
        copilot = {
            run["check_suite_id"]
            for run in runs
            if run.get("path") == CHECK_WORKFLOW
        }
        return [
            check
            for check in records
            if (check.get("check_suite") or {}).get("id") not in copilot
        ]


def moment(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def copilot_requests(events: list[dict[str, Any]]) -> list[dt.datetime]:
    return [
        moment(event["created_at"])
        for event in events
        if event.get("event") == "review_requested"
        and (event.get("requested_reviewer") or {}).get("login") == "Copilot"
    ]


def read_state(client: Any, repo: str, pr: dict[str, Any]) -> State:
    number, sha = pr["number"], pr["head"]["sha"]
    reviews = [
        review
        for review in client.pages(f"/repos/{repo}/pulls/{number}/reviews")
        if review.get("is_copilot_code_review") is True
    ]
    timeline = client.pages(f"/repos/{repo}/issues/{number}/timeline")
    pushes = [
        index
        for index, event in enumerate(timeline)
        if event.get("event") in {"committed", "head_ref_force_pushed"}
    ]
    since = timeline[pushes[-1] + 1 :] if pushes else timeline
    # requested_reviewers leaves out a pending Copilot request; the timeline has it.
    requested = copilot_requests(since)
    answered = [moment(review["submitted_at"]) for review in reviews]
    # A request left over from before the push can still block a new one (409),
    # so the wait is counted from it when nobody has asked since.
    stale = [
        asked
        for asked in copilot_requests(timeline)
        if not any(done >= asked for done in answered)
    ]
    on_head = [review for review in reviews if review.get("commit_id") == sha]
    errors = [
        review
        for review in on_head
        if (review.get("body") or "").startswith(ERROR_REVIEW)
    ]
    return State(
        reviews=(
            {review["id"] for review in on_head}
            if len(on_head) > len(errors)
            else set()
        ),
        errors=len(errors),
        pending=bool(requested) and not any(done >= requested[-1] for done in answered),
        first_requested=(requested[:1] or stale[-1:] or [None])[0],
        # Dependabot can leave a comment unanswered, so it only counts for a while.
        rebase_asked=any(
            event.get("event") == "commented"
            and (event.get("body") or "").startswith(
                ("@dependabot rebase", "@dependabot recreate")
            )
            and dt.datetime.now(dt.UTC) - moment(event["created_at"]) < REVIEW_WAIT
            for event in since
        ),
    )


def request(
    client: Any,
    repo: str,
    pr: dict[str, Any],
    settings: dict[str, Any],
    action: str,
    dry_run: bool,
) -> dict[str, Any] | None:
    """Ask for a review of the head when nobody has; None when none is due."""
    author = pr.get("user") or {}
    if (
        pr.get("state") != "open"
        or pr.get("draft")
        or (author.get("login"), author.get("type")) != ("dependabot[bot]", "Bot")
        or any(
            (pr[side].get("repo") or {}).get("full_name", "").lower() != repo
            for side in ("head", "base")
        )
        or action == "rebase"
        or pr.get("mergeable_state") in {"behind", "dirty"}
    ):
        return None
    state = read_state(client, repo, pr)
    if state.reviews:
        return {"state": "reviewed"}
    if state.pending:
        return {"state": "pending"}
    if state.errors >= ERROR_LIMIT:
        return {"state": "unavailable", "detail": "Copilot's review failed twice"}
    if state.rebase_asked:
        return None
    if dry_run:
        return {"state": "would_ask", "effort": settings["effort"]}
    path = f"/repos/{repo}/pulls/{pr['number']}"
    current = client.request("GET", path)
    if (
        current["head"]["sha"] != pr["head"]["sha"]
        or current.get("state") != "open"
        or current.get("draft")
        or current.get("mergeable_state") in {"behind", "dirty"}
    ):
        return None
    try:
        client.request(
            "POST",
            f"{path}/copilot-code-review",
            {"review_effort": settings["effort"]},
        )
    except (AutomationError, subprocess.SubprocessError, ValueError, OSError) as exc:
        answer = str(exc)
        if ALREADY_ASKED.search(answer):
            return {"state": "asked", "already_pending": True}
        return {
            "state": "unavailable" if REFUSED.search(answer) else "uncertain",
            "detail": answer[:600],
        }
    return {"state": "asked"}


def merge_block(
    client: Any, repo: str, pr: dict[str, Any], asked: dict[str, Any] | None
) -> tuple[str, str] | None:
    """Return why Copilot's review stops a merge now, or None when it doesn't."""
    state = read_state(client, repo, pr)
    if state.reviews:
        comments = client.pages(f"/repos/{repo}/pulls/{pr['number']}/comments")
        if any(
            item.get("pull_request_review_id") in state.reviews for item in comments
        ):
            return "hold", COMMENTED
        return None
    answer = (asked or {}).get("state")
    if answer == "uncertain":
        return "wait", UNCONFIRMED
    # The timeline may not show a request from this scan yet, only an older one.
    if answer == "asked" and not asked.get("already_pending"):
        return "wait", WAITING
    if answer == "unavailable" or state.errors >= ERROR_LIMIT:
        return None
    first = state.first_requested
    if first and dt.datetime.now(dt.UTC) - first >= REVIEW_WAIT:
        return None
    return "wait", WAITING
