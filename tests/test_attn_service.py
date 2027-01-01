"""E3LOOP1: the loop around the attention pass, with a TEMP ledger, an injected clock and a condition the test ends.

No test sleeps: Gate hands each wait of the loop to the test, which moves the clock and ends the wait itself."""
import http.client
import io
import json
import queue
import threading
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import attn_ledger, attn_plan, attn_run, attn_service, attn_tg, push_ring
from jarvis.attn_service import GAP_S, RETRY_S, SLICE_S, AttnService, Sources, Unseen
from jarvis.work_ledger import RunState
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS
from tests.test_attn_events import NOW, RESET, job, work_run
from tests.test_attn_run import A, ROUTE, World, focus
from tests.test_push_ring import APP, CANCEL_URL, MESSAGES_URL, RECEIPT, USER, Answer, http_error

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
        for n, mode in enumerate(({}, {"mode": "LIVE"}, {"mode": True}, {"mode": None}, {"mode": ["shadow"]})):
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

    def test_neg_a_pass_closed_over_a_damaged_ledger_names_the_ledger(self):
        def quota():
            Path(self.path).write_text("damaged\n", "utf-8")
            service._closed = True
            return 10, RESET, False
        self.answers["quota"] = quota
        service = self.service()
        got, problems = service._pass(NOW)
        self.assertIsNone(got)
        self.assertEqual(problems, ["tick:corrupt_file"])

    def test_neg_a_pass_closed_while_the_facts_are_read_writes_nothing_older_than_the_ledger(self):
        reading, closed = threading.Event(), threading.Event()

        class Told(Gate):
            def notify_all(self):
                super().notify_all()
                closed.set()

        def quota():
            reading.set()
            closed.wait(GUARD_S)
            self.urgent(at=NOW + 30)  # another thread writes meanwhile
            return 10, RESET, False
        self.answers["quota"] = quota
        service = self.begun(waiting=Told())
        self.assertTrue(reading.wait(GUARD_S))
        service.close()
        self.assertIsNotNone(service.last)
        times = [json.loads(line)["at"] for line in Path(self.path).read_text("utf-8").splitlines()]
        self.assertGreater(len(times), 1)
        self.assertEqual(times, sorted(times))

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
        self.assertEqual((attn_run.MODES, RETRY_S, self.service()._mode), (("shadow", "live"), 60, "shadow"))

    def test_neg_a_waiting_object_of_a_wrong_type_is_replaced(self):
        for waiting in (None, 5, threading.Lock()):
            self.assertIsInstance(self.service(waiting=waiting)._cond, threading.Condition)


class Sender:
    """PUSHRING2: a fake Pushover. Every request is kept; a ring gets a receipt and a stop its yes, or what is set."""

    def __init__(self):
        self.requests, self.ring, self.stop = [], None, None

    def __call__(self, request, timeout):
        self.requests.append(request)
        stops = request.full_url != MESSAGES_URL
        answer = self.stop if stops else self.ring
        if isinstance(answer, BaseException):
            raise answer
        return Answer({"status": 1} if stops else None)

    def urls(self):
        return [request.full_url for request in self.requests]


class RingWorld(LoopWorld):
    """The ladder is live here and every pass is called by the test itself."""

    def setUp(self):
        super().setUp()
        for module in (attn_run, attn_tg):
            patch = mock.patch.object(module, "MODES", ("shadow", "live"))
            patch.start()
            self.addCleanup(patch.stop)
        self.sender, self.secrets = Sender(), {push_ring.APP_TARGET: APP, push_ring.USER_TARGET: USER}
        self.ringer = attn_service.ringer(lambda target: self.secrets.get(target), self.sender)

    def ringing(self, place="away", mode="live", **changes):
        return self.service(place=place, mode=mode, **{"ringer": self.ringer, **changes})

    def rung(self, **changes):
        """A service whose first pass rang for A at NOW."""
        service = self.ringing(**changes)
        self.urgent()
        self.assertEqual(service._pass(NOW)[1], [])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], (A, RECEIPT, NOW)))
        return service

    def sent(self, got):
        return [(step.alert_id, step.channel, step.state) for step in got.steps]


