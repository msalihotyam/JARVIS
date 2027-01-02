"""FACENET1: the face port's network end. Fake connections drive handle_connection; one real loopback socket."""
import ast
import ipaddress
import json
import re
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from jarvis.face import devices, net_server, port, remaining, wire
from tests.adversarial import HOSTILE_JSON, HOSTILE_TEXT, deep_json, each

NOW = 1_000_000.0
VIEW = port.present([], {"ring": "idle"}, None, "yazili", "small", "ok")
TAIL = "100.64.0.7"
LINE = re.compile(r"face_net route=\S+ device=\S+ status=\d+ bytes=\d+ ms=\d+")
DEVICE_FIELD = re.compile(r" device=\S+ ")
DIGIT_ID = "1234567890123456"  # hex-valid device id made of digits only
SOURCE = Path(net_server.__file__)
DEBT_MARKER = re.compile(r"(?i)\b(?:short[-_ ]?cuts?|ponytail|todo|fixme|xxx|hack)\b(?:\([^)\n]*\))?\s*[:\-]")
NO_CAP = re.compile(r"(?i)\b(?:un-?bounded|un-?capped|no (?:cap|limit|upper bound)|without (?:bound|limit)|never evicted)\b")
PAIRING_RUNS = 200  # NETSRVFLAKY1 acceptance 3: the flake loop, committed


def assert_code_never_logged(case, lines, code):
    """The issued code is in no line; past the device id field (random hex, may hold 8 digits) no 8-digit run either."""
    case.assertRegex(code, r"^\d{8}$")
    for line in lines:
        case.assertRegex(line, LINE)
        case.assertNotIn(code, line)
        case.assertNotRegex(DEVICE_FIELD.sub(" device=- ", line), r"\d{8}")


class DigitIdRegistry(devices.Registry):
    """Pairs every device under DIGIT_ID: the id shape that made the old any-8-digits log assert flake."""

    def pair(self, code, name, now):
        with mock.patch.object(devices.secrets, "token_hex", lambda _n: DIGIT_ID):
            return super().pair(code, name, now)


class FakeConn:
    """recv hands out data; when slow is the fake monotonic list, an empty buffer times out and moves it 1 s."""

    def __init__(self, data=b"", slow=None):
        self.data, self.slow, self.sent, self.closed = data, slow, b"", False

    def settimeout(self, _seconds):
        pass

    def recv(self, size):
        if not self.data and self.slow is not None:
            self.slow[0] += 1.0
            raise socket.timeout()
        piece, self.data = self.data[:size], self.data[size:]
        return piece

    def sendall(self, data):
        self.sent += data

    def close(self):
        self.closed = True


class BrokenService:
    def view(self):
        raise RuntimeError("view")

    def send(self, _command, device=""):
        raise RuntimeError("send")


def req(method, target, body=b"", key=None, ctype="application/json", extra=""):
    lines = [f"{method} {target} HTTP/1.1", "Host: x"]
    if key is not None:
        lines.append(f"Authorization: Bearer {key}")
    if method == "POST":
        lines += [f"Content-Type: {ctype}", f"Content-Length: {len(body)}"]
    return ("\r\n".join(lines) + "\r\n" + extra + "\r\n").encode("latin-1") + body


def cmd(name, **fields):
    return wire.encode_command(port.validate({"name": name, **fields}, VIEW))


D2 = {"send_text": {"text": "hi"}, "set_mode": {"mode": "sesli"}, "talk_start": {}, "talk_stop": {},
      "talk_cancel": {}, "transcript_clear": {"blob_id": "0" * 32}}


class DeviceFake(port.FakeService):
    """port.FakeService that also takes the server's device keyword and keeps it apart."""

    def __init__(self, views):
        super().__init__(views)
        self.devices = []

    def send(self, command, device=""):
        self.devices.append(device)
        return super().send(command)


class Harness:
    def __init__(self, case, local=False, service=None, sink=None, registry=devices.Registry, **options):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.registry = registry(tmp.name)
        self.service = service or DeviceFake((VIEW,))
        self.mono, self.sleeps, self.lines, self.blobs, self.blob_devices = [0.0], [], [], [], []
        self.local = self.pair(net_server_local_name()) if local else None
        options = {"view_wait": 0, "poll": 0, "clock": lambda: NOW, "monotonic": lambda: self.mono[0],
                   "sleep": self.sleeps.append, "log": self.lines.append, **options}
        self.server = net_server.Server(self.service, self.registry, net_server.LOOPBACK, 0, (),
                                        sink or self.sink, self.local[0] if local else None, **options)

    def sink(self, kind, name, body, device=""):
        self.blobs.append((kind, name, body))
        self.blob_devices.append(device)
        return "b1"

    def pair(self, name="phone"):
        paired = self.registry.pair(self.registry.issue_code(NOW), name, NOW)
        return paired.device.id, paired.key

    def ask(self, raw, peer=TAIL, slow=False):
        conn = FakeConn(raw, self.mono if slow else None)
        self.server.handle_connection(conn, peer)
        assert conn.closed
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        return (int(head.split(b" ")[1]) if head else 0), body


def net_server_local_name():
    return "local window"  # local_pair.LOCAL_NAME; the server never imports local_pair


class AlertSeenTests(unittest.TestCase):
    """E3SEEN2: "Gördüm" from the paired second PC. The service gets it only for the alert that is shown now."""
    ALERT = {"id": "job_blocked:a-1", "tier": "A", "text": "Acil: veri kaybı riski var.", "step": "telegram"}
    THIS_PC_ONLY = frozenset({"attach_screenshot", "pair_code", "phone_approve_on", "phone_approve_off",
                              "remaining_start", "card_tap", "attach_file", "send_to_phone", "resize", "recap", "view_open", "view_close",
                              "work_go"})  # VXMARK1; HOSTPACK2 (Salih 30 Ara 13:36): brain_choice left

    def setUp(self):
        view = port.present([], {"ring": "idle"}, None, "yazili", "small", "ok", alert=self.ALERT)
        self.h = Harness(self, local=True, service=DeviceFake((view,)))
        self.device, self.key = self.h.pair("Nitro")

    def press(self, key, beside=(), **fields):
        """One press as raw JSON: fields go into the command's own fields, beside next to them."""
        body = {**json.loads(wire.encode_command(port.Command("alert_seen", alert_id=self.ALERT["id"]))), **dict(beside)}
        body["fields"] = {**body["fields"], **fields}
        return self.h.ask(req("POST", "/command", json.dumps(body).encode("utf-8"), key=key))

    def assertNothingReached(self):
        self.assertEqual(([], [], []), (self.h.service.commands, self.h.service.refused, self.h.service.devices))

    def test_neg_a_revoked_device_cannot_mark_an_alert_seen(self):
        self.h.registry.revoke(self.device)
        for key in (self.key, "0" * len(self.key), None):  # revoked, never paired, no key at all
            self.assertEqual((401, b""), self.press(key))
        self.assertNothingReached()

    def test_neg_an_unknown_alert_id_is_refused(self):
        for bad in ("job_blocked:a-2", "job_blocked:a-1 ", "JOB_BLOCKED:A-1", "job_blocked:a", "x", ""):
            with self.subTest(bad):
                status, body = self.press(self.key, alert_id=bad)
                self.assertEqual((200, port.Refusal("unknown_alert")), (status, wire.decode_command_response(body)[0]))
        self.h.service.views = [VIEW]  # no alert is open any more
        self.h.service.view()
        self.assertEqual(port.Refusal("unknown_alert"), wire.decode_command_response(self.press(self.key)[1])[0])
        self.assertNothingReached()

    def test_neg_an_extra_argument_is_refused(self):
        self.assertEqual(200, self.press(self.key)[0])  # the same raw press with nothing added is a good one
        del self.h.service.commands[:], self.h.service.devices[:]
        for more in ({"text": "hi"}, {"job_id": "a-1"}, {"device": self.device}, {"origin": "local"}):
            with self.subTest(more):
                self.assertEqual((wire.STATUS_MALFORMED, b""), self.press(self.key, **more))
                self.assertEqual((wire.STATUS_MALFORMED, b""), self.press(self.key, beside=more))
        for value in (None, ["job_blocked:a-1"], 1, True, {"id": "job_blocked:a-1"}):
            with self.subTest(value):
                self.assertEqual((wire.STATUS_MALFORMED, b""), self.press(self.key, alert_id=value))
        self.assertNothingReached()

    def test_neg_no_other_command_joined_the_remote_set(self):
        self.assertEqual(self.THIS_PC_ONLY, frozenset(port.COMMANDS) - net_server.REMOTE_COMMANDS)
        self.assertEqual(frozenset(), net_server.REMOTE_COMMANDS - frozenset(port.COMMANDS))

    def test_the_second_pc_gets_the_answer_of_the_local_window(self):
        far = self.press(self.key)
        self.assertEqual((200, None), (far[0], wire.decode_command_response(far[1])[0]))
        body = wire.encode_command(port.Command("alert_seen", alert_id=self.ALERT["id"]))
        self.assertEqual(far, self.h.ask(req("POST", "/command", body, key=self.h.local[1]), net_server.LOOPBACK))
        self.assertEqual([port.Command("alert_seen", alert_id=self.ALERT["id"])] * 2, self.h.service.commands)
        self.assertEqual([self.device, self.h.local[0]], self.h.service.devices)


