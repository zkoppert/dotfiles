"""Approve Dockerfile base-image digest refreshes that keep the same official tag.

A digest-only refresh has no dependency-graph change, so source review cannot cover it.
The rule instead trusts Docker's official publisher, and only when every fact below holds.
Any missing or ambiguous fact raises ReviewBlocked, which the caller turns into a hold.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from typing import Any, Callable

from dependency_failures import ReviewBlocked

MAX_FILES = 5
# One unqualified image name is Docker Hub's library/ namespace: the official images.
FROM = re.compile(
    r"(?P<head>FROM\s+(?:--platform=\S+\s+)?)(?P<image>[a-z0-9][a-z0-9._-]*)"
    r":(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})@sha256:(?P<digest>[a-f0-9]{64})"
    r"(?P<tail>(?:\s+AS\s+[A-Za-z0-9_.-]+)?)",
    re.IGNORECASE,
)
DOCKERFILE = re.compile(r"(?:.*/)?Dockerfile(?:\.[A-Za-z0-9_.-]+)?")
PRERELEASE_TAG = re.compile(r"(?i)(?:^|[^a-z])(?:alpha|beta|rc|dev)|\d(?:a|b|rc)\d")
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)

Registry = Callable[[str, str], str]


def _blocked(message: str) -> None:
    raise ReviewBlocked(message)


def _line(text: str) -> re.Match[str] | None:
    return FROM.fullmatch(text)


def is_candidate(pr: dict[str, Any]) -> bool:
    """Title screen: the same tag on both sides; the patch decides the rule applies."""
    match = re.fullmatch(
        r"Bump [a-z0-9][a-z0-9._-]* from (\S+) to (\S+)", pr.get("title") or ""
    )
    if match is None:
        return False
    old, new = (re.sub(r"@sha256:[a-f0-9]+$", "", side) for side in match.groups())
    return old == new


def digest_pair(patch: str) -> tuple[str, str, str, str]:
    """Return image, tag, old and new digest when the patch only swaps one digest."""
    removed: list[str] = []
    added: list[str] = []
    for text in patch.splitlines():
        if text.startswith("@@"):
            continue
        if text.startswith("-"):
            removed.append(text[1:])
        elif text.startswith("+"):
            added.append(text[1:])
        elif text.startswith(("\\", " ")):
            continue
        else:
            _blocked("Docker patch has an unexpected line")
    if len(removed) != 1 or len(added) != 1:
        _blocked("Docker patch is not a single-line edit")
    old, new = _line(removed[0]), _line(added[0])
    if old is None or new is None:
        _blocked("Docker patch is not a pinned official-image FROM line")
    for part in ("head", "image", "tag", "tail"):
        if old[part] != new[part]:
            _blocked("Docker patch changes more than the digest")
    if old["digest"] == new["digest"]:
        _blocked("Docker patch does not change the digest")
    if PRERELEASE_TAG.search(new["tag"]):
        _blocked("Docker tag is a prerelease")
    return new["image"].lower(), new["tag"], old["digest"], new["digest"]


def verify(
    client: Any, repo: str, pr: dict[str, Any], registry: Registry
) -> dict[str, Any]:
    """Return evidence for an allowed digest refresh, or raise ReviewBlocked."""
    if not is_candidate(pr):
        _blocked("PR is not a Docker image refresh")
    if pr.get("changed_files") not in range(1, MAX_FILES + 1):
        _blocked("Docker refresh changes an unexpected number of files")
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    comparison = client.request(
        "GET",
        f"/repos/{repo}/compare/{base}...{head}?per_page={MAX_FILES + 1}",
        expression="{files, merge_base: .merge_base_commit.sha}",
    )
    files = comparison.get("files")
    if (
        not isinstance(files, list)
        or len(files) != pr["changed_files"]
        or comparison.get("merge_base") != base
    ):
        _blocked("Docker refresh file list is incomplete or the branch is stale")
    updates = []
    for item in files:
        name, patch = item.get("filename"), item.get("patch")
        if (
            not isinstance(name, str)
            or not DOCKERFILE.fullmatch(name)
            or item.get("status") != "modified"
            or not isinstance(patch, str)
        ):
            _blocked("Docker refresh touches a file other than a Dockerfile patch")
        image, tag, old, new = digest_pair(patch)
        if registry(image, tag) != f"sha256:{new}":
            _blocked("new digest does not match the official registry")
        updates.append(
            {"path": name, "image": image, "tag": tag, "old": old, "new": new}
        )
    return {"updates": updates}


def docker_hub_digest(
    image: str, tag: str, fetch: Callable[..., Any] = urllib.request.urlopen
) -> str:
    """Resolve an official image tag on Docker Hub and check the body hashes to it."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", image):
        _blocked("image is not an official Docker Hub name")
    scope = f"repository:library/{image}:pull"
    with fetch(
        f"https://auth.docker.io/token?service=registry.docker.io&scope={scope}",
        timeout=30,
    ) as response:
        token = json.load(response)["token"]
    request = urllib.request.Request(
        f"https://registry-1.docker.io/v2/library/{image}/manifests/{tag}",
        headers={"Authorization": f"Bearer {token}", "Accept": MANIFEST_TYPES},
    )
    with fetch(request, timeout=30) as response:
        body = response.read()
        header = response.headers.get("Docker-Content-Digest")
    computed = "sha256:" + hashlib.sha256(body).hexdigest()
    if header != computed:
        _blocked("registry digest header does not match the manifest bytes")
    return computed
