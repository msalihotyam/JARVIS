"""FACECILA9: the right-pane tabs and the topic rail as the canvas (frames 4 Tam and 6 Konveyör).

Acceptance 1: the quota percent is the big number (num type) with its caption and plan line.
Acceptance 2: Kalanlar (frame 4) and Konveyör (frame 6) spacing, headers and empty states:
    Cila9RemainingTests.test_cila9_kalanlar_spacing, test_cila9_kalanlar_headers_are_turkish_capitals,
    test_cila9_kalanlar_empty_state; Cila9BoardTests.test_cila9_konveyor_spacing, test_cila9_konveyor_headers,
    test_cila9_konveyor_empty_states.
Acceptance 3: the rail group label is Turkish capitals, the age sits inline after the title, the list scrolls.
Negative 1: missing or odd board fields draw nothing (or "bilinmiyor") with zero warnings.
Negative 2: quota 0, 100 and 999 overflow neither the tile nor the bar.
"""

import unittest
from pathlib import Path

from PySide6.QtCore import QPointF

import tests.test_face_board_tab_qml as board_mod
import tests.test_face_remaining_tab_qml as remaining_mod
import tests.test_face_topic_rail_qml as rail_mod
from tests.loose_wrappers import class_name
from jarvis.face.tokens import as_qml_dict
from tests.qml_contract import check_file

QML = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
TK = as_qml_dict()
CAPTIONS = ("HAT", "HAFTALIK KOTA", "BUGÜN MAİN'E GİREN", "ŞU AN", "HAZIR KUYRUK", "PLAN", "ÖZET")
PADS = ("leftPadding", "topPadding", "bottomPadding", "rightPadding")
MIXED = 0                                           # Font.MixedCase


def assert_label(case, item):
    """The label type of a head or caption: Turkish capitals, size, weight, tracking, line, text3."""
    text, font, size = item.property("text"), item.property("font"), TK["type_label_size"]
    case.assertEqual(text, text.upper())
    case.assertEqual(remaining_mod.num(font.capitalization()), MIXED)    # the capitals are in the text itself
    case.assertEqual(font.pixelSize(), int(size + 0.5))     # QML font.pixelSize is an int: 12.5 renders as 13
    case.assertEqual(remaining_mod.num(font.weight()), TK["type_label_weight"])
    case.assertAlmostEqual(font.letterSpacing(), size * TK["type_label_spacing_em"], delta=0.01)
    case.assertAlmostEqual(item.property("lineHeight"), TK["type_label_line"], delta=0.5)
    assert_fixed_lines(case, item, TK["type_label_line"])
    case.assertEqual(item.property("color").name().upper(), TK["color_text3"])


def assert_fixed_lines(case, item, line):
    """Text.FixedHeight: each line is exactly `line` px (PySide cannot read the lineHeightMode enum)."""
    case.assertAlmostEqual(item.property("contentHeight"), item.property("lineCount") * line, delta=0.5)


