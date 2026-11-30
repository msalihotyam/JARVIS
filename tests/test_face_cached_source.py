"""FACECACHE1B: the slow-source cache loads at most once per interval, keeps the last good value, never raises."""
import ast
import threading
import unittest
from pathlib import Path

from jarvis.face import cached_source
from jarvis.face.cached_source import Cached, Refused, make
from tests.adversarial import HOSTILE_NUMBERS, each

SOURCE = Path(cached_source.__file__).read_text(encoding="utf-8")
FALLBACK = {"state": "unknown"}
NOW = object()  # Clock.bad default: return .now


class Clock:
    """Fake clock: returns .now, or raises / returns .bad when set."""

    def __init__(self, now=0):
        self.now, self.error, self.bad = now, None, NOW

    def __call__(self):
        if self.error is not None:
            raise self.error
        return self.now if self.bad is NOW else self.bad


class Source:
    """Fake load: records the clock time of every call and returns/raises the next scripted result."""

    def __init__(self, clock, results=None):
        self.clock, self.results, self.calls = clock, list(results or []), []

    def __call__(self):
        self.calls.append(self.clock.now)
        result = self.results.pop(0) if self.results else {"t": self.clock.now}
        if isinstance(result, BaseException):
            raise result
        return result


def build(results=None, min_interval=5, max_age=None, fallback=FALLBACK):
    clock = Clock()
    source = Source(clock, results)
    cache = make(source, clock, min_interval, fallback, max_age)
    assert isinstance(cache, Cached), cache
    return cache, clock, source


class ScheduleTests(unittest.TestCase):
    def test_loads_happen_exactly_at_the_stated_times(self) -> None:
        cache, clock, source = build(min_interval=5)
        # time -> (loads?) : first call loads, then only at >= 5 after the last attempt, or when time goes back
        table = [(0, True), (1, False), (4.9, False), (5, True), (6, False), (9.99, False), (10, True),
                 (3, True), (3.5, False), (7.9, False), (8, True), (8, False)]
        for now, loads in table:
            with self.subTest(now=now):
                before = len(source.calls)
                clock.now = now
                value = cache.get()
                self.assertEqual(len(source.calls) - before, 1 if loads else 0)
        self.assertEqual(source.calls, [0, 5, 10, 3, 8])
        self.assertEqual(value, {"t": 8})
        self.assertEqual(cache.counters(), {"loads": 5, "failures": 0, "last_error": ""})

    def test_clock_failure_is_a_failed_attempt_without_load_or_moving_last_attempt(self) -> None:
        cache, clock, source = build(min_interval=5)
        clock.error = OSError("clock gone C:\\secret")
        self.assertEqual(cache.get(), FALLBACK)
        self.assertEqual(source.calls, [])
        self.assertEqual(cache.counters(), {"loads": 0, "failures": 1, "last_error": "OSError"})
        clock.error, clock.now = None, 0
        self.assertEqual(cache.get(), {"t": 0})
        clock.error = RuntimeError("x")
        self.assertEqual(cache.get(), {"t": 0})  # value unchanged
        self.assertEqual(cache.get(), {"t": 0})  # a second failure in a row
        clock.error, clock.now = None, 4
        self.assertEqual(cache.get(), {"t": 0})  # below the edge: the failures did not clear last_attempt
        self.assertEqual(source.calls, [0])
        clock.now = 5
        self.assertEqual(cache.get(), {"t": 5})  # last_attempt stayed at 0
        self.assertEqual(source.calls, [0, 5])

    def test_a_clock_failure_with_max_age_set_falls_back(self) -> None:
        cache, clock, source = build(min_interval=1, max_age=3)
        self.assertEqual(cache.get(), {"t": 0})
        clock.error = OSError("gone")
        self.assertEqual(cache.get(), FALLBACK)  # freshness unprovable: the old value is not served
        clock.error, clock.now = None, 0.5
        self.assertEqual(cache.get(), {"t": 0})  # readable again and fresh: the good value is back
        self.assertEqual(source.calls, [0])

    def test_a_non_number_clock_counts_as_a_failure(self) -> None:
        cache, clock, source = build()
        self.assertEqual(cache.get(), {"t": 0})

        def check(bad):
            failures = cache.counters()["failures"]
            clock.bad = bad
            self.assertEqual(cache.get(), {"t": 0})
            self.assertEqual(cache.counters()["failures"], failures + 1)
            self.assertEqual(cache.counters()["last_error"], "TypeError")

        valid = (-0.0, 10**400)  # finite int/float: real readings, covered by the schedule tests
        each(self, [v for v in HOSTILE_NUMBERS if v not in valid or type(v) is bool] + ["x", [1], 1j], check)
        self.assertEqual(source.calls, [0])


