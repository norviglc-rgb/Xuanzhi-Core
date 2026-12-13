"""Portable release qualification: run outside the checkout, through installed console scripts."""
import asyncio
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def cli(command, db, *args):
    proc = subprocess.run([command, "--db", str(db), *args], cwd=db.parent,
                          capture_output=True, encoding="utf-8", timeout=30,
                          env={**os.environ, "PYTHONUTF8": "1"})
    if proc.returncode:
        raise RuntimeError(f"CLI {args[0]} failed: {proc.stderr}")
    return proc.stdout


async def smoke(cli_path, mcp_path, db):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    cli(cli_path, db, "demo")
    cli(cli_path, db, "verify", "demo-review")
    cli(cli_path, db, "create", "install-check", "两个 Agent 的安装验收", "--key", "create")
    p = StdioServerParameters(command=mcp_path, args=["--db", str(db), "--write"], cwd=db.parent,
                              env={"PYTHONUTF8": "1"})
    async with stdio_client(p) as (r, w):
        async with ClientSession(r, w) as client:
            await client.initialize()
            tools = {t.name for t in (await client.list_tools()).tools}
            assert {"task_handoff", "task_claim", "task_transition"} <= tools
            async def invoke(tool, args):
                res = await client.call_tool(tool, args)
                assert not res.isError, res
                return res.structuredContent["data"]
            lease = await invoke("task_claim", {"task_id":"install-check","owner":"reviewer",
                                                "ttl":60, "key":"claim"})
            await invoke("task_transition", {"task_id":"install-check", "state":"intake",
                                             "expected":1, "actor":"reviewer",
                                             "fence":lease["fence"],"key":"move"})
            receipt = await invoke("task_handoff", {"task_id":"install-check","limit":1})
            human = json.loads(cli(cli_path, db, "handoff", "install-check", "--limit", "1", "--format", "json"))
            assert receipt == human
            assert human["integrity"]["event_count"] == 2 and human["task"]["state"] == "intake"
            # Cross-client queue: CLI sees the task, an MCP worker takes
            # it, and replaying the same key still returns the first receipt.
            release = await invoke("task_release", {"task_id": "install-check", "owner": "reviewer",
                                                    "fence": lease["fence"], "key": "release"})
            page = json.loads(cli(cli_path, db, "queue", "intake"))
            assert page["total"] == 1 and page["items"][0]["lease"] == release
            assert await invoke("task_queue", {"stage": "intake"}) == page
            claim = {"stage": "intake", "owner": "relay", "ttl": 60, "key": "take"}
            held = await invoke("task_claim_next", claim)
            assert held["task_id"] == "install-check" and held["fence"] == lease["fence"] + 1
            assert json.loads(cli(cli_path, db, "claim-next", "intake", "relay", "--ttl", "60",
                                  "--key", "take")) == held
            assert (await invoke("task_queue", {"stage": "intake"}))["total"] == 0

            # No model: a CLI reader identifies the exact wait, an MCP callback
            # acquires it, and a duplicate CLI delivery never issues another go-ahead.
            import time
            for revision, state in enumerate(("planning", "planned", "waiting_resource"), 2):
                move = dict(task_id="install-check", state=state, actor="relay", expected=revision,
                            fence=held["fence"], key="move-" + state)
                if state == "waiting_resource":
                    move["evidence"] = dict(reason="quota_window", reset_at_s=int(time.time()) - 1,
                                            scope="demo", checkpoint_ref="demo:27", opt_in=True,
                                            effect="not_started")
                await invoke("task_transition", move)
            await invoke("task_release", dict(task_id="install-check", owner="relay",
                                              fence=held["fence"], key="release2"))
            status = json.loads(cli(cli_path, db, "resume-status", "install-check"))
            assert status["action"] == "check_quota"
            assert status == await invoke("task_resume_status", dict(task_id="install-check"))
            plan = json.loads(cli(cli_path, db, "resume-plan", "--limit", "5"))
            remote_plan = await invoke("task_resume_plan", {"limit": 5})
            assert plan["items"] == remote_plan["items"] == [status]
            assert plan["next_after"] is remote_plan["next_after"] is None
            assert plan["workflow_version"] == remote_plan["workflow_version"] == "1.1.0"
            assert plan["quota_checks"] == remote_plan["quota_checks"] == [
                {"scope": "demo", "task_ids": ["install-check"]}]
            assert plan["next_wake_ms"] is remote_plan["next_wake_ms"] is None
            signal = dict(wait_hash=status["wait_hash"], scope="demo",
                          observed_at_s=int(time.time()), available=True)
            args = dict(task_id="install-check", owner="worker", ttl=60, key="continue", signal=signal)
            blocked = await invoke("task_resume", {**args, "signal": {**signal, "scope": "wrong"}})
            assert blocked["action"] == "hold"
            resumed = await invoke("task_resume", args)
            assert resumed["action"] == "resumed" and resumed["lease"]["fence"] == 3
            reply = json.loads(cli(cli_path, db, "resume", "install-check", "worker", "--ttl", "60",
                                   "--key", "continue", "--signal", json.dumps(signal)))
            assert reply["action"] == "recorded" and reply["revision"] == 6

    # Exercise actual platform filesystem primitives, including Windows and
    # macOS no-clobber publication and opening a new recovered ledger.
    frozen, recovered = db.with_name("证据.backup"), db.with_name("恢复.sqlite")
    snap = json.loads(cli(cli_path, db, "backup", str(frozen)))
    inspected = json.loads(cli(cli_path, frozen, "inspect-backup"))
    assert inspected["event_count"] == snap["event_count"] == 13
    operation = ("recover-task", "install-check", "--target", str(recovered), "--new-task-id",
                 "fresh-install-check", "--mode", "fresh-task", "--key", "recover-install-check")
    result = json.loads(cli(cli_path, frozen, *operation))
    assert result["lease"]["state"] == "unmanaged" and result["source"]["sha256"] == snap["sha256"]
    assert json.loads(cli(cli_path, frozen, *operation)) == result
    assert json.loads(cli(cli_path, recovered, "verify", "fresh-install-check"))["ok"]


