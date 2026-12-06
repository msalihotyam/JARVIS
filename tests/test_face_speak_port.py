"""SPEAKPORT1: the speak_request / speak_stop wire contract and the speech view shape.

Pure: no network, no engine (a fake Speaker), no live data; views are built in memory.
"""

from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis.face import net_server, outbox, port, wire
from jarvis.face.wire import WireError
from tests import test_face_local_service as ls
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests.test_face_net_server import Harness, req

ROOT = Path(__file__).resolve().parents[1]
GOOD = {"job": "0123456789abcdef" * 2, "state": "running", "ready": 3, "error": None}


def view():
    return port.present([], {"ring": "thinking"}, "Proje", "yazili", "small", link="ok")


def rows_view():
    """JARVIS rows 0, 3, 7, MAX_SIZE and "reply:x", plus one user row 5."""
    jarvis = [{"id": n, "kind": "text", "who": "jarvis", "text": "x"} for n in (0, 3, 7, port.MAX_SIZE, "reply:x")]
    rows = [*jarvis, {"id": 5, "kind": "text", "who": "user", "text": "x"}]
    return port.present(rows, {"ring": "thinking"}, "Proje", "yazili", "small", link="ok")


A, B = "a" * 16, "b" * 16


class FakeSpeaker:
    """talk_tts.Speaker stand-in: two chunks per job, each tagged with its device; a gate holds chunk()."""

    def __init__(self, said, start_reason=None):
        self.said, self.start_reason, self.gate = said, start_reason, None
        self.seen, self.started, self.stopped, self.active = [], [], [], {}
        self.lock = threading.Lock()

    def start(self, device, entry_id):
        self.seen.append((entry_id, list(self.said)))
        if self.start_reason is not None:
            return SimpleNamespace(reason=self.start_reason, ok=False)
        with self.lock:
            job = "%032x" % (len(self.started) + 1)
            self.active[device] = job  # the old job of this device is stopped
            self.started.append((device, job))
        return SimpleNamespace(job_id=job, chunks=2)

    def chunk(self, device, job, i):
        if self.gate is not None:
            self.gate.wait(30)
        if self.active.get(device) != job:
            return SimpleNamespace(reason="stopped", ok=False)
        if i >= 2:
            return SimpleNamespace(reason="no_chunk", ok=False)
        return SimpleNamespace(index=i, audio=device.encode() + b":%d" % i, last=i == 1)

    def state(self, device, job, wait=0.0):
        return None

    def speak_stop(self, device):
        self.stopped.append(device)
        return SimpleNamespace(job_id=self.active.pop(device, None))


class SpeakCommandTests(unittest.TestCase):
    def test_names_fields_and_remote(self):  # acceptance 1, CK02
        self.assertEqual(port.COMMANDS["speak_request"], ("entry_id",))
        self.assertEqual(port.COMMANDS["speak_stop"], ())
        self.assertLessEqual({"speak_request", "speak_stop"}, net_server.REMOTE_COMMANDS)

    def test_entry_id_is_a_shown_jarvis_row(self):  # F1 / K41-a: the send_to_phone rule, same type as the row
        shown = rows_view()
        for good in (0, 3, port.MAX_SIZE, "reply:x"):
            self.assertIs(type(port.validate({"name": "speak_request", "entry_id": good}, shown)), port.Command)

        def check(value):
            result = port.validate({"name": "speak_request", "entry_id": value}, shown)
            self.assertIs(type(result), port.Refusal)
        each(self, (*HOSTILE_NUMBERS, -1, port.MAX_SIZE + 1, 4, 5, "3", "reply:y", [], {}, 1.0, True,
                    *HOSTILE_TEXT), check)
        self.assertIs(type(port.validate({"name": "speak_request", "entry_id": 3}, view())), port.Refusal)

    def test_phone_entry_is_the_refuser(self):  # mutation: without _phone_entry an absent row passes
        for value in (4, 99, "reply:y", 5):  # 5 is the user's row: not JARVIS
            with self.subTest(value=value):
                result = port.validate({"name": "speak_request", "entry_id": value}, rows_view())
                self.assertEqual(result, port.Refusal("unknown_entry"))
                with mock.patch.object(port, "_phone_entry", lambda *a: True):
                    self.assertIs(type(port.validate({"name": "speak_request", "entry_id": value},
                                                     rows_view())), port.Command)

    def test_extra_or_missing_fields_refused(self):  # GİRDİ: speak_stop has no fields; extras refused
        for bad in ({"name": "speak_request"}, {"name": "speak_request", "entry_id": 1, "x": 1},
                    {"name": "speak_stop", "entry_id": 1}, {"name": "speak_stop", "job_id": "a" * 32}):
            with self.subTest(bad=bad):
                self.assertIs(type(port.validate(bad, view())), port.Refusal)
        self.assertIs(type(port.validate({"name": "speak_stop"}, view())), port.Command)

    def test_wire_round_trip_and_extra_fields(self):  # GİRDİ: extra fields refused at the wire
        for raw in ({"name": "speak_request", "entry_id": 7}, {"name": "speak_stop"}):
            command = port.validate(raw, rows_view())
            back = wire.decode_command(wire.encode_command(command))
            self.assertEqual((back.name, back.entry_id), (command.name, command.entry_id))
        for name, fields in (("speak_request", {"entry_id": 1, "x": 1}), ("speak_stop", {"entry_id": 1}),
                             ("speak_request", {})):
            with self.subTest(name=name, fields=fields):
                body = json.dumps({"wire": wire.WIRE, "name": name, "fields": fields}).encode()
                self.assertRaises(WireError, wire.decode_command, body)


