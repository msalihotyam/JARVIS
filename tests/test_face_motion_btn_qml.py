"""MOTIONBTN1: soft motion of the buttons, the mode pill, the status word and the ring dock.

The state changes at once and only the picture follows. The microphone state is never faded or late.
"""
from __future__ import annotations

import os
import re
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (Property, QCoreApplication, QEvent, QObject, QPoint, QPointF, QRectF, QSizeF, Qt, QTimer, QUrl,
                            Signal, Slot)
from PySide6.QtGui import QColor, QWindow
from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent, QQmlEngine, QQmlProperty
from PySide6.QtQuick import QQuickItem  # noqa: F401  lets the tests read items as items
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import jarvis.face.view  # noqa: F401  registers the Theme singleton
from jarvis.face import tokens

QML_DIR = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
OWNED = ("Header", "ModeSwitch", "TalkButton", "StatusRing", "Composer", "RingDock", "AnswerStrip")
SLOW, WAIT_S = 2000, 20.0
REST = (1.0, 1.0, 0.0, 0.0)
COMPOSER = {"state": "idle", "text": "", "canSend": False, "sendReason": "", "talkLabel": "", "elapsed": "0:03",
            "mode": "sesli", "corrections": 0}

BAR = b"""
import QtQuick
import QtQuick.Window
Window {
    width: 800; height: 420; visible: true
    property bool reducedMotion: false
    Header { full: true; panelWidth: 800; width: 800 }
    Composer { objectName: "composer"; variant: "full"; width: 736; anchors.bottom: parent.bottom }
}
"""
DOCK = b"""
import QtQuick
import QtQuick.Window
Window {
    width: 640; height: 360; visible: true
    property bool reducedMotion: false
    property int opened: 0
    RingDock { objectName: "dock"; anchors.right: parent.right; anchors.bottom: parent.bottom
               onAnswerOpened: parent.Window.window.opened += 1 }
}
"""
# BAR with two animations that belong to no drawn item: one of the window, one of an item in it.
STRAY = BAR.replace(b"    Header {", b"""    property QtObject held: ColorAnimation { objectName: "strayWindow"; duration: 60000 }
    Item { ColorAnimation { objectName: "strayItem"; duration: 60000 } }
    Header {""")
GROW = DOCK.replace(b"width: 640; height: 360", b"width: 120 + Math.ceil(dock.stripWidth); height: 360"
                    ).replace(b"RingDock {", b"RingDock { id: dock;")         # as wide as its strip, like RingWindow
# The window of the ring state: the hit square plus the growth that RingWindow.qml itself asks for (its own lines).
_GROWTH = re.search(r"readonly property int growLeft:.*?readonly property int growUp:[^\n]*",
                    (QML_DIR / "RingWindow.qml").read_text(encoding="utf-8"), re.S)[0].encode()
RING = DOCK.replace(b"width: 640; height: 360", b"""readonly property var t: face.tokens
    readonly property int hitSquare: t.size_ring + 2 * t.space_4
    """ + _GROWTH + b"""
    width: hitSquare + growLeft; height: hitSquare + growUp""").replace(
        b"RingDock {", b"RingDock { id: dock; frameMargin: parent.Window.window.t.space_4;")


def _prop(name: str, signal):
    return Property("QVariant", lambda self: self.values[name], notify=signal)


class Face(QObject):
    changed, ringChanged, statusChanged = Signal(), Signal(), Signal()

    def __init__(self, colours: dict) -> None:
        super().__init__()
        self.calls: list = []
        self.values = {
            "tokens": colours, "ring": "idle", "link": "live", "status": None, "focusLabel": "", "composer": COMPOSER,
            "talkAvailable": True, "talkReady": True, "talkHint": "", "attachAvailable": True,
            "fileAttachAvailable": True, "levels": [], "draftChips": [], "shotBusy": False, "speechAvailable": True,
            "speaking": False, "readAloudAvailable": True, "phoneReady": False, "composerCursor": -1,
            "speakEntry": "", "cards": [], "notices": []}

    ring = _prop("ring", ringChanged)
    status = _prop("status", statusChanged)
    for _name in ("tokens", "link", "focusLabel", "composer", "talkAvailable", "talkReady", "talkHint",
                  "attachAvailable", "fileAttachAvailable", "levels", "draftChips", "shotBusy", "speechAvailable",
                  "speaking", "readAloudAvailable", "phoneReady", "composerCursor", "speakEntry", "cards", "notices"):
        locals()[_name] = _prop(_name, changed)
    del _name

    def put(self, name: str, value) -> None:
        self.values[name] = value
        {"ring": self.ringChanged, "status": self.statusChanged}.get(name, self.changed).emit()

    def mic(self, state: str, **more) -> None:
        self.put("composer", {**self.values["composer"], "state": state, **more})

    @Slot(str)
    def talkToggle(self, source: str) -> None:
        self.calls.append(("talkToggle", source))

    @Slot(str)
    def modeSet(self, key: str) -> None:
        self.calls.append(("modeSet", key))
        self.put("composer", {**self.values["composer"], "mode": key})

    @Slot(str)
    def textEdited(self, text: str) -> None:
        self.calls.append(("textEdited", text))

    @Slot()
    def send(self) -> None:
        self.calls.append(("send",))

    @Slot()
    def talkCancel(self) -> None:
        self.calls.append(("talkCancel",))

    @Slot()
    def undoCorrections(self) -> None:
        self.calls.append(("undoCorrections",))

    @Slot()
    def attachScreenshot(self) -> None:
        self.calls.append(("attachScreenshot",))

    @Slot()
    def stopSpeaking(self) -> None:
        self.calls.append(("stopSpeaking",))


