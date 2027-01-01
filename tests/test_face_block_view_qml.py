"""BLOCKVIEW1: the large view and the menu of a table or chart, on the real window.

The whole window is loaded offscreen with a FakeService. No real data, clipboard or dialog answer is
used: what a copy would put on the clipboard is read from ``FaceView.copyRequested``.
"""

import gc
import os
import re
import tempfile
import unittest
import weakref
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (Q_ARG, QCoreApplication, QEvent, QMetaObject, QObject, QPoint, QPointF, Qt,
                            QUrl, qInstallMessageHandler)
from PySide6.QtGui import QColor, QGuiApplication, QImage, QWheelEvent
from PySide6.QtQml import QJSValue, QQmlApplicationEngine
from PySide6.QtTest import QTest

from jarvis.face import port, shell, speak_player
from jarvis.face.tokens import as_qml_dict
from tests import qml_contract
from tests.helpers import wait_until
from tests.loose_wrappers import has_method, has_property
from tests.test_chart_fence import body, fence
from tests.test_face_view import row, vm

APP = QGuiApplication.instance() or QGuiApplication([])
TOKENS = as_qml_dict()
QML = Path(shell.__file__).parent / "qml"
CEILING_MS = 4000
QML_WARNING = re.compile(r"\.qml|QML|Binding loop|Polish loop|Layout")
LINK = "https://ornek.test/yol"
TABLE = (f"| Ad | Not |\n| --- | --- |\n| elma armut kiraz | [kaynak]({LINK}) |\n| x | 2 |")
WIDE = ("| " + " | ".join(f"Sütun{i}" for i in range(14)) + " |\n|" + " --- |" * 14 + "\n"
        + "\n".join("| " + " | ".join(f"değer {r}.{c}" for c in range(14)) + " |" for r in range(40)))
TABLE_TSV = "Ad\tNot\nelma armut kiraz\tkaynak\nx\t2"


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


class WindowCase(unittest.TestCase):
    """One window with a table and a chart in the last answer."""

    TEXT = f"Önce.\n\n{TABLE}\n\nSonra.\n\n" + fence(body())
    START = "reader"

    def setUp(self):
        self.warnings = []
        previous = qInstallMessageHandler(lambda _kind, _context, text: self.warnings.append(text))
        self.addCleanup(qInstallMessageHandler, previous)
        self.engine = QQmlApplicationEngine()
        self.engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        self.rows = [row(1, "Salih", "merhaba"), row(2, text=self.TEXT)]
        self.service = port.FakeService(views=(vm(*self.rows),))
        self.win, self.face = shell.build(self.engine, self.service, lambda: 0.0, shell.MemoryStore(),
                                          [(0, 0, 1920, 1040)], 1.0, sample=True, start=self.START)
        self.addCleanup(self.close)
        self.copied, self.links = [], []
        self.face.copyRequested.connect(self.copied.append)
        self.face.linkRequested.connect(self.links.append)
        self.win.setProperty("reducedMotion", True)
        self.win.show()
        QTest.qWaitForWindowExposed(self.win)
        self.win.requestActivate()
        QTest.qWaitForWindowActive(self.win)
        self.settle()

    def close(self):
        self.win.setProperty("quitting", True)
        self.win.close()
        self.engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def tearDown(self):
        self.assertEqual([w for w in self.warnings if QML_WARNING.search(w)], [])

    # --- helpers ------------------------------------------------------------------------------------------

    def settle(self):
        wait_until(lambda: not self.win.property("animating"), CEILING_MS)
        QTest.qWait(30)

    def until(self, condition, what=""):
        self.assertTrue(wait_until(condition, CEILING_MS), what)

    def shown(self, name, top=None):
        return [i for i in walk(top or self.win.contentItem()) if i.objectName() == name and i.isVisible()]

    def popup(self, name):
        found = self.win.findChild(QObject, name)
        self.assertIsNotNone(found, name)
        return found

    @property
    def view(self):
        return self.popup("blockView")

    @property
    def menu(self):
        return self.popup("blockMenu")

    def chat(self):
        """The live blocks in the chat: [table, chart]."""
        body_ = self.shown("blockViewBody")
        inside = set(map(id, self.shown("liveBlock", body_[0]))) if body_ else set()
        blocks = [i for i in self.shown("liveBlock") if id(i) not in inside]
        return sorted(blocks, key=lambda i: i.mapToScene(QPointF(0, 0)).y())

    def at(self, item, x=None, y=None):
        point = item.mapToScene(QPointF(item.width() / 2 if x is None else x,
                                        item.height() / 2 if y is None else y))
        return QPoint(round(point.x()), round(point.y()))

    def empty(self, block):
        """A point inside the drawn block, on its lower edge, where no words are."""
        return self.at(block, block.width() / 2, block.height() - 3)

    def click(self, point, button=Qt.LeftButton):
        QTest.mouseClick(self.win, button, Qt.NoModifier, point)
        QTest.qWait(20)

    def key(self, key, modifier=Qt.NoModifier):
        QTest.keyClick(self.win, key, modifier)
        QTest.qWait(20)

    def cell(self, text, top=None):
        found = [i for i in walk(top or self.win.contentItem())
                 if i.isVisible() and has_method(i, "selectAll()")
                 and has_property(i, "readOnly") and i.property("text") is not None
                 and text in str(i.property("text"))]
        self.assertTrue(found, f"no cell with {text!r}")
        return found[0]

    def open_view(self, which=0):
        self.click(self.empty(self.chat()[which]))
        self.until(lambda: self.view.property("opened"), "the large view did not open")
        self.settle()

    def open_menu(self, which=0):
        self.click(self.empty(self.chat()[which]), Qt.RightButton)
        self.until(lambda: self.menu.property("opened"), "the menu did not open")
        self.settle()

    def push(self, *rows):
        self.service.views = [vm(*rows)]
        self.face.refresh()
        QTest.qWait(40)
        self.settle()

    def body_item(self):
        return self.shown("blockViewBody")[0]

    def focus_is_inside(self, item):
        now = self.win.activeFocusItem()
        while now is not None:
            if now == item:
                return True
            now = now.parentItem()
        return False


class SelectTests(WindowCase):
    """What selects, or opens a link, opens no large view."""

    def test_neg_a_drag_that_selects_opens_nothing(self):
        cell = self.cell("elma armut")
        start, end = self.at(cell, 4), self.at(cell, 80)
        QTest.mousePress(self.win, Qt.LeftButton, Qt.NoModifier, start)
        for x in range(start.x(), end.x(), 6):
            QTest.mouseMove(self.win, QPoint(x, start.y()))
        QTest.mouseMove(self.win, end)
        QTest.mouseRelease(self.win, Qt.LeftButton, Qt.NoModifier, end)
        QTest.qWait(60)
        self.assertTrue(cell.property("selectedText"))
        self.assertFalse(self.view.property("visible"))

    def test_neg_a_drag_over_the_empty_part_opens_nothing(self):
        block = self.chat()[1]
        start = self.empty(block)
        QTest.mousePress(self.win, Qt.LeftButton, Qt.NoModifier, start)
        for step in range(1, 12):
            QTest.mouseMove(self.win, start + QPoint(step * 8, 0))
        QTest.mouseRelease(self.win, Qt.LeftButton, Qt.NoModifier, start + QPoint(88, 0))
        QTest.qWait(60)
        self.assertFalse(self.view.property("visible"))
        self.click(start)                                   # the same spot opens without the drag
        self.until(lambda: self.view.property("opened"))

    def test_neg_a_short_drag_onto_the_words_opens_nothing(self):
        cell = self.cell("x")
        past = self.at(cell, cell.property("contentWidth") + cell.property("font").pixelSize() / 2 + 3, 8)   # just outside the words
        QTest.mousePress(self.win, Qt.LeftButton, Qt.NoModifier, past)
        near = past - QPoint(APP.styleHints().startDragDistance() - 2, 0)
        QTest.mouseMove(self.win, near)
        QTest.mouseRelease(self.win, Qt.LeftButton, Qt.NoModifier, near)
        QTest.qWait(60)
        self.assertFalse(self.view.property("visible"))
        QTest.qWait(APP.styleHints().mouseDoubleClickInterval() + 20)
        self.click(past)                                    # the press alone would open
        self.until(lambda: self.view.property("opened"))

    def test_neg_a_double_click_on_a_word_selects_and_opens_nothing(self):
        cell = self.cell("elma armut")
        QTest.mouseDClick(self.win, Qt.LeftButton, Qt.NoModifier, self.at(cell, 8, 8))
        QTest.qWait(60)
        self.assertEqual(cell.property("selectedText"), "elma")
        self.assertFalse(self.view.property("visible"))

    def test_neg_a_click_with_a_selection_only_ends_the_selection(self):
        cell = self.cell("elma armut")
        QMetaObject.invokeMethod(cell, "selectAll")
        QTest.qWait(20)
        self.assertTrue(cell.property("selectedText"))
        beside = self.at(cell, cell.width() - 3)            # in the cell, past its words
        self.click(beside)
        self.assertEqual(cell.property("selectedText"), "")
        self.assertFalse(self.view.property("visible"))
        QTest.qWait(APP.styleHints().mouseDoubleClickInterval() + 20)
        self.click(beside)                                  # the same spot opens once nothing is selected
        self.until(lambda: self.view.property("opened"))

    def test_neg_a_link_click_opens_only_the_link(self):
        self.click(self.at(self.cell("kaynak"), 10))
        self.assertEqual(self.links, [LINK])
        self.assertFalse(self.view.property("visible"))

    def test_neg_a_click_in_the_gap_above_a_block_opens_nothing(self):
        chart = self.chat()[1]
        gap = chart.parentItem().parentItem().property("gap")
        self.assertGreater(gap, 6)
        for button in (Qt.LeftButton, Qt.RightButton):
            self.click(self.at(chart, chart.width() / 2, 2), button)
            QTest.qWait(40)
            self.assertFalse(self.view.property("visible") or self.menu.property("visible"), button)


