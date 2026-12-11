"""Local, deterministic task-state governance and durable command receipts.

The SQLite event stream is the authoritative history. A transactional projection
makes ordinary queries cheap; verify() independently replays the stream. This is
not an authentication or authorization service: the caller owns the provenance
of external decisions and supplies a reference to them, not credentials.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator


class DomainError(ValueError):
    """A proposed command or stored state violates the governance contract."""


# Baseline v1 from policies/state_transitions.yaml, task_state only. We preserve
# the existing ledger semantics, including the intentional failed/cooldown paths.
ALLOWED: dict[str, frozenset[str]] = {
    "created": frozenset({"intake"}),
    "intake": frozenset({"planning", "cancelled"}),
    "planning": frozenset({"planned", "blocked", "cancelled"}),
    "planned": frozenset({"running", "waiting_resource", "blocked", "cancelled"}),
    "running": frozenset({"waiting_review", "waiting_approval", "waiting_external", "waiting_user", "waiting_resource", "paused", "blocked", "stalled", "completed", "failed", "cancelled"}),
    "waiting_review": frozenset({"running", "replanning", "escalating", "completed"}),
    "waiting_approval": frozenset({"running", "replanning", "escalating", "cancelled"}),
    "waiting_external": frozenset({"running", "blocked", "stalled", "cancelled"}),
    "waiting_user": frozenset({"running", "blocked", "cancelled"}),
    "waiting_resource": frozenset({"running", "blocked", "stalled", "cancelled"}),
    "paused": frozenset({"running", "cancelled", "archived"}),
    "blocked": frozenset({"replanning", "escalating", "cancelled", "archived"}),
    "stalled": frozenset({"running", "replanning", "escalating", "failed", "cancelled"}),
    "replanning": frozenset({"planned", "running", "blocked", "escalating", "cancelled"}),
    "escalating": frozenset({"replanning", "cancelled", "archived"}),
    "completed": frozenset({"cooldown", "archived"}),
    "failed": frozenset({"replanning", "escalating", "cooldown", "archived"}),
    "cancelled": frozenset({"archived"}),
    "archived": frozenset(),
    "cooldown": frozenset({"replanning", "archived"}),
}
_GATES: dict[tuple[str, str], tuple[str, str]] = {
    ("waiting_review", "running"): ("review_state", "review_passed"),
    ("waiting_review", "completed"): ("review_state", "review_passed"),
    ("waiting_review", "replanning"): ("review_state", "review_failed"),
    ("waiting_review", "escalating"): ("review_state", "review_conflicted"),
    ("waiting_approval", "running"): ("approval_state", "approval_granted"),
    ("waiting_approval", "replanning"): ("approval_state", "approval_rejected"),
    ("waiting_approval", "escalating"): ("approval_state", "approval_escalated"),
}


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise DomainError(f"{label} must be a nonempty string")
    # Avoid ambiguous encodings at the database boundary.
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise DomainError(f"{label} is not valid UTF-8") from exc
    return value


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise DomainError("evidence/command must be valid JSON") from exc


def _digest(value: Any) -> str:
    try:
        return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()
    except UnicodeError as exc:
        raise DomainError("evidence/command is not valid UTF-8") from exc


def _check_json_types(value: Any, active: set[int] | None = None) -> None:
    """Reject lossy coercions, e.g. integer dictionary keys and tuple/list alias.

    Cycle checking keeps invalid self-referential structures in DomainError.
    Nonfinite numeric values are rejected by canonical serialization.
    """
    if value is None or type(value) in (str, bool, int, float):
        return
    if type(value) not in (dict, list):
        raise DomainError("evidence must contain only JSON-native types")
    active = set() if active is None else active
    if id(value) in active:
        raise DomainError("evidence must not contain cycles")
    active.add(id(value))
    try:
        if isinstance(value, dict):
            if any(type(k) is not str for k in value):
                raise DomainError("evidence keys must be strings")
            for child in value.values():
                _check_json_types(child, active)
        else:
            for child in value:
                _check_json_types(child, active)
    finally:
        active.remove(id(value))


def _evidence(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if type(value) is not dict:
        raise DomainError("evidence must be a JSON object")
    try:
        _check_json_types(value)
        encoded = _json(value)
        encoded.encode("utf-8")
        return json.loads(encoded)
    except (RecursionError, UnicodeError) as exc:
        raise DomainError("invalid JSON evidence") from exc


def _guard(before: str, after: str, evidence: dict[str, Any]) -> None:
    if after not in ALLOWED.get(before, frozenset()):
        raise DomainError(f"transition {before} → {after} is not allowed")
    gate = _GATES.get((before, after))
    if gate:
        field, required = gate
        if evidence.get(field) != required:
            raise DomainError(f"transition {before} → {after} requires {field}={required}")
        _text(evidence.get("evidence_ref"), "evidence_ref")


def choices(state: str) -> list[dict[str, Any]]:
    """Return deterministic next-state options and mandatory local evidence fields."""
    state = _text(state, "state")
    if state not in ALLOWED:
        raise DomainError(f"unknown state: {state}")
    options = []
    for target in sorted(ALLOWED[state]):
        gate = _GATES.get((state, target))
        requires = {gate[0]: gate[1], "evidence_ref": "<nonempty>"} if gate else {}
        options.append(dict(state=target, requires=requires))
    return options


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


_APPLICATION_ID = 0x585A4331  # XZC1 / Xuanzhi Core
_SCHEMA_VERSION = 1

_MAX_PAGE_OFFSET = (1 << 63) - 1  # SQLite signed 64-bit LIMIT/OFFSET bindings
_MAX_PAGE_LIMIT = 500


def _page_bounds(offset: int, limit: int) -> None:
    if type(offset) is not int or not 0 <= offset <= _MAX_PAGE_OFFSET:
        raise DomainError(f"offset must be an integer between 0 and {_MAX_PAGE_OFFSET}")
    if type(limit) is not int or not 1 <= limit <= _MAX_PAGE_LIMIT:
        raise DomainError(f"limit must be an integer between 1 and {_MAX_PAGE_LIMIT}")


def _page_result(items: list[dict[str, Any]], total: int, offset: int) -> dict[str, Any]:
    end = offset + len(items)
    return {"items": items, "total": total, "next_offset": end if end < total else None}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  state TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK(revision >= 1),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  task_id TEXT NOT NULL REFERENCES tasks(task_id),
  revision INTEGER NOT NULL CHECK(revision >= 1),
  command_key TEXT NOT NULL UNIQUE,
  body TEXT NOT NULL,
  hash TEXT NOT NULL,
  PRIMARY KEY(task_id, revision)
);
CREATE TABLE IF NOT EXISTS receipts (
  command_key TEXT PRIMARY KEY REFERENCES events(command_key),
  request_hash TEXT NOT NULL,
  response TEXT NOT NULL
);
"""
_PUBLIC_FIELDS = ("task_id", "title", "state", "revision", "created_at", "updated_at")
_EVENT_FIELDS = {"task_id", "title", "revision", "from_state", "state", "actor", "evidence", "key", "at", "prev_hash"}


