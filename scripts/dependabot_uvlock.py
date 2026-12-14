"""Project a uv lock onto one explicit Linux target for the offline bundle.

The worker never resolves dependencies itself. It accepts only a virtual root
project whose every package comes from PyPI, asks the trusted `uv` binary for an
offline `pylock.toml` export of the exact lock, and selects the single best
hash-pinned wheel for the configured interpreter, architecture, and glibc. The
container later proves that it really is that target before any check runs.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import dependabot_wheels as wheels
from dependabot_wheels import PackageHold

FORMAT = "uv-lock"
REGISTRY = "https://pypi.org/simple"
FILES = "https://files.pythonhosted.org/packages/"
# The lowest glibc minor that each architecture's manylinux tags start at.
MACHINES = {"x86_64": 5, "aarch64": 17}
LEGACY = {17: "manylinux2014", 12: "manylinux2010", 5: "manylinux1"}
PYTHON = re.compile(r"3\.(1[0-9])\.([0-9]{1,2})")
GLIBC = re.compile(r"2\.([1-9][0-9])")
GROUP = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
LOCK = re.compile(r"(?:[A-Za-z0-9_.-]+/){0,8}uv\.lock")
WHEEL_FILE = re.compile(
    rf"([A-Za-z0-9_.]+)-({wheels.VERSION})-([a-z0-9_.]+)-([a-z0-9_.]+)-([a-z0-9_.]+)\.whl"
)
SHA256 = re.compile(r"[0-9a-f]{64}")
# Markers that depend on the running kernel, extras, or groups are not part of
# the fixed target, so a lock that needs them holds instead of guessing.
UNFIXED = re.compile(
    r"\b(platform_release|platform_version|extras?|dependency_groups)\b"
)
LOCK_KEYS = {"version", "revision", "requires-python", "resolution-markers", "package"}
PACKAGE_KEYS = {
    "name",
    "version",
    "source",
    "resolution-markers",
    "dependencies",
    "optional-dependencies",
    "dev-dependencies",
    "metadata",
    "sdist",
    "wheels",
}
EXPORT_KEYS = {"name", "version", "marker", "index", "sdist", "wheels"}
MAX_PACKAGES = 300
MAX_GROUPS = 16
MAX_EXPORT_BYTES = 4 * 1024 * 1024
EXPORT_TIMEOUT = 120
# Native wheels are larger than pure ones; every bound stays finite.
LIMITS = {
    "wheel": 32 * 1024 * 1024,
    "total": 96 * 1024 * 1024,
    "members": 20000,
    "seconds": 900,
}


def parse_setting(value: Any) -> dict[str, Any]:
    """Validate a uv-lock packages setting with an explicit Linux target."""
    keys = {"format", "lock", "python", "machine", "glibc", "groups"}
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("repair packages uv-lock needs " + ", ".join(sorted(keys)))
    lock = value["lock"]
    if not isinstance(lock, str) or not LOCK.fullmatch(lock) or ".." in lock.split("/"):
        raise ValueError("repair packages lock must be a relative uv.lock path")
    if not isinstance(value["python"], str) or not PYTHON.fullmatch(value["python"]):
        raise ValueError("repair packages python must be a full version such as 3.13.2")
    if value["machine"] not in MACHINES:
        raise ValueError("repair packages machine must be x86_64 or aarch64")
    glibc = value["glibc"]
    if not isinstance(glibc, str) or not GLIBC.fullmatch(glibc):
        raise ValueError("repair packages glibc must be a version such as 2.41")
    if int(glibc.split(".")[1]) < MACHINES[value["machine"]]:
        raise ValueError("repair packages glibc is too old for the machine")
    groups = value["groups"]
    if (
        not isinstance(groups, list)
        or len(groups) > MAX_GROUPS
        or len(set(groups)) != len(groups)
        or not all(isinstance(g, str) and GROUP.fullmatch(g) for g in groups)
    ):
        raise ValueError("repair packages groups must be distinct dependency groups")
    return {**value, "groups": sorted(groups)}


def project_path(setting: dict[str, Any]) -> str:
    return str(PurePosixPath(setting["lock"]).with_name("pyproject.toml"))


def _toml(text: str, label: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PackageHold(
            "packages_rejected", f"the {label} is not valid TOML"
        ) from exc


def check_project(project: dict[str, Any], groups: list[str]) -> str:
    """Accept only static metadata for a virtual root; return its name."""
    metadata = project.get("project")
    tool = project.get("tool", {})
    if (
        set(project) - {"project", "dependency-groups", "tool"}
        or not isinstance(metadata, dict)
        or not isinstance(metadata.get("name"), str)
        or "dynamic" in metadata
        or not isinstance(tool, dict)
        or "uv" in tool
    ):
        raise PackageHold(
            "packages_unsupported",
            "the project must be a static virtual root without build or uv settings",
        )
    declared = project.get("dependency-groups", {})
    if not isinstance(declared, dict) or any(g not in declared for g in groups):
        raise PackageHold("packages_unsupported", "a configured group is not declared")
    return wheels.normalize(metadata["name"])


def check_lock(lock: dict[str, Any], root: str) -> dict[tuple[str, str], int]:
    """Accept one virtual root and PyPI registry packages only."""
    packages = lock.get("package")
    if (
        set(lock) - LOCK_KEYS
        or lock.get("version") != 1
        or not isinstance(lock.get("revision", 0), int)
        or not 0 <= lock.get("revision", 0) <= 5
        or not isinstance(packages, list)
        or not 1 <= len(packages) <= MAX_PACKAGES
    ):
        raise PackageHold("packages_unsupported", "the lock layout is not supported")
    roots, registry = [], {}
    for package in packages:
        if not isinstance(package, dict) or set(package) - PACKAGE_KEYS:
            raise PackageHold("packages_unsupported", "a lock entry is not supported")
        source = package.get("source")
        key = (wheels.normalize(str(package.get("name"))), str(package.get("version")))
        if source == {"virtual": "."}:
            roots.append(key[0])
        elif source == {"registry": REGISTRY}:
            registry[key] = registry.get(key, 0) + 1
        else:
            raise PackageHold(
                "packages_rejected", "a lock entry comes from outside the PyPI registry"
            )
    if roots != [root]:
        raise PackageHold("packages_unsupported", "the lock root is not the project")
    return registry


def export(project_text: str, lock_text: str, groups: list[str]) -> tuple[str, str]:
    """Run uv's own offline export in an empty private directory."""
    uv = shutil.which("uv", path=wheels.TOOL_PATH)
    if uv is None:
        raise PackageHold("packages_unavailable", "the uv tool is missing")
    with tempfile.TemporaryDirectory(prefix="dependabot-uvlock-") as raw:
        root = Path(raw)
        root.chmod(0o700)
        source = root / "project"
        source.mkdir(mode=0o700)
        (source / "pyproject.toml").write_text(project_text)
        (source / "uv.lock").write_text(lock_text)
        # Nothing from the worker environment, including tokens, reaches uv.
        environment = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(root / "home"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "UV_CACHE_DIR": str(root / "cache"),
            "UV_NO_CONFIG": "1",
            "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never",
        }
        command = [
            *(uv, "export", "--locked", "--offline", "--no-config"),
            *("--no-python-downloads", "--python", sys.executable),
            *("--format", "pylock.toml", "--no-emit-project", "--no-header"),
            "--no-default-groups",
            *(item for group in groups for item in ("--group", group)),
        ]
        try:
            version = subprocess.run(
                [uv, "--version"],
                capture_output=True,
                text=True,
                env=environment,
                cwd=source,
                timeout=EXPORT_TIMEOUT,
                check=True,
            ).stdout.strip()
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                env=environment,
                cwd=source,
                timeout=EXPORT_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise PackageHold("packages_unavailable", "uv could not run") from exc
        unchanged = (source / "uv.lock").read_text() == lock_text
    if result.returncode != 0 or not unchanged:
        raise PackageHold(
            "packages_unsupported", "uv could not export the exact lock offline"
        )
    if len(result.stdout.encode()) > MAX_EXPORT_BYTES:
        raise PackageHold("packages_rejected", "the lock export is too large")
    return version[:200], result.stdout


