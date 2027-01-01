"""TESTINFRA: scripts/test_parallel.py's unit timeout, UI lock line, median shard planning,
load-sensitive count, setUpClass skip naming and the DB tripwire. Every test uses its own temp
folder; the real build/locks and data/ are never touched."""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "test_parallel.py"
_SPEC = importlib.util.spec_from_file_location("test_parallel", SCRIPT)
tp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tp)

# A test that hangs and leaves a grandchild holding the output pipes: only a tree kill ends it.
HANG = """
import subprocess, sys, time, unittest
class Hang(unittest.TestCase):
    def test_hangs(self):
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        time.sleep(120)
"""


class Temp(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="jarvis-testinfra-"))
        self.addCleanup(shutil.rmtree, self.dir, True)


class TimeoutTests(Temp):
    def _local(self):
        env = {k: v for k, v in os.environ.items() if k != "CI"}
        return mock.patch.dict(os.environ, env, clear=True), mock.patch.object(tp, "SHARDED", False)

    def test_limits(self):
        unit = lambda s: tp.Unit("test_x", [""], [], s, False)  # noqa: E731
        env, sharded = self._local()
        with env, sharded:
            self.assertEqual(tp.unit_timeout(unit(None)), 600.0)
            self.assertEqual(tp.unit_timeout(unit(10.0)), 120.0)
            self.assertEqual(tp.unit_timeout(unit(100.0)), 400.0)

    def test_ci_limits(self):
        """INT57B: a 27 s unit gets 600 s under CI (the variable or --shard), 120 s locally."""
        unit = lambda s: tp.Unit("test_x", [""], [], s, False)  # noqa: E731
        env, sharded = self._local()
        with env, sharded:
            self.assertEqual(tp.unit_timeout(unit(27.0)), 120.0)
            with mock.patch.dict(os.environ, {"CI": "true"}):
                self.assertEqual(tp.unit_timeout(unit(27.0)), 600.0)
                self.assertEqual(tp.unit_timeout(unit(100.0)), 1000.0)
                self.assertEqual(tp.unit_timeout(unit(None)), 600.0)
            with mock.patch.object(tp, "SHARDED", True):
                self.assertEqual(tp.unit_timeout(unit(27.0)), 600.0)

    def test_a_hung_unit_is_killed_with_its_tree_and_named(self):
        (self.dir / "tests").mkdir()
        (self.dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.dir / "tests" / "test_hang.py").write_text(HANG, encoding="utf-8")
        unit = tp.Unit("test_hang", [""], ["tests.test_hang.Hang.test_hangs"], None, False)
        out = io.StringIO()
        with mock.patch.object(tp, "ROOT", self.dir), mock.patch.object(tp, "unit_timeout", lambda u: 3.0), \
                contextlib.redirect_stdout(out):
            result = tp.run_unit(sys.executable, unit, dict(os.environ, PYTHONUNBUFFERED="1"), None)
        self.assertTrue(result.timed_out)
        self.assertFalse(result.ok)
        line = "TIMEOUT: tests.test_hang after 3s; last test line: test_hangs (tests.test_hang.Hang.test_hangs)"
        self.assertIn(line, out.getvalue())
        self.assertIn(line, result.output)


PASSED = "test_a (tests.test_x.X.test_a) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
FAILED = "test_a (tests.test_x.X.test_a) ... FAIL\nFAIL: test_a (tests.test_x.X.test_a)\n\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n"


class _Proc:
    """A fake unittest child: no real subprocess, no real timing. It ends ``wall`` seconds after its start on
    its own clock; a hanging one only when it is killed."""
    pid = 4242

    def __init__(self, output, returncode, hang, wall):
        self.stdout, self.stderr = io.BytesIO(), io.BytesIO(output.encode("utf-8"))
        self.returncode, self.hang, self.wall, self.now = returncode, hang, wall, 100.0

    def poll(self):
        if self.hang:
            return None
        self.now = 100.0 + self.wall
        return self.returncode

    def wait(self, timeout=None):
        if self.hang:
            self.now += timeout
            raise tp.subprocess.TimeoutExpired("python", timeout)
        return self.returncode

    def kill(self):
        self.hang = False


