"""Verified local SQLite backups and an explicitly fresh-identity recovery path.

Backups retain historical records, including lease metadata, for inspection;
never use the copied database as the live ledger or restore it in place. Recovery
creates a fresh task and records source provenance without importing old command
receipts, task identity, state transitions or lease authority.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any

from .kernel import (
    DomainError, Store, _APPLICATION_ID, _BACKUP_APPLICATION_ID, _RECOVERY_APPLICATION_ID, _READABLE_VERSIONS, _digest, _now, _stored_lease,
    _text, _event_body, ALLOWED,
)

PathLike = str | os.PathLike[str]
_SHA = re.compile(r"[0-9a-f]{64}\Z")


class _BackupStore(Store):
    """Internal, read-only adapter for a specifically labelled backup file.

    Ordinary Store deliberately rejects this application_id, so accidentally
    pointing a live CLI/MCP at the copy cannot revive historical fences.
    """
    def __init__(self, path: Path):
        super().__init__(path, readonly=True)

    def _schema_identity(self) -> tuple[int, int]:
        marker = self._db.execute("PRAGMA application_id").fetchone()[0]
        if marker != _BACKUP_APPLICATION_ID:
            raise DomainError("not a sealed Xuanzhi backup")
        return _APPLICATION_ID, self._db.execute("PRAGMA user_version").fetchone()[0]



def _existing(path: PathLike) -> Path:
    try:
        result = Path(path).resolve(strict=True)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        raise DomainError("source ledger must be an existing local file") from exc
    if not result.is_file():
        raise DomainError("source ledger must be a regular file")
    return result


def _is_present(path: Path) -> bool:
    return os.path.lexists(path)


def _assert_no_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        if _is_present(Path(str(path) + suffix)):
            raise DomainError("destination has existing SQLite sidecar files")


def _assert_new_destination(path: Path) -> None:
    if _is_present(path):
        raise DomainError("destination already exists; refusing to overwrite")
    if not path.parent.is_dir():
        raise DomainError("destination parent directory does not exist")
    _assert_no_sidecars(path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inspect_open(store: Store, db: sqlite3.Connection) -> dict[str, Any]:
    """Inspect the complete ledger within the caller's single read transaction."""
    # A SQLite page-level integrity check plus FK check covers relational
    # invariants, while _replay verifies each event stream and task receipt.
    sqlite_status = [row[0] for row in db.execute("PRAGMA integrity_check")]
    if sqlite_status != ["ok"]:
        raise DomainError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise DomainError("SQLite foreign key integrity check failed")
    app, version = store._schema_identity()
    if app != _APPLICATION_ID or version not in _READABLE_VERSIONS:
        raise DomainError("foreign or unsupported task ledger format")
    store._require_schema(version)
    if version >= 2 and db.execute("""SELECT 1 FROM receipts r JOIN lease_receipts l
                                      ON r.command_key=l.command_key LIMIT 1""").fetchone():
        raise DomainError("duplicate command key across task and lease history")

    if version >= 3 and db.execute("""SELECT 1 FROM quota_denials d JOIN tasks t ON t.task_id=d.task_id
                                      WHERE t.state != 'waiting_resource' OR t.last_hash != d.wait_hash
                                      OR typeof(d.observed_at_s) != 'integer' OR d.observed_at_s<=0
                                      LIMIT 1""").fetchone():
        raise DomainError("invalid quota denial in snapshot")

    tasks = []
    event_count = managed_count = 0
    with closing(db.execute("SELECT * FROM tasks ORDER BY task_id")) as rows:
        for current in rows:
            task = store._public(current)
            integrity, _ = store._replay(db, task, current["last_hash"])
            event_count += integrity["event_count"]
            managed = False
            if version >= 2:
                row = store._lease_projection(db, task["task_id"])
                if row is not None:
                    managed = True
                    managed_count += 1
                    # Historical leases are not authority. Validate the durable
                    # row and historical receipt shape/owner/fence consistency.
                    # Requests were not retained in v2, so do not claim their hashes
                    # can be independently recalculated from the receipt alone.
                    view = store._lease_view(row, 0)
                    _inspect_lease_receipts(db, view)
            tasks.append(dict(task_id=task["task_id"], title=task["title"], state=task["state"],
                              revision=task["revision"], head_hash=integrity["head_hash"], managed=managed))
    # Count catches unreachable rows even if unexpected old tooling allowed NULL
    # foreign identifiers. _require_schema rejects legacy NULL primary IDs.
    if db.execute("SELECT COUNT(*) FROM events").fetchone()[0] != event_count:
        raise DomainError("unreachable event history")
    if db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] != event_count:
        raise DomainError("unreachable task receipts")
    if version >= 2 and db.execute("SELECT COUNT(*) FROM task_leases").fetchone()[0] != managed_count:
        raise DomainError("unreachable lease projections")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recovery_origin'").fetchone():
        _inspect_origin(db)
    return dict(schema_version=version, task_count=len(tasks), event_count=event_count,
                managed_count=managed_count, tasks=tasks)


