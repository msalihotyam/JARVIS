"""UIGC1: the window process collects cycles on the UI thread only; own_views does the same for one test."""

import contextlib
import gc
import io
import os
import sys
import tempfile
import threading
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import shiboken6  # noqa: E402
from PySide6.QtCore import QThreadPool, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from jarvis.face import connect, shell, ui_gc, view  # noqa: E402

APP = QGuiApplication.instance() or QGuiApplication([])


KEPT = []   # views a pool worker may still use after a timeout: held until the process ends
TIMED_OUT = threading.Event()   # set by the first such timeout, with or without a view: collection then stays off
WAIT_S = 30   # for one step of a worker: ample under load, and a worker that raised cannot hang the run


def own_views(case):
    """Use as `setUp = own_views` where pool workers run beside FaceViews: no automatic collection during the test,
    and every FaceView is destroyed on the test's own thread (the way tests.test_ui frees its Bridges).
    A pool that is still busy fails the test; its views then go to KEPT."""
    made, real = [], view.FaceView.__init__

    def tracked(face, *args, **kwargs):
        real(face, *args, **kwargs)
        made.append(face)

    def release():
        if not QThreadPool.globalInstance().waitForDone(5000):
            TIMED_OUT.set()
            KEPT.extend(made)
            case.fail("the pool is still busy: its views are kept and collection stays off")
        for face in made:
            if shiboken6.isValid(face):
                shiboken6.delete(face)

    def restore():
        if not TIMED_OUT.is_set():
            gc.enable()

    if gc.isenabled():
        case.addCleanup(restore)   # registered first, so it runs last
        gc.disable()
    case.addCleanup(release)
    patcher = mock.patch.object(view.FaceView, "__init__", tracked)
    patcher.start()
    case.addCleanup(patcher.stop)
    return made


def qt_messages_of_a_worker(work):
    """What Qt says while `work` runs on a plain worker thread."""
    said = []
    old = qInstallMessageHandler(lambda _kind, _context, text: said.append(text))
    try:
        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
    finally:
        qInstallMessageHandler(old)
    return said


class Node:
    """A cycle that counts how many of its kind are alive."""
    __slots__ = ("me",)
    alive = 0

    def __init__(self):
        Node.alive += 1
        self.me = self

    def __del__(self):
        Node.alive -= 1


def allocate(count=3000):
    return [[] for _ in range(count)]


def live_views():
    """Every FaceView Qt still has, garbage included. By type(), as in ui_gc._timers()."""
    return [found for found in gc.get_objects() if issubclass(type(found), view.FaceView) and shiboken6.isValid(found)]


class CollectorCase(unittest.TestCase):
    def setUp(self):
        if TIMED_OUT.is_set():   # these tests need collection on, and a pool worker may still use a view
            self.fail("an earlier test left the pool busy: collection stays off")
        gc.collect()   # what earlier tests dropped goes here, not on a worker
        self.addCleanup(self.no_new_view_is_left, weakref.WeakSet(live_views()))   # registered first, so it runs last
        self.addCleanup(gc.set_threshold, *gc.get_threshold())
        self.addCleanup(gc.enable if gc.isenabled() else gc.disable)
        self.addCleanup(ui_gc.uninstall)
        gc.enable()
        gc.set_threshold(700, 10, 10)
        self.runs = []   # (thread, generation) of every collection
        gc.callbacks.append(self.note)
        self.addCleanup(gc.callbacks.remove, self.note)

    def no_new_view_is_left(self, before):
        left = len([face for face in live_views() if face not in before])
        self.assertEqual(left, 0, "a live FaceView is left as garbage: the next collection may run on any thread")

    def note(self, phase, info):
        if phase == "start":
            self.runs.append((threading.get_ident(), info["generation"]))


