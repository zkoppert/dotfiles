#!/usr/bin/env python3
"""Defer PR alerts only while a live agent explicitly owns the work."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import plistlib
import re
import secrets
import shlex
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path.home() / ".local/state/agent-pr-notifications"
NATIVE = "/opt/homebrew/bin/terminal-notifier"
JOB_ALERT = Path.home() / ".local/bin/job-alert"
ENV_LAUNCH_FAILURES = (126, 127)
# macOS starts the line with "env: " and GNU with "/usr/bin/env: ".
ENV_ERROR = re.compile(r"(\S*/)?env: ")
DEFER = 75
MAX_AGE = 180
LOOKUP_BUDGET = 5
NOTIFIER_LOOKUP_BUDGET = 2
HEALTH_GROUP = 'agent-pr-notifications-health'
HEALTH_LABEL = 'com.zkoppert.agent-activity-health'
UNCONDITIONAL = object()
WARNING = "Agent activity check failed. PR notifications remain enabled."
RECOVERED = "Agent activity check recovered."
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
        if not prs:
            # Idle heartbeats still recreate a missing folder, so a deleted registry heals without a claim.
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # A record without claims is skipped by every scan; keeping one per past session made each scan slower.
            path.unlink(missing_ok=True)
            return
        atomic_json(path, {"version": 1, "session": session, "pid": pid, "started": started,
                           "state": state, "prs": prs, "updated_at": time.time()})


def _no_duplicate_keys(pairs):
    # json.loads keeps the last duplicate, which would hide a first "state": "active".
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate key")
    return dict(pairs)


def _legacy_idle(root, path):
    """True for a regular, single-link, UTF-8 file in the exact shape the earlier writer left for an idle session."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK  # never follow links or block on a pipe
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
            return False
        with os.fdopen(fd, "rb", closefd=False) as handle:
            record = json.loads(handle.read().decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
        # Any malformed value means "unknown": keep the file and keep scanning.
        return (isinstance(record, dict)
                and set(record) == {"version", "session", "pid", "started", "state", "prs", "updated_at"}
                and type(record["version"]) is int and record["version"] == 1
                and record["state"] == "idle" and type(record["prs"]) is list and record["prs"] == []
                and type(record["pid"]) is int and record["pid"] > 0
                and isinstance(record["started"], str) and bool(record["started"].strip())
                # The writer takes started from ps output, so a NUL or an unencodable surrogate marks an unknown file.
                and "\x00" not in record["started"] and record["started"].encode("utf-8") is not None
                and type(record["updated_at"]) in {int, float} and math.isfinite(record["updated_at"])
                and isinstance(record["session"], str) and "\x00" not in record["session"] and Path(record["session"]).is_absolute()
                and record_path(root, record["session"]).name == path.name)
    except (OSError, ValueError, OverflowError, RecursionError):
        return False
    finally:
        os.close(fd)


def prune_idle(root, *, apply=False):
    """Move verified legacy idle records into a fresh private backup folder; leave everything else untouched.

    A preview takes no lock and writes nothing. Apply locks one record at a time, so a heartbeat never waits for the whole scan.
    """
    result = {"applied": apply, "pruned": 0, "kept": 0, "backup": None, "registry": "present"}
    claims = root / "claims"
    try:
        if not stat.S_ISDIR(os.lstat(claims).st_mode):
            raise NotADirectoryError(str(claims))
    except FileNotFoundError:
        result["registry"] = "missing"
        return result
    except OSError as failure:
        raise ValueError(f"Refusing a claims path that is not a plain directory: {failure}") from failure
    backup = None
    for path in sorted(claims.iterdir()):
        if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name) or not _legacy_idle(root, path):
            result["kept"] += 1
            continue
        if not apply:
            result["pruned"] += 1
            continue
        with (root / "write.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Writers hold this lock, so this reread is the last word on the record.
            if not _legacy_idle(root, path):
                result["kept"] += 1
                continue
            if backup is None:
                backup = Path(tempfile.mkdtemp(dir=root, prefix=time.strftime("claims-idle-backup-%Y%m%d-%H%M%S-")))
            os.rename(path, backup / path.name)
            result["pruned"] += 1
    if backup is not None:
        result["backup"] = str(backup)
    return result


def active_prs(root, *, now=None, budget=LOOKUP_BUDGET):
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
        try:
            record = json.loads(path.read_text())
        except FileNotFoundError:
            # A heartbeat can delete a record between the directory listing and this read.
            # A dangling link is unreadable state; a regular file that reappeared is a newer record, not a failure.
            if not directory.is_dir() or path.is_symlink():
                raise
            continue
        # Take the time after the read: a heartbeat can land mid-scan, and an earlier time would make it look future-dated.
        read_at = time.time() if now is None else now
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
                or not 0 <= read_at - stamp <= MAX_AGE):
            raise ValueError(f"Stale agent heartbeat: {path.name}")
        active.update(record["prs"])
    return active