class StaleRecordTests(unittest.TestCase):
    """DURSTALE1: a unit past twice its record prints one 'kayıt eskidi' line and nothing else changes."""

    def run_fake(self, record, wall, output=PASSED, returncode=0, hang=False, limit=120.0):
        unit = tp.Unit("test_x", ["X"], ["tests.test_x.X.test_a"], record, False)
        out, proc = io.StringIO(), _Proc(output, returncode, hang, wall)
        with mock.patch.object(tp.subprocess, "Popen", lambda *a, **k: proc), \
                mock.patch.object(tp.subprocess, "run", lambda *a, **k: None), \
                mock.patch.object(tp.os, "killpg", lambda *a: None, create=True), \
                mock.patch.object(tp.time, "monotonic", lambda: proc.now), \
                mock.patch.object(tp, "unit_timeout", lambda u: limit), contextlib.redirect_stdout(out):
            result = tp.run_unit(sys.executable, unit, {}, None)
        return result, [line for line in out.getvalue().splitlines() if line.startswith("kayıt eskidi")]

    def outcome(self, result):
        return result.returncode, result.ok, result.timed_out, result.failures, result.errors

    def test_past_twice_the_record_prints_the_exact_line(self):
        result, lines = self.run_fake(15.5, 39.04)
        self.assertEqual(lines, ["kayıt eskidi: tests.test_x.X 15.5s -> 39.0s"])
        self.assertEqual(self.outcome(result), self.outcome(self.run_fake(None, 39.04)[0]))
        self.assertTrue(result.ok)

    def test_a_failed_unit_past_twice_the_record_prints_too(self):
        result, lines = self.run_fake(10.0, 25.0, FAILED, 1)
        self.assertEqual(lines, ["kayıt eskidi: tests.test_x.X 10.0s -> 25.0s"])
        self.assertEqual(self.outcome(result), self.outcome(self.run_fake(None, 25.0, FAILED, 1)[0]))
        self.assertFalse(result.ok)

    def test_exactly_twice_or_less_prints_nothing(self):
        for wall in (20.0, 19.9, 5.0):
            with self.subTest(wall=wall):
                result, lines = self.run_fake(10.0, wall)
                self.assertEqual(lines, [])
                self.assertTrue(result.ok)

    def test_a_timeout_prints_the_limit_as_a_lower_bound(self):
        result, lines = self.run_fake(15.5, 120.3, "", 1, hang=True)
        self.assertEqual(lines, ["kayıt eskidi: tests.test_x.X 15.5s -> 120.0s+"])
        self.assertTrue(result.timed_out)
        self.assertFalse(result.ok)
        self.assertEqual(self.outcome(result), self.outcome(self.run_fake(None, 120.3, "", 1, hang=True)[0]))

    def test_no_record_prints_nothing(self):
        for hang in (False, True):
            with self.subTest(hang=hang):
                self.assertEqual(self.run_fake(None, 500.0, hang=hang)[1], [])


