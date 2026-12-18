"""Reconcile immutable Action pin updates with workflow and graph evidence."""

from __future__ import annotations

from dataclasses import dataclass
import json
import posixpath
import re
from typing import Any
from urllib.parse import quote, urlparse

import yaml
from yaml.loader import SafeLoader
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

import dependency_sources
from dependency_failures import ReviewBlocked

WORKFLOW_PATH = re.compile(r"\.github/workflows/[^/]+\.ya?ml$")
SHA40 = re.compile(r"^[a-f0-9]{40}$")
STABLE_VERSION = re.compile(r"^v\d+\.\d+\.\d+$")
VERSION_COMMENT = re.compile(r"^\s*(?:#\s*(v?\d+\.\d+\.\d+)\s*)?$")
ACTION_REF = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(/.+)?@([a-f0-9]{40})$")
REPO_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
WORKFLOW_KEYS = {"name", "on", "env", "defaults", "permissions", "jobs", "concurrency"}
MAX_TAG_PAGES = 20
PAGE_SIZE = 100
ALLOWED_TAGS = {
    "tag:yaml.org,2002:map",
    "tag:yaml.org,2002:seq",
    "tag:yaml.org,2002:str",
    "tag:yaml.org,2002:null",
    "tag:yaml.org,2002:bool",
    "tag:yaml.org,2002:int",
    "tag:yaml.org,2002:float",
    "tag:yaml.org,2002:timestamp",
}


@dataclass(frozen=True)
class ActionRef:
    manifest: str
    selector: str
    line: int
    start: int
    end: int
    line_start: int
    line_end: int
    repo: str
    subpath: str
    sha: str
    token_text: str
    line_suffix: str
    reusable: bool = False


def _blocked(message: str, code: str) -> None:
    raise ReviewBlocked(message, code=code)


def _parse_repo_url(url: str) -> str:
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or parsed.query
        or parsed.fragment
    ):
        _blocked("upstream source must be a GitHub HTTPS repository", "graph_conflict")
    name = parsed.path.strip("/").removesuffix(".git")
    if not REPO_NAME.fullmatch(name):
        _blocked("graph source repository name is invalid", "graph_conflict")
    return name


def _graph_name(name: Any) -> tuple[str, str | None]:
    if not isinstance(name, str):
        _blocked("dependency graph identity is unresolved", "identity_unresolved")
    parts = name.split("/")
    repo = "/".join(parts[:2])
    if not REPO_NAME.fullmatch(repo) or any(
        part in {"", ".", ".."} or "\\" in part for part in parts[2:]
    ):
        _blocked("dependency graph identity is unresolved", "identity_unresolved")
    return repo, "/".join(parts[2:]) if len(parts) > 2 else None


def _validate_yaml_events(text: str) -> None:
    try:
        for event in yaml.parse(text, Loader=SafeLoader):
            anchor = getattr(event, "anchor", None)
            if anchor:
                _blocked(
                    "workflow anchors and aliases are not supported for Action identity",
                    "reference_unsupported",
                )
            if isinstance(event, yaml.events.AliasEvent):
                _blocked(
                    "workflow aliases are not supported for Action identity",
                    "reference_unsupported",
                )
    except ReviewBlocked:
        raise
    except Exception as exc:
        _blocked(f"workflow parse failed: {exc}", "reference_unsupported")


def _validate_mapping(node: Any) -> None:
    if getattr(node, "tag", "") not in ALLOWED_TAGS:
        _blocked("workflow uses unsupported YAML tags", "reference_unsupported")
    if isinstance(node, MappingNode):
        seen: set[str] = set()
        for key_node, value_node in node.value:
            if not isinstance(key_node, ScalarNode):
                _blocked(
                    "workflow has non-scalar mapping keys", "reference_unsupported"
                )
            key = key_node.value
            if key in seen:
                _blocked("workflow has duplicate mapping keys", "reference_unsupported")
            seen.add(key)
            _validate_mapping(value_node)
    elif isinstance(node, SequenceNode):
        for entry in node.value:
            _validate_mapping(entry)
    elif isinstance(node, ScalarNode):
        if node.tag not in ALLOWED_TAGS:
            _blocked(
                "workflow uses unsupported YAML scalar tags", "reference_unsupported"
            )
    else:
        _blocked("workflow contains unsupported YAML nodes", "reference_unsupported")


def _parse_action_ref(value: str) -> tuple[str, str, str] | None:
    match = ACTION_REF.fullmatch(value.strip())
    if not match:
        return None
    repo = match.group(1)
    if not REPO_NAME.fullmatch(repo):
        _blocked("Action repository identity is invalid", "reference_unsupported")
    subpath = (match.group(2) or "")[1:]
    if subpath:
        parts = subpath.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            _blocked("Action subpath is invalid", "reference_unsupported")
        if any("\\" in part for part in parts):
            _blocked("Action subpath is invalid", "reference_unsupported")
    return repo, subpath, match.group(3)


