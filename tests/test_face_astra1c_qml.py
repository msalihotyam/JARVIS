"""ASTRA1C full-screen layout and keyboard focus, using the offscreen sample shell."""
from __future__ import annotations

import unittest

from PySide6.QtCore import QCoreApplication, QObject, QPoint, QPointF, Qt
from PySide6.QtTest import QTest

from jarvis.face import shell
from tests import test_face_cila1_qml as layout
from tests import test_face_full_layout as full


class AstraShellTests(unittest.TestCase):
    setUp = full.FullLayoutTests.setUp
    tearDown = full.FullLayoutTests.tearDown
    _message = full.FullLayoutTests._message
    open = full.FullLayoutTests.open
    find = layout.Cila1Tests.find

    def resize_full(self, win, width):
        win.setProperty("rects", shell.rects([(0, 0, width, 900)], 1.0, None))
        win.snap()
        QCoreApplication.processEvents()
        self.assertEqual(width, win.width())

    def button(self, win, left):
        name = "Konuları aç" if left else "İçerik bölmesini aç"
        button, = [item for item in layout.walk(self.find(win, "header"))
                   if item.inherits("QQuickAbstractButton") and item.property("text") == name]
        self.assertGreaterEqual(min(button.width(), button.height()), 44)
        return button

    def test_columns_header_and_reading_axis(self):
        win, _ = self.open(1920, 900, True)
        # Width, inline rail and pane (zero means closed drawer), top row, reading width.
        for width, left, right, height, column in (
            (1920, 300, 384, 68, 736),
            (1500, 264, 345, 68, 736),
            (1300, 229, 300, 68, 675),
            (1217, 220, 300, 68, 607),
            (1216, 204, 284, 68, 672),
            (1100, 204, 284, 68, 556),
            (1056, 204, 284, 68, 512),
            (1055, 180, 252, 68, 575),
            (1000, 180, 252, 68, 520),
            (960, 180, 252, 68, 480),
            (959, 204, 0, 68, 699),
            (900, 204, 0, 68, 640),
            (890, 204, 0, 68, 630),
            (889, 204, 0, 62, 629),
            (801, 204, 0, 62, 541),
            (800, 0, 0, 62, 736),
            (700, 0, 0, 62, 644),
            (641, 0, 0, 62, 585),
            (640, 0, 0, 52, 584),
        ):
            with self.subTest(width=width):
                self.resize_full(win, width)
                header = self.find(win, "header")
                self.assertEqual((left, width - left - right, height),
                                 (header.x(), header.width(), header.height()))
                for side, span, is_left in (("rail", left, True), ("pane", right, False)):
                    slot = win.findChild(QObject, side + "Slot")
                    self.assertEqual(bool(span), slot.property("active"))
                    self.assertEqual(not span, self.button(win, is_left).isVisible())
                    if span:
                        self.assertEqual(span, slot.width())
                        self.assertEqual(0 if is_left else width - span, slot.x())
                        cell = self.find(win, side + "Header")
                        self.assertEqual((0, height), (cell.mapToScene(QPointF()).y(), cell.height()))
                footer = self.find(win, "footer")
                self.assertEqual((left, header.width()), (footer.x(), footer.width()))
                self.assertEqual(column, self.find(win, "readingView").property("column"))
                self.assertEqual(column, footer.childItems()[0].width())
                self.assertLessEqual(column, 736)

    def test_drawers_escape_and_outside_click_restore_the_opener(self):
        win, _ = self.open(900, 900, True)
        for width, left, span in ((900, False, 336), (700, True, 272), (700, False, 336),
                                  (310, True, 262), (310, False, 262)):
            with self.subTest(width=width, left=left):
                self.resize_full(win, width)
                opener = self.button(win, left)
                tag = self.find(win, "sampleTag")
                self.assertLessEqual(tag.mapToScene(QPointF(tag.width(), 0)).x(),
                                     self.button(win, False).mapToScene(QPointF()).x())
                slot = win.findChild(QObject, "railSlot" if left else "paneSlot")
                footer = self.find(win, "footer")
                before = footer.x(), footer.width()
                for escape in (True, False):
                    self.assertFalse(slot.property("active"))
                    point = opener.mapToScene(QPointF(opener.width() / 2, opener.height() / 2))
                    QTest.mouseClick(win, Qt.LeftButton, Qt.NoModifier, point.toPoint())
                    QCoreApplication.processEvents()
                    self.assertTrue(slot.property("active"))
                    self.assertTrue(slot.isVisible())
                    self.assertFalse(opener.hasActiveFocus())
                    self.assertEqual(span, slot.width())
                    self.assertEqual(0 if left else width - span, slot.mapToScene(QPointF()).x())
                    self.assertEqual(before, (footer.x(), footer.width()))
                    if escape:
                        QTest.keyClick(win, Qt.Key_Escape)
                    else:
                        QTest.mouseClick(win, Qt.LeftButton, Qt.NoModifier, QPoint(width - 1 if left else 1, 450))
                    QCoreApplication.processEvents()
                    self.assertFalse(slot.property("active"))
                    self.assertTrue(opener.hasActiveFocus())
                    self.assertEqual("full", win.property("shellState"))

    def test_full_surfaces_and_table_keep_the_work_column(self):
        win, face = self.open(960, 900, True)
        tokens = win.property("t")
        for name, key in (("panel", "canvas"), ("topicRail", "side"), ("rightPane", "side")):
            color = self.find(win, name).property("color")
            self.assertEqual(tokens["color_" + key].lower(), color.name())
        face.put(remaining={"rows": [{"part": "A", "work": "B", "status": "C"}]})
        QCoreApplication.processEvents()
        table = self.find(win, "remainingTab")
        self.assertGreater(table.property("workWidth"), 0)
        self.assertGreater(table.height(), 0)

    def test_open_drawer_does_not_survive_switch_to_reader(self):
        win, _ = self.open(700, 900, True)
        button = self.button(win, True)
        button.forceActiveFocus()
        QTest.keyClick(win, Qt.Key_Space)
        QCoreApplication.processEvents()
        self.assertTrue(win.findChild(QObject, "railSlot").property("active"))
        self.assertTrue(win.go("reader"))
        QCoreApplication.processEvents()
        self.assertFalse(button.isVisible())
        self.assertTrue(win.go("full"))
        QCoreApplication.processEvents()
        self.assertFalse(win.findChild(QObject, "railSlot").property("active"))