def check_failed_snapshot_cleanup(root):
    """A failing verification must not strand a private copy, even on Windows."""
    from contextlib import closing
    import sqlite3
    from xuanzhi.kernel import DomainError, Store
    from xuanzhi.recovery import backup

    source, target = root / "broken.sqlite", root / "rejected.backup"
    with Store(source) as ledger:
        ledger.create("a", "first", key="a1")
        ledger.transition("a", "intake", expected=1, key="a2")
        ledger.create("b", "second", key="b1")
    with closing(sqlite3.connect(source)) as conn, conn:
        changed = conn.execute("UPDATE events SET body='invalid' WHERE command_key='a1'").rowcount
        assert changed == 1
    try:
        backup(source, target)
    except DomainError:
        # Check while the traceback still holds references to the replay stack.
        assert not target.exists()
        assert not list(root.glob(".xuanzhi-backup-*"))
    else:
        raise AssertionError("a corrupt snapshot was accepted")


if __name__ == "__main__":
    from xuanzhi import __version__
    assert version("xuanzhi-core") == __version__
    commands = tuple(shutil.which(name) for name in ("xuanzhi", "xuanzhi-mcp"))
    assert all(commands), "wheel console entry point not installed"
    with tempfile.TemporaryDirectory() as temp:
        previous = os.getcwd()
        try:
            os.chdir(temp)
            check_failed_snapshot_cleanup(Path(temp))
            asyncio.run(asyncio.wait_for(smoke(*commands, Path(temp) / "玄织 smoke.sqlite"), timeout=75))
        finally:
            os.chdir(previous)  # Windows cannot remove the process's current directory.
    print(f"verified installed wheel + CLI + native MCP stdio on {sys.platform}/{sys.version.split()[0]}")
