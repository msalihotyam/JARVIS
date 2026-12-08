"""STTQUEUE1: the shared Transcriber keeps a short queue per source (pc / phone).

Two jobs wait per source; a third of the same source is refused busy while the other source still
queues. The worker serves round-robin: the oldest job of the other source first, else the oldest job,
so neither source waits behind more than one job of the other. _PER_SOURCE = False is the rollback to
one shared cap of four and plain FIFO. The engine is a fake held on an event; the clock is constant;
the spool lives in a TemporaryDirectory.
"""

import struct
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from jarvis import job_sources, talk_stt, voice_decode
from jarvis.face import dictation, port
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

WAIT = 10.0  # liveness bound only


def wav(tag):
    pcm = tag.encode().ljust(9600, b"\x01")
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16,
                       1, 1, 16000, 32000, 2, 16, b"data", len(pcm)) + pcm


class QueueTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=Path(__file__).resolve().parent / "fixtures")
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        (root / "talk").mkdir()
        self.gate, self.entered, self.order = threading.Event(), threading.Event(), []
        self.stt = talk_stt.Transcriber(self.engine, None, lambda: 0.0, root / "talk" / "stt", talk_stt.Limits())
        self.assertIs(type(self.stt), talk_stt.Transcriber)
        self.addCleanup(self.stt.close)
        self.addCleanup(self.gate.set)  # runs first: a held engine never blocks close()

    def engine(self, path):
        tag = Path(path).read_bytes()[44:].split(b"\x01")[0].decode()
        self.order.append(tag)
        self.entered.set()
        self.gate.wait(WAIT)
        return tag

    def hold(self):
        """One running job (pc) on the held engine; the queue behind it is empty."""
        job = self.stt.submit(wav("run"))
        self.assertRegex(job, r"^[0-9a-f]{32}$")
        self.assertTrue(self.entered.wait(WAIT))
        return job

    def drain(self, jobs):
        self.gate.set()
        for job in jobs:
            for _ in range(int(WAIT / 0.001)):
                if self.stt.result(job).status != "pending":
                    break
                time.sleep(0.001)
            self.assertEqual(self.stt.result(job).status, "done")

    def test_bad_source_is_refused_before_anything_else(self):
        values = [s for s in HOSTILE_TEXT if s not in ("pc", "phone")] + list(HOSTILE_NUMBERS) + [
            [], ("pc",), b"pc", "PC", "Phone", " pc", "pc\x00", "", None]
        each(self, values, lambda v: self.assertEqual(self.stt.submit(wav("x"), source=v),
                                                      talk_stt.Refusal("bad_source")))
        self.assertEqual(self.stt.counters["accepted"], 0)
        self.assertEqual(self.stt.submit(b"not a wav", source=None), talk_stt.Refusal("bad_source"))

    def test_two_wait_per_source_and_a_full_lane_never_blocks_the_other(self):
        jobs = [self.hold()]
        jobs += [self.stt.submit(wav("pc1")), self.stt.submit(wav("pc2"), source="pc")]
        self.assertEqual(self.stt.submit(wav("pc3")), talk_stt.Refusal("busy"))
        jobs += [self.stt.submit(wav("ph1"), source="phone"), self.stt.submit(wav("ph2"), source="phone")]
        self.assertEqual(self.stt.submit(wav("ph3"), source="phone"), talk_stt.Refusal("busy"))
        self.assertEqual(self.stt.submit(wav("pc3")), talk_stt.Refusal("busy"))
        for job in jobs:
            self.assertRegex(job, r"^[0-9a-f]{32}$")
        self.drain(jobs)
        # no silent drop: every accepted job ran once, every refused one never reached the engine
        self.assertEqual(sorted(self.order), sorted(["run", "pc1", "pc2", "ph1", "ph2"]))

    def test_phone_decoder_and_pc_dictation_race_into_their_own_lanes(self):
        """STTQUEUE1FIX F1 / C12: the production phone path (voice_decode wrapper) and the window's AudioSink hit
        one queue at once; each fills only its own lane, so a full pc lane never refuses the phone."""
        phone = voice_decode.DecodingTranscriber(self.stt, None, None)  # WAV passes through, no decode
        pc = dictation.AudioSink(self.stt)
        jobs, start = [self.hold()], threading.Barrier(2)

        def run(send, tags):
            start.wait(WAIT)
            jobs.extend(send(wav(t)) for t in tags)
        threads = [threading.Thread(target=run, args=(lambda b: phone.submit(b, source="phone"), ("ph1", "ph2"))),
                   threading.Thread(target=run, args=(lambda b: pc("audio", "a.wav", b), ("pc1", "pc2")))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT)
        self.assertEqual(len(jobs), 5)
        self.assertTrue(all(type(j) is str for j in jobs), jobs)
        self.assertEqual(phone.submit(wav("ph3"), source="phone"), talk_stt.Refusal("busy"))
        self.assertEqual(phone.submit(wav("pc3")), talk_stt.Refusal("busy"))  # the decoder's default stays pc
        self.drain(jobs)
        self.assertEqual(sorted(self.order), sorted(["run", "ph1", "ph2", "pc1", "pc2"]))

    def test_round_robin_serves_the_other_source_first(self):
        jobs = [self.hold()]
        jobs += [self.stt.submit(wav(t)) for t in ("pc1", "pc2")]
        jobs += [self.stt.submit(wav(t), source="phone") for t in ("ph1", "ph2")]
        self.drain(jobs)
        # FIFO within a source; after a pc job the oldest phone job goes next and back
        self.assertEqual(self.order, ["run", "ph1", "pc1", "ph2", "pc2"])

    def test_one_source_alone_is_plain_fifo(self):
        jobs = [self.hold()] + [self.stt.submit(wav(t), source="phone") for t in ("ph1", "ph2")]
        self.drain(jobs)
        self.assertEqual(self.order, ["run", "ph1", "ph2"])

    def test_rollback_constant_restores_one_shared_cap_of_four_and_fifo(self):
        with mock.patch.object(talk_stt, "_PER_SOURCE", False):
            jobs = [self.hold()]
            jobs += [self.stt.submit(wav(t)) for t in ("pc1", "pc2", "pc3")]
            jobs.append(self.stt.submit(wav("ph1"), source="phone"))
            self.assertEqual(self.stt.submit(wav("ph2"), source="phone"), talk_stt.Refusal("busy"))
            self.assertEqual(self.stt.submit(wav("pc4")), talk_stt.Refusal("busy"))
            self.assertEqual(self.stt.submit(wav("x"), source="tv"), talk_stt.Refusal("bad_source"))
            self.drain(jobs)
        self.assertEqual(self.order, ["run", "pc1", "pc2", "pc3", "ph1"])

    def test_closed_cleanup_pending_and_engine_stuck_win_for_both_sources(self):
        cases = (
            ("engine_stuck", lambda: self.stt._counts.__setitem__("abandoned", talk_stt._MAX_ABANDONED)),
            ("cleanup_pending", lambda: self.stt._leftovers.add(Path("left.wav"))),
        )
        for reason, poison in cases:
            with self.subTest(reason=reason), self.stt._condition:
                saved = (self.stt._counts["abandoned"], set(self.stt._leftovers))
                poison()
                for source in ("pc", "phone"):
                    self.assertEqual(self.stt.submit(wav("x"), source=source), talk_stt.Refusal(reason))
                self.stt._counts["abandoned"], self.stt._leftovers = saved[0], saved[1]
        self.stt.close()
        for source in ("pc", "phone"):
            self.assertEqual(self.stt.submit(wav("x"), source=source), talk_stt.Refusal("closed"))
        self.assertEqual(self.order, [])


