"""Install a fixed Dependabot runtime and skill routing without enabling actions."""

import argparse
import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import shlex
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
)
MARKER = "# Managed Dependabot launcher"


def runtime_files(root):
    tracked = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "HEAD", "scripts/"], cwd=root, text=True
    ).splitlines()
    modules = [
        path
        for path in tracked
        if re.fullmatch(r"scripts/(?:dependabot|dependency)_[a-z0-9_]+\.py", path)
    ]
    return tuple(dict.fromkeys((*FILES, *modules)))


def atomic_text(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as output:
        temporary = Path(output.name)
        output.write(text)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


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
                and path.name in {"python", "python3", "python3.13"}
                and target == Path("/opt/homebrew/bin/python3").resolve()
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


def prepare_runtime(runtime):
    dependencies = runtime / ".dependabot-runtime"
    if not dependencies.exists():
        subprocess.run(
            [str(runtime / "bin/triage-dependabot"), "--prepare-runtime"],
            env={**os.environ, "UV_LINK_MODE": "copy"},
            check=True,
        )
    python = dependencies / "python/bin/python"
    cli = dependencies / "node/node_modules/.bin/gh-axi"
    if not python.is_file() or not cli.is_file():
        raise RuntimeError(
            "The prepared runtime is incomplete; inspect it before reuse."
        )
    subprocess.run(
        [
            str(python),
            "-c",
            "from importlib.metadata import version; assert version('PyYAML') == '6.0.3'; assert version('ruamel.yaml') == '0.18.16'",
        ],
        check=True,
    )
    version = subprocess.check_output([str(cli), "--version"], text=True).strip()
    if version != "0.1.35":
        raise RuntimeError(
            "The prepared GitHub CLI version does not match the pinned version."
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


def install(root):
    root = root.resolve()
    home = Path.home()
    base = home / ".local/share/dependabot-automerge"
    config = yaml.safe_load(
        (home / ".config/dependabot-automerge/config.yml").read_text()
    )
    if not isinstance(config, dict) or config.get("enabled") is not False:
        raise RuntimeError("Pause automation in the private config before installing.")
    service = f"gui/{os.getuid()}/com.zkoppert.triage-dependabot"
    running = subprocess.run(
        ["launchctl", "print", service], capture_output=True, text=True, check=False
    )
    if running.returncode == 0 or "Could not find service" not in running.stderr:
        raise RuntimeError("The LaunchAgent must be unloaded before installation.")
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
    cli_version = subprocess.check_output(
        ["/opt/homebrew/bin/copilot", "--version"], text=True
    ).strip()
    subprocess.run(
        [
            sys.executable,
            str(root / "scripts/test_dependency_review.py"),
            "--integration",
        ],
        cwd=root,
        check=True,
    )
    if (
        subprocess.check_output(
            ["/opt/homebrew/bin/copilot", "--version"], text=True
        ).strip()
        != cli_version
    ):
        raise RuntimeError(
            "Copilot changed during live isolation validation; retry before installing."
        )
    runtime = base / "releases" / revision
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
    template = plistlib.loads(
        (runtime / "LaunchAgents/com.zkoppert.triage-dependabot.plist").read_bytes()
    )
    template["ProgramArguments"] = [str(runtime / "bin/triage-dependabot")]
    template["RunAtLoad"] = False
    atomic_text(agent, plistlib.dumps(template).decode())
    atomic_text(
        launcher,
        f'#!/bin/sh\n{MARKER}\nexec {shlex.quote(str(runtime / "bin/triage-dependabot"))} "$@"\n',
        mode=0o700,
    )
    skill.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=skill.parent) as directory:
        replacement = Path(directory) / "triage-dependabot"
        replacement.symlink_to(
            runtime / ".copilot/skills/triage-dependabot", target_is_directory=True
        )
        os.replace(replacement, skill)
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
    parser.add_argument("source", type=Path)
    install(parser.parse_args().source)