class Cila9BoardTests(board_mod.BoardTabTests):
    """Konveyör tab: the quota as the big number, Turkish capitals, spacing, empty states, odd and extreme values."""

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

    def near(self, got, want):
        self.assertAlmostEqual(got, want, delta=0.5)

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

    def test_cila9_konveyor_spacing(self):                    # acceptance 2, frame 6
        self.load(dict(board_mod.FULL))
        content = self.one("boardContent")
        x, y, w, _ = self.rect(content)
        for got, want in ((x, TK["space_24"]), (y, TK["space_20"]), (w, board_mod.WIDTH - 2 * TK["space_24"])):
            self.near(got, want)
        self.assertEqual(self.ev(content, "spacing"), TK["space_20"])
        hat = self.rect(self.one("tileHat"))
        self.assertEqual(self.items("tileWaiting"), [])   # K41 (FACECONVROWS1C): no waiting tile, HAT is full width
        self.assertEqual(self.drawn("SENDEN BEKLEYEN"), [])
        quota = self.rect(self.one("tileQuota"))
        self.near(quota[1] - (hat[1] + hat[3]), TK["space_12"])
        for name in ("tileHat", "tileQuota", "tileToday"):
            self.near(self.rect(self.one(name))[2], w)
        for name in ("tileHat", "tileQuota", "tileToday"):
            tile = self.rect(self.one(name))
            caption = self.rect(self.drawn(CAPTIONS[("tileHat", "tileQuota", "tileToday").index(name)])[0])
            self.near(caption[0] - tile[0], TK["space_16"])
            self.near(caption[1] - tile[1], TK["space_14"])
        for name, gap in (("sectionNow", "space_8"), ("sectionPlan", "space_10"), ("sectionSummary", "space_6")):
            self.assertEqual(self.ev(self.one(name), "spacing"), TK[gap], name)
        rows = self.items("laneRow")
        self.assertEqual(len(rows), len(board_mod.FULL["lanes"]))
        for row in rows:                                     # FACECONVROWS1C: two lines, so min 44 or text + space_8
            text = [c for c in row.childItems() if "Column" in class_name(c)][0]
            self.assertEqual(row.height(), max(TK["size_control_min"], text.height() + TK["space_8"]))
        self.quiet()

    def test_cila9_konveyor_headers(self):                    # acceptance 2, frame 6
        self.load(dict(board_mod.FULL))
        for caption in CAPTIONS:
            with self.subTest(caption=caption):
                found = self.drawn(caption)
                self.assertEqual(len(found), 1)
                assert_label(self, found[0])
        self.quiet()

    def test_cila9_konveyor_empty_states(self):               # acceptance 2, frame 6
        for board in ({}, {"state": "x"}, dict(board_mod.FULL, state=None)):
            with self.subTest(board=board):
                self.reload(board)
                unknown = self.one("boardUnknown")
                self.assertTrue(unknown.isVisible())
                self.assertEqual(unknown.property("text"), "Konveyör verisi okunamadı")
                self.near(self.rect(unknown)[0], TK["space_24"])
                self.near(self.rect(unknown)[1], TK["space_20"])
                self.assertEqual(self.colour(unknown), TK["color_text2"].lower())
                self.assertFalse(self.one("boardContent").isVisible())
                self.quiet()
        for blank in ("", "   "):                            # a blank line is no reason for a bare heading
            bare = dict(board_mod.FULL, lanes=[], idleLabel=blank, plan=[], summary=blank)
            with self.subTest(blank=blank):
                self.reload(bare)
                self.assertFalse(self.one("boardUnknown").isVisible())
                for name in ("sectionNow", "sectionPlan", "sectionSummary"):
                    self.assertFalse(self.one(name).isVisible(), name)
                texts = self.texts()
                for caption in ("ŞU AN", "PLAN", "ÖZET"):
                    self.assertNotIn(caption, texts)
                for caption in CAPTIONS[:3]:                   # the three tiles (no waiting tile, K41)
                    self.assertIn(caption, texts)
                self.quiet()
        self.reload(dict(bare, idleLabel="1 hat boşta"))
        self.assertTrue(self.one("sectionNow").isVisible())
        self.assertTrue(self.one("idleRow").isVisible())
        self.assertEqual(self.one("idleRow").height(), TK["size_control_min"])
        self.assertEqual(self.items("laneRow"), [])
        self.assertIn("1 hat boşta", self.texts())
        self.quiet()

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


