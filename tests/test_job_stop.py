import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

from jarvis import job_registry as jr
from jarvis import job_stop as js
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]


def job(id, parent=None, kind="speech", stoppable=True):
    return jr.make_job(id, kind, "t", "running", parent, stoppable, 1, None)


class FakeStore:
    def __init__(self, fail=None, marks=()):
        self.fail = fail
        self.marks = list(marks)

    def append(self, root_id):
        if self.fail == "raise":
            raise OSError("disk")
        if self.fail == "refuse":
            return jr.Refused("io")
        self.marks.append(root_id)
        return None

    def load(self):
        return set(self.marks)


class Bomb:
    """Raises from every attribute lookup, call, comparison, hash and truth test."""

    def __getattr__(self, name):
        raise RuntimeError(name)

    def __call__(self, *a):
        raise RuntimeError("call")

    def __eq__(self, other):
        raise RuntimeError("eq")

    def __hash__(self):
        raise RuntimeError("hash")

    def __bool__(self):
        raise RuntimeError("bool")


class Clock:
    """Injected clock: each read moves time by step."""

    def __init__(self, step=0.0):
        self.t, self.step = 0.0, step

    def __call__(self):
        self.t += self.step
        return self.t


def engine(store=None, step=0.0, limit=5.0, stoppers=None):
    eng = js.make_engine(store or FakeStore(), limit=limit, clock=Clock(step))
    for kind, fn in (stoppers if stoppers is not None else {"speech": lambda j: js.CONFIRMED}).items():
        assert eng.register(kind, fn) is None
    return eng


