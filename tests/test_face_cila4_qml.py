"""FACECILA4: the turns as canvas frames 1 and 2 (FACEDESIGNQA1 F9 F10 F12 F13 F14 F48).

* Static: the four turn files never touch the clipboard, have no Timer, no onPressAndHold, no console.log,
  and draw no "Anladığım" line (no view field for it, K41). FACECILA4B drew "Tamamını göster" (the clamp).
* The reply actions carry the canvas glyphs; each keeps its Turkish name and calls its slot once per click.
* With no collapsed turns there is no "Önceki turlar" line.
"""
from __future__ import annotations

import re
import sys
import unittest

from tests import test_face_reading_qml as reading
from tests.test_face_reading_qml import QML, TOKENS, jarvis

OWN = [QML / n for n in ("SalihTurn.qml", "JarvisTurn.qml", "ReadingView.qml", "FaceIcon.qml")]
K42 = re.compile(r"clipboard|\bTimer\s*\{|onPressAndHold|console\.log")


class Cila4StaticTests(unittest.TestCase):
    def test_no_clipboard_timer_hold_or_log(self):
        for path in OWN:
            self.assertEqual(K42.findall(path.read_text(encoding="utf-8")), [], path.name)

    def test_no_invented_lines(self):
        for path in OWN:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("Anladığım", text, path.name)


class Cila4ViewTests(unittest.TestCase):
    """Borrows the reading view harness without rerunning its tests."""
    # A module-level TestCase name would make the loader collect and rerun all ReadingViewTests.
    setUp, tearDown, load, _close, at, items, one, color, js, click = (
        getattr(reading.ReadingViewTests, n)
        for n in ("setUp", "tearDown", "load", "_close", "at", "items", "one", "color", "js", "click"))

    def test_reply_actions_carry_canvas_glyphs(self):
        self.load([jarvis("j0", [reading.para(reading.LONG_ANSWER)])], face=reading.ClampFace)   # MSGACTIONS1: Daralt needs a long answer
        for name, glyph in (("copyButton", "copy"), ("collapseButton", "collapse")):
            icon = self.one("actionIcon", under=self.one(name))
            self.assertEqual(icon.property("name"), glyph, name)
            self.assertEqual((icon.width(), icon.height()), (TOKENS["space_16"], TOKENS["space_16"]), name)
        self.assertEqual(self.js(self.one("answerActions"), "spacing"), TOKENS["space_4"])

    def test_collapsed_answer_shows_genislet_without_glyph(self):
        self.load([jarvis("j0", [reading.para(reading.LONG_ANSWER)])], face=reading.ClampFace)   # MSGACTIONS1: Daralt needs a long answer
        self.click(self.one("collapseButton"))
        reading.pump()
        button = self.one("collapseButton")
        self.assertEqual(button.property("accessibleName"), "Genişlet")
        self.assertEqual(self.items("actionIcon", under=button), [])

    def test_actions_keep_names_and_call_each_slot_once(self):
        self.load([jarvis("j0", [reading.para(reading.LONG_ANSWER)])], face=reading.ClampFace)   # MSGACTIONS1: Daralt needs a long answer
        self.face.set_read_aloud(True)
        reading.pump()
        names = [self.one(n).property("accessibleName") for n in ("copyButton", "collapseButton", "readAloudButton")]
        self.assertEqual(names, ["Kopyala", "Daralt", "Sesli oku"])
        self.assertEqual(self.one("actionIcon", under=self.one("readAloudButton")).property("name"), "readAloud")
        before = len(self.face.calls)
        self.click(self.one("copyButton"))
        self.click(self.one("readAloudButton"))
        reading.pump()
        self.assertEqual(self.face.calls[before:], [("copyText", "j0"), ("speakEntry", "j0")])   # FACESPEAKBIND1B

    def test_no_collapsed_turns_no_earlier_line(self):
        self.load([jarvis("j0", [reading.para("Cevap")]), reading.salih("s1", "Soru")])
        self.assertEqual(self.items("earlierLine"), [])


class Cila4LoaderTests(unittest.TestCase):
    def test_module_collects_only_its_own_tests(self):
        def tests(suite):
            for t in suite:
                yield from tests(t) if isinstance(t, unittest.TestSuite) else [t]
        found = list(tests(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])))
        self.assertTrue(found)
        foreign = [t.id() for t in found
                   if not t.id().startswith(__name__ + ".Cila4") or isinstance(t, reading.ReadingViewTests)]
        self.assertEqual(foreign, [], "borrowed TestCase names rerun their tests here")


if __name__ == "__main__":
    unittest.main()
