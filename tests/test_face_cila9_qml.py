"""FACECILA9: the right-pane tabs and the topic rail as the canvas (frames 4 Tam and 6 Konveyör).

Acceptance 1: the quota percent is the big number (num type) with its caption and plan line.
Acceptance 2: the Konveyör captions are Turkish capitals (Kalanlar heads: tests.test_face_remaining_tab_qml).
Acceptance 3: the rail group label is Turkish capitals, the age sits inline after the title, the list scrolls.
Negative 1: missing or odd board fields draw nothing (or "bilinmiyor") with zero warnings.
Negative 2: quota 0, 100 and 999 overflow neither the tile nor the bar.
"""

import unittest
from pathlib import Path

from PySide6.QtCore import QPointF

import tests.test_face_board_tab_qml as board_mod
import tests.test_face_topic_rail_qml as rail_mod
from jarvis.face.tokens import as_qml_dict
from tests.qml_contract import check_file

QML = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
TK = as_qml_dict()
CAPTIONS = ("HAT", "SENDEN BEKLEYEN", "HAFTALIK KOTA", "BUGÜN MAİN'E GİREN", "ŞU AN", "PLAN", "ÖZET")


class Cila9BoardTests(board_mod.BoardTabTests):
    """Konveyör tab: the quota as the big number, Turkish capitals, odd and extreme values."""

    def reload(self, board):
        if self.view is not None:
            self.view.close()
            self.view.deleteLater()
            self.view = None
            board_mod.pump(10)
        self.load(board)

    def quota_number(self):
        found = [i for i in board_mod.walk(self.one("quotaValue")) if i.objectName() == "bigNumber"]
        self.assertEqual(len(found), 1)
        return found[0]

    def quiet(self):
        self.assertEqual(self.warnings + board_mod._NOISE, [])

    def test_cila9_quota_is_the_big_number(self):
        self.load(dict(board_mod.FULL))
        num = self.quota_number()
        self.assertEqual(num.property("text"), "%40")
        self.assertEqual(self.ev(num, "font.pixelSize"), TK["type_num_size"])
        self.assertEqual(self.ev(num, "font.weight"), TK["type_num_weight"])
        self.assertIn("HAFTALIK KOTA", self.texts())
        self.assertIn(" · plan %55", self.texts())

    def test_cila9_captions_are_turkish_capitals(self):
        self.load(dict(board_mod.FULL))
        texts = self.texts()
        for caption in CAPTIONS:
            self.assertIn(caption, texts)
        self.assertEqual(self.ev(self.drawn("HAFTALIK KOTA")[0], "font.weight"), TK["type_label_weight"])

    def test_cila9_unknown_quota_draws_nothing_or_bilinmiyor(self):
        self.load(dict(board_mod.FULL, usageLabel=None, usagePct="?"))
        num = self.quota_number()
        self.assertTrue(not num.isVisible() or num.property("text") in ("", "bilinmiyor"))
        self.assertIn("plan %55", self.texts())
        self.quiet()

    def test_cila9_missing_and_odd_fields_are_quiet(self):
        odd = {"usageLabel": None, "usageDetail": None, "usagePct": None, "planPct": "x", "limitPct": None,
               "todayCount": None}
        for board in ({}, odd, dict(board_mod.FULL, **odd)):
            with self.subTest(board=board):
                self.reload(board)
                num = self.quota_number()
                self.assertTrue(not num.isVisible() or num.property("text") in ("", "bilinmiyor"))
                self.quiet()

    def test_cila9_quota_0_100_999_do_not_overflow(self):
        for pct in (0, 100, 999):
            with self.subTest(pct=pct):
                self.reload(dict(board_mod.FULL, usagePct=pct, usageLabel="%" + str(pct)))
                self.assertLessEqual(self.one("quotaFill").width(), self.one("quotaTrack").width())
                tile = self.rect(self.one("tileQuota"))
                num = self.rect(self.quota_number())
                self.assertLessEqual(num[0] + num[2], tile[0] + tile[2] + 0.5)
                self.quiet()


for _name in [n for n in dir(board_mod.BoardTabTests) if n.startswith("test")]:
    setattr(Cila9BoardTests, _name, None)              # run only the FACECILA9 rows here, not the inherited ones


class Cila9RailTests(rail_mod.RailCase):
    """Konular rail: group label capitals, inline age, scroll bar."""

    def test_cila9_group_label_is_turkish_capitals(self):
        self.load(rail_mod.FakeFace(rail_mod.SAMPLE))
        self.assertEqual(self.one("groupLabel").property("text"), "BU PROJE")

    def test_cila9_dotted_capital_i(self):
        self.load(rail_mod.FakeFace(dict(rail_mod.SAMPLE, groupLabel="istanbul ılık")))
        self.assertEqual(self.one("groupLabel").property("text"), "İSTANBUL ILIK")

    def test_cila9_age_sits_after_the_title(self):
        self.load(rail_mod.FakeFace(rail_mod.SAMPLE))
        title, age = self.items("topicTitle")[0], self.items("topicAge")[0]
        title_x = title.mapToScene(QPointF(0, 0)).x()
        age_x = age.mapToScene(QPointF(0, 0)).x()
        self.assertTrue(age.isVisible())
        self.assertAlmostEqual(age_x - (title_x + title.width()), TK["space_8"], delta=0.5)

    def test_cila9_list_has_a_scroll_bar(self):
        self.load(rail_mod.FakeFace(rail_mod.SAMPLE))
        self.assertGreaterEqual(self.one("railScroll").width(), TK["size_control_min"])


class Cila9ContractTests(unittest.TestCase):
    """The three touched files keep the QML contract."""

    def test_cila9_qml_contract(self):
        for name in ("BoardTab.qml", "RemainingTab.qml", "TopicRail.qml"):
            with self.subTest(name=name):
                self.assertEqual(check_file(QML / name), [])


if __name__ == "__main__":
    unittest.main()