class InputContractTests(unittest.TestCase):
    def test_limit_must_be_finite_float_in_range(self):
        bad = (*HOSTILE_NUMBERS, 0.05, 60.5, 5, -1.0)
        each(self, bad, lambda v: self.assertEqual(js.make_engine(FakeStore(), limit=v), js.Refused("bad limit")))
        for ok in (0.1, 5.0, 60.0):
            self.assertIsInstance(js.make_engine(FakeStore(), limit=ok), js.StopEngine)

    def test_bad_store_or_clock_refused(self):
        self.assertEqual(js.make_engine(object()), js.Refused("bad argument"))
        self.assertEqual(js.make_engine(FakeStore(), clock=1.0), js.Refused("bad argument"))
        unreadable = FakeStore()
        unreadable.load = lambda: jr.Refused("io")
        self.assertEqual(js.make_engine(unreadable), js.Refused("marks_unreadable"))
        raising = FakeStore()
        raising.load = lambda: 1 / 0
        self.assertEqual(js.make_engine(raising), js.Refused("marks_unreadable"))
        self.assertEqual(js.make_engine(FakeStore(marks=["../x"])), js.Refused("marks_unreadable"))

    def test_ids_are_jobreg1_ids(self):
        eng = engine()
        self.assertIsNone(eng.start(job("r")))
        bad = [v for v in (*HOSTILE_TEXT, *HOSTILE_NUMBERS, "", "a" * 65, [], {}) if not jr._id_ok(v)]  # "1" is a JOBREG1 id
        each(self, bad, lambda v: (
            self.assertIsInstance(eng.stop(v), js.Refused),
            self.assertIsInstance(eng.add_continuation(v, "r", lambda: js.CONFIRMED), js.Refused),
            self.assertIsInstance(eng.add_continuation("c", v, lambda: js.CONFIRMED), js.Refused),
            self.assertIsInstance(eng.finish(v), js.Refused),
        ))
        self.assertEqual(eng.stop("nope"), js.Refused("unknown job"))
        self.assertEqual(eng.start("r2"), js.Refused("not a job"))
        self.assertEqual(eng.start(jr.Job("../r", "speech", "t", "running", None, True, 1, None)), js.Refused("bad id"))
        self.assertEqual(eng.start(job("r")), js.Refused("duplicate id"))
        self.assertEqual(eng.start(job("k", parent="ghost")), js.Refused("unknown parent"))
        ended = jr.make_job("d", "speech", "t", "done", None, True, 1, 2)
        self.assertEqual(eng.start(ended), js.Refused("not running"))

    def test_register_refuses_unknown_kind_and_non_callable(self):
        eng = engine()
        each(self, (*HOSTILE_TEXT, *HOSTILE_NUMBERS, "unknown_kind"), lambda v: self.assertEqual(
            eng.register(v, lambda j: js.CONFIRMED), js.Refused("unknown kind")))
        self.assertEqual(eng.register("speech", "not callable"), js.Refused("not callable"))
        self.assertIsNone(eng.start(job("r")))
        self.assertEqual(eng.add_continuation("c", "r", None), js.Refused("not callable"))
        self.assertEqual(eng.add_continuation("r", "r", lambda: 0), js.Refused("duplicate id"))

    def test_no_public_function_raises(self):
        """A7: every public entry point answers hostile input with a value, never an exception."""
        weird = (*HOSTILE_TEXT, *HOSTILE_NUMBERS, None, "", [], {}, set(), object(), Bomb(), "speech", "r",
                 jr.Job(Bomb(), "speech", "t", "running", None, True, 1, None),
                 jr.Job("x", "speech", "t", "running", "r", Bomb(), 1, None))
        eng = engine(stoppers={"speech": Bomb()})  # a callable that raises when called
        self.assertIsNone(eng.start(job("r")))
        answers = (type(None), js.Refused, js.StopResult, js.StopEngine)

        def calm(fn, *args):
            try:
                out = fn(*args)
            except Exception as exc:  # noqa: BLE001 - the contract under test
                self.fail(f"{fn.__name__}{tuple(map(type, args))} raised {type(exc).__name__}")
            self.assertIsInstance(out, answers)

        def probe(v):
            calm(js.make_engine, v)
            calm(js.make_engine, FakeStore(), v)
            calm(js.make_engine, FakeStore(), 5.0, v)
            calm(eng.register, v, lambda j: js.CONFIRMED)
            calm(eng.register, "dictation", v)
            calm(eng.start, v)
            calm(eng.add_continuation, v, "r", lambda: js.CONFIRMED)
            calm(eng.add_continuation, "c", v, lambda: js.CONFIRMED)
            calm(eng.add_continuation, "c2", "r", v)
            calm(eng.finish, v)
            calm(eng.stop, v)

        each(self, weird, probe)
        self.assertIsInstance(eng.states(), dict)
        self.assertIsInstance(js.make_engine(Bomb()), js.Refused)  # attribute access itself raises
        bad_clock = js.make_engine(FakeStore(), clock=Bomb())
        bad_clock.register("speech", lambda j: js.CONFIRMED)
        bad_clock.start(job("q"))
        self.assertEqual(bad_clock.stop("q").state, "stop_failed")  # a raising clock is an answer, not an exception

    def test_job_cap(self):
        eng = engine()
        with unittest.mock.patch.object(jr, "JOB_CAP", 2):
            self.assertIsNone(eng.start(job("r")))
            self.assertIsNone(eng.add_continuation("c", "r", lambda: js.CONFIRMED))
            self.assertEqual(eng.start(job("k", parent="r")), js.Refused("too many jobs"))
            self.assertEqual(eng.add_continuation("c2", "r", lambda: 0), js.Refused("too many jobs"))