class RingTest(RingWorld):
    def test_neg_shadow_mode_never_rings(self):
        for at, mode in enumerate(("shadow", "silent", "LIVE", "live ", None)):
            with self.subTest(mode=mode):
                key = f"money:m{at}"
                self.urgent(key, at=NOW + at)
                got, problems = self.ringing(mode=mode)._pass(NOW + at)
                self.assertEqual((got.mode, problems, self.sender.requests, self.calls), ("shadow", [], [], []))
                self.assertIn((key, "telegram", "shadow"), self.sent(got))  # the ledger alone says "would ring"
                self.assertIs(self.ringer.book.reserve(key), True)

    def test_neg_a_lower_tier_never_rings(self):
        self.urgent("job_blocked:j1", tier="B")
        self.urgent("quota_warning:q1", tier="B")
        self.urgent("job_done:j2", tier="C")
        service = self.ringing(place="active")
        got, problems = service._pass(NOW)
        self.assertTrue(got.steps)
        self.assertEqual((got.mode, problems, self.sender.requests, service._ringing), ("live", [], [], None))
        for later in (60, 400, 4000, 90000):
            self.assertEqual((service._pass(NOW + later)[1], self.sender.requests), ([], []))

    def test_neg_an_alert_that_is_held_back_never_rings(self):
        """Over the bound one alert goes to the phone: the others do not come there as rings one after the other."""
        keys = ("money:a", "money:b", "money:c", A)
        for n, key in enumerate(keys):
            self.urgent(key, at=NOW - 900 + n)
        service = self.ringing(outputs=self.outputs(at_once=3))
        for later in (0, 1, push_ring.RING_GAP_S, 2 * push_ring.RING_GAP_S):
            service._pass(NOW + later)
        self.assertEqual((service._ringing[0], service._waiting), (A, set()))
        self.assertEqual({row.alert_id: row.held for row in service.unseen(NOW)}, {**dict.fromkeys(keys[:3], True), A: False})
        self.assertIs(service.seen(A), True)
        for later in (4000, 9000):
            service._pass(NOW + later)
        self.assertEqual(self.sender.urls().count(MESSAGES_URL), 1)

    def test_neg_a_failed_ring_keeps_telegram(self):
        self.sender.ring = OSError("down")
        self.urgent()
        service = self.ringing()
        got, problems = service._pass(NOW)
        self.assertIn((A, "telegram", "sent"), self.sent(got))
        self.assertEqual((self.calls, len(self.bodies)), (["telegram"], 1))
        self.assertEqual((problems, self.sender.urls(), service._ringing), (["pushover:failed"], [MESSAGES_URL], None))
        # it waits on, and the pause after a failed try holds the next one
        self.assertEqual((service._pass(NOW + 1)[1], len(self.sender.requests), service._waiting),
                         (["pushover:pause"], 1, {A}))

    def test_neg_a_refused_ring_keeps_telegram_and_gives_the_alert_back(self):
        self.secrets.clear()
        self.urgent()
        got, problems = self.ringing()._pass(NOW)
        self.assertIn((A, "telegram", "sent"), self.sent(got))
        self.assertEqual((self.calls, problems, self.sender.requests), (["telegram"], ["pushover:invalid_keys"], []))
        self.assertIs(self.ringer.book.reserve(A), True)  # it surely did not ring

    def test_neg_a_ring_that_raises_keeps_telegram_and_gives_the_alert_back(self):
        second = []

        def broken():
            second.append(self.ringer.book.reserve(A))  # a second caller between the check and the act
            raise RuntimeError("no keys")
        self.urgent()
        service = self.ringing(ringer=attn_service.Ringer(broken, self.sender, self.ringer.book))
        got, problems = service._pass(NOW)
        self.assertIn((A, "telegram", "sent"), self.sent(got))
        self.assertEqual((self.calls, problems, self.sender.requests), (["telegram"], ["pushover:internal"], []))
        self.assertEqual(second, [False])  # HOSTPACK1: outside, where the ring step cannot swallow a failed assert
        self.assertEqual((service._waiting, self.ringer.book.reserve(A)), ({A}, True))  # nothing was sent

    def test_neg_a_sender_that_raises_is_tried_again_after_the_gap_only(self):
        self.sender.ring = RuntimeError("sent, then lost")
        self.urgent()
        service = self.ringing()
        self.assertEqual(service._pass(NOW)[1], ["pushover:failed"])
        self.sender.ring = None
        for later in (1, 60, push_ring.RING_GAP_S - 1):
            self.assertEqual(service._pass(NOW + later)[1], ["pushover:pause"])
        self.assertEqual(self.sender.urls(), [MESSAGES_URL])
        for later in (push_ring.RING_GAP_S, 400, 4000):
            service._pass(NOW + later)
        self.assertEqual((self.sender.urls(), self.ringer.book.reserve(A)), ([MESSAGES_URL] * 2, False))

    def test_neg_a_second_alert_does_not_ring_twice(self):
        service = self.rung()
        self.urgent("money:m1", at=NOW + 1)
        got, problems = service._pass(NOW + 1)
        self.assertIn(("money:m1", "telegram", "sent"), self.sent(got))
        self.assertEqual((problems, self.sender.urls(), service._ringing), ([], [MESSAGES_URL], (A, RECEIPT, NOW)))
        self.assertEqual(service._waiting, {"money:m1"})  # it waits for the phone; it is not reserved for good
        self.assertIs(service.seen(A), True)
        for later in (2, 60, push_ring.RING_GAP_S - 1):  # the stop goes at once, Pushover's gap holds the next ring
            self.assertEqual(service._pass(NOW + later)[1], ["pushover:too_soon"])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL, CANCEL_URL], None))
        self.assertEqual(service._pass(NOW + push_ring.RING_GAP_S)[1], [])
        self.assertEqual((service._ringing, service._waiting), (("money:m1", RECEIPT, NOW + push_ring.RING_GAP_S), set()))
        for later in (400, 4000, 9000):
            self.assertEqual(service._pass(NOW + later)[1], [])
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL, MESSAGES_URL])  # one ring for each alert

    def covered(self):
        """A rang at NOW and still rings; money:m1 came one second later and waits."""
        service = self.rung()
        self.urgent("money:m1", at=NOW + 1)
        self.assertEqual((service._pass(NOW + 1)[1], service._waiting), ([], {"money:m1"}))
        return service

    def test_a_covered_alert_rings_when_the_first_ring_ended_by_itself(self):
        service = self.covered()  # A is answered on the phone at most: nothing here can learn that
        for later in (1800, push_ring.EXPIRE_S - 1):
            self.assertEqual((service._pass(NOW + later)[1], self.sender.urls()), ([], [MESSAGES_URL]))
        self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S)[1], [])
        self.assertEqual((self.sender.urls(), service._ringing, service._waiting),
                         ([MESSAGES_URL] * 2, ("money:m1", RECEIPT, NOW + push_ring.EXPIRE_S), set()))
        for later in (1, 400, 4000):
            self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S + later)[1], [])
        self.assertEqual(self.sender.urls(), [MESSAGES_URL] * 2)

    def test_a_covered_alert_rings_after_a_stop_that_failed_once(self):
        service = self.rung()
        self.assertIs(service.seen(A), True)
        self.sender.stop = OSError("down")
        self.urgent("money:m1", at=NOW + 1)
        self.assertEqual(service._pass(NOW + 1)[1], ["pushover:stop_failed"])  # A is seen, yet its ring still runs
        self.assertEqual((service._ringing, service._waiting), ((A, RECEIPT, NOW), {"money:m1"}))
        self.sender.stop = None
        self.assertEqual(service._pass(NOW + 2)[1], ["pushover:too_soon"])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL, CANCEL_URL, CANCEL_URL], None))
        self.assertEqual(service._pass(NOW + push_ring.RING_GAP_S)[1], [])
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL, CANCEL_URL, MESSAGES_URL])
        self.assertEqual(service._ringing, ("money:m1", RECEIPT, NOW + push_ring.RING_GAP_S))

    def test_neg_a_covered_alert_that_is_no_longer_open_never_rings(self):
        for close in (lambda service: service.seen("money:m1"),
                      lambda _service: attn_ledger.mark_over(self.path, "money:m1", NOW + 2)):
            with self.subTest(close=close):
                self.setUp()
                service = self.covered()
                self.assertIs(close(service), True)
                for later in (0, 1, 4000):
                    self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S + later)[1], [])
                self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL], set()))
                self.assertIs(self.ringer.book.reserve("money:m1"), True)

    def test_neg_a_covered_alert_does_not_ring_in_a_pass_that_is_refused(self):
        service = self.covered()
        with mock.patch.object(attn_run, "tick", lambda *_a, **_k: attn_run.Refusal("ledger")):
            self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S)[1], ["tick:ledger"])
        self.assertEqual((self.sender.urls(), service._ringing, service._waiting), ([MESSAGES_URL], None, {"money:m1"}))
        self.assertEqual((service._pass(NOW + push_ring.EXPIRE_S + 1)[1], self.sender.urls()), ([], [MESSAGES_URL] * 2))

    def test_neg_a_covered_alert_whose_ring_is_refused_waits_on(self):
        service = self.covered()
        self.secrets.clear()
        for later in (0, 1):
            self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S + later)[1], ["pushover:invalid_keys"])
        self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL], {"money:m1"}))
        self.secrets.update({push_ring.APP_TARGET: APP, push_ring.USER_TARGET: USER})
        self.assertEqual((service._pass(NOW + push_ring.EXPIRE_S + 2)[1], self.sender.urls()), ([], [MESSAGES_URL] * 2))

    def test_neg_a_covered_alert_whose_ring_fails_rings_once_after_the_gap(self):
        service = self.covered()
        self.sender.ring = OSError("down")
        self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S)[1], ["pushover:failed"])
        self.sender.ring = None
        self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S + 1)[1], ["pushover:pause"])
        self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL] * 2, {"money:m1"}))
        for later in (400, 4000):
            self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S + later)[1], [])
        self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL] * 3, set()))
        self.assertIs(self.ringer.book.reserve("money:m1"), False)  # it rang

    def test_neg_an_alert_that_is_reserved_does_not_ring(self):
        self.assertIs(self.ringer.book.reserve(A), True)
        self.urgent()
        got, problems = self.ringing()._pass(NOW)
        self.assertIn((A, "telegram", "sent"), self.sent(got))
        self.assertEqual((problems, self.sender.requests), ([], []))

    def test_neg_one_pass_tries_one_ring(self):
        self.sender.ring = OSError("down")
        self.urgent()
        self.urgent("money:m1")
        service = self.ringing()
        got, problems = service._pass(NOW)
        self.assertEqual(len([step for step in self.sent(got) if step[1:] == ("telegram", "sent")]), 2)
        self.assertEqual((problems, self.sender.urls()), (["pushover:failed"], [MESSAGES_URL]))
        self.assertEqual(service._waiting, {A, "money:m1"})  # both wait on: neither rang
        self.assertEqual((self.ringer.book.reserve(A), self.ringer.book.reserve("money:m1")), (True, True))

    def test_an_alert_without_a_step_in_this_pass_rings(self):
        self.urgent()
        got, _ = self.service(place="away", mode="live")._pass(NOW)  # an earlier run sent it
        self.assertIn((A, "telegram", "sent"), self.sent(got))
        service = self.ringing()
        got, problems = service._pass(NOW + 1)
        self.assertEqual((got.steps, problems, self.sender.urls(), service._ringing),
                         ((), [], [MESSAGES_URL], (A, RECEIPT, NOW + 1)))

    def test_neg_an_alert_he_saw_during_the_pass_does_not_ring(self):
        sent = self.answer["telegram"]
        self.answer["telegram"] = lambda _body: (attn_ledger.mark_seen(self.path, A, NOW), sent)[1]
        self.urgent()
        got, problems = self.ringing()._pass(NOW)
        self.assertIn((A, "telegram", "sent"), self.sent(got))
        self.assertEqual((self.ledger()[A].state, problems, self.sender.requests), ("seen", [], []))

    def test_neg_a_lost_claim_sends_nothing(self):
        class Lost(attn_service.RingBook):
            def claim(self, old, new):
                return False
        book = Lost()
        self.urgent()
        service = self.ringing(ringer=attn_service.Ringer(self.ringer.keys, self.sender, book))
        self.assertEqual((service._pass(NOW)[1], self.sender.requests), (["pushover:not_claimed"], []))
        self.assertIs(book.reserve(A), True)

    def test_neg_a_ledger_that_cannot_be_read_is_named(self):
        service = self.rung()
        Path(self.path).write_bytes(b"not json\n")
        got, problems = service._pass(NOW + 1)
        self.assertIsNone(got)
        self.assertEqual((problems[-1], self.sender.urls(), service._ringing), ("pushover:ledger", [MESSAGES_URL],
                                                                               (A, RECEIPT, NOW)))

    def test_neg_only_a_ringer_rings(self):
        for at, ringer in enumerate((None, True, "live", object(), self.sender)):
            with self.subTest(ringer=ringer):
                key = f"money:m{at}"
                self.urgent(key, at=NOW + at)
                service = self.ringing(ringer=ringer)
                got, problems = service._pass(NOW + at)
                self.assertIn((key, "telegram", "sent"), self.sent(got))
                self.assertEqual((service._ringer, problems, self.sender.requests), (None, [], []))

    # PUSHRING2FIX2: a tier A alert waits from the moment it is raised and leaves by one of four ends only

    def quiet(self):
        """A ringing service without the Telegram output: the phone ring is the only remote channel."""
        return self.ringing(outputs=self.outputs(send=None))

    def rang_before(self, service, at):
        """money:m0 rang at this time and was seen 30 s later; its stop went out."""
        self.urgent("money:m0", at=at)
        service._pass(at)
        self.assertEqual(service._ringing, ("money:m0", RECEIPT, at))
        attn_ledger.mark_seen(self.path, "money:m0", at + 30)
        service._pass(at + 30)
        self.assertIsNone(service._ringing)

    def refusals(self):
        """name -> (what breaks before A is raised at NOW, what mends it, the problem of the pass at NOW)."""
        def keys_gone(_service):
            self.secrets.clear()

        def keys_back(_service):
            self.secrets.update({push_ring.APP_TARGET: APP, push_ring.USER_TARGET: USER})

        def keys_unreadable(_service):
            self.secrets = mock.Mock(get=mock.Mock(side_effect=OSError("locked")))

        def keys_readable(_service):
            self.secrets = {push_ring.APP_TARGET: APP, push_ring.USER_TARGET: USER}

        def net(answer):
            return lambda _service: setattr(self.sender, "ring", answer)

        def stop_open(service):
            self.urgent("money:m0", at=NOW - 400)
            service._pass(NOW - 400)
            attn_ledger.mark_seen(self.path, "money:m0", NOW - 370)
            self.sender.stop = OSError("down")

        def other_first(_service):
            self.urgent("money:m0", at=NOW - 1)  # older than A and not passed yet: it is tried first and fails
            self.sender.ring = OSError("down")

        return {"too_soon": (lambda service: self.rang_before(service, NOW - 90), lambda _service: None,
                             "pushover:too_soon"),
                "keys_missing": (keys_gone, keys_back, "pushover:invalid_keys"),
                "keys_unreadable": (keys_unreadable, keys_readable, "pushover:invalid_keys"),
                "no_net": (net(OSError("down")), net(None), "pushover:failed"),
                "stop_open": (stop_open, lambda _service: setattr(self.sender, "stop", None), "pushover:stop_failed"),
                "other_tried": (other_first, net(None), "pushover:failed")}

    def refused(self, name, telegram):
        """A was raised at NOW and its first pass did not ring for it; what broke is mended again."""
        self.setUp()
        breaks, mends, problem = self.refusals()[name]
        service = self.ringing() if telegram else self.quiet()
        breaks(service)
        self.urgent()
        self.assertIn(problem, service._pass(NOW)[1])
        self.assertIn(A, service._waiting)
        self.assertNotEqual((service._ringing or (None,))[0], A)
        mends(service)
        return service

    def test_every_refusal_ends_in_exactly_one_ring(self):
        for name in self.refusals():
            for telegram in (True, False):
                with self.subTest(refusal=name, telegram=telegram):
                    service = self.refused(name, telegram)
                    rang = set()
                    for later in (60, 120, 180, 240, 300, 360, 4000, 9000, 20000):
                        service._pass(NOW + later)
                        rang.add(service._ringing)
                    self.assertEqual([ring[0] for ring in rang if ring and ring[0] == A], [A])
                    self.assertEqual(service._waiting, set())
                    self.assertIs(self.ringer.book.reserve(A), False)  # it rang: no other caller rings for it

    def test_neg_a_refused_alert_that_ends_otherwise_never_rings(self):
        ends = {"seen": lambda service: service.seen(A),
                "over": lambda _service: attn_ledger.mark_over(self.path, A, NOW + 1)}
        for name in ("keys_missing", "no_net", "too_soon"):
            for end, close in ends.items():
                for telegram in (True, False):
                    with self.subTest(refusal=name, end=end, telegram=telegram):
                        service = self.refused(name, telegram)
                        sent = len(self.sender.requests)
                        self.assertIs(close(service), True)
                        for later in (60, 300, 360, 4000):
                            service._pass(NOW + later)
                        self.assertEqual((len(self.sender.requests), service._ringing, service._waiting),
                                         (sent, None, set()))

    def test_neg_a_refused_alert_whose_time_limit_passed_never_rings(self):
        for telegram in (True, False):
            for late, rings in ((-1, 1), (0, 0), (5000, 0)):
                with self.subTest(telegram=telegram, late=late):
                    service = self.refused("keys_missing", telegram)
                    for later in (late, late + 60, late + 400):
                        service._pass(NOW + attn_service.RING_LIMIT_S + later)
                    self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL] * rings, set()))

    def test_neg_a_clock_set_back_does_not_end_the_wait(self):
        service = self.refused("keys_missing", False)
        self.secrets.clear()
        service._pass(NOW - 5 * attn_service.RING_LIMIT_S)
        self.assertEqual((self.sender.requests, service._waiting), ([], {A}))

    def test_two_alerts_at_once_and_the_first_ring_is_answered_on_the_phone(self):
        for telegram in (True, False):
            with self.subTest(telegram=telegram):
                self.setUp()
                service = self.ringing() if telegram else self.quiet()
                self.urgent()
                self.urgent("money:m1")
                self.assertEqual([word for word in service._pass(NOW)[1] if word.startswith("pushover")], [])
                self.assertEqual((service._ringing, service._waiting), ((A, RECEIPT, NOW), {"money:m1"}))
                for later in (60, 300, push_ring.EXPIRE_S - 1):  # the answer is not known here: A counts as ringing
                    service._pass(NOW + later)
                self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL], {"money:m1"}))
                for later in (0, 1, 60, 4000, 9000):
                    service._pass(NOW + push_ring.EXPIRE_S + later)
                self.assertEqual((self.sender.urls(), service._ringing, service._waiting),
                                 ([MESSAGES_URL] * 2, None, set()))

    def test_an_alert_rings_at_once_while_he_is_away_and_telegram_is_off(self):
        self.urgent()
        service = self.quiet()
        service._pass(NOW)
        self.assertEqual((self.sender.urls(), service._ringing, service._waiting), ([MESSAGES_URL], (A, RECEIPT, NOW),
                                                                                    set()))
        for later in (60, 400, 4000, 9000):
            service._pass(NOW + later)
        self.assertEqual(self.sender.urls(), [MESSAGES_URL])

    def test_neg_keys_that_raise_give_the_alert_back_and_it_waits(self):
        calls = []

        def keys():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("no keys")
            return self.ringer.keys()
        self.urgent()
        service = self.ringing(ringer=attn_service.Ringer(keys, self.sender, self.ringer.book),
                               outputs=self.outputs(send=None))
        self.assertEqual((service._pass(NOW)[1][-1], self.sender.requests, service._waiting),
                         ("pushover:internal", [], {A}))
        service._pass(NOW + 60)
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], (A, RECEIPT, NOW + 60)))

    def test_the_loop_passes_again_while_an_alert_waits(self):
        self.secrets.clear()
        self.urgent()
        service = self.begun(place="active", mode="live", ringer=self.ringer, outputs=self.outputs(send=None))
        self.assertEqual(self.asked(), GAP_S)
        self.assertIn("pushover:invalid_keys", service.problems)
        self.expire()
        self.assertEqual(self.asked(), RETRY_S)  # nothing else asks for a pass: the alert that waits does
        self.secrets.update({push_ring.APP_TARGET: APP, push_ring.USER_TARGET: USER})
        self.expire(NOW + RETRY_S)
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual(self.sender.urls(), [MESSAGES_URL])

    def test_neg_a_falsy_transport_is_not_replaced_by_the_real_one(self):  # HOSTPACK1, CDX-PUSHRING2FIX4 F1
        class Empty(Sender):
            def __len__(self):
                return 0
        sender, real = Empty(), mock.Mock(side_effect=AssertionError("the real transport"))
        self.assertFalse(sender)
        with mock.patch.object(push_ring, "https_transport", real):
            for given in (sender, False, 0):
                self.assertIs(attn_service.ringer(self.secrets.get, given).transport, given)
            self.assertIs(attn_service.ringer(self.secrets.get).transport, real)  # only None means the real one
            self.urgent()
            service = self.ringing(ringer=attn_service.ringer(lambda target: self.secrets.get(target), sender))
            self.assertEqual(service._pass(NOW)[1], [])
        self.assertEqual((sender.urls(), real.mock_calls), ([MESSAGES_URL], []))

    def seen_in_the_stop(self, *also):
        """money:m1 waits and A was seen: while the stop of A is on the net `also` happens."""
        service, plain = self.covered(), self.ringer.transport

        def slow(request, timeout):
            if request.full_url == CANCEL_URL:
                for act in also:
                    act(service)
            return plain(request, timeout)
        service._ringer = attn_service.Ringer(self.ringer.keys, slow, self.ringer.book)
        self.assertIs(service.seen(A), True)
        return service

    def test_neg_an_alert_seen_while_a_stop_is_on_the_net_does_not_ring(self):  # HOSTPACK1, CDX-PUSHRING2FIX4 F5
        service, saw = self.seen_in_the_stop(lambda service: saw.append(service.seen("money:m1"))), []
        for later in (0, 1, push_ring.RING_GAP_S):
            self.assertEqual(service._pass(NOW + push_ring.RING_GAP_S + later)[1], [])
        self.assertEqual((saw, self.sender.urls()), ([True], [MESSAGES_URL, CANCEL_URL]))
        self.assertEqual((service._ringing, service._waiting), (None, set()))
        self.assertIs(self.ringer.book.reserve("money:m1"), True)  # it was never claimed

    def test_neg_the_next_alert_rings_when_the_one_before_it_was_seen_in_the_stop(self):  # HOSTPACK1 F5
        service = self.seen_in_the_stop(lambda service: service.seen("money:m1"))
        self.urgent("money:m2", at=NOW + 2)
        at = NOW + push_ring.RING_GAP_S
        self.assertEqual((service._pass(at)[1], service._ringing), ([], ("money:m2", RECEIPT, at)))
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL, MESSAGES_URL])

    def test_neg_a_ledger_that_cannot_be_read_again_holds_the_ring(self):  # HOSTPACK1 F5
        service, at = self.seen_in_the_stop(lambda _service: patch.start()), NOW + push_ring.RING_GAP_S
        patch = mock.patch.object(attn_ledger, "load", return_value=attn_ledger.Refused("unreadable"))
        try:
            self.assertEqual(service._pass(at)[1], ["pushover:ledger"])
        finally:
            patch.stop()
        self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL, CANCEL_URL], {"money:m1"}))
        self.assertEqual((service._pass(at + 1)[1], service._ringing), ([], ("money:m1", RECEIPT, at + 1)))

    def test_the_oldest_alert_that_waits_rings_first(self):
        """money:z is older than A, yet it was raised into the ledger later and its name sorts after A."""
        self.urgent(A, at=NOW)
        self.urgent("money:z", at=NOW - 50)
        self.urgent("money:b", at=NOW - 20)
        service, rang = self.quiet(), []
        for later in (0, 1, push_ring.EXPIRE_S, 2 * push_ring.EXPIRE_S):
            service._pass(NOW + later)
            rang.append(service._ringing[0])
        self.assertEqual(rang, ["money:z", "money:z", "money:b", A])

    # PUSHRING2FIX3: failed tries alone never use up the rings of the day

    def phone(self, service, at):
        """The problems of the phone in a pass at this second after NOW."""
        return [word for word in service._pass(NOW + at)[1] if word.startswith("pushover:")]

    def each_gap(self, service, start, end):
        """A pass at every gap of [start, end): between two of them push_ring lets no try out."""
        return [(at, self.phone(service, at)) for at in range(start, end, push_ring.RING_GAP_S)]

    def failing(self, *times):
        """A service without Telegram whose tries for A at these seconds after NOW failed; the net is still down."""
        self.sender.ring = OSError("down")
        self.urgent()
        service = self.quiet()
        for at in times:
            self.assertEqual(self.phone(service, at), ["pushover:failed"])
        self.assertEqual(len(self.sender.requests), len(times))
        return service

    def test_after_an_outage_every_alert_rings_the_same_day(self):
        gap = push_ring.RING_GAP_S
        for minutes, tries, rings_at in ((5, 1, 300), (30, 3, 2100), (60, 4, 4500), (120, 5, 9300)):
            for telegram in (True, False):
                with self.subTest(minutes=minutes, telegram=telegram):
                    self.setUp()
                    self.sender.ring = OSError("down")
                    service, back = self.ringing() if telegram else self.quiet(), minutes * 60
                    self.urgent()
                    self.each_gap(service, 0, back)
                    self.assertEqual((len(self.sender.requests), service._waiting), (tries, {A}))
                    self.sender.ring, began = None, {}
                    for at in range(back, push_ring.DAY_S, gap):
                        if at == back + 600:
                            self.urgent("money:m1", at=NOW + at)
                        service._pass(NOW + at)
                        if service._ringing:
                            began.setdefault(service._ringing[0], service._ringing[2] - NOW)
                        if len(began) == 2:
                            break
                    self.assertEqual(began[A], rings_at)
                    self.assertLessEqual(began[A], back + back + gap)
                    self.assertEqual(began["money:m1"], max(rings_at + push_ring.EXPIRE_S, back + 600))
                    self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL] * (tries + 2), set()))

    def test_neg_a_day_of_failures_leaves_three_rings(self):
        service = self.failing()
        seen = self.each_gap(service, 0, push_ring.DAY_S)
        self.assertEqual([at for at, words in seen if words == ["pushover:failed"]],
                         [0, 300, 900, 2100, 4500, 9300, 18900, 38100, 76500])
        self.assertEqual({word for _, words in seen for word in words}, {"pushover:failed", "pushover:pause"})
        self.assertEqual({len(words) for _, words in seen}, {1})
        self.assertLessEqual(len(self.sender.requests), push_ring.RINGS_PER_DAY - 3)

    def test_an_alert_waits_for_the_day_limit_and_rings_then(self):
        book, times = self.ringer.book, tuple(NOW - 3600 * n for n in range(push_ring.RINGS_PER_DAY, 0, -1))
        self.assertIs(book.claim((), times), True)
        self.urgent()
        service = self.quiet()
        opens = push_ring.DAY_S - 12 * 3600  # the oldest ring of the day is a day old
        for at, words in self.each_gap(service, 0, opens):
            self.assertEqual(words, ["pushover:day_limit"], at)
        self.assertEqual((self.sender.requests, service._waiting), ([], {A}))
        service._pass(NOW + opens)
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], (A, RECEIPT, NOW + opens)))

    def test_an_accepted_ring_sets_the_pause_back(self):
        service = self.failing(0, 300, 900)
        self.sender.ring = None
        service._pass(NOW + 2100)
        self.assertEqual(service._ringing, (A, RECEIPT, NOW + 2100))
        self.assertIs(service.seen(A), True)
        self.sender.ring = OSError("down")
        self.urgent("money:m1", at=NOW + 2200)
        words = dict(self.each_gap(service, 2400, 3400))
        self.assertEqual([at for at, got in words.items() if got == ["pushover:failed"]], [2400, 2700, 3300])

    def test_neg_the_pause_holds_every_alert(self):
        service = self.failing(0, 300)
        self.sender.ring = None
        self.assertIs(service.seen(A), True)
        self.urgent("money:m1", at=NOW + 310)
        self.urgent("money:m2", at=NOW + 311)
        for later in (320, 600, 899):  # named once in a pass, though two alerts wait
            self.assertEqual(self.phone(service, later), ["pushover:pause"])
            self.assertEqual(service._waiting, {"money:m1", "money:m2"})
        self.assertEqual(len(self.sender.requests), 2)
        service._pass(NOW + 900)
        self.assertEqual(service._ringing, ("money:m1", RECEIPT, NOW + 900))

    def test_neg_a_refused_try_leaves_the_pause_as_it_is(self):
        service = self.failing(0, 300)
        secrets, self.secrets = self.secrets, {}
        for later in (900, 960):  # over, and a refusal begins no new one
            self.assertEqual(self.phone(service, later), ["pushover:invalid_keys"])
        self.secrets = secrets
        self.assertEqual(self.phone(service, 1020), ["pushover:failed"])
        self.sender.ring = None
        self.assertEqual(self.phone(service, 1020 + 1199), ["pushover:pause"])  # the third in a row: 4 gaps
        self.assertEqual(self.phone(service, 1020 + 1200), [])
        self.assertEqual(service._ringing, (A, RECEIPT, NOW + 2220))

    def test_neg_a_clock_set_back_ends_the_pause(self):
        tries = (0, 300, 900, 2100)  # the next one would be at 4500
        for back, rings_at in ((1500, 2400), (-push_ring.DAY_S - 1, -push_ring.DAY_S - 1)):
            with self.subTest(back=back):
                self.setUp()
                service = self.failing(*tries)
                self.sender.ring = None
                self.assertEqual(self.phone(service, 2160), ["pushover:pause"])
                for at in range(back, rings_at, RETRY_S):
                    # PUSHRING2FIX4: only the try after now is dropped; 0, 300 and 900 pause until 2100, and from
                    # there push_ring's own gap rule holds it
                    word = "pushover:pause" if at < 2100 else "pushover:too_soon"
                    self.assertEqual(self.phone(service, at), [word], at)
                self.assertEqual(self.phone(service, rings_at), [])
                self.assertEqual(service._ringing, (A, RECEIPT, NOW + rings_at))

    # PUSHRING2FIX4: a failed try counts for one day only

    def test_a_failure_a_day_does_not_delay_a_new_alert(self):
        day, gap = push_ring.DAY_S, push_ring.RING_GAP_S
        self.sender.ring = OSError("down")
        service = self.quiet()
        for n in range(9):
            self.urgent(f"money:d{n}", at=NOW + n * day)
            self.assertEqual(self.phone(service, n * day), ["pushover:failed"], n)
            self.assertIs(service.seen(f"money:d{n}"), True)
        self.urgent("money:new", at=NOW + 9 * day)
        self.assertEqual(self.phone(service, 9 * day), ["pushover:failed"])
        self.sender.ring = None
        self.assertEqual(self.phone(service, 9 * day + gap - 1), ["pushover:pause"])
        self.assertEqual(self.phone(service, 9 * day + gap), [])  # one gap later, not 512 of them
        self.assertEqual(service._ringing, ("money:new", RECEIPT, NOW + 9 * day + gap))
        self.assertEqual(len(self.sender.requests), 11)

    def test_an_old_outage_does_not_delay_a_glitch(self):
        gap, later = push_ring.RING_GAP_S, 30 * push_ring.DAY_S
        service = self.failing(0, 300, 900, 2100, 4500, 9300, 18900, 38100, 76500)  # nine failures in one outage
        self.urgent("money:new", at=NOW + later)
        self.assertEqual(self.phone(service, later), ["pushover:failed"])  # the glitch; A is too old to ring by now
        self.sender.ring = None
        self.assertEqual(self.phone(service, later + gap - 1), ["pushover:pause"])
        self.assertEqual(self.phone(service, later + gap), [])
        self.assertEqual(service._ringing, ("money:new", RECEIPT, NOW + later + gap))
        self.assertEqual((len(self.sender.requests), service._waiting), (11, set()))

    def test_neg_a_failure_counts_until_it_is_a_day_old(self):
        day = push_ring.DAY_S
        service = self.failing(0)
        self.assertIs(service.seen(A), True)
        self.urgent("money:new", at=NOW + day - 400)
        self.assertEqual(self.phone(service, day - 400), ["pushover:failed"])
        self.sender.ring = None
        for at in (day - 100, day - 1):  # two failures of this day: two gaps, though one gap is over
            self.assertEqual(self.phone(service, at), ["pushover:pause"], at)
        self.assertEqual(self.phone(service, day), [])  # the first one is a day old: one gap, and that is over
        self.assertEqual(service._ringing, ("money:new", RECEIPT, NOW + day))

    def test_neg_no_more_than_twelve_failures_are_kept(self):
        service = self.failing(0)
        service._failed = tuple(NOW + at for at in range(1, 21))
        self.assertEqual(self.phone(service, 30), ["pushover:pause"])
        self.assertEqual(service._failed, tuple(NOW + at for at in range(9, 21)))
        self.sender.ring = None
        self.assertEqual(self.phone(service, 20 + push_ring.RING_GAP_S * 2 ** 11 // 100), ["pushover:pause"])
        self.assertEqual(len(self.sender.requests), 1)

    def test_after_a_restart_an_open_alert_rings_once_more(self):
        """The accepted limit: what rang is in memory only. One ring too many, never one too few."""
        self.rung()
        self.ringer = attn_service.ringer(lambda target: self.secrets.get(target), self.sender)
        service = self.quiet()
        for later in (60, 600, 4000, 9000):
            service._pass(NOW + later)
        self.assertEqual((self.sender.urls(), service._waiting), ([MESSAGES_URL] * 2, set()))

    def test_tier_a_rings_and_goes_to_telegram(self):
        for place in ("away", "active"):
            with self.subTest(place=place):
                self.setUp()
                self.urgent()
                service = self.ringing(place=place)
                got, problems = service._pass(NOW)
                self.assertIn((A, "telegram", "sent"), self.sent(got))
                self.assertEqual((got.mode, problems, self.calls[-1], len(self.bodies)), ("live", [], "telegram", 1))
                self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], (A, RECEIPT, NOW)))
                body = self.sender.requests[0].data.decode("ascii")
                self.assertEqual(urllib.parse.parse_qsl(body), [
                    ("token", APP), ("user", USER), ("message", push_ring.TEXT), ("priority", "2"),
                    ("retry", str(push_ring.RETRY_S)), ("expire", str(push_ring.EXPIRE_S))])
                for part in ("data_loss_risk", "disk1"):  # no detail of the alert is handed to it
                    self.assertNotIn(part, body)
                for later in (1, 60, 400):  # one ring for one alert, whatever the ladder does next
                    self.assertEqual(service._pass(NOW + later)[1], [])
                self.assertEqual(self.sender.urls(), [MESSAGES_URL])