def _decode_object(raw: Any, fields: set[str], label: str) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for name, value in pairs:
            if name in result:
                raise DomainError(f"invalid serialized {label}: duplicate keys")
            result[name] = value
        return result

    try:
        if not isinstance(raw, str):
            raise DomainError(f"invalid serialized {label}: expected text")
        value = json.loads(raw, object_pairs_hook=reject_duplicates)
        if type(value) is not dict or set(value) != fields:
            raise DomainError(f"invalid serialized {label}: object fields differ")
        _json(value).encode("utf-8")  # reject nonfinite values and invalid UTF-8
        return value
    except DomainError:
        raise
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise DomainError(f"invalid serialized {label}") from exc


def _stored_snapshot(raw: Any) -> dict[str, Any]:
    value = _decode_object(raw, set(_PUBLIC_FIELDS), "command receipt")
    _validate_snapshot(value)
    return value


def _validate_snapshot(value: dict[str, Any]) -> None:
    for field in ("task_id", "title", "state", "created_at", "updated_at"):
        _text(value[field], field)
    if value["state"] not in ALLOWED or type(value["revision"]) is not int or value["revision"] < 1:
        raise DomainError("invalid task snapshot")


def _event_body(row: sqlite3.Row) -> dict[str, Any]:
    body = _decode_object(row["body"], _EVENT_FIELDS, "event")
    for field in ("task_id", "title", "state", "actor", "key", "at"):
        _text(body[field], field)
    if (type(body["revision"]) is not int or body["revision"] < 1
            or body["revision"] != row["revision"] or body["task_id"] != row["task_id"]
            or body["key"] != row["command_key"] or body["state"] not in ALLOWED
            or (body["from_state"] is not None and (not isinstance(body["from_state"], str) or body["from_state"] not in ALLOWED))
            or type(body["evidence"]) is not dict or _digest(body) != row["hash"]):
        raise DomainError("invalid serialized event or integrity hash")
    _evidence(body["evidence"])
    return body