def target_tags(setting: dict[str, Any]) -> list[str]:
    """Supported tags in priority order, as the target interpreter reports them."""
    from packaging import tags  # pylint: disable=import-outside-toplevel

    machine = setting["machine"]
    platforms = []
    for minor in range(int(setting["glibc"].split(".")[1]), MACHINES[machine] - 1, -1):
        platforms.append(f"manylinux_2_{minor}_{machine}")
        if minor in LEGACY:
            platforms.append(f"{LEGACY[minor]}_{machine}")
    platforms.append(f"linux_{machine}")
    major, minor = (int(part) for part in setting["python"].split(".")[:2])
    version = (major, minor)
    abi = f"cp{major}{minor}"
    return [
        str(tag)
        for tag in (
            *tags.cpython_tags(version, [abi], platforms),
            *tags.compatible_tags(version, abi, platforms),
        )
    ]


def environment(setting: dict[str, Any]) -> dict[str, str]:
    """A complete marker environment, so no value comes from the worker host."""
    version = setting["python"]
    return {
        "implementation_name": "cpython",
        "implementation_version": version,
        "os_name": "posix",
        "platform_machine": setting["machine"],
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": "Linux",
        "platform_version": "",
        "python_full_version": version,
        "python_version": ".".join(version.split(".")[:2]),
        "sys_platform": "linux",
        "extra": "",
    }


