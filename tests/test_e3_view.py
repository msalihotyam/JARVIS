"""E3VIEW1: the open alert in the window: its words, the "Gördüm" button and the tray notification; then the whole ladder.

Nothing here has a voice: attn_plan (E3NIGHT1) has no voice step in the room, so the voice tests of the map pin that
an alert never asks for speech. Live is not reachable in the product; the cases that need it open it by a patch.
"""
import contextlib
import inspect
import io
import threading
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from tests import test_wintray2 as T                                         # first: it sets the Qt platform
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest

from jarvis import attn_ledger, attn_plan
from jarvis.face import net_server, port, service_host, shell, tray, view, wire
from tests import test_e3_service as S
from tests import test_e3_toast as toast_mod
from tests import test_face_host_parity as parity_mod
from tests import test_face_shell2 as shell2

TEXT = "Acil: veri kaybı riski var."
FIRST = {"id": S.ID, "tier": "A", "text": TEXT, "step": "toast"}
OTHER = {"id": "money:1", "tier": "A", "text": "Acil: parayla ilgili bir durum var.", "step": "toast"}


def model(alert=FIRST, link="ok", ring=None):
    return port.ViewModel((), ring or ("needs_you" if alert else "idle"), "", "yazili", "normal", link=link, alert=alert)


def odd(alert):
    """A view that the port would never let through."""
    got = model(None)
    object.__setattr__(got, "alert", alert)
    return got


class Service:
    """One view for every window; send() answers as the real service does and keeps what it got."""

    def __init__(self, now=None):
        self.now, self.sent, self.lock = now or model(), [], threading.Lock()
        self.after = model(None)  # the view once the alert is closed

    def view(self):
        return self.now

    def send(self, d):
        with self.lock:
            self.sent.append(dict(d))
            got = port.validate(d, self.now)
            if type(got) is port.Command and got.name == "alert_seen":
                self.now = self.after
            return got

    def spoken(self):
        return [d for d in self.sent if "speak" in d["name"]]


def window(case, service, mode="local", address=""):
    face = view.FaceView(service, lambda: 0.0, T.APP)

    def end():  # now, not at the next event loop: its timers would run into the next test
        face.deleteLater()
        QCoreApplication.sendPostedEvents(face, QEvent.Type.DeferredDelete)
    case.addCleanup(end)
    face.setConnection(mode, address)
    face.refresh()
    return face