def real_later(seconds):
    """The time that no clock change moves stands still, this many seconds from now."""
    at = time.monotonic() + seconds
    return mock.patch.object(attn_service, "time", SimpleNamespace(monotonic=lambda: at))


class RingStopTest(RingWorld):
    def test_neg_an_open_alert_keeps_ringing(self):
        service = self.rung()
        for later in (1, 60, push_ring.EXPIRE_S - 1):
            self.assertEqual(service._pass(NOW + later)[1], [])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], (A, RECEIPT, NOW)))

    def test_seen_stops_the_ring(self):
        service = self.rung()
        self.assertIs(service.seen(A), True)
        self.assertEqual(service._pass(NOW + 5)[1], [])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL, CANCEL_URL], None))
        self.assertEqual(urllib.parse.parse_qsl(self.sender.requests[1].data.decode("ascii")), [("token", APP)])
        self.assertEqual((service._pass(NOW + 6)[1], len(self.sender.requests)), ([], 2))

    def test_the_end_of_the_alert_stops_the_ring(self):
        service = self.rung()
        self.assertIs(attn_ledger.mark_over(self.path, A, NOW + 1), True)
        self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S - 1)[1], [])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL, CANCEL_URL], None))

    def test_neg_a_ring_that_ended_by_itself_is_not_stopped(self):
        # PK5ATTN1: a clock set back is no end of the ring, so there the stop goes out
        for later, urls in ((push_ring.EXPIRE_S, [MESSAGES_URL]), (-1, [MESSAGES_URL, CANCEL_URL])):
            with self.subTest(later=later):
                self.setUp()
                service = self.rung()
                self.assertIs(service.seen(A), True)
                with real_later(max(later, 0)):
                    service._pass(NOW + later)
                self.assertEqual((self.sender.urls(), service._ringing), (urls, None))

    def test_clock_set_back_does_not_drop_the_receipt(self):
        for back in (1, 3600, 10 * push_ring.DAY_S):
            with self.subTest(back=back):
                self.setUp()
                service = self.rung()
                service._pass(NOW - back)  # the ring still runs on the phone
                self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], (A, RECEIPT, NOW - back)))
                self.assertIs(service.seen(A), True)
                service._pass(NOW - back + 5)
                self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL, CANCEL_URL], None))

    def test_neg_a_clock_set_back_holds_the_next_alert_for_one_ring_only(self):
        service = self.rung()
        self.urgent("money:m1", at=NOW - 200)
        service._pass(NOW - 100)
        last = NOW - 100 + push_ring.EXPIRE_S - 1
        service._pass(last)
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], (A, RECEIPT, NOW - 100)))
        service._pass(last + 1)  # not only EXPIRE_S after the old, later time
        self.assertEqual((self.sender.urls(), service._ringing),
                         ([MESSAGES_URL] * 2, ("money:m1", RECEIPT, last + 1)))

    def test_neg_a_failed_stop_is_tried_again(self):
        service = self.rung()
        self.sender.stop = OSError("down")
        self.assertIs(service.seen(A), True)
        self.assertEqual((service._pass(NOW + 1)[1], service._ringing), (["pushover:stop_failed"], (A, RECEIPT, NOW)))
        self.sender.stop = None
        self.assertEqual((service._pass(NOW + 2)[1], service._ringing), ([], None))
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL, CANCEL_URL])

    def test_neg_a_stop_without_keys_is_tried_again(self):
        service = self.rung()
        self.secrets.clear()
        self.assertIs(service.seen(A), True)
        for later in (1, 2):
            self.assertEqual((service._pass(NOW + later)[1], service._ringing),
                             (["pushover:stop_invalid_keys"], (A, RECEIPT, NOW)))
        self.assertEqual(self.sender.urls(), [MESSAGES_URL])
        self.secrets.update({push_ring.APP_TARGET: APP, push_ring.USER_TARGET: USER})
        self.assertEqual((service._pass(NOW + 3)[1], service._ringing), ([], None))
        self.assertEqual((service._pass(NOW + 4)[1], self.sender.urls()), ([], [MESSAGES_URL, CANCEL_URL]))

    def test_neg_a_stop_that_meets_429_is_tried_again(self):
        service = self.rung()
        self.assertIs(service.seen(A), True)
        self.sender.stop = http_error(429)
        self.assertEqual((service._pass(NOW + 1)[1], service._ringing),
                         (["pushover:stop_client_error"], (A, RECEIPT, NOW)))
        self.sender.stop = None
        self.assertEqual((service._pass(NOW + 2)[1], service._ringing), ([], None))
        self.assertEqual((service._pass(NOW + 3)[1], self.sender.urls()), ([], [MESSAGES_URL, CANCEL_URL, CANCEL_URL]))

    def test_neg_a_stop_that_keeps_meeting_429_ends_with_the_ring(self):
        service = self.rung()
        self.assertIs(service.seen(A), True)
        self.sender.stop = http_error(429)
        self.assertEqual(service._pass(NOW + 1)[1], ["pushover:stop_client_error"])
        with real_later(push_ring.EXPIRE_S):
            self.assertEqual((service._pass(NOW + push_ring.EXPIRE_S)[1], service._ringing), ([], None))
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])

    def test_neg_a_stop_refused_for_good_is_named_once_and_dropped(self):
        for status, reason in ((400, "client_error"), (404, "client_error"), (302, "redirect")):
            with self.subTest(status=status):
                self.setUp()
                service = self.rung()
                self.assertIs(service.seen(A), True)
                self.sender.stop = http_error(status)
                self.assertEqual((service._pass(NOW + 1)[1], service._ringing), ([f"pushover:stop_{reason}"], None))
                self.assertEqual((service._pass(NOW + 2)[1], self.sender.urls()), ([], [MESSAGES_URL, CANCEL_URL]))

    def test_neg_a_stop_with_a_receipt_that_cannot_be_one_is_dropped(self):
        service = self.rung()
        service._ringing = (A, "not a receipt", NOW)
        self.assertIs(service.seen(A), True)
        self.assertEqual((service._pass(NOW + 1)[1], service._ringing), (["pushover:stop_invalid_receipt"], None))
        self.assertEqual((service._pass(NOW + 2)[1], self.sender.urls()), ([], [MESSAGES_URL]))

    def test_a_pass_that_is_refused_still_stops_the_ring(self):
        service = self.rung()
        self.assertIs(service.seen(A), True)
        with mock.patch.object(attn_run, "tick", lambda *_a, **_k: attn_run.Refusal("ledger")):
            got, problems = service._pass(NOW + 1)
        self.assertEqual((got, problems, self.sender.urls()), (None, ["tick:ledger"], [MESSAGES_URL, CANCEL_URL]))

    def test_the_loop_names_a_failed_ring_once_and_seen_wakes_it(self):
        self.urgent()
        service = self.ringing()
        self.assertIs(service.start(), True)
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual(self.sender.urls(), [MESSAGES_URL])
        self.sender.stop = OSError("down")
        self.expire()  # the hold after the pass is over
        self.asked()
        self.assertIs(service.seen(A), True)  # "Gördüm": the loop passes again and stops the repeats
        self.assertEqual(self.asked(), GAP_S)
        self.assertEqual((self.sender.urls(), service.problems), ([MESSAGES_URL, CANCEL_URL], ("pushover:stop_failed",)))
        service.close()

    def after(self, seconds):
        """What the wait the loop has just begun asks for this many seconds later (whole slices = no wake time)."""
        self.asked()
        self.expire(self.now + seconds)
        return self.asked()

    def test_the_loop_passes_again_while_a_stop_is_owed(self):  # HOSTPACK1, CDX-PUSHRING2FIX4 F8
        for down in (OSError("down"), http_error(429)):
            with self.subTest(down=type(down).__name__):
                self.setUp()
                self.urgent()
                service = self.ringing(outputs=self.outputs(send=None))
                self.assertIs(service.start(), True)
                self.assertEqual(self.asked(), GAP_S)
                self.sender.stop = down
                self.expire()
                self.asked()
                self.assertIs(service.seen(A), True)  # the only alert there is
                self.assertEqual(self.asked(), GAP_S)
                self.expire()
                self.assertEqual(self.after(40), RETRY_S - 40)  # nothing waits for a ring: the owed stop asks
                self.sender.stop = None
                self.expire(self.now + RETRY_S - 40)
                self.assertEqual(self.asked(), GAP_S)
                self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL, CANCEL_URL, CANCEL_URL], None))
                self.expire()
                self.assertEqual(self.after(40), attn_service.SLICE_S)  # stopped: no more passes for it
                service.close()


