"""FACECONVCTL1T: the FACECONVCTL1 plan's tests (A1-A3, N1, N3, N4) and the guards around them."""
from __future__ import annotations

import itertools
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import conv_request
from jarvis.face import board_view, net_server, pane_values, port, service_config, service_host, wire
from jarvis.face.local_service import LocalService
from jarvis.face.port import Command, Refusal, validate
from tests.test_face_local_service import Case, FakeFeed, Port, until
from tests.test_face_net_server import TAIL, FakeConn, req
from tests.test_face_service_host import Brain, _no_home_dictation, _no_tts

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000
REMOTE = "a" * 16
BOARD = pane_values.board({"updated": NOW, "lanes_max": 2,
                           "queue_rows": [{"title": "t", "id": "S1"}, {"title": "u", "id": "S2"}]})


def ctl(action, slice="", n=0):
    return {"name": "conveyor_control", "action": action, "slice": slice, "n": n}


def receipt(request_id, result, reason=None, action="pause"):
    return {"id": request_id, "action": action, "result": result, "reason": reason,
            "at": "2027-01-15T08:00:00Z"}


def controls(requests, now, receipts=()):
    return board_view.controls({"lanes_max": 2, "lanes": 1, "control_receipts": list(receipts)},
                               now, requests)


class ConvctlGuardTests(unittest.TestCase):
    """A1/N1 and A3: only the face command path names the command; stop_slice is never drawn."""

    def test_only_the_face_command_path_names_conveyor_control(self):
        hits = [p.relative_to(ROOT).as_posix() for p in (ROOT / "jarvis").rglob("*.py")
                if "conveyor_control" in p.read_text(encoding="utf-8")]
        self.assertTrue(hits)
        self.assertEqual([h for h in hits if not h.startswith("jarvis/face/")], [])
        self.assertIn("conveyor_control", port.COMMANDS)

    def test_board_tab_offers_every_control_but_stop(self):
        self.assertNotIn("stop_slice", port.CONTROL_ACTIONS)
        qml = (ROOT / "jarvis" / "face" / "qml" / "BoardTab.qml").read_text(encoding="utf-8")
        self.assertNotIn("stop_slice", qml)
        for action in port.CONTROL_ACTIONS:
            self.assertIn('"%s"' % action, qml)

    def test_stop_slice_and_odd_actions_fail_validation(self):
        for action in ("stop_slice", "", "PAUSE", "Pause", "pause ", "pausе", None, 1, True):
            with self.subTest(action=action):
                self.assertIsInstance(validate(ctl(action)), Refusal)

    def test_n_is_a_plain_int_from_0_to_12(self):
        self.assertIsInstance(validate(ctl("set_lanes", n=0)), Command)
        self.assertIsInstance(validate(ctl("set_lanes", n=8)), Command)
        self.assertIsInstance(validate(ctl("set_lanes", n=12)), Command)
        for n in (-1, 13, True, False, 1.0, "3", None):
            with self.subTest(n=n):
                self.assertIsInstance(validate(ctl("set_lanes", n=n)), Refusal)

    def test_slice_text_is_checked(self):
        for value in ("S 1", "S/1", "Sç1", "x" * 65, "\x00", None, 5):
            with self.subTest(value=value):
                self.assertIsInstance(validate(ctl("hold_slice", slice=value)), Refusal)


