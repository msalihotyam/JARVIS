"""SHOTWIRE1: shell.build gives the paired (uploading) window one ShotAttach; a local window gets none."""
from __future__ import annotations

import contextlib
import gc
import io
import itertools
import logging
import os
import sys
import threading
import time
import unittest
import weakref
from types import SimpleNamespace as NS
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QEvent, QObject, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QImage, QKeyEvent  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine, QQmlProperty  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis.dora_shot import Ask  # noqa: E402
from jarvis.face import local_service, net_server, port, service_config, service_host, shell  # noqa: E402
from jarvis.face import shot_attach, tokens, wire  # noqa: E402
from jarvis.face.port import Command  # noqa: E402
from tests.test_face_host_feed import NOW, make_root  # noqa: E402
from tests.test_face_host_parity import Transcriber, _speaking_tts  # noqa: E402
from tests.test_face_local_service import until  # noqa: E402
from tests.test_face_net_server import TAIL, FakeConn, req  # noqa: E402
from tests.test_face_service_host import Brain  # noqa: E402
from tests.test_face_composer_qml import find  # noqa: E402
from tests.test_face_shell import SHELL_PY_IMPORTS, _import_ok  # noqa: E402

APP = QApplication.instance() or QApplication([])
AREA = [(0, 0, 1920, 1040)]
WALL = 1_780_000_000.0  # a fixed moment; the test never reads the wall clock


def image():
    shot = QImage(8, 8, QImage.Format.Format_RGB32)
    shot.fill(0x336699)
    return shot


def vm():
    return port.ViewModel((), "idle", "", "yazili", "normal", link="ok")


class LocalShape:
    """The LocalService shape: view + send, no upload."""

    def __init__(self):
        self.sent = []

    def view(self):
        return vm()

    def send(self, d):
        self.sent.append(d)


class Remote(LocalShape):
    """The paired NetClient shape: view + send + upload(kind, name, data)."""

    def __init__(self, answer="blob-1"):
        super().__init__()
        self.answer, self.uploads = answer, []

    def upload(self, kind, name, data):
        self.uploads.append((kind, name, data))
        return self.answer() if callable(self.answer) else self.answer


class WireCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self.let_go)  # registered first, so it runs after every window is closed

    def let_go(self):
        """FLAKE4: a closed window's Python wrappers sit in a reference cycle. A QMetaObject wrapper among them (the
        title test's walk makes them) still claims its freed address, and PySide would hand it out as the next window."""
        self.win = self.face = self.meanwhile = None
        self.seen = []
        gc.collect()

    def build(self, service, answer=None):
        self.now, self.answer, self.looks, self.meanwhile = 0.0, answer, [], lambda: None
        look = mock.patch("jarvis.dora_shot.look", self.look)  # no test lists the real windows
        look.start()
        self.addCleanup(look.stop)
        engine = QQmlApplicationEngine()
        with mock.patch.object(shot_attach, "_settle_once", lambda: None):  # bound at ShotAttach construction
            win, face = shell.build(engine, service, lambda: self.now, shell.MemoryStore(), AREA, 1.0, wall=lambda: WALL)

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            QTest.qWait(10)
        self.addCleanup(close)
        face.setConnection("remote" if hasattr(service, "upload") else "local", "100.64.0.7")
        face.refresh()
        win.show()
        self.seen, self.visible = [], []
        win.visibleChanged.connect(self.visible.append)
        return win, face

    def look(self):
        self.looks.append(self.visible[-1:])
        self.meanwhile()  # what happens to the window while the screenshot has it hidden
        return self.answer

    def shoot(self, face):
        with self.grab():
            face.attachScreenshot()
            APP.processEvents()

    def grab(self, raises=False):
        def screen_of(window):
            self.seen.append(window)
            if raises:
                return lambda: (_ for _ in ()).throw(RuntimeError("no screen"))
            return image
        return mock.patch.object(shot_attach, "screen_of", screen_of)


