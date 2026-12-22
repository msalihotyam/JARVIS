"""FACETALK1: the window's dictation flow (jarvis.face.talk_flow) with a fake mic, service and clock."""

import ast
import random
import unittest
from pathlib import Path

from jarvis import talk_stt
from jarvis.face import mic, port, talk_flow
from jarvis.face.talk_flow import LIMIT_NOTE, TalkFlow
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

SOURCE = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "talk_flow.py"
WAV = mic.Wav(b"RIFF-audio", 10.0)


class FakeMic:
    def __init__(self, result=WAV, start=None):
        self.state, self.limit_reached, self.closed = "idle", False, False
        self.result, self.start_result, self.calls = result, start, []

    def start(self):
        self.calls.append("start")
        if self.start_result is None:
            self.state = "recording"
        return self.start_result

    def levels(self, n):
        return [0.25, 0.5][:n]

    def stop(self):
        self.calls.append("stop")
        self.state = "done"
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def cancel(self):
        self.calls.append("cancel")
        self.state = "done"

    def close(self):
        self.calls.append("close")
        self.state, self.closed = "done", True


class FakeService:
    def __init__(self):
        self.uploads, self.commands, self.answers, self.count = [], [], [], 0

    def upload(self, kind, name, data):
        self.uploads.append((kind, name, data))
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            self.count += 1
            return "%032x" % self.count
        return answer

    def submit(self, command):
        self.commands.append(command)
        return command

    def cleared(self):
        return [c["blob_id"] for c in self.commands if c.get("name") == "transcript_clear"]


def view(*transcripts):
    return port.ViewModel((), "idle", "", "talk", "normal", transcripts=tuple(transcripts))


def done(blob_id, text="merhaba", truncated=False):
    return port.Transcript(blob_id, "done", text, truncated, "")


class Rig:
    def __init__(self, **mic_kwargs):
        self.mics, self.drafts, self.now = [], [], [0.0]
        self.service = FakeService()
        self.mic_kwargs = mic_kwargs
        self.flow = TalkFlow(self.new_mic, self.service, lambda: self.now[0], self.on_draft)

    def new_mic(self):
        self.mics.append(FakeMic(**self.mic_kwargs))
        return self.mics[-1]

    def on_draft(self, text, truncated):
        self.drafts.append((text, truncated))

    def record(self, source="button"):
        """idle -> recording -> transcribing; returns the uploaded blob id."""
        self.flow.toggle(source)
        self.flow.toggle(source)
        return "%032x" % self.service.count