def picture(item) -> tuple:
    shift = item.findChild(QObject, "motionShift", Qt.FindChildOption.FindDirectChildrenOnly)
    x, y = (shift.property("x"), shift.property("y")) if shift is not None else (0.0, 0.0)
    return (item.property("opacity"), item.property("scale"), x, y)


def argb(colour) -> str:
    return QColor(colour).name(QColor.NameFormat.HexArgb)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def open(self, source: bytes, reduced: bool = False, **changes) -> None:
        self.face, warnings = Face({**tokens.as_qml_dict(), **changes}), []
        engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda ws: warnings.extend(w.toString() for w in ws))
        engine.rootContext().setContextProperty("face", self.face)
        engine.loadData(source, QUrl.fromLocalFile(str(QML_DIR / "_motion_btn_harness.qml")))
        self.assertEqual([], warnings)
        self.win, self.alive = engine.rootObjects()[0], []
        self.win.setProperty("reducedMotion", reduced)

        def close(win=self.win, _alive=self.face) -> None:
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(engine, QEvent.Type.DeferredDelete)
            self.assertEqual([], warnings)
        self.addCleanup(close)
        self.win.requestActivate()                            # else only the first window of a test has the focus
        self.assertTrue(QTest.qWaitForWindowActive(self.win))
        self.quiet()

    def slow(self, source: bytes) -> None:
        self.open(source, motion_fast=SLOW, motion_medium=SLOW, motion_out=SLOW)

    def find(self, name: str):
        found = next((o for o in self.objects() if o.objectName() == name), None)
        self.assertIsNotNone(found, name)
        return found

    def objects(self) -> list:
        """Every object of the window; the rows of a Repeater are only in the item tree, not under their QObject."""
        out, stack = {}, [self.win.contentItem()]
        while stack:
            item = stack.pop()
            out.update((id(o), o) for o in (item, *item.findChildren(QObject)))
            stack.extend(item.childItems())
        self.alive.append(out)                                # PySide drops a child's wrapper with its parent's wrapper
        return list(out.values())

    def helpers(self) -> list:
        return [o for o in self.objects()
                if all(o.metaObject().indexOfProperty(n) >= 0 for n in ("progress", "running", "target"))]

    def helper(self, inside):
        """The motion helper whose target is the given item or lies directly around or in it."""
        found = [h for h in self.helpers() if h.property("target") in (inside, inside.parentItem())
                 or inside in h.property("target").childItems() or h.property("target") in inside.childItems()]
        self.assertEqual(1, len(found), inside.objectName())
        return found[0]

    def until(self, test, what: str) -> None:
        end = time.monotonic() + WAIT_S                                       # a bound only, never the result
        while not test():
            if time.monotonic() > end:
                self.fail(f"not reached: {what}")
            QTest.qWait(5)

    def quiet(self) -> None:
        self.until(lambda: not any(h.property("running") for h in self.helpers()), "no motion runs")

    def tint(self):
        """The hover and press colour that is drawn over the face of the talk button."""
        face = self.find("talkFace")
        return next(c for c in face.childItems() if c.metaObject().className().startswith("QQuickRectangle"))

    def colour(self, name: str) -> str:
        return self.face.values["tokens"][name].lower()

    def hover(self, item) -> None:
        QTest.mouseMove(self.win, QPoint(2, 2))                                # a move to the same point is dropped
        QTest.mouseMove(self.win, item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint())

    def laid_out(self) -> None:
        """Lets the positioners place what a new state shows; the motion (2000 ms) still runs after it."""
        self.app.processEvents()
        self.win.grabWindow()

    def half(self, helper) -> None:
        self.until(lambda: 0 < helper.property("progress") < 1, "half way")
        self.assertTrue(helper.property("running"))

    def click(self, item, final: bool = False) -> None:
        """A click at the middle of the item; `final` = where it will be when no picture is shifted."""
        at, up = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)), item
        while final and up is not None:
            shift = up.findChild(QObject, "motionShift", Qt.FindChildOption.FindDirectChildrenOnly)
            if shift is not None:
                at -= QPointF(shift.property("x"), shift.property("y"))
            up = up.parentItem()
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at.toPoint())

    def scene(self) -> dict:
        focus, out = self.win.activeFocusItem(), {}
        out["focus"] = focus.objectName() if focus is not None else ""
        stack = [("", self.win.contentItem())]
        while stack:
            path, item = stack.pop()
            if item.objectName() in ("waveBars", "transcribingRunner", "bars"):   # not of this slice: a zero token
                continue                                       # draws these three still on main too, so their ends differ
            at = item.mapToScene(QPointF(0, 0))
            out[path] = (item.isVisible(), item.isEnabled(), item.opacity(), item.scale(), item.width(),
                         item.height(), at.x(), at.y(), item.property("contentY"))
            stack.extend((f"{path}/{i}{c.objectName()}", c) for i, c in enumerate(item.childItems()))
        return out

    def same_end(self, source: bytes, act) -> None:
        """5.3: the scene after the action is one and the same without motion, reduced, and after the motion ran."""
        ends = []
        for reduced, zero in ((True, False), (False, True), (False, False)):
            self.open(source, reduced, **(dict.fromkeys(("motion_fast", "motion_medium", "motion_out"), 0)
                                          if zero else {}))
            seen = []
            for step in act:
                step()
                seen.append(any(h.property("running") for h in self.helpers()))
                self.quiet()
                ends.append(self.scene())
            self.assertEqual(not (reduced or zero), any(seen))
        n = len(act)
        for i in range(n):
            for other in (ends[i + n], ends[i + 2 * n]):
                self.assertEqual(ends[i].keys(), other.keys())
                wrong = [(k, ends[i][k], other[k]) for k in other if ends[i][k] != other[k]]
                self.assertEqual([], wrong[:1], f"step {i}")