def _mapping_value(node: MappingNode, key: str) -> Any:
    for key_node, value_node in node.value:
        if isinstance(key_node, ScalarNode) and key_node.value == key:
            return value_node
    return None


def _extract_action_refs(manifest: str, text: str) -> dict[str, ActionRef]:
    _validate_yaml_events(text)
    try:
        root = yaml.compose(text, Loader=SafeLoader)
    except Exception as exc:
        _blocked(f"workflow compose failed: {exc}", "reference_unsupported")
    if not isinstance(root, MappingNode):
        _blocked("workflow root must be a mapping", "reference_unsupported")
    _validate_mapping(root)

    refs: dict[str, ActionRef] = {}
    jobs = _mapping_value(root, "jobs")
    if jobs is None:
        return refs
    if not isinstance(jobs, MappingNode):
        _blocked("workflow jobs must be a mapping", "reference_unsupported")

    def add(selector: str, uses: Any, reusable: bool) -> None:
        if not isinstance(uses, ScalarNode):
            _blocked("workflow uses must be scalar", "reference_unsupported")
        parsed = _parse_action_ref(uses.value)
        if not parsed:
            return
        repo, subpath, sha = parsed
        if reusable and not WORKFLOW_PATH.fullmatch(subpath):
            _blocked(
                "reusable workflow reference is not a workflow file",
                "reference_unsupported",
            )
        line_start = text.rfind("\n", 0, uses.start_mark.index) + 1
        line_end = text.find("\n", uses.end_mark.index)
        if line_end < 0:
            line_end = len(text)
        if selector in refs:
            _blocked("workflow step selectors are ambiguous", "reference_unsupported")
        refs[selector] = ActionRef(
            manifest=manifest,
            selector=selector,
            line=uses.start_mark.line,
            start=uses.start_mark.index,
            end=uses.end_mark.index,
            line_start=line_start,
            line_end=line_end,
            repo=repo,
            subpath=subpath,
            sha=sha,
            token_text=text[uses.start_mark.index : uses.end_mark.index],
            line_suffix=text[uses.end_mark.index : line_end],
            reusable=reusable,
        )

    for job_key_node, job_value_node in jobs.value:
        if not isinstance(job_key_node, ScalarNode):
            _blocked("workflow job keys must be scalar", "reference_unsupported")
        if not isinstance(job_value_node, MappingNode):
            continue
        job_uses = _mapping_value(job_value_node, "uses")
        if job_uses is not None:
            add(f"jobs.{job_key_node.value}.uses", job_uses, True)
        steps = _mapping_value(job_value_node, "steps")
        if steps is None:
            continue
        if not isinstance(steps, SequenceNode):
            _blocked("workflow steps must be a sequence", "reference_unsupported")
        for step_index, step_node in enumerate(steps.value):
            if not isinstance(step_node, MappingNode):
                continue
            uses = _mapping_value(step_node, "uses")
            if uses is not None:
                add(f"jobs.{job_key_node.value}.steps[{step_index}].uses", uses, False)
    return refs


def _line_comment_version(suffix: str) -> str | None:
    match = VERSION_COMMENT.fullmatch(suffix)
    if not match:
        _blocked(
            "workflow line includes unsupported trailing changes",
            "reference_unsupported",
        )
    return match.group(1)


def _read_text(source: Any, client: Any, repo: str, commit: str, path: str) -> str:
    text = _read_text_optional(source, client, repo, commit, path)
    if text is None:
        _blocked(
            f"required immutable file is absent: {path}@{commit[:12]}",
            "source_incomplete",
        )
    if not isinstance(text, str):
        _blocked("immutable source must be verified UTF-8 text", "source_incomplete")
    return text


def _read_metadata(
    source: Any, client: Any, repo: str, commit: str, subpath: str
) -> tuple[str, str]:
    base = subpath + "/" if subpath else ""
    yml = base + "action.yml"
    yaml_path = base + "action.yaml"
    first = _read_text_optional(source, client, repo, commit, yml)
    second = _read_text_optional(source, client, repo, commit, yaml_path)
    if first is not None and second is not None:
        _blocked("Action metadata paths are ambiguous", "reference_unsupported")
    if first is not None:
        return yml, first
    if second is not None:
        return yaml_path, second
    _blocked(
        f"Action metadata not found for {repo}/{subpath or '.'}@{commit[:12]}",
        "source_incomplete",
    )
    raise AssertionError("unreachable")


