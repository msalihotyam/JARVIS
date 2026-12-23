"""FACECILA11: motion as the canvas - hover, press, selection and send-enable fade on the design's durations.

A small change (hover, press, icon/text button colour, send-enable) takes motion_fast, a selection (mode switch,
pane tab) takes motion_medium, both on the token curve; reduced motion (motion_medium === 0) makes every one 0.
Only colour Behaviors: no Timer, no geometry Behavior, no state change in QML. GERÇEK KURULUMLAR: the Predator
(local) and Nitro (remote) windows load these same QML files with no host branch, so these checks cover both.
FACECILA11B: PySide cannot reach a Behavior's animation, so each animated control exposes readonly motionMs and
motionCurve, every animation reads exactly those (pinned statically below) and the runtime tests read the hosts.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

from tests import qml_contract
from tests import test_face_cila2_qml as cila2      # module aliases: their TestCases are not collected twice
from tests import test_face_full_layout as full

from PySide6.QtCore import SIGNAL, Qt  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402

from jarvis.face import view  # noqa: E402

QML = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
ANIMS = {"sendFillMotion": "motion_fast", "sendBorderMotion": "motion_fast", "sendGlyphMotion": "motion_fast",
         "iconButtonFillMotion": "motion_fast", "iconButtonGlyphMotion": "motion_fast",
         "textButtonFillMotion": "motion_fast", "attachShotMotion": "motion_fast",
         "attachFileMotion": "motion_fast",
         "modeLabelMotion": "motion_medium", "paneTabLabelMotion": "motion_medium"}
# one on-screen instance of every control whose motionMs / motionCurve an animation above reads
HOSTS = {"sendButton": "motion_fast", "fullButton": "motion_fast", "cancelTalk": "motion_fast",
         "composer": "motion_fast", "modeSwitch": "motion_medium", "rightPane": "motion_medium"}
FILES = ("Header.qml", "ModeSwitch.qml", "SendButton.qml", "RightPane.qml", "IconButton.qml", "Composer.qml")
# the whole Behavior body: one ColorAnimation reading its host, nothing before or after it
ANIM_RE = re.compile(r'\bBehavior on [\w.]+\s*\{\s*ColorAnimation\s*\{\s*objectName: "(\w+Motion)"; '
                     r'duration: (\w+)\.motionMs; easing\.type: Easing\.BezierSpline; '
                     r'easing\.bezierCurve: \2\.motionCurve\s*\}\s*\}')
# a host's own declaration: from its `id:` to its property line, no other `id:` in between, nothing after the token
MS_RE = re.compile(r"\bid: (\w+)\s(?:(?!\bid: ).)*?^[ \t]*readonly property int motionMs: (?:\w+\.)*(motion_\w+)"
                   r"[ \t]*(?://[^\n]*)?$", re.S | re.M)
CURVE_RE = re.compile(r"\bid: (\w+)\s(?:(?!\bid: ).)*?^[ \t]*readonly property var motionCurve: "
                      r"\[(?:\w+\.)+motion_curve_x1, (?:\w+\.)+motion_curve_y1, "
                      r"(?:\w+\.)+motion_curve_x2, (?:\w+\.)+motion_curve_y2, 1, 1\][ \t]*(?://[^\n]*)?$", re.S | re.M)
HOST_IDS = {"bar", "btn", "pane", "send", "sw", "tb"}          # a new host must join HOSTS too
ANY_ANIM = re.compile(r"\b[A-Z]\w*Animation\s*(?:on\s+[\w.]+\s*)?\{")
LEFT, NONE = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier


def zero_motion(flat: dict) -> dict:
    """The reduced-motion token map: every motion duration 0, the two curves kept."""
    return {k: 0 if k.startswith("motion_") and not k.startswith(("motion_curve_", "motion_out_")) else v
            for k, v in flat.items()}


def motion_problems(sources: dict) -> list:
    """Each animation reads its own host's motionMs / motionCurve, the host binds motionMs to the animation's
    token and motionCurve to the token curve, and the animations are exactly ANIMS; [] when all hold."""
    problems, seen, hosts = [], [], set()
    for name, text in sources.items():
        ms, curves = dict(MS_RE.findall(text)), set(CURVE_RE.findall(text))
        hosts |= set(ms)
        for anim, host in ANIM_RE.findall(text):
            seen.append(anim)
            if ms.get(host) != ANIMS.get(anim):
                problems.append(f"{name}: {anim} reads {host}.motionMs = {ms.get(host)}, want {ANIMS.get(anim)}")
            if host not in curves:
                problems.append(f"{name}: {anim} reads {host}.motionCurve, not the token curve")
    if sorted(seen) != sorted(ANIMS):
        problems.append(f"animations {sorted(seen)} != {sorted(ANIMS)}")
    if hosts != HOST_IDS:
        problems.append(f"motion hosts {sorted(hosts)} != {sorted(HOST_IDS)}")
    # every animation is one of ANIMS, plus the Composer's 1080 ms runner
    if len(ANY_ANIM.findall("\n".join(sources.values()))) != len(ANIMS) + 1:
        problems.append("an animation outside ANIMS")
    return problems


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

    def hosts(self, win) -> dict:
        """objectName -> (motionMs, motionCurve rounded) as each live host reports them."""
        out = {}
        for name in HOSTS:
            host = self.find(win, name)
            curve = host.property("motionCurve")
            curve = curve.toVariant() if hasattr(curve, "toVariant") else curve
            out[name] = (host.property("motionMs"), [round(float(v), 6) for v in curve])
        return out

    def test_durations_and_curve_with_motion_on(self) -> None:                        # acc 1, 4; negative 4
        win, _face = self.open(1920, 1080, True)
        t = self.find(win, "header").property("t")
        self.assertEqual((120, 180), (t["motion_fast"], t["motion_medium"]))
        curve = [round(t[k], 6) for k in ("motion_curve_x1", "motion_curve_y1", "motion_curve_x2",
                                          "motion_curve_y2")] + [1.0, 1.0]
        self.assertEqual({name: (t[token], curve) for name, token in HOSTS.items()}, self.hosts(win))

    def test_reduced_motion_makes_every_behavior_0(self) -> None:                     # acc 2; negative 1, 4
        win, _face = self.open_still()
        t = self.find(win, "header").property("t")
        self.assertEqual((0, 0), (t["motion_fast"], t["motion_medium"]))
        self.assertTrue(win.property("reducedMotion"))
        curve = [round(t[k], 6) for k in ("motion_curve_x1", "motion_curve_y1", "motion_curve_x2",
                                          "motion_curve_y2")] + [1.0, 1.0]
        self.assertEqual({name: (0, curve) for name in HOSTS}, self.hosts(win))

    def test_hovering_a_disabled_send_changes_nothing(self) -> None:                  # negative 2
        win, _face = self.open(1920, 1080, True)
        t = self.find(win, "header").property("t")
        send = self.find(win, "sendButton")
        self.assertFalse(send.property("live"))
        before = send.property("color").name(QColor.NameFormat.HexArgb)
        QTest.mouseMove(win, self.centre(send))
        samples = []                                    # every frame of a would-be fade, not only its end
        for _ in range(int(2 * t["motion_fast"]) // 10):
            QTest.qWait(10)
            samples.append(send.property("color").name(QColor.NameFormat.HexArgb))
        self.assertTrue(samples)
        self.assertEqual([before] * len(samples), samples)

    def test_a_click_calls_its_slot_once_with_motion_on(self) -> None:                # negative 3
        win, face = self.open(1920, 1080, True)
        t = self.find(win, "header").property("t")
        self.assertEqual(180, t["motion_medium"])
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
        self.assertEqual([], motion_problems(sources))
        self.assertEqual(len(ANIMS), len(re.findall(r"\bBehavior\s+on\b", "\n".join(sources.values()))))
        # F51 (K40): no token carries cubic-bezier(.4,0,.2,1), so the 1080 ms runner stays as it was
        self.assertIn("duration: bar.t.motion_medium * (2 * 2 + 2)", sources["Composer.qml"])

    def test_static_contract_catches_a_bare_or_wrong_motion(self) -> None:            # FACECILA11B negative
        sources = {name: (QML / name).read_text(encoding="utf-8") for name in FILES}
        send = sources["SendButton.qml"]
        mutants = {"bare duration": send.replace("duration: send.motionMs", "duration: 120", 1),
                   "wrong token": send.replace("motionMs: t.motion_fast", "motionMs: t.motion_medium"),
                   "bare motionMs": send.replace("motionMs: t.motion_fast", "motionMs: 120"),
                   "own curve": send.replace("easing.bezierCurve: send.motionCurve",
                                             "easing.bezierCurve: [0.4, 0, 0.2, 1, 1, 1]", 1),
                   "bare curve": send.replace("[t.motion_curve_x1,", "[0.4,"),
                   "token plus": send.replace("motionMs: t.motion_fast", "motionMs: t.motion_fast + 80"),
                   "number anim": send.replace("{ ColorAnimation { objectName: \"sendFillMotion\"",
                                               "{ NumberAnimation { objectName: \"sendFillMotion\""),
                   "delay first": send.replace("{ ColorAnimation { objectName: \"sendFillMotion\"",
                                               "{ PauseAnimation { duration: 500 } ColorAnimation "
                                               "{ objectName: \"sendFillMotion\""),
                   "extra anim": send.replace("    readonly property int motionMs",
                                              "    ColorAnimation on opacity { duration: 300 }\n"
                                              "    readonly property int motionMs", 1)}
        for label, mutant in mutants.items():
            with self.subTest(mutant=label):
                self.assertNotEqual(send, mutant)
                self.assertNotEqual([], motion_problems({**sources, "SendButton.qml": mutant}))


if __name__ == "__main__":
    unittest.main()
