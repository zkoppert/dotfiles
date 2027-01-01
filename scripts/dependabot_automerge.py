#!/usr/bin/env python3
"""Scan configured repositories for passing Dependabot updates without inbox coupling."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import dependabot_copilot
import dependabot_docker
import dependabot_repair
import dependency_advisories
import yaml
from dependabot_alerts import publish
from dependabot_api import AutomationError, GitHub, classify_ci
from dependabot_scope import in_scope
from dependency_context import collect_ci_context
from dependency_failures import ReviewBlocked
from dependency_review import review

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / ".copilot/skills/triage-dependabot")
)
from triage_dependabot import (
    detect_bump,
    is_prerelease_target,
    skipped_dependency_match,
)

LOG = logging.getLogger("dependabot-automerge")
DEFAULT_CONFIG = Path.home() / ".config/dependabot-automerge/config.yml"
DEFAULT_REPORT = Path.home() / "Library/Logs/dependabot-automerge.json"
BOT = "dependabot[bot]"
NAME = r"[a-z0-9][a-z0-9_.-]*"
# Titles of Action pins without a version: "bump owner/repo from <id> to <id>",
# with an optional conventional-commit prefix. Ids are 40 characters or short
# and backticked; both occur.
COMMIT_ID = r"(?:`[0-9a-f]{7,40}`|[0-9a-f]{7,40})"
SHA_ONLY_TITLE = re.compile(
    r"(?:[a-z]+(?:\([^)]*\))?!?: )?bump (?P<name>[\w.-]+/[\w./-]+) "
    rf"from (?P<old>{COMMIT_ID}) to (?P<new>{COMMIT_ID})(?: in \S+)?",
    re.IGNORECASE,
)
CI_FAILING = ("hold", "CI checks failing")
COMMIT_ID_WAITS = "commit-id title waits for a current branch with passing checks"
REPAIR_DISABLED = "repair disabled; repaired head needs manual review"
REPAIR_CI_PENDING = "waiting for the original CI checks on the repaired head"
REPAIR_NATIVE = "repaired head is under native pipeline custody"


API_ERRORS = (
    AutomationError,
    subprocess.SubprocessError,
    ValueError,
    KeyError,
    TypeError,
    OSError,
)


def load_config(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    keys = {"enabled", "organizations", "repositories", "exclude_repositories"}
    if not isinstance(data, dict) or set(data) - keys - {"repair", "copilot_review"}:
        raise AutomationError("config must be a mapping with supported keys only")
    if type(data.get("enabled")) is not bool:
        raise AutomationError("enabled must be true or false")
    data["repair"] = dependabot_repair.parse_settings(data.get("repair"))
    data["copilot_review"] = dependabot_copilot.parse_settings(
        data.get("copilot_review")
    )
    for key in keys - {"enabled"}:
        values = data.get(key, [])
        pattern = NAME if key == "organizations" else rf"{NAME}/\.?{NAME}"
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not re.fullmatch(pattern, value.lower())
            for value in values
        ):
            raise AutomationError(f"{key} must contain valid names")
        data[key] = sorted({value.lower() for value in values})
    if not data["organizations"] and not data["repositories"]:
        raise AutomationError("repository scope must not be empty")
    if any(not in_scope(repo, data) for repo in data["repair"]["repositories"]):
        raise AutomationError("repair repositories must be inside the scan scope")
    return data


def discover(client: GitHub, config: dict[str, Any]) -> list[str]:
    repos = set(config["repositories"])
    for org in config["organizations"]:
        for repo in client.pages(
            f"/orgs/{org}/repos?type=all", "map({full_name, archived, disabled})"
        ):
            name = repo["full_name"].lower()
            if (
                in_scope(name, config)
                and not repo.get("archived")
                and not repo.get("disabled")
            ):
                repos.add(name)
    return sorted(repo for repo in repos if in_scope(repo, config))


def names_direct_action_pair(title: str, dependencies: list[dict[str, Any]]) -> bool:
    """Whether review evidence has a direct Action pair the commit-id title names."""
    match = SHA_ONLY_TITLE.fullmatch(title)
    if match is None or any(item.get("ecosystem") != "actions" for item in dependencies):
        return False
    name = "/".join(match["name"].lower().split("/")[:2])
    old, new = (match[key].strip("`").lower() for key in ("old", "new"))
    return any(
        str(item.get("name", "")).lower() == name
        and str(item.get("old_sha", "")).startswith(old)
        and str(item.get("new_sha", "")).startswith(new)
        and any(
            not str(ref.get("selector", "")).startswith("nested:")
            for ref in item.get("references", [])
        )
        for item in dependencies
    )


def check_state(client: GitHub, repo: str, sha: str) -> str:
    checks = client.pages(
        f"/repos/{repo}/commits/{sha}/check-runs?filter=latest", ".check_runs"
    )
    statuses = client.pages(f"/repos/{repo}/commits/{sha}/statuses")
    return classify_ci(checks, statuses, sha)


def versioned(pr: dict[str, Any]) -> bool:
    return detect_bump(pr) in {"patch", "minor", "major"}


def docker_security(
    client: GitHub, repo: str, pr: dict[str, Any], registry: Any
) -> dict[str, Any]:
    """Stand in for the source review with the digest rule's evidence and exact-head CI."""
    docker = dependabot_docker.verify(client, repo, pr, registry)
    context = collect_ci_context(client, repo, pr["head"]["sha"])
    if classify_ci(context["checks"], context["statuses"], pr["head"]["sha"]) != "passing":
        raise ReviewBlocked("CI is not passing on the exact head")
    names = ", ".join(f"{u['image']}:{u['tag']}" for u in docker["updates"])
    return {
        "decision": "allow",
        "summary": f"digest-only refresh of official image {names} matches the registry",
        "evidence": {"consumer_context": context, "docker": docker},
    }