def _read_text_optional(
    source: Any, client: Any, repo: str, commit: str, path: str
) -> str | None:
    try:
        text = source.read_text(client, repo, commit, path)
    except ReviewBlocked:
        raise
    except Exception as exc:
        _blocked(
            f"immutable source read failed for {path}@{commit[:12]}: {exc}",
            "source_unavailable",
        )
    if text is not None and not isinstance(text, str):
        _blocked("immutable source must be verified UTF-8 text", "source_incomplete")
    return text


def _check_metadata_security(
    source: Any,
    client: Any,
    repo: str,
    subpath: str,
    old_sha: str,
    new_sha: str,
) -> None:
    for commit in (old_sha, new_sha):
        _, text = _read_metadata(source, client, repo, commit, subpath)
        try:
            _validate_yaml_events(text)
            _validate_mapping(yaml.compose(text, Loader=SafeLoader))
            metadata = yaml.safe_load(text)
        except Exception as exc:
            _blocked(f"Action metadata is invalid YAML: {exc}", "reference_unsupported")
        if not isinstance(metadata, dict):
            _blocked("Action metadata must be a mapping", "reference_unsupported")
        runs = metadata.get("runs")
        if not isinstance(runs, dict):
            _blocked("Action metadata must define runs", "reference_unsupported")
        using = runs.get("using")
        if not isinstance(using, str):
            _blocked(
                "Action metadata runs.using must be a string", "reference_unsupported"
            )
        using_value = using.strip().lower()
        if using_value == "docker":
            _blocked(
                "Action execution requires uncovered container evidence",
                "external_execution",
            )
        if using_value not in {"node12", "node16", "node20", "node24", "composite"}:
            _blocked("Action execution runtime is unsupported", "reference_unsupported")
        if using_value.startswith("node"):
            for field in ("main", "pre", "post"):
                path = runs.get(field)
                if field == "main" and not isinstance(path, str):
                    _blocked(
                        "Node Action main entrypoint is missing", "source_incomplete"
                    )
                if path is not None:
                    if not isinstance(path, str):
                        _blocked(
                            "Action entrypoint path is invalid", "source_incomplete"
                        )
                    if path.startswith("/") or "\\" in path or "\0" in path:
                        _blocked(
                            "Action entrypoint escapes its repository",
                            "source_incomplete",
                        )
                    resolved_path = posixpath.normpath(posixpath.join(subpath, path))
                    if resolved_path == ".." or resolved_path.startswith("../"):
                        _blocked(
                            "Action entrypoint escapes its repository",
                            "source_incomplete",
                        )
                    if source.file_info(client, repo, commit, resolved_path) is None:
                        _blocked(
                            f"Action entrypoint is absent from immutable source: {resolved_path}",
                            "source_incomplete",
                        )
        if using_value == "composite":
            steps = runs.get("steps")
            if not isinstance(steps, list):
                _blocked(
                    "Composite Action metadata steps are invalid",
                    "reference_unsupported",
                )
            for step in steps:
                if isinstance(step, dict) and "uses" in step:
                    _blocked(
                        "Composite Action metadata delegates to nested Actions",
                        "external_execution",
                    )


def _nested_references(text: str) -> list[tuple[str, str, str, bool]]:
    """Return every uses: of a called workflow, requiring each to be SHA-pinned.

    The last item says whether the reference is a job-level reusable workflow.
    Occurrences are kept in document order, so a swap or a count change shows.
    """
    _validate_yaml_events(text)
    try:
        _validate_mapping(yaml.compose(text, Loader=SafeLoader))
        workflow = yaml.safe_load(text)
    except ReviewBlocked:
        raise
    except Exception as exc:
        _blocked(f"reusable workflow is invalid YAML: {exc}", "reference_unsupported")
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict):
        _blocked("reusable workflow must define jobs", "reference_unsupported")
    # YAML 1.1 loads job ids such as yes and on as one boolean key, which would
    # hide a job from this scan.
    if any(not isinstance(key, str) for key in workflow["jobs"]):
        _blocked("reusable workflow job ids must be strings", "reference_unsupported")
    found: list[tuple[str, str, str, bool]] = []
    for job in workflow["jobs"].values():
        if not isinstance(job, dict):
            _blocked("reusable workflow job is invalid", "reference_unsupported")
        steps = job.get("steps", [])
        if not isinstance(steps, list):
            _blocked("reusable workflow steps are invalid", "reference_unsupported")
        for node in [job, *[step for step in steps if isinstance(step, dict)]]:
            if "uses" not in node:
                continue
            parsed = _parse_action_ref(node["uses"]) if isinstance(
                node["uses"], str
            ) else None
            if parsed is None:
                _blocked(
                    "reusable workflow delegates to an unpinned or local reference",
                    "external_execution",
                )
            found.append((parsed[0].lower(), parsed[1], parsed[2], node is job))
    return found


