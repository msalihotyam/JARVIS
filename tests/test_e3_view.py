"""E3VIEW1: the open alert in the window: its words, the "Gördüm" button and the tray notification; then the whole ladder.

Nothing here has a voice: attn_plan (E3NIGHT1) has no voice step in the room, so the voice tests of the map pin that
an alert never asks for speech. Live is not reachable in the product; the cases that need it open it by a patch.
"""
import contextlib
import gc
import inspect
import io
import re
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from tests import test_wintray2 as T                                         # first: it sets the Qt platform
from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, QPoint, QPointF, QRectF, Qt, QThread, QUrl
from PySide6.QtGui import QImage, QKeyEvent
from PySide6.QtQml import QQmlComponent, QQmlEngine, QQmlProperty
from PySide6.QtTest import QTest
from shiboken6 import isValid

from jarvis import attn_ledger, attn_plan
from jarvis.dora_shot import Ask
from jarvis.face import net_client, net_server, port, service_host, shell, shot_attach, tray, view, wire
from tests import test_e3_service as S
from tests import test_e3_toast as toast_mod
from tests import test_face_host_parity as parity_mod
from tests import test_face_shell2 as shell2
from tests.loose_wrappers import class_name, has_property, loose_metaobjects

TEXT = "Acil: veri kaybı riski var."
FIRST = {"id": S.ID, "tier": "A", "text": TEXT, "step": "toast"}
OTHER = {"id": "money:1", "tier": "A", "text": "Acil: parayla ilgili bir durum var.", "step": "toast"}


def model(alert=FIRST, link="ok", ring=None):
    return port.ViewModel((), ring or ("needs_you" if alert else "idle"), "", "yazili", "normal", link=link, alert=alert)


def told(sent_ids=(), **more):
    """E3SEEN3: the view of a service that knows the second PC's "Gördüm": it names the sent ids."""
    got = model(**more)
    object.__setattr__(got, "sent_ids", sent_ids)
    return got


def odd(alert):
    """A view that the port would never let through."""
    got = model(None)
    object.__setattr__(got, "alert", alert)
    return got


FAR = "192.168.1.20"  # the Predator, as the Nitro's window names it
NEVER = 2 ** 31 - 1  # ms
KEYS = (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space)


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


class Attaching(Service):
    """The same service with everything that opens a menu: it takes pictures and it has models to choose from."""

    def upload(self, kind, name, data):
        return "blob-1"

    def brain_pick(self):
        return {"family": view._BRAIN_FAMILIES[0], "effort": "",
                "menu": {family: list(view._BRAIN_EFFORTS) for family in view._BRAIN_FAMILIES}}


def box(item):
    return QRectF(item.mapToScene(QPointF(0, 0)), item.mapToScene(QPointF(item.width(), item.height())))


def places(area):
    """Points on every part of the area, its edges too."""
    x, y, right, bottom = area.left() + 1, area.top() + 1, area.right() - 1, area.bottom() - 1
    return [QPoint(round(x + (right - x) * i / 4), round(y + (bottom - y) * j / 4)) for j in range(5) for i in range(5)]


QML = Path(shell.__file__).parent / "qml"
# Every place in the QML where one thing can be laid over another: file -> its lines, in order. A new one fails
# test_neg_no_click_on_an_overlay_reaches_the_button: can it lie over the alert? Then give it a row in overlays().
OVER = {
    "BlockMenu.qml": ["Popup {"],
    "BlockView.qml": ["Popup {"],
    "BoardTab.qml": ["parent: tab"],                       # the focus frame of the board
    "Composer.qml": ["parent: bar", "z: 2"],               # the attach menu
    "FaceWindow.qml": ["z: 1",                             # the ring; the panel is off under it
                       "Popup {", "Popup {",               # the control popup, the drawer
                       "parent: win.railFits ? panel : drawer.contentItem",
                       "parent: win.paneFits ? panel : drawer.contentItem",
                       "parent: paneScroll", "BlockView {", "parent: readingSlot", "BlockMenu {", "parent: panel",
                       "parent: readingSlot",              # the card: test_neg_the_open_card_never_lies_over_the_button
                       "FileDialog {", "FileDialog {"],    # windows of their own
    "Header.qml": ["Popup {", "parent: brainChip"],        # the brain menu
    "IconButton.qml": ["ToolTip.visible: area.containsMouse"],
    "ReadingView.qml": ["z: 1"],                           # inside the reading area
    "RingWindow.qml": ["Menu {"],                          # the window of the ring, no panel there
    "TopicRail.qml": ["z: 1"],                             # inside the rail
}
OVER_LINE = re.compile(r"(?:\w+\.)?(?:\w*(?:Popup|Menu|Drawer|Dialog|ToolTip)|BlockView)\s*\{|parent:|z:\s*[^-\s]|ToolTip\.visible:")