class FailureTests(unittest.TestCase):
    def test_load_raising_forever_gives_fallback_and_counts_failures(self) -> None:
        cache, clock, source = build(results=[ValueError("bad C:\\secret\\board.json")] * 3 + [KeyError("k")] * 3,
                                     min_interval=1)
        for now in range(6):
            clock.now = now
            self.assertEqual(cache.get(), FALLBACK)
        self.assertEqual(cache.counters(), {"loads": 6, "failures": 6, "last_error": "KeyError"})

    def test_non_dict_results_are_failures_named_not_a_dict(self) -> None:
        cache, clock, source = build(results=[{"ok": 1}, [1, 2], None, "{}", 3, ({},)], min_interval=1)
        self.assertEqual(cache.get(), {"ok": 1})
        for now in range(1, 6):
            clock.now = now
            self.assertEqual(cache.get(), {"ok": 1})
        self.assertEqual(cache.counters(), {"loads": 6, "failures": 5, "last_error": "not_a_dict"})

    def test_good_then_failures_past_max_age_fall_back_and_a_good_load_recovers(self) -> None:
        cache, clock, source = build(results=[{"v": 1}, OSError(), OSError(), OSError(), OSError(), {"v": 2}],
                                     min_interval=1, max_age=3)
        expected = [{"v": 1}, {"v": 1}, {"v": 1}, {"v": 1}, FALLBACK, {"v": 2}]
        for now, want in enumerate(expected):
            clock.now = now
            self.assertEqual(cache.get(), want, now)
        self.assertEqual(cache.counters(), {"loads": 6, "failures": 4, "last_error": "OSError"})

    def test_an_uncopyable_value_is_a_failure_and_returns_the_fallback(self) -> None:
        class Sticky:
            def __deepcopy__(self, memo):
                raise RecursionError("deep")

        cache, clock, source = build(results=[{"v": 1}, {"x": Sticky()}], min_interval=1)
        self.assertEqual(cache.get(), {"v": 1})
        clock.now = 1
        self.assertEqual(cache.get(), FALLBACK)
        self.assertEqual(cache.counters(), {"loads": 2, "failures": 1, "last_error": "RecursionError"})
        self.assertEqual(cache.get(), {"v": 1})  # the last good value is kept


class CopyTests(unittest.TestCase):
    def test_mutating_the_returned_dict_does_not_change_the_next_get(self) -> None:
        cache, clock, source = build(results=[{"rows": [{"a": 1}]}])
        first = cache.get()
        first["rows"][0]["a"] = 99
        first["new"] = True
        self.assertEqual(cache.get(), {"rows": [{"a": 1}]})

    def test_the_fallback_is_copied_at_make_and_on_every_get(self) -> None:
        fallback = {"rows": [1]}
        cache, clock, source = build(results=[OSError()], fallback=fallback)
        fallback["rows"].append(2)
        got = cache.get()
        self.assertEqual(got, {"rows": [1]})
        got["rows"].append(3)
        self.assertEqual(cache.get(), {"rows": [1]})

    def test_a_loaded_dict_mutated_by_its_source_does_not_leak(self) -> None:
        shared = {"v": [1]}
        cache, clock, source = build(results=[shared])
        cache.get()
        shared["v"].append(2)
        self.assertEqual(cache.get(), {"v": [1]})


