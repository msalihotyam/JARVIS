"""PPQML1: the window's two file dialogs hand back the link the user picked, not the file behind it.
PK6QML1: the keyboard after the card, and "Evet" while its question still comes in.

Offscreen, a fake service and a memory store: no dialog is opened, no file is read, no network."""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from tests import test_wintray2 as T  # noqa: E402  first: it makes the QApplication; module aliases, no test runs twice

from PySide6.QtCore import QObject, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent, QQmlExpression, qmlContext  # noqa: E402
from PySide6.QtQuick import QQuickItem, QQuickWindow  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis.face import port, shell  # noqa: E402
from tests import test_face_motion_fw_qml as M  # noqa: E402
from tests import test_face_settings_qml as S  # noqa: E402
from tests.test_face_view import row, vm  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])
DONT_RESOLVE_SYMLINKS = 0x02  # QFileDialogOptions::DontResolveSymlinks, the value behind the QML name


class DialogLinkTests(unittest.TestCase):
    def setUp(self):
        self.engine = QQmlApplicationEngine()
        service = port.FakeService(views=(vm(row(1)),))
        self.win, self.face = shell.build(self.engine, service, lambda: 0.0, shell.MemoryStore(),
                                          [(0, 0, 1920, 1040)], 1.0, sample=True)

    def tearDown(self):
        self.win.setProperty("quitting", True)
        self.win.close()
        self.engine.deleteLater()

    def test_both_dialogs_do_not_resolve_symlinks(self):
        # the export and attach checks refuse a link by its own path: a resolved path would hide it from them
        for name in ("exportDialog", "attachFileDialog"):
            with self.subTest(dialog=name):
                dialog = self.win.findChild(QObject, name)
                # read in QML: PySide has no converter for this flags type
                expr = QQmlExpression(qmlContext(dialog), dialog, "Number(options)")
                value, _undefined = expr.evaluate()
                self.assertFalse(expr.hasError(), expr.error().toString())
                self.assertEqual(value, DONT_RESOLVE_SYMLINKS)


@T.needs_widgets
class CardKeyboardTests(S._Window):
    """Row 13: a card that goes gives the keyboard to the item that had it, if that one can still take it."""
    __test__ = True

    def card(self, shown):
        object.__setattr__(self.service.now, "holo",
                           {"kind": "text", "title": "rapor.md", "text": "bir"} if shown else None)
        self.settle()
        self.assertTrue(S.shell2.wait_until(lambda: self.item("holoRoot").property("shown") is shown,
                                            S.shell2.CHECK_FLOOR_MS))
        self.settle()

    def held_before(self):
        """An item of the window that has the keyboard, then the card over it with the keyboard."""
        self.own()
        self.win.requestActivate()
        part = QQmlComponent(self.engine)
        part.setData(b'import QtQuick\nItem { objectName: "before"; width: 9; height: 9 }', QUrl())
        item = part.create()
        self.assertIsNotNone(item, part.errorString())
        self.before = item                           # its owner here; the window goes first
        item.setParentItem(self.win.contentItem())
        item.forceActiveFocus()
        self.assertEqual("before", self.focus())
        self.card(True)
        self.item("holoClose").forceActiveFocus()
        self.assertEqual("holoClose", self.focus())
        return item

    def test_neg_a_hidden_or_disabled_item_gets_no_focus(self):
        for name in ("visible", "enabled"):
            with self.subTest(name):
                item = self.held_before()
                item.setProperty(name, False)
                self.card(False)
                self.assertTrue(self.field().hasActiveFocus(), self.focus())

    def test_neg_a_gone_item_leaves_the_keyboard_to_the_composer(self):
        item = self.held_before()
        item.setParentItem(None)
        item.deleteLater()
        S.QCoreApplication.sendPostedEvents(item, S.QEvent.Type.DeferredDelete)
        self.card(False)
        self.assertTrue(self.field().hasActiveFocus(), self.focus())

    def test_neg_an_item_out_of_the_window_leaves_the_keyboard_to_the_composer(self):
        other = QQuickWindow()
        self.addCleanup(other.deleteLater)
        other.show()
        for name, place in (("no window", QQuickItem()), ("other window", other.contentItem())):
            with self.subTest(name):
                item = self.held_before()
                item.setParentItem(place)
                self.assertTrue(item.isVisible() and item.isEnabled())     # only the window tells
                self.card(False)
                self.assertTrue(self.field().hasActiveFocus(), self.focus())
                item.setParentItem(None)

    def test_the_item_from_before_gets_the_keyboard_back(self):
        self.held_before()
        self.card(False)
        self.assertEqual("before", self.focus())


class OpeningQuestionTests(M._Question):
    """Row 15: "Evet" answers a question that stands there, not one that is still coming in."""

    def test_neg_yes_in_the_opening_phase_does_nothing(self):
        for way in ("click", "mouse", "key"):
            with self.subTest(way):
                self.open_half()
                self.assertFalse(self.popup.property("opened"))
                if way == "click":
                    self.yes.click()
                elif way == "mouse":
                    at = self.yes.mapToScene(S.QPointF(self.yes.width() / 2, self.yes.height() / 2)).toPoint()
                    QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
                else:
                    self.yes.forceActiveFocus()
                    QTest.keyClick(self.win, Qt.Key.Key_Return)
                self.assertEqual(0, self.said.count())
                self.popup.close()
                self.gone()

    def test_yes_answers_once_when_the_question_stands(self):
        for moves in (True, False):
            with self.subTest(moves=moves):
                self.moving(moves)
                before = self.said.count()
                self.ask()
                self.assertTrue(M.wait_until(lambda: self.popup.property("opened"), M.WAIT_MS))
                self.yes.click()
                self.assertEqual(before + 1, self.said.count())
                self.gone()


if __name__ == "__main__":
    unittest.main()