def file_tags(filename: str) -> list[str]:
    found = WHEEL_FILE.fullmatch(filename)
    if found is None:
        raise PackageHold("packages_rejected", "a lock wheel has an unsupported name")
    return sorted(
        f"{py}-{abi}-{platform}"
        for py in found[3].split(".")
        for abi in found[4].split(".")
        for platform in found[5].split(".")
    )


def entries(text: str, registry: dict[tuple[str, str], int]) -> list[dict[str, Any]]:
    """Parse uv's export and match every entry to a registry lock package."""
    document = _toml(text, "lock export")
    packages = document.get("packages")
    if document.get("lock-version") != "1.0" or not isinstance(packages, list):
        raise PackageHold("packages_unsupported", "the lock export is not supported")
    found = []
    for package in packages:
        if not isinstance(package, dict) or set(package) - EXPORT_KEYS:
            raise PackageHold("packages_rejected", "an exported entry is not supported")
        name, version = wheels.normalize(str(package.get("name"))), package.get(
            "version"
        )
        if (
            package.get("index") != REGISTRY
            or not isinstance(version, str)
            or not re.fullmatch(wheels.VERSION, version)
            or (name, version) not in registry
        ):
            raise PackageHold(
                "packages_rejected", "an exported entry is not a locked PyPI package"
            )
        marker = package.get("marker")
        if marker is not None and (
            not isinstance(marker, str) or UNFIXED.search(marker)
        ):
            raise PackageHold(
                "packages_unsupported", "a lock marker depends on an unfixed value"
            )
        found.append(
            {
                "name": name,
                "version": version,
                "marker": marker,
                "wheels": package.get("wheels", []),
            }
        )
    return found


def choose(
    package: dict[str, Any], order: dict[str, int], python: str
) -> dict[str, Any]:
    """Pick the highest-priority hash-pinned wheel for the target."""
    best = None
    if not isinstance(package["wheels"], list):
        raise PackageHold("packages_rejected", "a lock entry has malformed wheels")
    for wheel in package["wheels"]:
        url = wheel.get("url") if isinstance(wheel, dict) else None
        if not isinstance(url, str) or not url.startswith(FILES):
            raise PackageHold("packages_rejected", "a lock wheel is not hosted by PyPI")
        filename = url.rsplit("/", 1)[1]
        tags = file_tags(filename)
        found = WHEEL_FILE.fullmatch(filename)
        if (
            wheels.normalize(found[1]) != package["name"]
            or found[2] != package["version"]
        ):
            raise PackageHold("packages_rejected", "a lock wheel names another package")
        ranks = [order[tag] for tag in tags if tag in order]
        if not ranks:
            continue
        digest = (wheel.get("hashes") or {}).get("sha256")
        size = wheel.get("size")
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise PackageHold(
                "packages_rejected", "a selected wheel has no sha256 hash"
            )
        if not isinstance(size, int) or not 0 < size <= LIMITS["wheel"]:
            raise PackageHold(
                "packages_rejected", "a selected wheel has no allowed size"
            )
        if best is None or min(ranks) < best["rank"]:
            best = {"rank": min(ranks), "file": filename, "sha": digest, "size": size}
    if best is None:
        raise PackageHold(
            "packages_unsupported", "a selected package has no wheel for the target"
        )
    tags = file_tags(best["file"])
    parts = [sorted({tag.split("-")[index] for tag in tags}) for index in (1, 2)]
    return {
        "name": package["name"],
        "version": package["version"],
        "hashes": [best["sha"]],
        "file": best["file"],
        "size": best["size"],
        "tags": tags,
        # pip may only consider files carrying this wheel's own ABI and platform.
        "target": (
            *("--implementation", "cp", "--python-version", python),
            *(item for abi in parts[0] for item in ("--abi", abi)),
            *(item for name in parts[1] for item in ("--platform", name)),
        ),
    }


