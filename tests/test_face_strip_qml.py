"""FACESTRIP1: the paged strip (K72, K74) and the earlier line as a button, against a fake face.

* Static: ReadingView keeps the QML contract.
* The earlier line is a 44 hit "Önceki turları göster" that calls face.showOlder().
* face.newer 0: no strip, the "En sona git" pill keeps its rule.
* face.newer > 0: a bottom strip with "Gizle" (face.showNewest()) and, only when face.answerId names a row
  not on the page, "Cevap hazır". The pill hides while the strip shows, so the two never overlap.
* A face without newer / answerId (every older fake) is never paged.
"""
from __future__ import annotations

import sys
import unittest

from PySide6.QtCore import Property, QPoint, QPointF, Qt, Signal, Slot
from PySide6.QtGui import QGuiApplication, QWheelEvent
from PySide6.QtTest import QTest

from tests import qml_contract
from tests import test_face_reading_qml as reading
from tests.adversarial import HOSTILE_TEXT
from tests.test_face_reading_qml import HIT, QML, chat, jarvis, para, pump, salih

EARLIER = {"entryId": "e0", "kind": "earlier", "readMinutes": 6, "time": "09:10 – 09:40"}
PAGE = [EARLIER, salih("s1", "Soru"), jarvis("j1", [para("Cevap.")])]


class FieldsOnlyFace(reading.Face):
    """The reading fake plus view.py's paging fields but no paging slots: a click must not throw."""

    newerChanged = Signal()
    answerIdChanged = Signal()

    def __init__(self, rows, talk=False, newer=0, answer=""):
        super().__init__(rows, talk)
        self._newer, self._answer = newer, answer

    newer = Property(int, lambda self: self._newer, notify=newerChanged)
    answerId = Property(str, lambda self: self._answer, notify=answerIdChanged)

    def page(self, newer, answer):
        self._newer, self._answer = newer, answer
        self.newerChanged.emit()
        self.answerIdChanged.emit()


class PagedFace(FieldsOnlyFace):
    """The reading fake plus view.py's paging fields and its two paging slots."""

    @Slot()
    def showOlder(self):
        self.calls.append(("showOlder",))

    @Slot()
    def showNewest(self):
        self.calls.append(("showNewest",))


def paged(newer, answer=""):
    return lambda rows, talk: PagedFace(rows, talk, newer, answer)


class PagedCardFace(reading.CardFace):
    """The card fake plus the paging fields and slots: the approval buttons the strip may cover.
    Written out, not mixed in: PySide keeps only the first QObject base's properties in the meta-object."""

    newerChanged = Signal()
    answerIdChanged = Signal()

    def __init__(self, rows, talk=False):
        super().__init__(rows, talk)
        self._newer, self._answer = 0, ""

    newer = Property(int, lambda self: self._newer, notify=newerChanged)
    answerId = Property(str, lambda self: self._answer, notify=answerIdChanged)
    page = FieldsOnlyFace.page
    showOlder, showNewest = PagedFace.showOlder, PagedFace.showNewest


CARD_AREAS = ("cardApproveArea", "cardRejectArea", "cardBasisArea")
CARD_CHAT = [r for i in range(6) for r in (salih(f"s{i}", "Soru"), jarvis(f"j{i}", [para("Cevap.")], cardId=f"c{i}"))]


class StripStaticTests(unittest.TestCase):
    def test_reading_view_keeps_the_qml_contract(self):
        found = [f for f in qml_contract.check_file(QML / "ReadingView.qml") if f.detail != "import QtQuick.Templates"]
        self.assertEqual(found, [])


