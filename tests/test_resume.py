"""Event-driven quota handoff: fresh observations, ordinary waits and atomic admission."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from xuanzhi.kernel import Store, DomainError
from xuanzhi.recovery import backup, inspect_backup


class ResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "team.sqlite"
        self.now = 200
        self.db = Store(self.path, clock=lambda: self.now)
        self.addCleanup(self.db.close)
        self.meta = dict(scope="worker:quota", reset_at_s=200, checkpoint_ref="work:27",
                         reason="quota_window", opt_in=True, effect="not_started")
        self.db.create("job", "示例", key="create")
        for rev, step in enumerate(("intake", "planning", "planned"), 1):
            self.db.transition("job", step, expected=rev, key=step)

    def park(self, **changes):
        self.db.transition("job", "waiting_resource", expected=4, key="wait", evidence={**self.meta, **changes})

    def signal(self, **changes):
        return {**dict(scope="worker:quota", observed_at_s=200, available=True,
                       wait_hash=self.db.handoff("job")["integrity"]["head_hash"]), **changes}

    def resume(self, signal=None, key="resume", owner="next"):
        return self.db.resume("job", owner, ttl=20, key=key, signal=self.signal() if signal is None else signal)

    def test_wait_confirm_take_once_and_never_issue_another_go_ahead(self):
        self.park()
        signal = self.signal()
        self.now = 199
        self.assertEqual(self.resume(signal)["action"], "wait")
        self.now = 200
        with Store(self.path, readonly=True, clock=lambda: self.now) as ro:
            status = ro.resume_status("job")
            self.assertEqual((status["action"], status["wait_hash"]), ("check_quota", signal["wait_hash"]))
            with self.assertRaises(DomainError):
                ro.resume("job", "writer", signal=signal, key="x", ttl=5)
        result = self.resume(signal)
        self.assertEqual((result["action"], result["revision"], result["checkpoint_ref"]), ("resumed", 6, "work:27"))
        self.assertEqual(result["lease"], self.db.lease("job"))
        self.assertEqual(self.db.get("job")["state"], "running")
        self.assertEqual(self.resume(signal)["action"], "recorded")
        with self.assertRaises(DomainError):
            self.resume(signal, owner="another")
        self.now += 20
        self.assertEqual(self.resume(signal, key="different")["action"], "reconcile")
        self.assertEqual(self.resume(signal)["action"], "recorded")
        self.assertEqual(self.db.queue("reconcile")["total"], 1)
        self.assertEqual(self.db.verify("job")["event_count"], 6)
        frozen = self.path.with_name("snapshot.sqlite")
        backup(self.path, frozen)
        self.assertEqual(inspect_backup(frozen)["event_count"], 6)

    def test_unknown_external_effect_requires_reconciliation_even_if_available(self):
        self.park(effect="unknown")
        self.assertEqual(self.resume()["action"], "reconcile")
        self.assertEqual(self.db.lease("job")["state"], "unmanaged")

    def test_unstructured_limits_or_missing_opt_in_never_resume(self):
        for n, metadata in enumerate((dict(reason="rate_limit"), dict(reason="billing"),
                                      dict(reset_at_s=True), dict(opt_in=1), dict(scope="  "),
                                      dict(scope="bad\x00"), dict(checkpoint_ref="\x00"),
                                      dict(checkpoint_ref=None), dict(reset_at_s=0))):
            with self.subTest(metadata=metadata):
                if not n:
                    self.park(**metadata)
                else:
                    rev = self.db.get("job")["revision"]
                    self.db.transition("job", "running", expected=rev, key=f"move:{n}")
                    self.db.transition("job", "waiting_resource", expected=rev+1,
                                       key=f"wait:{n}", evidence={**self.meta, **metadata})
                self.assertEqual(self.resume()["action"], "hold")
                self.assertEqual(self.db.lease("job")["state"], "unmanaged")

    def test_stale_wait_or_stop_always_wins_against_late_callback(self):
        self.park()
        first = self.signal()
        self.db.transition("job", "running", expected=5, key="move")
        self.db.transition("job", "waiting_resource", expected=6, key="wait2", evidence=self.meta)
        self.assertEqual(self.resume(first)["action"], "hold")
        latest = self.signal()
        self.db.transition("job", "cancelled", expected=7, key="stop")
        self.assertEqual(self.resume(latest)["action"], "hold")
        self.assertEqual(self.db.lease("job")["state"], "unmanaged")

    def test_bad_scope_or_stale_unavailable_or_malformed_signal(self):
        self.park()
        self.assertEqual(self.resume(self.signal(scope="other"))["action"], "hold")
        self.assertEqual(self.resume(self.signal(available=False))["action"], "wait")
        for field in (dict(observed_at_s=True), dict(available=1), dict(extra="x"),
                      dict(wait_hash="bad"), dict(scope=" ")):
            with self.assertRaises(DomainError):
                self.resume(self.signal(**field))
        for observed in (199, 201):
            self.assertEqual(self.resume(self.signal(observed_at_s=observed))["action"], "check_quota")
        self.now = 261
        self.assertEqual(self.resume()["action"], "check_quota")
        self.assertEqual(self.db.get("job")["revision"], 5)
        self.assertEqual(self.db.lease("job")["state"], "unmanaged")
        self.assertEqual(self.resume(self.signal(observed_at_s=201))["action"], "resumed")

    def test_active_lease_holds_until_expiry(self):
        self.park()
        signal = self.signal()
        self.db.claim("job", "first", key="lease", ttl=2)
        self.assertEqual(self.resume(signal)["action"], "in_use")
        self.now += 2
        self.assertEqual(self.resume(signal)["lease"]["fence"], 2)

    def test_no_orphan_lease_if_transition_fails(self):
        self.park()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TRIGGER refuse BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.resume()
        self.assertEqual(self.db.get("job")["revision"], 5)
        self.assertEqual(self.db.lease("job")["state"], "unmanaged")

    def test_after_corruption_no_lease_is_issued(self):
        self.park()
        signal = self.signal()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tasks SET title='modified'")
        with self.assertRaises(DomainError):
            self.resume(signal)
        self.assertEqual(self.db.lease("job")["state"], "unmanaged")

    def test_real_cli_multi_process_replay(self):
        import time
        self.park(reset_at_s=int(time.time()) - 1)
        args = [sys.executable, "-m", "xuanzhi", "--db", str(self.path)]
        status = json.loads(subprocess.check_output([*args, "resume-status", "job"]))
        self.assertEqual(status["action"], "check_quota")
        payload = json.dumps(self.signal(observed_at_s=int(time.time())))
        def take(w):
            return json.loads(subprocess.check_output([*args, "resume", "job", w, "--key", w,
                                                       "--ttl", "300", "--signal", payload], timeout=30))
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(take, ["a", "b", "c"] * 2))
        self.assertEqual(sorted(result["action"] for result in results),
                         ["in_use"] * 4 + ["recorded", "resumed"])
        self.assertEqual(self.db.verify("job")["event_count"], 6)

    def test_never_accept_observations_predating_the_wait(self):
        self.park(reset_at_s=100)
        self.assertEqual(self.db.resume_status("job")["wait_at_s"], 200)
        self.assertEqual(self.resume(self.signal(observed_at_s=155))["action"], "check_quota")
        self.assertEqual(self.db.get("job")["revision"], 5)
        self.assertEqual(self.resume()["action"], "resumed")

    def test_prior_denial_survives_restart_and_same_second_is_not_positive(self):
        self.park()
        self.now = 203
        signal = self.signal(observed_at_s=202, available=False)
        self.assertEqual(self.resume(signal)["action"], "wait")
        self.assertEqual(self.resume(self.signal(observed_at_s=201, available=False))["action"], "wait")
        with Store(self.path, clock=lambda: self.now) as new:
            for t in (201, 202):
                result = new.resume("job", "another", ttl=30, key=f"new{t}",
                                    signal=self.signal(observed_at_s=t))
                self.assertEqual(result["action"], "wait")
            self.assertEqual(new.lease("job")["state"], "unmanaged")
        frozen = self.path.with_name("negative.sqlite")
        backup(self.path, frozen)
        self.assertEqual(inspect_backup(frozen)["event_count"], 5)
        self.assertEqual(self.resume(self.signal(observed_at_s=203))["action"], "resumed")
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM quota_denials").fetchone()[0], 0)

    def test_released_worker_does_not_erase_a_denial(self):
        self.park()
        self.db.claim("job", "first", key="lease", ttl=2)
        self.assertEqual(self.resume(self.signal(available=False))["action"], "in_use")
        self.now += 2
        self.assertEqual(self.resume()["action"], "wait")
        self.assertEqual(self.resume(self.signal(observed_at_s=self.now))["action"], "resumed")

    def test_denial_cannot_leak_to_another_wait(self):
        self.park()
        self.assertEqual(self.resume(self.signal(available=False))["action"], "wait")
        self.db.transition("job", "running", expected=5, key="move")
        self.db.transition("job", "waiting_resource", expected=6, key="park-again", evidence=self.meta)
        self.assertEqual(self.resume()["action"], "resumed")

    def test_v2_readonly_backup_migration_and_failed_ddl_rollback(self):
        from unittest.mock import patch
        self.park()
        checkpoint = self.db.handoff("job")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE quota_denials")
            db.execute("PRAGMA user_version = 2")
        original = self.path.read_bytes()
        frozen = self.path.with_name("legacy.sqlite")
        self.assertEqual(backup(self.path, frozen)["schema_version"], 2)
        with Store(self.path, readonly=True, clock=lambda: self.now) as ro:
            self.assertEqual(ro.handoff("job"), checkpoint)
            self.assertEqual(ro.resume_status("job")["action"], "check_quota")
            self.assertEqual(self.path.read_bytes(), original)
            check = Store._require_schema
            def reject_upgrade(store, version):
                check(store, version)
                if version == 3:
                    raise DomainError("simulated failure after DDL")
            with patch.object(Store, "_require_schema", reject_upgrade):
                with self.assertRaises(DomainError):
                    Store(self.path)
            with closing(sqlite3.connect(self.path)) as db, db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
                self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='quota_denials'").fetchone())
            with Store(self.path, clock=lambda: self.now) as upgraded:
                self.assertEqual(upgraded.handoff("job"), checkpoint)
                self.assertEqual(upgraded.resume("job", "a", ttl=10, key="ok",
                                                 signal=self.signal())["action"], "resumed")
                self.assertEqual(ro.resume_status("job")["action"], "in_use")

    def test_no_model_demo(self):
        from examples.continuation import trial
        self.assertEqual(trial(self.path.parent), dict(
            before_reset="wait", after_reset="check_quota", verification="completed",
            duplicate_event="recorded", ledger_verified=True))