def native_path():
    adapter = Path.home() / ".local/share/agent-pr-notifications/bin/terminal-notifier"
    for path in (Path(NATIVE), Path("/usr/local/bin/terminal-notifier")):
        if path.is_file() and os.access(path, os.X_OK) and path.resolve() != adapter.resolve():
            return path
    raise FileNotFoundError("Native terminal-notifier is unavailable in either Homebrew location")


def native(args, *, timeout=5):
    return subprocess.run([str(native_path()), *args], check=False, timeout=timeout).returncode


def never_started(status, errors):
    """Whether env stopped a finished router call before the router ran and sent anything.

    env exits 126 or 127 when it can't run the router's interpreter, and its own error is then the first output.
    The exit alone is no proof. The router passes on the notifier's status, so it can exit the same way after it
    showed or queued the alert. A notifier that env can't run looks like a router that never ran, but the direct
    alert uses the same notifier, so it can't show a second alert.
    """
    return status in ENV_LAUNCH_FAILURES and ENV_ERROR.match(errors) is not None


def route_alert(args, kind, alert_id, title, message, *, timeout):
    """Run a health alert's native call through job-alert, which runs it in mac and both modes.

    Without the router, or when it cannot be started, the native call runs directly.
    The router gets the native call's time limit: the notifier adapter sends this warning before the
    original PR alert, and both must fit the producer's ten-second deadline.
    The router runs in its own process group, and a timeout stops the whole group before the health lock
    is released. A notifier the router started cannot then remove a later outage's warning.
    The inbox records a request id once, so each outage and each clear has its own id.
    """
    router = JOB_ALERT
    if router.is_file():
        with contextlib.ExitStack() as files:
            try:
                # A pipe would block a router that writes more than it holds, and a program the router leaves
                # running would keep it open. A file does neither.
                output = files.enter_context(tempfile.NamedTemporaryFile())
                process = subprocess.Popen(
                    [str(router), "--source", "agent-activity-health", "--id", alert_id, "--kind", kind,
                     "--title", title, "--message", message, "--", str(native_path()), *args],
                    stderr=output, start_new_session=True,
                )
            except OSError:
                return native(args, timeout=timeout)
            try:
                status = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise
            finally:
                errors = Path(output.name).read_bytes().decode(errors="replace")
                sys.stderr.write(errors)
        if not never_started(status, errors):
            return status
        LOGGER.warning("job-alert did not start (exit %s); running the native call directly", status)
    return native(args, timeout=timeout)