def _check_reusable_workflow(
    source: Any,
    client: Any,
    repo: str,
    workflow_path: str,
    old_sha: str,
    new_sha: str,
) -> list[tuple[str, str, str, str, int]]:
    """Read the called workflow at both commits from immutable source.

    Returns each nested Action whose pin moved as (repo, subpath, old, new,
    occurrences);
    the caller reviews each as its own update. Anything else that changes in
    the nested set would run code no one read, so it holds.
    """
    old_refs, new_refs = (
        _nested_references(_read_text(source, client, repo, commit, workflow_path))
        for commit in (old_sha, new_sha)
    )
    moved: list[tuple[str, str, str, str, int]] = []

    def by_identity(refs: list[tuple[str, str, str, bool]]) -> dict[Any, list[str]]:
        grouped: dict[Any, list[str]] = {}
        for name, subpath, sha, reusable in refs:
            grouped.setdefault((name, subpath, reusable), []).append(sha)
        return grouped

    old_by, new_by = by_identity(old_refs), by_identity(new_refs)
    if old_by.keys() != new_by.keys():
        _blocked(
            "reusable workflow adds or removes a nested Action",
            "external_execution",
        )
    for identity, old_list in sorted(old_by.items()):
        new_list = new_by[identity]
        if old_list == new_list:
            continue
        name, subpath, reusable = identity
        old_shas, new_shas = set(old_list), set(new_list)
        # Pins are compared in document order: a changed count, or any change
        # to an Action with several distinct pins, cannot be paired per job.
        if (
            reusable
            or len(old_list) != len(new_list)
            or len(old_shas) != 1
            or len(new_shas) != 1
        ):
            _blocked(
                "reusable workflow moves a nested workflow or ambiguous Action pin",
                "external_execution",
            )
        moved.append(
            (name, subpath, next(iter(old_shas)), next(iter(new_shas)), len(old_list))
        )
    return moved


def _normalize_graph_pairs(
    graph_changes: list[dict[str, Any]],
) -> dict[tuple[str, str, str | None, str, str], tuple[dict[str, Any], dict[str, Any]]]:
    grouped: dict[tuple[str, str, str | None, str], dict[str, list[dict[str, Any]]]] = (
        {}
    )
    for change in graph_changes:
        if not isinstance(change, dict):
            _blocked("dependency graph entry is not a mapping", "graph_conflict")
        if change.get("ecosystem") != "actions":
            _blocked(
                "mixed dependency ecosystems require manual review", "graph_conflict"
            )
        change_type = change.get("change_type")
        if change_type not in {"added", "removed"}:
            _blocked("dependency graph change type is unsupported", "graph_conflict")
        manifest = change.get("manifest")
        if not isinstance(manifest, str) or not WORKFLOW_PATH.fullmatch(manifest):
            _blocked("dependency graph manifest is invalid", "graph_conflict")
        name, subpath = _graph_name(change.get("name"))
        bucket = grouped.setdefault(
            (manifest, name, subpath, change.get("ecosystem")),
            {"added": [], "removed": []},
        )
        flags = change.get("vulnerabilities")
        if not isinstance(flags, list):
            _blocked(
                "dependency graph vulnerability payload is invalid", "graph_conflict"
            )
        if change_type == "added" and flags:
            _blocked("target dependency has vulnerability flags", "advisory_found")
        bucket[change_type].append(change)

    graph_rows: dict[
        tuple[str, str, str | None, str, str], tuple[dict[str, Any], dict[str, Any]]
    ] = {}
    for (manifest, name, subpath, _), bucket in grouped.items():
        old = _collapse_graph_side(bucket["removed"], "removed")
        new = _collapse_graph_side(bucket["added"], "added")
        old_sha = old.get("version")
        new_sha = new.get("version")
        if not isinstance(old_sha, str) or not SHA40.fullmatch(old_sha):
            _blocked(
                "dependency graph old version is not a commit SHA", "graph_conflict"
            )
        if not isinstance(new_sha, str) or not SHA40.fullmatch(new_sha):
            _blocked(
                "dependency graph new version is not a commit SHA", "graph_conflict"
            )
        source = new.get("source_repository_url")
        if not isinstance(source, str):
            _blocked("dependency graph source repository is missing", "graph_conflict")
        source_repo = _parse_repo_url(source)
        if old.get("source_repository_url") != source:
            _blocked("dependency graph source identity changed", "graph_conflict")
        if source_repo.lower() != name.lower():
            _blocked(
                "dependency graph source repository does not match package identity",
                "graph_conflict",
            )
        if not isinstance(new.get("vulnerabilities"), list):
            _blocked(
                "dependency graph vulnerability payload is invalid", "graph_conflict"
            )
        if new["vulnerabilities"]:
            _blocked("target dependency has vulnerability flags", "advisory_found")
        key = (manifest, source_repo.lower(), subpath, old_sha, new_sha)
        if key in graph_rows:
            previous = graph_rows[key]
            if _graph_signature(previous) != _graph_signature((old, new)):
                _blocked("duplicate graph rows are inconsistent", "graph_conflict")
            continue
        graph_rows[key] = (old, new)
    return graph_rows


