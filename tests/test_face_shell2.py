"""FACESHELL2: the window shell - three fixed states, ring, reader, full; hosts components only."""
from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess  # nosec B404 - runs `python -m jarvis.face.shell --shots` offscreen
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import SIGNAL, QCoreApplication, QEvent, QLockFile, QMetaObject, QObject, QPoint, QPointF, Qt, QtMsgType, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine, QQmlProperty  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis.face import geometry, shell, view  # noqa: E402
import jarvis.run_registry as run_registry  # noqa: E402
from tests.helpers import CHECK_FLOOR_MS, wait_until  # noqa: E402
from tests.loose_wrappers import class_name  # noqa: E402
from tests.test_face_talk_flow import FakeMic  # noqa: E402

_APP = QApplication.instance() or QApplication([])
ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml"
AREAS = [(0, 0, 1920, 1040)]
AREAS2 = [(0, 0, 1920, 1040), (1920, 0, 1920, 1040)]                              # primary + a right screen
CLICKABLE = {"ringArea", "quitItem", "fullButton", "shrinkButton", "closeButton",
             "cardDrag"}   # every shell control


def pump(ms: int = 30) -> None:
    QTest.qWait(ms)


def frame(case, win) -> None:
    """WAITSMALL1: wait for the window's next rendered frame (queued events, polish and sync ran); bounded, fails the test."""
    spy = QSignalSpy(win, SIGNAL("frameSwapped()"))
    win.update()
    case.assertTrue(spy.wait(CHECK_FLOOR_MS), "no frame rendered")


def geo(win) -> tuple:
    return (win.x(), win.y(), win.width(), win.height())


def long_service():
    """Enough rows that the reading view can really scroll."""
    rows = tuple(view.port.Row(f"r{i}", "text", "JARVIS", "", f"Satır {i} " * 20, "09:24") for i in range(40))
    return view.port.FakeService([view.port.ViewModel(rows, "idle", "Proje · Konu", "yazili", "reader")])


def link_service():
    """One turn with a rendered link (Blocks.qml linkArea)."""
    rows = (view.port.Row("j1", "text", "JARVIS", "", "Bak: [örnek](https://example.invalid/a)", "09:24"),)
    return view.port.FakeService([view.port.ViewModel(rows, "idle", "Proje · Konu", "yazili", "reader")])


def talk_service():
    """The sample service plus an upload, so the face offers talk (ASTRAFIX6: on the disc itself)."""
    service = shell.sample_service()
    service.upload = lambda kind, name, data: None
    return service


def walk(item):
    """Every item under item; list delegates are only visual children."""
    yield item
    for child in item.childItems():
        yield from walk(child)


HOSTED = ("ReadingView", "Composer", "StatusRing", "RightPane", "TopicRail")   # hosted components own their controls and their tests


