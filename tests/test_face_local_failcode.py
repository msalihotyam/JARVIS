"""FAILCODE1: the brain failure code stays service-side; the window, the phone and the wire do not change.

The host is the real service_host.build over a temp root; the brain part is a fake brain port whose answer
is chosen by the question text, so concurrent sends from both sides each get their own code.
"""
from __future__ import annotations

import itertools
import threading
import unittest
from collections import namedtuple
from types import SimpleNamespace as NS

from jarvis import brain_port
from jarvis.face import local_service, net_server, port, service_config, service_host, wire
from jarvis.face.port import Command
from jarvis.talk_boundary import FAILED_TEXT
from tests import adversarial
from tests.test_face_host_feed import NOW, make_root
from tests.test_face_host_parity import Transcriber, _speaking_tts
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, FakeConn, req

ROW_SLOTS = ("entry_id", "kind", "who", "label", "text", "time", "chips", "card_id", "buttons", "as_picture",
             "failed")
COUNTERS = brain_port.Counters(0, 0.0, 0, 0)
Refused = namedtuple("Refused", "code")  # a refusal shape with a code, as a brain port may answer
# question text -> what the fake brain port answers (a Failure code, a Refused, a raise, a non-str code)
ANSWERS = {
    "q-timeout": brain_port.Failure("timeout", "zaman aşımı", COUNTERS),
    "soru": brain_port.Failure("timeout", "zaman aşımı", COUNTERS),  # A3: the code word is not in the question
    "q-busy": Refused("busy"),
    "q-unknown": brain_port.Failure("no_such_code", "x", COUNTERS),
    "q-int": brain_port.Failure(7, "x", COUNTERS),
    "q-none": brain_port.Failure(None, "x", COUNTERS),
    "q-case": brain_port.Failure("TIMEOUT", "x", COUNTERS),
    "q-raw": brain_port.Failure("C:\\talk\\secret raw text", "x", COUNTERS),
}
WANT = {"q-timeout": "timeout", "soru": "timeout", "q-busy": "busy", "q-unknown": "internal", "q-int": "internal",
        "q-none": "internal", "q-case": "internal", "q-raw": "internal", "q-raise": "internal"}


class FailBrain:
    def ask(self, text, entry="", **_k):
        if text == "q-raise":
            raise RuntimeError("port fell over")
        return ANSWERS.get(text, brain_port.Reply("pong", False, COUNTERS))


class FailCodeHost(unittest.TestCase):
    def setUp(self):
        servers, ticks = [], itertools.count(1000, 10)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": FailBrain, "clock": lambda: float(next(ticks)),
                 "wall": lambda: NOW, "dictation": lambda _talk: Transcriber(), "tts": _speaking_tts,
                 "serve": serve}
        self.host = service_host.build(make_root(self), service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(self.host.start(say=lambda _l: None))
        self.addCleanup(self.host.stop, 5.0)
        self.servers = servers
        self.key = self.host._registry.pair(self.host._registry.issue_code(NOW), "phone", NOW).key
        self.svc = self.host._service._inner

    def http(self, raw):
        conn = FakeConn(raw)
        self.servers[0].handle_connection(conn, TAIL)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), body

    def send(self, side, text):
        if side == "remote":
            status, _ = self.http(req("POST", "/command", wire.encode_command(Command("send_text", text=text)),
                                      self.key))
            self.assertEqual(status, 200)
        else:
            self.host._service.send({"name": "send_text", "text": text}, device=port.LOCAL_DEVICE)

    def stored(self):
        """The service-side record the window and the phone are presented from."""
        with self.svc._vlock:
            return local_service._entries(self.svc._model, self.svc._notes, self.svc._fail_codes)

    def failed_codes(self):
        """question text -> the fail_code on its failed reply row."""
        rows, out = self.stored(), {}
        for i, row in enumerate(rows):
            if row.get("failed"):
                self.assertTrue(row["id"].startswith("reply:"))
                asked = next(r for r in rows[:i] if r["id"] == "in:pc:" + row["id"][6:])
                out[asked["text"]] = row["fail_code"]
        return out

    def wait_failed(self, n):
        self.assertTrue(until(lambda: sum(1 for r in self.stored() if r.get("failed")) >= n))


