"""Fast-forward a clean dotfiles checkout and add missing agent skill links."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import runpy
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Iterator, Optional

RUNTIME_DIRECTORY = Path(__file__).resolve().parent
NOTIFICATION_GROUP = "dotfiles-sync-attention"
ROUTER_TIMEOUT_SECONDS = 90
ENV_LAUNCH_FAILURES = (126, 127)
# macOS starts the line with "env: " and GNU with "/usr/bin/env: ".
ENV_ERROR = re.compile(rb"(\S*/)?env: ")
# A run that starts just after a restart can fail to fetch, so wait before giving up.
FETCH_RETRY_DELAYS_SECONDS = (15, 45)


class SyncError(RuntimeError):
    """An update or link check could not complete safely."""


class CommandFailed(SyncError):
    """A command ran to completion and reported failure."""


class CheckoutNotReady(SyncError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def skill_metadata_errors(manifests: dict, repository: Path) -> dict:
    # The scheduled copy loads only its approved sibling, never a checkout package.
    helper = runpy.run_path(str(RUNTIME_DIRECTORY / "skill_metadata.py"))
    return helper["skill_metadata_errors"](manifests, wrapper_path=repository / "bin/pi-treehouse")


def never_started(status: int, errors: bytes) -> bool:
    """Whether env stopped a finished router call before the router ran and sent anything.

    env exits 126 or 127 when it can't run the router's interpreter, and its own error is then the first output.
    The exit alone is no proof. The router passes on the notifier's status, and gives 127 when the notifier times
    out, so it can exit the same way after it showed or queued the alert. A notifier that env can't run looks like
    a router that never ran, but the direct alert uses the same notifier, so it can't show a second alert.
    """
    return status in ENV_LAUNCH_FAILURES and ENV_ERROR.match(errors) is not None


def notify_attention(repository: Path, message: str, notifier: Path, home: Path, reason: str) -> bool:
    title = "Dotfiles sync needs attention"
    # The router sits under the --home the job was given, so a test home never reaches the real one.
    router = home.expanduser() / ".local/bin/job-alert"
    url = ""
    # A checkout that is gone, or cannot be looked up, may be the failure itself, so the alert goes out without a link.
    with contextlib.suppress(OSError):
        checkout = repository.expanduser().resolve()
        if checkout.is_dir():
            url = checkout.as_uri()
    text = f"{message} Click to open the checkout." if url else message
    native = [str(notifier), "-title", title, "-message", text, "-group", NOTIFICATION_GROUP,
              *(["-open", url] if url else []), "-sound", "default"]
    attempts = []
    # Path.is_file raises for an unreadable folder before Python 3.14; os.path.isfile never does.
    if os.path.isfile(router):
        # The date keeps a skip on a later day from being dropped as a repeat: the inbox records a request id once.
        alert_id = f"{reason}-{dt.date.today().isoformat()}"
        attempts.append(([str(router), "--source", "dotfiles-sync", "--id", alert_id, "--kind", "failure",
                          "--title", title, "--message", text, "--url", url, "--", *native], ROUTER_TIMEOUT_SECONDS))
    attempts.append((native, 10))
    for command, timeout in attempts:
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False)
        except OSError:
            continue
        except subprocess.SubprocessError:
            return False
        if command is native or not never_started(result.returncode, result.stderr):
            return result.returncode == 0
    return False


def install_runtime(repository: Path, home: Path, branch: str, *, runtime_root: Optional[Path] = None) -> dict:
    repository = repository.expanduser().resolve(strict=True)
    home = home.expanduser().resolve(strict=True)
    head = require_clean_branch(repository, branch)
    root = (runtime_root or home / "Library/Application Support/dotfiles-sync/runtime").expanduser().resolve()
    if root == repository or repository in root.parents:
        raise SyncError("trusted runtime must be outside the mutable checkout")
    current = root / "current"
    if current.exists() and not current.is_symlink():
        raise SyncError("runtime current path is user-owned; it was preserved")
    contents = {}
    for name in ("dotfiles_sync.py", "skill_metadata.py"):
        try:
            contents[name] = subprocess.check_output(
                ["git", "show", f"{head}:scripts/{name}"], cwd=repository,
                stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise SyncError("could not read approved runtime files from Git") from error
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    version = root / head
    if not version.exists():
        stage = Path(tempfile.mkdtemp(prefix=".runtime-", dir=root))
        try:
            for name, content in contents.items():
                path = stage / name
                path.write_bytes(content)
                path.chmod(0o600)
            stage.rename(version)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    if version.is_symlink() or not version.is_dir():
        raise SyncError("runtime version path is not a trusted directory")
    for name, content in contents.items():
        path = version / name
        if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
            raise SyncError("existing runtime version differs from the approved Git files")
    temporary = root / (".current-" + uuid.uuid4().hex)
    temporary.symlink_to(version, target_is_directory=True)
    try:
        if current.exists() and not current.is_symlink():
            raise SyncError("runtime current path changed; it was preserved")
        temporary.replace(current)
    finally:
        temporary.unlink(missing_ok=True)
    return {"status": "runtime_installed", "head": head, "runtime": str(current)}


def run_command(command: list[str], repository: Path, *, timeout: float = 120) -> str:
    environment = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    with subprocess.Popen(
        command, cwd=repository, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    ) as process:
        communication_complete = False
        try:
            output, _ = process.communicate(timeout=timeout)
            communication_complete = True
        except subprocess.TimeoutExpired as error:
            raise SyncError(f"{Path(command[0]).name} {command[1]} timed out; inspect the checkout before retrying") from error
        finally:
            if not communication_complete:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        if process.returncode:
            raise CommandFailed(f"{Path(command[0]).name} {command[1]} failed (exit {process.returncode})")
    return output


def git(repository: Path, *arguments: str) -> str:
    return run_command(["git", *arguments], repository).strip()


def fetch_branch(repository: Path, branch: str, remote_ref: str) -> None:
    for delay in (*FETCH_RETRY_DELAYS_SECONDS, None):
        try:
            git(repository, "fetch", "--no-recurse-submodules", "origin", f"refs/heads/{branch}:{remote_ref}")
            return
        except CommandFailed:
            if delay is None:
                raise
            time.sleep(delay)


def require_clean_branch(repository: Path, branch: str) -> str:
    root = Path(git(repository, "rev-parse", "--show-toplevel")).resolve()
    if root != repository:
        raise SyncError("repository must be the checkout root")
    current = git(repository, "branch", "--show-current") or "detached HEAD"
    if current != branch:
        raise CheckoutNotReady("wrong_branch", f"expected branch {branch}; checkout remains on {current}")
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "index.lock"):
        path = Path(git(repository, "rev-parse", "--git-path", marker))
        if not path.is_absolute():
            path = repository / path
        if path.exists():
            raise CheckoutNotReady("git_operation", f"Git operation is in progress ({marker}); update skipped")
    if git(repository, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"):
        raise CheckoutNotReady("dirty_checkout", "working tree is not clean; update skipped and local work preserved")
    return git(repository, "rev-parse", "HEAD")


def link_state(source: Path, target: Path) -> str:
    if target.is_symlink():
        try:
            return "ok" if target.resolve(strict=True) == source.resolve(strict=True) else "conflict"
        except (OSError, RuntimeError):
            return "conflict"
    return "conflict" if target.exists() else "missing"


def installed_by_own_installer(home: Path, name: str) -> bool:
    """Report whether a skill's Copilot entry has the layout that its own installer writes."""
    entry = home / ".copilot/skills" / name
    try:
        if name == "triage-dependabot":
            if not entry.is_symlink():
                return False
            resolved = entry.resolve(strict=True)
            releases = (home / ".local/share/dependabot-automerge/releases").resolve(strict=True)
            commit = resolved.relative_to(releases).parts[0]
            if not re.fullmatch(r"[0-9a-f]{40}", commit) or resolved != releases / commit / ".copilot/skills" / name:
                return False
            manifest = json.loads((releases / commit / "INSTALL.json").read_text(encoding="utf-8"))
            return isinstance(manifest, dict) and manifest.get("source_commit") == commit
        if name == "subagent-monitor":
            skill = entry / "SKILL.md"
            return (not entry.is_symlink() and not skill.is_symlink()
                    and "<!-- Managed by pi-subagent-monitor. -->" in skill.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError, IndexError):
        return False
    return False


