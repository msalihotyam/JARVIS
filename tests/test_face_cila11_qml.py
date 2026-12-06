"""FACECILA11: motion as the canvas - hover, press, selection and send-enable fade on the design's durations.

A small change (hover, press, icon/text button colour, send-enable) takes motion_fast, a selection (mode switch,
pane tab) takes motion_medium, both on the token curve; reduced motion (motion_medium === 0) makes every one 0.
Only colour Behaviors: no Timer, no geometry Behavior, no state change in QML. GERÇEK KURULUMLAR: the Predator
(local) and Nitro (remote) windows load these same QML files with no host branch, so these checks cover both.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

from tests import qml_contract
from tests import test_face_cila2_qml as cila2      # module aliases: their TestCases are not collected twice
from tests import test_face_full_layout as full

from PySide6.QtCore import SIGNAL, QEasingCurve, QObject, Qt  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402

from jarvis.face import view  # noqa: E402

QML = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
ANIMS = {"sendFillMotion": "motion_fast", "sendBorderMotion": "motion_fast", "sendGlyphMotion": "motion_fast",
         "iconButtonFillMotion": "motion_fast", "iconButtonGlyphMotion": "motion_fast",
         "textButtonFillMotion": "motion_fast", "attachShotMotion": "motion_fast",
         "modeLabelMotion": "motion_medium", "paneTabLabelMotion": "motion_medium"}
SHOWN = {"sendFillMotion", "sendBorderMotion", "sendGlyphMotion", "iconButtonFillMotion", "iconButtonGlyphMotion",
         "modeLabelMotion", "paneTabLabelMotion"}       # on screen in the full layout at rest
FILES = ("Header.qml", "ModeSwitch.qml", "SendButton.qml", "RightPane.qml", "IconButton.qml", "Composer.qml")
CURVE_LINE = ("readonly property var curve: "
              "[t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]")
LEFT, NONE = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier


def zero_motion(flat: dict) -> dict:
    """The reduced-motion token map: every motion duration 0, the curve kept."""
    return {k: 0 if k.startswith("motion_") and not k.startswith("motion_curve_") else v for k, v in flat.items()}


class Cila11Tests(unittest.TestCase):
    setUp = full.FullLayoutTests.setUp
    tearDown = full.FullLayoutTests.tearDown
    _message = full.FullLayoutTests._message
    open = full.FullLayoutTests.open
    find = cila2.Cila2Tests.find
    settle = cila2.Cila2Tests.settle
    centre = staticmethod(cila2.Cila2Tests.centre)

    def open_still(self):
        real = view.tokens.as_qml_dict
        with mock.patch.object(view.tokens, "as_qml_dict", lambda *a, **k: zero_motion(real(*a, **k))):
            return self.open(1920, 1080, True)

    @staticmethod
    def motions(root) -> list:
        """Every FACECILA11 animation under ``root``: each Behavior is a direct child of the item it animates and
        its animation is the Behavior's QObject child (PySide has no converter for QQuickAbstractAnimation*)."""
        found = []
        for item in cila2.walk(root):
            for obj in item.findChildren(QObject, options=Qt.FindChildOption.FindDirectChildrenOnly):
                if not obj.metaObject().className().startswith("QQuickBehavior"):
                    continue
                for a in obj.findChildren(QObject):
                    if a.objectName().endswith("Motion"):
                        easing = a.property("easing")
                        found.append((a.objectName(), {
                            "cls": a.metaObject().className(), "duration": a.property("duration"),
                            "easing": easing.type().value, "running": a.property("running"),
                            "curve": [v for p in easing.toCubicSpline() for v in (p.x(), p.y())]}))
        return found

    def test_durations_and_curve_with_motion_on(self) -> None:                        # acc 1, 4; negative 4
        win, _face = self.open(1920, 1080, True)
        t = self.find(win, "header").property("t")
        self.assertEqual((120, 200), (t["motion_fast"], t["motion_medium"]))
        curve = [round(t[k], 6) for k in ("motion_curve_x1", "motion_curve_y1", "motion_curve_x2",
                                          "motion_curve_y2")] + [1.0, 1.0]
        found = self.motions(win.contentItem())
        self.assertLessEqual(SHOWN, {name for name, _ in found})
        self.assertLessEqual({name for name, _ in found}, set(ANIMS))
        for name, anim in found:
            with self.subTest(name=name):
                self.assertIn(anim["cls"], ("QQuickColorAnimation", "QQuickNumberAnimation"))
                self.assertEqual(t[ANIMS[name]], anim["duration"])
                self.assertEqual(QEasingCurve.Type.BezierSpline.value, anim["easing"])
                self.assertEqual(curve, [round(v, 6) for v in anim["curve"]])

    def test_reduced_motion_makes_every_behavior_0(self) -> None:                     # acc 2; negative 1, 4
        win, _face = self.open_still()
        t = self.find(win, "header").property("t")
        self.assertEqual((0, 0), (t["motion_fast"], t["motion_medium"]))
        self.assertTrue(win.property("reducedMotion"))
        found = self.motions(win.contentItem())
        self.assertLessEqual(SHOWN, {name for name, _ in found})
        self.assertEqual([], [name for name, anim in found if anim["duration"] != 0])

    def test_hovering_a_disabled_send_changes_nothing(self) -> None:                  # negative 2
        win, _face = self.open(1920, 1080, True)
        t = self.find(win, "header").property("t")
        send = self.find(win, "sendButton")
        self.assertFalse(send.property("live"))
        before = send.property("color").name(QColor.NameFormat.HexArgb)
        QTest.mouseMove(win, self.centre(send))
        QTest.qWait(int(2 * t["motion_fast"]))
        self.assertEqual(before, send.property("color").name(QColor.NameFormat.HexArgb))
        self.assertEqual([], [name for name, anim in self.motions(send) if anim["running"]])

    def test_a_click_calls_its_slot_once_with_motion_on(self) -> None:                # negative 3
        win, face = self.open(1920, 1080, True)
        t = self.find(win, "header").property("t")
        self.assertEqual(200, t["motion_medium"])
        tabs = QSignalSpy(face, SIGNAL("paneChanged()"))
        toggled = QSignalSpy(self.find(win, "header"), SIGNAL("fullToggled()"))
        QTest.mouseClick(win, LEFT, NONE, self.centre(self.find(win, "paneTabKonveyor")))
        label, text1 = self.find(win, "paneTabKonveyorLabel"), QColor(t["color_text1"]).name()
        for _ in range(100):                                    # the label fades in over motion_medium
            if label.property("color").name() == text1:
                break
            QTest.qWait(10)
        self.assertEqual((1, "konveyor", text1), (tabs.count(), face.property("pane")["tab"],
                                                  label.property("color").name()))
        QTest.mouseClick(win, LEFT, NONE, self.centre(self.find(win, "fullButton")))
        self.settle(win)
        self.assertEqual((1, 1), (toggled.count(), tabs.count()))

    def test_static_contract(self) -> None:                                           # acc 1-4, QML contract
        sources = {name: (QML / name).read_text(encoding="utf-8") for name in FILES}
        for name, text in sources.items():
            with self.subTest(file=name):
                # the checker reads only Text.PlainText as plain; a TextEdit's PlainText is the same rule
                self.assertEqual([], [f for f in qml_contract.check(text)
                                      if f.detail != "textFormat: TextEdit.PlainText"])
                self.assertNotRegex(text, r"\bTimer\b|console\.|onPressAndHold|Qt\.platform")   # no host branch
                self.assertEqual([], re.findall(r"\bBehavior\s+on\s+(?!(?:color|border\.color|opacity)\s*\{)\S+", text))
                if re.search(r"\w\.curve\b", text):
                    self.assertIn(CURVE_LINE, text)
        text = "\n".join(sources.values())
        motions = re.findall(r'objectName: "(\w+Motion)"; duration: ([\w.]+); easing\.type: Easing\.BezierSpline;?'
                             r'\s*easing\.bezierCurve: ([^}]+?)\s*\}', text)
        self.assertEqual(sorted(ANIMS), sorted(name for name, _, _ in motions))
        self.assertEqual(len(ANIMS), len(re.findall(r"\bBehavior\s+on\b", text)))
        token_curve = (r"\w+\.curve|\[(?:\w+\.)+motion_curve_x1, (?:\w+\.)+motion_curve_y1, "
                       r"(?:\w+\.)+motion_curve_x2, (?:\w+\.)+motion_curve_y2, 1, 1\]")
        for name, duration, curve in motions:
            with self.subTest(motion=name):
                self.assertTrue(duration.endswith("." + ANIMS[name]), duration)
                self.assertRegex(re.sub(r"\s+", " ", curve), "^(?:" + token_curve + ")$")
        # F51 (K40): no token carries cubic-bezier(.4,0,.2,1), so the 1200 ms runner stays as it was
        self.assertIn("duration: bar.t.motion_medium * (2 * 2 + 2)", sources["Composer.qml"])


if __name__ == "__main__":
    unittest.main()