class PairedWindowTest(WireCase):
    def test_uploading_service_gets_a_shooter_and_one_upload_then_one_send(self):  # acceptance 1
        service = Remote()
        win, face = self.build(service)
        self.assertIsNotNone(face._shooter)
        self.assertTrue(face.attachAvailable)
        with self.grab():
            result = face._shooter.take()
        self.assertEqual(result, shot_attach.Done())
        self.assertEqual(self.seen, [win])  # grab is the window's own screen, bound late
        self.assertEqual(self.visible, [False, True])  # hidden for the grab, shown again
        self.assertTrue(win.isVisible())
        self.assertEqual(len(service.uploads), 1)
        kind, name, data = service.uploads[0]
        stamp = time.strftime("%Y-%m-%d %H.%M", time.localtime(WALL))
        self.assertEqual((kind, name), ("file", shot_attach.NAME_HEAD + stamp + ".png"))
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(service.sent, [{"name": "attach_blob", "blob_id": "blob-1"}])

    def test_click_path_runs_the_same_shooter(self):  # acceptance 1 via the face slot
        service = Remote()
        win, face = self.build(service)
        with self.grab():
            face.attachScreenshot()
            APP.processEvents()
        self.assertEqual((len(service.uploads), service.sent, face.lastRefusal, face.shotBusy),
                         (1, [{"name": "attach_blob", "blob_id": "blob-1"}], "", False))
        self.assertEqual((face.shotQuestion, len(self.looks)), ("", 1))  # DORASHOT2: looked once, nothing asked
        self.assertTrue(win.isVisible())

    def test_grab_raises_shows_again_and_uploads_nothing(self):  # negative: grab raises
        service = Remote()
        win, face = self.build(service)
        with self.grab(raises=True):
            self.assertEqual(face._shooter.take(), shot_attach.Refused("grab_failed"))
            face.attachScreenshot()
            APP.processEvents()
        self.assertEqual(face.lastRefusal, "grab_failed")
        self.assertEqual((self.visible[-1], win.isVisible(), service.uploads, service.sent), (True, True, [], []))

    def test_upload_refusal_is_surfaced_and_nothing_is_sent(self):  # negative: upload refuses
        service = Remote(answer=port.Refusal("blob_full"))
        win, face = self.build(service)
        with self.grab():
            face.attachScreenshot()
            APP.processEvents()
        self.assertEqual((face.lastRefusal, len(service.uploads), service.sent), ("blob_full", 1, []))
        self.assertTrue(win.isVisible())

    def test_take_while_busy_is_refused_one_upload_total(self):  # negative: busy; CK10 race
        service = Remote()
        win, face = self.build(service)
        inner = []
        service.answer = lambda: (inner.append(face._shooter.take()), "blob-1")[1]  # re-entry during the upload
        with self.grab():
            self.assertEqual(face._shooter.take(), shot_attach.Done())
        self.assertEqual(inner, [shot_attach.Refused("busy")])
        self.assertEqual((len(service.uploads), len(service.sent)), (1, 1))
        self.assertFalse(face._shooter.busy)
        self.assertTrue(win.isVisible())


class LocalWindowTest(WireCase):
    def test_service_without_upload_gets_no_shooter(self):  # acceptance 2 + negative: no upload
        self.assertFalse(hasattr(local_service.LocalService, "upload"))  # the Predator window's service shape
        service = LocalShape()
        _win, face = self.build(service)
        self.assertIsNone(face._shooter)
        self.assertFalse(face.attachAvailable)
        face.attachScreenshot()
        APP.processEvents()
        self.assertEqual((face.lastRefusal, service.sent), ("not_available", []))
        self.assertEqual((face.shotQuestion, self.looks), ("", []))  # DORASHOT2: no picture, no question


TITLE = "Dora Schrank - Konto 4711"
SENTENCE = "Ekranda Dora var gibi, göndereyim mi?"
SENT = [{"name": "attach_blob", "blob_id": "blob-1"}]