class Drip(Answer):
    """An answer that comes byte by byte, each one in time for the socket, and has no end until the test frees it."""

    def __init__(self, free):
        super().__init__()
        self.free, self.over = free, threading.Event()

    def read(self, size):
        for _ in range(GUARD_S * 100):
            if self.free.wait(0.01):
                break
        return super().read(size)

    def close(self):
        super().close()
        self.over.set()


class RingLimitTest(RingWorld):
    """PK5ATTN1: a push call has one total limit, from the connect to the last byte. The limit is small here and what
    is slow ends only when the test frees it, so no assert depends on how fast the machine is."""

    def setUp(self):
        super().setUp()
        self.free = threading.Event()
        self.addCleanup(self.free.set)

    def limit(self):
        # the service sees no time go by: a worker that a busy machine starts late still makes its call
        frozen = real_later(0)
        frozen.start()
        self.addCleanup(frozen.stop)
        return mock.patch.object(attn_service, "RING_CALL_S", 0.05)

    def test_slow_drip_answer_ends_at_the_total_limit(self):
        drip = Drip(self.free)
        self.urgent()
        service = self.ringing(ringer=attn_service.ringer(self.secrets.get, lambda request, timeout: drip))
        with self.limit():
            got, problems = service._pass(NOW)
        self.assertEqual((problems, service._ringing, drip.closed), (["pushover:failed"], None, 0))
        self.assertIn((A, "telegram", "sent"), self.sent(got))
        self.assertEqual(service._waiting, {A})  # a failed try like any other: it waits on
        self.free.set()
        self.assertTrue(drip.over.wait(GUARD_S))  # the late answer is closed by the worker and changes nothing
        self.assertEqual((drip.closed, service._ringing), (1, None))

    def test_neg_a_slow_connect_or_stop_ends_at_the_total_limit(self):
        def slow(request, timeout):
            self.free.wait(GUARD_S)
            return Answer()
        self.urgent()
        service = self.ringing(ringer=attn_service.ringer(self.secrets.get, slow))
        with self.limit():
            with self.assertRaises(TimeoutError):  # what push_ring calls "timeout"
                attn_service._in_time(slow)(object(), 10)
            self.assertEqual(service._pass(NOW)[1], ["pushover:failed"])
        self.setUp()
        service = self.rung()
        self.assertIs(service.seen(A), True)
        object.__setattr__(self.ringer, "transport", slow)
        with self.limit():
            self.assertEqual(service._pass(NOW + 5)[1], ["pushover:stop_failed"])
        self.assertEqual(service._ringing, (A, RECEIPT, NOW))  # the stop is owed: the next pass tries it again
        object.__setattr__(self.ringer, "transport", self.sender)
        self.assertEqual((service._pass(NOW + 6)[1], service._ringing), ([], None))

    def test_neg_the_worker_hands_every_answer_on_as_it_was(self):
        request, seen = object(), []
        call = attn_service._in_time(lambda *given: seen.append(given) or answer)
        for answer, status, asked in (
                (Answer(), 200, [push_ring.MAX_ANSWER_BYTES + 1]), (Answer(status=503), 503, []),
                (Answer(status=None), None, []), (Answer(status="200"), "200", [])):
            with self.subTest(status=status):
                got = call(request, 10)
                self.assertEqual((got.status, answer.asked, answer.closed), (status, asked, 1))
                self.assertEqual(got.read(5), answer.body if asked else b"")
                got.close()
        self.assertEqual(seen, [(request, 10)] * 4)
        refusal = http_error(429)
        got = attn_service._in_time(mock.Mock(side_effect=refusal))(request, 10)
        self.assertEqual((got.status, refusal.closed), (429, True))
        for err in (OSError("down"), TimeoutError(), SystemExit(3)):
            with self.subTest(err=err), self.assertRaises(type(err)) as caught:
                attn_service._in_time(mock.Mock(side_effect=err))(request, 10)
            self.assertIs(caught.exception, err)

    def test_neg_a_close_that_raises_keeps_the_answer(self):
        class Bad(Answer):
            def close(self):
                raise OSError("close")
        self.assertEqual(attn_service._in_time(lambda *given: Bad())(object(), 10).status, 200)
        bad = Bad()
        bad.read = mock.Mock(side_effect=TimeoutError("read"))
        with self.assertRaisesRegex(TimeoutError, "read"):  # nor does it hide what really went wrong
            attn_service._in_time(lambda *given: bad)(object(), 10)

    def test_neg_no_thread_is_a_failed_try(self):
        self.urgent()
        with mock.patch.object(attn_service.threading.Thread, "start", side_effect=RuntimeError("no thread")):
            self.assertEqual(self.ringing()._pass(NOW)[1], ["pushover:failed"])
        self.assertEqual(self.sender.requests, [])

    def test_neg_a_transport_that_cannot_be_called_is_refused_before_the_claim(self):
        for wire in (5, "", (), False):
            with self.subTest(wire=wire):
                self.setUp()
                self.urgent()
                ringer = attn_service.ringer(self.secrets.get, wire)
                self.assertEqual(self.ringing(ringer=ringer)._pass(NOW)[1], ["pushover:invalid_transport"])
                self.assertEqual(ringer.book.state, ())