def installed_skill_state(installed: Path, target: Path) -> str:
    if not target.is_symlink() and not target.exists():
        return "missing"
    try:
        same = (target / "SKILL.md").resolve(strict=True) == (installed / "SKILL.md").resolve(strict=True)
    except (OSError, RuntimeError):
        return "conflict"
    return "managed" if same else "conflict"


def synchronize(
    repository: Path, home: Path, branch: str, *, check: bool = False,
    pi_agent_dir: Optional[Path] = None,
) -> dict:
    repository = repository.expanduser().resolve(strict=True)
    home = home.expanduser().resolve(strict=True)
    agent_dir = pi_agent_dir or Path(os.environ.get("PI_CODING_AGENT_DIR") or str(home / ".pi/agent"))
    agent_dir = agent_dir.expanduser()
    if not agent_dir.is_absolute():
        raise SyncError("Pi agent directory must be absolute")
    before = require_clean_branch(repository, branch)
    if not check:
        remote_ref = f"refs/remotes/origin/{branch}"
        fetch_branch(repository, branch, remote_ref)
        require_clean_branch(repository, branch)
        # FETCH_HEAD can be replaced by an unrelated fetch between these commands.
        git(repository, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", remote_ref)
        require_clean_branch(repository, branch)
    manifests = {}
    tracked_paths = git(repository, "ls-files", "-z", "--", ".copilot/skills", ".github/copilot-instructions.md").split("\0")
    for tracked in tracked_paths:
        relative = Path(tracked)
        if len(relative.parts) == 4 and relative.parts[-1] == "SKILL.md":
            manifests[repository / relative] = relative.parts[2]
    if not manifests:
        raise SyncError("no tracked skill manifests were found")
    errors = skill_metadata_errors(manifests, repository)
    invalid = {path: messages for path, messages in errors.items() if messages}
    if invalid:
        names = sorted(manifests[Path(path)] for path in invalid)
        raise SyncError("invalid skill metadata; no new links created: " + ", ".join(names))
    instructions = repository / ".github/copilot-instructions.md"
    if ".github/copilot-instructions.md" not in tracked_paths or not instructions.is_file():
        raise SyncError("global instruction source is missing")
    links = []
    states = []
    for path, name in sorted(manifests.items()):
        # Another installer owns these entries; a checkout link would replace a pinned or installed copy.
        installed = home / ".copilot/skills" / name if installed_by_own_installer(home, name) else None
        for root in (".copilot/skills", ".agents/skills"):
            target = home / root / name
            if installed:
                states.append((installed, target, installed_skill_state(installed, target)))
            else:
                links.append((path.parent, target))
    links.extend([
        (instructions, home / ".copilot/copilot-instructions.md"),
        (instructions, agent_dir / "AGENTS.md"),
    ])
    states.extend((source, target, link_state(source, target)) for source, target in links)
    conflicts = [str(target) for _, target, state in states if state == "conflict"]
    if conflicts:
        raise SyncError("existing destinations were preserved; resolve link conflicts: " + ", ".join(conflicts))
    missing = [(source, target) for source, target, state in states if state == "missing"]
    created = []
    if not check:
        for source, target in missing:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                target.symlink_to(source, target_is_directory=source.is_dir())
            except FileExistsError:
                if link_state(source, target) != "ok":
                    raise SyncError(f"destination appeared during linking and was preserved: {target}")
            else:
                created.append(str(target))
    return {
        "status": "attention_required" if check and missing else "ok",
        "remote_checked": not check,
        "head_before": before,
        "head_after": git(repository, "rev-parse", "HEAD"),
        "skills": len(manifests),
        "missing": [str(target) for _, target in missing] if check else [],
        "created": created,
        "managed": [str(target) for _, target, state in states if state == "managed"],
    }


@contextlib.contextmanager
def run_lock(home: Path) -> Iterator[bool]:
    directory = home / "Library/Caches"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "dotfiles-sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--pi-agent-dir", type=Path)
    parser.add_argument("--notifier", type=Path, default=Path("/opt/homebrew/bin/terminal-notifier"))
    parser.add_argument("--install-runtime", action="store_true", help="install an approved Git snapshot outside the checkout")
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--check", action="store_true", help="inspect local state without updating Git or creating links")
    args = parser.parse_args(argv)
    updates_checkout = not args.check and not args.install_runtime
    code = 0
    try:
        if args.check and args.install_runtime:
            raise SyncError("check and install-runtime cannot be combined")
        if args.check:
            result = synchronize(args.repository, args.home, args.branch, check=True, pi_agent_dir=args.pi_agent_dir)
        else:
            with run_lock(args.home.expanduser()) as acquired:
                if not acquired and args.install_runtime:
                    raise SyncError("another sync is running, so the runner was not installed; try again when that sync finishes")
                if not acquired:
                    result = {"status": "already_running"}
                elif args.install_runtime:
                    result = install_runtime(args.repository, args.home, args.branch, runtime_root=args.runtime_root)
                else:
                    result = synchronize(args.repository, args.home, args.branch, pi_agent_dir=args.pi_agent_dir)
        if result["status"] == "attention_required":
            code = 2
    except CheckoutNotReady as error:
        sent = False
        if updates_checkout:
            sent = notify_attention(args.repository, str(error), args.notifier, args.home, error.reason)
        result = {"status": "skipped", "reason": error.reason, "message": str(error), "notification_sent": sent}
        code = 0 if sent else 1
    except (OSError, ValueError, SyncError) as error:
        sent = False
        if updates_checkout:
            # The digest keeps a second, different failure on one day from being dropped as a repeat.
            reason = "error-" + hashlib.sha256(os.fsencode(str(error))).hexdigest()[:8]
            # terminal-notifier drops text that starts with "[", as "[Errno 2]" does, so other words come first.
            text = f"The sync failed: {error}."
            sent = notify_attention(args.repository, text, args.notifier, args.home, reason)
        result = {"status": "error", "error": str(error), "notification_sent": sent}
        code = 1
    result["timestamp"] = dt.datetime.now(dt.timezone.utc).isoformat()
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
