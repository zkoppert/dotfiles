#!/usr/bin/env python3
"""Defer PR alerts only while a live agent explicitly owns the work."""

import argparse
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path.home() / ".local/state/agent-pr-notifications"
NATIVE = "/opt/homebrew/bin/terminal-notifier"
DEFER = 75
MAX_AGE = 180
LOOKUP_BUDGET = 5
NOTIFIER_LOOKUP_BUDGET = 2
HEALTH_GROUP = 'agent-pr-notifications-health'
WARNING = "Agent activity check failed. PR notifications remain enabled."
LOGGER = logging.getLogger("agent-pr-notifications")


def canonical_pr(url):
    match = re.fullmatch(r"https://(?:github\.com/([\w.-]+/[\w.-]+)/pull|api\.github\.com/repos/([\w.-]+/[\w.-]+)/pulls)/([1-9][0-9]*)(?:[/?#].*)?", url)
    return f"https://github.com/{(match[1] or match[2]).lower()}/pull/{match[3]}" if match else None


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def identity(pid, *, timeout=2):
    if type(pid) is not int or pid <= 0:
        raise ValueError("Invalid agent PID")
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "stat=,lstart="],
                            check=False, capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, "LC_ALL": "C"})
    if result.returncode == 1:
        return None
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("Agent process lookup failed")
    state, started = result.stdout.strip().split(None, 1)
    return None if state.startswith("Z") else started


def record_path(root, session):
    return root / "claims" / (hashlib.sha256(session.encode()).hexdigest() + ".json")


def update(root, session, pid, action, url=None, state="active"):
    if not Path(session).is_absolute():
        raise ValueError("Use an absolute session path")
    started = identity(pid)
    if started is None:
        raise ValueError("Agent process is not running")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "write.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = record_path(root, session)
        previous = json.loads(path.read_text()) if path.exists() else {}
        prs = previous.get("prs", []) if previous.get("started") == started and previous.get("pid") == pid else []
        if action in {"claim", "release"}:
            pr = canonical_pr(url)
            if pr is None:
                raise ValueError("Use a GitHub pull request URL")
            prs = sorted(set(prs) | {pr}) if action == "claim" else [item for item in prs if item != pr]
        if state == "idle":
            prs = []
        atomic_json(path, {"version": 1, "session": session, "pid": pid, "started": started,
                           "state": state, "prs": prs, "updated_at": time.time()})


def active_prs(root, *, now=None, budget=LOOKUP_BUDGET):
    now = time.time() if now is None else now
    directory = root / "claims"
    # A missing installation is not evidence that no agents own work.
    paths = list(directory.iterdir())
    active = set()
    deadline = time.monotonic() + budget
    processes = {}
    for path in paths:
        if time.monotonic() >= deadline:
            raise TimeoutError('Agent ownership lookup budget expired')
        if path.suffix != ".json":
            continue
        record = json.loads(path.read_text())
        if (record.get("version") != 1 or record.get("state") not in {"active", "idle"}
                or not isinstance(record.get("prs"), list)
                or any(not isinstance(pr, str) or canonical_pr(pr) != pr for pr in record["prs"])):
            raise ValueError(f"Invalid ownership record: {path.name}")
        if record["state"] == "idle" or not record["prs"]:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Agent process lookup budget expired")
        pid = record.get('pid')
        if type(pid) is not int or pid <= 0:
            raise ValueError('Invalid agent PID')
        if pid not in processes:
            processes[pid] = identity(pid, timeout=remaining)
        started = processes[pid]
        if started is None or started != record.get("started"):
            continue
        stamp = record.get("updated_at")
        if (type(stamp) not in {int, float} or not math.isfinite(stamp)
                or not 0 <= now - stamp <= MAX_AGE):
            raise ValueError(f"Stale agent heartbeat: {path.name}")
        active.update(record["prs"])
    return active


def native(args, *, timeout=5):
    adapter = Path.home() / ".local/share/agent-pr-notifications/bin/terminal-notifier"
    for path in (Path(NATIVE), Path("/usr/local/bin/terminal-notifier")):
        if path.is_file() and os.access(path, os.X_OK) and path.resolve() != adapter.resolve():
            return subprocess.run([str(path), *args], check=False, timeout=timeout).returncode
    raise FileNotFoundError("Native terminal-notifier is unavailable in either Homebrew location")