class ShellTests(unittest.TestCase):
    def setUp(self) -> None:
        self.warnings: list[str] = []
        self.engine = QQmlApplicationEngine()
        self.engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        previous = qInstallMessageHandler(self._message)
        self.addCleanup(qInstallMessageHandler, previous)
        self.store = shell.MemoryStore()
        service = (long_service() if "scroll" in self._testMethodName
                   else link_service() if "link" in self._testMethodName
                   else talk_service() if "grown" in self._testMethodName else shell.sample_service())
        self.win, self.face = shell.build(self.engine, service, lambda: 0.0, self.store, AREAS, 1.0, sample=True)
        self.win.setProperty("reducedMotion", True)
        self.addCleanup(self._close)
        self.win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(self.win))
        frame(self, self.win)

    def _message(self, kind, _context, text) -> None:
        if kind != QtMsgType.QtDebugMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", text):
            self.warnings.append(text)

    def _close(self) -> None:
        self.win.setProperty("quitting", True)
        self.win.close()
        self.engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def another(self, store, areas, start):
        """A second window from its own engine and the given store (F1, F8); closed with the test."""
        engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        win, _face = shell.build(engine, shell.sample_service(), lambda: 0.0, store, areas, 1.0,
                                 sample=True, start=start)
        win.setProperty("reducedMotion", True)

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.addCleanup(close)
        win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        # build's go(start) animated before reducedMotion
        self.assertTrue(wait_until(lambda: not win.property("animating"), CHECK_FLOOR_MS), "animation did not end")
        frame(self, win)
        return win

    def tearDown(self) -> None:
        self.assertEqual([], self.warnings)              # negative 1: zero QML warnings in every state

    def item(self, name: str):
        found = self.win.findChild(QObject, name)
        self.assertIsNotNone(found, name)
        return found

    def go(self, name: str) -> None:
        self.assertTrue(self.win.go(name))
        frame(self, self.win)
        self.assertEqual(name, self.win.property("shellState"))

    def at(self, name: str, dx: int = 0):
        item = self.item(name)
        return item.mapToScene(QPointF(item.width() / 2 + dx, item.height() / 2)).toPoint()

    def click(self, name: str, button=Qt.MouseButton.LeftButton) -> None:
        self.assertTrue(self.item(name).isVisible(), name)
        QTest.mouseClick(self.win, button, Qt.KeyboardModifier.NoModifier, self.at(name))
        frame(self, self.win)

    def rect(self, name: str) -> tuple:
        r = shell.rects(AREAS, 1.0, self.store.load(), self.store.load_card()["slot"])[name]
        return (r["x"], r["y"], r["width"], r["height"])

    def visible_controls(self) -> set:
        """Nearest named owner of every visible interactive item the shell itself draws (F7)."""
        found = set()

        def visit(item):
            if (not item.isVisible() or item.objectName() == "footer"
                    or class_name(item).split("_")[0] in HOSTED):
                return
            if item.inherits("QQuickMouseArea") or item.inherits("QQuickAbstractButton"):
                owner = item
                while owner is not None and not owner.objectName():
                    owner = owner.parentItem()
                found.add(owner.objectName() if owner is not None else "<unnamed>")
            for child in item.childItems():
                visit(child)
        visit(self.win.contentItem())
        return found

    def test_states_are_fixed_rects_and_an_outside_resize_is_put_back(self) -> None:
        for name in ("ring", "reader", "full", "reader"):
            with self.subTest(state=name):
                self.go(name)
                self.assertEqual(self.rect(name), geo(self.win))
                self.assertEqual(self.win.minimumWidth(), self.win.maximumWidth())
                self.assertEqual(self.win.minimumHeight(), self.win.maximumHeight())
                self.assertTrue(self.win.flags() & Qt.WindowType.FramelessWindowHint)
                self.assertFalse(self.win.flags() & Qt.WindowType.WindowMaximizeButtonHint)
                self.win.setProperty("width", self.win.width() + 50)
                pump(50)  # real wait: absence check - the put-back ends where it started and no signal marks it
                self.assertEqual(self.rect(name), geo(self.win))
        self.assertFalse(self.win.go("bogus"))           # negative 3: an unknown state is refused
        self.assertEqual("reader", self.win.property("shellState"))

    def test_a_change_while_animating_is_taken_at_once(self) -> None:
        self.win.setProperty("reducedMotion", False)
        self.assertTrue(self.win.go("full"))
        self.assertTrue(self.win.property("animating"))
        self.assertTrue(self.win.go("ring"))
        self.assertIsNone(self.win.property("pending"))         # MOTIONWIN1: no queue
        self.assertEqual("ring", self.win.property("shellState"))
        self.assertTrue(self.win.property("animating"))         # only the picture is still on its way
        self.assertTrue(wait_until(lambda: self.win.property("shellState") == "ring"
                                   and not self.win.property("animating"), CHECK_FLOOR_MS))
        self.assertFalse(self.win.property("animating"))
        self.assertEqual(self.rect("ring"), geo(self.win))

    def test_a_ring_drag_while_animating_neither_moves_nor_saves_nor_clicks(self) -> None:
        self.win.setProperty("reducedMotion", False)
        self.assertTrue(self.win.go("ring"))
        self.assertTrue(self.win.property("animating"))
        QTest.mousePress(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.at("ringArea"))
        QTest.mouseMove(self.win, self.at("ringArea", 30))
        _APP.processEvents()                                    # deliver the move while the animation still runs
        QTest.mouseRelease(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                           self.at("ringArea", 30))
        self.assertTrue(self.win.property("animating"))
        self.assertIsNone(self.store.load())                    # F3: no save from a drag during the animation
        self.assertTrue(wait_until(lambda: not self.win.property("animating"), CHECK_FLOOR_MS))
        self.assertEqual("ring", self.win.property("shellState"))   # the drag was not a click
        self.assertEqual(self.rect("ring"), geo(self.win))

    def test_a_grown_ring_window_drag_saves_the_disc_and_does_not_jump(self) -> None:
        self.face.setDictation(FakeMic, True)                      # the talk button grows the ring window up
        frame(self, self.win)
        self.go("ring")
        rows = shell.sample_service().views[0].rows + (view.port.Row("j2", "text", "JARVIS", "", "Rapor hazır.", "09:25"),)
        self.face._service.views = [view.port.ViewModel(rows, "idle", "Proje · Konu", "yazili", "reader", link="ok")]
        self.face.refresh()                                        # K74: a reply no turn of this device asked for ...
        frame(self, self.win)
        ring = self.item("ringView")
        self.assertEqual(0, ring.property("growLeft"))             # ... shows no strip (ORCH-FACECILA4DFIX2 F1)
        real_send, slots = self.face._service.send, view.port.Command.__slots__

        def send(command, *a):                                     # FACECILA4E T4: a service that gives a receipt
            got = real_send(command, *a)
            if type(got) is view.port.Command and command.get("name") == "send_text":
                return view.port.Command(**{**{s: getattr(got, s) for s in slots}, "entry_id": "in:pc:t-000000009"})
            return got
        self.face._service.send = send
        self.face.textEdited("Rapor?")                             # the turn this device sent through the composer ...
        self.face.send()
        self.assertEqual("in:pc:t-000000009", self.face._await_turn)
        rows += (view.port.Row("reply:t-000000009", "text", "JARVIS", "", "Rapor hazır.", "09:26"),)
        self.face._service.views = [view.port.ViewModel(rows, "idle", "Proje · Konu", "yazili", "reader")]
        self.face.refresh()                                        # ... its reply in the ring shows the strip: growLeft
        wait_until(lambda: ring.property("growLeft") > 0, CHECK_FLOOR_MS)
        frame(self, self.win)
        left, up = ring.property("growLeft"), ring.property("growUp")
        self.assertGreater(left, 0)
        self.assertEqual(0, up)   # ASTRAFIX6: only the mini box grows up; the strip grows left

        def grown():
            x, y, w, h = self.rect("ring")
            return (x - left, y - up, w + left, h + up)

        self.assertEqual(grown(), geo(self.win))                   # FaceWindow.ringRect: the disc rect plus the growth
        QTest.mousePress(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.at("ringArea"))
        for step in (-4, -12, -30):
            QTest.mouseMove(self.win, self.at("ringArea", step) + QPoint(0, step))   # up and left: y is checked too
            frame(self, self.win)
        before = geo(self.win)
        self.assertNotEqual(grown()[:2], before[:2])               # the drag moved the window on both axes
        self.assertNotEqual(grown()[1], before[1])
        QTest.mouseRelease(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.at("ringArea"))
        pump(50)  # real wait: absence check - the window must not jump after the drag and no signal marks it
        self.assertEqual("ring", self.win.property("shellState"))  # the drag was not a click
        self.assertEqual((before[0] + left, before[1] + up), tuple(self.store.load()))   # the disc's top left
        self.assertEqual(before, geo(self.win))                    # the snap after the save does not jump
        self.assertEqual(grown(), geo(self.win))
        QMetaObject.invokeMethod(self.win, "snap")                 # the saved place is the one a later snap returns to
        pump(10)  # real wait: absence check - the snap keeps the window where it is and no signal marks it
        self.assertEqual(before, geo(self.win))

    def test_reader_and_full_follow_the_ring_to_its_screen(self) -> None:
        win = self.another(shell.MemoryStore((2500, 100)), AREAS2, "ring")
        for name in ("ring", "reader", "full", "reader"):
            with self.subTest(state=name):
                self.assertTrue(win.go(name))
                frame(self, win)
                r = geometry.rect(name, AREAS2, 1.0, (2500, 100), slot="center")
                self.assertEqual((r.x, r.y, r.width, r.height), geo(win))
                self.assertGreaterEqual(win.x(), 1920)           # F1: the secondary screen, not the primary

    def test_reduced_motion_is_instant(self) -> None:
        self.win.go("full")
        self.assertFalse(self.win.property("animating"))
        self.assertEqual(self.rect("full"), geo(self.win))

    def test_only_the_ring_is_on_top(self) -> None:
        for name, on_top in (("ring", True), ("reader", False), ("full", False), ("ring", True)):
            with self.subTest(state=name):
                self.go(name)
                self.assertEqual(on_top, bool(self.win.flags() & Qt.WindowType.WindowStaysOnTopHint))

    def test_ring_click_opens_the_reader_and_a_drag_moves_and_saves(self) -> None:
        self.go("ring")
        self.assertEqual((geometry.RING,) * 2, (self.win.width(), self.item("ringArea").width()))  # F5-3: 76 hit
        self.assertTrue(self.item("dockRing").isVisible())
        self.assertIsNone(self.win.findChild(QObject, "ringMic"))     # ASTRAFIX6: no separate talk button
        self.assertEqual("JARVIS'i Kapat", self.item("quitItem").property("text"))
        start = self.at("ringArea")
        QTest.mousePress(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        for step in (4, 12, 30):
            QTest.mouseMove(self.win, self.at("ringArea", step - 0))
            frame(self, self.win)
        QTest.mouseRelease(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.at("ringArea"))
        wait_until(lambda: self.store.load() is not None and self.rect("ring") == geo(self.win), CHECK_FLOOR_MS)
        self.assertEqual("ring", self.win.property("shellState"))   # a drag is not a click
        self.assertIsNotNone(self.store.load())
        self.assertEqual(self.rect("ring"), geo(self.win))
        self.click("ringArea")
        self.assertEqual("reader", self.win.property("shellState"))

    def test_a_ring_saved_off_every_screen_comes_back_at_the_default_corner(self) -> None:
        default = shell.rects(AREAS, 1.0, None)["ring"]
        self.assertEqual(default, shell.rects(AREAS, 1.0, (99999, -99999))["ring"])
        self.assertEqual((100, 100), tuple(shell.rects(AREAS, 1.0, (100, 100))["ring"][k] for k in "xy"))
        win = self.another(shell.MemoryStore((99999, -99999)), AREAS, "ring")   # F8: a fresh start, same store
        self.assertEqual("ring", win.property("shellState"))
        self.assertEqual((default["x"], default["y"]), (win.x(), win.y()))

    def composer(self):
        return self.item("footer").childItems()[0]

    def test_reader_layout(self) -> None:
        self.assertEqual(self.rect("reader"), geo(self.win))
        self.assertEqual(768, self.win.width())  # ASTRAFIX5 card on 1920x1040 (was 760)
        self.assertEqual(56, self.item("header").height())
        self.assertEqual(20, self.item("panel").property("radius"))
        self.assertEqual((720, 8), (self.composer().width(), self.composer().y()))  # 736 column clamps in a 768 card
        self.assertEqual(20, self.item("footer").height() - self.composer().height() - 8)
        self.assertTrue(self.item("sampleTag").isVisible())
        for name in ("headerMark", "focusLabel", "statusDot", "statusWord"):
            self.assertTrue(self.item(name).isVisible(), name)

    def test_card_shadow_layers_only_in_reader(self) -> None:
        panel = self.item("panel")
        self.assertEqual(1, QQmlProperty.read(panel, "border.width"))
        layers = [child for child in self.win.contentItem().childItems()
                  if child.property("modelData") in ("shadow_card_", "shadow_card_2_")]
        self.assertEqual(2, len(layers))
        for layer, dy, blur, alpha in zip(layers, (18, 2), (70, 8), (102, 56)):
            self.assertTrue(layer.isVisible())
            self.assertEqual((panel.x(), panel.y(), panel.width(), panel.height()),
                             (layer.x(), layer.y(), layer.width(), layer.height()))
            offset = layer.property("offset")
            self.assertEqual((0, dy, blur, 20), (offset.x(), offset.y(), layer.property("blur"), layer.property("radius")))
            self.assertEqual((2, 6, 23, alpha), layer.property("color").getRgb())
        for state in ("full", "ring"):
            self.go(state)
            self.assertFalse(any(layer.isVisible() for layer in layers))

    def test_full_layout(self) -> None:
        self.go("full")
        self.assertEqual(self.rect("full"), geo(self.win))
        self.assertEqual(736, self.composer().width())
        self.assertEqual(0, self.item("panel").property("radius"))
        self.assertEqual("Pencereye dön", self.item("fullButton").property("label"))
        for name in ("railSlot", "paneSlot"):                              # 1920 wide: rail and pane both fit
            self.assertTrue(self.item(name).property("active"), name)
            self.assertIsNotNone(self.item(name).property("item"), name)
        narrow = self.another(shell.MemoryStore(), [(0, 0, 1280, 800)], "full")
        self.assertTrue(narrow.findChild(QObject, "railSlot").property("active"))
        self.assertIsNotNone(narrow.findChild(QObject, "railSlot").property("item"))
        self.assertTrue(narrow.findChild(QObject, "paneSlot").property("active"))
        narrow = self.another(shell.MemoryStore(), [(0, 0, 800, 800)], "full")
        self.assertFalse(narrow.findChild(QObject, "railSlot").property("active"))
        self.assertIsNone(narrow.findChild(QObject, "railSlot").property("item"))
        self.assertFalse(narrow.findChild(QObject, "paneSlot").property("active"))

    def test_closing_reader_or_full_returns_to_the_ring(self) -> None:
        for name in ("reader", "full"):
            with self.subTest(state=name):
                self.go(name)
                self.win.close()
                wait_until(lambda: self.win.property("shellState") == "ring", CHECK_FLOOR_MS)
                self.assertEqual("ring", self.win.property("shellState"))
                self.assertTrue(self.win.isVisible())

    def test_a_link_click_copies_the_address_and_never_opens_it(self) -> None:
        QGuiApplication.clipboard().setText("")
        link = next(i for i in walk(self.win.contentItem()) if i.objectName() == "linkArea" and i.isVisible())
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         link.mapToScene(QPointF(link.width() / 2, link.height() / 2)).toPoint())
        wait_until(lambda: QGuiApplication.clipboard().text() == "https://example.invalid/a", CHECK_FLOOR_MS)
        self.assertEqual("https://example.invalid/a", QGuiApplication.clipboard().text())
        self.assertEqual("Bağlantı kopyalandı", self.item("copyNotice").property("text"))
        self.assertTrue(self.item("copyNotice").isVisible())

    def test_a_kopyala_click_copies_the_turn_text(self) -> None:
        self.go("reader")
        QGuiApplication.clipboard().setText("")
        button = next(b for b in walk(self.win.contentItem())
                      if b.objectName() == "copyButton" and b.isVisible())
        turn = button
        while turn.property("entryId") is None:
            turn = turn.parentItem()
        text = self.face.copy_text(turn.property("entryId"))
        self.assertIsInstance(text, str)
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint())
        wait_until(lambda: QGuiApplication.clipboard().text() == text, CHECK_FLOOR_MS)
        self.assertEqual(text, QGuiApplication.clipboard().text())
        self.assertEqual("Kopyalandı", self.item("copyNotice").property("text"))
        self.assertTrue(self.item("copyNotice").isVisible())
        self.assertEqual(text, self.face.copyText(turn.property("entryId")))  # the slot still returns the text

    def test_an_unknown_or_earlier_entry_copies_nothing(self) -> None:
        self.go("reader")
        self.face._texts["empty"] = ""                     # a known turn with no text copies nothing either
        for entry in ("empty", "missing", "", view.EARLIER_ID, "j1 ", "J1", "j1\x00", "ｊ1"):
            with self.subTest(entry=entry):
                QGuiApplication.clipboard().setText("keep")
                self.win.setProperty("notice", "")
                self.assertEqual("", self.face.copyText(entry))
                frame(self, self.win)
                self.assertEqual("keep", QGuiApplication.clipboard().text())
                self.assertEqual("", self.win.property("notice"))

    def find(self, item, kinds):
        if class_name(item).split("_")[0] in kinds:
            return item
        for child in item.childItems():
            hit = self.find(child, kinds)
            if hit is not None:
                return hit
        return None

    def test_full_then_ring_then_click_gives_the_reader_back_with_scroll_and_draft(self) -> None:
        field = self.find(self.composer(), {"QQuickTextArea", "QQuickTextEdit", "QQuickTextField"})
        flick = self.find(self.item("panel"), {"QQuickListView", "QQuickFlickable"})
        self.assertIsNotNone(field)
        self.assertIsNotNone(flick)
        field.setProperty("text", "taslak metin")
        flick.setProperty("contentY", flick.property("contentY") - 300.0)   # up: the view stops following the end
        frame(self, self.win)
        scrolled = flick.property("contentY")
        self.click("fullButton")
        self.click("shrinkButton")
        self.assertEqual("ring", self.win.property("shellState"))
        self.click("ringArea")
        self.assertEqual("reader", self.win.property("shellState"))
        self.assertEqual("taslak metin", field.property("text"))
        self.assertEqual(scrolled, flick.property("contentY"))

    def test_only_allow_listed_controls_are_visible(self) -> None:
        for name, allowed in (("reader", {"fullButton", "shrinkButton", "closeButton", "cardDrag"}),
                              ("ring", {"ringArea"}), ("full", {"fullButton", "shrinkButton", "closeButton"})):
            with self.subTest(state=name):
                self.go(name)
                self.assertEqual(allowed, self.visible_controls())