class ViewTests(unittest.TestCase):
    def test_neg_no_voice_while_salih_talks(self):
        for ring in ("listening", "speaking", "thinking", "needs_you", "idle"):
            with self.subTest(ring):
                service = Service(model(None, ring=ring))
                face = window(self, service)
                with mock.patch.object(face, "_player") as player:
                    service.now = model(ring=ring)
                    face.refresh()
                    self.assertEqual(TEXT, face.alert["text"])
                    self.assertEqual([], [call for call in player.mock_calls if "play" in str(call) or "feed" in str(call)])
                self.assertEqual([], service.sent)
        self.assertNotIn("voice", attn_plan.CHANNELS)

    def test_neg_two_windows_do_not_both_speak(self):
        service = Service()
        here, there = window(self, service), window(self, service, "remote", "192.168.1.20")
        for face in (here, there, here, there):
            face.refresh()
            self.assertEqual(TEXT, face.alert["text"])
        self.assertEqual([], service.spoken())
        self.assertEqual([], service.sent)

    def test_neg_an_alert_that_is_not_canonical_is_not_shown(self):
        for bad in ({**FIRST, "tier": "Z"}, {**FIRST, "text": 7}, {**FIRST, "more": 1}, {"id": S.ID}, "x", 7, [FIRST]):
            with self.subTest(repr(bad)):
                self.assertEqual({}, window(self, Service(odd(bad))).alert)

    def test_neg_only_the_window_of_this_pc_may_close_it(self):
        for mode, address, can in (("local", "", True), ("remote", view.LOCAL_ADDRESS, True),
                                   ("remote", "192.168.1.20", False)):
            with self.subTest(mode=mode, address=address):
                service = Service()
                face = window(self, service, mode, address)
                self.assertEqual({"id": S.ID, "text": TEXT, "step": "toast", "canSee": can}, dict(face.alert))
                face.alertSeen(S.ID)
                self.assertEqual([{"name": "alert_seen", "alert_id": S.ID}] if can else [], service.sent)
                self.assertEqual(None if can else "not_local", getattr(face.last_refusal, "reason", None))

    def test_neg_a_lost_link_keeps_the_words_and_takes_the_button(self):
        face = window(self, Service(model(link="unreachable")))
        self.assertEqual((TEXT, False), (face.alert["text"], face.alert["canSee"]))

    def test_neg_an_id_that_is_no_text_is_refused(self):
        class Text(str):
            pass

        service = Service()
        face = window(self, service)
        for bad in (Text(S.ID), None, 7, [S.ID], {}):
            with self.subTest(repr(bad)):
                face.alertSeen(bad)
                self.assertEqual("unknown_alert", face.last_refusal.reason)
        self.assertEqual([], service.sent)

    def test_neg_an_alert_that_is_not_shown_is_refused(self):
        service = Service()
        face = window(self, service)
        face.alertSeen("money:1")
        self.assertEqual(("unknown_alert", []), (face.last_refusal.reason, service.sent))

    def test_neg_a_second_press_waits_for_the_first(self):
        service = Service()
        face = window(self, service)
        face._inflight.add(("alert", S.ID))
        face.alertSeen(S.ID)
        self.assertEqual(("alert_busy", []), (face.last_refusal.reason, service.sent))

    def test_neg_a_press_never_raises(self):
        face = window(self, Service())
        with mock.patch.object(face, "_submit", side_effect=RuntimeError(TEXT)):
            face.alertSeen(S.ID)
        self.assertEqual("internal", face.last_refusal.reason)

    def test_the_signal_comes_only_when_the_alert_changes(self):
        service, seen = Service(), []
        face = window(self, service)
        face.alertChanged.connect(lambda: seen.append(dict(face.alert).get("id")))
        face.refresh()
        self.assertEqual([], seen)
        service.now = model(OTHER)
        face.refresh()
        service.now = model(None)
        face.refresh()
        self.assertEqual(["money:1", None], seen)

    def test_the_window_gives_a_copy(self):
        face = window(self, Service())
        face.alert["text"] = "x"
        self.assertEqual(TEXT, face.alert["text"])


class _Tray:
    """A real tray icon whose showMessage is recorded (offscreen has no tray). Not borrowed from test_e3_toast: its class
    is only a list of names when another module made the application first (needs_widgets)."""

    def setUp(self):
        self.opened = []
        self.icon = tray.make(T.APP, T.QIcon(str(shell.ICON)), lambda: self.opened.append(1), lambda: None,
                              lambda: None)
        self.addCleanup(self.icon.deleteLater)
        self.patch(T.QSystemTrayIcon, "isSystemTrayAvailable", True)
        self.patch(T.QSystemTrayIcon, "supportsMessages", True)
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


