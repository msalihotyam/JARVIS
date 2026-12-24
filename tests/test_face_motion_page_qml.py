"""MOTIONPAGE1: the page of the right pane, the service-off screen and the two pairing screens slide in.

A half-way state is reached with the duration token at SLOW ms and is always SEEN (0 < progress < 1) before the
test goes on; "at once" is read in the same event turn. So no assert depends on the load of the machine.
"""

import os
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import Property, QCoreApplication, QEvent, QObject, QPoint, QPointF, Qt, QUrl, Signal, Slot
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import jarvis.face.view  # noqa: F401  registers the Theme singleton
from jarvis.face import tokens

_APP = QApplication.instance() or QApplication([])
QML_DIR = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
SLOW = 2000
WAIT_S = 20.0
REST = (1.0, 1.0, 0.0, 0.0)
STEP = float(tokens.as_qml_dict()["space_8"])
# Kalanlar can hold a stop button: it stays in place and is never fainter than 0.6 (R7).
ARRIVALS = (("konveyor", (0.0, 1.0, STEP, 0.0)), ("kalanlar", (0.6, 1.0, 0.0, 0.0)))
CODE = {"visible": True, "codeText": "482 913", "leftLabel": "4:59", "note": "Kodu diğer bilgisayarda gir."}
PAIR = {"address": "100.64.0.7", "port": "48117", "code": "1234 5678", "name": "Nitro", "status": "idle",
        "message": "", "errors": {}, "canSubmit": True}
WINDOW = """
import QtQuick
import QtQuick.Controls
Window {
    id: win
    width: 900; height: 760; visible: true
    property bool reducedMotion: false
    property bool shown: %s
    %s
}
"""
PANE = """
    component Page: Item {
        property string name
        MouseArea { objectName: "press" + parent.name; width: 60; height: 40; onClicked: face.press(parent.name) }
        TextInput { objectName: "input" + parent.name; y: 50; width: 60; height: 20 }
        Text { objectName: "rows" + parent.name; y: 80; text: face.board.rows }
    }
    Loader {
        active: win.shown
        height: parent.height
        sourceComponent: RightPane {
            kalanlarItem: Component { Page { name: "Kalanlar" } }
            konveyorItem: Component { Page { name: "Konveyor" } }
        }
    }
"""
# The real page behind Kalanlar, in a ScrollView as FaceWindow.qml has it.
REMAINING = PANE.replace('Page { name: "Kalanlar" }', """ScrollView {
        id: scroll
        contentWidth: availableWidth
        contentHeight: Math.max(availableHeight, remaining.implicitHeight)
        RemainingTab { id: remaining; width: scroll.availableWidth; height: scroll.contentHeight }
    }""")
JOB = {"id": "job-1", "title": "Rapor", "state": "sürüyor", "stoppable": True, "reason": ""}
SERVICE = "ServiceOff { anchors.fill: parent; visible: face.serviceOff }"
SCREEN = "PairScreen { anchors.fill: parent; visible: win.shown }"
LOADED = "Loader { anchors.fill: parent; active: win.shown; sourceComponent: PairScreen {} }"
CARD = "PairCodeCard { x: 40; y: 40 }"


class Face(QObject):
    changed = Signal()

    def __init__(self, **motion) -> None:
        super().__init__()
        self.values = {"tokens": {**tokens.as_qml_dict(), **motion}, "pane": {"tab": "kalanlar"},
                       "board": {"rows": "1"}, "serviceOff": False, "serviceNote": "", "serviceStarting": False,
                       "pair": dict(PAIR), "pairCode": {"visible": False},
                       "remaining": {}, "jobs": {"running": [JOB], "queued": [], "done": []}}
        self.calls: list = []

    def put(self, **values) -> None:
        self.values.update(values)
        self.changed.emit()

    def motion(self, ms: int) -> None:
        self.put(tokens={**self.values["tokens"], "motion_medium": ms})

    tokens = Property("QVariantMap", lambda s: s.values["tokens"], notify=changed)
    pane = Property("QVariantMap", lambda s: s.values["pane"], notify=changed)
    board = Property("QVariantMap", lambda s: s.values["board"], notify=changed)
    serviceOff = Property(bool, lambda s: s.values["serviceOff"], notify=changed)
    serviceNote = Property(str, lambda s: s.values["serviceNote"], notify=changed)
    serviceStarting = Property(bool, lambda s: s.values["serviceStarting"], notify=changed)
    pair = Property("QVariantMap", lambda s: s.values["pair"], notify=changed)
    pairCode = Property("QVariantMap", lambda s: s.values["pairCode"], notify=changed)
    remaining = Property("QVariantMap", lambda s: s.values["remaining"], notify=changed)
    jobs = Property("QVariantMap", lambda s: s.values["jobs"], notify=changed)

    @Slot(str)
    def stopJob(self, job):
        self.calls.append(("stopJob", job))

    @Slot(str)
    def press(self, name):
        self.calls.append(("press", name))

    @Slot(str)
    def paneTab(self, key):
        self.calls.append(("paneTab", key))
        self.put(pane={"tab": key})

    @Slot()
    def startService(self):
        self.calls.append(("startService",))

    @Slot(str, str)
    def pairEdit(self, key, text):
        self.calls.append(("pairEdit", key, text))
        self.put(pair={**self.values["pair"], key: text})

    @Slot()
    def pairSubmit(self):
        self.calls.append(("pairSubmit",))

    @Slot()
    def pairCodeHide(self):
        self.calls.append(("pairCodeHide",))
        self.put(pairCode={"visible": False})