class HeadLinkTests(WindowCase):
    TEXT = f"| Ad | Not |\n| --- | ---: |\n| elma | [{'kaynak ' * 24}son]({LINK}) |"

    def test_neg_a_link_under_the_enlarge_button_still_opens_only_the_link(self):
        block = self.chat()[0]
        QTest.mouseMove(self.win, self.empty(block))
        self.until(lambda: self.shown("blockGrow", block), "no button on hover")
        grow, *links = (i.mapRectToScene(i.boundingRect()) for i in self.shown("blockGrow", block) + self.shown("linkArea"))
        both = max((grow & link for link in links), key=lambda r: r.width() * r.height())
        self.assertGreater(min(both.width(), both.height()), 8)
        spot = both.center().toPoint()
        self.click(spot)
        QTest.qWait(60)
        self.assertEqual(self.links, [LINK])
        self.assertFalse(self.view.property("visible"))


class RingTests(WindowCase):
    def test_neg_ring_state_opens_nothing(self):
        block = self.chat()[0]
        self.win.go("ring")
        self.settle()
        self.assertEqual(self.win.property("shellState"), "ring")
        self.win.openBlock("2", 1, block, None)
        self.win.openBlockMenu("2", 1, block, 3, 3)
        QTest.qWait(60)
        self.assertFalse(self.view.property("visible"))
        self.assertFalse(self.menu.property("visible"))
        self.win.go("reader")
        self.settle()
        self.win.openBlock("2", 1, self.chat()[0], None)     # the same call does open outside the ring
        self.until(lambda: self.view.property("opened"))

    def test_going_to_the_ring_closes_both(self):
        self.open_view()
        self.win.go("ring")
        self.until(lambda: not self.view.property("visible"))
        self.win.go("reader")
        self.settle()
        self.open_menu()
        self.win.go("ring")
        self.until(lambda: not self.menu.property("visible"))


