import ast
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from jarvis import talk_redact, talk_tts as tts, talk_tts_norm as tts_norm
from jarvis.talk_log import TalkLog
from jarvis.talk_say import prepare_speech
from jarvis.talk_speech import fake_audio_record
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

ANSWER = "Merhaba. Nasılsın? İyiyim…\nSon satır"
CODE_ANSWER = "Bak şuna:\n```\nx = 1\n```\nTamam."
JOB = "0" * 32


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Engine:
    """In-memory TextToSpeech fake: bytes out, optional gate and failure marker."""

    def __init__(self, out=None, fail=None, gate=None):
        self.calls, self.out, self.fail, self.gate = [], out, fail, gate
        self.entered = threading.Event()

    def speak(self, text):
        self.calls.append(text)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail is not None and self.fail in text:
            raise RuntimeError("engine down")
        return self.out(text) if self.out else ("ses:" + text).encode("utf-8")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.dir / "attachments").mkdir()
        self.log = TalkLog(self.dir / "talk.jsonl", self.dir / "attachments",
                           clock=lambda: datetime(2026, 12, 6, tzinfo=timezone.utc))
        self.ids = {}
        for name, who, text in (("salih", "salih", "Oku bunu."), ("answer", "jarvis", ANSWER),
                                ("system", "system", "Servis açıldı."),
                                ("secret", "jarvis", "Anahtar: " + talk_redact.FIXED_LINE),
                                ("code", "jarvis", CODE_ANSWER), ("boom", "jarvis", "PATLA şimdi.")):
            self.ids[name] = self.log.append(source="pc", who=who, kind="text", text=text)["id"]
        self.clock = Clock()
        self.events = []

    def make(self, engine, redact=talk_redact.redact, **kw):
        kw.setdefault("on_event", self.events.append)
        sp = tts.Speaker(engine, self.log.read, redact, clock=self.clock, **kw)
        self.assertIsInstance(sp, tts.Speaker)
        self.addCleanup(sp.close)
        return sp

    def run_job(self, sp, device, name):
        started = sp.start(device, self.ids[name])
        self.assertIsInstance(started, tts.Started, started)
        state = sp.state(device, started.job_id, wait=5)
        return started, state

    def chunks(self, sp, device, job_id, total):
        return [sp.chunk(device, job_id, i) for i in range(total)]

    def join(self, sp, job_id):
        sp._jobs[job_id].thread.join(5)


