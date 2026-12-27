"""E3LOOP1: the loop around the attention pass, with a TEMP ledger, an injected clock and a condition the test ends.

No test sleeps: Gate hands each wait of the loop to the test, which moves the clock and ends the wait itself."""
import queue
import threading
from pathlib import Path
from unittest import mock

from jarvis import attn_ledger, attn_plan, attn_run
from jarvis.attn_service import GAP_S, RETRY_S, SLICE_S, AttnService, Sources, Unseen
from jarvis.work_ledger import RunState
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS
from tests.test_attn_events import NOW, RESET, job, work_run
from tests.test_attn_run import A, ROUTE, World, focus

GUARD_S = 30  # only a broken loop ever waits this long
PARTS = ("jobs", "runs", "waiting", "quota")


class Gate(threading.Condition):
    """``asked`` gets the length of each wait; the wait itself ends by a notify of the test or the service only."""

    def __init__(self):
        super().__init__()
        self.asked = queue.Queue()
        self.told = 0

    def wait(self, timeout=None):
        self.asked.put(timeout)
        return super().wait(GUARD_S)

    def notify_all(self):
        self.told += 1
        super().notify_all()


class LoopWorld(World):
    def setUp(self):
        super().setUp()
        self.now, self.gate, self.passes = NOW, Gate(), []
        self.answers = {"jobs": [], "runs": [], "waiting": [], "quota": (10, RESET, False)}

    def read(self, part):
        if part == "jobs":
            self.passes.append(self.now)
        answer = self.answers[part]
        if isinstance(answer, BaseException):
            raise answer
        return answer() if callable(answer) else answer

    def clock(self):
        if isinstance(self.now, BaseException):
            raise self.now
        return self.now() if callable(self.now) else self.now

    def service(self, place="active", **changes):
        row = dict(ledger_path=self.path, clock=self.clock,
                   sources=Sources(*(lambda part=part: self.read(part) for part in PARTS)),
                   focus_calls=focus(place), outputs=self.outputs(), dora=lambda _: False, waiting=self.gate)
        service = AttnService(**{**row, **changes})
        self.addCleanup(service.close)
        return service

    def begun(self, **changes):
        """A service whose first pass is over and that is in its first wait."""
        service = self.service(**changes)
        self.assertIs(service.start(), True)
        return service

    def asked(self):
        return self.gate.asked.get(timeout=GUARD_S)

    def expire(self, now=None):
        """End the wait the loop is in, at this time of the clock."""
        with self.gate:
            self.now = self.now if now is None else now
            self.gate.notify_all()

    def alive(self, service):
        return service._thread.is_alive()


