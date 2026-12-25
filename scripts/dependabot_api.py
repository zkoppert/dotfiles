"""Share the standard-library GitHub adapter with the worker and startup reporter."""

from __future__ import annotations

import base64
import json
import os
import re
import selectors
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

# A GET response reaches this process base64-encoded by `--jq @base64`, on top of
# the base64 inside a Git blob body; dependency_sources sizes its blob cap from it.
MAX_GET_OUTPUT_BYTES = 8_000_000


class AutomationError(Exception):
    """Stop an action when configuration or GitHub evidence is incomplete."""


def _diagnostics(stdout: Any, stderr: Any) -> str:
    streams = []
    for name, output in (("stdout", stdout), ("stderr", stderr)):
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        if output and output.strip():
            streams.append(f"{name}: {output.strip()}")
    return "\n".join(streams)


def _toon_string(value: str) -> str:
    # gh-axi quotes a string only for characters such as a comma or a colon, so a
    # path with spaces can arrive bare or quoted.
    return json.loads(value) if value.startswith('"') else value


def latest_statuses(statuses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the first status for each context from GitHub's newest-first response."""
    latest = {}
    for status in statuses:
        latest.setdefault(status["context"], status)
    return list(latest.values())


def classify_ci(
    checks: list[dict[str, Any]], statuses: list[dict[str, Any]], sha: str
) -> str:
    latest = {
        status["context"]: status["state"] for status in latest_statuses(statuses)
    }
    if any(check.get("head_sha") != sha for check in checks):
        return "inconsistent"
    passing = {"success", "neutral", "skipped"}
    if any(
        check.get("conclusion") not in passing | {None, ""} for check in checks
    ) or any(state not in passing | {"pending"} for state in latest.values()):
        return "failing"
    if (
        any(check.get("status") != "completed" for check in checks)
        or "pending" in latest.values()
    ):
        return "pending"
    conclusions = [check.get("conclusion") for check in checks] + list(latest.values())
    if any(value not in passing for value in conclusions):
        return "failing"
    return "passing" if "success" in conclusions else "absent"


def bounded_read(command, timeout, limit):
    """Stop a read subprocess before its captured output exhausts memory."""
    if type(limit) is not int or limit <= 0:
        raise ValueError("output limit must be a positive byte count")
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, "stdout")
                selector.register(process.stderr, selectors.EVENT_READ, "stderr")
                size = 0
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, timeout)
                    for key, _ in selector.select(remaining):
                        chunk = os.read(
                            key.fileobj.fileno(), min(65536, limit - size + 1)
                        )
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        size += len(chunk)
                        if size > limit:
                            raise AutomationError(
                                "GitHub read response exceeds the transport byte limit"
                            )
                        buffers[key.data].extend(chunk)
            result = process.wait(timeout=max(0.001, deadline - time.monotonic()))
            return subprocess.CompletedProcess(
                command,
                result,
                buffers["stdout"].decode("utf-8", errors="replace"),
                buffers["stderr"].decode("utf-8", errors="replace"),
            )
        except BaseException as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                exc.stdout = buffers["stdout"].decode("utf-8", errors="replace")
                exc.stderr = buffers["stderr"].decode("utf-8", errors="replace")
            raise


def run_command(command, *, input=None, timeout=90, max_output_bytes=None):
    if max_output_bytes is not None:
        if input is not None:
            raise AutomationError("bounded GitHub reads must not send a request body")
        return bounded_read(command, timeout, max_output_bytes)
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            # Descendants can keep captured pipes open after the parent exits.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            exc.stdout, exc.stderr = process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


class GitHub:
    """Preserve structured JSON responses through gh-axi's text renderer."""

    def __init__(self, read_only=False):
        self.read_only = read_only

    @staticmethod
    def launcher() -> list[str]:
        executable = (
            Path(__file__).resolve().parents[1]
            / ".dependabot-runtime/node/node_modules/.bin/gh-axi"
        )
        if executable.is_file():
            return [str(executable)]
        return ["gh", "cfs", "--", "npx", "-y", "gh-axi@0.1.35"]

    def failed_job_log(self, repo: str, job: int) -> str:
        """Return gh-axi's bounded failed-step log tail for one Actions job."""
        if type(job) is not int or job < 1:
            raise AutomationError("Actions job ID is invalid")
        command = self.launcher() + [
            "run",
            "view",
            "--job",
            str(job),
            "--log-failed",
            "--repo",
            repo,
        ]
        result = run_command(command, max_output_bytes=1_000_000)
        if result.returncode != 0:
            raise AutomationError(
                f"failed job log unavailable: {repo} job {job}\n"
                + _diagnostics(result.stdout, result.stderr)
            )
        saved = re.search(r"^  full_log: (.+)$", result.stdout, re.MULTILINE)
        if saved:
            # gh-axi saves an untruncated copy; the bounded tail is enough here.
            path = Path(_toon_string(saved.group(1)))
            if path.parent.name.startswith("gh-axi-logs-"):
                path.unlink(missing_ok=True)
                try:
                    path.parent.rmdir()
                except OSError:
                    pass
        match = re.search(r"^  output: (.*)$", result.stdout, re.MULTILINE)
        if not match or not result.stdout.startswith("run_log:"):
            raise AutomationError(f"failed job log response is malformed: job {job}")
        return _toon_string(match.group(1))

    def request(
        self, method: str, path: str, payload: Any = None, expression: str = "."
    ) -> Any:
        if self.read_only and method != "GET":
            raise AutomationError("preview transport refuses GitHub writes")
        command = self.launcher() + [
            "api",
            "--hostname",
            "github.com",
            method,
            path,
            "--jq",
            f"({expression}) | @base64",
            "--full",
        ]
        if payload is not None:
            command += ["--input", "-"]
        attempts = 3 if method == "GET" else 1
        failures = []
        for attempt in range(1, attempts + 1):
            try:
                result = run_command(
                    command,
                    input=json.dumps(payload) if payload is not None else None,
                    max_output_bytes=MAX_GET_OUTPUT_BYTES if method == "GET" else None,
                )
            except subprocess.TimeoutExpired as exc:
                detail = (
                    f"timed out after {exc.timeout} seconds\n"
                    f"{_diagnostics(exc.stdout, exc.stderr)}"
                )
            else:
                if result.returncode == 0:
                    break
                detail = (
                    f"exit status {result.returncode}\n"
                    f"{_diagnostics(result.stdout, result.stderr)}"
                )
            failures.append(f"attempt {attempt}: {detail.strip()}")
            if attempt == attempts:
                raise AutomationError(f"{method} {path}: " + "\n".join(failures))
            # A write can succeed before its response is lost, so only GET retries.
            time.sleep(attempt)
        match = re.search(r"^\s*body:\s*(.+)$", result.stdout, re.MULTILINE)
        if not match or re.search(r"truncated:\s*true", result.stdout):
            raise AutomationError(f"invalid or truncated API response: {method} {path}")
        encoded = _toon_string(match.group(1).strip())
        return json.loads(base64.b64decode(encoded, validate=True))

    def pages(self, path: str, expression: str = ".") -> list[dict[str, Any]]:
        records = []
        separator = "&" if "?" in path else "?"
        page = 1
        while True:
            batch = self.request(
                "GET",
                f"{path}{separator}per_page=100&page={page}",
                expression=expression,
            )
            if not isinstance(batch, list) or any(
                not isinstance(item, dict) for item in batch
            ):
                raise AutomationError(f"expected API list: {path}")
            records.extend(batch)
            if len(batch) < 100:
                return records
            page += 1
