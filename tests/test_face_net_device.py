"""NETDEVICE1: the server hands the service and the blob sink the device id _auth found, nothing else."""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from jarvis.face import dictation, net_server, port, wire
from jarvis.face.local_service import Inbox, KeyedFile, LocalService
from tests.adversarial import each
from tests.test_face_dictation import FakeInner, FakeTranscriber
from tests.test_face_local_service import Brain, Tick
from tests.test_face_net_server import LINE, TAIL, Harness, cmd, req

LOOP = net_server.LOOPBACK
FORGED_HEADERS = ("X-Face-Device", "X-Face-Device-Id", "X-Face-Id", "X-Device-Id")


def blob_headers(forged=None):
    pairs = {**wire.encode_blob_headers("audio", "a.wav"), **(forged or {})}
    return "".join(f"{k}: {v}\r\n" for k, v in pairs.items())


def send(h, key, peer=TAIL, body=None, extra=""):
    return h.ask(req("POST", "/command", body or cmd("send_text", text="hi"), key, extra=extra), peer)


def upload(h, key, peer=TAIL, extra=None):
    return h.ask(req("POST", "/blob", b"abc", key, net_server.BLOB_TYPE, extra or blob_headers()), peer)


def forged_bodies(other):
    base = json.loads(cmd("send_text", text="hi"))
    out = []
    for name in ("device", "device_id"):
        out += [{**base, name: other}, {**base, "fields": {**base["fields"], name: other}}]
    return [json.dumps(b).encode("utf-8") for b in out]


class ServerDeviceTests(unittest.TestCase):
    def test_forged_device_in_the_command_body_is_refused_as_today(self):  # NEG1
        h = Harness(self)
        mine, key = h.pair("tab")
        other, _ = h.pair("phone")

        def check(body):
            self.assertRaises(wire.WireError, wire.decode_command, body)  # wire decoding, unchanged
            self.assertEqual(send(h, key, body=body)[0], 400)
            self.assertEqual((h.service.devices, h.service.commands), ([], []))
        each(self, forged_bodies(other), check)
        self.assertEqual(send(h, key)[0], 200)  # the same key, clean body: the authenticated id arrives
        self.assertEqual(h.service.devices, [mine])

    def test_forged_device_headers_change_nothing(self):  # NEG3
        h = Harness(self)
        mine, key = h.pair("tab")
        other, _ = h.pair("phone")

        def check(name):
            self.assertEqual(upload(h, key, extra=blob_headers({name: other}))[0], 200)
            self.assertEqual(h.blob_devices[-1], mine)
            self.assertEqual(send(h, key, extra=f"{name}: {other}\r\n")[0], 200)
            self.assertEqual(h.service.devices[-1], mine)
        each(self, FORGED_HEADERS, check)
        n = len(FORGED_HEADERS)
        self.assertEqual((h.blob_devices, h.service.devices), ([mine] * n, [mine] * n))
        self.assertEqual(h.blobs, [("audio", "a.wav", b"abc")] * n)

    def test_each_gate_and_device_gets_its_own_id(self):  # ACC1, NEG2
        h = Harness(self, local=True)
        local_id, local_key = h.local
        a, key_a = h.pair("tab")
        b, key_b = h.pair("phone")
        order = ((local_key, LOOP), (key_a, TAIL), (key_b, TAIL), (key_a, TAIL))
        for key, peer in order:
            self.assertEqual(send(h, key, peer)[0], 200)
            self.assertEqual(upload(h, key, peer)[0], 200)
        self.assertEqual(len({local_id, a, b}), 3)
        self.assertEqual(h.service.devices, [local_id, a, b, a])
        self.assertEqual(h.blob_devices, [local_id, a, b, a])
        self.assertEqual(h.service.commands, [port.Command("send_text", text="hi")] * 4)

    def test_unauthenticated_requests_reach_neither(self):  # NEG4
        h = Harness(self, local=True)
        _local_id, local_key = h.local
        h.pair("tab")
        cases = [(None, TAIL), ("k" * 43, TAIL), (local_key, TAIL), ("k" * 43, LOOP)]

        def check(case):
            key, peer = case
            self.assertEqual(send(h, key, peer)[0], 401)
            self.assertEqual(upload(h, key, peer)[0], 401)
        each(self, cases, check)
        self.assertEqual((h.service.devices, h.service.commands, h.blob_devices, h.blobs), ([], [], [], []))

    def test_the_id_is_in_no_answer_and_only_in_the_log_device_field(self):  # NEG5 (scope: see report)
        h = Harness(self, local=True)
        local_id, local_key = h.local
        mine, key = h.pair("tab")
        other, _ = h.pair("phone")
        ids = (local_id, mine, other)
        answers = []
        for k, peer in ((local_key, LOOP), (key, TAIL)):
            answers += [send(h, k, peer), upload(h, k, peer), send(h, k, peer, body=forged_bodies(other)[0]),
                        upload(h, k, peer, blob_headers({"X-Face-Device": other}))]
        self.assertEqual([s for s, _ in answers], [200, 200, 400, 200] * 2)
        for _status, body in answers:
            for device in ids:
                self.assertNotIn(device.encode("utf-8"), body)
        self.assertEqual(len(h.lines), len(answers))  # one existing FACENET1 line per request, no new lines
        for line in h.lines:
            self.assertRegex(line, LINE)
            rest = line
            for device in ids:
                rest = rest.replace(f" device={device} ", " ")
            for device in ids:
                self.assertNotIn(device, rest)


