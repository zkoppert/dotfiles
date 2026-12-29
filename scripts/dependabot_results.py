#!/usr/bin/env python3
"""Count how many Dependabot updates the hourly job merged, and why it held the rest.

Read-only: it reads the job's log, its installation backups and GitHub, and writes
nothing. An update counts once, in the week of its first scan and under the release
that first judged it.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import re
import shutil
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from dependabot_api import AutomationError, GitHub
from dependabot_docker import PRERELEASE_TAG
from dependabot_scope import confirmed_scope, in_scope

DEFAULT_LOG = Path.home() / "Library/Logs/triage-dependabot.log"
DEFAULT_RELEASES = (
    Path.home() / ".local/share/dependabot-automerge/installation-backups"
)
DEFAULT_ROUTE = Path.home() / ".copilot/skills/triage-dependabot"
READ_ERRORS = (AutomationError, ValueError, KeyError, TypeError, OSError)
NOT_RECORDED = "not recorded"

MERGED = "merged by the job"
PRERELEASE = "prerelease image"
FAILED_CHECKS = "the update's checks failed"
PERSON = "a person was already acting"
UNTAGGED = "a pinned commit has no release tag"
REPEAT_BLOCKED = "repeats merged changes, but uv.lock or package.json also blocks it"
REPEAT = "repeats upstream changes a person had already merged elsewhere"
IMAGE_BUMP = "base image version bump"
PACKAGE_JSON = "package.json not matched"
IDENTITY = "release identity not confirmed"
TOO_LARGE = "too large or a container Action for automatic review"
OTHER = "another hold reason"
WAITS_ONLY = "no hold recorded, only waits"
NO_CONTENTS = "missing: the update's contents weren't read"
CLASSES = (
    MERGED,
    PRERELEASE,
    FAILED_CHECKS,
    PERSON,
    UNTAGGED,
    REPEAT_BLOCKED,
    REPEAT,
    IMAGE_BUMP,
    PACKAGE_JSON,
    IDENTITY,
    TOO_LARGE,
    OTHER,
    WAITS_ONLY,
    NO_CONTENTS,
)
EXCLUDED = (PRERELEASE, FAILED_CHECKS, PERSON, UNTAGGED)
EXCLUDED_LABEL = (
    "rate without four named exclusions (prerelease image, failed checks, "
    "a person already acting, a pin with no release tag)"
)


class Reader(GitHub):
    """The job's read-only transport, preferring a gh-axi that is already installed."""

    def __init__(self):
        super().__init__(read_only=True)

    @staticmethod
    def launcher() -> list[str]:
        default = GitHub.launcher()
        installed = shutil.which("gh-axi")
        # A checkout without the job's runtime falls back to a package download,
        # which can wait on a package feed sign-in.
        return [installed] if default[0] == "gh" and installed else default


@dataclass
class Update:
    repo: str
    number: int
    first_scan: dt.datetime
    release: str
    holds: list[str] = field(default_factory=list)
    hold_code: str | None = None
    job_merges: list[dict] = field(default_factory=list)
    state: dict | None = None
    changes: frozenset | None = None
    judged_sha: str | None = None

    @property
    def key(self):
        return self.repo, self.number

    @property
    def job_merged(self):
        return bool(self.job_merges)


def parse_time(value: str) -> dt.datetime:
    moment = dt.datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.astimezone()