class LoopTest(LoopWorld):
    def test_neg_shadow_mode_calls_no_output(self):
        for n, mode in enumerate(({}, {"mode": "live"}, {"mode": None}, {"mode": ["shadow"]})):
            with self.subTest(mode=mode):
                key = f"money:{n}"
                self.urgent(key)
                self.answers["runs"] = [work_run(RunState.NEEDS_INPUT)]
                service = self.begun(**mode)
                self.assertEqual(self.asked(), GAP_S)
                self.assertEqual((service.last.mode, self.calls), ("shadow", []))
                self.assertEqual({step.state for step in service.last.steps}, {"shadow"})
                self.assertEqual({step for step, _ in self.ledger()[key].steps}, set(ROUTE))
                service.close()

    def test_neg_a_broken_fact_source_does_not_stop_the_loop(self):
        good = {"jobs": [job()], "runs": [work_run(RunState.NEEDS_INPUT)], "waiting": [], "quota": (97, RESET, False)}
        kinds = {"jobs": "job_done", "runs": "run_decision", "quota": "quota_limit"}
        bad = [(OSError("C:/secret"), "source_failed"), *((value, "bad_answer") for value in (
            None, 5, "ab", {}, {1}, (1, 2), iter(())))]
        for part in PARTS:
            for n, (answer, code) in enumerate(bad):
                if part != "quota" and answer == (1, 2):
                    continue  # rows of a wrong type are the business of the pass
                with self.subTest(part=part, n=n):
                    self.path = str(Path(self.path).with_name(f"{part}{n}.jsonl"))
                    self.answers = {**good, part: answer}
                    service = self.begun()
                    self.assertEqual(self.asked(), GAP_S)
                    self.assertEqual(service.problems, (f"{part}:{code}",))
                    self.assertEqual({key.partition(":")[0] for key in self.ledger()},
                                     {kind for name, kind in kinds.items() if name != part})
                    self.answers = good  # and the next pass has them all
                    self.expire()
                    self.asked()
                    service.changed()
                    self.assertEqual(self.asked(), GAP_S)
                    self.assertEqual((service.problems, len(self.ledger())), ((), 3))
                    service.close()

    def test_neg_sources_that_are_not_there_are_named(self):
        for sources in (None, 5, Sources(None, None, None, None)):
            with self.subTest(sources=sources):
                service = self.begun(sources=sources)
                self.assertEqual(self.asked(), GAP_S)
                self.assertEqual(service.problems, tuple(f"{part}:source_failed" for part in PARTS))
                service.close()

    def test_neg_hostile_answers_never_end_the_loop(self):
        service = self.begun()
        for part in PARTS:
            for n, answer in enumerate((*HOSTILE_JSON, *HOSTILE_NUMBERS)):
                with self.subTest(part=part, n=n):
                    self.assertEqual(self.asked(), GAP_S)
                    self.answers = {**self.answers, part: (answer, answer, answer) if part == "quota" else [answer]}
                    self.expire()
                    self.asked()
                    service.changed()
        self.assertEqual(self.asked(), GAP_S)
        self.assertTrue(self.alive(service))

    def test_a_stale_quota_is_still_named(self):
        self.answers["quota"] = (10, RESET, True)
        service = self.begun()
        self.asked()
        self.assertEqual(service.problems, ("quota:stale",))

    def test_rows_may_come_as_tuples(self):
        self.answers.update(jobs=(job(),), runs=(work_run(RunState.NEEDS_INPUT),), waiting=())
        service = self.begun()
        self.asked()
        self.assertEqual((service.problems, len(self.ledger())), ((), 2))

    def test_neg_a_failing_tick_does_not_spin(self):
        def boom(*_):
            raise ValueError("C:/secret")
        folder = str(Path(self.path).parent)
        for name, tick, changes, now, problem in (
                ("raises", boom, {}, NOW, "tick:internal"),
                ("refused", attn_run.tick, {"ledger_path": folder}, NOW, "tick:unreadable"),
                ("clock raises", attn_run.tick, {}, OSError("C:/secret"), "clock:bad_time"),
                ("clock text", attn_run.tick, {}, "1", "clock:bad_time"),
                ("clock zero", attn_run.tick, {}, 0, "clock:bad_time"),
                ("clock true", attn_run.tick, {}, True, "clock:bad_time"),
                ("clock far", attn_run.tick, {}, attn_plan.MAX_TIME + 1, "clock:bad_time"),
                ("no clock", attn_run.tick, {"clock": None}, NOW, "clock:bad_time")):
            with self.subTest(name), mock.patch.object(attn_run, "tick", tick):
                self.now = now
                service = self.begun(**changes)
                for _ in range(3):
                    self.assertEqual(self.asked(), 60)
                    self.assertEqual(service.problems, (problem,))
                    self.assertNotIn("secret", str(service.problems))
                    told = self.gate.told
                    service.changed()  # must not end the wait
                    self.assertEqual(self.gate.told, told)
                    self.assertIsNone(service.last)
                    self.expire()
                self.assertEqual(self.asked(), RETRY_S)
                service.close()
                self.assertFalse(self.alive(service))

    def test_neg_a_refused_pass_says_why(self):
        service = self.begun(ledger_path=str(Path(self.path).parent))
        self.assertEqual(self.asked(), RETRY_S)
        self.assertEqual(service.problems, ("tick:unreadable",))
        self.assertNotIn(str(Path(self.path).parent), str(service.problems))

    def test_neg_a_source_that_says_changed_cannot_spin(self):
        service = self.service()
        self.answers["runs"] = lambda: service.changed() or []
        service.start()
        for _ in range(3):
            self.assertEqual(self.asked(), GAP_S)
            self.expire()
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual(len(self.passes), 4)

    def test_neg_a_clock_that_runs_back_cannot_spin(self):
        times = iter(range(NOW, NOW - 100, -1))
        service = self.begun(clock=lambda: next(times))
        for _ in range(3):
            self.assertEqual(self.asked(), GAP_S)
            self.expire()
        self.assertEqual(self.asked(), GAP_S)
        self.assertTrue(self.alive(service))

    def test_a_clock_that_breaks_or_is_set_back_in_a_wait_makes_a_pass(self):
        for now, then in ((NOW - 1, GAP_S), (OSError(), RETRY_S)):
            with self.subTest(then=then):
                self.now = NOW
                service = self.begun()
                self.asked()
                self.expire()
                self.assertEqual(self.asked(), SLICE_S)
                self.expire(now)
                self.assertEqual(self.asked(), then)
                service.close()

    def test_neg_a_clock_that_calls_back_in_a_wait_loses_nothing(self):
        for name, passes in (("changed", 2), ("close", 1)):
            with self.subTest(name):
                self.now, self.passes, calls = NOW, [], []
                service = self.service()

                def clock(service=service, name=name, calls=calls):
                    calls.append(service._cond._is_owned())  # its own lock could be held by a caller of ours
                    if len(calls) == 3:  # after the two of a pass: the first question of the long wait
                        getattr(service, name)()
                    return NOW
                service._clock = clock
                service.start()
                self.assertEqual(self.asked(), GAP_S)
                self.expire()
                if name == "changed":
                    self.assertEqual(self.asked(), GAP_S)
                else:
                    service._thread.join(GUARD_S)
                    self.assertFalse(self.alive(service))
                self.assertEqual((len(self.passes), any(calls)), (passes, False))
                service.close()

    def test_neg_close_may_be_called_under_the_lock_of_the_clock(self):
        for waits in (1, 2):  # in the hold after a pass, in the long wait
            with self.subTest(waits=waits):
                lock, got = threading.Lock(), []

                def clock(lock=lock, got=got):
                    got.append(lock.acquire(timeout=GUARD_S))
                    if got[-1]:
                        lock.release()
                    return NOW
                service = self.begun(clock=clock)
                self.asked()
                if waits == 2:
                    self.expire()
                    self.asked()
                with lock:
                    service.close()
                self.assertNotIn(False, got)

    def test_neg_close_under_the_lock_of_the_clock_while_the_facts_are_read(self):
        lock, got, reading, closed = threading.Lock(), [], threading.Event(), threading.Event()

        def clock():
            got.append(lock.acquire(timeout=GUARD_S))
            if got[-1]:
                lock.release()
            return NOW

        class Told(Gate):
            def notify_all(self):
                super().notify_all()
                closed.set()
        self.answers["quota"] = lambda: reading.set() or closed.wait(GUARD_S) and (10, RESET, False)
        service = self.begun(clock=clock, waiting=Told())
        self.assertTrue(reading.wait(GUARD_S))
        with lock:
            service.close()
        self.assertEqual((got, service.problems), ([True], ()))  # asked before the facts only, and the pass went on
        self.assertIsNotNone(service.last)

    def test_it_wakes_at_the_given_time(self):
        self.urgent()
        service = self.begun()
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual(service.last.wake_at, NOW + attn_plan.TELEGRAM_EVERY_S)
        self.expire(NOW + 1)
        self.assertEqual(self.asked(), 299)
        self.expire(NOW + 299)  # too early: it waits for the rest and runs nothing
        self.assertEqual(self.asked(), 1)
        self.assertEqual(self.passes, [NOW])
        self.expire(NOW + 300)
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual(self.passes, [NOW, NOW + 300])
        self.assertEqual([step.channel for step in service.last.steps], ["telegram"])

    def test_a_long_wait_is_cut_and_runs_nothing_in_between(self):
        for wake_at in (None, NOW + 10_000):
            with self.subTest(wake_at=wake_at):
                self.now, self.passes = NOW, []
                result = attn_run.Result("shadow", "active", (), (), wake_at, ())
                with mock.patch.object(attn_run, "tick", lambda *_, result=result: result):
                    service = self.begun()
                    self.asked()
                    self.expire()
                    for n in range(3):
                        self.assertEqual(self.asked(), SLICE_S)
                        self.expire(NOW + 300 * (n + 1))
                    self.asked()
                    self.assertEqual(self.passes, [NOW])
                    service.close()

    def test_neg_a_wake_time_that_is_over_cannot_spin(self):
        result = attn_run.Result("shadow", "active", (), (), NOW - 5, ())
        with mock.patch.object(attn_run, "tick", lambda *_: result):
            service = self.begun()
            self.assertEqual(self.asked(), GAP_S)
            self.expire()
            self.assertEqual(self.asked(), 1)
            service.close()

    def test_a_change_wakes_it_early(self):
        service = self.begun()
        self.assertEqual(self.asked(), GAP_S)
        told = self.gate.told
        service.changed()  # in the gap: kept, not lost, not earlier
        self.assertEqual(self.gate.told, told)
        self.expire()
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual(len(self.passes), 2)
        self.expire()
        self.assertEqual(self.asked(), SLICE_S)
        self.answers["jobs"] = [job()]
        service.changed()
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual((len(self.passes), len(self.ledger())), (3, 1))

    def test_it_works_with_telegram_off(self):
        self.urgent()
        service = self.begun(outputs=self.outputs(chat_id=None, send=None, redact=None))
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual([step.channel for step in service.last.steps], ["ring", "toast"])
        self.expire()
        self.asked()
        self.assertTrue(self.alive(service))

    def test_close_ends_the_thread(self):
        for waits in range(3):  # in the gap, in the long wait, and with a real condition
            with self.subTest(waits=waits):
                read = threading.Event()
                self.answers["quota"] = lambda read=read: read.set() or (10, RESET, False)
                service = self.begun(**({"waiting": None} if waits == 2 else {}))
                self.assertTrue(read.wait(GUARD_S))
                if waits < 2:
                    self.assertEqual(self.asked(), GAP_S)
                if waits == 1:
                    self.expire()
                    self.assertEqual(self.asked(), SLICE_S)
                service.close()
                self.assertFalse(self.alive(service))
                service.close()
                service.changed()
                self.assertIs(service.start(), False)

    def test_close_waits_for_a_running_pass(self):
        entered, go = threading.Event(), threading.Event()
        self.answers["jobs"] = lambda: entered.set() or go.wait(GUARD_S) and [job()]
        service = self.begun()
        self.assertTrue(entered.wait(GUARD_S))
        join = threading.Thread.join

        def joined(thread, timeout=None):  # the pass goes on only when close() is at its join
            self.assertIsNone(timeout)
            go.set()
            join(thread, GUARD_S)
        with mock.patch.object(threading.Thread, "join", joined):
            service.close()
        self.assertTrue(go.is_set())
        self.assertFalse(self.alive(service))
        self.assertEqual(len(self.ledger()), 1)
        self.assertTrue(self.gate.asked.empty())

    def test_neg_close_from_its_own_thread_does_not_hang(self):
        service = self.service()
        self.answers["runs"] = lambda: service.close() or []
        service.start()
        service._thread.join(GUARD_S)
        self.assertFalse(self.alive(service))
        self.assertEqual(service.problems, ())

    def test_neg_it_starts_once(self):
        service = self.service()
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
            self.assertIs(service.start(), False)
        self.assertIs(service.start(), True)
        self.asked()
        self.assertIs(service.start(), False)
        self.assertEqual(len(self.passes), 1)
        closed = self.service()
        closed.close()
        self.assertIs(closed.start(), False)