class TtsAcceptanceTests(Base):
    def test_a1_no_engine_refuses_and_the_service_runs(self):
        sp = self.make(None)
        self.assertEqual(sp.start("predator", self.ids["answer"]), tts.Refusal("no_engine"))
        self.assertEqual(sp._jobs, {})
        self.assertEqual(sp.speak_stop("predator"), tts.Stopped(None))
        self.assertEqual(sp.state("predator", JOB), tts.Refusal("unknown_job"))
        self.assertEqual(sp.chunk("nitro", JOB, 0), tts.Refusal("unknown_job"))

    def test_a2_text_is_only_the_talksay_output(self):
        engine = Engine()
        sp = self.make(engine)
        started, state = self.run_job(sp, "predator", "code")
        spoken = prepare_speech({"text": CODE_ANSWER}).spoken
        self.assertEqual(engine.calls, tts._chunks(spoken))
        self.assertEqual(state, tts.JobState("done", started.chunks, started.chunks))
        self.assertNotIn("x = 1", " ".join(engine.calls))
        got = self.chunks(sp, "predator", started.job_id, started.chunks)
        self.assertEqual([c.audio for c in got], [("ses:" + t).encode("utf-8") for t in engine.calls])
        self.assertEqual([c.last for c in got], [False] * (len(got) - 1) + [True])

    def test_a2_secret_mark_reads_only_the_fixed_text(self):
        self.assertEqual(tts.SECRET_MARK, talk_redact.FIXED_LINE)
        self.assertEqual(tts.SECRET_TEXT, "Gizli içerik yazıda.")
        cases = (("secret", talk_redact.redact),
                 ("answer", lambda text: talk_redact.RedactResult(text, True, ("key",))),
                 ("answer", lambda text: talk_redact.Refusal("bad_text")),
                 ("answer", lambda text: 1 / 0))
        for name, redact in cases:
            with self.subTest(name=name):
                engine = Engine()
                sp = self.make(engine, redact=redact)
                started, state = self.run_job(sp, "predator", name)
                self.assertEqual((started.chunks, state.status), (1, "done"))
                self.assertEqual(engine.calls, ["Gizli içerik yazıda."])

    def test_a3_chunks_end_at_sentence_marks_or_line_end_and_cap_300(self):
        self.assertEqual(tts._chunks("Bir. İki! Üç? Dört… Beş\nAltı...  Yedi"),
                         ["Bir.", "İki!", "Üç?", "Dört…", "Beş", "Altı...", "Yedi"])
        words = " ".join(["kelime"] * 120)
        for text in (words, "a" * 700, words + ". " + "b" * 301 + "\n" + words):
            with self.subTest(text=text[:20]):
                parts = tts._chunks(text)
                self.assertTrue(all(0 < len(p) <= tts.CHUNK_CHARS for p in parts))
                self.assertEqual("".join(parts).replace(" ", ""),
                                 text.replace(" ", "").replace("\n", ""))
        self.assertEqual([len(p) for p in tts._chunks("a" * 700)], [300, 300, 100])
        self.assertTrue(all(p.endswith("kelime") for p in tts._chunks(words)))
        engine = Engine()
        started, _ = self.run_job(self.make(engine), "predator", "answer")
        self.assertEqual(engine.calls, ["Merhaba.", "Nasılsın?", "İyiyim…", "Son satır"])
        self.assertEqual(started.chunks, 4)

    def test_a4_caps_and_ttl(self):
        self.assertEqual((tts.CHUNK_CAP, tts.JOB_CAP, tts.TOTAL_CAP, tts.TTL_SECONDS),
                         (2 * 1024 * 1024, 16 * 1024 * 1024, 32 * 1024 * 1024, 600.0))
        with mock.patch.object(tts, "CHUNK_CAP", 10):
            sp = self.make(Engine(out=lambda t: b"x" * 11))
            started, state = self.run_job(sp, "predator", "answer")
            self.assertEqual((state.status, state.ready), ("too_large", 0))
            self.assertEqual(sp.chunk("predator", started.job_id, 0), tts.Refusal("too_large"))
        with mock.patch.object(tts, "JOB_CAP", 10):
            sp = self.make(Engine(out=lambda t: b"x" * 6))
            started, state = self.run_job(sp, "predator", "answer")
            self.assertEqual((state.status, state.ready), ("too_large", 1))
            self.assertEqual(sp.chunk("predator", started.job_id, 0).audio, b"x" * 6)
            self.assertEqual(sp.chunk("predator", started.job_id, 1), tts.Refusal("too_large"))
        with mock.patch.object(tts, "TOTAL_CAP", 20):
            sp = self.make(Engine(out=lambda t: b"x" * 12))
            self.assertEqual(self.run_job(sp, "predator", "secret")[1].status, "done")
            self.assertEqual(self.run_job(sp, "nitro", "secret")[1].status, "too_large")
            sp.speak_stop("predator")
            self.assertEqual(self.run_job(sp, "nitro", "secret")[1].status, "done")
        sp = self.make(Engine())
        started, _ = self.run_job(sp, "predator", "secret")
        self.clock.now = 1599.9
        self.assertIsInstance(sp.chunk("predator", started.job_id, 0), tts.Chunk)
        self.clock.now = 1600.0
        self.assertEqual(sp.chunk("predator", started.job_id, 0), tts.Refusal("expired"))
        self.assertEqual(sp._total, 0)

    def test_a5_one_active_job_per_device(self):
        gate = threading.Event()
        engine = Engine(gate=gate)
        sp = self.make(engine)
        self.addCleanup(gate.set)
        nitro = sp.start("nitro", self.ids["answer"])
        old = sp.start("predator", self.ids["answer"])
        self.assertTrue(engine.entered.wait(5))
        new = sp.start("predator", self.ids["code"])
        self.assertNotEqual(old.job_id, new.job_id)
        self.assertEqual(sp.state("predator", old.job_id).status, "stopped")
        self.assertEqual(sp.chunk("predator", old.job_id, 0), tts.Refusal("stopped"))
        gate.set()
        self.assertEqual(sp.state("predator", new.job_id, wait=5).status, "done")
        self.assertEqual(sp.state("nitro", nitro.job_id, wait=5).status, "done")
        self.join(sp, old.job_id)
        self.assertEqual(sp.state("predator", old.job_id), tts.JobState("stopped", 0, old.chunks))

    def test_a6_speak_stop_alone_makes_no_new_chunk(self):
        gate = threading.Event()
        engine = Engine(gate=gate)
        sp = self.make(engine)
        self.addCleanup(gate.set)
        started = sp.start("predator", self.ids["answer"])
        self.assertTrue(engine.entered.wait(5))
        self.assertEqual(sp.speak_stop("predator"), tts.Stopped(started.job_id))
        gate.set()
        self.join(sp, started.job_id)
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(sp.chunk("predator", started.job_id, 0), tts.Refusal("stopped"))
        self.assertEqual(sp.state("predator", started.job_id).status, "stopped")
        self.assertEqual(self.events, [])
        self.assertEqual(sp.speak_stop("predator"), tts.Stopped(None))
        self.assertEqual(sp._total, 0)

    def test_a7_audio_never_reaches_disk_or_the_talk_log(self):
        before = (self.dir / "talk.jsonl").read_bytes()
        listing = sorted(p.relative_to(self.dir) for p in self.dir.rglob("*"))
        sp = self.make(Engine())
        started, state = self.run_job(sp, "predator", "answer")
        self.chunks(sp, "predator", started.job_id, started.chunks)
        self.assertEqual(state.status, "done")
        self.assertEqual((self.dir / "talk.jsonl").read_bytes(), before)
        self.assertEqual(sorted(p.relative_to(self.dir) for p in self.dir.rglob("*")), listing)
        source = Path(tts.__file__).read_text(encoding="utf-8")
        for banned in ("talk_redact", "def heartbeat", "project_folders", "logging"):
            self.assertNotIn(banned, source)
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"open", "print", "exec", "eval"})
            if isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, {"write_bytes", "write_text", "open", "mkdir"})

    def test_a8_ready_zero_event_once(self):
        sp = self.make(Engine())
        started, _ = self.run_job(sp, "predator", "answer")
        self.assertGreater(started.chunks, 1)
        self.assertEqual(self.events, [tts.Event("predator", started.job_id, "ready", 0)])
        sp = self.make(Engine(), on_event=lambda event: 1 / 0)
        self.assertEqual(self.run_job(sp, "nitro", "answer")[1].status, "done")


