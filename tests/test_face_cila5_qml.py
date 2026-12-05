"""FACECILA5: the composer as the canvas (frame 5 AltCubuk, frame 2 Durumlar).

Talk and attach are always shown at 640/660 (the ring dock's mini is unchanged), the mic is a vector, and while
listening the stop square, "Bitir", the m:ss counter ticked by the one 1 s Timer (K42) and accent bars from
face.levels. Attach is only the slot FACEATTCHIP1 fills (K41: no FaceView slot, so it is inert).
"""

from PySide6.QtQml import QQmlProperty
import re
import unittest
from pathlib import Path

from PySide6.QtCore import QMetaObject, QObject
from PySide6.QtGui import QColor

import tests.test_face_composer_qml as base

QML_DIR = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
LISTENING = base.VIEW["listening"]
CONTROLS = ("talkButton", "attachButton", "modeYazili", "modeSesli", "sendButton")


def code(name: str) -> str:
    return re.sub(r"//[^\n]*", "", (QML_DIR / name).read_text(encoding="utf-8"))


def obj(rig, name: str) -> QObject:
    found = rig.win.findChild(QObject, name)
    rig.assertIsNotNone(found, name)
    return found


def state_view(state: str) -> dict:
    return base.VIEW.get(state) or base.make_composer(state)


def colour_of(item) -> str:
    colour = item if isinstance(item, QColor) else item.property("color")
    return colour.name().lower()


class Contract(unittest.TestCase):
    """K42 and acceptance 2: one Timer, only in TalkButton; the mic is a Shape, no image file anywhere."""

    def test_one_timer_only_in_talk_button(self) -> None:
        counts = {n: len(re.findall(r"\bTimer\s*\{", code(n))) for n in base.OWNED}
        self.assertEqual({n: c for n, c in counts.items() if c}, {"TalkButton.qml": 1})

    def test_mic_is_a_shape_not_an_image(self) -> None:
        for name in base.OWNED:
            self.assertIsNone(re.search(r"\b(?:Animated|Border)?Image\s*\{|\.(?:png|svg|jpe?g|gif|webp|ico)\b",
                                        code(name), re.I), name)
        self.assertRegex(code("TalkButton.qml"), r'Shape\s*\{\s*objectName:\s*"talkMic"')