class RingClockTest(RingWorld):
    """PK6ATTN1: a ring that ended only by the count of a wrong clock is stopped all the same."""

    def setUp(self):
        super().setUp()
        self.real = 1000.0  # the time that no clock change moves
        patch = mock.patch.object(attn_service, "time", SimpleNamespace(monotonic=lambda: self.real))
        patch.start()
        self.addCleanup(patch.stop)

    def jumped(self, *passes):
        """A ring of A that these passes ended by their clock while the phone still rings."""
        service = self.rung()
        for at in passes:
            self.assertEqual(service._pass(at)[1], [])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], None))
        return service

    def test_neg_a_late_ring_of_an_open_alert_is_not_stopped(self):
        service = self.jumped(NOW - 3600, NOW + 5)
        self.assertEqual((service._pass(NOW + 6)[1], self.sender.urls()), ([], [MESSAGES_URL]))

    def test_neg_a_ring_that_ended_by_a_right_clock_is_never_stopped(self):
        service = self.rung()
        self.real += push_ring.EXPIRE_S
        self.assertEqual((service._pass(NOW + push_ring.EXPIRE_S)[1], service._ringing, service._late), ([], None, {}))
        self.assertIs(service.seen(A), True)
        for later in (0, 1, 60):
            self.assertEqual(service._pass(NOW + push_ring.EXPIRE_S + later)[1], [])
        self.assertEqual(self.sender.urls(), [MESSAGES_URL])

    def test_neg_a_late_ring_is_over_after_its_real_time(self):
        for more, urls in ((push_ring.EXPIRE_S - 1, [MESSAGES_URL, CANCEL_URL]), (push_ring.EXPIRE_S, [MESSAGES_URL])):
            with self.subTest(more=more):
                self.setUp()
                service = self.jumped(NOW - 3600, NOW + 5)
                self.assertIs(service.seen(A), True)
                self.real += more
                service._pass(NOW + 6)
                self.assertEqual((self.sender.urls(), service._late, service._stop_owed), (urls, {}, False))

    def test_neg_a_failed_late_stop_is_owed_and_tried_again(self):
        for down, problem in ((OSError("down"), "pushover:stop_failed"),
                              (http_error(429), "pushover:stop_client_error")):
            with self.subTest(problem=problem):
                self.setUp()
                service = self.jumped(NOW - 3600, NOW + 5)
                self.assertIs(service.seen(A), True)
                self.sender.stop = down
                self.assertEqual((service._pass(NOW + 6)[1], service._stop_owed), ([problem], True))
                self.sender.stop = None
                self.assertEqual((service._pass(NOW + 7)[1], service._stop_owed), ([], False))
                self.assertEqual((service._pass(NOW + 8)[1], self.sender.urls()),
                                 ([], [MESSAGES_URL, CANCEL_URL, CANCEL_URL]))

    def test_neg_a_late_stop_refused_for_good_is_named_once_and_dropped(self):
        service = self.jumped(NOW - 3600, NOW + 5)
        self.assertIs(service.seen(A), True)
        self.sender.stop = http_error(404)
        self.assertEqual((service._pass(NOW + 6)[1], service._stop_owed), (["pushover:stop_client_error"], False))
        self.assertEqual((service._pass(NOW + 7)[1], self.sender.urls()), ([], [MESSAGES_URL, CANCEL_URL]))

    def test_clock_back_then_forward_still_sends_the_stop(self):
        for back in (push_ring.EXPIRE_S, 3600, 10 * push_ring.DAY_S):
            with self.subTest(back=back):
                self.setUp()
                service = self.jumped(NOW - back, NOW + 5)
                self.assertIs(service.seen(A), True)
                for later in (6, 7):  # once, and not again
                    self.assertEqual(service._pass(NOW + later)[1], [])
                    self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])

    def test_seen_before_the_clock_goes_forward_again_sends_the_stop(self):
        service = self.rung()
        service._pass(NOW - 3600)
        self.assertIs(service.seen(A), True)
        self.assertEqual((service._pass(NOW + 5)[1], service._ringing), ([], None))  # the pass that ends the count
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])

    def test_clock_forward_then_back_sends_the_stop(self):
        service = self.jumped(NOW + push_ring.DAY_S)
        self.assertIs(service.seen(A), True)
        for later in (5, 6):
            self.assertEqual(service._pass(NOW + later)[1], [])
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])

    def test_clock_that_only_jumps_forward_sends_the_stop(self):
        for jump in (push_ring.EXPIRE_S, 3000, push_ring.DAY_S):
            with self.subTest(jump=jump):
                self.setUp()
                self.real += 5
                service = self.jumped(NOW + jump)
                self.assertIs(service.seen(A), True)
                for later in (1, 2):  # once, and not again
                    self.assertEqual(service._pass(NOW + jump + later)[1], [])
                    self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])

    def test_seen_before_the_clock_jumps_forward_sends_the_stop(self):
        service = self.rung()
        self.assertIs(service.seen(A), True)
        self.assertEqual((service._pass(NOW + 3000)[1], service._ringing, service._late), ([], None, {}))
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])

    def test_a_small_step_back_after_the_start_sends_the_stop(self):
        service = self.rung()
        for at in (NOW + 100, NOW + 50, NOW + 3000):  # the step back stays after the begin: nothing notices it
            self.assertEqual(service._pass(at)[1], [])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL], None))
        self.assertIs(service.seen(A), True)
        self.assertEqual(service._pass(NOW + 3001)[1], [])
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])

    def test_neg_the_stop_of_a_late_ring_leaves_the_next_ring_alone(self):
        service = self.rung()
        self.urgent("money:m1", at=NOW + 1)
        self.assertEqual(service._pass(NOW + 3000)[1], [])  # the phone counts as free: the next one rings
        runs = ("money:m1", RECEIPT, NOW + 3000)
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL] * 2, runs))
        self.assertIs(service.seen(A), True)
        self.assertEqual(service._pass(NOW + 3001)[1], [])
        self.assertEqual((self.sender.urls(), service._ringing), ([MESSAGES_URL] * 2 + [CANCEL_URL], runs))

    def test_a_clock_known_to_be_wrong_stays_known(self):
        service = self.jumped(NOW + push_ring.DAY_S, NOW + 5, NOW + 2 * push_ring.DAY_S)  # seen only after all of it
        self.assertIs(service.seen(A), True)
        self.assertEqual(service._pass(NOW + 2 * push_ring.DAY_S + 1)[1], [])
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])