class Cila9RemainingTests(remaining_mod.RemainingTabTests):
    """Kalanlar tab (frame 4): spacing, Turkish-capital heads, the empty state."""

    def test_cila9_kalanlar_spacing(self):                    # acceptance 2, frame 4
        self.load(dict(remaining_mod.SAMPLE))
        body = self.one("remainingBody")
        bx, by, bw, _ = self.at(body)
        for got, want in ((bx, TK["space_24"]), (by, TK["space_20"]), (bw, remaining_mod.W - 2 * TK["space_24"])):
            self.assertNear(got, want)
        self.assertNear(self.one("remainingScroll").property("contentHeight"), body.height() + 2 * TK["space_20"])
        title, updated = self.at(self.one("remainingTitle")), self.at(self.one("remainingUpdated"))
        self.assertNear(updated[1], title[1] + title[3])
        self.assertEqual(remaining_mod.num(self.one("remainingUpdated").property("topPadding")), 2)
        self.assertFalse(self.one("remainingEmpty").isVisible())
        self.assertEqual(remaining_mod.num(self.one("remainingTable").property("topPadding")), TK["space_12"])
        heads, part, status = self.items("remainingHead"), remaining_mod.PART, remaining_mod.STATUS
        self.assertEqual(len(heads), 3)
        for head, dx, width in zip(heads, (0, part, bw - status), (part, bw - part - status, status)):
            x, y, w, h = self.at(head)
            self.assertNear(x, bx + dx)
            self.assertNear(w, width)
            self.assertNear(y, updated[1] + updated[3] + TK["space_12"])
            self.assertNear(h, 2 * TK["space_8"] + TK["type_label_line"])
            self.assertEqual([remaining_mod.num(head.property(p)) for p in PADS],
                             [0, TK["space_8"], TK["space_8"], TK["space_12"]])
        rows = self.rows()
        self.assertEqual(len(rows), len(remaining_mod.SAMPLE["rows"]))
        self.assertNear(self.at(rows[0])[1], self.at(heads[0])[1] + heads[0].height())
        for above, below in zip(rows, rows[1:]):
            self.assertNear(self.at(below)[1], self.at(above)[1] + above.height())
        names = ("remainingPart", "remainingWork", "remainingStatus")
        for row in rows:
            cells = self.cells(row)
            self.assertEqual(cells["remainingRule"].height(), 1)
            self.assertEqual(cells["remainingRule"].property("color").name().upper(), TK["color_line1"])
            self.assertNear(row.height(), 1 + max(cells[n].height() for n in names))    # no gap between rows
            for name, dx in zip(names, (0, part, bw - status)):
                self.assertNear(cells[name].x(), dx)
                self.assertEqual(cells[name].y(), 1)
                self.assertEqual([remaining_mod.num(cells[name].property(p)) for p in PADS],
                                 [0, remaining_mod.CELL, remaining_mod.CELL, TK["space_12"]])

    def test_cila9_kalanlar_headers_are_turkish_capitals(self):    # acceptance 2, frame 4
        self.load(dict(remaining_mod.SAMPLE))
        heads = self.items("remainingHead")
        self.assertEqual([h.property("text") for h in heads], ["PARÇA", "KALAN İŞ", "DURUM"])
        for head in heads:
            with self.subTest(head=head.property("text")):
                self.assertTrue(head.isVisible())
                assert_label(self, head)

    def test_cila9_kalanlar_empty_state(self):                # acceptance 2, frame 4
        junk = [None, 5, "x", [1]] * 6                         # 24 entries, none of them a row object
        for case in ({"rows": []}, {"title": "Kalanlar"}, {"rows": "x"}, {"rows": junk}, "bare"):
            with self.subTest(case=case):
                if case == "bare":
                    self.load(bare=True)
                else:
                    self.load(dict(case))
                empty, updated = self.one("remainingEmpty"), self.at(self.one("remainingUpdated"))
                self.assertTrue(empty.isVisible())
                self.assertEqual(empty.property("text"), "Henüz liste yok")
                self.assertEqual(remaining_mod.num(empty.property("topPadding")), TK["space_12"])
                self.assertTypeOf(empty, "meta", TK["color_text3"])
                assert_fixed_lines(self, empty, TK["type_meta_line"])
                self.assertEqual(remaining_mod.num(empty.property("font").weight()), 400)    # Font.Normal
                self.assertNear(self.at(empty)[1], updated[1] + updated[3])
                self.assertFalse(self.one("remainingTable").isVisible())
                self.assertEqual(self.rows(), [])
                self.assertEqual(self.warnings + remaining_mod._NOISE, [])