def _inspect_origin(db: sqlite3.Connection) -> None:
    origin = db.execute("SELECT * FROM recovery_origin WHERE marker='origin'").fetchone()
    event = db.execute("SELECT * FROM events WHERE command_key=?", (origin["command_key"],)).fetchone()
    if event is None:
        raise DomainError("recovery origin has no provenance event")
    body = _event_body(event)
    evidence = body["evidence"]
    source = evidence.get("recovery_source")
    if (body["task_id"] != origin["task_id"] or body["revision"] != 2 or body["state"] != "intake"
            or body["actor"] != "local" or evidence.get("recovery_mode") != "fresh-task"
            or type(source) is not dict or set(source) != {"task_id", "state", "revision", "head_hash", "sha256"}):
        raise DomainError("invalid recovery origin provenance")
    _text(source["task_id"], "source task identity")
    if (source["task_id"] == body["task_id"] or not isinstance(source["state"], str) or source["state"] not in ALLOWED
            or type(source["revision"]) is not int or source["revision"] < 1
            or any(not isinstance(source[name], str) or not _SHA.fullmatch(source[name]) for name in ("head_hash", "sha256"))):
        raise DomainError("invalid recovery source identity")
    if origin["request_hash"] != _origin_hash(source, body["title"], body["task_id"], body["key"]):
        raise DomainError("recovery origin digest does not match provenance")
    create = db.execute("SELECT * FROM events WHERE task_id=? AND revision=1", (body["task_id"],)).fetchone()
    expected_key, _, _ = _recovery_requests(source, body["title"], body["task_id"], body["key"])
    if create is None or create["command_key"] != expected_key:
        raise DomainError("recovery origin does not match its creation event")


def _inspect_lease_receipts(db: sqlite3.Connection, current: dict[str, Any]) -> None:
    task_id = current["task_id"]
    highest = current["fence"]
    owners: dict[int, str] = {}
    released: set[int] = set()
    active: set[int] = set()
    matches_current = False
    with closing(db.execute("SELECT request_hash,response FROM lease_receipts WHERE task_id=?", (task_id,))) as rows:
        for row in rows:
            request_hash = row["request_hash"]
            if not isinstance(request_hash, str) or not _SHA.fullmatch(request_hash):
                raise DomainError("invalid lease receipt request hash")
            historical = _stored_lease(row["response"])
            fence = historical["fence"]
            if historical["task_id"] != task_id or fence > highest:
                raise DomainError("lease receipt disagrees with task projection")
            owner = owners.setdefault(fence, historical["owner"])
            if owner != historical["owner"]:
                raise DomainError("one lease fence has inconsistent historical owners")
            if historical["state"] == "released":
                if fence in released:
                    raise DomainError("one lease fence has multiple release receipts")
                released.add(fence)
            else:
                active.add(fence)
            if fence == highest:
                if (historical["owner"] != current["owner"]
                        or historical["expires_at_ms"] > current["expires_at_ms"]):
                    raise DomainError("current lease projection disagrees with historical receipt")
                if historical == current:
                    matches_current = True
    # Fences are positive, bounded by highest and exactly contiguous when count
    # equals highest. Avoid materializing range(highest) from stored metadata.
    if (len(owners) != highest or len(active) != highest or not matches_current
            or (highest in released) != (current["state"] == "released")):
        raise DomainError("lease fence history does not match current projection")


