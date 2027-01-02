"""LEDGERWAIT1: a job child waits up to 60 s for the run ledger, every other process at most 15 s.

The lock is a fake one: ``BEGIN IMMEDIATE`` on a real database is refused until
a fake clock passes a moment. Nothing really waits and no real clock is read.
"""

import ast
import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import clarify, memory, start_dialog, work_intake, work_proc
from jarvis.core import AgentCore
from jarvis.memory import JOB_CHILD_BUSY, SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.ui.backend import Backend
from jarvis.work_ledger import RunSize, RunState
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice

JARVIS = Path(memory.__file__).resolve().parent
T0 = datetime(2026, 10, 27, 9, 0, tzinfo=timezone.utc)
ROOT = "C:/LEDGERWAIT1-project"
FOREVER = float("inf")
SHORT_S, LONG_S = 15.0, 60.0
IDEA = "Bana bir yemek tarifi uygulaması yap"
ROUND1 = [{"slot": "goal", "text": "Uygulamanın asıl amacı ne?"},
          {"slot": "users", "text": "Kimler kullanacak?"},
          {"slot": "platform", "text": "Hangi platformda çalışacak?"}]


class Disk:
    """A clock that only the waits move, and the moment until which the write lock is held."""

    def __init__(self):
        self.now = 0.0
        self.until = 0.0
        self.tries = 0
        self.sleeps = []
        self.error = None  # raised instead of "busy"
        self.on_busy = lambda: None  # what happens elsewhere while this writer waits
        self.raised = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def lock(self, seconds):
        self.until = self.now + seconds
        self.started, self.tries, self.sleeps, self.raised = self.now, 0, [], []

    @property
    def waited(self):
        return self.now - self.started

    def begin(self, wait_s):
        self.tries += 1
        if self.error is not None:
            raise self.error
        if self.until <= self.now:
            return
        if self.until - self.now <= wait_s:
            self.now = self.until
            return
        self.now += wait_s
        self.on_busy()
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        self.raised.append(busy)
        raise busy


def _plan():
    return Plan(
        goal="repair source", project_root=ROOT,
        slices=(PlanSlice("s1", "repair a", ("src/a.py",), ("c1",)),),
        targets=("src/a.py",), connector_classes=(), operation_classes=(),
        checks=(PlanCheck("c1", ("python", "-m", "unittest", "tests.test_a"), 60, 4096, ()),),
        budgets=PlanBudget(10, 5, 3, 7200, 50), child_count=1,
        expires_at=4102444800, new_dependencies=(),
    )


def _core(store):
    return AgentCore(ToolRegistry(), store)


def _create(store, run_id="run-a"):
    return _core(store).create_project_run(
        run_id, _plan(), project_root=ROOT, jarvis_repo=False, size=RunSize.LARGE,
        boot_id="boot-1", at=T0)


class _Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "ledger.db"
        self.disk = disk = Disk()

        class Locked:
            """The real connection, but its write lock is the fake disk's."""

            wait_s = 5.0

            def __init__(self, connection):
                self._connection = connection

            def __getattr__(self, name):
                return getattr(self._connection, name)

            def execute(self, sql, *args):
                if sql.startswith("PRAGMA busy_timeout"):
                    self.wait_s = int(sql.split("=")[1]) / 1000
                if sql == "BEGIN IMMEDIATE":
                    disk.begin(self.wait_s)
                return self._connection.execute(sql, *args)

        real = memory._begin_immediate
        for patch in (
            mock.patch.object(memory, "_begin_immediate",
                              lambda connection, *limits: real(Locked(connection), *limits)),
            mock.patch.object(memory, "time",
                              SimpleNamespace(monotonic=disk.monotonic, sleep=disk.sleep)),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        SQLiteMemoryStore(self.db)  # the database file is there, as in every child

    def counts(self):
        """Every work table's row count, read past the store."""
        connection = sqlite3.connect(self.db)
        try:
            names = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'work_%' ORDER BY name")]
            self.assertIn("work_lease", names)
            return {name: connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]  # nosec B608 - table names of the schema
                    for name in names}
        finally:
            connection.close()

    def refused(self, call, limit_s):
        """``call`` under a lock that never ends: the last busy error comes out at the limit, no row."""
        before = self.counts()
        self.disk.lock(FOREVER)
        with self.assertRaises(sqlite3.OperationalError) as caught:
            call()
        self.assertIs(caught.exception, self.disk.raised[-1])
        self.assertAlmostEqual(self.disk.waited, limit_s, places=2)
        self.assertLessEqual(self.disk.waited, limit_s + 0.001)
        self.disk.lock(0)
        self.assertEqual(self.counts(), before)

    # -- the store that each child entry point really makes --------------------------------

    def _captured(self, target, call):
        class Made(Exception):
            pass

        seen = []

        def core(_registry, store):
            seen.append(store)
            raise Made

        with mock.patch(target, core), self.assertRaises(Made):
            call()
        return seen[0]

    def child_stores(self):
        proc = {"--db": str(self.db), "--mode": "recover", "--boot": "boot-1"}
        intake = {"--db": str(self.db), "--mode": "show"}
        return {
            "work_proc._work": lambda: self._captured(
                "jarvis.core.AgentCore", lambda: work_proc._work(proc, None, None)),
            "work_proc._Live": lambda: work_proc._Live({"--db": str(self.db)}, {})._store(),
            "work_intake._work": lambda: self._captured(
                "jarvis.work_intake.AgentCore", lambda: work_intake._work(intake, None, None, {})),
            "start_dialog.open_core": lambda: start_dialog.open_core(self.db).memory,
        }


