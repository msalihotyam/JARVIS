"""FACECILA5: the composer as the canvas (frame 5 AltCubuk, frame 2 Durumlar).

Talk and attach are always shown at 640/660 (the ring dock's mini is unchanged), the mic is a vector, and while
listening the stop square, "Bitir", the m:ss counter ticked by the one 1 s Timer (K42) and accent bars from
face.levels. Attach opens the FACEATTCHIP1 menu (one item, "Ekran görüntüsü"; K41).
"""

from PySide6.QtQml import QQmlProperty
import re
import unittest
from pathlib import Path

from PySide6.QtCore import QMetaObject, QObject
from PySide6.QtGui import QColor, QFont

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
        self.assertEqual(len(found), 24)
        self.assertEqual({r["color"] for r in found}, {base.colour("accent")})
        self.assertLessEqual(max(r["h"] for r in found), 30)
        self.assertEqual(colour_of(QQmlProperty.read(obj(self, "composerBody"), "border.color")), base.colour("rim"))
        self.set(levels=[])                             # no levels yet: silence bars
        rest = base.bars(self.rows())
        self.assertFalse(obj(self, "waveFlat").property("visible"))
        self.assertTrue(rest)
        self.assertEqual({r["color"] for r in rest}, {base.colour("accent")})
        self.assertLessEqual(max(r["h"] for r in rest), 30)

    def test_a4_attach_opens_the_menu(self) -> None:
        self.open_bar(talkAvailable=True, attachAvailable=True)
        attach = obj(self, "attachButton")
        self.assertEqual((attach.property("visible"), attach.property("enabled")), (True, True))
        self.assertGreaterEqual(min(attach.property("width"), attach.property("height")), 44)
        self.assertNotEqual([c for c in attach.findChildren(QObject) if "MouseArea" in c.metaObject().className()], [])
        before = list(self.face.calls)
        self.click("attachButton")
        self.assertEqual((self.face.calls, self.win.property("attachCount")), (before, 0))
        self.assertTrue(obj(self, "attachMenu").property("visible"))      # FACEATTCHIP1: the click opens the menu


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


def kids(item, kind: str) -> list:
    return [c for c in item.childItems() if kind in c.metaObject().className()]


def by_text(rig, text: str):
    found = [c for c in rig.win.findChildren(QObject) if "Text" in c.metaObject().className() and c.property("text") == text]
    rig.assertEqual(len(found), 1, text)
    return found[0]


def stroke(rig) -> str:
    paths = [c for c in obj(rig, "talkMic").findChildren(QObject) if "ShapePath" in c.metaObject().className()]
    rig.assertEqual(len(paths), 1)
    return colour_of(QQmlProperty.read(paths[0], "strokeColor"))


def font(item) -> tuple:
    f = item.property("font")
    return f.pixelSize(), f.weight() == QFont.Weight.Medium