class InstallTests(CollectorCase):
    def test_neg_no_collection_on_a_worker_thread(self):
        qt_messages_of_a_worker(allocate)
        self.assertTrue([t for t, _ in self.runs if t != threading.get_ident()], "the probe must see a worker collect")
        ui_gc.install(APP)
        view.FaceView(SimpleNamespace(), lambda: 0.0)   # dropped with its timers, a cycle
        self.runs.clear()
        self.assertEqual(qt_messages_of_a_worker(allocate), [])
        self.assertEqual(self.runs, [])

    def test_dropped_cycles_are_collected_on_the_ui_thread(self):
        ui_gc.install(APP)
        face = weakref.ref(view.FaceView(SimpleNamespace(), lambda: 0.0))
        self.assertIsNotNone(face(), "a FaceView is a cycle: only the collector frees it")
        kept = allocate()
        timer = ui_gc._installed[0]
        self.assertTrue(timer.isActive())
        self.assertEqual(timer.interval(), ui_gc.TICK_MS)
        timer.setInterval(0)   # the real timer and event loop, without the wait
        for _ in range(1000):
            APP.processEvents()
            if face() is None:
                break
        self.assertIsNone(face())
        self.assertEqual({t for t, _ in self.runs}, {threading.get_ident()})
        self.assertEqual(len(kept), 3000)

    def test_a_window_that_stands_for_hours_does_not_grow(self):
        ui_gc.install(APP)
        self.runs.clear()
        start, peak, held = Node.alive, 0, []
        for _ in range(300):   # 300 ticks; half of each batch outlives the next collection and ages
            held = [Node() for _ in range(1000)][:500]
            ui_gc.tick()
            peak = max(peak, Node.alive - start)
        self.assertEqual({g for _, g in self.runs}, {0, 1, 2})
        self.assertLess(peak, 30000)   # of 300000 made
        del held
        for _ in range(140):   # one full round of generations with only fresh garbage
            allocate(800)
            kept = allocate(800)
            ui_gc.tick()
            del kept
        self.assertEqual(Node.alive, start)

    def test_uninstall_restores_thresholds(self):
        for on in (True, False):
            with self.subTest(on=on):
                (gc.enable if on else gc.disable)()
                gc.set_threshold(1234, 5, 6)
                ui_gc.install(APP)
                self.assertFalse(gc.isenabled())
                timer = ui_gc._installed[0]
                ui_gc.install(APP)   # a second call keeps the first timer and the first state
                self.assertIs(ui_gc._installed[0], timer)
                face = weakref.ref(view.FaceView(SimpleNamespace(), lambda: 0.0))
                ui_gc.uninstall()
                self.assertIsNone(face(), "nothing dropped is left for a worker once collection is automatic again")
                self.assertFalse(timer.isActive())
                self.assertEqual(gc.isenabled(), on)
                self.assertEqual(gc.get_threshold(), (1234, 5, 6))

    def test_neg_a_view_held_by_a_worker_keeps_collection_off(self):
        ui_gc.install(APP)
        held = [view.FaceView(SimpleNamespace(), lambda: 0.0)]
        holds, let_go, dropped, end = (threading.Event() for _ in range(4))
        face = weakref.ref(held[0])

        def work():
            mine = held.pop()   # not an argument: Thread keeps those until work() returns
            holds.set()
            let_go.wait()
            del mine
            allocate()   # enough for an automatic collection, were it on
            dropped.set()
            end.wait()

        thread = threading.Thread(target=work)
        thread.start()
        try:
            self.assertTrue(holds.wait(WAIT_S), "the worker never took the view")
            ui_gc.uninstall()
            self.assertIsNotNone(face(), "the worker still holds it")
            self.assertFalse(gc.isenabled())
            self.assertIsNone(ui_gc._installed)
            self.runs.clear()
            let_go.set()
            self.assertTrue(dropped.wait(WAIT_S), "the worker never dropped the view")
            self.assertEqual(self.runs, [], "no collection on the worker")
            gc.collect()   # here, on the UI thread
            self.assertTrue(thread.is_alive())
            self.assertIsNone(face(), "the worker dropped it while it was still running")
        finally:
            let_go.set()
            end.set()
            thread.join()

    def test_a_view_from_before_install_does_not_keep_collection_off(self):
        old = view.FaceView(SimpleNamespace(), lambda: 0.0)   # as an earlier test module leaves one behind
        self.addCleanup(shiboken6.delete, old)
        for _ in range(2):   # the second round meets timers that are marked already
            ui_gc.install(APP)
            ui_gc.uninstall()
            self.assertTrue(gc.isenabled())
        self.assertTrue(shiboken6.isValid(old))

    def test_neg_a_new_view_beside_an_old_one_keeps_collection_off(self):
        old = view.FaceView(SimpleNamespace(), lambda: 0.0)
        self.addCleanup(shiboken6.delete, old)
        ui_gc.install(APP)
        new = view.FaceView(SimpleNamespace(), lambda: 0.0)
        self.addCleanup(shiboken6.delete, new)
        ui_gc.uninstall()
        self.assertFalse(gc.isenabled())
        self.assertTrue(shiboken6.isValid(old) and shiboken6.isValid(new))

    def test_neg_a_new_timer_in_the_place_of_a_dead_old_one_keeps_collection_off(self):
        old = [ui_gc.QTimer() for _ in range(50)]
        ui_gc.install(APP)
        ids = {id(timer) for timer in old}
        old.clear()   # their ids are free again
        new = [ui_gc.QTimer() for _ in range(5000)]   # all held at once, so the allocator runs through its free places
        new = [timer for timer in new if id(timer) in ids]   # only these: any other new timer keeps it off by itself
        self.assertTrue(new, "the allocator gave none of 5000 new timers a dead one's place: nothing was tested")
        ui_gc.uninstall()
        self.assertFalse(gc.isenabled())

    def test_a_new_timer_deleted_on_the_qt_side_does_not_keep_collection_off(self):
        ui_gc.install(APP)
        dead = ui_gc.QTimer()
        shiboken6.delete(dead)
        ui_gc.uninstall()
        self.assertTrue(gc.isenabled())
        self.assertFalse(shiboken6.isValid(dead))   # the wrapper was still held

    def test_neg_a_live_new_timer_beside_a_deleted_one_keeps_collection_off(self):
        ui_gc.install(APP)
        dead, live = ui_gc.QTimer(), ui_gc.QTimer()   # live was never started: valid, not active
        shiboken6.delete(dead)
        ui_gc.uninstall()
        self.assertFalse(gc.isenabled())
        self.assertEqual([shiboken6.isValid(timer) for timer in (dead, live)], [False, True])

    def test_an_expired_proxy_does_not_break_install_or_uninstall(self):
        class Gone:
            pass
        gone = Gone()
        proxy = weakref.proxy(gone)
        del gone
        with self.assertRaises(ReferenceError):
            isinstance(proxy, ui_gc.QTimer)
        ui_gc.install(APP)
        ui_gc.uninstall()
        self.assertTrue(gc.isenabled())

    def test_uninstall_order_pinned(self):
        for timers, last in (([], ["enable"]), ([ui_gc.QTimer()], [])):
            with self.subTest(timers=len(timers)):
                did = []
                own = mock.Mock(stop=lambda: did.append("stop"))
                fake = SimpleNamespace(collect=lambda: did.append("collect"), enable=lambda: did.append("enable"),
                                       get_objects=lambda: did.append("look") or timers)
                with mock.patch.object(ui_gc, "gc", fake), mock.patch.object(ui_gc, "_installed", (own, True)):
                    ui_gc.uninstall()
                self.assertEqual(did, ["stop", "collect", "look"] + last)

    def test_uninstall_without_install_changes_nothing(self):
        gc.disable()
        self.runs.clear()
        ui_gc.uninstall()
        self.assertFalse(gc.isenabled())
        self.assertEqual(self.runs, [])

    def test_neg_a_stub_app_keeps_automatic_collection(self):
        ui_gc.install(SimpleNamespace())
        self.assertTrue(gc.isenabled())
        self.assertIsNone(ui_gc._installed)