class ConvctlControlsTests(unittest.TestCase):
    """A2: istendi until 10 minutes, then yanıt yok; a receipt wins at any age."""

    ID = "0123456789abcdef" * 2

    def request(self, created=NOW, slice=""):
        return ({"id": self.ID, "action": "pause", "slice": slice, "created": created},)

    def test_request_reads_asked_until_ten_minutes(self):
        for age, word in ((0, "istendi"), (599, "istendi"), (600, "yanıt yok"), (3600, "yanıt yok"),
                          (-1, "yanıt yok")):
            with self.subTest(age=age):
                self.assertEqual(controls(self.request(), NOW + age)["controlStatus"], word)

    def test_receipt_wins(self):
        for age in (0, 600, 7200):
            with self.subTest(age=age):
                applied = controls(self.request(), NOW + age, [receipt(self.ID, "applied")])
                self.assertEqual(applied["controlStatus"], "uygulandı")
                refused = controls(self.request(), NOW + age, [receipt(self.ID, "refused", "stale_board")])
                self.assertEqual(refused["controlStatus"], "reddedildi: stale_board")

    def test_a_refusal_beats_an_applied_receipt_for_the_same_id(self):
        both = [receipt(self.ID, "applied"), receipt(self.ID, "refused", "x")]
        self.assertEqual(controls(self.request(), NOW, both)["controlStatus"], "reddedildi: x")

    def test_slice_request_goes_to_its_row(self):
        shown = controls(self.request(slice="S1"), NOW)
        self.assertEqual(shown["rowStatus"], {"S1": "istendi"})
        self.assertEqual(shown["controlStatus"], "")

    def test_another_windows_receipt_does_not_answer_mine(self):
        other = [receipt("f" * 32, "applied")]
        self.assertEqual(controls(self.request(), NOW, other)["controlStatus"], "istendi")