def inspect_backup(path: PathLike) -> dict[str, Any]:
    """Read a verified disaster-recovery inventory, without migrating or writing."""
    source = _existing(path)
    _assert_no_sidecars(source)
    try:
        with _BackupStore(source) as store:
            with store._transaction(write=False) as db:
                return _inspect_open(store, db)
    except sqlite3.DatabaseError as exc:
        raise DomainError("backup ledger could not be inspected") from exc


def backup(source: PathLike, destination: PathLike) -> dict[str, Any]:
    """Online copy to a new standalone file; validate before atomic publication.

    A sibling temporary file is linked into the requested name only after a
    full verification and fsync. A competing creator wins, never overwritten.
    Backup is local only and remains historical evidence, not a live restore.
    """
    live = _existing(source)
    try:
        requested = Path(destination)
    except (TypeError, ValueError) as exc:
        raise DomainError("destination must be a local filesystem path") from exc
    # Preserve the final path component: existing symlinks are existing targets.
    _assert_new_destination(requested)
    target = requested.parent.resolve() / requested.name
    _assert_new_destination(target)
    fd, staging_name = tempfile.mkstemp(prefix=".xuanzhi-backup-", suffix=".sqlite", dir=target.parent)
    os.close(fd)
    staging = Path(staging_name)
    try:
        with Store(live, readonly=True) as reader:
            # A busy or continually rewritten source must not trap the caller
            # forever. The progress callback is invoked during SQLite backup.
            deadline = time.monotonic() + 120.0
            def progress(_status: int, _remaining: int, _total: int) -> None:
                if time.monotonic() >= deadline:
                    raise DomainError("online backup exceeded 120 seconds; retry when activity subsides")
            destination_db = sqlite3.connect(staging, isolation_level=None, timeout=10)
            try:
                reader._db.backup(destination_db, pages=256, progress=progress, sleep=0.05)
                # The copy must be self-contained, independent of source WAL.
                mode = destination_db.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
                if mode.lower() != "delete":
                    raise DomainError("could not make a standalone backup file")
                destination_db.execute(f"PRAGMA application_id={_BACKUP_APPLICATION_ID}")
            finally:
                destination_db.close()
        _assert_no_sidecars(staging)
        checked = inspect_backup(staging)
        sha256 = _sha256(staging)
        _publish(staging, target)
        return dict(schema_version=checked["schema_version"], task_count=checked["task_count"],
                    event_count=checked["event_count"], managed_count=checked["managed_count"],
                    path=str(requested), sha256=sha256)
    except sqlite3.DatabaseError as exc:
        raise DomainError("online SQLite backup failed") from exc
    finally:
        _cleanup(staging)


def _publish(staging: Path, target: Path) -> None:
    # Windows CRT _commit/fsync requires a writable file descriptor. The
    # staging file belongs to this invocation, and r+b neither truncates it
    # nor changes its verified bytes; never flush the destination directly.
    with staging.open("r+b") as stream:
        os.fsync(stream.fileno())
    _assert_new_destination(target)
    try:
        os.link(staging, target)
    except FileExistsError as exc:
        raise DomainError("destination appeared during staging; refusing to overwrite") from exc
    except OSError as exc:
        raise DomainError("destination filesystem does not support atomic no-overwrite publication") from exc
    try:
        directory_fd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        pass


