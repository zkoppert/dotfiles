"""Recover complete source changes from verified immutable Git objects.

GitHub's compare API can omit or truncate patch text. This module derives the
changed paths from immutable trees, verifies every object by its Git ID, and
returns patches proven to rebuild the new bytes from the old bytes. It never
runs upstream code or external patch tools.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import tomllib
from typing import Any

from dependency_failures import ReviewBlocked

# A 4 MB blob is about 7.4 MB on the wire (base64 in the blob body, base64 again
# in the transport), which stays under dependabot_api.MAX_GET_OUTPUT_BYTES.
MAX_BLOB_BYTES = 4_000_000
MAX_PATCH_BYTES = 100_000
# GitHub's compare response lists at most 300 files; at that size it may be truncated.
MAX_COMPARE_FILES = 300
MAX_CHANGED_PATHS = 2 * MAX_COMPARE_FILES
MAX_TREES = 400
MAX_TREE_ENTRIES = 40_000
MAX_BLOBS = 200
MAX_FETCH_BYTES = 16_000_000
MAX_DIFF_STEPS = 200_000
MAX_PATH_DEPTH = 32
CONTEXT = 3

SHA = re.compile(r"[0-9a-f]{40}")
MODES = {
    "040000": "tree",
    "100644": "blob",
    "100755": "blob",
    "120000": "blob",
    "160000": "commit",
}
REGULAR = {"100644", "100755"}
NO_NEWLINE = "\\ No newline at end of file"
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")
STATUS_KINDS = {"added": "added", "removed": "removed", "modified": "modified"}


def _unavailable(message: str) -> ReviewBlocked:
    return ReviewBlocked(message, "source_unavailable")


def _incomplete(message: str) -> ReviewBlocked:
    return ReviewBlocked(message, "source_incomplete")


def _large(message: str) -> ReviewBlocked:
    return ReviewBlocked(message, "large_review_required")


def _is_size(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def git_object_sha(kind: str, content: bytes) -> str:
    return hashlib.sha1(f"{kind} {len(content)}\0".encode() + content).hexdigest()


def _path_parts(path: Any) -> list[str]:
    parts = path.split("/") if isinstance(path, str) else []
    if (
        not parts
        or len(parts) > MAX_PATH_DEPTH
        or "\0" in path
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise ReviewBlocked("repository path is invalid", "reference_unsupported")
    return parts


class _Objects:
    """Fetch and verify immutable Git objects within fixed request budgets."""

    def __init__(self, client: Any, repo: str):
        self.client, self.repo = client, repo
        self.trees: dict[str, dict[str, dict[str, Any]]] = {}
        self.entries = 0

    def _get(self, path: str) -> Any:
        try:
            return self.client.request("GET", f"/repos/{self.repo}/{path}")
        except ReviewBlocked:
            raise
        except Exception as exc:
            # A failed read is never evidence that an object is absent.
            raise _unavailable(f"immutable object is unavailable: {path}") from exc

    def root_tree(self, commit: str) -> str:
        if not isinstance(commit, str) or not SHA.fullmatch(commit):
            raise _unavailable("immutable commit ID is malformed")
        value = self._get(f"git/commits/{commit}")
        tree = value.get("tree") if isinstance(value, dict) else None
        if (
            not isinstance(tree, dict)
            or value.get("sha") != commit
            or not isinstance(tree.get("sha"), str)
            or not SHA.fullmatch(tree["sha"])
        ):
            raise _unavailable("commit object does not match its immutable ID")
        return tree["sha"]

    def tree(self, sha: str) -> dict[str, dict[str, Any]]:
        if sha in self.trees:
            return self.trees[sha]
        if len(self.trees) >= MAX_TREES:
            raise _large("immutable tree traversal exceeds its object limit")
        value = self._get(f"git/trees/{sha}")
        items = value.get("tree") if isinstance(value, dict) else None
        if (
            not isinstance(items, list)
            or value.get("sha") != sha
            or value.get("truncated") is not False
        ):
            raise _unavailable("immutable tree is truncated or mismatched")
        self.entries += len(items)
        if self.entries > MAX_TREE_ENTRIES:
            raise _large("immutable tree traversal exceeds its entry limit")
        entries: dict[str, dict[str, Any]] = {}
        body = bytearray()
        for item in items:
            entry = _tree_entry(item)
            if entry["name"] in entries:
                raise _unavailable("immutable tree has duplicate entries")
            entries[entry["name"]] = entry
            body += (
                f"{entry['mode'].removeprefix('0')} {entry['name']}\0".encode()
                + bytes.fromhex(entry["sha"])
            )
        # Re-hashing proves the listing is the complete, exact tree object.
        if git_object_sha("tree", bytes(body)) != sha:
            raise _unavailable("tree entries do not match the immutable tree ID")
        self.trees[sha] = entries
        return entries

    def blob(self, entry: dict[str, Any]) -> bytes:
        sha, size = entry["sha"], entry["size"]
        if size > MAX_BLOB_BYTES:
            raise _large("file exceeds the inline source-review limit")
        value = self._get(f"git/blobs/{sha}")
        content = value.get("content") if isinstance(value, dict) else None
        if (
            not isinstance(content, str)
            or value.get("sha") != sha
            or value.get("size") != size
            or not _is_size(value.get("size"))
            or value.get("encoding") != "base64"
        ):
            raise _unavailable("blob metadata does not match the immutable tree")
        # Reject oversized encodings before decoding or hashing them.
        if len(content) > 2 * (4 * ((size + 2) // 3)) + 2:
            raise _unavailable("blob encoding is longer than its declared size")
        compact = content.replace("\n", "")
        try:
            data = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise _unavailable("blob encoding is malformed") from exc
        if (
            base64.b64encode(data).decode() != compact
            or len(data) != size
            or git_object_sha("blob", data) != sha
        ):
            raise _unavailable("blob content does not match its immutable ID")
        return data


def _tree_entry(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise _unavailable("immutable tree entry is malformed")
    name, mode, sha = item.get("path"), item.get("mode"), item.get("sha")
    if (
        not isinstance(name, str)
        or name in {"", ".", ".."}
        or "/" in name
        or "\0" in name
        or mode not in MODES
        or item.get("type") != MODES[mode]
        or not isinstance(sha, str)
        or not SHA.fullmatch(sha)
        or (MODES[mode] == "blob" and not _is_size(item.get("size")))
    ):
        raise _unavailable("immutable tree entry is malformed")
    return {
        "name": name,
        "mode": mode,
        "type": MODES[mode],
        "sha": sha,
        "size": item.get("size"),
    }


def _text(data: bytes, path: str) -> str:
    if b"\0" in data:
        raise _incomplete(f"binary file requires manual review: {path}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _incomplete(f"non-UTF-8 file requires manual review: {path}") from exc


def _locate(client: Any, repo: str, commit: str, path: str):
    """Locate a regular file in a complete verified immutable tree."""
    parts = _path_parts(path)
    objects = _Objects(client, repo)
    entries = objects.tree(objects.root_tree(commit))
    for index, part in enumerate(parts):
        entry = entries.get(part)
        if entry is None:
            return objects, None
        last = index == len(parts) - 1
        if entry["mode"] in REGULAR:
            return objects, entry if last else None
        if entry["type"] == "tree" and not last:
            entries = objects.tree(entry["sha"])
            continue
        raise _incomplete(f"path is not a regular file: {path}")
    return objects, None


def file_info(client: Any, repo: str, commit: str, path: str) -> dict | None:
    """Prove regular-file presence without fetching unchanged implementation bytes."""
    _, entry = _locate(client, repo, commit, path)
    return dict(entry) if entry is not None else None


def read_text(client: Any, repo: str, commit: str, path: str) -> str | None:
    """Return verified UTF-8 text, or None only when the path is proven absent."""
    objects, entry = _locate(client, repo, commit, path)
    if entry is None:
        return None
    if entry["size"] > MAX_BLOB_BYTES:
        raise _large(f"file exceeds the inline source-review limit: {path}")
    return _text(objects.blob(entry), path)


def _changed_files(
    objects: _Objects,
    old_tree: str | None,
    new_tree: str | None,
    prefix: str,
    changes: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]],
) -> None:
    if old_tree == new_tree:
        return
    old = objects.tree(old_tree) if old_tree else {}
    new = objects.tree(new_tree) if new_tree else {}
    for name in sorted(old.keys() | new.keys()):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        path = prefix + name
        subtrees = [
            entry["sha"] if entry and entry["type"] == "tree" else None
            for entry in (before, after)
        ]
        if any(subtrees):
            _changed_files(objects, *subtrees, f"{path}/", changes)
        files = [
            entry if entry and entry["type"] != "tree" else None
            for entry in (before, after)
        ]
        if not any(files):
            continue
        if any(entry and entry["mode"] not in REGULAR for entry in files):
            raise _incomplete(f"symlinks and submodules require manual review: {path}")
        if all(files) and files[0]["mode"] != files[1]["mode"]:
            raise _incomplete(f"file-mode changes require manual review: {path}")
        changes[path] = (files[0], files[1])
        if len(changes) > MAX_CHANGED_PATHS:
            raise _large("immutable trees change too many files for inline review")


def _reject_special_entries(objects: _Objects, tree: str, prefix: str) -> None:
    """Hold on any symlink or submodule anywhere in a package folder.

    `_changed_files` skips entries that are equal at both commits, so an
    unchanged link could point outside the folder without showing in the patch.
    Reading the whole folder keeps "changes inside the folder describe the
    package" true.
    """
    pending = [(tree, prefix)]
    while pending:
        sha, where = pending.pop()
        if where.count("/") > MAX_PATH_DEPTH:
            raise _large("typeshed stub folder is nested too deeply for review")
        for name, entry in objects.tree(sha).items():
            if entry["type"] == "tree":
                pending.append((entry["sha"], f"{where}{name}/"))
            elif entry["mode"] not in REGULAR:
                raise _incomplete(
                    f"symlinks and submodules require manual review: {where}{name}"
                )


def _inventory(
    files: Any, expected: int | None
) -> tuple[list[tuple[dict[str, Any], str, str]], dict[str, str]]:
    if (
        not isinstance(files, list)
        or not files
        or len(files) >= MAX_COMPARE_FILES
        or (expected is not None and len(files) != expected)
    ):
        raise _incomplete("file comparison is empty, truncated or incomplete")
    rows = []
    covered: dict[str, str] = {}
    for item in files:
        if not isinstance(item, dict):
            raise _incomplete("file comparison entry is malformed")
        status, path = item.get("status"), item.get("filename")
        previous = item.get("previous_filename") or ""
        patch = item.get("patch")
        if (
            status not in {*STATUS_KINDS, "renamed"}
            or (status == "renamed") != bool(previous)
            or previous == path
            or (patch is not None and not isinstance(patch, str))
        ):
            raise _incomplete("file comparison entry is unsupported or malformed")
        _path_parts(path)
        kinds = {path: STATUS_KINDS.get(status, "added")}
        if previous:
            _path_parts(previous)
            kinds[previous] = "removed"
        for name, kind in kinds.items():
            if name in covered:
                raise _incomplete("file comparison lists a path more than once")
            covered[name] = kind
        rows.append((item, path, previous))
    return rows, covered


def collect_patches(
    client: Any,
    repo: str,
    before: str,
    after: str,
    files: list[dict[str, Any]],
    expected: int | None = None,
) -> list[dict[str, Any]]:
    """Return complete patches proven against verified immutable objects."""
    rows, covered = _inventory(files, expected)
    objects = _Objects(client, repo)
    changes: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
    _changed_files(
        objects, objects.root_tree(before), objects.root_tree(after), "", changes
    )
    return _verified_patches(objects, rows, covered, changes)


def _verified_patches(
    objects: _Objects,
    rows: list[tuple[dict[str, Any], str, str]],
    covered: dict[str, str],
    changes: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]],
) -> list[dict[str, Any]]:
    if covered.keys() != changes.keys():
        missing = sorted(changes.keys() - covered.keys())
        extra = sorted(covered.keys() - changes.keys())
        raise _incomplete(
            f"file comparison does not match immutable trees: missing {missing}, extra {extra}"
        )
    for path, (old, new) in changes.items():
        actual = "added" if old is None else "removed" if new is None else "modified"
        if covered[path] != actual:
            raise _incomplete(
                f"file comparison status contradicts immutable trees: {path}"
            )
    entries = [entry for pair in changes.values() for entry in pair if entry]
    for path, pair in changes.items():
        if any(entry and entry["size"] > MAX_BLOB_BYTES for entry in pair):
            raise _large(f"file exceeds the inline source-review limit: {path}")
    if (
        len(entries) > MAX_BLOBS
        or sum(entry["size"] for entry in entries) > MAX_FETCH_BYTES
    ):
        raise _large("changed files exceed the inline source-fetch budget")

    patches = []
    total = 0
    for item, path, previous in rows:
        old = changes[previous or path][0]
        new = changes[path][1]
        if old and new and old["mode"] != new["mode"]:
            raise _incomplete(f"file-mode changes require manual review: {path}")
        old_bytes = objects.blob(old) if old else b""
        new_bytes = objects.blob(new) if new else b""
        _text(old_bytes, previous or path)
        _text(new_bytes, path)
        patch, source = item.get("patch"), "compare"
        if not patch or not _reconstructs(old_bytes, new_bytes, patch):
            patch, source = unified_patch(old_bytes, new_bytes), "recovered"
            if not _reconstructs(old_bytes, new_bytes, patch):
                raise _incomplete(f"recovered patch failed byte reconstruction: {path}")
        total += len(patch.encode())
        if total > MAX_PATCH_BYTES:
            raise _large("complete patch exceeds the inline review limit")
        patches.append(
            {
                "path": path,
                "previous_path": previous,
                "status": item["status"],
                "patch": patch,
                "patch_source": source,
                "old_mode": old and old["mode"],
                "new_mode": new and new["mode"],
                "old_blob": old and old["sha"],
                "new_blob": new and new["sha"],
                "old_size": old and old["size"],
                "new_size": new and new["size"],
            }
        )
    return patches


def tree_patches(
    client: Any, repo: str, before: str, after: str
) -> list[dict[str, Any]]:
    """Return verified patches for every file that differs between two commits."""
    objects = _Objects(client, repo)
    changes: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
    _changed_files(
        objects, objects.root_tree(before), objects.root_tree(after), "", changes
    )
    files = [
        {
            "filename": path,
            "status": (
                "added" if old is None else "removed" if new is None else "modified"
            ),
        }
        for path, (old, new) in sorted(changes.items())
    ]
    return collect_patches(client, repo, before, after, files)


def _split_lines(data: bytes) -> list[bytes]:
    # Split only on LF so CR, form feeds and Unicode separators stay in line bytes.
    lines = data.split(b"\n")
    tail = lines.pop()
    return [line + b"\n" for line in lines] + ([tail] if tail else [])


def _myers(a: list[int], b: list[int]) -> list[str]:
    """Return a minimal edit script, or a whole replacement past the work budget."""
    n, m = len(a), len(b)
    if not n or not m:
        return ["-"] * n + ["+"] * m
    v, trace, steps = {1: 0}, [], 0
    for d in range(n + m + 1):
        current = {}
        for k in range(-d, d + 1, 2):
            if k == -d or (k != d and v[k - 1] < v[k + 1]):
                x = v[k + 1]
            else:
                x = v[k - 1] + 1
            y = x - k
            start = x
            while x < n and y < m and a[x] == b[y]:
                x, y = x + 1, y + 1
            current[k] = x
            steps += 1 + x - start
            if steps > MAX_DIFF_STEPS:
                # Replacing the whole changed span is complete and linear, only less minimal.
                return ["-"] * n + ["+"] * m
            if x >= n and y >= m:
                trace.append(current)
                return _backtrack(trace, n, m)
        trace.append(current)
        v = current
    raise AssertionError("edit script search ended without a result")


def _backtrack(trace: list[dict[int, int]], x: int, y: int) -> list[str]:
    tags = []
    for d in range(len(trace) - 1, 0, -1):
        v, k = trace[d - 1], x - y
        prev_k = k + 1 if k == -d or (k != d and v[k - 1] < v[k + 1]) else k - 1
        prev_x = v[prev_k]
        prev_y = prev_x - prev_k
        while x > prev_x and y > prev_y:
            tags.append(" ")
            x, y = x - 1, y - 1
        tags.append("+" if x == prev_x else "-")
        x, y = prev_x, prev_y
    tags.extend(" " * x)
    return tags[::-1]


def unified_patch(old: bytes, new: bytes) -> str:
    """Build deterministic unified hunks with Git's missing-newline markers."""
    a, b = _split_lines(old), _split_lines(new)
    prefix = 0
    while prefix < min(len(a), len(b)) and a[prefix] == b[prefix]:
        prefix += 1
    suffix = 0
    while (
        suffix < min(len(a), len(b)) - prefix
        and a[len(a) - 1 - suffix] == b[len(b) - 1 - suffix]
    ):
        suffix += 1
    ids: dict[bytes, int] = {}
    middle = _myers(
        [ids.setdefault(line, len(ids)) for line in a[prefix : len(a) - suffix]],
        [ids.setdefault(line, len(ids)) for line in b[prefix : len(b) - suffix]],
    )
    rows, i, j = [], 0, 0
    for tag in [" "] * prefix + middle + [" "] * suffix:
        rows.append((tag, i, j))
        i += tag != "+"
        j += tag != "-"
    spans: list[list[int]] = []
    for index, (tag, _, _) in enumerate(rows):
        if tag == " ":
            continue
        start, end = max(0, index - CONTEXT), min(len(rows), index + CONTEXT + 1)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = end
        else:
            spans.append([start, end])
    output = []
    for start, end in spans:
        hunk = rows[start:end]
        old_count = sum(tag != "+" for tag, _, _ in hunk)
        new_count = sum(tag != "-" for tag, _, _ in hunk)
        _, i, j = hunk[0]
        output.append(
            f"@@ -{i + bool(old_count)},{old_count} +{j + bool(new_count)},{new_count} @@"
        )
        for tag, i, j in hunk:
            text = (b[j] if tag == "+" else a[i]).decode("utf-8")
            if text.endswith("\n"):
                output.append(tag + text[:-1])
            else:
                output.extend((tag + text, NO_NEWLINE))
    return "\n".join(output)