class AcceptanceTests(unittest.TestCase):
    def test_toggle_records_uploads_and_drafts_once(self):
        rig = Rig()
        rig.flow.toggle("hotkey")
        self.assertEqual(rig.flow.state, "recording")
        self.assertEqual(rig.flow.ring(), ("listening", (0.25, 0.5)))
        rig.flow.toggle("button")
        self.assertEqual(rig.flow.state, "transcribing")
        self.assertEqual(rig.flow.ring(), ("understanding", ()))
        self.assertEqual(rig.service.uploads, [("audio", "dictation-1.wav", WAV.bytes)])
        self.assertEqual(rig.mics[0].calls, ["start", "stop", "close"])
        blob = "%032x" % 1
        rig.flow.tick(view(port.Transcript(blob, "pending")))
        self.assertEqual(rig.drafts, [])
        order = []
        rig.flow._on_draft = lambda text, truncated: order.append((text, truncated, list(rig.service.commands)))
        rig.flow.tick(view(done(blob, "selam", True)))
        self.assertEqual(order, [("selam", True, [])])  # on_draft first, then the clear
        self.assertEqual(rig.service.commands, [{"name": "transcript_clear", "blob_id": blob}])
        self.assertEqual((rig.flow.state, rig.flow.ring()), ("idle", None))
        rig.flow.tick(view(done(blob)))
        self.assertEqual(len(order), 1)

    def test_presses_outside_idle_and_recording_are_ignored_and_counted(self):
        rig = Rig()
        rig.service.answers = [RuntimeError("down")]
        rig.record()
        self.assertEqual((rig.flow.state, rig.flow.has_audio), ("failed", True))
        rig.flow.toggle("button")
        rig.flow.toggle("hotkey")
        rig.flow.toggle("nope")
        self.assertEqual((rig.flow.state, rig.flow.ignored, len(rig.mics)), ("failed", 3, 1))
        rig.flow.retry()
        rig.flow.toggle("button")  # transcribing: ignored, not queued
        self.assertEqual((rig.flow.state, rig.flow.ignored, len(rig.mics)), ("transcribing", 4, 1))

    def test_transcript_failures_map_to_turkish_messages(self):
        expected = {"no_engine": ("Dikte motoru kurulu değil", False),
                    "busy": ("Sırada bekleyen var, biraz sonra dene", True),
                    "empty": ("Ses anlaşılamadı", False),
                    "timeout": ("Dikte zaman aşımına uğradı, tekrar dene", True),
                    "engine_stuck": ("Dikte motoru takıldı, tekrar dene", True),
                    "???": ("Dikte başarısız oldu", False)}
        for reason, (message, has_audio) in expected.items():
            with self.subTest(reason=reason):
                rig = Rig()
                blob = rig.record()
                rig.flow.tick(view(port.Transcript(blob, "failed", "", False, reason)))
                self.assertEqual((rig.flow.state, rig.flow.message, rig.flow.has_audio),
                                 ("failed", message, has_audio))
                self.assertEqual((rig.drafts, rig.service.cleared()), ([], [blob]))

    def test_upload_failure_holds_audio_until_retry_or_cancel(self):
        bad = [RuntimeError("unreachable"), 42, "", b"id", ["x"], port.Refusal("busy"), port.Refusal("unpaired")]
        for answer in bad:
            with self.subTest(answer=repr(answer)):
                rig = Rig()
                rig.service.answers = [answer]
                rig.record()
                self.assertEqual((rig.flow.state, rig.flow.has_audio, rig.flow.message),
                                 ("failed", True, "Ses gönderilemedi, tekrar dene"))
                self.assertIs(rig.flow._wav, WAV)
                rig.flow.retry()
                self.assertEqual(rig.service.uploads[1][2], WAV.bytes)
                self.assertEqual(rig.flow.state, "transcribing")
        rig = Rig()
        rig.service.answers = [port.Refusal("malformed")]  # about the audio itself: dropped, said so
        rig.record()
        self.assertEqual((rig.flow.state, rig.flow.has_audio, rig.flow._wav), ("failed", False, None))
        self.assertEqual(rig.flow.message, "Ses gönderilemedi")

    def test_cancel_from_every_state(self):
        rig = Rig()
        rig.flow.toggle("button")
        rig.flow.cancel()
        self.assertEqual((rig.flow.state, rig.mics[0].calls), ("idle", ["start", "cancel", "close"]))
        self.assertEqual(rig.service.uploads, [])
        blob = rig.record()
        rig.flow.cancel()
        rig.flow.tick(view(done(blob)))
        self.assertEqual((rig.drafts, rig.service.cleared(), rig.flow.state), ([], [blob], "idle"))
        rig.service.answers = [RuntimeError("down")]
        rig.record()
        rig.flow.cancel()
        self.assertEqual((rig.flow.state, rig.flow.has_audio, rig.flow._wav), ("idle", False, None))
        late = "ab" * 16
        rig.service.upload = lambda kind, name, data: (rig.flow.cancel(), late)[1]  # cancelled while uploading
        rig.record()
        self.assertEqual(rig.flow.state, "idle")
        rig.flow.tick(view(done(late)))
        self.assertEqual((rig.drafts, rig.service.cleared()[-1]), ([], late))

    def test_deadline_is_max_of_min_deadline_and_three_times_the_audio(self):
        for seconds, deadline in ((10.0, 150.0), (100.0, 300.0)):
            with self.subTest(seconds=seconds):
                rig = Rig(result=mic.Wav(b"RIFF", seconds))
                rig.now[0] = 5.0
                blob = rig.record()
                rig.now[0] = 5.0 + deadline - 0.1
                rig.flow.tick(view())
                self.assertEqual(rig.flow.state, "transcribing")
                rig.now[0] = 5.0 + deadline
                rig.flow.tick(view())
                self.assertEqual((rig.flow.state, rig.flow.reason, rig.flow.has_audio), ("failed", "timeout", True))
                rig.flow.tick(view(done(blob)))  # late result: cleared, never drafted
                self.assertEqual((rig.drafts, rig.service.cleared()), ([], [blob]))
                rig.flow.retry()
                self.assertEqual((rig.flow.state, len(rig.service.uploads)), ("transcribing", 2))

    def test_bad_clock_times_out_and_keeps_audio(self):
        def check(value):
            rig = Rig()
            rig.record()
            rig.now[0] = value
            rig.flow.tick(view())
            valid = type(value) is float and value == 0
            self.assertEqual(rig.flow.state, "transcribing" if valid else "failed")
            self.assertEqual(rig.flow.has_audio, not valid)
        each(self, HOSTILE_NUMBERS, check)

    def test_ring_follows_the_state(self):
        rig = Rig()
        self.assertIsNone(rig.flow.ring())
        rig.flow.toggle("button")
        for levels in ([float("nan")], [2.0], [True], "ab", None, [0.1] * 25):
            with self.subTest(levels=repr(levels)[:40]):
                rig.mics[0].levels = lambda n, got=levels: got
                self.assertEqual(rig.flow.ring(), ("listening", ()))
        rig.mics[0].levels = None
        self.assertEqual(rig.flow.ring(), ("listening", ()))
        rig.service.answers = [RuntimeError("down")]
        rig.flow.toggle("button")
        self.assertIsNone(rig.flow.ring())

    def test_mic_limit_acts_like_toggle_off_with_a_note(self):
        rig = Rig()
        rig.flow.toggle("button")
        rig.flow.tick(view())
        self.assertEqual(rig.flow.state, "recording")
        rig.mics[0].state, rig.mics[0].limit_reached = "done", True
        rig.flow.tick(view())
        self.assertEqual((rig.flow.state, rig.flow.note), ("transcribing", LIMIT_NOTE))
        self.assertEqual(rig.mics[0].calls, ["start", "stop", "close"])

    def test_other_ids_are_never_touched(self):
        rig = Rig()
        rig.record()
        others = [done("f" * 32), port.Transcript("e" * 32, "failed", "", False, "busy")]
        rig.flow.tick(view(*others))
        self.assertEqual((rig.drafts, rig.service.commands, rig.flow.state), ([], [], "transcribing"))