class RouteTests(unittest.TestCase):
    def test_the_four_routes_answer(self):
        h = Harness(self)
        code = h.registry.issue_code(NOW)
        status, body = h.ask(req("POST", "/pair", wire.encode_pair_request(code, "phone")))
        self.assertEqual(status, 200)
        device, key = wire.decode_pair_response(body)
        self.assertEqual(h.registry.check(key, NOW), device)
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        self.assertEqual(status, 200)
        _boot, version, view = wire.decode_view(body)
        self.assertEqual((version, view), (1, VIEW))
        self.assertEqual(h.ask(req("GET", f"/view?since={version}", key=key)), (204, b""))
        status, body = h.ask(req("POST", "/command", cmd("send_text", text="hi"), key=key))
        self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)))
        self.assertEqual(len(h.service.commands), 1)
        extra = "".join(f"{k}: {v}\r\n" for k, v in wire.encode_blob_headers("audio", "a.wav").items())
        status, body = h.ask(req("POST", "/blob", b"abc", key, net_server.BLOB_TYPE, extra))
        self.assertEqual((status, wire.decode_blob_response(body)), (200, (None, "b1")))
        self.assertEqual(h.blobs, [("audio", "a.wav", b"abc")])
        self.assertEqual(len(h.lines), 5)
        for line in h.lines:
            self.assertRegex(line, LINE)
            self.assertNotIn(key, line)
            self.assertNotIn(code, line)

    def test_remote_d2_names_reach_the_service(self):
        h = Harness(self)
        _device, key = h.pair()
        for name, fields in D2.items():
            status, body = h.ask(req("POST", "/command", cmd(name, **fields), key=key))
            self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)), name)
        self.assertEqual([c.name for c in h.service.commands], list(D2))

    def test_paging_names_reach_the_service_from_both_setups_and_folded_comes_back(self):
        """FACECILA4C: show_older / show_newest are remote and local; a field never passes; folded rides /view."""
        paged = port.ViewModel(**{**dict(zip(port.ViewModel.__slots__, VIEW._key())), "folded": 7})
        h = Harness(self, local=True, service=DeviceFake((paged,)))
        device, key = h.pair()
        for who, peer in ((key, TAIL), (h.local[1], net_server.LOOPBACK)):
            for name in ("show_older", "show_newest"):
                status, body = h.ask(req("POST", "/command", cmd(name), key=who), peer)
                self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)), name)
        self.assertEqual([c.name for c in h.service.commands], ["show_older", "show_newest"] * 2)
        self.assertEqual(h.service.devices, [device] * 2 + [h.local[0]] * 2)  # each device pages only itself
        for fields in ({"text": "x"}, {"n": 1}):
            raw = json.dumps({"wire": 1, "name": "show_older", "fields": fields}).encode()
            status, _body = h.ask(req("POST", "/command", raw, key=key))
            self.assertEqual(status, wire.STATUS_MALFORMED, fields)
        self.assertEqual(len(h.service.commands), 4)  # a field-bearing show_older reached nothing
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        self.assertEqual((status, wire.decode_view(body)[2].folded), (200, 7))

    def test_remote_forbidden_names_never_reach_the_service(self):
        h = Harness(self, local=True)
        _device, key = h.pair()
        for peer in (TAIL, net_server.LOOPBACK):  # a remote device on 127.0.0.1 stays remote
            for name in ("attach_screenshot", "pair_code", "phone_approve_on", "phone_approve_off"):
                status, body = h.ask(req("POST", "/command", cmd(name), key=key), peer)
                refusal, result = wire.decode_command_response(body)
                self.assertEqual((status, refusal, result), (200, port.Refusal("local_only"), None))
        self.assertEqual((h.service.commands, h.service.refused), ([], []))
        self.assertIsNone(h.registry._code)

    def ask_pair_code(self, h):
        status, body = h.ask(req("POST", "/command", cmd("pair_code"), key=h.local[1]), net_server.LOOPBACK)
        refusal, result = wire.decode_command_response(body, pair_code=True)
        self.assertEqual((status, refusal), (200, None))
        self.assertIsNotNone(result)
        self.assertIsNotNone(h.registry._code)
        self.assertEqual(h.service.commands, [])
        self.assertTrue(h.lines)
        return result["code"]

    def test_local_window_may_ask_a_pair_code_that_is_never_logged(self):
        h = Harness(self, local=True)
        assert_code_never_logged(self, h.lines, self.ask_pair_code(h))

    def test_pair_code_log_check_holds_on_a_digit_only_device_id_and_still_bites(self):
        h = Harness(self, local=True, registry=DigitIdRegistry)
        self.assertEqual(h.local[0], DIGIT_ID)
        code = self.ask_pair_code(h)
        self.assertTrue(any(f"device={DIGIT_ID} " in line for line in h.lines))  # the old any-8-digits assert fails here
        assert_code_never_logged(self, h.lines, code)
        for planted in (f"face_net route=/command device={DIGIT_ID} status=200 bytes={code} ms=0",
                        f"face_net route=/command device={code} status=200 bytes=1 ms=0",
                        f"face_net route=/command device={DIGIT_ID} status=200 bytes=1 ms=0 {code}"):
            with self.subTest(planted=planted), self.assertRaises(AssertionError):
                assert_code_never_logged(self, h.lines + [planted], code)
        with self.assertRaises(AssertionError):  # any other 8-digit run outside the device field still fails
            assert_code_never_logged(self, h.lines + [f"face_net route=/x device={DIGIT_ID} status=200 bytes=87654321 ms=0"],
                                     code)

    def test_pair_code_log_check_holds_over_200_fresh_pairings(self):
        """NETSRVFLAKY1 A3 as a named test: 200 fresh random device ids and codes, the log check never flakes."""
        runs = 0
        for i in range(PAIRING_RUNS):
            with self.subTest(run=i):
                h = Harness(self, local=True)
                assert_code_never_logged(self, h.lines, self.ask_pair_code(h))
                runs += 1
        self.assertEqual(runs, 200)

    def test_local_key_from_a_tailnet_peer_is_401(self):
        h = Harness(self, local=True)
        self.assertEqual(h.ask(req("POST", "/command", cmd("pair_code"), key=h.local[1]), TAIL), (401, b""))
        self.assertEqual((h.sleeps, h.service.commands, h.server.counts["unauthorized"]), ([0.25], [], 1))
        self.assertIsNone(h.registry._code)

    def test_local_key_from_a_tailnet_peer_is_401_conveyor_control(self):
        h = Harness(self, local=True)
        self.assertEqual(h.ask(req("POST", "/command", cmd("conveyor_control", action="pause", slice="", n=0), key=h.local[1]), TAIL), (401, b""))
        self.assertEqual((h.sleeps, h.service.commands, h.server.counts["unauthorized"]), ([0.25], [], 1))
        self.assertIsNone(h.registry._code)

    def test_without_a_local_device_nobody_is_local(self):
        h = Harness(self)
        _device, key = h.pair(net_server_local_name())
        status, body = h.ask(req("POST", "/command", cmd("pair_code"), key=key), net_server.LOOPBACK)
        self.assertEqual((status, wire.decode_command_response(body)[0]), (200, port.Refusal("local_only")))
        self.assertIsNone(h.registry._code)


def output_view():
    """A view whose one reply row has one file chip JARVIS made (local_service._with_turn_chips' form)."""
    row = port.Row(entry_id="reply:" + "a" * 32, kind="text", who=port.WHO["jarvis"], label="JARVIS", text="Hazır",
                   time="10:15", chips=(port.Chip(name="rapor.docx", size=None, kind="file"),))
    return port.ViewModel((row,), "idle", "", "sesli", "ring", frozenset(), link="ok")


class OutputGetRemoteTests(unittest.TestCase):
    """CHATFILEGATE1: output_get through the net door, as the Nitro and as the Predator's own window."""

    FIELDS = {"entry_id": "reply:" + "a" * 32, "index": 0, "job": "0" * 32}

    def ask(self, h, fields, key, peer=TAIL):
        raw = json.dumps({"wire": 1, "name": "output_get", "fields": fields}).encode()
        return h.ask(req("POST", "/command", raw, key=key), peer)

    def test_extra_name_or_path_field_is_malformed_and_reaches_nothing(self):
        h = Harness(self, service=DeviceFake((output_view(),)))
        _device, key = h.pair()
        for extra in ({"name": "rapor.docx"}, {"path": "C:\\x\\rapor.docx"}, {"index": True}, {"index": "0"}, {"index": None}):
            with self.subTest(extra=extra):
                status, body = self.ask(h, {**self.FIELDS, **extra}, key)
                self.assertEqual(status, wire.STATUS_MALFORMED)
                self.assertNotIn(b"rapor", body)
        self.assertEqual(h.service.commands, [])

    def test_no_key_is_refused(self):
        h = Harness(self, service=DeviceFake((output_view(),)))
        self.assertEqual(self.ask(h, self.FIELDS, None)[0], wire.STATUS_UNAUTHORIZED)
        self.assertEqual(h.service.commands, [])

    def test_both_setups_reach_the_service_as_their_own_device(self):
        h = Harness(self, local=True, service=DeviceFake((output_view(),)))
        device, key = h.pair()
        for who, peer in ((key, TAIL), (h.local[1], net_server.LOOPBACK)):
            status, body = self.ask(h, self.FIELDS, who, peer)
            self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)))
        self.assertEqual(h.service.devices, [device, h.local[0]])
        self.assertEqual(h.service.commands, [port.Command("output_get", **self.FIELDS)] * 2)
        for line in h.lines:
            self.assertRegex(line, LINE)
            self.assertNotIn("reply:", line)
            self.assertNotIn("0" * 32, line)

    def test_routes_unchanged(self):
        """The bytes ride the speech door's GET /blob/out/<kind>/<job>/0: no route is added for them."""
        self.assertEqual(net_server.ROUTES, frozenset({("POST", "/pair"), ("GET", "/view"), ("POST", "/command"),
                                                       ("POST", "/blob")}))
        h = Harness(self)
        _device, key = h.pair()
        for target in ("/output", "/file", "/blob/out/file/" + "0" * 32 + "/0"):
            with self.subTest(target=target):
                self.assertEqual(h.ask(req("GET", target, key=key))[0], 404)


class BindTests(unittest.TestCase):
    def test_bind_matrix(self):
        never = ("0.0.0.0", "::", "8.8.8.8", "10.0.0.5", "172.16.0.1", "192.168.1.2", "localhost", "127.0.0.2",  # nosec B104 - refused-bind negative case, never bound
                 "::ffff:100.64.0.7", "100.128.0.1", "100.064.0.7", " 100.64.0.7", None, 1)
        each(self, never, lambda bind: self.assertEqual(net_server.bind_check(bind, [bind]), "bind"))
        self.assertEqual(net_server.bind_check("", [TAIL]), "disabled")
        self.assertIsNone(net_server.bind_check(net_server.LOOPBACK, []))
        self.assertIsNone(net_server.bind_check(TAIL, [TAIL]))
        self.assertEqual(net_server.bind_check(TAIL, []), "absent")
        self.assertEqual(net_server.bind_check(TAIL, lambda: 1 / 0), "absent")
        wide = (ipaddress.ip_network("0.0.0.0/0"),)
        self.assertEqual(net_server.bind_check("8.8.8.8", ["8.8.8.8"], wide), "bind")
        self.assertEqual(net_server.bind_check(TAIL, [TAIL], wide), "bind")

    def test_serve_refusals_never_open_a_socket(self):
        opened = []
        cases = (("0.0.0.0", 0, {}, "bind"), ("", 0, {}, "disabled"), (net_server.LOOPBACK, 70000, {}, "port"),  # nosec B104 - refused-bind negative case, never bound
                 (net_server.LOOPBACK, 0, {"bogus": 1}, "options"))
        nan, inf, Int = float("nan"), float("inf"), type("Int", (int,), {})  # Int: an int subclass
        bad = {"max_peers": (None, True, False, nan, inf, -inf, 0, -1, 1.5, 2.0, "4", Int(4),
                             10**400, 2**53 + 1, 65536 + 1),  # AUD3R-S1-FIX3: above the ceiling
               "max_failures": (None, True, nan, inf, 0, -1, 3.0, "5", Int(5), 1.5, 10**400, 2**53 + 1, 1000 + 1),
               "lock_seconds": (None, True, nan, inf, -inf, 0, 0.0, -1, "300", Int(300), 1e-300, 0.5, 10**400, 1e9),
               "auth_delay": (None, True, nan, inf, -inf, -0.5, -1, "0.5", 10**400, 2**63)}  # AUD3R-S1-PSFIX
        cases += tuple((net_server.LOOPBACK, 0, {name: value}, "options") for name, values in bad.items()
                       for value in values)
        self.assertEqual(len(cases), 4 + 52)
        for bind, number, extra, why in cases:
            got = net_server.serve(port.FakeService((VIEW,)), None, bind, number, (), None,
                                   socket_factory=lambda: opened.append(1), **extra)
            self.assertEqual(got, port.Refusal(why), (bind, extra))
        self.assertEqual(opened, [])

    def test_an_absent_tailnet_address_retries_the_same_address(self):
        seen, bound = [], []

        def interfaces():
            seen.append(1)
            return [TAIL] if len(seen) > 2 else []  # serve()'s own check, one absent retry, then up

        class Listener:
            def bind(self, address):
                bound.append(address)

            def listen(self, _n):
                pass

            def settimeout(self, _s):
                pass

            def getsockname(self):
                return bound[-1]

            def accept(self):
                time.sleep(0.01)
                raise socket.timeout()

            def close(self):
                pass

        server = net_server.serve(port.FakeService((VIEW,)), None, TAIL, net_server.PORT, interfaces, None,
                                  socket_factory=Listener)
        self.assertTrue(server.listening.wait(10))
        self.assertEqual(server.stop(), "stopped")
        self.assertEqual((bound, server.counts["bind_retries"]), ([(TAIL, net_server.PORT)], 1))