class ViewTests(WindowCase):
    def test_click_opens_the_block_large_and_esc_returns_focus(self):
        for which in (0, 1):
            with self.subTest(which=which):
                field = self.shown("composerText")[0]
                field.forceActiveFocus()
                small = self.chat()[which]
                self.open_view(which)
                body_, slot = self.body_item(), self.view.property("parent")
                self.assertTrue(self.focus_is_inside(body_))
                self.assertEqual(self.view.property("x"), TOKENS["space_16"])
                self.assertEqual(self.view.property("width"), slot.width() - 2 * TOKENS["space_16"])
                self.assertGreaterEqual(self.view.property("y"), TOKENS["space_16"])
                self.assertLessEqual(self.view.property("y") + self.view.property("height"),
                                     slot.height() - TOKENS["space_16"])
                self.assertEqual(len(self.shown("liveBlock", body_)), 1)      # live, not a picture
                self.assertTrue(small.isVisible())                           # it stays in the chat
                self.key(Qt.Key_Escape)
                self.until(lambda: not self.view.property("visible"))
                self.assertTrue(field.hasActiveFocus())

    def test_the_large_block_has_larger_type_and_a_redrawn_chart(self):
        small_cell = self.cell("elma armut").property("font").pixelSize()
        small_plot = self.plot(self.chat()[1].parentItem().parentItem())
        self.open_view(0)
        big = self.cell("elma armut", self.body_item())
        self.assertEqual(big.property("font").pixelSize(), TOKENS["type_topics_title_size"])
        self.assertGreater(big.property("font").pixelSize(), small_cell)
        QMetaObject.invokeMethod(big, "selectAll")                           # cells can be selected here too
        self.assertEqual(big.property("selectedText"), "elma armut kiraz")
        self.key(Qt.Key_Escape)
        self.until(lambda: not self.view.property("visible"))
        self.open_view(1)
        plot = self.plot(self.body_item())
        self.assertGreater(plot.height(), small_plot.height())
        self.assertEqual(plot.property("canvasSize").height(), plot.height())

    def plot(self, top):
        found = [i for i in walk(top) if has_property(i, "canvasSize") and i.isVisible()]
        self.assertTrue(found, "no chart canvas")
        return max(found, key=lambda i: i.height())

    def test_the_close_button_and_a_click_outside_close_it(self):
        self.open_view()
        self.click(self.at(self.shown("blockViewClose")[0]))
        self.until(lambda: not self.view.property("visible"))
        self.open_view()
        self.click(QPoint(3, self.win.height() // 2))
        self.until(lambda: not self.view.property("visible"))

    def test_a_double_click_on_the_empty_part_leaves_it_open(self):
        for which in (0, 1):
            with self.subTest(which=which):
                QTest.mouseDClick(self.win, Qt.LeftButton, Qt.NoModifier, self.empty(self.chat()[which]))
                QTest.qWait(80)
                self.assertTrue(self.view.property("opened"))
                self.key(Qt.Key_Escape)
                self.until(lambda: not self.view.property("visible"))
                QTest.qWait(APP.styleHints().mouseDoubleClickInterval() + 20)

    def test_the_grow_button_shows_on_hover_and_focus_and_opens(self):
        block = self.chat()[0]
        QTest.mouseMove(self.win, QPoint(3, 3))
        self.until(lambda: not self.shown("blockGrow", block))
        QTest.mouseMove(self.win, self.empty(block))
        self.until(lambda: self.shown("blockGrow", block), "no button on hover")
        grow = self.shown("blockGrow", block)[0]
        self.assertGreaterEqual(min(grow.width(), grow.height()), TOKENS["size_control_min"])
        # a double click here ends over the close button of the card that has just opened
        QTest.mouseDClick(self.win, Qt.LeftButton, Qt.NoModifier, self.at(grow))
        QTest.qWait(80)
        self.assertTrue(self.view.property("opened"))
        self.key(Qt.Key_Escape)
        self.until(lambda: not self.view.property("visible"))
        QTest.mouseMove(self.win, QPoint(3, 3))
        block.forceActiveFocus(Qt.TabFocusReason)
        self.until(lambda: self.shown("blockGrow", block), "no button on keyboard focus")
        self.assertTrue(self.shown("liveFocus", block))

    def test_enter_and_space_on_the_focused_block_open_it_and_return_there(self):
        for key in (Qt.Key_Return, Qt.Key_Space):
            with self.subTest(key=key):
                block = self.chat()[1]
                block.forceActiveFocus(Qt.TabFocusReason)
                self.key(key)
                self.until(lambda: self.view.property("opened"))
                self.key(Qt.Key_Escape)
                self.until(lambda: not self.view.property("visible"))
                self.assertTrue(block.hasActiveFocus())

    def test_esc_closes_the_view_and_not_the_speaking(self):
        class Player:
            stops, state = 0, speak_player.PLAYING

            def sustur_visible(self):
                return not self.stops

            def stop(self):
                self.stops += 1

            def __getattr__(self, name):
                return lambda *args: None

        player = self.face._player = Player()
        self.face._play("nothing")
        self.assertTrue(self.face.speaking)
        self.open_view()
        self.key(Qt.Key_Escape)
        self.until(lambda: not self.view.property("visible"))
        self.assertEqual((player.stops, self.face.speaking), (0, True))
        self.shown("composerText")[0].forceActiveFocus()
        self.key(Qt.Key_Escape)                                              # the next Esc is the window's again
        self.until(lambda: player.stops)

    def test_a_new_reply_does_not_move_the_large_view(self):
        self.open_view()
        cell = self.cell("elma armut", self.body_item())
        QMetaObject.invokeMethod(cell, "selectAll")
        before = [self.view.property(n) for n in ("x", "y", "width", "height")]
        self.push(*self.rows, row(3, "Salih", "yeni"), row(4, text="Yeni yanıt.\n\n" * 12))
        self.assertTrue(self.view.property("opened"))
        self.assertEqual([self.view.property(n) for n in ("x", "y", "width", "height")], before)
        self.assertEqual(cell.property("selectedText"), "elma armut kiraz")   # the same cells, not drawn again

    def test_it_closes_when_its_row_is_gone(self):
        self.open_view()
        self.push(row(1, "Salih", "merhaba"), row(3, text=self.TEXT))
        self.until(lambda: not self.view.property("visible"))
        self.push(*self.rows)
        self.open_menu()
        self.push(row(1, "Salih", "merhaba"), row(3, text=self.TEXT))
        self.until(lambda: not self.menu.property("visible"))

    def test_a_changed_block_is_shown_anew(self):
        self.open_view()
        self.push(self.rows[0], row(2, text=self.TEXT.replace("armut", "ayva")))
        self.assertTrue(self.view.property("opened"))
        self.cell("elma ayva", self.body_item())


class MenuTests(WindowCase):
    def setUp(self):
        super().setUp()
        self.face.setConnection("local", "")
        self.settle()

    def names(self, top=None):
        return [n for n in ("blockMenuCopy", "blockMenuExport", "blockViewCopy", "blockViewExport") if self.shown(n, top)]

    def shut(self, box):
        self.key(Qt.Key_Escape)
        self.until(lambda: not box.property("visible"))

    def test_neg_no_export_entry_where_export_is_refused(self):
        """The two setups: the window on the service's own machine, and one that reaches it over the network."""
        self.open_menu()
        self.assertEqual(self.names(), ["blockMenuCopy", "blockMenuExport"])
        tall = self.menu.property("height")
        self.shut(self.menu)
        self.face.setConnection("remote", "10.0.0.5")
        self.open_menu()
        # V2NOTICETEXT1: the menu keeps the entry, greyed, with the reason; it still saves nothing there
        self.assertEqual(self.names(), ["blockMenuCopy", "blockMenuExport"])
        greyed = self.shown("blockMenuExport")[0]
        self.assertIs(greyed.property("enabled"), False)
        self.assertIn("yalnız ana PC'de", greyed.property("text"))
        self.assertEqual([n for n in ("blockMenuPng", "blockMenuJpg") if self.shown(n)], [])
        self.assertLess(self.menu.property("height"), tall)                  # no gap where the picture entries were
        self.click(self.at(greyed))
        self.settle()
        self.assertTrue(self.menu.property("visible"))                       # a greyed entry does nothing
        self.assertFalse(self.win.findChild(QObject, "exportDialog").property("visible"))
        self.shut(self.menu)
        self.open_view()
        self.assertEqual(self.names(), ["blockViewCopy"])
        self.shut(self.view)
        QMetaObject.invokeMethod(self.win, "openExport", Q_ARG("QVariant", 2), Q_ARG("QVariant", 1))
        self.settle()
        self.assertFalse(self.win.findChild(QObject, "exportDialog").property("visible"))

    def test_greyed_export_does_nothing(self):
        self.face.setConnection("remote", "10.0.0.5")
        self.open_menu()
        greyed = self.shown("blockMenuExport")[0]
        self.assertIs(greyed.property("enabled"), False)
        self.click(self.at(greyed))
        self.key(Qt.Key_Down)                                                # the keys do not reach it either
        self.assertFalse(greyed.property("activeFocus"))
        self.settle()
        self.assertTrue(self.menu.property("visible"))
        self.assertFalse(self.win.findChild(QObject, "exportDialog").property("visible"))

    def test_disabled_entry_hands_the_focus_on(self):
        """PK5QML1: the entry he stands on goes grey (or goes away) under him; the keyboard stays in the menu."""
        for downs, entry in ((1, "blockMenuExport"), (2, "blockMenuPng"), (3, "blockMenuJpg")):
            with self.subTest(entry=entry):
                self.open_menu()
                for _ in range(downs):
                    self.key(Qt.Key_Down)
                self.assertTrue(self.shown(entry)[0].property("activeFocus"))
                self.face.setConnection("remote", "10.0.0.5")
                self.settle()
                self.assertTrue(self.menu.property("visible"))
                self.assertTrue(self.shown("blockMenuCopy")[0].property("activeFocus"))
                self.assertTrue(self.shown("blockMenuCopy")[0].property("visualFocus"))  # and its border shows it
                self.key(Qt.Key_Return)                                      # and it works there
                self.until(lambda: self.menu.property("copied"))
                self.assertFalse(self.win.findChild(QObject, "exportDialog").property("visible"))
                self.face.setConnection("local", "")
                self.shut(self.menu)
        held = self.win.activeFocusItem()                                    # a closed menu takes no keyboard
        self.assertFalse(self.focus_is_inside(self.menu.property("contentItem")))
        self.face.setConnection("remote", "10.0.0.5")
        self.settle()
        self.assertEqual(self.win.activeFocusItem(), held)

    def test_neg_a_chart_has_no_excel_entry(self):
        self.open_menu(1)
        self.assertEqual(self.names(), ["blockMenuCopy"])
        self.shut(self.menu)
        self.open_view(1)
        self.assertEqual(self.names(), ["blockViewCopy"])

    def test_the_connection_changes_under_an_open_menu_and_view(self):       # CK10: both setups reach one window object
        for box, opener, entry in ((lambda: self.menu, self.open_menu, "blockMenuExport"),
                                   (lambda: self.view, self.open_view, "blockViewExport")):
            with self.subTest(entry=entry):
                opener()
                self.assertTrue(self.shown(entry))
                self.face.setConnection("remote", "10.0.0.5")
                if entry == "blockMenuExport":                               # V2NOTICETEXT1: greyed, not gone
                    self.until(lambda: self.shown(entry) and self.shown(entry)[0].property("enabled") is False)
                    self.assertIn("yalnız ana PC'de", self.shown(entry)[0].property("text"))
                else:
                    self.until(lambda: not self.shown(entry))
                self.assertTrue(box().property("visible"))
                self.face.setConnection("local", "")
                self.until(lambda: self.shown(entry) and self.shown(entry)[0].property("enabled") is True)
                self.shut(box())

    def test_right_click_menu_copies_the_table_with_tabs(self):
        for which, wanted in ((0, TABLE_TSV), (1, "\t2026\nOca\t3\nŞub\t4,5")):
            with self.subTest(which=which):
                self.copied.clear()
                self.open_menu(which)
                entry = self.shown("blockMenuCopy")[0]
                self.assertEqual(entry.property("text"), "Kopyala")
                self.click(self.at(entry))
                self.assertEqual(self.copied, [wanted])
                self.assertEqual(entry.property("text"), "Kopyalandı")
                self.click(self.at(entry))                                   # said once; the next press ends the menu
                self.until(lambda: not self.menu.property("visible"))
                self.assertEqual(len(self.copied), 1)
                self.open_menu(which)
                self.assertEqual(self.shown("blockMenuCopy")[0].property("text"), "Kopyala")
                self.shut(self.menu)
                self.assertFalse(self.view.property("visible"))

    def test_the_large_view_copies_the_same_text(self):
        self.open_view()
        entry = self.shown("blockViewCopy")[0]
        self.click(self.at(entry))
        self.assertEqual(self.copied, [TABLE_TSV])
        self.assertEqual(entry.property("text"), "Kopyalandı")
        self.shut(self.view)
        self.open_view()
        self.assertEqual(self.shown("blockViewCopy")[0].property("text"), "Kopyala")

    def test_a_refused_copy_does_not_say_copied(self):
        self.open_menu()
        self.face._cache = {}                                                # the row went; the window has not heard yet
        entry = self.shown("blockMenuCopy")[0]
        self.click(self.at(entry))
        self.assertEqual((self.copied, entry.property("text")), ([], "Kopyala"))

    def test_excel_goes_to_the_existing_save_dialog(self):
        dialog = self.win.findChild(QObject, "exportDialog")
        for opener, entry in ((self.open_menu, "blockMenuExport"), (self.open_view, "blockViewExport")):
            with self.subTest(entry=entry):
                dialog.setProperty("entryId", "")
                opener()
                self.click(self.at(self.shown(entry)[0]))
                self.until(lambda: dialog.property("visible"), "no save dialog")
                self.assertEqual((dialog.property("entryId"), dialog.property("blockIndex")), ("2", 1))
                QMetaObject.invokeMethod(dialog, "close")
                self.win.requestActivate()                                   # the offscreen platform leaves it on the dialog's own window
                self.until(lambda: self.win.activeFocusItem() is not None)
                self.settle()
                if self.view.property("visible"):
                    self.shut(self.view)

    def test_the_menu_key_and_shift_f10_open_it_on_the_focused_block(self):
        for key, modifier in ((Qt.Key_Menu, Qt.NoModifier), (Qt.Key_F10, Qt.ShiftModifier)):
            with self.subTest(key=key):
                block = self.chat()[0]
                block.forceActiveFocus(Qt.TabFocusReason)
                self.key(key, modifier)
                self.until(lambda: self.menu.property("opened"))
                self.assertTrue(self.focus_is_inside(self.shown("blockMenuCopy")[0]))
                self.key(Qt.Key_Down)
                self.assertTrue(self.focus_is_inside(self.shown("blockMenuExport")[0]))
                self.shut(self.menu)
                self.assertTrue(block.hasActiveFocus())
        self.key(Qt.Key_F10)                                                 # F10 alone is not the menu key
        self.assertFalse(self.menu.property("visible"))

    def test_the_menu_stays_inside_the_window(self):
        block = self.chat()[1]
        QTest.mouseClick(self.win, Qt.RightButton, Qt.NoModifier, self.at(block, block.width() - 3, block.height() - 3))
        self.until(lambda: self.menu.property("opened"))
        panel = self.menu.property("parent")
        self.assertLessEqual(self.menu.property("x") + self.menu.property("width"), panel.width())
        self.assertLessEqual(self.menu.property("y") + self.menu.property("height"), panel.height())

    def ask(self, name, entry, index):
        block = self.chat()[0]
        args = [entry, index, block, 9, 9] if name == "openBlockMenu" else [entry, index, block, block]
        QMetaObject.invokeMethod(self.win, name, *(Q_ARG("QVariant", a) for a in args))
        QTest.qWait(40)

    def test_neg_an_unknown_block_opens_nothing_and_a_second_ask_changes_nothing(self):
        entry = self.rows[1].entry_id
        for name, box, other in (("openBlock", self.view, 1), ("openBlockMenu", self.menu, 1)):
            self.assertEqual(self.face.shownBlock(entry, other)["t"], "table")
            chart = next(i for i in range(9) if self.face.shownBlock(entry, i).get("t") == "chart")
            for foreign in (("m-0-99", 0), (entry, 99)):
                self.ask(name, *foreign)
                self.assertFalse(box.property("visible"), (name, foreign))
            self.ask(name, entry, chart)
            self.until(lambda b=box: b.property("opened"))
            self.ask(name, entry, other)
            self.assertEqual((box.property("entryId"), box.property("blockIndex")), (entry, chart), name)
            self.key(Qt.Key_Escape)
            self.until(lambda b=box: not b.property("visible"))

    def test_a_closed_view_and_menu_read_no_block_on_a_new_reply(self):
        self.open_view()
        self.key(Qt.Key_Escape)
        self.until(lambda: not self.view.property("visible"))
        with mock.patch.object(self.face, "_shown_block", side_effect=AssertionError("read")) as read:
            self.push(*self.rows, row(3, text="Yeni yanıt."))
            self.assertEqual(read.call_count, 0)


class WideTests(WindowCase):
    """A table wider and longer than the window."""

    TEXT = WIDE

    def box(self, top=None):
        return self.shown("tableBox", top)[0]

    def beside(self, words):
        """The empty strip left of a cell's words, in the part of the chat table that is on the screen."""
        return self.at(self.cell(words), -4)

    def wheel(self, box, dy, modifier=Qt.NoModifier, dx=0):
        point = QPointF(self.at(box))
        event = QWheelEvent(point, QPointF(self.win.mapToGlobal(point.toPoint())), QPoint(), QPoint(dx, dy), Qt.NoButton,
                            modifier, Qt.NoScrollPhase, False)
        QCoreApplication.sendEvent(self.win, event)
        QTest.qWait(20)

    def test_the_large_table_scrolls_both_ways_and_stops_at_its_ends(self):
        self.click(self.beside("değer 38.2"))
        self.until(lambda: self.view.property("opened"), "the large view did not open")
        self.settle()
        box = self.box(self.body_item())

        def spot():
            return box.property("contentX"), box.property("contentY")
        far = box.property("contentWidth") - box.width(), box.property("contentHeight") - box.height()
        self.assertGreater(min(far), 100)
        self.assertEqual(spot(), (0, 0))
        moves = (("wheel down", lambda: self.wheel(box, -240), (0, 120)),
                 ("wheel up past the top", lambda: self.wheel(box, 960), (0, 0)),
                 ("shift wheel", lambda: self.wheel(box, -240, Qt.ShiftModifier), (120, 0)),
                 ("shift wheel past the left", lambda: self.wheel(box, 960, Qt.ShiftModifier), (0, 0)),
                 ("sideways wheel", lambda: self.wheel(box, 0, dx=-240), (120, 0)),
                 ("sideways back", lambda: self.wheel(box, 0, dx=240), (0, 0)),
                 ("down", lambda: self.key(Qt.Key_Down), (0, 44)),
                 ("up", lambda: self.key(Qt.Key_Up), (0, 0)),
                 ("right", lambda: self.key(Qt.Key_Right), (44, 0)),
                 ("left", lambda: self.key(Qt.Key_Left), (0, 0)),
                 ("page down", lambda: self.key(Qt.Key_PageDown), (0, min(far[1], box.height() - 44))),
                 ("page up", lambda: self.key(Qt.Key_PageUp), (0, 0)),
                 ("end", lambda: self.key(Qt.Key_End), (0, far[1])),
                 ("past the end", lambda: self.key(Qt.Key_PageDown), (0, far[1])),
                 ("home", lambda: self.key(Qt.Key_Home), (0, 0)),
                 ("past the right", lambda: self.wheel(box, -24000, Qt.ShiftModifier), (far[0], 0)))
        for name, move, want in moves:
            with self.subTest(move=name):
                move()
                self.assertEqual([round(v) for v in spot()], [round(v) for v in want])

    def test_a_new_reply_leaves_the_large_table_where_it_was_scrolled(self):
        self.click(self.beside("değer 38.2"))
        self.until(lambda: self.view.property("opened"), "the large view did not open")
        self.settle()
        self.wheel(self.box(self.body_item()), -240)
        cell = self.cell("değer 20.1", self.body_item())
        QMetaObject.invokeMethod(cell, "selectAll")
        self.push(*self.rows, row(3, text="Yeni yanıt."))
        self.assertEqual(round(self.box(self.body_item()).property("contentY")), 120)
        self.assertEqual(self.cell("değer 20.1", self.body_item()).property("selectedText"), "değer 20.1")

    def test_neg_a_drag_or_the_scroll_bar_of_the_chat_table_opens_nothing(self):
        box = self.box(self.chat()[0].parentItem().parentItem())
        bar = self.shown("sideScroll", box)[0]
        for name, start, by, moves in (("empty strip", self.beside("değer 38.2"), -200, False),
                                       ("bar", self.at(bar, 20), 200, True)):
            with self.subTest(name=name):
                QTest.mousePress(self.win, Qt.LeftButton, Qt.NoModifier, start)
                for step in range(1, 9):
                    QTest.mouseMove(self.win, QPoint(start.x() + by * step // 8, start.y()), 10)
                QTest.mouseRelease(self.win, Qt.LeftButton, Qt.NoModifier, QPoint(start.x() + by, start.y()))
                self.settle()
                self.assertEqual(box.property("contentX") > 50, moves)
                self.assertFalse(self.view.property("visible"))
        self.click(self.at(bar, 20))                                         # a plain click on the bar is the bar's
        self.assertFalse(self.view.property("visible"))


class KeyWalkTests(WindowCase):
    """Tab reaches a block that is out of the shown part: the list brings it in; one in sight stays where it is."""

    TEXT = TABLE + "\n\n" + "\n\n".join(f"Satır {i}." for i in range(60)) + "\n\n" + fence(body())

    def test_a_block_out_of_sight_is_brought_in_and_one_in_sight_does_not_move(self):
        table, chart = [i for i in walk(self.win.contentItem()) if i.objectName() == "liveBlock" and i.isVisible()]

        def top(item):
            return item.mapToScene(QPointF(0, 0)).y()
        self.assertLess(top(table) + table.height(), 0)                      # the reading stands at its end
        for block in (table, chart):
            with self.subTest(block=block.property("accessibleName")):
                block.forceActiveFocus(Qt.TabFocusReason)
                self.until(lambda b=block: top(b) >= 0 and top(b) + b.height() <= self.win.height(), "not brought in")
                self.settle()
                where = top(block)
                self.shown("composerText")[0].forceActiveFocus()
                block.forceActiveFocus(Qt.TabFocusReason)
                self.settle()
                self.assertEqual(top(block), where)


class KeyWalkOtherTests(WindowCase):
    TEXT = KeyWalkTests.TEXT

    def test_neg_the_focus_on_another_item_does_not_scroll_the_list(self):
        far = self.cell("Satır 0.")
        self.assertLess(self.at(far).y(), 0)
        far.forceActiveFocus(Qt.TabFocusReason)
        where = self.at(far)
        self.settle()
        QTest.qWait(60)
        self.assertEqual(self.at(far), where)


class PictureCase(WindowCase):
    """BLOCKPNG1: "PNG olarak indir" and "JPG olarak indir", from the click to the file in a temp folder."""

    ENTRIES = ("blockMenuPng", "blockMenuJpg", "blockViewPng", "blockViewJpg")

    def setUp(self):
        super().setUp()
        self.face.setConnection("local", "")
        self.face.setExporter(shell.export_file)
        self.face.setPictureEncoder(shell.shot_attach._encode)
        folder = tempfile.TemporaryDirectory(prefix="BLOCKPNG1-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.ready, self.failed = [], []
        self.face.pictureReady.connect(lambda name, kind: self.ready.append((name, kind)))
        self.face.pictureFailed.connect(self.failed.append)
        self.settle()

    @property
    def dialog(self):
        return self.win.findChild(QObject, "exportDialog")

    def names(self):
        return [n for n in self.ENTRIES if self.shown(n)]

    def shut(self, box):
        self.key(Qt.Key_Escape)
        self.until(lambda: not box.property("visible"))

    def ask(self, index, kind):
        QMetaObject.invokeMethod(self.win, "openPicture", Q_ARG("QVariant", "2"), Q_ARG("QVariant", index),
                                 Q_ARG("QVariant", kind))

    def excel(self):
        QMetaObject.invokeMethod(self.win, "openExport", Q_ARG("QVariant", "2"), Q_ARG("QVariant", 1))

    def wait_dialog(self):
        self.assertTrue(wait_until(lambda: self.dialog.property("visible"), 30_000), f"no dialog: {self.failed}")

    def answer(self, name):
        """What the person's "Save" does; the dialog itself is not pressed."""
        path = self.folder / name
        self.dialog.setProperty("selectedFile", QUrl.fromLocalFile(str(path)))
        QMetaObject.invokeMethod(self.dialog, "accepted")
        QMetaObject.invokeMethod(self.dialog, "close")
        self.until(lambda: not self.dialog.property("visible"))
        self.until(self.focused)                                             # the offscreen dialog keeps it for a moment
        return path

    def focused(self):
        self.win.requestActivate()
        return QGuiApplication.focusWindow() is self.win and self.win.activeFocusItem() is not None

    def saved(self, index, kind, name):
        self.ask(index, kind)
        self.wait_dialog()
        path = self.answer(name)
        self.assertEqual(self.win.property("notice"), "kaydedildi")
        image = QImage(str(path))
        self.assertFalse(image.isNull())
        return path.read_bytes(), image

    def edge_is_solid(self, image, spread=0):
        """The margin holds the canvas colour of the window and nothing else."""
        ground = QColor(TOKENS["color_canvas"])
        margin = 2 * TOKENS["space_16"] - 4                                  # JPEG blocks may touch the last pixels
        wide, high = image.width(), image.height()
        points = [(x, y) for x in range(0, wide, 7) for y in (0, margin, high - 1 - margin, high - 1)]
        points += [(x, y) for y in range(0, high, 7) for x in (0, margin, wide - 1 - margin, wide - 1)]
        for x, y in points:
            seen = image.pixelColor(x, y)
            self.assertEqual(seen.alpha(), 255)
            off = max(abs(a - b) for a, b in zip(seen.getRgb()[:3], ground.getRgb()[:3], strict=True))
            self.assertLessEqual(off, spread, (x, y, seen.name()))


class PictureTests(PictureCase):
    def test_neg_the_nitro_window_shows_no_picture_entry(self):
        for which in (0, 1):                                                 # the table, the chart
            with self.subTest(which=which):
                self.face.setConnection("local", "")
                self.open_menu(which)
                self.assertEqual(self.names(), ["blockMenuPng", "blockMenuJpg"])
                tall = self.menu.property("height")
                self.shut(self.menu)
                self.open_view(which)
                self.assertEqual(self.names(), ["blockViewPng", "blockViewJpg"])
                self.shut(self.view)
                self.face.setConnection("remote", "10.0.0.5")
                self.open_menu(which)
                self.assertEqual(self.names(), [])
                self.assertLess(self.menu.property("height"), tall)
                self.shut(self.menu)
                self.open_view(which)
                self.assertEqual(self.names(), [])
                self.shut(self.view)
                self.ask(1, "png")
                self.assertFalse(self.face.property("pictureBusy"))

    def test_the_connection_changes_under_an_open_menu_and_view(self):       # CK10: both setups reach one window object
        for box, opener, entry in ((lambda: self.menu, self.open_menu, "blockMenuPng"),
                                   (lambda: self.view, self.open_view, "blockViewJpg")):
            with self.subTest(entry=entry):
                opener()
                self.assertTrue(self.shown(entry))
                self.face.setConnection("remote", "10.0.0.5")
                self.until(lambda: not self.shown(entry))
                self.assertTrue(box().property("visible"))
                self.face.setConnection("local", "")
                self.until(lambda: self.shown(entry))
                self.shut(box())

    def test_every_entry_makes_its_own_picture_and_a_second_click_does_nothing(self):
        for which, entry, wanted in ((0, "blockMenuPng", ("tablo.png", "png")), (1, "blockMenuJpg", ("Satış.jpg", "jpg")),
                                     (1, "blockViewPng", ("Satış.png", "png")), (0, "blockViewJpg", ("tablo.jpg", "jpg"))):
            with self.subTest(entry=entry):
                self.ready.clear()
                menu = entry.startswith("blockMenu")
                (self.open_menu if menu else self.open_view)(which)
                self.click(self.at(self.shown(entry)[0]))
                self.assertTrue(self.face.property("pictureBusy"))
                self.ask(3, "png")                                           # a second click while the first is made
                self.wait_dialog()
                self.ask(3, "png")                                           # and one while the dialog asks
                QTest.qWait(60)
                self.assertEqual(self.ready, [wanted])
                self.assertTrue(self.dialog.property("selectedFile").toString(QUrl.FullyDecoded).endswith("/" + wanted[0]))
                self.answer("a." + wanted[1])
                self.assertEqual([f.name for f in self.folder.iterdir()], ["a." + wanted[1]])
                (self.folder / ("a." + wanted[1])).unlink()
                self.assertFalse(self.face.property("pictureBusy"))
                if not menu:
                    self.shut(self.view)

    def test_a_picture_and_the_excel_export_do_not_mix(self):
        self.ask(1, "png")
        self.excel()                                                         # nothing: the one dialog is taken
        self.assertFalse(self.dialog.property("visible"))
        self.wait_dialog()
        self.assertEqual(self.dialog.property("picture"), "png")
        self.excel()
        self.assertEqual(self.dialog.property("picture"), "png")
        QMetaObject.invokeMethod(self.dialog, "reject")
        self.until(lambda: not self.dialog.property("visible"))
        self.assertFalse(self.face.property("pictureBusy"))                  # "Cancel" lets the job go
        self.assertEqual(list(self.folder.iterdir()), [])
        self.excel()
        self.until(lambda: self.dialog.property("visible"))
        self.assertEqual(self.dialog.property("picture"), "")
        self.assertNotIn(".png", self.dialog.property("selectedFile").toString())
        self.ask(3, "png")                                                   # the dialog asks for the table: no picture starts
        self.assertFalse(self.face.property("pictureBusy"))
        self.answer("t.csv")
        self.assertIn("elma armut kiraz", (self.folder / "t.csv").read_text("utf-8-sig"))

    def test_a_chart_that_never_paints_ends_the_job(self):
        with mock.patch.object(type(self.face), "PICTURE_SCALE", -1):        # a canvas without a size never paints
            self.ask(3, "png")
            self.assertTrue(wait_until(lambda: self.failed, 30_000))
        self.assertEqual(self.failed, ["Görsel hazırlanamadı"])
        self.assertEqual(self.win.property("notice"), "Görsel hazırlanamadı")
        self.assertFalse(self.face.property("pictureBusy"))
        self.assertEqual(self.ready, [])

    def test_the_ring_lets_the_picture_go(self):                             # a hidden window draws no frame
        self.ask(3, "png")
        self.assertTrue(self.face.property("pictureBusy"))
        self.win.setProperty("shellState", "ring")
        self.until(lambda: not self.face.property("pictureBusy"))
        QTest.qWait(200)
        self.assertEqual((self.ready, self.failed), ([], []))
        self.assertFalse(self.dialog.property("visible"))

    def test_too_large_a_picture_is_said_in_the_window(self):
        with mock.patch.object(type(self.face), "PICTURE_SIDE", 100):
            self.ask(1, "png")
            self.assertTrue(wait_until(lambda: self.failed, 30_000))
        self.assertEqual(self.win.property("notice"), "Görsel çok büyük, kaydedilmedi")
        self.assertFalse(self.dialog.property("visible"))

    def test_jpg_is_written_with_a_solid_background(self):
        for index, name in ((1, "tablo.jpg"), (3, "grafik.jpeg")):
            with self.subTest(name=name):
                data, image = self.saved(index, "jpg", name)
                self.assertEqual(data[:3], b"\xff\xd8\xff")
                self.edge_is_solid(image, spread=3)

    def test_no_menu_or_selection_is_in_the_picture(self):
        clean = {index: self.saved(index, "png", f"{index}.png")[1] for index in (1, 3)}
        for index, image in clean.items():
            self.edge_is_solid(image)
            self.assertEqual(image.width(), 2 * round(self.view.property("roomWidth") + 2 * TOKENS["space_16"]), index)
        self.open_view(0)
        cell = self.cell("elma armut", self.body_item())
        QMetaObject.invokeMethod(cell, "selectAll")
        self.assertTrue(cell.property("selectedText"))
        QTest.mouseMove(self.win, self.at(cell))                             # hovered, selected, under an open view
        self.assertEqual(self.saved(1, "png", "marked.png")[1], clean[1])
        self.shut(self.view)
        self.open_view(1)
        body_ = self.body_item()
        QTest.mouseMove(self.win, self.at(body_))
        QTest.qWait(60)
        second = body_.y() - 2 * TOKENS["space_6"] - TOKENS["size_control_min"]     # a second line of buttons takes height here
        self.assertAlmostEqual(clean[3].height(), 2 * (body_.height() + second + 2 * TOKENS["space_16"]), delta=2)
        self.assertEqual(self.saved(3, "png", "hovered.png")[1], clean[3])


class PictureScrollTests(PictureCase):
    """The table is wider and longer than the large view."""

    ROWS, COLUMNS = 32, 9
    TEXT = ("| " + " | ".join(f"Uzun başlık {i}" for i in range(COLUMNS)) + " |\n|" + " --- |" * COLUMNS + "\n"
            + "\n".join("| " + " | ".join(f"uzunca değer {r}.{c}" for c in range(9)) + " |" for r in range(ROWS)))

    def test_png_holds_every_row_of_a_scrolling_table(self):
        self.click(self.at(self.cell(f"uzunca değer {self.ROWS - 2}.1"), -4))   # the chat stands at its end
        self.until(lambda: self.view.property("opened"), "the large view did not open")
        self.settle()
        box = next(i for i in walk(self.body_item()) if i.objectName() == "tableBox")
        self.assertGreater(box.property("contentHeight"), box.height())      # it scrolls both ways in the large view
        self.assertGreater(box.property("contentWidth"), box.width())
        whole = (box.property("contentWidth"), box.property("contentHeight") - TOKENS["size_control_min"])   # no bar below
        self.shut(self.view)
        data, image = self.saved(0, "png", "t.png")
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        margin = 2 * TOKENS["space_16"]
        self.assertAlmostEqual(image.width(), 2 * whole[0] + 2 * margin, delta=4)
        self.assertAlmostEqual(image.height(), 2 * whole[1] + 2 * margin, delta=4)
        self.edge_is_solid(image)
        for left in (margin, image.width() - margin - 160):                  # the first and the last column
            bright = [any(image.pixelColor(x, y).lightness() > 120 for x in range(left, left + 160))
                      for y in range(image.height())]
            runs = sum(1 for before, now in zip(bright, bright[1:], strict=False) if now and not before)
            self.assertGreaterEqual(runs, self.ROWS + 1, left)               # the head and every row have words


class ContractTests(unittest.TestCase):
    def test_the_new_files_keep_the_qml_contract(self):
        for name in ("BlockMenu.qml", "BlockView.qml"):
            with self.subTest(name=name):
                self.assertEqual(qml_contract.check_file(QML / name), [])


class StillTests(PictureCase):
    """ASIMAGE2: he asked for the answer as a picture. FaceView.stillOf is the state; nothing here saves or sends."""

    BEFORE = f"Yolla.\n\n{TABLE}\n\n```python\nx = 1\n```\n\n- bir\n- iki"

    def setUp(self):
        super().setUp()
        self.first = self.chat()[0].height()

    def stills(self):
        found = [i for i in self.shown("stillPicture") if i.height() > 0]
        return sorted(found, key=lambda i: i.mapToScene(QPointF(0, 0)).y())

    def turn(self, text=None, **kw):
        return row(2, text=self.TEXT if text is None else text, **{"as_picture": True, **kw})

    def asked(self, count=2, *rows):
        self.push(*(rows or (self.rows[0], self.turn())))
        self.until(lambda: len(self.stills()) == count, f"{len(self.stills())} pictures")
        self.settle()

    def live(self, *names):
        """Which cells of the table are there as text."""
        return [n for n in names if any(i.isVisible() and n in str(i.property("text") or "")
                                        for i in walk(self.win.contentItem())
                                        if has_property(i, "readOnly"))]

    def test_a_table_and_a_chart_are_pictures_in_that_row(self):
        self.push(row(3, text=self.BEFORE), self.turn())
        self.until(lambda: len(self.stills()) == 2, "no pictures")
        self.settle()
        self.assertEqual(self.live("Önce.", "Sonra."), ["Önce.", "Sonra."])   # its text did not change
        self.assertEqual(self.live("elma armut"), ["elma armut"])             # the other row's table is live
        for index in (1, 3):
            self.assertNotEqual(self.face.stillOf("2", index)["url"], "")
        for entry, index in (("2", 0), ("2", 2), ("3", 1), ("3", 2), ("3", 3)):
            self.assertEqual(self.face.stillOf(entry, index)["wanted"], False)
        for still, index in zip(self.stills(), (1, 3), strict=True):
            image = self.face._stills[("2", index)]["shot"].image()
            self.edge_is_solid(image)
            self.assertAlmostEqual(image.width(), 2 * still.width(), delta=2)  # the reading column, at the drawing's grain
            self.assertAlmostEqual(still.height() / still.width(), image.height() / image.width(), delta=0.01)
            colours = {image.pixel(x, y) for x in range(0, image.width(), 5) for y in range(0, image.height(), 5)}
            self.assertGreaterEqual(len(colours), 4, "an empty picture")
        self.assertEqual((self.ready, self.copied, list(self.folder.iterdir())), ([], [], []))

    def test_a_finished_still_is_freed(self):
        self.asked()
        ends = {1: lambda: self.face.showLive("2", 1), 3: lambda: self.push(self.rows[0])}
        for index, end in ends.items():
            with self.subTest(index):
                shot = weakref.ref(self.face._stills[("2", index)]["shot"])
                self.assertIsNotNone(shot())
                end()
                self.settle()
                gc.collect()
                self.assertIsNone(shot(), "the picture is still in memory")

    def test_a_still_reads_only_its_own_news(self):
        self.asked()
        both = [s.parentItem() for s in self.stills()]
        before = [s.property("news") for s in both]
        self.face.stillMade.emit("2", 1)
        self.face.stillMade.emit("1", 3)
        self.assertEqual([s.property("news") - n for s, n in zip(both, before, strict=True)], [1, 0])

    def test_neg_a_still_without_a_width_is_not_drawn_again(self):
        self.asked()
        url = self.face.stillOf("2", 1)["url"]
        self.stills()[0].parentItem().parentItem().setWidth(0)   # the loader: it gives the still its width
        QTest.qWait(300)
        self.assertEqual((self.face.stillOf("2", 1)["wanted"], self.face.stillOf("2", 1)["url"]), (True, url))

    def test_neg_an_old_row_stays_live(self):
        self.push(self.rows[0], self.turn(as_picture=False))
        QTest.qWait(200)
        self.assertEqual((self.stills(), self.live("elma armut")), ([], ["elma armut"]))
        self.assertEqual(self.chat()[0].height(), self.first)
        self.open_menu(0)
        self.assertEqual(self.shown("blockMenuLive"), [])

    def test_neg_a_picture_too_large_stays_live(self):
        with mock.patch.object(type(self.face), "PICTURE_SIDE", 200):
            self.push(self.rows[0], self.turn())
            self.until(lambda: not any(self.face.stillOf("2", i)["wanted"] for i in (1, 3)), "still wanted")
            self.settle()
        self.assertEqual((self.stills(), self.live("elma armut")), ([], ["elma armut"]))
        self.assertEqual(self.chat()[0].height(), self.first)                 # not an empty place
        self.assertEqual((self.failed, self.face.property("pictureBusy")), ([], False))

    def test_neg_a_block_that_never_paints_stays_live(self):
        with mock.patch.object(type(self.face), "PICTURE_SCALE", -1):         # a canvas without a size never paints
            self.push(self.rows[0], self.turn(text=fence(body())))
            self.assertTrue(wait_until(lambda: not self.face.stillOf("2", 0)["wanted"], 30_000))
        self.assertEqual((self.stills(), len(self.chat())), ([], 1))

    def test_neg_a_picture_that_is_still_being_drawn_leaves_the_live_block(self):
        with mock.patch.object(type(self.face), "_still_shot"):               # drawn, but it never arrives
            self.push(self.rows[0], self.turn())
            self.until(lambda: len(self.face._still_jobs) == 2, "nothing was drawn")
            self.settle()
            self.assertEqual([self.face.stillOf("2", i)["wanted"] for i in (1, 3)], [True, True])
            self.assertEqual((self.stills(), self.live("elma armut")), ([], ["elma armut"]))
            self.assertEqual(self.chat()[0].height(), self.first)             # not an empty place

    def test_a_column_without_a_width_yet_does_not_cost_the_picture(self):
        column = self.chat()[0]
        while column.objectName() != "answerBlocks":
            column = column.parentItem()
        column.setProperty("width", 0)
        self.push(self.rows[0], self.turn())
        self.settle()
        QTest.qWait(200)
        self.assertEqual([self.face.stillOf("2", i)["wanted"] for i in (1, 3)], [True, True])
        column.setProperty("width", 560)
        self.until(lambda: len(self.stills()) == 2, "no pictures")

    def test_live_again_for_one_block(self):
        self.asked()
        self.assertEqual(self.live("elma armut"), [])
        self.open_menu(0)
        self.click(self.at(self.shown("blockMenuLive")[0]))
        self.until(lambda: len(self.stills()) == 1, "both or none are pictures")
        self.settle()
        self.assertFalse(self.menu.property("visible"))
        self.assertEqual(self.live("elma armut"), ["elma armut"])
        self.assertEqual([self.face.stillOf("2", i)["wanted"] for i in (1, 3)], [False, True])
        self.push(row(1, "Salih", "merhaba"), self.turn(), row(4, text="yeni"))
        self.assertEqual((len(self.stills()), self.live("elma armut")), (1, ["elma armut"]))   # a new row does not undo it
        self.open_menu(0)
        self.assertEqual(self.shown("blockMenuLive"), [])
        self.assertEqual(len(self.shown("blockMenuExport")), 1)

    def test_another_table_at_the_place_of_a_live_one_is_a_picture(self):
        self.asked()
        self.face.showLive("2", 1)
        self.until(lambda: self.live("elma armut") == ["elma armut"], "not live")
        self.asked(2, self.rows[0], self.turn(self.TEXT.replace("elma armut", "kiraz")))
        self.assertEqual(self.live("kiraz"), [])

    def test_a_still_that_cannot_load_goes_back_to_live(self):
        self.made = []
        self.face.stillMade.connect(lambda *key: self.made.append(key))
        for url in ("itemgrabber:#gone", "image://nobody/1", (self.folder / "none.png").as_uri()):
            with self.subTest(url[:20]):
                self.push(self.rows[0])
                self.asked()
                self.made.clear()
                self.face._stills[("2", 1)]["url"] = url
                self.face.stillMade.emit("2", 1)
                self.until(lambda: not self.face.stillOf("2", 1)["wanted"], "still wanted")
                self.settle()
                self.assertEqual(self.made, [("2", 1), ("2", 1)])             # said once, not in a circle
                self.assertEqual((len(self.stills()), self.live("elma armut")), (1, ["elma armut"]))
                self.assertTrue(self.face.stillOf("2", 3)["wanted"])          # the chart keeps its picture
                self.open_menu(0)
                self.assertEqual(self.shown("blockMenuLive"), [])             # nothing to go back to
                self.shut(self.menu)
                said = [w for w in self.warnings if "QML QQuickImage" in w]   # Qt names the picture it cannot load
                self.assertTrue(said)
                self.warnings = [w for w in self.warnings if w not in said]

    def _unload(self, url, *blocks):
        for block in blocks:
            self.face._stills[("2", block)]["url"] = url
        for block in blocks:
            self.face.stillMade.emit("2", block)

    def _forget_load_messages(self):
        said = [w for w in self.warnings if "QML QQuickImage" in w]
        self.assertTrue(said)
        self.warnings = [w for w in self.warnings if w not in said]

    def test_two_stills_that_cannot_load_at_once_both_go_back_to_live(self):
        self.asked()
        self._unload("itemgrabber:#gone", 1, 3)
        self.until(lambda: not any(self.face.stillOf("2", b)["wanted"] for b in (1, 3)), "one still wanted")
        self.settle()
        self.assertEqual(self.stills(), [])
        self._forget_load_messages()

    def test_neg_a_lost_still_does_not_hold_the_next_table_live(self):
        self.asked()
        self._unload("itemgrabber:#gone", 1)
        self.push(self.rows[0], self.turn(self.TEXT.replace("elma armut", "kiraz")))      # before the image tells
        self.settle()
        self.assertTrue(self.face.stillOf("2", 1)["wanted"])
        self.until(lambda: len(self.stills()) == 2, "no picture of the new table")
        self._forget_load_messages()

    def test_the_menu_of_a_picture(self):
        self.asked()
        names = ("blockMenuCopy", "blockMenuExport", "blockMenuPng", "blockMenuJpg", "blockMenuLive")
        for mode, wanted in (("local", [names[0], *names[2:]]), ("remote", [names[0], names[4]])):
            for which in (0, 1):
                with self.subTest(mode=mode, which=which):
                    self.face.setConnection(mode, "" if mode == "local" else "10.0.0.5")
                    self.open_menu(which)
                    entries = [self.shown(n)[0] for n in names if self.shown(n)]
                    self.assertEqual([e.objectName() for e in entries], wanted)
                    tops = [e.y() for e in entries]
                    self.assertEqual(tops, [TOKENS["space_6"] + i * entries[0].height() for i in range(len(entries))])   # no gap, no overlap
                    self.assertEqual(self.menu.property("height"), entries[0].height() * len(entries) + 2 * TOKENS["space_6"])
                    entries[0].forceActiveFocus()
                    for entry in entries[1:]:
                        self.key(Qt.Key_Down)
                        self.assertTrue(entry.hasActiveFocus(), entry.objectName())
                    for entry in reversed(entries[:-1]):
                        self.key(Qt.Key_Up)
                        self.assertTrue(entry.hasActiveFocus(), entry.objectName())
                    self.shut(self.menu)

    def copy_from_menu(self, which, change=None):
        """Press "Kopyala" of one block (change runs while the menu is open): the clipboard calls and the label after."""
        board = mock.Mock()
        self.win.setProperty("notice", "")
        with mock.patch.object(QGuiApplication, "clipboard", return_value=board):
            self.open_menu(which)
            if change:
                change()
            entry = self.shown("blockMenuCopy")[0]
            self.click(self.at(entry))
            label = entry.property("text")
        return board.method_calls, label

    def test_neg_a_still_that_is_not_drawn_copies_nothing(self):
        self.asked()
        stills = self.face._stills

        def no_image():
            stills[("2", 1)]["shot"] = mock.Mock(image=lambda: QImage())

        def too_large():
            stills[("2", 1)]["shot"] = mock.Mock(image=lambda: QImage(self.face.PICTURE_SIDE + 1, 1, QImage.Format.Format_RGB32))

        def row_gone():                                                       # the window has not heard it yet
            self.face._cache = {}

        whole, cache = dict(stills[("2", 1)]), self.face._cache
        for name, change in (("no image", no_image), ("too large", too_large), ("row gone", row_gone),
                             ("never drawn", stills.clear)):
            with self.subTest(name):
                calls, label = self.copy_from_menu(0, change)
                self.assertEqual((calls, label, self.copied), ([], "Kopyala", []))
                self.assertEqual(self.win.property("notice"), "")
                self.shut(self.menu)
                self.face._cache, stills[("2", 1)] = cache, dict(whole)
        with mock.patch.object(QGuiApplication, "clipboard") as board:        # asked without the menu
            for key in (("2", 0), ("2", 9), ("1", 1), ("", -1)):
                self.assertIs(shell.copy_still(self.face, *key), False, key)
        board.assert_not_called()

    def test_the_still_is_copied_as_a_picture(self):
        self.asked()
        for mode in ("local", "remote"):
            self.face.setConnection(mode, "" if mode == "local" else "10.0.0.5")
            for which, index in ((0, 1), (1, 3)):
                with self.subTest(mode=mode, index=index):
                    calls, label = self.copy_from_menu(which)
                    self.assertEqual([c[0] for c in calls], ["setImage"])     # one picture; no text, nothing read
                    image, = calls[0].args
                    self.assertEqual(image, self.face._stills[("2", index)]["shot"].image())
                    self.assertGreater(image.width(), 100)
                    self.assertEqual((label, self.win.property("notice")), ("Kopyalandı", shell.COPY_NOTICE))
                    self.click(self.at(self.shown("blockMenuCopy")[0]))       # the second press closes, as with text
                    self.until(lambda: not self.menu.property("visible"), "the menu stays")
        self.assertEqual((self.copied, self.ready, list(self.folder.iterdir())), ([], [], []))
        self.assertEqual(len(self.stills()), 2)

    def test_the_live_table_is_copied_as_text(self):
        self.asked()
        self.face.showLive("2", 1)
        self.until(lambda: self.live("elma armut") == ["elma armut"], "not live")
        self.settle()
        calls, label = self.copy_from_menu(0)
        self.assertEqual(calls, [mock.call.setText(TABLE_TSV)])
        self.assertEqual((self.copied, label), ([TABLE_TSV], "Kopyalandı"))
        self.assertEqual(self.win.property("notice"), shell.COPY_NOTICE)

    def test_a_picture_that_is_gone_takes_no_height(self):
        self.asked()
        still = self.stills()[0]
        self.assertGreater(still.height(), 0)
        still.setProperty("source", "")
        self.assertEqual(still.height(), 0)

    def test_a_still_without_a_block_says_nothing(self):
        self.asked()
        for still in self.stills():
            for nothing in (None, QJSValue(QJSValue.SpecialValue.NullValue)):   # undefined and null: a row that goes
                self.assertTrue(still.parentItem().setProperty("block", nothing))
        self.settle()
        self.assertEqual([w for w in self.warnings if QML_WARNING.search(w)], [])

    def test_download_of_a_picture(self):
        self.asked()
        self.open_menu(0)
        self.click(self.at(self.shown("blockMenuJpg")[0]))
        self.wait_dialog()
        self.assertEqual(self.ready, [("tablo.jpg", "jpg")])
        self.assertFalse(QImage(str(self.answer("a.jpg"))).isNull())
        self.assertEqual(len(self.stills()), 2)

    def test_the_picture_follows_the_column_and_the_text(self):
        self.asked()
        old = {i: self.face.stillOf("2", i) for i in (1, 3)}
        self.push(row(1, "Salih", "merhaba"), self.turn(), row(4, text="yeni"))
        self.assertEqual({i: self.face.stillOf("2", i) for i in (1, 3)}, old)  # nothing changed: nothing is drawn again
        column = self.stills()[0]
        while column.objectName() != "answerBlocks":
            column = column.parentItem()
        width = 560
        column.setProperty("width", width)        # what the full view does to the column
        self.until(lambda: all(self.face.stillOf("2", i)["wide"] == width for i in (1, 3)), "not drawn for the new width")
        self.until(lambda: len(self.stills()) == 2)
        url = self.face.stillOf("2", 1)["url"]
        self.push(row(1, "Salih", "merhaba"), self.turn(text=self.TEXT.replace("elma", "nar")), row(4, text="yeni"))
        self.until(lambda: self.face.stillOf("2", 1)["url"] not in ("", url), "the old table is still shown")
        self.until(lambda: len(self.stills()) == 2)

    def test_a_wide_table_is_shown_whole(self):
        self.asked(1, self.rows[0], self.turn(text=WIDE))
        still, = self.stills()
        image = self.face._stills[("2", 0)]["shot"].image()
        self.edge_is_solid(image)
        self.assertGreater(image.width(), 2 * still.width() + 20)             # scaled down, not cut
        self.assertEqual(still.width(), self.face.stillOf("2", 0)["wide"])

    def test_a_menu_closes_when_the_block_changes_its_kind(self):
        self.asked()
        self.open_menu(0)
        self.face.showLive("2", 3)                                            # another block: this menu stays
        self.assertTrue(self.menu.property("visible"))
        self.face.showLive("2", 1)
        self.until(lambda: not self.menu.property("visible"), "the menu of a picture stands over a live table")

    def test_neg_the_menu_closes_when_its_still_is_gone(self):
        self.asked()
        self.open_menu(0)
        self.push(self.rows[0], self.turn(), row(4, text="yeni"))             # its picture is still there: this menu stays
        self.settle()
        self.assertTrue(self.menu.property("visible"))
        with mock.patch.object(type(self.face), "_still_shot"):               # no new picture, so no stillMade either
            self.push(self.rows[0], self.turn(text=self.TEXT.replace("elma", "nar")), row(4, text="yeni"))
            self.assertEqual(self.face.stillOf("2", 1)["url"], "")
            self.until(lambda: not self.menu.property("visible"), "the menu of a picture stands over a live table")

    def test_a_click_on_the_picture_opens_the_live_large_view(self):
        self.asked()
        self.open_view(0)
        self.assertEqual(self.live("elma armut"), ["elma armut"])
        self.assertEqual(len(self.stills()), 2)