class Pages(unittest.TestCase):
    def open(self, body: str, helper: str, shown: bool = False, **motion) -> None:
        self.face, self.helper, warnings = Face(**motion), helper, []
        engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda ws: warnings.extend(w.toString() for w in ws))
        engine.rootContext().setContextProperty("face", self.face)
        engine.loadData((WINDOW % (str(shown).lower(), body)).encode(),
                        QUrl.fromLocalFile(str(QML_DIR / "_motion_page_harness.qml")))
        self.assertEqual([], warnings)
        self.win = engine.rootObjects()[0]
        self.assertIsInstance(self.win, QQuickWindow)
        if body == SERVICE:                              # its file has a closed list of names (test_face_shell2)
            root = self.win.findChild(QObject, "serviceOff")
            helpers = [o for o in root.children() if o.property("progress") is not None]
            self.assertEqual(1, len(helpers))
            helpers[0].setObjectName("serviceArrive")
            self.win.findChild(QObject, "serviceOffText").parentItem().setObjectName("serviceContent")

        def close(win=self.win, _alive=self.face) -> None:
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(engine, QEvent.Type.DeferredDelete)
            self.assertEqual([], warnings)
        self.addCleanup(close)
        self.assertTrue(QTest.qWaitForWindowExposed(self.win))

    def items(self) -> list:
        """The items on the stage in tree order, laid out as the next frame would show them."""
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        out, todo = [], [self.win.contentItem()]
        while todo:
            item = todo.pop()
            item.ensurePolished()
            out.append(item)
            todo.extend(reversed(item.childItems()))
        return out

    def find(self, name: str):
        found = [i for i in self.items() if i.objectName() == name] or [self.win.findChild(QObject, name)]
        self.assertEqual(1, len(found), name)
        self.assertIsNotNone(found[0], name)
        return found[0]

    def running(self) -> bool:
        helper = self.find(self.helper)
        runs = [o for o in helper.findChildren(QObject) if o.inherits("QQuickNumberAnimation")]
        self.assertEqual(1, len(runs))
        return bool(helper.property("running") or runs[0].property("running"))

    def until(self, test, what: str) -> None:
        end = time.monotonic() + WAIT_S                                       # a bound only, never the result
        while not test():
            if time.monotonic() > end:
                self.fail(f"not reached: {what}")
            QTest.qWait(5)

    def half(self) -> None:
        helper = self.find(self.helper)
        self.until(lambda: 0 < helper.property("progress") < 1 and self.running(), "half way")

    def finish(self) -> None:
        """End a slow run now and leave the slow token for the next one."""
        self.face.motion(0)
        self.assertFalse(self.running())
        self.face.motion(SLOW)
        self.assertFalse(self.running())

    def picture(self, name: str) -> tuple:
        item = self.find(name)
        shift = item.findChild(QObject, "motionShift", Qt.FindChildOption.FindDirectChildrenOnly)
        moved = (shift.property("x"), shift.property("y")) if shift else (0.0, 0.0)
        return (item.property("opacity"), item.property("scale"), *moved)

    def scene(self) -> dict:
        """The scene as it stands when the layout has come to rest."""
        last = None
        for _ in range(10):
            now = self.read()
            if now == last:
                return now
            last = now
        self.fail("the layout does not come to rest")

    def read(self) -> dict:
        focus = self.win.activeFocusItem()
        out = {"focus": focus.objectName() if focus else None}
        for n, item in enumerate(self.items()):
            name = f"{n}:{item.objectName()}"
            at = item.mapToScene(QPointF(0, 0))
            for key in ("visible", "enabled", "opacity", "scale", "x", "y", "width", "height"):
                out[f"{name}.{key}"] = item.property(key)
            out[f"{name}.scene"] = (at.x(), at.y())
        return out

    def rest_point(self, name: str) -> QPoint:
        """The middle of an item where it is when nothing moves."""
        self.scene()                                                          # laid out, no time passes
        item = self.find(name)
        at = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        for owner in ("panePage", "serviceContent", "pairColumn", "pairCodeLoader"):
            if self.win.findChild(QObject, owner):
                at -= QPointF(*self.picture(owner)[2:])
        return at.toPoint()

    def click(self, name: str) -> list:
        before = len(self.face.calls)
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.rest_point(name))
        return self.face.calls[before:]

    def same_end(self, body: str, helper: str, target: str, steps: tuple) -> None:
        """Every step twice over: the scene after it is the same without motion and after a real run."""
        seen = []
        for ms in (0, 180):
            self.open(body, helper, motion_medium=ms)
            got, ran = [], []
            for do in steps * 2:
                do()
                ran.append(self.running())
                self.until(lambda: not self.running(), "end of the motion")
                got.append(self.scene())
                self.assertEqual(REST, self.picture(target))
            seen.append(got)
            self.assertEqual(ms > 0, any(ran))                               # the second pass did move
        for n, (off, on) in enumerate(zip(*seen, strict=True)):
            self.assertEqual(off, on, f"step {n}")

    def tab(self, key: str) -> None:
        self.face.put(pane={"tab": key})

    def show(self, on: bool = True) -> None:
        self.win.setProperty("shown", on)

    # -- negatives ------------------------------------------------------------------------------------------
    def test_first_load_and_a_new_board_play_nothing(self) -> None:
        self.open(PANE, "paneArrive", motion_medium=SLOW)
        for key in ("kalanlar", "konveyor"):                                  # loaded into a window already on screen
            self.tab(key)
            self.show()
            self.assertFalse(self.running(), key)
            self.assertEqual(REST, self.picture("panePage"))
            for rows in ("2", "3"):
                self.face.put(board={"rows": rows}, pane={"tab": key})
                self.assertEqual(rows, self.find("rows" + key.capitalize()).property("text"))
                self.assertFalse(self.running(), key)
            self.show(False)
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_an_unknown_tab_of_the_shown_page_plays_nothing(self) -> None:
        self.open(PANE, "paneArrive", shown=True, motion_medium=SLOW)
        self.tab("no such tab")                                               # it shows Kalanlar, which is there
        self.assertFalse(self.running())
        self.assertEqual(REST, self.picture("panePage"))

    def test_edits_errors_and_status_of_the_form_play_nothing(self) -> None:
        self.open(SCREEN, "pairArrive", motion_medium=SLOW)
        self.show()
        self.finish()
        for change in ({"address": "100.64.0.8"}, {"errors": {"code": "Kod 8 haneli"}}, {"status": "sending"},
                       {"status": "failed", "message": "Bağlanamadı"}, {"status": "done", "message": "Eşleşti"}):
            self.face.put(pair={**PAIR, **change})
            self.assertFalse(self.running(), change)
            self.assertEqual(REST, self.picture("pairColumn"))

    def test_the_time_left_of_the_code_plays_nothing(self) -> None:
        self.open(CARD, "pairCodeArrive", motion_medium=SLOW)
        self.face.put(pairCode=CODE)
        self.finish()
        for left in ("4:58", "4:57"):
            self.face.put(pairCode={**CODE, "leftLabel": left})
            self.assertFalse(self.running(), left)
            self.assertEqual(REST, self.picture("pairCodeLoader"))

    def test_start_text_of_the_service_screen_plays_nothing(self) -> None:
        self.open(SERVICE, "serviceArrive", motion_medium=SLOW)
        self.face.put(serviceOff=True)
        self.finish()
        for change in ({"serviceStarting": True}, {"serviceStarting": False, "serviceNote": "Servis başlamadı"}):
            self.face.put(**change)
            self.assertFalse(self.running(), change)
            self.assertEqual(REST, self.picture("serviceContent"))

    def test_leaving_half_way_ends_at_once(self) -> None:
        for body, helper, target, on, off in (
                (SERVICE, "serviceArrive", "serviceContent",
                 lambda: self.face.put(serviceOff=True), lambda: self.face.put(serviceOff=False)),
                (SCREEN, "pairArrive", "pairColumn", self.show, lambda: self.show(False)),
                (CARD, "pairCodeArrive", "pairCodeLoader",
                 lambda: self.face.put(pairCode=CODE), lambda: self.face.put(pairCode={"visible": False}))):
            self.open(body, helper, motion_medium=SLOW)
            self.face.motion(0)
            on()
            self.scene()                                  # laid out once: a Loader keeps the size of its last page
            off()
            before = self.scene()                                             # gone, without any motion
            self.face.motion(SLOW)
            for turn in range(2):
                on()
                self.half()
                off()
                self.assertFalse(self.running(), (helper, turn))
                self.assertEqual(REST, self.picture(target))
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.assertEqual(before, self.scene(), (helper, turn))
            on()                                                              # it comes back from the start
            self.assertTrue(self.running())
            self.assertEqual(STEP, self.picture(target)[3])

    def test_a_hidden_window_runs_nothing(self) -> None:
        for body, helper, target, on, shown in (
                (PANE, "paneArrive", "panePage", lambda: self.tab("konveyor"), True),
                (SERVICE, "serviceArrive", "serviceContent", lambda: self.face.put(serviceOff=True), False),
                (SCREEN, "pairArrive", "pairColumn", self.show, False),
                (CARD, "pairCodeArrive", "pairCodeLoader", lambda: self.face.put(pairCode=CODE), False)):
            self.open(body, helper, shown=shown, motion_medium=SLOW)
            on()
            self.half()
            self.win.hide()
            self.assertFalse(self.running(), helper)
            self.assertEqual(REST, self.picture(target))
            self.win.show()
            self.assertFalse(self.running(), helper)                          # back on screen: nothing arrives again

    # -- the motion -----------------------------------------------------------------------------------------
    def test_tab_change_same_end_with_and_without_motion(self) -> None:
        self.same_end(PANE.replace("win.shown", "true"), "paneArrive", "panePage",
                      (lambda: self.tab("konveyor"), lambda: self.tab("kalanlar")))

    def test_service_off_same_end_with_and_without_motion(self) -> None:
        self.same_end(SERVICE, "serviceArrive", "serviceContent",
                      (lambda: self.face.put(serviceOff=True), lambda: self.face.put(serviceOff=False)))

    def test_pair_screen_same_end_with_and_without_motion(self) -> None:
        self.same_end(SCREEN, "pairArrive", "pairColumn", (self.show, lambda: self.show(False)))

    def test_pair_code_same_end_with_and_without_motion(self) -> None:
        self.same_end(CARD, "pairCodeArrive", "pairCodeLoader",
                      (lambda: self.face.put(pairCode=CODE), lambda: self.face.put(pairCode={"visible": False})))

    def test_konveyor_slides_in_and_kalanlar_only_fades(self) -> None:
        self.open(PANE, "paneArrive", shown=True, motion_medium=SLOW)
        for key, start in ARRIVALS * 2:
            self.tab(key)
            self.assertTrue(self.running())
            self.assertEqual(start, self.picture("panePage"), key)
            self.finish()

    def test_fast_tab_changes_end_on_the_last(self) -> None:
        self.open(PANE, "paneArrive", shown=True, motion_medium=SLOW)
        for key, start in ARRIVALS * 2:                                 # each one while the last one runs
            self.tab(key)
            self.assertEqual(start, self.picture("panePage"), key)
            self.half()
        self.assertTrue(self.find("paneBodyKalanlar").property("visible"))
        self.assertFalse(self.find("paneBodyKonveyor").property("visible"))
        self.finish()
        self.assertEqual(REST, self.picture("panePage"))

    def test_stop_button_is_whole_from_the_first_frame(self) -> None:
        """R7 on the real Kalanlar page: all four edges of Durdur are hit where they rest, and it can be seen."""
        self.open(REMAINING, "paneArrive", shown=True, motion_medium=0)
        self.scene()
        stop = self.find("jobStop")
        rest = stop.mapRectToScene(stop.boundingRect())
        self.assertTrue(stop.isVisible() and rest.width() > 2 * STEP and rest.height() > 2 * STEP)
        box = rest.toAlignedRect()
        self.assertEqual(box, rest.toRect())                                  # whole pixels: the edge is the edge
        mid = box.center()
        edges = {"left": QPoint(box.left(), mid.y()), "right": QPoint(box.right(), mid.y()),
                 "top": QPoint(mid.x(), box.top()), "bottom": QPoint(mid.x(), box.bottom())}
        self.face.motion(SLOW)
        for _ in range(2):
            self.tab("konveyor")
            self.assertEqual((0.0, 1.0, STEP, 0.0), self.picture("panePage"))  # another page still slides
            self.tab("kalanlar")
            self.scene()                                                      # laid out, no time passes
            for when in ("first frame", "half way"):
                self.assertTrue(self.running(), when)
                stop = item = self.find("jobStop")
                self.assertEqual(rest, stop.mapRectToScene(stop.boundingRect()), when)
                seen = 1.0
                while item is not None:
                    seen *= item.opacity()
                    item = item.parentItem()
                self.assertGreaterEqual(seen, 0.6, when)
                for edge, at in edges.items():
                    before = len(self.face.calls)
                    QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
                    self.assertEqual([("stopJob", "job-1")], self.face.calls[before:], (when, edge))
                self.half()

    def test_a_loaded_pair_screen_arrives_too(self) -> None:
        self.open(LOADED, "pairArrive", motion_medium=SLOW)                   # the host is free to use a Loader
        for _ in range(2):
            self.show()
            self.assertTrue(self.running())
            self.assertEqual((0.0, 1.0, 0.0, STEP), self.picture("pairColumn"))
            self.finish()
            self.assertEqual(REST, self.picture("pairColumn"))
            self.show(False)
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_pair_code_is_readable_from_the_first_frame(self) -> None:
        self.open(CARD, "pairCodeArrive", motion_medium=SLOW)
        for code in ("482 913", "771 204"):
            self.face.put(pairCode={**CODE, "codeText": code})
            self.assertTrue(self.running())
            self.assertEqual((1.0, 1.0, 0.0, STEP), self.picture("pairCodeLoader"))
            for name in ("pairCodeText", "pairCodeLeft"):
                item = self.find(name)
                self.assertTrue(item.isVisible(), name)
                while item is not None:                                       # nothing above it is faded either
                    self.assertEqual(1.0, item.opacity(), item.objectName())
                    item = item.parentItem()
            self.assertEqual(code, self.find("pairCodeText").property("text"))
            self.face.put(pairCode={"visible": False})
            self.assertFalse(self.running())
            self.assertEqual(REST, self.picture("pairCodeLoader"))
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_no_action_waits_for_the_motion(self) -> None:
        """Each click is on the first frame, at the place the thing has at rest, and is read in the same turn."""
        self.open(PANE, "paneArrive", shown=True, motion_medium=SLOW)
        for key in ("konveyor", "kalanlar") * 2:
            name = key.capitalize()
            self.assertEqual([("paneTab", key)], self.click("paneTab" + name))
            self.assertTrue(self.running())
            self.assertEqual([("press", name)], self.click("press" + name))
            self.find("input" + name).forceActiveFocus()
            self.assertEqual("input" + name, self.win.activeFocusItem().objectName())

        self.open(SERVICE, "serviceArrive", motion_medium=SLOW)
        for _ in range(2):
            self.face.put(serviceOff=True)
            self.assertTrue(self.running())
            self.assertEqual([("startService",)], self.click("serviceStart"))
            self.face.put(serviceOff=False)

        self.open(SCREEN, "pairArrive", motion_medium=SLOW)
        for _ in range(2):
            self.show()
            self.assertTrue(self.running())
            self.assertEqual([("pairSubmit",)], self.click("pairSubmit"))
            self.click("pairName")
            self.assertEqual("pairName", self.win.activeFocusItem().objectName())
            before = len(self.face.calls)
            QTest.keyClick(self.win, Qt.Key.Key_X)
            self.assertEqual(1, len(self.face.calls) - before)
            self.assertEqual(("pairEdit", "name"), self.face.calls[-1][:2])
            self.show(False)

        self.open(CARD, "pairCodeArrive", motion_medium=SLOW)
        for _ in range(2):
            self.face.put(pairCode=CODE)
            self.assertTrue(self.running())
            self.assertEqual([("pairCodeHide",)], self.click("pairCodeClose"))
            self.assertFalse(self.running())


if __name__ == "__main__":
    unittest.main()
