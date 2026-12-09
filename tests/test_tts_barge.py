"""TTSBARGE1: an accepted new input (typed text, phone message) stops reading aloud at once.

Speaker level: the real talk_tts.Speaker with the in-memory gated Engine. Service level: LocalService
with the FakeSpeaker stand-in; temp dirs and fakes only, no audio device, engine, network or model.
"""

from __future__ import annotations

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


class SurfaceTests(unittest.TestCase):
    def test_no_new_command(self):  # negative 3: barge is not a command
        for names in (set(port.COMMANDS), set(net_server.REMOTE_COMMANDS)):
            self.assertFalse({"stop_all", "barge"} & names)
        self.assertIn("talk_start", port.COMMANDS)


if __name__ == "__main__":
    unittest.main()