class RequestMatrixTests(unittest.TestCase):
    def test_bad_requests_answer_empty_and_the_server_keeps_serving(self):
        h = Harness(self)
        _device, key = h.pair()
        good = cmd("send_text", text="hi")
        not_found = [req("PUT", "/view"), req("GET", "/command"), req("POST", "/view", b"{}"),
                     req("GET", "/view/../x"), req("GET", "//view"), req("GET", "/%2e%2e/view"),
                     req("GET", "/VIEW"), req("GET", "/")]
        bad = [req("POST", "/command?x=1", good, key), req("GET", "/view", key=key, extra="X-A: " + "a" * 9000 + "\r\n"),
               req("POST", "/command", good, key) + b"x", req("POST", "/command", good, key, extra="Transfer-Encoding: chunked\r\n"),
               req("POST", "/command", good, key, extra="Content-Encoding: gzip\r\n"), req("POST", "/command", good, key, ctype=""),
               req("POST", "/command", b"\xff\xfe", key), req("POST", "/command", deep_json(1000).encode(), key),
               req("POST", "/blob", b"x" * 9, key, net_server.BLOB_TYPE), b"GET /view\r\n\r\n", b"GET /view HTTP/1.1\r\n\xff: x\r\n\r\n"]
        bad += [req("POST", "/command", text.encode(), key) for text in HOSTILE_JSON]
        cases = [(404, raw) for raw in not_found] + [(400, raw) for raw in bad]

        def check(case):
            self.assertEqual(h.ask(case[1]), (case[0], b""))
            self.assertEqual(h.ask(req("GET", "/view?since=0", key=key))[0], 200)

        each(self, cases, check)
        self.assertEqual((h.service.commands, h.blobs, h.server.counts["crashes"]), ([], [], 0))

    def test_short_body_is_unanswered_and_slow_sender_gets_400(self):
        h = Harness(self)
        _device, key = h.pair()
        self.assertEqual(h.ask(req("POST", "/command", cmd("send_text", text="hi"), key)[:-3]), (0, b""))
        self.assertIn("status=0", h.lines[-1])
        self.assertEqual(h.ask(b"GET /view HTTP/1.1\r\n", slow=True), (400, b""))
        self.assertGreaterEqual(h.mono[0], net_server.READ_TIMEOUT)
        self.assertEqual(h.service.commands, [])

    def test_a_crash_answers_500_and_the_next_request_is_served(self):
        h = Harness(self, service=BrokenService(), sink=lambda *_a, **_k: 42)
        _device, key = h.pair()
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key)), (500, b""))
        extra = "".join(f"{k}: {v}\r\n" for k, v in wire.encode_blob_headers("audio", "a.wav").items())
        self.assertEqual(h.ask(req("POST", "/blob", b"abc", key, net_server.BLOB_TYPE, extra)), (500, b""))
        self.assertEqual(h.server.counts["crashes"], 2)
        code = h.registry.issue_code(NOW)
        self.assertEqual(h.ask(req("POST", "/pair", wire.encode_pair_request(code, "tab")))[0], 200)


class AuthTests(unittest.TestCase):
    def test_every_bad_key_is_one_401_with_the_same_delay(self):
        h = Harness(self)
        _device, key = h.pair()
        gone_id, gone = h.pair("old")
        h.registry.revoke(gone_id)
        wrong = key[:-1] + ("0" if key[-1] != "0" else "1")
        headers = ["", "Authorization: Basic abc\r\n", "Authorization: Bearer \r\n", "Authorization: bearer " + key + "\r\n",
                   "Authorization: Bearer " + wrong + "\r\n", "Authorization: Bearer " + gone + "\r\n"]  # a non-ascii head is a 400 before auth
        for i, extra in enumerate(headers):
            peer = f"100.64.1.{i}"
            self.assertEqual(h.ask(req("GET", "/view?since=0", extra=extra), peer), (401, b""), i)
            self.assertEqual(h.ask(req("POST", "/command", cmd("send_text", text="hi"), extra=extra), peer), (401, b""), i)
        self.assertEqual(h.sleeps, [net_server.AUTH_DELAY] * (2 * len(headers)))
        self.assertEqual(h.service.commands, [])
        for line in h.lines:
            self.assertIn("device=- status=401", line)

    def test_a_locked_address_is_refused_even_with_the_right_key(self):
        h = Harness(self)
        _device, key = h.pair()
        for _ in range(net_server.MAX_FAILURES):
            self.assertEqual(h.ask(req("GET", "/view?since=0", key="0" * len(key)))[0], 401)
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key), "100.64.0.8")[0], 200)
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key)), (401, b""))
        self.assertEqual(len(set(h.sleeps)), 1)
        h.mono[0] += net_server.LOCK_SECONDS + 1
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key))[0], 200)

    def test_pair_flood_burns_the_code_and_caps_devices(self):
        h = Harness(self)
        code = h.registry.issue_code(NOW)
        miss = "1" * 8 if code != "1" * 8 else "2" * 8
        for i in range(5):
            self.assertEqual(h.ask(req("POST", "/pair", wire.encode_pair_request(miss, "x")), f"100.64.2.{i}"), (401, b""))
        self.assertEqual(h.ask(req("POST", "/pair", wire.encode_pair_request(code, "x")), "100.64.2.9"), (401, b""))
        self.assertEqual(h.registry.list(), ())
        for i in range(devices.MAX_DEVICES):
            h.pair(f"d{i}")
        code = h.registry.issue_code(NOW)
        if type(code) is str:
            self.assertEqual(h.ask(req("POST", "/pair", wire.encode_pair_request(code, "five")))[0], 401)
        self.assertEqual(sum(not d.revoked for d in h.registry.list()), devices.MAX_DEVICES)


class BusyRegistryTests(unittest.TestCase):
    """DEVREGFIX2: a registry a living writer holds is a 503, never a failed login."""

    def setUp(self):
        patch = mock.patch.object(devices, "LOCK_WAIT", 0)
        patch.start()
        self.addCleanup(patch.stop)
        self.now = [NOW]
        self.h = Harness(self, clock=lambda: self.now[0])
        self.key = self.h.pair()[1]
        self.wrong = self.key[:-1] + ("A" if self.key[-1] != "A" else "Q")
        self.other = devices.Registry(self.h.registry.path.parent)
        self.other.path = self.h.registry.path
        self.now[0] = NOW + devices.SEEN_EVERY  # last_seen is due: a check needs the lock

    def view(self, key):
        return self.h.ask(req("GET", "/view?since=0", key=key))

    def counted(self):
        return self.h.server.counts["unauthorized"], len(self.h.sleeps)

    def test_busy_answers_lock_nobody_out_and_a_wrong_key_is_still_counted(self):
        with self.other._locked():
            for _ in range(net_server.MAX_FAILURES + 1):
                self.assertEqual(self.view(self.key), (503, b""))
            self.assertEqual(self.h.ask(req("POST", "/command", cmd("send_text", text="hi"), key=self.key)), (503, b""))
            self.assertEqual(self.counted(), (0, 0))
            self.assertEqual(self.view(self.wrong), (401, b""))
            self.assertEqual(self.counted(), (1, 1))
        self.assertEqual(self.h.service.commands, [])
        self.assertEqual(self.view(self.key)[0], 200)

    def test_a_busy_answer_does_not_forget_earlier_failures(self):
        with self.other._locked():
            for _ in range(net_server.MAX_FAILURES - 1):
                self.assertEqual(self.view(self.wrong)[0], 401)
            self.assertEqual(self.view(self.key)[0], 503)
            self.assertEqual(self.view(self.wrong)[0], 401)
            self.assertEqual(self.view(self.key)[0], 401)  # locked: a held registry is no way around it
        self.assertEqual(self.view(self.key)[0], 401)

    def test_an_unreadable_registry_is_still_a_counted_401(self):
        self.h.registry.path.write_bytes(b"{")
        with self.other._locked():
            self.assertEqual(self.view(self.key), (401, b""))
        self.assertEqual(self.view(self.key), (401, b""))
        self.assertEqual(self.counted(), (2, 2))

    def test_pairing_while_the_registry_is_held_keeps_the_code_and_pairs_later(self):
        code = self.h.registry.issue_code(self.now[0])
        ask = req("POST", "/pair", wire.encode_pair_request(code, "tab"))
        with self.other._locked():
            for _ in range(devices.MAX_ATTEMPTS + 1):
                self.assertEqual(self.h.ask(ask), (503, b""))
        self.assertEqual((self.counted(), len(self.h.registry.list())), ((0, 0), 1))
        self.assertEqual(self.h.ask(ask)[0], 200)
        self.assertEqual(len(self.h.registry.list()), 2)
        assert_code_never_logged(self, self.h.lines, code)


class RacingRegistry(devices.Registry):
    """Runs racer once inside check: requests that land between the lock check and the success."""
    racer = None

    def check(self, key, now):
        racer, self.racer = self.racer, None
        if racer:
            racer()
        return super().check(key, now)


def peer(i):
    return f"100.64.{i // 256}.{i % 256}"


