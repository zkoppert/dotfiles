"""Offline Python wheel bundles for repair validation.

A repository opts in with a hash-pinned requirements lock or a uv lock. The
worker reads the lock at the exact PR head, downloads only the pinned wheels
from the approved feed without installing or executing them, and verifies every
byte against the lock. The Codespace containers then install the bundle with
the network disabled, so each check runs against the upgraded closure.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

FORMAT = "pip-requirements-hashes"
FEED = "https://pkgs.dev.azure.com/github-cfs/GitHubCFS/_packaging/github-cfs-pypi/pypi/simple/"
TOOL_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
MAX_REQUIREMENTS = 200
MAX_HASHES = 32
MAX_WHEEL_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_MEMBERS = 5000
MAX_METADATA_BYTES = 1024 * 1024
MAX_UNPACKED_BYTES = 512 * 1024 * 1024
TIMEOUT = 600
VERSION = r"[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?"
REQUIREMENT = re.compile(
    rf"([A-Za-z0-9](?:[A-Za-z0-9._-]{{0,98}}[A-Za-z0-9])?)==({VERSION})"
)
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
WHEEL = re.compile(rf"([A-Za-z0-9_.]+)-({VERSION})-(py3|py2\.py3)-none-any\.whl")
LOCK = re.compile(r"(?:[A-Za-z0-9_.-]+/){0,8}[A-Za-z0-9_.-]+\.txt")
PYTHON = re.compile(r"3\.1[0-9]")
PURE = ("--platform", "any", "--implementation", "py", "--abi", "none")
ROOT = "/packages"
# Each container installs into its own tmpfs, so no phase can alter another's
# packages and the host never holds files owned by the container user.
TARGET = "/tmp/deps"
INSTALL = (
    "python3 -m pip install --no-index --find-links /packages/wheels "
    "--require-hashes --only-binary=:all: --no-compile --no-cache-dir "
    "--disable-pip-version-check --no-input --target /tmp/deps "
    "-r /packages/requirements.txt"
)
# Status 125 is outside the accepted probe range, so a package failure can never
# pass as the expected regression failure.
FAILED = 125
MISMATCH = "THESE PACKAGES DO NOT MATCH THE HASHES"
# Forwarded so the feed wrapper can reach its own session and proxy; nothing
# else from the worker environment, including GitHub tokens, reaches pip.
FORWARDED = ("HOME", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "NO_PROXY")


class PackageHold(Exception):
    """Stop repair with one of the package hold codes and a fixed detail."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def blob_sha(text: str) -> str:
    """The Git blob identity of a text file, matching the reviewed source."""
    data = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def parse_setting(value: Any) -> dict[str, str]:
    """Validate the optional per-repository packages setting."""
    if not isinstance(value, dict) or set(value) != {"format", "lock", "python"}:
        raise ValueError("repair packages needs format, lock, and python")
    if value["format"] != FORMAT:
        raise ValueError(f"repair packages format must be {FORMAT}")
    lock = value["lock"]
    if not isinstance(lock, str) or not LOCK.fullmatch(lock) or ".." in lock.split("/"):
        raise ValueError("repair packages lock must be a relative .txt path")
    if not isinstance(value["python"], str) or not PYTHON.fullmatch(value["python"]):
        raise ValueError("repair packages python must be a 3.x version such as 3.12")
    return {"format": FORMAT, "lock": lock, "python": value["python"]}


def parse_lock(text: str) -> list[dict[str, Any]]:
    """Accept only exact `name==version --hash=sha256:...` requirement lines."""
    logical = re.sub(r"\\\r?\n", " ", text)
    requirements: dict[str, dict[str, Any]] = {}
    for number, raw in enumerate(logical.splitlines(), 1):
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        name, *options = line.split()
        found = REQUIREMENT.fullmatch(name)
        hashes = [HASH.fullmatch(option) for option in options]
        if found is None or not hashes or not all(hashes):
            raise PackageHold(
                "packages_rejected",
                f"lock line {number} is not an exact hash-pinned requirement",
            )
        if len(hashes) > MAX_HASHES or normalize(found[1]) in requirements:
            raise PackageHold(
                "packages_rejected",
                f"lock line {number} has too many or repeated entries",
            )
        requirements[normalize(found[1])] = {
            "name": normalize(found[1]),
            "version": found[2],
            "hashes": sorted({item[1] for item in hashes}),
        }
    if not 1 <= len(requirements) <= MAX_REQUIREMENTS:
        raise PackageHold(
            "packages_rejected", f"lock must pin 1-{MAX_REQUIREMENTS} requirements"
        )
    return sorted(requirements.values(), key=lambda item: item["name"])