class Microphone(Base):
    """R7 and R8: the microphone state and its stop button are never late, faded or out of reach."""

    def at_once(self, word: str, tone_colour: str) -> None:
        dot, text = self.find("statusDot"), self.find("statusWord")
        self.assertEqual([word], [i.property("text") for i in [text, *text.childItems()] if i.property("text")][:1])
        self.shown(dot), self.shown(text)
        for item in (self.helper(dot).property("target"), self.helper(text).property("target")):
            self.assertEqual(REST, picture(item))
            self.assertFalse(self.helper(item).property("running"))
        colours = {argb(c.property("color")) for c in [dot, *dot.childItems()] if c.property("color") is not None}
        self.assertIn(argb(self.colour(tone_colour)), colours)

    def shown(self, item, paint: bool = True) -> None:
        """The item is drawn in full: visible, with a size, in the window, not cut, and nothing around it is faded.

        `paint` = the item is drawn in its own colour, which must be opaque.
        """
        self.assertTrue(item.isVisible(), item.objectName())
        self.assertGreater(min(item.width(), item.height()), 0, item.objectName())
        up = item
        while up is not None:
            self.assertEqual(1, up.opacity(), f"{item.objectName()} in {up.objectName()}")
            up = up.parentItem()
        if paint:
            colour = item.property("color")
            self.assertIsNotNone(colour, f"{item.objectName()} has no colour")
            self.assertEqual(255, colour.alpha(), f"{item.objectName()} is painted see-through")
        box = item.mapRectToScene(QRectF(0, 0, item.width(), item.height()))
        self.assertGreater(min(box.width(), box.height()), 0, f"{item.objectName()} is scaled away")
        self.assertTrue(QRectF(0, 0, self.win.width(), self.win.height()).contains(box),
                        f"{item.objectName()} is outside the window: {box}")
        up = item.parentItem()
        while up is not None:
            if up.clip():
                self.assertTrue(up.mapRectToScene(QRectF(0, 0, up.width(), up.height())).contains(box),
                                f"{item.objectName()} is cut by a parent: {box}")
                inside = QRectF(0, 0, up.width(), up.height()).adjusted(-0.01, -0.01, 0.01, 0.01)     # rounding only
                for x, y in ((0, 0), (item.width(), 0), (0, item.height()), (item.width(), item.height())):
                    at = item.mapToItem(up, QPointF(x, y))         # a turned parent cuts less than its box in the scene
                    self.assertTrue(inside.contains(at), f"{item.objectName()} is cut by a parent at a corner: {at}")
            up = up.parentItem()

    def test_shown_refuses_an_item_that_is_not_seen(self) -> None:
        def clear(item) -> None:
            item.setProperty("color", QColor("transparent"))

        def faint(item) -> None:
            item.setProperty("color", QColor(1, 2, 3, 254))

        def cut(item) -> None:
            item.parentItem().setClip(True)
            item.parentItem().setWidth(item.x() + item.width() / 2)

        def cut_above(item) -> None:                                           # the clip is not in the nearest parent
            item.parentItem().parentItem().setClip(True)
            item.parentItem().parentItem().setWidth(item.mapToScene(QPointF(item.width() / 2, 0)).x())

        def move(y: int):                                                      # the header: its row is anchored in it
            return lambda item: item.parentItem().parentItem().setY(y)
        for name in ("statusDot", "statusWord"):
            for fault, said in ((clear, "see-through"), (faint, "see-through"),
                                (lambda i: i.setX(-1000), "outside the window"),
                                (lambda i: i.setX(self.win.width()), "outside the window"),
                                (move(-1000), "outside the window"),
                                (move(420), "outside the window"),
                                (lambda i: i.setScale(0), "scaled away"),
                                (cut, "cut by a parent"), (cut_above, "cut by a parent")):
                self.slow(BAR)
                item = self.find(name)
                self.shown(item)
                fault(item)
                with self.subTest(name, said=said), self.assertRaisesRegex(AssertionError, said):
                    self.shown(item)
        self.slow(RING)
        self.face.mic("listening", talkLabel="Dinliyorum")
        self.laid_out()
        with self.assertRaisesRegex(AssertionError, "has no colour"):           # no colour to read is no pass
            self.shown(self.find("cancelTalk"))

    def test_shown_refuses_an_item_beside_a_turned_parent(self) -> None:
        for name in ("statusDot", "statusWord"):
            self.slow(BAR)
            item, turned = self.find(name), QQuickItem(self.win.contentItem())
            turned.setSize(QSizeF(240, 240))
            turned.setPosition(QPointF(280, 90))
            turned.setRotation(45)
            turned.setClip(True)
            item.setParentItem(turned)
            item.setPosition(QPointF(100, 110))                                # in the middle of it: seen
            self.shown(item)
            item.setPosition(QPointF(-item.width() - 5, 110))                  # beside it, but in its box in the scene
            box = item.mapRectToScene(QRectF(0, 0, item.width(), item.height()))
            self.assertTrue(turned.mapRectToScene(QRectF(0, 0, 240, 240)).contains(box), name)
            with self.subTest(name), self.assertRaisesRegex(AssertionError, "cut by a parent at a corner"):
                self.shown(item)

    def test_shown_refuses_an_item_with_one_corner_out_of_a_turned_parent(self) -> None:
        for name in ("statusDot", "statusWord"):
            self.slow(BAR)
            item, turned = self.find(name), QQuickItem(self.win.contentItem())
            turned.setSize(QSizeF(240, 240))
            turned.setPosition(QPointF(280, 90))
            turned.setRotation(45)
            turned.setClip(True)
            wide, high = item.width(), item.height()
            holder = QQuickItem(turned)                                        # moved in its place: the dot is anchored
            holder.setSize(QSizeF(wide, high))
            holder.setRotation(45)                                             # each corner points at one edge
            item.setParentItem(holder)
            item.setPosition(QPointF(0, 0))
            near = (wide + high + abs(wide - high)) / 2 / 8 ** 0.5             # between that corner and the next one
            corners = [QPointF(x, y) for x, y in ((0, 0), (wide, 0), (0, high), (wide, high))]
            for first, (x, y) in enumerate(((120, near), (240 - near, 120), (near, 120), (120, 240 - near))):
                holder.setPosition(QPointF(120 - wide / 2, 120 - high / 2))    # in the middle of it: seen
                self.shown(item)
                holder.setPosition(QPointF(x - wide / 2, y - high / 2))
                out = [i for i, c in enumerate(corners)
                       if not QRectF(0, 0, 240, 240).contains(item.mapToItem(turned, c))]
                self.assertEqual([first], out, name)
                with self.subTest(name, corner=first), self.assertRaisesRegex(AssertionError, "cut by a parent at a corner"):
                    self.shown(item)

    def test_status_word_and_dot_visible(self) -> None:
        self.slow(BAR)
        for ring, word in (("listening", "Dinliyor"), ("thinking", "Düşünüyor"), ("listening", "Dinliyor"),
                           ("idle", "Hazır")):
            self.face.put("ring", ring)
            if ring != "listening":                                            # only a calm word may fade in
                self.quiet_now()
            for name in ("statusDot", "statusWord"):
                self.shown(self.find(name))
            self.assertEqual(word, self.find("statusWord").property("text"))

    def test_listening_composer_holds_stop_button(self) -> None:
        self.slow(RING)
        small = self.win.width()
        for _round in (1, 2):
            self.face.mic("listening", talkLabel="Dinliyorum")
            self.laid_out()
            self.assertGreater(self.win.width(), small)
            stop = self.find("cancelTalk")
            self.shown(stop, paint=False)                                      # its face is drawn by its children
            first, last = stop.mapToScene(QPointF(0, 0)), stop.mapToScene(QPointF(stop.width(), stop.height()))
            self.assertGreaterEqual(min(first.x(), first.y()), 0)
            self.assertLessEqual(last.x(), self.win.width())
            self.assertLessEqual(last.y(), self.win.height())
            self.face.mic("idle")
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)        # the composer box that was closed
            self.laid_out()
            self.assertEqual(small, self.win.width())

    def test_listening_colour_word_and_dot_change_in_the_same_frame(self) -> None:
        self.slow(BAR)
        live = {"word": "Dinliyor", "tone": "live"}
        calm = {"word": "Hazır", "tone": "ok"}
        self.face.put("status", calm)
        self.quiet_now()
        for order in (("ring", "status"), ("status", "ring")):
            for _round in (1, 2):
                for ring, status, colour in (("listening", live, "color_accent"), ("idle", calm, "color_ok")):
                    for name in order:
                        self.face.put(name, {"ring": ring, "status": status}[name])
                    self.at_once(status["word"], colour)

    def test_listening_stops_a_fade_that_runs(self) -> None:
        self.slow(BAR)
        dot, word = self.helper(self.find("statusDot")), self.helper(self.find("statusWord"))
        for name, value in (("ring", "listening"), ("status", {"word": "Dinliyor", "tone": "live"})):
            self.face.put("ring", "idle")
            self.face.put("status", {"word": "Hazır", "tone": "ok"})
            self.app.processEvents()                                          # the update that left listening is over
            self.face.put("status", {"word": "Düşünüyor", "tone": "live"})
            self.half(word)
            self.assertTrue(dot.property("running"))
            self.face.put(name, value)
            for helper in (dot, word):
                self.assertFalse(helper.property("running"), name)
                self.assertEqual(REST, picture(helper.property("target")), name)

    def test_the_own_word_of_the_ring_is_not_faded_out_of_listening(self) -> None:
        self.slow(BAR)                                                        # no status given: the word comes from ring
        for _round in (1, 2):
            for ring, word in (("listening", "Dinliyor"), ("idle", "Hazır")):
                self.face.put("ring", ring)
                self.at_once(word, "color_ok")                      # without a status the dot is green on main too

    def test_a_link_word_in_the_update_that_leaves_or_enters_listening_is_not_faded(self) -> None:
        self.slow(BAR)
        dot, word = self.helper(self.find("statusDot")), self.helper(self.find("statusWord"))
        for order in (("ring", "link"), ("link", "ring")):
            for before, after in (("live", "unreachable"), ("unreachable", "live")):
                for ring in ("listening", "idle"):
                    self.face.put("link", before)
                    self.face.put("ring", "idle" if ring == "listening" else "listening")
                    self.app.processEvents()
                    for name in order:
                        self.face.put(name, {"ring": ring, "link": after}[name])
                    for helper in (dot, word):
                        self.assertEqual((False, REST), (helper.property("running"), picture(helper.property("target"))),
                                         (order, after, ring))
                self.app.processEvents()
                self.face.put("link", before)                                  # the next calm word fades again
                self.half(word)

    def quiet_now(self) -> None:
        for h in self.helpers():
            h.metaObject().invokeMethod(h, "settle")

    def test_a_calm_word_fades_in_and_ends_at_rest(self) -> None:
        self.slow(BAR)
        word, dot = self.helper(self.find("statusWord")), self.helper(self.find("statusDot"))
        for ring in ("thinking", "idle", "thinking", "idle"):
            self.face.put("ring", ring)
            self.half(word)
            self.assertLess(picture(word.property("target"))[0], 1)
            self.assertTrue(dot.property("running"))
        self.quiet()                                                           # the fade ends by itself
        self.assertEqual((REST, REST), (picture(word.property("target")), picture(dot.property("target"))))

    def test_a_step_that_keeps_its_word_fades_nothing(self) -> None:
        self.slow(BAR)
        word, dot = self.helper(self.find("statusWord")), self.helper(self.find("statusDot"))
        self.face.put("ring", "understanding")
        self.half(word)                                                        # a new word does fade
        word.settle(), dot.settle()
        for ring in ("thinking", "understanding", "thinking"):                 # all three say "Düşünüyor"
            self.face.put("ring", ring)
            self.assertEqual("Düşünüyor", self.find("statusWord").property("text"))
            self.assertEqual((False, False), (word.property("running"), dot.property("running")))
            self.assertEqual((REST, REST), (picture(word.property("target")), picture(dot.property("target"))))

    def test_stop_button_works_in_the_first_frame(self) -> None:
        for source in (DOCK, GROW, RING, BAR):
            self.slow(source)
            for n in (1, 2):
                self.face.mic("listening", talkLabel="Dinliyorum")
                stop = self.find("cancelTalk")
                self.assertTrue(stop.isVisible() and stop.isEnabled())
                up = stop
                while up is not None:                                          # nothing around it is faded or moved
                    self.assertEqual(REST, picture(up), up.objectName())
                    up = up.parentItem()
                self.laid_out()                                                # the first frame that is drawn
                first = stop.mapToScene(QPointF(0, 0))
                for x in (1, stop.width() - 1):                                # its outer edges
                    QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                                     (first + QPointF(x, stop.height() / 2)).toPoint())
                self.assertEqual([("talkCancel",)] * 2 * n, self.face.calls)
                self.quiet()
                self.assertEqual(first, stop.mapToScene(QPointF(0, 0)))
                self.face.mic("idle")
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)    # the composer box that was closed

    def test_listening_colour_of_the_talk_button_is_not_animated(self) -> None:
        self.slow(BAR)
        face, tint = self.find("talkFace"), self.tint()
        for stays in (False, True, False, True):
            self.hover(face)
            self.until(lambda: tint.property("color").alpha() > 0, "the hover colour comes")
            if not stays:
                QTest.mouseMove(self.win, QPoint(2, 2))
                self.assertGreater(tint.property("color").alpha(), 0)          # it still fades out
            self.face.mic("listening")
            self.assertEqual(self.colour("color_accent_surface"), face.property("color").name())
            self.assertFalse(tint.property("visible") and tint.property("color").alpha())  # nothing over it
            self.face.mic("idle")
            self.assertEqual(0, face.property("color").alpha())
            self.assertEqual(argb(self.colour("color_hover") if stays else "transparent"), argb(tint.property("color")))
            QTest.mouseMove(self.win, QPoint(2, 2))


