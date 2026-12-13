"""MCP acceptance: actual official SDK client and independent stdio wire subprocess."""
from __future__ import annotations

import asyncio
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from xuanzhi.kernel import Store
from xuanzhi.mcp_server import _execute


ROOT = Path(__file__).resolve().parents[1]
MCP_INSTALLED = importlib.util.find_spec("mcp") is not None


class PagedDispatchTests(unittest.TestCase):
    def test_adapter_uses_native_pages_without_full_list_or_event_load(self):
        class PageOnlyStore:
            def __init__(self):
                self.calls = []

            def list_tasks(self):
                raise AssertionError("must not materialize the full task collection")

            def events(self, task_id):
                raise AssertionError("must not materialize the full event history")

            def list_tasks_page(self, *, offset, limit):
                self.calls.append(("list", offset, limit))
                return {"items": [], "total": 0, "next_offset": None}

            def events_page(self, task_id, *, offset, limit):
                self.calls.append(("events", task_id, offset, limit))
                return {"items": [], "total": 3, "next_offset": None}

        store = PageOnlyStore()
        self.assertEqual(_execute(store, "task_list", {}), {"items": [], "total": 0, "next_offset": None})
        self.assertEqual(_execute(store, "task_events", {"task_id": "one", "offset": 3, "limit": 5}),
                         {"items": [], "total": 3, "next_offset": None})
        self.assertEqual(store.calls, [("list", 0, 100), ("events", "one", 3, 5)])


