"""Kernel contract, SQLite persistence, rollback and concurrency tests."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
from contextlib import closing
import sqlite3
import threading
import tempfile
import unittest

from xuanzhi.kernel import ALLOWED, DomainError, Store, choices, _APPLICATION_ID, _SCHEMA_VERSION, _SCHEMA


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.sqlite"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def create(self):
        return self.store.create("T-1", "示例任务", key="c")

    def to_running(self):
        snapshot = self.create()
        for i, state in enumerate(("intake", "planning", "planned", "running"), 1):
            snapshot = self.store.transition("T-1", state, expected=i, key=f"s-{i}")
        return snapshot

    def test_persist_replay_and_receipts(self):
        original = self.create()
        running = self.to_running()
        self.assertEqual((running["revision"], running["state"]), (5, "running"))
        later = self.store.transition("T-1", "waiting_review", expected=5, key="wait")
        proof = {"evidence_ref": "review-record:Q1", "review_state": "review_passed"}
        complete = self.store.transition("T-1", "completed", expected=6, key="verified", evidence=proof)
        self.assertEqual(self.store.create("T-1", "示例任务", key="c"), original)
        self.assertEqual(self.store.transition("T-1", "waiting_review", expected=5, key="wait"), later)
        self.assertEqual(self.store.transition("T-1", "completed", expected=6, key="verified", evidence=dict(reversed(list(proof.items())))), complete)
        with Store(self.path) as other:
            self.assertEqual(other.get("T-1"), complete)
            self.assertEqual(other.list_tasks(), [complete])
            self.assertEqual(other.verify("T-1"), {"task_id": "T-1", "ok": True, "revision": 7, "event_count": 7})
            events = other.events("T-1")
            self.assertEqual([e["revision"] for e in events], list(range(1, 8)))
            self.assertEqual(events[-1]["evidence"], proof)
            self.assertEqual([e["prev_hash"] for e in events[1:]], [e["hash"] for e in events[:-1]])
            self.assertIsNone(events[0]["prev_hash"])
            json.dumps(events, ensure_ascii=False)

    def test_allowed_map_matches_original_yaml(self):
        # The kernel deliberately has no YAML dependency. Check the simple
        # task_state subset in the checked-in baseline so drift is explicit.
        policy = Path(__file__).resolve().parents[1] / "policies" / "state_transitions.yaml"
        content = policy.read_text(encoding="utf-8").split("\ntask_state:\n", 1)[1].split("\nstep_state:\n", 1)[0]
        mapping = {}
        state = None
        allowed = False
        for line in content.splitlines():
            if match := re.fullmatch(r"  (\w+):", line):
                state = match.group(1)
                mapping[state] = set()
                allowed = False
            elif re.fullmatch(r"    allowed_to:(?: \[\])?", line):
                allowed = True
            elif line.startswith("    guards:"):
                allowed = False
            elif allowed and (match := re.fullmatch(r"      - (\w+)", line)):
                mapping[state].add(match.group(1))
        self.assertEqual(ALLOWED, {k: frozenset(v) for k, v in mapping.items()})

    def test_bad_inputs_no_side_effects(self):
        self.create()
        for args in (("", "title", "x"), ("x", " ", "x"), ("y", "title", ""), ("T-1", "already exists", "x"), ("x", "title", "c")):
            with self.assertRaises(DomainError):
                self.store.create(args[0], args[1], key=args[2])
        for invalid in (True, False, -1, 0, 1.0, "1", 2):
            with self.assertRaises(DomainError):
                self.store.transition("T-1", "intake", expected=invalid, key="bad")
        for evidence in ({"x": {1: 2}}, {"x": float("nan")}, {"x": (1, 2)}, {"x": object()}, [1], {"x": "\ud800"}):
            with self.assertRaises(DomainError):
                self.store.transition("T-1", "intake", expected=1, key="bad", evidence=evidence)
        cycle = {}
        cycle["x"] = cycle
        with self.assertRaises(DomainError):
            self.store.transition("T-1", "intake", expected=1, key="bad", evidence=cycle)
        for state in ("running", "created", "nonsense"):
            with self.assertRaises(DomainError):
                self.store.transition("T-1", state, expected=1, key="bad")
        self.assertEqual(self.store.get("T-1")["revision"], 1)
        self.assertEqual(len(self.store.events("T-1")), 1)
        self.assertEqual(len(self.store.list_tasks()), 1)
        self.assertEqual(self.store.transition("T-1", "intake", expected=1, key="bad")["revision"], 2)

    def test_global_key_conflict(self):
        self.create()
        self.store.transition("T-1", "intake", expected=1, key="same", evidence={"reference": "a"})
        for kwargs in (
            dict(expected=1, key="same", evidence={"reference": "b"}),
            dict(expected=1, key="same", evidence={"reference": "a"}, actor="another"),
            dict(expected=2, key="same", evidence={"reference": "a"}),
        ):
            with self.assertRaises(DomainError):
                self.store.transition("T-1", "intake", **kwargs)
        with self.assertRaises(DomainError):
            self.store.create("T-2", "other task", key="same")

    def test_review_and_approval_guards(self):
        self.to_running()
        self.store.transition("T-1", "waiting_approval", expected=5, key="approval")
        for state, evidence in (("running", None), ("running", {"approval_state": "approval_granted"}),
                                ("replanning", {"approval_state": "approval_granted", "evidence_ref": "x"}),
                                ("escalating", {"approval_state": "approval_rejected", "evidence_ref": "x"})):
            with self.assertRaises(DomainError):
                self.store.transition("T-1", state, expected=6, key="gate", evidence=evidence)
        self.store.transition("T-1", "running", expected=6, key="gate", evidence={"approval_state": "approval_granted", "evidence_ref": "approval:1"})
        self.store.transition("T-1", "waiting_review", expected=7, key="review")
        for state in ("completed", "replanning", "escalating", "running"):
            with self.assertRaises(DomainError):
                self.store.transition("T-1", state, expected=8, key="gate2")
        self.store.transition("T-1", "replanning", expected=8, key="gate2", evidence={"review_state": "review_failed", "evidence_ref": "review:2"})
        self.assertEqual(self.store.verify("T-1")["revision"], 9)

    def test_terminal_states_allow_only_explicit_paths(self):
        self.to_running()
        self.store.transition("T-1", "completed", expected=5, key="complete")
        with self.assertRaises(DomainError):
            self.store.transition("T-1", "running", expected=6, key="bad")
        self.store.transition("T-1", "archived", expected=6, key="archive")
        for state in ALLOWED:
            with self.assertRaises(DomainError):
                self.store.transition("T-1", state, expected=7, key="never")
        self.assertEqual(self.store.verify("T-1")["event_count"], 7)

    def test_racing_distinct_commands_and_duplicate_command(self):
        self.create()
        self._race(expected=1, state="intake", keys=["race-A", "race-B"], successes=1)
        results = self._race(expected=2, state="planning", keys=["race-same", "race-same"], successes=2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.store.get("T-1")["revision"], 3)
        self.assertEqual(len(self.store.events("T-1")), 3)
        self.assertEqual(self.store.verify("T-1")["revision"], 3)

    def _race(self, *, expected, state, keys, successes):
        barrier = threading.Barrier(len(keys))
        def run(key):
            with Store(self.path) as other:
                barrier.wait(timeout=10)
                try:
                    return other.transition("T-1", state, expected=expected, key=key)
                except DomainError:
                    return None
        with ThreadPoolExecutor(len(keys)) as executor:
            result = list(executor.map(run, keys))
        passed = [entry for entry in result if entry is not None]
        self.assertEqual(len(passed), successes)
        return passed

    def test_atomic_rollback_of_event_insert_failure(self):
        created = self.create()
        with closing(sqlite3.connect(self.path)) as direct, direct:
            direct.execute("""CREATE TRIGGER reject_event BEFORE INSERT ON events
                            BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.transition("T-1", "intake", expected=1, key="retry")
        self.assertEqual(self.store.get("T-1"), created)
        self.assertEqual(len(self.store.events("T-1")), 1)
        with closing(sqlite3.connect(self.path)) as direct, direct:
            direct.execute("DROP TRIGGER reject_event")
            self.assertEqual(direct.execute("SELECT COUNT(*) FROM receipts").fetchone(), (1,))
        self.assertEqual(self.store.transition("T-1", "intake", expected=1, key="retry")["revision"], 2)

    def test_verify_detects_corrupt_projection_chain_and_receipt(self):
        self.create()
        self.store.transition("T-1", "intake", expected=1, key="s")
        with closing(sqlite3.connect(self.path)) as direct, direct:
            direct.execute("UPDATE tasks SET state='archived' WHERE task_id='T-1'")
        with self.assertRaises(DomainError):
            self.store.verify("T-1")
        with closing(sqlite3.connect(self.path)) as direct, direct:
            direct.execute("UPDATE tasks SET state='intake' WHERE task_id='T-1'")
            original_body = direct.execute("SELECT body FROM events WHERE command_key='s'").fetchone()[0]
            direct.execute("UPDATE events SET body='{}' WHERE command_key='s'")
        with self.assertRaises(DomainError):
            self.store.verify("T-1")
        with closing(sqlite3.connect(self.path)) as direct, direct:
            direct.execute("UPDATE events SET body=? WHERE command_key='s'", (original_body,))
            direct.execute("UPDATE receipts SET response='{}' WHERE command_key='s'")
        with self.assertRaises(DomainError):
            self.store.verify("T-1")

    def test_readonly_store_never_creates_or_writes_schema(self):
        before = self.create()
        original = self.path.read_bytes()
        with Store(self.path, readonly=True) as readonly:
            self.assertEqual(readonly.get("T-1"), before)
            self.assertEqual(readonly.verify("T-1")["event_count"], 1)
            with self.assertRaises(DomainError):
                readonly.transition("T-1", "intake", expected=1, key="x")
        self.assertEqual(self.path.read_bytes(), original)
        other = self.path.with_name("other%3Fnot-our-ledger.sqlite" if os.name == "nt" else "other?not-our-ledger.sqlite")
        with closing(sqlite3.connect(other)) as direct, direct:
            direct.execute("CREATE TABLE sample (n INT)")
        unrelated_bytes = other.read_bytes()
        with self.assertRaises(DomainError):
            Store(other, readonly=True)
        self.assertEqual(other.read_bytes(), unrelated_bytes)
        missing = self.path.with_name("absent.sqlite")
        with self.assertRaises(DomainError):
            Store(missing, readonly=True)
        self.assertFalse(missing.exists())

    def test_foreign_or_future_database_is_not_changed(self):
        foreign = self.path.with_name("foreign.sqlite")
        with closing(sqlite3.connect(foreign)) as direct, direct:
            direct.execute("CREATE TABLE external (n INT)")
            direct.execute("INSERT INTO external VALUES (7)")
        for readonly in (False, True):
            before = foreign.read_bytes()
            with self.assertRaises(DomainError):
                Store(foreign, readonly=readonly)
            self.assertEqual(foreign.read_bytes(), before)
        with closing(sqlite3.connect(self.path)) as direct, direct:
            direct.execute("PRAGMA user_version = 42")
        before = self.path.read_bytes()
        for readonly in (False, True):
            with self.assertRaises(DomainError):
                Store(self.path, readonly=readonly)
            self.assertEqual(self.path.read_bytes(), before)

    def test_marked_schema_missing_constraints_is_rejected_without_mutation(self):
        alterations = {
            "primary": ("task_id TEXT PRIMARY KEY", "task_id TEXT"),
            "unique": ("command_key TEXT NOT NULL UNIQUE", "command_key TEXT NOT NULL"),
            "not-null": ("title TEXT NOT NULL", "title TEXT"),
            "foreign-task": ("task_id TEXT NOT NULL REFERENCES tasks(task_id)", "task_id TEXT NOT NULL"),
            "foreign-event": ("command_key TEXT PRIMARY KEY REFERENCES events(command_key)", "command_key TEXT PRIMARY KEY"),
            "foreign-action": ("REFERENCES tasks(task_id)", "REFERENCES tasks(task_id) ON DELETE CASCADE"),
            "partial-unique": ("command_key TEXT NOT NULL UNIQUE", "command_key TEXT NOT NULL"),
            "type": ("title TEXT NOT NULL", "title BLOB NOT NULL"),
            "collation": ("command_key TEXT NOT NULL UNIQUE", "command_key TEXT COLLATE NOCASE NOT NULL UNIQUE"),
        }
        for defect, (old, new) in alterations.items():
            with self.subTest(defect=defect):
                path = self.path.with_name(f"defect-{defect}.sqlite")
                with closing(sqlite3.connect(path)) as direct, direct:
                    direct.executescript(_SCHEMA.replace(old, new))
                    if defect == "partial-unique":
                        direct.execute("CREATE UNIQUE INDEX partial_cmd ON events(command_key) WHERE revision > 1")
                    direct.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                    direct.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                before = path.read_bytes()
                for readonly in (False, True):
                    with self.assertRaises(DomainError):
                        Store(path, readonly=readonly)
                    self.assertEqual(path.read_bytes(), before)
        # Our actual v1 schema remains usable with no migration.
        with Store(self.path, readonly=True) as other:
            self.assertEqual(other.list_tasks(), [])

    def test_malformed_event_receipt_all_read_paths_raise_domain_error(self):
        self.create()
        self.store.transition("T-1", "intake", expected=1, key="s")
        with closing(sqlite3.connect(self.path)) as direct, direct:
            old_body = direct.execute("SELECT body FROM events WHERE command_key='s'").fetchone()[0]
            old_receipt = direct.execute("SELECT response FROM receipts WHERE command_key='s'").fetchone()[0]
        for malformed in ("not json", "[]", "{}", "{\"a\":1,\"a\":2}", "{\"a\":NaN}", "9" * 10000):
            with self.subTest(location="receipt", malformed=malformed[:20]):
                with closing(sqlite3.connect(self.path)) as direct, direct:
                    direct.execute("UPDATE receipts SET response=? WHERE command_key='s'", (malformed,))
                with self.assertRaises(DomainError):
                    self.store.transition("T-1", "intake", expected=1, key="s")
                with self.assertRaises(DomainError):
                    self.store.verify("T-1")
                self.assertEqual(self.store.get("T-1")["revision"], 2)
            with self.subTest(location="event", malformed=malformed[:20]):
                with closing(sqlite3.connect(self.path)) as direct, direct:
                    direct.execute("UPDATE receipts SET response=? WHERE command_key='s'", (old_receipt,))
                    direct.execute("UPDATE events SET body=? WHERE command_key='s'", (malformed,))
                for operation in (lambda: self.store.events("T-1"), lambda: self.store.verify("T-1"),
                                  lambda: self.store.transition("T-1", "intake", expected=1, key="s")):
                    with self.assertRaises(DomainError):
                        operation()
                with closing(sqlite3.connect(self.path)) as direct, direct:
                    direct.execute("UPDATE events SET body=? WHERE command_key='s'", (old_body,))
        self.assertTrue(self.store.verify("T-1")["ok"])

    def test_concurrent_initialization_and_uri_path(self):
        # '?' is illegal on Windows. Use a literal percent escape plus '#'
        # there, still checking correct URI encoding and decoding.
        path = self.path.with_name("path#with%3Fdelimiters.sqlite" if os.name == "nt" else "path#with?delimiters.sqlite")
        barrier = threading.Barrier(4)
        def open_ledger(i):
            barrier.wait(10)
            with Store(path) as store:
                return store.create(f"T-{i}", "init", key=f"k-{i}")
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(len(list(pool.map(open_ledger, range(4)))), 4)
        with Store(path, readonly=True) as store:
            self.assertEqual(len(store.list_tasks()), 4)
            self.assertTrue(all(store.verify(f"T-{i}")["ok"] for i in range(4)))

    def test_choice_list_exposes_gates_and_terminal_states(self):
        self.assertEqual(choices("waiting_review"), [
            {"state": "completed", "requires": {"review_state": "review_passed", "evidence_ref": "<nonempty>"}},
            {"state": "escalating", "requires": {"review_state": "review_conflicted", "evidence_ref": "<nonempty>"}},
            {"state": "replanning", "requires": {"review_state": "review_failed", "evidence_ref": "<nonempty>"}},
            {"state": "running", "requires": {"review_state": "review_passed", "evidence_ref": "<nonempty>"}},
        ])
        self.assertEqual(choices("completed"), [{"state": "archived", "requires": {}}, {"state": "cooldown", "requires": {}}])
        self.assertEqual(choices("archived"), [])
        with self.assertRaises(DomainError):
            choices("unknown")

    def test_pagination_order_bounds_empty_and_chinese(self):
        self.assertEqual(self.store.list_tasks_page(), {"items": [], "total": 0, "next_offset": None})
        titles = ["任务-乙", "任务-甲", "T-2", "T-1"]
        for i, title in enumerate(titles):
            self.store.create(title, f"中文标题{i}", key=f"create-{i}")
        all_tasks = self.store.list_tasks()
        self.assertEqual([task["task_id"] for task in all_tasks], sorted(titles))
        self.assertEqual(self.store.list_tasks_page(limit=2), {"items": all_tasks[:2], "total": 4, "next_offset": 2})
        self.assertEqual(self.store.list_tasks_page(offset=2,limit=2), {"items": all_tasks[2:], "total": 4, "next_offset": None})
        for offset in (4, 10, 2**63 - 1):
            self.assertEqual(self.store.list_tasks_page(offset=offset), {"items": [], "total": 4, "next_offset": None})
        task = "任务-甲"
        self.store.transition(task, "intake", expected=1, key="intake-zh", evidence={"备注": "已接收", "嵌套": [1, True, {"内容": "中文"}]})
        self.store.transition(task, "planning", expected=2, key="plan-zh")
        expected_events = self.store.events(task)
        self.assertEqual(self.store.events_page(task,limit=2), {"items": expected_events[:2], "total": 3, "next_offset": 2})
        self.assertEqual(self.store.events_page(task,offset=2), {"items": expected_events[2:], "total": 3, "next_offset": None})
        self.assertEqual(self.store.events_page(task,offset=3), {"items": [], "total": 3, "next_offset": None})
        self.assertEqual(self.store.events_page(task,offset=2**63 - 1), {"items": [], "total": 3, "next_offset": None})
        for offset, limit in [(True, 2),(1,False),(-1,1),(2**63,1),(1,0),(1,501),(1.0,1),(1,"2")]:
            for read in (self.store.list_tasks_page, lambda **kwargs: self.store.events_page(task, **kwargs)):
                with self.subTest(offset=offset,limit=limit):
                    with self.assertRaises(DomainError):
                        read(offset=offset,limit=limit)
        with self.assertRaises(DomainError):
            self.store.events_page("不存在")
        with self.assertRaises(DomainError):
            self.store.events_page("")

    def test_pages_read_only_selected_rows_and_validate_json(self):
        self.to_running()
        with closing(sqlite3.connect(self.path)) as direct, direct:
            direct.execute("UPDATE events SET body='invalid JSON' WHERE task_id='T-1' AND revision=5")
        with Store(self.path, readonly=True) as other:
            first = other.events_page("T-1",limit=2)
            self.assertEqual(len(first["items"]), 2)
            self.assertEqual(first["total"], 5)
            with self.assertRaises(DomainError):
                other.events_page("T-1",offset=4)

    def test_pages_count_and_select_share_snapshot_during_concurrent_write(self):
        self.store._db.execute("PRAGMA journal_mode=WAL")
        self.create()
        with Store(self.path) as writer, Store(self.path, readonly=True) as reader:
            executed = []
            errors = []

            def insert_task_during_select(sql):
                # SQLite announces the page SELECT after the earlier COUNT has
                # established the reader snapshot. WAL lets the other connection
                # commit before the page SELECT starts reading rows.
                if "FROM tasks ORDER BY task_id LIMIT" in sql and not executed:
                    executed.append("task")
                    try:
                        writer.create("T-0", "并发任务", key="new-task")
                    except Exception as exc:
                        errors.append(exc)

            reader._db.set_trace_callback(insert_task_during_select)
            try:
                page = reader.list_tasks_page()
            finally:
                reader._db.set_trace_callback(None)
            self.assertEqual(executed, ["task"])
            self.assertEqual(errors, [])
            self.assertEqual(page["total"], 1)
            self.assertEqual([item["task_id"] for item in page["items"]], ["T-1"])
            self.assertEqual(reader.list_tasks_page()["total"], 2)

            def insert_event_during_select(sql):
                if "FROM events WHERE task_id=" in sql and "ORDER BY revision LIMIT" in sql and executed == ["task"]:
                    executed.append("event")
                    try:
                        writer.transition("T-1", "intake", expected=1, key="new-event")
                    except Exception as exc:
                        errors.append(exc)

            reader._db.set_trace_callback(insert_event_during_select)
            try:
                page = reader.events_page("T-1")
            finally:
                reader._db.set_trace_callback(None)
            self.assertEqual(executed, ["task","event"])
            self.assertEqual(errors, [])
            self.assertEqual(page["total"], 1)
            self.assertEqual([item["revision"] for item in page["items"]], [1])
            self.assertEqual(reader.events_page("T-1")["total"], 2)

    def test_handoff_recent_window_and_head_hash(self):
        self.to_running()
        for revision in range(5, 19):
            state = "waiting_external" if revision % 2 else "running"
            self.store.transition("T-1", state, expected=revision, key=f"handoff-{revision}",
                                  actor="工程助手", evidence={"进展": "等待依赖" if revision % 2 else "已恢复"})
        all_events = self.store.events("T-1")
        current = self.store.get("T-1")
        result = self.store.handoff("T-1")
        self.assertEqual(result, {"schema_version": 1, "task": current,
            "integrity": {"ok": True, "revision": 19, "event_count": 19, "head_hash": all_events[-1]["hash"]},
            "recent_events": all_events[-8:], "omitted_events": 11, "next": choices("running")})
        json.dumps(result, ensure_ascii=False)
        self.assertEqual(result["recent_events"][-1]["actor"], "工程助手")
        self.assertEqual(result["recent_events"][-1]["evidence"]["进展"], "已恢复")
        self.assertEqual(self.store.handoff("T-1", limit=1)["recent_events"], all_events[-1:])
        self.assertEqual(self.store.handoff("T-1", limit=50)["recent_events"], all_events)
        self.assertEqual(self.store.handoff("T-1", limit=50)["omitted_events"], 0)
        for invalid in (False, True, 0, -1, 51, "8", 8.0):
            with self.assertRaises(DomainError):
                self.store.handoff("T-1", limit=invalid)
        for task in ("", "不存在"):
            with self.assertRaises(DomainError):
                self.store.handoff(task)
        self.store.transition("T-1", "completed", expected=19, key="closed")
        terminal = self.store.transition("T-1", "archived", expected=20, key="archive")
        result = self.store.handoff("T-1", limit=1)
        self.assertEqual(result["task"], terminal)
        self.assertEqual(result["next"], [])
        self.assertEqual(result["recent_events"][0]["hash"], result["integrity"]["head_hash"])

    def test_handoff_full_verification_covers_history_outside_window(self):
        self.to_running()
        original_bytes = self.path.read_bytes()
        with Store(self.path, readonly=True) as other:
            self.assertEqual(other.handoff("T-1", limit=1)["integrity"]["event_count"], 5)
        self.assertEqual(self.path.read_bytes(), original_bytes)
        with closing(sqlite3.connect(self.path)) as direct, direct:
            original = direct.execute("SELECT response FROM receipts WHERE command_key='c'").fetchone()[0]
            direct.execute("UPDATE receipts SET response='garbage' WHERE command_key='c'")
        with Store(self.path, readonly=True) as other:
            with self.assertRaises(DomainError):
                other.handoff("T-1", limit=1)
        with closing(sqlite3.connect(self.path)) as direct, direct:
            direct.execute("UPDATE receipts SET response=? WHERE command_key='c'", (original,))
            direct.execute("UPDATE events SET hash='invalid' WHERE command_key='c'")
        with self.assertRaises(DomainError):
            self.store.handoff("T-1", limit=1)

    def test_handoff_one_snapshot_and_streaming_replay_query(self):
        self.store._db.execute("PRAGMA journal_mode=WAL")
        self.create()
        with Store(self.path) as writer, Store(self.path, readonly=True) as reader:
            sqls = []
            errors = []
            writes = []
            def trace(sql):
                sqls.append(sql)
                if "LEFT JOIN receipts AS r" in sql and not writes:
                    try:
                        writes.append(writer.transition("T-1", "intake", expected=1, key="concurrent-handoff"))
                    except Exception as exc:
                        errors.append(exc)
            reader._db.set_trace_callback(trace)
            try:
                packet = reader.handoff("T-1")
            finally:
                reader._db.set_trace_callback(None)
            self.assertEqual(errors, [])
            self.assertEqual(len(writes), 1)
            # One task projection SELECT, one streaming event+receipt SELECT,
            # and two bounded lease projection/history checks in schema v2.
            self.assertEqual(sum(sql.startswith("SELECT") for sql in sqls), 4)
            self.assertEqual(packet["task"]["revision"], 1)
            self.assertEqual(packet["integrity"]["revision"], 1)
            self.assertEqual(packet["integrity"]["event_count"], 1)
            self.assertEqual(packet["recent_events"][0]["revision"], 1)
            self.assertEqual(packet["recent_events"][0]["hash"], packet["integrity"]["head_hash"])
            self.assertEqual(packet["next"], choices("created"))
            fresh = reader.handoff("T-1")
            self.assertEqual(fresh["task"], writes[0])
            self.assertEqual(fresh["integrity"]["revision"], 2)
            self.assertEqual(fresh["next"], choices("intake"))

    def test_unknown_task(self):
        for method in (self.store.get, self.store.events, self.store.verify):
            with self.assertRaises(DomainError):
                method("absent")
        self.assertEqual(self.store.list_tasks(), [])


if __name__ == "__main__":
    unittest.main()