def select(setting: dict[str, Any], exported: list[dict[str, Any]]) -> list[dict]:
    try:
        from packaging.markers import (  # pylint: disable=import-outside-toplevel
            InvalidMarker,
            Marker,
        )
    except ImportError as exc:
        raise PackageHold(
            "packages_unavailable", "the packaging library is missing"
        ) from exc
    order = {tag: rank for rank, tag in enumerate(target_tags(setting))}
    fixed = environment(setting)
    selected: dict[str, dict[str, Any]] = {}
    for package in exported:
        try:
            applies = package["marker"] is None or Marker(package["marker"]).evaluate(
                fixed
            )
        except InvalidMarker as exc:
            raise PackageHold("packages_rejected", "a lock marker is invalid") from exc
        if not applies:
            continue
        if package["name"] in selected:
            raise PackageHold(
                "packages_rejected", "two lock entries apply to the same package"
            )
        selected[package["name"]] = choose(
            package, order, ".".join(setting["python"].split(".")[:2])
        )
    if not 1 <= len(selected) <= wheels.MAX_REQUIREMENTS:
        raise PackageHold("packages_unsupported", "the lock selects no packages")
    return [selected[name] for name in sorted(selected)]


def load(read: Callable[[str], str], setting: dict[str, Any]) -> dict[str, Any]:
    """Read both inputs at the PR head and select the target's exact closure."""
    try:
        import packaging  # noqa: F401  pylint: disable=import-outside-toplevel,unused-import
    except ImportError as exc:
        raise PackageHold(
            "packages_unavailable", "the packaging library is missing"
        ) from exc
    project_text = read(project_path(setting))
    lock_text = read(setting["lock"])
    root = check_project(_toml(project_text, "project file"), setting["groups"])
    registry = check_lock(_toml(lock_text, "lock"), root)
    uv_version, exported_text = export(project_text, lock_text, setting["groups"])
    exported = entries(exported_text, registry)
    return {
        "lock_blob": wheels.blob_sha(lock_text),
        "project_blob": wheels.blob_sha(project_text),
        "uv": uv_version,
        "export_sha256": hashlib.sha256(exported_text.encode()).hexdigest(),
        "markers": sorted(
            [item["name"], item["version"], item["marker"]] for item in exported
        ),
        "requirements": select(setting, exported),
    }


def verify_script(setting: dict[str, Any], plan: dict[str, Any]) -> str:
    """In-container proof that the image is the target the selection assumed."""
    expected = sorted(item["name"] for item in plan["requirements"])
    target = [setting["python"], setting["machine"], "glibc", setting["glibc"]]
    per_wheel = [item["tags"] for item in plan["requirements"]]
    return f"""import platform, sys
from pip._vendor.packaging import markers, tags
target = {target!r}
actual = [platform.python_version(), platform.machine(), *platform.libc_ver()]
if actual != target:
    sys.exit("the image is not the configured package target")
supported = {{str(tag) for tag in tags.sys_tags()}}
for wanted in {per_wheel!r}:
    if not supported.intersection(wanted):
        sys.exit("a bundled wheel is not supported by the image")
selected = sorted(
    name for name, _, marker in {plan["markers"]!r}
    if marker is None or markers.Marker(marker).evaluate()
)
if selected != {expected!r}:
    sys.exit("the image selects a different package closure")
"""


def build(setting: dict[str, Any], plan: dict[str, Any], downloader: Any) -> dict:
    """Download, verify, and bind the projected closure to its exact inputs."""
    binding = {
        "format": FORMAT,
        "lock": setting["lock"],
        "lock_blob": plan["lock_blob"],
        "project": project_path(setting),
        "project_blob": plan["project_blob"],
        "groups": setting["groups"],
        "python": setting["python"],
        "machine": setting["machine"],
        "glibc": setting["glibc"],
        "uv": plan["uv"],
        "export_sha256": plan["export_sha256"],
        "selected": [
            {"file": item["file"], "tags": item["tags"]}
            for item in plan["requirements"]
        ],
    }
    return wheels.assemble(
        plan["requirements"],
        downloader,
        binding,
        verify_script(setting, plan),
        LIMITS,
    )