class Design(base.Rig):
    """FACECILA5FIX2: frame 2 and frame 5 values for the mic button, listening row, transcribing line, field and shadow."""

    def test_d1_talk_button(self) -> None:
        self.open_bar(talkAvailable=True)
        talk, label = obj(self, "talkButton"), by_text(self, "Konuş")
        self.assertEqual((stroke(self), colour_of(label), font(label)),
                         (base.colour("secondary"), base.colour("secondary"), (14, True)))
        row = label.parentItem()
        self.assertEqual((row.property("x"), talk.property("width")), (8, row.property("width") + 2 * 8))
        self.set(composer=dict(LISTENING), levels=base.LEVELS)
        self.assertEqual(font(obj(self, "talkClock")), (13, True))
        self.assertRegex(code("TalkButton.qml"), r'"talkClock"[^}]*font\.pixelSize:\s*talk\.t\.type_small_size')  # fake small = meta = mono

    def test_d2_listening_row(self) -> None:
        self.open_bar(composer=LISTENING, levels=base.LEVELS, talkAvailable=True)
        hearing = by_text(self, "Dinliyorum")
        self.assertEqual((colour_of(hearing), font(hearing), hearing.property("lineHeight")),
                         (base.colour("text2"), (14, True), 20))
        found = kids(obj(self, "waveBars"), "Rectangle")
        self.assertTrue(found)
        self.assertEqual({round(b.property("opacity"), 3) for b in found}, {0.8})
        self.assertEqual((obj(self, "listeningRow").property("x"), obj(self, "listeningRow").property("y")), (10 + obj(self, "talkButton").width() + 6, 10))

    def test_d3_transcribing_line(self) -> None:
        self.open_bar(composer=state_view("transcribing"), talkAvailable=True)
        line, track, runner = obj(self, "transcribingLine"), obj(self, "transcribingTrack"), obj(self, "transcribingRunner")
        self.assertEqual((colour_of(track), track.property("width"), track.property("height")),
                         (base.colour("line1"), line.property("width"), 2))
        self.assertEqual(colour_of(runner), base.colour("accent"))
        self.assertAlmostEqual(runner.property("width"), line.property("width") * 0.3, places=3)
        self.assertEqual(obj(self, "transcribingRun").property("duration"), 1200)
        self.assertEqual((obj(self, "transcribingLabel").property("x"), obj(self, "transcribingLabel").property("y")),
                         (10 + obj(self, "talkButton").width() + 6, 10))
        self.check_frame(base.WIDTHS["window"], state_view("transcribing"))

    def test_d4_field_inset_and_shadow(self) -> None:
        self.open_bar(talkAvailable=True)
        field, hint = obj(self, "composerScroll"), obj(self, "composerPlaceholder")
        self.assertEqual((field.property("x"), field.property("y")), (10 + obj(self, "talkButton").width() + 6, 10))
        self.assertEqual((hint.property("x"), hint.property("y")), (10 + obj(self, "talkButton").width() + 6, 10))
        shade = obj(self, "composerShadow")
        frame = shade.parentItem()
        layers = [c for c in kids(frame, "Rectangle") if not c.objectName()]
        self.assertEqual(len(layers), 8)
        alpha = 1.0
        for r in layers:
            self.assertEqual(colour_of(r), QColor(base.COLORS["base"]).darker(800).name().lower())
            self.assertAlmostEqual(r.property("y") + r.property("height") / 2 - frame.property("height") / 2, 4, places=3)
            alpha *= 1 - r.property("opacity")
        self.assertAlmostEqual(1 - alpha, 26 / 255, places=3)
        spread = sorted(r.property("width") - frame.property("width") for r in layers)
        self.assertAlmostEqual(spread[-1] - spread[0], 2 * 16, places=3)


class DesignNegative(base.Rig):
    """FACECILA5FIX2 negatives: disabled talk, reduced motion with no levels, reduced motion with live levels."""

    def test_n5_disabled_talk_is_text3(self) -> None:
        self.open_bar(composer=state_view("transcribing"), talkAvailable=True)
        self.assertFalse(obj(self, "talkButton").property("enabled"))
        self.assertEqual((stroke(self), colour_of(by_text(self, "Konuş"))), (base.colour("disabled_glyph"), base.colour("disabled_glyph")))
        self.close_all()
        self.open_bar(talkAvailable=False)                  # window: shown but unavailable
        self.assertEqual((stroke(self), colour_of(by_text(self, "Konuş"))), (base.colour("disabled_glyph"), base.colour("disabled_glyph")))

    def test_n6_reduced_motion_without_levels_draws_rest_bars(self) -> None:
        for levels in ([], None, {}, ()):
            self.open_bar(reduced=True, composer=LISTENING, levels=levels, talkAvailable=True)
            self.assertFalse(obj(self, "waveFlat").property("visible"), repr(levels))
            self.assertTrue(kids(obj(self, "waveBars"), "Rectangle"), repr(levels))
            self.close_all()

    def test_n7_reduced_motion_with_levels_is_flat(self) -> None:
        self.open_bar(reduced=True, composer=LISTENING, levels=base.LEVELS, talkAvailable=True)
        self.assertFalse(obj(self, "waveFlat").property("visible"))
        self.assertEqual([b.height() for b in kids(obj(self, "waveBars"), "Rectangle")], [12] * 24)
        self.assertEqual(obj(self, "transcribingRun").property("running"), False)


if __name__ == "__main__":
    unittest.main()