def _collapse_graph_side(entries: list[dict[str, Any]], side: str) -> dict[str, Any]:
    if not entries:
        _blocked(f"dependency graph {side} row is missing", "graph_conflict")
    canonical = {
        key: value for key, value in entries[0].items() if key != "vulnerabilities"
    }
    for entry in entries[1:]:
        if {
            key: value for key, value in entry.items() if key != "vulnerabilities"
        } != canonical:
            _blocked(f"dependency graph {side} rows are inconsistent", "graph_conflict")
    return {
        **canonical,
        "vulnerabilities": _dedupe_json_list(
            [flag for entry in entries for flag in entry["vulnerabilities"]]
        ),
    }


def _stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _graph_signature(pair: tuple[dict[str, Any], dict[str, Any]]) -> tuple[str, str]:
    old, new = pair
    return _stable_json(old), _stable_json(new)


def _tag_refs(client: Any, repo: str, tag: str) -> list[dict[str, Any]]:
    try:
        refs = client.request(
            "GET", f"/repos/{repo}/git/matching-refs/tags/{quote(tag, safe='')}"
        )
    except ReviewBlocked:
        raise
    except Exception as exc:
        _blocked(f"tag reference lookup failed: {exc}", "identity_unresolved")
    if not isinstance(refs, list) or len(refs) >= 1000:
        _blocked(
            "tag reference response is unavailable or too large", "identity_unresolved"
        )
    exact = []
    for ref in refs:
        if not isinstance(ref, dict) or not isinstance(ref.get("ref"), str):
            _blocked("tag reference row is malformed", "identity_unresolved")
        obj = ref.get("object")
        if (
            not isinstance(obj, dict)
            or obj.get("type") not in {"commit", "tag"}
            or not isinstance(obj.get("sha"), str)
            or not SHA40.fullmatch(obj["sha"])
        ):
            _blocked("tag reference object is malformed", "identity_unresolved")
        if ref["ref"] == f"refs/tags/{tag}":
            exact.append(ref)
    if len(exact) > 1:
        _blocked("tag reference is ambiguous", "identity_unresolved")
    return exact


def _collect_tag_versions(
    client: Any, repo: str, wanted: set[str]
) -> dict[str, set[str]]:
    versions_by_sha: dict[str, set[str]] = {}
    for page in range(1, MAX_TAG_PAGES + 1):
        path = f"/repos/{repo}/tags?per_page={PAGE_SIZE}&page={page}"
        try:
            refs = client.request("GET", path)
        except ReviewBlocked:
            raise
        except Exception as exc:
            _blocked(f"tag lookup failed for {repo}: {exc}", "identity_unresolved")
        if not isinstance(refs, list):
            _blocked("tag lookup returned an invalid payload", "identity_unresolved")
        if not refs:
            break
        for ref in refs:
            if not isinstance(ref, dict):
                _blocked("tag lookup returned an invalid ref", "identity_unresolved")
            raw_tag = ref.get("name")
            if not isinstance(raw_tag, str):
                _blocked("tag name is invalid", "identity_unresolved")
            normalized = _normalize_version(raw_tag)
            commit = ref.get("commit")
            if not isinstance(commit, dict) or not isinstance(commit.get("sha"), str):
                _blocked("tag commit metadata is invalid", "identity_unresolved")
            target = commit["sha"]
            if normalized is None or target not in wanted:
                continue
            exact = _tag_refs(client, repo, raw_tag)
            if len(exact) != 1 or _peel_tag(client, repo, exact[0]["object"]) != target:
                _blocked(
                    "stable tag does not match its listed commit", "identity_unresolved"
                )
            versions_by_sha.setdefault(target, set()).add(normalized)
        if len(refs) < PAGE_SIZE:
            break
    else:
        _blocked(f"tag lookup exceeded page limit for {repo}", "identity_unresolved")
    return versions_by_sha


