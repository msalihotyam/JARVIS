"""FACEFULLLAYOUT1B: the full layout - TopicRail | reading column | RightPane; the rail only when it fits."""
from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (  # noqa: E402
    Property, QCoreApplication, QDeadlineTimer, QEvent, QObject, QtMsgType, Signal, Slot, qInstallMessageHandler)
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis.face import shell, view  # noqa: E402
from tests import qml_contract  # noqa: E402

_APP = QApplication.instance() or QApplication([])
SOURCE = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml" / "FaceWindow.qml"
SIZES = [(1920, 1080), (1600, 900), (1280, 800)]
_SEEN: list[str] = []
_RECORD = [False]


def _audit(event: str, args: tuple) -> None:
    if _RECORD[0] and (event.split(".")[0] in ("socket", "sqlite3", "subprocess", "urllib", "http")
                       or (event == "open" and "jarvis.db" in str(args[0]))):
        _SEEN.append(event)


sys.addaudithook(_audit)


def _flush() -> None:
    """Deliver posted events and deleteLater()s now - what a short qWait did, without the clock."""
    QCoreApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _settle(win) -> None:
    """Flush, then grab one frame: grabWindow polishes every layout synchronously (no frame timer)."""
    _flush()
    assert not win.grabWindow().isNull(), "grabWindow returned a null image"
    _flush()


def _wait_for(condition, ceiling_ms: int = 5000) -> bool:
    """Turn the loop until condition() holds; the ceiling is only a bound (a pass returns at once)."""
    deadline = QDeadlineTimer(ceiling_ms)
    while not condition():
        if deadline.hasExpired():
            return bool(condition())
        _flush()
    return True


class FullFace(view.FaceView):
    """The sample face plus contract items 11-14 (pane, board, remaining, topics)."""
    paneChanged = Signal()
    boardChanged = Signal()
    remainingChanged = Signal()
    topicsChanged = Signal()

    def __init__(self, *args, **kw) -> None:  # FACECONVCTL1TFIX4: shell.build passes wall= by keyword
        super().__init__(*args, **kw)
        self.values = {"pane": {"tab": "kalanlar"}, "board": {"state": "ok", "updatedLabel": "şimdi"},
                       "remaining": {"rows": []}, "topics": {"groupLabel": "Konular", "items": []}}

    def put(self, **kw) -> None:
        for key, value in kw.items():
            self.values[key] = value
            getattr(self, key + "Changed").emit()

    pane = Property("QVariantMap", lambda s: s.values["pane"], notify=paneChanged)
    board = Property("QVariantMap", lambda s: s.values["board"], notify=boardChanged)
    remaining = Property("QVariantMap", lambda s: s.values["remaining"], notify=remainingChanged)
    topics = Property("QVariantMap", lambda s: s.values["topics"], notify=topicsChanged)
    recapAvailable = Property(bool, lambda s: False, constant=True)
    topicSwitchAvailable = Property(bool, lambda s: False, constant=True)

    @Slot(str)
    def paneTab(self, name: str) -> None:
        self.put(pane={"tab": name})

    @Slot(str)
    def topicOpen(self, _key: str) -> None:
        pass

    @Slot()
    def recap(self) -> None:
        pass


class FullLayoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.warnings: list[str] = []
        previous = qInstallMessageHandler(self._message)
        self.addCleanup(qInstallMessageHandler, previous)
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(_RECORD.__setitem__, 0, False)

    def tearDown(self) -> None:
        self.assertEqual([], self.warnings)
        self.assertEqual([], _SEEN)                  # no network, database or subprocess

    def _message(self, kind, _context, text) -> None:
        if kind != QtMsgType.QtDebugMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", text):
            self.warnings.append(text)

    def open(self, width: int, height: int, full_face: bool):
        engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        patch = mock.patch.object(shell.view, "FaceView", FullFace) if full_face else mock.patch.object(
            shell.view, "FaceView", view.FaceView)
        with patch:
            win, face = shell.build(engine, shell.sample_service(), lambda: 0.0, shell.MemoryStore(),
                                    [(0, 0, width, height)], 1.0, sample=True, start="full")
        win.setProperty("reducedMotion", True)

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            _flush()
        self.addCleanup(close)
        win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        self.assertTrue(_wait_for(lambda: not win.property("animating")), "window still animating")
        _settle(win)
        self.assertEqual("full", win.property("shellState"))
        return win, face

    def test_full_face_forwards_keyword_arguments(self) -> None:                           # FIX4 F1
        wall = lambda: 1.0  # noqa: E731
        face = FullFace(shell.sample_service(), lambda: 0.0, wall=wall)
        self.addCleanup(face.deleteLater)
        self.assertIs(wall, face._wall)

    def test_zero_warnings_at_every_size_with_and_without_items_11_to_14(self) -> None:   # negative 1
        for width, height in SIZES:
            for full_face in (True, False):
                with self.subTest(size=(width, height), full_face=full_face):
                    win, _face = self.open(width, height, full_face)
                    self.assertTrue(win.findChild(QObject, "paneSlot").property("active"))
                    self.assertIsNotNone(win.findChild(QObject, "paneTabs"))

    def test_local_and_remote_panes_reflow_independently(self):
        local, left = self.open(1920, 1080, True)
        remote, right = self.open(1100, 800, True)
        left.setConnection("local", "")
        right.setConnection("remote", "192.0.2.1")
        rows = [{"part": "Proje", "work": "uzun" * 40, "status": "sürüyor", "itemId": "a"}] * 20
        left.put(remaining={"rows": rows})
        right.put(remaining={"rows": rows})
        left.put(remaining={"rows": []})
        for win, width, overflow in ((local, 384, False), (remote, 284, True)):
            self.assertFalse(win.grabWindow().isNull())  # polish the nested columns before reading the bar
            pane = win.findChild(QObject, "paneSlot")
            self.assertEqual(pane.width(), width)
            tab = pane.findChild(QObject, "remainingTab")
            scroll = tab.parentItem()
            while not scroll.inherits("QQuickScrollView"):
                scroll = scroll.parentItem()
            self.assertEqual(scroll.property("contentWidth"), scroll.property("availableWidth"))
            self.assertEqual(tab.width(), scroll.property("availableWidth"))
            self.assertLessEqual(tab.width(), width)
            bars = [item for item in scroll.childItems() if item.inherits("QQuickScrollBar")]
            self.assertEqual(len(bars), 2)
            vertical = next(item for item in bars if item.property("vertical"))
            horizontal = next(item for item in bars if item.property("horizontal"))
            self.assertFalse(horizontal.isVisible())
            self.assertEqual(vertical.isVisible(), overflow, (width, tab.height(), scroll.height(), vertical.property("size")))
            if overflow:
                self.assertEqual(vertical.width(), 44)
                thumb = vertical.property("contentItem")
                self.assertEqual(thumb.width(), 6)
                self.assertEqual(thumb.property("color").name(), win.property("t")["color_scroll"].lower())
                self.assertIsNone(vertical.property("background"))

    def test_columns_at_1920_rail_rest_pane(self) -> None:                                  # acc 1, negative 2
        win, _face = self.open(1920, 1080, True)
        panel = win.findChild(QObject, "panel")
        rail = win.findChild(QObject, "railSlot")
        pane = win.findChild(QObject, "paneSlot")
        footer = win.findChild(QObject, "footer")
        width = panel.property("width")
        self.assertTrue(rail.property("active"))
        self.assertIsNotNone(win.findChild(QObject, "topicRail"))
        self.assertEqual((0.0, 300.0), (rail.property("x"), rail.property("width")))
        self.assertEqual((width - 384, 384.0), (pane.property("x"), pane.property("width")))
        self.assertEqual((300.0, width - 684), (footer.property("x"), footer.property("width")))
        composer = footer.childItems()[0]
        self.assertEqual(736.0, composer.width())
        self.assertAlmostEqual(300 + (width - 684) / 2, footer.property("x") + composer.x() + composer.width() / 2)

    def test_one_top_row_rail_header_and_pane_share_y0(self) -> None:                     # FACECILA1 F36
        for width, height in ((1920, 1080), (1920, 1200)):
            with self.subTest(size=(width, height)):
                win, _face = self.open(width, height, True)
                panel = win.findChild(QObject, "panel").property("width")
                rail, pane = win.findChild(QObject, "railSlot"), win.findChild(QObject, "paneSlot")
                header = win.findChild(QObject, "header")
                self.assertEqual((0.0, 0.0), (rail.property("y"), pane.property("y")))
                self.assertEqual((300.0, 0.0, panel - 684),
                                 (header.property("x"), header.property("y"), header.property("width")))
                cells = [win.findChild(QObject, n).property("height") for n in ("header", "railHeader", "paneHeader")]
                self.assertEqual([68.0] * 3, cells)

    def test_rail_not_created_below_threshold_pane_stays(self) -> None:                     # acc 3, negative 2
        for width, rail_on in ((800, False), (801, True), (959, True), (960, True),
                               (1280, True), (1600, True), (1628, True), (1920, True)):
            with self.subTest(width=width):
                win, _face = self.open(width, 900, True)
                self.assertEqual(rail_on, win.findChild(QObject, "railSlot").property("active"))
                self.assertEqual(rail_on, win.findChild(QObject, "topicRail") is not None)
                self.assertEqual(width >= 960, win.findChild(QObject, "paneSlot").property("active"))
                if not rail_on:
                    self.assertEqual(0.0, win.findChild(QObject, "footer").property("x"))

    def test_pane_wiring_remaining_and_board(self) -> None:                                 # acc 2
        win, face = self.open(1920, 1080, True)
        self.assertIsNotNone(win.findChild(QObject, "remainingTab"))
        face.put(pane={"tab": "konveyor"})
        _settle(win)
        self.assertIsNone(win.findChild(QObject, "remainingTab"))
        self.assertTrue(win.findChild(QObject, "paneBodyKonveyor").property("active"))
        self.assertIsNotNone(win.findChild(QObject, "paneBodyKonveyor").property("item"))

    def test_1000_tab_switches_do_not_grow_objects(self) -> None:                           # negative 3
        win, face = self.open(1920, 1080, True)
        for tab in ("konveyor", "kalanlar"):                                               # warm-up
            face.paneTab(tab)
            _settle(win)
        before = len(win.findChildren(QObject))
        for i in range(1000):
            face.paneTab("konveyor" if i % 2 == 0 else "kalanlar")
            if i % 50 == 0:
                _flush()
        _settle(win)
        self.assertEqual(before, len(win.findChildren(QObject)))

    def test_reader_unchanged(self) -> None:                                                 # acc 4
        win, _face = self.open(1920, 1080, True)
        self.assertTrue(win.go("reader"))
        self.assertTrue(_wait_for(lambda: win.width() == 768), win.width())  # the resize lands as a queued geometry event
        _settle(win)
        self.assertEqual("reader", win.property("shellState"))
        self.assertEqual(768, win.width())  # ASTRAFIX5 card on 1920x1080 (was 760)
        for name in ("railSlot", "paneSlot"):
            self.assertFalse(win.findChild(QObject, name).property("active"), name)
        footer = win.findChild(QObject, "footer")
        self.assertEqual((0.0, 752.0), (footer.property("x"), footer.property("width")))

    def test_static_contract(self) -> None:                                                 # negative 4
        text = SOURCE.read_text(encoding="utf-8")
        self.assertEqual([], qml_contract.check_file(SOURCE))
        for banned in ("console.log", "Timer", "onPressAndHold"):
            self.assertNotIn(banned, text)


if __name__ == "__main__":
    unittest.main()