class SeenTest(LoopWorld):
    def test_neg_a_second_seen_changes_nothing(self):
        self.urgent()
        one, two = self.service(), self.service()
        self.assertIs(one.seen(A), True)
        before = Path(self.path).read_bytes()
        self.now += 60
        for service in (one, two):
            self.assertEqual(service.seen(A), attn_ledger.Refused("already_seen"))
        self.assertEqual(Path(self.path).read_bytes(), before)

    def test_neg_seen_refuses_what_it_does_not_know(self):
        self.urgent()
        service, before = self.service(), Path(self.path).read_bytes()
        for n, key in enumerate(("money:none", "", "x" * 10**5, *HOSTILE_JSON)):
            with self.subTest(n=n):
                self.assertIsInstance(service.seen(key), attn_ledger.Refused)
        self.now = OSError("C:/secret")
        self.assertEqual(service.seen(A), attn_ledger.Refused("bad_time"))
        self.assertEqual(Path(self.path).read_bytes(), before)

    def test_seen_wakes_the_loop_only_when_it_was_new(self):
        self.urgent()
        service = self.begun()
        self.asked()
        self.expire()
        self.asked()
        self.assertIs(service.seen(A), True)
        self.assertEqual(self.asked(), GAP_S)
        self.assertIsNone(service.last.wake_at)  # no Telegram again
        self.expire()
        self.assertEqual(self.asked(), SLICE_S)
        with mock.patch.object(service, "changed") as changed:
            self.assertEqual(service.seen(A), attn_ledger.Refused("already_seen"))
        changed.assert_not_called()
        self.assertEqual(len(self.passes), 2)
        self.assertTrue(self.gate.asked.empty())

    def test_a_late_acknowledgement_before_the_lock_keeps_seen_after(self):
        """He sees one alert 20 s after the pass began, while the facts are read: no clock was set back."""
        for key in (A, "money:x"):
            self.urgent(key, NOW - 60)
        service, got = self.service(), []

        def jobs():
            if not got:
                self.now += 20
                got.append(service.seen(A))
            return []
        self.answers["jobs"] = jobs
        service.start()
        self.assertEqual(self.asked(), GAP_S)
        self.now += 40
        self.assertIs(service.seen("money:x"), True)
        self.assertEqual((got, service.problems), ([True], ()))
        self.assertEqual({key: row.seen_after for key, row in self.ledger().items()}, {A: 80, "money:x": 120})

    def test_unseen_lists_what_was_not_seen(self):
        self.assertEqual(self.service().unseen(NOW), ())
        for key, tier, at in (("job_done:b", "C", NOW - 50), ("run_decision:b", "B", NOW - 40),
                              ("run_decision:a", "B", NOW - 90), (A, "A", NOW - 10), ("money:x", "A", NOW - 99)):
            self.urgent(key, at, tier)
        service = self.service()
        self.assertIs(service.seen("money:x"), True)
        self.assertEqual(service.unseen(NOW), (
            Unseen(A, "A", NOW - 10, 10), Unseen("run_decision:a", "B", NOW - 90, 90),
            Unseen("run_decision:b", "B", NOW - 40, 40), Unseen("job_done:b", "C", NOW - 50, 50)))
        self.assertEqual({row.age_s for row in service.unseen(NOW - 99)}, {0})

    def test_unseen_keeps_the_order_within_one_second(self):
        for key, at in (("money:a", NOW - 9.2), ("money:b", NOW - 9.8)):
            self.urgent(key, at)
        self.assertEqual(self.service().unseen(NOW), (
            Unseen("money:b", "A", NOW - 10, 10), Unseen("money:a", "A", NOW - 10, 10)))

    def test_neg_unseen_refuses_a_bad_time_and_a_broken_ledger(self):
        service = self.service()
        for n, now in enumerate((*HOSTILE_NUMBERS, None, "1", True, 0, -1, 1.5, attn_plan.MAX_TIME + 1)):
            with self.subTest(n=n):
                self.assertEqual(service.unseen(now), attn_ledger.Refused("bad_time"))
        Path(self.path).write_bytes(b"not json\n")
        self.assertIsInstance(service.unseen(NOW), attn_ledger.Refused)
        for path in (None, 5, "", str(Path(self.path).parent)):
            with self.subTest(path=path):
                self.assertIsInstance(self.service(ledger_path=path).unseen(NOW), attn_ledger.Refused)
                self.assertIsInstance(self.service(ledger_path=path).seen(A), attn_ledger.Refused)


class ShapeTest(LoopWorld):
    def test_neg_no_default_path_and_one_mode(self):
        with self.assertRaises(TypeError):
            AttnService()
        self.assertEqual((attn_run.MODES, RETRY_S, self.service()._mode), (("shadow",), 60, "shadow"))

    def test_neg_a_waiting_object_of_a_wrong_type_is_replaced(self):
        for waiting in (None, 5, threading.Lock()):
            self.assertIsInstance(self.service(waiting=waiting)._cond, threading.Condition)