def _peel_tag(client: Any, repo: str, obj: dict[str, Any]) -> str:
    current = obj
    for _ in range(6):
        kind = current.get("type")
        sha = current.get("sha")
        if (
            not isinstance(kind, str)
            or not isinstance(sha, str)
            or not SHA40.fullmatch(sha)
        ):
            _blocked("tag object is invalid", "identity_unresolved")
        if kind == "commit":
            return sha
        if kind != "tag":
            _blocked("tag did not peel to a commit", "identity_unresolved")
        try:
            response = client.request("GET", f"/repos/{repo}/git/tags/{sha}")
            if (
                not isinstance(response, dict)
                or response.get("sha") != sha
                or not isinstance(response.get("object"), dict)
            ):
                _blocked(
                    "annotated tag object identity is invalid", "identity_unresolved"
                )
            current = response["object"]
        except ReviewBlocked:
            raise
        except Exception as exc:
            _blocked(f"annotated tag lookup failed: {exc}", "identity_unresolved")
    _blocked("annotated tag depth is unsupported", "identity_unresolved")
    raise AssertionError("unreachable")


def _normalize_version(version: str) -> str | None:
    candidate = version if version.startswith("v") else f"v{version}"
    if STABLE_VERSION.fullmatch(candidate):
        return candidate
    return None


def _resolve_version(
    tags_by_repo: dict[str, dict[str, set[str]]],
    client: Any,
    repo: str,
    sha: str,
    hints: set[str],
    wanted: set[str],
) -> str:
    normalized_hints = {_normalize_version(hint) for hint in hints}
    if None in normalized_hints:
        _blocked(
            "version comment is not a stable three-component tag", "identity_unresolved"
        )
    if normalized_hints:
        if len(normalized_hints) != 1:
            _blocked("Action version comments conflict", "identity_unresolved")
        version = next(iter(normalized_hints))
        resolved = set()
        for candidate in (version, version.removeprefix("v")):
            for ref in _tag_refs(client, repo, candidate):
                resolved.add(_peel_tag(client, repo, ref["object"]))
        if resolved != {sha}:
            _blocked(
                "version comment does not match the pinned commit",
                "identity_unresolved",
            )
        return version
    if repo not in tags_by_repo:
        tags_by_repo[repo] = _collect_tag_versions(client, repo, wanted)
    candidates = tags_by_repo[repo].get(sha, set())
    if len(candidates) != 1:
        _blocked(
            f"stable version identity is unresolved for {repo}@{sha[:12]}",
            "identity_unresolved",
        )
    return next(iter(candidates))


def _apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    ordered = sorted(edits, key=lambda item: (item[0], item[1]))
    cursor = 0
    chunks: list[str] = []
    for start, end, replacement in ordered:
        if start < cursor or end < start:
            _blocked("workflow edit ranges overlap", "reference_unsupported")
        chunks.append(text[cursor:start])
        chunks.append(replacement)
        cursor = end
    chunks.append(text[cursor:])
    return "".join(chunks)


def _consumer_workflows(consumer: list[dict[str, Any]]) -> list[dict[str, Any]]:
    workflows: list[dict[str, Any]] = []
    for patch in consumer:
        if not isinstance(patch, dict):
            _blocked("consumer patch entry is invalid", "reference_unsupported")
        path = patch.get("path")
        previous = patch.get("previous_path")
        if not isinstance(path, str) or not WORKFLOW_PATH.fullmatch(path):
            _blocked("consumer patch path is not a workflow", "reference_unsupported")
        if previous not in {"", None, path}:
            _blocked("workflow renames are not supported", "reference_unsupported")
        if previous == path:
            _blocked(
                "workflow previous_path must be empty when unchanged",
                "reference_unsupported",
            )
        if not isinstance(patch.get("patch"), str):
            _blocked("workflow patch text is required", "reference_unsupported")
        workflows.append(patch)
    return workflows


