import contextlib
import fcntl
import io
import itertools
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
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
        # A test must never reach the router installed on the machine running it.
        no_router = mock.patch.object(gate, "JOB_ALERT", self.root / "no-router")
        no_router.start()
        self.addCleanup(no_router.stop)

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

    def test_idle_heartbeat_and_release_leave_no_record_and_reactivation_keeps_working(self):
        path = gate.record_path(self.root, self.session)
        gate.update(self.root, self.session, self.pid, "heartbeat", state="idle")
        self.assertFalse(path.exists())
        self.claim()
        self.assertTrue(path.exists())
        gate.update(self.root, self.session, self.pid, "heartbeat", state="idle")
        self.assertFalse(path.exists())
        self.claim()
        self.assertTrue(gate.check(self.root, PR, report=False))
        gate.update(self.root, self.session, self.pid, "release", PR)
        self.assertFalse(path.exists())

    def test_first_record_read_vanishing_does_not_hide_a_later_claim(self):
        self.claim()
        gate.update(self.root, self.session + ".two", self.pid, "claim", PR + "9")
        real = Path.read_text
        vanished = []

        def vanish_first(path, *args, **kwargs):
            if path.parent.name == "claims" and not vanished:
                vanished.append(path)
                path.unlink()
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", vanish_first):
            owned = gate.active_prs(self.root)
        self.assertEqual(len(owned), 1)
        self.assertEqual(len(vanished), 1)

    def test_unreadable_record_still_fails_open_with_a_warning(self):
        self.claim()
        path = gate.record_path(self.root, self.session)
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        with mock.patch.object(gate, "native", return_value=0) as notify:
            self.assertFalse(gate.check(self.root, PR))
        self.assertIn(gate.WARNING, notify.call_args.args[0])

    def test_claims_folder_vanishing_mid_scan_is_a_lookup_failure_not_an_empty_registry(self):
        self.claim()
        real = Path.read_text

        def drop_registry(path, *args, **kwargs):
            if path.parent.name == "claims":
                shutil.rmtree(path.parent)
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", drop_registry):
            with self.assertRaises(FileNotFoundError):
                gate.active_prs(self.root)

    def legacy_idle(self, session):
        """Write the record shape the earlier helper left behind for an idle session."""
        path = gate.record_path(self.root, session)
        path.write_text(json.dumps({"version": 1, "session": session, "pid": self.pid, "started": "Fri Dec 18 09:10:56 2026",
                                    "state": "idle", "prs": [], "updated_at": 1.5}))
        return path

    def prune(self, apply=False):
        return gate.prune_idle(self.root, apply=apply)

    def test_prune_idle_previews_then_backs_up_only_verified_idle_records(self):
        self.claim()
        idle = self.legacy_idle(str(self.root / "idle.jsonl"))
        original = idle.read_bytes()
        before = sorted(p.name for p in (self.root / "claims").iterdir())
        preview = self.prune()
        self.assertEqual((preview["pruned"], preview["kept"], preview["backup"]), (1, 1, None))
        self.assertEqual(sorted(p.name for p in (self.root / "claims").iterdir()), before)
        self.assertEqual([p.name for p in self.root.glob("claims-idle-backup-*")], [])
        result = self.prune(apply=True)
        self.assertEqual((result["pruned"], result["kept"]), (1, 1))
        self.assertEqual(Path(result["backup"]).parent, self.root)
        self.assertFalse(idle.exists())
        self.assertTrue(gate.record_path(self.root, self.session).exists())
        self.assertEqual((Path(result["backup"]) / idle.name).read_bytes(), original)
        self.assertEqual(Path(result["backup"]).stat().st_mode & 0o777, 0o700)

    def test_prune_idle_keeps_every_candidate_that_is_not_a_strict_legacy_idle_record(self):
        claims = self.root / "claims"
        minimal = gate.record_path(self.root, str(self.root / "minimal.jsonl"))
        minimal.write_text(json.dumps({"version": 1, "state": "idle", "prs": []}))
        boolean = self.legacy_idle(str(self.root / "boolean.jsonl"))
        boolean.write_text(boolean.read_text().replace('"version": 1', '"version": true'))
        mismatch = claims / ("a" * 64 + ".json")
        mismatch.write_text(json.dumps({"version": 1, "session": str(self.root / "other.jsonl"), "pid": self.pid,
                                        "started": "x", "state": "idle", "prs": [], "updated_at": 1}))
        relative = self.legacy_idle("relative.jsonl")
        with_prs = self.legacy_idle(str(self.root / "prs.jsonl"))
        with_prs.write_text(with_prs.read_text().replace('"prs": []', f'"prs": ["{PR}"]'))
        extra = self.legacy_idle(str(self.root / "extra.jsonl"))
        extra.write_text(extra.read_text().replace('"version": 1', '"version": 1, "owner": "someone"'))
        target = self.root / "target.json"
        target.write_text(self.legacy_idle(str(self.root / "linked.jsonl")).read_text())
        link = gate.record_path(self.root, str(self.root / "linked.jsonl"))
        link.unlink()
        link.symlink_to(target)
        pipe = gate.record_path(self.root, str(self.root / "pipe.jsonl"))
        os.mkfifo(pipe)
        idle_with_claim = self.legacy_idle(str(self.root / "claimed.jsonl"))
        idle_with_claim.write_text(idle_with_claim.read_text().replace('"prs": []', '"prs": ["' + PR + '"]'))
        active_empty = self.legacy_idle(str(self.root / "active.jsonl"))
        active_empty.write_text(active_empty.read_text().replace('"idle"', '"active"'))
        notes = claims / "notes.json"
        notes.write_text("{}")
        kept = [minimal, boolean, mismatch, relative, with_prs, extra, link, pipe, notes, idle_with_claim, active_empty]
        snapshot = {p: (p.read_bytes() if p.is_file() and not p.is_symlink() else None) for p in kept if p != pipe}
        for apply in (False, True):
            result = self.prune(apply=apply)
            self.assertEqual((result["pruned"], result["kept"], result["backup"]), (0, len(kept), None))
        self.assertTrue(link.is_symlink() and pipe.exists())
        for path, data in snapshot.items():
            self.assertEqual(path.read_bytes() if data is not None else path.is_symlink(), data if data is not None else True)
        self.assertEqual([p.name for p in self.root.glob("claims-idle-backup-*")], [])

    def test_repeated_prunes_in_the_same_second_never_overwrite_an_earlier_backup(self):
        first = self.legacy_idle(str(self.root / "one.jsonl"))
        first_bytes = first.read_bytes()
        with mock.patch.object(gate.time, "strftime", return_value="claims-idle-backup-frozen-"):
            one = self.prune(apply=True)
            second = self.legacy_idle(str(self.root / "one.jsonl"))
            record = json.loads(second.read_text())
            second.write_text(json.dumps({**record, "pid": self.pid + 1}))
            second_bytes = second.read_bytes()
            two = self.prune(apply=True)
        self.assertNotEqual(one["backup"], two["backup"])
        self.assertEqual((Path(one["backup"]) / first.name).read_bytes(), first_bytes)
        self.assertEqual((Path(two["backup"]) / first.name).read_bytes(), second_bytes)

    def test_prune_idle_never_follows_a_planted_backup_symlink(self):
        outside = self.root / "outside"
        outside.mkdir()
        bystander = outside / self.legacy_idle(str(self.root / "one.jsonl")).name
        bystander.write_text("unrelated")
        (self.root / "claims-idle-backup-frozen-").symlink_to(outside)
        with mock.patch.object(gate.time, "strftime", return_value="claims-idle-backup-frozen-"):
            result = self.prune(apply=True)
        self.assertEqual(bystander.read_text(), "unrelated")
        self.assertEqual(result["pruned"], 1)
        self.assertTrue((Path(result["backup"]) / bystander.name).is_file())

    def test_prune_idle_reports_a_missing_registry_without_creating_state(self):
        empty = Path(self.temp.name) / "fresh"
        for apply in (False, True):
            result = gate.prune_idle(empty, apply=apply)
            self.assertEqual((result["registry"], result["pruned"]), ("missing", 0))
        self.assertFalse(empty.exists())

    def test_prune_idle_refuses_a_linked_claims_directory(self):
        real = self.root / "real-claims"
        (self.root / "claims").rename(real)
        (self.root / "claims").symlink_to(real)
        path = gate.record_path(self.root, str(self.root / "one.jsonl"))
        self.legacy_idle(str(self.root / "one.jsonl"))
        with self.assertRaises(ValueError):
            self.prune(apply=True)
        self.assertTrue((real / path.name).exists())

    def test_prune_idle_waits_for_the_lock_and_keeps_a_session_that_reactivated(self):
        path = gate.record_path(self.root, self.session)
        self.claim()
        active = path.read_text()
        gate.update(self.root, self.session, self.pid, "heartbeat", state="idle")
        self.legacy_idle(self.session)
        reached_lock = threading.Event()
        main = threading.current_thread()
        real_flock = fcntl.flock

        def flock(handle, operation):
            if threading.current_thread() is not main:
                reached_lock.set()
            return real_flock(handle, operation)
        results = []
        with mock.patch.object(gate.fcntl, "flock", flock):
            with (self.root / "write.lock").open("a") as lock:
                real_flock(lock, fcntl.LOCK_EX)
                worker = threading.Thread(target=lambda: results.append(self.prune(apply=True)))
                worker.start()
                self.assertTrue(reached_lock.wait(5))
                # The worker cannot pass its lock call until this handle closes.
                path.write_text(active)
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]["pruned"], 0)
        self.assertTrue(gate.check(self.root, PR, report=False))

    def test_prune_idle_preview_takes_no_lock(self):
        idle = self.legacy_idle(str(self.root / "one.jsonl"))
        results = []
        with (self.root / "write.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            worker = threading.Thread(target=lambda: results.append(self.prune()))
            worker.start()
            worker.join(5)
            alive = worker.is_alive()
        worker.join(5)
        self.assertFalse(alive)
        self.assertEqual(results[0]["pruned"], 1)
        self.assertTrue(idle.exists())

    def test_prune_idle_apply_locks_once_per_moved_record(self):
        for name in ("one", "two", "three"):
            self.legacy_idle(str(self.root / (name + ".jsonl")))
        self.claim()
        calls = []
        real_flock = fcntl.flock

        def flock(handle, operation):
            calls.append(operation)
            return real_flock(handle, operation)
        with mock.patch.object(gate.fcntl, "flock", flock):
            self.assertEqual(self.prune()["pruned"], 3)
            self.assertEqual(calls, [])
            self.assertEqual(self.prune(apply=True)["pruned"], 3)
        self.assertEqual(calls, [fcntl.LOCK_EX] * 3)

    def test_prune_idle_keeps_ambiguous_encoded_or_hard_linked_records(self):
        duplicate = self.legacy_idle(str(self.root / "dup.jsonl"))
        duplicate.write_text(duplicate.read_text().replace("{", '{"state": "active", "prs": ["' + PR + '"], ', 1))
        wide = self.legacy_idle(str(self.root / "wide.jsonl"))
        wide.write_bytes(wide.read_text().encode("utf-16"))
        linked = self.legacy_idle(str(self.root / "linked-file.jsonl"))
        os.link(linked, self.root / "alias")
        kept = (duplicate, wide, linked)
        before = {p: p.read_bytes() for p in kept}
        for apply in (False, True):
            result = self.prune(apply=apply)
            self.assertEqual((result["pruned"], result["backup"]), (0, None))
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)

    def test_prune_idle_keeps_malformed_values_and_still_moves_later_valid_records(self):
        good = self.legacy_idle(str(self.root / "good.jsonl"))
        template = good.read_text()
        samples = {"huge number": template.replace("1.5", "1" + "0" * 400),
                   "lone surrogate": template.replace(str(self.root / "good.jsonl"), "/\\ud800"),
                   "deep nesting": '[' * 10000 + ']' * 10000}
        planted = []
        # Names of 63 zeros sort before any hash, so the valid record is always scanned last.
        for index, text in enumerate(samples.values(), 1):
            path = self.root / "claims" / ("0" * 63 + str(index) + ".json")
            path.write_text(text)
            planted.append(path)
        for apply in (False, True):
            result = self.prune(apply=apply)
            self.assertEqual((result["pruned"], result["kept"]), (1, 3))
        self.assertTrue(all(p.exists() for p in planted))
        self.assertTrue((Path(result["backup"]) / good.name).is_file())

    def test_dangling_claim_link_is_a_lookup_failure_that_warns_and_allows(self):
        self.claim()
        link = self.root / "claims" / ("e" * 64 + ".json")
        link.symlink_to(self.root / "missing-target.json")
        with mock.patch.object(gate, "native", return_value=0) as notify:
            self.assertFalse(gate.check(self.root, PR))
        self.assertIn(gate.WARNING, notify.call_args.args[0])
        self.assertTrue(link.is_symlink())

    def test_idle_heartbeat_recreates_a_missing_claims_folder(self):
        shutil.rmtree(self.root / "claims")
        gate.update(self.root, self.session, self.pid, "heartbeat", state="idle")
        self.assertEqual(list((self.root / "claims").iterdir()), [])
        self.assertEqual(gate.active_prs(self.root), set())

    def test_prune_idle_keeps_identity_values_the_writer_cannot_produce(self):
        kept = []
        for index, change in enumerate(({"started": "   "}, {"started": "\ud800"}, {"started": "a\x00b"})):
            session = str(self.root / f"identity-{index}.jsonl")
            path = self.legacy_idle(session)
            path.write_text(json.dumps({**json.loads(path.read_text()), **change}))
            kept.append(path)
        nul_session = "/abc\x00d"
        path = gate.record_path(self.root, nul_session)
        path.write_text(json.dumps({"version": 1, "session": nul_session, "pid": self.pid, "started": "x",
                                    "state": "idle", "prs": [], "updated_at": 1.5}))
        kept.append(path)
        good = self.legacy_idle(str(self.root / "good-identity.jsonl"))
        before = {p: p.read_bytes() for p in kept}
        for apply in (False, True):
            result = self.prune(apply=apply)
            self.assertEqual((result["pruned"], result["kept"]), (1, 4))
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse(good.exists())

    def test_claim_recreated_during_a_failed_read_is_skipped_not_a_lookup_failure(self):
        self.claim()
        other = self.session + ".two"
        gate.update(self.root, other, self.pid, "claim", PR + "9")
        target = gate.record_path(self.root, other)
        real = Path.read_text
        fired = []

        def interleave(path, *args, **kwargs):
            if path == target and not fired:
                fired.append(True)
                gate.update(self.root, other, self.pid, "heartbeat", state="idle")
                gate.update(self.root, other, self.pid, "claim", PR + "9")
                raise FileNotFoundError(str(path))
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", interleave), mock.patch.object(gate, "native", return_value=0) as notify:
            self.assertTrue(gate.check(self.root, PR))
        self.assertEqual(fired, [True])
        notify.assert_not_called()

    def test_prune_idle_cli_apply_moves_the_record_and_keeps_its_bytes(self):
        idle = self.legacy_idle(str(self.root / "apply.jsonl"))
        original = idle.read_bytes()
        env = {**os.environ, "HOME": str(self.root)}
        out = subprocess.run([sys.executable, str(Path(gate.__file__)), "--state-root", str(self.root), "prune-idle", "--apply"],
                             check=True, capture_output=True, text=True, env=env).stdout
        result = json.loads(out)
        self.assertEqual(result["pruned"], 1)
        self.assertFalse(idle.exists())
        self.assertEqual((Path(result["backup"]) / idle.name).read_bytes(), original)

    def test_prune_idle_cli_defaults_to_preview(self):
        idle = self.legacy_idle(str(self.root / "cli.jsonl"))
        env = {**os.environ, "HOME": str(self.root)}
        out = subprocess.run([sys.executable, str(Path(gate.__file__)), "--state-root", str(self.root), "prune-idle"],
                             check=True, capture_output=True, text=True, env=env).stdout
        self.assertEqual(json.loads(out)["pruned"], 1)
        self.assertTrue(idle.exists())

    def test_expiry_boundary_and_future_heartbeat_fail_open(self):
        self.claim()
        data = json.loads(gate.record_path(self.root, self.session).read_text())
        self.assertIn(PR, gate.active_prs(self.root, now=data["updated_at"] + gate.MAX_AGE))
        for now in (data["updated_at"] + gate.MAX_AGE + .01, data["updated_at"] - 1):
            with self.subTest(now=now), mock.patch.object(gate.time, "time", return_value=now), mock.patch.object(gate, "native", return_value=0) as notify:
                self.assertFalse(gate.check(self.root, PR))
                self.assertIn(gate.WARNING, notify.call_args.args[0])
                (self.root / "health.json").unlink()

    def test_heartbeat_written_during_a_scan_keeps_ownership_without_a_warning(self):
        self.claim()
        record = gate.record_path(self.root, self.session)
        claimed_at = json.loads(record.read_text())["updated_at"]
        real = Path.read_text
        beats = []

        def beat_before_the_scan_reads(path, *args, **kwargs):
            if path == record and not beats:
                beats.append(path)
                gate.update(self.root, self.session, self.pid, "heartbeat")
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", beat_before_the_scan_reads), mock.patch.object(gate, "native", return_value=0) as notify:
            self.assertTrue(gate.check(self.root, PR))
        self.assertEqual(len(beats), 1)
        self.assertGreater(json.loads(record.read_text())["updated_at"], claimed_at)
        notify.assert_not_called()
        self.assertEqual(json.loads((self.root / "health.json").read_text())["error"], "")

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

    def install_fake_router(self):
        capture = self.root / "router.jsonl"
        router = self.root / "job-alert"
        router.write_text(f"#!{sys.executable}\nimport json,sys\nopen({str(capture)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
        router.chmod(0o755)
        notifier = self.root / "terminal-notifier"
        notifier.write_text("#!/bin/sh\nexit 0\n")
        notifier.chmod(0o755)
        return capture, mock.patch.object(gate, "JOB_ALERT", router), mock.patch.object(gate, "NATIVE", str(notifier)), notifier

    def test_outage_alerts_as_failure_and_the_clear_as_recovered_through_the_router(self):
        capture, router, native_patch, notifier = self.install_fake_router()
        with router, native_patch:
            gate.health(self.root, "lookup failed")
            gate.health(self.root, "")
        failure, recovered = [json.loads(line) for line in capture.read_text().splitlines()]
        self.assertEqual(failure[failure.index("--kind") + 1], "failure")
        self.assertEqual(failure[failure.index("--source") + 1], "agent-activity-health")
        self.assertRegex(failure[failure.index("--id") + 1], r"^failure-\d+-[0-9a-f]{8}$")
        self.assertEqual(failure[failure.index("--") + 1:][0], str(notifier))
        self.assertIn(gate.WARNING, failure)
        self.assertEqual(recovered[recovered.index("--kind") + 1], "recovered")
        self.assertEqual(recovered[recovered.index("--id") + 1], "recovered-" + failure[failure.index("--id") + 1])
        self.assertEqual(recovered[recovered.index("--") + 1:], [str(notifier), "-remove", gate.HEALTH_GROUP])
        self.assertFalse(json.loads((self.root / "health.json").read_text())["warned"])

    def test_recovered_id_matches_the_failure_after_a_multi_check_outage(self):
        capture, router, native_patch, notifier = self.install_fake_router()
        with router, native_patch, mock.patch.object(gate.time, "time", side_effect=[1000.0, 1060.0, 1120.0, 1180.0]):
            gate.health(self.root, "lookup failed")
            gate.health(self.root, "lookup failed")
            gate.health(self.root, "lookup failed")
            gate.health(self.root, "")
        failure, recovered = [json.loads(line) for line in capture.read_text().splitlines()]
        self.assertTrue(failure[failure.index("--id") + 1].startswith("failure-1000-"))
        self.assertEqual(recovered[recovered.index("--id") + 1], "recovered-" + failure[failure.index("--id") + 1])

    def test_two_outages_in_the_same_second_get_their_own_ids(self):
        # Review finding: the inbox records a request id once, so a second outage in the same second was dropped.
        capture, router, native_patch, notifier = self.install_fake_router()
        with router, native_patch, mock.patch.object(gate.time, "time", return_value=1000.0):
            for error in ("lookup failed", "", "lookup failed again", ""):
                gate.health(self.root, error)
        ids = [call[call.index("--id") + 1] for call in map(json.loads, capture.read_text().splitlines())]
        self.assertEqual(len(ids), 4)
        self.assertNotEqual(ids[0], ids[2])
        self.assertEqual(ids[1], "recovered-" + ids[0])
        self.assertEqual(ids[3], "recovered-" + ids[2])

    def run_health_through_scripted_router(self, errors, outcomes):
        """Run health() once for each error, or the scheduled recheck for None, through a router that records
        its arguments, then acts on outcomes[attempt]: "fail" exits 1 and "hang" outlasts the one-second
        limit; later attempts succeed. The clock moves a minute for each reading."""
        capture = self.root / "router.jsonl"
        router = self.root / "job-alert"
        router.write_text(
            f"#!{sys.executable}\nimport json,sys,time\n"
            f"log = open({str(capture)!r}, 'a+')\nlog.seek(0)\nattempt = len(log.readlines())\n"
            "log.write(json.dumps(sys.argv[1:]) + '\\n')\nlog.close()\n"
            f"outcome = {outcomes!r}[attempt] if attempt < {len(outcomes)} else 'ok'\n"
            "if outcome == 'fail': sys.exit(1)\n"
            "if outcome == 'hang': time.sleep(5)\n")
        router.chmod(0o755)
        notifier = self.root / "terminal-notifier"
        notifier.write_text("#!/bin/sh\nexit 0\n")
        notifier.chmod(0o755)
        with mock.patch.object(gate, "JOB_ALERT", router), mock.patch.object(gate, "NATIVE", str(notifier)), \
                mock.patch.object(gate.time, "time", side_effect=(1000.0 + 60 * n for n in itertools.count())):
            for error in errors:
                if error is None:
                    gate.recheck(self.root, scheduled=True)
                else:
                    gate.health(self.root, error)
        calls = [json.loads(line) for line in capture.read_text().splitlines()]
        return [call[call.index("--kind") + 1] for call in calls], [call[call.index("--id") + 1] for call in calls]

    def test_warning_retries_keep_the_outage_id_after_a_failed_or_slow_router(self):
        # Review finding: a router can take the alert and still fail or time out, so a retry must reuse the
        # id the inbox may already hold, and the clear must name it.
        kinds, ids = self.run_health_through_scripted_router(
            ["lookup failed", "lookup failed", "lookup failed", ""], ["fail", "hang"])
        self.assertEqual(kinds, ["failure", "failure", "failure", "recovered"])
        self.assertTrue(ids[0].startswith("failure-1000-"))
        self.assertEqual(ids[1:3], [ids[0], ids[0]])
        self.assertEqual(ids[3], "recovered-" + ids[0])
        self.assertFalse(json.loads((self.root / "health.json").read_text())["warned"])

    def test_outage_after_a_failed_clear_gets_its_own_warning_and_id(self):
        # Review: a clear the router failed may still have removed the warning or reached the inbox, so the
        # next outage must warn again under a new id, and a warning that then times out must be retried.
        kinds, ids = self.run_health_through_scripted_router(
            ["lookup failed", "", "lookup failed again", "lookup failed again", ""], ["ok", "fail", "hang"])
        self.assertEqual(kinds, ["failure", "recovered", "failure", "failure", "recovered"])
        self.assertEqual(ids[1], "recovered-" + ids[0])
        self.assertNotEqual(ids[2], ids[0])
        self.assertEqual(ids[3], ids[2])
        self.assertEqual(ids[4], "recovered-" + ids[2])
        state = json.loads((self.root / "health.json").read_text())
        self.assertFalse(state["warned"])
        self.assertFalse(state["cleanup_pending"])

    def test_a_failed_clear_still_goes_out_after_a_later_outage_recovers(self):
        # Review finding: a later outage must not drop an earlier outage's failed clear, and the scheduled
        # recheck must keep running until that clear has gone out.
        kinds, ids = self.run_health_through_scripted_router(
            ["lookup failed", "", "lookup failed again", "", None], ["ok", "fail"])
        self.assertEqual(kinds, ["failure", "recovered", "failure", "recovered", "recovered"])
        self.assertNotEqual(ids[2], ids[0])
        self.assertEqual(ids[3], "recovered-" + ids[2])
        self.assertEqual(ids[4], "recovered-" + ids[0])
        self.assertEqual(json.loads((self.root / "health.json").read_text())["pending_clears"], [])
        self.assertEqual(json.loads((self.root / "recheck.json").read_text())["status"], "healthy")

    def test_missing_notifier_starts_no_router_and_leaves_the_warning_unsent(self):
        # Review concern: with the router installed, a missing terminal-notifier still fails the warning as it
        # does without the router; the router is not started and the warning is not recorded as shown.
        log = self.root / "router.log"
        router = self.root / "job-alert"
        router.write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\n")
        router.chmod(0o755)
        real_is_file = Path.is_file

        def is_file(path):
            return str(path) != "/usr/local/bin/terminal-notifier" and real_is_file(path)
        with mock.patch.object(gate, "JOB_ALERT", router), mock.patch.object(gate, "NATIVE", str(self.root / "missing")), \
                mock.patch.object(Path, "is_file", is_file):
            gate.health(self.root, "lookup failed")
        self.assertFalse(log.exists())
        state = json.loads((self.root / "health.json").read_text())
        self.assertFalse(state["warned"])
        self.assertIn("terminal-notifier is unavailable", state["delivery_error"])

    def test_router_that_cannot_start_sends_the_warning_natively_once(self):
        # route_alert's contract: a router that cannot be started falls back to the native call.
        # The stand-in notifier keeps the start attempt reachable where Homebrew's notifier is absent, as in CI.
        router = self.root / "job-alert"
        router.write_text("#!/bin/sh\nexit 0\n")
        router.chmod(0o644)
        notifier = self.root / "terminal-notifier"
        notifier.write_text("#!/bin/sh\nexit 0\n")
        notifier.chmod(0o755)
        with mock.patch.object(gate, "JOB_ALERT", router), mock.patch.object(gate, "NATIVE", str(notifier)), \
                mock.patch.object(gate.subprocess, "Popen", wraps=subprocess.Popen) as start, \
                mock.patch.object(gate, "native", return_value=0) as notify:
            gate.health(self.root, "lookup failed")
        self.assertEqual(start.call_args.args[0][0], str(router))
        notify.assert_called_once_with(["-title", "PR notification filter", "-message", gate.WARNING,
                                        "-group", gate.HEALTH_GROUP], timeout=1)
        self.assertTrue(json.loads((self.root / "health.json").read_text())["warned"])

    def use_router(self, script):
        """Install a real router script and a notifier that logs each call; returns a reader of those calls."""
        log = self.root / "native.log"
        router = self.root / "job-alert"
        notifier = self.root / "terminal-notifier"
        for path, text in ((router, script), (notifier, f"#!/bin/sh\necho \"$*\" >> '{log}'\n")):
            path.write_text(text)
            path.chmod(0o755)
        for name, value in (("JOB_ALERT", router), ("NATIVE", str(notifier)), ("ROOT", self.root)):
            patcher = mock.patch.object(gate, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        def calls():
            lines = log.read_text().splitlines() if log.exists() else []
            log.unlink(missing_ok=True)
            return lines
        return calls

    def allow_slow_starts(self):
        """Give an alert ten seconds: a busy computer can need more than its one second to start a real program."""
        route = gate.route_alert
        patcher = mock.patch.object(gate, "route_alert", lambda *args, timeout: route(*args, timeout=10))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_router_that_env_cannot_run_warns_and_clears_natively_once(self):
        self.allow_slow_starts()
        for status, interpreter in ((127, "no-such-python3"), (126, "/etc/hosts")):
            with self.subTest(env_exit=status):
                calls = self.use_router(f"#!/usr/bin/env {interpreter}\n")
                with self.assertLogs(gate.LOGGER, "WARNING") as logs:
                    for error in ("lookup failed", "lookup failed", "", ""):
                        gate.health(self.root, error)
                self.assertEqual(calls(), [
                    f"-title PR notification filter -message {gate.WARNING} -group {gate.HEALTH_GROUP}",
                    f"-remove {gate.HEALTH_GROUP}"])
                self.assertIn(f"job-alert did not start (exit {status})", logs.output[0])
                state = json.loads((self.root / "health.json").read_text())
                self.assertFalse(state["warned"])
                self.assertFalse(state["cleanup_pending"])

    def test_router_that_ran_is_not_followed_by_a_native_warning(self):
        self.allow_slow_starts()
        # The router passes on its notifier's status, so it can exit like env after it queued the alert.
        # Only env's own error, before any other output, proves that it never ran.
        for status, errors in ((127, ""), (126, "terminal-notifier: line 2: cannot execute\n"),
                               (127, "notifier failed\nenv: ruby: No such file or directory\n"),
                               (3, "env: python3: No such file or directory\n")):
            with self.subTest(router_exit=status, errors=errors):
                calls = self.use_router(f"#!/bin/sh\ncat >&2 <<'END'\n{errors}END\nexit {status}\n")
                gate.health(self.root, "lookup failed")
                self.assertEqual(calls(), [])
                self.assertFalse(json.loads((self.root / "health.json").read_text())["warned"])

    def test_router_that_writes_more_than_a_pipe_holds_still_delivers(self):
        self.allow_slow_starts()
        calls = self.use_router("#!/bin/sh\nhead -c 1048576 /dev/zero | tr '\\0' x >&2\nexit 0\n")
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            gate.health(self.root, "lookup failed")
        self.assertTrue(json.loads((self.root / "health.json").read_text())["warned"])
        self.assertEqual(calls(), [])
        self.assertEqual(len(errors.getvalue()), 1048576)

    def test_alert_goes_out_natively_when_no_file_can_hold_the_router_errors(self):
        self.allow_slow_starts()
        calls = self.use_router("#!/bin/sh\nexit 3\n")
        with mock.patch.object(gate.tempfile, "tempdir", str(self.root / "missing")):
            gate.health(self.root, "lookup failed")
        self.assertEqual(calls(), [f"-title PR notification filter -message {gate.WARNING} -group {gate.HEALTH_GROUP}"])

    def test_program_the_router_leaves_running_does_not_hold_up_the_alert(self):
        self.allow_slow_starts()
        self.use_router("#!/bin/sh\nsleep 30 &\necho $! > \"$0.pid\"\necho 'router note' >&2\nexit 0\n")
        started = time.monotonic()
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            gate.health(self.root, "lookup failed")
        self.addCleanup(os.kill, int((self.root / "job-alert.pid").read_text()), signal.SIGKILL)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(errors.getvalue(), "router note\n")
        self.assertTrue(json.loads((self.root / "health.json").read_text())["warned"])

    def test_slow_router_still_leaves_the_original_alert_inside_the_producer_deadline(self):
        # README: the notifier adapter sends the warning and the original alert within the producer's ten-second deadline.
        (self.root / "claims/bad.json").write_text("null")
        log = self.root / "native.jsonl"
        notifier = self.root / "terminal-notifier"
        notifier.write_text(f"#!{sys.executable}\nimport json,sys\nopen({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
        notifier.chmod(0o755)
        router = self.root / "job-alert"
        router.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
        router.chmod(0o755)
        args = ["notifier", "-title", "Original PR alert", "-message", PR]
        with mock.patch.object(gate, "JOB_ALERT", router), mock.patch.object(gate, "NATIVE", str(notifier)), mock.patch.object(gate, "ROOT", self.root):
            started = time.monotonic()
            self.assertEqual(gate.main(args), 0)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10)
        self.assertEqual([json.loads(line) for line in log.read_text().splitlines()], [args[1:]])
        health = json.loads((self.root / "health.json").read_text())
        self.assertFalse(health["warned"])
        self.assertIn("timed out", health["delivery_error"])

    def test_a_router_timeout_also_stops_the_notifier_the_router_started(self):
        # Review finding: job-alert runs the native call as its own child, so a notifier left running after
        # the router's timeout could later remove a newer outage's warning. README: the warning and the
        # original alert still fit the producer's ten-second deadline.
        (self.root / "claims/bad.json").write_text("null")
        started = self.root / "notifier.pid"
        log = self.root / "native.log"
        router = self.root / "job-alert"
        router.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\n"$@"\n')
        router.chmod(0o755)
        notifier = self.root / "terminal-notifier"
        notifier.write_text(
            f"#!/bin/sh\ncase \" $* \" in *\" -group \"*) echo $$ > '{started}'; exec sleep 30;; esac\n"
            f"echo \"$*\" >> '{log}'\n")
        notifier.chmod(0o755)
        args = ["notifier", "-title", "Original PR alert", "-message", PR]
        with mock.patch.object(gate, "JOB_ALERT", router), mock.patch.object(gate, "NATIVE", str(notifier)), \
                mock.patch.object(gate, "ROOT", self.root):
            begun = time.monotonic()
            self.assertEqual(gate.main(args), 0)
            elapsed = time.monotonic() - begun
        child = int(started.read_text())

        def running():
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return False
            return True

        # The stopped notifier's parent is gone, so init reaps it a moment later; until then it still answers kill -0.
        deadline = time.monotonic() + 5
        while running() and time.monotonic() < deadline:
            time.sleep(0.05)
        left_running = running()
        if left_running:
            os.kill(child, 9)
        self.assertFalse(left_running)
        self.assertLess(elapsed, 10)
        self.assertEqual(log.read_text().splitlines(), [" ".join(args[1:])])
        state = json.loads((self.root / "health.json").read_text())
        self.assertFalse(state["warned"])
        self.assertIn("timed out", state["delivery_error"])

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
