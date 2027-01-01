"""Hold a dependency whose target version GitHub or its own publisher lists as vulnerable."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from dependency_failures import ReviewBlocked

# Publisher ranges that no reader can parse, read by a person. The key binds the
# reading to the exact id, ecosystem, package, range and patched text, so any
# publisher edit ends it.
REVIEWED_READINGS = {
    (
        "GHSA-4cm8-f57v-mqm6",
        "npm",
        "prettier",
        ">=3.9.0, <=3.9.9; 3.9.9 tested",
        "3.9.10",
    ): ">=3.9.0, <3.9.10",
}
VERSION = r"v?\d+(?:\.\d+){0,3}(?:\.post\d+)?"
LIMIT = re.compile(rf"(<=|>=|<|>)\s*({VERSION})")
# A bare version must be complete: "2.15" could mean every 2.15.x.
EXACT = re.compile(r"=?\s*(v?\d+(?:\.\d+){2,3}(?:\.post\d+)?)")


def _key(version: str) -> tuple[tuple[int, ...], int]:
    text, _, post = version.removeprefix("v").partition(".post")
    numbers = [int(part) for part in text.split(".")]
    return tuple(numbers + [0] * (4 - len(numbers))), int(post) if post else -1


def _within(text: str, version: str) -> bool | None:
    alternatives = []
    for alternative in re.split(r"\s*,?\s*\bor\b\s*", text.strip()):
        limits = [
            LIMIT.fullmatch(term)
            for term in re.split(r"\s*,\s*|\s+and\s+", alternative)
        ]
        # To npm, "<= 1.2" includes every 1.2.x and "> 1.2" excludes them, so a
        # short bound there is unreadable.
        if any(m and m[1] in ("<=", ">") and not EXACT.fullmatch(m[2]) for m in limits):
            return None
        exact = [EXACT.fullmatch(term) for term in re.split(r"\s*,\s*", alternative)]
        target = _key(version)
        if all(limits):
            compare = {
                "<": target.__lt__,
                "<=": target.__le__,
                ">": target.__gt__,
                ">=": target.__ge__,
            }
            alternatives.append(all(compare[m[1]](_key(m[2])) for m in limits))
        elif all(exact):
            alternatives.append(any(target == _key(m[1]) for m in exact))
        else:
            return None
    return any(alternatives)


def covers(text: Any, version: str) -> bool | None:
    """Whether a range includes a version; None when the range can't be read."""
    if not isinstance(text, str):
        return None
    hit = _within(text, version)
    # A post release repackages its base version, so it carries the same flaw,
    # unless the range itself draws a line between that version's post releases.
    base = version.partition(".post")[0]
    own_post = rf"(?<![\d.]){re.escape(base.removeprefix('v'))}\.post"
    if hit or base == version or re.search(own_post, text):
        return hit
    return _within(text, base)


def _name(ecosystem: str, name: Any) -> str:
    text = str(name or "").strip().lower().removeprefix("https://github.com/")
    text = text.rstrip("/").removesuffix(".git")
    return re.sub(r"[-_.]+", "-", text) if ecosystem == "pip" else text


def _applies(
    package: dict[str, Any], ecosystem: str, names: set[str], repository: str
) -> bool:
    listed = str(package.get("ecosystem") or "").lower()
    name = _name(ecosystem, package.get("name"))
    identities = {_name(ecosystem, item) for item in (*names, repository)}
    if not name:
        # A row that names nothing can't be ruled out.
        return listed in {ecosystem, "", "other"}
    if ecosystem == "actions":
        # One repository releases all its sub-actions under one version. A row for
        # another repository's Action on this page must not hold this one.
        source = _name(ecosystem, repository)
        if name == source or name.startswith(source + "/"):
            return True
        identities.add(source.partition("/")[2])
    return listed in {ecosystem, "", "other"} and name in identities


def _read(client: Any, path: str) -> list[dict[str, Any]]:
    try:
        batch = client.request("GET", path)
    except ReviewBlocked:
        raise
    except Exception as exc:
        raise ReviewBlocked(
            f"target advisory lookup failed: {exc}", "advisory_unavailable"
        ) from exc
    if (
        not isinstance(batch, list)
        or len(batch) >= 100
        or any(not isinstance(item, dict) for item in batch)
    ):
        raise ReviewBlocked(
            "advisory results are incomplete or too large", "advisory_unavailable"
        )
    return batch