def health(root, error, *, expected=UNCONDITIONAL):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "health.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / "health.json"
        before = path.read_bytes() if path.exists() else None
        if expected is not UNCONDITIONAL and before != expected:
            return False
        previous = json.loads(before) if before is not None else {}
        checked = time.time()
        warned = previous.get('warned', False)
        last_error = error or previous.get('last_error') or previous.get('error', '')
        last_error_at = checked if error else previous.get('last_error_at', previous.get('checked_at'))
        cleanup_pending = previous.get('cleanup_pending', False)
        alert_id = previous.get('alert_id', '')
        kept = previous.get('pending_clears')
        pending_clears = [old for old in kept if isinstance(old, str)] if isinstance(kept, list) else []
        delivery_error = cleanup_error = ''
        if error and (not warned or cleanup_pending):
            # One id for each outage, kept through warning retries: the inbox records a request id once,
            # so a retry after a router that took the alert but failed or timed out is not a second note.
            # A clear that failed or timed out may still have removed the warning or reached the inbox,
            # so an error after it is a new outage with its own id and warning.
            # The random part keeps two outages that start in the same second apart.
            if cleanup_pending or not alert_id:
                if cleanup_pending and alert_id:
                    pending_clears.append(alert_id)
                alert_id = f"failure-{int(checked)}-{secrets.token_hex(4)}"
                cleanup_pending = False
            try:
                warned = route_alert(["-title", "PR notification filter", "-message", WARNING,
                                      "-group", HEALTH_GROUP], "failure", alert_id,
                                     "PR notification filter", WARNING, timeout=1) == 0
            except (OSError, subprocess.SubprocessError) as failure:
                warned = False
                delivery_error = str(failure)
        if not error and (warned or cleanup_pending or previous.get('error')):
            try:
                # The clear names the outage it clears. State saved before outages had ids falls back to the
                # last error time, which moves on every failed check and so matches only a one-check outage.
                cleanup_pending = route_alert(['-remove', HEALTH_GROUP], "recovered",
                                              f"recovered-{alert_id}" if alert_id else f"recovered-{int(last_error_at or checked)}",
                                              "PR notification filter", RECOVERED, timeout=1) != 0
            except (OSError, subprocess.SubprocessError) as failure:
                cleanup_pending = True
                cleanup_error = str(failure)
            if not cleanup_pending:
                warned = False
                alert_id = ''
        elif not error and pending_clears:
            # An earlier outage's clear failed before this outage began. It goes out on a later healthy check,
            # one for each check, so the notifier stays inside its delivery budget.
            try:
                if route_alert(['-remove', HEALTH_GROUP], "recovered", f"recovered-{pending_clears[0]}",
                               "PR notification filter", RECOVERED, timeout=1) == 0:
                    pending_clears.pop(0)
            except (OSError, subprocess.SubprocessError) as failure:
                cleanup_error = str(failure)
        atomic_json(path, {"error": error, "warned": warned, "checked_at": checked, 'alert_id': alert_id,
                           'last_error': last_error, 'last_error_at': last_error_at,
                           'cleanup_pending': cleanup_pending, 'cleanup_error': cleanup_error,
                           'pending_clears': pending_clears, 'delivery_error': delivery_error})
        return True


def recheck(root, *, scheduled=False):
    path = root / 'health.json'
    result = {'checked_at': time.time()}
    try:
        before = path.read_bytes() if path.exists() else None
        previous = json.loads(before) if before is not None else {}
        if scheduled and not any(previous.get(key) for key in ('error', 'warned', 'cleanup_pending', 'pending_clears')):
            result['status'] = 'not_needed'
            atomic_json(root / 'recheck.json', result)
            return result
        try:
            active_prs(root)
            error = ''
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as failure:
            error = str(failure)
        if not health(root, error, expected=before):
            result['status'] = 'superseded'
        else:
            current = json.loads(path.read_bytes())
            current_error = current.get('error', '')
            result['status'] = ('lookup_failed' if current_error else 'cleanup_pending'
                                if current.get('cleanup_pending') or current.get('pending_clears') else 'healthy')
            if current_error:
                result['error'] = current_error
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as failure:
        result.update(status='failed', error=str(failure))
    atomic_json(root / 'recheck.json', result)
    return result


def health_job_configuration(home, python):
    return {'Label': HEALTH_LABEL,
            'ProgramArguments': [str(python), str(home / '.local/share/agent-pr-notifications/agent_pr_notifications.py'),
                                 '--state-root', str(home / '.local/state/agent-pr-notifications'), 'recheck', '--scheduled'],
            'StartInterval': 60, 'RunAtLoad': True, 'ProcessType': 'Standard',
            'Umask': 0o077, 'ExitTimeOut': 10,
            'StandardOutPath': '/dev/null',
            'StandardErrorPath': str(home / '.local/state/agent-pr-notifications/health-job.log')}