class NegativeTests(unittest.TestCase):
    def test_mic_stop_refusal_fails_without_audio_and_next_toggle_is_fresh(self):
        cases = {mic.Refusal("empty"): "Ses anlaşılamadı", mic.Refusal("all_zero"): "Ses anlaşılamadı",
                 mic.Refusal("spool_error"): "Kayıt alınamadı", RuntimeError("x"): "Kayıt alınamadı",
                 mic.Wav(b"", 1.0): "Kayıt alınamadı", mic.Wav(b"x", float("nan")): "Kayıt alınamadı"}
        for result, message in cases.items():
            with self.subTest(result=repr(result)):
                rig = Rig(result=result)
                rig.record()
                self.assertEqual((rig.flow.state, rig.flow.has_audio, rig.flow.message),
                                 ("failed", False, message))
                self.assertEqual((rig.service.uploads, rig.mics[0].closed), ([], True))
                rig.flow.toggle("hotkey")
                self.assertEqual((rig.flow.state, len(rig.mics), rig.flow.message), ("recording", 2, ""))

    def test_mic_factory_or_start_failure_is_a_failed_record(self):
        rig = Rig(start=mic.Refusal("no_device"))
        rig.flow.toggle("button")
        self.assertEqual((rig.flow.state, rig.flow.reason, rig.mics[0].closed), ("failed", "record", True))
        for factory in (None, lambda: None, lambda: 1 / 0):
            flow = TalkFlow(factory, FakeService(), lambda: 0.0, None)
            flow.toggle("button")
            self.assertEqual((flow.state, flow.reason), ("failed", "record"))

    def test_adversarial_views_are_ignored(self):
        rig = Rig()
        blob = rig.record()
        bad = [None, 1, "x", [done(blob)], {"transcripts": (done(blob),)},
               port.ViewModel((), "idle", "", "", "", transcripts=None),
               port.ViewModel((), "idle", "", "", "", transcripts="ab"),
               view(None, 1, (blob, "done")),
               view(port.Transcript(1, "done", "x")), view(port.Transcript(blob, None, "x")),
               view(port.Transcript(blob, "done", None)), view(port.Transcript(blob, "done", "x", "yes")),
               view(port.Transcript(blob, "done", "x", 1)), view(port.Transcript(blob, "pending"))]
        bad += [view(port.Transcript(text, "done", "x")) for text in HOSTILE_TEXT]
        bad.append(view(*([None] * 64 + [done(blob)])))  # past the scan cap

        def check(value):
            rig.flow.tick(value)
            self.assertEqual((rig.flow.state, rig.drafts, rig.service.commands), ("transcribing", [], []))
        each(self, bad, check)
        rig.flow.tick(view(done(blob, "son")))
        self.assertEqual(rig.drafts, [("son", False)])

    def test_hostile_callees_never_raise(self):
        class Hostile:
            def __getattr__(self, name):
                raise RuntimeError(name)
        flow = TalkFlow(Hostile, Hostile(), Hostile(), Hostile())
        for step in ("button", "hotkey", "x", None):
            flow.toggle(step)
            flow.tick(view())
            flow.ring()
            flow.retry()
            flow.cancel()
        self.assertIn(flow.state, ("idle", "failed"))

    def test_seeded_random_sequences_keep_the_invariants(self):
        rng = random.Random(1729)
        for run in range(200):
            rig = Rig()
            rig.mic_kwargs = {}
            uploaded, drafted = [], []
            rig.flow._on_draft = lambda text, truncated: drafted.append(text)
            for _ in range(40):
                op = rng.choice(("toggle", "toggle", "cancel", "retry", "tick", "tick", "clock"))
                if op == "toggle":
                    rig.mic_kwargs = {"result": rng.choice((WAV, WAV, mic.Refusal("empty")))}
                    rig.service.answers = [rng.choice((None, None, RuntimeError("x"), port.Refusal("busy")))]
                    rig.flow.toggle(rng.choice(("button", "hotkey")))
                elif op == "cancel":
                    rig.flow.cancel()
                elif op == "retry":
                    rig.flow.retry()
                elif op == "clock":
                    rig.now[0] += rng.choice((1.0, 30.0, 100.0))
                else:
                    before, pending = rig.flow._blob, len(drafted)
                    ids = ["%032x" % n for n in range(1, rig.service.count + 1)]
                    items = [done(i, i) if rng.random() < 0.7 else port.Transcript(i, "failed", "", False, "busy")
                             for i in rng.sample(ids, min(2, len(ids)))]
                    rig.flow.tick(view(*items))
                    self.assertTrue(len(drafted) == pending or drafted[pending:] == [before], run)
                uploaded = rig.service.count
                self.assertLessEqual(sum(not m.closed for m in rig.mics), 1, run)
                self.assertTrue(not rig.flow.has_audio or rig.flow.state == "failed", run)
                if rig.flow.state in ("idle", "recording"):
                    self.assertIsNone(rig.flow._wav, run)
            rig.flow.cancel()
            self.assertTrue(all(m.closed for m in rig.mics), run)
            self.assertEqual(len(drafted), len(set(drafted)), run)
            self.assertLessEqual(len(drafted), uploaded, run)