def global_advisories(
    client: Any, ecosystem: str, names: set[str], version: str
) -> list[str]:
    """Ids GitHub's advisory database lists against the exact target version."""
    advisories = []
    for name in sorted(names):
        query = quote(f"{name}@{version.removeprefix('v')}", safe="")
        for kind in ("reviewed", "malware", "unreviewed"):
            advisories.extend(
                _read(
                    client,
                    f"/advisories?type={kind}&ecosystem={ecosystem}&affects={query}&per_page=100",
                )
            )
    return sorted(
        {item["ghsa_id"] for item in advisories if not item.get("withdrawn_at")}
    )


def _reviewed_rows(
    client: Any, ghsa: str, ecosystem: str, names: set[str], repository: str
) -> list[dict[str, Any]]:
    return [
        row
        for entry in _read(client, f"/advisories?ghsa_id={ghsa}")
        if entry.get("ghsa_id") == ghsa
        and entry.get("type") == "reviewed"
        and not entry.get("withdrawn_at")
        for row in entry.get("vulnerabilities") or []
        if _applies(row.get("package") or {}, ecosystem, names, repository)
    ]


def check_publisher(
    client: Any, ecosystem: str, names: set[str], version: str, repository: str
) -> None:
    """Hold on the advisories the source repository itself published.

    They can appear days before GitHub's database has an entry, or never reach it.
    """
    path = f"/repos/{repository}/security-advisories?state=published&per_page=100"
    for advisory in _read(client, path):
        if advisory.get("withdrawn_at"):
            continue
        ghsa = advisory.get("ghsa_id")
        vulnerabilities = advisory.get("vulnerabilities")
        if (
            not isinstance(ghsa, str)
            or not re.fullmatch(r"GHSA(?:-[a-z0-9]{4}){3}", ghsa)
            or not isinstance(vulnerabilities, list)
            or not vulnerabilities
            or any(
                not isinstance(row, dict) or not isinstance(row.get("package"), dict)
                for row in vulnerabilities
            )
        ):
            raise ReviewBlocked(
                f"publisher advisory is malformed: {repository} {ghsa}",
                "advisory_unavailable",
            )
        rows = [
            row
            for row in vulnerabilities
            if _applies(row["package"], ecosystem, names, repository)
        ]
        if not rows:
            continue
        reviewed = _reviewed_rows(client, ghsa, ecosystem, names, repository)
        for row in rows:
            _check_row(ghsa, row, reviewed, ecosystem, version, repository)


def _check_row(
    ghsa: str,
    row: dict[str, Any],
    reviewed: list[dict[str, Any]],
    ecosystem: str,
    version: str,
    repository: str,
) -> None:
    package = row["package"]
    text = row.get("vulnerable_version_range")
    patched = str(row.get("patched_versions") or "").strip()
    text = REVIEWED_READINGS.get(
        (ghsa, package.get("ecosystem"), package.get("name"), text, patched), text
    )
    same = [
        other
        for other in reviewed
        if str(other["package"].get("ecosystem")).lower()
        == str(package.get("ecosystem")).lower()
        and _name(ecosystem, other["package"].get("name"))
        == _name(ecosystem, package.get("name"))
    ]
    results = [covers(other.get("vulnerable_version_range"), version) for other in reviewed]
    # A range that includes its own fix is wrongly written. Only then may GitHub's
    # reviewed range for the same package and the same fix stand in for it.
    replaced = (
        bool(re.fullmatch(VERSION, patched))
        # Literal: the post-release fallback in covers() would call the fix affected.
        and isinstance(text, str)
        and _within(text, patched) is True
        and any(
            str(other.get("first_patched_version") or "").removeprefix("v")
            == patched.removeprefix("v")
            for other in same
        )
    )
    if not replaced:
        results.append(covers(text, version))
    if True in results:
        raise ReviewBlocked(
            f"vulnerability advisory affects {repository}@{version}: ['{ghsa}']",
            "advisory_found",
        )
    if None in results:
        raise ReviewBlocked(
            f"advisory range can't be read for {repository}@{version}: ['{ghsa}']",
            "advisory_unavailable",
        )


def recheck(client: Any, dependencies: list[dict[str, Any]]) -> None:
    """Read current advisories again for reviewed evidence, just before a write."""
    for item in dependencies:
        names = set(item.get("advisory_names") or [item["name"]])
        active = global_advisories(
            client, item["ecosystem"], names, item["new_version"]
        )
        if active:
            raise ReviewBlocked(
                f"vulnerability advisory affects {item['name']}@{item['new_version']}: {active}",
                "advisory_found",
            )
        check_publisher(
            client,
            item["ecosystem"],
            names,
            item["new_version"],
            item["repository"],
        )
