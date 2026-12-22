"""FACESPEAKBIND1B: the speech controls of the reading window, bound to the A2 FaceView surface.

* Composer bar: the Yazılı | Sesli selector only while face.speechAvailable (K41); without it the mode reads
  as Yazılı. "Sustur" only while face.speaking, one click calls face.stopSpeaking() once.
* Reply row: "Sesli oku" only with speech and in Yazılı mode; a click calls face.speakEntry(<row entryId>) once.
* The "Cevap hazır" strip carries the same action under the same rule (static, the dock harness is cila7's).
Offscreen with fake faces only; zero QML warnings is asserted by the borrowed tearDowns.
"""
from __future__ import annotations

import sys
import unittest

from PySide6.QtCore import Property

from tests import test_face_composer_qml as comp
from tests import test_face_reading_qml as reading

HIT = 44


class SpeechBarTests(unittest.TestCase):
    """Borrows the composer rig without rerunning its tests (module alias, no TestCase name imported)."""
    setUp, tearDown, open_bar, close_all, set, item, click = (
        getattr(comp.Rig, n) for n in ("setUp", "tearDown", "open_bar", "close_all", "set", "item", "click"))

    def test_no_engine_no_selector_no_sustur(self):  # negative 1
        self.open_bar(speechAvailable=False, speaking=True)
        self.assertFalse(self.item("modeSwitch").isVisible())
        self.assertFalse(self.item("susturButton").isVisible())

    def test_no_engine_in_sesli_reads_as_yazili(self):  # acceptance 2
        self.open_bar(speechAvailable=False, composer=comp.make_composer(mode="sesli"))
        self.assertEqual(self.item("modeSwitch").property("mode"), "yazili")
        self.set(speechAvailable=True)
        self.assertTrue(self.item("modeSwitch").isVisible())
        self.assertEqual(self.item("modeSwitch").property("mode"), "sesli")

    def test_sustur_hidden_while_not_speaking(self):  # negative 2
        self.open_bar(speechAvailable=True, speaking=False)
        self.assertTrue(self.item("modeSwitch").isVisible())
        self.assertFalse(self.item("susturButton").isVisible())

    def test_sustur_while_speaking_calls_stop_once(self):  # acceptance 4 and 6
        self.open_bar(speechAvailable=True, speaking=True)
        button = self.item("susturButton")
        self.assertTrue(button.isVisible())
        self.assertGreaterEqual(button.height(), HIT)
        before = len(self.face.calls)
        self.click("susturButton")
        self.assertEqual(self.face.calls[before:], [("stopSpeaking",)])

    def test_engine_lost_while_speaking_hides_both(self):  # CK10 race: the flag drops under a playing window
        self.open_bar(speechAvailable=True, speaking=True)
        self.set(speechAvailable=False)
        self.assertEqual([self.item(n).isVisible() for n in ("modeSwitch", "susturButton")], [False, False])
        self.set(speechAvailable=True, speaking=False)
        self.assertEqual([self.item(n).isVisible() for n in ("modeSwitch", "susturButton")], [True, False])


class SesliFace(reading.Face):
    composer = Property("QVariantMap", lambda self: dict(reading.COMPOSER, mode="sesli"), constant=True)


class SpeechRowTests(unittest.TestCase):
    """Borrows the reading view harness without rerunning its tests."""
    setUp, tearDown, load, _close, at, items, one, click = (
        getattr(reading.ReadingViewTests, n)
        for n in ("setUp", "tearDown", "load", "_close", "at", "items", "one", "click"))

    def test_no_engine_no_read_aloud(self):  # negative 1
        self.load([reading.jarvis("e7", [reading.para("Cevap")])])
        self.assertEqual(self.items("readAloudButton"), [])

    def test_click_calls_speak_entry_with_the_row_id_once(self):  # negative 4, acceptance 3 and 6
        self.load([reading.jarvis("e7", [reading.para("Cevap")])])
        self.face.set_read_aloud(True)
        reading.pump()
        button = self.one("readAloudButton")
        self.assertEqual(button.property("accessibleName"), "Sesli oku")
        self.assertGreaterEqual(min(button.width(), button.height()), HIT)
        before = len(self.face.calls)
        self.click(button)
        self.assertEqual(self.face.calls[before:], [("speakEntry", "e7")])

    def test_sesli_mode_hides_read_aloud(self):  # negative 3: auto-read covers it
        self.load([reading.jarvis("e7", [reading.para("Cevap")])], face=SesliFace)
        self.face.set_read_aloud(True)
        reading.pump()
        self.assertEqual(self.items("readAloudButton"), [])


class SpeechStaticTests(unittest.TestCase):
    def text(self, name):
        return (reading.QML / name).read_text(encoding="utf-8")

    def test_strip_reads_its_entry_under_the_row_rule(self):  # acceptance 3 (strip)
        text = self.text("AnswerStrip.qml")
        self.assertIn("face.speakEntry(strip.entryId)", text)
        self.assertIn("face.readAloudAvailable === true", text)
        self.assertIn('"sesli"', text)
        self.assertNotIn("Sesli oku is not drawn", text)

    def test_selector_and_sustur_have_a_source(self):  # acceptance 2 and 4, K41
        text = self.text("Composer.qml")
        self.assertEqual(text.count("onActivated: face.stopSpeaking()"), 1)
        self.assertIn("visible: !!face && face.speechAvailable === true && face.speaking === true", text)
        self.assertIn("visible: !!face && face.speechAvailable === true && !(", text)


class SpeechLoaderTests(unittest.TestCase):
    def test_module_collects_only_its_own_tests(self):
        def tests(suite):
            for t in suite:
                yield from tests(t) if isinstance(t, unittest.TestSuite) else [t]
        found = list(tests(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])))
        foreign = [t.id() for t in found if not t.id().startswith(__name__ + ".Speech")]
        self.assertTrue(found)
        self.assertEqual(foreign, [], "borrowed TestCase names rerun their tests here")


if __name__ == "__main__":
    unittest.main()