def apply_patch(old: bytes, patch: str) -> bytes:
    """Rebuild new bytes from strictly validated hunks, or raise ReviewBlocked."""
    source = _split_lines(old)
    lines = patch.split("\n") if patch else []
    if lines and lines[-1] == "":
        lines.pop()
    output: list[bytes] = []
    cursor = index = 0
    while index < len(lines):
        header = HUNK.fullmatch(lines[index])
        if not header:
            raise _incomplete("patch hunk header is invalid")
        old_start, old_count, new_start, new_count = (
            int(value) if value is not None else 1 for value in header.groups()
        )
        position = old_start - 1 if old_count else old_start
        if (
            not old_count + new_count
            or position < cursor
            or position + old_count > len(source)
        ):
            raise _incomplete("patch hunk position is invalid")
        output.extend(source[cursor:position])
        cursor = position
        if (new_start - 1 if new_count else new_start) != len(output):
            raise _incomplete("patch hunk position is invalid")
        index += 1
        while old_count or new_count:
            if index >= len(lines) or lines[index][:1] not in {" ", "+", "-"}:
                raise _incomplete("patch hunk is incomplete")
            tag, text = lines[index][0], lines[index][1:]
            index += 1
            try:
                data = text.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise _incomplete("patch text is not valid UTF-8") from exc
            if index < len(lines) and lines[index] == NO_NEWLINE:
                index += 1
            else:
                data += b"\n"
            if tag != "+":
                if not old_count or source[cursor] != data:
                    raise _incomplete("patch does not match the immutable old file")
                cursor, old_count = cursor + 1, old_count - 1
            if tag != "-":
                if not new_count:
                    raise _incomplete("patch hunk exceeds its declared size")
                output.append(data)
                new_count -= 1
    output.extend(source[cursor:])
    return b"".join(output)


