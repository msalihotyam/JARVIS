"""AC2QUEUE1: the start queue holds work back; it never starts on an unknown answer.

Every check is injected; the usage gate and the memory rule are the real ones.
No clock, no file, no process; LockTests alone uses threads, ordered by events.
"""

import threading
import unittest
from collections import UserString

from jarvis import job_sources, job_stop, n6_usage, work_planline, work_queue
from jarvis.n6_sensors import Reading, memory_situation
from jarvis.work_queue import MAX_RUNNING, MAX_WAITING, Waiting, WorkQueue
from jarvis.work_supervisor import (
    DEFAULT_POLICY, Decision, E6State, Refused, e6_gate, memory_hold,
)

NOW = 1795719600  # 2026-11-26 22:00 Europe/Istanbul
OPEN = E6State("on_line", 10.0, 10.0)


def _boom(*_a):
    raise RuntimeError("down")


def _memory(free_gb, commit=40.0, disk=50.0):
    """The real memory rule over a sensor reading."""
    return memory_hold(DEFAULT_POLICY, **memory_situation(Reading(free_gb, commit, disk), False))


class Sub(str):
    pass


class SpyLock:
    """The queue's lock; counts entries and calls blocked() when a caller finds it taken."""

    def __init__(self, blocked):
        self.lock, self.blocked, self.entries = threading.Lock(), blocked, 0

    def __enter__(self):
        if not self.lock.acquire(blocking=False):
            self.blocked()
            self.lock.acquire()
        self.entries += 1

    def __exit__(self, *_exc):
        self.lock.release()

    def seen(self):
        return self.lock.locked(), self.entries


class Rig:
    """Fake runner: start() makes a run live until end(); the checks can be swapped."""

    def __init__(self):
        self.calls, self.live, self.answers = [], [], {}
        self.count = lambda: len(self.live)
        self.gate = lambda: OPEN
        self.memory = lambda: _memory(16.0)
        self.queue = WorkQueue(self.start, lambda: self.count(), lambda: self.gate(),
                               lambda: self.memory())

    def start(self, run_id):
        self.calls.append(run_id)
        if run_id in self.answers:
            return self.answers[run_id]()
        self.live.append(run_id)
        return f"job-{run_id}"

    def submit(self, *run_ids):
        return [self.queue.submit(run_id) for run_id in run_ids]

    def ids(self):
        return [item.run_id for item in self.queue.waiting()]


