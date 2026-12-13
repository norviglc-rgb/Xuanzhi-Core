"""Recovery plans are read-only, bounded, resumable and never a start token."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from xuanzhi.kernel import Store, DomainError


class RecoveryPlanTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "recovery.sqlite"
        self.now = 200
        self.db = Store(self.path, clock=lambda: self.now)
        self.addCleanup(self.db.close)

    def seed(self, name, state="waiting_resource", **changes):
        self.db.create(name, "title not for export", key=name + ":create")
        for rev, step in enumerate(("intake", "planning", "planned", state), 1):
            proof = dict(reason="quota_window", scope="test", reset_at_s=200,
                         checkpoint_ref=name + ":file", opt_in=True, effect="not_started")
            self.db.transition(name, step, expected=rev, key=name + ":" + step,
                               evidence={**proof, **changes} if rev == 4 else {})

    def test_one_page_one_time_and_no_writes(self):
        self.seed("due")
        self.seed("later", reset_at_s=300)
        self.seed("unresolved", effect="unknown")
        self.seed("not-opted", opt_in=False)
        self.seed("offline", "running")
        self.seed("legacy", "running")
        self.seed("busy")
        self.seed("cancelled", "cancelled")
        self.db.claim("offline", "other", ttl=1, key="lease1")
        self.db.claim("busy", "other", ttl=20, key="lease2")
        self.now = 205
        before = self.path.read_bytes()
        with Store(self.path, readonly=True, clock=iter([205]).__next__) as ro:
            result = ro.resume_plan()
        self.assertEqual(result["checked_at_ms"], 205000)
        self.assertEqual({i["task_id"]: i["action"] for i in result["items"]},
                         {"busy": "in_use", "due": "check_quota", "later": "wait",
                          "unresolved": "reconcile", "not-opted": "hold",
                          "offline": "reconcile", "legacy": "hold"})
        self.assertIsNone(result["next_after"])
        self.assertNotIn("title not for export", json.dumps(result))
        self.assertEqual(before, self.path.read_bytes())

    def test_cursor_survives_a_previous_item_leaving_the_set(self):
        for name in ("A", "B", "C", "中"):
            self.seed(name)
        first = self.db.resume_plan(limit=2)
        self.assertEqual(first["next_after"], "B")
        self.db.transition("B", "cancelled", expected=5, key="stop")
        page = self.db.resume_plan(after=first["next_after"], limit=2)
        self.assertEqual([i["task_id"] for i in page["items"]], ["C", "中"])
        self.assertIsNone(page["next_after"])
        self.assertFalse(self.db.resume_plan(after="中")["items"])

    def test_unknown_or_corrupt_wait_does_not_mask_healthy_work(self):
        self.seed("bad")
        self.seed("ok")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tasks SET title='bad' WHERE task_id='bad'")
        bad, ok = self.db.resume_plan()["items"]
        self.assertEqual(bad, dict(task_id="bad", revision=5, action="hold", reason="verification_failed"))
        self.assertEqual(ok["action"], "check_quota")
        with self.assertRaises(DomainError):
            self.db.resume_status("bad")

    def test_plan_does_not_authorize_a_late_callback(self):
        self.seed("task")
        info = self.db.resume_plan()["items"][0]
        self.db.transition("task", "cancelled", expected=5, key="stop")
        signal = dict(wait_hash=info["wait_hash"], scope="test", observed_at_s=self.now, available=True)
        self.assertEqual(self.db.resume("task", "worker", ttl=60, key="go", signal=signal)["action"], "hold")
        self.assertEqual(self.db.lease("task")["state"], "unmanaged")

    def test_group_due_checks_but_never_merge_task_authority(self):
        self.seed("a")
        self.seed("b", scope="other")
        self.seed("c")
        self.seed("d", reset_at_s=300)
        self.seed("e", effect="unknown")
        page = self.db.resume_plan()
        self.assertEqual(page["workflow_version"], "1.1.0")
        self.assertEqual(page["quota_checks"], [
            {"scope": "test", "task_ids": ["a", "c"]},
            {"scope": "other", "task_ids": ["b"]}])
        self.assertEqual(page["next_wake_ms"], 300000)
        wrong = dict(wait_hash=page["items"][0]["wait_hash"], scope="test",
                     available=True, observed_at_s=self.now)
        result = self.db.resume("c", "worker", ttl=30, key="wrong", signal=wrong)
        self.assertEqual(result["reason"], "different_wait_or_scope")
        self.assertEqual(self.db.resume_plan(), page)

    def test_denied_wait_is_quiet_across_restart_until_new_observation(self):
        self.seed("a")
        item = self.db.resume_plan()["items"][0]
        args = dict(wait_hash=item["wait_hash"], scope="test", observed_at_s=self.now, available=False)
        self.db.resume("a", "owner", ttl=60, key="no", signal=args)
        with Store(self.path, clock=lambda: 201, readonly=True) as ro:
            plan = ro.resume_plan()
            self.assertFalse(plan["quota_checks"])
            self.assertIsNone(plan["next_wake_ms"])
            self.assertEqual(plan["items"][0]["reason"], "quota_unavailable")
        self.now += 1
        args.update(observed_at_s=self.now, available=True)
        self.assertEqual(self.db.resume("a", "owner", ttl=60, key="yes", signal=args)["action"], "resumed")

    def test_next_wake_respects_both_lease_and_reset(self):
        self.seed("a", reset_at_s=300)
        self.seed("b", reset_at_s=250)
        self.db.claim("a", "one", ttl=20, key="short")
        self.db.claim("b", "two", ttl=80, key="long")
        self.assertEqual(self.db.resume_plan()["next_wake_ms"], 280000)
        self.now = 280
        self.assertEqual(self.db.resume_plan()["next_wake_ms"], 300000)
        self.now = 300
        self.assertIsNone(self.db.resume_plan()["next_wake_ms"])

    def test_empty_invalid_cursor_and_limits(self):
        self.assertFalse(self.db.resume_plan()["items"])
        for args in (dict(limit=0), dict(limit=501), dict(limit=True), dict(limit=1.5),
                     dict(after=1), dict(after=" "), dict(after="a\x00")):
            with self.subTest(args=args), self.assertRaises(DomainError):
                self.db.resume_plan(**args)

    def test_cli_reads_across_pages(self):
        self.seed("a")
        self.seed("b")
        args = [sys.executable, "-m", "xuanzhi", "--db", str(self.path), "resume-plan", "--limit", "1"]
        first = json.loads(subprocess.check_output(args))
        second = json.loads(subprocess.check_output([*args, "--after", first["next_after"]]))
        self.assertEqual([p["items"][0]["task_id"] for p in (first, second)], ["a", "b"])
        self.assertIsNone(second["next_after"])