class Store:
    """SQLite-backed task ledger. Operations across processes serialize in SQLite.

    `expected` is an integer optimistic revision. `key` identifies the whole
    command globally: retries with identical inputs return their original result.
    Keep evidence references opaque and non-secret. The kernel performs no side effects
    outside its own database and does not itself execute tasks.
    """

    def __init__(self, path: str | os.PathLike[str], *, readonly: bool = False):
        self._lock = threading.RLock()
        self._readonly = readonly
        if readonly:
            # mode=ro prevents read operations from creating a file or schema.
            # Path.as_uri safely escapes URI control characters in filenames.
            location = Path(path).resolve().as_uri() + "?mode=ro"
        else:
            location = os.fspath(path)
        try:
            self._db = sqlite3.connect(location, timeout=10, isolation_level=None,
                                       check_same_thread=False, uri=readonly)
        except sqlite3.Error as exc:
            if readonly:
                raise DomainError("unable to open existing task ledger read-only") from exc
            raise
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA busy_timeout = 10000")
            if readonly:
                with self._transaction(write=False):
                    self._require_schema()
            else:
                self._initialize()
        except BaseException as exc:
            self._db.close()
            if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError):
                raise DomainError("not a valid task ledger") from exc
            raise

    def _schema_identity(self) -> tuple[int, int]:
        return (self._db.execute("PRAGMA application_id").fetchone()[0],
                self._db.execute("PRAGMA user_version").fetchone()[0])

    def _initialize(self) -> None:
        # A second writer will see our committed markers/schema after obtaining
        # the same SQLite lock. Avoid executescript(), which implicitly commits.
        with self._transaction(write=True) as db:
            identity = self._schema_identity()
            if identity == (_APPLICATION_ID, _SCHEMA_VERSION):
                self._require_schema()
                return
            if identity != (0, 0):
                raise DomainError("foreign or unsupported task ledger format")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone():
                raise DomainError("refusing to initialize a database that already contains other objects")
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            self._require_schema()

    def _require_schema(self) -> None:
        if self._schema_identity() != (_APPLICATION_ID, _SCHEMA_VERSION):
            raise DomainError("foreign or unsupported task ledger format")
        required = {
            "tasks": (*_PUBLIC_FIELDS, "last_hash"),
            "events": ("task_id", "revision", "command_key", "body", "hash"),
            "receipts": ("command_key", "request_hash", "response"),
        }
        primary = {"tasks": ("task_id",), "events": ("task_id", "revision"),
                   "receipts": ("command_key",)}
        # The original v1 declarations use TEXT PRIMARY KEY for these two
        # columns, for which SQLite reports notnull=0. Retain that valid v1
        # layout without migration; every other column explicitly requires
        # NOT NULL. Reject a legacy-null identifier rather than silently use it.
        legacy_nullable_pk = {("tasks", "task_id"), ("receipts", "command_key")}
        foreign = {
            "tasks": set(),
            "events": {("tasks", "task_id", "task_id", "NO ACTION", "NO ACTION", "NONE")},
            "receipts": {("events", "command_key", "command_key", "NO ACTION", "NO ACTION", "NONE")},
        }
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {name for name in tables if not name.startswith("sqlite_")} != set(required):
            raise DomainError("not a valid task ledger")
        for table, expected in required.items():
            columns = self._db.execute(f"PRAGMA table_xinfo({table})").fetchall()
            if tuple(row[1] for row in columns) != expected:
                raise DomainError(f"invalid schema columns: {table}")
            for row in columns:
                _, name, kind, notnull, default, pk, hidden = row
                required_pk = primary[table].index(name) + 1 if name in primary[table] else 0
                required_type = "INTEGER" if name == "revision" else "TEXT"
                if (kind.upper() != required_type or pk != required_pk or default is not None
                        or hidden or (not notnull and (table, name) not in legacy_nullable_pk)):
                    raise DomainError(f"invalid schema constraint: {table}.{name}")
                if (table, name) in legacy_nullable_pk and not notnull:
                    # Names are from the fixed expected schema, not user input.
                    if self._db.execute(f"SELECT 1 FROM {table} WHERE {name} IS NULL LIMIT 1").fetchone():
                        raise DomainError(f"null primary identifier: {table}.{name}")
            actual_unique = []
            for index in self._db.execute(f"PRAGMA index_list({table})"):
                if not index[2]:
                    continue
                parts = self._db.execute("SELECT * FROM pragma_index_xinfo(?)", (index[1],))
                keys = tuple((part[2], part[3], part[4]) for part in parts if part[5])
                actual_unique.append((index[3], index[4], keys))
            expected_unique = [("pk", 0, tuple((name, 0, "BINARY") for name in primary[table]))]
            if table == "events":
                expected_unique.append(("u", 0, (("command_key", 0, "BINARY"),)))
            if sorted(actual_unique, key=repr) != sorted(expected_unique, key=repr):
                raise DomainError(f"invalid unique/primary index constraints: {table}")
            fks = self._db.execute(f"PRAGMA foreign_key_list({table})").fetchall()
            if (len(fks) != len(foreign[table]) or any(row[1] != 0 for row in fks)
                    or {tuple(row)[2:] for row in fks} != foreign[table]):
                raise DomainError(f"invalid foreign key constraints: {table}")

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        if write and self._readonly:
            raise DomainError("task ledger is read-only")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    @staticmethod
    def _task(db: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise DomainError(f"task does not exist: {task_id}")
        return row

    @staticmethod
    def _public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        value = {field: row[field] for field in _PUBLIC_FIELDS}
        _validate_snapshot(value)
        return value

    @staticmethod
    def _receipt(db: sqlite3.Connection, key: str, request: dict[str, Any]) -> dict[str, Any] | None:
        saved = db.execute("SELECT request_hash, response FROM receipts WHERE command_key = ?", (key,)).fetchone()
        if saved is None:
            return None
        if saved["request_hash"] != _digest(request):
            raise DomainError(f"command key already used for a different request: {key}")
        snapshot = _stored_snapshot(saved["response"])
        event = db.execute("SELECT * FROM events WHERE command_key = ?", (key,)).fetchone()
        if event is None:
            raise DomainError("command receipt is missing its event")
        body = _event_body(event)
        if (snapshot["task_id"] != body["task_id"] or snapshot["title"] != body["title"]
                or snapshot["state"] != body["state"] or snapshot["revision"] != body["revision"]
                or snapshot["updated_at"] != body["at"]):
            raise DomainError("invalid command receipt: event and response differ")
        if (snapshot["task_id"] != request["task_id"]
                or (request["operation"] == "create" and (snapshot["revision"] != 1 or snapshot["state"] != "created" or snapshot["title"] != request["title"] or snapshot["created_at"] != body["at"]))
                or (request["operation"] == "transition" and (snapshot["revision"] != request["expected"] + 1 or snapshot["state"] != request["state"]))):
            raise DomainError("invalid command receipt: request and response differ")
        return snapshot

    @staticmethod
    def _record(db: sqlite3.Connection, body: dict[str, Any], request: dict[str, Any], snapshot: dict[str, Any]) -> None:
        db.execute("INSERT INTO events (task_id,revision,command_key,body,hash) VALUES (?,?,?,?,?)",
                   (body["task_id"], body["revision"], body["key"], _json(body), _digest(body)))
        db.execute("INSERT INTO receipts VALUES (?,?,?)",
                   (body["key"], _digest(request), _json(snapshot)))

    def create(self, task_id: str, title: str, *, key: str) -> dict[str, Any]:
        task_id, title, key = _text(task_id, "task_id"), _text(title, "title"), _text(key, "key")
        request = {"operation": "create", "task_id": task_id, "title": title}
        with self._transaction(write=True) as db:
            prior = self._receipt(db, key, request)
            if prior is not None:
                return prior
            if db.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone():
                raise DomainError(f"task already exists: {task_id}")
            at = _now()
            snapshot = dict(task_id=task_id, title=title, state="created", revision=1,
                            created_at=at, updated_at=at)
            body = dict(task_id=task_id, title=title, revision=1, from_state=None,
                        state="created", actor="local", evidence={}, key=key,
                        at=at, prev_hash=None)
            db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?)",
                       (task_id, title, "created", 1, at, at, _digest(body)))
            self._record(db, body, request, snapshot)
            return snapshot

    def transition(self, task_id: str, state: str, *, expected: int, key: str,
                   actor: str = "local", evidence: dict[str, Any] | None = None) -> dict[str, Any]:
        task_id, state = _text(task_id, "task_id"), _text(state, "state")
        key, actor = _text(key, "key"), _text(actor, "actor")
        if type(expected) is not int or expected < 1:
            raise DomainError("expected must be a positive integer revision")
        if state not in ALLOWED:
            raise DomainError(f"unknown state: {state}")
        proof = _evidence(evidence)
        request = dict(operation="transition", task_id=task_id, state=state, expected=expected,
                       actor=actor, evidence=proof)
        with self._transaction(write=True) as db:
            prior = self._receipt(db, key, request)
            if prior is not None:
                return prior
            current = self._task(db, task_id)
            if current["revision"] != expected:
                raise DomainError(f"revision conflict: expected {expected}, found {current['revision']}")
            _guard(current["state"], state, proof)
            at = _now()
            body = dict(task_id=task_id, title=current["title"], revision=expected + 1,
                        from_state=current["state"], state=state, actor=actor,
                        evidence=proof, key=key, at=at, prev_hash=current["last_hash"])
            snapshot = self._public(current)
            snapshot.update(state=state, revision=expected + 1, updated_at=at)
            updated = db.execute("""UPDATE tasks SET state=?,revision=?,updated_at=?,last_hash=?
                                  WHERE task_id=? AND revision=?""",
                                 (state, expected + 1, at, _digest(body), task_id, expected))
            if updated.rowcount != 1:
                raise DomainError("revision conflict")
            self._record(db, body, request, snapshot)
            return snapshot

    def get(self, task_id: str) -> dict[str, Any]:
        with self._transaction(write=False) as db:
            return self._public(self._task(db, _text(task_id, "task_id")))

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._transaction(write=False) as db:
            return [self._public(row) for row in db.execute("SELECT * FROM tasks ORDER BY task_id")]

    def list_tasks_page(self, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Return a bounded task page; total and items share one DB snapshot.

        Sorting matches list_tasks(). Other calls may observe later writes.
        """
        _page_bounds(offset, limit)
        with self._transaction(write=False) as db:
            total = db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            items = [self._public(row) for row in db.execute(
                "SELECT * FROM tasks ORDER BY task_id LIMIT ? OFFSET ?", (limit, offset))]
            return _page_result(items, total, offset)

    @staticmethod
    def _rows(db: sqlite3.Connection, task_id: str) -> list[sqlite3.Row]:
        return db.execute("SELECT * FROM events WHERE task_id=? ORDER BY revision", (task_id,)).fetchall()

    def events(self, task_id: str) -> list[dict[str, Any]]:
        with self._transaction(write=False) as db:
            task_id = _text(task_id, "task_id")
            self._task(db, task_id)
            return [dict(_event_body(row), hash=row["hash"]) for row in self._rows(db, task_id)]

    def events_page(self, task_id: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Return a bounded revision-ordered event page without reading all events."""
        _page_bounds(offset, limit)
        task_id = _text(task_id, "task_id")
        with self._transaction(write=False) as db:
            self._task(db, task_id)
            total = db.execute("SELECT COUNT(*) FROM events WHERE task_id=?", (task_id,)).fetchone()[0]
            items = [dict(_event_body(row), hash=row["hash"]) for row in db.execute(
                "SELECT * FROM events WHERE task_id=? ORDER BY revision LIMIT ? OFFSET ?",
                (task_id, limit, offset))]
            return _page_result(items, total, offset)

    def _replay(self, db: sqlite3.Connection, task: dict[str, Any], head_hash: str,
                *, limit: int = 0) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Replay all events and receipts; retain at most `limit` recent bodies.

        The caller must hold the task's read snapshot. The indexed join avoids
        a second query/parse per event; iteration keeps memory bounded.
        """
        task_id = task["task_id"]
        rows = db.execute("""SELECT e.*, r.request_hash AS receipt_request_hash,
                                      r.response AS receipt_response
                               FROM events AS e
                               LEFT JOIN receipts AS r ON e.command_key = r.command_key
                               WHERE e.task_id = ? ORDER BY e.revision""", (task_id,))
        recent: deque[dict[str, Any]] = deque(maxlen=limit)
        prev_hash = None
        before: dict[str, Any] | None = None
        count = 0
        for count, row in enumerate(rows, 1):
            body = _event_body(row)
            if body["revision"] != count or body["prev_hash"] != prev_hash:
                raise DomainError(f"invalid event chain at revision {count}")
            if before is None:
                if (body["state"] != "created" or body["from_state"] is not None
                        or body["evidence"] or body["actor"] != "local"):
                    raise DomainError("invalid creation event")
                request = dict(operation="create", task_id=task_id, title=body["title"])
                created_at = body["at"]
            else:
                if body["from_state"] != before["state"] or body["title"] != before["title"]:
                    raise DomainError(f"invalid replay at revision {count}")
                _guard(body["from_state"], body["state"], body["evidence"])
                request = dict(operation="transition", task_id=task_id, state=body["state"],
                               expected=count - 1, actor=body["actor"], evidence=body["evidence"])
                created_at = before["created_at"]
            before = dict(task_id=task_id, title=body["title"], revision=count,
                          state=body["state"], created_at=created_at, updated_at=body["at"])
            if (row["receipt_request_hash"] != _digest(request)
                    or _stored_snapshot(row["receipt_response"]) != before):
                raise DomainError(f"invalid command receipt at revision {count}")
            prev_hash = row["hash"]
            if limit:
                recent.append(dict(body, hash=prev_hash))
        if before != task or prev_hash != head_hash:
            raise DomainError("task projection differs from event history")
        return dict(ok=True, revision=task["revision"], event_count=count,
                    head_hash=prev_hash), list(recent)

    def verify(self, task_id: str) -> dict[str, Any]:
        """Replay a consistent database snapshot; fail on ledger/projection mismatch.

        SHA-256 links detect corruption/accidental mutation, but are not signatures
        and cannot defend against an adversary who can replace the entire database.
        """
        task_id = _text(task_id, "task_id")
        with self._transaction(write=False) as db:
            row = self._task(db, task_id)
            integrity, _ = self._replay(db, self._public(row), row["last_hash"])
            # Preserve the existing verification API; handoff adds the head hash.
            return dict(task_id=task_id, ok=True, revision=integrity["revision"],
                        event_count=integrity["event_count"])

    def handoff(self, task_id: str, *, limit: int = 8) -> dict[str, Any]:
        """Return a verified, bounded task handoff from one read snapshot.

        The complete history (including receipts) is replayed, even if only a
        small recent window is requested. A corrupt or absent task raises
        DomainError; no partial handoff is returned. The next choices describe
        local transition rules, not authority to execute external actions.
        """
        if type(limit) is not int or not 1 <= limit <= 50:
            raise DomainError("handoff limit must be an integer between 1 and 50")
        task_id = _text(task_id, "task_id")
        with self._transaction(write=False) as db:
            row = self._task(db, task_id)
            task = self._public(row)
            integrity, recent = self._replay(db, task, row["last_hash"], limit=limit)
            return dict(schema_version=1, task=task, integrity=integrity, recent_events=recent,
                        omitted_events=integrity["event_count"] - len(recent), next=choices(task["state"]))