class PeerMapTests(unittest.TestCase):
    """AUD3R-S1: the per-peer failure map is bounded; expired lockouts go first, then the oldest entry."""

    def fail_auth(self, h, who, times=1):
        for _ in range(times):
            self.assertEqual(h.ask(req("GET", "/view?since=0"), who), (401, b""))

    def test_the_map_never_grows_past_the_default_cap(self):
        self.assertEqual(net_server.MAX_PEERS, 256)
        h = Harness(self)
        for i in range(net_server.MAX_PEERS + 40):
            self.fail_auth(h, peer(i))
            self.assertLessEqual(len(h.server._peers), net_server.MAX_PEERS)
        self.assertEqual(list(h.server._peers), [peer(i) for i in range(40, net_server.MAX_PEERS + 40)])

    def test_expired_lockouts_are_pruned_before_the_oldest_entry(self):
        h = Harness(self, max_peers=4)
        self.fail_auth(h, "100.64.0.1")
        self.fail_auth(h, "100.64.0.2")
        self.fail_auth(h, "100.64.0.3", net_server.MAX_FAILURES)  # locked until LOCK_SECONDS
        self.fail_auth(h, "100.64.0.4")
        h.mono[0] += net_server.LOCK_SECONDS + 1
        self.fail_auth(h, "100.64.0.5")
        self.assertEqual(list(h.server._peers), ["100.64.0.1", "100.64.0.2", "100.64.0.4", "100.64.0.5"])

    def test_with_nothing_expired_the_oldest_entry_is_dropped(self):
        h = Harness(self, max_peers=3)
        self.fail_auth(h, "100.64.0.1", net_server.MAX_FAILURES)  # an unexpired lock is not pruned as expired
        self.fail_auth(h, "100.64.0.2")
        self.fail_auth(h, "100.64.0.3")
        h.mono[0] += net_server.LOCK_SECONDS - 1
        self.fail_auth(h, "100.64.0.4")
        self.assertEqual(list(h.server._peers), ["100.64.0.2", "100.64.0.3", "100.64.0.4"])

    def test_live_failure_count_not_pruned_at_cap(self):  # PPNET1
        h = Harness(self, max_peers=3)
        _device, key = h.pair()
        self.fail_auth(h, TAIL, net_server.MAX_FAILURES)
        self.fail_auth(h, "100.64.0.2", net_server.MAX_FAILURES)
        h.mono[0] = net_server.LOCK_SECONDS  # both lockouts are over
        self.fail_auth(h, TAIL, net_server.MAX_FAILURES - 1)
        self.fail_auth(h, "100.64.0.3")
        self.fail_auth(h, "100.64.0.4")  # at the cap: only the address with no failure since its lockout goes
        self.assertEqual(list(h.server._peers), [TAIL, "100.64.0.3", "100.64.0.4"])
        self.fail_auth(h, TAIL)  # the kept count reaches the limit, so the right key is refused too
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key), TAIL), (401, b""))

    def test_expired_until_reset_on_new_failure(self):  # PPNET1
        h = Harness(self)
        self.fail_auth(h, TAIL, net_server.MAX_FAILURES)
        self.assertEqual(h.server._peers, {TAIL: [0, net_server.LOCK_SECONDS]})
        h.mono[0] = net_server.LOCK_SECONDS  # the first moment the lock is over
        self.fail_auth(h, TAIL)
        self.assertEqual(h.server._peers, {TAIL: [1, float("-inf")]})

    def test_failures_during_a_lockout_keep_the_lock_and_are_not_pruned_after_it(self):  # PPNET1
        h = Harness(self, max_peers=2)
        self.fail_auth(h, TAIL, net_server.MAX_FAILURES)
        h.mono[0] = net_server.LOCK_SECONDS - 1
        self.fail_auth(h, TAIL, 2)
        self.assertEqual(h.server._peers, {TAIL: [2, net_server.LOCK_SECONDS]})  # the running lock is not cut short
        self.fail_auth(h, "100.64.0.2", net_server.MAX_FAILURES)
        h.mono[0] += net_server.LOCK_SECONDS  # both are over; only the second has no failure since
        self.fail_auth(h, "100.64.0.3")
        self.assertEqual(list(h.server._peers), [TAIL, "100.64.0.3"])

    def test_a_running_lock_is_not_pruned_as_expired(self):  # PPNET1
        h = Harness(self, max_peers=2)
        self.fail_auth(h, "100.64.0.1")
        self.fail_auth(h, "100.64.0.2", net_server.MAX_FAILURES)
        h.mono[0] = net_server.LOCK_SECONDS - 1
        self.fail_auth(h, "100.64.0.3")  # nothing is over, so the oldest entry goes and the lock stays
        self.assertEqual(list(h.server._peers), ["100.64.0.2", "100.64.0.3"])

    def test_a_phone_failing_while_others_fill_the_table_keeps_its_exact_count(self):  # PPNET1, CK10
        h = Harness(self, max_peers=8)
        for who in [TAIL] + [peer(i) for i in range(7)]:
            self.fail_auth(h, who, net_server.MAX_FAILURES)
        h.mono[0] = net_server.LOCK_SECONDS  # a full table of ended lockouts
        start, statuses = threading.Barrier(5), []

        def fail(who, times):
            start.wait(30)
            for _ in range(times):
                statuses.append(h.ask(req("GET", "/view?since=0"), who))
        threads = [threading.Thread(target=fail, args=(TAIL, 4), daemon=True)]
        threads += [threading.Thread(target=fail, args=(peer(100 + i), 1), daemon=True) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(statuses, [(401, b"")] * 8)
        self.assertEqual(h.server._peers, {who: [n, float("-inf")] for who, n in
                                           [(TAIL, 4)] + [(peer(100 + i), 1) for i in range(4)]})

    def test_a_cap_of_one_keeps_only_the_newest_peer(self):  # AUD3R-S1-PSFIX: a cap below 1 is refused at serve()
        h = Harness(self, max_peers=1)
        self.fail_auth(h, "100.64.0.1", 2)
        self.assertEqual(h.server._peers, {"100.64.0.1": [2, float("-inf")]})
        self.fail_auth(h, "100.64.0.2")
        self.assertEqual((list(h.server._peers), h.server.counts["crashes"]), (["100.64.0.2"], 0))

    def test_the_ceilings_are_accepted_and_the_defaults_unchanged(self):  # AUD3R-S1-FIX3
        self.assertEqual((net_server.MAX_PEERS, net_server.MAX_FAILURES), (256, 5))
        self.assertEqual((net_server.MAX_PEERS_CEILING, net_server.MAX_FAILURES_CEILING), (65536, 1000))
        h = Harness(self, max_peers=65536, max_failures=1000)
        self.assertEqual((h.server._max_peers, h.server._max_failures), (65536, 1000))
        for options in ({"max_peers": 65536 + 1}, {"max_failures": 1000 + 1}):
            with self.assertRaises(TypeError, msg=repr(options)):
                Harness(self, **options)

    def test_a_bad_guard_number_never_builds_a_server(self):
        for options in ({"max_peers": 0}, {"max_peers": None}, {"max_failures": float("nan")},
                        {"lock_seconds": float("inf")}, {"auth_delay": None}):
            with self.assertRaises(TypeError, msg=repr(options)):
                Harness(self, **options)

    def test_a_locked_peer_at_the_cap_gets_401_for_the_full_lock(self):
        h = Harness(self)
        _device, key = h.pair()
        self.fail_auth(h, TAIL, net_server.MAX_FAILURES)
        for i in range(1, net_server.MAX_PEERS):
            self.fail_auth(h, peer(1000 + i))
        self.assertEqual(len(h.server._peers), net_server.MAX_PEERS)
        h.mono[0] = net_server.LOCK_SECONDS - 0.001
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key)), (401, b""))
        h.mono[0] = net_server.LOCK_SECONDS
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key))[0], 200)
        self.assertNotIn(TAIL, h.server._peers)

    def test_only_401_paths_count_and_a_success_clears_the_tally(self):
        h = Harness(self)
        _device, key = h.pair()
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key))[0], 200)
        self.assertIn(h.ask(b"\xff\r\n\r\n")[0], (400,))
        self.assertIn(h.ask(req("GET", "/nothing", key=key))[0], (404,))
        self.assertEqual(h.server._peers, {})
        self.fail_auth(h, TAIL, 2)
        self.assertEqual(h.server._peers, {TAIL: [2, float("-inf")]})
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key))[0], 200)
        self.assertEqual(h.server._peers, {})

    def test_routes_and_remote_commands_are_unchanged(self):
        self.assertEqual(net_server.ROUTES, frozenset({("POST", "/pair"), ("GET", "/view"), ("POST", "/command"),
                                                       ("POST", "/blob")}))
        self.assertEqual(net_server.REMOTE_COMMANDS, frozenset({
            "send_text", "stop_job", "set_mode", "talk_start", "talk_stop", "talk_cancel", "transcript_clear",
            "attach_blob", "detach", "attachment_to_phone", "speak_request", "speak_stop", "conveyor_control",
            "show_older", "show_newest", "remaining_add", "remaining_remove", "output_get", "topic_open",
            "alert_seen", "brain_choice"}))  # CHANGED ASSERT (HOSTPACK2, Salih 30 Ara 13:36)

    def test_hostile_peer_strings_stay_bounded(self):
        h = Harness(self, max_peers=4)

        def check(who):
            self.fail_auth(h, who)
            self.assertLessEqual(len(h.server._peers), 4)
        each(self, HOSTILE_TEXT, check)
        self.assertEqual(h.server.counts["crashes"], 0)

    def test_a_racing_success_never_wipes_a_lock(self):
        h = Harness(self, registry=RacingRegistry)
        _device, key = h.pair()
        h.registry.racer = lambda: self.fail_auth(h, TAIL, net_server.MAX_FAILURES)
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key))[0], 200)  # checked before the racing lock
        self.assertEqual(h.ask(req("GET", "/view?since=0", key=key)), (401, b""))

    def test_remote_failures_racing_the_local_window_and_a_remote_device(self):
        h = Harness(self, local=True, max_peers=8)
        _device, key = h.pair()
        statuses = {"local": [], "nitro": [], "flood": []}

        def flood(n):  # records only: an assert raised on a worker thread never reaches the result
            for i in range(40):
                statuses["flood"].append(h.ask(req("GET", "/view?since=0"), peer(n * 100 + i)))

        def good(name, who, use):
            for _ in range(20):
                statuses[name].append(h.ask(req("GET", "/view?since=0", key=use), who)[0])
        threads = [threading.Thread(target=flood, args=(n,), daemon=True) for n in range(4)]
        threads += [threading.Thread(target=good, args=("local", net_server.LOOPBACK, h.local[1]), daemon=True),
                    threading.Thread(target=good, args=("nitro", "100.64.9.9", key), daemon=True)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(statuses, {"local": [200] * 20, "nitro": [200] * 20, "flood": [(401, b"")] * 160})
        self.assertLessEqual(len(h.server._peers), 8)
        self.assertEqual(h.server.counts["crashes"], 0)


class WaiterTests(unittest.TestCase):
    def test_a_third_wait_releases_the_oldest_and_stop_releases_the_rest(self):
        h = Harness(self, view_wait=60, poll=0.01)
        device, key = h.pair()
        results = {}

        def wait(n):
            results[n] = h.ask(req("GET", "/view?since=1", key=key))

        threads = [threading.Thread(target=wait, args=(n,), daemon=True) for n in range(3)]
        for n, thread in enumerate(threads):
            thread.start()
            for _ in range(500):
                if n == 2 or len(h.server._waiters.get(device, [])) == n + 1:
                    break
                time.sleep(0.01)
        threads[0].join(5)
        self.assertEqual(results.get(0), (204, b""))
        self.assertEqual(h.server.stop(), "stopped")
        for thread in threads:
            thread.join(5)
        self.assertEqual(results, {0: (204, b""), 1: (204, b""), 2: (204, b"")})


class LateDoor:
    """A listening socket that lets its one connection in only once the stop waits for the accept loop."""

    def __init__(self, conn):
        self.conn, self.joining, self.accepting = conn, threading.Event(), threading.Event()

    def bind(self, *_a):
        pass

    listen = settimeout = close = bind

    def getsockname(self):
        return net_server.LOOPBACK, 1

    def accept(self):
        self.accepting.set()
        if self.conn is None or not self.joining.wait(5):
            raise TimeoutError
        conn, self.conn = self.conn, None
        return conn, (net_server.LOOPBACK, 5)


class HeldConn(FakeConn):
    """Its handler is over only once somebody waits for that handler."""

    def __init__(self):
        super().__init__()
        self.here, self.asked = threading.Event(), threading.Event()

    def close(self):  # a handler closes its connection last, also when the server stops
        me, real = threading.current_thread(), threading.current_thread().join

        def join(timeout=None):
            self.asked.set()
            real(timeout)

        me.join = join
        self.here.set()
        self.asked.wait(10)
        super().close()


class StopTests(unittest.TestCase):
    """HOSTPACK6FIX2: a stop waits for every connection the accept loop let in, within its one deadline."""

    def server(self, **more):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return net_server.serve(port.FakeService((VIEW,)), devices.Registry(tmp.name), net_server.LOOPBACK, 0, (), None,
                                max_connections=1, auth_delay=0, read_timeout=3, clock=lambda: NOW,
                                log=lambda _line: None, **more)

    def test_neg_a_connection_let_in_during_the_stop_is_waited_for(self):
        conn = HeldConn()
        door = LateDoor(conn)
        server = self.server(socket_factory=lambda: door)
        self.addCleanup(conn.asked.set)
        self.assertTrue(server.listening.wait(5))
        self.assertTrue(door.accepting.wait(5))  # listening is set before the loop runs: a stop could come first
        real = server._main.join

        def join(timeout=None):
            door.joining.set()
            real(timeout)
            conn.here.wait(5)

        server._main.join = join
        self.assertEqual("stopped", server.stop())
        self.assertTrue(conn.here.is_set())  # it was let in after the stop began
        self.assertTrue(conn.closed)

    def test_neg_a_thread_that_never_started_does_not_break_the_stop(self):
        server = self.server()
        self.assertTrue(server.listening.wait(5))
        server._threads.append(threading.Thread())  # the accept loop puts it in the list before it starts it
        self.assertEqual("stopped", server.stop())
        server._main = threading.Thread()
        self.assertEqual("stopped", server.stop())


class SocketTests(unittest.TestCase):
    def test_one_real_loopback_socket_and_a_busy_second_connection(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lines = []
        server = net_server.serve(port.FakeService((VIEW,)), devices.Registry(tmp.name), net_server.LOOPBACK, 0, (),
                                  None, max_connections=1, auth_delay=0, read_timeout=3, clock=lambda: NOW,
                                  log=lines.append)
        self.addCleanup(server.stop)
        self.assertTrue(server.listening.wait(5))
        first = socket.create_connection((net_server.LOOPBACK, server.port), timeout=5)
        self.addCleanup(first.close)
        for _ in range(500):
            if server._active == 1:
                break
            time.sleep(0.01)
        second = socket.create_connection((net_server.LOOPBACK, server.port), timeout=5)
        self.addCleanup(second.close)
        try:
            self.assertEqual(second.recv(1), b"")
        except (ConnectionResetError, ConnectionAbortedError):
            pass
        first.sendall(req("GET", "/view?since=0"))
        answer = b""
        while chunk := first.recv(4096):
            answer += chunk
        self.assertTrue(answer.startswith(b"HTTP/1.1 401 "), answer[:40])
        self.assertEqual(server.counts["busy"], 1)
        self.assertEqual(server.stop(), "stopped")
        self.assertRegex(lines[0], LINE)


class VoiceCmdRemoteTests(unittest.TestCase):
    """VOICECMD3RB: a phone's L0 words over the real server into the service that service_host.build makes."""

    def built(self):
        from tests import test_face_host_parity as parity  # it imports this module
        with mock.patch.object(parity, "ROWS", ()):
            return parity.ParityCase.start(self)

    def say(self, h, key, words):
        """Send over the wire -> the reply row the same device then reads back over the wire."""
        status, body = h.ask(req("POST", "/command", cmd("send_text", text=words), key=key))
        self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)), words)  # no turn made
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        self.assertEqual(status, 200)
        return self.newest(wire.decode_view(body)[2])

    def newest(self, view):
        rows = [r for r in view.rows if r.entry_id.startswith("voice:")]
        return max(rows, key=lambda r: int(r.entry_id.partition(":")[2])).text

    def say_local(self, run, words):
        self.assertIsNone(run.service.send({"name": "send_text", "text": words}, port.LOCAL_DEVICE).entry_id, words)
        return self.newest(run.local_view())

    def chat(self, run, send, words):
        """The words become one turn of the host's stand-in brain and no command answers them."""
        rows, replies = run.svc._voice_n, sum(r.entry_id.startswith("reply:") for r in run.local_view().rows)
        self.assertRegex(send(words), r"^in:pc:", words)
        self.assertEqual(run.svc._voice_n, rows, words)
        for _ in range(500):  # the next turn waits for this one: the queue is short
            if sum(r.entry_id.startswith("reply:") for r in run.local_view().rows) > replies:
                return
            time.sleep(0.01)
        self.fail("no reply: " + words)

    def chat_remote(self, run, h, key, words):
        def send(words):
            status, body = h.ask(req("POST", "/command", cmd("send_text", text=words), key=key))
            self.assertEqual(status, 200)
            return wire.decode_command_response(body, send_text=True)[1]["turn"]
        self.chat(run, send, words)

    def chat_local(self, run, words):
        self.chat(run, lambda words: run.service.send({"name": "send_text", "text": words},
                                                      port.LOCAL_DEVICE).entry_id, words)

    def with_jobs(self, run, *rows):
        from tests.test_face_local_service import VoiceJobs
        self.addCleanup(setattr, run.svc, "_jobs", run.svc._jobs)
        run.svc._jobs = VoiceJobs(*rows)  # a stand-in source: the host starts no job here
        return run.svc._jobs

    def test_remote_device_cannot_confirm_another_devices_cancel(self):
        from tests.test_face_local_service import ls
        run = self.built()
        jobs = self.with_jobs(run, ("j1", "Gizli", "running", True))
        self.assertIsInstance(run.service.send({"name": "resize", "size": "small"}, port.LOCAL_DEVICE), port.Command)
        h = Harness(self, service=run.service)
        (_a, key_a), (_b, key_b) = h.pair("phone"), h.pair("nitro")
        self.assertEqual(self.say(h, key_a, "iptal"), ls._VOICE_ASK_STOP)
        self.chat_remote(run, h, key_b, "evet durdur")  # plain words from a device that was asked nothing
        self.chat_local(run, "evet durdur")  # nor can the local window
        self.assertEqual(jobs.stops, [])
        self.assertEqual(self.say(h, key_a, "evet durdur"), ls._VOICE_STOPPED)
        self.chat_remote(run, h, key_a, "evet durdur")
        self.assertEqual(jobs.stops, ["j1"])
        self.assertEqual(self.say_local(run, "iptal"), ls._VOICE_ASK_STOP)  # and the other way round
        self.chat_remote(run, h, key_b, "evet durdur")
        self.assertEqual(jobs.stops, ["j1"])

    def test_card_tap_from_the_phone_link_is_refused(self):
        from tests import test_face_host_parity as parity
        run = self.built()
        parity.act_start(run, "local")
        card_id = next(iter(run.local_view().open_cards))
        self.assertIn(card_id, run.remote_view().open_cards)  # the other device sees the question
        h = Harness(self, service=run.service)
        _device, key = h.pair("nitro")
        children = len(run.intake.calls)
        item_id = run.local_view().remaining_ids[0]
        for fields in ({"name": "card_tap", "card_id": card_id, "choice": "approve"},
                       {"name": "card_tap", "card_id": card_id, "choice": "reject"},
                       {"name": "remaining_start", "item_id": item_id}):
            raw = wire.encode_command(port.Command(**fields))
            status, body = h.ask(req("POST", "/command", raw, key=key))
            self.assertEqual((status, wire.decode_command_response(body)[0]), (200, port.Refusal("local_only")), fields)
            self.assertEqual(run.service.send(fields, "a" * 16), port.Refusal("local_only"))  # the service itself too
        self.assertEqual(run.local_view().open_cards, frozenset({card_id}))
        self.assertEqual(len(run.intake.calls), children)

    def test_status_and_cancel_read_the_jobs_of_now_on_the_built_host(self):
        from jarvis.face import voice_cmd
        run = self.built()
        h = Harness(self, service=run.service)
        _device, key = h.pair("phone")
        for say in (lambda words: self.say(h, key, words), lambda words: self.say_local(run, words)):
            jobs = self.with_jobs(run, ("j1", "Gizli", "running", True))
            self.assertEqual(say("durum"), "1 iş sürüyor.")
            jobs.rows.append(("j2", "B", "running", True))  # just begun: no view was built since
            self.assertEqual(say("durum"), "2 iş sürüyor.")
            jobs.rows.append(("j3", "C", "running", True))
            self.assertEqual(say("iptal"), voice_cmd.ASK_CANCEL.text)  # asks which one, picks none
            self.assertEqual(jobs.stops, [])

    def test_jobs_the_pane_left_out_are_told_on_the_built_host(self):
        from tests.test_face_local_service import ls, vc, with_bad_row
        run = self.built()
        h = Harness(self, service=run.service)
        _device, key = h.pair("phone")
        many = [(f"j{n}", "Gizli", "running", n == 0) for n in range(201)]  # one Durdur in the pane
        for say, chat in ((lambda words: self.say(h, key, words), lambda words: self.chat_remote(run, h, key, words)),
                          (lambda words: self.say_local(run, words), lambda words: self.chat_local(run, words))):
            for rows, build, status in ((many, ls.build_view, "en az 200 iş sürüyor."),
                                        (many[:1], with_bad_row, "en az 1 iş sürüyor.")):
                jobs = self.with_jobs(run, *rows)
                with mock.patch.object(ls, "build_view", build):
                    self.assertEqual(say("durum"), status)
                    self.assertEqual(say("iptal"), vc.ASK_CANCEL.text)
                    chat("evet durdur")  # nothing was asked, so there is no yes to give
                self.assertEqual(jobs.stops, [])

    def test_finished_jobs_and_an_unreadable_confirm_on_the_built_host(self):
        from tests.test_face_local_service import ls
        run = self.built()
        h = Harness(self, service=run.service)
        _device, key = h.pair("phone")
        for say in (lambda words: self.say(h, key, words), lambda words: self.say_local(run, words)):
            jobs = self.with_jobs(run, *((f"d{n}", "Gizli", "done", True) for n in range(25)))
            self.assertEqual(say("durum"), "Süren iş yok.")
            jobs.rows.append(("j1", "Gizli", "running", True))
            self.assertEqual(say("durum"), "1 iş sürüyor.")
            self.assertEqual(say("iptal"), ls._VOICE_ASK_STOP)
            with mock.patch.object(jobs, "jobs", side_effect=RuntimeError("x")):
                self.assertEqual(say("evet durdur"), ls._VOICE_FAILED)  # not "gone": nothing was read
            self.assertEqual(jobs.stops, [])
            self.assertEqual(say("evet durdur"), ls._VOICE_STOPPED)
            self.assertEqual(jobs.stops, ["j1"])

    def test_topic_is_chosen_by_voice_on_the_built_host(self):
        from tests.test_face_local_service import TITLES, Store, StoreFeed, ls, until, vc
        run = self.built()
        store = Store()
        for name, value in (("_focus", store), ("_feed", StoreFeed(store))):  # stands in for the host's own store
            self.addCleanup(setattr, run.svc, name, getattr(run.svc, name))
            setattr(run.svc, name, value)
        run.svc._fed_at = ls._NEVER_FED
        run.svc._wake.set()
        self.assertTrue(until(lambda: len((run.local_view().topics or {}).get("topics", [])) == 3))
        h = Harness(self, service=run.service)
        (_a, key_a), (_b, key_b) = h.pair("phone"), h.pair("nitro")
        self.assertEqual(self.say(h, key_a, "yeni konu"), vc.ASK_TOPIC.text)
        self.chat_remote(run, h, key_b, "beta konu")  # plain words from a device that was asked nothing
        self.assertEqual(store.proposals, [])
        self.assertEqual(self.say(h, key_a, "beta konu"), ls._VOICE_TOPIC)
        self.assertEqual((store.focus.topic, len(store.proposals)), (TITLES[1], 1))
        self.assertEqual(self.say_local(run, "yeni konu"), vc.ASK_TOPIC.text)
        self.assertEqual(self.say_local(run, "gamma konu"), ls._VOICE_TOPIC)
        self.assertEqual((store.focus.topic, len(store.proposals)), (TITLES[2], 2))

    def test_resume_asks_first_then_reaches_conveyor_control_on_the_built_host(self):
        from tests.test_face_local_service import ls
        run = self.built()
        h = Harness(self, service=run.service)
        device, key = h.pair("phone")
        with mock.patch.object(run.svc, "_requests", mock.Mock(wraps=run.svc._requests)) as writer:
            for say in (lambda words: self.say(h, key, words), lambda words: self.say_local(run, words)):
                asked = writer.submit.call_count
                self.assertEqual(say("devam"), ls._VOICE_ASK_RESUME)
                self.assertEqual(writer.submit.call_count, asked)  # nothing before the yes
                self.assertEqual(say("evet devam"), ls._VOICE_RESUMED)
        self.assertEqual([(c.args, c.kwargs["origin"], c.kwargs["device"]) for c in writer.submit.call_args_list],
                         [(("resume",), "remote", device), (("resume",), "local", None)])

    def test_remote_pause_reaches_conveyor_control(self):
        from tests.test_face_local_service import ls
        run = self.built()
        h = Harness(self, service=run.service)
        device, key = h.pair("phone")
        requests = run.svc._requests
        with mock.patch.object(run.svc, "_requests", mock.Mock(wraps=requests)) as writer:
            self.assertEqual(self.say(h, key, "duraklat"), ls._VOICE_PAUSED)
            receipt = run.service.send({"name": "send_text", "text": "duraklat"}, port.LOCAL_DEVICE)
            self.assertIsNone(receipt.entry_id)
            self.assertEqual(run.local_view().rows[-1].text, ls._VOICE_PAUSED)
        self.assertEqual([(c.args, c.kwargs["origin"], c.kwargs["device"]) for c in writer.submit.call_args_list],
                         [(("pause",), "remote", device), (("pause",), "local", None)])
        for who in (device, port.LOCAL_DEVICE):
            self.assertEqual([r["action"] for r in run.service.view(who).conveyor_requests], ["pause"], who)