class OwnViewsTests(CollectorCase):
    def end_of_a_test(self, done, makes_a_view=True):
        """One view or none, then every cleanup of own_views with a pool that is done or not.
        Returns (the view, did the cleanups pass, collection on or off at each delete, KEPT)."""
        case, states, kept, real = unittest.TestCase(), [], [], shiboken6.delete
        own_views(case)
        face = view.FaceView(SimpleNamespace(), lambda: 0.0) if makes_a_view else None
        self.addCleanup(lambda: face is not None and shiboken6.isValid(face) and real(face))
        pool = SimpleNamespace(globalInstance=lambda: SimpleNamespace(waitForDone=lambda _ms: done))
        with mock.patch(f"{__name__}.QThreadPool", pool), mock.patch(f"{__name__}.KEPT", kept), mock.patch(
                f"{__name__}.TIMED_OUT", threading.Event()), mock.patch.object(
                shiboken6, "delete", lambda found: (states.append(gc.isenabled()), real(found))):
            passed = case.doCleanups()
        return face, passed, states, kept

    def test_every_view_is_freed_before_collection_is_on(self):
        face, passed, states, kept = self.end_of_a_test(done=True)
        self.assertEqual((passed, states, kept), (True, [False], []))
        self.assertFalse(shiboken6.isValid(face))
        self.assertTrue(gc.isenabled())

    def test_neg_a_busy_pool_keeps_every_view_and_collection_stays_off(self):
        face, passed, states, kept = self.end_of_a_test(done=False)
        self.assertEqual((passed, states), (False, []))   # the test fails, nothing is deleted
        self.assertTrue(len(kept) == 1 and kept[0] is face)
        self.assertTrue(shiboken6.isValid(face))
        self.assertFalse(gc.isenabled())

    def test_neg_a_busy_pool_without_a_view_keeps_collection_off(self):
        _none, passed, states, kept = self.end_of_a_test(done=False, makes_a_view=False)
        self.assertEqual((passed, states, kept), (False, [], []))
        self.assertFalse(gc.isenabled())

    def test_neg_a_collector_case_after_a_timeout_does_not_turn_collection_on(self):
        gc.disable()   # as the timeout left it
        self.runs.clear()
        case, late = CollectorCase(), threading.Event()
        late.set()
        with mock.patch(f"{__name__}.TIMED_OUT", late):
            try:
                with self.assertRaisesRegex(self.failureException, "left the pool busy"):
                    case.setUp()
                self.assertFalse(gc.isenabled())
            finally:
                case.doCleanups()
        self.assertFalse(gc.isenabled())
        self.assertEqual(self.runs, [])

    def test_neg_a_live_view_left_as_garbage_fails_its_test(self):
        for free in (False, True):
            with self.subTest(free=free):
                gc.disable()   # the cleanups of case go back to this: off until they end
                gc.set_threshold(1, 10**6, 10**6)   # and to this: were collection on, the next allocations would collect
                case = CollectorCase()
                case.setUp()
                face = view.FaceView(SimpleNamespace(), lambda: 0.0)
                if free:
                    shiboken6.delete(face)
                gc.disable()   # setUp turned it on
                gc.set_threshold(1, 10**6, 10**6)
                self.runs.clear()
                del face   # a cycle: it stays until somebody collects
                passed = case.doCleanups()
                gc.disable()   # else a red assert below would print a list that grows with every collection
                self.assertEqual(passed, free)
                self.assertEqual(self.runs, [], "a collection before the guard looked could free the view")
                gc.collect()