class QuestionTest(WireCase):
    """DORASHOT2: a Dora window on the screen; the picture leaves only after "Gönder"."""

    def asked(self, answer=Ask("dora", TITLE)):
        self.service = Remote()
        self.win, self.face = self.build(self.service, answer)
        self.shoot(self.face)
        self.assertEqual(self.face.shotQuestion, SENTENCE)
        self.assertEqual((self.service.uploads, self.service.sent, self.face.lastRefusal), ([], [], ""))
        self.win.requestActivate()
        self.assertTrue(QTest.qWaitForWindowActive(self.win, 5000))
        return self.win, self.face, self.service

    def click(self, name):
        item = find(self.win, name)
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint())
        APP.processEvents()

    def key(self, key):
        QTest.keyClick(self.win, key)
        APP.processEvents()

    def forgotten(self):
        self.assertEqual((self.face.shotQuestion, self.face._shooter.waiting), ("", False))
        self.assertEqual(self.face._shooter.send_waiting(), shot_attach.Refused("not_waiting"))
        self.assertEqual((self.service.uploads, self.service.sent), ([], []))

    def test_our_window_comes_back_while_the_question_stands(self):
        win, face, _service = self.asked()
        self.assertEqual(self.looks, [[False]])  # looked once, while our window was hidden
        self.assertEqual(self.visible, [False, True])
        self.assertTrue(win.isVisible())
        self.assertFalse(face.shotBusy)
        self.assertTrue(find(win, "shotQuestion").isVisible())
        self.assertEqual(find(win, "shotQuestionText").property("text"), SENTENCE)

    def test_title_is_in_no_property_and_no_log(self):
        lines, out = [], io.StringIO()
        handler = logging.Handler(0)
        handler.emit = lambda record: lines.append(record.getMessage() + repr(record.__dict__))
        root, level = logging.getLogger(), logging.getLogger().level
        root.addHandler(handler)
        root.setLevel(0)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            win, face, service = self.asked()
            texts, stack, count = [], [face, win, win.contentItem()], 0
            while stack:
                item = stack.pop()
                count += 1
                meta = item.metaObject()
                for i in range(meta.propertyCount()):
                    if meta.property(i).typeName() in ("QString", "QVariant", "QVariantList", "QVariantMap", "QJSValue"):
                        try:
                            texts.append(str(item.property(meta.property(i).name())))
                        except RuntimeError:  # a view's own model has no Python type
                            self.assertIn(meta.property(i).name(), ("model", "contentModel"))
                texts.append(str(QQmlProperty.read(item, "Accessible.name")))
                stack += item.childItems() if hasattr(item, "childItems") else item.findChildren(QObject)
            self.assertIn(SENTENCE, texts)  # the walk does reach the question
            self.assertGreater(count, 50)
            self.click("shotSend")
        self.assertEqual((len(service.uploads), service.sent), (1, SENT))
        for word in ("Schrank", "4711"):
            self.assertFalse(any(word in text for text in texts))
            self.assertFalse(any(word in line for line in lines))
            self.assertFalse(word in out.getvalue())
            self.assertFalse(word in repr([row[:2] for row in service.uploads]) or word in repr(service.sent))
            self.assertFalse(any(word.encode() in row[2] for row in service.uploads))

    def test_send_button_uploads_once_and_the_row_goes(self):
        win, face, service = self.asked()
        self.click("shotSend")
        self.assertEqual((len(service.uploads), service.sent, face.shotQuestion, face.lastRefusal), (1, SENT, "", ""))
        self.assertTrue(service.uploads[0][2].startswith(b"\x89PNG"))
        self.assertFalse(find(win, "shotQuestion").isVisible())
        self.assertEqual(self.seen, [win])  # the same picture: no second grab
        face.shotSend()
        APP.processEvents()
        self.assertEqual(len(service.uploads), 1)

    def test_cancel_button_forgets_without_a_message(self):
        win, face, _service = self.asked()
        self.click("shotCancel")
        self.assertEqual(face.lastRefusal, "")
        self.assertFalse(find(win, "shotQuestion").isVisible())
        self.forgotten()

    def test_keyboard_reaches_both_buttons(self):
        for key, steps, uploads in ((Qt.Key.Key_Return, 1, 1), (Qt.Key.Key_Enter, 1, 1),
                                    (Qt.Key.Key_Return, 2, 0), (Qt.Key.Key_Enter, 2, 0)):
            with self.subTest(key=key.name, steps=steps):
                win, face, service = self.asked()
                find(win, "composerText").forceActiveFocus()
                for name in ("shotSend", "shotCancel")[:steps]:
                    self.key(Qt.Key.Key_Tab)
                    self.assertTrue(find(win, name).hasActiveFocus())
                self.key(key)
                self.assertEqual((len(service.uploads), face.shotQuestion), (uploads, ""))
                win.hide()

    def test_a_client_without_the_check_asks(self):
        """The packed client ships without jarvis.dora_shot: the window starts, and it asks instead of sending."""
        service = Remote()
        _win, face = self.build(service)
        with mock.patch.dict(sys.modules, {"jarvis.dora_shot": None}):
            self.shoot(face)
            self.assertRaises(LookupError, shell.look_for_dora)  # said on purpose, not by an unbound name
        self.assertEqual((face.shotQuestion, service.uploads, self.looks), (SENTENCE, [], []))

    def test_a_held_key_does_not_answer(self):
        win, face, service = self.asked()
        find(win, "shotSend").forceActiveFocus()
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            APP.sendEvent(win, QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier, "", True))
        APP.processEvents()
        self.assertEqual((face.shotQuestion, service.uploads), (SENTENCE, []))

    def test_an_answered_or_forgotten_question_gives_the_keyboard_back(self):
        """DORASHOT2FIX2: a hidden button that keeps the focus would send the next picture on a plain Return."""
        def expire():
            self.now += 60.0
            self.face._watch()

        def hide_and_show():
            self.win.hide()
            APP.processEvents()
            self.win.show()

        def ring_and_back():
            self.win.close()
            self.assertTrue(until(lambda: self.face.shotQuestion == ""))
            self.assertTrue(self.win.go("reader"))

        enter = lambda: self.key(Qt.Key.Key_Return)  # noqa: E731
        for name, sent in (("shotSend", 1), ("shotCancel", 0)):
            for way, uploads in ((enter, sent), (lambda n=name: self.click(n), sent), (expire, 0),
                                 (hide_and_show, 0), (ring_and_back, 0)):
                with self.subTest(button=name, way=getattr(way, "__name__", "click")):
                    win, face, service = self.asked()
                    field = find(win, "composerText")
                    find(win, name).forceActiveFocus()
                    self.assertTrue(find(win, name).hasActiveFocus())
                    way()
                    self.assertEqual((face.shotQuestion, len(service.uploads)), ("", uploads))
                    win.requestActivate()
                    self.assertTrue(QTest.qWaitForWindowActive(win, 5000))
                    self.assertTrue(until(field.hasActiveFocus))
                    self.key(Qt.Key.Key_X)
                    self.assertEqual(field.property("text"), "x")
                    self.key(Qt.Key.Key_Backspace)
                    self.shoot(face)  # the next picture asks again, and nobody has answered yet
                    self.assertEqual(face.shotQuestion, SENTENCE)
                    win.requestActivate()
                    self.assertTrue(QTest.qWaitForWindowActive(win, 5000))
                    self.key(Qt.Key.Key_Return)
                    self.assertEqual((face.shotQuestion, len(service.uploads)), (SENTENCE, uploads))
                    win.hide()

    def test_neg_a_question_that_ends_while_the_field_is_away_leaves_no_button_armed(self):
        for name in ("shotSend", "shotCancel"):  # listening and transcribing take the text field away
            with self.subTest(name):
                win, face, service = self.asked()
                field, scroll = find(win, "composerText"), find(win, "composerScroll")
                find(win, name).forceActiveFocus()
                scroll.setVisible(False)
                self.now += 60.0
                face._watch()
                self.assertEqual(face.shotQuestion, "")
                self.shoot(face)
                win.requestActivate()
                self.assertTrue(QTest.qWaitForWindowActive(win, 5000))
                self.key(Qt.Key.Key_Return)
                self.assertEqual((face.shotQuestion, service.uploads), (SENTENCE, []))
                scroll.setVisible(True)
                self.assertTrue(field.hasActiveFocus())
                win.hide()

    def test_the_end_of_a_question_takes_the_focus_from_nobody_else(self):
        win, _face, _service = self.asked()
        other = win.contentItem().childItems()[0]  # any item outside the question
        other.forceActiveFocus()
        self.click("shotCancel")
        self.assertTrue(other.hasActiveFocus())

    def test_a_close_during_the_screenshot_leaves_no_question_and_no_picture(self):
        def tray():
            win.setProperty("stowable", True)
            win.close()
            self.assertTrue(win.property("stowing"))

        # so long that a fade ends here only because the screenshot hides the window
        slow = mock.patch.object(tokens, "as_qml_dict", lambda whole=tokens.as_qml_dict: {**whole(), "motion_out": 600000})
        slow.start()
        self.addCleanup(slow.stop)

        # (name, before the click, after the click but before the take, inside the take)
        for name, *steps in (("ring_queued", None, lambda: win.go("ring"), None),
                             ("ring_inside", None, None, lambda: win.go("ring")),
                             ("hidden_queued", None, lambda: win.hide(), None),
                             ("fade_from_queued", None, tray, None),
                             ("fade_running", tray, None, None)):
            with self.subTest(name):
                before, queued, inside = (step or (lambda: None) for step in steps)
                service = Remote()
                win, face = self.build(service, Ask("dora", TITLE))
                self.meanwhile = inside
                APP.processEvents()  # the window has arrived: its own arrival would end the fade
                before()
                with self.grab():
                    face.attachScreenshot()
                    queued()
                    APP.processEvents()
                self.assertEqual((len(self.looks), face.shotQuestion, face._shooter._kept), (1, "", []))
                self.assertEqual((service.uploads, face.lastRefusal, face.shotBusy), ([], "", False))
                self.assertFalse(win.property("stowing"))
                self.meanwhile = lambda: None
                win.setProperty("stowable", False)
                win.show()
                self.shoot(face)  # the next one asks again
                self.assertEqual(face.shotQuestion, SENTENCE)

    def test_a_screenshot_from_the_ring_still_asks(self):
        win, face = self.build(Remote(), Ask("dora", TITLE))
        win.go("ring")
        self.shoot(face)
        self.assertEqual((face.shotQuestion, len(face._shooter._kept)), (SENTENCE, 1))

    def test_tab_without_a_question_stays_in_the_field(self):
        win, _face = self.build(Remote())
        win.requestActivate()
        self.assertTrue(QTest.qWaitForWindowActive(win, 5000))
        field = find(win, "composerText")
        field.forceActiveFocus()
        self.assertTrue(field.hasActiveFocus())
        QTest.keyClick(win, Qt.Key.Key_Tab)
        self.assertFalse(find(win, "shotSend").hasActiveFocus() or find(win, "shotCancel").hasActiveFocus())
        self.assertEqual((field.hasActiveFocus(), field.property("text")), (True, "\t"))  # as before the question existed

    def test_screenshot_entry_is_off_while_the_question_stands(self):
        win, face, service = self.asked()
        menu, entry = find(win, "attachMenu"), find(win, "attachShot")
        self.assertFalse(entry.isEnabled())
        menu.setProperty("shown", True)
        with self.grab():
            menu.pick()
            face.attachScreenshot()  # the slot itself holds too
            APP.processEvents()
        self.assertEqual((len(self.looks), menu.property("shown"), face.shotQuestion), (1, True, SENTENCE))
        menu.setProperty("shown", False)
        self.click("shotCancel")
        self.assertTrue(entry.isEnabled())
        menu.setProperty("shown", True)
        self.answer = None
        with self.grab():
            menu.pick()
            APP.processEvents()
        self.assertEqual((len(self.looks), len(service.uploads)), (2, 1))

    def test_no_answer_for_60_seconds_takes_the_row_away(self):
        _win, face, _service = self.asked()
        self.now = 59.5
        face._watch()
        self.assertEqual(face.shotQuestion, SENTENCE)
        self.now = 60.0
        face._watch()
        self.forgotten()

    def test_late_send_uploads_nothing(self):  # the click beats the timer that would take the row away
        _win, face, service = self.asked()
        self.now = 60.0
        self.click("shotSend")
        self.assertEqual((service.uploads, face.shotQuestion, face.lastRefusal), ([], "", "not_waiting"))

    def test_window_to_the_tray_or_to_the_ring_forgets(self):
        win, _face, _service = self.asked()
        win.hide()
        self.forgotten()
        win, _face, _service = self.asked()
        win.close()  # the reader closes to the ring, the window itself stays visible
        self.assertEqual((win.isVisible(), win.property("shellState")), (True, "ring"))
        self.assertTrue(until(lambda: self.face.shotQuestion == ""))
        self.forgotten()

    def test_unreadable_window_list_asks_the_same_sentence(self):
        _win, _face, service = self.asked(Ask("unknown", ""))
        self.click("shotSend")
        self.assertEqual(len(service.uploads), 1)