class SpeechShapeTests(unittest.TestCase):
    BAD = (1, "x", [], {}, {**GOOD, "job": "A" * 32}, {**GOOD, "job": "a" * 31}, {**GOOD, "state": "x"},
           {**GOOD, "ready": 256}, {**GOOD, "ready": -1}, {**GOOD, "ready": True}, {**GOOD, "error": ""},
           {**GOOD, "error": "e" * 41}, {**GOOD, "error": "a\nb"}, {**GOOD, "x": 1},
           {k: v for k, v in GOOD.items() if k != "error"})

    def test_canonical(self):  # acceptance 3: the speech shape
        for good in (None, GOOD, {**GOOD, "state": "engine_error", "ready": 255, "error": "e" * 40}):
            self.assertTrue(port.is_canonical_speech(good))
        each(self, self.BAD, lambda v: self.assertFalse(port.is_canonical_speech(v)))

    def _body(self, speech):
        boot, version = "b" * 32, 1
        data = json.loads(wire.encode_view(boot, version, view()))
        data["view"]["speech"] = speech
        return json.dumps(data).encode()

    def test_private_layer_round_trip(self):  # acceptance 3: only the device layer carries speech
        shared = view()
        mine = port.device_view(shared, {"speech": GOOD})
        self.assertEqual(wire.decode_view(wire.encode_view("b" * 32, 1, mine))[2].speech, GOOD)
        self.assertIsNone(port.common_view(mine).speech)
        self.assertIn("speech", port.PRIVATE_FIELDS)

    def test_wire_refuses_bad_speech(self):
        each(self, (None, *self.BAD), lambda v: self.assertRaises(WireError, wire.decode_view, self._body(v)))
        self.assertEqual(wire.decode_view(self._body(GOOD))[2].speech, GOOD)

    def test_shape_guard_is_the_refuser(self):  # mutation: without the shape check a bad speech passes decode
        with mock.patch.object(port, "is_canonical_speech", lambda v: True):
            self.assertEqual(wire.decode_view(self._body({**GOOD, "ready": 999}))[2].speech["ready"], 999)


class SpeakStaticTests(unittest.TestCase):
    def test_brain_and_telegram_cannot_reach(self):  # negative 3
        files = [p for p in (ROOT / "jarvis").rglob("*.py")
                 if "brain" in p.name or "telegram" in p.name or p.name.startswith("talk_tg")]
        self.assertTrue(files)
        for path in files:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertNotIn("speak_request", text)
                self.assertNotIn("speak_stop", text)

    def test_outbox_no_cache(self):  # acceptance 4: chunk responses carry no-cache headers
        self.assertIn("Cache-Control: no-store", net_server._OUT_HEADERS)


