"""STTMIX1: one Transcriber, two sources at the same moment, 100 rounds.

A PC dictation (TalkFlow -> DictationService/AudioSink) and a phone voice note (tg-media Worker) submit
behind one barrier. Every job ends in its own transcript or in a busy refusal at its own source; none is
dropped and no transcript reaches the other source. The engine is a fake; every clock is constant.
Two gaps are pinned, not fixed: neither source tells its user "busy". The PC shows the generic upload note
(FINDING STTMIX1-1) and the phone gets the generic VOICE_LINE every non-size voice failure sends
(FINDING STTMIX1-2); only the internal records (Refusal / queue reason) say "busy".
STTQUEUE1: the race runs against the per-source queue (two waiting per source, round-robin) in five
queue states, and again with the rollback constant (one shared cap of four). The phone submit passes
source="phone" straight to the Transcriber; in production voice_decode.DecodingTranscriber sits between
and does not forward a source yet (STTQUEUE1 report: needs that file).
"""

import builtins
import io
import os
import re
import socket
import struct
import subprocess
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from jarvis import talk_stt, talk_tg_media_queue, telegram_client
from jarvis import talk_tg_media_work as work
from jarvis import telegram_wire as wire
from jarvis.face import dictation, mic, port, talk_flow

ROUNDS = 100
# mode: (sources of the fillers waiting behind one running filler, None = no fillers;
#        which race submits must get an id as (pc, phone); the rest must be refused busy)
MODES = {
    "free": (None, (True, True)),
    "edge": (("pc", "phone"), (True, True)),  # one waiting per source: both still fit
    "pc_full": (("pc", "pc"), (False, True)),  # the PC lane is full; the phone still queues
    "phone_full": (("phone", "phone"), (True, False)),
    "both_full": (("pc", "pc", "phone", "phone"), (False, False)),
}
# rollback (_PER_SOURCE = False): the old shared cap of 4; only the number of ids is fixed
SHARED_MODES = {"free": (None, 2), "edge": (("pc",) * 3, 1), "full": (("pc",) * 4, 0)}
TAG = re.compile(rb"(?:pc|phone|filler)-\d+(?:-\d+)?")
WAIT = 10.0  # liveness bound only: no assert depends on how fast anything ran
PROTECTED = (".jarvis", "jarvis.db")


def wav(tag, frames=8000):
    """PCM 16-bit mono 16 kHz with the source tag at the start of the samples."""
    pcm = tag.encode().ljust(frames * 2, b"\x01")
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16,
                       1, 1, 16000, 32000, 2, 16, b"data", len(pcm)) + pcm


def voice(n):
    return wire.VoiceNote(7, n, 1700000000, "voice-%d" % n, 3, "audio/ogg")


class Client:
    def __init__(self):
        self.payload = b""

    def get_file(self, plan):
        return telegram_client.Ok("files/%s" % plan.file_id)

    def download(self, value, sink):
        half = len(self.payload) // 2
        sink.write(self.payload[:half])
        sink.write(self.payload[half:])
        return telegram_client.Ok(None)


class Mic:
    def __init__(self, data):
        self.data, self.state, self.limit_reached = data, "recording", False

    def start(self):
        return None

    def stop(self):
        self.state = "done"
        return mic.Wav(self.data, 0.5)

    def levels(self, n):
        return []

    def close(self):
        pass

    def cancel(self):
        pass


class Inner:
    """The service shape DictationService wraps; view() is not a ViewModel, so present() fills it."""

    def view(self, device=None):
        return None

    def send(self, command, device=""):
        return port.Refusal("not_available")


class PhoneStt:
    """The worker's view of the one Transcriber: the barrier sits right before the real submit, which
    goes to the phone lane (what the worker sends once voice_decode forwards the source)."""

    def __init__(self, real):
        self.real, self.barrier, self.got, self.submitted = real, None, [], threading.Event()

    def submit(self, audio, *, source):  # required: a worker that drops the source fails here
        self.barrier.wait()
        got = self.real.submit(audio, source=source)
        self.got.append(got)
        self.submitted.set()
        return got

    def result(self, job):
        return self.real.result(job)

    def forget(self, job):
        return self.real.forget(job)


class MixedSourceRaceTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=Path(__file__).resolve().parent / "fixtures")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "talk" / "state").mkdir(parents=True)
        self.gate, self.entered, self.engine_calls = threading.Event(), threading.Event(), []
        self.stt = talk_stt.Transcriber(self.engine, None, lambda: 0.0, self.root / "talk" / "stt",
                                        talk_stt.Limits())
        self.assertIs(type(self.stt), talk_stt.Transcriber)
        self.addCleanup(self.stt.close)
        self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / "telegram_media.jsonl")
        self.addCleanup(self.q.close)
        self.client, self.lines, self.phone = Client(), [], PhoneStt(self.stt)
        self.worker = work.Worker(self.q, self.client, self.root, self.lines.append, self.phone,
                                  is_ok=lambda r: type(r) is telegram_client.Ok,
                                  plan=telegram_client.plan_download,
                                  is_plan=lambda p: type(p) is telegram_client.DownloadPlan,
                                  clock=lambda: 0.0, poll=0)
        self.addCleanup(self.worker.stop)
        self.svc = dictation.DictationService(Inner(), self.stt)
        self.addCleanup(lambda: self.gate.set())  # runs first: a held engine never blocks close()

    def engine(self, path):
        """The fake engine: answers the tag found in the spooled audio; a filler holds the worker on the gate."""
        tag = TAG.search(Path(path).read_bytes()).group().decode()
        self.engine_calls.append(tag)
        if tag.startswith("filler"):
            self.entered.set()
            self.gate.wait(WAIT)
        return tag

    def wait_terminal(self, job):
        for _ in range(int(WAIT / 0.001)):
            got = self.stt.result(job)
            if got.status != "pending":
                return got
            time.sleep(0.001)
        self.fail("job %s never finished" % job)

    def fill(self, i, waiting):
        self.gate, self.entered = threading.Event(), threading.Event()
        if waiting is None:
            return []
        first = self.stt.submit(wav("filler-%d-0" % i))
        self.assertTrue(self.entered.wait(WAIT), "the worker never took the first filler")
        ids = [first] + [self.stt.submit(wav("filler-%d-%d" % (i, k)), source=src)
                         for k, src in enumerate(waiting, 1)]
        for job in ids:
            self.assertRegex(job, r"^[0-9a-f]{32}$")  # the queue state the round needs
        return ids

    def run_round(self, i, waiting, expected, seen):
        uid = i + 1
        pc_tag, phone_tag = "pc-%03d" % i, "phone-%03d" % i
        fillers = self.fill(i, waiting)
        drafts, uploads = [], []

        def upload(kind, name, body):
            got = self.svc.sink(kind, name, body)
            uploads.append(got)
            return got

        service = type("S", (), {})()
        service.upload, service.submit = upload, self.svc.send
        flow = talk_flow.TalkFlow(lambda: Mic(wav(pc_tag)), service, lambda: 0.0,
                                  lambda text, cut: drafts.append((text, cut)))
        flow.toggle("button")
        self.assertEqual(flow.state, "recording")
        self.q.put(uid, voice(uid))
        self.client.payload = wav(phone_tag)
        barrier = threading.Barrier(2, timeout=WAIT)
        self.phone.barrier, self.phone.got = barrier, []
        self.phone.submitted.clear()
        lines_before = len(self.lines)

        def pc():
            barrier.wait()
            flow.toggle("button")

        threads = [threading.Thread(target=pc, daemon=True), threading.Thread(target=self.worker.step, daemon=True)]
        for t in threads:
            t.start()
        threads[0].join(WAIT)
        self.assertFalse(threads[0].is_alive(), "PC upload hung")
        self.assertTrue(self.phone.submitted.wait(WAIT), "phone submit never ran")
        self.gate.set()
        threads[1].join(WAIT)
        self.assertFalse(threads[1].is_alive(), "phone worker hung")

        # every race submit is an id or an explicit busy refusal; the busy count follows the queue state
        self.assertEqual(len(uploads), 1)
        self.assertEqual(len(self.phone.got), 1)
        pc_got, phone_got = uploads[0], self.phone.got[0]
        for got in (pc_got, phone_got):
            if type(got) is not str:
                self.assertEqual(got.reason, "busy")
        if type(expected) is tuple:  # per source: each lane answers for itself
            self.assertEqual((type(pc_got) is str, type(phone_got) is str), expected)
        else:
            self.assertEqual(sum(type(g) is str for g in (pc_got, phone_got)), expected)

        # PC: its own transcript as the draft, or the refusal shown in the window with the audio kept
        if type(pc_got) is str:
            self.assertIs(type(pc_got), str)
            for _ in range(int(WAIT / 0.001)):
                view = self.svc.view()
                seen.extend(item.text for item in view.transcripts)
                flow.tick(view)
                if flow.state != "transcribing":
                    break
                time.sleep(0.001)
            self.assertEqual(drafts, [(pc_tag, False)])
            self.assertEqual(flow.state, "idle")
            self.assertEqual(self.stt.result(pc_got).status, "unknown")  # cleared after the draft
        else:
            self.assertIs(type(pc_got), port.Refusal)
            self.assertEqual(drafts, [])
            self.assertEqual(flow.state, "failed")
            self.assertTrue(flow.has_audio)  # retry() can send the same audio again
            self.assertTrue(flow.message)
            # FINDING STTMIX1-1: the busy refusal shows the generic upload note, never MESSAGES["busy"]
            self.assertEqual((flow.reason, flow.message), ("upload", talk_flow.MESSAGES["upload"]))

        # phone: its own transcript in the queue and no reply, or failed busy and exactly one generic reply
        entry = self.q.get(uid)
        sent = self.lines[lines_before:]
        if type(phone_got) is str:
            self.assertEqual((entry.state, entry.text), ("done", "sesli not: " + phone_tag))
            self.assertEqual(sent, [])
            self.assertEqual(self.stt.result(phone_got).status, "unknown")  # the worker forgot it
        else:
            self.assertEqual((entry.state, entry.reason), ("failed", "busy"))
            # FINDING STTMIX1-2: the phone user gets the generic VOICE_LINE (same as any non-size voice
            # failure), never an explicit busy reply; the "busy" reason stays in the queue record only
            self.assertEqual(sent, [work.VOICE_LINE])

        # fillers finish with their own text; nothing of the round is left in the queue or the view
        for k, job in enumerate(fillers):
            got = self.wait_terminal(job)
            self.assertEqual((got.status, got.text), ("done", "filler-%d-%d" % (i, k)))
            self.stt.forget(job)
        self.assertEqual(len(self.svc.sink.ids), 0)
        self.assertEqual(self.svc.view().transcripts, ())
        return pc_got, phone_got

    def test_pc_and_phone_race_on_one_transcriber_100_rounds(self):
        self.race(MODES)

    def test_rollback_shared_cap_race_100_rounds(self):
        with mock.patch.object(talk_stt, "_PER_SOURCE", False):
            self.race(SHARED_MODES)

    def race(self, modes):
        names = list(modes)
        opened = []
        real_open, real_os_open = builtins.open, os.open

        def check(file):
            if isinstance(file, (str, bytes, os.PathLike)):
                parts = re.split(r"[\\/]", os.fsdecode(file).lower())
                if any(p in PROTECTED or p.startswith(".env") for p in parts):
                    opened.append(os.fsdecode(file))
                    raise PermissionError("protected path")

        def guarded_open(file, *a, **k):
            check(file)
            return real_open(file, *a, **k)

        def guarded_os_open(file, *a, **k):
            check(file)
            return real_os_open(file, *a, **k)

        no_net = AssertionError("network or process call")
        counts = {"pc_done": 0, "pc_busy": 0, "phone_done": 0, "phone_busy": 0}
        seen = []
        with mock.patch("builtins.open", guarded_open), mock.patch("io.open", guarded_open), \
                mock.patch("os.open", guarded_os_open), \
                mock.patch.object(socket, "socket", side_effect=no_net), \
                mock.patch.object(subprocess, "Popen", side_effect=no_net):
            for i in range(ROUNDS):
                mode = names[i % len(names)]
                with self.subTest(round=i, mode=mode):
                    pc_got, phone_got = self.run_round(i, *modes[mode], seen)
                counts["pc_done" if type(pc_got) is str else "pc_busy"] += 1
                counts["phone_done" if type(phone_got) is str else "phone_busy"] += 1

        self.assertEqual(opened, [])
        self.assertEqual(sum(counts.values()), 2 * ROUNDS)  # no job lost: every submit has an outcome
        for key, value in counts.items():
            self.assertGreater(value, 0, key)
        # no cross-delivery anywhere: the PC never showed phone text, the phone never got PC text
        self.assertFalse([t for t in seen if t and not t.startswith("pc-")])
        self.assertFalse([line for line in self.lines if "pc-" in line])
        for uid in range(1, ROUNDS + 1):
            self.assertNotIn("pc-", self.q.get(uid).text or "")
        # the fake engine saw every accepted job once, and only from this temp root
        self.assertEqual(len(self.engine_calls), len(set(self.engine_calls)))
        self.assertEqual(sum(t.startswith("pc-") for t in self.engine_calls), counts["pc_done"])
        self.assertEqual(sum(t.startswith("phone-") for t in self.engine_calls), counts["phone_done"])
        self.assertTrue(str((self.root / "talk" / "stt").resolve()).startswith(
            str((Path(__file__).resolve().parent / "fixtures").resolve())))
        self.assertIs(io.open, real_open)


if __name__ == "__main__":
    unittest.main()