def live_run(run, run_id, preview=""):
    """AC3WIRE1: a work run as the host holds it after its child started and wrote one snapshot; no process here."""
    from jarvis import job_sources, talk_tg_wire, work_card
    from jarvis.work_ledger import RunState, StepState, WorkRun, WorkStep, step_key

    class Child:
        def alive(self):
            return True

        def close(self):
            return None
    job_id = run.host._jobs.begin("work_run", run_id, stoppable=True)
    now = run.host._work._now()  # the clock that later judges the row's age
    step = WorkStep(run_id, step_key(run_id, 1, "write"), 1, "write", StepState.RUNNING, now)
    row = work_card.build_row(WorkRun(run_id, RunState.BUILDING, now, now), (step,), job_id=job_id, at=now,
                              redact=talk_tg_wire.speech_redactor(), preview=preview)
    reports = run.host._root / "talk" / "state" / "work_runs"
    reports.mkdir(parents=True, exist_ok=True)
    if work_card.write_snapshot(job_sources.snapshot_path(reports, job_id), run_id, row) is not True:
        raise AssertionError("no snapshot")
    run.host._work._live[run_id] = (job_id, Child())
    return job_id


class CorrectionBuiltTests(unittest.TestCase):
    """AC3WIRE1: target, inbox and detail on the service service_host.build makes, from the wire and the local window."""

    built = VoiceCmdRemoteTests.built
    chat, chat_remote = VoiceCmdRemoteTests.chat, VoiceCmdRemoteTests.chat_remote
    chat_local = VoiceCmdRemoteTests.chat_local

    def setUp(self):
        self.run_ = self.built()
        self.h = Harness(self, service=self.run_.service)
        _id, self.key = self.h.pair("nitro")

    def view(self, side):
        if side == "local":
            return self.run_.local_view()
        status, body = self.h.ask(req("GET", "/view?since=0", key=self.key))
        self.assertEqual(status, 200)
        return wire.decode_view(body)[2]

    def order(self, side, words):
        """Send words that must not become a turn."""
        if side == "local":
            got = self.run_.service.send({"name": "send_text", "text": words}, port.LOCAL_DEVICE)
            self.assertIsNone(got.entry_id, words)
            return
        status, body = self.h.ask(req("POST", "/command", cmd("send_text", text=words), key=self.key))
        self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)), words)

    def inbox(self, run_id):
        from jarvis import work_inbox
        got = work_inbox.read(self.run_.host._root / "talk" / "state" / "work_runs", run_id)
        return [c.text for c in got] if type(got) in (list, tuple) else []

    def wait(self, pred, what):
        from tests.test_face_local_service import until
        self.assertTrue(until(pred), what)

    def voice(self, side):
        return [r.text for r in self.view(side).rows if r.entry_id.startswith("voice:")]

    def test_plain_text_during_a_run_is_still_a_normal_turn(self):
        live_run(self.run_, "r1")
        for words in ("merhaba", "bunu düzelt: başlık", "düzelt başlık"):
            self.chat_remote(self.run_, self.h, self.key, words)
            self.chat_local(self.run_, words)
        self.assertEqual(self.inbox("r1"), [])

    def test_two_running_jobs_ask_which_one(self):
        from tests.test_face_local_service import ls
        live_run(self.run_, "r1")
        live_run(self.run_, "r2")
        for n, (side, name) in enumerate((("remote", "r1"), ("local", "r2")), 1):
            before = len(self.voice(side))
            self.order(side, f"düzelt: {side} başlık")
            asked = self.voice(side)[before:]
            self.assertEqual(len(asked), 1, side)
            self.assertIn(asked[0], (ls._FIX_ASK.format("r1, r2"), ls._FIX_ASK.format("r2, r1")))
            self.assertNotIn(f"{side} başlık", self.inbox("r1") + self.inbox("r2"))
            self.order(side, name)
            self.wait(lambda name=name, side=side: self.inbox(name) == [f"{side} başlık"], side)
            # The row comes after the inbox write: without this wait it could fall into the next side's count.
            self.wait(lambda n=n, side=side: self.voice(side).count(ls._FIX_STORED) == n, side)

    def test_only_the_device_that_was_asked_can_answer(self):
        live_run(self.run_, "r1")
        live_run(self.run_, "r2")
        self.order("remote", "düzelt: başlık")
        self.chat_local(self.run_, "r1")
        self.assertEqual(self.inbox("r1") + self.inbox("r2"), [])

    def test_typed_correction_reaches_the_inbox_of_the_running_job(self):
        from tests.test_face_local_service import ls
        live_run(self.run_, "r1")
        for n, side in enumerate(("remote", "local"), 1):
            self.order(side, f"düzelt: {side} başlık")
            self.wait(lambda n=n: len(self.inbox("r1")) == n, side)
            self.wait(lambda n=n, side=side: self.voice(side).count(ls._FIX_STORED) == n, side)
        self.assertEqual(self.inbox("r1"), ["remote başlık", "local başlık"])
        self.assertFalse([r for r in self.run_.local_view().rows if r.entry_id.startswith("reply:")])  # no turn

    def test_dictated_correction_takes_the_same_path(self):
        from types import SimpleNamespace

        from jarvis.face import draft_insert
        from tests import test_face_host_parity as parity
        live_run(self.run_, "r1")
        spoken = SimpleNamespace(status="done", text="çalışan işe: başlığı kısalt", truncated=False, reason="")
        with mock.patch.object(parity.Transcriber, "result", lambda _self, _id: spoken):
            for n, side in enumerate(("remote", "local"), 1):
                blob, body = parity.AUDIO[side], parity.AUDIO[side].encode("ascii")
                if side == "remote":
                    self.assertIsNotNone(parity._upload(self.run_, "audio", "a.wav", body))
                    seen = self.run_.remote_view  # the device that uploaded it
                else:
                    self.run_.service.sink("audio", "a.wav", body)
                    seen = self.run_.local_view
                self.wait(lambda seen=seen, blob=blob: [t for t in seen().transcripts if t.blob_id == blob
                                                        and t.state == "done"], side)
                words = next(t.text for t in seen().transcripts if t.blob_id == blob)
                self.order(side, draft_insert.append("", words).text)  # as the window's draft sends it
                self.wait(lambda n=n: self.inbox("r1") == ["başlığı kısalt"] * n, side)

    def test_built_service_sends_job_detail_to_a_window(self):
        self.assertEqual([self.view(side).job_detail for side in ("remote", "local")], [(), ()])
        job_id = live_run(self.run_, "r1", preview="ilk satır")
        for side in ("remote", "local"):
            self.wait(lambda side=side: self.view(side).job_detail, side)
            (row,) = self.view(side).job_detail
            self.assertEqual((row["id"], row["preview"], row["openable"]), (job_id, "ilk satır", False), side)

    def test_ck10_the_wire_and_the_window_at_once_store_each_correction_once(self):
        live_run(self.run_, "r1")
        start = threading.Barrier(2)

        def remote():
            start.wait(30)
            for n in range(3):
                self.h.ask(req("POST", "/command", cmd("send_text", text=f"düzelt: a{n}"), key=self.key))
        thread = threading.Thread(target=remote)
        thread.start()
        start.wait(30)
        for n in range(3):
            self.run_.service.send({"name": "send_text", "text": f"düzelt: b{n}"}, port.LOCAL_DEVICE)
        thread.join(30)
        self.wait(lambda: len(self.inbox("r1")) >= 6, "six corrections")
        self.assertEqual(sorted(self.inbox("r1")), ["a0", "a1", "a2", "b0", "b1", "b2"])