class StaticTests(unittest.TestCase):
    def test_imports_and_forbidden_text(self):
        text = SOURCE.read_text(encoding="utf-8")
        imports = [(n.module, sorted(a.name for a in n.names)) if isinstance(n, ast.ImportFrom)
                   else (None, sorted(a.name for a in n.names))
                   for n in ast.walk(ast.parse(text)) if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertEqual(imports, [("jarvis.face", ["mic", "port"])])
        for word in ("send_text", "QtMultimedia", "socket", "urllib", "http", "subprocess", "environ",
                     "net_client", "local_service", "project_folders", "def heartbeat", "talk_card"):
            with self.subTest(word=word):
                self.assertNotIn(word, text)


class EngineErrorTest(unittest.TestCase):  # DICTREASON1
    def test_engine_error_has_its_own_message_and_keeps_the_audio(self):
        rig = Rig()
        blob = rig.record()
        rig.flow.tick(view(port.Transcript(blob, "failed", "", False, "engine_error")))
        self.assertEqual((rig.flow.state, rig.flow.reason, rig.flow.message, rig.flow.has_audio),
                         ("failed", "engine_error", "Dikte motoru hata verdi, tekrar dene", True))
        rig.flow.retry()  # the held audio goes up again
        self.assertEqual(rig.flow.state, "transcribing")

    def test_the_view_deadline_is_above_the_queue_floor(self):
        self.assertEqual(talk_flow.MIN_DEADLINE, 150.0)
        self.assertGreater(talk_flow.MIN_DEADLINE, talk_stt._engine_timeout(0))