def check_updates(
    requirements: list[dict[str, Any]], dependencies: list[dict[str, Any]]
) -> None:
    """Every reviewed update must be a Python package pinned at its new version."""
    pinned = {item["name"]: item["version"] for item in requirements}
    if not dependencies:
        raise PackageHold("packages_unsupported", "no reviewed update to pin")
    for dependency in dependencies:
        name = normalize(str(dependency.get("name", "")))
        if dependency.get("ecosystem") != "pip" or pinned.get(name) != dependency.get(
            "new_version"
        ):
            raise PackageHold(
                "packages_unsupported",
                "a reviewed update is not pinned at its new version in the lock",
            )


def requirements_text(requirements: list[dict[str, Any]]) -> str:
    return "".join(
        f"{item['name']}=={item['version']}"
        + "".join(f" --hash=sha256:{digest}" for digest in item["hashes"])
        + "\n"
        for item in requirements
    )


def directory_size(path: Path) -> int:
    total = 0
    for directory, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                pass
    return total


class Downloader:
    """Download hash-pinned wheels through the managed feed wrapper only.

    pip runs with --only-binary, --no-deps, and an `any` platform target, so it
    resolves nothing and builds nothing; it only fetches and hash-checks files.
    """

    def __init__(
        self,
        prefix: tuple[str, ...] = ("gh", "cfs", "--"),
        pip: str = "pip",
        index: str = FEED,
        path: str = TOOL_PATH,
        timeout: int = TIMEOUT,
        limit: int | None = None,
    ):
        self.prefix, self.pip, self.index, self.path = prefix, pip, index, path
        self.timeout, self.limit = timeout, limit

    def tools(self) -> list[str] | None:
        found = [
            shutil.which(item, path=self.path) for item in (self.prefix[0], self.pip)
        ]
        return None if None in found else [str(item) for item in found]

    def __call__(
        self,
        requirements: str,
        destination: Path,
        target: tuple[str, ...],
        deadline: float,
        limit: int,
    ) -> None:
        """Fetch one group of files that share the fixed pip target arguments."""
        tools = self.tools()
        if tools is None:
            raise PackageHold(
                "packages_unavailable", "the package download tools are missing"
            )
        root = destination.parent
        work = Path(tempfile.mkdtemp(dir=root, prefix="call-"))
        (work / "tmp").mkdir(mode=0o700)
        (work / "requirements.txt").write_text(requirements)
        environment = {key: os.environ[key] for key in FORWARDED if key in os.environ}
        environment.update(
            PATH=self.path,
            TMPDIR=str(work / "tmp"),
            PIP_CONFIG_FILE=os.devnull,
            PIP_NO_INPUT="1",
        )
        command = [
            tools[0],
            *self.prefix[1:],
            tools[1],
            "download",
            *("--index-url", self.index, "--only-binary=:all:", "--no-deps"),
            *("--require-hashes", "--no-input", "--disable-pip-version-check"),
            *("--no-cache-dir", "--progress-bar", "off", *target),
            *("--dest", str(destination), "-r", str(work / "requirements.txt")),
        ]
        deadline = min(deadline, time.monotonic() + self.timeout)
        limit = min(limit, self.limit or limit)
        log = work / "download.log"
        with log.open("wb") as output:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=environment,
                cwd=work,
                start_new_session=True,
            )
            stopped = None
            while process.poll() is None:
                if directory_size(root) > limit + MAX_METADATA_BYTES:
                    stopped = "the package download exceeded its size limit"
                elif time.monotonic() > deadline:
                    stopped = "the package download timed out"
                if stopped:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    raise PackageHold("packages_unavailable", stopped)
                time.sleep(0.2)
        if process.returncode != 0:
            with log.open("rb") as handle:
                text = handle.read(MAX_METADATA_BYTES).decode(errors="replace")
            if MISMATCH in text:
                raise PackageHold(
                    "packages_rejected",
                    "a downloaded file did not match the lock hashes",
                )
            raise PackageHold(
                "packages_unavailable",
                f"the package download failed with exit status {process.returncode}",
            )


