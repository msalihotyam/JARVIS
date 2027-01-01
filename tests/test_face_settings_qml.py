"""SETTINGS1: the settings page of the tray's "Ayarlar" and the pairing screen of a PC that is not paired.

The real FaceWindow.qml over fake services, offscreen; pictures, codes and addresses are test data.
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import test_wintray2 as T  # first: it makes the QApplication; module aliases, no test runs twice

from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt, QThreadPool, SIGNAL
from PySide6.QtGui import QAccessible, QKeyEvent, QWindow
from PySide6.QtQml import QQmlExpression, qmlContext
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QSystemTrayIcon

from jarvis import run_registry
from jarvis.face import service_config, shell, view
from tests import test_e3_view as E
from tests import test_face_shell2 as shell2
from tests.loose_wrappers import class_name, has_property

DOOR = ("100.64.0.7", 48117)
CODE, SHOWN = "12345678", "1234 5678"
FORM = (("address", DOOR[0]), ("port", "48117"), ("code", CODE), ("name", "Dizüstü"))
RESTART = "Eşleşti. Ekran görüntüsü için JARVIS'i yeniden başlat."
BUTTONS = {"fullButton", "shrinkButton", "closeButton", "cardDrag"}


class Service(E.Service):
    """The window's service: it issues a code and it pairs, as the real ones answer."""

    def __init__(self, alert=None, answer="dev-1", gate=None):
        super().__init__(E.model(alert))
        self.answer, self.gate, self.closed = answer, gate, 0

    def send(self, d):
        if d.get("name") == "pair_code":
            self.sent.append(dict(d))
            return {"code": CODE, "expires_in": 120}
        return super().send(d)

    def pair(self, address, number, code, name):
        if self.gate is not None:
            self.gate.wait(10)
        return self.answer

    def close(self):
        self.closed += 1

    def codes(self):
        return [d for d in self.sent if d["name"] == "pair_code"]


def _own(*names):
    """The helpers of the window class; None where it is the run-alone stub (another module made the app first)."""
    return [getattr(E.WindowTests, name, None) for name in names]


class _Window(unittest.TestCase):
    """Helpers over the window of test_e3_view; the classes below open it in each setup."""
    __test__ = False
    go, at, click = _own("go", "at", "click")
    find, composer = shell2.ShellTests.find, shell2.ShellTests.composer
    visible_controls = shell2.ShellTests.visible_controls
    setUp, shut = _own("setUp", "shut")
    settle, armed, stand, press = _own("settle", "armed", "stand", "press")
    _message, _close, tearDown = shell2.ShellTests._message, shell2.ShellTests._close, shell2.ShellTests.tearDown

    def item(self, name):
        """One item by name; what a list of sections draws is only a visual child."""
        found = [i for i in shell2.walk(self.win.contentItem()) if i.objectName() == name]
        self.assertTrue(found, name)
        return found[0]

    def open(self, *setup):
        E.WindowTests.open(self, *setup)
        self.face._now = lambda: 1.0  # it stands still; a code needs a time after zero

    def own(self, service=None, mode="remote", address=view.LOCAL_ADDRESS, door=DOOR):
        """The window of the PC that runs the service."""
        self.service = service or Service()
        self.open(self.service, mode, address)
        self.face.setDoorReader(lambda: door)

    def ask(self):
        """What the tray item sets."""
        self.win.setProperty("settingsAsk", True)
        self.settle()

    def page(self):
        return self.win.property("settingsOpen") and self.item("settingsPage").isVisible()

    def talk(self):
        (reader,) = [i for i in shell2.walk(self.win.contentItem())
                     if class_name(i).startswith("ReadingView")]
        return reader.isVisible()

    def text(self, name):
        return self.item(name).property("text")

    def show_code(self):
        self.click("settingsShowCode")
        self.settle()
        self.assertTrue(self.face.pairCode["visible"])

    def field(self):
        return self.find(self.composer(), {"QQuickTextArea", "QQuickTextEdit", "QQuickTextField"})

    def escape(self):
        self.win.requestActivate()
        QTest.keyClick(self.win, Qt.Key.Key_Escape)
        self.settle()

    def submit(self):
        for key, value in FORM:
            self.face.pairEdit(key, value)
        self.face.pairSubmit()

    def key(self, key=Qt.Key.Key_Return, repeat=False):
        """One key press to what has the keyboard; a held key sends presses marked as repeated."""
        self.win.requestActivate()
        if repeat:
            QCoreApplication.sendEvent(self.win, QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier,
                                                           "\r", True, 1))
        else:
            QTest.keyClick(self.win, key)

    def leave(self):
        """Another window becomes the active one."""
        other = QWindow()
        self.addCleanup(other.deleteLater)
        other.show()
        other.requestActivate()
        self.settle()
        self.assertIsNone(self.win.activeFocusItem())

    def back(self):
        self.win.requestActivate()
        self.settle()
        self.assertTrue(self.win.isActive())

    def run_out(self):
        self.face._now = lambda: 100_000.0
        self.face._tick_code()
        self.settle()
        self.assertFalse(self.face.pairCode["visible"])
        self.face._now = lambda: 1.0

    def focus(self):
        at = self.win.activeFocusItem()
        return at.objectName() if at is not None else ""

    def strip(self):
        """The line over the open talk; it has no object name, so it is found by its note and its Kapat."""
        (strip,) = [i for i in shell2.walk(self.win.contentItem()) if has_property(i, "note")
                    and any(c.property("text") == "Kapat" for c in i.childItems())]
        return strip

    def strip_close(self):
        (button,) = [i for i in self.strip().childItems() if i.property("text") == "Kapat"]
        return button

    def dismiss(self):
        """A mouse click on Kapat beside the restart sentence."""
        button = self.strip_close()
        self.assertTrue(self.on_screen(button))
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint())
        self.settle()

    def on_screen(self, item):
        """The item is drawn: it and all above it are visible and not see-through, it has a size, inside the window."""
        if not item.isVisible() or item.width() <= 0 or item.height() <= 0:
            return False
        at, spot = item, item.mapToItem(self.win.contentItem(), 0, 0)
        while at is not None:
            if not at.isVisible() or at.opacity() <= 0:
                return False
            at = at.parentItem()
        return 0 <= spot.x() < self.win.width() and 0 <= spot.y() < self.win.height()

    def said(self):
        """The restart sentence as the user can read it: "" when it is not on the screen."""
        lines = [i for i in shell2.walk(self.strip()) if i.objectName() == "noticeText"]
        self.assertEqual(1, len(lines))
        return lines[0].property("text") if self.on_screen(self.strip()) and lines[0].isVisible() \
            and lines[0].height() > 0 else ""

    def drain(self):
        self.assertTrue(QThreadPool.globalInstance().waitForDone(10_000))
        T.APP.processEvents()


