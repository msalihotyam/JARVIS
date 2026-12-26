"""BRAINPICK3B: the header's brain chip and its menu, driven by clicks and keys in a real Header.qml."""

import os
import unittest
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QObject, QPointF, Qt, QUrl  # noqa: E402
from PySide6.QtQuick import QQuickItem, QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis.face import port, view  # noqa: E402
from tests.test_face_ui_gc import own_views  # noqa: E402
from tests.test_face_view import APP, BrainScript, FallbackFace, brain_face  # noqa: E402

FULL_MENU = {name: ("low", "medium", "high", "xhigh", "max") for name in ("fable", "opus", "sonnet")} | {"haiku": ()}


class BrainChipQmlTest(unittest.TestCase):
    setUp = own_views

    def load(self, face, width=900, height=500):
        v, warnings = QQuickView(), []
        v.engine().warnings.connect(lambda found: warnings.extend(w.toString() for w in found))
        v.rootContext().setContextProperty("face", face)
        v.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        v.resize(width, height)
        v.setSource(QUrl.fromLocalFile(str(Path(view.__file__).parent / "qml" / "Header.qml")))
        self.assertEqual(v.status(), QQuickView.Status.Ready, warnings)
        self.addCleanup(lambda: face)  # the face outlives its view
        self.addCleanup(v.deleteLater)
        self.addCleanup(v.close)
        self.addCleanup(lambda: self.assertEqual(warnings, []))
        v.show()
        APP.processEvents()
        self.root = v.rootObject()
        return v

    def item(self, name):
        return self.root.findChild(QObject, name)

    def click(self, v, item):
        QTest.mouseClick(v, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint())
        APP.processEvents()

    def entries(self, v):
        """The menu's entries by family and effort word, as drawn (a Repeater's delegates are visual children only)."""
        found, todo = [], [v.contentItem()]
        while todo:
            item = todo.pop(0)
            todo.extend(item.childItems())
            if item.objectName() == "brainEntry":
                found.append(item)
        return found

    def names(self, v):
        return [e.property("text") for e in self.entries(v)]

    def opened(self, service, **size):
        v = self.load(brain_face(service), **size)
        self.click(v, self.item("brainChip"))
        self.assertTrue(self.item("brainMenu").property("visible"))
        return v

    def test_neg_refused_choice_leaves_chip_unchanged(self):
        service = BrainScript()
        service.answer = port.Refusal("save_failed")
        v = self.opened(service)
        self.click(v, self.entries(v)[0])
        self.assertEqual(service.sent, [{"name": "brain_choice", "family": "fable", "effort": "low"}])
        self.assertEqual(self.item("brainChip").property("text"), "Opus · Yüksek")
        self.assertTrue(self.item("brainMenu").property("visible"))  # the menu stays and says why
        self.assertEqual(self.item("brainNotice").property("text"), "Seçim kaydedilemedi")
        self.assertTrue(self.item("brainNotice").property("visible"))

    def test_neg_menu_hides_unsupported_effort(self):
        v = self.opened(BrainScript(menu={"opus": ("high", "turbo"), "gpt": ("high",), "haiku": ()}))
        self.assertEqual(self.names(v), ["Yüksek", "Varsayılan"])
        self.assertEqual([e.property("current") for e in self.entries(v)], [True, False])

    def test_neg_no_source_draws_no_chip(self):
        for face in (FallbackFace(), brain_face(BrainScript(), "remote", "192.168.1.20")):
            self.load(face)
            self.assertEqual((self.item("brainChip").property("visible"), self.item("brainChip").property("text")),
                             (False, ""))

    def test_neg_empty_menu_has_no_live_button(self):
        self.load(brain_face(BrainScript(menu={})))
        self.assertTrue(self.item("brainChip").property("visible"))
        self.assertFalse(self.item("brainChip").property("enabled"))

    def test_neg_lost_link_closes_the_menu(self):
        service = BrainScript()
        face = brain_face(service)
        v = self.load(face)
        self.click(v, self.item("brainChip"))
        self.assertTrue(self.item("brainMenu").property("visible"))
        service.link = "unreachable"
        face.refresh()
        APP.processEvents()
        self.assertFalse(self.item("brainMenu").property("visible"))
        self.assertFalse(self.item("brainChip").property("visible"))

    def test_chip_shows_saved_choice(self):
        for saved, text in ((("fable", "max"), "Fable · En yüksek"), (("sonnet", "low"), "Sonnet · Düşük"),
                            (("opus", "xhigh"), "Opus · Çok yüksek"), (("opus", "medium"), "Opus · Orta"),
                            (("haiku", ""), "Haiku")):
            with self.subTest(saved=saved):
                self.load(brain_face(BrainScript(saved)))
                self.assertTrue(self.item("brainChip").property("visible"))
                self.assertEqual(self.item("brainChip").property("text"), text)

    def test_accepted_choice_moves_the_chip_and_closes(self):
        v = self.opened(BrainScript())
        self.click(v, self.entries(v)[-1])
        self.assertEqual(self.item("brainChip").property("text"), "Haiku")
        self.assertFalse(self.item("brainMenu").property("visible"))

    def test_second_click_on_the_chip_closes(self):
        v = self.opened(BrainScript())
        self.click(v, self.item("brainChip"))
        self.assertFalse(self.item("brainMenu").property("visible"))

    def test_keys_open_choose_and_escape(self):
        service = BrainScript()
        v = self.load(brain_face(service))
        self.item("brainChip").forceActiveFocus()
        QTest.keyClick(v, Qt.Key.Key_Return)
        APP.processEvents()
        self.assertTrue(self.item("brainMenu").property("visible"))
        QTest.keyClick(v, Qt.Key.Key_Tab)
        QTest.keyClick(v, Qt.Key.Key_Return)
        APP.processEvents()
        self.assertEqual(service.sent, [{"name": "brain_choice", "family": "fable", "effort": "low"}])
        self.assertFalse(self.item("brainMenu").property("visible"))
        QTest.keyClick(v, Qt.Key.Key_Return)
        QTest.keyClick(v, Qt.Key.Key_Escape)
        APP.processEvents()
        self.assertFalse(self.item("brainMenu").property("visible"))

    def test_menu_stays_inside_a_small_window(self):
        v = self.opened(BrainScript(menu=FULL_MENU), width=420, height=300)
        scroll = self.item("brainScroll")
        self.assertIsInstance(scroll, QQuickItem)
        top = scroll.mapToScene(QPointF(0, 0))
        self.assertGreaterEqual(top.y(), 0)
        self.assertGreaterEqual(top.x(), 0)
        self.assertLessEqual(top.y() + scroll.height(), v.height())
        self.assertLessEqual(top.x() + scroll.width(), v.width())
        self.assertGreater(scroll.property("contentHeight"), scroll.height())
        self.assertEqual(len(self.entries(v)), 16)
        bar = next(c for c in scroll.childItems() if c.metaObject().className().startswith("ScrollBar")
                   or c.inherits("QQuickScrollBar"))
        for entry in self.entries(v):  # the bar never covers an entry
            self.assertLessEqual(entry.mapToScene(QPointF(entry.width(), 0)).x(), bar.mapToScene(QPointF(0, 0)).x())

    def test_chip_fits_the_row(self):
        for width in (420, 640, 900):
            with self.subTest(width=width):
                self.load(brain_face(BrainScript(("opus", "xhigh"))), width=width)
                chip, word = self.item("brainChip"), self.item("statusWord")
                self.assertGreater(chip.width(), 0)
                self.assertLessEqual(chip.x() + chip.width(), word.x() + self.root.property("rowRoom") + 0.5)


if __name__ == "__main__":
    unittest.main()