def install_health_job(home, *, replace=False):
    if sys.platform != 'darwin':
        raise ValueError('Health-check job installation requires macOS')
    runtime = home / '.local/share/agent-pr-notifications/agent_pr_notifications.py'
    if not runtime.is_file() or runtime.read_bytes() != Path(__file__).read_bytes():
        raise ValueError('Install the matching backend before its health-check job')
    destination = home / 'Library/LaunchAgents' / (HEALTH_LABEL + '.plist')
    if any(path.is_symlink() for path in (destination, *destination.parents)):
        raise ValueError('Health-check plist path cannot contain symbolic links')
    domain = f'gui/{os.getuid()}'
    service = domain + '/' + HEALTH_LABEL
    observed = subprocess.run(['launchctl', 'print', service], capture_output=True, timeout=15)
    if observed.returncode not in (0, 113):
        raise ValueError('Existing health-check service state is unknown')
    loaded = observed.returncode == 0
    if (loaded or destination.exists()) and not replace:
        raise ValueError('An existing health-check job requires --replace')
    if loaded and not destination.is_file():
        raise ValueError('Loaded health-check job has no readable plist')
    previous = destination.read_bytes() if destination.exists() else None
    if previous is not None and plistlib.loads(previous).get('Label') != HEALTH_LABEL:
        raise ValueError('Existing health-check plist has another owner')
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(suffix='.plist', dir=destination.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(plistlib.dumps(health_job_configuration(home, sys.executable)))
            stream.flush()
            os.fsync(stream.fileno())
        subprocess.run(['plutil', '-lint', temporary], check=True, capture_output=True, timeout=15)
        try:
            if loaded:
                subprocess.run(['launchctl', 'bootout', service], check=True, capture_output=True, timeout=15)
            os.replace(temporary, destination)
            subprocess.run(['launchctl', 'bootstrap', domain, str(destination)], check=True, capture_output=True, timeout=15)
            subprocess.run(['launchctl', 'print', service], check=True, capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as failure:
            stopped = subprocess.run(['launchctl', 'bootout', service], capture_output=True, timeout=15)
            inspected = subprocess.run(['launchctl', 'print', service], capture_output=True, timeout=15)
            if stopped.returncode not in (0, 3) or inspected.returncode != 113:
                raise ValueError('Health-check replacement stop is unverified; inspect the retained plist') from failure
            if previous is None:
                destination.unlink(missing_ok=True)
            else:
                destination.write_bytes(previous)
                if loaded:
                    subprocess.run(['launchctl', 'bootstrap', domain, str(destination)], check=True, capture_output=True, timeout=15)
            raise
    finally:
        Path(temporary).unlink(missing_ok=True)
    return {'status': 'installed', 'plist': str(destination), 'interval_seconds': 60}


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
    command = commands.add_parser("prune-idle", help="One-time cleanup of idle claim records; previews unless --apply.")
    command.add_argument("--apply", action="store_true")
    command = commands.add_parser("check")
    command.add_argument("url")
    command.add_argument("--dry-run", action="store_true")
    command = commands.add_parser("install")
    command.add_argument('--backend-only', action='store_true', help='Update the helper without replacing the Pi extension.')
    command = commands.add_parser('recheck')
    command.add_argument('--scheduled', action='store_true', help='Check only when a warning or cleanup is pending.')
    command = commands.add_parser('install-health-job')
    command.add_argument('--replace', action='store_true')
    command = commands.add_parser("notifier")
    command.add_argument("args", nargs=argparse.REMAINDER)
    # terminal-notifier options belong to the native program, not argparse.
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["notifier"]:
        raw.insert(1, "--")
    args = parser.parse_args(raw)
    if args.action == "notifier" and args.args[:1] == ["--"]:
        args.args.pop(0)
    if args.action == "prune-idle":
        print(json.dumps(prune_idle(args.state_root, apply=args.apply)))
        return 0
    if args.action == "check":
        return DEFER if check(args.state_root, args.url, report=not args.dry_run) else 0
    if args.action == 'recheck':
        result = recheck(args.state_root, scheduled=args.scheduled)
        print(json.dumps(result))
        return 0 if result['status'] in {'healthy', 'not_needed', 'superseded'} else 1
    if args.action == 'install-health-job':
        print(json.dumps(install_health_job(Path.home(), replace=args.replace)))
        return 0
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