class VoiceWireBuiltTests(unittest.TestCase):
    """VOICEWIRE1: start, correction and topics with the host's own Kalanlar file, topic store and job source."""

    built, newest = VoiceCmdRemoteTests.built, VoiceCmdRemoteTests.newest
    say, say_local = VoiceCmdRemoteTests.say, VoiceCmdRemoteTests.say_local
    chat, chat_remote = VoiceCmdRemoteTests.chat, VoiceCmdRemoteTests.chat_remote
    chat_local = VoiceCmdRemoteTests.chat_local

    def setUp(self):
        from tests.test_face_local_service import ls, vc
        self.ls, self.vc = ls, vc
        self.run_ = self.built()
        self.h = Harness(self, service=self.run_.service)
        (_a, self.phone), (_b, self.nitro) = self.h.pair("phone"), self.h.pair("nitro")
        self.sides = {"phone": lambda words: self.say(self.h, self.phone, words),
                      "nitro": lambda words: self.say(self.h, self.nitro, words),
                      "local": lambda words: self.say_local(self.run_, words)}
        self.first = len(self.rows())

    def rows(self):
        # The file, not the pane: a worker poll may show an older snapshot for one more tick.
        doc, problem = remaining.load_doc(self.run_.svc._feed.state_dir)
        self.assertIn(problem, ("", "missing"))
        return [row["work"] for row in doc["rows"]] if doc else []

    def added(self):
        return self.rows()[self.first:]

    def start_over(self):
        """True once no job's preparation runs on the host (the stand-in brain ends it by itself)."""
        starts = self.run_.svc._starts
        for _ in range(3000):
            if starts._talk is None and not starts._busy | starts._dialogs:
                return True
            time.sleep(0.01)
        return False

    def confirmed(self, side, words):
        """VOICESTART1: the yes of a start gives exactly its receipt: listed, and on this PC also begun. There the
        begun start may already have said its own end below the receipt, so that side counts its rows."""
        if side != "local":
            return self.assertEqual(self.sides[side](words), self.ls._START_LISTED, side)
        def said():
            texts = [r.text for r in self.run_.local_view().rows if r.entry_id.startswith("voice:")]
            return texts.count(self.ls._START_BEGUN), texts.count(self.ls._START_LISTED)
        begun, listed = said()
        self.sides[side](words)
        self.assertEqual(said(), (begun + 1, listed), side)
        self.assertTrue(self.start_over(), side)

    def job(self, job_id):
        view = self.run_.svc._voice_jobs()
        return [row["state"] for row in view["running"] + view["done"] if row["id"] == job_id]

    def topics(self):
        return {t["title"]: t["current"] for t in self.run_.local_view().topics["topics"]}

    def lands_on(self, title, side):
        """The worker has read the store again: title is the one current topic."""
        from tests.test_face_local_service import until
        self.assertTrue(until(lambda: [t for t, now in self.topics().items() if now] == [title]), side)

    def test_remote_start_needs_confirm(self):
        self.assertEqual(self.sides["phone"]("yeni iş başlat"), self.vc.ASK_START.text)
        self.assertEqual(self.sides["phone"]("raporu yaz"), self.ls._START_ASK.format("raporu yaz"))
        self.assertEqual(self.added(), [])  # shown, not written
        self.chat_remote(self.run_, self.h, self.nitro, "evet yaz")  # a yes from a device that was asked nothing
        self.chat_local(self.run_, "evet yaz")
        self.assertEqual(self.added(), [])
        self.assertEqual(self.sides["phone"]("evet yaz"), self.ls._START_LISTED)
        self.assertEqual(self.added(), ["raporu yaz"])
        self.chat_remote(self.run_, self.h, self.phone, "evet yaz")  # one yes, one row
        self.assertEqual(self.added(), ["raporu yaz"])
        self.assertEqual(self.run_.svc._voice_jobs()["running"], [])  # listed, not started

    def test_every_side_lists_its_own_start(self):
        from tests.test_face_local_service import until
        for side, say in self.sides.items():
            say("yeni iş başlat")
            say(side + " işi")
            self.confirmed(side, "evet yaz")
        self.assertEqual(self.added(), [side + " işi" for side in self.sides])
        shown = lambda: [row["work"] for row in self.run_.local_view().remaining["rows"]]  # noqa: E731
        self.assertTrue(until(lambda: shown() == self.rows()))  # and the window shows the same rows

    def test_every_side_corrects_only_after_its_yes(self):
        want = []
        for side, say in self.sides.items():
            job_id = live_run(self.run_, "run-" + side)
            self.assertEqual(say("işi düzelt"), self.vc.ASK_CORRECT.text)
            row = f"Düzeltme ({job_id}): başlığı kısalt"
            self.assertEqual(say("başlığı kısalt"), self.ls._FIX_CONFIRM.format("run-" + side, row))
            self.assertEqual((self.job(job_id), self.added()), (["sürüyor"], want), side)  # neither stopped nor listed
            self.assertEqual(say("evet düzelt"), self.ls._FIX_LISTED, side)
            want.append(row)
            self.assertNotEqual(self.job(job_id), ["sürüyor"], side)
            self.assertEqual(self.added(), want)

    def test_every_side_opens_a_fresh_topic_and_changes_only_to_a_listed_one(self):
        for side, say in self.sides.items():
            title = side + " konusu"
            self.assertEqual(say("konu değiştir"), self.vc.ASK_CHANGE.text)
            self.assertEqual(say(title), self.ls._VOICE_NO_TOPIC, side)
            self.assertNotIn(title, self.topics())
            self.assertEqual(say("yeni konu"), self.vc.ASK_TOPIC.text)
            self.assertEqual(say(title), self.ls._VOICE_TOPIC, side)
            self.lands_on(title, side)
            say("konu değiştir")
            self.assertEqual(say("genel"), self.ls._VOICE_TOPIC, side)
            self.lands_on("Genel", side)

    def test_every_side_is_refused_a_screened_or_empty_text(self):
        job_id, before = live_run(self.run_, "r1"), self.topics()
        with mock.patch.object(self.run_.svc, "_brain", mock.Mock(screen=lambda words: "gizli rapor" not in words)):
            for side, say in self.sides.items():
                for ask, bad, answer in (("yeni konu", "gizli   rapor", self.ls.DORA_NOTE),
                                         ("yeni konu", "\u200b", self.ls._VOICE_NOT_OPENED),
                                         ("yeni iş başlat", "giz\u200bli rapor", self.ls.DORA_NOTE),
                                         ("yeni iş başlat", "\u200b", self.ls._VOICE_BAD_TEXT),
                                         ("işi düzelt", "gizli   rapor", self.ls.DORA_NOTE),
                                         ("işi düzelt", "\u2066\u200d", self.ls._VOICE_BAD_TEXT)):
                    say(ask)
                    self.assertEqual(say(bad), answer, (side, ask, ascii(bad)))
                    self.assertEqual(self.run_.svc._voice_pending, {}, (side, ask, ascii(bad)))
                self.assertEqual((self.job(job_id), self.added(), self.topics()), (["sürüyor"], [], before), side)

    def at_once(self, words):
        """Every side sends the same words at the same moment."""
        gate, errors = threading.Barrier(len(self.sides)), []

        def one(key):
            try:
                gate.wait(10)
                if key is None:
                    self.run_.service.send({"name": "send_text", "text": words}, port.LOCAL_DEVICE)
                else:
                    self.h.ask(req("POST", "/command", cmd("send_text", text=words), key=key))
            except Exception as exc:  # shown by the assert below
                errors.append(repr(exc))
        threads = [threading.Thread(target=one, args=(key,)) for key in (self.phone, self.nitro, None)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual((errors, [t for t in threads if t.is_alive()]), ([], []))

    def test_ck10_every_side_says_yes_at_once(self):
        job_id = live_run(self.run_, "r1")
        for side, say in self.sides.items():
            say("yeni iş başlat")
            say(side + " işi")
        self.at_once("evet yaz")
        self.assertEqual(sorted(self.added()), sorted(side + " işi" for side in self.sides))
        for side, say in self.sides.items():
            say("işi düzelt")
            say(side + " başlık")
        self.at_once("evet düzelt")  # one job: the first yes stops it, the others find it no longer running
        fixes = [row for row in self.added() if row.startswith(f"Düzeltme ({job_id}): ")]
        self.assertEqual((len(fixes), len(self.added())), (1, 4))
        self.assertNotEqual(self.job(job_id), ["sürüyor"])


class WorkbookStateBuiltTests(unittest.TestCase):
    """XLSXLABEL1RL: the state of a made workbook, from the brain of service_host.build to both windows. That brain
    (test_face_host_parity.BOOKS) gives every answer of its own the same files; the service's own answers have none."""

    built = VoiceCmdRemoteTests.built
    chat, chat_remote = VoiceCmdRemoteTests.chat, VoiceCmdRemoteTests.chat_remote
    chat_local = VoiceCmdRemoteTests.chat_local

    def start(self):
        self.run_ = self.built()
        self.h = Harness(self, service=self.run_.service)
        _device, self.key = self.h.pair("nitro")

    def turn(self, side, words):
        """One turn of that side's window -> its reply row in the local view, the remote view and the wire's JSON."""
        run, h, key = self.run_, self.h, self.key
        before = {r.entry_id for r in run.local_view().rows}
        if side == "remote":
            self.chat_remote(run, h, key, words)
        else:
            self.chat_local(run, words)
        local = [r for r in run.local_view().rows if r.entry_id.startswith("reply:") and r.entry_id not in before]
        self.assertEqual(len(local), 1, words)
        entry = local[0].entry_id
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        self.assertEqual(status, 200)
        remote = [r for r in wire.decode_view(body)[2].rows if r.entry_id == entry]
        raw = [r for r in json.loads(body)["view"]["rows"] if r["entry_id"] == entry]
        self.assertEqual((len(remote), len(raw)), (1, 1), words)
        return local[0], remote[0], raw[0]

    def test_neg_a_turn_without_a_file_reads_as_before(self):
        from tests import test_face_host_parity as parity
        self.start()
        for side in ("remote", "local"):
            self.assertEqual(len(self.turn(side, "tablo yap")[0].chips), len(parity.BOOKS))  # files of another turn
            local, remote, raw = self.turn(side, "saat kaç")  # answered by the service, no brain behind it
            self.assertEqual((local.text, remote.text), (parity.LOCAL_ANSWER,) * 2, side)
            self.assertEqual((local.chips, remote.chips, raw["chips"]), ((), (), []), side)
        with mock.patch.object(parity, "BOOKS", {}):  # a brain answer that made no file
            for side in ("remote", "local"):
                local, remote, raw = self.turn(side, "merhaba")
                self.assertEqual((local.text, remote.text), (parity.CSV_ANSWER,) * 2, side)
                self.assertEqual((local.chips, remote.chips, raw["chips"]), ((), (), []), side)

    def test_neg_a_brain_without_output_states_reads_as_before(self):
        from tests import test_face_host_parity as parity
        self.start()
        inner = self.run_.svc._brain

        class Older:
            """The host's own brain as it was before output_states."""
            def __getattr__(self, name):
                if name == "output_states":
                    raise AttributeError(name)
                return getattr(inner, name)

        self.addCleanup(setattr, self.run_.svc, "_brain", inner)
        self.run_.svc._brain = Older()
        for side in ("remote", "local"):
            local, remote, raw = self.turn(side, "tablo yap")
            for row in (local, remote):
                self.assertEqual([(c.name, c.size, c.kind, c.origin, c.state) for c in row.chips],
                                 [(name, None, "file", "", "") for name in parity.BOOKS], side)
            self.assertEqual([c["name"] for c in raw["chips"]], list(parity.BOOKS), side)
            self.assertFalse([c for c in raw["chips"] if "state" in c], side)  # an older window reads the row

    def test_the_state_reaches_a_remote_window_on_the_built_host(self):
        from jarvis.face.view import chip_dict
        from tests import test_face_host_parity as parity
        self.start()
        labels = {name: label for name, (_state, label) in parity.BOOKS.items()}
        for side in ("remote", "local"):
            local, remote, raw = self.turn(side, "tablo yap")
            for row in (local, remote):
                self.assertEqual({c.name: chip_dict(c).get("stateLabel") for c in row.chips}, labels, side)
            self.assertEqual({c["name"]: c["state"] for c in raw["chips"] if "state" in c},
                             {"a.xlsx": "verified", "b.xlsx": "unverified"}, side)  # no other state is sent
            self.assertEqual({c.name: c.state for c in remote.chips if c.state},
                             {"a.xlsx": "verified", "b.xlsx": "unverified"}, side)


class StaticTests(unittest.TestCase):
    def test_the_peer_tally_debt_marker_is_gone(self):
        # AUD3R-S1 acceptance: the "tallies are unbounded" shortcut comment is removed, in any spelling or marker form
        text = SOURCE.read_text(encoding="utf-8")
        self.assertIsNone(DEBT_MARKER.search(text), "debt marker left in net_server.py")
        self.assertIsNone(NO_CAP.search(text), "no-cap wording left in net_server.py")
        for line in ("# tallies are Unbounded", "# un-capped map", "# no cap yet", "# grows without limit", "# never evicted"):
            self.assertIsNotNone(NO_CAP.search(line), line)
        old = ("            # shortcut: failure tallies per peer are unbounded, cap them when peers are not limited to the tailnet\n",
               "# Shortcut : tallies grow\n", "#SHORTCUT:x\n", "# ponytail: unbounded tally\n", '"""shortcut: in a docstring"""\n',
               "# shortcut - tallies grow\n", "# short-cut: x\n", "# shortcuts: x\n", "# TODO: cap the tally\n",
               "# FIXME: never shrinks\n", "# XXX: no cap\n", "# hack: dict grows\n", "# shortcut(tally): grows\n")
        for line in old:
            self.assertIsNotNone(DEBT_MARKER.search(line), line)

    def test_stdlib_only_and_no_file_or_process_surface(self):
        text = SOURCE.read_text(encoding="utf-8")
        plain, froms = set(), set()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                plain |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                froms.add((node.module, tuple(a.name for a in node.names)))
        self.assertEqual(plain, {"hashlib", "ipaddress", "socket", "threading", "time"})
        self.assertEqual(froms, {("jarvis.face", ("devices", "port", "wire"))})
        for word in ("subprocess", "os.system", "http.server", "SimpleHTTPRequestHandler", "open(", "environ",
                     "local_service", "local_pair", "talk_card", "def heartbeat", "project_folders"):
            self.assertNotIn(word, text, word)


class PairLockTests(unittest.TestCase):
    """NITROONCE1: a removed key must not lock the new code out, and a locked address is told how long it waits."""

    def setUp(self):
        self.h = Harness(self)
        self.device, self.key = self.h.pair("Nitro")

    def view(self, key, peer=TAIL):
        return self.h.ask(req("GET", "/view?since=0", key=key), peer)

    def code(self, code=None, peer=TAIL):
        code = self.h.registry.issue_code(NOW) if code is None else code
        return self.h.ask(req("POST", "/pair", wire.encode_pair_request(code, "Nitro")), peer)

    def wrong(self, times):
        for _ in range(times):
            self.assertEqual((401, b""), self.view("0" * len(self.key)))

    def test_a_removed_key_does_not_lock_the_new_code_out(self):
        self.h.registry.revoke(self.device)
        for _ in range(2 * net_server.MAX_FAILURES):  # a window opened again and again with the removed key
            self.assertEqual((401, b""), self.view(self.key))
            self.assertEqual((401, b""), self.h.ask(req("POST", "/command", cmd("send_text", text="hi"), key=self.key)))
        self.assertEqual([net_server.AUTH_DELAY] * (4 * net_server.MAX_FAILURES), self.h.sleeps)  # each still waits
        self.assertEqual(4 * net_server.MAX_FAILURES, self.h.server.counts["unauthorized"])
        self.assertEqual([], self.h.service.commands)
        status, body = self.code()
        self.assertEqual(200, status)
        self.assertEqual(200, self.view(wire.decode_pair_response(body)[1])[0])

    def test_neg_a_removed_key_does_not_forget_the_guesses_beside_it(self):
        self.h.registry.revoke(self.device)
        self.wrong(net_server.MAX_FAILURES - 1)
        self.assertEqual(401, self.view(self.key)[0])
        self.wrong(1)
        self.assertEqual(wire.STATUS_BUSY, self.code()[0])

    def test_neg_wrong_keys_and_wrong_codes_lock_as_before(self):
        real = self.h.registry.issue_code(NOW)
        miss = "1" * len(real) if real != "1" * len(real) else "2" * len(real)
        self.wrong(net_server.MAX_FAILURES - 1)
        self.assertEqual((401, b""), self.code(miss))
        self.assertEqual(wire.STATUS_BUSY, self.code(real)[0])
        self.assertEqual(200, self.code(real, "100.64.0.8")[0])  # the code was not looked at and not burnt

    def test_a_locked_address_is_told_the_minutes_left(self):
        self.wrong(net_server.MAX_FAILURES)
        self.h.sleeps.clear()
        for gone, minutes in ((0, 5), (60, 4), (1, 4), (238, 1)):
            self.h.mono[0] += gone
            with mock.patch.object(self.h.server, "_tally"):  # a counted try may prolong the lock; not the point here
                status, body = self.code()
            self.assertEqual((wire.STATUS_BUSY, minutes), (status, wire.decode_pair_locked(body)))
        self.assertEqual([net_server.AUTH_DELAY] * 4, self.h.sleeps)
        self.h.mono[0] += 2
        self.assertEqual(200, self.code()[0])

    def test_neg_a_code_from_a_locked_address_is_counted_and_never_looked_at(self):
        self.wrong(net_server.MAX_FAILURES)
        before = self.h.server.counts["unauthorized"]
        code = self.h.registry.issue_code(NOW)
        with mock.patch.object(self.h.registry, "pair", side_effect=AssertionError("looked at")), \
                mock.patch.object(self.h.server, "_tally", wraps=self.h.server._tally) as tally:
            self.assertEqual(wire.STATUS_BUSY, self.code(code)[0])
        tally.assert_called_once_with(TAIL)
        self.assertEqual(before + 1, self.h.server.counts["unauthorized"])
        self.assertEqual(1, len(self.h.registry.list()))

    def test_an_accepted_answer_starts_the_count_anew(self):
        got = []
        for good in (False, False, True, False, False, False):
            got.append(self.view(self.key if good else "0" * len(self.key))[0])
        self.assertEqual([401, 401, 200, 401, 401, 401], got)
        self.assertEqual(200, self.code()[0])  # five refusals in all, three since the accepted answer: no lock

    def test_neg_the_count_goes_on_without_an_accepted_answer(self):
        self.wrong(net_server.MAX_FAILURES)
        self.assertEqual(wire.STATUS_BUSY, self.code()[0])

    def test_neg_a_removed_key_does_not_prolong_a_lock(self):  # NITROONCE1FIX, CLREV F2
        self.wrong(net_server.MAX_FAILURES)
        self.h.registry.revoke(self.device)
        self.h.mono[0] += 240
        for _ in range(net_server.MAX_FAILURES):
            self.assertEqual((401, b""), self.view(self.key))
        self.h.mono[0] += 61
        self.assertEqual(200, self.code()[0])

    def test_neg_a_removed_key_during_a_lock_does_not_start_the_next_one(self):  # NITROONCE1FIX, CLREV F2
        self.wrong(net_server.MAX_FAILURES)
        self.h.registry.revoke(self.device)
        for _ in range(net_server.MAX_FAILURES - 1):
            self.assertEqual((401, b""), self.view(self.key))
        self.h.mono[0] += net_server.LOCK_SECONDS + 1
        self.wrong(1)
        self.assertEqual(200, self.code()[0])

    def test_neg_a_wrong_key_during_a_lock_is_still_counted_and_answered_like_a_removed_one(self):
        self.wrong(net_server.MAX_FAILURES)
        self.h.registry.revoke(self.device)
        del self.h.sleeps[:]
        answers = [self.view(self.key), self.view("0" * len(self.key))]
        self.assertEqual([(401, b"")] * 2, answers)  # nothing tells the caller which of the two it sent
        self.assertEqual([net_server.AUTH_DELAY] * 2, self.h.sleeps)
        self.h.mono[0] += 240
        for _ in range(net_server.MAX_FAILURES):
            self.assertEqual((401, b""), self.view("0" * len(self.key)))
        self.h.mono[0] += 61
        self.assertEqual(wire.STATUS_BUSY, self.code()[0])


class SendIdRouteTests(unittest.TestCase):
    """NITROONCE1: the id of a send reaches the service with the device the key names."""

    def test_the_id_reaches_the_service_with_the_device(self):
        h = Harness(self)
        device, key = h.pair("Nitro")
        body = wire.encode_command(port.Command("send_text", text="hi", send_id="a" * 32))
        self.assertEqual(200, h.ask(req("POST", "/command", body, key=key))[0])
        self.assertEqual(200, h.ask(req("POST", "/command", cmd("send_text", text="hi"), key=key))[0])
        self.assertEqual([("hi", "a" * 32), ("hi", "")], [(c.text, c.send_id) for c in h.service.commands])
        self.assertEqual([device, device], h.service.devices)

    def test_the_accepted_ids_go_only_to_a_window_that_asks_for_them(self):  # NITROONCE1FIX, CDX F1
        view = port.ViewModel(**{**{s: getattr(VIEW, s) for s in port.ViewModel.__slots__}, "sent_ids": ("a" * 32,)})
        h = Harness(self, service=DeviceFake((view,)))
        _device, key = h.pair("Nitro")
        asks = (("X-Face-Sends: 1\r\n", ("a" * 32,)), ("", None), ("X-Face-Sends: 0\r\n", None),
                ("X-Face-Waits: 1\r\n", None))
        for extra, want in asks:
            with self.subTest(extra):
                status, body = h.ask(req("GET", "/view?since=0", key=key, extra=extra))
                self.assertEqual(200, status)
                self.assertEqual(want, wire.decode_view(body)[2].sent_ids)
                self.assertEqual(want is not None, "sent_ids" in json.loads(body)["view"])

    def test_neg_only_the_own_window_that_asks_hears_that_it_may_start(self):  # OWNWIN1
        view = port.ViewModel(**{**{s: getattr(VIEW, s) for s in port.ViewModel.__slots__}, "can_start": True})
        h = Harness(self, local=True, service=DeviceFake((view,)))  # a service that says yes to everybody
        _device, nitro = h.pair("Nitro")
        own, asks = h.local[1], "X-Face-Starts: 1\r\n"
        for key, peer, extra, want in ((nitro, TAIL, asks, False), (nitro, net_server.LOOPBACK, asks, False),
                                       (own, net_server.LOOPBACK, "", False),
                                       (own, net_server.LOOPBACK, "X-Face-Starts: 0\r\n", False),
                                       (own, net_server.LOOPBACK, asks, True)):
            with self.subTest(own=key == own, peer=peer, extra=extra):
                status, body = h.ask(req("GET", "/view?since=0", key=key, extra=extra), peer)
                self.assertEqual(200, status)
                self.assertEqual(want, "can_start" in json.loads(body)["view"])
                self.assertIs(wire.decode_view(body)[2].can_start, want)
        self.assertEqual((401, b""), h.ask(req("GET", "/view?since=0", key=own, extra=asks), TAIL))

    def test_neg_an_odd_id_or_an_id_elsewhere_is_malformed(self):
        h = Harness(self)
        _device, key = h.pair("Nitro")
        good = json.loads(wire.encode_command(port.Command("send_text", text="hi", send_id="a" * 32)))
        for bad in ("", "a" * 31, "a" * 33, "A" * 32, "g" * 32, "\u0661" * 32, 1, None, True, ["a" * 32], {}):
            with self.subTest(bad):
                raw = json.dumps({**good, "fields": {"text": "hi", "send_id": bad}}).encode("utf-8")
                self.assertEqual((400, b""), h.ask(req("POST", "/command", raw, key=key)))
        raw = json.dumps({**good, "name": "wake_toggle", "fields": {"send_id": "a" * 32}}).encode("utf-8")
        self.assertEqual((400, b""), h.ask(req("POST", "/command", raw, key=key)))
        self.assertEqual(([], []), (h.service.commands, h.service.devices))


class PictureRouteTests(unittest.TestCase):
    def test_neg_a_window_that_does_not_ask_gets_no_new_field(self):  # ASIMAGE2: it would refuse the whole view
        rows = port.present([{"id": 1, "kind": "text", "who": "jarvis", "text": "| a |\n|---|\n| 1 |",
                              "as_picture": True}], {"ring": "idle"}, None, port.MODES[0], "large").rows
        view = port.ViewModel(**{**{s: getattr(VIEW, s) for s in port.ViewModel.__slots__}, "rows": rows})
        h = Harness(self, local=True, service=DeviceFake((view,)))
        _device, nitro = h.pair("Nitro")
        for key, peer in ((nitro, TAIL), (h.local[1], net_server.LOOPBACK)):
            for extra, want in (("", False), ("X-Face-Pictures: 0\r\n", False), ("X-Face-Pictures: true\r\n", False),
                                ("X-Face-Waits: 1\r\nX-Face-Sends: 1\r\nX-Face-Starts: 1\r\n", False),
                                ("X-Face-Pictures: 1\r\n", True)):
                with self.subTest(peer=peer, extra=extra):
                    status, body = h.ask(req("GET", "/view?since=0", key=key, extra=extra), peer)
                    self.assertEqual(200, status)
                    self.assertEqual(want, "as_picture" in json.loads(body)["view"]["rows"][0])
                    self.assertIs(wire.decode_view(body)[2].rows[0].as_picture, want)