SHELL_QML = ("FaceWindow.qml", "Header.qml", "RingWindow.qml", "ServiceOff.qml")
NAMES = {"faceWindow", "panel", "railSlot", "paneSlot", "copyNotice", "footer", "ringView",
         "ringArea", "ringMenu", "quitItem", "header", "headerMark", "focusLabel", "statusDot",
         "statusWord", "sampleTag", "warmChip", "brainChip", "brainMenu", "brainScroll", "brainNotice", "brainEntry", "fullButton", "shrinkButton", "closeButton", "cardDrag","exportDialog", "attachFileDialog",
         "serviceOff", "serviceOffText", "serviceStart", "ctlPopup", "ctlQuestion",
         "ctlBusy", "ctlYes", "ctlNo",
         "alertStrip", "alertText", "alertSeen"}


class StaticTests(unittest.TestCase):
    def test_qml_contract(self) -> None:
        for name in SHELL_QML:
            text = (QML / name).read_text(encoding="utf-8")
            with self.subTest(file=name):
                self.assertEqual(len(re.findall(r"\bText\s*\{", text)), text.count("Text.PlainText"))
                for banned in ("Timer", "startSystemResize", "MaximizeButtonHint",
                               "openUrlExternally", "Qt.resolvedUrl(\"http"):
                    self.assertNotIn(banned, text)
                self.assertNotIn("pressandhold", text.lower())   # F10: any spelling
        face = (QML / "FaceWindow.qml").read_text(encoding="utf-8")
        self.assertIn("Easing.BezierSpline", face)
        self.assertIn("motion_window", face)

    def test_every_control_is_named_for_accessibility_and_44_px(self) -> None:
        def block(text, pos):                                   # (start, text) of the block enclosing pos
            depth, i = 0, pos - 1
            while i >= 0 and not (text[i] == "{" and depth == 0):
                depth += {"}": 1, "{": -1}.get(text[i], 0)
                i -= 1
            depth, j = 0, i
            while True:
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                if depth == 0:
                    return i, text[i:j + 1]
                j += 1
        for name in ("Header.qml", "RingWindow.qml"):
            text = (QML / name).read_text(encoding="utf-8")
            self.assertIn("readonly property int hit: 44", text)
            if name == "RingWindow.qml":
                self.assertIn("readonly property int ringHit: t.size_ring + 2 * t.space_4", text)
            for m in re.finditer(r"\bMouseArea\s*\{", text):
                start, owner = block(text, m.start())
                with self.subTest(file=name, at=start):
                    self.assertIn("Accessible.name", owner)
                    if start != text.index("{"):                 # the ring root is the 72 px ring itself
                        self.assertRegex(owner, r"\bheight:\s*\w+\.hit\b")
                        self.assertRegex(owner, r"\bwidth:[^\n]*\b\w+\.hit\b")
        ring = (QML / "RingWindow.qml").read_text(encoding="utf-8")
        _, quit_item = block(ring, ring.index('objectName: "quitItem"'))
        self.assertIn("Accessible.name", quit_item)
        self.assertIn("implicitHeight: ring.hit", quit_item)    # F10: the menu row is 44 px too

    def test_object_names_are_exactly_the_allow_list(self) -> None:
        found = set()
        for name in SHELL_QML:
            found |= set(re.findall(r'objectName:\s*"(\w+)"', (QML / name).read_text(encoding="utf-8")))
        self.assertEqual(NAMES, found)
        self.assertLessEqual(CLICKABLE, NAMES)

    def test_shell_py_reaches_talk_brain_and_network_only_through_local_service(self) -> None:
        import ast
        tree = ast.parse((ROOT / "jarvis" / "face" / "shell.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for mod in mods:
                    self.assertNotRegex(mod, r"talk_|brain_|socket|urllib|http|requests|subprocess")
                if isinstance(node, ast.ImportFrom) and node.module == "jarvis.face":
                    self.assertIn({a.name for a in node.names}, ({"geometry", "view"}, {"local_service"}))

    def test_local_service_is_an_optional_import_for_the_client_pack(self) -> None:
        # FACESHELL2FIX2: only inside main() under a try naming ImportError, so dev/face_pack can plan shell.py
        import ast
        from dev.face_pack import build as fp
        tree = ast.parse((ROOT / "jarvis" / "face" / "shell.py").read_text(encoding="utf-8"))
        found = [(t, opt) for t, opt, _ in fp._imports(tree, "jarvis.face") if t and "local_service" in t]
        self.assertEqual([("jarvis.face.local_service", True)], found)
        self.assertNotIn("local_service", vars(shell))

    def test_only_the_shell_writes_the_clipboard(self) -> None:
        face = ROOT / "jarvis" / "face"
        writers = {p.name for p in face.rglob("*") if p.suffix in (".py", ".qml")
                   and "clipboard" in p.read_text(encoding="utf-8").lower()}
        self.assertEqual({"shell.py"}, writers)


class AstraStyleTests(unittest.TestCase):
    def test_basic_style_after_application_before_engine(self):
        events = mock.Mock()
        with mock.patch.object(shell, "QApplication", events.app), \
                mock.patch.object(shell, "QQuickStyle", events.style), \
                mock.patch.object(shell, "QQmlApplicationEngine", events.engine), \
                mock.patch.object(shell, "build") as build:
            events.app.instance.return_value = None
            self.assertEqual(0, shell.main(["--check"]))
            self.assertEqual(events.mock_calls, [
                mock.call.app.instance(), mock.call.app(sys.argv[:1]),
                mock.call.style.setStyle("Basic"), mock.call.engine(),
            ])
            self.assertIs(build.call_args.args[0], events.engine.return_value)


class ShotsTests(unittest.TestCase):
    def test_refused_targets(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: [p.unlink() for p in Path(tmp).glob("*")])
        bad = ("CON", "nul.txt", "NUL .txt", "COM¹", "lpt³.txt", "CONIN$", "conout$.png", "nul.", "x ", "aux  ")
        for directory, name in ((r"\\srv\share", "ring"), ("//srv/share", "ring"), (tmp + ":ads", "ring"),
                                (r"\/srv/share", "ring"), (r"/\srv/share", "ring"), ("CON", "ring"),
                                *((os.path.join(tmp, b), "ring") for b in bad),
                                (r"\??\UNC\srv\share", "ring"), ("/??/UNC/srv/share", "ring"), (":ads", "ring"),
                                ("1:x", "ring"), (tmp + "\x00b", "ring"), (tmp, "CON"), (tmp, "nul"),
                                (tmp, "../escape"), ("", "ring")):
            with self.subTest(directory=directory, name=name):
                self.assertIsNone(shell.shots_target(directory, name))
        self.assertEqual(Path(tmp).resolve() / "ring.png", shell.shots_target(tmp, "ring"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(2, shell.main(["--shots", r"\\srv\share"]))
        self.assertIn("refused path", err.getvalue())

    def test_a_failed_save_makes_shots_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(shell, "QQuickWindow") as qw:
            qw.grabWindow.return_value.save.return_value = False
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(1, shell.main(["--shots", tmp]))  # F4: never 0 when a png was not written
        self.assertIn("save failed", err.getvalue())

    def test_shots_writes_the_three_states_and_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_CONTROLS_STYLE="Basic")
            done = subprocess.run([sys.executable, "-m", "jarvis.face.shell", "--shots", tmp],  # nosec B603
                                  cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertNotRegex(done.stderr, r"\.qml:\d+")
            self.assertEqual(["full.png", "reader.png", "ring.png"], sorted(p.name for p in Path(tmp).iterdir()))
            for p in Path(tmp).iterdir():
                self.assertGreater(p.stat().st_size, 1000, p.name)


class BusyTests(unittest.TestCase):
    # FACECONNECT1: no flag, no key and no local service -> unpaired (sample=False); sample data only on
    # --sample; every window except a local one holds the window lock. Never ROOT/talk, never LOCALAPPDATA.
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)   # a held lock file may outlive the test
        self.addCleanup(tmp.cleanup)
        self.lock_path = Path(tmp.name) / "face-sample.lock"
        for patcher in (mock.patch.object(shell, "SAMPLE_LOCK", self.lock_path),   # never ROOT/talk/state
                        mock.patch.object(shell, "SERVICE_OFF_SCREEN", False),  # LOCALOFF1 grant: the in-process fallback
                        mock.patch.object(shell.connect.keystore, "default", return_value=self.store()),
                        # WINCLOSE2: never the real build/run/shell.json
                        mock.patch.object(run_registry, "register", return_value=run_registry.Ok("")),
                        # WINTRAY2B: the single-instance gate (ROOT/talk lock, note, tray) stays off here; its own
                        # tests are test_wintray2.InstanceTests and test_winclose2 on a temp root
                        mock.patch.object(shell, "_REAL_APP", type("NoApp", (), {}))):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def store(key=None, address=None):
        store = mock.Mock()
        store.load.return_value = shell.connect.keystore.Refusal("no key") if key is None else key
        store.load_address.return_value = address
        return store

    def started(self, argv, **patches):
        """main(argv) until build: (build mock, QLockFile mock); build raises Stop so nothing is shown."""
        class Stop(Exception):
            pass
        with mock.patch.object(shell, "build", side_effect=Stop) as build,                 mock.patch.object(shell, "QLockFile", wraps=QLockFile) as lock:
            with self.assertRaises(Stop):
                shell.main(argv)
        return build, lock

    def test_a_second_unpaired_window_exits_with_a_message(self) -> None:
        from jarvis.face import local_service
        held = QLockFile(str(self.lock_path))
        self.assertTrue(held.tryLock(0))
        self.addCleanup(held.unlock)
        err = io.StringIO()
        with mock.patch.object(local_service.LocalService, "default",
                               return_value=view.port.Refusal("unavailable")),                 mock.patch.object(shell, "build", side_effect=AssertionError("built")) as build,                 contextlib.redirect_stderr(err):
            self.assertEqual(3, shell.main([]))                 # the unpaired window holds the lock too
        build.assert_not_called()
        self.assertIn(shell.BUSY, err.getvalue())

    def test_a_second_start_exits_with_a_message(self) -> None:
        err = io.StringIO()
        from jarvis.face import local_service
        with mock.patch.object(local_service.LocalService, "default",
                               return_value=view.port.Refusal("busy")), contextlib.redirect_stderr(err):
            self.assertEqual(3, shell.main([]))
        self.assertIn(shell.BUSY, err.getvalue())

    def test_a_client_pack_without_local_service_starts_unpaired(self) -> None:
        # FACESHELL2FIX2 intent kept: the face pack has no local_service -> ImportError -> still starts
        import builtins
        from jarvis.face import local_service
        real_import = builtins.__import__

        def no_local_service(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "jarvis.face" and "local_service" in (fromlist or ()):
                raise ImportError("no local_service in the client pack")
            return real_import(name, globals, locals, fromlist, level)

        with mock.patch.object(local_service.LocalService, "default") as default,                 mock.patch.object(builtins, "__import__", no_local_service):
            build, lock = self.started([])
        default.assert_not_called()
        self.assertIs(False, build.call_args.kwargs["sample"])
        self.assertIs(shell.connect.UnpairedService, type(build.call_args.args[1]))
        lock.assert_called_once_with(str(self.lock_path))

    def test_a_local_service_build_failure_starts_unpaired(self) -> None:
        from jarvis.face import local_service
        with mock.patch.object(local_service.LocalService, "default", side_effect=RuntimeError("boom")):
            build, _lock = self.started([])
        self.assertIs(False, build.call_args.kwargs["sample"])
        self.assertIs(shell.connect.UnpairedService, type(build.call_args.args[1]))

    def test_pairfactory1_unpaired_window_pairs_through_net_client_remote_service(self) -> None:
        from jarvis.face import local_service
        with mock.patch.object(local_service.LocalService, "default", return_value=None):
            build, _lock = self.started([])
        service = build.call_args.args[1]
        self.assertIs(shell.connect.UnpairedService, type(service))
        self.assertIs(shell.net_client.RemoteService, service._pair_factory)

    def test_sample_data_only_on_the_flag(self) -> None:
        from jarvis.face import local_service
        with mock.patch.object(local_service.LocalService, "default") as default:
            build, lock = self.started(["--sample"])
        default.assert_not_called()
        shell.connect.keystore.default.return_value.load.assert_not_called()
        self.assertIs(True, build.call_args.kwargs["sample"])
        self.assertIs(type(shell.sample_service()), type(build.call_args.args[1]))
        lock.assert_called_once_with(str(self.lock_path))

    def test_a_local_window_takes_no_window_lock(self) -> None:
        from jarvis.face import local_service
        local = view.port.FakeService([])
        with mock.patch.object(local_service.LocalService, "default", return_value=local):
            build, lock = self.started([])
        self.assertIs(local, build.call_args.args[1])
        self.assertIs(False, build.call_args.kwargs["sample"])
        lock.assert_not_called()

    def test_a_paired_window_opens_remote_and_names_mode_and_address(self) -> None:
        keystore = shell.connect.keystore
        shell.connect.keystore.default.return_value = self.store(keystore.DeviceKey("k" * 32), ("127.0.0.1", 8765))
        remote = view.port.FakeService([])

        class Stop(Exception):
            pass
        win = mock.MagicMock()
        win.show.side_effect = Stop
        with mock.patch.object(shell.net_client, "RemoteService", return_value=remote) as factory,                 mock.patch.object(shell, "build", return_value=(win, None)) as build,                 mock.patch.object(shell, "QLockFile", wraps=QLockFile) as lock:
            with self.assertRaises(Stop):
                shell.main([])
        factory.assert_called_once_with("127.0.0.1", 8765, "k" * 32)
        self.assertIs(remote, build.call_args.args[1])
        self.assertIs(False, build.call_args.kwargs["sample"])
        win.setProperty.assert_any_call("connectMode", "remote")
        win.setProperty.assert_any_call("connectAddress", "127.0.0.1")
        lock.assert_called_once_with(str(self.lock_path))


if __name__ == "__main__":
    unittest.main()