def _reference_updates(
    manifest: str,
    old_text: str,
    new_text: str,
) -> list[dict[str, Any]]:
    old_refs = _extract_action_refs(manifest, old_text)
    new_refs = _extract_action_refs(manifest, new_text)
    if set(old_refs) != set(new_refs):
        _blocked("workflow step references changed structure", "reference_unsupported")

    updates: list[dict[str, Any]] = []
    edits: list[tuple[int, int, str]] = []
    for selector in old_refs:
        old_ref = old_refs[selector]
        new_ref = new_refs[selector]
        old_prefix = old_text[old_ref.line_start : old_ref.start]
        new_prefix = new_text[new_ref.line_start : new_ref.start]
        if old_prefix != new_prefix:
            _blocked(
                "workflow line prefix changed outside Action pin fields",
                "reference_unsupported",
            )
        changed = (
            old_ref.token_text != new_ref.token_text
            or old_ref.line_suffix != new_ref.line_suffix
        )
        if not changed:
            continue
        old_hint = _line_comment_version(old_ref.line_suffix)
        new_hint = _line_comment_version(new_ref.line_suffix)
        if old_ref.line != new_ref.line:
            _blocked("workflow Action reference moved lines", "reference_unsupported")
        if (
            old_ref.repo.lower() != new_ref.repo.lower()
            or old_ref.subpath != new_ref.subpath
        ):
            _blocked("workflow Action identity changed", "reference_unsupported")
        if old_ref.sha == new_ref.sha:
            _blocked("workflow Action pin SHA did not change", "reference_unsupported")
        edits.append((old_ref.start, old_ref.end, new_ref.token_text))
        if old_ref.line_suffix != new_ref.line_suffix:
            edits.append((old_ref.end, old_ref.line_end, new_ref.line_suffix))
        updates.append(
            {
                "manifest": manifest,
                "selector": selector,
                "repo": new_ref.repo.lower(),
                "subpath": new_ref.subpath,
                "old_sha": old_ref.sha,
                "new_sha": new_ref.sha,
                "old_hint": old_hint,
                "new_hint": new_hint,
                "reusable": new_ref.reusable,
            }
        )

    rebuilt = _apply_edits(old_text, edits)
    if rebuilt != new_text:
        _blocked(
            "workflow contains edits outside Action pin/comment substitutions",
            "reference_unsupported",
        )
    if not updates:
        _blocked(
            "workflow patch has no supported Action pin updates",
            "reference_unsupported",
        )
    return updates


