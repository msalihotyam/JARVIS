"""TTSBARGE1: an accepted new input (typed text, phone message) stops reading aloud at once.

Speaker level: the real talk_tts.Speaker with the in-memory gated Engine. Service level: LocalService
with the FakeSpeaker stand-in; temp dirs and fakes only, no audio device, engine, network or model.
"""

from __future__ import annotations

import dataclasses
import threading
import unittest
from unittest import mock

import jarvis.talk_tts as tts
import tests.test_face_speak_port as speak_port
from jarvis.face import net_server, port
from jarvis.face.local_service import Inbox
from tests import test_face_local_service as ls
from tests.adversarial import HOSTILE_NUMBERS
from tests.test_talk_tts import Base, Engine

A, B = speak_port.A, speak_port.B
FIVE = "Bir. İki. Üç. Dört. Beş."


class SpeakerStopAllTests(Base):
    def five(self):
        return self.log.append(source="pc", who="jarvis", kind="text", text=FIVE)["id"]

    def test_race_chunk_in_synthesis_not_served(self):  # acceptance 1 + 5 at the Speaker, two devices
        gate = threading.Event()
        engine = Engine(gate=gate)
        sp = self.make(engine)
        a = sp.start("predator", self.five())
        self.assertEqual(a.chunks, 5)
        self.assertTrue(engine.entered.wait(5))  # chunk 0 is in the engine now
        b = sp.start("nitro", self.ids["answer"])
        self.assertEqual(sp.stop_all(), tts.Stopped(None))
        gate.set()
        self.join(sp, a.job_id)
        self.join(sp, b.job_id)
        self.assertEqual(sp.state("predator", a.job_id).status, "stopped")
        self.assertEqual(sp.state("nitro", b.job_id).status, "stopped")
        self.assertEqual(engine.calls.count("Bir."), 1)
        self.assertFalse({"İki.", "Üç.", "Dört.", "Beş."} & set(engine.calls))  # never synthesized
        self.assertLessEqual(len(engine.calls), 2)  # at most the chunk each device had in the engine
        for i in range(5):
            self.assertIsInstance(sp.chunk("predator", a.job_id, i), tts.Refusal)

    def test_start_after_stop_all_works_and_close_is_unchanged(self):  # acceptance 4, negative 1
        engine = Engine()
        sp = self.make(engine)
        self.assertEqual(sp.stop_all(), tts.Stopped(None))  # nothing active: still an answer
        started, state = self.run_job(sp, "predator", "answer")
        self.assertEqual(state.status, "done")
        self.assertEqual(sp.stop_all(), tts.Stopped(None))  # as speak_stop: the window may still be playing it
        self.assertEqual(sp.state("predator", started.job_id).status, "stopped")
        again, state = self.run_job(sp, "predator", "answer")
        self.assertEqual(state.status, "done")
        sp.close()
        self.assertIsInstance(sp.start("predator", self.ids["answer"]), tts.Refusal)
        self.assertEqual(sp.stop_all(), tts.Stopped(None))


class BargeSpeaker(speak_port.FakeSpeaker):
    """stop_all only counts: the service's own _speech guard must keep old chunks out (no help from the fake)."""

    def __init__(self, said):
        super().__init__(said)
        self.stops, self.asked, self.entered = 0, [], threading.Event()

    def stop_all(self):
        self.stops += 1

    def chunk(self, device, job, i):
        self.asked.append((device, job, i))
        self.entered.set()
        return super().chunk(device, job, i)