def read_runs(path: Path) -> tuple[list[dict], int]:
    """Return the live scans in the log and the number of report blocks it can't read."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if text.lstrip().startswith("["):
        runs, bad = json.loads(text), 0
    else:
        decoder, runs, bad, position = json.JSONDecoder(), [], 0, 0
        for match in re.finditer(r"^\{$", text, re.MULTILINE):
            if match.start() < position:
                continue
            try:
                run, position = decoder.raw_decode(text, match.start())
            except ValueError:
                bad += 1
                continue
            runs.append(run)
    live = [run for run in runs if "started_at" in run and not run.get("dry_run")]
    return sorted(live, key=lambda run: parse_time(run["started_at"])), bad


def read_releases(folder: Path, route: Path) -> list[tuple[dt.datetime, str]]:
    """Each installation backup marks when the job switched to another release."""
    backups = []
    for backup in sorted(folder.glob("*Z")):
        try:
            switched = dt.datetime.strptime(backup.name, "%Y%m%dT%H%M%SZ")
        except ValueError:
            continue
        backups.append((switched.replace(tzinfo=dt.UTC), backup))
    # The installer writes its record before it switches, and undoes a failed switch.
    # Only the route the next installation found, or today's, shows the switch held.
    routes = []
    for _, backup in backups[1:]:
        try:
            before = json.loads((backup / "routing.json").read_text())
            routes.append(str(before["skill_target"]))
        except READ_ERRORS:
            routes.append("")
    routes.append(str(route.readlink()) if route.is_symlink() else "")
    releases = []
    for (switched, backup), following in zip(backups, routes):
        try:
            record = json.loads((backup / "validation.json").read_text())
            commit = record["source_commit"]
            name = commit[:7] if commit in following else NOT_RECORDED
        except READ_ERRORS:
            name = NOT_RECORDED
        releases.append((switched, name))
    return releases


def release_at(releases, moment) -> str:
    earlier = [name for switched, name in releases if switched <= moment]
    return earlier[-1] if earlier else NOT_RECORDED


def judged_updates(runs, releases) -> tuple[dict, dict]:
    """Return every update the job judged inside the latest confirmed scope."""
    scope = next((s for run in reversed(runs) if (s := confirmed_scope(run))), None)
    if scope is None:
        raise AutomationError("the log has no confirmed repository scope")
    updates: dict[tuple, Update] = {}
    for run in runs:
        moment = parse_time(run["started_at"])
        for decision in run.get("decisions", []):
            repo = decision["repo"].lower()
            if not in_scope(repo, scope):
                continue
            key = repo, decision["number"]
            update = updates.get(key)
            if update is None:
                update = updates[key] = Update(
                    *key, moment, release_at(releases, moment)
                )
            update.judged_sha = decision.get("sha")
            if decision["action"] == "hold":
                reason = " ".join(decision["reason"].split())
                update.holds.append(reason)
                update.hold_code = decision.get("reason_code")
            elif decision["action"] == "merged":
                update.job_merges.append(
                    {**decision, "at": moment, "scope": confirmed_scope(run)}
                )
    return updates, scope


ACTION_LINE = re.compile(
    r"^([-+])\s*(?:-\s+)?uses:\s*[\"']?([\w.-]+/[\w.-]+)(?:/[^@\s]+)?@([^\s\"'#]+)"
)
IMAGE_LINE = re.compile(r"^([-+])FROM\s+(?:--platform=\S+\s+)?([\w./-]+):(\S+)")
PIN_LINE = re.compile(r"^([-+])([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==([^\s;\\]+)")


def paired(pattern, ecosystem, patch) -> set:
    old, new = {}, {}
    for line in patch.splitlines():
        if match := pattern.match(line):
            side, name, ref = match.groups()
            (old if side == "-" else new).setdefault(name.lower(), set()).add(ref)
    changes = set()
    for name in old.keys() | new.keys():
        removed = old.get(name, set()) - new.get(name, set())
        added = new.get(name, set()) - old.get(name, set())
        for before in removed or ({""} if added else set()):
            for after in added or {""}:
                changes.add((ecosystem, name, before, after))
    return changes


def locked_versions(path: str, text: str) -> dict[str, str]:
    if path.endswith("uv.lock"):
        entries = [
            (package["name"], package.get("version", ""))
            for package in tomllib.loads(text).get("package", [])
        ]
    else:
        entries = [
            (location.rpartition("node_modules/")[2], package.get("version", ""))
            for location, package in json.loads(text)["packages"].items()
            if location
        ]
    versions: dict[str, set] = {}
    for name, version in entries:
        versions.setdefault(name, set()).add(version)
    return {name: ",".join(sorted(found)) for name, found in versions.items()}


def file_text(client, repo, path, ref) -> str:
    body = client.request(
        "GET",
        f"/repos/{repo}/contents/{quote(path)}?ref={ref}",
        expression="{content, encoding}",
    )
    if body["encoding"] != "base64":
        raise AutomationError(f"file too large to read: {repo} {path}")
    return base64.b64decode(body["content"]).decode("utf-8")


def read_changes(client, repo, files, merge_base, head) -> frozenset | None:
    """Upstream changes from the merge base to the head, or None if any can't be read."""
    changes = set()
    for item in files:
        path, patch = item["filename"], item.get("patch")
        name = path.rpartition("/")[2]
        if name in {"uv.lock", "package-lock.json"}:
            old, new = (
                locked_versions(path, file_text(client, repo, path, ref))
                for ref in (merge_base, head)
            )
            ecosystem = "pip" if name == "uv.lock" else "npm"
            changes |= {
                (ecosystem, package.lower(), old.get(package, ""), new.get(package, ""))
                for package in old.keys() | new.keys()
                if old.get(package) != new.get(package)
            }
            continue
        if name in {"pyproject.toml", "package.json"}:
            continue
        if re.fullmatch(r"\.github/workflows/.+\.ya?ml", path) or re.fullmatch(
            r"action\.ya?ml", name
        ):
            pattern, ecosystem = ACTION_LINE, "actions"
        elif "Dockerfile" in name:
            pattern, ecosystem = IMAGE_LINE, "docker"
        elif re.fullmatch(r"requirements.*\.txt", name):
            pattern, ecosystem = PIN_LINE, "pip"
        else:
            return None
        if patch is None:
            return None
        changes |= paired(pattern, ecosystem, patch)
    return frozenset(changes) or None