@T.needs_widgets
class TrayWireTests(unittest.TestCase):
    """shell.wire_alert: from the alert of the view to tray.notify; the icon and the desktop are those of test_e3_toast."""
    setUp, patch, live = _Tray.setUp, _Tray.patch, _Tray.live

    def wire(self, service, store=None, mode="live"):
        self.said = io.StringIO()
        face = window(self, service)
        with contextlib.redirect_stderr(self.said):
            self.assertIsNotNone(shell.wire_alert(face, self.icon, tray, store or shell._OnceStore(), mode))
        return face

    def show(self, face, service, alert):
        service.now = model(alert)
        with contextlib.redirect_stderr(self.said):
            face.refresh()

    def test_neg_shadow_is_the_default_and_shows_nothing_from_the_window(self):
        store = toast_mod.Store()
        face = window(self, Service())
        shell.wire_alert(face, self.icon, tray, store)
        self.assertEqual((0, 0), (store.asked, self.message.call_count))
        self.assertEqual(("shadow",), tray.MODES)

    def test_neg_an_alert_is_notified_once(self):
        self.live()
        service = Service()
        face = self.wire(service)
        self.assertEqual(1, self.message.call_count)  # the first view came before the icon
        self.show(face, service, OTHER)
        self.assertEqual(2, self.message.call_count)
        self.show(face, service, FIRST)
        self.show(face, service, None)
        self.show(face, service, FIRST)
        self.assertEqual(2, self.message.call_count)
        self.assertEqual("", self.said.getvalue())  # an alert told before is no fault

    def test_neg_only_the_toast_step_is_notified(self):
        self.live()
        service = Service(model({**FIRST, "step": "ring"}))
        face = self.wire(service)
        self.assertEqual(0, self.message.call_count)
        self.show(face, service, FIRST)
        self.assertEqual(1, self.message.call_count)

    def test_neg_a_window_without_a_view_is_not_wired(self):
        for face in (None, NS(), object()):
            self.assertIsNone(shell.wire_alert(face, self.icon, tray, shell._OnceStore()))

    def test_neg_a_refusal_is_said_without_the_words(self):
        self.live()
        self.visible.return_value = False
        self.wire(Service())
        self.assertEqual("alert: not notified, icon_hidden\n", self.said.getvalue())

    def test_neg_a_fault_is_said_without_the_words(self):
        self.said, broken = io.StringIO(), NS(notify=mock.Mock(side_effect=RuntimeError(TEXT)))
        face = window(self, Service())
        with contextlib.redirect_stderr(self.said):
            shell.wire_alert(face, self.icon, broken, shell._OnceStore())
        self.assertEqual("alert: not notified, internal\n", self.said.getvalue())

    def test_neg_a_store_that_raises_after_the_claim_is_not_asked_to_show_again(self):
        self.live()

        def after():
            raise RuntimeError(TEXT)

        service, store = Service(), toast_mod.Store(after=after)
        face = self.wire(service, store)
        store.after = None
        self.show(face, service, None)
        self.show(face, service, FIRST)
        self.assertEqual((2, 0), (store.asked, self.message.call_count))
        self.assertNotIn(TEXT, self.said.getvalue())

    def test_neg_a_second_caller_between_the_check_and_the_show_wins_once(self):
        self.live()
        real = shell._OnceStore()

        class Between:
            def claim(_self, alert_id, channel):
                real.claim(alert_id, channel)  # the other caller was first
                return real.claim(alert_id, channel)

        self.wire(Service(), Between())
        self.assertEqual(0, self.message.call_count)

    def test_race_many_claims_give_one_winner(self):
        for turn in range(50):
            store, gate, won = shell._OnceStore(), threading.Barrier(4, timeout=20), []

            def claim(store=store, gate=gate, won=won, turn=turn):
                gate.wait()
                won.append(store.claim(f"money:{turn}", tray.CHANNEL))

            threads = [threading.Thread(target=claim) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            self.assertEqual([False, False, False, True], sorted(won))
        self.assertIs(True, store.claim("money:x", tray.CHANNEL))  # another alert has its own claim


@T.needs_widgets
class WindowTests(unittest.TestCase):
    """The real FaceWindow.qml over one view."""
    item, go, at, click = (shell2.ShellTests.item, shell2.ShellTests.go, shell2.ShellTests.at, shell2.ShellTests.click)
    _message, _close, tearDown = shell2.ShellTests._message, shell2.ShellTests._close, shell2.ShellTests.tearDown

    def setUp(self):
        shell2.ShellTests.setUp(self)
        self.addCleanup(T.APP.setQuitOnLastWindowClosed, T.APP.quitOnLastWindowClosed())
        T.APP.setQuitOnLastWindowClosed(False)

    def open(self, service, mode="local", address=""):
        self.shut()  # the window setUp made
        self.win, self.face = shell.build(self.engine, service, lambda: 0.0, self.store, shell2.AREAS, 1.0, sample=True)
        self.face.setConnection(mode, address)
        self.win.setProperty("reducedMotion", True)
        self.win.show()
        QTest.qWaitForWindowExposed(self.win)
        self.settle()

    def shut(self):
        self.win.setProperty("quitting", True)
        self.win.close()

    def settle(self):
        self.face.refresh()
        shell2.frame(self, self.win)

    def press(self, name):
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.at(name))

    def test_neg_missing_voice_shows_a_notice(self):
        service = Service()  # its view has no speech at all
        self.open(service)
        self.assertTrue(self.item("alertStrip").isVisible())
        self.assertEqual(TEXT, self.item("alertText").property("text"))
        self.assertGreater(self.item("alertStrip").height(), 0)
        self.assertEqual([], service.spoken())

    def test_neg_no_alert_takes_no_place(self):
        self.open(Service(model(None)))
        self.assertFalse(self.item("alertStrip").isVisible())
        self.assertEqual(0, self.item("alertStrip").height())

    def test_neg_the_window_of_the_other_pc_has_no_button(self):
        self.open(Service(), "remote", "192.168.1.20")
        self.assertTrue(self.item("alertText").isVisible())
        self.assertFalse(self.item("alertSeen").isVisible())

    def test_the_button_says_seen_and_the_strip_goes(self):
        service = Service()
        self.open(service)
        self.press("alertSeen")
        self.assertEqual([{"name": "alert_seen", "alert_id": S.ID}], service.sent)
        self.settle()
        self.assertFalse(self.item("alertStrip").isVisible())

    def mouse(self, act):
        act(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.at("alertSeen"))

    def key(self, key, down, again=False):
        """One key event as Windows sends it; again: the key is held and repeats."""
        kind = QEvent.Type.KeyPress if down else QEvent.Type.KeyRelease
        QCoreApplication.sendEvent(self.win, QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier, "", again))

    def focused(self, service):
        self.open(service)
        self.win.requestActivate()
        self.item("alertSeen").forceActiveFocus(Qt.FocusReason.TabFocusReason)
        self.assertTrue(self.item("alertSeen").property("activeFocus"))

    def swap(self, service, *alerts):
        """The service shows these one after the other; the window has drawn each of them."""
        for alert in alerts:
            service.now = model(alert)
            self.settle()

    def seen(self, service):
        self.assertEqual({"alert_seen"}, {"alert_seen"} | {d["name"] for d in service.sent})
        return [d["alert_id"] for d in service.sent]

    def test_neg_a_click_whose_alert_changed_after_the_press_sends_nothing(self):
        space = Qt.Key.Key_Space
        ways = {"mouse": (lambda: self.mouse(QTest.mousePress), lambda: self.mouse(QTest.mouseRelease)),
                "space": (lambda: self.key(space, True), lambda: self.key(space, False))}
        for name, (press, release) in ways.items():
            for between in ((OTHER,), (None, OTHER)):  # replaced at once, or gone first and then another one
                with self.subTest(name, between=len(between)):
                    service = Service()
                    self.focused(service)
                    press()
                    self.swap(service, *between)
                    release()
                    self.assertEqual([], self.seen(service))
                    self.assertIsNone(self.face.last_refusal, "dropped in the window, not first tried and refused")
                    self.assertEqual(OTHER["text"], self.item("alertText").property("text"))
                    self.press("alertSeen")  # the next press is for the alert that stands there now
                    self.assertEqual([OTHER["id"]], self.seen(service))

    def test_neg_a_key_that_is_held_closes_only_the_alert_it_was_pressed_on(self):
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            with self.subTest(key.name):
                service = Service()
                self.focused(service)
                self.key(key, True)
                for _ in range(3):  # Windows repeats a held key as pairs of press and release
                    self.key(key, True, again=True)
                    self.key(key, False, again=True)
                    self.swap(service, OTHER)
                self.key(key, False)
                self.assertNotIn(OTHER["id"], self.seen(service))
                self.assertIn(self.seen(service), ([S.ID], []))

    def test_neg_a_second_input_while_the_mouse_is_down_does_not_use_up_its_press(self):
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            with self.subTest(key.name):
                service = Service()
                service.after = model(OTHER)  # closing the first one brings the next one at once
                self.focused(service)
                self.mouse(QTest.mousePress)
                self.key(key, True)
                self.key(key, False)
                self.swap(service, OTHER)
                self.mouse(QTest.mouseRelease)
                self.assertNotIn(OTHER["id"], self.seen(service))

    def test_every_key_of_the_button_closes_the_alert_that_stands_there(self):
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            with self.subTest(key.name):
                service = Service()
                self.focused(service)
                self.key(key, True)
                self.key(key, False)
                self.assertEqual([S.ID], self.seen(service))

    def test_the_tray_icon_is_there_while_the_window_is_open(self):
        _show, icon = shell.stow(T.APP, self.win, tray)
        self.addCleanup(icon.hide)
        icon.show()
        self.assertTrue(self.win.isVisible())
        self.assertTrue(icon.isVisible())


