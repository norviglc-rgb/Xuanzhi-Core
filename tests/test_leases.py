"""Durable fenced leases: real SQLite transactions, migration and process races."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from xuanzhi.kernel import DomainError, Store, _SCHEMA, _SCHEMA_V1, _APPLICATION_ID


class Clock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class LeaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "lease.sqlite"
        self.clock = Clock()
        self.store = Store(self.path, clock=self.clock)
        self.addCleanup(self.store.close)
        self.created = self.store.create("T", "验证租约", key="create")

    def test_historical_receipts_do_not_reactivate_and_fences_survive_restart(self):
        self.assertEqual(self.store.lease("T"), {"task_id": "T", "state": "unmanaged", "owner": None,
                                                "fence": None, "expires_at_ms": None})
        self.store.transition("T", "intake", expected=1, key="unmanaged")
        first = self.store.claim("T", "甲", ttl=10, key="claim-first")
        self.assertEqual(first, {"task_id": "T", "state": "active", "owner": "甲", "fence": 1,
                                "expires_at_ms": 1_010_000})
        self.assertEqual(self.store.lease("T"), first)
        for kwargs in ({"actor": "甲"}, {"actor": "乙", "fence": 1}, {"actor": "甲", "fence": 2}, {}):
            with self.assertRaises(DomainError):
                self.store.transition("T", "planning", expected=2, key="planning", **kwargs)
        planning = self.store.transition("T", "planning", expected=2, key="planning", actor="甲", fence=1)
        self.assertEqual(self.store.events("T")[-1]["fence"], 1)
        self.assertNotIn("fence", self.store.events("T")[1])
        self.assertEqual(self.store.verify("T")["revision"], 3)
        self.assertEqual(self.store.claim("T", "甲", ttl=10, key="claim-first"), first)
        for owner in ("甲", "乙"):
            with self.assertRaises(DomainError):
                self.store.claim("T", owner, ttl=10, key="active-conflict")
        self.clock.advance(4)
        renewed = self.store.renew("T", "甲", fence=1, ttl=10, key="renew-first")
        self.assertEqual(renewed["expires_at_ms"], 1_014_000)
        # A renewal may extend but cannot shorten the lease.
        self.assertEqual(self.store.renew("T", "甲", fence=1, ttl=1, key="short")['expires_at_ms'], 1_014_000)
        self.clock.advance(10)
        self.assertEqual(self.store.lease("T")["state"], "expired")
        for operation in (
            lambda: self.store.transition("T", "planned", expected=3, actor="甲", key="new", fence=1),
            lambda: self.store.transition("T", "planned", expected=3, key="new"),
            lambda: self.store.renew("T", "甲", fence=1, ttl=5, key="bad-renew"),
            lambda: self.store.release("T", "甲", fence=1, key="bad-release"),
        ):
            with self.assertRaises(DomainError):
                operation()
        with Store(self.path, clock=self.clock) as reopened:
            second = reopened.claim("T", "乙", ttl=10, key="claim-second")
            self.assertEqual(second["fence"], 2)
            # Old commands (including successful task transition) return their
            # original recorded responses without changing current ownership.
            self.assertEqual(reopened.claim("T", "甲", ttl=10, key="claim-first"), first)
            self.assertEqual(reopened.renew("T", "甲", fence=1, ttl=10, key="renew-first"), renewed)
            self.assertEqual(reopened.transition("T", "planning", expected=2, key="planning", actor="甲", fence=1), planning)
            self.assertEqual(reopened.lease("T"), second)
            self.assertEqual(reopened.get("T"), planning)
            for owner, fence in (("甲", 1), ("乙", 1), ("甲", 2)):
                with self.assertRaises(DomainError):
                    reopened.transition("T", "planned", expected=3, actor=owner, fence=fence, key="planned")
            reopened.transition("T", "planned", expected=3, actor="乙", fence=2, key="planned")
            released = reopened.release("T", "乙", fence=2, key="release-second")
            self.assertEqual(released["state"], "released")
            self.assertEqual(released["fence"], 2)
            self.assertEqual(reopened.lease("T"), released)
            with self.assertRaises(DomainError):
                reopened.transition("T", "running", expected=4, key="running")
        with Store(self.path, clock=self.clock) as reopened:
            third = reopened.claim("T", "乙", ttl=10, key="claim-third")
            self.assertEqual(third["fence"], 3)
            self.assertEqual(reopened.release("T", "乙", fence=2, key="release-second"), released)
            self.assertEqual(reopened.lease("T"), third)
            self.assertEqual(reopened.verify("T")["event_count"], 4)
            self.assertEqual(reopened.handoff("T")["recent_events"][-1]["fence"], 2)

    def test_global_key_collision_and_per_task_fence(self):
        with self.assertRaises(DomainError):
            self.store.claim("T", "a", ttl=2, key="create")
        a = self.store.claim("T", "a", ttl=2, key="claim")
        with self.assertRaises(DomainError):
            self.store.create("X", "Other", key="claim")
        with self.assertRaises(DomainError):
            self.store.transition("T", "intake", expected=1, actor="a", fence=1, key="claim")
        for owner, ttl in (("b", 2), ("a", 3)):
            with self.assertRaises(DomainError):
                self.store.claim("T", owner, ttl=ttl, key="claim")
        self.store.create("X", "Other", key="create-X")
        with self.assertRaises(DomainError):
            self.store.claim("X", "a", ttl=2, key="claim")
        with self.assertRaises(DomainError):
            self.store.transition("X", "intake", expected=1, actor="a", fence=1, key="X-intake")
        x = self.store.claim("X", "a", ttl=2, key="claim-X")
        self.assertEqual(a['fence'], 1)
        self.assertEqual(x['fence'], 1)

    def test_validation_and_no_write_readonly(self):
        for ttl in (0, -1, 86401, True, False, 3.5, "3", 2**63):
            with self.assertRaises(DomainError):
                self.store.claim("T", "alice", ttl=ttl, key="invalid")
        for task_id, owner, key in (("missing", "a", "x"), ("T", " ", "x"), ("T", "a", "")):
            with self.assertRaises(DomainError):
                self.store.claim(task_id, owner, ttl=1, key=key)
        with self.assertRaises(DomainError):
            self.store.lease("missing")
        self.store.claim("T", "alice", ttl=2, key="valid")
        for fence in (0, -1, True, 1.0, "1", 2**63):
            for call in (lambda: self.store.renew("T", "alice", fence=fence, ttl=2, key="bad"),
                         lambda: self.store.release("T", "alice", fence=fence, key="bad"),
                         lambda: self.store.transition("T", "intake", expected=1, actor="alice", fence=fence, key="bad")):
                with self.assertRaises(DomainError):
                    call()
        bytes_before = self.path.read_bytes()
        with Store(self.path, clock=self.clock, readonly=True) as read:
            self.assertEqual(read.lease("T"), self.store.lease("T"))
            with self.assertRaises(DomainError):
                read.release("T", "alice", fence=1, key="bad")
            self.assertEqual(read.verify("T")["event_count"], 1)
        self.assertEqual(self.path.read_bytes(), bytes_before)

    def test_atomic_lease_rollback_and_corruption_fail_closed(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("""CREATE TRIGGER reject_lease BEFORE INSERT ON lease_receipts
                BEGIN SELECT RAISE(ABORT,'injected'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.claim("T", "a", ttl=1, key="retry")
        self.assertEqual(self.store.lease("T")["state"], "unmanaged")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP TRIGGER reject_lease")
        a = self.store.claim("T", "a", ttl=1, key="retry")
        self.assertEqual(a['fence'], 1)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE lease_receipts SET response='malformed' WHERE command_key='retry'")
        with self.assertRaises(DomainError):
            self.store.claim("T", "a", ttl=1, key="retry")
        self.assertEqual(self.store.lease("T"), a)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DELETE FROM task_leases WHERE task_id='T'")
        with self.assertRaises(DomainError):
            self.store.lease("T")
        with self.assertRaises(DomainError):
            self.store.transition("T", "intake", expected=1, key="unsafe")

    def test_v1_readonly_and_migration_preserve_exact_history(self):
        old = self.path.with_name("v1.sqlite")
        with Store(old, clock=self.clock) as store:
            store.create("T", "旧账本", key="old-create")
            store.transition("T", "intake", expected=1, key="old-intake")
            prior_events = store.events("T")
            prior_task = store.get("T")
        # Produce exactly the original pre-lease schema and historical records,
        # then read it with the current client before migrating.
        with closing(sqlite3.connect(old)) as conn, conn:
            conn.execute("DROP TABLE quota_denials")
            conn.execute("DROP TABLE lease_receipts")
            conn.execute("DROP TABLE task_leases")
            conn.execute("PRAGMA user_version = 1")
        original = old.read_bytes()
        with Store(old, readonly=True, clock=self.clock) as original_reader:
            self.assertEqual(original_reader.lease("T")["state"], "unmanaged")
            self.assertEqual(original_reader.events("T"), prior_events)
            self.assertEqual(original_reader.queue("intake")["items"][0]["task"], prior_task)
            self.assertEqual(original_reader.queue("reconcile")["total"], 0)
            self.assertTrue(original_reader.verify("T")["ok"])
            sqls = []
            original_reader._db.set_trace_callback(sqls.append)
            try:
                handoff = original_reader.handoff("T")
            finally:
                original_reader._db.set_trace_callback(None)
            self.assertNotIn("lease", handoff)
            self.assertEqual(sum(sql.startswith("SELECT") for sql in sqls), 2)
            self.assertEqual(old.read_bytes(), original)
            with Store(old, clock=self.clock) as upgraded:
                self.assertEqual(upgraded.get("T"), prior_task)
                self.assertEqual(upgraded.events("T"), prior_events)
                self.assertEqual(upgraded.transition("T", "intake", expected=1, key="old-intake"), prior_task)
                a = upgraded.claim("T", "owner", ttl=5, key="post-upgrade")
                self.assertEqual(a['fence'], 1)
                upgraded.transition("T", "planning", expected=2, actor="owner", fence=1, key="fenced-transition")
                self.assertEqual(upgraded.events("T")[:2], prior_events)
                self.assertTrue(upgraded.verify("T")["ok"])
                self.assertEqual(original_reader.lease("T"), a)
        with closing(sqlite3.connect(old)) as conn, conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_invalid_v1_not_adopted_and_failed_migration_rolls_back(self):
        malformed = self.path.with_name("bad-v1.sqlite")
        with closing(sqlite3.connect(malformed)) as conn, conn:
            conn.executescript(_SCHEMA_V1.replace("title TEXT NOT NULL", "title TEXT"))
            conn.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            conn.execute("PRAGMA user_version=1")
        before = malformed.read_bytes()
        for readonly in (True, False):
            with self.assertRaises(DomainError):
                Store(malformed, readonly=readonly)
            self.assertEqual(malformed.read_bytes(), before)
        original = self.path.with_name("valid-v1.sqlite")
        with closing(sqlite3.connect(original)) as conn, conn:
            conn.executescript(_SCHEMA_V1)
            conn.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            conn.execute("PRAGMA user_version=1")
        check = Store._require_schema
        def fail_after_ddl(store, version):
            check(store, version)
            if version == 2:
                raise DomainError("injected migration failure after DDL")
        with patch.object(Store, "_require_schema", fail_after_ddl):
            with self.assertRaises(DomainError):
                Store(original)
        with closing(sqlite3.connect(original)) as conn, conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(names, {"tasks", "events", "receipts"})
        with Store(original) as migrated:
            self.assertEqual(migrated.list_tasks(), [])

    def test_handoff_lease_projection_matches_same_snapshot(self):
        self.store._db.execute("PRAGMA journal_mode=WAL")
        self.assertNotIn("lease", self.store.handoff("T"))
        a = self.store.claim("T", "a", ttl=10, key="claim")
        self.assertEqual(self.store.handoff("T")["lease"], a)
        with Store(self.path, clock=self.clock) as writer, Store(self.path, readonly=True, clock=self.clock) as reader:
            writes = []
            errors = []
            def callback(sql):
                if "LEFT JOIN receipts AS r" in sql and not writes:
                    try:
                        writes.append(writer.release("T", "a", fence=1, key="release"))
                        writes.append(writer.claim("T", "b", ttl=20, key="claim-b"))
                        writes.append(writer.transition("T", "intake", expected=1, actor="b", fence=2, key="next"))
                    except Exception as exc:
                        errors.append(exc)
            reader._db.set_trace_callback(callback)
            try:
                packet = reader.handoff("T")
            finally:
                reader._db.set_trace_callback(None)
            self.assertEqual(errors, [])
            self.assertEqual(len(writes), 3)
            self.assertEqual(packet["lease"], a)
            self.assertEqual(packet["task"], self.created)
            self.assertEqual(packet["integrity"]["event_count"], 1)
            current = reader.handoff("T")
            self.assertEqual(current["lease"], writes[1])
            self.assertEqual(current["task"], writes[2])
            self.assertEqual(current["integrity"]["event_count"], 2)
        self.clock.advance(20)
        self.assertEqual(self.store.handoff("T")["lease"]["state"], "expired")

    def test_real_process_competition_and_abrupt_owner_exit(self):
        # Separate Python interpreters compete through independent SQLite
        # connections; stdin is a simple barrier before the writes.
        code = '''import json,sys,os
from xuanzhi.kernel import Store,DomainError
path,owner,key,clock=sys.argv[1:]
input()
s=Store(path,clock=lambda:float(clock))
try:
 result=s.claim('T',owner,ttl=1,key=key)
 print(json.dumps({'accepted':result}),flush=True)
 os._exit(0)
except DomainError as exc:
 print(json.dumps({'rejected':str(exc)}),flush=True)
 os._exit(0)
'''
        root = Path(__file__).resolve().parents[1]
        children = [subprocess.Popen([sys.executable, "-c", code, str(self.path), owner, f"claim-{owner}", "1000"],
                                     cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True) for owner in ("alpha", "beta")]
        try:
            def run(proc):
                stdout, stderr = proc.communicate("go\n",timeout=15)
                self.assertEqual(proc.returncode,0,stderr)
                return json.loads(stdout)
            with ThreadPoolExecutor(2) as pool:
                outcomes = list(pool.map(run,children))
        finally:
            for proc in children:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        claimed = [r['accepted'] for r in outcomes if 'accepted' in r]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(sum('rejected' in r for r in outcomes), 1)
        first = claimed[0]
        self.assertEqual(first['fence'], 1)
        # Winner exited via os._exit without closing its Store. Committed
        # ownership survives; another process can only claim after expiry.
        self.assertEqual(self.store.lease('T'), first)
        self.clock.advance(1)
        with Store(self.path,clock=self.clock) as replacement:
            second = replacement.claim('T','replacement',ttl=1,key='replacement')
            self.assertEqual(second['fence'],2)
            for kwargs in ({'actor':first['owner'],'fence':1},{}):
                with self.assertRaises(DomainError):
                    replacement.transition('T','intake',expected=1,key='transition',**kwargs)
            replacement.transition('T','intake',expected=1,actor='replacement',fence=2,key='transition')
            self.assertTrue(replacement.verify('T')['ok'])


if __name__ == "__main__":
    unittest.main()
