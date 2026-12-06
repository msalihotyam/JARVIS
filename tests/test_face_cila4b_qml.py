"""FACECILA4B: the Salih clamp, the canvas ghost button and pill, the K55 tokens.

* Static: the turn files keep the QML contract; the K55 tokens are exact ints; FaceIcon gains "expand".
* A long Salih turn clamps at size_salih_clamp_lines lines under a "Tamamını göster" ghost button
  (28 drawn in a 44 hit); a click shows it whole and turns the button into "Daralt" (the glyph turned over).
* A 1 MB turn stays in the column, clamped and expanded.
* A token set without the K55 keys draws no clamp and no button.
* The "En sona git" pill: a 44 hit with a 40 high face and no shadow (no colour token, K40).
"""
from __future__ import annotations

import sys
import unittest

from PySide6.QtCore import Property

from jarvis.face import tokens
from tests import qml_contract
from tests import test_face_reading_qml as reading
from tests.test_face_reading_qml import COLUMN, HIT, LEFT, QML, chat, jarvis, para, pump, salih, spread

OWN = [QML / n for n in ("SalihTurn.qml", "JarvisTurn.qml", "ReadingView.qml", "FaceIcon.qml")]
K55 = {"size_salih_clamp_lines": tokens.TOKENS["size"]["salih_clamp_lines"],
       "size_ghost_h": tokens.TOKENS["size"]["ghost_h"], "font_size_pill": tokens.TOKENS["font"]["size_pill"]}
