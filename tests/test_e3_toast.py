"""E3TOAST1: the tray notification. Nothing reaches the real desktop: Qt runs offscreen and showMessage is recorded.

Live showing is not reachable in the product (MODES is shadow only); the cases that need it open it by a patch.
"""
import contextlib
import io
import threading
import unittest
from unittest import mock

from tests import test_wintray2 as T                                         # first: it sets the Qt platform
from PySide6.QtWidgets import QSystemTrayIcon

import jarvis.face.tray as tray
from jarvis import attn_tiers
from jarvis.face import shell
from tests.helpers import CHECK_FLOOR_MS, wait_until

TEXT = "Bütçe sınırı aşıldı."


class Store:
    """An atomic claim store; ``before`` runs just before the claim, ``after`` just after it is recorded."""

    def __init__(self, before=None, after=None, answer=None):
        self.lock, self.taken, self.asked = threading.Lock(), set(), 0
        self.before, self.after, self.answer = before, after, answer

    def claim(self, alert_id, channel):
        if self.before:
            act, self.before = self.before, None
            act()
        with self.lock:
            self.asked += 1
            won = (alert_id, channel) not in self.taken
            self.taken.add((alert_id, channel))
        if self.after:
            self.after()
        return won if self.answer is None else self.answer


@T.needs_widgets
class ToastTests(unittest.TestCase):
    def setUp(self):
        self.opened = []
        self.icon = tray.make(T.APP, T.QIcon(str(shell.ICON)), lambda: self.opened.append(1), lambda: None,
                              lambda: None)
        self.addCleanup(self.icon.deleteLater)
        self.has_tray = self.patch(QSystemTrayIcon, "isSystemTrayAvailable", True)      # offscreen has neither
        self.has_messages = self.patch(QSystemTrayIcon, "supportsMessages", True)
        self.visible = self.patch(tray._Icon, "isVisible", True)
        self.message = self.patch(tray._Icon, "showMessage", None)

    def patch(self, owner, name, answer):
        patcher = mock.patch.object(owner, name, return_value=answer)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def live(self):
        patcher = mock.patch.object(tray, "MODES", ("shadow", "live"))
        self.addCleanup(patcher.stop)
        patcher.start()

    def notify(self, store, alert_id="budget:1", text=TEXT, mode="live", icon=None):
        return tray.notify(icon or self.icon, alert_id, text, store, mode)

    def assert_refused(self, got, reason, store):
        self.assertIsInstance(got, tray.Refused)
        self.assertEqual(reason, got.reason)
        self.assertEqual((0, 0), (store.asked, self.message.call_count))

    def test_neg_no_tray_support_reports_not_shown(self):
        self.live()
        for missing in (self.has_tray, self.has_messages):
            missing.return_value = False
            store = Store()
            self.assert_refused(self.notify(store), "no_tray", store)
            missing.return_value = True
        self.assertEqual("shown", self.notify(store).state)                  # nothing was claimed: it can still go

    def test_neg_hidden_icon_reports_not_shown(self):
        self.live()
        self.visible.return_value = False
        store = Store()
        self.assert_refused(self.notify(store), "icon_hidden", store)

    def test_neg_same_alert_is_not_shown_twice(self):
        self.live()
        store = Store()
        self.assertEqual("shown", self.notify(store).state)
        self.message.assert_called_once_with("JARVIS", TEXT, QSystemTrayIcon.MessageIcon.Information)
        self.assertEqual({("budget:1", "toast")}, store.taken)
        self.assertEqual("already_claimed", self.notify(store).reason)
        self.assertEqual(1, self.message.call_count)
        self.assertEqual("shown", self.notify(store, "budget:2").state)

    def test_neg_second_caller_between_check_and_show_wins_once(self):
        self.live()
        second = []
        store = Store(before=lambda: second.append(self.notify(store)))
        first = self.notify(store)
        self.assertEqual(("shown", "already_claimed"), (second[0].state, first.reason))
        self.assertEqual(1, self.message.call_count)

    def test_neg_callers_racing_for_one_alert_show_it_once(self):
        """Two setups on one ledger: every caller has passed its checks before any of them claims."""
        self.live()
        gate, got = threading.Barrier(4), []
        store = Store()
        claim = store.claim

        def together(*args):
            gate.wait(30)
            return claim(*args)
        store.claim = together
        threads = [threading.Thread(target=lambda: got.append(self.notify(store))) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(["already_claimed"] * 3 + ["shown"],
                         sorted(getattr(one, "state", None) or one.reason for one in got))
        self.assertEqual(1, self.message.call_count)

    def test_neg_raise_while_showing_keeps_the_claim(self):
        self.live()
        self.message.side_effect = RuntimeError("private")
        store = Store()
        self.assertEqual("unknown", self.notify(store).state)
        self.message.side_effect = None
        self.assertEqual("already_claimed", self.notify(store).reason)
        self.assertEqual(1, self.message.call_count)

    def test_neg_store_that_raises_or_is_unclear_shows_nothing(self):
        self.live()
        broken = Store(after=mock.Mock(side_effect=OSError("private")))      # recorded, then it raised
        cases = [(broken, "internal"), (object(), "internal"), (None, "internal")]
        cases += [(Store(answer=answer), "claim_failed") for answer in (1, "yes", mock.Mock())]
        for store, reason in cases:
            with self.subTest(reason=reason, store=type(store).__name__):
                self.assertEqual(reason, self.notify(store).reason)
        broken.after = None
        self.assertEqual("already_claimed", self.notify(broken).reason)
        self.message.assert_not_called()

    def test_neg_shadow_is_the_default_and_shows_nothing(self):
        self.assertEqual(("shadow", "live"), tray.MODES)
        store = Store()
        self.assertEqual("shadow", tray.notify(self.icon, "budget:1", TEXT, store).state)
        self.assertEqual((0, 0), (store.asked, self.message.call_count))
        for mode in ("LIVE", "live ", "SHADOW", "", None, True, ["shadow"], ["live"], mock.ANY):    # ANY equals every string
            with self.subTest(mode=mode):
                self.assert_refused(self.notify(store, mode=mode), "bad_mode", store)

    def test_neg_bad_id_is_refused(self):
        self.live()
        store = Store()
        for bad in ("", "a" * 129, "a b", "a\n", "ş", "a/b", "\ud800", None, 7, b"a", ["a"]):
            with self.subTest(bad=ascii(bad)):
                self.assert_refused(self.notify(store, alert_id=bad), "bad_id", store)
        self.assertEqual("shown", self.notify(store, "a" * 128).state)

    def test_neg_bad_text_is_refused(self):
        self.live()
        store = Store()
        for bad in ("", "  ", "a\0b", "a\nb", "\ud800", "\u202eabc", None, 7, b"a", ["a"]):
            with self.subTest(bad=ascii(bad)):
                self.assert_refused(self.notify(store, text=bad), "bad_text", store)

    def test_neg_bad_or_dead_icon_is_refused(self):
        self.live()
        store = Store()
        for bad in (object(), "icon", mock.Mock()):
            self.assert_refused(self.notify(store, icon=bad), "bad_icon", store)
        self.visible.side_effect = RuntimeError("Internal C++ object already deleted.")
        self.assert_refused(self.notify(store), "internal", store)

    def test_neg_menu_is_unchanged(self):
        menu = self.icon.contextMenu()
        self.live()
        self.notify(Store())
        self.assertIs(menu, self.icon.contextMenu())
        self.assertEqual(["Aç", "Yeniden Başlat", "JARVIS'i Kapat"], [act.text() for act in menu.actions()])
        self.assertEqual([], self.opened)                                    # showing alone opens nothing

    def test_ladder_texts_are_accepted(self):
        texts = [text for row in attn_tiers.TABLE.values() for text in (row.text, row.dora_text)]
        for text in texts:
            self.assertEqual("shadow", tray.notify(self.icon, "a", text, Store()).state, text)


@T.needs_widgets
class ClickTests(T._Shell):
    __test__ = True

    def test_click_opens_window(self):
        """Through shell.stow, so it is the window's own "Aç" that the click runs."""
        with mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            _show, icon = shell.stow(T.APP, self.win, tray)
        self.addCleanup(icon.deleteLater)
        self.win.hide()
        self.hidden_without_quit()
        icon.messageClicked.emit()
        wait_until(self.win.isVisible, CHECK_FLOOR_MS)
        self.assertTrue(self.win.isVisible())


if __name__ == "__main__":
    unittest.main()