for _name in [n for n in dir(remaining_mod.RemainingTabTests) if n.startswith("test")]:
    setattr(Cila9RemainingTests, _name, None)          # run only the FACECILA9 rows here, not the inherited ones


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

    def scroll_bar(self):
        bar, thumb, lst = self.one("railScroll"), self.one("railScrollThumb"), self.one("topicList")
        self.assertIs(thumb.parentItem(), bar)
        self.assertAlmostEqual(bar.width(), TK["size_control_min"], delta=0.5)          # a narrow strip, not the list
        self.assertAlmostEqual(self.at(bar)[0] + bar.width(), self.at(lst)[0] + lst.width(), delta=0.5)
        self.assertGreater(bar.z(), lst.z())                                            # painted over the rows
        self.assertEqual((bar.opacity(), thumb.opacity()), (1, 1))
        self.assertAlmostEqual(thumb.width(), TK["space_6"], delta=0.5)
        self.assertTrue(0 <= thumb.x() and thumb.x() + thumb.width() <= bar.width())
        self.assertEqual(self.color(thumb).upper(), rail_mod.TOKENS["color_line2"])  # the rail fake face serves it
        return bar, thumb, lst

    def assert_thumb_tracks(self, bar, thumb, lst):
        ratio, pos = self.js(lst, "visibleArea.heightRatio"), self.js(lst, "visibleArea.yPosition")
        self.assertAlmostEqual(bar.height(), lst.height(), delta=0.5)
        self.assertAlmostEqual(self.at(bar)[1], self.at(lst)[1], delta=0.5)
        self.assertAlmostEqual(thumb.height(), ratio * bar.height(), delta=0.5)
        self.assertAlmostEqual(thumb.y(), pos * bar.height(), delta=0.5)
        return ratio, pos

    def test_cila9_scroll_bar_shows_and_tracks_on_overflow(self):      # acceptance 3, review F1
        rows = [dict(topicId="t%d" % i, title="Konu %d" % i, ageLabel="dün", summary="Özet.") for i in range(40)]
        self.load(rail_mod.FakeFace({"groupLabel": "Bu proje", "items": rows}))
        bar, thumb, lst = self.scroll_bar()
        self.assertGreater(lst.property("contentHeight"), lst.height())
        self.assertTrue(bar.isVisible())
        self.assertTrue(thumb.isVisible())
        ratio, pos = self.assert_thumb_tracks(bar, thumb, lst)
        self.assertLess(ratio, 1)
        self.assertAlmostEqual(pos, 0, delta=0.001)
        seen = [(thumb.y(), thumb.height())]
        for where in ("contentY = originY + (contentHeight - height) / 2", "positionViewAtEnd()"):   # no imports: no ListView enum
            self.js(lst, where)
            rail_mod.pump(20)
            ratio, pos = self.assert_thumb_tracks(bar, thumb, lst)
            seen.append((thumb.y(), thumb.height()))
        self.assertLess(seen[0][0], seen[1][0])
        self.assertLess(seen[1][0], seen[2][0])
        self.assertAlmostEqual(thumb.y() + thumb.height(), bar.height(), delta=0.5)   # at the end the thumb meets the bottom

    def test_cila9_scroll_bar_hidden_when_list_fits(self):          # acceptance 3, review F1
        for topics in (rail_mod.SAMPLE, {"groupLabel": "Bu proje", "items": []}):
            with self.subTest(rows=len(topics["items"])):
                self.load(rail_mod.FakeFace(topics))
                bar, thumb, lst = self.scroll_bar()
                self.assertLessEqual(lst.property("contentHeight"), lst.height())
                self.assertAlmostEqual(self.js(lst, "visibleArea.heightRatio"), 1, delta=0.001)
                self.assertFalse(bar.isVisible())
                self.view.close()
                self.view.deleteLater()
                self.view = None
                rail_mod.pump(10)

    def test_cila9_scroll_bar_follows_overflow_as_the_rail_resizes(self):      # acceptance 3, review F1 (F2 probe)
        self.load(rail_mod.FakeFace(rail_mod.SAMPLE))
        bar, thumb, lst = self.scroll_bar()
        root, spare = self.view.rootObject(), lst.height() - lst.property("contentHeight")
        self.assertGreater(spare, 1)
        self.assertFalse(bar.isVisible())
        root.setProperty("height", root.height() - spare - 1)        # 1 px short: overflow by a hair
        rail_mod.pump(20)
        ratio, _ = self.assert_thumb_tracks(bar, thumb, lst)
        self.assertTrue(0.99 < ratio < 1, ratio)
        self.assertTrue(bar.isVisible())
        root.setProperty("height", 800)                              # fits again: the binding hides the bar
        rail_mod.pump(20)
        self.assertFalse(bar.isVisible())


class Cila9ContractTests(unittest.TestCase):
    """The three touched files keep the QML contract."""

    def test_cila9_qml_contract(self):
        for name in ("BoardTab.qml", "RemainingTab.qml", "TopicRail.qml"):
            with self.subTest(name=name):
                self.assertEqual(check_file(QML / name), [])


if __name__ == "__main__":
    unittest.main()