def _member(archive: zipfile.ZipFile, name: str) -> str:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise PackageHold(
            "packages_rejected", "a wheel lacks required metadata"
        ) from exc
    if info.file_size > MAX_METADATA_BYTES:
        raise PackageHold("packages_rejected", "wheel metadata is too large")
    with archive.open(info) as handle:
        return handle.read(MAX_METADATA_BYTES + 1)[:MAX_METADATA_BYTES].decode(
            errors="replace"
        )


def _fields(text: str, key: str) -> list[str]:
    header = text.split("\n\n", 1)[0]
    return [
        line.split(":", 1)[1].strip()
        for line in header.splitlines()
        if line.split(":", 1)[0].strip().lower() == key.lower()
    ]


def inspect_wheel(
    filename: str,
    data: bytes,
    requirement: dict[str, Any],
    members: int = MAX_MEMBERS,
) -> None:
    """Verify name, version, hash, tags, and metadata without extraction.

    A requirement that names its exact `file` and `tags` came from a uv lock
    and may be a platform wheel; any other must be a pure universal wheel.
    """
    exact = "file" in requirement
    found = WHEEL.fullmatch(filename)
    if exact:
        found = re.fullmatch(rf"([A-Za-z0-9_.]+)-({VERSION})-.+\.whl", filename)
        found = found if filename == requirement["file"] else None
    if (
        found is None
        or normalize(found[1]) != requirement["name"]
        or found[2] != requirement["version"]
    ):
        raise PackageHold(
            "packages_rejected", "a downloaded file is not the expected wheel"
        )
    if hashlib.sha256(data).hexdigest() not in requirement["hashes"] or (
        exact and len(data) != requirement["size"]
    ):
        raise PackageHold("packages_rejected", "a wheel does not match the lock hashes")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if (
                len(infos) > members
                or sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES
                or any(
                    info.filename.startswith("/")
                    or "\\" in info.filename
                    or ".." in info.filename.split("/")
                    for info in infos
                )
            ):
                raise PackageHold(
                    "packages_rejected", "a wheel has unsafe or oversized members"
                )
            info = f"{found[1]}-{found[2]}.dist-info"
            wheel = _member(archive, f"{info}/WHEEL")
            metadata = _member(archive, f"{info}/METADATA")
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise PackageHold("packages_rejected", "a wheel archive is unreadable") from exc
    tags = _fields(wheel, "Tag")
    if exact:
        allowed = sorted(tags) == requirement["tags"] and _fields(
            wheel, "Root-Is-Purelib"
        ) in (["true"], ["false"])
    else:
        allowed = (
            _fields(wheel, "Root-Is-Purelib") == ["true"]
            and bool(tags)
            and all(tag in {"py3-none-any", "py2-none-any"} for tag in tags)
        )
    if (
        not allowed
        or [normalize(name) for name in _fields(metadata, "Name")]
        != [requirement["name"]]
        or _fields(metadata, "Version") != [requirement["version"]]
    ):
        raise PackageHold(
            "packages_rejected", "wheel metadata does not match the expected wheel"
        )


def verify_script(requirements: list[dict[str, Any]]) -> str:
    """Return the in-container check that each pinned version loads from /deps."""
    expected = {item["name"]: item["version"] for item in requirements}
    # The container's fixed PYTHONPATH names the install target; -I keeps it off
    # sys.path, so it is added here explicitly and must win for every package.
    return f"""import importlib.metadata, os, sys
target = os.path.realpath(os.environ["PYTHONPATH"])
sys.path.insert(0, target)
expected = {json.dumps(expected, sort_keys=True)}
for name, version in expected.items():
    try:
        found = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        found = None
    where = found and os.path.realpath(str(found.locate_file("")))
    if found is None or found.version != version or where != target:
        sys.exit("package " + name + " did not load from the verified bundle")
"""