def _cleanup(staging: Path) -> None:
    # Only remove the exact temporary artifacts owned by this invocation.
    for path in (staging, *(Path(str(staging) + s) for s in ("-wal", "-shm", "-journal"))):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _different_target(source: Path, target: Path) -> None:
    if source == target:
        raise DomainError("recovery target must not be the source ledger")
    if target.exists():
        try:
            if os.path.samefile(source, target):
                raise DomainError("recovery target is the same file as the source")
        except OSError as exc:
            raise DomainError("could not identify recovery target safely") from exc
    elif not target.parent.is_dir():
        raise DomainError("recovery target parent directory does not exist")
    else:
        _assert_no_sidecars(target)


def _recovery_requests(source: dict[str, Any], title: str, task_id: str, key: str
                       ) -> tuple[str, dict[str, Any], dict[str, Any]]:
    create_key = "xuanzhi:recovery:create:" + hashlib.sha256(key.encode("utf-8")).hexdigest()
    if create_key == key:
        raise DomainError("recovery command key collides with its reserved child key")
    create_request = dict(operation="create", task_id=task_id, title=title)
    request = dict(operation="transition", task_id=task_id, state="intake", expected=1,
                   actor="local", evidence={"recovery_source": source, "recovery_mode": "fresh-task"})
    return create_key, create_request, request


_ORIGIN_SCHEMA = """CREATE TABLE recovery_origin (
  marker TEXT NOT NULL PRIMARY KEY CHECK(marker='origin'),
  request_hash TEXT NOT NULL,
  task_id TEXT NOT NULL REFERENCES tasks(task_id),
  command_key TEXT NOT NULL REFERENCES events(command_key)
)"""


def _origin_hash(source: dict[str, Any], title: str, task_id: str, key: str) -> str:
    return _digest(dict(source=source, title=title, new_task_id=task_id, key=key, mode="fresh-task"))


def _fresh_recovery(store: Store, source: dict[str, Any], title: str,
                    task_id: str, key: str) -> dict[str, Any]:
    """Atomically append standard creation/intake events to a fresh ledger."""
    create_key, create_request, request = _recovery_requests(source, title, task_id, key)
    with store._transaction(write=True) as db:
        if db.execute("SELECT 1 FROM tasks LIMIT 1").fetchone():
            raise DomainError("recovery requires a fresh target ledger")
        at = _now()
        created = dict(task_id=task_id, title=title, state="created", revision=1,
                       created_at=at, updated_at=at)
        creation_event = dict(task_id=task_id, title=title, revision=1, from_state=None,
                              state="created", actor="local", evidence={}, key=create_key,
                              at=at, prev_hash=None)
        first_hash = _digest(creation_event)
        db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?)",
                   (task_id, title, "created", 1, at, at, first_hash))
        store._record(db, creation_event, create_request, created)
        updated = _now()
        snapshot = dict(created, state="intake", revision=2, updated_at=updated)
        intake_event = dict(task_id=task_id, title=title, revision=2, from_state="created",
                            state="intake", actor="local", evidence=request["evidence"], key=key,
                            at=updated, prev_hash=first_hash)
        db.execute("UPDATE tasks SET state=?,revision=?,updated_at=?,last_hash=? WHERE task_id=?",
                   ("intake", 2, updated, _digest(intake_event), task_id))
        store._record(db, intake_event, request, snapshot)
        db.execute(_ORIGIN_SCHEMA)
        db.execute("INSERT INTO recovery_origin VALUES (?,?,?,?)",
                   ("origin", _origin_hash(source, title, task_id, key), task_id, key))
        db.execute(f"PRAGMA application_id={_RECOVERY_APPLICATION_ID}")
        return snapshot


