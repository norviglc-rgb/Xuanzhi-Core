"""Verified sealed backups and fresh-identity disaster recovery."""
import hashlib
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

from xuanzhi.kernel import DomainError, Store, _APPLICATION_ID, _BACKUP_APPLICATION_ID, _RECOVERY_APPLICATION_ID
from xuanzhi.recovery import backup, inspect_backup, recover_task


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.live = self.root / "live.sqlite"
        self.copy = self.root / "backup.sqlite"
        self.target = self.root / "recovered.sqlite"
        with Store(self.live) as store:
            store.create("原任务", "中文任务", key="original-create")
            store.create("another", "Another task", key="another-create")
            store.claim("原任务", "old-owner", ttl=3600, key="original-claim")
            store.transition("原任务", "intake", expected=1, actor="old-owner", fence=1, key="original-intake")
            self.original = store.handoff("原任务")

    def test_verified_backup_preserves_history_but_cannot_be_opened_live(self):
        original_bytes = self.live.read_bytes()
        result = backup(self.live, self.copy)
        self.assertEqual(result, {"schema_version": 3, "task_count": 2, "event_count": 3,
                                  "managed_count": 1, "path": str(self.copy),
                                  "sha256": hashlib.sha256(self.copy.read_bytes()).hexdigest()})
        self.assertEqual(self.live.read_bytes(), original_bytes)
        backup_bytes = self.copy.read_bytes()
        self.assertEqual(inspect_backup(self.copy), {"schema_version": 3, "task_count": 2, "event_count": 3,
            "managed_count": 1, "tasks": [{"task_id": "another", "title": "Another task", "state": "created",
                "revision": 1, "head_hash": self._task_head("another"), "managed": False},
                {"task_id": "原任务", "title": "中文任务", "state": "intake", "revision": 2,
                 "head_hash": self.original["integrity"]["head_hash"], "managed": True}]})
        with closing(sqlite3.connect(self.copy)) as raw, raw:
            self.assertEqual(raw.execute("PRAGMA application_id").fetchone()[0], _BACKUP_APPLICATION_ID)
            self.assertEqual(raw.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            self.assertEqual(raw.execute("SELECT owner,fence FROM task_leases").fetchone(), ("old-owner", 1))
        for readonly in (True, False):
            with self.assertRaises(DomainError):
                Store(self.copy, readonly=readonly)
            self.assertEqual(self.copy.read_bytes(), backup_bytes)
        with self.assertRaises(DomainError):
            inspect_backup(self.live)  # not a sealed copy
        with self.assertRaises(DomainError):
            backup(self.copy, self.root / "copy-of-sealed.sqlite")
        self.assertEqual(self.copy.read_bytes(), backup_bytes)

    def _task_head(self, task_id):
        with Store(self.live, readonly=True) as store:
            return store.handoff(task_id)["integrity"]["head_hash"]

    def test_backup_refuses_live_and_dangling_symlinks(self):
        for name, dest in (("symlink", self.live), ("dangling", self.root / "nonexistent")):
            target = self.root / name
            try:
                target.symlink_to(dest)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                self.skipTest("Windows account lacks the Create symbolic links privilege")
            with self.assertRaises(DomainError):
                backup(self.live, target)
            self.assertTrue(target.is_symlink())
        self.assertFalse((self.root / "nonexistent").exists())

    def test_backup_no_overwrite_existing_sidecars_or_alias(self):
        (self.root / "occupied").write_bytes(b"preserve me")
        for target in (self.live, self.root / "occupied"):
            with self.assertRaises(DomainError):
                backup(self.live, target)
        self.assertEqual((self.root / "occupied").read_bytes(), b"preserve me")
        self.assertFalse((self.root / "nonexistent").exists())
        sidecar = Path(str(self.copy) + "-wal")
        sidecar.write_bytes(b"sentinel WAL")
        with self.assertRaises(DomainError):
            backup(self.live, self.copy)
        self.assertEqual(sidecar.read_bytes(), b"sentinel WAL")
        self.assertFalse(self.copy.exists())
        sidecar.unlink()
        real_link = os.link
        def competing_creator(staging, target):
            Path(target).write_bytes(b"winner")
            return real_link(staging, target)
        with patch("xuanzhi.recovery.os.link", side_effect=competing_creator):
            with self.assertRaises(DomainError):
                backup(self.live, self.copy)
        self.assertEqual(self.copy.read_bytes(), b"winner")
        self.assertEqual(list(self.root.glob(".xuanzhi-backup-*")), [])

    def test_publish_flush_uses_writable_nontruncating_staging_descriptor(self):
        # Emulate Windows CRT _commit's requirement on every platform: a
        # zero-byte write fails for a read-only descriptor, changes no bytes
        # on a writable regular descriptor, and verifies flush precedes link.
        fsync = os.fsync
        link = os.link
        flushed = []
        published = []
        def check_flush(fd):
            metadata = os.fstat(fd)
            if stat.S_ISREG(metadata.st_mode):
                self.assertEqual(os.write(fd, b""), 0)
                flushed.append("file")
            return fsync(fd)
        def check_link(staging, target):
            self.assertEqual(len(flushed), len(published) + 1)
            published.append(Path(target))
            return link(staging, target)
        with patch("xuanzhi.recovery.os.fsync", side_effect=check_flush), patch("xuanzhi.recovery.os.link", side_effect=check_link):
            receipt = backup(self.live, self.copy)
            recovered = recover_task(self.copy,self.target,"原任务",new_task_id="new",key="recover")
            before = self.copy.read_bytes()
            with self.assertRaises(DomainError):
                backup(self.live, self.copy)
            self.assertEqual(self.copy.read_bytes(), before)
        self.assertEqual(published, [self.copy,self.target])
        self.assertEqual(len(flushed), 2)
        self.assertEqual(receipt["sha256"], hashlib.sha256(self.copy.read_bytes()).hexdigest())
        with Store(self.target,readonly=True) as store:
            self.assertEqual(store.get("new"), recovered["task"])

    def test_online_backup_while_real_wal_writer_has_uncommitted_changes(self):
        with Store(self.live) as store:
            store._db.execute("PRAGMA journal_mode=WAL")
        writer = sqlite3.connect(self.live, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        try:
            # Deliberately inconsistent projection in an uncommitted writer
            # transaction. Readers must see the preceding committed history.
            writer.execute("UPDATE tasks SET title='uncommitted' WHERE task_id='原任务'")
            result = backup(self.live, self.copy)
            self.assertEqual(result["event_count"], 3)
            checked = inspect_backup(self.copy)
            self.assertEqual(checked["tasks"][-1]["title"], "中文任务")
            self.assertFalse(Path(str(self.copy) + "-wal").exists())
        finally:
            writer.execute("ROLLBACK")
        with Store(self.live) as store:
            store.create("later", "Committed later", key="later-create")
        self.assertEqual(inspect_backup(self.copy)["task_count"], 2)

    def test_corrupt_source_or_sealed_copy_is_never_published_or_imported(self):
        with closing(sqlite3.connect(self.live)) as raw, raw:
            original = raw.execute("SELECT body FROM events WHERE command_key='original-create'").fetchone()[0]
            raw.execute("UPDATE events SET body='broken' WHERE command_key='original-create'")
        with self.assertRaises(DomainError):
            backup(self.live, self.copy)
        self.assertFalse(self.copy.exists())
        self.assertEqual(list(self.root.glob(".xuanzhi-backup-*")), [])
        with closing(sqlite3.connect(self.live)) as raw, raw:
            raw.execute("UPDATE events SET body=? WHERE command_key='original-create'", (original,))
        backup(self.live, self.copy)
        with closing(sqlite3.connect(self.copy)) as raw, raw:
            raw.execute("UPDATE receipts SET response='broken' WHERE command_key='original-create'")
        previous = self.copy.read_bytes()
        with self.assertRaises(DomainError):
            inspect_backup(self.copy)
        with self.assertRaises(DomainError):
            recover_task(self.copy, self.target, "原任务", new_task_id="recovered:原任务", key="recover")
        self.assertEqual(self.copy.read_bytes(), previous)
        self.assertFalse(self.target.exists())

    def test_missing_lease_projection_with_surviving_history_is_rejected(self):
        with closing(sqlite3.connect(self.live)) as raw, raw:
            raw.execute("DELETE FROM task_leases WHERE task_id='原任务'")
            self.assertEqual(raw.execute("SELECT COUNT(*) FROM lease_receipts WHERE task_id='原任务'").fetchone()[0], 1)
        with self.assertRaises(DomainError):
            backup(self.live, self.copy)
        self.assertFalse(self.copy.exists())
        # Also reject a previously sealed backup altered the same way.
        with closing(sqlite3.connect(self.live)) as raw, raw:
            raw.execute("INSERT INTO task_leases VALUES (?,?,?,?,?)", ("原任务", "old-owner", 1,
                        self.original["lease"]["expires_at_ms"], 0))
        backup(self.live, self.copy)
        with closing(sqlite3.connect(self.copy)) as raw, raw:
            raw.execute("DELETE FROM task_leases WHERE task_id='原任务'")
        with self.assertRaises(DomainError):
            inspect_backup(self.copy)

    def test_recovery_is_fresh_identity_no_inherited_fence_and_exact_replay(self):
        receipt = backup(self.live, self.copy)
        source_bytes = self.copy.read_bytes()
        live_bytes = self.live.read_bytes()
        result = recover_task(self.copy, self.target, "原任务", new_task_id="recovered:原任务", key="recover")
        self.assertEqual(result["source"], {"task_id": "原任务", "state": "intake", "revision": 2,
                         "head_hash": self.original["integrity"]["head_hash"], "sha256": receipt["sha256"]})
        self.assertEqual(result["lease"], {"task_id":"recovered:原任务", "state":"unmanaged", "owner":None,
                                         "fence":None, "expires_at_ms":None})
        self.assertEqual(result["task"]["revision"], 2)
        self.assertEqual(result["task"]["state"], "intake")
        self.assertEqual(self.copy.read_bytes(), source_bytes)
        self.assertEqual(self.live.read_bytes(), live_bytes)
        with Store(self.target) as recovered:
            self.assertEqual(recovered._db.execute("PRAGMA application_id").fetchone()[0], _RECOVERY_APPLICATION_ID)
            self.assertEqual(recovered.list_tasks(), [result["task"]])
            self.assertEqual(recovered.lease("recovered:原任务"), result["lease"])
            self.assertEqual(recovered.events("recovered:原任务")[-1]["evidence"]["recovery_source"], result["source"])
            self.assertEqual(recovered._db.execute("SELECT COUNT(*) FROM task_leases").fetchone()[0],0)
            self.assertEqual(recovered._db.execute("SELECT COUNT(*) FROM lease_receipts").fetchone()[0],0)
            self.assertIsNone(recovered._db.execute("SELECT * FROM receipts WHERE command_key='original-intake'").fetchone())
            with self.assertRaises(DomainError):
                recovered.transition("原任务", "planning", expected=2, actor="old-owner", fence=1, key="stale")
            with self.assertRaises(DomainError):
                recovered.transition("recovered:原任务", "planning", expected=2, actor="old-owner", fence=1, key="stale")
            claimed = recovered.claim("recovered:原任务", "new-owner", ttl=60, key="new-claim")
            recovered.transition("recovered:原任务", "planning", expected=2, actor="new-owner", fence=claimed["fence"], key="new-plan")
            self.assertTrue(recovered.verify("recovered:原任务")["ok"])
        target_bytes = self.target.read_bytes()
        self.assertEqual(recover_task(self.copy, self.target, "原任务",new_task_id="recovered:原任务",key="recover"), result)
        self.assertEqual(self.target.read_bytes(), target_bytes)
        with Store(self.target, readonly=True) as recovered:
            self.assertEqual(recovered.lease("recovered:原任务")["owner"], "new-owner")
            self.assertEqual(recovered.get("recovered:原任务")["state"],"planning")
        second_copy = self.root / "backup-of-recovered.sqlite"
        backup(self.target, second_copy)
        self.assertEqual(inspect_backup(second_copy)["managed_count"], 1)

    def test_recovery_rejects_existing_live_mismatched_receipts_and_old_ids(self):
        backup(self.live, self.copy)
        for old_id in ("原任务", "another"):
            with self.assertRaises(DomainError):
                recover_task(self.copy, self.target, "原任务", new_task_id=old_id, key="recover")
            self.assertFalse(self.target.exists())
        original_live = self.live.read_bytes()
        with self.assertRaises(DomainError):
            recover_task(self.copy, self.live, "原任务",new_task_id="new",key="recover")
        self.assertEqual(self.live.read_bytes(), original_live)
        with self.assertRaises(DomainError):
            recover_task(self.copy, self.copy, "原任务",new_task_id="new",key="recover")
        recover_task(self.copy,self.target,"原任务",new_task_id="new",key="recover")
        target_before = self.target.read_bytes()
        for old_id, new_id, key in (("原任务","new","other-key"),("原任务","other","recover"),("another","new","recover")):
            with self.assertRaises(DomainError):
                recover_task(self.copy,self.target,old_id,new_task_id=new_id,key=key)
            self.assertEqual(self.target.read_bytes(), target_before)
        # A different source snapshot may retain the same task head, but its
        # full digest differs and cannot replay a previous recovery.
        with Store(self.live) as store:
            store.create("added", "Later", key="added-create")
        changed_copy = self.root / "changed-backup.sqlite"
        backup(self.live, changed_copy)
        with self.assertRaises(DomainError):
            recover_task(changed_copy,self.target,"原任务",new_task_id="new",key="recover")
        self.assertEqual(self.target.read_bytes(), target_before)

    def test_recovery_atomic_no_overwrite_nominal_race(self):
        backup(self.live,self.copy)
        real_link = os.link
        def competing_creator(staging,target):
            Path(target).write_bytes(b"winner")
            return real_link(staging,target)
        with patch("xuanzhi.recovery.os.link",side_effect=competing_creator):
            with self.assertRaises(DomainError):
                recover_task(self.copy,self.target,"原任务",new_task_id="new",key="recover")
        self.assertEqual(self.target.read_bytes(),b"winner")
        self.assertEqual(list(self.root.glob(".xuanzhi-recovery-*")), [])

    def test_v1_backup_preserves_version_without_migrating_source(self):
        prior = self.root / "v1.sqlite"
        with Store(prior) as store:
            store.create("legacy", "旧账本", key="old")
        with closing(sqlite3.connect(prior)) as raw, raw:
            raw.execute("DROP TABLE quota_denials")
            raw.execute("DROP TABLE lease_receipts")
            raw.execute("DROP TABLE task_leases")
            raw.execute("PRAGMA user_version=1")
        before = prior.read_bytes()
        result = backup(prior,self.copy)
        self.assertEqual(result["schema_version"],1)
        self.assertEqual(prior.read_bytes(),before)
        self.assertEqual(inspect_backup(self.copy)["managed_count"],0)
        result = recover_task(self.copy,self.target,"legacy",new_task_id="recovered:legacy",key="legacy-recovery")
        self.assertEqual(result["lease"]["state"],"unmanaged")
        with closing(sqlite3.connect(self.target)) as raw, raw:
            self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0],3)


if __name__ == "__main__":
    unittest.main()