class RingAnswerTest(RingWorld):
    """PK6ATTN1: what counts as an answer of the service, and from when its time counts."""

    class Wire:
        """A socket that holds one whole answer."""

        def __init__(self, raw):
            self.raw = raw

        def makefile(self, _mode):
            return io.BytesIO(self.raw)

    def http(self, body, length):
        """The answer as http.client reads it from the net."""
        head = f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n"
        response = http.client.HTTPResponse(self.Wire(head.encode("ascii") + body))
        response.begin()
        return response

    def stopped_by(self, answer):
        """Problems of the pass that has to stop the ring and gets this answer, and is the stop still owed."""
        service = self.rung()
        self.assertIs(service.seen(A), True)
        object.__setattr__(self.ringer, "transport", lambda request, timeout: answer())
        problems = service._pass(NOW + 5)[1]
        owed = service._ringing is not None
        object.__setattr__(self.ringer, "transport", self.sender)
        self.assertEqual((service._pass(NOW + 6)[1], service._ringing), ([], None))
        self.assertEqual(self.sender.urls(), [MESSAGES_URL] + [CANCEL_URL] * owed)
        return problems, owed

    def test_neg_a_short_body_is_refused(self):
        body = Answer().body
        for short in (b"", body[:-1], body):  # the last is whole json, and still not all that was promised
            with self.subTest(short=short):
                self.setUp()
                with self.assertRaisesRegex(ConnectionError, "short body"):
                    attn_service._in_time(lambda *_: self.http(short, len(body) + 1))(object(), 10)
                self.assertEqual(self.stopped_by(lambda: self.http(short, len(body) + 1)),
                                 (["pushover:stop_failed"], True))

    def test_neg_a_whole_or_too_long_body_is_handed_on(self):
        body, cap = Answer().body, push_ring.MAX_ANSWER_BYTES
        self.assertEqual(attn_service._in_time(lambda *_: self.http(body, len(body)))(object(), 10).read(cap), body)
        self.assertEqual(self.stopped_by(lambda: self.http(body, len(body))), ([], False))
        long = b"x" * (cap + 9)  # cut by our own cap, not by the net: push_ring calls it too large
        got = attn_service._in_time(lambda *_: self.http(long, len(long)))(object(), 10)
        self.assertEqual(len(got.read(cap + 1)), cap + 1)

    def test_neg_an_answer_without_a_known_length_is_handed_on(self):
        for length in (None, True, "5", 0, -1, 2.5):
            with self.subTest(length=length):
                answer = Answer()
                answer.length = length
                self.assertEqual(attn_service._in_time(lambda *_: answer)(object(), 10).read(999), answer.body)

    def test_neg_an_http_error_from_the_read_is_a_transport_failure(self):
        for status in (400, 404, 429):
            with self.subTest(status=status):
                self.setUp()
                broken = Answer()
                broken.read = mock.Mock(side_effect=http_error(status))
                with self.assertRaises(ConnectionError):
                    attn_service._in_time(lambda *_: broken)(object(), 10)
                self.assertEqual(self.stopped_by(lambda: broken), (["pushover:stop_failed"], True))

    def test_slow_start_counts_in_the_total_limit(self):
        limit = attn_service.RING_CALL_S
        for slow, left in ((0, limit), (limit / 4, limit * 3 / 4), (limit, 0), (limit + 9, 0)):
            with self.subTest(slow=slow):
                clock, waits, sent = [50.0], [], []

                class Slow:  # its start takes that long, then the worker is done at once
                    def __init__(self, target, **_):
                        self.target = target

                    def start(self):
                        clock[0] += slow
                        self.target()

                class Done(threading.Event):
                    def wait(self, timeout=None):
                        waits.append(timeout)
                        return super().wait(timeout)

                with mock.patch.object(attn_service, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
                        mock.patch.object(attn_service, "threading", SimpleNamespace(Thread=Slow, Event=Done)):
                    call = attn_service._in_time(lambda *_: sent.append(1) or Answer())
                    if left:
                        self.assertEqual(call(object(), 10).status, 200)
                    else:
                        self.assertRaises(TimeoutError, call, object(), 10)
                # the limit is used up: no request goes out, since nobody would keep its receipt
                self.assertEqual((waits, sent), ([left], [1] if left else []))


class RingRaceTest(RingWorld):
    """CK10: both windows and the phone reach one service; two callers never get one alert or one ring twice."""

    def race(self, calls):
        start, got = threading.Barrier(len(calls)), queue.Queue()

        def run(call):
            try:
                start.wait(GUARD_S)
                got.put((call(), None))
            except BaseException as err:  # a failed assert too: raised again in the thread of the test
                got.put((None, err))
        threads = [threading.Thread(target=run, args=(call,), daemon=True) for call in calls]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(GUARD_S)
        answers = [got.get(timeout=GUARD_S) for _ in calls]
        for _, err in answers:
            if err is not None:
                raise err
        return [answer for answer, _ in answers]

    def test_neg_one_of_many_callers_gets_the_alert_and_the_next_ring(self):
        book = attn_service.RingBook()
        self.assertEqual(sorted(self.race([lambda: book.reserve(A)] * 16)), [False] * 15 + [True])
        claims = [lambda at=at: book.claim((), (NOW + at,)) for at in range(16)]
        self.assertEqual(sorted(self.race(claims)), [False] * 15 + [True])
        self.assertEqual(len(book.state), 1)
        book.release(A)
        self.assertIs(book.reserve(A), True)

    def test_neg_two_services_on_one_ledger_ring_once(self):
        self.urgent()
        both = [self.ringing(), self.ringing()]
        answers = self.race([lambda service=service: service._pass(NOW) for service in both])
        for _, problems in answers:  # the ledger lets one pass in at a time: the other may be told busy
            self.assertIn(problems, ([], ["tick:busy"]))
        self.assertEqual((self.sender.urls(), self.calls), ([MESSAGES_URL], ["telegram"]))

    def test_thread_assert_is_not_swallowed(self):
        for err in (AssertionError("in the thread"), RuntimeError("in the thread")):
            with self.subTest(err=err), self.assertRaises(type(err)) as caught:
                self.race([lambda: 1, mock.Mock(side_effect=err)])
            self.assertIs(caught.exception, err)