def resolve(
    client: Any,
    repo: str,
    before: str,
    after: str,
    graph_changes: list[dict[str, Any]],
    consumer: list[dict[str, Any]],
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], set[str]]:
    source = dependency_sources
    if not isinstance(graph_changes, list) or len(graph_changes) >= 1000:
        _blocked(
            "dependency graph response is unavailable or too large", "graph_conflict"
        )
    workflow_patches = _consumer_workflows(consumer)
    graph_rows = _normalize_graph_pairs(graph_changes)

    updates: list[dict[str, Any]] = []
    manifests: set[str] = set()
    for patch in workflow_patches:
        manifest = patch["path"]
        manifests.add(manifest)
        old_text = _read_text(source, client, repo, before, manifest)
        new_text = _read_text(source, client, repo, after, manifest)
        updates.extend(_reference_updates(manifest, old_text, new_text))
        if len(updates) > 200:
            _blocked(
                "workflow update exceeds the reference budget", "large_review_required"
            )

    matched_graph_keys: set[tuple[str, str, str | None, str, str]] = set()
    tags_cache: dict[str, dict[str, set[str]]] = {}
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}

    for update in updates:
        key = (update["repo"], update["old_sha"], update["new_sha"])
        bucket = grouped.setdefault(key, _new_bucket())
        graph_keys = {
            (
                update["manifest"],
                update["repo"],
                subpath,
                update["old_sha"],
                update["new_sha"],
            )
            for subpath in (None, update["subpath"])
        }
        matches = graph_keys & graph_rows.keys()
        graph_status = "matched" if matches else "missing"
        if not matches:
            bucket["missing_graph"] = True
        for graph_key in matches:
            matched_graph_keys.add(graph_key)
            old_graph, new_graph = graph_rows[graph_key]
            bucket["old_vulnerabilities"].extend(old_graph.get("vulnerabilities", []))
            bucket["new_vulnerabilities"].extend(new_graph.get("vulnerabilities", []))
        bucket["references"].append(
            {
                "manifest": update["manifest"],
                "selector": update["selector"],
                "subpath": update["subpath"],
                "old_sha": update["old_sha"],
                "new_sha": update["new_sha"],
                "old_version_hint": update["old_hint"],
                "new_version_hint": update["new_hint"],
                "graph_status": graph_status,
            }
        )
        bucket["manifests"].add(update["manifest"])
        bucket["subpaths"].add(update["subpath"])
        bucket["workflow_subpaths" if update["reusable"] else "step_subpaths"].add(
            update["subpath"]
        )
        if update["old_hint"]:
            bucket["old_hints"].add(update["old_hint"])
        if update["new_hint"]:
            bucket["new_hints"].add(update["new_hint"])

    unmatched = set(graph_rows) - matched_graph_keys
    if unmatched:
        _blocked(
            "dependency graph entries do not match workflow Action updates",
            "graph_conflict",
        )

    # A moved nested pin is reviewed like any other Action update. The graph
    # does not list it, so its vulnerability state stays unknown until the
    # advisory queries run.
    reference_total = len(updates)
    for (action_repo, old_sha, new_sha), bucket in sorted(list(grouped.items())):
        for subpath in sorted(bucket["workflow_subpaths"]):
            for name, nested_path, old, new, count in _check_reusable_workflow(
                source, client, action_repo, subpath, old_sha, new_sha
            ):
                reference_total += count
                if reference_total > 200:
                    _blocked(
                        "workflow update exceeds the reference budget",
                        "large_review_required",
                    )
                nested = grouped.setdefault((name, old, new), _new_bucket())
                nested["subpaths"].add(nested_path)
                nested["step_subpaths"].add(nested_path)
                callers = {
                    ref["manifest"]
                    for ref in bucket["references"]
                    if ref["subpath"] == subpath
                    and not ref["selector"].startswith("nested:")
                }
                nested["manifests"].update(callers)
                nested["missing_graph"] = True
                for caller in sorted(callers):
                    nested["references"].append(
                        {
                            "manifest": caller,
                            "selector": f"nested:{action_repo}/{subpath}",
                            "subpath": nested_path,
                            "old_sha": old,
                            "new_sha": new,
                            "old_version_hint": None,
                            "new_version_hint": None,
                            "graph_status": "missing",
                        }
                    )

    if not grouped or len(grouped) > 10:
        _blocked(
            "Action dependency count exceeds the supported review scope",
            "reference_unsupported",
        )
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    canonical_repos = {}
    for (action_repo, old_sha, new_sha), bucket in sorted(grouped.items()):
        if action_repo not in canonical_repos:
            metadata = client.request("GET", f"/repos/{action_repo}")
            if (
                not isinstance(metadata, dict)
                or type(metadata.get("id")) is not int
                or metadata["id"] <= 0
                or str(metadata.get("full_name", "")).lower() != action_repo.lower()
            ):
                _blocked(
                    "canonical Action repository identity is unresolved",
                    "identity_unresolved",
                )
            canonical_repos[action_repo] = metadata
        for subpath in sorted(bucket["subpaths"]):
            if subpath in bucket["step_subpaths"]:
                _check_metadata_security(
                    source, client, action_repo, subpath, old_sha, new_sha
                )
        wanted = {
            sha
            for (name, old, new) in grouped
            if name == action_repo
            for sha in (old, new)
        }
        old_version = _resolve_version(
            tags_cache, client, action_repo, old_sha, bucket["old_hints"], wanted
        )
        new_version = _resolve_version(
            tags_cache, client, action_repo, new_sha, bucket["new_hints"], wanted
        )
        canonical_name = canonical_repos[action_repo]["full_name"]
        source_url = f"https://github.com/{canonical_name}"
        if bucket["missing_graph"]:
            old_vulnerabilities: list[dict[str, Any]] | None = None
            new_vulnerabilities: list[dict[str, Any]] | None = None
            graph_status = "partial"
        else:
            old_vulnerabilities = _dedupe_json_list(bucket["old_vulnerabilities"])
            new_vulnerabilities = _dedupe_json_list(bucket["new_vulnerabilities"])
            graph_status = "complete"
        manifest = sorted(bucket["manifests"])[0]
        references = sorted(
            bucket["references"],
            key=lambda item: (item["manifest"], item["selector"]),
        )
        action_paths = sorted(bucket["subpaths"])
        old = {
            "ecosystem": "actions",
            "name": canonical_name,
            "manifest": manifest,
            "pinned_sha": old_sha,
            "version": old_version,
            "source_repository_url": source_url,
            "vulnerabilities": old_vulnerabilities,
            "action_paths": action_paths,
            "references": references,
            "graph_coverage": graph_status,
        }
        new = {
            "ecosystem": "actions",
            "name": canonical_name,
            "manifest": manifest,
            "pinned_sha": new_sha,
            "version": new_version,
            "source_repository_url": source_url,
            "vulnerabilities": new_vulnerabilities,
            "action_paths": action_paths,
            "references": references,
            "graph_coverage": graph_status,
        }
        pairs.append((old, new))
    return pairs, manifests


def _new_bucket() -> dict[str, Any]:
    return {
        "references": [],
        "manifests": set(),
        "subpaths": set(),
        "workflow_subpaths": set(),
        "step_subpaths": set(),
        "old_hints": set(),
        "new_hints": set(),
        "missing_graph": False,
        "old_vulnerabilities": [],
        "new_vulnerabilities": [],
    }


def _dedupe_json_list(values: list[Any]) -> list[Any]:
    by_key = {_stable_json(value): value for value in values}
    return [by_key[key] for key in sorted(by_key)]
