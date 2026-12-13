"""Optional official MCP SDK adapter for one local governance ledger.

Uses the MCP Python SDK v1 standard stdio transport and initialization
lifecycle (through protocol revision 2025-11-25). No HTTP listener, shell,
arbitrary SQL, database selection in tool arguments, or external executors.

Install with the `mcp` project extra. Run:
    python -m xuanzhi.mcp_server --db tasks.db
    python -m xuanzhi.mcp_server --db tasks.db --write
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .brief import build_brief
from .kernel import DomainError, Store, choices, QUEUE_STAGES


_STR: dict[str, Any] = {"type": "string", "minLength": 1}
_POS: dict[str, Any] = {"type": "integer", "minimum": 1}
_TTL = {"type": "integer", "minimum": 1, "maximum": 86400}
_FENCE = {"type": "integer", "minimum": 1, "maximum": 2**63 - 1}
_STAGE = {"type": "string", "enum": list(QUEUE_STAGES)}
_PAGE = {
    "offset": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1, "default": 0},
    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
}


def _input(properties: dict, required: Sequence[str] = ()) -> dict:
    return {
        "type": "object", "properties": properties,
        "required": list(required), "additionalProperties": False,
    }


def _output(data_schema: dict) -> dict:
    """Common result envelope with explicitly described successful content."""
    return {
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "data": data_schema,
            "error": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "message": {"type": "string"},
                },
                "required": ["type", "message"],
                "additionalProperties": False,
            },
        },
        "required": ["ok"],
        "additionalProperties": False,
        "oneOf": [
            {"properties": {"ok": {"const": True}}, "required": ["data"], "not": {"required": ["error"]}},
            {"properties": {"ok": {"const": False}}, "required": ["error"], "not": {"required": ["data"]}},
        ],
    }


_TASK = _input({
    "task_id": _STR, "title": _STR, "state": _STR, "revision": _POS,
    "created_at": _STR, "updated_at": _STR,
}, ("task_id", "title", "state", "revision", "created_at", "updated_at"))
_LIST_PAGE = _input({
    "items": {"type": "array", "items": {"type": "object"}},
    "total": {"type": "integer", "minimum": 0},
    "next_offset": {"type": ["integer", "null"], "minimum": 0},
}, ("items", "total", "next_offset"))

_LEASE = {
    **_input({
        "task_id": _STR,
        "state": {"enum": ["unmanaged", "active", "expired", "released"]},
        "owner": {"type": ["string", "null"], "minLength": 1},
        "fence": {**_FENCE, "type": ["integer", "null"]},
        "expires_at_ms": {"type": ["integer", "null"], "minimum": 0},
    }, ("task_id", "state", "owner", "fence", "expires_at_ms")),
    "if": {"properties": {"state": {"const": "unmanaged"}}},
    "then": {"properties": {
        "owner": {"type": "null"}, "fence": {"type": "null"}, "expires_at_ms": {"type": "null"},
    }},
    "else": {"properties": {
        "owner": _STR, "fence": _FENCE, "expires_at_ms": {"type": "integer", "minimum": 0},
    }},
}


_RESUME = _input({
    "task_id": _STR, "revision": _POS, "reason": _STR,
    "action": {"enum": ["hold", "wait", "check_quota", "in_use", "reconcile", "resumed", "recorded"]},
    "lease_until_ms": _POS, "scope": _STR, "checkpoint_ref": _STR, "reset_at_s": _POS,
    "wait_at_s": {"type": "integer", "minimum": 0},
    "wait_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"}, "lease": _LEASE,
}, ("task_id", "revision", "action", "reason"))

_PLAN = _input({
    "workflow_version": {"type": "string", "const": "1.1.0"},
    "quota_checks": {"type": "array", "maxItems": 500, "items": _input({
        "scope": _STR, "task_ids": {"type": "array", "items": _STR, "minItems": 1, "maxItems": 500},
    }, ("scope", "task_ids"))},
    "next_wake_ms": {"anyOf": [_POS, {"type": "null"}]},
    "checked_at_ms": {"type": "integer", "minimum": 0},
    "items": {"type": "array", "items": _RESUME, "maxItems": 500},
    "next_after": {"anyOf": [_STR, {"type": "null"}]},
}, ("workflow_version", "checked_at_ms", "items", "next_after", "quota_checks", "next_wake_ms"))

_SIGNAL = _input({
    "scope": _STR, "wait_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    "observed_at_s": _POS, "available": {"type": "boolean"},
}, ("scope", "wait_hash", "observed_at_s", "available"))

_HANDOFF = _input({
    "schema_version": {"type": "integer", "const": 1},
    "task": _TASK,
    "integrity": _input({
        "ok": {"const": True},
        "revision": _POS,
        "event_count": _POS,
        "head_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    }, ("ok", "revision", "event_count", "head_hash")),
    "recent_events": {"type": "array", "items": {"type": "object"}, "maxItems": 50},
    "omitted_events": {"type": "integer", "minimum": 0},
    "lease": _LEASE,
    "next": {"type": "array", "items": _input({
        "state": _STR, "requires": {"type": "object"},
    }, ("state", "requires"))},
}, ("schema_version", "task", "integrity", "recent_events", "omitted_events", "next"))


def _tool_specs(write: bool) -> list[dict]:
    """Build deterministic scopes and schemas; tool lists do not depend on requests."""
    tools = [
        ("task_list", "List task snapshots in a page (default 100, maximum 500).",
         _input(dict(_PAGE)), _LIST_PAGE, False),
        ("task_queue", "Preview unclaimed tasks in a stage, oldest update first. Reconcile lists running "
         "tasks with expired/released leases for investigation, NEVER for blind re-execution.",
         _input({"stage": _STAGE, **_PAGE}, ("stage",)),
         {**_LIST_PAGE, "properties": {**_LIST_PAGE["properties"], "items": {
             "type": "array", "items": _input({"task": _TASK, "lease": _LEASE}, ("task", "lease"))}}}, False),
        ("task_resume_plan", "Read a startup page of pending checks. Use next_after as after on the next page. "
         "This never reserves work or authorizes execution.",
         _input({"after": _STR, "limit": _PAGE["limit"]}), _PLAN, False),
        ("task_resume_status", "Decide whether a task needs waiting, quota confirmation or reconciliation. "
         "Read-only; check_quota means obtain a fresh observation from the matching provider.",
         _input({"task_id": _STR}, ("task_id",)), _RESUME, False),
        ("task_get", "Get the current state and revision of one task.",
         _input({"task_id": _STR}, ("task_id",)), _TASK, False),
        ("task_events", "Read a task's ordered event history, including evidence references and hashes.",
         _input({"task_id": _STR, **_PAGE}, ("task_id",)), _LIST_PAGE, False),
        ("task_verify", "Replay and verify a task's history against its current state.",
         _input({"task_id": _STR}, ("task_id",)), _input({
             "task_id": _STR, "ok": {"type": "boolean"},
             "revision": _POS, "event_count": _POS,
         }, ("task_id", "ok", "revision", "event_count")), False),
        ("task_next", "Read the task revision, legal transitions and any required evidence.",
         _input({"task_id": _STR}, ("task_id",)), _input({
             "task_id": _STR, "state": _STR, "revision": _POS,
             "choices": {"type": "array", "items": {"type": "object"}},
         }, ("task_id", "state", "revision", "choices")), False),
        ("task_handoff", "Read a verified single-snapshot task handoff: current goal, revision, recent events, "
         "verified ledger integrity and legal next-state evidence requirements. The hash proves consistency "
         "within this ledger, not that any external decision or artifact is authentic. Managed tasks also include the current lease. Suggested transitions "
         "are options only, never executed. Limit defaults to 8 and is bounded to 50.",
         _input({"task_id": _STR, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8}},
                ("task_id",)), _HANDOFF, False),
        ("task_lease", "Inspect the current lease, owner, fence generation and expiry (Unix epoch milliseconds). "
         "A historical command receipt does not prove the lease is still active.",
         _input({"task_id": _STR}, ("task_id",)), _LEASE, False),
        ("task_brief", "Summarize the existing ledger's progress and attention groups without a model or network.",
         _input({}), {"type": "object"}, False),
    ]
    if write:
        tools.extend([
            ("task_create", "Create one task at revision 1. Reuse the same key for an identical retry.",
             _input({"task_id": _STR, "title": _STR, "key": _STR}, ("task_id", "title", "key")),
             _TASK, True),
            ("task_resume", "Consume a fresh quota observation for the exact opted-in wait. Only resumed "
             "means a new local lease and transition. A replay returns recorded; never retry external effects.",
             _input({"task_id": _STR, "owner": _STR, "signal": _SIGNAL, "ttl": _TTL, "key": _STR},
                    ("task_id", "owner", "signal", "ttl", "key")), _RESUME, True),
            ("task_claim_next", "Atomically claim one available task in this stage without advancing it. "
             "On retry the receipt is historical: confirm task_handoff before acting. Reconcile means "
             "inspect external outcomes, not retry them. An empty stage returns a domain error.",
             _input({"stage": _STAGE, "owner": _STR, "ttl": _TTL, "key": _STR},
                    ("stage", "owner", "ttl", "key")), _LEASE, True),
            ("task_claim", "Acquire a vacant, expired or released task lease, with a fresh command key. "
             "Returns a historical receipt on retry, never reactivates the old lease. Check task_lease "
             "for present authority; the lease controls ledger transitions only, not external actions.",
             _input({"task_id": _STR, "owner": _STR, "ttl": _TTL, "key": _STR},
                    ("task_id", "owner", "ttl", "key")), _LEASE, True),
            ("task_renew", "Renew the current active lease with matching owner and fence. TTL is seconds. "
             "A retry returns the original receipt; check task_lease for current authority.",
             _input({"task_id": _STR, "owner": _STR, "fence": _FENCE, "ttl": _TTL, "key": _STR},
                    ("task_id", "owner", "fence", "ttl", "key")), _LEASE, True),
            ("task_release", "Release the current active lease with matching owner and fence. "
             "A retry returns its original receipt and does not release a later generation.",
             _input({"task_id": _STR, "owner": _STR, "fence": _FENCE, "key": _STR},
                    ("task_id", "owner", "fence", "key")), _LEASE, True),
            ("task_transition", "Append a governance transition with an expected revision and stable command key. "
             "For leased tasks, actor must equal the active owner and fence must match the current generation. "
             "Consult task_lease for present authority and task_next for allowed states and evidence. An evidence_ref is a reference to a "
             "decision, not proof of its origin or authority. Do not include credentials.",
             _input({
                 "task_id": _STR, "state": _STR, "expected": _POS, "key": _STR,
                 "actor": {**_STR, "default": "mcp"}, "fence": _FENCE,
                 "evidence": {"type": "object", "description": "Non-secret decision metadata only."},
             }, ("task_id", "state", "expected", "key")), _TASK, True),
        ])
    return [
        {
            "name": name, "description": description, "inputSchema": schema,
            "outputSchema": _output(output),
            "annotations": {
                "readOnlyHint": not mutating,
                "destructiveHint": name in {"task_transition", "task_release", "task_resume"},
                "idempotentHint": True, "openWorldHint": False,
            },
        }
        for name, description, schema, output, mutating in tools
    ]


def _page_arguments(arguments: dict) -> dict:
    return {"offset": arguments.get("offset", 0), "limit": arguments.get("limit", 100)}


def _execute(store: Store, name: str, a: dict) -> Any:
    if name == "task_list":
        return store.list_tasks_page(**_page_arguments(a))
    if name == "task_get":
        return store.get(a["task_id"])
    if name == "task_events":
        return store.events_page(a["task_id"], **_page_arguments(a))
    if name == "task_verify":
        return store.verify(a["task_id"])
    if name == "task_handoff":
        return store.handoff(a["task_id"], limit=a.get("limit", 8))
    if name == "task_next":
        task = store.get(a["task_id"])
        return {
            "task_id": task["task_id"], "state": task["state"], "revision": task["revision"],
            "choices": choices(task["state"]),
        }
    if name == "task_brief":
        return build_brief(store)
    if name == "task_lease":
        return store.lease(a["task_id"])
    if name == "task_resume_plan":
        return store.resume_plan(**a)
    if name == "task_resume_status":
        return store.resume_status(a["task_id"])
    if name == "task_resume":
        return store.resume(a["task_id"], a["owner"], ttl=a["ttl"], key=a["key"], signal=a["signal"])
    if name == "task_queue":
        return store.queue(a["stage"], **_page_arguments(a))
    if name == "task_claim_next":
        return store.claim_next(a["stage"], a["owner"], ttl=a["ttl"], key=a["key"])
    if name == "task_claim":
        return store.claim(a["task_id"], a["owner"], ttl=a["ttl"], key=a["key"])
    if name == "task_renew":
        return store.renew(a["task_id"], a["owner"], fence=a["fence"], ttl=a["ttl"], key=a["key"])
    if name == "task_release":
        return store.release(a["task_id"], a["owner"], fence=a["fence"], key=a["key"])
    if name == "task_create":
        return store.create(a["task_id"], a["title"], key=a["key"])
    if name == "task_transition":
        return store.transition(
            a["task_id"], a["state"], expected=a["expected"], key=a["key"],
            actor=a.get("actor", "mcp"), evidence=a.get("evidence"), fence=a.get("fence"),
        )
    raise AssertionError("dispatch has no matching tool")


def _build_server(store: Store, *, write: bool):
    # Keep the base package and CLI importable without optional dependencies.
    import anyio
    from jsonschema import Draft202012Validator
    from mcp import types
    from mcp.server import Server
    from mcp.shared.exceptions import McpError

    instructions = (
        "Local task governance ledger. All tools use the one database selected at process start. "
        "Use task_next before transitions; pass an expected revision and reuse the original command key after "
        "an ambiguous failure. Evidence references are metadata recorded by the caller; this server neither "
        "executes tasks nor authenticates review claims. Do not store secrets in task content."
        if write else
        "Read-only local task governance ledger. No task mutations are exposed by this server."
    )
    server = Server("xuanzhi-core", version=__version__, instructions=instructions)
    definitions = {spec["name"]: types.Tool.model_validate(spec) for spec in _tool_specs(write)}
    validators = {name: Draft202012Validator(tool.inputSchema) for name, tool in definitions.items()}
    output_validators = {name: Draft202012Validator(tool.outputSchema) for name, tool in definitions.items()}

    @server.list_tools()
    async def list_tools():
        return list(definitions.values())

    def response(payload: dict, *, error: bool = False):
        return types.ServerResult(types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=True, allow_nan=False))],
            structuredContent=payload, isError=error,
        ))

    def failed(kind: str, message: str):
        return response({"ok": False, "error": {"type": kind, "message": message}}, error=True)

    async def call_tool(req: types.CallToolRequest):
        name = req.params.name
        if name not in definitions:
            # Distinguish protocol-level unknown/unavailable tool from execution error.
            raise McpError(types.ErrorData(
                code=types.INVALID_PARAMS, message="Unknown tool or unavailable in this server scope",
            ))
        arguments = req.params.arguments if req.params.arguments is not None else {}
        invalid = next(validators[name].iter_errors(arguments), None)
        if invalid is not None:
            # Validation errors identify the schema rule, not arbitrary rejected values.
            path = ".".join(str(part) for part in invalid.absolute_path)
            return failed("input", f"Tool arguments violate {invalid.validator} at arguments{'.' + path if path else ''}; see tools/list.")
        # The JSON Schema integer type accepts integral floats. The ledger requires
        # exact JSON-decoded integers for SQLite count/offset/revision parameters.
        exact_integer_fields = {
            "task_list": ("offset", "limit"),
            "task_queue": ("offset", "limit"),
            "task_resume_plan": ("limit",),
            "task_claim_next": ("ttl",),
            "task_resume": ("ttl",),
            "task_events": ("offset", "limit"),
            "task_handoff": ("limit",),
            "task_transition": ("expected", "fence"),
            "task_claim": ("ttl",),
            "task_renew": ("ttl", "fence"),
            "task_release": ("fence",),
        }.get(name, ())
        if any(field in arguments and type(arguments[field]) is not int for field in exact_integer_fields):
            return failed("input", "Pagination, revision and lease fields must be integer JSON values.")
        try:
            # SQLite access is a bounded synchronous operation. Running it in a worker
            # thread keeps the protocol loop responsive to cancellation and pings.
            data = await anyio.to_thread.run_sync(_execute, store, name, arguments)
            result = {"ok": True, "data": data}
            output_validators[name].validate(result)
            return response(result)
        except DomainError as exc:
            return failed("domain", str(exc))
        except (OSError, sqlite3.Error):
            return failed("storage", "Ledger operation failed; check the configured database and retry with the same key.")

    # The SDK's call_tool decorator folds unknown-tool protocol errors into
    # execution errors. Use its typed request handler registration for the
    # normative JSON-RPC error in that case; the SDK still owns all framing,
    # lifecycle, cancellation, request validation, and response transmission.
    server.request_handlers[types.CallToolRequest] = call_tool
    return server


async def _serve(store: Store, *, write: bool) -> None:
    from mcp.server.stdio import stdio_server
    server = _build_server(store, write=write)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="xuanzhi-mcp", description="Serve one local Xuanzhi ledger over standard MCP stdio.",
    )
    parser.add_argument("--db", required=True, type=Path, help="Explicit local SQLite ledger path")
    parser.add_argument("--write", action="store_true", help="Enable initialization and task mutations; default is read-only")
    args = parser.parse_args(argv)
    try:
        import mcp  # noqa: F401 — optional dependency gate before opening/creating storage
        import jsonschema  # noqa: F401
    except ImportError:
        print("MCP support requires optional dependencies. From the trusted repository root run: python -m pip install '.[mcp]'", file=sys.stderr)
        return 2
    try:
        if str(args.db) == ":memory:":
            raise DomainError("stdio server requires an explicit durable ledger file")
        with Store(args.db.resolve(), readonly=not args.write) as store:
            asyncio.run(_serve(store, write=args.write))
        return 0
    except DomainError as exc:
        print(f"Ledger cannot be opened: {exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("Unable to open or serve the configured ledger.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