def prelude(python: str) -> str:
    """Shell lines that install and verify the bundle before a container command.

    `python` is a validated 3.x or 3.x.y version, so it is safe to embed.
    """
    return (
        "python3 -c 'import platform, sys; "
        f'sys.exit(not (platform.python_version() + ".").startswith("{python}."))\''
        f" || exit {FAILED}\n"
        f"{INSTALL} >/tmp/pip.log 2>&1 || {{ tail -c 3000 /tmp/pip.log; exit {FAILED}; }}\n"
        f"python3 -I {ROOT}/verify.py || exit {FAILED}\n"
    )


def build(
    setting: dict[str, str],
    lock_blob: str,
    requirements: list[dict[str, Any]],
    downloader: Any,
) -> dict[str, Any]:
    """Bundle a hash-pinned requirements lock of pure universal wheels."""
    binding = {
        "format": setting["format"],
        "lock": setting["lock"],
        "lock_blob": lock_blob,
        "python": setting["python"],
    }
    target = (*PURE, "--python-version", setting["python"])
    pinned = [{**item, "target": target} for item in requirements]
    limits = {
        "wheel": MAX_WHEEL_BYTES,
        "total": MAX_TOTAL_BYTES,
        "members": MAX_MEMBERS,
        "seconds": TIMEOUT,
    }
    return assemble(pinned, downloader, binding, "", limits)


def assemble(
    requirements: list[dict[str, Any]],
    downloader: Any,
    binding: dict[str, Any],
    check: str,
    limits: dict[str, int],
) -> dict[str, Any]:
    """Download and verify the complete bundle in a fresh private directory.

    Requirements that share pip target arguments are fetched together; `check`
    is an extra in-container prelude to the per-package version proof.
    """
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for item in requirements:
        groups.setdefault(tuple(item["target"]), []).append(item)
    text = requirements_text(requirements)
    deadline = time.monotonic() + limits["seconds"]
    with tempfile.TemporaryDirectory(prefix="dependabot-wheels-") as raw:
        work = Path(raw)
        work.chmod(0o700)
        destination = work / "wheels"
        destination.mkdir(mode=0o700)
        for target, members in sorted(groups.items()):
            downloader(
                requirements_text(members),
                destination,
                target,
                deadline,
                limits["total"],
            )
        entries = list(destination.iterdir())
        if len(entries) != len(requirements) or any(
            not entry.is_file() or entry.is_symlink() for entry in entries
        ):
            raise PackageHold(
                "packages_rejected", "the download does not match the lock one to one"
            )
        by_name = {}
        for entry in entries:
            found = re.fullmatch(rf"([A-Za-z0-9_.]+)-{VERSION}-.+\.whl", entry.name)
            if found is None or entry.stat().st_size > limits["wheel"]:
                raise PackageHold(
                    "packages_rejected", "a downloaded file is not an allowed wheel"
                )
            by_name[normalize(found[1])] = entry
        if set(by_name) != {item["name"] for item in requirements}:
            raise PackageHold(
                "packages_rejected", "the download does not match the lock one to one"
            )
        files, total = [], 0
        for requirement in requirements:
            entry = by_name[requirement["name"]]
            data = entry.read_bytes()
            total += len(data)
            if total > limits["total"]:
                raise PackageHold(
                    "packages_rejected", "the bundle exceeds its size limit"
                )
            inspect_wheel(entry.name, data, requirement, limits["members"])
            files.append((entry.name, data))
    verify = check + verify_script(requirements)
    manifest = {
        **binding,
        "feed": FEED,
        "requirements_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "verify_sha256": hashlib.sha256(verify.encode()).hexdigest(),
        "install": INSTALL,
        "target": TARGET,
        "wheels": [
            {
                "file": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
            for name, data in files
        ],
    }
    digest = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "manifest": manifest,
        "digest": digest,
        "files": [
            *(("wheels/" + name, data) for name, data in files),
            ("requirements.txt", text.encode()),
            ("verify.py", verify.encode()),
        ],
    }
