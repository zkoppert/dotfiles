"""Publish private reports and send one deduplicated, clickable help alert."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dependabot_api import AutomationError, GitHub
from dependabot_scope import confirmed_scope, in_scope
from dependency_failures import REASONS

LOG = logging.getLogger("dependabot-automerge")
GROUP = "dependabot-automerge-help"
JOB_ALERT_PATH = Path.home() / ".local/bin/job-alert"
ENV_LAUNCH_FAILURES = (126, 127)
# One key for every refusal, so an outage alerts once whichever updates it reaches.
COPILOT_UNAVAILABLE = "copilot:unavailable"
# A held update is often merged by hand soon after it opens. Wait before alerting.
ALERT_WAIT = dt.timedelta(hours=2)
# Hourly scans don't start exactly an hour apart, so the second rescan can be early.
ALERT_WAIT_TOLERANCE = dt.timedelta(minutes=5)


NETWORK_MARKERS = ("enetunreach", "timed out", "network", "could not resolve host")


def unreachable(errors: list[str]) -> bool:
    """Whether scan errors show GitHub could not be reached at all."""
    return any(
        marker in error.lower() for error in errors for marker in NETWORK_MARKERS
    )


def outage_path(report_path: Path) -> Path:
    return report_path.with_suffix(".outage.json")


def outage_kinds(report_path: Path) -> list[str]:
    """Failure kinds already announced since the last clean run.

    Unreadable state means no banner is remembered, so an alert may repeat
    but is never lost.
    """
    try:
        kinds = json.loads(outage_path(report_path).read_text())
    except (OSError, ValueError):
        return []
    return kinds if isinstance(kinds, list) else []


class AlertHistoryError(OSError):
    """Notification history could not be saved, so delivery cannot be deduplicated."""


def save(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as output:
        temporary = Path(output.name)
        json.dump(payload, output, indent=2)
        output.write("\n")
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def identity_of(item: dict[str, Any]) -> str:
    return f"{item['repo']}#{item['number']}"


def held_decisions(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Held updates to tell the operator about, without those still in the wait."""
    scope = confirmed_scope(report)
    if scope is None:
        return []
    waiting = set(report.get("waiting_updates", []))
    return [
        item
        for item in [*report.get("previous_holds", []), *report.get("decisions", [])]
        if item["action"] == "hold"
        and in_scope(item["repo"], scope)
        and identity_of(item) not in waiting
    ]


def scan_time(value: Any) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("scan time has no time zone")
    return parsed


def waiting_updates(
    report: dict[str, Any], report_path: Path, previously_held: set[str] | None
) -> list[str]:
    """Held updates still inside the wait; saves one first-held time for each.

    The times stay out of the alerts file, where the GitHub monitor reads a key
    as a delivered note.
    """
    report.pop("waiting_updates", None)
    scope = confirmed_scope(report)
    if scope is None:
        return []
    try:
        started = scan_time(report.get("started_at"))
    except (TypeError, ValueError):
        return []  # The wait can't be measured, so nothing waits.
    timers_path = report_path.with_suffix(".timers.json")
    unreadable = False
    timers = {}
    try:
        stored = json.loads(timers_path.read_text())
        timers = {key: scan_time(value) for key, value in stored.items()}
    except FileNotFoundError:
        pass
    except (AttributeError, TypeError, ValueError, OSError) as exc:
        LOG.warning("Alert timers unreadable; alerting without the wait: %s", exc)
        unreadable = True
    kept = {}
    waiting = []
    for identity in sorted({identity_of(item) for item in held_decisions(report)}):
        first = timers.get(identity)
        if unreadable or (first is None and identity in (previously_held or ())):
            # Backdated so the update stays due if this delivery fails.
            first = started - ALERT_WAIT
        elif previously_held is not None and identity not in previously_held:
            # A timer the last report did not hold is left over from a failed save.
            first = None
        kept[identity] = first or started
        if started - kept[identity] < ALERT_WAIT - ALERT_WAIT_TOLERANCE:
            waiting.append(identity)
    try:
        save(timers_path, {key: value.isoformat() for key, value in kept.items()})
    except OSError:
        # The next scan finds a held update without a timer and alerts.
        LOG.warning("Unable to save alert timers")
    return waiting