def compare(client, repo, base, head) -> dict:
    return client.request(
        "GET",
        f"/repos/{repo}/compare/{base}...{head}",
        expression="{sha: .merge_base_commit.sha, files: [.files[] | {filename, patch}]}",
    )


def read_contents(client, repo, number, pull, judged_sha) -> frozenset | None:
    files = client.pages(
        f"/repos/{repo}/pulls/{number}/files", expression="map({filename, patch})"
    )
    merge_base = None
    if any(
        item["filename"].endswith(("uv.lock", "package-lock.json")) for item in files
    ):
        merge_base = compare(client, repo, pull["base"], pull["head"])["sha"]
    changes = read_changes(client, repo, files, merge_base, pull["head"])
    if judged_sha and judged_sha != pull["head"]:
        # The branch moved after the job's last decision. Contents the job never
        # judged can't stand in for the ones it did.
        judged = compare(client, repo, pull["base"], judged_sha)
        before = read_changes(client, repo, judged["files"], judged["sha"], judged_sha)
        if before != changes:
            return None
    return changes


def read_update(client, repo, number, judged_sha=None):
    """Return the pull request's state and contents, each None if it can't be read."""
    try:
        pull = client.request(
            "GET",
            f"/repos/{repo}/pulls/{number}",
            expression="{state, merged_at, closed_at, base: .base.sha, head: .head.sha}",
        )
    except READ_ERRORS:
        return None, None
    try:
        return pull, read_contents(client, repo, number, pull, judged_sha)
    except READ_ERRORS:
        return pull, None


def search_merged(client, scope, since) -> list[tuple[str, int]]:
    """Merged updates the job may never have judged, which a later one can repeat."""
    targets = [f"org:{name}" for name in scope["organizations"]]
    if scope["repositories"]:
        targets.append("+".join(f"repo:{name}" for name in scope["repositories"]))
    found = []
    for target in targets:
        query = (
            f"{target}+author:app/dependabot+is:pr+is:merged+merged:>={since:%Y-%m-%d}"
        )
        for item in client.pages(
            f"/search/issues?q={query}",
            expression='.items | map({repo: (.repository_url | split("/repos/")[1]), number})',
        ):
            if in_scope(item["repo"], scope):
                found.append((item["repo"].lower(), item["number"]))
    return found


def release_tags(client, name) -> dict[str, list[str]] | None:
    try:
        tags = client.pages(
            f"/repos/{name}/tags", expression="map({name, sha: .commit.sha})"
        )
    except READ_ERRORS:
        return None
    commits: dict[str, list[str]] = {}
    for tag in tags:
        commits.setdefault(tag["sha"], []).append(tag["name"])
    return commits


