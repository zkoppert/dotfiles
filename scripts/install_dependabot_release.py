"""Install a fixed Dependabot runtime and skill routing without enabling actions."""

import argparse
import ast
import contextlib
import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

FILES = (
    "bin/triage-dependabot",
    "scripts/dependabot_automerge.py",
    "scripts/dependency_review.py",
    "scripts/dependabot_alerts.py",
    "scripts/dependabot_api.py",
    "scripts/dependabot_scope.py",
    ".copilot/skills/triage-dependabot/triage_dependabot.py",
    ".copilot/skills/triage-dependabot/SKILL.md",
    ".copilot/skills/triage-dependabot/README.md",
    "docs/dependabot-automerge.md",
    "LaunchAgents/com.zkoppert.triage-dependabot.plist",
    # The repair lane opens these by path from its own release (TOOLS in
    # dependabot_strict.py), so no import leads to them.
    "bin/pr-marker",
    ".copilot/skills/test-quality/check.py",
    ".copilot/skills/record-demo/scaffold.py",
)
# The folders that the entry point puts on its import path.
MODULE_FOLDERS = ("scripts", ".copilot/skills/triage-dependabot")
MARKER = "# Managed Dependabot launcher"
PYTHON = Path("/opt/homebrew/bin/python3")
COPILOT = Path("/opt/homebrew/bin/copilot")
READ_VERSIONS = """import json, sys
from importlib.metadata import version
print(json.dumps({name: version(name) for name in sys.argv[1:]}))
"""


def imported_modules(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module.partition(".")[0]


def runtime_files(root):
    tracked = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=root, text=True
    ).splitlines()
    # The repair lane opens some of these modules by path, so an import scan
    # alone would miss them.
    modules = [
        path
        for path in tracked
        if re.fullmatch(r"scripts/(?:dependabot|dependency)_[a-z0-9_]+\.py", path)
    ]
    files = list(dict.fromkeys((*FILES, *modules)))
    # The list grows during the loop, so the imports of an added module count too.
    for path in files:
        if not path.endswith(".py"):
            continue
        source = subprocess.check_output(["git", "show", f"HEAD:{path}"], cwd=root)
        for name in imported_modules(source):
            for folder in MODULE_FOLDERS:
                module = f"{folder}/{name}.py"
                if module in tracked and module not in files:
                    files.append(module)
    return tuple(files)