class ThreadTests(unittest.TestCase):
    def test_sixteen_threads_at_an_interval_edge_cause_one_load(self) -> None:
        clock = Clock()
        started, release, loaders, calls = threading.Event(), threading.Event(), [], []
        self.addCleanup(release.set)  # a failed assert must not leave the loader parked

        def load():
            now = clock.now
            calls.append(now)
            if now == 5:
                loaders.append(threading.current_thread())
                started.set()
                release.wait(10)
            return {"t": now}

        cache = make(load, clock, 5, FALLBACK)
        self.assertEqual(cache.get(), {"t": 0})
        clock.now = 5
        barrier, results = threading.Barrier(16), []

        def worker():
            barrier.wait(10)
            results.append(cache.get())

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for t in threads:
            t.start()
        self.assertTrue(started.wait(10))
        for t in threads:
            if t is not loaders[0]:
                t.join(10)
                self.assertFalse(t.is_alive())
        self.assertEqual(results, [{"t": 0}] * 15)  # a get during a load returns the current value at once
        # while the loader is held, contenders that would be due (past the next edge, or the clock gone back) still wait
        for now in (10, 3):
            with self.subTest(now=now):
                clock.now, late = now, []
                more = [threading.Thread(target=lambda: late.append(cache.get())) for _ in range(15)]
                for t in more:
                    t.start()
                for t in more:
                    t.join(10)
                    self.assertFalse(t.is_alive())
                self.assertEqual(late, [{"t": 0}] * 15)
                self.assertEqual(calls, [0, 5])
        late[0]["t"] = 99  # a busy get hands out a copy: mutating it does not reach the cache
        self.assertEqual(cache.get(), {"t": 0})
        self.assertTrue(loaders[0].is_alive())
        release.set()
        for t in threads:
            t.join(10)
        self.assertEqual(calls, [0, 5])
        self.assertEqual(results[-1], {"t": 5})
        self.assertEqual(cache.counters()["loads"], 2)

    def test_a_get_during_the_first_load_returns_the_fallback(self) -> None:
        clock, started, release = Clock(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def load():
            started.set()
            release.wait(10)
            return {"t": 0}

        cache = make(load, clock, 5, FALLBACK)
        first = threading.Thread(target=cache.get)
        first.start()
        self.assertTrue(started.wait(10))
        got = cache.get()
        self.assertEqual(got, FALLBACK)
        got["x"] = 1
        self.assertEqual(cache.get(), FALLBACK)
        release.set()
        first.join(10)
        self.assertFalse(first.is_alive())
        self.assertEqual(cache.get(), {"t": 0})

    def test_a_busy_get_applies_max_age_to_the_good_value(self) -> None:
        # good load at 0, max_age 10; the loader is held from `start`; busy gets read the clock themselves
        cases = [  # (hold at, busy clock, max_age, want)
            (11, 11, 10, FALLBACK),               # the review case: 11 - 0 > 10
            (10, 10, 10, {"t": 0}),               # on the age edge: == max_age is still good
            (11, OSError("gone"), 10, FALLBACK),  # unreadable clock with max_age: cannot prove fresh
            (11, OSError("gone"), None, {"t": 0}),  # no max_age: nothing is ever stale
            (11, float("nan"), 10, FALLBACK),
            (11, True, 10, FALLBACK),
            (11, "11", 10, FALLBACK),
            (11, -5, 10, {"t": 0}),               # clock rewound below good_at: not stale (as the gated path)
            (11, 10**400, 10, FALLBACK),          # huge int against good_at 0
        ]
        for start, busy, max_age, want in cases:
            with self.subTest(start=start, busy=busy, max_age=max_age):
                clock, started, release = Clock(), threading.Event(), threading.Event()
                self.addCleanup(release.set)

                def load(clock=clock, started=started, release=release):
                    if clock.now == start:
                        started.set()
                        release.wait(10)
                    return {"t": clock.now}

                cache = make(load, clock, 5, FALLBACK, max_age)
                self.assertEqual(cache.get(), {"t": 0})
                clock.now = start
                held = threading.Thread(target=cache.get)
                held.start()
                self.assertTrue(started.wait(10))
                if isinstance(busy, BaseException):
                    clock.error = busy
                else:
                    clock.bad = busy
                before = cache.counters()
                self.assertEqual(cache.get(), want)
                self.assertEqual(cache.counters(), before)  # a busy get changes no counter
                clock.error, clock.bad = None, NOW
                release.set()
                held.join(10)
                self.assertFalse(held.is_alive())
                self.assertEqual(cache.get(), {"t": start})


class ArgumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.load = Source(self.clock)

    def test_bad_intervals_are_refused(self) -> None:
        each(self, list(HOSTILE_NUMBERS) + [0, 0.999, 3601, 3600.5, -1, [5]],
             lambda v: self.assertEqual(make(self.load, self.clock, v, {}), Refused("argument")))

    def test_good_intervals_are_accepted(self) -> None:
        each(self, [1, 1.5, 60, 3600, 3600.0],
             lambda v: self.assertIsInstance(make(self.load, self.clock, v, {}), Cached))

    def test_bad_fallback_load_clock_and_max_age_are_refused(self) -> None:
        for fallback in ([], None, (), "{}", [("a", 1)]):
            with self.subTest(fallback=fallback):
                self.assertEqual(make(self.load, self.clock, 5, fallback), Refused("argument"))
        for load, clock in ((None, self.clock), (self.load, None), ({}, self.clock), (self.load, 5)):
            with self.subTest(load=load, clock=clock):
                self.assertEqual(make(load, clock, 5, {}), Refused("argument"))
        each(self, [v for v in HOSTILE_NUMBERS if v is not None and v != 10**400] + [4, 4.99, "9"],
             lambda v: self.assertEqual(make(self.load, self.clock, 5, {}, v), Refused("argument")))
        for max_age in (None, 5, 5.0, 10**400):
            with self.subTest(max_age=max_age):
                self.assertIsInstance(make(self.load, self.clock, 5, {}, max_age), Cached)

    def test_an_uncopyable_fallback_is_refused_and_refused_is_frozen(self) -> None:
        class Sticky:
            def __deepcopy__(self, memo):
                raise TypeError("no")

        self.assertEqual(make(self.load, self.clock, 5, {"x": Sticky()}), Refused("argument"))
        with self.assertRaises(Exception):
            Refused("argument").reason = "x"


class StaticTests(unittest.TestCase):
    def test_imports_only_threading_copy_and_dataclasses(self) -> None:
        modules = set()
        for node in ast.walk(ast.parse(SOURCE)):
            self.assertNotIsInstance(node, ast.ImportFrom)
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
        self.assertEqual(modules, {"threading", "copy", "dataclasses"})

    def test_no_heartbeat_environment_subprocess_or_network(self) -> None:
        for word in ("def heartbeat", "project_folders", "os.environ", "getenv", "subprocess", "socket", "open("):
            with self.subTest(word=word):
                self.assertNotIn(word, SOURCE)

    def test_the_allowance_is_scoped_to_this_file(self) -> None:
        from tests.test_face_shell import FACE, _import_ok

        for module in ("threading", "copy", "dataclasses"):
            self.assertTrue(_import_ok("cached_source.py", module, set()))
        self.assertFalse(_import_ok("cached_source.py", "os", set()))
        for file in FACE.glob("*.py"):
            if file.name == "cached_source.py":
                continue
            with self.subTest(file=file.name):
                self.assertFalse(_import_ok(file.name, "copy", set()))
                if file.name not in {"mic.py", "devices.py", "local_service.py", "net_client.py"}:  # main grants (or FACENETC1C will grant) these threading
                    self.assertFalse(_import_ok(file.name, "threading", set()))
