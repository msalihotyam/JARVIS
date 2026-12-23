"""MOTIONBASE1: the five motion values and the two helpers Arrive.qml / Leave.qml.

The helpers run in a small window of their own (HARNESS). A half-way state is reached with the duration tokens
at SLOW ms and is always SEEN (0 < progress < 1) before the test goes on, so no assert depends on machine load.
"""

import os
import re
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import Property, QCoreApplication, QEvent, QObject, QPoint, Qt, QUrl, Signal, Slot
from PySide6.QtQml import QQmlApplicationEngine, QQmlEngine, QQmlExpression
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import jarvis.face.view  # noqa: F401  registers the Theme singleton
from jarvis.face import tokens

_APP = QApplication.instance() or QApplication([])
QML_DIR = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
SLOW = 2000
WAIT_S = 20.0
REST = (1.0, 1.0, 0.0, 0.0)
FAR = (0.6, 0.98, 4.0, 8.0)
HARNESS = b"""
import QtQuick
Window {
    id: win
    width: 300; height: 200; visible: true
    property bool reducedMotion: false
    property bool open: false
    function openIt() { open = true; probe.call("open"); field.forceActiveFocus(); arrive.play() }
    function closeIt() { open = false; probe.call("close"); leave.play() }
    Item {
        id: hit
        objectName: "hit"
        x: 20; y: 20; width: 100; height: 60
        visible: win.open || leave.running
        MouseArea { anchors.fill: parent; onClicked: probe.call("click") }
        Rectangle {
            id: box
            objectName: "box"
            width: 100; height: 60
            TextInput { id: field; objectName: "field"; width: 50; height: 20 }
        }
    }
    Rectangle { id: spare; objectName: "spare"; x: 150; y: 20; width: 50; height: 50 }
    Flickable { objectName: "list"; x: 150; y: 100; width: 50; height: 50; contentHeight: 300; contentY: 40 }
    Arrive { id: arrive; objectName: "arrive"; target: box; dx: 4; dy: 8; fromOpacity: 0.6; fromScale: 0.98 }
    Leave { id: leave; objectName: "leave"; target: box; dx: 4; dy: 8; fromOpacity: 0.6; fromScale: 0.98 }
}
"""
PLAIN = HARNESS.replace(b"property bool reducedMotion: false", b"")   # a window that does not say it


def with_off(value: bytes, source: bytes = HARNESS) -> bytes:
    """Both helpers with `off` declared by the caller in QML; setProperty would leave a default binding alive."""
    out = source.replace(b"target: box;", b"target: box; off: " + value + b";")
    assert out.count(b"off: ") == 2
    return out


class Face(QObject):
    tokensChanged = Signal()

    def __init__(self, values: dict) -> None:
        super().__init__()
        self._values = values

    def _get(self) -> dict:
        return self._values

    def put(self, **changes) -> None:
        self._values = {**self._values, **changes}
        self.tokensChanged.emit()

    tokens = Property("QVariantMap", _get, notify=tokensChanged)