class StopTests(unittest.TestCase):
    def test_mark_write_failure_calls_no_stopper(self):
        for fail in ("raise", "refuse"):
            calls = []
            eng = engine(FakeStore(fail), stoppers={"speech": calls.append})
            eng.start(job("r"))
            eng.add_continuation("c", "r", lambda: calls.append("c"))
            res = eng.stop("r")
            self.assertEqual((res.state, res.reason, res.items), ("stop_failed", "mark_write_failed", ()))
            self.assertEqual(calls, [])
            self.assertIsNone(eng.start(job("r2", parent="r")))  # no mark: not refused

    def test_depth_first_children_and_continuations_then_root(self):
        order = []
        stop = lambda j: order.append(j.id) or js.CONFIRMED  # noqa: E731
        store = FakeStore()
        eng = engine(store, stoppers={"speech": stop, "brain_turn": stop})
        eng.start(job("r", kind="brain_turn"))
        eng.start(job("a", parent="r"))
        eng.start(job("a1", parent="a"))
        eng.start(job("b", parent="r"))
        eng.start(job("other"))
        eng.add_continuation("retry", "a", lambda: order.append("retry") or js.CONFIRMED)
        eng.add_continuation("sched", "r", lambda: order.append("sched") or js.CONFIRMED)
        res = eng.stop("a1")  # any job id stops its whole root
        self.assertEqual(order, ["sched", "retry", "a1", "a", "b", "r"])
        self.assertEqual((res.root, res.state, res.reason), ("r", "stopped", None))
        self.assertEqual(store.marks, ["r"])
        states = eng.states()
        self.assertEqual(states["other"], "running")
        self.assertTrue(all(states[i] == "stopped" for i in ("r", "a", "a1", "b", "retry", "sched")))

    def test_start_under_marked_root_refused(self):
        eng = engine()
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        eng.stop("r")
        self.assertEqual(eng.start(job("n", parent="a")), js.Refused("stopped_root"))
        self.assertEqual(eng.start(job("r2", parent="r")), js.Refused("stopped_root"))
        self.assertEqual(eng.add_continuation("c", "a", lambda: 0), js.Refused("stopped_root"))
        self.assertEqual(eng.finish("a"), None)
        self.assertEqual(eng.finish("a"), js.Refused("unknown job"))
        loaded = engine(FakeStore(marks=["r"]))  # the mark is durable: a new engine refuses too
        self.assertEqual(loaded.start(job("r")), js.Refused("stopped_root"))

    def test_pending_confirmation_is_stopping(self):
        eng = engine(stoppers={"speech": lambda j: js.PENDING if j.id == "a" else js.CONFIRMED})
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        res = eng.stop("r")
        self.assertEqual((res.state, res.reason), ("stopping", None))
        self.assertEqual(eng.states()["a"], "stopping")

    def test_failures_are_stop_failed_never_stopped(self):
        cases = {
            "refused": lambda j: js.Refused("busy"),
            "stopper_error": lambda j: 1 / 0,
            "unknown_answer": lambda j: True,
        }
        for reason, fn in cases.items():
            eng = engine(stoppers={"speech": fn})
            eng.start(job("r"))
            res = eng.stop("r")
            self.assertEqual((res.state, res.reason), ("stop_failed", reason))
            self.assertEqual(eng.states()["r"], "stop_failed")
        eng = engine()
        eng.start(job("r", stoppable=False))
        self.assertEqual(eng.stop("r").reason, "not_stoppable")
        eng = engine(stoppers={"speech": lambda j: js.CONFIRMED})
        eng.start(job("r"))
        eng.add_continuation("c", "r", lambda: jr.Refused("no"))
        res = eng.stop("r")
        self.assertEqual((res.state, res.reason, res.items[0]), ("stop_failed", "refused",
                                                                 js.Outcome("c", "stop_failed", "refused")))

    def test_mixed_answers_first_failure_wins_and_restop_retries(self):
        """A3: a failure beats a pending answer, the first failure (depth-first) is the reason, and a
        second stop retries what is not confirmed instead of calling it stopped."""
        answer = {"a": js.PENDING, "b": js.Refused("busy"), "c": None, "r": js.CONFIRMED}
        eng = engine(stoppers={"speech": lambda j: 1 / 0 if answer[j.id] is None else answer[j.id]})
        for i in ("r", "a", "b", "c"):
            eng.start(job(i, parent=None if i == "r" else "r"))
        res = eng.stop("r")
        self.assertEqual((res.state, res.reason), ("stop_failed", "refused"))
        self.assertEqual(res.items, (js.Outcome("a", "stopping", None), js.Outcome("b", "stop_failed", "refused"),
                                     js.Outcome("c", "stop_failed", "stopper_error"), js.Outcome("r", "stopped", None)))
        res = eng.stop("r")  # nothing changed: still not stopped
        self.assertEqual((res.state, res.reason, [o.id for o in res.items]), ("stop_failed", "refused", ["a", "b", "c"]))
        answer.update(a=js.CONFIRMED, b=js.CONFIRMED, c=js.CONFIRMED)
        res = eng.stop("r")
        self.assertEqual((res.state, [o.id for o in res.items]), ("stopped", ["a", "b", "c"]))
        self.assertEqual(set(eng.states().values()), {"stopped"})

    def test_missing_stopper_fails_but_others_still_stopped(self):
        eng = engine()  # only "speech" has a stopper
        eng.start(job("r"))
        eng.start(job("a", parent="r", kind="dictation"))
        eng.start(job("b", parent="r"))
        res = eng.stop("r")
        self.assertEqual((res.state, res.reason), ("stop_failed", "no_stopper"))
        self.assertEqual(eng.states(), {"r": "stopped", "a": "stop_failed", "b": "stopped"})

    def test_hanging_stopper_abandoned_after_limit(self):
        release = threading.Event()
        try:
            for limit in (2.0, 30.0, None):  # None: the spec default, 5 s
                with self.subTest(limit=limit):
                    clock, at_r = Clock(0.5), []

                    def hang(j):
                        if j.id == "a":
                            return release.wait() and js.CONFIRMED
                        at_r.append(clock.t)  # the clock when a was abandoned (+ maybe r's own start read)
                        return js.CONFIRMED

                    if limit is None:
                        eng, limit = js.make_engine(FakeStore(), clock=clock), 5.0
                    else:
                        eng = js.make_engine(FakeStore(), limit=limit, clock=clock)
                    eng.register("speech", hang)
                    eng.start(job("r"))
                    eng.start(job("a", parent="r"))
                    res = eng.stop("r")
                    self.assertEqual((res.state, res.reason), ("stop_failed", "timeout"))
                    self.assertEqual(res.items, (js.Outcome("a", "stop_failed", "timeout"), js.Outcome("r", "stopped", None)))
                    self.assertGreaterEqual(at_r[0], 0.5 + limit)  # first read 0.5, then waited the full limit
                    self.assertLessEqual(at_r[0], 1.0 + limit)  # and not one poll more
        finally:
            release.set()

    def test_nan_or_backwards_clock_times_out(self):
        release = threading.Event()
        try:
            for clock in (lambda: float("nan"), Clock(-1.0)):
                eng = js.make_engine(FakeStore(), clock=clock)
                eng.register("speech", lambda j: release.wait() and js.CONFIRMED)
                eng.start(job("r"))
                res = eng.stop("r")
                self.assertEqual((res.state, res.reason), ("stop_failed", "timeout"))
        finally:
            release.set()

    def test_already_stopped_root_is_noop(self):
        calls, store = [], FakeStore()
        eng = engine(store, stoppers={"speech": lambda j: calls.append(j.id) or js.CONFIRMED})
        eng.start(job("r"))
        eng.add_continuation("c", "r", lambda: calls.append("c") or js.CONFIRMED)
        first, second = eng.stop("r"), eng.stop("r")
        self.assertEqual((second.state, second.items), ("stopped", ()))
        self.assertEqual(first.state, "stopped")
        self.assertEqual((calls, store.marks), (["c", "r"], ["r"]))
        self.assertEqual(engine(FakeStore(marks=["gone"])).stop("gone").state, "stopped")

    def test_two_windows_one_mark_same_result(self):
        entered, release, store = threading.Event(), threading.Event(), FakeStore()

        def slow(j):
            entered.set()
            release.wait(10)
            return js.CONFIRMED

        eng = engine(store, stoppers={"speech": slow})
        eng.start(job("r"))
        results = []
        first = threading.Thread(target=lambda: results.append(eng.stop("r")))
        first.start()
        self.assertTrue(entered.wait(10))
        second = threading.Thread(target=lambda: results.append(eng.stop("r")))
        second.start()
        second.join(0.2)  # the second window waits on the first stop
        release.set()
        first.join(10)
        second.join(10)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0].state, "stopped")
        self.assertEqual(store.marks, ["r"])

    def test_stop_deletes_no_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp, "output.txt")
            out.write_text("result", encoding="utf-8")
            eng = engine(jr.FileStopMarkStore(tmp))
            eng.start(job("r"))
            self.assertEqual(eng.stop("r").state, "stopped")
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["job_stops.jsonl", "output.txt"])
            self.assertEqual(out.read_text(encoding="utf-8"), "result")
            self.assertEqual(jr.FileStopMarkStore(tmp).load(), {"r"})


