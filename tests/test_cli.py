"""CLI acceptance tests using independent interpreter processes and real SQLite files."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "治理 records.sqlite3"

    def run_cli(self, *args, code=0, db=True):
        command = [sys.executable, "-m", "xuanzhi"]
        if db:
            command.extend(["--db", str(self.db)])
        result = subprocess.run(
            command + list(args), cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return result

    def read(self, *args):
        result = self.run_cli(*args)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def error(self, *args, code=3):
        result = self.run_cli(*args, code=code)
        self.assertEqual(result.stdout, "")
        error = json.loads(result.stderr)["error"]
        self.assertEqual(error["type"], "input" if code == 2 else "domain")
        self.assertTrue(error["message"])
        return error

    def test_help_and_argparse_errors_do_not_create_database(self):
        top = self.run_cli("--help", db=False)
        self.assertIn("usage:", top.stdout)
        child = self.run_cli("transition", "--help")
        self.assertIn("--expected", child.stdout)
        self.error("transiton", code=2)
        self.error("transition", "id", "running", "--expected", "zero", "--key", "bad", code=2)
        self.error("transition", "id", "running", "--expected", "0", "--key", "bad", code=2)
        self.error("transition", "id", "running", "--expected", "1", "--key", "bad", "--evidence", "{bad", code=2)
        self.error("transition", "id", "running", "--expected", "1", "--key", "bad", "--evidence", "[]", code=2)
        self.error("transition", "id", "running", "--expected", "1", "--key", "bad", "--evidence", '{"x":NaN}', code=2)
        self.error("transition", "id", "running", "--expected", "1", "--key", "bad", "--evidence", '{"x":1,"x":2}', code=2)
        self.error("create", "id", "", "--key", "bad", code=2)
        self.error("get", "nonexistent", code=2)
        self.error("brief", code=2)
        self.error("next", "missing", code=2)
        self.error("handoff", "missing", code=2)
        self.error("handoff", "missing", "--limit", "0", code=2)
        self.error("handoff", "missing", "--limit", "51", code=2)
        self.error("handoff", "missing", "--limit", "1.0", code=2)
        self.error("lease", "missing", code=2)
        self.error("claim", "id", "owner", "--ttl", "0", "--key", "bad", code=2)
        self.error("claim", "id", "owner", "--ttl", "86401", "--key", "bad", code=2)
        self.error("claim", "id", "owner", "--ttl", "30", "--key", "missing-db", code=2)
        self.error("renew", "id", "owner", "--ttl", "30", "--fence", str(2**63), "--key", "bad", code=2)
        self.error("release", "id", "owner", "--fence", "0", "--key", "bad", code=2)
        self.error("transition", "nonexistent", "intake", "--expected", "1", "--key", "missing-db", code=2)
        self.assertFalse(self.db.exists())

    def test_unicode_persistence_and_optimistic_idempotency(self):
        task_id = "玄织-1"
        title = "流程验证：中文  🚀"
        created = self.read("create", task_id, title, "--key", "create-one")
        self.assertEqual(created["state"], "created")
        self.assertEqual(created["revision"], 1)
        self.assertEqual(created["title"], title)
        self.assertEqual(created, self.read("get", task_id))
        self.assertEqual(created, self.read("create", task_id, title, "--key", "create-one"))
        self.error("create", task_id, "conflicting title", "--key", "create-one")
        state = self.read("transition", task_id, "intake", "--expected", "1", "--key", "intake-one")
        self.assertEqual(state["revision"], 2)
        self.assertEqual(state, self.read("transition", task_id, "intake", "--expected", "1", "--key", "intake-one"))
        self.error("transition", task_id, "planning", "--expected", "1", "--key", "stale-planning")
        self.error("transition", task_id, "planning", "--expected", "2", "--key", "intake-one")
        self.assertEqual(self.read("events", task_id)[-1]["revision"], 2)
        self.assertEqual(self.read("list")[0]["task_id"], task_id)
        self.assertTrue(self.read("verify", task_id)["ok"])

    def test_demo_reuses_commands_across_processes(self):
        first = self.read("demo", "--task-id", "示例")
        self.assertTrue(first["verification"]["ok"])
        self.assertEqual(first["task"]["state"], "completed")
        self.assertTrue(first["missing_review_evidence_rejected"])
        self.assertTrue(first["idempotent_replay"])
        self.assertEqual(first["verification"]["event_count"], 7)
        second = self.read("demo", "--task-id", "示例")
        self.assertEqual(first, second)
        self.assertEqual(len(self.read("events", "示例")), 7)
        self.assertEqual(self.read("get", "示例")["revision"], 7)

    def test_brief_formats(self):
        self.read("create", "brief-task", "Progress item", "--key", "brief-create")
        data = self.read("brief", "--format", "json")
        self.assertIsInstance(data, dict)
        self.assertIn("brief-task", json.dumps(data))
        rendered = self.run_cli("brief")
        self.assertIn(r"brief\-task", rendered.stdout)
        self.assertIn("Progress item", rendered.stdout)
        self.assertEqual(rendered.stderr, "")

    def test_read_commands_do_not_modify_unrelated_existing_database(self):
        with sqlite3.connect(self.db) as connection:
            connection.execute("CREATE TABLE unrelated (item TEXT)")
            connection.execute("INSERT INTO unrelated VALUES ('data')")
        original = self.db.read_bytes()
        result = self.run_cli("brief", code=3)
        self.assertEqual(json.loads(result.stderr)["error"]["type"], "domain")
        self.assertEqual(self.db.read_bytes(), original)
        result = self.run_cli("get", "not-a-task", code=3)
        self.assertEqual(json.loads(result.stderr)["error"]["type"], "domain")
        self.assertEqual(self.db.read_bytes(), original)
        result = self.run_cli("next", "not-a-task", code=3)
        self.assertEqual(json.loads(result.stderr)["error"]["type"], "domain")
        self.assertEqual(self.db.read_bytes(), original)

    def test_handoff_json_and_markdown_are_readonly_bounded_views(self):
        self.read("create", "handoff", "接手任务", "--key", "handoff:create")
        for rev, state in enumerate(("intake", "planning", "planned", "running", "waiting_review"), 1):
            self.read("transition", "handoff", state, "--expected", str(rev), "--key", f"handoff:{state}")
        before = self.db.read_bytes()
        packet = self.read("handoff", "handoff", "--format", "json", "--limit", "2")
        self.assertEqual(packet["schema_version"], 1)
        self.assertEqual(packet["task"]["title"], "接手任务")
        self.assertEqual(packet["task"]["revision"], packet["integrity"]["revision"])
        self.assertEqual(packet["integrity"]["event_count"], 6)
        self.assertTrue(packet["integrity"]["ok"])
        self.assertEqual(packet["integrity"]["head_hash"], packet["recent_events"][-1]["hash"])
        self.assertEqual([event["revision"] for event in packet["recent_events"]], [5, 6])
        self.assertEqual(packet["omitted_events"], 4)
        self.assertIn("review_passed", json.dumps(packet["next"]))
        default = self.read("handoff", "handoff", "--format", "json")
        self.assertEqual(default["omitted_events"], 0)
        self.assertEqual(len(default["recent_events"]), 6)
        markdown = self.run_cli("handoff", "handoff", "--limit", "2")
        self.assertIn("接手任务", markdown.stdout)
        self.assertIn("handoff", markdown.stdout)
        self.assertIn(packet["integrity"]["head_hash"], markdown.stdout)
        self.assertEqual(markdown.stderr, "")
        self.assertEqual(self.db.read_bytes(), before)

    def test_handoff_on_damaged_ledger_fails_instead_of_rendering(self):
        self.read("create", "damaged", "original", "--key", "damage:create")
        with sqlite3.connect(self.db) as connection:
            connection.execute("UPDATE tasks SET title='inconsistent projection' WHERE task_id='damaged'")
        original = self.db.read_bytes()
        self.error("handoff", "damaged")
        self.error("handoff", "damaged", "--format", "json")
        self.assertEqual(self.db.read_bytes(), original)

    def test_independent_cli_processes_compete_and_fencing_survives_historical_retries(self):
        task = "lease-race"
        self.read("create", task, "One task, two owners", "--key", "race:create")
        unmanaged = self.read("lease", task)
        self.assertEqual(unmanaged, {"task_id": task, "state": "unmanaged", "owner": None,
                                     "fence": None, "expires_at_ms": None})
        arguments = [sys.executable, "-m", "xuanzhi", "--db", str(self.db), "claim", task]
        processes = [
            subprocess.Popen(arguments + [owner, "--ttl", "60", "--key", f"race:claim:{owner}"],
                             cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8")
            for owner in ("first", "second")
        ]
        self.addCleanup(lambda: [process.kill() for process in processes if process.poll() is None])
        outcomes = [(process, *process.communicate(timeout=20)) for process in processes]
        self.assertEqual(sorted(process.returncode for process, _, _ in outcomes), [0, 3])
        winner = next(json.loads(stdout) for process, stdout, _ in outcomes if process.returncode == 0)
        loser = "second" if winner["owner"] == "first" else "first"
        owner = winner["owner"]
        fence = str(winner["fence"])
        self.assertEqual(winner["state"], "active")
        self.assertEqual(self.read("lease", task), winner)

        # Exact replay is historical receipt, not an extension; a fresh claim from
        # the same active owner and any other owner both conflict.
        self.assertEqual(self.read("claim", task, owner, "--ttl", "60", "--key", f"race:claim:{owner}"), winner)
        self.error("claim", task, owner, "--ttl", "60", "--key", "race:fresh-same-owner")
        self.error("claim", task, loser, "--ttl", "60", "--key", "race:fresh-other-owner")
        renewed = self.read("renew", task, owner, "--fence", fence, "--ttl", "120", "--key", "race:renew")
        self.assertEqual(renewed["fence"], winner["fence"])
        self.assertGreaterEqual(renewed["expires_at_ms"], winner["expires_at_ms"])
        self.assertEqual(self.read("renew", task, owner, "--fence", fence, "--ttl", "120", "--key", "race:renew"), renewed)

        command = ("transition", task, "intake", "--expected", "1")
        self.error(*command, "--actor", owner, "--key", "race:missing-fence")
        self.error(*command, "--actor", loser, "--fence", fence, "--key", "race:wrong-owner")
        first_transition = self.read(*command, "--actor", owner, "--fence", fence, "--key", "race:intake")
        self.assertEqual(first_transition["revision"], 2)

        released = self.read("release", task, owner, "--fence", fence, "--key", "race:release")
        self.assertEqual(released["state"], "released")
        self.error("transition", task, "planning", "--expected", "2", "--actor", owner,
                   "--fence", fence, "--key", "race:released-transition")
        second = self.read("claim", task, loser, "--ttl", "60", "--key", "race:takeover")
        self.assertGreater(second["fence"], winner["fence"])
        self.assertEqual(second["state"], "active")

        # Retries of successful previous commands must never resurrect or release
        # the old generation, even if the receipt itself says "active".
        self.assertEqual(self.read("claim", task, owner, "--ttl", "60", "--key", f"race:claim:{owner}"), winner)
        self.assertEqual(self.read("renew", task, owner, "--fence", fence, "--ttl", "120", "--key", "race:renew"), renewed)
        self.assertEqual(self.read("release", task, owner, "--fence", fence, "--key", "race:release"), released)
        self.assertEqual(self.read(*command, "--actor", owner, "--fence", fence, "--key", "race:intake"), first_transition)
        self.assertEqual(self.read("lease", task), second)

        planning = ("transition", task, "planning", "--expected", "2")
        self.error(*planning, "--actor", loser, "--key", "race:missing-new-fence")
        self.error(*planning, "--actor", loser, "--fence", fence, "--key", "race:stale-fence")
        self.error(*planning, "--actor", owner, "--fence", str(second["fence"]), "--key", "race:wrong-new-owner")
        current = self.read(*planning, "--actor", loser, "--fence", str(second["fence"]), "--key", "race:planning")
        self.assertEqual(current["revision"], 3)
        self.assertTrue(self.read("verify", task)["ok"])

    def test_dead_cli_owner_lease_expires_and_other_owner_can_take_over(self):
        task = "dead-owner"
        self.read("create", task, "Worker disappears", "--key", "dead:create")
        # The short-lived owner process exits abnormally after recording its
        # lease via the actual CLI entry, without ever releasing it.
        crashed = subprocess.run([
            sys.executable, "-c",
            "import os,sys; from xuanzhi.cli import main; result=main(sys.argv[1:]); sys.stdout.flush(); "
            "os._exit(17 if result == 0 else result)",
            "--db", str(self.db), "claim", task, "dead", "--ttl", "1", "--key", "dead:claim",
        ], cwd=ROOT, text=True, encoding="utf-8", capture_output=True, timeout=20)
        self.assertEqual(crashed.returncode, 17, crashed.stderr)
        original = json.loads(crashed.stdout)
        self.assertEqual(original["state"], "active")
        deadline = time.monotonic() + 8
        while True:
            state = self.read("lease", task)
            if state["state"] == "expired":
                break
            self.assertLess(time.monotonic(), deadline, state)
            time.sleep(0.1)
        self.error("transition", task, "intake", "--expected", "1", "--actor", "dead", "--fence",
                   str(original["fence"]), "--key", "dead:too-late")
        self.error("renew", task, "dead", "--fence", str(original["fence"]), "--ttl", "60", "--key", "dead:renew")
        self.assertEqual(self.read("claim", task, "dead", "--ttl", "1", "--key", "dead:claim"), original)
        self.assertEqual(self.read("lease", task)["state"], "expired")
        recovered = self.read("claim", task, "recovered", "--ttl", "60", "--key", "dead:recovered")
        self.assertGreater(recovered["fence"], original["fence"])
        self.assertEqual(recovered["owner"], "recovered")
        result = self.read("transition", task, "intake", "--expected", "1", "--actor", "recovered",
                           "--fence", str(recovered["fence"]), "--key", "dead:intake")
        self.assertEqual(result["state"], "intake")
        self.assertTrue(self.read("verify", task)["ok"])

    def test_gated_review_rejected_then_accepted(self):
        self.read("create", "task", "Review me", "--key", "create-1")
        for rev, state in enumerate(("intake", "planning", "planned", "running", "waiting_review"), 1):
            self.read("transition", "task", state, "--key", state, "--expected", str(rev))
        self.error("transition", "task", "completed", "--key", "no-evidence", "--expected", "6")
        self.error("transition", "task", "completed", "--key", "bad-evidence", "--expected", "6",
                   "--evidence", '{"review_state":"review_failed","evidence_ref":"review:1"}')
        self.assertEqual(self.read("get", "task")["state"], "waiting_review")
        next_states = self.read("next", "task")
        self.assertEqual(next_states["state"], "waiting_review")
        self.assertEqual(next_states["revision"], 6)
        self.assertIn("completed", json.dumps(next_states["choices"]))
        self.assertIn("review_passed", json.dumps(next_states["choices"]))
        good = self.read("transition", "task", "completed", "--key", "done", "--expected", "6",
                         "--evidence", '{"review_state":"review_passed","evidence_ref":"review:2"}')
        self.assertEqual(good["state"], "completed")
        self.assertEqual(self.read("verify", "task")["event_count"], 7)


if __name__ == "__main__":
    unittest.main()
