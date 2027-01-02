"""DICTAVAIL1 / DICTAVAIL1FIX: the view says when no dictation engine is installed and the window dims Konuş.

Fakes only: no mic, network, model, data\\jarvis.db, ~\\.jarvis, .env* or the real talk/ folder.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (QCoreApplication, QDeadlineTimer, QEvent, QObject, QPointF, Qt, QtMsgType,  # noqa: E402
                            qInstallMessageHandler)
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine, QQmlEngine, QQmlExpression  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis import job_sources, talk_stt  # noqa: E402
from jarvis.face import dictation, mic, net_server, port, service_config, service_host, shell, wire  # noqa: E402
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests.test_face_host_feed import FIXTURES, NOW, make_root  # noqa: E402
from tests.test_face_host_parity import Transcriber as FakeEngineQueue  # noqa: E402
from tests.test_face_local_service import until  # noqa: E402
from tests.test_face_net_server import TAIL, FakeConn, req  # noqa: E402
from tests.test_face_service_host import Brain  # noqa: E402

_APP = QApplication.instance() or QApplication([])
TOKENS = as_qml_dict()
HINT = "Dikte motoru kurulu değil"
_SEEN: list[str] = []
_RECORD = [False]
_ALLOW = (tempfile.gettempdir(), str(FIXTURES))  # the tests' own temp talk/ and .jarvis/; never the real ones
ROWS = (
    port.Row("s1", "text", "Salih", "", "Bugünkü işleri özetler misin?", "09:24"),
    port.Row("j1", "text", "JARVIS", "", "Üç iş açık: pencere kabuğu, kira çiti ve rapor.", "09:24"),
)
OFF = {"dictation_available": False}


def _audit(event: str, args: tuple) -> None:
    if not _RECORD[0]:
        return
    if event.split(".")[0] in ("socket", "sqlite3", "subprocess", "urllib", "http"):
        _SEEN.append(event)
    elif event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        path = os.fsdecode(args[0])
        if any(os.path.normcase(path).startswith(os.path.normcase(a)) for a in _ALLOW):
            return
        parts = re.split(r"[\\/]", path)
        if "jarvis.db" in path or any(p in ("talk", ".jarvis") or p.startswith(".env") for p in parts):
            _SEEN.append("open " + path)


sys.addaudithook(_audit)


class Audited(unittest.TestCase):
    def setUp(self) -> None:
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(_RECORD.__setitem__, 0, False)

    def tearDown(self) -> None:
        self.assertEqual([], _SEEN)


def vm(**flag):
    return port.ViewModel(ROWS, "idle", "Proje · Konu", "yazili", "reader", **flag)


def queue_without_engine(test, home=None):
    """The production no-STT queue: a real talk_stt.Transcriber whose engine is None (temp spool, closed after)."""
    tmp = Path(test.enterContext(tempfile.TemporaryDirectory(dir=FIXTURES)))  # resolved: no 8.3 name (spool check)
    (tmp / "talk").mkdir()
    got = dictation.default_transcriber(tmp / "talk", home=home or str(tmp))
    test.assertIs(talk_stt.Transcriber, type(got))
    test.addCleanup(got.close)
    return got


class EngineFlagTests(Audited):
    """F1: the flag is False only for a Transcriber that exists with no engine."""

    def served(self, transcriber):
        return dictation.DictationService(port.FakeService([vm()]), transcriber).view()

    def test_a_transcriber_without_an_engine_is_off(self) -> None:                 # negative 2
        self.assertIs(False, self.served(queue_without_engine(self)).dictation_available)

    def test_the_host_wrapper_over_it_is_off_too(self) -> None:                     # F1 (Dictations variant)
        wrapped = job_sources.Dictations(queue_without_engine(self), None, dictation._TRACKED)
        self.assertIs(False, self.served(wrapped).dictation_available)

    def test_no_queue_keeps_todays_view(self) -> None:                              # F1: None = the press fails late
        self.assertIs(True, self.served(None).dictation_available)
        self.assertNotIn(b"dictation_available", wire.encode_view("b", 1, self.served(None)))

    def test_any_other_queue_keeps_todays_view(self) -> None:
        for other in (FakeEngineQueue(), NS(_engine=None, submit=len), NS(_inner=None), NS(_inner=FakeEngineQueue()),
                      job_sources.Dictations(FakeEngineQueue(), None, 4), object(), "x", 0):
            with self.subTest(other=type(other).__name__):
                self.assertIs(True, self.served(other).dictation_available)

    def test_a_refused_stt_section_is_off(self) -> None:                            # negative 1
        with tempfile.TemporaryDirectory(dir=FIXTURES) as home:
            os.makedirs(os.path.join(home, ".jarvis"))
            with open(os.path.join(home, ".jarvis", "engines.json"), "w", encoding="utf-8") as f:
                json.dump({"stt": {"python": "relative", "script": "x", "model_dir": "y"}}, f)
            self.assertIs(False, self.served(queue_without_engine(self, home)).dictation_available)

    def test_the_flag_changes_nothing_else(self) -> None:                           # negative 3
        on, off = self.served(FakeEngineQueue()), self.served(queue_without_engine(self))
        for slot in port.ViewModel.__slots__:
            if slot != "dictation_available":
                self.assertEqual(getattr(on, slot), getattr(off, slot), slot)

    def test_commands_are_unchanged(self) -> None:                                   # negative 5
        self.assertEqual(sorted(port.COMMANDS), [
            "alert_seen", "attach_blob", "attach_file", "attach_screenshot", "attachment_to_phone", "brain_choice", "card_tap", "conveyor_control",
            "detach", "output_get", "pair_code", "phone_approve_off", "phone_approve_on",
            "recap", "remaining_add", "remaining_remove", "remaining_start", "resize", "send_text", "send_to_phone",
            "set_mode", "show_newest",
            "show_older", "speak_request", "speak_stop", "stop_job", "talk_cancel", "talk_start", "talk_stop",
            "topic_open", "transcript_clear", "view_close", "view_open", "work_go"])


def _set_flag(node, value):
    if isinstance(node, dict):
        for key in node:
            if key == "dictation_available":
                node[key] = value
            else:
                _set_flag(node[key], value)
    elif isinstance(node, list):
        for item in node:
            _set_flag(item, value)


class WireFlagTests(unittest.TestCase):
    """Acceptance 2."""

    def test_false_round_trips(self) -> None:
        out = wire.encode_view("b", 1, vm(**OFF))
        self.assertIn(b'"dictation_available":false', out)
        self.assertEqual(("b", 1, vm(**OFF)), wire.decode_view(out))

    def test_absent_decodes_as_true_and_true_is_never_written(self) -> None:
        out = wire.encode_view("b", 1, vm(dictation_available=True))
        self.assertNotIn(b"dictation_available", out)
        self.assertEqual(out, wire.encode_view("b", 1, vm()))
        self.assertIs(True, wire.decode_view(out)[2].dictation_available)

    def test_a_non_bool_is_refused_both_ways(self) -> None:
        for bad in (0, 1, "", "false", None, [], {}, 0.0):
            with self.subTest(bad=bad):
                with self.assertRaises(wire.WireError):
                    wire.encode_view("b", 1, vm(dictation_available=bad))
                data = json.loads(wire.encode_view("b", 1, vm(**OFF)))
                _set_flag(data, bad)
                with self.assertRaises(wire.WireError):
                    wire.decode_view(json.dumps(data).encode())


class HostFlagTests(Audited):
    """Acceptance 1 and negative 1 through service_host.build: the local view and the net_server wire."""

    def start(self, dictation_part, engines=None):
        servers, ticks = [], itertools.count(1000, 10)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")

        root = make_root(self)
        if engines is not None:
            (root / ".jarvis").mkdir()
            (root / ".jarvis" / "engines.json").write_text(json.dumps(engines), encoding="utf-8")
        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": Brain, "clock": lambda: float(next(ticks)), "wall": lambda: NOW,
                 "dictation": lambda talk: dictation_part(talk, str(root)),
                 "tts": lambda: (NS(speak=lambda _t: b""), ""), "serve": serve,
                 "ledger": lambda _root: ("there", ())}  # LEDGERBIRTH1: the start opens no database in these tests
        host = service_host.build(root, service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=lambda _l: None))
        self.addCleanup(host.stop, 5.0)
        paired = host._registry.pair(host._registry.issue_code(NOW), "phone", NOW)
        self.assertTrue(until(lambda: host._service._inner.feed_counters()["changes"] >= 1))
        conn = FakeConn(req("GET", "/view?since=0", key=paired.key))
        servers[0].handle_connection(conn, TAIL)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        self.assertEqual(b"200", head.split(b" ")[1])
        return host._service.view(port.LOCAL_DEVICE), body

    def test_no_stt_section_serves_false_locally_and_remotely(self) -> None:        # acceptance 1
        local, body = self.start(lambda talk, home: dictation.default_transcriber(talk, home=home))
        self.assertIs(False, local.dictation_available)
        self.assertIs(False, wire.decode_view(body)[2].dictation_available)

    def test_a_refused_stt_section_serves_false(self) -> None:                      # negative 1
        bad = {"stt": {"python": "relative", "script": "x", "model_dir": "y"}}
        local, body = self.start(lambda talk, home: dictation.default_transcriber(talk, home=home), engines=bad)
        self.assertIs(False, local.dictation_available)
        self.assertIs(False, wire.decode_view(body)[2].dictation_available)

    def test_an_engine_leaves_the_wire_bytes_as_before(self) -> None:               # acceptance 1, fake engine
        local, body = self.start(lambda _talk, _home: FakeEngineQueue())
        self.assertIs(True, local.dictation_available)
        self.assertNotIn(b"dictation_available", body)
        self.assertEqual(body, wire.encode_view(*wire.decode_view(body)))


class Mic:
    """A fake microphone; every instance and call is recorded on the class."""
    made: list = []

    def __init__(self):
        self.state, self.limit_reached, self.calls = "idle", False, []
        Mic.made.append(self)

    def start(self):
        self.calls.append("start")
        self.state = "recording"

    def levels(self, n):
        return [0.25, 0.5][:n]

    def stop(self):
        self.calls.append("stop")
        self.state = "done"
        return mic.Wav(b"RIFF-audio", 10.0)

    def cancel(self):
        self.calls.append("cancel")
        self.state = "done"

    def close(self):
        self.calls.append("close")
        self.state = "done"


class Svc(port.FakeService):
    def __init__(self, view):
        super().__init__([view])
        self.uploads = []

    def upload(self, kind, name, data):
        self.uploads.append(kind)
        return "a" * 32


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


class WindowFlagTests(Audited):
    """Acceptance 3-4, negative 3 and the CK10 race: real view.py and QML, a fake service and mic, a fixed clock."""

    def setUp(self) -> None:
        super().setUp()
        self.warnings: list[str] = []
        previous = qInstallMessageHandler(self._message)
        self.addCleanup(qInstallMessageHandler, previous)
        Mic.made.clear()

    def tearDown(self) -> None:
        self.assertEqual([], self.warnings)
        super().tearDown()

    def _message(self, kind, _context, text) -> None:
        if kind != QtMsgType.QtDebugMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", text):
            self.warnings.append(text)

    def open(self, view, start):
        engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        svc = Svc(view)
        win, face = shell.build(engine, svc, lambda: 0.0, shell.MemoryStore(), [(0, 0, 1920, 1080)], 1.0,
                                sample=True, start=start)
        win.setProperty("reducedMotion", True)

        gone = []
        engine.destroyed.connect(lambda *_a: gone.append(True))

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)  # runs the delete now, no timed wait
            self.assertEqual([True], gone, "engine not deleted")
        self.addCleanup(close)
        face.setDictation(Mic, True)
        win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        self.wait_until(lambda: not win.property("animating"), "window still animating")
        frame = QSignalSpy(win.frameSwapped)  # one rendered frame: QQuickWindow polishes and lays out before it
        win.update()
        self.assertTrue(frame.wait(5000), "no frame rendered")
        return win, face, svc

    def wait_until(self, condition, what):
        """Pump Qt events until condition() holds; the 5 s bound fails the test, never returns silently."""
        deadline = QDeadlineTimer(5000)
        while not condition():
            self.assertFalse(deadline.hasExpired(), what)
            QTest.qWait(10)

    @staticmethod
    def drain():
        """Deliver queued Qt events; every call under test is synchronous, so no time needs to pass."""
        QCoreApplication.processEvents()

    @staticmethod
    def item(win, name):
        return next((i for i in walk(win.contentItem()) if i.objectName() == name), None)

    def colour(self, win, glyph):
        shape = self.item(win, glyph)
        return QColor(QQmlExpression(self.engine_context(shape), shape, "data[0].strokeColor").evaluate()[0]).name()

    @staticmethod
    def engine_context(item):
        return QQmlEngine.contextForObject(item)

    def click(self, win, item):
        p = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
        QTest.mouseClick(win, Qt.LeftButton, Qt.NoModifier, p)
        self.drain()

    def started(self):
        return sum(m.calls.count("start") for m in Mic.made)

    CONTROLS = (("reader", "talkButton", "talkMic"),)   # ASTRAFIX6: the ring has no talk button

    def test_off_dims_every_konus_control_and_every_press_is_a_no_op(self) -> None:  # acceptance 3
        for start, control, glyph in self.CONTROLS:
            with self.subTest(start=start):
                win, face, svc = self.open(vm(**OFF), start)
                button = self.item(win, control)
                self.assertIsNotNone(button, control)
                self.assertEqual((False, False, HINT), (button.property("enabled"), face.talkReady, face.talkHint))
                self.assertEqual(HINT, button.property("Accessible.description") or
                                 QQmlExpression(self.engine_context(button), button,
                                                "Accessible.description").evaluate()[0])
                self.assertEqual(TOKENS["color_disabled_glyph"].lower(), self.colour(win, glyph))
                self.click(win, button)
                for source in ("button", "ring", "hotkey"):
                    face.talkToggle(source)
                self.drain()
                self.assertEqual((0, []), (self.started(), svc.uploads))

    def test_absent_keeps_todays_konus(self) -> None:                               # acceptance 3, field absent
        for start, control, glyph in self.CONTROLS:
            with self.subTest(start=start):
                win, face, _svc = self.open(vm(), start)
                button = self.item(win, control)
                self.assertEqual((True, True, ""), (button.property("enabled"), face.talkReady, face.talkHint))
                self.assertNotEqual(TOKENS["color_disabled_glyph"].lower(), self.colour(win, glyph))
                face.talkToggle("hotkey")
                self.assertEqual(1, self.started())
                face.talkToggle("hotkey")
                Mic.made.clear()

    def test_a_flip_back_to_absent_reenables_without_a_restart(self) -> None:      # acceptance 4
        win, face, svc = self.open(vm(**OFF), "reader")
        svc.views = [vm()]
        face.refresh()
        self.drain()
        self.assertEqual((True, ""), (self.item(win, "talkButton").property("enabled"), face.talkHint))
        face.talkToggle("button")
        self.assertEqual(1, self.started())

    def test_the_engine_going_away_mid_listen_drops_the_take(self) -> None:        # CK10 race
        _win, face, svc = self.open(vm(), "reader")
        face.talkToggle("button")                            # listening
        self.assertEqual(1, self.started())
        svc.views = [vm(**OFF)]
        face.refresh()
        face.talkToggle("button")                            # the stop press arrives after the flip
        self.drain()
        self.assertEqual([], svc.uploads)
        self.assertIn("cancel", Mic.made[0].calls)
        self.assertEqual("idle", face._dict._flow.state)

    def test_off_moves_no_text_row_or_pane(self) -> None:                           # negative 3
        def dump(view):
            win, _face, _svc = self.open(view, "reader")
            lst = win.findChild(QObject, "readingList")
            rect = lambda i: (round(i.mapToScene(QPointF(0, 0)).x()), round(i.mapToScene(QPointF(0, 0)).y()),  # noqa: E731
                              round(i.width()), round(i.height()))
            return [(i.objectName(), rect(i), i.isVisible(), i.property("text"))
                    for i in walk(win.contentItem()) if i.objectName() in
                    ("readingView", "readingList", "readingRow", "footer", "composerBody", "dictNotice", "talkButton")
                    ] + [lst.property("count")]
        self.assertEqual(dump(vm()), dump(vm(**OFF)))


if __name__ == "__main__":
    unittest.main()