def jarvis_row(svc):
    """Send one text and wait for the brain's answer: the shown JARVIS row's entry id."""
    def pick():
        shown = svc.view()
        return next((r.entry_id for r in shown.rows if port._phone_entry(r.entry_id, shown)), None)
    svc.send(ls.text("hi"))
    ls.until(lambda: pick() is not None)
    return pick()


class SpeakServiceTests(ls.Case):  # F3, F4 N4/N5: LocalService speak_request / speak_stop
    def speaking(self, **kw):
        self._old = set(threading.enumerate())  # F6: settle joins only the pumps this test made
        said = []
        fake = FakeSpeaker(said, **kw)
        svc = self.service(speaker=fake, said=said, outbox=outbox.Outbox(clock=lambda: 0.0), speak_wait=0.0)
        eid = jarvis_row(svc)
        self.assertIsNotNone(eid)
        return svc, fake, eid

    def settle(self, _svc):  # F6: the service keeps no pump list; its pump threads are named
        for pump in [t for t in threading.enumerate() if t.name == "speak-pump" and t not in self._old]:
            pump.join(10)
            self.assertFalse(pump.is_alive())

    @staticmethod
    def ask(svc, eid, device):
        return svc.send({"name": "speak_request", "entry_id": eid}, device)

    @staticmethod
    def done(job):
        return {"job": job, "state": "done", "ready": 2, "error": None}

    def test_chunks_reach_only_the_requesting_device(self):  # F3
        svc, fake, eid = self.speaking()
        shown = next(r.text for r in svc.view().rows if r.entry_id == eid)
        with mock.patch.object(svc.outbox, "put", wraps=svc.outbox.put) as put:
            self.assertIs(type(self.ask(svc, eid, A)), port.Command)
            self.settle(svc)
        job = fake.started[0][1]
        self.assertEqual([c.args for c in put.call_args_list],
                         [(A, "speech", job, i, A.encode() + b":%d" % i) for i in (0, 1)])
        self.assertEqual(svc.view(A).speech, self.done(job))
        self.assertIsNone(svc.view(B).speech)
        self.assertIsNone(svc.view().speech)
        self.assertEqual(fake.seen, [(0, [{"id": 0, "who": "jarvis", "kind": "text", "text": shown}])])
        self.assertEqual(fake.said, [])  # the row is lent for start() only

    def test_local_window_is_the_local_device(self):  # F3: device "" is the local window
        svc, fake, eid = self.speaking()
        self.ask(svc, eid, "")
        self.settle(svc)
        self.assertEqual(fake.started[0][0], port.LOCAL_DEVICE)
        self.assertEqual(svc.view(port.LOCAL_DEVICE).speech, self.done(fake.started[0][1]))

    def test_new_request_stops_the_old_job(self):  # F3: one job per device
        svc, fake, eid = self.speaking()
        fake.gate = threading.Event()
        with mock.patch.object(svc.outbox, "put", wraps=svc.outbox.put) as put:
            self.ask(svc, eid, A)
            self.ask(svc, eid, A)
            fake.gate.set()
            self.settle(svc)
        second = fake.started[1][1]
        self.assertEqual({c.args[2] for c in put.call_args_list}, {second})
        self.assertEqual(svc.view(A).speech, self.done(second))

    def test_speak_stop_is_idempotent(self):  # F3
        svc, fake, eid = self.speaking()
        stop = {"name": "speak_stop"}
        self.assertIs(type(svc.send(stop, A)), port.Command)  # nothing running
        self.assertIsNone(svc.view(A).speech)
        fake.gate = threading.Event()
        self.ask(svc, eid, A)
        self.assertIs(type(svc.send(stop, A)), port.Command)
        fake.gate.set()
        self.settle(svc)
        want = {"job": fake.started[0][1], "state": "stopped", "ready": 0, "error": None}
        self.assertEqual(svc.view(A).speech, want)
        self.assertIs(type(svc.send(stop, A)), port.Command)
        self.assertEqual(svc.view(A).speech, want)
        self.assertEqual(fake.stopped, [A, A, A])

    def test_no_engine_refuses_and_the_service_stays_up(self):  # N4
        svc = self.service()
        eid = jarvis_row(svc)
        self.assertEqual(self.ask(svc, eid, A), port.Refusal("no_engine"))
        self.assertIs(type(svc.send({"name": "speak_stop"}, A)), port.Command)
        self.assertIsNot(type(svc.send(ls.text("again"))), port.Refusal)
        self.assertIsNone(svc.view(A).speech)

    def test_refusals_never_start(self):  # F1 through the service, bad device
        svc, fake, eid = self.speaking()
        self.assertIs(type(self.ask(svc, 999999, A)), port.Refusal)
        self.assertEqual(self.ask(svc, eid, "X"), port.Refusal("bad_device"))
        refused = self.speaking(start_reason="closed")
        self.assertEqual(self.ask(refused[0], refused[2], A), port.Refusal("closed"))
        self.assertIsNone(refused[0].view(A).speech)
        self.assertEqual(fake.seen, [])

    def test_two_windows_race(self):  # N5, CK10: each device its own job and only its own chunks
        svc, fake, eid = self.speaking()
        barrier = threading.Barrier(2)

        def go(device):
            barrier.wait(10)
            self.ask(svc, eid, device)
        with mock.patch.object(svc.outbox, "put", wraps=svc.outbox.put) as put:
            threads = [threading.Thread(target=go, args=(d,)) for d in (A, B)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.settle(svc)
        jobs = dict(fake.started)
        self.assertEqual(set(jobs), {A, B})
        self.assertNotEqual(jobs[A], jobs[B])
        for device in (A, B):
            mine = [c.args for c in put.call_args_list if c.args[0] == device]
            self.assertEqual(mine, [(device, "speech", jobs[device], i, device.encode() + b":%d" % i) for i in (0, 1)])
            self.assertEqual(svc.view(device).speech, self.done(jobs[device]))

    def test_errors_end_in_canonical_states(self):  # F3: chunk / put refusals and a raising engine
        svc, fake, eid = self.speaking()
        c = "c" * 16
        fake.chunk = lambda device, job, i: SimpleNamespace(reason="engine_error", ok=False)
        self.ask(svc, eid, A)
        self.settle(svc)
        del fake.chunk
        with mock.patch.object(svc.outbox, "put", return_value=outbox.Refused("too_big")):
            self.ask(svc, eid, B)
            self.settle(svc)
        fake.chunk = mock.Mock(side_effect=RuntimeError("x" * 80))
        self.ask(svc, eid, c)
        self.settle(svc)
        for device, state, error in ((A, "engine_error", "engine_error"), (B, "too_large", "too_big"),
                                     (c, "engine_error", "engine_error")):
            with self.subTest(device=device):
                got = svc.view(device).speech
                self.assertEqual((got["state"], got["ready"], got["error"]), (state, 0, error))
                self.assertTrue(port.is_canonical_speech(got))

    def _long(self, total):  # SPEAKPOL1 F10: a fake speaker of `total` chunks, the last one tagged
        svc, fake, eid = self.speaking()

        def chunk(device, job, i):
            if fake.active.get(device) != job:
                return SimpleNamespace(reason="stopped", ok=False)
            if i >= total:
                return SimpleNamespace(reason="no_chunk", ok=False)
            return SimpleNamespace(index=i, audio=b"%d" % i, last=i == total - 1)
        fake.chunk = chunk
        with mock.patch.object(svc.outbox, "put", wraps=svc.outbox.put) as put:
            self.ask(svc, eid, A)
            self.settle(svc)
        return svc.view(A).speech, [c.args[3] for c in put.call_args_list]

    def test_more_than_255_chunks_end_too_large_without_index_255(self):  # SPEAKPOL1 F10, negative 2
        speech, indexes = self._long(256)
        self.assertEqual((speech["state"], speech["ready"], speech["error"]), ("too_large", 255, "too_large"))
        self.assertEqual(indexes, list(range(255)))  # ready == chunks written; 255 never written
        self.assertNotIn(255, indexes)
        self.assertTrue(port.is_canonical_speech(speech))

    def test_exactly_255_chunks_are_done(self):  # SPEAKPOL1 F10: the cap is not hit by a job that fits
        speech, indexes = self._long(255)
        self.assertEqual((speech["state"], speech["ready"], speech["error"]), ("done", 255, None))
        self.assertEqual(indexes, list(range(255)))
        self.assertTrue(port.is_canonical_speech(speech))

    def test_ended_pumps_are_not_kept(self):  # F6: nothing grows with each request
        svc, _fake, eid = self.speaking()
        for device in (A, B, A, B):
            self.ask(svc, eid, device)
            self.settle(svc)
        self.assertFalse(hasattr(svc, "_pumps"))
        held = [name for name, v in vars(svc).items() if isinstance(v, (list, tuple, set, dict)) and any(
            isinstance(t, threading.Thread) for t in (v.values() if isinstance(v, dict) else v))]
        self.assertEqual(held, [])
        self.assertEqual(svc._speech, {})

    def test_a_raising_old_pump_leaves_the_newer_job_alone(self):  # F3: compare before pop
        svc, fake, eid = self.speaking()
        newer = "f" * 32

        def chunk(device, _job, _i):
            svc._speech[device] = newer  # a newer request took the device before the old pump raised
            raise RuntimeError("boom")
        fake.chunk = chunk
        self.ask(svc, eid, A)
        self.settle(svc)
        self.assertEqual(svc._speech.get(A), newer)
        self.assertEqual(svc.view(A).speech["state"], "running")  # the old job's engine_error is not written

    def test_forget_drops_the_layer_inside_the_speak_lock(self):  # F7
        svc, _fake, eid = self.speaking()
        self.ask(svc, eid, A)
        self.settle(svc)
        real, seen = svc._speak_lock, []

        class Spy:
            def __enter__(_s):
                return real.__enter__()

            def __exit__(_s, *exc):
                seen.append(A in svc._private)
                return real.__exit__(*exc)
        svc._speak_lock = Spy()
        self.assertTrue(svc.forget(A))
        self.assertEqual(seen, [False])
        self.assertFalse(svc.forget(A))
        self.assertFalse(svc.forget("X"))
        self.assertEqual(seen, [False, False])

    def test_forget_while_a_pump_waits_never_makes_the_layer_again(self):  # F7, CK10: forget vs pump
        svc, fake, eid = self.speaking()
        fake.gate = threading.Event()
        self.ask(svc, eid, A)
        barrier = threading.Barrier(2)

        def forget():
            barrier.wait(10)
            self.assertTrue(svc.forget(A))
        thread = threading.Thread(target=forget)
        thread.start()
        barrier.wait(10)
        thread.join(10)
        fake.gate.set()
        self.settle(svc)
        self.assertIsNone(svc.view(A).speech)
        self.assertNotIn(A, svc.devices())


class SpeakNetTests(unittest.TestCase):  # F4 N1/N2 through the existing net_server gate
    JOB = "0123456789abcdef" * 2

    def setUp(self):
        self.ob = outbox.Outbox(clock=lambda: 0.0)
        self.h = Harness(self, outbox=self.ob)
        self.device, self.key = self.h.pair()
        self.other, self.other_key = self.h.pair("tablet")

    def test_unpaired_speak_is_401_and_starts_nothing(self):  # N1
        for name, fields in (("speak_request", {"entry_id": 0}), ("speak_stop", {})):
            with self.subTest(name=name):
                body = wire.encode_command(port.validate({"name": name, **fields}, rows_view()))
                self.assertEqual(self.h.ask(req("POST", "/command", body)), (401, b""))
        self.assertEqual(self.h.service.commands, [])

    def test_another_devices_job_is_404(self):  # N2
        self.assertIs(self.ob.put(self.device, "speech", self.JOB, 0, b"RIFFdata"), True)
        path = f"/blob/out/speech/{self.JOB}/0"
        self.assertEqual(self.h.ask(req("GET", path, key=self.other_key))[0], 404)
        self.assertEqual(self.h.ask(req("GET", path)), (401, b""))
        status, body = self.h.ask(req("GET", path, key=self.key))
        self.assertEqual(status, 200)
        self.assertIn(b"RIFFdata", body)


if __name__ == "__main__":
    unittest.main()
