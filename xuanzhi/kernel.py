"""Local, deterministic task-state governance and durable command receipts.

The SQLite event stream is the authoritative history. A transactional projection
makes ordinary queries cheap; verify() independently replays the stream. This is
not an authentication or authorization service: the caller owns the provenance
of external decisions and supplies a reference to them, not credentials.
"""
from __future__ import annotations

from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator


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
_RECOVERY_APPLICATION_ID = 0x585A5243  # XZRC / fresh recovered ledger
_BACKUP_APPLICATION_ID = 0x585A424B  # XZBK / sealed historical backup
_SCHEMA_VERSION = 3
_READABLE_VERSIONS = (1, 2, _SCHEMA_VERSION)

_MAX_PAGE_OFFSET = (1 << 63) - 1  # SQLite signed 64-bit LIMIT/OFFSET bindings
_MAX_PAGE_LIMIT = 500

# A stage selects work; it never performs the corresponding state transition.
# Running work is deliberately *not* an execution candidate. A missing worker
# cannot tell us whether a remote action succeeded.
QUEUE_STAGES = {
    "intake": ("created", "intake"),
    "planning": ("planning", "replanning"),
    "execution": ("planned",),
    "review": ("waiting_review",),
    "reconcile": ("running",),
}


def _stage(value: Any) -> str:
    if type(value) is not str or value not in QUEUE_STAGES:
        raise DomainError("unknown queue stage")
    return value


def _page_bounds(offset: int, limit: int) -> None:
    if type(offset) is not int or not 0 <= offset <= _MAX_PAGE_OFFSET:
        raise DomainError(f"offset must be an integer between 0 and {_MAX_PAGE_OFFSET}")
    if type(limit) is not int or not 1 <= limit <= _MAX_PAGE_LIMIT:
        raise DomainError(f"limit must be an integer between 1 and {_MAX_PAGE_LIMIT}")


def _page_result(items: list[dict[str, Any]], total: int, offset: int) -> dict[str, Any]:
    end = offset + len(items)
    return {"items": items, "total": total, "next_offset": end if end < total else None}