class StripViewTests(unittest.TestCase):
    """Borrows the reading view harness without rerunning its tests."""
    setUp, tearDown, load, _close, at, items, one, js, click, wheel = (
        getattr(reading.ReadingViewTests, n)
        for n in ("setUp", "tearDown", "load", "_close", "at", "items", "one", "js", "click", "wheel"))

    def no_strip(self):
        for name in ("pagedStrip", "pagedHide", "pagedAnswer"):
            self.assertEqual(self.items(name), [], name)

    def answer_shown(self):
        return [i.property("text") for i in self.items("pagedAnswer")]

    def test_earlier_line_is_a_button_that_shows_older(self):
        self.load(PAGE, face=paged(0))
        button = self.one("earlierShow")
        self.assertGreaterEqual(button.width(), HIT)
        self.assertGreaterEqual(button.height(), HIT)
        self.assertEqual(button.property("accessibleName"), "Önceki turları göster")
        self.assertEqual(self.one("earlierLine", under=button).property("text"), "Önceki 6 tur · 09:10 – 09:40 · Göster")
        self.click(button)
        self.assertEqual(self.face.calls, [("showOlder",)])

    def test_newer_zero_draws_no_strip(self):
        self.load(PAGE, face=paged(0, "zzz"))
        self.no_strip()
        self.assertEqual(self.face.calls, [])

    def test_face_without_paging_fields_draws_no_strip(self):
        self.load(PAGE)                                 # the reading fake: no newer, no answerId
        self.no_strip()

    def test_paged_strip_hides_through_show_newest(self):
        self.load(PAGE, face=paged(3))
        strip, hide = self.one("pagedStrip"), self.one("pagedHide")
        self.assertEqual((hide.width() >= HIT, hide.height() >= HIT), (True, True))
        self.assertEqual(hide.property("accessibleName"), "Eski turları gizle")
        self.assertEqual(hide.childItems()[0].property("text"), "Gizle")
        x, y, w, h = self.at(strip)
        self.assertAlmostEqual(y + h, 700 - reading.TOKENS["space_14"], delta=0.5)   # pinned to the bottom
        self.assertAlmostEqual(x + w / 2, 450, delta=0.5)
        self.assertEqual(self.answer_shown(), [])       # answerId "": no "Cevap hazır"
        self.click(hide)
        self.assertEqual(self.face.calls, [("showNewest",)])

    def test_answer_not_on_the_page_shows_cevap_hazir(self):
        self.load(PAGE, face=paged(2, "j9"))
        self.assertEqual(self.answer_shown(), ["Cevap hazır"])
        self.one("pagedHide")

    def test_answer_already_shown_draws_no_cevap_hazir(self):
        self.load(PAGE, face=paged(2, "j1"))
        self.assertEqual(self.answer_shown(), [])
        self.one("pagedHide")

    def test_answer_follows_the_page_and_the_fields(self):
        self.load(PAGE, face=paged(0))
        self.face.page(2, "j9")
        pump(30)
        self.assertEqual(self.answer_shown(), ["Cevap hazır"])
        self.rows.append(jarvis("j9", [para("Geldi.")]))  # the answer row lands on the page
        pump(30)
        self.assertEqual(self.answer_shown(), [])
        self.rows.reset(PAGE)                           # a page without it again
        pump(30)
        self.assertEqual(self.answer_shown(), ["Cevap hazır"])
        self.face.page(2, "")
        pump(30)
        self.assertEqual(self.answer_shown(), [])
        self.face.page(0, "j9")
        pump(30)
        self.no_strip()

    def test_hostile_answer_ids_stay_plain(self):
        self.load(PAGE, face=paged(1))
        for text in HOSTILE_TEXT:
            if not isinstance(text, str) or text == "":
                continue
            self.face.page(1, text)
            pump(10)
            self.assertEqual(self.answer_shown(), ["Cevap hazır"], repr(text))
        self.assertEqual(self.face.calls, [])

    def test_pill_hides_while_the_strip_shows(self):
        self.load(chat(40), face=paged(0))
        self.wheel(3)
        self.rows.append(jarvis("j40", [para("Kısa.")]))
        pump(60)
        self.one("newAnswerPill")                       # newer 0: the pill keeps its rule
        self.no_strip()
        self.face.page(2, "j99")
        pump(30)
        self.assertEqual(self.items("newAnswerPill"), [])
        self.one("pagedStrip")
        self.assertEqual(self.answer_shown(), ["Cevap hazır"])
        self.face.page(0, "")
        pump(30)
        self.one("newAnswerPill")
        self.no_strip()

    def test_strip_and_pill_never_both_drawn(self):
        self.load(chat(40), face=paged(0))
        self.wheel(3)
        for step, newer in enumerate((0, 1, 0, 5)):
            self.face.page(newer, "j99")
            self.rows.append(jarvis(f"n{step}", [para("Kısa.")]))
            pump(40)
            drawn = [n for n in ("newAnswerPill", "pagedStrip") if self.items(n)]
            self.assertEqual(drawn, ["pagedStrip"] if newer else ["newAnswerPill"], newer)

    def no_warnings(self, step):
        self.assertEqual(self.warnings + reading._NOISE, [], step)

    def test_every_paging_state_draws_zero_qml_warnings(self):
        """Acceptance 'zero QML warnings': each face kind and each paging move, checked after every step."""
        for name, face in (("old face", reading.Face), ("newer 0", paged(0)), ("paged", paged(3)),
                           ("paged answer", paged(2, "j9")), ("fields, no slots", FieldsOnlyFace)):
            self.load(PAGE, face=face)
            self.no_warnings(name + " load")
            if isinstance(self.face, FieldsOnlyFace):
                for newer, answer in ((1, "j9"), (4, ""), (2, "j1"), (0, "j9"), (5, HOSTILE_TEXT[0]), (0, "")):
                    self.face.page(newer, answer)
                    self.rows.append(jarvis(f"w{self.rows.rowCount()}", [para("Kısa.")]))
                    pump(20)
                    self.no_warnings((name, newer, answer))
                self.face.page(3, "")
                pump(20)
                self.click(self.one("pagedHide"))
            self.rows.reset(PAGE)
            pump(20)
            self.click(self.one("earlierShow"))
            pump(20)
            self.no_warnings(name + " clicks")
            self._close()
            self.no_warnings(name + " close")

    def test_warning_capture_is_live(self):
        """The zero-warnings asserts above would pass vacuously if the capture were dead: prove both paths catch."""
        self.load(PAGE, face=paged(3))
        self.js(self.root, "console.warn('ReadingView.qml canary')")
        pump(10)
        self.assertTrue(any("canary" in m for m in reading._NOISE), reading._NOISE[:3])
        self.js(self.flick, "Qt.createQmlObject('import QtQuick; Item { width: face.noSuchField.x }', contentItem)")
        pump(10)
        self.assertTrue(self.warnings, "engine warnings not captured")
        self.warnings.clear()
        reading._NOISE.clear()

    # PSFIX: input on the strip body outside "Gizle" never reaches the card button drawn under it.

    def body_over_a_card_button(self):
        """Scrolls a card button under the strip body (left of "Gizle"); returns (button, point in the window)."""
        body, hide = self.one("pagedStripBody"), self.one("pagedHide")
        bx, by, bw, bh = self.at(body)
        hx = self.at(hide)[0]
        y = by + bh / 2

        def under():                                    # card buttons whose x span meets the body left of "Gizle"
            for area in self.items(kind="QQuickMouseArea"):
                ax, ay, aw, ah = self.at(area)
                lo, hi = max(ax, bx + 2), min(ax + aw, hx - 2)
                if area.objectName() in CARD_AREAS and hi - lo >= 4:
                    yield area, ay + ah / 2, QPoint(int((lo + hi) / 2), int(y))

        for _ in range(4):                              # scroll one such button's centre onto the body's centre line
            for area, mid, point in under():
                if abs(mid - y) <= 2:
                    return area, point
            area, mid, _ = min(under(), key=lambda found: abs(found[1] - y))
            self.flick.setProperty("contentY", self.flick.property("contentY") + mid - y)
            pump(30)
        self.fail("no card button can sit under the strip body")

    def press_all_ways(self, point):
        for button in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton, Qt.MouseButton.MiddleButton):
            QTest.mouseClick(self.view, button, Qt.KeyboardModifier.NoModifier, point)
            pump()
        QTest.mouseDClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        pump()
        QTest.mousePress(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        pump(30)                                        # press and hold
        QTest.mouseRelease(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        pump()

    def test_strip_body_eats_input_meant_for_the_card_under_it(self):
        self.load(CARD_CHAT, face=PagedCardFace)
        self.face.set_maps({f"c{i}": dict(reading.CARD, cardId=f"c{i}") for i in range(6)}, None)
        # from 736 px the 736 column is centred and the "Cevap hazır" body falls exactly in the Basis/Approve gap;
        # at 660 the clamped column puts Basis 36 px under it; the short strip (no "Cevap hazır") covers a button only when narrow
        for width, answer in ((660, "j99"), (480, "j99"), (480, "")):
            self.view.resize(width, 700)
            self.face.page(3, answer)
            pump(80)
            case = (width, answer)
            self.assertEqual(self.answer_shown(), ["Cevap hazır"] if answer else [], case)
            card, point = self.body_over_a_card_button()
            self.press_all_ways(point)
            bx = self.at(self.one("pagedStripBody"))[0]
            for x in range(int(bx) + 1, int(self.at(self.one("pagedHide"))[0]), 6):   # every x left of "Gizle"
                QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(x, point.y()))
            pump()
            self.assertEqual(self.face.calls, [], case)
            QTest.mouseMove(self.view, point)
            pump()
            self.assertEqual(self.view.cursor().shape(), Qt.CursorShape.ArrowCursor, case)   # no hand from below
            self.assertFalse(card.property("containsMouse"), case)                          # no hover fill from below
            self.face.page(0, "")                       # the strip goes: the same point reaches the card (probe live)
            pump(30)
            self.no_strip()
            QTest.mouseMove(self.view, point + QPoint(0, 1))
            pump()
            self.assertEqual(self.view.cursor().shape(), Qt.CursorShape.PointingHandCursor, case)
            QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
            pump()
            self.assertEqual([c[0] for c in self.face.calls], ["cardBasis" if "Basis" in card.objectName()
                                                                else "cardTap"], case)
            self.face.calls.clear()

    def test_wheel_on_the_strip_still_scrolls_and_gizle_still_works(self):
        self.load(CARD_CHAT, face=PagedCardFace)
        self.face.page(3, "j99")
        pump(80)
        x, y, w, h = self.at(self.one("pagedStripBody"))
        pos, before = QPointF(x + 4, y + h / 2), self.flick.property("contentY")
        QGuiApplication.sendEvent(self.view, QWheelEvent(pos, pos, QPoint(0, 0), QPoint(0, 120 * 3), Qt.MouseButton.NoButton,
                                                         Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))
        pump()
        self.assertLess(self.flick.property("contentY"), before)
        self.click(self.one("pagedHide"))
        self.assertEqual(self.face.calls, [("showNewest",)])

    def test_strip_never_wider_than_the_view(self):     # PSFIX F2: an overflowing sink would eat the next pane's clicks
        self.load(CARD_CHAT, face=PagedCardFace)
        self.face.page(3, "j99")
        self.view.resize(200, 700)
        pump(80)
        x, _, w, _ = self.at(self.one("pagedStrip"))
        self.assertGreaterEqual(x, 0)
        self.assertLessEqual(x + w, 200)


class StripLoaderTests(unittest.TestCase):
    def test_module_collects_only_its_own_tests(self):
        def tests(suite):
            for t in suite:
                yield from tests(t) if isinstance(t, unittest.TestSuite) else [t]
        found = list(tests(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])))
        self.assertTrue(found)
        foreign = [t.id() for t in found
                   if not t.id().startswith(__name__ + ".Strip") or isinstance(t, reading.ReadingViewTests)]
        self.assertEqual(foreign, [], "borrowed TestCase names rerun their tests here")


if __name__ == "__main__":
    unittest.main()
