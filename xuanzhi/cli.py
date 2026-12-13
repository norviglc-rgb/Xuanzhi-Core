"""Offline command-line interface for Xuanzhi's durable governance kernel."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .kernel import DomainError, Store, QUEUE_STAGES


class InputError(ValueError):
    """Command input is malformed, before any storage side effect."""


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InputError(message)


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if parsed < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return parsed


def _lease_ttl(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 86400:
        raise argparse.ArgumentTypeError("lease TTL must be between 1 and 86400 seconds")
    return parsed


def _fence(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 2**63 - 1:
        raise argparse.ArgumentTypeError("lease fence exceeds the signed 64-bit range")
    return parsed


def _handoff_limit(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 50:
        raise argparse.ArgumentTypeError("handoff limit must be between 1 and 50")
    return parsed


def _nonblank(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("expected nonempty text")
    return value


def _invalid_constant(value: str) -> None:
    raise ValueError(f"non-finite numeric constant is not JSON: {value}")


def _unique_object(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in items:
        if key in result:
            raise ValueError(f"duplicate JSON member: {key!r}")
        result[key] = item
    return result


def _evidence(value: str) -> dict[str, Any]:
    try:
        parsed = json.loads(value, parse_constant=_invalid_constant, object_pairs_hook=_unique_object)
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON evidence: {exc}") from None
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("evidence must be a JSON object")
    return parsed


def _parser() -> JsonArgumentParser:
    parser = JsonArgumentParser(
        prog="xuanzhi",
        description="Durable offline task governance. Each mutation requires a stable idempotency key.",
        epilog="Example: python -m xuanzhi --db ./tasks.db demo",
    )
    parser.add_argument(
        "--db", required=True, type=Path,
        metavar="PATH", help="SQLite database file (created on first write)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="create a task at revision 1")
    create.add_argument("task_id", type=_nonblank)
    create.add_argument("title", type=_nonblank)
    create.add_argument("--key", type=_nonblank, required=True, help="stable command idempotency key")

    transition = commands.add_parser("transition", help="record a state transition")
    transition.add_argument("task_id", type=_nonblank)
    transition.add_argument("state", type=_nonblank, help="new task state")
    transition.add_argument("--expected", type=_positive_int, required=True, help="current task revision")
    transition.add_argument("--key", type=_nonblank, required=True, help="stable command idempotency key")
    transition.add_argument("--actor", type=_nonblank, default="local")
    transition.add_argument("--fence", type=_fence, help="current lease generation, if the task is leased")
    transition.add_argument("--evidence", type=_evidence, metavar="JSON", help="evidence object for gated transitions")

    for name, description in (
        ("get", "show current task state"),
        ("events", "show append-only task history"),
        ("verify", "verify history integrity and reconstruct the current state"),
        ("next", "show allowed next states and required decision evidence"),
        ("lease", "read the current task lease and fencing generation"),
        ("resume-status", "decide the next step for a resource wait without a model"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("task_id", type=_nonblank)

    for name, description in (
        ("claim", "claim a task for one owner for a limited time"),
        ("renew", "extend the current owner's lease"),
        ("release", "release the current owner's lease"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("task_id", type=_nonblank)
        command.add_argument("owner", type=_nonblank)
        command.add_argument("--key", type=_nonblank, required=True,
                             help="stable idempotency key; historical retries do not reacquire a lease")
        if name in {"claim", "renew"}:
            command.add_argument("--ttl", required=True, type=_lease_ttl, help="lease duration in seconds (1–86400)")
        if name in {"renew", "release"}:
            command.add_argument("--fence", required=True, type=_fence, help="current lease generation")

    plan = commands.add_parser("resume-plan", help="recover a page of pending checks without starting anything")
    plan.add_argument("--after", type=_nonblank)
    plan.add_argument("--limit", type=_positive_int, default=100)

    resume = commands.add_parser("resume", help="atomically take an opted-in quota wait after a fresh observation")
    resume.add_argument("task_id", type=_nonblank)
    resume.add_argument("owner", type=_nonblank)
    resume.add_argument("--ttl", required=True, type=_lease_ttl)
    resume.add_argument("--key", required=True, type=_nonblank)
    resume.add_argument("--signal", required=True, type=_evidence, metavar="JSON",
                        help="wait_hash, scope, observed_at_s and boolean available")

    queue = commands.add_parser("queue", help="page through available tasks in one stage (does not reserve work)")
    queue.add_argument("stage", choices=tuple(QUEUE_STAGES))
    queue.add_argument("--offset", type=int, default=0)
    queue.add_argument("--limit", type=_positive_int, default=100)
    claim_next = commands.add_parser("claim-next", help="atomically claim the oldest available task in this stage")
    claim_next.add_argument("stage", choices=tuple(QUEUE_STAGES))
    claim_next.add_argument("owner", type=_nonblank)
    claim_next.add_argument("--ttl", required=True, type=_lease_ttl)
    claim_next.add_argument("--key", required=True, type=_nonblank, help="stable key for this selection attempt")

    handoff = commands.add_parser("handoff", help="produce a verified single-snapshot task handoff")
    handoff.add_argument("task_id", type=_nonblank)
    handoff.add_argument("--format", choices=("markdown", "json"), default="markdown")
    handoff.add_argument("--limit", type=_handoff_limit, default=8,
                         help="number of recent events to include (1–50; default 8)")

    backup = commands.add_parser("backup", help="create and verify a consistent SQLite snapshot at a new path")
    backup.add_argument("destination", type=Path, metavar="NEW_FILE",
                        help="new backup file; an existing file is never overwritten")
    commands.add_parser("inspect-backup", help="verify every task and integrity anchor in the selected snapshot")
    recover = commands.add_parser("recover-task", help="recover one task into a fresh identity in a separate ledger")
    recover.add_argument("task_id", type=_nonblank, help="task ID in the verified source snapshot")
    recover.add_argument("--target", type=Path, required=True, metavar="PATH",
                         help="separate destination ledger; never select the live source")
    recover.add_argument("--new-task-id", type=_nonblank, required=True,
                         help="fresh identity; do not reuse an old task ID")
    recover.add_argument("--key", type=_nonblank, required=True,
                         help="stable recovery command key for exact replay")
    recover.add_argument("--mode", choices=("fresh-task",), required=True,
                         help="explicitly recover as new intake, never reactivate original leases or commands")

    commands.add_parser("list", help="list tasks and their current state")
    brief = commands.add_parser("brief", help="summarize task progress and actionable attention")
    brief.add_argument("--format", choices=("markdown", "json"), default="markdown")
    demo = commands.add_parser("demo", help="run a repeatable review-gated offline example")
    demo.add_argument("--task-id", type=_nonblank, default="demo-review", help="dedicated example task ID")
    return parser


def _demo(store: Store, task_id: str) -> dict[str, Any]:
    """Run the same sequence on every invocation; command keys make reruns safe."""
    prefix = f"xuanzhi-demo:{task_id}"

    def step(state: str, revision: int, *, evidence: dict | None = None) -> dict:
        return store.transition(
            task_id, state, expected=revision, key=f"{prefix}:{state}",
            actor="demo", evidence=evidence,
        )

    created = store.create(task_id, "Review-gated example / 评审验收示例", key=f"{prefix}:create")
    snapshot = created
    for revision, state in enumerate(("intake", "planning", "planned", "running", "waiting_review"), 1):
        snapshot = step(state, revision)

    # This is intentionally rejected on first execution: no evidence for a review decision.
    # On a replay, the expected revision may also be stale; either way, no event can be added.
    rejected = False
    try:
        store.transition(
            task_id, "completed", expected=snapshot["revision"],
            key=f"{prefix}:negative-review-test", actor="demo",
        )
    except DomainError:
        rejected = True
    if not rejected:
        raise RuntimeError("demonstration invariant failed: completion without review evidence was accepted")

    evidence = {"review_state": "review_passed", "evidence_ref": "demo:synthetic-review-result"}
    completed = step("completed", snapshot["revision"], evidence=evidence)
    replayed = step("completed", snapshot["revision"], evidence=evidence)
    if completed != replayed:
        raise RuntimeError("demonstration invariant failed: idempotent result differs")

    return {
        "task": completed,
        "missing_review_evidence_rejected": rejected,
        "idempotent_replay": completed == replayed,
        "verification": store.verify(task_id),
        "events": store.events(task_id),
    }


def _execute(args: argparse.Namespace) -> Any:
    creates_database = args.command in {"create", "demo"}
    # Only a command specifically creating a task may initialize storage. A typo in
    # the database path during inspection or transition must not create a database.
    if not creates_database and not args.db.is_file():
        raise InputError(f"database does not exist: {args.db}")
    # Backup/recovery performs its own validated read-only source connection
    # and atomic destination handling; do not initialize or migrate the source.
    if args.command == "backup":
        from .recovery import backup
        return backup(args.db, args.destination)
    if args.command == "inspect-backup":
        from .recovery import inspect_backup
        return inspect_backup(args.db)
    if args.command == "recover-task":
        from .recovery import recover_task
        return recover_task(args.db, args.target, args.task_id, new_task_id=args.new_task_id, key=args.key)
    readonly = args.command in {"get", "events", "list", "verify", "brief", "next", "handoff", "lease", "queue", "resume-status", "resume-plan"}
    with Store(args.db, readonly=readonly) as store:
        if args.command == "create":
            return store.create(args.task_id, args.title, key=args.key)
        if args.command == "transition":
            return store.transition(
                args.task_id, args.state, expected=args.expected,
                key=args.key, actor=args.actor, evidence=args.evidence, fence=args.fence,
            )
        if args.command == "resume-plan":
            return store.resume_plan(after=args.after, limit=args.limit)
        if args.command == "resume-status":
            return store.resume_status(args.task_id)
        if args.command == "resume":
            return store.resume(args.task_id, args.owner, signal=args.signal, ttl=args.ttl, key=args.key)
        if args.command == "lease":
            return store.lease(args.task_id)
        if args.command == "queue":
            return store.queue(args.stage, offset=args.offset, limit=args.limit)
        if args.command == "claim-next":
            return store.claim_next(args.stage, args.owner, ttl=args.ttl, key=args.key)
        if args.command == "claim":
            return store.claim(args.task_id, args.owner, ttl=args.ttl, key=args.key)
        if args.command == "renew":
            return store.renew(args.task_id, args.owner, fence=args.fence, ttl=args.ttl, key=args.key)
        if args.command == "release":
            return store.release(args.task_id, args.owner, fence=args.fence, key=args.key)
        if args.command == "get":
            return store.get(args.task_id)
        if args.command == "events":
            return store.events(args.task_id)
        if args.command == "list":
            return store.list_tasks()
        if args.command == "brief":
            from .brief import build_brief
            return build_brief(store)
        if args.command == "verify":
            return store.verify(args.task_id)
        if args.command == "handoff":
            return store.handoff(args.task_id, limit=args.limit)
        if args.command == "next":
            from .kernel import choices
            snapshot = store.get(args.task_id)
            return {
                "task_id": snapshot["task_id"],
                "state": snapshot["state"],
                "revision": snapshot["revision"],
                "choices": choices(snapshot["state"]),
            }
        if args.command == "demo":
            return _demo(store, args.task_id)
    raise AssertionError("unknown command")


def _emit(value: Any, stream: Any) -> None:
    try:
        print(json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2), file=stream)
    except UnicodeEncodeError:
        # Fall back to a portable escaped representation on a legacy terminal.
        print(json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, indent=2), file=stream)


def _emit_markdown(value: str) -> None:
    # Markdown is intended for humans and file redirection; emit UTF-8 even
    # when a legacy system locale does not have Chinese glyph encodings.
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(value.encode("utf-8"))
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(value)


def main(argv: Sequence[str] | None = None) -> int:
    """Return 0 for success, 2 for bad input, 3 for domain conflict, 1 for storage errors."""
    try:
        args = _parser().parse_args(argv)
        result = _execute(args)
        if args.command == "brief" and args.format == "markdown":
            from .brief import render_markdown
            _emit_markdown(render_markdown(result))
        elif args.command == "handoff" and args.format == "markdown":
            from .handoff import render_markdown
            _emit_markdown(render_markdown(result))
        else:
            _emit(result, sys.stdout)
        return 0
    except InputError as exc:
        _emit({"error": {"type": "input", "message": str(exc)}}, sys.stderr)
        return 2
    except DomainError as exc:
        _emit({"error": {"type": "domain", "message": str(exc)}}, sys.stderr)
        return 3
    except (OSError, sqlite3.Error) as exc:
        _emit({"error": {"type": "storage", "message": str(exc)}}, sys.stderr)
        return 1
    except KeyboardInterrupt:
        _emit({"error": {"type": "interrupted", "message": "operation interrupted"}}, sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