class Buttons(Base):
    def pills(self) -> dict:
        return {k: self.helper_in(self.find(k)) for k in ("modeYazili", "modeSesli")}

    def helper_in(self, item):
        return next(h for h in self.helpers() if h.property("target") in item.childItems())

    def menu(self):
        return next(h for h in self.helpers() if h.property("target").metaObject().indexOfProperty("shown") >= 0)

    def test_mode_pill_same_end_with_and_without_motion(self) -> None:
        def to(key):
            return lambda: self.click(self.find(key))
        self.same_end(BAR, [to("modeYazili"), to("modeSesli"), to("modeYazili"), to("modeSesli")])

    def test_mode_pill_slides_from_the_old_side_and_can_be_reversed(self) -> None:
        self.slow(BAR)
        start = self.scene()
        for _round in (1, 2):
            for key, sign in (("modeYazili", 1), ("modeSesli", -1)):
                self.face.modeSet({"modeYazili": "yazili", "modeSesli": "sesli"}[key])
                pills = self.pills()
                self.half(pills[key])
                opacity, _, x, _ = picture(pills[key].property("target"))
                self.assertEqual(1, opacity)
                self.assertGreater(x * sign, 0)
                other = next(v for k, v in pills.items() if k != key)
                self.assertFalse(other.property("running"))
                self.assertEqual(REST, picture(other.property("target")))
        self.win.setProperty("reducedMotion", True)
        self.quiet()
        self.assertEqual(start, self.scene())

    def test_focus_frame_is_full_in_the_first_frame(self) -> None:
        self.slow(BAR)
        edit, body = self.find("composerText"), self.find("composerBody")
        for _round in (1, 2):
            edit.forceActiveFocus()
            self.assertEqual((self.face.values["tokens"]["space_2"], argb(self.colour("color_focus"))),
                             (QQmlProperty.read(body, "border.width"), argb(QQmlProperty.read(body, "border.color"))))
            edit.setFocus(False)
            self.assertEqual(1, QQmlProperty.read(body, "border.width"))

    def test_attach_menu_same_end_with_and_without_motion(self) -> None:
        def toggle():
            self.click(self.find("attachButton"))
        self.same_end(BAR, [toggle] * 4)

    def test_attach_menu_interrupted_half_way_is_at_rest_and_hidden(self) -> None:
        self.slow(BAR)
        menu = self.menu()
        card = menu.property("target")
        for _round in (1, 2):
            self.click(self.find("attachButton"))
            self.half(menu)
            self.assertGreater(picture(card)[3], 0)
            self.click(self.find("attachButton"))
            self.assertFalse(card.isVisible() or menu.property("running"))
            self.assertEqual(REST, picture(card))

    def test_attach_menu_hidden_half_way_is_at_rest(self) -> None:
        self.slow(BAR)
        menu, composer = self.menu(), self.find("composer")
        card = menu.property("target")
        for name, on, off in (("visible", True, False), ("enabled", True, False)):
            self.click(self.find("attachButton"), final=True)
            self.half(menu)
            composer.setProperty(name, off)
            self.assertEqual((False, False, REST), (card.isVisible(), menu.property("running"), picture(card)), name)
            composer.setProperty(name, on)
            self.assertEqual((name == "visible", REST), (card.isVisible(), picture(card)), name)
            if name == "visible":
                self.click(self.find("attachButton"), final=True)

    def test_no_action_waits_for_the_motion(self) -> None:
        self.slow(BAR)
        for button, call in (("attachButton", None), ("attachShot", ("attachScreenshot",)),
                             ("modeYazili", ("modeSet", "yazili")), ("modeSesli", ("modeSet", "sesli")),
                             ("sendButton", ("send",)), ("undoCorrections", ("undoCorrections",)),
                             ("talkFace", ("talkToggle", "button"))):
            if button in ("attachButton", "undoCorrections"):                 # the scene before the first action
                self.face.mic("idle" if call is None else "understood", text="merhaba", canSend=True, corrections=1)
                self.laid_out()
            before = len(self.face.calls)
            self.click(self.find(button), final=True)
            self.assertEqual([call] if call else [], self.face.calls[before:], button)

    def test_hover_and_press_of_the_talk_button_end_in_their_colours(self) -> None:
        self.open(BAR)
        face, tint = self.find("talkFace"), self.tint()
        at = face.mapToScene(QPointF(face.width() / 2, face.height() / 2)).toPoint()
        middle = {"button": Qt.MouseButton.LeftButton, "stateKey": Qt.KeyboardModifier.NoModifier, "pos": at}
        for act, name in ((lambda: QTest.mouseMove(self.win, at), "color_hover"),
                          (lambda: QTest.mousePress(self.win, *middle.values()), "color_pressed"),
                          (lambda: QTest.mouseRelease(self.win, *middle.values()), "color_hover"),
                          (lambda: QTest.mouseMove(self.win, QPoint(2, 2)), None)):
            act()
            want = self.face.values["tokens"][name].lower() if name else None
            self.until(lambda: tint.property("color").name() == want if want else tint.property("color").alpha() == 0,
                       str(name))