class FinishedAncestorTests(unittest.TestCase):
    """PSFIX: finish() of an ancestor or owner never hides live work under the marked root."""

    def recorder(self):
        order = []
        stop = lambda j: order.append(j.id) or js.CONFIRMED  # noqa: E731
        return order, engine(stoppers={"speech": stop})

    def test_finished_root_then_stop_a_grandchild(self):  # V1, review repro 1
        order, eng = self.recorder()
        for j in (job("r"), job("a", parent="r"), job("a1", parent="a")):
            eng.start(j)
        self.assertIsNone(eng.finish("r"))
        res = eng.stop("a1")
        self.assertEqual((res.root, res.state, [o.id for o in res.items]), ("r", "stopped", ["a1", "a"]))
        self.assertEqual(order, ["a1", "a"])
        self.assertEqual(eng.states(), {"a": "stopped", "a1": "stopped"})
        self.assertEqual(eng.start(job("n", parent="a")), js.Refused("stopped_root"))

    def test_finished_middle_ancestor_subtree_still_stopped_depth_first(self):  # V2, V7
        order, eng = self.recorder()
        for j in (job("r"), job("a", parent="r"), job("a1", parent="a"), job("a2", parent="a1"),
                  job("b", parent="r"), job("other")):
            eng.start(j)
        eng.finish("a")
        res = eng.stop("r")
        self.assertEqual(order, ["a2", "a1", "b", "r"])  # the orphan subtree first, children before parents, root last
        self.assertEqual(res.state, "stopped")
        self.assertEqual(eng.states()["other"], "running")

    def test_continuation_of_finished_owner_is_cancelled(self):  # V3, review repro 2
        cancelled, eng = [], engine()
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        eng.start(job("x"))
        eng.add_continuation("retry", "a", lambda: cancelled.append("retry") or js.CONFIRMED)
        eng.add_continuation("foreign", "x", lambda: cancelled.append("foreign") or js.CONFIRMED)
        eng.finish("a")
        res = eng.stop("r")
        self.assertEqual(cancelled, ["retry"])
        self.assertEqual([(o.id, o.state) for o in res.items], [("retry", "stopped"), ("r", "stopped")])
        self.assertEqual(eng.states(), {"r": "stopped", "x": "running", "retry": "stopped", "foreign": "scheduled"})

    def test_pending_continuation_of_finished_owner_fails_honestly(self):  # V3: no confirmation -> never "stopped"
        eng = engine()
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        eng.add_continuation("retry", "a", lambda: "maybe")
        eng.finish("a")
        res = eng.stop("r")
        self.assertEqual((res.state, res.reason), ("stop_failed", "unknown_answer"))

    def test_stop_by_finished_unmarked_root_id_reaches_its_subtree(self):  # V4
        order, eng = self.recorder()
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        eng.finish("r")
        res = eng.stop("r")
        self.assertEqual((res.root, res.state, order), ("r", "stopped", ["a"]))
        self.assertEqual(eng.stop("gone"), js.Refused("unknown job"))  # nothing under it: still unknown
        only_cont = engine()
        only_cont.start(job("q"))
        only_cont.add_continuation("c", "q", lambda: js.CONFIRMED)
        only_cont.finish("q")
        self.assertEqual(only_cont.stop("q").state, "stopped")
        self.assertEqual(only_cont.states(), {"c": "stopped"})

    def test_reused_parent_id_under_another_root_is_untouched(self):  # V5
        order, eng = self.recorder()
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        eng.start(job("a1", parent="a"))
        eng.finish("a")
        eng.start(job("a"))  # the id comes back as a new root
        eng.add_continuation("c", "a", lambda: order.append("c") or js.CONFIRMED)
        eng.stop("r")
        self.assertEqual(order, ["a1", "r"])
        self.assertEqual(eng.states(), {"r": "stopped", "a1": "stopped", "a": "running", "c": "scheduled"})

    def test_reused_id_parent_cycle_ends_and_stops_both(self):  # V6
        order, eng = self.recorder()
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        eng.start(job("a1", parent="a"))
        eng.finish("a")
        eng.start(job("a", parent="a1"))  # a1 -> a -> a1: a cycle only a reused id can make
        res = eng.stop("r")
        self.assertEqual(sorted(order), ["a", "a1", "r"])
        self.assertEqual(res.state, "stopped")
        self.assertEqual(set(eng.states().values()), {"stopped"})


    def test_root_stopped_after_orphaned_descendants_and_their_continuations(self):  # F2 order
        eng = engine()
        for j in (job("r"), job("a", parent="r"), job("b", parent="a")):
            eng.start(j)
        eng.add_continuation("c", "b", lambda: js.CONFIRMED)
        eng.finish("a")
        self.assertEqual([o.id for o in eng.stop("r").items], ["c", "b", "r"])
        eng = engine()
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        eng.add_continuation("c", "a", lambda: js.CONFIRMED)
        eng.finish("a")
        eng.start(job("a2", parent="r"))
        self.assertEqual([o.id for o in eng.stop("r").items], ["c", "a2", "r"])

    def test_id_finished_and_reused_during_stop_keeps_its_own_state(self):  # F2: write-back to the planned entry
        eng = engine()
        eng.start(job("t"))

        def swap(j):  # the stopper ends x itself and x comes back under another root
            if j.id == "x":
                eng.finish("x")
                eng.start(job("x", parent="t"))
            return js.CONFIRMED

        eng.register("speech", swap)
        eng.start(job("r"))
        eng.start(job("x", parent="r"))
        self.assertEqual(eng.stop("r").state, "stopped")
        self.assertEqual(eng.states(), {"t": "running", "r": "stopped", "x": "running"})
        self.assertEqual([o.id for o in eng.stop("t").items], ["x", "t"])

    def test_finished_root_with_live_work_cannot_join_another_tree(self):  # PSFIX2 F1
        for live in ("continuation", "child"):
            with self.subTest(live=live):
                eng = engine()
                eng.start(job("s"))
                eng.start(job("r"))
                if live == "continuation":
                    eng.add_continuation("retry", "r", lambda: js.CONFIRMED)
                else:
                    eng.start(job("retry", parent="r"))
                eng.finish("r")
                self.assertEqual(eng.start(job("r", parent="s")), js.Refused("duplicate id"))
                self.assertEqual(eng.add_continuation("r", "s", lambda: js.CONFIRMED), js.Refused("duplicate id"))  # PSFIX3 review A5
                res = eng.stop("r")
                self.assertEqual((res.root, res.state, [o.id for o in res.items]), ("r", "stopped", ["retry"]))
                self.assertEqual(eng.states(), {"s": "running", "retry": "stopped"})

    def test_finished_root_id_reuse_still_allowed_when_harmless(self):  # PSFIX2 F1: only live work blocks reuse
        eng = engine()
        eng.start(job("s"))
        eng.start(job("r"))
        eng.finish("r")
        self.assertIsNone(eng.start(job("r", parent="s")))  # nothing left under the old root
        eng2 = engine()
        eng2.start(job("r"))
        eng2.start(job("c", parent="r"))
        eng2.finish("r")
        self.assertIsNone(eng2.start(job("r")))  # back as its own root: the old work joins it again
        self.assertEqual([o.id for o in eng2.stop("r").items], ["c", "r"])

    def test_finished_marked_parent_refused_as_stopped_root(self):  # PSFIX2 F2
        eng = engine()
        eng.start(job("r"))
        eng.start(job("a", parent="r"))
        eng.stop("r")
        eng.finish("r")
        eng.finish("a")
        self.assertEqual(eng.start(job("k", parent="r")), js.Refused("stopped_root"))
        self.assertEqual(eng.add_continuation("c", "r", lambda: js.CONFIRMED), js.Refused("stopped_root"))
        self.assertEqual(eng.start(job("k", parent="a")), js.Refused("unknown parent"))  # a was never a root
        self.assertEqual(eng.add_continuation("c", "a", lambda: js.CONFIRMED), js.Refused("unknown job"))
        self.assertEqual(eng.states(), {})

    def test_marked_id_never_comes_back(self):  # PSFIX3 F1: as child, as root, after a restart, as continuation id
        for restart in (False, True):
            with self.subTest(restart=restart):
                store = FakeStore()
                order, eng = [], engine(store, stoppers={"speech": lambda j: order.append(j.id) or js.CONFIRMED})
                eng.start(job("s"))
                eng.start(job("r"))
                eng.stop("r")
                eng.finish("r")
                if restart:
                    eng = engine(store, stoppers={"speech": lambda j: order.append(j.id) or js.CONFIRMED})
                    eng.start(job("s"))
                for again in (job("r", parent="s"), job("r")):
                    self.assertEqual(eng.start(again), js.Refused("stopped_root"))
                self.assertEqual(eng.add_continuation("r", "s", lambda: js.CONFIRMED), js.Refused("stopped_root"))
                self.assertEqual(eng.start(job("g", parent="r")), js.Refused("stopped_root"))
                self.assertEqual(eng.add_continuation("c", "r", lambda: js.CONFIRMED), js.Refused("stopped_root"))
                del order[:]
                res = eng.stop("r")
                self.assertEqual((res.root, res.state, res.items, order), ("r", "stopped", (), []))
                self.assertEqual(eng.states(), {"s": "running"})
                self.assertEqual(store.marks, ["r"])  # the unrelated tree s was never marked