class UiQueueTests(Temp):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(tp, "is_train", lambda folder: False)  # TRAINPOOL1: also when a train runs this file
        patch.start()
        self.addCleanup(patch.stop)

    def lock(self, lane):
        with mock.patch.dict(os.environ, {"CONV_LANE": lane}):
            lock = tp.UiLock(self.dir, "test")
        self.addCleanup(lock.release)
        return lock

    def test_int_lanes_go_first_then_fifo(self):
        holder, plain, integration = self.lock("FOO"), self.lock("BAR"), self.lock("INT9")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertTrue(holder.try_acquire())
            self.assertFalse(plain.try_acquire())
            self.assertFalse(integration.try_acquire())
            holder.release()
            plain.told = None
            self.assertFalse(plain.try_acquire())
            self.assertTrue(integration.try_acquire())
            integration.release()
            self.assertTrue(plain.try_acquire())
        self.assertIn(f"queued behind INT9/{os.getpid()}", out.getvalue())
        plain.release()
        self.assertEqual(json.loads((self.dir / "ui-queue.json").read_text(encoding="utf-8")), [])

    def test_a_reused_pid_is_no_holder(self):
        stale = {"lane": "OLD", "pid": os.getpid(), "created": 1, "started_at": "x"}
        (self.dir / "ui.json").write_text(json.dumps(stale), encoding="utf-8")
        with mock.patch.object(tp, "_created", lambda pid: 42):
            lock = self.lock("FOO")
            self.assertTrue(lock.try_acquire())
            self.assertEqual((self.dir / "ui.json").read_text(encoding="utf-8"), lock.record)

    def test_a_gone_holder_is_taken_over(self):
        gone = {"lane": "FGT", "pid": 999991, "created": None, "started_at": "2026-10-18T14:56:00+00:00"}
        (self.dir / "ui.json").write_text(json.dumps(gone), encoding="utf-8")
        with mock.patch.object(tp, "pid_alive", lambda pid: pid != 999991):
            lock = self.lock("FOO")
            self.assertTrue(lock.try_acquire())
        self.assertEqual((self.dir / "ui.json").read_text(encoding="utf-8"), lock.record)

    def test_the_hold_is_stamped_when_taken_not_when_the_run_began(self):
        with mock.patch.object(tp, "_now", lambda: datetime(2026, 10, 18, 16, 0, tzinfo=timezone.utc)):
            lock = self.lock("FOO")
        with mock.patch.object(tp, "_now", lambda: NOW):
            self.assertTrue(lock.try_acquire())
        rec = json.loads((self.dir / "ui.json").read_text(encoding="utf-8"))
        self.assertEqual((rec["started_at"], rec["heartbeat"]), ("2026-10-18T16:36:00+00:00",) * 2)
        self.assertEqual(json.dumps(rec), lock.record)

    def test_a_waiter_is_told_who_holds_the_lock_and_for_how_long(self):
        """TESTLOCK: GMAILMOVE waited 1h40m behind FGT without being told how long."""
        rec = {"lane": "FGT", "pid": os.getpid(), "created": None, "started_at": "2026-10-18T14:56:00+00:00"}
        cases = [("2026-10-18T14:56:00+00:00", " since 2026-10-18T14:56:00+00:00 (held 1h40m)"),
                 ("2026-10-18T17:00:00+00:00", " since 2026-10-18T17:00:00+00:00"),  # ahead of the clock: no length
                 ("x", " since x"), ("", " since \n"), (None, " since None"), (5, " since 5"), ("missing", " since None")]
        lock = self.lock("GMAILMOVE")
        for started_at, tail in cases:
            rec.pop("started_at", None)
            if started_at != "missing":
                rec["started_at"] = started_at
            (self.dir / "ui.json").write_text(json.dumps(rec), encoding="utf-8")
            out, lock.told = io.StringIO(), None
            with mock.patch.object(tp, "_now", lambda: NOW), contextlib.redirect_stdout(out):
                self.assertFalse(lock.try_acquire())
            self.assertIn(f"waiting for the UI test lock held by FGT/{os.getpid()}{tail}", out.getvalue())

    def test_held_for(self):
        with mock.patch.object(tp, "_now", lambda: NOW):
            for started_at, want in (("2026-10-18T16:00:00Z", " (held 36m)"), ("2026-10-18T14:56:00", " (held 1h40m)"),
                                     ("2026-10-18T18:36:00+02:00", " (held 0m)"), ("2026-10-17T16:36:00Z", " (held 24h00m)"),
                                     ("2026-10-18T16:37:00+00:00", ""), ("9999-12-31T23:59:59", ""),
                                     ("", ""), (None, ""), (1.5, ""), (b"2026-10-18", ""), ({}, "")):
                self.assertEqual(tp._held_for(started_at), want, started_at)

    def test_a_full_suite_holder_is_told_for_how_long(self):
        suite = {"lane": "FGT", "session": "another-session", "started_at": "2026-10-18T15:36:00+00:00",
                 "command": "x", "heartbeat": "2026-10-18T16:35:00+00:00"}
        (self.dir / "suite.json").write_text(json.dumps(suite), encoding="utf-8")
        with mock.patch.object(tp, "_now", lambda: NOW):
            self.assertEqual(self.lock("FOO")._suite_holder(), "FGT (full suite) since 2026-10-18T15:36:00+00:00 (held 1h00m)")


#: TESTLOCK: the frozen clock of the lock message tests (FGT's run had held the lock 1h40m by then).
NOW = datetime(2026, 10, 18, 16, 36, tzinfo=timezone.utc)
ARGS = argparse.Namespace(write_durations="", report="", durations=0, python=sys.executable)


def units(lane: str) -> list:
    return [tp.Unit(f"{lane}_{kind}{i}", [""], [f"tests.{lane}_{kind}{i}.T.test"], 1.0, kind == "ui")
            for kind in ("ui", "plain") for i in range(3)]