class Dock(Base):
    def box(self, name: str):
        return next(h for h in self.helpers() if h.property("target").objectName() == name)

    def test_dock_parts_same_end_with_and_without_motion(self) -> None:
        def answer(shown):
            return lambda: self.find("dock").setProperty("answerShown", shown)
        self.same_end(DOCK, [lambda: self.face.mic("listening"), lambda: self.face.mic("idle"), answer(True),
                             answer(False), lambda: self.face.mic("listening"), lambda: self.face.mic("idle"),
                             answer(True), answer(False)])

    def test_dock_parts_interrupted_half_way_are_at_rest(self) -> None:
        self.slow(DOCK)
        dock = self.find("dock")
        helper = self.box("answerStripLoader")
        for off in (lambda: dock.setProperty("answerShown", False), lambda: self.face.mic("listening")) * 2:
            self.face.mic("idle")
            dock.setProperty("answerShown", True)
            self.half(helper)
            opacity, _, x, _ = picture(helper.property("target"))
            self.assertGreater(x, 0)
            self.assertLess(opacity, 1)
            off()
            self.assertFalse(helper.property("running"))
            self.assertEqual(REST, picture(helper.property("target")))
            dock.setProperty("answerShown", False)

    def test_strip_arrives_after_the_window_has_its_size(self) -> None:
        self.slow(GROW)
        dock, helper, seen, small = self.find("dock"), self.box("answerStripLoader"), [], self.win.width()
        helper.runningChanged.connect(lambda: seen.append((helper.property("running"), self.win.width())))
        dock.setProperty("answerShown", True)
        self.quiet()
        self.assertGreater(self.win.width(), small)
        self.assertEqual([(True, self.win.width()), (False, self.win.width())], seen)

    def animations(self, objects) -> list:
        return [o for o in objects if all(o.metaObject().indexOfProperty(n) >= 0 for n in ("running", "paused", "loops"))]

    def all_animations(self) -> list:
        """Those of the items and those that the window itself holds, which are not in its item tree."""
        held = self.win.findChildren(QObject)
        self.alive.append(held)
        return self.animations({id(o): o for o in (*self.objects(), *held)}.values())

    def moving(self, drawn, own: bool = False) -> list:
        """The animations that run in the whole window, wherever they are declared; `own` = only those of the item."""
        mine = self.animations(drawn.findChildren(QObject))
        self.assertTrue(mine, drawn.objectName())
        found = mine if own else self.all_animations()
        return sorted({o.objectName() for o in found if o.property("running")})

    def test_moving_finds_an_animation_of_the_whole_window(self) -> None:
        tint = self.still_hovered()[2]
        self.assertEqual([], self.moving(tint))
        for name in ("strayWindow", "strayItem"):
            stray = next(o for o in self.all_animations() if o.objectName() == name)
            stray.setProperty("running", True)
            with self.subTest(name):
                self.assertEqual(([name], []), (self.moving(tint), self.moving(tint, own=True)))
            stray.setProperty("running", False)

    def in_step(self, samples: list, full: str, name: str) -> None:
        """Each sample (hovered, colour): the hover colour while hovered, the rest colour otherwise."""
        for hovered, colour in samples:
            self.assertEqual(full if hovered else argb("transparent"), colour, f"{name}, hovered: {hovered}")

    def stopped_half_way(self):
        """Every hover colour under every way to end the motion: the drawn item and its two end colours, just after."""
        for source, name, full in ((BAR, "talkFace", "color_hover"), (DOCK, "answerRead", "color_surface2"),
                                   (DOCK, "answerOpen", "color_surface2")):
            for stop in (lambda: self.win.hide(), lambda: self.win.showMinimized(),
                         lambda: self.win.setProperty("reducedMotion", True)):
                self.slow(source)
                if source is DOCK:
                    self.face.mic("idle", mode="yazili")
                    self.find("dock").setProperty("answerEntryId", "e1")
                    self.find("dock").setProperty("answerShown", True)
                    self.quiet()
                item = self.find(name)
                drawn = self.tint() if name == "talkFace" else item
                self.hover(item)
                ends = {argb("transparent"), argb(self.colour(full))}
                self.until(lambda: argb(drawn.property("color")) not in ends, "half way")
                self.assertTrue(self.moving(drawn, own=True), name)            # so an empty list later means: stopped
                stop()
                yield name, item, drawn, ends, argb(self.colour(full))

    def test_no_colour_stays_half_way_in_a_window_that_shows_no_motion(self) -> None:
        for name, _item, drawn, ends, _full in self.stopped_half_way():
            self.assertIn(argb(drawn.property("color")), ends, name)

    def test_in_step_refuses_the_other_end_colour(self) -> None:
        rest, full = argb("transparent"), "#ff242834"
        self.in_step([(True, full), (False, rest)], full, "right")
        for wrong in ((True, rest), (False, full), (True, "#80242834"), (False, "#80242834")):
            with self.subTest(wrong), self.assertRaises(AssertionError):
                self.in_step([(True, full), wrong, (False, rest)], full, "wrong")

    def test_colour_stays_after_motion_off(self) -> None:
        for name, item, drawn, ends, full in self.stopped_half_way():
            self.stays_stopped(name, self.area(item), drawn, ends, full)

    def area(self, item):
        root = item.parentItem() if item.objectName() == "talkFace" else item  # the talk button's area lies beside its face
        areas = [o for o in root.findChildren(QObject) if o.metaObject().indexOfProperty("containsMouse") >= 0]
        self.assertEqual(1, len(areas), item.objectName())
        return areas[0]

    def stays_stopped(self, name: str, area, drawn, ends: set, full: str) -> None:
        """Nothing runs, not even for a moment, and the colour is the one of the pointer, also when the pointer leaves."""
        seen: list = []
        turns: list = []

        def look() -> None:
            seen.append((bool(area.property("containsMouse")), argb(drawn.property("color"))))

        def turn(*_running) -> None:
            turns.append(1)
        look()
        self.assertEqual([], self.moving(drawn), name)
        runners = self.all_animations()
        told = self.win.isVisible() and self.win.visibility() != QWindow.Visibility.Minimized
        links: list = []
        try:
            links += [(o, o.runningChanged.connect(turn)) for o in runners]
            links += [(drawn, drawn.colorChanged.connect(look)), (area, area.hoveredChanged.connect(look))]
            QTest.qWait(100)                             # a colour that still moves is seen at its first step
            look()
            self.assertEqual([], self.moving(drawn), f"{name}: runs before the pointer leaves")
            if told:                                     # a hidden window may not tell its items where the pointer is
                self.assertTrue(area.property("containsMouse"), f"{name}: the pointer was not there")
            QTest.mouseMove(self.win, QPoint(2, 2))      # the pointer leaves
            if told:
                self.assertFalse(area.property("containsMouse"), f"{name}: the pointer did not leave")
            QTest.qWait(20)
        finally:
            for sender, link in links:
                sender.disconnect(link)
        self.assertEqual([], self.moving(drawn), name)           # else one that has not made a step yet would pass
        made = [o.objectName() for o in self.all_animations() if o not in runners]
        self.assertEqual([], made, f"{name}: an animation was made")          # its start and end were not linked
        self.assertEqual([], turns, f"{name}: an animation started or stopped")
        self.assertLessEqual({colour for _, colour in seen}, ends, name)
        self.in_step(seen, full, name)
        self.assertEqual(full if area.property("containsMouse") else argb("transparent"),
                         argb(drawn.property("color")), name)

    def still_hovered(self) -> tuple:
        """The talk button under the pointer, its motion just stopped, as `stays_stopped` takes it."""
        self.slow(STRAY)
        face, tint, full = self.find("talkFace"), self.tint(), argb(self.colour("color_hover"))
        ends = {argb("transparent"), full}
        self.hover(face)                                                       # the first motion makes its animation
        self.until(lambda: argb(tint.property("color")) not in ends, "half way")
        self.win.setProperty("reducedMotion", True)
        self.assertEqual(full, argb(tint.property("color")))
        return "talkFace", self.area(face), tint, ends, full

    def test_stays_stopped_refuses_a_colour_that_stays_after_the_pointer(self) -> None:
        self.stays_stopped(*self.still_hovered())
        name, area, tint, ends, full = self.still_hovered()
        self.assertTrue(QQmlProperty.write(tint, "color", QColor(full)))       # its binding is gone, the colour stays

        def later() -> None:                                                   # and goes a moment after the pointer
            QTimer.singleShot(0, lambda: tint.setProperty("color", QColor("transparent")))
        area.hoveredChanged.connect(later)
        with self.assertRaisesRegex(AssertionError, "hovered: False"):
            self.stays_stopped(name, area, tint, ends, full)
        self.assertEqual(argb("transparent"), argb(tint.property("color")))    # so its end alone tells nothing

    def test_stays_stopped_refuses_a_pointer_that_did_not_leave(self) -> None:
        state = self.still_hovered()
        stuck = SimpleNamespace(qWait=QTest.qWait, mouseMove=lambda *_at: None)
        with mock.patch.dict(globals(), QTest=stuck), self.assertRaisesRegex(AssertionError, "did not leave"):
            self.stays_stopped(*state)

    def test_stays_stopped_refuses_an_animation_that_starts_and_ends_in_between(self) -> None:
        for stray in ("strayWindow", "strayItem"):
            state = self.still_hovered()
            motion = next(o for o in self.all_animations() if o.objectName() == stray)

            def blink(motion=motion) -> None:
                motion.setProperty("running", True)
                motion.setProperty("running", False)
            QTimer.singleShot(0, blink)
            with self.subTest(stray), self.assertRaisesRegex(AssertionError, "started or stopped"):
                self.stays_stopped(*state)
            self.assertEqual([], self.moving(state[2]))                        # so the two ends alone tell nothing

    def late(self, tint):
        """An animation made now under the drawn item; it runs until it is stopped."""
        part = QQmlComponent(QQmlEngine.contextForObject(tint).engine())
        part.setData(b'import QtQuick\nNumberAnimation { objectName: "late"; loops: Animation.Infinite; duration: 1000 }',
                     QUrl())
        motion = part.create()
        self.assertIsNotNone(motion, part.errorString())
        self.alive.append((part, motion))
        motion.setParent(tint)
        motion.setProperty("running", True)
        return motion

    def test_stays_stopped_refuses_an_animation_made_in_the_wait_that_ends_with_the_pointer(self) -> None:
        state = self.still_hovered()
        area, tint = state[1:3]

        def start() -> None:
            motion = self.late(tint)
            area.hoveredChanged.connect(lambda: motion.setProperty("running", False))
        QTimer.singleShot(0, start)
        with self.assertRaisesRegex(AssertionError, "'late'.*runs before the pointer leaves"):
            self.stays_stopped(*state)
        self.assertEqual(["late"], self.moving(tint))
        QTest.mouseMove(self.win, QPoint(2, 2))
        self.assertEqual([], self.moving(tint))                                # so a look after the pointer tells nothing

    def test_stays_stopped_refuses_an_animation_made_later_that_ends_in_between(self) -> None:
        state = self.still_hovered()
        QTimer.singleShot(0, lambda: self.late(state[2]).setProperty("running", False))
        with self.assertRaisesRegex(AssertionError, "an animation was made"):
            self.stays_stopped(*state)
        self.assertEqual([], self.moving(state[2]))

    def test_stays_stopped_refuses_a_pointer_that_was_not_there(self) -> None:
        state = self.still_hovered()
        QTest.mouseMove(self.win, QPoint(2, 2))
        with self.assertRaisesRegex(AssertionError, "the pointer was not there"):
            self.stays_stopped(*state)

    def test_stays_stopped_refuses_a_colour_that_blinks_without_an_animation(self) -> None:
        name, area, tint, ends, full = self.still_hovered()
        self.assertTrue(QQmlProperty.write(tint, "color", QColor(full)))       # its binding is gone
        area.hoveredChanged.connect(lambda: tint.setProperty("color", QColor("transparent")))

        def blink() -> None:
            tint.setProperty("color", QColor("#80123456"))
            tint.setProperty("color", QColor(full))
        QTimer.singleShot(0, blink)
        with self.assertRaisesRegex(AssertionError, "#80123456"):
            self.stays_stopped(name, area, tint, ends, full)
        self.assertEqual(argb("transparent"), argb(tint.property("color")))    # so its end alone tells nothing

    def test_stays_stopped_leaves_no_link_behind_when_it_fails(self) -> None:
        name, area, tint, ends, full = self.still_hovered()
        watched = [(tint, "2colorChanged()"), (area, "2hoveredChanged()")]
        watched += [(o, "2runningChanged(bool)") for o in self.all_animations()]
        before = [o.receivers(signal) for o, signal in watched]
        counts: list = []

        def count(*_at) -> None:                                               # in place of the move: the links are there
            counts.extend(o.receivers(signal) for o, signal in watched)
        stuck = SimpleNamespace(qWait=QTest.qWait, mouseMove=count)
        with mock.patch.dict(globals(), QTest=stuck), self.assertRaisesRegex(AssertionError, "did not leave"):
            self.stays_stopped(name, area, tint, ends, full)
        self.assertEqual([n + 1 for n in before], counts)                      # so the count does see a link
        self.assertEqual(before, [o.receivers(signal) for o, signal in watched])

    def test_nothing_runs_when_the_window_is_hidden(self) -> None:
        for source, act in ((DOCK, lambda: self.find("dock").setProperty("answerShown", True)), (BAR, lambda: self.face.modeSet("yazili")),
                            (BAR, lambda: self.face.put("ring", "thinking"))):
            self.slow(source)
            act()
            self.until(lambda: any(h.property("running") for h in self.helpers()), "a motion runs")
            self.win.hide()
            for h in self.helpers():
                self.assertFalse(h.property("running"))
                self.assertEqual(REST, picture(h.property("target")))


