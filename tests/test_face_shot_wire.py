"""SHOTWIRE1: shell.build gives the paired (uploading) window one ShotAttach; a local window gets none."""
from __future__ import annotations

import itertools
import os
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis.face import local_service, net_server, port, service_config, service_host, shell, shot_attach, wire  # noqa: E402
from jarvis.face.port import Command  # noqa: E402
from tests.test_face_host_feed import NOW, make_root  # noqa: E402
from tests.test_face_host_parity import Transcriber, _speaking_tts  # noqa: E402
from tests.test_face_local_service import until  # noqa: E402
from tests.test_face_net_server import TAIL, FakeConn, req  # noqa: E402
from tests.test_face_service_host import Brain  # noqa: E402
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
    def build(self, service):
        engine = QQmlApplicationEngine()
        with mock.patch.object(shot_attach, "_settle_once", lambda: None):  # bound at ShotAttach construction
            win, face = shell.build(engine, service, lambda: 0.0, shell.MemoryStore(), AREA, 1.0, wall=lambda: WALL)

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


class ImportAllowanceTest(unittest.TestCase):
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