class ServiceBargeTests(ls.Case):
    settle = speak_port.SpeakServiceTests.settle
    ask = staticmethod(speak_port.SpeakServiceTests.ask)
    done = staticmethod(speak_port.SpeakServiceTests.done)

    def speaking(self):
        self._old = set(threading.enumerate())
        said, inbox = [], Inbox()
        fake = BargeSpeaker(said)
        svc = self.service(inbox=inbox, speaker=fake, said=said,
                           outbox=speak_port.outbox.Outbox(clock=lambda: 0.0), speak_wait=0.0)
        eid = speak_port.jarvis_row(svc)
        self.assertIsNotNone(eid)
        return svc, fake, eid, inbox

    def reading(self, svc, fake, eid):
        """A's job holds chunk 0 in the speaker (gate shut): returns the job id."""
        fake.gate, fake.entered = threading.Event(), threading.Event()
        self.assertIs(type(self.ask(svc, eid, A)), port.Command)
        self.assertTrue(fake.entered.wait(10))
        return fake.started[-1][1]

    def barge(self, act):
        svc, fake, eid, inbox = self.speaking()
        rows = len(svc.view().rows)
        with mock.patch.object(svc.outbox, "put", wraps=svc.outbox.put) as put:
            job = self.reading(svc, fake, eid)
            stops = fake.stops
            act(svc, inbox)
            ls.until(lambda: fake.stops > stops)
            self.assertEqual(svc.view(A).speech["state"], "stopped")
            fake.gate.set()
            self.settle(svc)
        self.assertEqual(put.call_args_list, [])  # no chunk of the old job is served
        self.assertEqual(fake.asked[-1], (A, job, 0))  # stopped within one chunk: chunk 1 never asked
        self.assertEqual(svc.view(A).speech["state"], "stopped")
        ls.until(lambda: len(svc.view().rows) >= rows + 2)
        self.assertEqual(len(svc.view().rows), rows + 2)  # the new turn and its answer only: no info row
        self.assertEqual(fake.stops, stops + 1)
        return svc, fake, eid, inbox

    def test_send_text_from_a_stops_a(self):  # acceptance 1 + 5 (chunk held in synthesis)
        self.barge(lambda svc, inbox: self.assertIs(type(svc.send(ls.text("dur"), A)), port.Command))

    def test_send_text_from_b_stops_a(self):  # acceptance 1
        self.barge(lambda svc, inbox: self.assertIs(type(svc.send(ls.text("dur"), B)), port.Command))

    def test_phone_message_stops_a_once(self):  # acceptance 1 (phone turn taken)
        item = {"id": "tg.7", "kind": "text", "text": "telefondan"}
        svc, fake, _eid, inbox = self.barge(lambda svc, inbox: inbox.put(item))
        stops = fake.stops
        inbox.put(item)  # a re-delivered phone id barges no more
        ls.until(lambda: inbox.take(10) == [])
        self.assertEqual(fake.stops, stops)

    def test_speak_request_after_the_barge_works(self):  # acceptance 4
        svc, fake, eid, _inbox = self.barge(lambda svc, inbox: svc.send(ls.text("dur"), B))
        fake.gate = None
        self.assertIs(type(self.ask(svc, eid, A)), port.Command)
        self.settle(svc)
        self.assertEqual(svc.view(A).speech, self.done(fake.started[-1][1]))

    def test_refused_input_stops_nothing(self):  # acceptance 3
        svc, fake, eid, _inbox = self.speaking()
        job = self.reading(svc, fake, eid)
        stops = fake.stops
        bad_texts = [{"name": "send_text", "text": n} for n in HOSTILE_NUMBERS if type(n) is not str]
        self.assertTrue(bad_texts)
        for bad in bad_texts + [{"name": "send_text"}, {"name": "nope"}, {"name": "talk_start"}]:
            with self.subTest(bad=bad):
                self.assertIs(type(svc.send(bad, A)), port.Refusal)
        self.assertEqual(fake.stops, stops)
        self.assertNotEqual(svc.view(A).speech["state"], "stopped")
        fake.gate.set()
        self.settle(svc)
        self.assertEqual(svc.view(A).speech, self.done(job))

    def test_no_speaker_barge_is_quiet(self):
        svc = self.service()
        self.assertIs(type(svc.send(ls.text("hi"))), port.Command)
        ls.until(lambda: len(svc.view().rows) >= 2)