class Static(unittest.TestCase):
    def text(self, name: str) -> str:
        return (QML_DIR / f"{name}.qml").read_text(encoding="utf-8")

    def test_no_new_endless_animation(self) -> None:
        loops = {n: len(re.findall(r"Animation\.Infinite|loops:\s*-", self.text(n))) for n in OWNED}
        self.assertEqual({**dict.fromkeys(OWNED, 0), "Composer": 1}, loops)
        for name in OWNED:
            self.assertNotRegex(self.text(name), r"alwaysRunToEnd|SpringAnimation|\brunning:\s*true", name)

    def test_colour_motion_takes_its_time_and_curve_from_the_tokens(self) -> None:
        for name, wanted in (("TalkButton", {"talkTintMotion"}), ("AnswerStrip", {"answerReadMotion", "answerOpenMotion"})):
            text = self.text(name)
            rows = re.findall(r'ColorAnimation \{ objectName: "(\w+)"; duration: \w+\.motionMs; '
                              r"easing\.type: Easing\.BezierSpline; easing\.bezierCurve: \w+\.motionCurve \}", text)
            self.assertEqual(wanted, set(rows))
            self.assertEqual(len(wanted), text.count("Behavior on"))
            self.assertIn("readonly property int motionMs: t.motion_fast", text)


if __name__ == "__main__":
    unittest.main()