class JobChildTest(_Case):
    def test_a_job_child_keeps_its_row_after_a_40_s_lock(self):
        for number, (name, make) in enumerate(self.child_stores().items()):
            with self.subTest(name):
                store = make()
                self.disk.lock(40)
                _create(store, f"run-{number}")
                self.assertAlmostEqual(self.disk.waited, 40, places=2)
                self.assertGreater(self.disk.tries, 3)
                self.assertIsNotNone(SQLiteMemoryStore(self.db).latest_work_run(f"run-{number}"))

    def test_neg_after_the_long_limit_the_original_error_and_no_row(self):
        for name, make in self.child_stores().items():
            with self.subTest(name):
                store = make()
                self.refused(lambda: _create(store), LONG_S)

    def test_neg_the_long_limit_also_ends_after_12_attempts(self):
        """A lock that refuses without a wait: the attempts end it, not the time."""
        store = work_proc._child_store(self.db)
        self.disk.lock(FOREVER)
        with mock.patch.object(memory, "_BUSY_TIMEOUT_S", 0.0), \
                mock.patch.object(self.disk, "begin", side_effect=self._refuse_at_once):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                _create(store)
        self.assertIs(caught.exception, self.disk.raised[-1])
        self.assertEqual(len(self.disk.raised), 12)
        self.assertEqual(len(self.disk.sleeps), 11)

    def _refuse_at_once(self, _wait_s):
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        self.disk.raised.append(busy)
        raise busy

    def test_neg_another_error_is_raised_at_once(self):
        full = sqlite3.OperationalError("disk I/O error")
        full.sqlite_errorcode = sqlite3.SQLITE_IOERR
        for name, make in {**self.child_stores(), "window": lambda: SQLiteMemoryStore(self.db)}.items():
            with self.subTest(name):
                store = make()
                before = self.counts()
                self.disk.lock(0)
                self.disk.error = full
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    _create(store)
                self.disk.error = None
                self.assertIs(caught.exception, full)
                self.assertEqual((self.disk.tries, self.disk.sleeps, self.disk.waited), (1, [], 0))
                self.assertEqual(self.counts(), before)

    def test_neg_a_child_waits_longer_for_the_ledger_only(self):
        store = work_proc._child_store(self.db)
        self.refused(lambda: _core(store).start_session("chat"), SHORT_S)
        self.refused(lambda: work_proc._child_store(self.db), SHORT_S)  # the open is no ledger write