class Probe(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list = []

    @Slot(str)
    def call(self, name: str) -> None:
        self.calls.append(name)


class MotionTokens(unittest.TestCase):
    def test_tokens_have_the_five_motion_values(self) -> None:
        names = ("fast", "medium", "window", "out")
        self.assertEqual((120, 180, 240, 110), tuple(tokens.motion(False)[n] for n in names))
        self.assertEqual(((0.2, 0.0, 0.0, 1.0), (0.4, 0.0, 1.0, 1.0)),
                         (tokens.motion(False)["curve"], tokens.motion(False)["out_curve"]))
        for unknown in (True, None, 0, "", "False"):                          # anything but False is "no motion"
            self.assertEqual((0, 0, 0, 0), tuple(tokens.motion(unknown)[n] for n in names), repr(unknown))

    def test_helpers_hold_no_value_and_no_second_job(self) -> None:
        for name in ("Arrive.qml", "Leave.qml"):
            text = re.sub(r"//[^\n]*", "", (QML_DIR / name).read_text(encoding="utf-8")).replace("JarvisFace 1.0", "")
            self.assertNotRegex(text, r"\bTimer\b|alwaysRunToEnd|\bBehavior\b|\bloops\b|console\.", name)
            self.assertNotRegex(text, r"\d\d", name)                          # no duration in digits
            self.assertNotRegex(text, r"\d\.\d", name)                        # no curve in digits
            self.assertNotRegex(text, r"\b(?:item|target)\.(?:width|height|x|y|visible|enabled)\s*=[^=]", name)


class Motion(unittest.TestCase):
    def open(self, source: bytes = HARNESS, **changes) -> None:
        self.face = Face({**tokens.as_qml_dict(), **changes})
        self.probe, warnings = Probe(), []
        engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda ws: warnings.extend(w.toString() for w in ws))
        engine.rootContext().setContextProperty("face", self.face)
        engine.rootContext().setContextProperty("probe", self.probe)
        engine.loadData(source, QUrl.fromLocalFile(str(QML_DIR / "_motion_harness.qml")))
        self.assertEqual([], warnings)
        self.win = engine.rootObjects()[0]

        def close(win=self.win, _alive=(self.face, self.probe)) -> None:      # a test may open two windows
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(engine, QEvent.Type.DeferredDelete)
            self.assertEqual([], warnings)
        self.addCleanup(close)
        self.assertTrue(QTest.qWaitForWindowExposed(self.win))
        self.arrive, self.leave = self.find("arrive"), self.find("leave")

    def slow(self, source: bytes = HARNESS) -> None:
        self.open(source, motion_medium=SLOW, motion_out=SLOW)

    def find(self, name: str):
        found = self.win.findChild(QObject, name)
        self.assertIsNotNone(found, name)
        return found

    def do(self, name: str) -> None:
        self.assertTrue(self.win.metaObject().invokeMethod(self.win, name))

    def play(self, helper) -> None:
        self.assertTrue(helper.metaObject().invokeMethod(helper, "play"))

    def until(self, test, what: str) -> None:
        end = time.monotonic() + WAIT_S                                       # a bound only, never the result
        while not test():
            if time.monotonic() > end:
                self.fail(f"not reached: {what}")
            QTest.qWait(5)

    def half(self, helper) -> None:
        self.until(lambda: 0 < helper.property("progress") < 1 and helper.property("running"), "half way")

    def picture(self, name: str = "box") -> tuple:
        item = self.find(name)
        shift = item.findChild(QObject, "motionShift")
        moved = (shift.property("x"), shift.property("y")) if shift else (0.0, 0.0)
        return (item.property("opacity"), item.property("scale"), *moved)

    def near(self, want: tuple, got: tuple) -> None:
        for a, b in zip(want, got, strict=True):
            self.assertAlmostEqual(a, b, places=5, msg=f"{want} {got}")

    def run_of(self, helper) -> QObject:
        found = [o for o in helper.findChildren(QObject) if o.inherits("QQuickNumberAnimation")]
        self.assertEqual(1, len(found))
        return found[0]

    def ran(self, helper) -> bool:
        return helper.property("running") or self.run_of(helper).property("running")

    def scene(self) -> dict:
        focus = self.win.activeFocusItem()
        out = {"focus": focus.objectName() if focus else None}
        for n, item in enumerate(self.win.findChildren(QQuickItem)):
            name = item.objectName() or str(n)
            at = item.mapToScene(QPoint(0, 0))
            for key in ("visible", "enabled", "opacity", "scale", "x", "y", "width", "height", "contentY"):
                out[f"{name}.{key}"] = item.property(key)
            out[f"{name}.scene"] = (at.x(), at.y())
        return out

    def idle(self) -> bool:
        return not self.ran(self.arrive) and not self.ran(self.leave)

    # -- no motion ------------------------------------------------------------------------------------------
    def still(self) -> None:
        for name, helper in (("openIt", self.arrive), ("closeIt", self.leave)):
            self.do(name)
            self.assertFalse(self.ran(helper), name)
            self.assertEqual(REST, self.picture(), name)
        self.assertFalse(self.find("hit").property("visible"))

    def test_zero_token_plays_nothing(self) -> None:
        self.open(motion_medium=0, motion_out=0)
        self.assertTrue(self.arrive.property("noMotion") and self.leave.property("noMotion"))
        self.still()

    def test_missing_token_plays_nothing(self) -> None:
        self.open(motion_medium=None, motion_out=None)
        self.assertTrue(self.arrive.property("noMotion") and self.leave.property("noMotion"))
        self.still()

    def test_reduced_motion_of_the_window_plays_nothing(self) -> None:
        self.slow()
        self.win.setProperty("reducedMotion", True)
        self.assertTrue(self.arrive.property("noMotion") and self.leave.property("noMotion"))
        self.assertFalse(self.arrive.property("off") or self.leave.property("off"))   # only the caller writes it
        self.still()

    def test_window_without_reduced_motion_property_plays_nothing(self) -> None:
        self.slow(PLAIN)
        self.assertTrue(self.arrive.property("noMotion") and self.leave.property("noMotion"))
        self.still()

    def test_caller_off_wins_and_caller_on_can_not_beat_a_zero_token(self) -> None:
        self.slow()
        for helper in (self.arrive, self.leave):
            helper.setProperty("off", True)
        self.still()
        for helper in (self.arrive, self.leave):
            helper.setProperty("off", False)
        self.do("openIt")
        self.half(self.arrive)
        self.face.put(motion_medium=0, motion_out=0)                          # the token goes to zero half way
        self.assertTrue(self.idle())
        self.assertEqual(REST, self.picture())
        self.still()

    def test_caller_off_false_in_qml_can_not_beat_reduced_motion(self) -> None:
        for value in (b"false", b"win.open && false"):                        # a value and a binding
            with self.subTest(off=value):
                self.slow(with_off(value))
                self.win.setProperty("reducedMotion", True)
                self.still()
                self.win.setProperty("reducedMotion", False)
                for name, helper in (("openIt", self.arrive), ("closeIt", self.leave)):
                    self.do(name)
                    self.half(helper)                                         # off: false does play
                    self.win.setProperty("reducedMotion", True)               # and stops half way
                    self.assertTrue(self.idle())
                    self.assertEqual(REST, self.picture())
                    self.win.setProperty("reducedMotion", False)
        self.slow(with_off(b"false", PLAIN))
        self.still()

    def test_caller_off_false_in_qml_can_not_beat_a_zero_token(self) -> None:
        for value in (b"false", b"win.open && false"):
            with self.subTest(off=value):
                self.slow(with_off(value))
                for name, helper in (("openIt", self.arrive), ("closeIt", self.leave)):
                    self.do(name)
                    self.half(helper)
                    self.face.put(motion_medium=0, motion_out=0)              # the token goes to zero half way
                    self.assertTrue(self.idle())
                    self.assertEqual(REST, self.picture())
                    self.face.put(motion_medium=SLOW, motion_out=SLOW)
                self.face.put(motion_medium=0, motion_out=0)
                self.still()

    def test_caller_off_true_in_qml_plays_nothing(self) -> None:
        self.slow(with_off(b"true"))
        self.still()

    def test_no_target_or_no_window_plays_nothing(self) -> None:
        self.slow()
        self.arrive.setProperty("target", None)
        self.play(self.arrive)
        self.assertFalse(self.ran(self.arrive))
        lone = QQuickItem()                                                   # in no window
        self.addCleanup(lone.deleteLater)
        self.arrive.setProperty("off", False)
        self.arrive.setProperty("target", lone)
        self.play(self.arrive)
        self.assertFalse(self.ran(self.arrive))
        self.assertEqual((1.0, 1.0), (lone.opacity(), lone.scale()))
        self.arrive.setProperty("target", None)

    def test_hidden_or_minimised_window_plays_nothing(self) -> None:
        self.slow()
        self.win.hide()
        self.still()
        self.win.showMinimized()
        self.until(lambda: self.win.property("visible"), "minimised")
        self.still()

    # -- the run --------------------------------------------------------------------------------------------
    def test_arrive_same_end_with_and_without_motion(self) -> None:
        scenes = []
        for reduced in (True, False):
            self.open()
            self.win.setProperty("reducedMotion", reduced)
            self.do("openIt")
            self.assertEqual(not reduced, self.ran(self.arrive))
            self.until(self.idle, "end of arrive")
            opened = self.scene()
            self.do("closeIt")
            self.assertEqual(not reduced, self.ran(self.leave))
            self.until(self.idle, "end of leave")
            scenes.append((opened, self.scene()))
        self.assertEqual(scenes[0], scenes[1])
        self.assertTrue(scenes[0][0]["hit.visible"])
        self.assertEqual("field", scenes[0][0]["focus"])
        self.assertFalse(scenes[0][1]["hit.visible"])

    def test_first_picture_and_direction(self) -> None:
        self.slow()
        self.do("openIt")
        self.near(FAR, self.picture())                                        # arrive starts far
        self.half(self.arrive)
        opacity, scale, x, y = self.picture()
        self.assertTrue(0.6 < opacity < 1 and 0.98 < scale < 1 and 0 < x < 4 and 0 < y < 8, self.picture())
        self.arrive.setProperty("off", True)
        self.do("closeIt")
        self.near(REST, self.picture())                                       # leave starts whole
        self.half(self.leave)
        opacity, scale, x, y = self.picture()
        self.assertTrue(0.6 < opacity < 1 and 0.98 < scale < 1 and 0 < x < 4 and 0 < y < 8, self.picture())

    def test_every_opening_starts_far(self) -> None:
        self.open()
        for turn in (1, 2, 3):
            self.do("openIt")
            self.near(FAR, self.picture())
            self.until(self.idle, f"end of arrive {turn}")                    # run out, not cut
            self.assertEqual(REST, self.picture())
            self.do("closeIt")
            self.assertTrue(self.ran(self.leave))
            self.near(REST, self.picture())
            self.until(self.idle, f"end of leave {turn}")
            self.assertEqual(REST, self.picture())

    def test_each_helper_reads_its_own_time_and_curve(self) -> None:
        self.open()
        for helper, ms, curve in ((self.arrive, 180, [0.2, 0.0, 0.0, 1.0, 1.0, 1.0]),
                                  (self.leave, 110, [0.4, 0.0, 1.0, 1.0, 1.0, 1.0])):
            run = self.run_of(helper)
            self.assertEqual(ms, run.property("duration"))
            text = QQmlExpression(QQmlEngine.contextForObject(run), run, "easing.bezierCurve.join()").evaluate()
            text = text[0] if isinstance(text, tuple) else text
            self.assertEqual(curve, [round(float(v), 6) for v in text.split(",")])

    def test_arrive_interrupted_half_way_ends_right(self) -> None:
        self.slow()
        self.do("openIt")
        self.win.setProperty("reducedMotion", True)
        never = self.scene()                                                  # open, with no motion in it
        self.do("closeIt")
        closed = self.scene()
        for turns in (1, 2):
            self.win.setProperty("reducedMotion", False)
            self.do("openIt")
            self.half(self.arrive)
            for turn in range(turns):
                before = self.picture()
                back = self.leave if turn == 0 else self.arrive
                self.do("closeIt" if turn == 0 else "openIt")
                self.near(before, self.picture())                             # goes on from where it is
                self.assertFalse(self.ran(self.arrive if turn == 0 else self.leave))
                self.assertTrue(self.ran(back))
                self.half(back)
            self.win.setProperty("reducedMotion", True)
            self.assertTrue(self.idle())
            self.assertEqual(closed if turns == 1 else never, self.scene())
            self.do("closeIt")

    def test_second_play_does_not_start_again(self) -> None:
        self.slow()
        self.do("openIt")
        self.half(self.arrive)
        before = self.arrive.property("progress")
        self.play(self.arrive)
        self.assertEqual(before, self.arrive.property("progress"))
        self.assertTrue(self.ran(self.arrive))

    def test_arrive_stops_when_hidden(self) -> None:
        for how in ("hide", "showMinimized"):
            for name, helper in (("openIt", "arrive"), ("closeIt", "leave")):
                with self.subTest(how=how, name=name):
                    self.slow()
                    self.do(name)
                    self.half(getattr(self, helper))
                    getattr(self.win, how)()
                    self.until(self.idle, "stopped")
                    self.assertLess(getattr(self, helper).property("progress"), 1)   # stopped, not run out
                    self.assertEqual(REST, self.picture())

    def test_leave_never_leaves_a_half_visible_item(self) -> None:
        self.slow()
        self.do("openIt")
        self.do("closeIt")
        self.half(self.leave)
        self.assertTrue(self.find("hit").property("visible"))
        self.leave.setProperty("off", True)                                   # cut half way
        self.assertFalse(self.find("hit").property("visible"))
        self.assertEqual(REST, self.picture())
        self.leave.setProperty("off", False)
        self.do("openIt")
        self.do("closeIt")
        self.half(self.leave)
        self.leave.setProperty("target", self.find("spare"))                  # another target half way
        self.assertTrue(self.idle())
        self.assertEqual(REST, self.picture())
        self.assertEqual(REST, self.picture("spare"))

    def test_helper_or_target_destroyed_half_way(self) -> None:
        self.slow()
        self.do("openIt")
        self.half(self.arrive)
        self.arrive.deleteLater()
        QCoreApplication.sendPostedEvents(self.arrive, QEvent.Type.DeferredDelete)
        self.assertEqual(REST, self.picture())                                # the item is whole
        self.play(self.leave)
        self.half(self.leave)
        box = self.find("box")
        box.deleteLater()
        QCoreApplication.sendPostedEvents(box, QEvent.Type.DeferredDelete)
        self.until(lambda: not self.ran(self.leave), "stopped")               # and no warning (see close())

    # -- nothing waits --------------------------------------------------------------------------------------
    def test_no_action_waits_for_the_motion(self) -> None:
        self.slow()
        self.do("openIt")
        self.assertEqual(["open"], self.probe.calls)
        self.assertTrue(self.ran(self.arrive))
        self.assertEqual("field", self.win.activeFocusItem().objectName())
        for at in (QPoint(21, 21), QPoint(118, 78)):                          # the final place, first frame
            QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
        self.assertEqual(["open", "click", "click"], self.probe.calls)
        self.assertTrue(self.ran(self.arrive))
        self.do("closeIt")
        self.assertEqual("close", self.probe.calls[-1])
        self.assertFalse(self.win.property("open"))
        self.assertTrue(self.ran(self.leave))


if __name__ == "__main__":
    unittest.main()