class LockScopeTests(Temp):
    """TESTLOCK: the machine-wide UI lock covers a run's UI units only; its non-UI units go first, without it."""

    def setUp(self):
        super().setUp()
        self.locks, self.seen, self.guard, self.plain_done = {}, [], threading.Lock(), threading.Event()
        # TESTLOCKFIX m7: no sleeps; a refused UI worker signals `refused` and waits for a release, not for time to pass.
        self.refused, self.released = threading.Event(), threading.Event()
        # UILOCKBEAT1: the wall clock stands still, so the renewed heartbeat leaves the holder's record as it was
        for patch in (mock.patch.object(tp, "run_unit", self.fake), mock.patch.object(tp, "worker_env", lambda i, bases: {}),
                      mock.patch.object(tp, "_now", lambda: datetime(2026, 12, 31, tzinfo=timezone.utc))):
            patch.start()
            self.addCleanup(patch.stop)

    def lock(self, lane):
        with mock.patch.dict(os.environ, {"CONV_LANE": lane}):
            lock = tp.UiLock(self.dir, "test")
        self.locks[lane] = lock
        self.addCleanup(lock.release)
        release = lock.release
        lock.release = lambda: (release(), self.released.set())[0]
        lock.wait = self.wait
        return lock

    def wait(self):
        self.refused.set()
        self.released.wait(10)
        self.released.clear()  # the next poll still sees a release made before this clear

    def ui_json(self):
        path = self.dir / "ui.json"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def fake(self, python, unit, env, durations):
        lock = self.locks[unit.module.split("_")[0]]
        with self.guard:
            self.seen.append(("start", unit.module, lock.held, self.ui_json()))
        with self.guard:
            self.seen.append(("end", unit.module, lock.held, self.ui_json()))
            if sum(e[0] == "end" and "plain" in e[1] for e in self.seen) == 3:
                self.plain_done.set()
        return tp.Result(unit, [], 0, "", 0.0)

    def start(self, lane, ui_workers, workers):
        done = []
        thread = threading.Thread(target=lambda: done.append(tp.execute(ARGS, units(lane), ui_workers, workers, self.locks[lane])))
        thread.start()
        return thread, done

    def ui_events(self, lane):
        return [(i, e) for i, e in enumerate(self.seen) if e[1].startswith(f"{lane}_ui")]

    def test_non_ui_units_run_while_another_run_holds_the_lock(self):
        holder, run = self.lock("HOLD"), self.lock("A")
        self.assertTrue(holder.try_acquire())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            thread, done = self.start("A", 1, 1)
            self.assertTrue(self.plain_done.wait(10))
            self.assertTrue(self.refused.wait(10))  # A's UI worker asked for the lock and was refused
            self.assertEqual(self.ui_events("A"), [])
            holder.release()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(done[0][0]), 6)
        plain = [e for e in self.seen if "plain" in e[1]]
        self.assertEqual(len(plain), 6)
        self.assertTrue(all(not held and text == holder.record for _, _, held, text in plain), plain)
        ui = self.ui_events("A")
        self.assertEqual(len(ui), 6)
        self.assertTrue(all(held and text == run.record for _, (_, _, held, text) in ui), ui)
        self.assertLess(max(i for i, e in enumerate(self.seen) if "plain" in e[1]), ui[0][0])
        self.assertIn(f"waiting for the UI test lock held by HOLD/{os.getpid()}", out.getvalue())
        self.assertFalse(run.held)
        self.assertEqual(self.ui_json(), "")  # given back as the last UI unit ended

    def test_two_runs_hold_the_lock_in_turn_for_their_ui_units_only(self):
        a, b = self.lock("A"), self.lock("B")
        with contextlib.redirect_stdout(io.StringIO()):
            runs = [self.start("A", 2, 1), self.start("B", 2, 1)]
            for thread, _ in runs:
                thread.join(20)
        self.assertFalse(any(thread.is_alive() for thread, _ in runs))
        self.assertEqual([len(done[0][0]) for _, done in runs], [6, 6])
        for lane, lock in (("A", a), ("B", b)):
            ui = self.ui_events(lane)
            self.assertEqual(len(ui), 6)
            self.assertTrue(all(held and text == lock.record for _, (_, _, held, text) in ui), ui)
        (a_first, _), (a_last, _) = self.ui_events("A")[0], self.ui_events("A")[-1]
        (b_first, _), (b_last, _) = self.ui_events("B")[0], self.ui_events("B")[-1]
        self.assertTrue(a_last < b_first or b_last < a_first, self.seen)
        self.assertEqual(self.ui_json(), "")
        self.assertEqual(json.loads((self.dir / "ui-queue.json").read_text(encoding="utf-8")), [])