class LetGoTest(unittest.TestCase):
    """FLAKE4: nothing of a closed window is left for the next one, whenever Python's own collection comes."""

    def test_a_closed_window_is_gone_before_the_next_test(self):
        left = []

        class One(QuestionTest):
            def runTest(self):
                win, _face, _service = self.asked()
                self.meanwhile = win.isVisible
                left.append(weakref.ref(win))

        case, result = One(), unittest.TestResult()
        self.addCleanup(gc.enable)
        gc.disable()
        case.run(result)
        self.assertEqual((result.testsRun, result.errors, result.failures), (1, [], []))
        self.assertEqual([ref() is None for ref in left], [True])


class ImportAllowanceTest(unittest.TestCase):
    def test_only_the_shell_may_look_for_a_dora_window(self):  # DORASHOT2
        self.assertEqual(SHELL_PY_IMPORTS["jarvis.dora_shot"], {"jarvis.dora_shot"})
        self.assertTrue(_import_ok("shell.py", "jarvis.dora_shot", {"jarvis.dora_shot"}))
        for name in ("view.py", "shot_attach.py", "other.py"):
            self.assertFalse(_import_ok(name, "jarvis.dora_shot", {"jarvis.dora_shot"}))

    def test_shell_gains_only_shot_attach_and_only_for_shell(self):  # acceptance 4
        self.assertEqual(SHELL_PY_IMPORTS["jarvis.face.shot_attach"], {"jarvis.face.shot_attach"})
        self.assertTrue(_import_ok("shell.py", "jarvis.face.shot_attach", {"jarvis.face.shot_attach"}))
        self.assertFalse(_import_ok("other.py", "jarvis.face.shot_attach", {"jarvis.face.shot_attach"}))
        self.assertFalse(_import_ok("shell.py", "jarvis.face", {"geometry", "shot_attach", "view"}))


