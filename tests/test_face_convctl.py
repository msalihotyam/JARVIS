"""FACECONVCTL1T: the FACECONVCTL1 plan's tests (A1-A3, N1, N3, N4) and the guards around them."""
from __future__ import annotations

import itertools
import json
import threading
import unittest
from pathlib import Path

from jarvis import conv_request
from jarvis.face import board_view, pane_values, port, wire
from jarvis.face.local_service import LocalService
from jarvis.face.port import Command, Refusal, validate
from tests.test_face_local_service import Case, FakeFeed, Port, until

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

    def test_n_is_a_plain_int_from_0_to_8(self):
        self.assertIsInstance(validate(ctl("set_lanes", n=0)), Command)
        self.assertIsInstance(validate(ctl("set_lanes", n=8)), Command)
        for n in (-1, 9, True, False, 1.0, "3", None):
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
        for bad in ({"n": "3"}, {"n": 9}, {"n": -1}, {"slice": "Sç1"}, {"slice": "x" * 65}, {"slice": "S 1"}):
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


if __name__ == "__main__":
    unittest.main()