def _reconstructs(old: bytes, new: bytes, patch: str) -> bool:
    try:
        return apply_patch(old, patch) == new
    except ReviewBlocked:
        return False


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _stub_folder(objects: _Objects, commit: str, folder: str, distribution: str) -> str:
    """Return the tree ID of stubs/<folder>, proving it publishes `distribution`."""
    stubs = objects.tree(objects.root_tree(commit)).get("stubs")
    if not stubs or stubs["type"] != "tree":
        raise _incomplete("typeshed stubs folder is missing")
    package = objects.tree(stubs["sha"]).get(folder)
    if not package or package["type"] != "tree":
        raise _incomplete(f"typeshed stub folder is missing: stubs/{folder}")
    metadata = objects.tree(package["sha"]).get("METADATA.toml")
    if not metadata or metadata["mode"] not in REGULAR:
        raise _incomplete(f"typeshed stub metadata is missing: stubs/{folder}")
    try:
        declared = tomllib.loads(_text(objects.blob(metadata), "METADATA.toml"))
    except tomllib.TOMLDecodeError as exc:
        raise _incomplete("typeshed stub metadata is malformed") from exc
    # Every real METADATA.toml carries a version, so its absence means the file
    # is not usable evidence of what the folder publishes.
    if not isinstance(declared.get("version"), str) or not declared["version"]:
        raise _incomplete(f"typeshed stub metadata has no version: stubs/{folder}")
    # typeshed publishes stubs/<folder> as types-<folder> unless it says otherwise.
    published = declared.get("stub-distribution", f"types-{folder}")
    if not isinstance(published, str) or _normalize(published) != distribution:
        raise _incomplete(f"typeshed folder does not publish {distribution}")
    return package["sha"]