def read_github(client, updates, scope, since) -> tuple[list[Update], dict, list[str]]:
    """Fill in states and contents; return unjudged merges, action tags and gaps."""
    gaps, others = [], []
    try:
        others = [
            key for key in search_merged(client, scope, since) if key not in updates
        ]
    except READ_ERRORS as exc:
        gaps.append(f"merged updates the job never judged: missing ({exc})")
    keys = list(updates) + others
    with ThreadPoolExecutor(max_workers=4) as pool:
        judged = {key: update.judged_sha for key, update in updates.items()}
        read = pool.map(lambda key: read_update(client, *key, judged.get(key)), keys)
        records = dict(zip(keys, read))
        for key, update in updates.items():
            update.state, update.changes = records[key]
        unjudged = [
            Update(*key, since, NOT_RECORDED, state=state, changes=changes)
            for key in others
            for state, changes in [records[key]]
        ]
        actions = sorted(
            {
                change[1]
                for update in updates.values()
                if not update.job_merged
                for change in update.changes or ()
                if change[0] == "actions"
            }
        )
        tags = dict(zip(actions, pool.map(lambda n: release_tags(client, n), actions)))
    return unjudged, tags, gaps


def merged_at(update, end) -> dt.datetime | None:
    value = update.state and update.state.get("merged_at")
    moment = parse_time(value) if value else None
    return moment if moment and moment <= end else None


def outcome(update, end) -> str:
    if update.job_merged:
        return "job merged"
    if update.state is None:
        return "state missing"
    if merged_at(update, end):
        return "person merged"
    closed = update.state.get("closed_at")
    return "closed" if closed and parse_time(closed) <= end else "open"


def merge_sources(updates, end) -> dict:
    """Map each upstream change to the updates a person merged that carried it."""
    sources: dict[tuple, list] = {}
    for update in updates:
        moment = None if update.job_merged else merged_at(update, end)
        for change in (update.changes or ()) if moment else ():
            sources.setdefault(change, []).append((moment, update.key))
    return sources


def repeats(update, sources, end) -> bool:
    """A person merged every change elsewhere at least one hourly scan earlier."""
    deadline = (merged_at(update, end) or end) - dt.timedelta(hours=1)
    return all(
        any(at <= deadline and key != update.key for at, key in sources.get(change, []))
        for change in update.changes
    )


def is_untagged(change, tags) -> bool | None:
    ecosystem, name, *refs = change
    if ecosystem != "actions":
        return False
    pins = [ref for ref in refs if re.fullmatch(r"[0-9a-f]{40}", ref)]
    if pins and tags.get(name) is None:
        return None
    return any(
        not any(
            re.fullmatch(r"v?\d+\.\d+\.\d+", tag) for tag in tags[name].get(ref, [])
        )
        for ref in pins
    )


def classify(update, sources, tags, end) -> str:
    if update.job_merged:
        return MERGED
    last = update.holds[-1] if update.holds else ""
    images = [c for c in update.changes or () if c[0] == "docker"]
    if any(PRERELEASE_TAG.search(new.split("@")[0]) for *_, new in images):
        return PRERELEASE
    if "CI checks failing" in last:
        return FAILED_CHECKS
    if "human activity" in last or "human inline review" in last:
        return PERSON
    if update.changes is None:
        return NO_CONTENTS
    untagged = [is_untagged(change, tags) for change in update.changes]
    if any(untagged):
        return UNTAGGED
    if None in untagged:
        return NO_CONTENTS
    if not last:
        return WAITS_ONLY
    if repeats(update, sources, end):
        blocked = "uv.lock" in last or "package.json" in last
        return REPEAT_BLOCKED if blocked else REPEAT
    if any(old.split("@")[0] != new.split("@")[0] for *_, old, new in images):
        return IMAGE_BUMP
    if "package.json" in last:
        return PACKAGE_JSON
    if update.hold_code == "identity_unresolved":
        return IDENTITY
    if update.hold_code in {"large_review_required", "external_execution"} or (
        "size limit" in last or "patch unavailable" in last
    ):
        return TOO_LARGE
    return OTHER