def health(root, error):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "health.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / "health.json"
        previous = json.loads(path.read_text()) if path.exists() else {}
        checked = time.time()
        warned = previous.get('warned', False)
        last_error = error or previous.get('last_error') or previous.get('error', '')
        last_error_at = checked if error else previous.get('last_error_at', previous.get('checked_at'))
        cleanup_pending = previous.get('cleanup_pending', False)
        delivery_error = cleanup_error = ''
        if error and not warned:
            try:
                warned = native(["-title", "PR notification filter", "-message", WARNING,
                                 "-group", HEALTH_GROUP], timeout=1) == 0
            except (OSError, subprocess.SubprocessError) as failure:
                delivery_error = str(failure)
        if not error and (warned or cleanup_pending or previous.get('error')):
            try:
                cleanup_pending = native(['-remove', HEALTH_GROUP], timeout=1) != 0
            except (OSError, subprocess.SubprocessError) as failure:
                cleanup_pending = True
                cleanup_error = str(failure)
            if not cleanup_pending:
                warned = False
        atomic_json(path, {"error": error, "warned": warned, "checked_at": checked,
                           'last_error': last_error, 'last_error_at': last_error_at,
                           'cleanup_pending': cleanup_pending, 'cleanup_error': cleanup_error,
                           'delivery_error': delivery_error})


def check(root, url, *, report=True, budget=LOOKUP_BUDGET):
    pr = canonical_pr(url)
    if pr is None:
        return False
    try:
        owned = active_prs(root, budget=budget)
        if report:
            health(root, "")
        return pr in owned
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as error:
        LOGGER.error("Ownership lookup failed for %s: %s", pr, error)
        if report:
            try:
                health(root, str(error))
            except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError) as warning_error:
                LOGGER.error("Health warning failed: %s", warning_error)
                try:
                    native(["-title", "PR notification filter", "-message", WARNING,
                            "-group", "agent-pr-notifications-health"], timeout=1)
                except (OSError, subprocess.SubprocessError):
                    LOGGER.exception("Could not send ownership warning")
        return False


def install(home, *, backend_only=False):
    source = Path(__file__).resolve().parents[1]
    runtime = home / ".local/share/agent-pr-notifications"
    agent_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", str(home / ".pi/agent"))).expanduser()
    if not agent_dir.is_absolute():
        raise ValueError("PI_CODING_AGENT_DIR must be absolute")
    targets = {runtime / "agent_pr_notifications.py": Path(__file__)}
    if not backend_only:
        targets[agent_dir / "extensions/agent-pr-notifications.ts"] = source / ".pi/extensions/agent-pr-notifications.ts"
    for target, origin in targets.items():
        if target.exists() and "agent-pr-notifications" not in target.read_text():
            raise ValueError(f"Preserving unmanaged file: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(origin, target)
    wrapper = f"#!/bin/sh\n# Managed by agent-pr-notifications.\nexec {shlex.quote(sys.executable)} {shlex.quote(str(runtime / 'agent_pr_notifications.py'))} "
    for target, command in ((home / ".local/bin/agent-pr-notifications", ""),
                            (runtime / "bin/terminal-notifier", "notifier ")):
        if target.exists() and "Managed by agent-pr-notifications." not in target.read_text():
            raise ValueError(f"Preserving unmanaged file: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(wrapper + command + '"$@"\n')
        target.chmod(0o755)
    (home / ".local/state/agent-pr-notifications/claims").mkdir(parents=True, exist_ok=True, mode=0o700)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("claim", "release", "heartbeat"):
        command = commands.add_parser(action)
        command.add_argument("--session", required=True)
        command.add_argument("--pid", type=int, required=True)
        if action == "heartbeat":
            command.add_argument("--state", choices=["active", "idle"], required=True)
        else:
            command.add_argument("--pr-url", required=True)
    command = commands.add_parser("check")
    command.add_argument("url")
    command.add_argument("--dry-run", action="store_true")
    command = commands.add_parser("install")
    command.add_argument('--backend-only', action='store_true', help='Update the helper without replacing the Pi extension.')
    command = commands.add_parser("notifier")
    command.add_argument("args", nargs=argparse.REMAINDER)
    # terminal-notifier options belong to the native program, not argparse.
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["notifier"]:
        raw.insert(1, "--")
    args = parser.parse_args(raw)
    if args.action == "notifier" and args.args[:1] == ["--"]:
        args.args.pop(0)
    if args.action == "check":
        return DEFER if check(args.state_root, args.url, report=not args.dry_run) else 0
    if args.action == "install":
        install(Path.home(), backend_only=args.backend_only)
    elif args.action == "notifier":
        url = next((value for value in args.args if canonical_pr(value)), "")
        if "-list" not in args.args and "-remove" not in args.args and url and check(args.state_root, url, budget=NOTIFIER_LOOKUP_BUDGET):
            return DEFER
        return native(args.args)
    else:
        update(args.state_root, args.session, args.pid, args.action,
               getattr(args, "pr_url", None), getattr(args, "state", "active"))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
