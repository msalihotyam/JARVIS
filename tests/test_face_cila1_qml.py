"""FACECILA1: frame 4 Tam - one top row (F36), one reading axis (F37), pane tabs (F38), two-line hint (F40)."""
from __future__ import annotations

import unittest
from pathlib import Path

from PySide6.QtCore import QPointF
from PySide6.QtGui import QFont
from tests import qml_contract
from tests.helpers import CHECK_FLOOR_MS, wait_until
from tests import test_face_full_layout as full  # module alias: its TestCase is not collected twice

QML = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
FILES = ("FaceWindow.qml", "Header.qml", "TopicRail.qml", "RightPane.qml", "ReadingView.qml")
KNOWN = {("ACCESS", "import QtQuick.Templates")}  # pre-existing in ReadingView.qml, not this slice's
CANVAS = ((1920, 1080), (1920, 1200))          # the FACESHOTSET1 window sizes
NARROW = (1280, 800)                            # the narrowest full-screen size of the layout tests
LONG = "Konu " * 200_000                        # a 1 MB title


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


class Cila1Tests(unittest.TestCase):
    setUp = full.FullLayoutTests.setUp
    tearDown = full.FullLayoutTests.tearDown
    _message = full.FullLayoutTests._message
    open = full.FullLayoutTests.open

    def find(self, win, name):
        item = next((it for it in walk(win.contentItem()) if it.objectName() == name), None)
        self.assertIsNotNone(item, name)
        return item

    @staticmethod
    def left(item) -> float:
        return item.mapToScene(QPointF(0, 0)).x()

    @staticmethod
    def top(item) -> float:
        return item.mapToScene(QPointF(0, 0)).y()

    def right(self, item) -> float:
        return self.left(item) + item.width()

    def axis(self, win, width: float) -> None:
        view = self.find(win, "readingView")
        composer = self.find(win, "footer").childItems()[0]
        wait_until(lambda: (view.property("column"), composer.width()) == (width, width), CHECK_FLOOR_MS)
        self.assertEqual((width, width), (view.property("column"), composer.width()))
        # every turn sits at x = (row.width - column) / 2, so the column shares the view's centre
        self.assertAlmostEqual(self.left(view) + view.width() / 2, self.left(composer) + width / 2, delta=1)

    def row_fits(self, win) -> None:
        header, label = self.find(win, "header"), self.find(win, "focusLabel")
        self.assertLessEqual(label.width(), header.property("labelRoom"))
        if label.width() > 0:  # a Row never places a zero-width item, so its x would be stale
            self.assertLess(self.right(label), self.left(self.find(win, "statusDot")))
        self.assertGreaterEqual(self.left(self.find(win, "statusDot")), self.left(header))
        self.assertLessEqual(self.right(self.find(win, "statusWord")), self.left(self.find(win, "fullButton")))
        self.assertGreaterEqual(self.left(self.find(win, "fullButton")), self.left(header))
        self.assertLessEqual(self.right(self.find(win, "shrinkButton")), self.right(header))

    def hint_fits(self, win) -> None:
        hint = self.find(win, "paneHint")
        self.assertEqual(2, hint.property("lineCount"))
        self.assertLessEqual(2 * 20, hint.height())
        self.assertGreaterEqual(self.left(hint), self.right(self.find(win, "paneTabs")))

    def test_one_top_row_at_canvas_sizes(self) -> None:                                   # acc 1, acc 3
        for size in CANVAS:
            with self.subTest(size=size):
                win, _face = self.open(*size, True)
                header, footer = self.find(win, "header"), self.find(win, "footer")
                self.assertEqual((0.0, 68.0), (self.top(header), header.height()))
                self.assertEqual((self.left(footer), footer.width()), (self.left(header), header.width()))
                for name in ("railSlot", "paneSlot"):
                    self.assertEqual(0.0, self.top(self.find(win, name)), name)
                self.assertLessEqual(self.right(header), self.left(self.find(win, "paneSlot")))
                self.assertFalse(self.find(win, "headerMark").isVisible())
                self.assertGreaterEqual(self.top(self.find(win, "readingView")), 68.0)
                for name in ("focusLabel", "statusWord"):
                    self.assertFalse(self.find(win, name).property("truncated"), name)
                self.row_fits(win)
                self.hint_fits(win)

    def test_reading_column_and_composer_share_one_axis(self) -> None:                    # acc 2 (F37)
        win, _face = self.open(1920, 1080, True)
        self.axis(win, 736.0)
        self.assertTrue(win.go("reader"))
        self.axis(win, 720.0)  # ASTRAFIX5: the 768 reader card clamps the 736 column
        win, _face = self.open(*NARROW, True)
        self.axis(win, 661.0)

    def test_one_megabyte_title_elides_inside_the_row(self) -> None:                      # negative 1
        for size in (CANVAS[0], NARROW):
            with self.subTest(size=size):
                win, _face = self.open(*size, True)
                label = self.find(win, "focusLabel")
                label.setProperty("text", LONG)
                wait_until(lambda: label.property("truncated"), CHECK_FLOOR_MS)
                self.assertTrue(label.property("truncated"))
                self.row_fits(win)

    def test_narrowest_full_width_nothing_overflows(self) -> None:                        # negative 2
        win, _face = self.open(*NARROW, True)
        footer, composer = self.find(win, "footer"), self.find(win, "footer").childItems()[0]
        self.row_fits(win)
        self.hint_fits(win)
        self.assertGreaterEqual(self.left(composer), self.left(footer))
        self.assertLessEqual(self.right(composer), self.right(footer))
        self.assertFalse(self.find(win, "statusWord").property("truncated"))

    def test_pane_tabs_medium_weight_and_gap(self) -> None:                                # F38
        win, _face = self.open(1920, 1080, True)
        self.assertEqual(4, self.find(win, "paneTabs").property("spacing"))
        self.assertEqual(QFont.DemiBold, self.find(win, "paneTabKalanlarLabel").property("font").weight())
        self.assertEqual(QFont.Medium, self.find(win, "paneTabKonveyorLabel").property("font").weight())

    def test_frame_gaps_full_and_reader(self) -> None:                                     # F36 frame 4 spacing
        win, _face = self.open(1920, 1080, True)
        self.assertEqual((22, 20), (win.property("barBottom"), self.find(win, "readingList").property("topMargin")))
        self.assertTrue(win.go("reader"))
        wait_until(lambda: (win.property("barBottom"), self.find(win, "readingList").property("topMargin")) == (20, 16),
                   CHECK_FLOOR_MS)
        self.assertEqual((20, 16), (win.property("barBottom"), self.find(win, "readingList").property("topMargin")))

    def test_static_contract(self) -> None:
        for name in FILES:
            with self.subTest(file=name):
                path = QML / name
                found = {(f.rule, f.detail) for f in qml_contract.check_file(path)}
                self.assertEqual(set(), found - KNOWN)
                text = path.read_text(encoding="utf-8")
                for banned in ("console.log", "Timer", "onPressAndHold", "Qt.openUrlExternally", "XMLHttpRequest"):
                    self.assertNotIn(banned, text)


if __name__ == "__main__":
    unittest.main()
