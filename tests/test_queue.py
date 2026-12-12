"""Queue projection, atomic admission and restart semantics for multiple workers."""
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

from xuanzhi.kernel import DomainError, Store
from xuanzhi.recovery import backup, inspect_backup


class QueueTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "共同账本.sqlite"
        self.now = 20
        self.store = Store(self.path, clock=lambda: self.now)
        self.addCleanup(self.store.close)

    def seed(self, name, states=()):
        self.store.create(name, "任务 " + name, key=f"create:{name}")
        for index, state in enumerate(states, 1):
            self.store.transition(name, state, expected=index, key=f"move:{name}:{index}")

    def ids(self, stage):
        return [item["task"]["task_id"] for item in self.store.queue(stage)["items"]]

    def test_paging_and_tie_break_by_id(self):
        with patch("xuanzhi.kernel._now", return_value="2026-10-10T01:02:03+00:00"):
            for name in ("c", "a", "b"):
                self.seed(name)
        with Store(self.path, readonly=True) as reader:
            page = reader.queue("intake", offset=1, limit=1)
            self.assertEqual((page["total"], page["next_offset"]), (3, 2))
            self.assertEqual(page["items"][0]["task"]["task_id"], "b")
            self.assertEqual(page["items"][0]["lease"]["state"], "unmanaged")
            self.assertEqual(reader.queue("intake", offset=3), {"items": [], "total": 3, "next_offset": None})
            with self.assertRaises(DomainError):
                reader.claim_next("intake", "x", key="take", ttl=15)
        self.assertEqual(self.store.claim_next("intake", "x", key="take", ttl=15)["task_id"], "a")
        self.assertEqual(self.ids("intake"), ["b", "c"])

    def test_distinct_stages_no_automatic_transition_or_review_bypass(self):
        path = ("intake", "planning", "planned", "running")
        self.seed("plan", path[:2])
        self.seed("exec", path[:3])
        self.seed("review", (*path, "waiting_review"))
        for state in ("completed", "cancelled", "failed", "waiting_approval", "paused", "blocked",
                      "waiting_external", "waiting_resource", "waiting_user", "stalled"):
            self.seed(state, (*path, state))
        for stage, name in (("planning", "plan"), ("execution", "exec"), ("review", "review")):
            self.assertEqual(self.ids(stage), [name])
            before = self.store.get(name)
            lease = self.store.claim_next(stage, "x", ttl=10, key=f"take:{name}")
            self.assertEqual(lease["task_id"], name)
            self.assertEqual(self.store.get(name), before)
            self.assertEqual(self.ids(stage), [])
        with self.assertRaises(DomainError):
            self.store.transition("review", "completed", actor="x", fence=1, expected=6, key="approve")
        self.assertEqual(self.ids("reconcile"), [])
        self.assertEqual(self.ids("intake"), [])

    def test_interrupted_work_is_never_sent_to_an_execution_worker(self):
        self.seed("legacy", ("intake", "planning", "planned", "running"))
        self.seed("job", ("intake", "planning", "planned"))
        first = self.store.claim_next("execution", "a", ttl=5, key="first")
        self.store.transition("job", "running", actor="a", fence=first["fence"], expected=4, key="run")
        self.assertEqual(self.ids("reconcile"), [])
        self.now += 5
        self.assertEqual(self.ids("execution"), [])
        self.assertEqual(self.ids("reconcile"), ["job"])
        with self.assertRaises(DomainError):
            self.store.claim_next("execution", "b", ttl=10, key="second")
        second = self.store.claim_next("reconcile", "b", ttl=10, key="second")
        self.assertEqual(second["fence"], 2)
        self.assertEqual(self.store.get("job")["state"], "running")
        with self.assertRaises(DomainError):
            self.store.transition("job", "completed", actor="a", fence=1, expected=5, key="late")
        self.store.release("job", "b", fence=2, key="release")
        self.assertEqual(self.ids("reconcile"), ["job"])
        path = self.path.with_name("out.backup")
        backup(self.path, path)
        self.assertEqual(inspect_backup(path)["task_count"], 2)

    def test_replay_before_selection_does_not_steal_another_task(self):
        self.seed("old")
        first = self.store.claim_next("intake", "alice", ttl=30, key="take")
        self.assertEqual(self.store.claim_next("intake", "alice", ttl=30, key="take"), first)
        self.seed("new")
        self.store.release("old", "alice", fence=1, key="release")
        newer = self.store.claim("old", "bob", ttl=60, key="bob")
        with Store(self.path, clock=lambda: self.now) as other:
            self.assertEqual(other.claim_next("intake", "alice", ttl=30, key="take"), first)
            self.assertEqual(other.lease("old"), newer)
            for stage, owner, ttl in (("planning", "alice", 30), ("intake", "bob", 30), ("intake", "alice", 31)):
                with self.assertRaises(DomainError):
                    other.claim_next(stage, owner, ttl=ttl, key="take")
            for key in ("release", "bob", "create:old"):
                with self.assertRaises(DomainError):
                    other.claim_next("intake", "alice", ttl=30, key=key)
            with self.assertRaises(DomainError):
                other.claim("old", "alice", ttl=30, key="take")
            self.assertEqual(other.lease("new")["state"], "unmanaged")

    def test_bad_input_and_corrupt_history_do_not_reserve_a_job(self):
        self.seed("job")
        for stage in (None, [], "fallback", "running", ""):
            with self.assertRaises(DomainError):
                self.store.claim_next(stage, "x", ttl=5, key="take")
        for offset, limit in ((True, 1), (-1, 1), (0, 1.0), (0, 501)):
            with self.assertRaises(DomainError):
                self.store.queue("intake", offset=offset, limit=limit)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tasks SET title='changed'")
        with self.assertRaisesRegex(DomainError, "projection"):
            self.store.claim_next("intake", "worker", ttl=5, key="take")
        self.assertEqual(self.store.lease("job")["state"], "unmanaged")

    def test_six_cli_workers_only_reserve_three_tasks(self):
        for name in ("one", "two", "three"):
            self.seed(name)
        def dispatch(i):
            cmd = [sys.executable, "-m", "xuanzhi", "--db", str(self.path), "claim-next", "intake",
                   f"worker-{i}", "--ttl", "60", "--key", f"take-{i}"]
            return subprocess.run(cmd, capture_output=True, timeout=30, encoding="utf-8")
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(dispatch, range(6)))
        self.assertEqual(sorted(r.returncode for r in results), [0, 0, 0, 3, 3, 3], results)
        jobs = {json.loads(r.stdout)["task_id"] for r in results if not r.returncode}
        self.assertEqual(jobs, {"one", "two", "three"})
        self.assertTrue(all("no available task" in r.stderr for r in results if r.returncode))
        self.assertEqual(self.ids("intake"), [])