def over_lines(folder=QML):
    found = {}
    for path in sorted(folder.glob("*.qml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            code = line.split("//")[0].strip()
            if OVER_LINE.match(code):
                found.setdefault(path.name, []).append(code)
    return found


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
        for mode, address, can, now in (("local", "", True, model()), ("remote", view.LOCAL_ADDRESS, True, model()),
                                        ("remote", "192.168.1.20", False, model()),
                                        ("remote", "192.168.1.20", True, told())):  # E3SEEN3: its service knows it
            with self.subTest(mode=mode, address=address, sent_ids=now.sent_ids):
                service = Service(now)
                face = window(self, service, mode, address)
                self.assertEqual({"id": S.ID, "text": TEXT, "step": "toast", "canSee": can}, dict(face.alert))
                face.alertSeen(S.ID)
                self.assertEqual([{"name": "alert_seen", "alert_id": S.ID}] if can else [], service.sent)
                self.assertEqual(None if can else "not_local", getattr(face.last_refusal, "reason", None))

    def closed(self, face, service):
        """No button, and the press is refused before the service hears of it."""
        self.assertEqual((TEXT, False), (face.alert["text"], face.alert["canSee"]))
        face.alertSeen(S.ID)
        self.assertEqual(("not_local", []), (face.last_refusal.reason, service.sent))

    def test_neg_an_older_service_shows_no_button(self):
        for sent_ids in (None, [], "", 0, False, {}):
            with self.subTest(repr(sent_ids)):
                service = Service(told(sent_ids))
                self.closed(window(self, service, "remote", FAR), service)

    def test_neg_an_unpaired_window_shows_no_button(self):
        class Text(str):
            pass

        for mode in ("unpaired", "sample", "", None, 7, "Remote", Text("remote")):
            with self.subTest(repr(mode)):
                service = Service(told())
                self.closed(window(self, service, mode, FAR), service)
        service = mock.Mock(spec=["view", "send"], **{"view.return_value": port.Refusal("unpaired")})
        face = window(self, service, "remote", FAR)
        self.assertEqual({}, face.alert)
        face.alertSeen(S.ID)
        self.assertEqual("not_local", face.last_refusal.reason)
        service.send.assert_not_called()

    def test_neg_nothing_else_opens_for_the_second_pc(self):
        service = Service(told())
        face = window(self, service, "remote", FAR)
        self.assertIs(True, face.alert["canSee"])
        self.assertIs(False, face._own_window())
        face.cardTap("card-1", "approve")
        self.assertEqual(("not_local", []), (face.last_refusal.reason, service.sent))
        face.alertSeen("money:1")
        self.assertEqual(("unknown_alert", []), (face.last_refusal.reason, service.sent), "only the shown alert")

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
        self.assertEqual(("shadow", "live"), tray.MODES)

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
class LooseWrapperTests(unittest.TestCase):
    """FLAKE12: tests/loose_wrappers.py over a small QML object."""
    QML = b"import QtQuick\nItem { property var opener: null; property int count: 3; signal told }"

    def setUp(self):
        gc.collect()
        gc.disable()
        self.addCleanup(gc.enable)
        self.addCleanup(gc.collect)  # what a test here leaves on purpose is gone before the next one
        self.engine = QQmlEngine()
        self.component = QQmlComponent(self.engine)
        self.component.setData(self.QML, QUrl())
        self.obj = self.component.create()
        self.assertIsNotNone(self.obj, self.component.errorString())
        self.before = loose_metaobjects()

    def test_neg_the_helper_leaves_no_loose_wrapper(self):
        for name in ("opener", "count", "absent"):
            has_property(self.obj, name)
            self.assertEqual(self.before, loose_metaobjects(), name)
        class_name(self.obj)
        self.assertEqual(self.before, loose_metaobjects(), "class_name")

    def test_neg_a_loose_wrapper_is_seen(self):
        self.obj.metaObject().className()
        self.assertEqual(len(self.before) + 1, len(loose_metaobjects()))

    def test_neg_a_window_test_that_leaves_a_wrapper_is_red(self):
        case = WindowTests("tearDown")
        with mock.patch.object(WindowTests, "loose", len(self.before), create=True), \
                mock.patch.object(shell2.ShellTests, "tearDown") as closed:
            case.tearDown()  # nothing left: green
            self.obj.metaObject().className()
            self.assertRaisesRegex(AssertionError, "wrappers left behind", case.tearDown)
        self.assertEqual(2, closed.call_count)  # the window is closed in both cases

    def test_neg_the_metaobject_of_a_python_type_stays_valid(self):
        self.assertEqual("QObject", class_name(QObject()))
        self.assertTrue(isValid(QObject.staticMetaObject))

    def test_the_helper_finds_a_qml_property_and_a_class(self):
        for name, there in (("opener", True), ("count", True), ("width", True), ("absent", False), ("told", False)):
            self.assertIs(there, has_property(self.obj, name), name)
            self.assertEqual(there, self.obj.metaObject().indexOfProperty(name) >= 0, name)  # as it was asked before
        self.assertRegex(class_name(self.obj), r"^QQuickItem_QML_\d+$")


@T.needs_widgets
class WindowTests(unittest.TestCase):
    """The real FaceWindow.qml over one view."""
    item, go, at, click = (shell2.ShellTests.item, shell2.ShellTests.go, shell2.ShellTests.at, shell2.ShellTests.click)
    _message, _close = shell2.ShellTests._message, shell2.ShellTests._close

    @classmethod
    def setUpClass(cls):
        """FLAKE12: no collector during a test, so tearDown sees every wrapper the test left. It is not in setUp:
        test_face_settings_qml borrows that one."""
        gc.collect()
        gc.disable()
        cls.addClassCleanup(gc.enable)
        cls.loose = len(loose_metaobjects())

    def tearDown(self):
        loose = loose_metaobjects()
        try:
            shell2.ShellTests.tearDown(self)
        finally:
            gc.collect()
        self.assertLessEqual(len(loose), self.loose, f"QMetaObject wrappers left behind: {sorted(set(loose))[:5]}")

    def setUp(self):
        shell2.ShellTests.setUp(self)
        self.addCleanup(T.APP.setQuitOnLastWindowClosed, T.APP.quitOnLastWindowClosed())
        T.APP.setQuitOnLastWindowClosed(False)

    def open(self, service, mode="local", address=""):
        self.shut()  # the window setUp made
        self.win, self.face = shell.build(self.engine, service, lambda: 0.0, self.store, shell2.AREAS, 1.0, sample=True)
        self.face.setConnection(mode, address)
        self.win.setProperty("reducedMotion", True)
        self.item("alertSeen").setProperty("standMs", NEVER)  # no real time arms the button: stand() does
        self.win.show()
        QTest.qWaitForWindowExposed(self.win)
        self.settle()

    def shut(self):
        self.win.setProperty("quitting", True)
        self.win.close()

    def settle(self):
        self.face.refresh()
        shell2.frame(self, self.win)

    def armed(self):
        return self.item("alertSeen").property("enabled")

    def stand(self):
        """The alert that is drawn now has stood there for the whole time: the clock of the button, moved by hand."""
        button = self.item("alertSeen")
        button.setProperty("standMs", 0)
        self.assertTrue(shell2.wait_until(self.armed, shell2.CHECK_FLOOR_MS), "the button was never armed")
        button.setProperty("standMs", NEVER)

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

    def test_the_button_of_the_other_pc_says_seen_and_the_strip_goes(self):
        service = Service(told())
        self.open(service, "remote", FAR)
        self.stand()
        self.assertTrue(self.item("alertSeen").isVisible())
        self.press("alertSeen")
        self.assertEqual([{"name": "alert_seen", "alert_id": S.ID}], service.sent)
        self.settle()
        self.assertFalse(self.item("alertStrip").isVisible())

    def test_the_button_says_seen_and_the_strip_goes(self):
        service = Service()
        self.open(service)
        self.stand()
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
        self.stand()
        self.assertTrue(self.item("alertSeen").property("activeFocus"))

    def swap(self, service, *alerts):
        """The service shows these one after the other; the window has drawn each of them."""
        for alert in alerts:
            service.now = model(alert)
            self.settle()

    def undrawn(self, service, *alerts):
        """The same without a frame: the screen still shows what stood there before."""
        for alert in alerts:
            service.now = model(alert)
            self.face.refresh()

    def seen(self, service):
        self.assertEqual({"alert_seen"}, {"alert_seen"} | {d["name"] for d in service.sent})
        return [d["alert_id"] for d in service.sent]

    def queue(self):
        """Closing the first alert brings the next one at once."""
        service = Service()
        service.after = model(OTHER)
        self.focused(service)
        return service

    def tap(self, key):
        self.key(key, True)
        self.key(key, False)

    def tap_mouse(self):
        self.mouse(QTest.mousePress)
        self.mouse(QTest.mouseRelease)

    def inputs(self):
        """name -> (down, up) of every way to use the button."""
        ways = {key.name: (lambda key=key: self.key(key, True), lambda key=key: self.key(key, False)) for key in KEYS}
        return ways | {"mouse": (lambda: self.mouse(QTest.mousePress), lambda: self.mouse(QTest.mouseRelease))}

    def test_neg_an_alert_that_has_not_stood_there_takes_no_input(self):
        """F5: the refresh brings the next alert, the input comes before the next frame, or after it but too soon."""
        for change in (self.undrawn, self.swap):
            for name, (down, up) in self.inputs().items():
                with self.subTest(name, change=change.__name__):
                    service = Service()
                    self.focused(service)
                    change(service, OTHER)
                    self.assertFalse(self.armed())
                    down()
                    up()
                    self.assertEqual([], self.seen(service))
                    self.assertIsNone(self.face.last_refusal, "dropped in the window, not first tried and refused")
                    self.stand()
                    self.assertEqual([], self.seen(service))
                    down()
                    up()
                    self.assertEqual([OTHER["id"]], self.seen(service))

    def test_neg_a_double_click_or_double_key_closes_only_the_first_alert(self):
        """F9: nobody has read the second one. It needs its own time on the screen, then the same input closes it."""
        for name, (down, up) in self.inputs().items():
            with self.subTest(name):
                service = self.queue()
                for _ in range(3):
                    down()
                    up()
                    self.face.refresh()  # the window hears at once that the first one is closed
                self.assertEqual([S.ID], self.seen(service))
                self.assertEqual(OTHER["text"], self.item("alertText").property("text"))
                shell2.frame(self, self.win)
                down()
                up()
                self.assertEqual([S.ID], self.seen(service))
                self.stand()
                down()
                up()
                self.assertEqual([S.ID, OTHER["id"]], self.seen(service))

    def test_neg_the_double_click_of_windows_closes_only_the_first_alert(self):
        service = self.queue()
        self.tap_mouse()
        self.face.refresh()
        self.mouse(QTest.mouseDClick)  # press, release, double click, release as Windows sends them
        self.assertEqual([S.ID], self.seen(service))

    def test_neg_a_press_ends_when_the_alert_changes(self):
        """F7: also when the same alert is back at the release, and when the new one has stood there long enough."""
        for name, (down, up) in self.inputs().items():
            if name in ("Key_Return", "Key_Enter"):
                continue  # these act at the press: nothing is open between press and release
            for between in ((OTHER,), (None, OTHER), (OTHER, FIRST), (None, FIRST)):
                for change, late in ((self.undrawn, False), (self.swap, False), (self.swap, True)):
                    ids = [a and a["id"] for a in between]
                    with self.subTest(name, between=ids, change=change.__name__, late=late):
                        service = Service()
                        self.focused(service)
                        down()
                        change(service, *between)
                        if late:
                            self.stand()
                        up()
                        self.assertEqual([], self.seen(service))
                        self.assertIsNone(self.face.last_refusal, "dropped in the window, not first tried and refused")
                        if not late:
                            self.stand()
                        down()  # the next press is for the alert that stands there now
                        up()
                        self.assertEqual([between[-1]["id"]], self.seen(service))

    def test_neg_a_key_that_is_held_closes_only_the_alert_it_was_pressed_on(self):
        for key in KEYS:
            for early in (False, True):  # early: the next alert comes before the key repeats for the first time
                with self.subTest(key.name, early=early):
                    service = Service()
                    self.focused(service)
                    self.key(key, True)
                    for turn in range(3):  # Windows repeats a held key as pairs of release and press
                        if turn or not early:
                            self.key(key, False, again=True)
                            self.key(key, True, again=True)
                        self.swap(service, OTHER)
                        self.stand()
                    self.key(key, False)
                    dropped = early and key == Qt.Key.Key_Space  # it acts when it comes up
                    self.assertEqual([] if dropped else [S.ID], self.seen(service))

    def test_neg_a_second_input_during_the_first_never_reaches_the_next_alert(self):
        """F6, F8: mouse down on the first alert, dragged out or not, the next one comes, a key, the mouse comes up."""
        for key in KEYS:
            for out in (False, True):
                for late in (False, True):
                    with self.subTest(key.name, out=out, late=late):
                        service = Service()
                        self.focused(service)
                        self.mouse(QTest.mousePress)
                        if out:
                            QTest.mouseMove(self.win, self.at("alertText"))
                        self.swap(service, OTHER)
                        self.key(key, True)
                        if out:
                            QTest.mouseMove(self.win, self.at("alertSeen"))
                        if late:
                            self.stand()
                        self.mouse(QTest.mouseRelease)
                        self.assertEqual([], self.seen(service))
                        self.key(key, False)
                        self.assertEqual([], self.seen(service))

    def test_neg_a_second_input_that_closes_the_first_alert_ends_the_press(self):
        for key in KEYS:
            with self.subTest(key.name):
                service = self.queue()
                self.mouse(QTest.mousePress)
                self.tap(key)
                self.assertEqual([S.ID], self.seen(service))
                self.face.refresh()
                self.stand()
                self.mouse(QTest.mouseRelease)
                self.assertEqual([S.ID], self.seen(service))

    def test_every_key_of_the_button_closes_the_alert_that_stands_there(self):
        for key in KEYS:
            with self.subTest(key.name):
                service = Service()
                self.focused(service)
                self.tap(key)
                self.assertEqual([S.ID], self.seen(service))

    def test_the_time_is_700_ms_and_until_then_the_button_is_dimmed_in_its_place(self):
        self.assertEqual(700, self.item("alertSeen").property("standMs"))
        self.open(Service())
        button, place = self.item("alertSeen"), self.at("alertSeen")
        text = self.item("alertText").width()
        self.assertEqual((False, True, self.win.property("dim")),
                         (self.armed(), button.isVisible(), button.property("opacity")))
        self.stand()
        self.assertEqual((1, place, text),
                         (button.property("opacity"), self.at("alertSeen"), self.item("alertText").width()))

    def clock(self):
        return next(c for c in self.item("alertSeen").children() if c.property("elapsedTime") is not None)

    def test_neg_the_time_starts_at_the_frame_that_drew_the_alert(self):
        service = Service()
        self.open(service)
        clock = self.clock()
        self.assertTrue(shell2.wait_until(lambda: clock.property("running"), shell2.CHECK_FLOOR_MS))
        self.undrawn(service, OTHER)
        self.assertFalse(clock.property("running"), "the clock of the first alert goes on")
        self.win.frameSwapped.emit()  # this frame was under way when the alert changed
        self.assertFalse(clock.property("running"), "it counts from a frame that shows the first alert")
        self.win.frameSwapped.emit()
        self.assertTrue(clock.property("running"))

    def test_neg_a_window_that_froze_does_not_arm_the_button(self):
        """While the window is frozen nobody gets an answer, and the clicks of that time wait: the freeze is no standing."""
        self.open(Service())
        button, clock, armed = self.item("alertSeen"), self.clock(), []
        self.assertTrue(shell2.wait_until(lambda: clock.property("running"), shell2.CHECK_FLOOR_MS))
        clock.triggered.connect(lambda: armed.append(self.armed()))
        button.setProperty("standMs", 700)
        QThread.msleep(900)
        self.assertTrue(shell2.wait_until(lambda: armed, shell2.CHECK_FLOOR_MS))
        self.assertFalse(armed[0], "the first frame after the freeze armed it")

    def test_neg_the_time_of_one_alert_does_not_count_for_the_next(self):
        service = Service()
        self.open(service)
        button = self.item("alertSeen")
        self.assertTrue(shell2.wait_until(lambda: button.property("stoodMs") > 500, shell2.CHECK_FLOOR_MS))
        before, times = button.property("stoodMs"), []
        button.stoodMsChanged.connect(lambda: times.append(button.property("stoodMs")))
        self.swap(service, OTHER)
        self.assertTrue(shell2.wait_until(lambda: any(t < before for t in times), shell2.CHECK_FLOOR_MS),
                        "it went on from the first alert")
        button.setProperty("standMs", 100)  # and it counts milliseconds: nobody moves the clock here
        self.assertTrue(shell2.wait_until(self.armed, shell2.CHECK_FLOOR_MS))

    def layer(self, prop, act):
        """Open or close the popup that has this property: the drawer (opener) or the menu of a table (wantX)."""
        found = [o for o in self.win.findChildren(QObject) if has_property(o, prop)]
        self.assertEqual(1, len(found))
        self.assertTrue(QMetaObject.invokeMethod(found[0], act))
        self.assertEqual(act == "open", found[0].property("visible"))
        return found[0]

    def test_neg_a_double_click_that_closes_the_menu_over_an_alert_does_not_close_the_alert(self):
        service = Service(model(None))
        self.open(service)
        menu = self.layer("wantX", "open")  # at the top left, away from the button: a click there closes it
        self.swap(service, FIRST)
        self.item("alertSeen").setProperty("standMs", 0)
        for _ in range(6):
            shell2.frame(self, self.win)
        self.assertFalse(self.armed())
        self.item("alertSeen").setProperty("standMs", NEVER)
        self.mouse(QTest.mouseDClick)
        self.assertFalse(menu.property("visible"))
        self.assertEqual([], self.seen(service))
        self.stand()  # now it is on the screen, and the button works
        self.mouse(QTest.mouseClick)
        self.assertEqual([S.ID], self.seen(service))

    def test_neg_an_alert_nobody_could_see_was_not_on_the_screen(self):
        ways = {"hidden": (lambda: self.win.hide(), lambda: self.win.show()),
                "ring": (lambda: self.win.setProperty("shellState", "ring"),
                         lambda: self.win.setProperty("shellState", "reader")),
                "drawer": (lambda: self.layer("opener", "open"), lambda: self.layer("opener", "close")),
                "block menu": (lambda: self.layer("wantX", "open"), lambda: self.layer("wantX", "close")),
                "attach menu": (self.attach, self.attach),
                **{name: (lambda name=name: QMetaObject.invokeMethod(self.child(name), "open"),
                          lambda name=name: QMetaObject.invokeMethod(self.child(name), "close"))
                   for name in ("attachFileDialog", "exportDialog")},
                # the ring while its picture still moves: drawn, but it takes no input (last: this ends the binding)
                "panel off": (lambda: self.item("panel").setProperty("enabled", False),
                              lambda: self.item("panel").setProperty("enabled", True))}
        for name, (away, back) in ways.items():
            with self.subTest(name):
                service = Attaching()
                self.focused(service)
                away()
                self.assertFalse(self.armed())
                back()
                self.assertFalse(self.armed())
                self.stand()
                self.assertEqual([], self.seen(service))

    def asked(self, service, area=shell2.AREAS[0]):
        """The window while a screenshot waits for its answer: the first row of the attach menu is off."""
        def image():
            return QImage(8, 8, QImage.Format.Format_RGB32)
        with mock.patch.object(shell2, "AREAS", [area]), mock.patch.object(shot_attach, "_settle_once", lambda: None):
            self.open(service)
        with mock.patch("jarvis.dora_shot.look", lambda *_: Ask("dora", "Dora")), \
                mock.patch.object(shot_attach, "screen_of", lambda _window: image):
            self.face.attachScreenshot()
            self.assertTrue(shell2.wait_until(lambda: self.face.shotQuestion != "", shell2.CHECK_FLOOR_MS))
        self.settle()

    def test_neg_a_click_on_the_row_that_is_off_does_not_close_the_alert_under_it(self):
        service = Attaching()
        self.asked(service)
        self.stand()
        self.press("attachButton")
        shell2.frame(self, self.win)
        row = self.item("attachShot")
        self.assertTrue(self.item("attachMenu").isVisible())
        self.assertFalse(row.isEnabled())
        both = box(row).intersected(box(self.item("alertSeen")))
        self.assertGreater(min(both.width(), both.height()), 10, "the row does not lie over the button")
        for act in (QTest.mouseClick, QTest.mouseDClick):
            act(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, both.center().toPoint())
            self.assertEqual([], self.seen(service))
        self.assertTrue(self.item("attachMenu").isVisible())
        self.attach()  # the menu goes; the alert has to stand there again
        self.assertFalse(self.item("attachMenu").isVisible())
        self.assertFalse(self.armed())
        self.stand()
        self.mouse(QTest.mouseClick)
        self.assertEqual([S.ID], self.seen(service))

    def test_neg_the_attach_menu_takes_every_press_and_the_pointer(self):
        """Whatever lies under the menu gets nothing: here a second area that would take every button."""
        self.asked(Attaching())
        part = QQmlComponent(self.engine)
        part.setData(b"import QtQuick\nMouseArea { property int taken: 0; anchors.fill: parent; hoverEnabled: true;"
                     b" acceptedButtons: Qt.AllButtons; onPressed: taken += 1 }", QUrl())
        under = part.create()
        self.assertIsNotNone(under, part.errorString())
        under.setParentItem(self.item("alertStrip"))
        buttons = (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton, Qt.MouseButton.MiddleButton)
        self.press("attachButton")
        shell2.frame(self, self.win)
        menu, row = box(self.item("attachMenu")), box(self.item("attachShot"))
        off = menu.intersected(box(under))
        off.setBottom(min(off.bottom(), row.bottom()))  # the row that is off; the next one opens a file dialog
        edge = QPoint(round(off.left()) + 40, round(menu.bottom()) - 2)  # under the last row there is only the menu
        for point in [*places(off), edge]:
            for button in buttons:
                QTest.mouseMove(self.win, point)
                self.assertFalse(under.property("containsMouse"), point)
                QTest.mouseClick(self.win, button, Qt.KeyboardModifier.NoModifier, point)
                self.assertEqual(0, under.property("taken"), (button, point))
        self.press("attachButton")
        for count, button in enumerate(buttons, 1):  # and without the menu it does take them
            QTest.mouseClick(self.win, button, Qt.KeyboardModifier.NoModifier, off.center().toPoint())
            self.assertEqual(count, under.property("taken"))

    def popup(self, prop):
        """The one popup with this object name, or else with this property."""
        found = [o for o in self.win.findChildren(QObject) if o.inherits("QQuickPopup")
                 and (o.objectName() == prop or has_property(o, prop))]
        self.assertEqual(1, len(found), prop)
        return found[0]

    def overlays(self):
        """name -> the popup, or None for the attach menu."""
        return {"drawer": self.popup("opener"), "block menu": self.popup("wantX"), "attach menu": None,
                "brain menu": self.popup("brainMenu"), "control popup": self.popup("ctlPopup"),
                "block view": self.popup("blockView")}

    def test_neg_no_click_on_an_overlay_reaches_the_button(self):
        """The button is set armed by hand under each overlay, so only the overlay itself keeps the click away."""
        self.assertEqual(OVER, over_lines(), "a new overlay: see OVER")
        service = Attaching()
        self.asked(service, (0, 0, 640, 400))  # the smallest window: everything lies over everything
        layers, button = self.overlays(), self.item("alertSeen")
        known = {popup for popup in layers.values() if popup is not None}
        self.assertEqual(["ringMenu"], [o.objectName() for o in self.win.findChildren(QObject)  # in the ring's window
                                        if o.inherits("QQuickPopup") and o not in known])
        files = self.child("attachFileDialog")
        for name, popup in layers.items():
            def act(what):
                if popup is None:
                    self.item("attachMenu").setProperty("shown", what == "open")
                else:
                    QMetaObject.invokeMethod(popup, what)
                shell2.frame(self, self.win)
            with self.subTest(name):
                service.sent.clear()
                service.now = model()
                self.settle()
                target = box(button)
                if name == "block menu":  # it opens where the pointer was
                    popup.setProperty("wantX", target.left())
                    popup.setProperty("wantY", target.top())
                self.stand()
                act("open")
                self.assertFalse(self.armed())
                own = self.item("attachMenu") if popup is None else popup.property("contentItem").parentItem()
                modal = popup is not None and popup.property("modal")
                over = target if modal else target.intersected(box(own))  # a modal one lies over the whole window
                self.assertGreater(min(over.width(), over.height()), 10)
                for point in places(over):
                    act("open")
                    button.setProperty("armedId", S.ID)
                    self.assertTrue(self.armed())
                    QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
                    self.assertNotIn("alert_seen", [d["name"] for d in service.sent], point)
                    QMetaObject.invokeMethod(files, "close")
                act("close")

    def test_neg_the_open_card_never_lies_over_the_button(self):
        """The card is no popup: it stays in the reading room, so the alert keeps its button in every window."""
        for area in ((0, 0, 640, 400), shell2.AREAS[0]):
            with self.subTest(area):
                service = Attaching()
                self.asked(service, area)
                service.now = model()
                object.__setattr__(service.now, "holo", {"kind": "text", "title": "rapor.md", "text": "satır\n\n" * 400})
                self.settle()
                self.assertTrue(shell2.wait_until(lambda: self.item("holoRoot").property("shown"), shell2.CHECK_FLOOR_MS))
                card, button = box(self.item("holoRoot")), box(self.item("alertSeen"))
                self.assertGreater(min(card.width(), card.height()), 10)
                self.assertFalse(card.intersects(button), (card, button))
                service.sent.clear()
                self.stand()
                for point in places(card):
                    if point.y() < card.bottom() - 2 and not box(self.item("holoClose")).contains(QPointF(point)):
                        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
                self.assertEqual([], service.sent)
                self.press("alertSeen")
                self.assertEqual(["alert_seen"], [d["name"] for d in service.sent])

    def child(self, name):
        """A dialog is no item: found by its object name among all objects of the window."""
        return next(o for o in self.win.findChildren(QObject) if o.objectName() == name)

    def attach(self):
        """The attach button, and the pointer leaves it: its tooltip lies in the window too."""
        self.press("attachButton")
        QTest.mouseMove(self.win, self.at("alertText"))

    def cleared(self, service):
        """A new alert that has stood there; nothing has been sent and no pointer rests on anything."""
        service.sent.clear()
        service.now = model()
        QTest.mouseMove(self.win, self.at("alertText"))
        self.settle()

    def twice(self, point):
        """A double click as Windows sends it; the window draws what the first click did before the second comes."""
        left, none = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        QTest.mouseClick(self.win, left, none, point)
        for _ in range(3):
            shell2.frame(self, self.win)
        QTest.mouseDClick(self.win, left, none, point)

    def test_neg_a_double_click_on_cancel_while_a_picture_waits_does_not_close_the_alert(self):
        """The first click takes the row of the question away, and the button comes under the pointer."""
        service = Attaching()
        self.asked(service)
        self.stand()
        cancel, before = box(self.item("shotCancel")), box(self.item("alertSeen"))
        moved = self.footer_after_cancel()
        reach = cancel.intersected(before.translated(0, moved))
        self.assertGreater(min(reach.width(), reach.height()), 2, "the button does not come under the pointer")
        for point in places(reach)[6:19:4]:
            with self.subTest(point=point):
                self.asked(service)
                self.cleared(service)
                self.stand()
                self.twice(point)
                self.assertEqual("", self.face.shotQuestion)
                self.assertTrue(box(self.item("alertSeen")).contains(point.toPointF()), "it is not under the pointer")
                self.assertEqual([], [d for d in service.sent if d["name"] == "alert_seen"])
                self.stand()  # it has stood there: now the click is for it
                QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
                self.assertEqual([S.ID], [d["alert_id"] for d in service.sent if d["name"] == "alert_seen"])

    def footer_after_cancel(self):
        """How far down the button goes when the question is gone."""
        top = box(self.item("alertSeen")).top()
        self.press("shotCancel")
        self.settle()
        return box(self.item("alertSeen")).top() - top

    def test_neg_a_double_click_that_closes_a_popup_does_not_close_the_alert(self):
        """The first click closes it, the second one lands on what was under it."""
        for area in ((0, 0, 640, 400), (0, 0, 1366, 728), (0, 0, 1920, 1040)):
            for prop in ("opener", "brainMenu", "ctlPopup", "blockView"):
                with self.subTest(prop, area=area):
                    service = Attaching()
                    with mock.patch.object(shell2, "AREAS", [area]):
                        self.open(service)
                    self.cleared(service)
                    self.stand()
                    popup = self.popup(prop)
                    self.assertEqual(prop != "brainMenu", popup.property("modal"))  # that one lets a press through
                    QMetaObject.invokeMethod(popup, "open")
                    shell2.frame(self, self.win)
                    target = box(self.item("alertSeen")).center().toPoint()
                    QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, target)
                    if popup.property("visible"):  # the button is under the popup itself: its own button closes it
                        QMetaObject.invokeMethod(popup, "close")
                    self.assertTrue(shell2.wait_until(lambda popup=popup: not popup.property("visible"),
                                                      shell2.CHECK_FLOOR_MS))
                    shell2.frame(self, self.win)
                    self.mouse(QTest.mouseDClick)
                    self.assertEqual([], [d for d in service.sent if d["name"] == "alert_seen"])
                    QTest.mouseMove(self.win, self.at("alertText"))
                    self.stand()
                    self.mouse(QTest.mouseClick)
                    self.assertEqual([S.ID], [d["alert_id"] for d in service.sent if d["name"] == "alert_seen"])

    def test_neg_a_button_that_moved_has_to_stand_again(self):
        """Whatever moves it in the window: the footer, its own strip, the panel, or the picture of a panel that opens."""
        def add(item, prop, by):
            return lambda: item.setProperty(prop, item.property(prop) + by)
        self.open(Service())
        strip, button = self.item("alertStrip"), self.item("alertSeen")
        margin = QQmlProperty(button, "anchors.rightMargin", self.engine)
        ways = {"footer": add(strip.parentItem(), "y", 6), "strip": add(strip, "height", 9),
                "button": lambda: self.assertTrue(margin.write(margin.read() + 3)),
                "panel": lambda: self.win.go("full")}
        for name in ("x", "y", "width", "height"):  # tx, ty, sx, sy
            ways[name] = lambda: self.win.setProperty("p", 0.5)
        for name, move in ways.items():
            with self.subTest(name):
                if name in ("x", "y", "width", "height"):
                    rect = dict(zip(("x", "y", "width", "height"), shell2.geo(self.win)))
                    self.win.setProperty("p", 0.0)
                    self.win.setProperty("morph", {"from": "", "to": "full", "native": False, "card": False, "ink": 1,
                                                   "ring": 0, "a": rect, "b": rect | {name: rect[name] - 80}, "union": rect})
                before = box(button)
                self.stand()
                move()
                self.assertFalse(self.armed())
                self.assertNotEqual(before, box(button))
                self.stand()  # and it comes back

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


class Link:
    """The opener of the Nitro's RemoteService: each request goes to the host's own server, no socket. down: no way there."""

    def __init__(self, run):
        self.run, self.down = run, False

    def open(self, request, timeout=None):
        if self.down:
            raise OSError("down")
        extra = "".join(f"{name}: {value}\r\n" for name, value in request.header_items()
                        if name.lower() not in ("content-type", "content-length", "host"))
        target = request.full_url.split("/", 3)[3]
        conn = parity_mod.FakeConn(S.req(request.get_method(), "/" + target, request.data or b"", extra=extra))
        self.run.servers[0].handle_connection(conn, parity_mod.TAIL)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        if self.down:
            raise OSError("down")
        answer = io.BytesIO(body)
        answer.status, answer.getheader = int(head.split(b" ")[1]), lambda _name: str(len(body))
        return answer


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

    def test_neg_the_nitro_sees_the_alert_and_may_not_close_another(self):
        run = self.host()
        self.assertEqual(S.ID, run.remote_view().alert["id"])
        _status, body = run.ask(S.req("POST", "/command", wire.encode_command(
            port.Command("alert_seen", alert_id="data_loss_risk:disk2")), run.key))
        self.assertIn(b"unknown_alert", body)
        self.assertNotEqual("seen", self.state(run))

    def nitro(self, run):
        """The Nitro as it is: its own RemoteService over the host's server, and its window on it."""
        link = Link(run)
        service = net_client.RemoteService("100.64.0.1", 47123, run.key, opener=link, jitter=lambda _delay: 0.02)
        self.addCleanup(service.close)
        self.assertIsNone(service.view())  # starts its long poll
        self.assertTrue(S.until(lambda: getattr(service.view(), "alert", None)))
        return link, service, window(self, service, "remote", "100.64.0.1")

    def gone(self, face):
        """The next view of this window has no alert."""
        def look():
            face.refresh()
            return face.alert == {}
        return S.until(look)

    def test_neg_a_lost_link_keeps_the_alert(self):
        run = self.host()
        link, service, face = self.nitro(run)
        self.assertIs(True, face.alert["canSee"])
        words = face.alert["text"]
        link.down = True
        face.alertSeen(S.ID)  # the window did not know yet that the link is lost
        self.assertEqual("service", face.last_refusal.reason)
        self.assertEqual("unreachable", face.link)
        self.assertEqual((words, False), (face.alert["text"], face.alert["canSee"]))
        face.alertSeen(S.ID)  # and now it knows
        self.assertEqual("link_unreachable", face.last_refusal.reason)
        self.assertNotEqual("seen", self.state(run))
        link.down = False

        def back():
            with contextlib.suppress(net_client.ServiceUnavailable):
                service.view()
                face.refresh()
            return face.alert.get("canSee") is True
        self.assertTrue(S.until(back), "the button is back with the link")

    def test_neg_a_revoked_nitro_leaves_the_alert(self):
        run = self.host()
        _link, _service, face = self.nitro(run)
        run.host._registry.revoke(run.device)
        face.alertSeen(S.ID)
        self.assertEqual("unpaired", face.last_refusal.reason)
        self.assertIs(False, face.alert["canSee"])
        self.assertNotEqual("seen", self.state(run))

    def test_the_nitro_window_says_seen_and_both_windows_drop_it(self):
        run = self.host()
        _link, _service, far = self.nitro(run)
        here = window(self, run.service)
        self.assertEqual([(S.ID, True)] * 2, [(f.alert["id"], f.alert["canSee"]) for f in (far, here)])
        far.alertSeen(S.ID)
        self.assertIsNone(far.last_refusal)
        self.assertEqual("seen", self.state(run))
        self.assertTrue(self.gone(here))
        self.assertTrue(self.gone(far))

    def test_the_window_of_this_pc_says_seen_and_the_nitro_drops_it(self):
        run = self.host()
        _link, _service, far = self.nitro(run)
        here = window(self, run.service)
        here.alertSeen(S.ID)
        self.assertEqual("seen", self.state(run))
        far.alertSeen(S.ID)  # its window still shows the alert: the answer is the one this PC's window gets
        here.alertSeen(S.ID)
        self.assertEqual(["unknown_alert"] * 2, [f.last_refusal.reason for f in (far, here)])
        self.assertTrue(self.gone(far))

    def test_race_the_nitro_and_this_pc_say_seen_once(self):
        run = self.host()
        _link, service, far = self.nitro(run)
        gate, answers = threading.Barrier(2, timeout=20), []
        command = {"name": "alert_seen", "alert_id": S.ID}

        def press(send):
            gate.wait()
            answers.append(send(command))

        both = [threading.Thread(target=press, args=(send,), daemon=True)
                for send in (service.send, lambda d: run.service.send(d, port.LOCAL_DEVICE))]
        for one in both:
            one.start()
        for one in both:
            one.join(20)
        self.assertEqual({port.Command, port.Refusal}, {type(a) for a in answers})
        self.assertEqual("seen", self.state(run))
        self.assertTrue(self.gone(far))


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
        face, given, module, store, mode = wired.call_args.args
        self.assertEqual("live", mode)  # VYTOAST1: the service is the one switch, a silent one shows the window no alert
        self.assertIs(shown, face, "the face that build made, not None and not another one")
        self.assertEqual((icon, tray), (given, module))
        self.assertEqual({}, wired.call_args.kwargs)
        self.assertIsInstance(store, shell._OnceStore)
        icon.show.assert_called_once_with()  # the icon is there while the window is open
        win.show.assert_called_once_with()
        self.assertEqual("shadow", inspect.signature(shell.wire_alert).parameters["mode"].default)