class RepeatTests(unittest.TestCase):
    """The ladder part alone: its passes are given the time, no thread, no wait."""
    setUp, part, go, known = S.PartTest.setUp, S.PartTest.part, S.PartTest.go, S.PartTest.known

    def test_neg_seen_stops_the_repeat(self):
        S.ladder_live(self)
        sent = []
        tg = {"chat_id": 7, "redact": lambda text: NS(flagged=False, text=text),
              "client": NS(call=lambda *a, **k: sent.append(a))}
        part = self.part("live", tg=tg)
        attn_ledger.raise_alert(self.ledger, S.ID, "A", S.NOW)
        self.go(part, S.NOW)
        self.assertEqual(1, len(sent))
        self.go(part, S.NOW + attn_plan.TELEGRAM_EVERY_S)
        self.assertEqual(2, len(sent), "an alert nobody saw is said again")
        self.assertTrue(part.seen(S.ID))
        for n in range(2, 6):
            self.go(part, S.NOW + n * attn_plan.TELEGRAM_EVERY_S)
        self.assertEqual(2, len(sent))
        self.assertIsNone(part.shown())


@T.needs_widgets
class LadderTests(S.HostCase):
    """The host that service_host.build makes, the ladder on it, and the windows of both PCs."""
    patch, live = _Tray.patch, _Tray.live

    def setUp(self):
        super().setUp()
        _Tray.setUp(self)
        S.ladder_live(self)
        self.live()
        self.sent = []

    def host(self, **more):
        """A host whose ladder has a phone to write to: a list in this test, no network."""
        tg = {"chat_id": 7, "redact": lambda text: NS(flagged=False, text=text),
              "client": NS(call=lambda *a, **k: self.sent.append(a))}
        real = service_host._Attention
        with mock.patch.object(service_host, "_Attention",
                               lambda root, parts, jobs, _tg, say=None: real(root, parts, jobs, tg, say)):
            run = self.up("live", **more)
        self.urgent(run, step="toast")
        self.assertTrue(S.until(lambda: (run.local_view().alert or {}).get("step") == "toast"))
        return run

    def face(self, run):
        made = window(self, run.service)
        store = toast_mod.Store()
        shell.wire_alert(made, self.icon, tray, store, "live")
        return made, store

    def state(self, run):
        return attn_ledger.load(run.ledger)[S.ID].state

    def test_ladder_end_to_end_on_service_host_build(self):
        run = self.host()
        self.assertTrue(S.until(lambda: self.sent), "the phone comes first")
        face, store = self.face(run)
        self.assertEqual(S.ID, face.alert["id"])
        self.assertIs(True, face.alert["canSee"])
        self.assertEqual("needs_you", run.local_view().ring)
        self.assertEqual(1, self.message.call_count)
        self.assertEqual({(S.ID, tray.CHANNEL)}, store.taken)
        face.refresh()
        self.assertEqual(1, self.message.call_count, "the same alert is one notification")
        face.alertSeen(S.ID)
        self.assertEqual("seen", self.state(run))
        self.assertTrue(S.until(lambda: run.local_view().alert is None))
        face.refresh()
        self.assertEqual({}, face.alert)
        self.assertEqual(("idle", None), (run.remote_view().ring, run.remote_view().alert))

    def test_neg_the_shipped_mode_shows_nothing_in_the_window(self):
        run = self.up()
        self.urgent(run)
        face = window(self, run.service)
        shell.wire_alert(face, self.icon, tray, toast_mod.Store())
        self.assertEqual({}, face.alert)
        self.message.assert_not_called()

    def test_race_two_windows_of_this_pc_say_seen_once(self):
        run = self.host()
        gate, answers = threading.Barrier(2, timeout=20), []

        def press():
            gate.wait()
            answers.append(run.service.send({"name": "alert_seen", "alert_id": S.ID}, port.LOCAL_DEVICE))

        both = [threading.Thread(target=press, daemon=True) for _ in range(2)]
        for one in both:
            one.start()
        for one in both:
            one.join(20)
        self.assertEqual({port.Command, port.Refusal}, {type(a) for a in answers})
        self.assertEqual("seen", self.state(run))

    def post(self, run, peer, key):
        conn = parity_mod.FakeConn(S.req("POST", "/command", wire.encode_command(
            port.Command("alert_seen", alert_id=S.ID)), key))
        run.servers[0].handle_connection(conn, peer)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), body

    def test_the_window_of_this_pc_may_say_seen_over_the_loopback(self):
        saved = {}
        run = self.host(store=lambda: NS(
            load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
            save=lambda key: saved.__setitem__("key", key), save_address=lambda *_a: None))
        status, _body = self.post(run, net_server.LOOPBACK, saved["key"])
        self.assertEqual(200, status)
        self.assertEqual("seen", self.state(run))

    def test_neg_the_nitro_sees_the_alert_and_may_not_close_it(self):
        run = self.host()
        self.assertEqual(S.ID, run.remote_view().alert["id"])
        _status, body = run.ask(S.req("POST", "/command", wire.encode_command(
            port.Command("alert_seen", alert_id=S.ID)), run.key))
        self.assertIn(b"local_only", body)
        self.assertNotEqual("seen", self.state(run))