def evaluate(
    client: GitHub, repo: str, pr: dict[str, Any], login: str
) -> tuple[str, str]:
    if pr.get("state") != "open" or pr.get("draft"):
        return "hold", "not an open, non-draft PR"
    if pr.get("user", {}).get("login") != BOT or pr["user"].get("type") != "Bot":
        return "hold", "author is not the Dependabot bot"
    if pr.get("auto_merge"):
        return "hold", "existing deferred auto-merge needs human attention"
    if pr["head"].get("repo", {}).get("full_name", "").lower() != repo:
        return "hold", "head branch is outside the target repository"
    if pr["base"].get("repo", {}).get("full_name", "").lower() != repo:
        return "hold", "base repository does not match policy"
    if skipped_dependency_match(pr):
        return "hold", "dependency excluded by existing safety policy"
    # A commit-id title has no semver to classify. The review still requires
    # both pinned commits to be the targets of stable vX.Y.Z tags before an
    # allow verdict, so the title gate only defers to it here.
    match = SHA_ONLY_TITLE.fullmatch(pr.get("title") or "")
    sha_only = match is not None
    # A commit id can look like a prerelease suffix (3a5...). Only the title's
    # two captured ids and echoes of them in the body are masked, and an echo
    # must be followed by whitespace, the end, or closing punctuation then
    # either. Any other continuation (+build, ~1, .dev1) is part of a version.
    scanned = pr
    if sha_only:
        spans = sorted(match.span(key) for key in ("old", "new"))
        title, cursor = "", 0
        for start, end in spans:
            title += pr["title"][cursor:start] + "ID"
            cursor = end
        title += pr["title"][cursor:]
        ids = [match[key].strip("`") for key in ("old", "new")]
        echo = re.compile(
            r"(?<![A-Za-z0-9_-])(?<![A-Za-z0-9_-]\.)"
            rf"(?:{'|'.join(map(re.escape, ids))})"
            r"(?=[`'\")\],.;:!?]*(?:\s|$))",
            re.IGNORECASE,
        )
        scanned = {**pr, "title": title, "body": echo.sub("ID", pr.get("body") or "")}
    if is_prerelease_target(scanned) or (
        not sha_only and not versioned(pr) and not dependabot_docker.is_candidate(pr)
    ):
        return "hold", "prerelease or unknown upgrade"
    root = f"/repos/{repo}"
    number = pr["number"]
    reviews = client.pages(f"{root}/pulls/{number}/reviews")
    comments = client.pages(f"{root}/issues/{number}/comments")
    inline = client.pages(f"{root}/pulls/{number}/comments")
    if any((item.get("user") or {}).get("type") != "Bot" for item in inline):
        return "hold", "human inline review activity"
    for item in reviews + comments:
        author = item.get("user") or {}
        body = item.get("body") or ""
        own_approval = (
            item.get("state") == "APPROVED"
            and item.get("commit_id")
            and body == f"<!-- dependabot-automerge:review:{item['commit_id']} -->"
        )
        own_rebase = "state" not in item and re.fullmatch(
            r"@dependabot rebase\n\n<!-- dependabot-automerge:[0-9a-f]{1,40} -->", body
        )
        automation = author.get("login") == login and (own_approval or own_rebase)
        if item.get("state") == "CHANGES_REQUESTED" or (
            author.get("type") != "Bot" and not automation
        ):
            return "hold", "human activity or requested changes"
    needs_rebase = pr.get("mergeable_state") in {"behind", "dirty"}
    # The stable-tag check runs only in the review, after this gate. A commit-id
    # title must not earn a rebase request or a repair attempt before it.
    if sha_only and needs_rebase:
        return "hold", COMMIT_ID_WAITS
    if not needs_rebase:
        checks = check_state(client, repo, pr["head"]["sha"])
        if sha_only and checks == "failing":
            return "hold", COMMIT_ID_WAITS
        if checks == "failing":
            comparison = client.request(
                "GET",
                f"{root}/compare/{pr['base']['sha']}...{pr['head']['sha']}",
                expression="{merge_base: .merge_base_commit.sha}",
            )
            merge_base = comparison.get("merge_base")
            if not isinstance(merge_base, str) or not merge_base:
                raise AutomationError("CI recovery comparison lacks a merge base")
            needs_rebase = merge_base != pr["base"]["sha"]
        if checks != "passing" and not needs_rebase:
            return "wait" if checks == "pending" else "hold", f"CI checks {checks}"
    if needs_rebase:
        marker = f"<!-- dependabot-automerge:{pr['head']['sha']} -->"
        if any(
            marker in item.get("body", "")
            and item.get("user", {}).get("login") == login
            for item in comments
        ):
            return "wait", "rebase already requested for this revision"
        return "rebase", "branch needs a Dependabot rebase"
    if pr.get("mergeable") is not True:
        return "wait", "mergeability not confirmed"
    return "merge", "stable upgrade with passing checks"