def package_patches(
    client: Any,
    repo: str,
    before: str,
    after: str,
    name: str,
    folder: str,
    files: Any,
) -> tuple[str, list[dict[str, Any]]]:
    """Return the folder and verified patches for one typeshed stub package.

    `folder` is the directory the package's release names as its source. The
    folder is the published package, so changes elsewhere in the repository
    never reach the reviewed artifact. Comparing folder trees directly also
    avoids the compare API's whole-repository file cap. `files` is that
    comparison's inventory: rows inside the folder must carry a patch and match
    the trees, and every changed path in the folder must be listed, at any size. Any doubt
    about which folder publishes the package blocks the review.
    """
    distribution = _normalize(name)
    if not distribution.startswith("types-") or distribution == "types-":
        raise _incomplete("typeshed distribution name is not a stub package")
    if (
        not isinstance(files, list)
        or len(files) > MAX_COMPARE_FILES
        or not all(isinstance(i, dict) and isinstance(i.get("filename"), str) for i in files)
    ):
        raise _incomplete("file comparison is malformed")
    objects = _Objects(client, repo)
    old_tree = _stub_folder(objects, before, folder, distribution)
    new_tree = _stub_folder(objects, after, folder, distribution)
    prefix = f"stubs/{folder}/"
    for tree in (old_tree, new_tree):
        _reject_special_entries(objects, tree, prefix)
    changes: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
    _changed_files(objects, old_tree, new_tree, prefix, changes)
    # A moved file shows as a removal plus an addition, so a mode change that
    # rides along with a rename can't be compared; stubs are never executable.
    for path, (old, new) in changes.items():
        if any(entry and entry["mode"] != "100644" for entry in (old, new)) and not (
            old and new
        ):
            raise _incomplete(f"executable file requires manual review: {path}")
    kinds = {
        path: "added" if old is None else "removed" if new is None else "modified"
        for path, (old, new) in changes.items()
    }
    inside = [
        item
        for item in files
        if any(
            isinstance(n, str) and n.startswith(prefix)
            for n in (item["filename"], item.get("previous_filename"))
        )
    ]
    # Rows outside the folder stay unchecked, so a change elsewhere is ignored.
    listed = _inventory(inside, None)[1] if inside else {}
    for item in inside:
        patch = item.get("patch")
        if not isinstance(patch, str) or not patch:
            raise _unavailable(f"patch unavailable: {item.get('filename')}")
    # Paths and kinds must both match: a renamed row can't stand in for the
    # separate row of a file that only changed in place.
    if not listed.items() <= kinds.items():
        raise _incomplete("file comparison does not match immutable trees")
    # The list may be cut at the API's file cap, so a folder file it omits
    # has no listed patch and holds rather than being rebuilt from the trees.
    if not changes.keys() <= listed.keys():
        raise _unavailable(
            f"patch unavailable: {sorted(changes.keys() - listed.keys())[0]}"
        )
    inventory = [
        {"filename": path, "status": kinds[path]} for path in sorted(changes)
    ]
    rows, covered = _inventory(inventory, None)
    verified = _verified_patches(objects, rows, covered, changes)
    # GitHub gives an empty file no patch, so the listed patch checked above
    # can't prove it; a rebuilt empty patch means a zero-byte add or removal.
    for record in verified:
        if record["patch"] == "":
            raise _unavailable(f"patch unavailable: {record['path']}")
    return prefix, verified