class HostBargeTests(unittest.TestCase):
    """TTSBARGE1FIX F2 (CK13): acceptance 1 through service_host.build, the FACERACE1 harness (real host, fake
    Telegram, in-process net_server) with the gated in-memory Engine as the tts part. Local reads via
    port.LOCAL_DEVICE, remote via the paired device on the remote_bind server."""

    REST = {"İki.", "Üç.", "Dört.", "Beş."}

    def setUp(self):
        from tests import test_face_host_race as race  # module alias: its TestCases are not collected here

        class Reading(race.CountingBrain):  # every answer is five sentences: five chunks to read
            def ask(inner, packet, entry=""):
                reply = race.CountingBrain.ask(inner, packet, entry)
                return dataclasses.replace(reply, text=f"Bir {reply.text}. İki. Üç. Dört. Beş.")

        self.race, self.gate = race, threading.Event()
        self.engine = Engine(gate=self.gate)
        self.addCleanup(self.gate.set)  # a failed assert never leaves the engine thread parked
        with mock.patch.object(race, "CountingBrain", Reading), \
                mock.patch.object(race, "_speaking_tts", lambda: (self.engine, "")):
            race.HostRaceTests.start(self)

    def local_send(self, text):
        return self.race.HostRaceTests.local_send(self, text)

    def remote_send(self, text):
        return self.race.HostRaceTests.remote_send(self, text)

    def log_counts(self):
        return self.race.HostRaceTests.log_counts(self)

    def remote_view(self):
        return self.race.HostRaceTests.remote_view(self)

    def view(self, side):
        return self.host._service.view(port.LOCAL_DEVICE) if side == "L" else self.remote_view()

    def speak(self, side, entry_id):
        if side == "L":
            return type(self.host._service.send({"name": "speak_request", "entry_id": entry_id}, device="")) is port.Command
        conn = self.race.FakeConn(self.race.req("POST", "/command", self.race.wire.encode_command(
            port.Command("speak_request", entry_id=entry_id)), self.key))
        self.servers[1].handle_connection(conn, self.race.TAIL)
        return conn.sent.startswith(b"HTTP/1.1 200")

    def log_lines(self):
        got = self.host._log.read()
        return len(got) if type(got) is list else -1

    def barge(self, reader, act, token):
        """reader asks and has its answer read aloud (chunk 0 held in the engine); act sends the new input."""
        race = self.race
        (self.local_send if reader == "L" else self.remote_send)(race.question(reader, 0))
        mine = f"a-{reader}00-a"

        def row():
            return next((r for r in self.view(reader).rows
                         if r.who == port.WHO["jarvis"] and mine in str(r.text)), None)
        self.assertTrue(ls.until(lambda: row() is not None, rounds=6000))
        self.assertTrue(self.speak(reader, row().entry_id))
        self.assertTrue(self.engine.entered.wait(10))  # chunk 0 is in the engine now
        self.assertEqual([f"Bir cevap {mine}."], self.engine.calls)
        before = self.log_lines()
        act(race.question(token[0], int(token[1:])))
        self.assertTrue(ls.until(lambda: self.view(reader).speech.get("state") == "stopped", rounds=6000),
                        self.view(reader).speech)
        self.gate.set()
        speaker = self.host._service._inner._speaker
        for job in list(speaker._jobs.values()):
            if job.thread is not None:
                job.thread.join(5)
        self.assertEqual({"stopped"}, {job.status for job in speaker._jobs.values()})
        self.assertFalse(self.REST & set(self.engine.calls), self.engine.calls)  # never synthesized
        self.assertEqual(1, len(self.engine.calls))
        self.assertEqual("stopped", self.view(reader).speech.get("state"))
        self.assertTrue(ls.until(lambda: token in self.log_counts()[1], rounds=6000))
        self.assertEqual(before + 2, self.log_lines())  # the input and its answer only: no info row
        self.assertEqual({token: 1}, {t: n for t, n in self.log_counts()[0].items() if t == token})

    def test_local_reading_stopped_by_local_typed_text(self):  # acceptance 1: same device
        self.barge("L", self.local_send, "L01")

    def test_local_reading_stopped_by_remote_typed_text(self):  # acceptance 1: another device
        self.barge("L", self.remote_send, "R01")

    def test_local_reading_stopped_by_phone_message(self):  # acceptance 1: phone
        self.barge("L", self.phone.push, "T01")

    def test_remote_reading_stopped_by_remote_typed_text(self):  # acceptance 1: same device
        self.barge("R", self.remote_send, "R01")

    def test_remote_reading_stopped_by_local_typed_text(self):  # acceptance 1: another device
        self.barge("R", self.local_send, "L01")

    def test_remote_reading_stopped_by_phone_message(self):  # acceptance 1: phone
        self.barge("R", self.phone.push, "T01")

    def barge_done(self, reader, act, token):
        """TTSBARGE1FIX2 F1: every chunk is synthesized (speech "done", the window still plays its buffered
        chunks) when the new input lands: the reader's window must still be told "stopped"."""
        race = self.race
        self.gate.set()  # the engine never blocks: the pump finishes the whole job
        (self.local_send if reader == "L" else self.remote_send)(race.question(reader, 0))
        mine = f"a-{reader}00-a"

        def row():
            return next((r for r in self.view(reader).rows
                         if r.who == port.WHO["jarvis"] and mine in str(r.text)), None)
        self.assertTrue(ls.until(lambda: row() is not None, rounds=6000))
        self.assertTrue(self.speak(reader, row().entry_id))
        self.assertTrue(ls.until(lambda: self.view(reader).speech.get("state") == "done", rounds=6000),
                        self.view(reader).speech)
        done = dict(self.view(reader).speech)
        self.assertEqual(5, done["ready"])
        act(race.question(token[0], int(token[1:])))
        self.assertTrue(ls.until(lambda: token in self.log_counts()[1], rounds=6000))  # taken: the barge ran
        self.assertEqual({**done, "state": "stopped"}, self.view(reader).speech)  # same job and ready count

    def test_done_local_reading_stopped_by_remote_typed_text(self):  # F1: another device
        self.barge_done("L", self.remote_send, "R01")

    def test_done_local_reading_stopped_by_phone_message(self):  # F1: phone
        self.barge_done("L", self.phone.push, "T01")

    def test_done_remote_reading_stopped_by_local_typed_text(self):  # F1: another device
        self.barge_done("R", self.local_send, "L01")

    def test_done_remote_reading_stopped_by_phone_message(self):  # F1: phone
        self.barge_done("R", self.phone.push, "T01")


