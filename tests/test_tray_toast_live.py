"""VYTOAST1: with the alerts live the window shows the Windows notification; a silent service gives none.

The mode of the window is the one shell.main passes ("live", pinned in test_e3_view.MainTests). The host is the one that
service_host.build makes; only the icon's showMessage is recorded."""
import contextlib
import io
import unittest
from unittest import mock

from tests import test_e3_view as V  # first: it makes the Qt application

from jarvis.face import shell, tray
from tests import test_e3_service as S
from tests import test_wintray2 as T


@T.needs_widgets
class ToastLiveTests(S.HostCase):
    patch = V._Tray.patch

    def setUp(self):
        super().setUp()
        V._Tray.setUp(self)

    def wired(self, service, mode="live"):
        """A window of ``service`` with the alert wire of the product, its own claims and its printed codes."""
        self.said = io.StringIO()
        face = V.window(self, service)
        with contextlib.redirect_stderr(self.said):
            self.assertIsNotNone(shell.wire_alert(face, self.icon, tray, shell._OnceStore(), mode))
        return face

    def show(self, face, service, alert):
        service.now = V.model(alert)
        with contextlib.redirect_stderr(self.said):
            face.refresh()

    def test_neg_a_silent_service_gives_no_notification(self):
        run = self.up()
        self.urgent(run)  # the ladder has an urgent alert at its steps, in the silent mode
        face = self.wired(run.service)
        face.refresh()
        self.assertEqual([None, None], [view.alert for view in self.views(run)])
        self.assertEqual({}, face.alert)
        self.message.assert_not_called()

    def test_neg_an_unknown_mode_shows_nothing(self):
        for mode in ("LIVE", "live ", "on", "", None, True, 1, ["live"]):
            with self.subTest(mode=mode):
                face = self.wired(V.Service(), mode)
                face.refresh()
                self.assertEqual(V.FIRST["id"], face.alert["id"])
                self.message.assert_not_called()
                self.assertIn("bad_mode", self.said.getvalue())

    def test_neg_the_same_alert_is_not_shown_twice(self):
        service = V.Service()
        face = self.wired(service)
        for alert in (V.FIRST, None, V.FIRST):
            self.show(face, service, alert)
        self.assertEqual(1, self.message.call_count)
        self.show(face, service, V.OTHER)
        self.assertEqual(2, self.message.call_count)

    def test_neg_a_ring_step_shows_no_notification(self):
        service = V.Service(V.model({**V.FIRST, "step": "ring"}))
        face = self.wired(service)
        face.refresh()
        self.message.assert_not_called()
        self.show(face, service, V.FIRST)  # the next step of the same alert
        self.assertEqual(1, self.message.call_count)

    def test_a_live_alert_of_the_built_service_reaches_the_fake_icon(self):
        S.ladder_live(self)
        run = self.up("live")
        self.urgent(run, step="toast")
        self.assertTrue(S.until(lambda: (run.local_view().alert or {}).get("step") == "toast"))
        face = self.wired(run.service)
        face.refresh()
        self.assertEqual([mock.call("JARVIS", face.alert["text"], T.QSystemTrayIcon.MessageIcon.Information)],
                         self.message.call_args_list)
        self.assertEqual("", self.said.getvalue())


if __name__ == "__main__":
    unittest.main()