def reviewed_ci_matches(
    client: GitHub, repo: str, sha: str, security: dict[str, Any]
) -> bool:
    evidence = security.get("evidence")
    context = evidence.get("consumer_context") if isinstance(evidence, dict) else None
    if (
        not isinstance(context, dict)
        or context.get("head_sha") != sha
        or any(not isinstance(context.get(key), list) for key in ("checks", "statuses"))
    ):
        raise AutomationError("security review lacks current-head CI evidence")
    expected = {key: context[key] for key in ("head_sha", "checks", "statuses")}
    current = collect_ci_context(client, repo, sha)
    return (
        current == expected
        and classify_ci(current["checks"], current["statuses"], sha) == "passing"
    )


def advisory_cleared(
    client: GitHub, security: dict[str, Any], result: dict[str, Any]
) -> bool:
    """Read advisories again before a write; the reviewed evidence may be stale."""
    try:
        dependency_advisories.recheck(
            client, security.get("evidence", {}).get("dependencies", [])
        )
    except API_ERRORS as exc:
        result.update(action="hold", reason=f"advisory recheck: {exc}")
        if isinstance(exc, ReviewBlocked) and exc.code is not None:
            result.update(reason_code=exc.code, review_stage=exc.stage)
        return False
    return True


def handle(
    client: GitHub,
    config: dict[str, Any],
    repo: str,
    number: int,
    login: str,
    dry_run: bool,
    lane: dependabot_repair.Lane | None = None,
    registry: Any = None,
) -> dict[str, Any]:
    if not in_scope(repo, config):
        raise AutomationError(f"repository outside policy: {repo}")
    path = f"/repos/{repo}/pulls/{number}"
    settings = config.get("copilot_review")
    wants_review = dependabot_copilot.applies(settings, repo)
    if wants_review:
        client = dependabot_copilot.WithoutCopilotChecks(client, repo)
    pr = client.request("GET", path)
    action, reason = evaluate(client, repo, pr, login)
    sha = pr["head"]["sha"]
    result = {
        "repo": repo,
        "number": number,
        "sha": sha,
        "action": action,
        "reason": reason,
        "url": pr["html_url"],
        "bump": detect_bump(pr),
        "dry_run": dry_run,
    }
    asked = None
    if wants_review:
        asked = dependabot_copilot.request(client, repo, pr, settings, action, dry_run)
        if asked:
            result["copilot_review"] = asked

    def copilot_blocks(current: dict[str, Any]) -> bool:
        if not wants_review:
            return False
        block = dependabot_copilot.merge_block(client, repo, current, asked)
        if block:
            result.update(action=block[0], reason=block[1])
        return bool(block)

    # An unanswered request may still arrive, so this scan writes nothing more.
    uncertain = (asked or {}).get("state") == "uncertain"
    if (action, reason) == CI_FAILING and lane is not None and not uncertain:
        update = lane.attempt(
            client,
            repo,
            pr,
            lambda current: evaluate(client, repo, current, login) == CI_FAILING,
        )
        result.update(update or {})
        return result
    repaired = lane.history(repo, pr) if lane is not None else None
    if repaired is not None and action == "rebase":
        # A Dependabot rebase would silently discard the reviewed repair commit.
        result.update(action="hold", reason="repaired branch needs a manual rebase")
        return result
    if repaired is not None and action == "merge":
        if lane.target(repo) is None:
            result.update(action="hold", reason=REPAIR_DISABLED)
            return result
        if not lane.expected_ci_passing(client, repo, pr, repaired):
            result.update(action="wait", reason=REPAIR_CI_PENDING)
            return result
        if dry_run:
            result.update(
                action="wait",
                reason="repaired head passed its expected CI",
                repair={
                    "next_gate": "full evidence-bound security review, then "
                    "approval and merge on a later non-preview scan"
                },
            )
            return result
    if action == "merge" and copilot_blocks(pr):
        return result
    if action == "merge":
        try:
            receipt = None
            if repaired is not None:
                receipt = lane.receipt(client, repo, pr)
                if receipt is None:
                    raise ReviewBlocked(
                        "repair receipt does not match the evaluated revision",
                        "repair_unverified",
                    )
            if dependabot_docker.is_candidate(pr):
                if receipt is not None:
                    raise ReviewBlocked("repaired head cannot use the Docker digest rule")
                security = docker_security(
                    client, repo, pr, registry or dependabot_docker.docker_hub_digest
                )
            else:
                security = (
                    review(client, repo, pr, repair=receipt)
                    if receipt is not None
                    else review(client, repo, pr)
                )
            result["security_review"] = {
                key: value for key, value in security.items() if key != "evidence"
            }
            result["security_review"]["dependencies"] = [
                {key: value for key, value in dependency.items() if key != "patches"}
                for dependency in security.get("evidence", {}).get("dependencies", [])
            ]
            dependencies = security.get("evidence", {}).get("dependencies", [])
            # A commit-id title skips the semver gate only for the Action pin it
            # names; the version lane must never approve it on other evidence.
            if (
                security["decision"] == "allow"
                and SHA_ONLY_TITLE.fullmatch(pr.get("title") or "")
                and not names_direct_action_pair(pr["title"], dependencies)
            ):
                result.update(
                    action="hold",
                    reason="commit-id title needs Action-only review evidence",
                )
            elif security["decision"] != "allow":
                result.update(
                    action="hold",
                    reason="security review: "
                    + " ".join(security["summary"].split())[:600],
                )
        except API_ERRORS as exc:
            result.update(action="hold", reason=f"security review unavailable: {exc}")
            if isinstance(exc, ReviewBlocked) and exc.code is not None:
                result.update(reason_code=exc.code, review_stage=exc.stage)
    if dry_run or result["action"] not in {"merge", "rebase"}:
        return result
    current = client.request("GET", path)
    if (
        current["head"]["sha"] != sha
        or current["base"].get("sha") != pr["base"].get("sha")
        or current.get("state") != "open"
        or current.get("title") != pr.get("title")
    ):
        result.update(action="wait", reason="PR changed during evaluation")
        return result
    action_now, reason_now = evaluate(client, repo, current, login)
    if action_now != action:
        result.update(
            action="hold" if action_now == "hold" else "wait", reason=reason_now
        )
        return result
    if action == "rebase":
        client.request(
            "POST",
            f"/repos/{repo}/issues/{number}/comments",
            {"body": f"@dependabot rebase\n\n<!-- dependabot-automerge:{sha} -->"},
        )
        return result
    reviews = client.pages(f"{path}/reviews")
    own = [
        review
        for review in reviews
        if review.get("user", {}).get("login") == login
        and review.get("state") != "COMMENTED"
    ]
    if not own or own[-1].get("state") != "APPROVED" or own[-1].get("commit_id") != sha:
        if not reviewed_ci_matches(client, repo, sha, security) or (
            repaired is not None
            and not lane.expected_ci_passing(client, repo, pr, repaired)
        ):
            result.update(action="wait", reason="CI evidence changed or is not passing")
            return result
        if repaired is not None and (native := lane.native(client, repo, sha)):
            result.update(action="hold", reason=f"{REPAIR_NATIVE}: {native}")
            return result
        if not advisory_cleared(client, security, result) or copilot_blocks(current):
            return result
        client.request(
            "POST",
            f"{path}/reviews",
            {
                "event": "APPROVE",
                "commit_id": sha,
                "body": f"<!-- dependabot-automerge:review:{sha} -->",
            },
        )
    ready = client.request("GET", path)
    if (
        ready["head"]["sha"] != sha
        or ready["base"].get("sha") != pr["base"].get("sha")
        or ready.get("state") != "open"
        or ready.get("title") != pr.get("title")
    ):
        raise AutomationError(f"PR changed after approval: {repo}#{number}")
    final_action, final_reason = evaluate(client, repo, ready, login)
    if final_action != "merge":
        result.update(
            action="wait" if final_action == "rebase" else final_action,
            reason=f"{final_reason} after approval",
        )
        return result
    if ready.get("mergeable_state") in {None, "unknown"}:
        result.update(action="wait", reason="mergeability not confirmed after approval")
        return result
    if ready.get("mergeable_state") != "clean":
        result.update(action="hold", reason="waiting for branch policy after approval")
        return result
    if not reviewed_ci_matches(client, repo, sha, security) or (
        repaired is not None
        and not lane.expected_ci_passing(client, repo, pr, repaired)
    ):
        result.update(action="wait", reason="CI evidence changed or is not passing")
        return result
    if repaired is not None and (native := lane.native(client, repo, sha)):
        result.update(action="hold", reason=f"{REPAIR_NATIVE}: {native}")
        return result
    if not advisory_cleared(client, security, result) or copilot_blocks(ready):
        return result
    response = client.request(
        "PUT", f"{path}/merge", {"sha": sha, "merge_method": "squash"}
    )
    if response.get("merged") is not True:
        raise AutomationError(
            f"merge not completed: {repo}#{number}: {response.get('message')}"
        )
    result["action"] = "merged"
    return result