def advisory_status(client, merge) -> str:
    """Whether an advisory public before the job's merge covers what it merged."""
    review = merge.get("security_review") or {}
    # Digest-only image merges record an empty list, so nothing was looked up for them.
    if not review.get("dependencies"):
        return "missing"
    try:
        for item in review["dependencies"]:
            version = item["new_version"].removeprefix("v")
            # The job also records sub-action names, and some advisories name only those.
            for name in item.get("advisory_names") or [item["name"]]:
                query = quote(f"{name}@{version}", safe="")
                for kind in ("reviewed", "malware", "unreviewed"):
                    batch = client.request(
                        "GET",
                        f"/advisories?type={kind}&ecosystem={item['ecosystem']}"
                        f"&affects={query}&per_page=100",
                        expression="map({ghsa_id, published_at, withdrawn_at})",
                    )
                    if len(batch) >= 100:
                        return "missing"
                    for advisory in batch:
                        if not advisory["withdrawn_at"] and (
                            parse_time(advisory["published_at"]) <= merge["at"]
                        ):
                            return advisory["ghsa_id"]
    except READ_ERRORS:
        return "missing"
    return "none"


def safety(client, updates) -> list[str]:
    merges = [(u, m) for u in updates for m in u.job_merges]
    outside, unscoped, unproven, flagged, unchecked = [], [], [], [], []
    for update, merge in merges:
        label = f"{update.repo}#{update.number}"
        if merge["scope"] is None:
            unscoped.append(label)
        elif not in_scope(update.repo, merge["scope"]):
            outside.append(label)
        if (merge.get("security_review") or {}).get("decision") != "allow":
            unproven.append(label)
        status = advisory_status(client, merge) if client else "missing"
        if status == "missing":
            unchecked.append(label)
        elif status != "none":
            flagged.append(f"{label} ({status})")

    def line(title, found, missing):
        parts = [f"{len(found)} found" + (f": {', '.join(found)}" if found else "")]
        if missing:
            parts.append(f"record missing for {len(missing)}: {', '.join(missing)}")
        return f"  {title}: " + "; ".join(parts)

    return [
        f"Job merges checked, all recorded scans: {len(merges)}",
        line("repository outside the list", outside, unscoped),
        line("no recorded review evidence", unproven, []),
        line("public advisory before the merge", flagged, unchecked),
    ]


def ratio(updates) -> str:
    return f"{sum(u.job_merged for u in updates)} of {len(updates)}"


def day(moment) -> str:
    return f"{moment.astimezone():%b %-d}"


def when(moment) -> str:
    return f"{moment.astimezone():%b %-d, %-I:%M %p %Z}"