class ShortLimitTest(_Case):
    def window(self):
        return Backend._memory(SimpleNamespace(memory_database=self.db))

    def test_neg_the_window_process_never_waits_past_15_s(self):
        store = self.window()
        _create(store)
        core = _core(store)
        self.refused(lambda: core.advance_project_run(
            "run-a", RunState.AWAITING_APPROVAL, boot_id="boot-1", at=T0), SHORT_S)
        self.assertIs(store.latest_work_run("run-a").state, RunState.PLANNING)
        self.refused(self.window, SHORT_S)
        # A child's store in the same process does not change the window's own.
        work_proc._child_store(self.db)
        self.refused(lambda: _create(store, "run-b"), SHORT_S)
        self.refused(lambda: _create(self.window(), "run-b"), SHORT_S)

    def test_neg_a_chat_turn_keeps_the_short_limit(self):
        core = _core(self.window())

        def say(text, turn):
            return core.clarify_turn("conv-1", text, turn=turn, boot_id="boot-1",
                                     at=T0 + timedelta(minutes=turn), propose=lambda kind, context: ROUND1)

        self.assertEqual(say(IDEA, 1), clarify.CONFIRM_PROMPT)
        self.refused(lambda: say("evet", 2), SHORT_S)
        self.assertEqual(core.memory.work_runs_open(), [])

    def test_the_defaults_are_the_limits_of_before(self):
        self.assertEqual((memory._WRITE_BUSY_ATTEMPTS, memory._WRITE_BUSY_TOTAL_S), (3, SHORT_S))
        self.assertEqual(JOB_CHILD_BUSY, (12, LONG_S))
        self.assertEqual(memory.SCHEMA_VERSION, 10)
        self.assertIsNone(SQLiteMemoryStore(self.db)._ledger_busy)

    def test_neg_only_the_child_entry_points_ask_for_the_long_limit(self):
        """A new user of the long limit, in the window's process or not, has to be added here by hand."""
        found = set()
        for path in sorted(JARVIS.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if not any(word in text for word in ("_ledger_busy", "JOB_CHILD_BUSY", "for_job_child", "_child_store")):
                continue
            if path.name == "memory.py" and path.parent == JARVIS:
                continue
            self._users(ast.parse(text), path.relative_to(JARVIS).as_posix(), "", found)
        self.assertEqual(found, {
            ("work_proc.py", "_child_store"), ("work_proc.py", "_work"), ("work_proc.py", "_Live._store"),
            ("work_intake.py", "_work"), ("start_dialog.py", "open_core"),
        })

    def _users(self, node, file, where, found):
        for child in ast.iter_child_nodes(node):
            inner = where
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f"{where}.{child.name}".lstrip(".")
            elif getattr(child, "id", getattr(child, "attr", None)) in (
                    "JOB_CHILD_BUSY", "for_job_child", "_child_store", "_ledger_busy"):
                found.add((file, where))
            self._users(child, file, inner, found)


class PhoneDecisionTest(_Case):
    """LEDGERWAIT1FIX: the real child entry, and a writer that takes the ledger right after the last switch read."""

    # An interrupted run has one more ledger write before the decision.
    CASES = (("approve", False), ("approve", True), ("reject", False), ("reject", True))
    READS = {"approve": 3, "reject": 1}  # how often the child asks for the switch before its ledger write

    def setUp(self):
        super().setUp()
        self.dir = Path(os.path.realpath(self.db.parent))  # TEMP can be a short 8.3 spelling
        self.switch = self.dir / "switch.on"
        self.plan = replace(_plan(), project_root=str(self.dir / "proj"))
        self.runs = 0

    def waiting(self, interrupted):
        """The id of a new run that waits for its card."""
        self.runs += 1
        self.disk.lock(0)
        run_id, core = f"item-{self.runs:016x}", _core(SQLiteMemoryStore(self.db))
        core.create_project_run(run_id, self.plan, project_root=self.plan.project_root, jarvis_repo=False,
                                size=RunSize.LARGE, boot_id="a" * 16, at=T0)
        core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id="a" * 16, at=T0)
        if interrupted:
            core.recover_project_runs("b" * 16, now=T0)
        self.assertIs(core.memory.latest_work_run(run_id).state,
                      RunState.INTERRUPTED if interrupted else RunState.AWAITING_APPROVAL)
        return run_id

    def decide(self, mode, run_id, lock_s, *, phone):
        """The end the child reports; the ledger is locked for ``lock_s`` from its last switch read on."""
        self.disk.lock(0)
        report = self.dir / "report.json"
        argv = ["--mode", mode, "--db", str(self.dir / self.db.name), "--boot", "b" * 16, "--report", str(report),
                "--run", run_id, "--plan-hash", self.plan.plan_hash]
        if phone:
            self.switch.write_bytes(work_intake.PHONE_ON)
            argv += [work_intake.PHONE_SWITCH, str(self.switch)]
        real, reads = work_intake._phone_on, []

        def phone_on(pairs):
            reads.append(real(pairs))
            if len(reads) == self.READS[mode]:
                self.disk.lock(lock_s)
            return reads[-1]

        with mock.patch.object(work_intake, "_phone_on", phone_on):
            work_intake.main(argv, clock=lambda: T0)
        self.assertEqual(reads, [True] * self.READS[mode])
        return json.loads(report.read_text(encoding="ascii"))["end"]

    def test_neg_a_phone_decision_does_not_wait_longer_than_before(self):
        for mode, interrupted in self.CASES:
            run_id = self.waiting(interrupted)
            before = self.counts()
            self.assertEqual(self.decide(mode, run_id, FOREVER, phone=True), "failed")
            self.assertAlmostEqual(self.disk.waited, SHORT_S, places=2)
            self.assertLessEqual(self.disk.waited, SHORT_S + 0.001)
            self.assertEqual(self.counts(), before)
            # The same decision made at the PC waits on and is saved.
            self.assertEqual(self.decide(mode, run_id, 40, phone=False),
                             {"approve": "building", "reject": "rejected"}[mode])
            self.assertAlmostEqual(self.disk.waited, 40, places=2)

    def test_neg_the_switch_closed_while_the_ledger_is_locked_leaves_no_decision(self):
        self.disk.on_busy = lambda: self.switch.write_bytes(b"")
        for mode, interrupted in self.CASES:
            run_id = self.waiting(interrupted)
            before = self.counts()
            self.assertEqual(self.decide(mode, run_id, SHORT_S + 5, phone=True), "failed")
            self.assertEqual(self.switch.read_bytes(), b"")
            self.disk.lock(0)
            self.assertEqual(self.counts(), before)
            store = SQLiteMemoryStore(self.db)
            self.assertIn(store.latest_work_run(run_id).state, (RunState.AWAITING_APPROVAL, RunState.INTERRUPTED))
            said = [json.loads(event.payload_json) for event in store.work_events(run_id)]
            self.assertFalse([p for p in said if "approval" in p or "rejected" in p])