@T.needs_widgets
class MainTests(unittest.TestCase):
    """shell.main itself, in the harness of test_wintray2: fake window and icon."""
    setUp, running = T.InstanceTests.setUp, T.InstanceTests.running

    def test_neg_the_real_start_wires_the_shown_icon_in_shadow(self):
        shown, start = mock.Mock(talkAvailable=False), shell.main  # talkAvailable: no real hotkey is taken

        def main(argv):
            """shell.main; the harness builds no face, so its fake build gets this one."""
            bare = shell.build
            with mock.patch.object(shell, "build", lambda *a, **k: (bare(*a, **k)[0], shown)):
                return start(argv)
        with mock.patch.object(shell, "wire_alert") as wired, mock.patch.object(shell, "main", main):
            code, win, icon, _err = self.running(lambda _win, icon: icon.hide.assert_not_called())
        self.assertEqual(0, code)
        wired.assert_called_once()
        face, given, module, store = wired.call_args.args  # no fifth: the mode stays the default
        self.assertIs(shown, face, "the face that build made, not None and not another one")
        self.assertEqual((icon, tray), (given, module))
        self.assertEqual({}, wired.call_args.kwargs)
        self.assertIsInstance(store, shell._OnceStore)
        icon.show.assert_called_once_with()  # the icon is there while the window is open
        win.show.assert_called_once_with()
        self.assertEqual("shadow", inspect.signature(shell.wire_alert).parameters["mode"].default)
