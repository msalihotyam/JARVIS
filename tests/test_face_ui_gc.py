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


def own_views(case):
    """Use as `setUp = own_views` where pool workers run beside FaceViews: no automatic collection during the test,
    and every FaceView is destroyed on the test's own thread (the way tests.test_ui frees its Bridges)."""
    made, real = [], view.FaceView.__init__

    def tracked(face, *args, **kwargs):
        real(face, *args, **kwargs)
        made.append(face)

    def release():
        try:
            case.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        finally:   # a busy pool fails the test, but no view is left for its workers once collection is on again
            for face in made:
                if shiboken6.isValid(face):
                    shiboken6.delete(face)

    if gc.isenabled():
        case.addCleanup(gc.enable)   # registered first, so it runs last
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


class CollectorCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gc.set_threshold, *gc.get_threshold())
        self.addCleanup(gc.enable if gc.isenabled() else gc.disable)
        self.addCleanup(ui_gc.uninstall)
        gc.enable()
        gc.set_threshold(700, 10, 10)
        gc.collect()   # what earlier tests dropped goes here, not on a worker
        self.runs = []   # (thread, generation) of every collection
        gc.callbacks.append(self.note)
        self.addCleanup(gc.callbacks.remove, self.note)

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
        held, holds, let_go = [view.FaceView(SimpleNamespace(), lambda: 0.0)], threading.Event(), threading.Event()
        face = weakref.ref(held[0])

        def work(mine):
            holds.set()
            let_go.wait()
            del mine
            allocate()   # enough for an automatic collection, were it on

        thread = threading.Thread(target=work, args=(held.pop(),))
        thread.start()
        try:
            holds.wait()
            ui_gc.uninstall()
            self.assertIsNotNone(face(), "the worker still holds it")
            self.assertFalse(gc.isenabled())
            self.assertIsNone(ui_gc._installed)
            self.runs.clear()
        finally:
            let_go.set()
            thread.join()
        self.assertEqual(self.runs, [], "no collection on the worker")
        del thread
        gc.collect()   # here, on the UI thread
        self.assertIsNone(face())

    def test_a_view_from_before_install_does_not_keep_collection_off(self):
        old = view.FaceView(SimpleNamespace(), lambda: 0.0)   # as an earlier test module leaves one behind
        for _ in range(2):   # the second round meets timers that are marked already
            ui_gc.install(APP)
            ui_gc.uninstall()
            self.assertTrue(gc.isenabled())
        self.assertTrue(shiboken6.isValid(old))

    def test_neg_a_new_view_beside_an_old_one_keeps_collection_off(self):
        old = view.FaceView(SimpleNamespace(), lambda: 0.0)
        ui_gc.install(APP)
        new = view.FaceView(SimpleNamespace(), lambda: 0.0)
        ui_gc.uninstall()
        self.assertFalse(gc.isenabled())
        self.assertTrue(shiboken6.isValid(old) and shiboken6.isValid(new))

    def test_neg_a_new_timer_in_the_place_of_a_dead_old_one_keeps_collection_off(self):
        old = [ui_gc.QTimer() for _ in range(50)]
        ui_gc.install(APP)
        old.clear()   # their ids are free again
        new = [ui_gc.QTimer() for _ in range(50)]
        ui_gc.uninstall()
        self.assertFalse(gc.isenabled())
        self.assertEqual(len(new), 50)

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
    def test_neg_a_busy_pool_still_frees_every_view_before_collection_is_on(self):
        case = unittest.TestCase()
        own_views(case)
        face = view.FaceView(SimpleNamespace(), lambda: 0.0)
        case.addCleanup(lambda: self.assertFalse(gc.isenabled()))
        states, real = [], shiboken6.delete
        busy = SimpleNamespace(globalInstance=lambda: SimpleNamespace(waitForDone=lambda _ms: False))
        with mock.patch(f"{__name__}.QThreadPool", busy), mock.patch.object(
                shiboken6, "delete", lambda found: (states.append(gc.isenabled()), real(found))):
            with self.assertRaises(AssertionError):
                for function, args, kwargs in reversed(case._cleanups[1:]):   # all but the gc.enable registered first
                    function(*args, **kwargs)
        self.assertEqual(states, [False])
        self.assertFalse(shiboken6.isValid(face))
        self.assertEqual(case._cleanups[0][0], gc.enable)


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