class RefusedArgumentTest(_Case):
    def test_neg_the_store_class_is_refused(self):
        self.addCleanup(setattr, SQLiteMemoryStore, "_ledger_busy", None)
        for wrong in (SQLiteMemoryStore, type("Other", (SQLiteMemoryStore,), {}), None, SimpleNamespace(), str(self.db)):
            with self.subTest(repr(wrong)[:80]), self.assertRaisesRegex(TypeError, "SQLiteMemoryStore instance"):
                memory.for_job_child(wrong)
        self.assertIsNone(SQLiteMemoryStore._ledger_busy)
        self.assertEqual(memory.for_job_child(SQLiteMemoryStore(self.db))._ledger_busy, JOB_CHILD_BUSY)

    def test_neg_no_attempt_is_refused(self):
        connection = sqlite3.connect(self.db)
        self.addCleanup(connection.close)
        for attempts in (0, -1):
            with self.subTest(attempts), self.assertRaisesRegex(ValueError, "at least one attempt"):
                memory._begin_immediate(connection, (attempts, LONG_S))
            self.assertFalse(connection.in_transaction)
        with mock.patch.object(memory, "_WRITE_BUSY_ATTEMPTS", 0), self.assertRaises(ValueError):
            memory._begin_immediate(connection)
        memory._begin_immediate(connection, (1, LONG_S))
        self.assertTrue(connection.in_transaction)

    def test_neg_a_bool_count_and_an_endless_total_are_refused(self):
        connection = sqlite3.connect(self.db)
        self.addCleanup(connection.close)
        for busy in ((True, LONG_S), (2.0, LONG_S), ("3", LONG_S), (None, LONG_S),
                     (3, float("nan")), (3, FOREVER), (3, -FOREVER)):
            with self.subTest(busy), self.assertRaisesRegex(ValueError, "at least one attempt"):
                memory._begin_immediate(connection, busy)
            self.assertFalse(connection.in_transaction)
        with self.assertRaises(ValueError):  # empty is no wish for the defaults, only None is
            memory._begin_immediate(connection, ())
        self.assertFalse(connection.in_transaction)
        memory._begin_immediate(connection, None)
        self.assertTrue(connection.in_transaction)


class ReplacedNameTest(_Case):
    def test_a_store_made_through_a_replaced_name_gets_the_long_limit(self):
        """LEDGERWAIT1FIX2: another test puts a mock in the class's place; the store it gives is a real one."""
        for number, (name, make) in enumerate({
            "work_proc._child_store": lambda: work_proc._child_store(self.db),
            "for_job_child": lambda: memory.for_job_child(memory.SQLiteMemoryStore(self.db)),
        }.items()):
            with self.subTest(name):
                with mock.patch("jarvis.memory.SQLiteMemoryStore", side_effect=SQLiteMemoryStore) as made:
                    store = make()
                made.assert_called_once()
                self.assertIs(type(store), SQLiteMemoryStore)
                self.assertEqual(store._ledger_busy, JOB_CHILD_BUSY)
                self.disk.lock(40)
                _create(store, f"run-{number}")
                self.assertAlmostEqual(self.disk.waited, 40, places=2)
        self.assertIsNone(SQLiteMemoryStore._ledger_busy)


if __name__ == "__main__":
    unittest.main()