class Base(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.queue = self.rig.queue

    def assertHeld(self, reason):
        """One waiting item stays, with the reason, and nothing was started."""
        self.assertEqual(self.queue.pump(), ())
        self.assertEqual(self.rig.calls, [])
        self.assertEqual(self.queue.waiting(), (Waiting("a", reason),))


class HoldTests(Base):
    def setUp(self):
        super().setUp()
        self.rig.submit("a")

    def test_unknown_usage_starts_nothing(self):
        self.rig.gate = lambda: e6_gate((), NOW)
        self.assertHeld("usage_unknown")

    def test_refused_gate_keeps_its_own_reason(self):
        self.rig.gate = lambda: Refused("reserve")
        self.assertHeld("reserve")

    def test_broken_gate_starts_nothing(self):
        for gate in (_boom, lambda: None, lambda: True, lambda: "on_line", lambda: tuple(OPEN)):
            with self.subTest(gate=gate):
                self.rig.gate = gate
                self.assertHeld("usage_unknown")

    def test_gate_state_outside_the_known_three_starts_nothing(self):
        for state in ("unknown", "", "over", None, 7, ["on_line"], UserString("on_line"), Sub("on_line")):
            with self.subTest(state=state, type=type(state)):
                self.rig.gate = lambda: OPEN._replace(state=state)
                self.assertHeld("usage_unknown")

    def test_gate_number_that_is_no_percentage_starts_nothing(self):
        for field in ("usage_pct", "line_pct"):
            for bad in (float("nan"), float("inf"), float("-inf"), -0.1, 100.1, None, True, 10, 10**400, "10"):
                with self.subTest(field=field, bad=str(bad)[:9]):
                    self.rig.gate = lambda: OPEN._replace(**{field: bad})
                    self.assertHeld("usage_unknown")

    def test_every_real_gate_answer_that_allows_work_starts_it(self):
        line, states = work_planline.line(NOW + 3 * 86400), set()
        for n, usage in enumerate((0, 0.0, line, line + 20)):
            with self.subTest(usage=usage):
                gate = e6_gate((), NOW + 3 * 86400,
                               reader=lambda _r, *, now: n6_usage.Usage(usage, None, "test"))
                states.add(gate.state)
                self.rig.live.clear()
                self.rig.submit(f"n{n}")
                self.rig.gate = lambda: gate
                self.assertIn((f"n{n}", f"job-n{n}"), self.queue.pump())
        self.assertEqual(states, {"below_line", "on_line", "above_line"})

    def test_foreign_gate_answer_is_never_read(self):
        class Trap:
            reason = property(_boom)

        self.rig.gate = Trap
        self.assertHeld("usage_unknown")

    def test_low_memory_starts_nothing(self):
        self.rig.memory = lambda: _memory(2.0)
        self.assertHeld("mem.hold")

    def test_unknown_memory_reading_starts_nothing(self):
        for reading, reason in (((None,), "mem.unknown"), ((16.0, None), "mem.commit_unknown"),
                                ((16.0, 40.0, None), "disk.unknown")):
            with self.subTest(reason=reason):
                self.rig.memory = lambda: _memory(*reading)
                self.assertHeld(reason)

    def test_broken_memory_check_starts_nothing(self):
        for memory in (_boom, lambda: None, lambda: True, lambda: "dispatch"):
            with self.subTest(memory=memory):
                self.rig.memory = memory
                self.assertHeld("mem.unknown")

    def test_only_dispatch_lets_work_start(self):
        self.rig.memory = lambda: Decision("pause", "x.pause", "")
        self.assertHeld("x.pause")

    def test_action_that_only_equals_dispatch_starts_nothing(self):
        for action in (UserString("dispatch"), Sub("dispatch"), None):
            with self.subTest(type=type(action)):
                self.rig.memory = lambda: Decision(action, "mem.ok", "")
                self.assertHeld("mem.unknown")

    def test_hold_without_a_reason_text_starts_nothing(self):
        for blank in (None, "", 7):
            with self.subTest(gate=blank):
                self.rig.gate = lambda: Refused(blank)
                self.assertHeld("usage_unknown")
        self.rig.gate = lambda: OPEN
        for blank in (None, "", 7):
            with self.subTest(memory=blank):
                self.rig.memory = lambda: Decision("wait", blank, "")
                self.assertHeld("mem.unknown")

    def test_unknown_live_count_starts_nothing(self):
        for count in (_boom, lambda: None, lambda: False, lambda: 0.0, lambda: "0", lambda: -1):
            with self.subTest(count=count):
                self.rig.count = count
                self.assertHeld("live_unknown")

    def test_non_callable_check_starts_nothing(self):
        self.queue = WorkQueue(self.rig.start, None, None, None)
        self.queue.submit("a")
        self.assertHeld("live_unknown")

    def test_held_item_starts_once_the_check_allows_it(self):
        self.rig.gate = lambda: Refused("reserve")
        self.assertHeld("reserve")
        self.rig.gate = lambda: OPEN
        self.assertEqual(self.queue.pump(), (("a", "job-a"),))
        self.assertEqual(self.queue.waiting(), ())

    def test_checks_are_read_again_before_every_start(self):
        self.rig.submit("b")
        answers = iter((16.0, 2.0))
        self.rig.memory = lambda: _memory(next(answers))
        self.assertEqual(self.queue.pump(), (("a", "job-a"),))
        self.assertEqual(self.queue.waiting(), (Waiting("b", "mem.hold"),))

    def test_gate_is_read_again_before_every_start(self):
        self.rig.submit("b")
        answers = iter((OPEN, Refused("reserve")))
        self.rig.gate = lambda: next(answers)
        self.assertEqual(self.queue.pump(), (("a", "job-a"),))
        self.assertEqual(self.queue.waiting(), (Waiting("b", "reserve"),))


class SlotTests(Base):
    def test_fourth_start_waits_and_is_not_running(self):
        self.assertEqual(MAX_RUNNING, 3)
        self.assertEqual(self.rig.submit("a", "b", "c", "d"), [None] * 4)
        self.assertEqual(self.queue.pump(), (("a", "job-a"), ("b", "job-b"), ("c", "job-c")))
        self.assertEqual(self.rig.live, ["a", "b", "c"])
        self.assertEqual(self.rig.calls, ["a", "b", "c"])
        self.assertEqual(self.queue.waiting(), (Waiting("d", "slots_full"),))

    def test_more_live_runs_than_the_cap_starts_nothing(self):
        self.rig.submit("a")
        self.rig.count = lambda: MAX_RUNNING + 1
        self.assertHeld("slots_full")

    def test_free_slot_starts_the_oldest(self):
        self.rig.submit("a", "b", "c", "d", "e")
        self.queue.pump()
        self.assertEqual(self.queue.pump(), ())
        self.rig.live.remove("b")
        self.assertEqual(self.queue.pump(), (("d", "job-d"),))
        self.assertEqual(self.rig.ids(), ["e"])

    def test_lock_is_held_while_a_run_starts(self):
        # Without it a second pump() could read the same free slot before this run counts.
        held = []
        self.rig.answers["a"] = lambda: held.append(self.queue._lock.locked())
        self.rig.submit("a")
        self.queue.pump()
        self.assertEqual(held, [True])
        self.assertFalse(self.queue._lock.locked())

    def test_submit_alone_starts_nothing(self):
        self.rig.submit("a")
        self.assertEqual(self.rig.calls, [])
        self.assertEqual(self.queue.waiting(), (Waiting("a", None),))


class LockTests(Base):
    """One lock covers an item from its first check to its start; every other call waits."""

    def setUp(self):
        super().setUp()
        self.settled = threading.Event()  # the second caller met the lock, or got through
        self.lock = self.queue._lock = SpyLock(self.settled.set)

    def during_a_start(self, call):
        """call() from a second thread while pump() is inside start("a"): (blocked, both answers)."""
        inside, release, got = threading.Event(), threading.Event(), {}
        self.addCleanup(release.set)

        def slow():
            inside.set()
            release.wait(60)
            self.rig.live.append("a")
            return "job-a"

        def second():
            got["second"] = call()
            self.settled.set()

        self.rig.answers["a"] = slow
        first = threading.Thread(target=lambda: got.update(first=self.queue.pump()), daemon=True)
        other = threading.Thread(target=second, daemon=True)
        first.start()
        self.assertTrue(inside.wait(60))
        other.start()
        self.assertTrue(self.settled.wait(60))
        blocked = "second" not in got
        release.set()
        for thread in (first, other):
            thread.join(60)
            self.assertFalse(thread.is_alive())
        return blocked, got["first"], got["second"]

    def test_two_pumps_never_pass_the_cap(self):
        self.rig.live += ["x", "y"]  # one free slot
        self.rig.submit("a", "b")
        self.assertEqual(self.during_a_start(self.queue.pump), (True, (("a", "job-a"),), ()))
        self.assertEqual(self.rig.live, ["x", "y", "a"])
        self.assertEqual(self.queue.waiting(), (Waiting("b", "slots_full"),))

    def test_submit_waits_for_a_running_start(self):
        self.rig.submit("a")
        blocked, _first, second = self.during_a_start(lambda: self.queue.submit("a"))
        self.assertEqual((blocked, second), (True, Refused("started")))

    def test_cancel_waits_for_a_running_start(self):
        self.rig.submit("a")
        blocked, _first, second = self.during_a_start(lambda: self.queue.cancel("a"))
        self.assertEqual((blocked, second), (True, Refused("not_waiting")))

    def test_waiting_waits_for_a_running_start(self):
        self.rig.submit("a")
        self.assertEqual(self.during_a_start(self.queue.waiting), (True, (("a", "job-a"),), ()))

    def test_checks_and_start_share_one_hold_of_the_lock(self):
        seen = []

        def spy(answer):
            return lambda: (seen.append(self.lock.seen()), answer)[1]

        self.rig.count, self.rig.gate = spy(0), spy(OPEN)
        self.rig.memory, self.rig.answers["a"] = spy(_memory(16.0)), spy("job-a")
        self.rig.submit("a")
        self.assertEqual(self.queue.pump(), (("a", "job-a"),))
        self.assertEqual(seen, [(True, 2)] * 4)  # entry 1 was submit()


class SubmitTests(Base):
    def test_queue_full_is_refused(self):
        ids = [f"r{n}" for n in range(MAX_WAITING)]
        self.assertEqual(self.rig.submit(*ids), [None] * MAX_WAITING)
        self.assertEqual(self.queue.submit("late"), Refused("queue_full"))
        self.assertEqual(self.rig.ids(), ids)

    def test_same_run_twice_is_refused(self):
        self.rig.submit("a")
        self.assertEqual(self.queue.submit("a"), Refused("waiting"))
        self.assertEqual(self.rig.ids(), ["a"])
        self.queue.pump()
        self.assertEqual(self.queue.submit("a"), Refused("started"))
        self.assertEqual(self.queue.pump(), ())
        self.assertEqual(self.rig.calls, ["a"])

    def test_bad_run_id_is_refused(self):
        for bad in (None, 5, b"a", ["a"], "", "-a", "a b", "a/b", "a\n", "x" * 65, Sub("a")):
            with self.subTest(bad=bad):
                self.assertEqual(self.queue.submit(bad), Refused("bad run id"))
        self.assertEqual(self.queue.waiting(), ())

    def test_run_id_rule_is_the_runner_rule(self):
        self.assertEqual(work_queue._RUN_ID.pattern, job_sources._RUN_ID.pattern)


class CancelTests(Base):
    def test_cancelled_waiting_item_never_starts(self):
        self.rig.submit("a", "b")
        self.assertIsNone(self.queue.cancel("a"))
        self.assertEqual(self.queue.pump(), (("b", "job-b"),))
        self.assertEqual(self.rig.calls, ["b"])

    def test_cancel_of_an_item_that_is_not_waiting_is_refused(self):
        self.rig.submit("a")
        self.queue.pump()
        for run_id in ("a", "never", None, ["a"]):
            with self.subTest(run_id=run_id):
                self.assertEqual(self.queue.cancel(run_id), Refused("not_waiting"))
        self.assertEqual(self.rig.live, ["a"])

    def test_cancel_of_the_last_item_forgets_the_hold_reason(self):
        self.rig.submit("a")
        self.rig.gate = lambda: Refused("reserve")
        self.queue.pump()
        self.queue.cancel("a")
        self.rig.submit("b")
        self.assertEqual(self.queue.waiting(), (Waiting("b", None),))

    def test_cancel_of_one_item_keeps_the_reason_of_the_rest(self):
        self.rig.submit("a", "b")
        self.rig.gate = lambda: Refused("reserve")
        self.queue.pump()
        self.queue.cancel("a")
        self.assertEqual(self.queue.waiting(), (Waiting("b", "reserve"),))

    def test_cancel_never_compares_a_foreign_object(self):
        class Any:
            def __eq__(self, other):
                return True

        self.rig.submit("a")
        self.assertEqual(self.queue.cancel(Any()), Refused("not_waiting"))
        self.assertEqual(self.rig.ids(), ["a"])


class FailedStartTests(Base):
    def test_failed_start_does_not_block_the_next(self):
        # The runner refuses with job_stop's Refused, another type than the queue's own.
        self.rig.answers["a"] = lambda: job_stop.Refused("spawn_failed")
        self.rig.submit("a", "b")
        self.assertEqual(self.queue.pump(), (("a", Refused("spawn_failed")), ("b", "job-b")))
        self.assertEqual(self.queue.waiting(), ())

    def test_raising_start_is_a_failed_start(self):
        self.rig.answers["a"] = _boom
        self.rig.submit("a", "b")
        self.assertEqual(self.queue.pump(), (("a", Refused("start_error")), ("b", "job-b")))

    def test_answer_without_a_job_id_is_a_failed_start(self):
        for answer in (None, "", True, 7, job_stop.Refused(""), job_stop.Refused(7)):
            with self.subTest(answer=answer):
                self.rig.answers["a"] = lambda: answer
                self.assertIsNone(self.queue.submit("a"))  # a failed run may be submitted again
                self.assertEqual(self.queue.pump(), (("a", Refused("start_failed")),))


if __name__ == "__main__":
    unittest.main()