def atomic_text(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as output:
        temporary = Path(output.name)
        output.write(text)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def switch_routes(writers):
    """Switch every route, or leave them all as they were.

    The new routes and copies of the old ones are written beside their
    destinations first. The switch and its undo are then only renames, so a full
    disk can't stop either one halfway.
    """
    with contextlib.ExitStack() as cleanup:
        folders = {}
        for route, write in writers.items():
            route.parent.mkdir(parents=True, exist_ok=True)
            folders[route] = folder = Path(
                cleanup.enter_context(tempfile.TemporaryDirectory(dir=route.parent))
            )
            write(folder / "new")
            if os.path.lexists(route):
                shutil.copy2(route, folder / "old", follow_symlinks=False)
        try:
            for route, folder in folders.items():
                os.replace(folder / "new", route)
        except BaseException:
            for route, folder in folders.items():
                if os.path.lexists(folder / "new"):
                    continue
                if os.path.lexists(folder / "old"):
                    os.replace(folder / "old", route)
                else:
                    route.unlink()
            raise


def seal_runtime(runtime):
    if runtime.is_symlink():
        raise RuntimeError("The release directory must not be a symlink.")
    runtime = runtime.resolve()
    dependencies = runtime / ".dependabot-runtime"
    if dependencies.is_symlink():
        raise RuntimeError("The dependency directory must not be a symlink.")
    paths = [*runtime.rglob("*"), runtime]
    for path in paths:
        if path.is_symlink():
            target = path.resolve()
            internal_dependency = path.is_relative_to(
                dependencies
            ) and target.is_relative_to(dependencies)
            python_interpreter = (
                path.parent == dependencies / "python/bin"
                and re.fullmatch(r"python(?:3(?:\.\d+)?)?", path.name)
                and target == PYTHON.resolve()
            )
            if not (internal_dependency or python_interpreter):
                raise RuntimeError(f"Unexpected symlink in runtime: {path}")
        elif path.is_file() and path.stat().st_nlink != 1:
            raise RuntimeError(f"Unexpected hard link in runtime: {path}")
    for path in paths:
        if path.is_symlink():
            continue
        path.chmod(path.stat().st_mode & ~0o222)
        if path.stat().st_mode & 0o222:
            raise RuntimeError(f"Runtime remains writable: {path}")


def runtime_python(runtime):
    return runtime / ".dependabot-runtime/python/bin/python"


def pinned_versions(runtime):
    wrapper = (runtime / "bin/triage-dependabot").read_text()
    packages = dict(re.findall(r"'([\w.-]+)==([\w.]+)'", wrapper))
    cli = re.search(r"'gh-axi@([\w.]+)'", wrapper)
    if not packages or cli is None:
        raise RuntimeError("The release does not pin its packages and GitHub CLI.")
    return packages, cli[1]


def prepare_runtime(runtime):
    dependencies = runtime / ".dependabot-runtime"
    if not dependencies.exists():
        subprocess.run(
            [str(runtime / "bin/triage-dependabot"), "--prepare-runtime"],
            env={**os.environ, "UV_LINK_MODE": "copy"},
            check=True,
        )
    python = runtime_python(runtime)
    cli = dependencies / "node/node_modules/.bin/gh-axi"
    if not python.is_file() or not cli.is_file():
        raise RuntimeError(
            "The prepared runtime is incomplete; inspect it before reuse."
        )
    packages, cli_version = pinned_versions(runtime)
    installed = json.loads(
        subprocess.check_output(
            [str(python), "-I", "-c", READ_VERSIONS, *packages], text=True
        )
    )
    if installed != packages:
        raise RuntimeError(
            f"The prepared packages {installed} do not match the pinned {packages}."
        )
    version = subprocess.check_output([str(cli), "--version"], text=True).strip()
    if version != cli_version:
        raise RuntimeError(
            "The prepared GitHub CLI version does not match the pinned version."
        )


def prove_start(runtime):
    result = subprocess.run(
        [str(runtime / "bin/triage-dependabot"), "--help"],
        # launchd gives the job only these. A caller's PYTHONPATH could supply a
        # module that the release lacks and hide the crash.
        env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"The staged release does not start; routing is unchanged.\n{result.stderr}"
        )


def preview_runtime(runtime):
    result = subprocess.run(
        [str(runtime / "bin/triage-dependabot"), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    if result.returncode != 0:
        raise RuntimeError("The release preview failed; routing is unchanged.")
    try:
        report = json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError(
            "The release preview did not return a valid report."
        ) from exc
    if (
        not isinstance(report, dict)
        or report.get("dry_run") is not True
        or report.get("scope_confirmed") is not True
        or report.get("errors") != []
        or not isinstance(report.get("repositories"), list)
        or report.get("completed_repositories") != report["repositories"]
    ):
        raise RuntimeError("The release preview is incomplete or unsuccessful.")
    return report


def require_paused(service):
    config = yaml.safe_load(
        (Path.home() / ".config/dependabot-automerge/config.yml").read_text()
    )
    if not isinstance(config, dict) or config.get("enabled") is not False:
        raise RuntimeError("Pause automation in the private config before installing.")
    running = subprocess.run(
        ["launchctl", "print", service], capture_output=True, text=True, check=False
    )
    if running.returncode == 0 or "Could not find service" not in running.stderr:
        raise RuntimeError("The LaunchAgent must be unloaded before installation.")


def stage(root, base):
    """Build the release of the committed source and prove that it starts."""
    if subprocess.check_output(
        ["git", "status", "--porcelain"], cwd=root, text=True
    ).strip():
        raise RuntimeError("Commit or preserve source changes before installing.")
    policy = json.loads(
        subprocess.check_output(["repo-guards", "show", "--json"], cwd=root, text=True)
    )
    if policy["profile"] != "relaxed":
        subprocess.run(["pr-marker", "check"], cwd=root, check=True)
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()
    files = runtime_files(root)
    runtime = base / "releases" / revision
    if not runtime.exists():
        runtime.mkdir(parents=True, mode=0o700)
        archive = subprocess.check_output(["git", "archive", "HEAD", *files], cwd=root)
        subprocess.run(["tar", "-x", "-C", str(runtime)], input=archive, check=True)
        hashes = {}
        for relative in files:
            data = (runtime / relative).read_bytes()
            if data != subprocess.check_output(
                ["git", "show", f"{revision}:{relative}"], cwd=root
            ):
                raise RuntimeError(
                    f"Export differs from the committed source: {relative}"
                )
            hashes[relative] = hashlib.sha256(data).hexdigest()
        manifest = {
            "source_commit": revision,
            "source_checkout": str(root),
            "installed_at": dt.datetime.now(dt.UTC).isoformat(),
            "sha256": hashes,
        }
        atomic_text(runtime / "INSTALL.json", json.dumps(manifest, indent=2) + "\n")
    manifest = json.loads((runtime / "INSTALL.json").read_text())
    if manifest["source_commit"] != revision:
        raise RuntimeError(
            "The runtime manifest identifies a different source revision."
        )
    if set(manifest["sha256"]) != set(files):
        raise RuntimeError(
            "The staged release has a different file list; inspect it before reuse."
        )
    for relative in files:
        data = (runtime / relative).read_bytes()
        if data != subprocess.check_output(
            ["git", "show", f"{revision}:{relative}"], cwd=root
        ):
            raise RuntimeError(
                f"Installed runtime differs from committed source: {relative}"
            )
        if hashlib.sha256(data).hexdigest() != manifest["sha256"][relative]:
            raise RuntimeError(f"Installed runtime hash mismatch: {relative}")
    prepare_runtime(runtime)
    seal_runtime(runtime)
    prove_start(runtime)
    return runtime, revision


def install(root, stage_only=False):
    root = root.resolve()
    home = Path.home()
    base = home / ".local/share/dependabot-automerge"
    runtime, revision = stage(root, base)
    print(f"Staged {runtime}. It starts.", flush=True)
    if stage_only:
        return
    skill = home / ".copilot/skills/triage-dependabot"
    launcher = home / ".local/bin/triage-dependabot"
    agent = home / "Library/LaunchAgents/com.zkoppert.triage-dependabot.plist"
    if skill.exists() and not skill.is_symlink():
        raise RuntimeError(
            "The existing skill is not a symlink; inspect it before replacement."
        )
    if launcher.is_symlink() or (
        launcher.exists() and MARKER not in launcher.read_text()
    ):
        raise RuntimeError(
            "An unmanaged launcher already exists; preserve it before installation."
        )
    service = f"gui/{os.getuid()}/com.zkoppert.triage-dependabot"
    require_paused(service)
    cli_version = subprocess.check_output(
        [str(COPILOT), "--version"], text=True
    ).strip()
    subprocess.run(
        [
            str(runtime_python(runtime)),
            str(root / "scripts/test_dependency_review.py"),
            "--integration",
        ],
        cwd=root,
        check=True,
    )
    if (
        subprocess.check_output([str(COPILOT), "--version"], text=True).strip()
        != cli_version
    ):
        raise RuntimeError(
            "Copilot changed during live isolation validation; retry before installing."
        )
    preview = preview_runtime(runtime)
    backup = (
        base
        / "installation-backups"
        / dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    )
    backup.mkdir(parents=True, mode=0o700)
    atomic_text(backup / "preview.json", json.dumps(preview, indent=2) + "\n")
    before = {"skill_target": os.readlink(skill) if skill.is_symlink() else None}
    if agent.exists():
        atomic_text(backup / "launchagent.plist", agent.read_text())
    if launcher.exists():
        atomic_text(backup / "launcher", launcher.read_text())
    atomic_text(backup / "routing.json", json.dumps(before, indent=2) + "\n")
    atomic_text(
        backup / "validation.json",
        json.dumps(
            {
                "source_commit": revision,
                "reviewer_cli_version": cli_version,
                "live_isolation_controls": "passed",
            },
            indent=2,
        )
        + "\n",
    )
    subprocess.run(["launchctl", "disable", service], check=True)
    entry_point = runtime / "bin/triage-dependabot"
    template = plistlib.loads(
        (runtime / "LaunchAgents/com.zkoppert.triage-dependabot.plist").read_bytes()
    )
    template["ProgramArguments"] = [str(entry_point)]
    template["RunAtLoad"] = False
    switch_routes(
        {
            agent: lambda new: atomic_text(new, plistlib.dumps(template).decode()),
            launcher: lambda new: atomic_text(
                new,
                f'#!/bin/sh\n{MARKER}\nexec {shlex.quote(str(entry_point))} "$@"\n',
                mode=0o700,
            ),
            skill: lambda new: new.symlink_to(
                runtime / ".copilot/skills/triage-dependabot", target_is_directory=True
            ),
        }
    )
    print(
        json.dumps(
            {
                "runtime": str(runtime),
                "launcher": str(launcher),
                "skill_target": str(skill.resolve()),
                "enabled": False,
                "backup": str(backup),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Clean checkout of the release")
    parser.add_argument(
        "--stage-only",
        action="store_true",
        help="Build the release and prove that it starts, then stop. "
        "The hourly job can stay on.",
    )
    args = parser.parse_args()
    install(args.source, args.stage_only)
