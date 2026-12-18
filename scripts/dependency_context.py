"""Bind consumer configuration and CI results to the reviewed dependency revision."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any

from dependabot_api import AutomationError, latest_statuses

# Sized for a 43-file, 527,193-byte configuration selection (about 553 KB as
# JSON) that the previous 64,000-byte limit held; the sum and the complete-JSON
# checks below both apply this one bound.
MAX_CONTEXT_BYTES = 600_000
CONFIGURATION = {
    "Makefile",
    "Dockerfile",
    "action.yml",
    "action.yaml",
    "pyproject.toml",
    "package.json",
    "tox.ini",
    "setup.cfg",
    ".pylintrc",
    "pylintrc",
    ".github/linters/.python-lint",
}


def collect_ci_context(client: Any, repo: str, head: str) -> dict[str, Any]:
    checks = client.pages(
        f"/repos/{repo}/commits/{head}/check-runs?filter=latest", ".check_runs"
    )
    if any(check.get("head_sha") != head for check in checks):
        raise ValueError("consumer CI evidence belongs to a different revision")
    statuses = latest_statuses(client.pages(f"/repos/{repo}/commits/{head}/statuses"))
    canonical = lambda records: sorted(
        records, key=lambda item: json.dumps(item, sort_keys=True)
    )
    return {
        "head_sha": head,
        "checks": canonical(
            [
                {
                    key: check.get(key)
                    for key in ("name", "head_sha", "status", "conclusion")
                }
                for check in checks
            ]
        ),
        "statuses": canonical(
            [
                {key: status.get(key) for key in ("context", "state")}
                for status in statuses
            ]
        ),
    }


class ConfigurationTooLarge(ValueError):
    """The selected consumer configuration exceeds MAX_CONTEXT_BYTES."""


def selected_configuration(tree: dict[str, Any]):
    """Yield each selected tree entry, raising in the order collect_context needs.

    The size check runs per entry, before the identity check, so a hold's
    reason is the same whether or not any blob has been read.
    """
    if tree.get("truncated") is not False:
        raise ValueError("consumer configuration tree is incomplete")
    total = 0
    paths = set()
    for entry in tree["tree"]:
        path = entry["path"]
        if path not in CONFIGURATION and not re.fullmatch(
            r"\.github/workflows/[^/]+\.ya?ml", path
        ):
            continue
        if (
            path in paths
            or entry["type"] != "blob"
            or entry["mode"] not in {"100644", "100755"}
        ):
            raise ValueError(
                "consumer configuration is ambiguous or not a regular file"
            )
        paths.add(path)
        size = entry["size"]
        if type(size) is not int or size < 0 or total + size > MAX_CONTEXT_BYTES:
            raise ConfigurationTooLarge(
                "consumer configuration exceeds the review limit"
            )
        if not re.fullmatch(r"[a-f0-9]{40}", entry["sha"]):
            raise ValueError("consumer configuration has an invalid blob identity")
        total += size
        yield entry


class ConsumerConfiguration:
    """Read the head's tree once for an early size check and the later context."""

    def __init__(self, client: Any, repo: str, head: str):
        self.client, self.repo, self.head = client, repo, head
        self.tree: dict[str, Any] | None = None

    def check_size(self) -> None:
        """Raise only the size hold; any other problem is left to collect_context."""
        try:
            self.tree = self.client.request(
                "GET", f"/repos/{self.repo}/git/trees/{self.head}?recursive=1"
            )
            for _ in selected_configuration(self.tree):
                pass
        except ConfigurationTooLarge:
            raise
        except (AutomationError, KeyError, TypeError, ValueError):
            # collect_context repeats the read or the check and reports it in order.
            pass


def collect_context(
    client: Any, repo: str, head: str, tree: dict[str, Any] | None = None
) -> dict[str, Any]:
    if tree is None:
        tree = client.request("GET", f"/repos/{repo}/git/trees/{head}?recursive=1")
    files = []
    for entry in selected_configuration(tree):
        path, size, sha = entry["path"], entry["size"], entry["sha"]
        blob = client.request("GET", f"/repos/{repo}/git/blobs/{sha}")
        if (
            blob.get("encoding") != "base64"
            or blob.get("sha") != sha
            or blob.get("size") != size
        ):
            raise ValueError(
                "consumer configuration blob metadata does not match its tree"
            )
        raw = base64.b64decode("".join(blob["content"].split()), validate=True)
        actual = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        if len(raw) != size or actual != sha:
            raise ValueError(
                "consumer configuration blob content does not match its identity"
            )
        files.append({"path": path, "blob_sha": sha, "content": raw.decode("utf-8")})
    context = {
        **collect_ci_context(client, repo, head),
        "scope": "Selected configuration and workflow files, not a complete usage inventory.",
        "files": sorted(files, key=lambda item: item["path"]),
    }
    if len(json.dumps(context).encode()) > MAX_CONTEXT_BYTES:
        raise ValueError("complete consumer context exceeds the review limit")
    return context