TOKENS = {**reading.TOKENS, **K55}      # the reading fake predates K55; the shared dict is left alone
TWENTY_LINES = "kelime " * 250
ONE_MB = "kelime " * ((1 << 20) // 7 + 1)


class K55Face(reading.Face):
    tokens = Property("QVariantMap", lambda self: TOKENS, constant=True)


class Cila4bStaticTests(unittest.TestCase):
    def test_turn_files_keep_the_qml_contract(self):
        for path in OWN:     # ReadingView's T.ScrollBar import predates this lane (base fb54eac)
            found = [f for f in qml_contract.check_file(path) if f.detail != "import QtQuick.Templates"]
            self.assertEqual(found, [], path.name)

    def test_k55_tokens_are_exact_ints(self):
        flat = tokens.as_qml_dict()
        for group, name, value in (("size", "salih_clamp_lines", 8), ("size", "ghost_h", 28), ("font", "size_pill", 13)):
            got = tokens.TOKENS[group][name]
            self.assertIs(type(got), int, name)
            self.assertEqual(got, value, name)
            self.assertEqual(flat[f"{group}_{name}"], value, name)

    def test_face_icon_adds_expand(self):
        text = (QML / "FaceIcon.qml").read_text(encoding="utf-8")
        self.assertIn('"expand": "M4 6l4 4 4-4"', text)
        self.assertIn('"collapse": "M4 10l4-4 4 4"', text)


class Cila4bViewTests(unittest.TestCase):
    """Borrows the reading view harness without rerunning its tests."""
    setUp, tearDown, load, _close, at, items, one, js, click, wheel = (
        getattr(reading.ReadingViewTests, n)
        for n in ("setUp", "tearDown", "load", "_close", "at", "items", "one", "js", "click", "wheel"))

    def in_column(self):
        bodies = self.items("turnBody")
        self.assertTrue(bodies)
        for body in bodies:
            for item in spread(body):
                x, _, w, _ = self.at(item)
                if w > 0:
                    self.assertTrue(LEFT - 0.5 <= x and x + w <= LEFT + COLUMN + 0.5, (item.objectName(), x, w))

    def assert_clamped(self):
        clamp, text = self.one("salihClamp"), self.one("salihBlocks")
        limit = self.js(clamp, "limit")
        self.assertAlmostEqual(limit, self.js(clamp, "lineH") * TOKENS["size_salih_clamp_lines"], delta=0.01)
        self.assertTrue(clamp.clip())
        self.assertAlmostEqual(clamp.height(), limit, delta=0.01)
        self.assertGreater(text.height(), clamp.height())
        button = self.one("salihExpand")
        self.assertEqual(button.property("accessibleName"), "Tamamını göster")
        self.assertEqual(self.one("salihExpandText").property("text"), "Tamamını göster")
        self.assertEqual(self.one("salihExpandIcon", under=button).property("name"), "expand")
        return button

    def test_long_turn_clamps_and_expands_and_folds_back(self):
        self.load([salih("s0", TWENTY_LINES)], face=K55Face)
        button = self.assert_clamped()
        self.assertEqual(button.height(), HIT)
        self.assertGreaterEqual(button.width(), HIT)
        face = self.one("salihExpandFace", under=button)
        self.assertEqual(face.height(), TOKENS["size_ghost_h"])
        self.assertEqual(self.at(face)[1] - self.at(button)[1], (HIT - TOKENS["size_ghost_h"]) / 2)
        self.assertEqual(self.one("salihExpandIcon").property("name"), "expand")
        self.click(button)
        clamp, text = self.one("salihClamp"), self.one("salihBlocks")
        self.assertFalse(clamp.clip())
        self.assertEqual(clamp.height(), text.height())
        button = self.one("salihExpand")
        self.assertEqual(button.property("accessibleName"), "Daralt")
        self.assertEqual(self.one("salihExpandIcon").property("name"), "collapse")
        self.click(button)
        self.assert_clamped()
        self.assertEqual(self.face.calls, [])           # view-local: no slot is called

    def test_short_turn_has_no_button(self):
        self.load([salih("s0", "Kısa soru")], face=K55Face)
        self.assertEqual(self.items("salihExpand"), [])
        clamp = self.one("salihClamp")
        self.assertFalse(clamp.clip())
        self.assertEqual(clamp.height(), self.one("salihBlocks").height())

    def test_no_clamp_token_no_clamp(self):
        self.load([salih("s0", TWENTY_LINES)])          # the reading fake: no K55 keys
        self.assertEqual(self.items("salihExpand"), [])
        self.assertFalse(self.one("salihClamp").clip())

    def test_one_mb_turn_stays_in_the_column(self):
        self.load([salih("s0", ONE_MB)], face=K55Face)
        self.assert_clamped()
        self.in_column()
        self.click(self.one("salihExpand"))
        pump(60)
        self.assertFalse(self.one("salihClamp").clip())
        self.in_column()

    def test_source_pill_text_is_13(self):
        self.load([salih("s0", "Soru")], face=K55Face)
        self.assertEqual(self.js(self.one("sourcePill").childItems()[0], "font.pixelSize"), TOKENS["font_size_pill"])

    def test_new_answer_pill_face_and_shadow(self):
        self.load(chat(40))
        self.wheel(3)
        self.rows.append(jarvis("j40", [para("Kısa.")]))
        pump(60)
        pill = self.one("newAnswerPill")
        self.assertEqual((pill.height(), pill.property("accessibleName"), pill.childItems()[0].property("text")),
                         (HIT, "En sona git", "En sona git"))
        face = self.one("newAnswerPillFace", under=pill)
        self.assertEqual(face.height(), TOKENS["space_20"] * 2)
        self.assertEqual(self.at(face)[1] - self.at(pill)[1], (HIT - face.height()) / 2)
        self.assertEqual([c.objectName() for c in face.childItems()], ["newAnswerPillBody"])   # EK3: no shadow
        self.assertEqual(self.one("newAnswerPillBody").height(), face.height())


class Cila4bLoaderTests(unittest.TestCase):
    def test_module_collects_only_its_own_tests(self):
        def tests(suite):
            for t in suite:
                yield from tests(t) if isinstance(t, unittest.TestSuite) else [t]
        found = list(tests(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])))
        self.assertTrue(found)
        foreign = [t.id() for t in found
                   if not t.id().startswith(__name__ + ".Cila4b") or isinstance(t, reading.ReadingViewTests)]
        self.assertEqual(foreign, [], "borrowed TestCase names rerun their tests here")


if __name__ == "__main__":
    unittest.main()