def _replay_recovery(path: Path, source: dict[str, Any], title: str,
                     task_id: str, key: str) -> dict[str, Any]:
    """An existing target can only replay its exact durable historical receipt."""
    create_key, create_request, request = _recovery_requests(source, title, task_id, key)
    with Store(path, readonly=True) as store:
        with store._transaction(write=False) as db:
            raw_marker = db.execute("PRAGMA application_id").fetchone()[0]
            if raw_marker != _RECOVERY_APPLICATION_ID:
                raise DomainError("existing target is a live ledger, not an exact recovery replay")
            origin = db.execute("SELECT * FROM recovery_origin WHERE marker='origin'").fetchone()
            if (origin is None or origin["task_id"] != task_id or origin["command_key"] != key
                    or origin["request_hash"] != _origin_hash(source, title, task_id, key)):
                raise DomainError("existing target does not match the original recovery identity")
            prior = store._receipt(db, key, request)
            creation = store._receipt(db, create_key, create_request)
            if (prior is None or creation is None or prior["created_at"] != creation["created_at"]):
                raise DomainError("existing recovery target does not match the exact original command")
            row = store._task(db, task_id)
            store._replay(db, store._public(row), row["last_hash"])
            return prior

def recover_task(source: PathLike, target: PathLike, task_id: str, *,
                 new_task_id: str, key: str) -> dict[str, Any]:
    """Import provenance as a new task into a brand-new operational ledger.

    The source must be a sealed backup. An existing target can only replay the
    exact first recovery, using its durable marker and original receipts, and
    is never modified by this API. Fresh identity prevents revived leases even
    when callers remember the old task ID, command key or fence.
    """
    old = _existing(source)
    task_id = _text(task_id, "task_id")
    new_task_id = _text(new_task_id, "new_task_id")
    key = _text(key, "key")
    try:
        requested = Path(target)
        dest = requested.parent.resolve() / requested.name
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise DomainError("recovery target must be a local ledger path") from exc
    if _is_present(dest):
        dest = _existing(dest)
    _different_target(old, dest)
    _assert_no_sidecars(old)
    source_digest = _sha256(old)
    inventory = inspect_backup(old)
    if _sha256(old) != source_digest:
        raise DomainError("backup changed during verification")
    _assert_no_sidecars(old)
    matches = [task for task in inventory["tasks"] if task["task_id"] == task_id]
    if not matches:
        raise DomainError("source task does not exist")
    if any(task["task_id"] == new_task_id for task in inventory["tasks"]):
        raise DomainError("new recovery task ID must not be any source task ID")
    item = matches[0]
    provenance = {field: item[field] for field in ("task_id", "state", "revision", "head_hash")}
    provenance["sha256"] = source_digest
    _different_target(old, dest)
    if _is_present(dest):
        created = _replay_recovery(dest, provenance, item["title"], new_task_id, key)
    else:
        _assert_new_destination(dest)
        fd, name = tempfile.mkstemp(prefix=".xuanzhi-recovery-", suffix=".sqlite", dir=dest.parent)
        os.close(fd)
        staging = Path(name)
        try:
            with Store(staging) as store:
                created = _fresh_recovery(store, provenance, item["title"], new_task_id, key)
            # Ensure the new database is a standalone, ordinary operational
            # ledger with the persisted recovery marker and no inherited lease.
            _assert_no_sidecars(staging)
            if _replay_recovery(staging, provenance, item["title"], new_task_id, key) != created:
                raise DomainError("staged recovery receipt did not verify")
            with Store(staging, readonly=True) as store:
                if store.lease(new_task_id)["state"] != "unmanaged":
                    raise DomainError("staged recovery must not contain an inherited lease")
            _publish(staging, dest)
        finally:
            _cleanup(staging)
    # A replay returns the original receipt's initial lease state, not current
    # authority. Obtain a fresh claim using the new task identity before work.
    return {"task": created, "source": provenance, "lease": Store._unmanaged(new_task_id)}