class Inner(FakeInner):
    def __init__(self):
        super().__init__()
        self.devices = []

    def send(self, command, device=""):
        self.devices.append(device)
        return super().send(command, device=device)


class WrapperDeviceTests(unittest.TestCase):
    def test_dictation_forwards_the_device_and_no_device_stays_empty(self):  # ACC2, ACC4
        inner = Inner()
        svc = dictation.DictationService(inner, FakeTranscriber())
        command = {"name": "send_text", "text": "hi"}
        self.assertEqual((svc.send(command, device="d1"), svc.send(command)), ("inner", "inner"))
        self.assertEqual((inner.sent, inner.devices), ([command, command], ["d1", ""]))
        clear = {"name": "transcript_clear", "blob_id": "a" * 32}
        self.assertIs(type(svc.send(clear, device="d1")), port.Command)  # answered here, inner not asked
        self.assertEqual(inner.devices, ["d1", ""])

    def test_audio_sink_ignores_the_device(self):  # ACC2
        def check(case):
            kind, body = case
            plain, given = dictation.AudioSink(FakeTranscriber()), dictation.AudioSink(FakeTranscriber())
            a, b = plain(kind, "a.wav", body), given(kind, "a.wav", body, device="d1")
            self.assertEqual((type(a), getattr(a, "reason", a)), (type(b), getattr(b, "reason", b)))
            self.assertEqual(list(plain.ids), list(given.ids))
        each(self, [("audio", b"wav"), ("audio", b"bad"), ("file", b"x")], check)

    def test_local_service_takes_the_device_and_keeps_it_out(self):  # ACC3
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gate, inbox, log = threading.Event(), Inbox(), Path(tmp.name) / "log.jsonl"
        svc = LocalService(inbox, KeyedFile(log), Brain(gate), Tick(), boot="b00t")
        self.addCleanup(svc.stop)
        self.addCleanup(gate.set)  # runs before stop
        forged = "dev-netdevice1-marker"
        receipt = svc.send({"name": "send_text", "text": "hi"}, device=forged)  # FACECILA4D K74: the turn receipt
        self.assertEqual(receipt, port.Command("send_text", text="hi", entry_id=receipt.entry_id))
        self.assertRegex(receipt.entry_id, r"^in:pc:[A-Za-z0-9_.-]+$")
        self.assertEqual(inbox.take(10), [{"id": "b00t-000000001", "kind": "text", "text": "hi"}])
        self.assertNotIn(forged, log.read_text("ascii") if log.exists() else "")


if __name__ == "__main__":
    unittest.main()