_SCHEMA_V1 = """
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
_LEASE_SCHEMA = """
CREATE TABLE task_leases (
  task_id TEXT NOT NULL PRIMARY KEY REFERENCES tasks(task_id),
  owner TEXT NOT NULL,
  fence INTEGER NOT NULL CHECK(fence >= 1),
  expires_at_ms INTEGER NOT NULL CHECK(expires_at_ms >= 0),
  released INTEGER NOT NULL CHECK(released IN (0, 1))
);
CREATE TABLE lease_receipts (
  command_key TEXT NOT NULL PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(task_id),
  request_hash TEXT NOT NULL,
  response TEXT NOT NULL
);
CREATE INDEX lease_receipts_task_id_idx ON lease_receipts(task_id);
"""
_OBSERVATION_SCHEMA = """
CREATE TABLE quota_denials (
  task_id TEXT NOT NULL PRIMARY KEY REFERENCES tasks(task_id),
  wait_hash TEXT NOT NULL,
  observed_at_s INTEGER NOT NULL CHECK(observed_at_s > 0)
);
"""
_SCHEMA = _SCHEMA_V1 + _LEASE_SCHEMA + _OBSERVATION_SCHEMA
_MAX_FENCE = (1 << 63) - 1
_MAX_LEASE_TTL = 86_400
_LEASE_FIELDS = {"task_id", "state", "owner", "fence", "expires_at_ms"}


def _validate_fence(fence: Any) -> int:
    if type(fence) is not int or not 1 <= fence <= _MAX_FENCE:
        raise DomainError(f"fence must be an integer between 1 and {_MAX_FENCE}")
    return fence


def _validate_ttl(ttl: Any) -> int:
    if type(ttl) is not int or not 1 <= ttl <= _MAX_LEASE_TTL:
        raise DomainError(f"ttl must be integer seconds between 1 and {_MAX_LEASE_TTL}")
    return ttl


def _validate_expiry(expiry: Any) -> int:
    if type(expiry) is not int or not 0 <= expiry <= _MAX_FENCE:
        raise DomainError("invalid lease expiration timestamp")
    return expiry

_PUBLIC_FIELDS = ("task_id", "title", "state", "revision", "created_at", "updated_at")
_EVENT_FIELDS = {"task_id", "title", "revision", "from_state", "state", "actor", "evidence", "key", "at", "prev_hash"}


def _decode_object(raw: Any, fields: set[str], label: str, *, optional: set[str] | None = None) -> dict[str, Any]:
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
        if type(value) is not dict or not fields <= set(value) <= (fields | (optional or set())):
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
    body = _decode_object(row["body"], _EVENT_FIELDS, "event", optional={"fence"})
    if "fence" in body:
        _validate_fence(body["fence"])
        if body["from_state"] is None:
            raise DomainError("a creation event must not carry a fence")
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


def _event_request(body: dict[str, Any]) -> dict[str, Any]:
    if body["from_state"] is None:
        return dict(operation="create", task_id=body["task_id"], title=body["title"])
    request = dict(operation="transition", task_id=body["task_id"], state=body["state"],
                   expected=body["revision"] - 1, actor=body["actor"], evidence=body["evidence"])
    if "fence" in body:
        request["fence"] = body["fence"]
    return request


def _stored_lease(raw: Any) -> dict[str, Any]:
    value = _decode_object(raw, _LEASE_FIELDS, "lease receipt")
    _text(value["task_id"], "task_id")
    _text(value["owner"], "owner")
    _validate_fence(value["fence"])
    _validate_expiry(value["expires_at_ms"])
    if value["state"] not in ("active", "released"):
        raise DomainError("invalid historical lease receipt state")
    return value



class Store:
    """SQLite-backed task ledger. Operations across processes serialize in SQLite.

    `expected` is an integer optimistic revision. `key` identifies the whole
    command globally: retries with identical inputs return their original result.
    Keep evidence references opaque and non-secret. The kernel performs no side effects
    outside its own database and does not itself execute tasks.
    """

    def __init__(self, path: str | os.PathLike[str], *, readonly: bool = False,
                 clock: Callable[[], float] | None = None):
        self._lock = threading.RLock()
        self._readonly = readonly
        self._clock = time.time if clock is None else clock
        if not callable(self._clock):
            raise DomainError("clock must be callable")
        self._schema_version = 0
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
                    identity, version = self._schema_identity()
                    if identity != _APPLICATION_ID or version not in _READABLE_VERSIONS:
                        raise DomainError("foreign or unsupported task ledger format")
                    self._require_schema(version)
                    self._schema_version = version
            else:
                self._initialize()
        except BaseException as exc:
            self._db.close()
            if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError):
                raise DomainError("not a valid task ledger") from exc
            raise

    def _schema_identity(self) -> tuple[int, int]:
        identity = self._db.execute("PRAGMA application_id").fetchone()[0]
        # A fresh-identity operational recovery ledger is a normal writable
        # ledger, but its distinct persisted marker permits exact recovery
        # receipt retries without treating arbitrary live databases as targets.
        if identity == _RECOVERY_APPLICATION_ID:
            identity = _APPLICATION_ID
        return identity, self._db.execute("PRAGMA user_version").fetchone()[0]

    @staticmethod
    def _create_schema(db: sqlite3.Connection, schema: str) -> None:
        for statement in schema.split(";"):
            if statement.strip():
                db.execute(statement)

    def _initialize(self) -> None:
        # One write lock serializes initialization/migration across processes;
        # an error rolls back both DDL and the version marker. Never use
        # executescript(), which would commit a transaction implicitly.
        with self._transaction(write=True) as db:
            identity = self._schema_identity()
            if identity == (_APPLICATION_ID, _SCHEMA_VERSION):
                self._require_schema(_SCHEMA_VERSION)
            elif identity[0] == _APPLICATION_ID and identity[1] in (1, 2):
                self._require_schema(identity[1])  # validate before touching legacy files
                if identity[1] == 1:
                    self._create_schema(db, _LEASE_SCHEMA)
                    db.execute("PRAGMA user_version = 2")
                    self._require_schema(2)
                self._create_schema(db, _OBSERVATION_SCHEMA)
                db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                self._require_schema(_SCHEMA_VERSION)
            elif identity == (0, 0):
                if db.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone():
                    raise DomainError("refusing to initialize a database that already contains other objects")
                self._create_schema(db, _SCHEMA)
                db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                self._require_schema(_SCHEMA_VERSION)
            else:
                raise DomainError("foreign or unsupported task ledger format")
        self._schema_version = _SCHEMA_VERSION

    def _require_schema(self, version: int) -> None:
        if self._schema_identity() != (_APPLICATION_ID, version) or version not in _READABLE_VERSIONS:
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
        if version >= 2:
            required.update(task_leases=("task_id", "owner", "fence", "expires_at_ms", "released"),
                            lease_receipts=("command_key", "task_id", "request_hash", "response"))
            primary.update(task_leases=("task_id",), lease_receipts=("command_key",))
            fk = {("tasks", "task_id", "task_id", "NO ACTION", "NO ACTION", "NONE")}
            foreign.update(task_leases=fk, lease_receipts=fk)
        if version >= 3:
            required["quota_denials"] = ("task_id", "wait_hash", "observed_at_s")
            primary["quota_denials"] = ("task_id",)
            foreign["quota_denials"] = foreign["task_leases"]
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        marker = self._db.execute("PRAGMA application_id").fetchone()[0]
        has_origin = marker == _RECOVERY_APPLICATION_ID or (marker == _BACKUP_APPLICATION_ID and "recovery_origin" in tables)
        if has_origin:
            if version < 2:
                raise DomainError("unsupported recovery ledger format")
            required["recovery_origin"] = ("marker", "request_hash", "task_id", "command_key")
            primary["recovery_origin"] = ("marker",)
            foreign["recovery_origin"] = {
                ("tasks", "task_id", "task_id", "NO ACTION", "NO ACTION", "NONE"),
                ("events", "command_key", "command_key", "NO ACTION", "NO ACTION", "NONE"),
            }

        if {name for name in tables if not name.startswith("sqlite_")} != set(required):
            raise DomainError("not a valid task ledger")
        for table, expected in required.items():
            columns = self._db.execute(f"PRAGMA table_xinfo({table})").fetchall()
            if tuple(row[1] for row in columns) != expected:
                raise DomainError(f"invalid schema columns: {table}")
            for row in columns:
                _, name, kind, notnull, default, pk, hidden = row
                required_pk = primary[table].index(name) + 1 if name in primary[table] else 0
                required_type = "INTEGER" if name in ("revision", "fence", "expires_at_ms", "released", "observed_at_s") else "TEXT"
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
        if has_origin:
            origins = self._db.execute("SELECT * FROM recovery_origin").fetchall()
            if len(origins) != 1 or origins[0]["marker"] != "origin":
                raise DomainError("invalid recovery origin marker")
            for name in ("request_hash", "task_id", "command_key"):
                _text(origins[0][name], name)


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
        if db.execute("SELECT 1 FROM lease_receipts WHERE command_key = ?", (key,)).fetchone():
            raise DomainError(f"command key already used for a lease request: {key}")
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
        if _event_request(body) != request:
            raise DomainError("invalid command receipt: event and request differ")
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
            at = self._event_time()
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
                   actor: str = "local", evidence: dict[str, Any] | None = None,
                   fence: int | None = None) -> dict[str, Any]:
        task_id, state = _text(task_id, "task_id"), _text(state, "state")
        key, actor = _text(key, "key"), _text(actor, "actor")
        if type(expected) is not int or expected < 1:
            raise DomainError("expected must be a positive integer revision")
        if state not in ALLOWED:
            raise DomainError(f"unknown state: {state}")
        proof = _evidence(evidence)
        request = dict(operation="transition", task_id=task_id, state=state, expected=expected,
                       actor=actor, evidence=proof)
        if fence is not None:
            request["fence"] = _validate_fence(fence)
        with self._transaction(write=True) as db:
            return self._write_transition(db, request, key)

    def _write_transition(self, db: sqlite3.Connection, request: dict, key: str) -> dict:
        task_id, state, expected = request["task_id"], request["state"], request["expected"]
        actor, proof, fence = request["actor"], request["evidence"], request.get("fence")
        prior = self._receipt(db, key, request)
        if prior is not None:
            return prior
        current = self._task(db, task_id)
        self._guard_fence(db, task_id, actor, fence)
        if current["revision"] != expected:
            raise DomainError(f"revision conflict: expected {expected}, found {current['revision']}")
        _guard(current["state"], state, proof)
        at = self._event_time()
        body = dict(task_id=task_id, title=current["title"], revision=expected + 1,
                    from_state=current["state"], state=state, actor=actor,
                    evidence=proof, key=key, at=at, prev_hash=current["last_hash"])
        if fence is not None:
            body["fence"] = fence
        snapshot = self._public(current)
        snapshot.update(state=state, revision=expected + 1, updated_at=at)
        updated = db.execute("""UPDATE tasks SET state=?,revision=?,updated_at=?,last_hash=?
                              WHERE task_id=? AND revision=?""",
                             (state, expected + 1, at, _digest(body), task_id, expected))
        if updated.rowcount != 1:
            raise DomainError("revision conflict")
        if current["state"] == "waiting_resource":
            # A denial belongs only to this exact wait. Re-entry starts fresh.
            db.execute("DELETE FROM quota_denials WHERE task_id=?", (task_id,))
        self._record(db, body, request, snapshot)
        return snapshot

    def _event_time(self) -> str:
        if self._clock is time.time:
            return _now()
        # Test/simulation clocks must also date the wait event itself.
        try:
            at = datetime.fromtimestamp(self._clock_ms() / 1000, timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise DomainError("clock outside representable event dates") from exc
        return at.isoformat(timespec="microseconds")

    def _clock_ms(self) -> int:
        # Persisted expiration must be comparable across process restarts.
        # A wall-clock rollback can delay expiry; takeover always advances the
        # persistent fence, so a superseded owner cannot become current again.
        value = self._clock()
        if type(value) not in (int, float) or not 0 <= value <= _MAX_FENCE // 1000:
            raise DomainError("clock must return a nonnegative finite Unix timestamp in seconds")
        if type(value) is float and not math.isfinite(value):
            raise DomainError("clock must return a finite Unix timestamp")
        return _validate_expiry(int(value * 1000))

    def _lease_schema_available(self) -> bool:
        # An RO connection opened on v1 may later see a successful migration
        # by another process. Read the marker in this transaction, not an
        # earlier cached snapshot, and recheck the new schema if it changed.
        app, version = self._schema_identity()
        if app != _APPLICATION_ID or version not in _READABLE_VERSIONS:
            raise DomainError("foreign or unsupported task ledger format")
        if version != self._schema_version:
            self._require_schema(version)
            self._schema_version = version
        return version >= 2

    @staticmethod
    def _unmanaged(task_id: str) -> dict[str, Any]:
        return dict(task_id=task_id, state="unmanaged", owner=None, fence=None, expires_at_ms=None)

    @staticmethod
    def _lease_projection(db: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
        row = db.execute("SELECT * FROM task_leases WHERE task_id = ?", (task_id,)).fetchone()
        receipt = db.execute("SELECT 1 FROM lease_receipts WHERE task_id = ? LIMIT 1", (task_id,)).fetchone()
        if (row is None) != (receipt is None):
            raise DomainError("lease projection/history mismatch")
        return row

    @staticmethod
    def _lease_view(row: sqlite3.Row, now: int) -> dict[str, Any]:
        owner = _text(row["owner"], "lease owner")
        fence = _validate_fence(row["fence"])
        expiry = _validate_expiry(row["expires_at_ms"])
        released = row["released"]
        if type(released) is not int or released not in (0, 1):
            raise DomainError("invalid lease release flag")
        state = "released" if released else ("expired" if now >= expiry else "active")
        return dict(task_id=row["task_id"], state=state, owner=owner, fence=fence, expires_at_ms=expiry)

    @staticmethod
    def _lease_receipt(db: sqlite3.Connection, key: str, request: dict[str, Any]) -> dict[str, Any] | None:
        if db.execute("SELECT 1 FROM receipts WHERE command_key = ?", (key,)).fetchone():
            raise DomainError(f"command key already used for a task request: {key}")
        saved = db.execute("SELECT * FROM lease_receipts WHERE command_key = ?", (key,)).fetchone()
        if saved is None:
            return None
        if saved["request_hash"] != _digest(request):
            raise DomainError(f"command key already used for a different request: {key}")
        previous = _stored_lease(saved["response"])
        state = "released" if request["operation"] == "release" else "active"
        if (previous["task_id"] != request["task_id"] or saved["task_id"] != request["task_id"]
                or previous["owner"] != request["owner"] or previous["state"] != state
                or ("fence" in request and previous["fence"] != request["fence"])):
            raise DomainError("invalid lease command receipt: request and response differ")
        return previous

    @staticmethod
    def _require_lease_owner(lease: dict[str, Any], owner: str, fence: int | None) -> None:
        if lease["state"] != "active":
            raise DomainError("task has no active lease; claim it before changing state")
        if fence is None or owner != lease["owner"] or fence != lease["fence"]:
            raise DomainError("current lease owner and fence are required")

    def _guard_fence(self, db: sqlite3.Connection, task_id: str, owner: str, fence: int | None) -> None:
        row = self._lease_projection(db, task_id)
        if row is None:
            if fence is not None:
                raise DomainError("task is unmanaged; no fence has been issued")
            return
        self._require_lease_owner(self._lease_view(row, self._clock_ms()), owner, fence)

    def _queue_rows(self, db: sqlite3.Connection, stage: str, *, offset: int, limit: int,
                    count: bool) -> tuple[list[dict[str, Any]], int]:
        """Query one stage at one instant under the caller's transaction."""
        states = QUEUE_STAGES[stage]
        slots = ",".join("?" for _ in states)
        managed = self._lease_schema_available()
        now = self._clock_ms()
        args: tuple[Any, ...] = states
        if managed:
            # A legacy, unmanaged running task may still have an active worker.
            join = "JOIN" if stage == "reconcile" else "LEFT JOIN"
            source = f"""FROM tasks AS t {join} task_leases AS l ON t.task_id=l.task_id
                         WHERE t.state IN ({slots})
                           AND (l.task_id IS NULL OR l.released=1 OR l.expires_at_ms<=?)"""
            args = (*args, now)
        elif stage == "reconcile":
            return [], 0
        else:
            source = f"FROM tasks AS t WHERE t.state IN ({slots})"
        total = db.execute("SELECT COUNT(*) " + source, args).fetchone()[0] if count else 0
        rows = db.execute("SELECT t.* " + source + " ORDER BY t.updated_at, t.task_id LIMIT ? OFFSET ?",
                          (*args, limit, offset))
        items = []
        for row in rows:
            task = self._public(row)
            lease = self._lease_projection(db, task["task_id"]) if managed else None
            view = self._unmanaged(task["task_id"]) if lease is None else self._lease_view(lease, now)
            items.append({"task": task, "lease": view})
        return items, total

    def queue(self, stage: str, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Preview available work. A page is not a reservation."""
        _stage(stage)
        _page_bounds(offset, limit)
        with self._transaction(write=False) as db:
            items, total = self._queue_rows(db, stage, offset=offset, limit=limit, count=True)
            return _page_result(items, total, offset)

    def claim_next(self, stage: str, owner: str, *, ttl: int, key: str) -> dict[str, Any]:
        """Claim one available task; successful retries always return the original receipt."""
        request = dict(operation="claim_next", stage=_stage(stage), owner=_text(owner, "owner"),
                       ttl=_validate_ttl(ttl))
        return self._mutate_lease(request, _text(key, "key"))

    def _mutate_lease(self, request: dict[str, Any], key: str) -> dict[str, Any]:
        with self._transaction(write=True) as db:
            if request["operation"] == "claim_next":
                # Bind the selected ID into the request hash. Resolve historical
                # retries *before* looking at today's queue, even when empty.
                saved = db.execute("SELECT task_id FROM lease_receipts WHERE command_key=?", (key,)).fetchone()
                if saved is not None:
                    request = dict(request, task_id=saved["task_id"])
                else:
                    if db.execute("SELECT 1 FROM receipts WHERE command_key=?", (key,)).fetchone():
                        raise DomainError("command key already used for a task request")
                    items, _ = self._queue_rows(db, request["stage"], offset=0, limit=1, count=False)
                    if not items:
                        raise DomainError("no available task in this stage")
                    task = items[0]["task"]
                    task_id = task["task_id"]
                    self._replay(db, task, self._task(db, task_id)["last_hash"])
                    request = dict(request, task_id=task_id)
            return self._write_lease(db, request, key)

    def _write_lease(self, db: sqlite3.Connection, request: dict, key: str) -> dict:
        owner, op = request["owner"], request["operation"]
        task_id = request["task_id"]
        prior = self._lease_receipt(db, key, request)
        if prior is not None:
            # Historical receipt, not a renewal. Never recalculate its
            # expiry or substitute the current lease for an old outcome.
            return prior
        self._task(db, task_id)
        row = self._lease_projection(db, task_id)
        now = self._clock_ms()
        old = self._unmanaged(task_id) if row is None else self._lease_view(row, now)
        if op in {"claim", "claim_next", "resume"}:
            if old["state"] == "active":
                raise DomainError("task already has an active lease; renew it or wait for expiry/release")
            fence = _validate_fence((old["fence"] or 0) + 1)
            expiry = _validate_expiry(now + request["ttl"] * 1000)
            released = 0
        else:
            fence = request["fence"]
            self._require_lease_owner(old, owner, fence)
            expiry = old["expires_at_ms"]
            if op == "renew":
                expiry = max(expiry, _validate_expiry(now + request["ttl"] * 1000))
                released = 0
            else:
                released = 1
        db.execute("""INSERT INTO task_leases (task_id,owner,fence,expires_at_ms,released)
                      VALUES (?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET
                      owner=excluded.owner, fence=excluded.fence,
                      expires_at_ms=excluded.expires_at_ms, released=excluded.released""",
                   (task_id, owner, fence, expiry, released))
        result = dict(task_id=task_id, state="released" if released else "active", owner=owner,
                      fence=fence, expires_at_ms=expiry)
        db.execute("INSERT INTO lease_receipts VALUES (?,?,?,?)",
                   (key, task_id, _digest(request), _json(result)))
        return result

    def _resume_status(self, db: sqlite3.Connection, task_id: str, *, now: int | None = None) -> tuple[dict, int]:
        row = self._task(db, task_id)
        task = self._public(row)
        integrity, recent = self._replay(db, task, row["last_hash"], limit=1)
        if now is None:
            now = self._clock_ms()
        result = dict(task_id=task_id, revision=task["revision"])
        state = task["state"]
        lease = self._lease_projection(db, task_id) if self._lease_schema_available() else None
        if state not in {"running", "waiting_resource"}:
            return dict(result, action="hold", reason=state), now
        busy = None
        if lease is not None:
            lease_view = self._lease_view(lease, now)
            if lease_view["state"] == "active":
                busy = dict(result, action="in_use", reason="active_lease",
                            lease_until_ms=lease_view["expires_at_ms"])
        if state == "running":
            if busy:
                return busy, now
            if lease is None:
                return dict(result, action="hold", reason="unmanaged_run"), now
            return dict(result, action="reconcile", reason="interrupted_run"), now

        meta = recent[-1]["evidence"]
        if meta.get("reason") != "quota_window" or meta.get("opt_in") is not True:
            return dict(result, action="hold", reason="not_opted_in_quota_wait"), now
        reset = meta.get("reset_at_s")
        try:
            scope = _text(meta.get("scope"), "scope")
            ref = _text(meta.get("checkpoint_ref"), "checkpoint_ref")
            at = datetime.fromisoformat(recent[-1]["at"])
            if at.tzinfo is None or type(reset) is not int or not 0 < reset <= _MAX_FENCE // 1000:
                raise ValueError
            wait_at_s = int(at.timestamp())
        except (ValueError, OSError, OverflowError):
            return dict(result, action="hold", reason="missing_wait_metadata"), now
        result.update(checkpoint_ref=ref, scope=scope, wait_hash=integrity["head_hash"],
                      reset_at_s=reset, wait_at_s=wait_at_s)
        if meta.get("effect") != "not_started":
            return busy or dict(result, action="reconcile", reason="check_external_result"), now
        if busy:
            return {**result, **busy}, now
        if now < reset * 1000:
            return dict(result, action="wait", reason="before_reset"), now
        return dict(result, action="check_quota", reason="fresh_signal_required"), now

    @staticmethod
    def _denial(db: sqlite3.Connection, task_id: str, digest: str) -> int | None:
        row = db.execute("SELECT * FROM quota_denials WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        if row["wait_hash"] != digest or type(row["observed_at_s"]) is not int or row["observed_at_s"] <= 0:
            raise DomainError("invalid quota denial for current wait")
        return row["observed_at_s"]

    def resume_plan(self, *, after: str | None = None, limit: int = 100) -> dict[str, Any]:
        """Recover pending checks at startup without reserving or starting work.

        A page shares one SQLite snapshot and timestamp. Unlike an offset into
        a changing set, a cursor on the immutable ID survives earlier removals.
        It is not a multi-page snapshot; newly parked work must emit its event.
        """
        _page_bounds(0, limit)
        cursor = "" if after is None else _text(after, "after")
        with self._transaction(write=False) as db:
            self._lease_schema_available()  # Fail page-wide on foreign schemas.
            now = self._clock_ms()
            rows = db.execute("""SELECT task_id, revision FROM tasks WHERE task_id>?
                                 AND state IN ('waiting_resource', 'running')
                                 ORDER BY task_id LIMIT ?""", (cursor, limit + 1)).fetchall()
            items = []
            checks: dict[str, list[str]] = {}
            deadlines = []
            for row in rows[:limit]:
                task_id = _text(row["task_id"], "task_id")
                try:
                    item, _ = self._resume_status(db, task_id, now=now)
                    if item["action"] == "check_quota":
                        if self._schema_version >= 3 and self._denial(db, task_id, item["wait_hash"]) is not None:
                            # A later event may reopen this exact wait through resume().
                            item.update(action="wait", reason="quota_unavailable")
                        else:
                            checks.setdefault(item["scope"], []).append(task_id)
                    elif item["action"] == "in_use" or item["reason"] == "before_reset":
                        # Neither an early timer nor a live lease permits a provider check.
                        deadlines.append(max(item.get("lease_until_ms", 0), item.get("reset_at_s", 0) * 1000))
                except DomainError:
                    # Never forward a damaged task's scope or checkpoint.
                    item = dict(task_id=task_id, revision=row["revision"], action="hold",
                                reason="verification_failed")
                items.append(item)
            next_after = items[-1]["task_id"] if len(rows) > limit else None
            return dict(workflow_version="1.1.0", checked_at_ms=now, items=items,
                        quota_checks=[dict(scope=k, task_ids=v) for k, v in checks.items()],
                        next_wake_ms=min(deadlines, default=None), next_after=next_after)

    def resume_status(self, task_id: str) -> dict[str, Any]:
        """Decide what the caller should check next; never implies authorization."""
        with self._transaction(write=False) as db:
            return self._resume_status(db, _text(task_id, "task_id"))[0]

    def resume(self, task_id: str, owner: str, *, ttl: int, key: str,
               signal: dict[str, Any]) -> dict[str, Any]:
        """Consume one fresh provider observation. No network or model calls."""
        task_id, owner, key = _text(task_id, "task_id"), _text(owner, "owner"), _text(key, "key")
        signal = _evidence(signal)
        if (set(signal) != {"wait_hash", "scope", "observed_at_s", "available"}
                or type(signal["available"]) is not bool
                or type(signal["observed_at_s"]) is not int or signal["observed_at_s"] <= 0):
            raise DomainError("expected wait_hash, scope, observed_at_s and boolean available")
        _text(signal["scope"], "scope")
        digest = _text(signal["wait_hash"], "wait_hash")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise DomainError("wait_hash must be a lowercase SHA-256 digest")
        request = dict(operation="resume", task_id=task_id, owner=owner,
                       ttl=_validate_ttl(ttl), signal=signal)
        with self._transaction(write=True) as db:
            prior = self._lease_receipt(db, key, request)
            result, now = self._resume_status(db, task_id)
            if prior is not None:
                # Never tell a redelivered callback to send the external action again.
                return dict(task_id=task_id, revision=result["revision"], action="recorded",
                            reason="already_handled")
            # Accept a negative observation even during handoff, but never
            # admit a new worker while the previous one still holds a lease.
            busy = result["action"] == "in_use"
            if result["action"] != "check_quota" and not (
                    busy and "wait_hash" in result and not signal["available"]):
                return result
            if digest != result["wait_hash"] or signal["scope"] != result["scope"]:
                return dict(result, action="hold", reason="different_wait_or_scope")
            observed = signal["observed_at_s"]
            if (observed < max(result["wait_at_s"], result["reset_at_s"])
                    or not 0 <= now // 1000 - observed <= 60):
                return result if busy else dict(result, reason="observation_out_of_window")
            denial = self._denial(db, task_id, digest)
            if denial is not None and observed <= denial:
                return result if busy else dict(result, action="wait", reason="quota_unavailable")
            if not signal["available"]:
                # One high-water mark per live wait. A delayed positive signal
                # cannot undo an already seen denial, even across a restart.
                db.execute("""INSERT INTO quota_denials VALUES (?, ?, ?)
                              ON CONFLICT(task_id) DO UPDATE SET observed_at_s=excluded.observed_at_s""",
                           (task_id, digest, observed))
                return result if busy else dict(result, action="wait", reason="quota_unavailable")

            # One write transaction: either both the lease and transition persist,
            # or neither does. No HTTP request or external action inside the lock.
            lease = self._write_lease(db, request, key)
            proof = dict(wait_hash=digest, scope=result["scope"], checkpoint_ref=result["checkpoint_ref"],
                         observed_at_s=observed, reason="quota_available")
            move_key = "resume-event:" + _digest(key)
            move = dict(operation="transition", task_id=task_id, state="running",
                        expected=result["revision"], actor=owner, evidence=proof, fence=lease["fence"])
            task = self._write_transition(db, move, move_key)
            return dict(result, action="resumed", reason="quota_available",
                        revision=task["revision"], lease=lease)

    def claim(self, task_id: str, owner: str, *, ttl: int, key: str) -> dict[str, Any]:
        """Claim a currently unowned/expired/released task with a fresh durable fence."""
        request = dict(operation="claim", task_id=_text(task_id, "task_id"),
                       owner=_text(owner, "owner"), ttl=_validate_ttl(ttl))
        return self._mutate_lease(request, _text(key, "key"))

    def renew(self, task_id: str, owner: str, *, fence: int, ttl: int, key: str) -> dict[str, Any]:
        """Extend the active lease only if its exact owner and fence still match."""
        request = dict(operation="renew", task_id=_text(task_id, "task_id"), owner=_text(owner, "owner"),
                       fence=_validate_fence(fence), ttl=_validate_ttl(ttl))
        return self._mutate_lease(request, _text(key, "key"))

    def release(self, task_id: str, owner: str, *, fence: int, key: str) -> dict[str, Any]:
        """Close an active lease without erasing its fence/history."""
        request = dict(operation="release", task_id=_text(task_id, "task_id"),
                       owner=_text(owner, "owner"), fence=_validate_fence(fence))
        return self._mutate_lease(request, _text(key, "key"))

    def lease(self, task_id: str) -> dict[str, Any]:
        """Current lease state, unlike command replies which are historical receipts."""
        task_id = _text(task_id, "task_id")
        with self._transaction(write=False) as db:
            self._task(db, task_id)
            if not self._lease_schema_available():
                return self._unmanaged(task_id)
            row = self._lease_projection(db, task_id)
            return self._unmanaged(task_id) if row is None else self._lease_view(row, self._clock_ms())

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
        # Do not leave a streaming statement open in an exception traceback.
        # Windows cannot unlink a failed backup until its last reader closes.
        with closing(rows):
            for count, row in enumerate(rows, 1):
                body = _event_body(row)
                if body["revision"] != count or body["prev_hash"] != prev_hash:
                    raise DomainError(f"invalid event chain at revision {count}")
                if before is None:
                    if (body["state"] != "created" or body["from_state"] is not None
                            or body["evidence"] or body["actor"] != "local"):
                        raise DomainError("invalid creation event")
                    created_at = body["at"]
                else:
                    if body["from_state"] != before["state"] or body["title"] != before["title"]:
                        raise DomainError(f"invalid replay at revision {count}")
                    _guard(body["from_state"], body["state"], body["evidence"])
                    created_at = before["created_at"]
                before = dict(task_id=task_id, title=body["title"], revision=count,
                              state=body["state"], created_at=created_at, updated_at=body["at"])
                if (row["receipt_request_hash"] != _digest(_event_request(body))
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
            packet = dict(schema_version=1, task=task, integrity=integrity, recent_events=recent,
                          omitted_events=integrity["event_count"] - len(recent), next=choices(task["state"]))
            if self._lease_schema_available():
                lease = self._lease_projection(db, task_id)
                if lease is not None:
                    # The row shares the same DB snapshot; its expiry state
                    # uses the current wall-clock observation. Ownership is
                    # not implied by integrity verification or handoff.
                    packet["lease"] = self._lease_view(lease, self._clock_ms())
            return packet