class RaceTests(unittest.TestCase):
    def test_start_stop_race_leaves_nothing_running(self):
        raced = 0
        for rep in range(200):
            admitted, marked = threading.Event(), threading.Event()
            eng = engine(stoppers={"speech": lambda j, m=marked: m.set() or js.CONFIRMED})  # first stopper call = mark done
            eng.start(job("r"))
            first = eng.start(job("k-pre", parent="r"))  # at least one child registered before the stop
            gate = threading.Barrier(2)
            seen, answers, late, errors = [], [], [], []

            def starter():
                try:
                    gate.wait()
                    for n in range(20):
                        answers.append((f"k{n}", eng.start(job(f"k{n}", parent="r"))))
                        admitted.set()
                        if answers[-1][1] == js.Refused("stopped_root"):
                            break
                    marked.wait(10)
                    late.append(eng.start(job("k-late", parent="r")))  # after the mark: always refused
                except Exception as exc:  # noqa: BLE001 - reported by the assert below
                    errors.append(exc)
                finally:
                    admitted.set()

            def stopper():
                try:
                    gate.wait()
                    if rep % 2 == 0:  # even reps: a racing child is admitted before the stop begins
                        admitted.wait(10)
                    seen.append(eng.stop("r"))
                    seen.append(eng.states())
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=starter), threading.Thread(target=stopper)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            with self.subTest(rep=rep):
                self.assertIsNone(first)
                self.assertEqual(errors, [])
                self.assertFalse(any(t.is_alive() for t in threads))
                self.assertTrue(answers)
                self.assertTrue(all(a is None or a == js.Refused("stopped_root") for _, a in answers), answers[:3])
                self.assertEqual(late, [js.Refused("stopped_root")])
                self.assertEqual(seen[0].state, "stopped")
                stopped = {o.id for o in seen[0].items}
                ins = {k for k, a in answers if a is None}
                self.assertLessEqual({"k-pre", "r"} | ins, stopped)  # every child admitted before the mark is stopped
                if rep % 2 == 0:
                    self.assertIn("k0", ins)
                raced += bool(ins)
                self.assertNotIn("running", seen[1].values())
                self.assertNotIn("running", eng.states().values())
        self.assertGreaterEqual(raced, 100)


class BoundaryTests(unittest.TestCase):
    def test_no_telegram_module_imports_job_stop(self):
        mods = [*ROOT.joinpath("jarvis").rglob("telegram_*.py"), *ROOT.joinpath("jarvis").rglob("talk_tg_*.py")]
        self.assertTrue(mods)
        for path in mods:
            with self.subTest(path=path.name):
                self.assertNotIn("job_stop", path.read_text(encoding="utf-8"))

    def test_source_rules(self):
        src = ROOT.joinpath("jarvis", "job_stop.py").read_text(encoding="utf-8")
        self.assertNotIn("def heartbeat", src)
        self.assertNotIn("project_folders", src)
        self.assertNotIn("talk_redact", src)

    def test_registry_refused_is_not_ours(self):
        self.assertIsNot(js.Refused, jr.Refused)
        with self.assertRaises(Exception):
            js.Refused("x").reason = "y"


if __name__ == "__main__":
    unittest.main()