class Acceptance(base.Rig):
    """Acceptance 1-4."""

    def test_a1_talk_and_attach_always_shown(self) -> None:
        for key in ("window", "full"):
            self.open_bar(key, talkAvailable=False, attachAvailable=False)
            for state in base.STATES:
                self.set(composer=state_view(state))
                for name in ("talkButton", "attachButton"):
                    self.assertTrue(self.item(name).property("visible"), (key, state, name))
                self.assertEqual((self.item("talkButton").property("enabled"),
                                  self.item("attachButton").property("enabled")), (False, False), (key, state))
            self.close_all()
        self.open_bar("mini", talkAvailable=False, attachAvailable=True)          # the ring dock's mini: unchanged
        pair = ("talkButton", "attachButton")
        self.assertEqual(tuple(self.item(n).property("visible") for n in pair), (False, False))
        self.set(talkAvailable=True)
        self.assertEqual(tuple(self.item(n).property("visible") for n in pair), (True, False))

    def test_a2_mic_is_a_vector(self) -> None:
        self.open_bar(talkAvailable=True)
        mic, glyph = obj(self, "talkMic"), obj(self, "talkGlyph")
        self.assertIn("Shape", mic.metaObject().className())
        self.assertEqual((mic.property("visible"), mic.property("width"), mic.property("height"),
                          glyph.property("visible")), (True, 18, 18, False))
        self.set(composer=LISTENING)
        self.assertEqual((mic.property("visible"), glyph.property("visible"), glyph.property("width"),
                          glyph.property("height"), glyph.property("radius")), (False, True, 12, 12, 3))
        self.assertEqual(colour_of(glyph), base.colour("accent"))

    def test_a3_listening_bitir_clock_and_wave(self) -> None:
        self.open_bar(composer=LISTENING, levels=base.LEVELS, talkAvailable=True)
        timer, clock = obj(self, "talkTimer"), obj(self, "talkClock")
        self.assertEqual((timer.property("running"), timer.property("interval")), (True, 1000))
        timer.setProperty("interval", 3600000)          # the test moves the counter itself, never the wall clock
        self.assertEqual((clock.property("visible"), clock.property("text")), (True, "1:05"))
        QMetaObject.invokeMethod(timer, "triggered")
        self.assertEqual(clock.property("text"), "1:06")
        self.set(composer=dict(LISTENING, elapsed=70))
        self.assertEqual(clock.property("text"), "1:10")
        rows = self.rows()
        self.assertIn("Bitir", self.texts(rows, "talkButton"))
        found = base.bars(rows)
        self.assertTrue(0 < len(found) <= len(base.LEVELS), len(found))
        self.assertEqual({r["color"] for r in found}, {base.colour("accent")})
        self.assertLessEqual(max(r["h"] for r in found), 32)
        self.assertEqual(colour_of(QQmlProperty.read(obj(self, "composerBody"), "border.color")), base.colour("accent_line"))
        self.set(levels=[])                             # no levels yet: frame 5's static wave shape, not a flat line
        rest = base.bars(self.rows())
        self.assertFalse(obj(self, "waveFlat").property("visible"))
        self.assertTrue(rest)
        self.assertEqual({r["color"] for r in rest}, {base.colour("accent")})
        self.assertLessEqual(max(r["h"] for r in rest), 32)

    def test_a4_attach_is_an_inert_slot(self) -> None:
        self.open_bar(talkAvailable=True, attachAvailable=True)
        attach = obj(self, "attachButton")
        self.assertEqual((attach.property("visible"), attach.property("enabled")), (True, False))
        self.assertGreaterEqual(min(attach.property("width"), attach.property("height")), 44)
        self.assertEqual([c for c in attach.findChildren(QObject) if "MouseArea" in c.metaObject().className()], [])
        before = list(self.face.calls)
        self.click("attachButton")
        self.assertEqual((self.face.calls, self.win.property("attachCount")), (before, 0))


class Negative(base.Rig):
    """Negatives 1-4."""

    def test_n1_timer_runs_only_while_listening(self) -> None:
        self.open_bar(talkAvailable=True)
        timer = obj(self, "talkTimer")
        for state in base.STATES:
            self.set(composer=state_view(state))
            self.assertEqual(timer.property("running"), state == "listening", state)

    def test_n2_no_usable_elapsed_hides_the_counter(self) -> None:
        bare = {k: v for k, v in LISTENING.items() if k != "elapsed"}
        self.open_bar(composer=LISTENING, talkAvailable=True)
        timer, clock = obj(self, "talkTimer"), obj(self, "talkClock")
        for view in (dict(LISTENING, elapsed=-1), bare, dict(LISTENING, elapsed=None)):
            self.set(composer=view)
            self.assertEqual((clock.property("visible"), clock.property("text"), timer.property("running")),
                             (False, "", False), view.get("elapsed", "absent"))

    def test_n3_bitir_stops_once(self) -> None:
        self.open_bar(composer=LISTENING, levels=base.LEVELS, talkAvailable=True)
        before = len(self.face.calls)
        self.click("talkButton")
        self.assertEqual(self.face.calls[before:], [("talkToggle", "button")])

    def test_n4_long_draft_keeps_the_controls(self) -> None:
        view = base.make_composer("typing", text=("kelime " * 600)[:4000], can_send=True)
        for key in ("window", "full", "mini"):
            self.open_bar(key, composer=view, talkAvailable=True, attachAvailable=True)
            width = base.WIDTHS[key]
            rows = self.check_frame(width, view)
            for name in CONTROLS:
                if key == "mini" and name == "attachButton":
                    continue
                row = self.row(name, rows)
                self.assertTrue(row["v"], (key, name))
                self.assertTrue(0 <= row["x"] and row["x"] + row["w"] <= width, (key, name, row["x"], row["w"]))
            self.close_all()


if __name__ == "__main__":
    unittest.main()