def scan(
    client: GitHub,
    config: dict[str, Any],
    dry_run: bool,
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if report is None:
        report = {}
    report.update(
        {
            "started_at": dt.datetime.now(dt.UTC).isoformat(),
            "dry_run": dry_run,
            "repositories": [],
            "excluded_repositories": list(config["exclude_repositories"]),
            "scope_confirmed": True,
            "scope": {
                key: list(config[key])
                for key in ("organizations", "repositories", "exclude_repositories")
            },
            "completed_repositories": [],
            "failed_prs": [],
            "decisions": [],
            "errors": [],
        }
    )
    login = client.request("GET", "/user")["login"]
    repair = config.get("repair") or dependabot_repair.parse_settings(None)
    # The lane always exists so repair history keeps its guards after opt-out.
    lane = dependabot_repair.Lane(repair, dry_run)
    if not dry_run:
        try:
            lane.reconcile(report)
        except API_ERRORS as exc:
            report["errors"].append(f"repair Codespace reconciliation failed: {exc}")
    for repo in discover(client, config):
        try:
            metadata = client.request(
                "GET", f"/repos/{repo}", expression="{archived, disabled, permissions}"
            )
            if metadata.get("archived") or metadata.get("disabled"):
                continue
            if not (metadata.get("permissions") or {}).get("push"):
                raise AutomationError(f"write permission unavailable: {repo}")
            report["repositories"].append(repo)
            for pr in client.pages(
                f"/repos/{repo}/pulls?state=open",
                "map({number, user: {login: .user.login}})",
            ):
                if pr.get("user", {}).get("login") != BOT:
                    continue
                try:
                    decision = handle(
                        client, config, repo, pr["number"], login, dry_run, lane
                    )
                    report["decisions"].append(decision)
                    LOG.info(
                        "%s#%s: %s (%s)",
                        repo,
                        pr["number"],
                        decision["action"],
                        decision["reason"],
                    )
                except API_ERRORS as exc:
                    report["failed_prs"].append(f"{repo}#{pr['number']}")
                    report["errors"].append(f"{repo}#{pr['number']}: {exc}")
            report["completed_repositories"].append(repo)
        except API_ERRORS as exc:
            report["errors"].append(f"{repo}: {exc}")
    report["finished_at"] = dt.datetime.now(dt.UTC).isoformat()
    return report


def failed_run(
    args: argparse.Namespace, report: dict[str, Any] | None, exc: Exception
) -> int:
    report = report or {"decisions": [], "errors": [], "dry_run": args.dry_run}
    report["errors"].append(f"worker failure: {exc}")
    report["finished_at"] = dt.datetime.now(dt.UTC).isoformat()
    if not args.dry_run:
        try:
            publish(report, args.report)
        except (OSError, ValueError, subprocess.SubprocessError) as alert_error:
            LOG.error("Unable to publish worker failure: %s", alert_error)
    print(json.dumps(report, indent=2))
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read GitHub only; print the report without saving it.",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if receipt := os.environ.get("DEPENDABOT_WORKER_STARTED"):
        Path(receipt).touch(mode=0o600)
    report = None
    try:
        config = load_config(args.config)
        if not args.dry_run and not config["enabled"]:
            LOG.info("Automation is disabled; use --dry-run to preview.")
            return 0
        args.report.parent.mkdir(parents=True, exist_ok=True)
        with args.report.with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                LOG.info(
                    "Another Dependabot scan is running; skipping this invocation."
                )
                return 0
            report = {}
            try:
                scan(
                    GitHub(read_only=args.dry_run), config, args.dry_run, report=report
                )
                if not args.dry_run:
                    publish(report, args.report)
                print(json.dumps(report, indent=2))
                return 1 if report["errors"] else 0
            except Exception as exc:
                LOG.exception("Dependabot scan stopped")
                return failed_run(args, report, exc)
    except Exception as exc:
        LOG.exception("Dependabot initialization stopped")
        return failed_run(args, report, exc)


if __name__ == "__main__":
    sys.exit(main())
