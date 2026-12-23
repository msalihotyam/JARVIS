"""FACECILA2: the reader header's window buttons are the canvas icon buttons (F1-F4, F48, F49)."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from PySide6.QtCore import SIGNAL, QPointF, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QSignalSpy, QTest

from tests import qml_contract
from tests import test_face_full_layout as full  # module alias: its TestCase is not collected twice
from tests.helpers import CHECK_FLOOR_MS, wait_until

QML = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
NAMES = {"fullButton": ("Pencereye dön", "Tam ekran"), "shrinkButton": ("Halkaya küçült", "Halkaya küçült"),
         "restartButton": ("Yeniden Başlat", "Yeniden Başlat"), "quitButton": ("JARVIS'i Kapat", "JARVIS'i Kapat"),
         "closeButton": ("JARVIS'i kapat", "JARVIS'i kapat")}
TONES = {"ok": "color_ok", "busy": "color_accent", "needs_you": "color_needs_you", "down": "color_error"}


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


def kind(item) -> str:
    return item.metaObject().className().split("_")[0]


def owner(item):
    while item is not None and kind(item) not in ("IconButton", "StatusRing"):
        item = item.parentItem()
    return item


class Cila2Tests(unittest.TestCase):
    setUp = full.FullLayoutTests.setUp
    tearDown = full.FullLayoutTests.tearDown
    _message = full.FullLayoutTests._message
    open = full.FullLayoutTests.open

    def find(self, win, name):
        item = next((it for it in walk(win.contentItem()) if it.objectName() == name), None)
        self.assertIsNotNone(item, name)
        return item

    @staticmethod
    def centre(item):
        return item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()

    @staticmethod
    def left(item) -> float:
        return item.mapToScene(QPointF(0, 0)).x()

    def settle(self, win) -> None:
        # WAITCILA2: settled = no animation and the scene already has the target rect's size (the
        # native resize lands a pump later than go()); a window that never settles fails the test.
        def settled() -> bool:
            if win.property("animating"):
                return False
            target = win.property("target")
            target = target.toVariant() if hasattr(target, "toVariant") else target
            item = win.contentItem()
            return (item.width(), item.height()) == (target["width"], target["height"])
        self.assertTrue(wait_until(settled, CHECK_FLOOR_MS), "the window did not settle")

    def states(self):
        for state in ("full", "reader"):
            win, face = self.open(1920, 1080, True)
            if state == "reader":
                self.assertTrue(win.go("reader"))
                self.settle(win)
            yield state, win, face

    def test_icon_buttons_keep_the_old_names_at_the_hit_size(self) -> None:          # acc 1, negative 1
        for state, win, _face in self.states():
            with self.subTest(state=state):
                header = self.find(win, "header")
                buttons = [it for it in walk(header) if kind(it) == "IconButton"]
                self.assertEqual(["fullButton", "shrinkButton", "restartButton", "quitButton", "closeButton"],
                                 [b.objectName() for b in buttons])
                self.assertEqual(["fullButton", "shrinkButton", "closeButton"],     # WINCTL1: hidden without ctlReady
                                 [b.objectName() for b in buttons if b.isVisible()])
                for button in buttons:
                    old = NAMES[button.objectName()][0 if state == "full" else 1]
                    self.assertEqual(old, button.property("label"))
                    self.assertEqual((44.0, 44.0), (button.width(), button.height()))
                    self.assertEqual(0, button.property("color").alpha())            # ghost at rest
                    icon, = [it for it in button.childItems() if kind(it) == "FaceIcon"]
                    self.assertEqual((20.0, 20.0), (icon.width(), icon.height()))
                    self.assertNotEqual("", icon.property("path"))
                    self.assertEqual([], [t for t in walk(button) if kind(t) == "QQuickText"])  # no text caption
        # the scan: every IconButton in the header carries a label, and the button names itself with it
        source = (QML / "Header.qml").read_text(encoding="utf-8")
        blocks = re.findall(r"IconButton \{(.*?)\n        \}", source, re.S)
        self.assertEqual(5, len(blocks))
        for block in blocks:
            self.assertRegex(block, r'objectName: "\w+Button"')
            self.assertRegex(block, r'label: .*"[^"]+"')
        self.assertIn("Accessible.name: label\n", (QML / "IconButton.qml").read_text(encoding="utf-8"))

    def test_each_click_emits_its_one_signal(self) -> None:                          # negative 2
        win, _face = self.open(1920, 1080, True)
        header = self.find(win, "header")
        toggled = QSignalSpy(header, SIGNAL("fullToggled()"))
        shrunk = QSignalSpy(header, SIGNAL("shrink()"))
        QTest.mouseClick(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         self.centre(self.find(win, "fullButton")))
        self.settle(win)
        self.assertEqual((1, 0, "reader"), (toggled.count(), shrunk.count(), win.property("shellState")))
        QTest.mouseClick(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         self.centre(self.find(win, "shrinkButton")))
        self.settle(win)
        self.assertEqual((1, 1, "ring"), (toggled.count(), shrunk.count(), win.property("shellState")))

    def test_hover_shows_the_tooltip_and_the_ghost_fill(self) -> None:               # acc 1 tooltip, F49
        win, _face = self.open(1920, 1080, True)
        button = self.find(win, "fullButton")
        def tips():
            return [it for it in walk(win.contentItem())
                    if it.isVisible() and it.property("text") == "Pencereye dön" and kind(it) == "QQuickText"]
        QTest.mouseMove(win, self.centre(button))
        self.assertTrue(wait_until(lambda: button.property("color").alpha() > 0 and tips(), CHECK_FLOOR_MS))
        self.assertGreater(button.property("color").alpha(), 0)
        self.assertEqual(1, len(tips()))
        QTest.mouseMove(win, self.centre(self.find(win, "header")))
        # FACECILA11 (F50): the ghost fill fades over motion_fast; wait for its end, bounded
        self.assertTrue(wait_until(lambda: button.property("color").alpha() == 0, CHECK_FLOOR_MS))
        self.assertEqual(0, button.property("color").alpha())

    def test_no_topic_or_search_button_is_drawn(self) -> None:                        # acc 2, acc 3 (K41)
        for state, win, _face in self.states():
            with self.subTest(state=state):
                header = self.find(win, "header")
                areas = [it for it in walk(header) if it.inherits("QQuickMouseArea")]
                drags = [it for it in areas if it.objectName() == "cardDrag"]
                self.assertEqual(1, len(drags))
                self.assertIn(owner(drags[0]), (None, drags[0]))
                owners = [owner(it) for it in areas if it is not drags[0]]
                self.assertNotIn(None, owners)                                # only the buttons and the mark
                self.assertEqual(["fullButton", "shrinkButton", "restartButton", "quitButton", "closeButton"],
                                 [o.objectName() for o in owners if kind(o) == "IconButton"])
                names = [it.objectName().lower() for it in walk(header)]
                self.assertFalse([n for n in names if "search" in n or "topic" in n or "ara" == n])

    def test_an_unknown_icon_draws_nothing(self) -> None:                             # FaceIcon contract
        win, _face = self.open(1920, 1080, True)
        button = self.find(win, "shrinkButton")
        icon, = [it for it in button.childItems() if kind(it) == "FaceIcon"]
        shape, = icon.childItems()
        self.assertTrue(shape.isVisible())
        for name in ("nope", "", "constructor", "x" * 10_000):
            with self.subTest(name=name[:12]):
                button.setProperty("icon", name)
                self.assertTrue(wait_until(lambda: (icon.property("path"), shape.isVisible()) == ("", False),
                                           CHECK_FLOOR_MS))
                self.assertEqual(("", False), (icon.property("path"), shape.isVisible()))
        button.setProperty("icon", "ring")
        self.assertTrue(wait_until(shape.isVisible, CHECK_FLOOR_MS))
        self.assertTrue(shape.isVisible())

    def test_canvas_gaps_and_paddings(self) -> None:                                  # F3
        for state, win, _face in self.states():
            with self.subTest(state=state):
                header = self.find(win, "header")
                first = self.find(win, "focusLabel" if state == "full" else "headerMark")
                dot, word, tag = (self.find(win, n) for n in ("statusDot", "statusWord", "sampleTag"))
                self.assertEqual(24.0 if state == "full" else 20.0, self.left(first) - self.left(header))
                self.assertEqual((6.0, 6.0), (dot.width(), dot.height()))
                self.assertEqual(8.0, self.left(word) - self.left(dot) - dot.width())
                self.assertEqual(word.property("color"), tag.property("color"))      # both text3
                full_b, shrink_b = self.find(win, "fullButton"), self.find(win, "shrinkButton")
                self.assertEqual(8.0, self.left(shrink_b) - self.left(full_b) - full_b.width())
                close_b = self.find(win, "closeButton")                    # WINCLOSE1: the close button is last
                self.assertEqual(8.0, self.left(close_b) - self.left(shrink_b) - shrink_b.width())
                self.assertEqual(8.0, self.left(header) + header.width() - self.left(close_b) - close_b.width())

    def test_label_room_comes_from_sibling_sizes(self) -> None:                       # ESKİ (a)
        win, _face = self.open(1920, 1080, True)
        self.assertTrue(win.go("reader"))
        self.settle(win)
        header = self.find(win, "header")
        word, tag = self.find(win, "statusWord"), self.find(win, "sampleTag")
        expected = (header.width() - 20 - (28 + 8) - 8 - 6 - 8 - word.property("implicitWidth")
                    - (8 + tag.property("implicitWidth")) - 8 - (44 + 8 + 44 + 8 + 44) - 8)
        self.assertAlmostEqual(max(0.0, expected), header.property("labelRoom"), delta=0.01)

    def put_status(self, face, status) -> None:
        face._status = status
        face.statusChanged.emit()           # WAITCILA2: the dot/word bindings re-evaluate on the emit, no wait

    def assert_dot(self, win, token) -> None:
        t = self.find(win, "header").property("t")
        self.assertEqual(QColor(t[token]).name(), self.find(win, "statusDot").property("color").name())

    def test_status_dot_colour_follows_the_tone(self) -> None:                       # CLREV F1
        for state, win, face in self.states():
            with self.subTest(state=state, tone="sample"):
                # the sample window's link/ring would have drawn green before; its tone is busy
                self.assertNotEqual("unreachable", face.property("link"))
                self.assertNotEqual("needs_you", self.find(win, "header").property("mood"))
                self.assertEqual("busy", face.property("status")["tone"])
                self.assert_dot(win, "color_accent")
            for tone, token in TONES.items():
                with self.subTest(state=state, tone=tone):
                    self.put_status(face, {"word": "Durum", "tone": tone})
                    self.assert_dot(win, token)
                    self.assertEqual("Durum", self.find(win, "statusWord").property("text"))

    def test_an_odd_tone_is_busy_never_green(self) -> None:                          # CLREV F1 negatives
        win, face = self.open(1920, 1080, True)
        word = self.find(win, "statusWord")
        for status in ({"word": "a", "tone": "OK"}, {"word": "a", "tone": " ok"}, {"word": "a", "tone": "Ok"},
                       {"word": "a", "tone": "ok "}, {"word": "a", "tone": ""}, {"word": "a", "tone": None},
                       {"word": "a", "tone": 5}, {"word": "a", "tone": ["ok"]}, {"word": "a", "tone": {"ok": 1}},
                       {"word": "a", "tone": "weird"}, {"word": "a", "tone": "constructor"},
                       {"word": "a", "tone": "toString"}, {"word": "a", "tone": "__proto__"}, {"word": "a"}):
            with self.subTest(status=status):
                self.put_status(face, status)
                self.assert_dot(win, "color_accent")
                self.assertEqual("a", word.property("text"))
        for status in ({}, {"tone": "down"}, {"word": 7, "tone": "down"}, {"word": None, "tone": "down"}):
            with self.subTest(status=status):                   # no string word: the ring word stands in
                self.put_status(face, status)
                self.assert_dot(win, "color_accent" if "tone" not in status else "color_error")
                self.assertEqual(self.find(win, "header").property("word"), word.property("text"))

    def test_focus_label_is_the_14_20_control_label(self) -> None:                   # CLREV F2
        for state, win, _face in self.states():
            with self.subTest(state=state):
                label = self.find(win, "focusLabel")
                self.assertEqual((14, 20.0, 20.0),
                                 (label.property("font").pixelSize(), label.property("lineHeight"), label.height()))

    def test_mark_motion_and_the_full_glyph(self) -> None:                           # CLREV F3
        for state, win, _face in self.states():
            with self.subTest(state=state):
                t = self.find(win, "header").property("t")
                self.assertEqual(200, t["motion_medium"])
                self.assertIs(False, self.find(win, "headerMark").property("reducedMotion"))
                self.assertEqual("restore" if state == "full" else "full",
                                 self.find(win, "fullButton").property("icon"))
        source = (QML / "Header.qml").read_text(encoding="utf-8")
        self.assertIn("reducedMotion: head.t.motion_medium === 0\n", source)

    def test_static_contract(self) -> None:
        for name, clickable in (("Header.qml", ("fullButton", "shrinkButton", "closeButton")), ("IconButton.qml", ()),
                                ("FaceIcon.qml", ())):
            with self.subTest(name):
                text = (QML / name).read_text(encoding="utf-8")
                self.assertEqual([], qml_contract.check(text, clickable))
                self.assertNotRegex(text, r"console\.|Timer|onPressAndHold|Qt\.openUrlExternally")
        self.assertNotIn("MouseArea", (QML / "FaceIcon.qml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