class PoolShareTests(Temp):
    """TESTLOCK: a run takes at most ceil(budget / active runs) tokens, and gives one back as each worker ends."""

    OTHER = 999991

    def setUp(self):
        super().setUp()
        self.me = str(os.getpid())
        # TRAINPOOL1: the share alone; the train's reserve has its own tests (test_test_parallel.TrainPoolTests)
        for name, value in (("pid_alive", lambda pid: pid == os.getpid() or pid >= self.OTHER),
                            ("is_train", lambda folder: False), ("RESERVE", 0)):
            patch = mock.patch.object(tp, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def others(self, *tokens):
        (self.dir / "pool.json").write_text(json.dumps({str(self.OTHER + i): t for i, t in enumerate(tokens)}), encoding="utf-8")

    def held(self):
        return json.loads((self.dir / "pool.json").read_text(encoding="utf-8"))

    def test_fair_share(self):
        for others, budget, want, got in (((), 8, 12, 8), ((), 8, 3, 3), ((2,), 8, 8, 4), ((1, 1, 1), 8, 8, 2),
                                          ((7,), 8, 8, 1), ((1,), 3, 3, 2), ((2,), 9, 9, 5), ((8,), 8, 8, 0)):
            self.others(*others)
            self.assertEqual(tp.TestPool(self.dir, budget)._take(want), got, (others, budget, want))
            mine = {self.me: got} if got else {}
            self.assertEqual(self.held(), {**{str(self.OTHER + i): t for i, t in enumerate(others)}, **mine})

    def test_a_gone_runs_tokens_are_reclaimed(self):
        self.others(6)
        with mock.patch.object(tp, "pid_alive", lambda pid: pid == os.getpid()):
            self.assertEqual(tp.TestPool(self.dir, 8)._take(8), 8)
        self.assertEqual(self.held(), {self.me: 8})

    def test_tokens_go_back_as_workers_end_the_last_at_release(self):
        self.others(2)
        pool = tp.TestPool(self.dir, 8)
        self.assertEqual(pool.acquire(3), 3)
        pool.give_back()
        self.assertEqual((pool.held, self.held()), (2, {str(self.OTHER): 2, self.me: 2}))
        pool.give_back()
        pool.give_back()
        self.assertEqual((pool.held, self.held()), (1, {str(self.OTHER): 2, self.me: 1}))
        pool.release()
        self.assertEqual(self.held(), {str(self.OTHER): 2})

    def test_execute_gives_back_all_but_one(self):
        pool = tp.TestPool(self.dir, 8)
        self.assertEqual(pool.acquire(3), 3)
        fake = lambda python, unit, env, durations: tp.Result(unit, [], 0, "", 0.0)  # noqa: E731
        with mock.patch.object(tp, "run_unit", fake), mock.patch.object(tp, "worker_env", lambda i, bases: {}):
            results = tp.execute(ARGS, units("A"), 1, 2, pool=pool)[0]
        self.assertEqual(len(results), 6)
        self.assertEqual((pool.held, self.held()), (1, {self.me: 1}))
        pool.release()

    def test_pool_for_asks_for_a_fair_share(self):
        self.others(2)
        with mock.patch.object(tp, "lock_dir", lambda: self.dir), mock.patch.object(tp, "pool_budget", lambda folder: 8), \
                mock.patch.dict(os.environ, {"CI": ""}):
            pool, ui_workers, workers = tp.pool_for(4, 6)
        self.assertEqual((pool.held, ui_workers, workers), (4, 1, 3))
        pool.release()

    # TESTLOCKFIX m2: other runs are pools in this process with another pid; every interleaving is one
    # try_acquire() poll, called in a fixed order, so no thread, sleep or clock decides who goes first.
    def run_(self, n, budget=8):
        pool = tp.TestPool(self.dir, budget)
        pool.key = str(self.OTHER + n)
        pool.entry.update(pid=self.OTHER + n, created=None)
        self.addCleanup(pool.release)
        return pool

    def line(self):
        return json.loads((self.dir / "pool-queue.json").read_text(encoding="utf-8"))

    def test_a_waiting_run_is_served_before_newcomers(self):
        self.others(8)  # run A holds the whole budget
        b, c, out = self.run_(1), self.run_(2), io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(b.try_acquire(8), 0)  # none free: B lines up
            self.others(3)  # A gives 5 back
            self.assertEqual(c.try_acquire(8), 0)  # 5 free, but newcomer C queues behind B
            self.assertEqual(b.try_acquire(8), 3)  # ceil(8 / (A + B + C waiting)) = 3, not ceil(8 / 2) = 4
            self.assertEqual(c.try_acquire(8), 2)  # C next, the rest
        self.assertEqual(self.line(), [])  # a served run leaves the line
        self.assertEqual(self.held(), {str(self.OTHER): 3, str(self.OTHER + 1): 3, str(self.OTHER + 2): 2})
        self.assertIn("(machine budget 8, all held)", out.getvalue())
        self.assertIn(f"(machine budget 8, queued behind pid {self.OTHER + 1})", out.getvalue())

    def test_a_dead_or_reused_waiter_leaves_the_line(self):
        dead = {"id": "dead", "pid": 12345, "created": None}  # 12345 is not alive under the patch
        reused = {"id": "reused", "pid": self.OTHER + 5, "created": 1}  # alive, but another process now
        (self.dir / "pool-queue.json").write_text(json.dumps([dead, reused]), encoding="utf-8")
        with mock.patch.object(tp, "_created", lambda pid: 2):
            self.assertEqual(self.run_(1).try_acquire(8), 8)
        self.assertEqual(self.line(), [])

    def test_a_bad_entry_costs_no_waiter_its_place(self):
        self.others(8)
        b, c = self.run_(1), self.run_(2)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(b.try_acquire(8), 0)
            bad = [1, {"id": "x"}, *self.line(), {"id": "y", "pid": "abc"}]
            (self.dir / "pool-queue.json").write_text(json.dumps(bad), encoding="utf-8")
            self.others(3)
            self.assertEqual(c.try_acquire(8), 0)  # B keeps the head
        self.assertEqual([e["id"] for e in self.line()], [b.entry["id"], c.entry["id"]])

    def test_a_garbage_line_starts_afresh(self):
        for text in ("{not json", '{"a": 1}', "[1]", '[{"id": "x"}]', '[{"id": "x", "pid": "abc"}]', "null"):
            (self.dir / "pool-queue.json").write_text(text, encoding="utf-8")
            pool = self.run_(1)
            self.assertEqual(pool.try_acquire(8), 8, text)
            self.assertEqual(self.line(), [], text)
            pool.release()
            (self.dir / "pool-queue.json").write_text(text, encoding="utf-8")
            pool.release()  # leaving a garbage line is a no-op, not a crash
            self.assertEqual((self.dir / "pool-queue.json").read_text(encoding="utf-8"), text)

    def test_a_waiter_leaves_the_line_when_it_gives_up(self):
        self.others(8)
        b, c = self.run_(1), self.run_(2)
        polls, poll = [], b.try_acquire

        def ctrl_c_on_second_poll(want):
            polls.append(want)
            if len(polls) == 2:
                raise KeyboardInterrupt
            return poll(want)
        b.try_acquire, b.poll = ctrl_c_on_second_poll, 0
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                b.acquire(8)
            self.assertEqual(self.line(), [])  # out of the line, so C is not stuck behind it
            self.assertEqual(c.try_acquire(8), 0)
            self.assertEqual([e["id"] for e in self.line()], [c.entry["id"]])
        c.release()  # a waiter that releases leaves too
        self.assertEqual(self.line(), [])


class PlanningTests(unittest.TestCase):
    def test_an_unrecorded_class_counts_as_the_module_median(self):
        discovery = {"modules": {"test_m": {"split": True, "classes": {
            c: [f"tests.test_m.{c}.test_a"] for c in ("A", "B", "C")}}}}
        units = tp.build_units(discovery, set(), {"tests.test_m.A": 40.0, "tests.test_m.B": 50.0})
        self.assertEqual(len(units), 2)
        self.assertEqual(sum(u.seconds for u in units), 135.0)

    def test_a_module_with_no_record_stays_one_unknown_unit(self):
        discovery = {"modules": {"test_m": {"split": True, "classes": {"A": ["tests.test_m.A.test_a"]}}}}
        [unit] = tp.build_units(discovery, set(), {})
        self.assertIsNone(unit.seconds)


class _Planned(Exception):
    """main() got past the plan: stops it before it would run anything."""


class MissingRecordGuardTests(unittest.TestCase):
    """TESTFIX1: main() itself, up to the first step after the plan."""

    DISCOVERY = {"modules": {"test_gap": {"split": True, "classes": {"A": ["tests.test_gap.A.test_a"]}}},
                 "serial": ["tests.test_gap.A.test_a"], "errors": []}

    def plan(self, argv, records, ci=False):
        """(main's exit code, None when it got past the plan; its output; the units shard_plan saw)."""
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")  # main() reconfigures its streams
        env = {k: v for k, v in os.environ.items() if k != "CI"}
        if ci:
            env["CI"] = "true"
        with (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(tp, "SHARDED", False),
              mock.patch.object(tp, "discover", lambda selected: ["test_gap"]),
              mock.patch.object(tp, "ui_modules", lambda names: set()),
              mock.patch.object(tp, "discover_tests", lambda python, names, serial: self.DISCOVERY),
              mock.patch.object(tp, "load_durations", lambda path=None, key="classes": records if key == "classes" else {}),
              mock.patch.object(tp, "pool_for", side_effect=_Planned),
              mock.patch.object(tp, "shard_plan", wraps=tp.shard_plan) as split,
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(out)):
            try:
                code = tp.main(argv)
            except _Planned:
                code = None
        out.flush()
        return code, out.buffer.getvalue().decode("utf-8"), split.call_args[0][0] if split.called else None

    def test_a_module_without_a_record_fails_the_plan_naming_it(self):
        for argv, ci in (([], True), (["--shard", "1/2"], False), (["--require-durations"], False)):
            with self.subTest(argv=argv, ci=ci):
                code, text, split = self.plan(argv, {}, ci)
                self.assertEqual(1, code, text)
                self.assertIn("test_gap", text)
                self.assertIn("add it to scripts/test_durations.json", text)
                self.assertIsNone(split)

    def test_locally_without_the_flag_a_missing_record_still_plans(self):
        code, text, _ = self.plan([], {})
        self.assertIsNone(code, text)
        self.assertNotIn("test_durations.json", text)

    def test_all_recorded_leaves_the_plan_unchanged_and_a_recorded_zero_is_a_record(self):
        for seconds in (0.0, 40.0):
            with self.subTest(seconds=seconds):
                records = {"tests.test_gap.A": seconds}
                code, text, split = self.plan(["--shard", "1/1", "--require-durations"], records)
                self.assertIsNone(code, text)
                self.assertNotIn("test_durations.json", text)
                plain = tp.build_units(self.DISCOVERY, set(), records, {})
                self.assertEqual([(u.module, u.ids, u.seconds) for u in plain],
                                 [(u.module, u.ids, u.seconds) for u in split])


class LoadSensitiveTests(Temp):
    def run_with(self, text):
        state = self.dir / "STATE.md"
        if text is not None:
            state.write_text(text, encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(tp, "STATE", state), contextlib.redirect_stdout(out):
            return tp.load_sensitive(), out.getvalue()

    def test_count_and_source_are_printed(self):
        # LOADSENS2: entries that name no real test add a WARNING line, so these name real ones
        ids, out = self.run_with("- Load-sensitive list: test_test_parallel_infra.LoadSensitiveTests"
                                 ".test_count_and_source_are_printed, test_test_parallel_infra.SkipTests\n")
        self.assertEqual(len(ids), 2)
        self.assertIn("load-sensitive list: 2 ids from", out)
        self.assertNotIn("WARNING", out)

    def test_empty_or_missing_is_a_warning(self):
        self.assertIn("WARNING: load-sensitive list: 0 ids", self.run_with("- Load-sensitive list: none\n")[1])
        self.assertIn("WARNING: load-sensitive list:", self.run_with(None)[1])


class SkipTests(unittest.TestCase):
    def test_a_setupclass_skip_is_its_class(self):
        output = ("test_a (tests.test_m.Other.test_a) ... ok\n"
                  "setUpClass (tests.test_m.Gated) ... skipped 'no display'\n")
        self.assertEqual(tp._skips(output), [["tests.test_m.Gated", "no display"]])


class TripwireTests(Temp):
    def test_a_changed_db_file_is_seen(self):
        db = self.dir / "jarvis.db-wal"
        db.write_bytes(b"x")
        before = tp.db_snapshot(self.dir)
        self.assertEqual(before, tp.db_snapshot(self.dir))
        db.write_bytes(b"xy")
        self.assertNotEqual(before, tp.db_snapshot(self.dir))


if __name__ == "__main__":
    unittest.main()