class PhoneBargeTests(unittest.TestCase):
    """TTSBARGE1FIX2 F3 + F4: _Taking barges only for a first-seen phone text item; a stub service, no thread."""

    def taking(self):
        from types import SimpleNamespace

        from jarvis.face.local_service import _Taking
        self.batches, self.barges, self.bound = [], [], []
        svc = SimpleNamespace(_inbox=SimpleNamespace(take=lambda limit: self.batches.pop(0)), _took=0,
                              _brain=None, _barge=lambda: self.barges.append(1),
                              _bind_topic=self.bound.append)  # TOPICWIRE1
        return _Taking(svc)

    def take(self, taking, *items):
        self.batches.append(list(items))
        return taking.take(10)

    def test_text_item_barges_once(self):
        taking = self.taking()
        item = {"id": "tg.7", "kind": "text", "text": "telefondan"}
        self.assertEqual([item], self.take(taking, item))
        self.take(taking, item)  # re-delivered: no second barge
        self.assertEqual(1, len(self.barges))
        self.assertEqual(["in:pc:tg.7"], self.bound)  # TOPICWIRE1: nor a second topic

    def test_negative_item_without_a_text_does_not_barge(self):  # F3
        taking = self.taking()
        bad = [{"id": "tg.1"}, {"id": "tg.2", "kind": "card", "text": "x"}, {"id": "tg.3", "kind": "text"},
               {"id": "tg.4", "kind": "text", "text": ""}, {"id": "tg.5", "kind": "text", "text": " \n"},
               {"id": "tg.6", "kind": "text", "text": 7}, {"id": "tg.8", "kind": "text", "text": None},
               {"id": "tg.9", "kind": "TEXT", "text": "x"}, {"id": "tg.10", "kind": "text", "text": b"x"}]
        for item in bad:
            with self.subTest(item=item):
                self.assertEqual([item], self.take(taking, item))  # handed on unchanged: the core decides
        self.assertEqual([], self.barges)
        self.assertEqual([], self.bound)  # TOPICWIRE1
        self.take(taking, {"id": "tg.1", "kind": "text", "text": "şimdi metin"})  # the id itself is not burnt
        self.assertEqual(1, len(self.barges))

    def test_recent_ids_stay_known_past_the_bound(self):  # F4
        taking = self.taking()
        for n in range(1, 300):
            self.take(taking, {"id": f"tg.{n}", "kind": "text", "text": "t"})
        self.assertEqual(299, len(self.barges))
        for n in range(300 - 256, 300):  # the newest 256 ids re-delivered: none barges again
            self.take(taking, {"id": f"tg.{n}", "kind": "text", "text": "t"})
        self.assertEqual(299, len(self.barges))
        self.take(taking, {"id": "tg.1", "kind": "text", "text": "t"})  # bounded: the oldest id was forgotten
        self.assertEqual(300, len(self.barges))


class SurfaceTests(unittest.TestCase):
    def test_no_new_command(self):  # negative 3: barge is not a command
        for names in (set(port.COMMANDS), set(net_server.REMOTE_COMMANDS)):
            self.assertFalse({"stop_all", "barge"} & names)
        self.assertIn("talk_start", port.COMMANDS)


if __name__ == "__main__":
    unittest.main()