class TtsNegativeTests(Base):
    def test_n1_unknown_entry(self):
        sp = self.make(Engine())
        self.assertEqual(sp.start("predator", 999999), tts.Refusal("unknown_entry"))

        def check(value):
            got = sp.start("predator", value)
            self.assertIsInstance(got, tts.Refusal)
            self.assertIn(got.reason, ("bad_request", "unknown_entry"))
        each(self, HOSTILE_NUMBERS + ("1", None, 1.0), check)
        self.assertEqual(sp._jobs, {})

    def test_n2_salih_or_system_row_is_not_an_answer(self):
        sp = self.make(Engine())
        for name in ("salih", "system"):
            self.assertEqual(sp.start("predator", self.ids[name]), tts.Refusal("not_answer"))
        self.assertEqual(sp._jobs, {})

    def test_n3_chunk_after_ten_minutes_is_expired(self):
        sp = self.make(Engine())
        started, _ = self.run_job(sp, "predator", "answer")
        self.clock.now += 601
        self.assertEqual(sp.chunk("predator", started.job_id, 0), tts.Refusal("expired"))
        self.assertEqual(sp.state("predator", started.job_id).status, "expired")
        self.assertEqual(sp.speak_stop("predator"), tts.Stopped(started.job_id))
        self.assertEqual(sp.chunk("predator", started.job_id, 0), tts.Refusal("expired"))

    def test_n4_another_devices_job_is_not_yours(self):
        sp = self.make(Engine())
        started, _ = self.run_job(sp, "predator", "answer")
        self.assertEqual(sp.chunk("nitro", started.job_id, 0), tts.Refusal("not_yours"))
        self.assertEqual(sp.state("nitro", started.job_id), tts.Refusal("not_yours"))
        self.assertEqual(sp.speak_stop("nitro"), tts.Stopped(None))
        self.assertEqual(sp.state("predator", started.job_id).status, "done")

    def test_n5_engine_error_leaves_other_devices_alone(self):
        sp = self.make(Engine(fail="PATLA"))
        boom, state = self.run_job(sp, "predator", "boom")
        self.assertEqual(state.status, "engine_error")
        self.assertEqual(sp.chunk("predator", boom.job_id, 0), tts.Refusal("engine_error"))
        self.assertEqual(self.run_job(sp, "nitro", "answer")[1].status, "done")
        for out in (lambda t: t, lambda t: bytearray(b"x"), lambda t: b"",
                    lambda t: fake_audio_record(b"x")):
            with self.subTest(out=out):
                sp = self.make(Engine(out=out))
                self.assertEqual(self.run_job(sp, "predator", "answer")[1].status, "engine_error")

    def test_n6_no_network_import(self):
        tree = ast.parse(Path(tts.__file__).read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn("talk_tg", node.module or "")
                roots.add((node.module or "").split(".")[0])
        self.assertLessEqual(roots, {"math", "re", "secrets", "threading", "time",
                                     "collections", "dataclasses", "jarvis"})
        for banned in ("socket", "urllib", "http", "requests", "telegram", "ssl"):
            self.assertNotIn(banned, roots)


class TtsSetupTests(Base):
    def test_two_devices_same_answer_race_gives_two_separate_jobs(self):
        sp = self.make(Engine())
        barrier, got = threading.Barrier(2), {}

        def ask(device):
            barrier.wait(5)
            got[device] = sp.start(device, self.ids["answer"])
        threads = [threading.Thread(target=ask, args=(d,)) for d in ("predator", "nitro")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertNotEqual(got["predator"].job_id, got["nitro"].job_id)
        for device, other in (("predator", "nitro"), ("nitro", "predator")):
            job_id = got[device].job_id
            self.assertEqual(sp.state(device, job_id, wait=5).status, "done")
            audio = [c.audio for c in self.chunks(sp, device, job_id, got[device].chunks)]
            self.assertEqual(audio, [("ses:" + t).encode("utf-8") for t in
                                     ["Merhaba.", "Nasılsın?", "İyiyim…", "Son satır"]])
            self.assertEqual(sp.chunk(other, job_id, 0), tts.Refusal("not_yours"))

    def test_hostile_device_job_and_index_never_raise(self):
        sp = self.make(Engine())
        started, _ = self.run_job(sp, "predator", "answer")

        def check(value):
            for got in (sp.start(value, self.ids["salih"]), sp.speak_stop(value),
                        sp.state(value, JOB), sp.chunk(value, JOB, 0),
                        sp.state("predator", value), sp.chunk("predator", value, 0),
                        sp.chunk("predator", started.job_id, value),
                        sp.state("predator", started.job_id, wait=value)):
                self.assertIsInstance(got, (tts.Refusal, tts.Stopped, tts.Chunk, tts.JobState))
        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS + HOSTILE_NUMBERS, check)
        self.assertEqual(sp.state("predator", started.job_id).status, "done")

    def test_broken_clock_refuses_and_expires(self):
        sp = self.make(Engine())
        started, _ = self.run_job(sp, "predator", "answer")
        for bad in (float("nan"), "1", None, 10**400, -10**400, float("inf"), True,
                    type("F", (float,), {})(1000.0)):
            with self.subTest(bad=bad):
                self.clock.now = bad
                self.assertEqual(sp.start("predator", self.ids["answer"]), tts.Refusal("clock_error"))
                self.assertEqual(sp.chunk("predator", started.job_id, 0), tts.Refusal("expired"))
                self.assertEqual(sp.state("predator", started.job_id).status, "expired")
        self.assertEqual(sp._total, 0)

    def test_evicted_record_frees_its_bytes(self):
        cases = (("done", "secret", None), ("too_large", "answer", None),
                 ("engine_error", "answer", "Nasıl"))
        for status, name, fail in cases:
            with self.subTest(status=status), mock.patch.object(tts, "MAX_RECORDS", 1), \
                    mock.patch.object(tts, "JOB_CAP", 10):
                self.clock.now = 1000.0
                sp = self.make(Engine(out=lambda t: b"x" * 6, fail=fail))
                old, state = self.run_job(sp, "nitro", name)
                self.assertEqual((state.status, state.ready), (status, 1))
                record = sp._jobs[old.job_id]
                new, state = self.run_job(sp, "predator", "secret")
                self.assertEqual(state.status, "done")
                self.assertEqual(sp.state("nitro", old.job_id), tts.Refusal("unknown_job"))
                self.assertEqual((record.status, record.audio, record.size), ("expired", [], 0))
                self.assertEqual(sp._total, 6)
                self.assertEqual(sp._total, sum(j.size for j in sp._jobs.values()))
                self.clock.now = 1000.0 + tts.TTL_SECONDS
                self.assertEqual(sp.state("predator", new.job_id).status, "expired")
                self.assertEqual(sp._total, 0)

    def test_close_wait_is_validated(self):
        sp = self.make(Engine())
        for bad in ("x", None, True, float("nan"), float("inf"), -1, -0.5, 10**400, -10**400,
                    tts.MAX_WAIT + 0.001, type("F", (float,), {})(1.0), [1]):
            with self.subTest(bad=bad):
                self.assertEqual(sp.close(bad), tts.Refusal("bad_request"))
                self.assertFalse(sp._closed)
        self.run_job(sp, "predator", "secret")
        self.assertIsNone(sp.close(0))
        self.assertEqual(sp.start("predator", self.ids["answer"]), tts.Refusal("closed"))
        self.assertIsNone(sp.close(tts.MAX_WAIT))

    def test_constructor_refusals_and_close(self):
        read, redact = self.log.read, talk_redact.redact
        self.assertEqual(tts.Speaker(object(), read, redact), tts.Refusal("bad_engine"))
        self.assertEqual(tts.Speaker(Engine(), None, redact), tts.Refusal("bad_config"))
        self.assertEqual(tts.Speaker(Engine(), read, redact, on_event=1), tts.Refusal("bad_config"))
        self.assertEqual(tts.Speaker(Engine(), read, redact, clock=1), tts.Refusal("bad_config"))
        sp = self.make(Engine())
        sp.close()
        self.assertEqual(sp.start("predator", self.ids["answer"]), tts.Refusal("closed"))
        bad = self.make(Engine(), redact=redact)
        bad._read = lambda: 1 / 0
        self.assertEqual(bad.start("predator", self.ids["answer"]), tts.Refusal("log_error"))


class TtsNormTests(Base):
    """SPEAKNORM1: the TALKSAY1 text goes through TTSNORM1 before it is cut into chunks."""

    def add(self, text):
        return self.log.append(source="pc", who="jarvis", kind="text", text=text)["id"]

    def speak(self, sp, entry_id, device="predator"):
        started = sp.start(device, entry_id)
        self.assertIsInstance(started, tts.Started, started)
        self.assertEqual(sp.state(device, started.job_id, wait=5).status, "done")
        return started

    def test_abbreviation_dot_is_not_a_sentence_end(self):
        self.assertEqual(len(tts._chunks("Dr. Ayşe geldi.")), 2)  # the raw text would split
        engine = Engine()
        sp = self.make(engine)
        self.speak(sp, self.add("Dr. Ayşe geldi."))
        self.assertEqual(engine.calls, ["doktor Ayşe geldi."])
        self.assertEqual(sp.norm_fallbacks, 0)

    def test_refused_or_broken_normalizer_reads_raw_text_and_counts(self):
        raw = tts._chunks(prepare_speech({"text": "Dr. Ayşe geldi."}).spoken)
        entry_id = self.add("Dr. Ayşe geldi.")
        for name, fake in (("refused", lambda text: tts_norm.Refused("bad_text")),
                           ("raises", lambda text: 1 / 0), ("not_text", lambda text: None)):
            with self.subTest(name=name), mock.patch.object(tts, "normalize", fake):
                engine = Engine()
                sp = self.make(engine)
                self.speak(sp, entry_id)
                self.assertEqual(engine.calls, raw)
                self.assertEqual(sp.norm_fallbacks, 1)
                self.speak(sp, entry_id, "nitro")
                self.assertEqual(sp.norm_fallbacks, 2)

    def test_secret_answer_never_reaches_the_normalizer(self):
        cases = (("secret", talk_redact.redact),
                 ("answer", lambda text: talk_redact.RedactResult(text, True, ("key",))),
                 ("answer", lambda text: talk_redact.Refusal("bad_text")),
                 ("answer", lambda text: 1 / 0))
        for name, redact in cases:
            with self.subTest(name=name), \
                    mock.patch.object(tts, "normalize", wraps=tts_norm.normalize) as spy:
                engine = Engine()
                self.speak(self.make(engine, redact=redact), self.ids[name])
                spy.assert_not_called()
                self.assertEqual(engine.calls, [tts.SECRET_TEXT])
        with mock.patch.object(tts, "normalize", wraps=tts_norm.normalize) as spy:
            self.speak(self.make(Engine()), self.ids["answer"])
            spy.assert_called_once()

    def test_number_expanded_past_300_is_split_not_truncated(self):
        text = "Kod " + "7" * 80 + " bitti"
        self.assertLess(len(text), tts.CHUNK_CHARS)
        spoken = tts_norm.normalize(prepare_speech({"text": text}).spoken)
        self.assertGreater(len(spoken), tts.CHUNK_CHARS)
        engine = Engine()
        started = self.speak(self.make(engine), self.add(text))
        self.assertGreater(started.chunks, 1)
        self.assertTrue(all(0 < len(c) <= tts.CHUNK_CHARS for c in engine.calls))
        self.assertEqual("".join(engine.calls).replace(" ", ""), spoken.replace(" ", ""))
        self.assertEqual(" ".join(engine.calls).split().count("yedi"), 80)

    def test_hostile_text_through_the_normalizer_never_raises(self):
        def check(value):
            engine = Engine()
            entries = [{"id": 1, "who": "jarvis", "kind": "text", "text": value}]
            sp = tts.Speaker(engine, lambda: entries,
                             lambda text: talk_redact.RedactResult(text, False, ()), clock=self.clock)
            self.addCleanup(sp.close)
            got = sp.start("predator", 1)
            self.assertIsInstance(got, (tts.Started, tts.Refusal))
            if isinstance(got, tts.Started):
                self.assertEqual(sp.state("predator", got.job_id, wait=5).status, "done")
                self.assertTrue(all(0 < len(c) <= tts.CHUNK_CHARS for c in engine.calls))
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS, check)

    def test_two_devices_race_on_the_fallback_counter(self):
        sp = self.make(Engine())
        entry_id = self.add("Dr. Ayşe geldi.")
        barrier, got = threading.Barrier(2), {}

        def ask(device):
            barrier.wait(5)
            got[device] = sp.start(device, entry_id)
        with mock.patch.object(tts, "normalize", lambda text: tts_norm.Refused("bad_text")):
            threads = [threading.Thread(target=ask, args=(d,)) for d in ("predator", "nitro")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
        self.assertEqual(sp.norm_fallbacks, 2)
        self.assertNotEqual(got["predator"].job_id, got["nitro"].job_id)
        for device in ("predator", "nitro"):
            self.assertEqual(sp.state(device, got[device].job_id, wait=5).status, "done")

    def test_exactly_one_new_import(self):
        tree = ast.parse(Path(tts.__file__).read_text(encoding="utf-8"))
        names = {(n.module, a.name) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                 for a in n.names}
        names |= {(a.name, None) for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertEqual(names, {
            ("math", None), ("re", None), ("secrets", None), ("threading", None), ("time", None),
            ("collections.abc", "Mapping"), ("dataclasses", "dataclass"),
            ("jarvis.talk_say", "prepare_speech"), ("jarvis.talk_speech", "TextToSpeech"),
            ("jarvis.talk_tts_norm", "normalize")})


if __name__ == "__main__":
    unittest.main()

class SpeechJobTest(unittest.TestCase):
    """JOBSRC2: each Speaker job is one "speech" record, ended when it finishes or is replaced."""

    class Jobs:
        def __init__(self):
            self.begun, self.ended, self.n = [], [], 0

        def begin(self, kind, text, *, stoppable, parent=None, handle=None):
            self.n += 1
            self.begun.append((kind, text, stoppable, parent, handle))
            return "j%d" % self.n

        def end(self, job_id, ok):
            self.ended.append((job_id, ok))

    def speaker(self, jobs, gate=None):
        import threading as th

        class Engine:
            def speak(self, text):
                if gate is not None:
                    gate.wait(10)
                return b"ses"
        read = lambda: [{"id": 1, "who": "jarvis", "kind": "text", "text": "Merhaba dünya."}]  # noqa: E731
        redact = lambda text: type("R", (), {"flagged": False})()  # noqa: E731
        sp = tts.Speaker(Engine(), read, redact, jobs=jobs)
        self.assertIsInstance(sp, tts.Speaker)
        self.addCleanup(lambda: (gate.set() if gate else None, sp.close(5)))
        return sp, th

    def test_finish_ends_done(self):
        jobs = self.Jobs()
        sp, _ = self.speaker(jobs)
        got = sp.start("dev1", 1)
        sp._jobs[got.job_id].thread.join(10)
        self.assertEqual(jobs.begun, [("speech", "Sesli okuma", True, None, "dev1")])
        self.assertEqual(jobs.ended, [("j1", True)])

    def test_replaced_job_ends_done(self):
        jobs = self.Jobs()
        gate = __import__("threading").Event()
        sp, _ = self.speaker(jobs, gate)
        sp.start("dev1", 1)
        sp.start("dev1", 1)
        self.assertEqual(jobs.ended, [("j1", True)])  # told before the second start returns

    def test_stop_through_sources_is_stopped(self):
        import tempfile
        from pathlib import Path
        from jarvis import job_sources
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sources = job_sources.make(Path(tmp.name), clock=iter(range(1000, 10**6)).__next__)
        gate = __import__("threading").Event()
        sp, _ = self.speaker(sources, gate)
        sources.register("speech", job_sources.speech_stopper(sp, sources))
        sp.start("dev1", 1)
        (rec,) = sources.jobs()
        self.assertEqual((rec.kind, rec.title, rec.parent), ("speech", "Sesli okuma", None))
        sources.stop(rec.id)
        self.assertEqual(sources.jobs()[0].state, "stopped")

    def test_bad_jobs_refused(self):
        for bad in (object(), 1, "x"):
            self.assertEqual(tts.Speaker(None, lambda: [], lambda t: None, jobs=bad), tts.Refusal("bad_config"))


class UnstartedThreadTests(Base):  # SPEAKPOL1 F5, negative 3
    def test_a_thread_that_never_started_is_never_joined(self):
        class NoStart(threading.Thread):  # a real Thread: join() before start() raises RuntimeError
            def start(self):
                raise RuntimeError("cannot start")
        sp = self.make(Engine())
        with mock.patch.object(tts.threading, "Thread", NoStart):
            self.assertEqual(sp.start("predator", self.ids["answer"]), tts.Refusal("engine_error"))
        self.assertEqual([job.status for job in sp._jobs.values()], ["engine_error"])
        self.assertIsInstance(sp.speak_stop("predator"), tts.Stopped)
        self.clock.now += tts.TTL_SECONDS + 1  # _prune walks the unstarted job
        started, _state = self.run_job(sp, "nitro", "answer")
        self.assertIsInstance(started, tts.Started)
        self.assertIsNone(sp.close())  # the unstarted thread is never joined
        self.assertIsNone(sp.close())
