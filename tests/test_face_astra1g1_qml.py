"""Astra 09 desktop dock with the production mini composer and recording face slots."""
import re
import unittest

from tests import adversarial
from tests import test_face_ring_dock_qml as dock  # offscreen app and Theme registration

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Property, Qt, QUrl, Signal
from PySide6.QtQml import QQmlComponent, QQmlEngine, QQmlExpression, QQmlProperty
from PySide6.QtTest import QTest

T = dock.TOKENS
HOST = b"""import QtQuick
Window {
    id: host
    visible: true
    width: face.tokens.size_ring + view.growLeft
    height: face.tokens.size_ring + view.growUp
    property int opens: 0
    RingWindow {
        id: view
        anchors.fill: parent
        onOpened: host.opens += 1
    }
}
"""


class CardFace(dock.FakeFace):
    cardsChanged = Signal()
    cards = Property("QVariantMap", lambda s: s.values.get("cards", {}), notify=cardsChanged)


def center(item):
    return item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()


def accessible_name(item):
    return QQmlExpression(QQmlEngine.contextForObject(item), item, "Accessible.name").evaluate()[0]


def surface(case, item, side, radius, fill, border):
    case.assertEqual((side, side), (item.width(), item.height()))
    case.assertEqual(radius, item.property("radius"))
    case.assertEqual(dock.colour(fill), item.property("color"))
    case.assertEqual(T["ring_rim_w"], QQmlProperty(item, "border.width").read())
    case.assertEqual(dock.colour(border), QQmlProperty(item, "border.color").read())