class HostBlobTest(unittest.TestCase):
    """K69: the paired device's blob lands as its own draft chip through the real host and route."""

    def test_blob_then_attach_blob_is_one_chip_for_that_device_only(self):  # acceptance 3
        servers, ticks = [], itertools.count(1000, 10)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": Brain, "clock": lambda: float(next(ticks)), "wall": lambda: NOW,
                 "dictation": lambda _talk: Transcriber(), "tts": _speaking_tts, "serve": serve}
        host = service_host.build(make_root(self), service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=[].append))
        self.addCleanup(host.stop, 5.0)
        paired = host._registry.pair(host._registry.issue_code(NOW), "phone", NOW)

        def ask(raw):
            conn = FakeConn(raw)
            servers[0].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), body

        self.assertTrue(until(lambda: host._service._inner.feed_counters()["changes"] >= 1))
        png = shot_attach._encode(image(), "PNG")
        head = "".join(f"{k}: {v}\r\n" for k, v in wire.encode_blob_headers("file", "shot.png").items())
        status, raw = ask(req("POST", "/blob", png, paired.key, net_server.BLOB_TYPE, head))
        refusal, blob = wire.decode_blob_response(raw)
        self.assertEqual((status, refusal), (200, None))
        self.assertTrue(isinstance(blob, str) and blob)
        status, _body = ask(req("POST", "/command", wire.encode_command(Command("attach_blob", blob_id=blob)), paired.key))
        self.assertEqual(status, 200)
        device = paired.device.id
        self.assertTrue(until(lambda: len(host._service.view(device).draft_chips) == 1))
        self.assertEqual(len(host._service.view(device).draft_chips), 1)
        self.assertEqual(host._service.view(port.LOCAL_DEVICE).draft_chips, ())
        # the service answers a screenshot request with use_blob; the remote route never forwards it
        self.assertEqual(host._service.send({"name": "attach_screenshot"}, device=device), port.Refusal("use_blob"))
        status, body = ask(req("POST", "/command", wire.encode_command(Command("attach_screenshot")), paired.key))
        self.assertEqual((status, wire.decode_command_response(body)[0]), (200, port.Refusal("local_only")))


if __name__ == "__main__":
    unittest.main()