class ConvctlServiceTests(Case):
    """N3, N4 and the service path: device keys, the request file, the private layer."""

    def svc(self, requests=True, wall=lambda: NOW, board=BOARD):
        root = self.tmp()
        writer = conv_request.Writer(root, token=None) if requests else None
        feed = FakeFeed({"board": board, "remaining": None,
                         "topics": pane_values.topics({"group": "g", "topics": []})})
        svc = self.service(feed=feed, feed_clock=lambda: 0.0, requests=writer, wall=wall)
        self.assertTrue(until(lambda: svc.feed_counters()["changes"] + svc.feed_counters()["failures"] >= 1))
        return svc, root / "conveyor_requests"

    @staticmethod
    def files(folder):
        return sorted(folder.glob("*.json")) if folder.exists() else []

    def mine(self, svc, device):
        return svc.view(device).conveyor_requests

    def test_local_click_writes_one_request_and_shows_in_the_local_window(self):
        svc, folder = self.svc()
        for device in ("", None, port.LOCAL_DEVICE):
            with self.subTest(device=device):
                self.assertIsInstance(svc.send(ctl("pause"), device=device), Command)
        self.assertEqual(len(self.files(folder)), 3)
        self.assertEqual([r["action"] for r in self.mine(svc, port.LOCAL_DEVICE)], ["pause"] * 3)
        self.assertEqual(svc.view().conveyor_requests, ())

    def test_nine_to_twelve_lanes_pass_the_wire_and_write_a_request(self):  # ORCH-LANECAP2FIX2 F1
        for device in (port.LOCAL_DEVICE, REMOTE):
            svc, folder = self.svc()
            for n in (9, 10, 11, 12):
                with self.subTest(device=device, n=n):
                    command = wire.decode_command(wire.encode_command(validate(ctl("set_lanes", n=n))))
                    self.assertIsInstance(svc.send(ctl(command.action, command.slice, command.n), device=device),
                                          Command)
            written = [conv_request.parse(p.read_bytes(), NOW) for p in self.files(folder)]
            self.assertEqual(sorted(r.n for r in written), [9, 10, 11, 12])

    def test_neg_thirteen_negative_and_bool_lanes_write_no_file(self):
        svc, folder = self.svc()
        for device in (port.LOCAL_DEVICE, REMOTE):
            for n in (13, -1, True, False):
                with self.subTest(device=device, n=n):
                    self.assertIsInstance(svc.send(ctl("set_lanes", n=n), device=device), Refusal)
        self.assertEqual(self.files(folder), [])

    def test_unknown_slice_writes_no_file(self):
        svc, folder = self.svc()
        for command in (ctl("hold_slice", slice="S9"), ctl("prio_up", slice=""), ctl("pause", slice="S1"),
                        ctl("release_slice", slice="s1")):
            with self.subTest(command=command):
                self.assertEqual(svc.send(command, device=REMOTE), Refusal("unknown_slice"))
        self.assertEqual(self.files(folder), [])
        self.assertEqual(self.mine(svc, REMOTE), ())

    def test_refused_clicks_write_no_file(self):
        cases = (({"wall": None}, "clock"), ({"requests": False}, "not_available"),
                 ({"board": pane_values.board({"lanes_max": 2})}, "no_board"))
        for kw, reason in cases:
            with self.subTest(reason=reason):
                svc, folder = self.svc(**kw)
                self.assertEqual(svc.send(ctl("pause"), device=REMOTE), Refusal(reason))
                self.assertEqual(self.files(folder), [])

    def test_bad_devices_are_refused_and_write_no_file(self):
        svc, folder = self.svc()
        for device in ("A" * 16, "a" * 15, "a" * 17, "g" * 16, "LOCAL", 7, b"local"):
            with self.subTest(device=device):
                self.assertIsInstance(svc.send(ctl("pause"), device=device), Refusal)
        self.assertEqual(self.files(folder), [])

    def test_race_two_windows_each_see_their_own(self):
        svc, folder = self.svc()
        gate, out = threading.Barrier(2), {}

        def click(device, action):
            gate.wait(10)
            out[device] = svc.send(ctl(action), device=device)

        threads = [threading.Thread(target=click, args=(port.LOCAL_DEVICE, "pause")),
                   threading.Thread(target=click, args=(REMOTE, "resume"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual({k: type(v) for k, v in out.items()}, {port.LOCAL_DEVICE: Command, REMOTE: Command})
        self.assertEqual(len(self.files(folder)), 2)
        local, remote = self.mine(svc, port.LOCAL_DEVICE), self.mine(svc, REMOTE)
        self.assertEqual([r["action"] for r in local], ["pause"])
        self.assertEqual([r["action"] for r in remote], ["resume"])
        self.assertEqual(svc.view().conveyor_requests, ())
        answers = [receipt(local[0]["id"], "applied"), receipt(remote[0]["id"], "refused", "paused", "resume")]
        self.assertEqual(controls(local, local[0]["created"], answers)["controlStatus"], "uygulandı")
        self.assertEqual(controls(remote, remote[0]["created"], answers)["controlStatus"], "reddedildi: paused")

    def test_default_service_writes_one_request(self):  # CLREV F1 / CDX F1: default() wires the wall clock
        root = self.tmp()
        feed = FakeFeed({"board": BOARD, "remaining": None,
                         "topics": pane_values.topics({"group": "g", "topics": []})})
        svc = LocalService.default(root, Port(), clock=itertools.count(1).__next__, feed=feed)
        self.addCleanup(svc.stop)
        self.assertTrue(until(lambda: svc.feed_counters()["changes"] >= 1))
        self.assertIsInstance(svc.send(ctl("pause"), device=REMOTE), Command)
        self.assertEqual(len(list(root.rglob("conveyor_requests/*.json"))), 1)


class ConvctlFixTests(unittest.TestCase):
    """FACECONVCTL1TFIX2: CDX F2-F5."""

    def test_wire_decode_refuses_bad_n_and_slice(self):  # CDX F2
        good = {"action": "pause", "slice": "S1", "n": 0}
        self.assertEqual(wire.decode_command(wire.encode_command(Command("conveyor_control", **good))).n, 0)
        for bad in ({"n": "3"}, {"n": 13}, {"n": -1}, {"slice": "Sç1"}, {"slice": "x" * 65}, {"slice": "S 1"}):
            with self.subTest(bad=bad):
                body = json.dumps({"wire": wire.WIRE, "name": "conveyor_control", "fields": {**good, **bad}}).encode()
                with self.assertRaises(wire.WireError):
                    wire.decode_command(body)

    def test_empty_action_with_no_n_is_refused(self):  # CDX F3
        self.assertIsInstance(validate(ctl("", n=None)), Refusal)

    def test_request_ids_are_32_lowercase_hex(self):  # CDX F4
        def ok(rid):
            return port.is_canonical_conveyor_requests(({"id": rid, "action": "pause", "slice": "", "created": NOW},))
        self.assertTrue(ok("0123456789abcdef" * 2))
        for rid in ("x", "a" * 31, "a" * 33, "A" * 32, "g" * 32, 7):
            with self.subTest(rid=rid):
                self.assertFalse(ok(rid))

    def test_refusal_without_reason_reads_plain(self):  # CDX F5
        rid = ConvctlControlsTests.ID
        req = ({"id": rid, "action": "pause", "slice": "", "created": NOW},)
        self.assertEqual(controls(req, NOW, [receipt(rid, "refused", None)])["controlStatus"], "reddedildi")


class ConvctlHostTests(unittest.TestCase):
    """FACECONVCTL1TFIX3 F1 (CLREV F2): the service_host service takes a remote click through net_server."""

    def test_remote_click_through_the_host_writes_one_request_and_shows_istendi(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root, servers, inner = Path(tmp.name), [], []
        feed = FakeFeed({"board": BOARD, "remaining": None,
                         "topics": pane_values.topics({"group": "g", "topics": []})})

        def service(*args, **kwargs):  # the host's own kwargs (requests=, wall=) pass through unchanged
            inner.append(LocalService(*args, **{**kwargs, "feed": feed, "feed_clock": lambda: 0.0}))
            return inner[-1]

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        ticks = itertools.count(1000)
        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": Brain, "clock": lambda: float(next(ticks)), "wall": lambda: NOW,
                 "dictation": _no_home_dictation, "tts": _no_tts, "service": service, "serve": serve}
        host = service_host.build(root, service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5.0)
        self.assertTrue(until(lambda: inner[0].feed_counters()["changes"] >= 1))
        registry = host._registry
        key = registry.pair(registry.issue_code(NOW), "phone", NOW).key

        def ask(raw):
            conn = FakeConn(raw)
            servers[0].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), body

        click = wire.encode_command(Command("conveyor_control", action="hold_slice", slice="S1", n=0))
        status, body = ask(req("POST", "/command", click, key))
        self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)))
        self.assertEqual(len(list((root / "talk" / "state" / "conveyor_requests").glob("*.json"))), 1)
        status, body = ask(req("GET", "/view?since=0", key=key))
        view = wire.decode_view(body)[2]
        self.assertEqual([r["slice"] for r in view.conveyor_requests], ["S1"])
        self.assertEqual(board_view.controls(view.board, NOW, view.conveyor_requests)["rowStatus"], {"S1": "istendi"})
        lanes = wire.encode_command(Command("conveyor_control", action="set_lanes", slice="", n=12))
        status, body = ask(req("POST", "/command", lanes, key))  # ORCH-LANECAP2FIX2 F1
        self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)))
        written = [conv_request.parse(p.read_bytes(), NOW)
                   for p in (root / "talk" / "state" / "conveyor_requests").glob("*.json")]
        self.assertEqual([(r.n, r.origin) for r in written if r.action == "set_lanes"], [(12, "remote")])


class ConvctlViewClockTests(unittest.TestCase):
    """FACECONVCTL1TFIX3 F2 (CLREV F3): request ages run on the wall clock, never the monotonic window clock."""

    def test_request_age_uses_wall_not_the_monotonic_window_clock(self):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtGui import QGuiApplication
        from jarvis.face import view
        QGuiApplication.instance() or QGuiApplication([])
        vm = port.ViewModel(rows=(), ring="idle", focus_label="", mode="yazili", window="normal", link="ok",
                            board=BOARD, conveyor_requests=({"id": ConvctlControlsTests.ID, "action": "pause",
                                                             "slice": "", "created": NOW},))
        wall = [NOW]
        face = view.FaceView(port.FakeService(views=(vm,)), lambda: 1234.5, wall=lambda: wall[0])
        face.refresh()
        for at, status in ((NOW, "istendi"), (NOW + 599, "istendi"), (NOW + 600, "yanıt yok")):
            with self.subTest(at=at):
                wall[0] = at
                face._update_panes()
                self.assertEqual(face.conveyor["controlStatus"], status)


if __name__ == "__main__":
    unittest.main()