def latest_decisions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One decision for each update; the later one replaces the earlier."""
    return list({(item["repo"], item["number"]): item for item in items}.values())


def copilot_decisions(report: dict[str, Any], state: str) -> list[dict[str, Any]]:
    scope = confirmed_scope(report)
    if scope is None:
        return []
    items = report.get("decisions", [])
    if state == "unavailable":
        items = [*report.get("previous_unreviewed", []), *items]
    return [
        item
        for item in latest_decisions(items)
        if item.get("copilot_review", {}).get("state") == state
        and in_scope(item["repo"], scope)
    ]


def actionable(report: dict[str, Any]) -> dict[str, tuple[str, str]]:
    items = {}
    if copilot_decisions(report, "unavailable"):
        digest = hashlib.sha256(COPILOT_UNAVAILABLE.encode()).hexdigest()
        items[COPILOT_UNAVAILABLE] = (digest, "")
    for decision in held_decisions(report):
        key = f"{decision['repo']}#{decision['number']}@{decision['sha']}"
        security = decision.get("security_review") or {}
        code = decision.get("reason_code")
        reason_identity = (
            code if isinstance(code, str) and code in REASONS else decision["reason"]
        )
        identity = [
            decision["sha"],
            reason_identity,
            security.get("summary"),
            security.get("findings"),
        ]
        fingerprint = json.dumps(identity, sort_keys=True)
        url = decision.get("url", "")
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc != "github.com":
            url = ""
        items[key] = (hashlib.sha256(fingerprint.encode()).hexdigest(), url)
    for error in [*report.get("previous_errors", []), *report.get("errors", [])]:
        digest = hashlib.sha256(error.encode()).hexdigest()
        items["error:" + digest] = (digest, "")
    return items


def incomplete_observation(key: str, report: dict[str, Any]) -> bool:
    identity = key.partition("@")[0]
    return bool(report.get("errors")) and (
        identity in report.get("failed_prs", [])
        or identity.rsplit("#", 1)[0] not in report.get("completed_repositories", [])
    )


def review_failure_details(item):
    """Classify old reports without ever publishing their diagnostic text."""
    code = item.get("reason_code")
    if isinstance(code, str) and code in REASONS:
        return REASONS[code]
    reason = item.get("reason", "")
    legacy = (
        (
            "workflow contains changes beyond pinned Action references",
            "reference_unsupported",
        ),
        (
            "Action reference lacks matching dependency graph evidence",
            "graph_incomplete",
        ),
        ("patch unavailable:", "source_unavailable"),
        ("exceeds the automated review size limit", "large_review_required"),
        ("exceeds inline review limits", "large_review_required"),
    )
    return next((REASONS[code] for marker, code in legacy if marker in reason), None)


def report_markdown(report: dict[str, Any]) -> str:
    stamp = report.get("finished_at") or time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
    )
    if not re.fullmatch(r"[0-9T:Z+.\-]+", stamp):
        raise ValueError("Invalid report timestamp")
    lines = [
        "# Dependabot needs attention",
        "",
        "Secret gists are unlisted. Anyone with this URL can read this report.",
        "GitHub retains earlier gist revisions. Anyone with this URL can read them.",
        "",
        "Each pull request (PR) needs passing continuous integration (CI) checks and security review before an automatic merge.",
        "",
        "This report shows the last published alert, not a live scan. Earlier snapshots stay on the Mac.",
        "",
        f"Report time: `{stamp}`",
        "",
        "## Review blocked updates",
        "",
    ]
    held = {}
    for item in held_decisions(report):
        held[(item["repo"], item["number"])] = item
    for index, item in enumerate(held.values(), 1):
        repo, number = item["repo"], item["number"]
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*/\.?[A-Za-z0-9][A-Za-z0-9_.-]*", repo
        ):
            raise ValueError("Invalid report repository")
        if type(number) is not int or number < 1:
            raise ValueError("Invalid report pull request")
        reason = item["reason"]
        stage = None
        if reason.startswith("automatic repair held:"):
            explanation = "Automatic CI repair stopped before it could fix the failure."
            step = (
                "Inspect the failed checks and the private repair record, "
                "then fix the PR manually."
            )
        elif reason == "repaired branch needs a manual rebase":
            explanation = "The branch contains a repair commit and its base changed."
            step = "Rebase the branch manually and keep the repair commit."
        elif reason == "repair disabled; repaired head needs manual review":
            explanation = (
                "The branch contains a repair commit, but repair is now off for it."
            )
            step = "Review the repair commit manually, or re-enable repair for the repository."
        elif reason.startswith("CI checks absent"):
            explanation = (
                "No successful CI checks were reported for the current PR revision."
            )
            step = "Find why no check succeeded, then obtain a passing check."
        elif reason.startswith("CI checks failing"):
            explanation = (
                "At least one CI check failed or reported an unsupported conclusion."
            )
            step = (
                "Inspect the failed checks and obtain passing results before approval."
            )
        elif reason.startswith("CI checks"):
            explanation = "The required CI checks have not finished successfully."
            step = "Wait for the checks and inspect any failures before approval."
        elif reason.startswith("Copilot commented"):
            explanation = "Copilot left a comment on the current commit."
            step = "Read the Copilot comment, then merge or close the update yourself."
        elif reason.startswith("human"):
            explanation = "Human activity or requested changes stopped automation."
            step = "Review the discussion and address the human feedback."
        elif reason.startswith("security review unavailable"):
            details = review_failure_details(item)
            if details is None:
                explanation = "The dependency security review could not finish."
                step = (
                    "Inspect the private diagnostics and complete the upstream review."
                )
            else:
                stage, explanation, step = details
        elif reason.startswith("security review:"):
            explanation = "The dependency security review requires manual attention."
            step = "Inspect the recorded findings before approving the update."
        elif reason == "existing deferred auto-merge needs human attention":
            explanation = "An existing auto-merge request prevents the handler from taking action."
            step = "Inspect the auto-merge setting and resolve the hold manually."
        elif reason == "waiting for branch policy after approval":
            explanation = "GitHub branch protections are not yet satisfied."
            step = "Review required approvals and branch rules. Keep branch protection enabled."
        elif reason == "dependency excluded by existing safety policy":
            explanation = "The dependency is excluded by a separate safety policy."
            step = "Review that policy manually before taking action."
        elif reason == "prerelease or unknown upgrade":
            explanation = "The upgrade could not be classified as a stable release."
            step = "Verify the target version and review compatibility manually."
        else:
            explanation = "The update did not satisfy the automation policy."
            step = (
                "Inspect the pull request and private diagnostics before taking action."
            )
        url = f"https://github.com/{repo}/pull/{number}"
        lines += [f"### {index}. `{repo}` #{number}", "", explanation, ""]
        if stage is not None:
            lines += [f"Review stage: `{stage}`.", ""]
        lines += [step, ""]
        if item.get("url") == url:
            lines += [f"[Open the pull request]({url})", ""]
    if not held:
        if confirmed_scope(report) is not None:
            lines += [
                "No pull requests currently require attention in this report.",
                "",
            ]
        else:
            lines += [
                "PR details are withheld until the current repository scope is confirmed.",
                "",
            ]
    unreviewed = copilot_decisions(report, "unavailable")
    if unreviewed:
        lines += [
            "## Check Copilot reviews",
            "",
            "Copilot could not review these updates. The other merge gates still apply.",
            "Check Copilot access and quota.",
            "",
        ]
        lines += [
            f"- [`{item['repo']}` #{int(item['number'])}]"
            f"(https://github.com/{item['repo']}/pull/{int(item['number'])})"
            for item in unreviewed
        ]
        lines += [""]
    errors = list(
        dict.fromkeys([*report.get("previous_errors", []), *report.get("errors", [])])
    )
    lines += ["## Check scan problems", ""]
    if errors:
        for error in errors:
            lower = error.lower()
            if "enetunreach" in lower or "timed out" in lower or "network" in lower:
                text = "The diagnostics suggest a network or package-feed problem. Check connectivity and retry."
            elif (
                "authentication" in lower
                or "permission" in lower
                or "401" in lower
                or "403" in lower
            ):
                text = "The diagnostics suggest an access problem. Check GitHub authentication and repository permissions."
            elif "bootstrap failure" in lower:
                text = "The scheduled worker could not start. Check its runtime and package-feed access."
            else:
                text = "The scan could not finish a request. Inspect the private diagnostics before retrying."
            lines += [f"- {text}"]
        lines += [""]
    else:
        lines += ["The scan reported no worker errors.", ""]
    lines += [
        "## Find private diagnostics",
        "",
        "Detailed reasons remain in `~/Library/Logs/dependabot-automerge.json`.",
        "The diagnostic log is `~/Library/Logs/triage-dependabot.log`.",
        "",
        "The full repository scope, raw logs, review findings, and source patches are not uploaded.",
        "No approval or merge safeguard is disabled by this report.",
        "",
    ]
    return "\n".join(lines)


def lint_report(body: str) -> None:
    try:
        subprocess.run(
            [
                sys.executable,
                str(Path.home() / ".copilot/skills/validate-style/lint.py"),
                "-",
            ],
            input=body,
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        LOG.error(
            "Help report style validation failed: %s\n%s",
            exc.stdout or "",
            exc.stderr or "",
        )
        raise


def publish_gist(report: dict[str, Any], report_path: Path) -> str:
    body = report_markdown(report)
    if len(body.encode()) > 128000:
        raise ValueError("The help report is too large to publish safely")
    lint_report(body)
    client = GitHub()
    owner = client.request("GET", "/user")["login"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", owner):
        raise ValueError("Invalid report account identity")
    state_path = report_path.with_suffix(".gist.json")
    if state_path.exists():
        state = json.loads(state_path.read_text())
    else:
        state = {"owner": owner, "marker": uuid.uuid4().hex, "id": None}
        save(state_path, state)
    if state["owner"] != owner or not re.fullmatch(r"[0-9a-f]{32}", state["marker"]):
        raise ValueError("The report gist state does not match the current account")
    description = f"Dependabot help report [{state['marker']}]"
    filename = "dependabot-help.md"

    def verify(gist):
        identity = gist["id"]
        if not re.fullmatch(r"[0-9a-f]{20,64}", identity):
            raise ValueError("Invalid report gist identity")
        url = f"https://gist.github.com/{owner}/{identity}"
        if (
            gist["public"] is not False
            or (state["id"] and identity != state["id"])
            or gist["owner"]["login"] != owner
            or gist["description"] != description
        ):
            raise ValueError(
                "The help gist must be secret, owned, and managed by this handler"
            )
        return url

    if not state["id"]:
        matches = [
            g for g in client.pages("/gists") if g.get("description") == description
        ]
        if len(matches) > 1:
            raise ValueError("More than one managed help gist needs manual inspection")
        gist = (
            matches[0]
            if matches
            else client.request(
                "POST",
                "/gists",
                {
                    "public": False,
                    "description": description,
                    "files": {filename: {"content": body}},
                },
            )
        )
        verify(gist)
        state["id"] = gist["id"]
        save(state_path, state)
    if not re.fullmatch(r"[0-9a-f]{20,64}", state["id"]):
        raise ValueError("Invalid cached report gist identity")
    path = f"/gists/{state['id']}"
    published = client.request("GET", path)
    verify(published)
    if published.get("files", {}).get(filename, {}).get("content") != body:
        client.request("PATCH", path, {"files": {filename: {"content": body}}})
        published = client.request("GET", path)
    url = verify(published)
    file = published["files"][filename]
    if published.get("truncated") or file.get("truncated") or file["content"] != body:
        raise ValueError("The published gist differs from the rendered report")
    return url


def job_alert_command(
    native: list[str], kind: str, title: str, message: str, url: str
) -> list[str]:
    """Wrap a notification command in job-alert when the router is installed.

    In mac mode, the router's default for a job without a route, it runs
    ``native`` unchanged. Without an executable router the command runs
    directly.
    """
    router = JOB_ALERT_PATH
    if not os.access(router, os.X_OK):
        return native
    # The inbox records an id once and drops later sends that reuse it. A fresh
    # id means a later alert is not dropped as a repeat. A retry after the
    # router already queued the alert, through a timeout or a router error,
    # can show it twice.
    alert_id = uuid.uuid4().hex[:16]
    wrapped = [
        str(router),
        "--source",
        "triage-dependabot",
        "--id",
        alert_id,
        "--kind",
        kind,
        "--title",
        title,
        "--message",
        message,
    ]
    if url:
        wrapped += ["--url", url]
    return [*wrapped, "--", *native]


def never_started(router: str, failure: Exception) -> bool:
    """Whether a failed router call stopped before the router ran and sent anything.

    ``env`` exits 126 or 127 when it can't run the router's interpreter. The
    router can exit the same way after it showed or queued the alert: it passes
    on the notifier's status, and gives 127 when the notifier times out. Only a
    call that sends nothing, its help, tells the two apart.
    """
    if isinstance(failure, OSError):
        return True
    if getattr(failure, "returncode", None) not in ENV_LAUNCH_FAILURES:
        return False
    try:
        probe = subprocess.run(
            [router, "--help"], capture_output=True, timeout=15, check=False
        )
    except subprocess.TimeoutExpired:
        return False
    return probe.returncode in ENV_LAUNCH_FAILURES


def send_alert(message: str, destination: str = "", kind: str = "action") -> None:
    binary = "/opt/homebrew/bin/terminal-notifier"
    executable = binary if Path(binary).exists() else shutil.which("terminal-notifier")
    if not executable:
        raise OSError("terminal-notifier is unavailable; help alert was not delivered")
    title = "Dependabot needs attention"
    native = [
        executable,
        "-title",
        title,
        "-message",
        message,
        "-group",
        GROUP,
        *(["-open", destination] if destination else []),
    ]
    command = job_alert_command(native, kind, title, message, destination)
    try:
        subprocess.run(
            command,
            capture_output=True,
            text=True,
            # The router may call the inbox and the Mac notifier in turn.
            timeout=15 if command is native else 90,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if command is native or not never_started(command[0], exc):
            raise
        LOG.warning(
            "job-alert did not start; sending the Mac alert directly: %s",
            (getattr(exc, "stderr", None) or str(exc)).strip(),
        )
        subprocess.run(native, capture_output=True, text=True, timeout=15, check=True)


def notify(
    report: dict[str, Any], report_path: Path, previously_held: set[str] | None
) -> None:
    report["waiting_updates"] = waiting_updates(report, report_path, previously_held)
    state_path = report_path.with_suffix(".alerts.json")
    try:
        previous = (
            json.loads(state_path.read_text())
            if state_path.exists() and not report.get("alert_history_invalid")
            else {}
        )
        if not isinstance(previous, dict):
            raise TypeError("alert state must be a mapping")
    except (TypeError, ValueError, OSError) as exc:
        LOG.warning("Alert history unavailable; retrying actionable alerts: %s", exc)
        previous = {}
    items = actionable(report)
    pending = [value for key, value in items.items() if previous.get(key) != value[0]]
    scope = confirmed_scope(report)
    observed = (
        {
            f"{item['repo']}#{item['number']}": item["sha"]
            for item in report.get("decisions", [])
        }
        if scope is not None
        else {}
    )
    delivered = {}
    # A scan that asked nothing says nothing about Copilot; only a request that
    # went through shows it is back. A refusal carried from an earlier scan says
    # nothing about this one.
    scan = {**report, "previous_unreviewed": []}
    copilot_back = bool(copilot_decisions(scan, "asked")) and not copilot_decisions(
        scan, "unavailable"
    )
    for key, value in previous.items():
        if key == COPILOT_UNAVAILABLE:
            if not copilot_back:
                delivered[key] = value
            continue
        identity, _, revision = key.partition("@")
        if key.startswith("error:") or observed.get(identity, revision) != revision:
            continue
        if scope is not None and not in_scope(identity.rsplit("#", 1)[0], scope):
            continue
        if scope is None or (
            identity not in observed and incomplete_observation(key, report)
        ):
            delivered[key] = value
    current_errors = actionable({"errors": report.get("errors", [])})
    updated = {
        key: value[0]
        for key, value in items.items()
        if not key.startswith("error:") or key in current_errors
    }
    if copilot_back:
        # A carried refusal is still delivered, but the next one must alert.
        updated.pop(COPILOT_UNAVAILABLE, None)
    delivered.update(
        {key: value for key, value in updated.items() if previous.get(key) == value}
    )
    # Retire resolved entries even if delivery of a different issue fails.
    try:
        save(state_path, delivered)
        report["alert_history_invalid"] = False
    except OSError:
        report["alert_history_invalid"] = True
        LOG.warning("Unable to retire alert history before delivery")
    if pending:
        snapshot = {
            key: value for key, value in report.items() if key != "notification_pending"
        }
        digest = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True).encode()
        ).hexdigest()
        directory = report_path.parent / f"{report_path.stem}-alerts"
        directory.mkdir(mode=0o700, exist_ok=True)
        target = directory / f"{digest}.json"
        save(target, snapshot)
        try:
            if (
                "github-unreachable" in outage_kinds(report_path)
                and not report.get("decisions")
                and unreachable(report.get("errors", []))
            ):
                raise OSError("GitHub is unreachable; help report not published")
            destination = publish_gist(snapshot, report_path)
        except (
            AutomationError,
            OSError,
            KeyError,
            TypeError,
            ValueError,
            subprocess.SubprocessError,
        ) as exc:
            LOG.exception("Unable to publish the secret help gist")
            raise OSError(
                "Secret gist publication failed; inspect the diagnostic log"
            ) from exc
        report["gist_url"] = destination
        quantity = "item needs" if len(pending) == 1 else "items need"
        message = f"{len(pending)} new or changed {quantity} attention. Select to open the details."
        report["notification_attempted"] = True
        send_alert(message, destination)
    # Only successful delivery can acknowledge newly observed problems.
    delivered.update(updated)
    try:
        save(state_path, delivered)
        report["alert_history_invalid"] = False
    except OSError as exc:
        report["alert_history_invalid"] = True
        raise AlertHistoryError(str(exc)) from exc


def publish(report: dict[str, Any], path: Path) -> None:
    report["run_receipt"] = os.environ.get("DEPENDABOT_WORKER_STARTED")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            path.with_suffix(".publish.lock"), os.O_CREAT | os.O_RDWR, 0o600
        )
        with os.fdopen(descriptor, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _publish(report, path)
            if report.get("errors") and (
                receipt := os.environ.get("DEPENDABOT_FAILURE_REPORTED")
            ):
                try:
                    Path(receipt).touch(mode=0o600)
                except OSError:
                    LOG.warning(
                        "The failure report was saved, but its startup receipt could not be written"
                    )
    except OSError:
        try:
            emergency_help(report, report_path=path, kind="storage")
        except (OSError, ValueError, subprocess.SubprocessError):
            LOG.exception("The emergency help alert also failed")
        raise


def emergency_help(
    report: dict[str, Any],
    message: str = "Dependabot couldn't save its report. Check ~/Library/Logs/triage-dependabot.log.",
    report_path: Path | None = None,
    kind: str = "storage",
) -> None:
    receipt = os.environ.get("DEPENDABOT_FALLBACK_ALERT_SENT")
    known = outage_kinds(report_path) if report_path else []
    if report.get("fallback_alert_sent") or (receipt and Path(receipt).exists()):
        report["fallback_alert_sent"] = True
        return
    if kind in known:
        # One banner per failure kind until a clean run ends the outage.
        report["fallback_alert_sent"] = True
        return
    send_alert(message)
    report["fallback_alert_sent"] = True
    if report_path:
        try:
            save(outage_path(report_path), [*known, kind])
        except OSError:
            LOG.warning("Unable to record the outage banner")
    if receipt:
        try:
            Path(receipt).touch(mode=0o600)
        except OSError:
            LOG.warning("Unable to record the emergency alert receipt")


def recover(report: dict[str, Any], report_path: Path) -> None:
    """Send one recovery line after a clean run that follows an outage banner."""
    if report["errors"] or not outage_kinds(report_path):
        return
    try:
        send_alert(
            "Dependabot recovered. Reports are publishing again.", kind="recovered"
        )
        outage_path(report_path).unlink(missing_ok=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        LOG.warning("Unable to send the recovery alert; it will retry next run")


def _publish(report: dict[str, Any], path: Path) -> None:
    report.pop("previous_errors", None)
    report.pop("previous_unreviewed", None)
    report["notification_attempted"] = False
    previously_held: set[str] | None = set()
    try:
        previous = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(previous, dict):
            raise TypeError("previous report must be a mapping")
        if previous.get("alert_history_invalid"):
            report["alert_history_invalid"] = True
        if previous.get("notification_pending"):
            errors = previous.get("previous_errors", []) + previous.get("errors", [])
            if not isinstance(errors, list) or any(
                not isinstance(item, str) for item in errors
            ):
                raise TypeError("previous errors must be a list of strings")
            report["previous_errors"] = list(
                dict.fromkeys(
                    error
                    for error in errors
                    if not error.startswith(
                        ("macOS help alert failed:", "help report publication failed:")
                    )
                )
            )
        observed = {
            (item["repo"], item["number"]): item for item in report.get("decisions", [])
        }
        excluded = report.get(
            "excluded_repositories", previous.get("excluded_repositories", [])
        )
        report["excluded_repositories"] = excluded
        scope = confirmed_scope(report)
        retained = {}
        for held in [
            *previous.get("previous_holds", []),
            *previous.get("decisions", []),
        ]:
            if not isinstance(held, dict):
                raise TypeError("previous decisions must be mappings")
            if held.get("action") == "hold":
                previously_held.add(identity_of(held))
            if held.get("action") != "hold" or (
                scope is not None and not in_scope(held["repo"], scope)
            ):
                continue
            key = (held["repo"], held["number"])
            current = observed.get(key)
            if (
                scope is None
                or (
                    current
                    and current["sha"] == held["sha"]
                    and current["action"] in {"wait", "rebase"}
                    and held["reason"] != "rebase already requested for this revision"
                )
                or (
                    current is None
                    and incomplete_observation(f"{key[0]}#{key[1]}", report)
                )
            ):
                retained[key] = held
        report["previous_holds"] = list(retained.values())
        if previous.get("notification_pending"):
            # An update can merge before its alert is delivered, and no later
            # scan decides it again.
            earlier = [
                *previous.get("previous_unreviewed", []),
                *previous.get("decisions", []),
            ]
            report["previous_unreviewed"] = [
                item
                for item in latest_decisions(earlier)
                if item.get("copilot_review", {}).get("state") == "unavailable"
            ]
    except (OSError, TypeError, ValueError, KeyError) as exc:
        report["errors"].append(f"previous alert report unavailable: {exc}")
        previously_held = None
    report["notification_pending"] = True
    history_invalid = report.get("alert_history_invalid", False)
    # A stopped publication cannot prove which history changes reached disk.
    report["alert_history_invalid"] = True
    save(path, report)
    report["alert_history_invalid"] = history_invalid
    try:
        notify(report, path, previously_held)
        report["notification_pending"] = False
    except AlertHistoryError as exc:
        message = f"alert history persistence failed: {exc}"
        LOG.error(message)
        report["errors"].append(message)
        if not report["notification_attempted"]:
            report["notification_attempted"] = True
            try:
                send_alert(
                    "Dependabot couldn't save alert history. Check ~/Library/Logs/triage-dependabot.log.",
                )
            except (OSError, ValueError, subprocess.SubprocessError) as delivery_error:
                report["errors"].append(f"macOS help alert failed: {delivery_error}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        stage = (
            "macOS help alert failed"
            if report["notification_attempted"]
            else "help report publication failed"
        )
        message = f"{stage}: {exc}"
        LOG.error(message)
        report["errors"].append(message)
        if not report["notification_attempted"]:
            report["notification_attempted"] = True
            if any(
                error.startswith("bootstrap failure:") for error in report["errors"]
            ):
                kind = "bootstrap"
                fallback = "Dependabot couldn't start or publish its help report."
            elif any(error.startswith("worker failure:") for error in report["errors"]):
                kind = "worker"
                fallback = "Dependabot stopped and couldn't publish its help report."
            else:
                kind = (
                    "github-unreachable"
                    if unreachable([*report["errors"], str(exc)])
                    else "publication"
                )
                fallback = "Dependabot couldn't publish its help report."
            try:
                emergency_help(
                    report,
                    f"{fallback} Check ~/Library/Logs/triage-dependabot.log.",
                    path,
                    kind,
                )
            except (OSError, ValueError, subprocess.SubprocessError) as delivery_error:
                report["errors"].append(f"macOS help alert failed: {delivery_error}")
    recover(report, path)
    save(path, report)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Report a dependency-runtime startup failure without third-party packages."
    )
    parser.add_argument("--bootstrap-error", type=int, required=True)
    parser.add_argument("--worker-started", action="store_true")
    parser.add_argument(
        "--report",
        type=Path,
        default=Path.home() / "Library/Logs/dependabot-automerge.json",
    )
    args = parser.parse_args(argv)
    unfinished = None
    if args.worker_started and (receipt := os.environ.get("DEPENDABOT_WORKER_STARTED")):
        try:
            existing = json.loads(args.report.read_text())
            if (
                isinstance(existing, dict)
                and existing.get("run_receipt") == receipt
                and existing.get("errors")
            ):
                if not existing.get("notification_pending") or existing.get(
                    "fallback_alert_sent"
                ):
                    return 0
                unfinished = existing
        except (OSError, ValueError):
            pass
    runtime = Path(__file__).resolve().parents[1]
    failure = (
        f"worker failure: runtime {runtime.name} exited {args.bootstrap_error} without a failure report"
        if args.worker_started
        else f"bootstrap failure: runtime {runtime.name} exited {args.bootstrap_error} before worker startup"
    )
    report = {
        "decisions": [],
        "errors": [failure],
        "runtime": str(runtime),
        "diagnostic_log": (Path.home() / "Library/Logs/triage-dependabot.log").as_uri(),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if unfinished is not None:
        report = unfinished
        report["errors"].append(
            f"worker failure: runtime {runtime.name} exited {args.bootstrap_error} with unfinished notification delivery"
        )
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report["scope_confirmed"] = False
    try:
        publish(report, args.report)
    except OSError:
        if report.get("fallback_alert_sent"):
            return 0
        raise
    return (
        1
        if report.get("notification_pending") and not report.get("fallback_alert_sent")
        else 0
    )


if __name__ == "__main__":
    sys.exit(main())