class AstraDockTests(unittest.TestCase):
    def window(self, reduced=True, **values):
        face = CardFace(reduced, **values)
        engine = QQmlEngine()
        warnings = []
        engine.warnings.connect(lambda errors: warnings.extend(e.toString() for e in errors))
        engine.rootContext().setContextProperty("face", face)
        component = QQmlComponent(engine, engine)
        component.setData(HOST, QUrl.fromLocalFile(str(dock.QML / "AstraDockHost.qml")))
        win = component.create()
        self.assertIsNotNone(win, component.errorString())

        def close(keep_face_alive=face):
            win.close()
            win.deleteLater()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            self.assertEqual([], warnings)

        self.addCleanup(close)
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        return win, face

    def test_disc_and_pointer_states(self):
        win, face = self.window(talkAvailable=False)
        hit, disc = dock.find(win, "ringArea"), dock.find(win, "disc")
        self.assertEqual((T["size_ring"],) * 2, (win.width(), win.height()))
        self.assertEqual((win.width(), win.height()), (hit.width(), hit.height()))
        self.assertEqual(center(hit), center(disc))
        side = T["ring_box"]
        QTest.mouseMove(win, QPointF(-10, -10).toPoint())
        surface(self, disc, side, side / 2, "color_canvas", "color_rim")
        QTest.mouseMove(win, center(hit))
        surface(self, disc, side, side / 2, "color_field", "color_success")
        face.set(ring="needs_you")
        QTest.mousePress(win, Qt.LeftButton, Qt.NoModifier, center(hit))
        surface(self, disc, side, side / 2, "color_hover", "color_warning")
        QTest.mouseRelease(win, Qt.LeftButton, Qt.NoModifier, center(hit))
        self.assertEqual(1, win.property("opens"))
        self.assertEqual([], face.calls)

    def test_mini_geometry_and_palette(self):
        win, _ = self.window(composer=dock.composer("typing", "Merhaba"))
        mic, body = dock.find(win, "ringMic"), dock.find(win, "composerBody")
        self.assertEqual((T["size_control_min"],) * 2, (mic.width(), mic.height()))
        surface(self, dock.find(win, "ringMicFace"), T["space_40"], T["radius_12"], "color_field", "color_rim")
        self.assertEqual(T["size_mini_box"], body.width())
        self.assertEqual(T["radius_18"], body.property("radius"))
        self.assertEqual(dock.colour("color_field"), body.property("color"))
        self.assertEqual(dock.colour("color_rim"), QQmlProperty(body, "border.color").read())
        self.assertEqual(T["space_14"], dock.rect(win, dock.find(win, "disc"))[0] - body.width())
        self.assertEqual(T["type_input_size"], dock.find(win, "composerText").property("font").pixelSize())
        surface(self, dock.find(win, "sendButton"), T["size_control_min"], T["radius_12"],
                "color_accent", "color_accent")

    def test_shadow_layers_and_quit_menu(self):
        win, _ = self.window()
        ring = dock.find(win, "dockRing")
        layers = [item for item in ring.parentItem().childItems() if item.objectName() == "dockShadow"]
        self.assertEqual(2, len(layers))
        for item, key in zip(layers, ("shadow_ring_", "shadow_ring_2_")):
            self.assertEqual(T["ring_box"] + 2 * T[key + "blur"], item.width())
            offset = center(item) - center(ring)
            self.assertEqual((T[key + "x"], T[key + "y"]), (offset.x(), offset.y()))
            self.assertEqual(tuple(T[key + "ink_" + k] for k in "rgba"), item.property("ink").getRgb())
        menu = win.findChild(QObject, "ringMenu")
        panel = QQmlProperty(menu, "background").read()
        self.assertEqual(T["radius_12"], panel.property("radius"))
        self.assertEqual(dock.colour("color_float"), panel.property("color"))
        self.assertEqual(dock.colour("color_border"), QQmlProperty(panel, "border.color").read())
        quit_item = win.findChild(QObject, "quitItem")
        self.assertGreaterEqual(quit_item.property("implicitHeight"), T["size_control_min"])
        self.assertEqual(T["type_button_size"], quit_item.property("contentItem").property("font").pixelSize())

    def test_explicit_send_click_and_enter(self):
        def check(text):
            win, face = self.window(composer=dock.composer("typing", text, mode="yazili"))
            button = dock.find(win, "sendButton")
            self.assertTrue(button.isVisible())
            self.assertEqual("Gönder", accessible_name(button))
            self.assertEqual([], face.calls)
            QTest.mouseClick(win, Qt.LeftButton, Qt.NoModifier, center(button))
            self.assertEqual([("send",)], face.calls)
            dock.find(win, "composerText").forceActiveFocus()
            QTest.keyClick(win, Qt.Key_Return)
            self.assertEqual([("send",)] * 2, face.calls)
            QTest.keyClick(win, Qt.Key_Enter, Qt.KeypadModifier)
            self.assertEqual([("send",)] * 3, face.calls)

        adversarial.each(self, ("Kısa", "Uzun metin " * 90), check)

    def test_reduced_motion_stops_the_whole_ring_window(self):
        win, face = self.window()
        root = dock.find(win, "ringView")
        ring = dock.find(win, "dockRing")
        self.assertTrue(ring.property("reducedMotion"))
        self.assertEqual(0, ring.property("fade"))
        for phase in ("listening", "transcribing", "understood", "typing"):
            face.set(ring="listening" if phase == "listening" else "thinking",
                     composer=dock.composer(phase, "Taslak" if phase == "typing" else ""))
            for level in (0, 1):
                face.set(levels=[level])
                QCoreApplication.processEvents()
                animations = [o for o in root.findChildren(QObject) if o.inherits("QQuickAbstractAnimation")]
                self.assertIn("swellAnim", [a.objectName() for a in animations])
                self.assertIn("transcribingRun", [a.objectName() for a in animations])
                self.assertEqual([], [a.objectName() for a in animations if a.property("running")])
                if phase == "listening":
                    self.assertEqual(T["ring_bar_still"], dock.find(win, "bars").property("length"))
        self.assertEqual([], face.calls)

    def test_audio_level_tracks_the_latest_sample(self):
        win, face = self.window(reduced=False, ring="listening")
        ring = dock.find(win, "dockRing")
        self.assertEqual(T["motion_fast"], ring.property("fade"))

        def check(sample):
            face.set(levels=[0.4, sample])
            expected = sample if 0 <= sample <= 1 else 0
            self.assertEqual(expected, ring.property("level"))

        adversarial.each(self, (0, 0.75, 1, *adversarial.HOSTILE_NUMBERS[3:6]), check)
        self.assertEqual([], face.calls)

    def test_local_and_remote_pending_update_races_dictation(self):
        local, remote = self.window(), self.window()
        for win, face in (local, remote):
            face.set(ring="listening", composer=dock.composer("listening"))
            self.assertFalse(dock.find(win, "pendingShield").isVisible())
            face.set(cards={"a": {"waiting": True, "canDecide": win is local[0]},
                            "b": {"waiting": False, "canDecide": False}})
            self.assertTrue(dock.find(win, "pendingShield").isVisible())
            self.assertEqual(1, dock.find(win, "dockRing").property("count"))
        # The two views receive the same resolution on opposite sides of the final draft.
        local[1].set(cards={})
        self.assertFalse(dock.find(local[0], "pendingShield").isVisible())
        self.assertTrue(dock.find(remote[0], "pendingShield").isVisible())
        for win, face in (local, remote):
            face.set(ring="needs_you", composer=dock.composer("understood", "Taslak"))
            self.assertTrue(dock.find(win, "shield").isVisible())
            self.assertFalse(dock.find(win, "pendingShield").isVisible())
            for item in win.findChildren(QObject):
                self.assertNotRegex(item.objectName().lower(), "approve|reject")
                self.assertNotIn(item.property("text"), ("Onayla", "Reddet"))
            face.set(cards={}, ring="idle")
            self.assertEqual([], face.calls)

    def test_no_decision_or_automatic_send_path(self):
        for name in ("RingDock", "RingWindow", "StatusRing", "Composer", "SendButton", "AnswerStrip", "TalkButton"):
            source = (dock.QML / (name + ".qml")).read_text(encoding="utf-8")
            code = re.sub(r"//[^\n]*", "", source)
            self.assertNotRegex(code, r"ApprovalCard|cardTap|cardApprove|cardReject|Onayla|Reddet")
            if name == "TalkButton":
                self.assertEqual(["talk.ticks += 1"], re.findall(r"onTriggered:\s*([^\n]+)", code))
            else:
                self.assertNotRegex(code, r"\bTimer\s*\{")
            if name not in ("Composer", "SendButton"):
                self.assertNotRegex(code, r"\bface\.send\b")