class DueTests(unittest.TestCase):
    def test_the_highest_due_generation_or_nothing(self):
        for counts, limits, expected in (((2000, 50, 50), (2000, 10, 10), []), ((2001, 0, 0), (2000, 10, 10), [0]),
                                         ((2001, 11, 10), (2000, 10, 10), [1]), ((2001, 10, 11), (2000, 10, 10), [2]),
                                         ((2001, 11, 11), (2000, 10, 10), [2]), ((9999, 99, 99), (0, 10, 10), [])):
            with self.subTest(counts=counts, limits=limits):
                collected = []
                with mock.patch.object(ui_gc, "gc", SimpleNamespace(
                        get_count=lambda: counts, get_threshold=lambda: limits, collect=collected.append)):
                    ui_gc.tick()
                self.assertEqual(collected, expected)


class Stop(Exception):
    """Ends main() at the point a test looks at."""


class StartTests(CollectorCase):
    """Every way the window starts, on a TEMP root: no lock, key store or service of this machine is touched."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root, self.seen = Path(folder.name), []
        import jarvis.run_registry as run_registry
        for patcher in (mock.patch.object(shell, "ROOT", self.root), mock.patch.object(sys, "argv", ["shell"]),
                        mock.patch.object(shell, "SAMPLE_LOCK", self.root / "sample.lock"),
                        mock.patch.object(connect.keystore, "default", return_value=mock.Mock()),
                        mock.patch.object(run_registry, "register", return_value=None),
                        mock.patch.object(shell, "build", self.build)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, *_args, **_kwargs):
        self.seen.append((gc.isenabled(), ui_gc._installed is not None))
        if self.stop:
            raise Stop

    def restored(self):
        self.assertEqual(self.seen, [(False, True)])
        self.assertTrue(gc.isenabled())
        self.assertIsNone(ui_gc._installed)

    def test_check_start(self):
        self.stop = False
        self.assertEqual(shell.main(["--check"]), 0)
        self.restored()

    def test_shots_start(self):
        self.stop = True
        with self.assertRaises(Stop):
            shell.main(["--shots", str(self.root / "shots")])
        self.restored()

    def test_a_refused_start_restores_too(self):
        self.stop = True
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(shell.main(["--shots"]), 2)
        self.assertTrue(gc.isenabled())
        self.assertIsNone(ui_gc._installed)

    def window(self, mode, address):
        self.stop = True
        choice = SimpleNamespace(mode=mode, address=address, service=SimpleNamespace(reason=""))
        with mock.patch.object(connect, "choose", return_value=choice), self.assertRaises(Stop):
            shell.main([])
        self.restored()

    def test_predator_local_window_start(self):
        self.window("local", "")

    def test_nitro_remote_window_start(self):
        self.window("remote", "100.64.0.5")


if __name__ == "__main__":
    unittest.main()