@unittest.skipUnless(MCP_INSTALLED, "install the mcp extra for stdio acceptance tests")
class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "治理 ledger.db"

    def command(self, *extra: str) -> list[str]:
        return [sys.executable, "-m", "xuanzhi.mcp_server", "--db", str(self.db), *extra]

    def _run_async(self, body):
        asyncio.run(asyncio.wait_for(body(), timeout=30))

    def test_startup_default_readonly_missing_or_foreign_database(self):
        missing = subprocess.run(
            self.command(), input=b"", cwd=ROOT, capture_output=True, timeout=15,
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(self.db.exists())
        self.assertEqual(missing.stdout, b"")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE unrelated (item TEXT)")
        original = self.db.read_bytes()
        for flags in ((), ("--write",)):
            outcome = subprocess.run(
                self.command(*flags), input=b"", cwd=ROOT, capture_output=True, timeout=15,
            )
            self.assertNotEqual(outcome.returncode, 0)
            self.assertEqual(outcome.stdout, b"")
            self.assertEqual(self.db.read_bytes(), original)

    def test_official_sdk_client_write_scope_restart_then_readonly(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.shared.exceptions import McpError

        def params(*flags: str):
            return StdioServerParameters(
                command=sys.executable,
                args=self.command(*flags)[1:],
                cwd=ROOT,
            )

        async def success(session, name, arguments=None):
            result = await session.call_tool(name, arguments)
            self.assertFalse(result.isError, result)
            self.assertTrue(result.structuredContent["ok"])
            self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
            return result.structuredContent["data"]

        async def error(session, name, arguments, kind):
            result = await session.call_tool(name, arguments)
            self.assertTrue(result.isError, result)
            self.assertFalse(result.structuredContent["ok"])
            self.assertEqual(result.structuredContent["error"]["type"], kind)
            self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
            return result

        async def scenario():
            async with stdio_client(params("--write")) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    initialized = await session.initialize()
                    self.assertEqual(initialized.protocolVersion, "2025-11-25")
                    self.assertEqual(initialized.serverInfo.name, "xuanzhi-core")
                    self.assertIsNotNone(initialized.capabilities.tools)
                    result = await session.list_tools()
                    names = {tool.name for tool in result.tools}
                    self.assertEqual(names, {"task_list", "task_resume_plan", "task_resume_status", "task_queue", "task_get", "task_events", "task_verify",
                                                 "task_next", "task_brief", "task_handoff", "task_lease", "task_create", "task_transition",
                                                 "task_claim", "task_claim_next", "task_resume", "task_renew", "task_release"})
                    for tool in result.tools:
                        self.assertIsNotNone(tool.outputSchema)
                        self.assertFalse(tool.annotations.openWorldHint)
                        self.assertTrue(tool.annotations.idempotentHint)
                        self.assertEqual(tool.annotations.readOnlyHint, not (tool.name in {"task_create", "task_transition", "task_claim", "task_claim_next", "task_resume", "task_renew", "task_release"}))
                        self.assertFalse(tool.inputSchema["additionalProperties"])
                        self.assertNotIn("path", tool.inputSchema["properties"])
                        self.assertNotIn("sql", tool.inputSchema["properties"])

                    await error(session, "task_create", {"task_id": "x", "title": "x", "key": "x", "db": "unrelated"}, "input")
                    await error(session, "task_create", {"task_id": "x", "title": 9, "key": "x"}, "input")
                    create = {"task_id": "验收", "title": "多智能体任务", "key": "mcp:create"}
                    first = await success(session, "task_create", create)
                    self.assertEqual(first["state"], "created")
                    self.assertEqual(first, await success(session, "task_create", create))
                    await error(session, "task_create", {**create, "title": "different"}, "domain")
                    for expected, state in enumerate(("intake", "planning", "planned", "running", "waiting_review"), 1):
                        transition = {"task_id": "验收", "state": state, "expected": expected, "key": f"mcp:{state}"}
                        row = await success(session, "task_transition", transition)
                        self.assertEqual(row["revision"], expected + 1)
                    next_result = await success(session, "task_next", {"task_id": "验收"})
                    self.assertEqual(next_result["revision"], 6)
                    self.assertIn("review_passed", json.dumps(next_result["choices"]))
                    handoff = await success(session, "task_handoff", {"task_id": "验收", "limit": 2})
                    self.assertEqual(handoff["schema_version"], 1)
                    self.assertNotIn("lease", handoff)
                    self.assertEqual(handoff["task"]["state"], "waiting_review")
                    self.assertEqual(handoff["task"]["revision"], handoff["integrity"]["revision"])
                    self.assertTrue(handoff["integrity"]["ok"])
                    self.assertEqual(handoff["integrity"]["event_count"], 6)
                    self.assertEqual(handoff["omitted_events"], 4)
                    self.assertEqual([event["revision"] for event in handoff["recent_events"]], [5, 6])
                    self.assertEqual(handoff["integrity"]["head_hash"], handoff["recent_events"][-1]["hash"])
                    self.assertEqual(handoff["next"], next_result["choices"])
                    for invalid in (True, 1.0, 0, 51):
                        await error(session, "task_handoff", {"task_id": "验收", "limit": invalid}, "input")
                    await error(session, "task_handoff", {"task_id": "验收", "path": "other.db"}, "input")

                    complete = {"task_id": "验收", "state": "completed", "expected": 6, "key": "mcp:done"}
                    await error(session, "task_transition", complete, "domain")
                    await error(session, "task_transition", {**complete, "expected": True}, "input")
                    await error(session, "task_transition", {**complete, "expected": 5}, "domain")
                    complete["evidence"] = {"review_state": "review_passed", "evidence_ref": "synthetic:review"}
                    final = await success(session, "task_transition", complete)
                    self.assertEqual(final["revision"], 7)
                    self.assertEqual(final, await success(session, "task_transition", complete))
                    self.assertEqual(await success(session, "task_get", {"task_id": "验收"}), final)
                    page = await success(session, "task_events", {"task_id": "验收", "limit": 2})
                    self.assertEqual(page["total"], 7)
                    self.assertEqual(page["next_offset"], 2)
                    second = await success(session, "task_events", {"task_id": "验收", "offset": 6})
                    self.assertEqual(second["items"][0]["revision"], 7)
                    self.assertIsNone(second["next_offset"])
                    self.assertTrue((await success(session, "task_verify", {"task_id": "验收"}))["ok"])
                    self.assertEqual((await success(session, "task_list"))["total"], 1)
                    self.assertEqual((await success(session, "task_brief"))["total"], 1)
                    completed_handoff = await success(session, "task_handoff", {"task_id": "验收"})
                    self.assertEqual(completed_handoff["task"], final)
                    self.assertEqual(completed_handoff["omitted_events"], 0)
                    self.assertEqual(completed_handoff["integrity"]["event_count"], 7)
                    await error(session, "task_events", {"task_id": "验收", "limit": 501}, "input")
                    await error(session, "task_events", {"task_id": "验收", "offset": 2**53}, "input")
                    await error(session, "task_list", {"offset": 2**100}, "input")
                    await error(session, "task_list", {"limit": True}, "input")
                    await error(session, "task_list", {"offset": 1.0}, "input")
                    await error(session, "task_events", {"task_id": "验收", "limit": 2.0}, "input")
                    self.assertEqual(
                        await success(session, "task_list", {"offset": 2**53 - 1}),
                        {"items": [], "total": 1, "next_offset": None},
                    )
                    await error(session, "task_get", {"task_id": "missing"}, "domain")
                    with self.assertRaises(McpError) as unknown:
                        await session.call_tool("unavailable")
                    self.assertEqual(unknown.exception.error.code, -32602)

            # A new process in default mode sees durable state and cannot mutate.
            before = self.db.read_bytes()
            async with stdio_client(params()) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    listing = await session.list_tools()
                    self.assertEqual(len(listing.tools), 11)
                    self.assertTrue(all(tool.annotations.readOnlyHint for tool in listing.tools))
                    self.assertEqual((await success(session, "task_get", {"task_id": "验收"}))["state"], "completed")
                    self.assertEqual((await success(session, "task_verify", {"task_id": "验收"}))["event_count"], 7)
                    self.assertEqual(await success(session, "task_handoff", {"task_id": "验收"}), completed_handoff)
                    tiny = await success(session, "task_handoff", {"task_id": "验收", "limit": 1})
                    self.assertEqual(tiny["integrity"], completed_handoff["integrity"])
                    self.assertEqual(tiny["omitted_events"], 6)
                    self.assertEqual(len(tiny["recent_events"]), 1)
                    with self.assertRaises(McpError) as denied:
                        await session.call_tool("task_create", {
                            "task_id": "forbidden", "title": "forbidden", "key": "forbidden",
                        })
                    self.assertEqual(denied.exception.error.code, -32602)
                    with self.assertRaises(McpError) as transition_denied:
                        await session.call_tool("task_transition", {
                            "task_id": "验收", "state": "archived", "expected": 7, "key": "forbidden:archive",
                        })
                    self.assertEqual(transition_denied.exception.error.code, -32602)
                    self.assertEqual((await success(session, "task_get", {"task_id": "验收"}))["revision"], 7)
            self.assertEqual(self.db.read_bytes(), before)
            cli = subprocess.run(
                [sys.executable, "-m", "xuanzhi", "--db", str(self.db), "handoff", "验收", "--format", "json"],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertEqual(json.loads(cli.stdout), completed_handoff)
            self.assertEqual(self.db.read_bytes(), before)

            # Damage an isolated test copy: the protocol must return a domain
            # error, never a successful-looking packet from a corrupt ledger.
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("UPDATE tasks SET title=? WHERE task_id=?", ("tampered", "验收"))
            damaged = self.db.read_bytes()
            async with stdio_client(params()) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    failure = await error(session, "task_handoff", {"task_id": "验收"}, "domain")
                    self.assertNotIn("data", failure.structuredContent)
            self.assertEqual(self.db.read_bytes(), damaged)

        self._run_async(scenario)

    def test_mcp_lease_tools_replay_fencing_and_scope(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.shared.exceptions import McpError

        def params(*flags):
            return StdioServerParameters(command=sys.executable, args=self.command(*flags)[1:], cwd=ROOT)

        async def checked(session, name, args, error=None):
            result = await session.call_tool(name, args)
            self.assertEqual(result.isError, error is not None, result)
            self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
            self.assertEqual(result.structuredContent["ok"], error is None)
            if error is not None:
                self.assertEqual(result.structuredContent["error"]["type"], error)
                return
            return result.structuredContent["data"]

        async def scenario():
            first_claim = {"task_id": "race", "owner": "a", "ttl": 60, "key": "lease:a"}
            async with stdio_client(params("--write")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    await checked(session, "task_create", {"task_id": "race", "title": "lease task", "key": "lease:create"})
                    queue = await checked(session, "task_queue", {"stage": "intake"})
                    self.assertEqual(queue["items"][0]["task"]["task_id"], "race")
                    await checked(session, "task_queue", {"stage": "intake", "limit": 2.0}, "input")
                    await checked(session, "task_queue", {"stage": "running"}, "input")
                    take = {"stage": "intake", "owner": "worker", "ttl": 20, "key": "job:dispatch"}
                    await checked(session, "task_claim_next", {**take, "ttl": 2.0}, "input")
                    await checked(session, "task_claim_next", {**take, "stage": "review"}, "domain")
                    unmanaged = await checked(session, "task_lease", {"task_id": "race"})
                    self.assertEqual(unmanaged["state"], "unmanaged")
                    self.assertIsNone(unmanaged["fence"])
                    for invalid in (True, 1.0, 0, 86401):
                        await checked(session, "task_claim", {**first_claim, "ttl": invalid}, "input")
                    claimed = await checked(session, "task_claim", first_claim)
                    self.assertEqual(claimed["owner"], "a")
                    self.assertEqual(claimed["state"], "active")
                    self.assertEqual(await checked(session, "task_claim", first_claim), claimed)
                    packet = await checked(session, "task_handoff", {"task_id": "race"})
                    self.assertEqual(packet["lease"], claimed)
                    self.assertEqual(packet["lease"]["state"], "active")
                    self.assertEqual(packet["lease"]["owner"], "a")
                    self.assertEqual(packet["lease"]["fence"], claimed["fence"])
                    await checked(session, "task_claim", {**first_claim, "owner": "b", "key": "lease:b-rejected"}, "domain")
                    for invalid in (True, 1.0, 0, 2**63):
                        await checked(session, "task_renew", {
                            "task_id": "race", "owner": "a", "fence": invalid,
                            "ttl": 60, "key": "lease:bad-renew",
                        }, "input")
                    renew = {"task_id": "race", "owner": "a", "fence": claimed["fence"],
                             "ttl": 120, "key": "lease:a-renew"}
                    renewed = await checked(session, "task_renew", renew)
                    self.assertGreaterEqual(renewed["expires_at_ms"], claimed["expires_at_ms"])
                    self.assertEqual(renewed["fence"], claimed["fence"])
                    transition = {"task_id": "race", "state": "intake", "expected": 1,
                                  "actor": "a", "key": "lease:transition"}
                    await checked(session, "task_transition", transition, "domain")
                    await checked(session, "task_transition", {**transition, "actor": "b", "fence": claimed["fence"]}, "domain")
                    transition["fence"] = claimed["fence"]
                    entered = await checked(session, "task_transition", transition)
                    self.assertEqual(entered["revision"], 2)
                    release = {"task_id": "race", "owner": "a", "fence": claimed["fence"], "key": "lease:a-release"}
                    released = await checked(session, "task_release", release)
                    self.assertEqual(released["state"], "released")
                    second_claim = {**first_claim, "owner": "b", "key": "lease:b"}
                    second = await checked(session, "task_claim", second_claim)
                    self.assertGreater(second["fence"], claimed["fence"])

                    # A separate, succeeding generation is not modified by
                    # historical success receipts from the original generation.
                    self.assertEqual(await checked(session, "task_claim", first_claim), claimed)
                    self.assertEqual(await checked(session, "task_renew", renew), renewed)
                    self.assertEqual(await checked(session, "task_release", release), released)
                    self.assertEqual(await checked(session, "task_transition", transition), entered)
                    self.assertEqual(await checked(session, "task_lease", {"task_id": "race"}), second)
                    plan = {"task_id": "race", "state": "planning", "expected": 2,
                            "actor": "b", "key": "lease:plan"}
                    await checked(session, "task_transition", plan, "domain")
                    await checked(session, "task_transition", {**plan, "fence": claimed["fence"]}, "domain")
                    await checked(session, "task_transition", {**plan, "actor": "a", "fence": second["fence"]}, "domain")
                    planned = await checked(session, "task_transition", {**plan, "fence": second["fence"]})
                    self.assertEqual(planned["state"], "planning")
                    await checked(session, "task_create", {"task_id": "next", "title": "下一项", "key": "task:new"})
                    dispatched = await checked(session, "task_claim_next", take)
                    self.assertEqual(dispatched["task_id"], "next")
                    self.assertEqual(await checked(session, "task_claim_next", take), dispatched)
                    self.assertEqual((await checked(session, "task_queue", {"stage": "intake"}))["total"], 0)
                    self.assertTrue((await checked(session, "task_verify", {"task_id": "race"}))["ok"])

            before = self.db.read_bytes()
            async with stdio_client(params()) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    readonly_names = {tool.name for tool in (await session.list_tools()).tools}
                    self.assertIn("task_resume_status", readonly_names)
                    self.assertIn("task_resume_plan", readonly_names)
                    plan = await checked(session, "task_resume_plan", {"limit": 1})
                    self.assertNotIn("resumed", [item["action"] for item in plan["items"]])
                    self.assertEqual((await checked(session, "task_resume_status", {"task_id": "race"}))["action"], "hold")
                    self.assertIn("task_lease", readonly_names)
                    self.assertIn("task_queue", readonly_names)
                    self.assertEqual((await checked(session, "task_queue", {"stage": "intake"}))["total"], 0)
                    self.assertFalse({"task_claim", "task_claim_next", "task_resume", "task_renew", "task_release", "task_transition"} & readonly_names)
                    self.assertEqual(await checked(session, "task_lease", {"task_id": "race"}), second)
                    packet = await checked(session, "task_handoff", {"task_id": "race"})
                    self.assertEqual(packet["lease"], second)
                    for name, arguments in (
                        ("task_claim_next", take),
                        ("task_claim", {**first_claim, "key": "forbidden"}),
                        ("task_renew", {**renew, "key": "forbidden"}),
                        ("task_release", {**release, "key": "forbidden"}),
                    ):
                        with self.assertRaises(McpError) as denied:
                            await session.call_tool(name, arguments)
                        self.assertEqual(denied.exception.error.code, -32602)
            self.assertEqual(self.db.read_bytes(), before)

        self._run_async(scenario)

    def test_raw_stdio_handshake_notification_and_correlation(self):
        with Store(self.db) as store:
            store.create("raw", "Read over stdio", key="raw:create")
        before = self.db.read_bytes()

        async def scenario():
            proc = await asyncio.create_subprocess_exec(
                *self.command(), cwd=ROOT,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            async def send(message):
                proc.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
                await proc.stdin.drain()

            async def receive():
                line = await asyncio.wait_for(proc.stdout.readline(), 7)
                self.assertTrue(line)
                result = json.loads(line)
                self.assertEqual(result["jsonrpc"], "2.0")
                return result

            try:
                await send({"jsonrpc": "2.0", "id": "hello", "method": "initialize", "params": {
                    "protocolVersion": "2099-01-01",
                    "capabilities": {},
                    "clientInfo": {"name": "raw-acceptance", "version": "1"},
                }})
                greeting = await receive()
                self.assertEqual(greeting["id"], "hello")
                self.assertEqual(greeting["result"]["protocolVersion"], "2025-11-25")
                await send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                await send({"jsonrpc": "2.0", "id": "ready", "method": "ping"})
                ping = await receive()
                # No stdout reply to initialized notification; the following
                # response must correlate to the new ping request.
                self.assertEqual(ping["id"], "ready")
                self.assertIn("result", ping)
                await send({"jsonrpc": "2.0", "id": 18, "method": "tools/list"})
                tools = await receive()
                self.assertEqual(tools["id"], 18)
                self.assertEqual(len(tools["result"]["tools"]), 11)
                await send({"jsonrpc": "2.0", "id": 19, "method": "tools/call", "params": {
                    "name": "task_get", "arguments": {"task_id": "raw"},
                }})
                item = await receive()
                self.assertEqual(item["id"], 19)
                self.assertEqual(item["result"]["structuredContent"]["data"]["title"], "Read over stdio")
                proc.stdin.close()
                await proc.stdin.wait_closed()
                remainder = await asyncio.wait_for(proc.stdout.read(), 5)
                self.assertEqual(remainder, b"")
                self.assertEqual(await asyncio.wait_for(proc.wait(), 5), 0)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                await proc.stderr.read()

        self._run_async(scenario)
        self.assertEqual(self.db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
