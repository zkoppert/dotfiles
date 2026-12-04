import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import agent_pr_notifications as gate

PR = "https://github.com/acme/widgets/pull/7"


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "claims").mkdir()
        self.session = str(self.root / "session.jsonl")
        self.pid = os.getpid()

    def claim(self, url=PR):
        gate.update(self.root, self.session, self.pid, "claim", url)

    def test_exact_pr_matching_accepts_api_comments_and_case_not_other_subjects(self):
        self.claim()
        for url in (PR + "#discussion_r123", "https://api.github.com/repos/ACME/widgets/pulls/7"):
            self.assertTrue(gate.check(self.root, url, report=False))
        for url in (PR + "8", "https://github.com/acme/other/pull/7",
                    "https://github.com/acme/widgets/issues/7", "https://example.com/acme/widgets/pull/7"):
            self.assertFalse(gate.check(self.root, url, report=False))

    def test_release_idle_and_crash_stop_suppression(self):
        for action in ("release", "idle", "crash"):
            with self.subTest(action=action):
                self.claim()
                if action == "release":
                    gate.update(self.root, self.session, self.pid, "release", PR)
                elif action == "idle":
                    gate.update(self.root, self.session, self.pid, "heartbeat", state="idle")
                else:
                    path = gate.record_path(self.root, self.session)
                    data = json.loads(path.read_text())
                    data["started"] = "different process start"
                    path.write_text(json.dumps(data))
                self.assertFalse(gate.check(self.root, PR, report=False))

    def test_heartbeat_retains_claims_but_new_turn_does_not_restore_released_work(self):
        self.claim()
        gate.update(self.root, self.session, self.pid, "heartbeat")
        self.assertIn(PR, gate.active_prs(self.root))
        gate.update(self.root, self.session, self.pid, "heartbeat", state="idle")
        gate.update(self.root, self.session, self.pid, "heartbeat")
        self.assertEqual(gate.active_prs(self.root), set())

    def test_expiry_boundary_and_future_heartbeat_fail_open(self):
        self.claim()
        data = json.loads(gate.record_path(self.root, self.session).read_text())
        self.assertIn(PR, gate.active_prs(self.root, now=data["updated_at"] + gate.MAX_AGE))
        for now in (data["updated_at"] + gate.MAX_AGE + .01, data["updated_at"] - 1):
            with self.subTest(now=now), mock.patch.object(gate.time, "time", return_value=now), mock.patch.object(gate, "native", return_value=0) as notify:
                self.assertFalse(gate.check(self.root, PR))
                self.assertIn(gate.WARNING, notify.call_args.args[0])
                (self.root / "health.json").unlink()

    def test_malformed_partial_snapshot_overrides_even_a_confirmed_match(self):
        self.claim()
        (self.root / "claims/bad.json").write_text("{broken")
        with mock.patch.object(gate, "native", return_value=0) as notify:
            self.assertFalse(gate.check(self.root, PR))
        self.assertEqual(notify.call_count, 1)

    def test_missing_registry_and_failed_process_lookup_warn_and_allow(self):
        self.claim()
        for failure in (PermissionError("denied"), subprocess.TimeoutExpired("ps", 2)):
            with self.subTest(failure=failure), mock.patch.object(gate, "identity", side_effect=failure), mock.patch.object(gate, "native", return_value=0):
                self.assertFalse(gate.check(self.root, PR))
        with mock.patch.object(gate, "native", return_value=0) as notify:
            self.assertFalse(gate.check(self.root / "missing", PR))
        self.assertEqual(notify.call_count, 1)

    def test_process_lookup_budget_leaves_time_for_warning_and_original_alert(self):
        self.claim()
        gate.update(self.root, self.session + ".second", self.pid, "claim", PR)
        started = gate.identity(self.pid)
        with mock.patch.object(gate.time, "monotonic", side_effect=[0, 0, 0, gate.LOOKUP_BUDGET + 1]), mock.patch.object(
            gate, "identity", return_value=started,
        ) as lookup, mock.patch.object(gate, "native", return_value=0) as notify:
            self.assertFalse(gate.check(self.root, PR))
        lookup.assert_called_once_with(self.pid, timeout=gate.LOOKUP_BUDGET)
        self.assertIn(gate.WARNING, notify.call_args.args[0])
        self.assertEqual(notify.call_args.kwargs["timeout"], 1)

    def test_notifier_retains_delivery_time_after_a_lookup_timeout(self):
        self.claim()
        clock = [0.0]
        deliveries = []
        def identity(pid, *, timeout):
            clock[0] += timeout
            raise subprocess.TimeoutExpired('ps', timeout)
        def native(args, *, timeout=5):
            clock[0] += timeout
            deliveries.append(args)
            return 0
        original = ['-title', 'Original PR alert', '-message', PR]
        with mock.patch.object(gate, 'ROOT', self.root), mock.patch.object(gate.time, 'monotonic', side_effect=lambda: clock[0]), mock.patch.object(gate, 'identity', side_effect=identity), mock.patch.object(gate, 'native', side_effect=native):
            self.assertEqual(gate.main(['notifier', *original]), 0)
        self.assertIn(gate.WARNING, deliveries[0])
        self.assertEqual(deliveries[-1], original)
        self.assertLessEqual(clock[0], 8)

    def test_warning_dedup_recovery_and_failed_warning_retry(self):
        bad = self.root / "claims/bad.json"
        bad.write_text("null")
        with mock.patch.object(gate, "native", side_effect=[1, 0, 0, 0]) as notify:
            self.assertFalse(gate.check(self.root, PR))
            self.assertFalse(gate.check(self.root, PR))
            self.assertFalse(gate.check(self.root, PR))
            self.assertEqual(notify.call_count, 2)
            bad.unlink()
            self.assertFalse(gate.check(self.root, PR))
            self.assertEqual(notify.call_args.args[0], ['-remove', gate.HEALTH_GROUP])
            recovered = json.loads((self.root / 'health.json').read_text())
            self.assertEqual(recovered['error'], '')
            self.assertTrue(recovered['last_error'])
            bad.write_text("null")
            self.assertFalse(gate.check(self.root, PR))
            self.assertEqual(notify.call_count, 4)

    def test_repeated_claims_for_one_process_share_a_live_identity_check(self):
        self.claim()
        gate.update(self.root, self.session + '.second', self.pid, 'claim', PR)
        started = gate.identity(self.pid)
        with mock.patch.object(gate, 'identity', return_value=started) as lookup:
            self.assertEqual(gate.active_prs(self.root), {PR})
        self.assertEqual(lookup.call_count, 1)

    def test_failed_warning_removal_retries_without_erasing_the_diagnostic(self):
        gate.atomic_json(self.root / 'health.json', {'warned': True, 'error': 'lookup timed out', 'checked_at': 1})
        with mock.patch.object(gate, 'native', side_effect=[1, 0]) as notify:
            gate.health(self.root, '')
            self.assertTrue(json.loads((self.root / 'health.json').read_text())['warned'])
            gate.health(self.root, '')
        data = json.loads((self.root / 'health.json').read_text())
        self.assertFalse(data['warned'])
        self.assertEqual(data['last_error'], 'lookup timed out')
        self.assertEqual(notify.call_count, 2)

    def test_warning_cleanup_timeout_preserves_valid_ownership_and_the_original_error(self):
        self.claim()
        gate.atomic_json(self.root / 'health.json', {'warned': True, 'error': 'previous lookup failed', 'checked_at': 1})
        with mock.patch.object(gate, 'native', side_effect=subprocess.TimeoutExpired('terminal-notifier', 1)):
            self.assertTrue(gate.check(self.root, PR))
        result = json.loads((self.root / 'health.json').read_text())
        self.assertEqual(result['error'], '')
        self.assertEqual(result['last_error'], 'previous lookup failed')
        self.assertTrue(result['cleanup_pending'])
        self.assertIn('timed out', result['cleanup_error'])

    def test_failed_cleanup_after_failed_delivery_does_not_suppress_a_new_warning(self):
        with mock.patch.object(gate, 'native', side_effect=[1, 1, 0]) as notifier:
            gate.health(self.root, 'first lookup failed')
            gate.health(self.root, '')
            pending = json.loads((self.root / 'health.json').read_text())
            self.assertFalse(pending['warned'])
            self.assertTrue(pending['cleanup_pending'])
            gate.health(self.root, 'second lookup failed')
        self.assertEqual(notifier.call_count, 3)
        self.assertIn(gate.WARNING, notifier.call_args.args[0])
        self.assertTrue(json.loads((self.root / 'health.json').read_text())['warned'])

    def test_broken_health_state_still_warns_and_allows(self):
        self.claim()
        (self.root / "health.json").write_text("null")
        (self.root / "claims/bad.json").write_text("null")
        with mock.patch.object(gate, "native", return_value=0) as notify:
            self.assertFalse(gate.check(self.root, PR))
        self.assertIn(gate.WARNING, notify.call_args.args[0])

    def test_dry_run_and_non_pr_urls_never_write_or_notify(self):
        self.claim()
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with mock.patch.object(gate, "native") as notify:
            self.assertTrue(gate.check(self.root, PR, report=False))
            self.assertFalse(gate.check(self.root, "https://github.com/notifications"))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        notify.assert_not_called()

    def test_real_cli_claim_check_release_protocol(self):
        command = [sys.executable, str(Path(gate.__file__)), "--state-root", str(self.root)]
        def run(*args):
            return subprocess.run([*command, *args], check=False, capture_output=True, text=True, timeout=5)
        claim_args = ["--session", self.session, "--pid", str(self.pid), "--pr-url", PR]
        self.assertEqual(run("claim", *claim_args).returncode, 0)
        self.assertEqual(run("check", PR, "--dry-run").returncode, gate.DEFER)
        self.assertEqual(run("release", *claim_args).returncode, 0)
        self.assertEqual(run("check", PR, "--dry-run").returncode, 0)

    def test_native_notifier_uses_intel_homebrew_without_path_recursion(self):
        completed = subprocess.CompletedProcess([], 0)
        with mock.patch.object(Path, "is_file", side_effect=[False, True]), mock.patch.object(
            os, "access", return_value=True,
        ), mock.patch.object(gate.subprocess, "run", return_value=completed) as run:
            self.assertEqual(gate.native(["-message", "original"]), 0)
        run.assert_called_once_with(["/usr/local/bin/terminal-notifier", "-message", "original"], check=False, timeout=5)

    def test_native_notifier_does_not_invoke_the_scoped_adapter(self):
        adapter = Path.home() / ".local/share/agent-pr-notifications/bin/terminal-notifier"
        with mock.patch.object(Path, "is_file", return_value=True), mock.patch.object(os, "access", return_value=True), mock.patch.object(
            Path, "resolve", return_value=adapter,
        ), mock.patch.object(gate.subprocess, "run") as run, self.assertRaises(FileNotFoundError):
            gate.native(["-message", "original"])
        run.assert_not_called()

    def test_notifier_suppression_failure_and_maintenance_passthrough(self):
        original = ["-title", "Review feedback", "-message", PR, "-execute", "literal command"]
        for owned in (True, False):
            with mock.patch.object(gate, "check", return_value=owned), mock.patch.object(gate, "native", return_value=0) as native:
                self.assertEqual(gate.main(["notifier", *original]), gate.DEFER if owned else 0)
                if owned:
                    native.assert_not_called()
                else:
                    native.assert_called_once_with(original)
        for args in (["-list", "ALL"], ["-remove", "subject-group"]):
            with mock.patch.object(gate, "check") as check, mock.patch.object(gate, "native", return_value=0) as native:
                self.assertEqual(gate.main(["notifier", *args]), 0)
                native.assert_called_once_with(args)
                check.assert_not_called()

    def test_real_notifier_entry_point_delivers_warning_and_original_after_lookup_failure(self):
        self.claim()
        log = self.root / "native.jsonl"
        native = self.root / "terminal-notifier"
        native.write_text(f"#!{sys.executable}\nimport json,sys\nwith open({str(log)!r}, 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n")
        native.chmod(0o755)
        args = ["notifier", "-title", "Original PR alert", "-message", PR]
        with mock.patch.object(gate, "NATIVE", str(native)), mock.patch.object(gate, "ROOT", self.root):
            self.assertEqual(gate.main(args), gate.DEFER)
            self.assertFalse(log.exists())
            (self.root / "claims/bad.json").write_text("null")
            self.assertEqual(gate.main(args), 0)
            self.assertEqual(gate.main(args), 0)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(calls), 3)
        self.assertIn(gate.WARNING, calls[0])
        self.assertEqual(calls[1:], [args[1:], args[1:]])

    def test_scheduled_recheck_clears_a_recovered_warning_without_a_pr_url(self):
        gate.atomic_json(self.root / 'health.json', {'error': 'lookup timed out', 'warned': True, 'checked_at': 1})
        with mock.patch.object(gate, 'native', return_value=0) as notifier:
            result = gate.recheck(self.root, scheduled=True)
        self.assertEqual(result['status'], 'healthy')
        notifier.assert_called_once_with(['-remove', gate.HEALTH_GROUP], timeout=1)
        health = json.loads((self.root / 'health.json').read_text())
        self.assertEqual(health['error'], '')
        self.assertEqual(health['last_error'], 'lookup timed out')
        self.assertFalse(health['warned'])
        self.assertEqual(json.loads((self.root / 'recheck.json').read_text())['status'], 'healthy')

    def test_scheduled_recheck_leaves_an_unresolved_warning_in_place(self):
        gate.atomic_json(self.root / 'health.json', {'error': 'previous failure', 'warned': True})
        with mock.patch.object(gate, 'active_prs', side_effect=TimeoutError('still timed out')), mock.patch.object(gate, 'native') as notifier:
            result = gate.recheck(self.root, scheduled=True)
        self.assertEqual(result['status'], 'lookup_failed')
        notifier.assert_not_called()
        self.assertEqual(json.loads((self.root / 'health.json').read_text())['error'], 'still timed out')

    def test_healthy_scheduled_tick_does_not_scan_claims_or_mutate_health(self):
        gate.atomic_json(self.root / 'health.json', {'error': '', 'warned': False})
        before = (self.root / 'health.json').read_bytes()
        with mock.patch.object(gate, 'active_prs') as lookup, mock.patch.object(gate, 'native') as notifier:
            self.assertEqual(gate.recheck(self.root, scheduled=True)['status'], 'not_needed')
        lookup.assert_not_called(); notifier.assert_not_called()
        self.assertEqual((self.root / 'health.json').read_bytes(), before)
        self.assertEqual(json.loads((self.root / 'recheck.json').read_text())['status'], 'not_needed')

    def test_newer_error_during_recheck_cannot_be_cleared_by_an_older_success(self):
        gate.atomic_json(self.root / 'health.json', {'error': 'first failure', 'warned': True})
        newer = {'error': 'new failure', 'warned': True, 'checked_at': 2}
        def concurrent_lookup(root):
            gate.atomic_json(root / 'health.json', newer)
            return set()
        with mock.patch.object(gate, 'active_prs', side_effect=concurrent_lookup), mock.patch.object(gate, 'native') as notifier:
            result = gate.recheck(self.root, scheduled=True)
        self.assertEqual(result['status'], 'superseded')
        notifier.assert_not_called()
        self.assertEqual(json.loads((self.root / 'health.json').read_text()), newer)

    def test_scheduled_recheck_retries_failed_warning_cleanup(self):
        gate.atomic_json(self.root / 'health.json', {'error': '', 'warned': True, 'cleanup_pending': True})
        with mock.patch.object(gate, 'native', side_effect=[1, 0]):
            self.assertEqual(gate.recheck(self.root, scheduled=True)['status'], 'cleanup_pending')
            self.assertEqual(gate.recheck(self.root, scheduled=True)['status'], 'healthy')
        self.assertFalse(json.loads((self.root / 'health.json').read_text())['warned'])

    def test_real_recheck_cli_does_not_require_a_pr_or_change_claims(self):
        before = list((self.root / 'claims').iterdir())
        result = subprocess.run([sys.executable, gate.__file__, '--state-root', str(self.root), 'recheck'], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'healthy')
        self.assertEqual(list((self.root / 'claims').iterdir()), before)

    def test_scheduled_recheck_cli_failure_keeps_the_warning_and_exits_unsuccessfully(self):
        gate.atomic_json(self.root / 'health.json', {'error': 'lookup failed', 'warned': True})
        (self.root / 'claims/broken.json').write_text('{broken')
        result = subprocess.run([sys.executable, gate.__file__, '--state-root', str(self.root), 'recheck', '--scheduled'], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'lookup_failed')
        self.assertTrue(json.loads((self.root / 'health.json').read_text())['warned'])

    def test_health_job_configuration_uses_the_installed_backend_and_explicit_state(self):
        config = plistlib.loads(plistlib.dumps(gate.health_job_configuration(self.root, Path(sys.executable))))
        self.assertEqual(config['StartInterval'], 60)
        self.assertEqual(config['ProgramArguments'], [sys.executable, str(self.root / '.local/share/agent-pr-notifications/agent_pr_notifications.py'), '--state-root', str(self.root / '.local/state/agent-pr-notifications'), 'recheck', '--scheduled'])
        self.assertTrue(config['RunAtLoad'])
        self.assertEqual(config['ProcessType'], 'Standard')

    def test_health_job_installation_loads_a_valid_plist_outside_the_checkout(self):
        home = self.root.resolve()
        gate.install(home, backend_only=True)
        loaded = [False]
        observed = []
        def launch(args, **kwargs):
            if args[:2] == ['launchctl', 'print']:
                return subprocess.CompletedProcess(args, 0 if loaded[0] else 113)
            if args[:2] == ['plutil', '-lint']:
                payload = plistlib.loads(Path(args[2]).read_bytes())
                self.assertEqual(payload['Label'], gate.HEALTH_LABEL)
            if args[:2] == ['launchctl', 'bootstrap']:
                payload = plistlib.loads(Path(args[-1]).read_bytes())
                observed.append(payload)
                loaded[0] = True
            return subprocess.CompletedProcess(args, 0)
        with mock.patch.object(gate.sys, 'platform', 'darwin'), mock.patch.object(gate.subprocess, 'run', side_effect=launch):
            result = gate.install_health_job(home)
        self.assertEqual(result['status'], 'installed')
        self.assertEqual(observed[0]['StartInterval'], 60)
        self.assertEqual(observed[0]['ProgramArguments'][-2:], ['recheck', '--scheduled'])
        self.assertTrue(Path(result['plist']).is_file())

    def test_health_job_installation_rejects_an_uninstalled_or_mismatched_backend(self):
        with mock.patch.object(gate.sys, 'platform', 'darwin'):
            with self.assertRaisesRegex(ValueError, 'matching backend'):
                gate.install_health_job(self.root.resolve())
        self.assertFalse((self.root / 'Library/LaunchAgents').exists())

    def test_health_job_bootstrap_failure_restores_the_previous_configuration(self):
        home = self.root.resolve()
        gate.install(home, backend_only=True)
        path = home / 'Library/LaunchAgents' / (gate.HEALTH_LABEL + '.plist')
        path.parent.mkdir(parents=True)
        previous = plistlib.dumps({'Label': gate.HEALTH_LABEL, 'StartInterval': 300})
        path.write_bytes(previous)
        calls = []
        def launch(args, **kwargs):
            calls.append(args)
            if args[:2] == ['launchctl', 'bootstrap'] and sum(cmd[:2] == ['launchctl', 'bootstrap'] for cmd in calls) == 1:
                raise subprocess.CalledProcessError(1, args)
            if args[:2] == ['launchctl', 'print'] and len(calls) > 3:
                return subprocess.CompletedProcess(args, 113)
            return subprocess.CompletedProcess(args, 0)
        with mock.patch.object(gate.sys, 'platform', 'darwin'), mock.patch.object(gate.subprocess, 'run', side_effect=launch):
            with self.assertRaises(subprocess.CalledProcessError):
                gate.install_health_job(home, replace=True)
        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual(sum(cmd[:2] == ['launchctl', 'bootstrap'] for cmd in calls), 2)

    def test_health_job_initial_stop_timeout_restores_the_unloaded_service(self):
        home = self.root.resolve()
        gate.install(home, backend_only=True)
        path = home / 'Library/LaunchAgents' / (gate.HEALTH_LABEL + '.plist')
        path.parent.mkdir(parents=True)
        previous = plistlib.dumps({'Label': gate.HEALTH_LABEL, 'StartInterval': 300})
        path.write_bytes(previous)
        loaded, stops = [True], []
        def launch(args, **kwargs):
            if args[:2] == ['launchctl', 'print']:
                return subprocess.CompletedProcess(args, 0 if loaded[0] else 113)
            if args[:2] == ['launchctl', 'bootout']:
                loaded[0] = False
                stops.append(True)
                if len(stops) == 1:
                    raise subprocess.TimeoutExpired(args, 15)
                return subprocess.CompletedProcess(args, 3)
            if args[:2] == ['launchctl', 'bootstrap']:
                self.assertEqual(path.read_bytes(), previous)
                loaded[0] = True
            return subprocess.CompletedProcess(args, 0)
        with mock.patch.object(gate.sys, 'platform', 'darwin'), mock.patch.object(gate.subprocess, 'run', side_effect=launch):
            with self.assertRaises(subprocess.TimeoutExpired):
                gate.install_health_job(home, replace=True)
        self.assertTrue(loaded[0])
        self.assertEqual(path.read_bytes(), previous)

    def test_backend_only_install_preserves_the_existing_extension(self):
        extension = self.root / '.pi/agent/extensions/agent-pr-notifications.ts'
        extension.parent.mkdir(parents=True)
        extension.write_text('Existing session extension must remain unchanged')
        with mock.patch.dict(os.environ, {}, clear=True):
            gate.install(self.root, backend_only=True)
        self.assertEqual(extension.read_text(), 'Existing session extension must remain unchanged')
        self.assertTrue((self.root / '.local/share/agent-pr-notifications/agent_pr_notifications.py').is_file())

    def test_install_creates_executable_commands_and_preserves_claims(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            gate.install(self.root)
            installed = self.root / ".local/bin/agent-pr-notifications"
            self.assertTrue(os.access(installed, os.X_OK))
            self.assertTrue((self.root / ".pi/agent/extensions/agent-pr-notifications.ts").exists())
            gate.install(self.root)
        completed = subprocess.run([str(installed), "--state-root", str(self.root), "check", PR, "--dry-run"], check=False, timeout=5)
        self.assertEqual(completed.returncode, 0)


if __name__ == "__main__":
    unittest.main()