class FailCodeAcceptanceTest(FailCodeHost):
    def test_a4_local_device_timeout_is_stored_as_timeout(self):
        self.send("local", "q-timeout")
        self.wait_failed(1)
        row = next(r for r in self.stored() if r.get("failed"))
        self.assertIs(row["failed"], True)  # A2: failed stays exactly as today
        self.assertEqual(row["fail_code"], "timeout")
        self.assertEqual(row["text"], "zaman aşımı\n" + local_service.RETRY_HINT)

    def test_a4_unknown_code_is_internal(self):
        self.send("local", "q-unknown")
        self.wait_failed(1)
        self.assertEqual(self.failed_codes(), {"q-unknown": "internal"})

    def test_a2_hostile_codes_become_internal_never_raw_text(self):
        for n, text in enumerate(WANT, 1):  # TURNLANE1RB2 (K93 depth 3): each turn ends before the next send
            self.send("local", text)
            self.wait_failed(n)
        got = self.failed_codes()
        adversarial.each(self, sorted(WANT), lambda text: self.assertEqual(got[text], WANT[text]))
        for code in got.values():
            self.assertIn(code, brain_port.FAILURES)

    def test_a3_no_row_slot_and_no_wire_field(self):
        self.send("local", "soru")
        self.send("remote", "soru")
        self.wait_failed(2)
        self.assertEqual(set(self.failed_codes().values()), {"timeout"})  # stored service-side...
        self.assertEqual(port.Row.__slots__, ROW_SLOTS)
        self.assertTrue(until(lambda: sum(r.failed for r in self.host._service.view(port.LOCAL_DEVICE).rows) >= 2))
        local = self.host._service.view(port.LOCAL_DEVICE)
        for row in local.rows:
            self.assertFalse(hasattr(row, "fail_code"))
            if row.failed:
                self.assertEqual((row.text, row.text == FAILED_TEXT),
                                 ("zaman aşımı\n" + local_service.RETRY_HINT, False))  # FAILSHOW1 + AUTOUP1BC hint
        encoded = wire.encode_view("boot", 1, local)
        self.assertNotIn(b"fail_code", encoded)
        self.assertNotIn(b"timeout", encoded)
        status, body = self.http(req("GET", "/view?since=0", key=self.key))
        self.assertEqual(status, 200)
        self.assertNotIn(b"fail_code", body)  # phone/wire unchanged
        self.assertNotIn(b"timeout", body)
        remote = wire.decode_view(body)[2]
        self.assertEqual([r.text for r in remote.rows if r.failed], ["zaman aşımı\n" + local_service.RETRY_HINT] * 2)

    def test_ck10_remote_and_local_sends_together_each_keep_their_code(self):
        sends = [threading.Thread(target=self.send, args=(side, text))
                 for side, text in (("remote", "q-timeout"), ("local", "q-busy"), ("remote", "q-raise"),
                                    ("local", "q-unknown"))]
        for t in sends:
            t.start()
        for t in sends:
            t.join(10)
        self.wait_failed(4)
        self.assertEqual(self.failed_codes(),
                         {"q-timeout": "timeout", "q-busy": "busy", "q-raise": "internal", "q-unknown": "internal"})

    def test_a2_a_good_reply_carries_no_code(self):
        self.send("local", "hello")
        self.assertTrue(until(lambda: any(r["id"].startswith("reply:") for r in self.stored())))
        reply = next(r for r in self.stored() if r["id"].startswith("reply:"))
        self.assertIs(reply["failed"], False)
        self.assertNotIn("fail_code", reply)


class BrainFailedCodeTest(unittest.TestCase):
    def test_a1_port_brain_raises_brain_failed_with_the_code(self):
        def check(text):
            got = ANSWERS[text]
            brain = local_service._PortBrain(NS(ask=lambda _t, entry="": got))
            with self.assertRaises(local_service._BrainFailed) as ctx:
                brain.ask("x", entry="in:pc:1")
            self.assertEqual(ctx.exception.code, WANT[text])

        adversarial.each(self, sorted(ANSWERS), check)

    def test_a2_non_str_and_unknown_codes_are_internal(self):
        class Sub(str):
            pass

        values = [Sub("timeout"), b"timeout", 10**400, "", " timeout", *adversarial.HOSTILE_PATH_PARTS]
        adversarial.each(self, values,
                         lambda v: self.assertEqual(local_service._BrainFailed(v).code, "internal"))
        self.assertEqual(local_service._BrainFailed().code, "internal")
        for code in brain_port.FAILURES:
            self.assertEqual(local_service._BrainFailed(code).code, code)


if __name__ == "__main__":
    unittest.main()