@T.needs_widgets
class SettingsPageTests(_Window):
    __test__ = True

    def test_neg_a_remote_window_offers_no_code(self):
        self.own(address="192.168.1.20")
        self.ask()
        self.assertTrue(self.page())
        self.assertFalse(self.item("settingsShowCode").isVisible())
        self.assertFalse(self.item("settingsAddress").isVisible())
        self.assertEqual("Eşleştirme kodunu, JARVIS'in çalıştığı bilgisayardaki Ayarlar gösterir.",
                         self.text("settingsSentence"))
        self.face.pairCodeRequest()  # not even past the page
        self.assertEqual([], self.service.codes())
        self.assertFalse(self.face.pairCode["visible"])

    def ways(self):
        def hide():
            self.win.hide()
            T.APP.processEvents()
        return {"Kapat": lambda: self.click("settingsClose"), "Esc": self.escape, "Ayarlar": self.ask,
                "ring": lambda: self.go("ring"), "hidden": hide}

    def test_neg_a_key_on_the_closed_page_asks_for_no_code(self):
        """CDX-SETTINGS1 F1: the focused button, the page closed, then real Return, Enter and Space."""
        for name, leave in self.ways().items():
            with self.subTest(way=name):
                self.own()
                self.ask()
                button = self.item("settingsShowCode")
                self.win.requestActivate()
                button.forceActiveFocus()
                self.assertTrue(button.hasActiveFocus())
                leave()
                self.assertFalse(self.win.property("settingsOpen"))
                self.assertFalse(button.hasActiveFocus())
                if name in ("Kapat", "Esc", "Ayarlar"):
                    self.assertTrue(self.field().hasActiveFocus())  # the keyboard is the bar's again
                for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                    QTest.keyClick(self.win, key)
                    T.APP.processEvents() if name == "hidden" else self.settle()  # a hidden window draws no frame
                self.assertEqual([], self.service.codes())
                self.assertFalse(self.face.pairCode["visible"])
                self.assertFalse(self.face._code_timer.isActive())

    def test_neg_the_view_refuses_a_closed_page(self):
        """F1, past the QML: a late signal or a script on a closed page sends and reads nothing."""
        reader = mock.Mock(return_value=DOOR)
        self.own()
        self.face.setDoorReader(reader)
        for closed in (False, True):  # never opened, then opened and closed
            if closed:
                self.ask()
                self.show_code()
                self.ask()
                self.service.sent.clear()
                reader.reset_mock()
            self.assertFalse(self.win.property("settingsOpen"))
            self.face.pairCodeRequest()
            self.face.settingsRead()
            self.assertEqual([], self.service.codes())
            reader.assert_not_called()
            self.assertFalse(self.face.pairCode["visible"])
            self.assertFalse(self.face._code_timer.isActive())

    def test_neg_a_button_of_the_closed_page_does_nothing(self):
        """F1, the QML's own check: a key event handed straight to a button of the closed page."""
        self.own()
        self.ask()
        asked = QSignalSpy(self.item("settingsPage"), SIGNAL("closeAsked()"))
        button = self.item("settingsClose")

        def key():
            for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
                QCoreApplication.sendEvent(button, QKeyEvent(kind, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
            self.settle()
        key()
        self.assertEqual(1, asked.count())  # the open page hears it
        self.assertFalse(self.win.property("settingsOpen"))
        key()
        self.assertEqual(1, asked.count())

    def test_neg_more_presses_ask_for_no_second_code(self):
        """CDX-SETTINGS1FIX F2: the hidden button kept the keyboard; each further press voided the shown code."""
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            for between in (self.settle, lambda: None):
                with self.subTest(key=key, settled=between == self.settle):
                    self.own()
                    self.ask()
                    self.win.requestActivate()
                    self.item("settingsShowCode").forceActiveFocus()
                    for _ in range(3):
                        self.key(key)
                        between()
                    self.settle()
                    self.assertEqual(1, len(self.service.codes()))
                    self.assertEqual(SHOWN, self.text("pairCodeText"))
                    self.assertTrue(self.on_screen(self.item("pairCodeText")))
                    self.assertEqual("pairCodeCard", self.focus())

    def test_neg_a_held_key_asks_for_nothing(self):
        self.own()
        self.ask()
        self.win.requestActivate()
        for name in ("settingsShowCode", "settingsClose"):
            self.item(name).forceActiveFocus()
            for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                self.key(key, repeat=True)
            self.settle()
            self.assertEqual([], self.service.codes())
            self.assertTrue(self.page())

    def test_neg_an_action_that_is_hidden_or_off_does_nothing(self):
        self.own()
        self.ask()
        button = self.item("settingsShowCode")
        for off in ("visible", "enabled"):
            button.setProperty(off, False)
            QQmlExpression(qmlContext(button), button, "ask()").evaluate()
            button.setProperty(off, True)
        self.assertEqual([], self.service.codes())
        QQmlExpression(qmlContext(button), button, "ask()").evaluate()
        self.assertEqual(1, len(self.service.codes()))

    def test_the_keyboard_goes_to_the_card_and_comes_back(self):
        self.own()
        self.ask()
        self.win.requestActivate()
        self.item("settingsShowCode").forceActiveFocus()
        self.key()
        self.settle()
        self.assertEqual("pairCodeCard", self.focus())
        self.key(Qt.Key.Key_Tab)
        self.assertEqual("pairCodeClose", self.focus())
        self.key()
        self.settle()
        self.assertFalse(self.face.pairCode["visible"])
        self.assertEqual("settingsShowCode", self.focus())
        self.key()  # a wish of its own: a second code
        self.settle()
        self.assertEqual(2, len(self.service.codes()))
        self.field().forceActiveFocus()  # he writes while the code runs out: the field keeps the keyboard
        self.face.pairCodeHide()
        self.settle()
        self.assertTrue(self.field().hasActiveFocus())

    def test_expired_code_return_asks_no_new_code(self):
        """PK5QML1: he did not close the card, so the Return he was about to press must not land on "Kod göster"."""
        for held in ("pairCodeCard", "pairCodeClose"):
            with self.subTest(focus=held):
                self.own()
                self.ask()
                self.win.requestActivate()
                self.face._now = lambda: 1.0
                self.item("settingsShowCode").forceActiveFocus()
                before = len(self.service.codes())
                self.key()
                self.settle()
                self.assertEqual(before + 1, len(self.service.codes()))
                if held == "pairCodeClose":
                    self.key(Qt.Key.Key_Tab)
                self.assertEqual(held, self.focus())
                self.face._now = lambda: 100_000.0
                self.face._tick_code()  # the code ran out
                self.settle()
                self.assertFalse(self.face.pairCode["visible"])
                self.assertEqual("settingsPage", self.focus())
                self.key()
                self.settle()
                self.assertEqual(before + 1, len(self.service.codes()))
                self.face._now = lambda: 1.0
                self.item("settingsShowCode").forceActiveFocus()  # a wish of its own still gets one
                self.key()
                self.settle()
                self.assertEqual(before + 2, len(self.service.codes()))
                self.key(Qt.Key.Key_Tab)
                self.key()  # and his own Kapat still brings the keyboard back
                self.settle()
                self.assertEqual("settingsShowCode", self.focus())
                self.key()  # the next code runs out by itself: his earlier Kapat does not count for it
                self.settle()
                self.assertTrue(self.face.pairCode["visible"])
                self.face._now = lambda: 100_000.0
                self.face._tick_code()
                self.settle()
                self.assertEqual("settingsPage", self.focus())

    def test_a_code_that_runs_out_in_an_inactive_window_hands_nothing_on(self):
        """CDX-PK5QML1 F3, CLREV-PK5QML1 F1: he comes back, types 7 and Return - no new code."""
        for held in ("pairCodeCard", "pairCodeClose"):
            with self.subTest(focus=held):
                self.own()
                self.ask()
                self.win.requestActivate()
                self.item("settingsShowCode").forceActiveFocus()
                self.key()
                self.settle()
                if held == "pairCodeClose":
                    self.key(Qt.Key.Key_Tab)
                self.assertEqual(held, self.focus())
                self.leave()
                self.run_out()
                self.back()
                self.assertNotIn(self.focus(), ("settingsShowCode", "pairCodeLoader"))
                for key in (Qt.Key.Key_7, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                    self.key(key)
                self.settle()
                self.assertEqual(1, len(self.service.codes()))
                self.assertTrue(self.page())
                self.item("settingsShowCode").forceActiveFocus()  # a wish of its own still gets one
                self.key()
                self.settle()
                self.assertEqual(2, len(self.service.codes()))
                self.assertEqual("pairCodeCard", self.focus())

    def test_a_shown_code_keeps_the_keyboard_over_a_window_change(self):
        self.own()
        self.ask()
        self.win.requestActivate()
        self.item("settingsShowCode").forceActiveFocus()
        self.key()
        self.settle()
        self.leave()
        self.back()
        self.assertEqual("pairCodeCard", self.focus())

    def test_neg_a_code_that_runs_out_takes_no_keyboard_from_the_field(self):
        """The button hid with the keyboard, but he went on to write: only the card hands a keyboard on."""
        for away in (False, True):
            with self.subTest(away=away):
                self.own()
                self.ask()
                self.win.requestActivate()
                self.item("settingsShowCode").forceActiveFocus()
                self.key()
                self.settle()
                self.field().forceActiveFocus()
                if away:
                    self.leave()
                self.run_out()
                if away:
                    self.back()
                self.assertTrue(self.field().hasActiveFocus())
                self.assertEqual(1, len(self.service.codes()))

    def test_a_code_asked_by_mouse_runs_out_under_the_keyboard(self):
        """CDX-PK5QML1 F5: the button never had the keyboard, he went to the card with Tab; an earlier Kapat does not count."""
        self.own()
        self.ask()
        self.win.requestActivate()
        self.show_code()
        self.item("pairCodeClose").forceActiveFocus()
        self.key()
        self.settle()
        self.assertFalse(self.face.pairCode["visible"])
        self.field().forceActiveFocus()
        self.show_code()
        self.item("pairCodeClose").forceActiveFocus()
        self.run_out()
        self.assertEqual("settingsPage", self.focus())
        self.key()
        self.settle()
        self.assertEqual(2, len(self.service.codes()))

    def test_the_button_gets_the_keyboard_back_when_the_link_returns(self):
        self.own()
        self.ask()
        self.win.requestActivate()
        self.item("settingsShowCode").forceActiveFocus()
        self.face.setConnection("remote", "192.168.1.20")
        self.settle()
        self.assertEqual("settingsPage", self.focus())
        self.face.setConnection("remote", view.LOCAL_ADDRESS)
        self.settle()
        self.assertEqual("settingsShowCode", self.focus())

    def test_neg_a_returned_link_takes_no_keyboard_from_the_field(self):
        self.own()
        self.ask()
        self.win.requestActivate()
        self.item("settingsShowCode").forceActiveFocus()
        self.face.setConnection("remote", "192.168.1.20")
        self.settle()
        self.field().forceActiveFocus()
        at = self.focus()
        self.assertNotIn(at, ("settingsPage", "settingsShowCode"))
        self.face.setConnection("remote", view.LOCAL_ADDRESS)
        self.settle()
        self.assertEqual(at, self.focus())

    def test_neg_a_code_that_runs_out_beside_the_page_gives_the_button_nothing(self):
        """The page itself has the keyboard, not the card: Return after the run-out asks no new code."""
        for by_key in (False, True):
            with self.subTest(by_key=by_key):
                self.own()
                self.ask()
                self.win.requestActivate()
                if by_key:
                    self.item("settingsShowCode").forceActiveFocus()
                    self.key()
                else:
                    self.face.pairCodeRequest()
                self.settle()
                self.item("settingsPage").forceActiveFocus()
                self.settle()
                codes = len(self.service.codes())
                self.assertTrue(self.face.pairCode["visible"])
                self.run_out()
                self.assertEqual("settingsPage", self.focus())
                self.key()
                self.settle()
                self.assertEqual(codes, len(self.service.codes()))

    def test_neg_the_keyboard_never_leaves_the_page_with_the_button(self):
        """The link goes while the button has the keyboard: the next press must not reach the bar or a window button."""
        self.own()
        self.ask()
        self.win.requestActivate()
        self.item("settingsShowCode").forceActiveFocus()
        self.face.setConnection("remote", "192.168.1.20")
        self.settle()
        self.assertEqual("settingsPage", self.focus())
        self.key()
        self.settle()
        self.assertTrue(self.page())
        self.assertEqual([], self.service.codes())

    def test_neg_a_new_card_clears_handed(self):
        """PK6QML1 row 16: the link came back with a card at once; that card's end gives the button no keyboard."""
        self.own()
        self.ask()
        self.win.requestActivate()
        self.item("settingsShowCode").forceActiveFocus()
        self.face.setConnection("remote", "192.168.1.20")
        self.settle()
        self.assertTrue(self.item("settingsShowCode").property("handed"))
        self.face.setConnection("remote", view.LOCAL_ADDRESS)
        self.face.pairCodeRequest()               # in the same turn: the button is never seen between the two
        self.settle()
        self.assertTrue(self.face.pairCode["visible"])
        self.assertFalse(self.item("settingsShowCode").property("handed"))
        self.run_out()
        self.assertEqual("settingsPage", self.focus())
        self.key()
        self.settle()
        self.assertEqual(1, len(self.service.codes()))

    def test_neg_link_loss_does_not_move_the_focus_from_the_composer(self):
        """PK6QML1 row 17: the button had the keyboard once, then he went on to write; also in an inactive window."""
        for away in (False, True):
            with self.subTest(away=away):
                self.own()
                self.ask()
                self.win.requestActivate()
                self.item("settingsShowCode").forceActiveFocus()
                self.field().forceActiveFocus()
                if away:
                    self.leave()
                self.face.setConnection("remote", "192.168.1.20")
                self.settle()
                if away:
                    self.back()
                self.assertTrue(self.field().hasActiveFocus(), self.focus())

    def test_link_loss_in_an_inactive_window_keeps_the_keyboard_on_the_page(self):
        """The other side of row 17: the button itself had the keyboard when he left."""
        self.own()
        self.ask()
        self.win.requestActivate()
        self.item("settingsShowCode").forceActiveFocus()
        self.leave()
        self.face.setConnection("remote", "192.168.1.20")
        self.settle()
        self.back()
        self.assertEqual("settingsPage", self.focus())

    def test_neg_a_page_closed_by_the_hiding_code_asks_for_none(self):
        self.own()
        self.ask()
        self.show_code()
        self.face.pairCodeChanged.connect(lambda: self.face.settingsShown(False))
        self.face.pairCodeRequest()
        self.assertEqual(1, len(self.service.codes()))
        self.assertFalse(self.face.pairCode["visible"])

    def test_the_door_is_read_again_for_another_link(self):
        self.own()
        self.ask()
        self.face.setDoorReader(lambda: ("100.64.0.8", 48117))
        self.face.setConnection("remote", view.LOCAL_ADDRESS)
        self.settle()
        self.assertEqual("Adres: 100.64.0.8", self.text("settingsAddress"))

    def test_neg_the_page_closes_when_the_pairing_is_gone(self):
        self.own()
        self.ask()
        self.face.setConnection("unpaired", "")
        self.settle()
        self.assertFalse(self.win.property("settingsOpen"))
        self.assertFalse(self.face._settings_open)

    def test_neg_the_code_is_gone_after_the_page_closes(self):
        for name, leave in self.ways().items():
            with self.subTest(way=name):
                self.own()
                self.ask()
                self.show_code()
                self.assertIn(SHOWN, str(self.face.pairCode))
                leave()
                self.assertFalse(self.win.property("settingsOpen"))
                self.assertFalse(self.face.pairCode["visible"])
                self.assertNotIn(SHOWN, str(self.face.pairCode))
                for kept in (CODE, SHOWN):
                    self.assertNotIn(kept, repr(self.face.__dict__))
                self.assertFalse(self.face._code_timer.isActive())
                self.win.show()
                self.ask()  # opened again it starts without one
                self.assertTrue(self.page())
                self.assertFalse(self.face.pairCode["visible"])

    def test_neg_no_new_button_in_the_window(self):
        self.own()
        for state, extra in (("reader", BUTTONS), ("ring", {"ringArea"}), ("full", BUTTONS - {"cardDrag"})):
            self.go(state)
            self.assertEqual(extra, self.visible_controls(), state)
        texts = {t for t in (i.property("text") for i in shell2.walk(self.win.contentItem()) if i.isVisible()) if t}
        self.assertFalse({"Ayarlar", "Kod göster"} & texts)

    def test_neg_the_draft_is_kept(self):
        self.own()
        field = self.field()
        field.setProperty("text", "taslak metin")
        for leave in (lambda: self.click("settingsClose"), self.escape, self.ask):
            self.ask()
            self.assertTrue(self.page())
            self.assertFalse(self.talk())
            leave()
            self.assertFalse(self.page())
            self.assertTrue(self.talk())
            self.assertEqual("taslak metin", field.property("text"))
        self.assertEqual([], self.service.sent)

    def test_neg_the_code_cannot_be_selected(self):
        self.own()
        self.ask()
        self.show_code()
        inside = list(shell2.walk(self.item("settingsPage")))
        self.assertTrue(any(i.property("text") == SHOWN for i in inside))
        for i in inside:
            self.assertFalse(i.inherits("QQuickTextEdit") or i.inherits("QQuickTextInput"), i.objectName())

    def test_the_page_of_the_pc_that_runs_the_service(self):
        self.own()
        self.ask()
        self.assertEqual(("Ayarlar", "İkinci bilgisayar"), (self.text("settingsTitle"), self.text("settingsSectionTitle")))
        self.assertEqual("Diğer bilgisayarda JARVIS'i aç, çıkan ekrana bu adresi ve “Kod göster”deki kodu yaz.",
                         self.text("settingsSentence"))
        self.assertIn(DOOR[0], self.text("settingsAddress"))
        self.assertNotIn("Port", self.text("settingsAddress"))  # the form on the other PC has it filled in
        self.show_code()
        self.assertEqual(1, len(self.service.codes()))
        self.assertEqual((SHOWN, "2:00 kaldı"), (self.text("pairCodeText"), self.text("pairCodeLeft")))
        self.assertFalse(self.item("settingsShowCode").isVisible())

    def test_the_port_is_said_when_it_is_not_the_usual_one(self):
        self.own(door=(DOOR[0], 48200))
        self.ask()
        self.assertIn("Port: 48200", self.text("settingsAddress"))

    def test_neg_without_a_known_door_the_sentence_says_so(self):
        for door, word in ((("", 0), "ağ kapısı kapalı"), (None, "okunamadı")):
            with self.subTest(door=door):
                self.own(door=door)
                self.ask()
                self.assertIn(word, self.text("settingsSentence"))
                self.assertFalse(self.item("settingsAddress").isVisible())
                self.assertTrue(self.item("settingsShowCode").isVisible())

    def test_the_service_inside_the_window_has_no_door(self):
        self.own(mode="local", address="")
        self.ask()
        self.assertIn("ağ kapısı kapalı", self.text("settingsSentence"))
        self.assertTrue(self.item("settingsShowCode").isVisible())

    def test_neg_other_setups_offer_no_code(self):
        for mode, word in (("service_off", "servisi çalışmıyor"), ("sample", "eşleştirilemez")):
            with self.subTest(mode=mode):
                self.own(mode=mode, address="")
                self.ask()
                self.assertTrue(self.page())
                self.assertIn(word, self.text("settingsSentence"))
                self.assertFalse(self.item("settingsShowCode").isVisible())

    def test_ayarlar_leaves_the_ring_for_the_panel_that_was_open(self):
        for state in ("reader", "full"):
            with self.subTest(state=state):
                self.own()
                self.go(state)
                self.go("ring")
                self.ask()
                self.assertEqual(state, self.win.property("shellState"))
                self.assertTrue(self.page())
                self.click("settingsClose")
                self.assertTrue(self.talk())

    def test_neg_escape_belongs_to_the_bar_first(self):
        self.own()
        self.ask()
        self.assertFalse(self.item("settingsPage").property("escTaken"))
        self.face._speaking = True  # JARVIS reads aloud: the bar's Esc stops it
        self.face.speakingChanged.emit()
        T.APP.processEvents()
        self.assertTrue(self.item("settingsPage").property("escTaken"))
        with mock.patch.object(self.face, "_hush") as stopped:
            self.escape()
        stopped.assert_called_once_with()  # two enabled Esc shortcuts would fire neither
        self.assertTrue(self.page())
        self.face._speaking = False
        self.face.speakingChanged.emit()
        T.APP.processEvents()
        self.escape()
        self.assertFalse(self.page())

    def test_held_escape_does_not_close_the_settings(self):
        """PK5QML1: one hold of Esc closes one layer: here the reading aloud, not the page under it too."""
        def press(repeat):
            self.win.requestActivate()
            QTest.simulateEvent(self.win, True, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier, "", repeat)
            self.settle()
        self.own()
        self.ask()
        self.face._speaking = True
        self.face.speakingChanged.emit()
        T.APP.processEvents()
        with mock.patch.object(self.face, "_hush") as stopped:
            press(False)
        stopped.assert_called_once_with()
        self.face._speaking = False
        self.face.speakingChanged.emit()
        T.APP.processEvents()
        for _ in range(3):
            press(True)
        self.assertTrue(self.page())
        QTest.keyRelease(self.win, Qt.Key.Key_Escape)
        press(False)  # a press of its own closes it
        self.assertFalse(self.page())

    def test_an_alert_over_the_open_page_is_shown_and_not_yet_seen(self):
        self.own(Service(alert=E.FIRST))
        self.stand()
        self.ask()
        self.assertTrue(self.item("alertStrip").isVisible())
        self.assertEqual(E.TEXT, self.text("alertText"))
        self.assertFalse(self.armed())  # covered: a click here would close what was not read
        self.press("alertSeen")
        self.assertEqual([], self.service.sent)
        self.click("settingsClose")
        self.stand()
        self.press("alertSeen")
        self.assertEqual(["alert_seen"], [d["name"] for d in self.service.sent])


@T.needs_widgets
class TraySettingsTests(_Window):
    __test__ = True

    def test_the_tray_opens_the_settings(self):
        self.own()
        self.addCleanup(T.APP.setWindowIcon, T.APP.windowIcon())
        with mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            _show, icon = shell.stow(T.APP, self.win, T.tray)
        self.addCleanup(icon.deleteLater)
        item = icon.contextMenu().actions()[1]
        self.assertEqual("Ayarlar", item.text())
        self.go("ring")
        self.win.close()
        T.APP.processEvents()
        self.assertFalse(self.win.isVisible())
        item.trigger()
        self.settle()
        self.assertTrue(self.win.isVisible())
        self.assertNotEqual("ring", self.win.property("shellState"))
        self.assertTrue(self.page())
        item.trigger()
        self.settle()
        self.assertTrue(self.win.isVisible())
        self.assertFalse(self.page())
        self.assertTrue(self.talk())


@T.needs_widgets
class PairingTests(_Window):
    """A PC that is not paired (Nitro): the pairing screen in the place of the talk, then the talk."""
    __test__ = True

    def unpaired(self, service=None, switch=None):
        self.service, self.paired, self.opened, self.made = service or Service(), Service(), [], []
        self.open(self.service, "unpaired")
        self.face.setShooterMaker(lambda s: self.made.append(s) or None)
        self.switch = mock.Mock(side_effect=switch or (lambda: (self.paired, "192.168.1.20")))
        self.face.setPairSwitch(self.switch, self.opened.append)

    def pairing(self):
        return any(i.objectName() == "pairTitle" and i.isVisible() for i in shell2.walk(self.win.contentItem()))

    def assertTalk(self):
        self.settle()
        self.assertFalse(self.pairing())
        self.assertTrue(self.talk())
        self.assertEqual(("remote", "192.168.1.20"), (self.face._mode, self.face._address))
        self.assertIs(self.paired, self.face._service)

    def test_a_window_that_is_not_paired_shows_the_pairing_screen(self):
        self.unpaired()
        self.assertTrue(self.pairing())
        self.assertFalse(self.talk())
        for _ in range(2):  # Ayarlar there: the same screen, never a page over it
            self.ask()
            self.assertTrue(self.pairing())
            self.assertFalse(self.win.property("settingsOpen"))
        self.go("ring")
        self.ask()
        self.assertTrue(self.pairing())
        for mode, address in (("local", ""), ("remote", "192.168.1.20"), ("remote", view.LOCAL_ADDRESS), ("sample", ""),
                              ("service_off", "")):
            with self.subTest(mode=mode, address=address):
                self.open(Service(), mode, address)
                self.assertFalse(self.pairing())

    def test_after_pairing_the_talk_opens(self):
        self.unpaired()
        self.field().setProperty("text", "taslak metin")
        self.submit()
        self.drain()
        self.assertTalk()
        self.switch.assert_called_once_with()
        self.assertEqual((1, 0), (self.service.closed, self.paired.closed))
        self.assertEqual(([self.paired], [self.paired]), (self.made, self.opened))
        self.assertEqual("taslak metin", self.field().property("text"))
        self.ask()  # from now on the page of a remote window
        self.assertTrue(self.page())
        self.assertFalse(self.item("settingsShowCode").isVisible())
        self.assertFalse(self.face.settings["noShots"])
        self.assertNotIn("Ekran", self.text("settingsSentence"))

    def test_neg_a_refused_pairing_opens_nothing(self):
        self.unpaired(Service(answer=view.port.Refusal("pair_code_wrong")))
        self.submit()
        self.drain()
        self.settle()
        self.switch.assert_not_called()
        self.assertTrue(self.pairing())
        self.assertEqual(0, self.service.closed)

    def test_neg_without_the_paired_service_the_screen_says_start_again(self):
        def broken():
            raise OSError("x")
        odd = (lambda: None, broken, lambda: (Service(), ""), lambda: (Service(), None), lambda: [Service(), "a"],
               lambda: (Service(), "a", 1), lambda: "ab")
        for n, switch in enumerate(odd):
            with self.subTest(n=n):
                self.unpaired(switch=switch)
                self.submit()
                self.drain()
                self.settle()
                self.assertTrue(self.pairing())
                self.assertEqual("Eşleşti. Konuşmayı açmak için JARVIS'i yeniden başlat.", self.text("pairStatus"))
                self.assertEqual((0, [], []), (self.service.closed, self.made, self.opened))
                self.assertIs(self.service, self.face._service)

    def test_neg_without_a_switch_nothing_is_said_about_a_restart(self):
        self.unpaired()
        self.face.setPairSwitch(None)
        self.submit()
        self.drain()
        self.settle()
        self.assertTrue(self.pairing())
        self.assertFalse(self.face.settings["stuck"])
        self.assertNotIn("yeniden", self.text("pairStatus"))
        self.assertIs(self.service, self.face._service)

    def test_a_late_ok_still_opens_the_talk(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.unpaired(Service(gate=gate))
        self.submit()
        self.face._pair_timeout()
        self.assertTrue(self.pairing())
        gate.set()
        self.drain()
        self.assertTalk()

    def test_a_late_ok_leaves_no_keyboard_in_the_hidden_form(self):
        """CDX-PK5QML1 F1, F2: after a timeout the status stays "failed", and the window may be inactive when it pairs."""
        for late in (True, False):
            for away in (False, True):
                with self.subTest(late=late, away=away):
                    gate = threading.Event()
                    self.addCleanup(gate.set)
                    self.unpaired(Service(gate=gate))
                    self.submit()
                    self.win.requestActivate()
                    self.item("pairCode").forceActiveFocus()
                    self.assertEqual("pairCode", self.focus())
                    if late:
                        self.face._pair_timeout()
                    if away:
                        self.leave()
                    gate.set()
                    self.drain()
                    self.assertTalk()
                    self.back()
                    self.assertNotEqual("pairCode", self.focus())
                    before = dict(self.face.pair)
                    self.key(Qt.Key.Key_7)
                    self.key()
                    self.settle()
                    self.assertEqual(before, dict(self.face.pair))

    def test_neg_a_taker_that_cannot_be_made_still_pairs(self):
        """CDX-SETTINGS1 F4: the maker raises, on time and on the late answer; the talk opens, pictures need a restart."""
        for late in (False, True):
            with self.subTest(late=late):
                gate = threading.Event()
                self.addCleanup(gate.set)
                self.unpaired(Service(gate=gate))
                maker = mock.Mock(side_effect=OSError("x"))
                self.face.setShooterMaker(maker)
                self.assertFalse(self.face.settings["noShots"])
                self.submit()
                if late:
                    self.face._pair_timeout()
                gate.set()
                with mock.patch.object(self.face, "_refuse") as refused:
                    self.drain()
                    self.assertTalk()
                refused.assert_not_called()
                maker.assert_called_once_with(self.paired)
                self.assertEqual([self.paired], self.opened)
                self.assertIsNone(self.face._shooter)
                self.assertEqual(RESTART, self.said())
                self.ask()
                self.assertTrue(self.page())
                self.assertEqual(RESTART, self.said())
                self.assertTrue(self.text("settingsSentence").endswith(" Ekran görüntüsü için JARVIS'i yeniden başlat."))

    def no_pictures(self, address="192.168.1.20", late=False):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.unpaired(Service(gate=gate), lambda: (self.paired, address))
        self.face.setShooterMaker(mock.Mock(side_effect=OSError("x")))
        self.assertEqual("", self.said())
        self.submit()
        if late:
            self.face._pair_timeout()
        gate.set()
        self.drain()
        self.settle()
        self.assertFalse(self.pairing())

    def test_the_restart_sentence_stands_in_the_talk(self):
        """CDX-SETTINGS1FIX F1, CLREV-SETTINGS1FIX F1: it stood on the pairing screen that had just closed."""
        for address in ("192.168.1.20", view.LOCAL_ADDRESS):
            for late in (False, True):
                with self.subTest(address=address, late=late):
                    self.no_pictures(address, late)
                    self.assertTrue(self.talk())
                    self.assertEqual(RESTART, self.said())
                    self.ask()
                    self.assertTrue(self.page())
                    self.assertEqual(RESTART, self.said())
                    self.ask()
                    self.face.setConnection("remote", address)  # a new link is no restart
                    self.settle()
                    self.assertEqual(RESTART, self.said())
                    self.go("full")
                    self.assertEqual(RESTART, self.said())

    def test_the_restart_sentence_goes_when_it_is_dismissed(self):
        def press():
            self.win.requestActivate()
            self.strip_close().forceActiveFocus()
            self.key()
        for way in (self.dismiss, press):
            self.no_pictures()
            self.assertEqual(RESTART, self.said())
            before = self.face.notice_action_calls
            way()
            self.settle()
            self.assertEqual("", self.said())
            self.assertEqual(0, self.strip().height())
            self.assertTrue(self.field().hasActiveFocus())
            self.assertEqual(before, self.face.notice_action_calls)
            self.assertNotIn("restart", self.face.notices)
            self.assertTrue(self.face.settings["noShots"])  # the settings page still knows it

    def test_the_keyboard_stays_on_the_open_page_when_the_sentence_is_dismissed(self):
        self.no_pictures()
        self.ask()
        self.assertEqual(RESTART, self.said())
        self.dismiss()
        self.settle()
        self.assertEqual("", self.said())
        self.assertTrue(self.win.property("settingsOpen"))
        self.assertEqual("settingsPage", self.focus())

    def test_neg_dismissing_the_sentence_takes_no_keyboard_from_the_composer(self):
        def press():  # what a screen reader does: the button is pressed without the keyboard
            QAccessible.queryAccessibleInterface(self.strip_close()).actionInterface().doAction("Press")
        for way in (self.dismiss, press):
            self.no_pictures()
            self.ask()
            self.win.requestActivate()
            self.field().forceActiveFocus()
            way()
            self.settle()
            self.assertEqual("", self.said())
            self.assertTrue(self.win.property("settingsOpen"))
            self.assertTrue(self.field().hasActiveFocus())

    def test_neg_the_restart_sentence_is_not_said_without_need(self):
        self.unpaired()
        self.submit()
        self.drain()
        self.assertTalk()
        self.assertEqual("", self.said())
        for mode, address in (("local", ""), ("remote", view.LOCAL_ADDRESS), ("sample", ""), ("service_off", "")):
            self.open(Service(), mode, address)
            self.assertEqual("", self.said(), mode)

    def test_neg_a_later_pairing_that_can_take_pictures_clears_it(self):
        self.no_pictures()
        self.face.setConnection("unpaired", "")
        self.settle()
        self.assertEqual("", self.said())  # the pairing screen has its own words
        self.face.setShooterMaker(lambda s: None)
        self.face._pair_enter()
        self.assertTalk()
        self.assertEqual("", self.said())
        self.assertFalse(self.face.settings["noShots"])

    def test_neg_an_alert_keeps_its_place_under_the_sentence(self):
        self.no_pictures()
        self.assertLessEqual(self.strip().y() + self.strip().height(),
                             self.item("alertStrip").y())

    def test_race_ayarlar_while_the_pairing_runs(self):
        """CK10: the worker thread pairs, the tray asks on the Qt thread; the answer still opens the talk, not the page."""
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.unpaired(Service(gate=gate))
        self.submit()
        self.ask()
        self.assertTrue(self.pairing())
        gate.set()
        self.drain()
        self.assertTalk()
        self.assertFalse(self.win.property("settingsOpen"))

    def test_neg_a_repair_over_a_standing_link_keeps_its_service(self):
        self.unpaired()
        self.face.setConnection("remote", "192.168.1.20")
        self.submit()
        self.drain()
        self.switch.assert_not_called()
        self.assertIs(self.service, self.face._service)
        self.assertEqual(0, self.service.closed)


class DoorTests(unittest.TestCase):
    """The address on the page: the service's own config file, on a temp path here."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "talk" / "state" / "service.json"
        self.path.parent.mkdir(parents=True)
        self.launch = SimpleNamespace(service_config=service_config)

    def door(self):
        return shell.network_door(self.launch, self.path)

    def test_the_set_address(self):
        self.path.write_text(json.dumps({"net": {"remote_bind": DOOR[0]}}), encoding="utf-8")
        self.assertEqual(DOOR, self.door())

    def test_neg_no_address_no_door(self):
        self.assertEqual(("", 0), self.door())

    def test_neg_what_cannot_be_read_is_not_known(self):
        self.path.write_text("{", encoding="utf-8")
        self.assertIsNone(self.door())
        for launch in (None, SimpleNamespace(), SimpleNamespace(service_config=None)):
            self.assertIsNone(shell.network_door(launch, self.path))
        for address, number in ((None, 1), (DOOR[0], "48117"), (DOOR[0], True)):
            odd = SimpleNamespace(service_config=SimpleNamespace(
                load=lambda _path: SimpleNamespace(remote_bind=address, port=number)))
            self.assertIsNone(shell.network_door(odd, self.path))


@T.needs_widgets
class DoorViewTests(_Window):
    __test__ = True

    def test_neg_an_odd_answer_of_the_reader_is_not_known(self):
        def broken():
            raise OSError("x")
        self.own()
        for reader in (broken, lambda: ["a", 1], lambda: ("a",), lambda: (None, 1), lambda: ("a", "1"),
                       lambda: ("a", True)):
            self.face.setDoorReader(reader)
            self.face.settingsShown(True)  # the open page; a closed one reads nothing
            self.face.settingsRead()
            self.assertEqual(("unknown", ""), (self.face.settings["door"], self.face.settings["address"]))

    def test_neg_a_remote_window_never_reads_the_file(self):
        reader = mock.Mock(return_value=DOOR)
        for mode, address in (("remote", "192.168.1.20"), ("unpaired", ""), ("service_off", ""), ("local", "")):
            self.own(mode=mode, address=address)
            self.face.setDoorReader(reader)
            self.face.settingsShown(True)  # the open page; a closed one reads nothing
            self.face.settingsRead()
        reader.assert_not_called()


class MainTests(unittest.TestCase):
    """shell.main gives the window its switch and its door reader (temp state only, no window, no network)."""

    def test_the_switch_of_the_real_start(self):
        class Stop(Exception):
            pass
        store, win, face = mock.Mock(), mock.Mock(), mock.Mock()
        store.load.return_value = shell.connect.keystore.Refusal("no key")
        store.load_address.return_value = None
        face.setDoorReader.side_effect = Stop
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(shell, "SAMPLE_LOCK", Path(tmp) / "locks" / "s.lock"), \
                mock.patch.object(shell, "SERVICE_OFF_SCREEN", False), \
                mock.patch.object(shell.connect.keystore, "default", return_value=store), \
                mock.patch.object(run_registry, "register", return_value=run_registry.Ok("")), \
                mock.patch.object(shell, "_REAL_APP", type("NoApp", (), {})), \
                mock.patch.object(shell, "build", return_value=(win, face)):
            with self.assertRaises(Stop):
                shell.main(["--sample"])
            switch, _opened = face.setPairSwitch.call_args.args
            win.setProperty.reset_mock()
            for mode in ("unpaired", "local", "service_off"):
                with mock.patch.object(shell.connect, "choose", return_value=SimpleNamespace(
                        mode=mode, service="svc", address="")):
                    self.assertIsNone(switch())
            win.setProperty.assert_not_called()
            with mock.patch.object(shell.connect, "choose", return_value=SimpleNamespace(
                    mode="remote", service="svc", address="192.168.1.20")) as choose:
                self.assertEqual(("svc", "192.168.1.20"), switch())
            self.assertIs(store, choose.call_args.args[0])
            self.assertEqual([mock.call("connectMode", "remote"), mock.call("connectAddress", "192.168.1.20")],
                             win.setProperty.call_args_list)
            with mock.patch.object(shell, "network_door", return_value=DOOR) as door:
                self.assertEqual(DOOR, face.setDoorReader.call_args.args[0]())
            self.assertEqual(shell.ROOT / "talk" / "state" / "service.json", door.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