def report(runs, bad, releases, since, client) -> str:
    updates, scope = judged_updates(runs, releases)
    end = parse_time(runs[-1]["started_at"])
    since = since or end - dt.timedelta(days=28)
    unjudged, tags, gaps = [], {}, []
    if client:
        earliest = parse_time(runs[0]["started_at"]) - dt.timedelta(days=30)
        unjudged, tags, gaps = read_github(client, updates, scope, earliest)
    everyone = list(updates.values()) + unjudged
    sources = merge_sources(everyone, end)
    judged = list(updates.values())
    classes = {u.key: classify(u, sources, tags, end) for u in judged}
    window = [u for u in judged if since <= u.first_scan <= end]

    def both_rates(chosen) -> str:
        text = f"job merged {ratio(chosen)} updates judged"
        if not client or any(classes[u.key] == NO_CONTENTS for u in chosen):
            return f"{text}; {EXCLUDED_LABEL}: missing"
        kept = [u for u in chosen if classes[u.key] not in EXCLUDED]
        return f"{text}; {EXCLUDED_LABEL}: {ratio(kept)}"

    lines = [
        f"Dependabot job results to the last scan, {when(end)}",
        f"Scans read: {len(runs)}. Report blocks that can't be read: {bad}.",
    ]
    failed = sum(len(run.get("failed_prs", [])) for run in runs)
    errored = sum(bool(run.get("errors")) for run in runs)
    lines.append(
        f"Scans with errors: {errored}. Failed update reads in them: {failed}. "
        "An update the job never judged isn't counted."
    )
    if not client:
        lines.append("Offline: pull request states and contents are missing.")
    lines += gaps

    lines += ["", f"Window {day(since)} to {day(end)}: {both_rates(window)}"]
    if releases and releases[-1][1] != NOT_RECORDED:
        switched, name = releases[-1]
        installed = [u for u in judged if switched <= u.first_scan <= end]
        lines.append(
            f"Since release {name} was installed ({when(switched)}): {both_rates(installed)}"
        )
    else:
        lines.append(
            "Since the latest installation: missing, no confirmed installation record"
        )

    lines += ["", "By week of first scan (weeks start Monday)"]
    weeks: dict[dt.date, list] = {}
    for update in judged:
        date = update.first_scan.astimezone().date()
        weeks.setdefault(date - dt.timedelta(days=date.weekday()), []).append(update)
    for monday, chosen in sorted(weeks.items()):
        lines.append(f"  {monday:%b %-d}: {both_rates(chosen)}")

    lines += ["", "By release that first judged the update"]
    by_release: dict[str, list] = {}
    for update in sorted(judged, key=lambda u: u.first_scan):
        by_release.setdefault(update.release, []).append(update)
    for name, chosen in by_release.items():
        later = sum(
            release_at(releases, u.job_merges[0]["at"]) != name
            for u in chosen
            if u.job_merged
        )
        note = f" ({later} merged under a later release)" if later else ""
        lines.append(f"  {name}: {both_rates(chosen)}{note}")

    lines += ["", f"Outcomes in the window at {when(end)}"]
    outcomes = [outcome(u, end) for u in window]
    names = ["job merged", "person merged", "closed", "open"]
    for name in names + (["state missing"] if client else []):
        count = outcomes.count(name)
        known = client or name == "job merged"
        lines.append(f"  {name}: {count if known else 'missing'}")

    approved = [u for u in window if outcome(u, end) == "person merged"]
    changes = set().union(*(u.changes or () for u in approved))
    unread = sum(u.changes is None for u in approved)
    unknown = outcomes.count("state missing")
    partial = [
        f"{reason} for {count} updates"
        for reason, count in (("state", unknown), ("contents", unread))
        if count
    ]
    total = "missing" if not client or partial else str(len(changes))
    lines += [
        "",
        f"Distinct upstream changes a person had to approve in the window: {total}"
        + (f" ({', '.join(partial)} missing)" if client and partial else ""),
        "",
        "Hold classes in the window",
        (
            "  cleared by rules that are merged but not installed: missing, "
            "no record says which updates those are"
        ),
    ]
    for name in CLASSES:
        members = sorted(
            (u for u in window if classes[u.key] == name), key=lambda u: u.key
        )
        if not members:
            continue
        lines.append(f"  {name}: {len(members)}")
        for update in members if name != MERGED else ():
            first = update.holds[0] if update.holds else NOT_RECORDED
            last = update.holds[-1] if update.holds else NOT_RECORDED
            lines.append(f"    {update.repo}#{update.number}")
            lines.append(f"      first hold: {first[:160]}")
            if last != first:
                lines.append(f"      last hold: {last[:160]}")

    lines += [""] + safety(client, judged)
    return "\n".join(lines)


def main(argv: list[str] | None = None, client=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--releases", type=Path, default=DEFAULT_RELEASES)
    parser.add_argument("--route", type=Path, default=DEFAULT_ROUTE)
    parser.add_argument(
        "--since",
        type=parse_time,
        help="Start of the window, such as 2026-12-01T09:00-08:00. Default: 28 days.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Read no GitHub data; report what needs it as missing.",
    )
    args = parser.parse_args(argv)
    try:
        runs, bad = read_runs(args.log)
        if not runs:
            raise AutomationError("the log holds no scan")
        client = None if args.offline else client or Reader()
        print(
            report(
                runs, bad, read_releases(args.releases, args.route), args.since, client
            )
        )
    except READ_ERRORS as exc:
        print(f"Results unavailable: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