class Recorder:
    def __init__(self, got="a" * 32):
        self.got, self.calls = got, []

    def submit(self, body, **kw):
        self.calls.append((body, kw))
        return self.got


class Legacy:
    """An inner queue that predates the source keyword."""

    def __init__(self):
        self.calls = []

    def submit(self, body):
        self.calls.append(body)
        return "b" * 32


class Sources:
    def begin(self, *a, **k):
        return job_sources.Refused("no_registry")


class CallerTests(unittest.TestCase):
    def test_audio_sink_submits_in_the_pc_lane_and_passes_busy_on(self):
        inner = Recorder()
        sink = dictation.AudioSink(inner)
        self.assertEqual(sink("audio", "a.wav", b"body"), "a" * 32)
        self.assertEqual(inner.calls, [(b"body", {"source": "pc"})])
        # the PC busy refusal reaches the caller (the view note) as Refusal("busy")
        busy = dictation.AudioSink(Recorder(talk_stt.Refusal("busy")))
        self.assertEqual(busy("audio", "a.wav", b"body"), port.Refusal("busy"))

    def test_dictations_forwards_the_source(self):
        inner = Recorder(talk_stt.Refusal("busy"))
        wrapper = job_sources.Dictations(inner, Sources(), 4)
        self.assertEqual(wrapper.submit(b"x", source="phone"), talk_stt.Refusal("busy"))
        self.assertEqual(wrapper.submit(b"y"), talk_stt.Refusal("busy"))
        self.assertEqual(inner.calls, [(b"x", {"source": "phone"}), (b"y", {})])
        legacy = Legacy()
        self.assertEqual(job_sources.Dictations(legacy, Sources(), 4).submit(b"z", source="pc"), "b" * 32)
        self.assertEqual(legacy.calls, [b"z"])


if __name__ == "__main__":
    unittest.main()
