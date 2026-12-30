"""Offline transcription queue tests using only synthetic PCM and fake engines."""

import ast
import struct
import threading
import time
import unittest
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jarvis import talk_stt as stt
from jarvis.talk_glossary import Glossary, GlossaryRow
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT


def wav(frames=4800, rate=16000, channels=1, bits=16, encoding=1, claim=None, mark=0):
    stride = channels * bits // 8
    pcm = bytes([mark]) * (frames * stride)
    size = len(pcm) if claim is None else claim
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + size, b"WAVE", b"fmt ", 16,
        encoding, channels, rate, rate * stride, stride, bits, b"data", size,
    ) + pcm


def extensible(channels=1, frames=4800):
    pcm = bytes(frames * 2)
    fmt = struct.pack("<HHIIHHHHI", 0xFFFE, channels, 16000, 32000, 2, 16, 22, 16, 0)
    body = (b"WAVE" + b"fmt " + struct.pack("<I", 40) + fmt + stt._EXTENSIBLE_PCM
            + b"data" + struct.pack("<I", len(pcm)) + pcm)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def channels_field_only(value):
    raw = bytearray(wav())
    raw[22:24] = struct.pack("<H", value)  # mono byte rate/block align kept
    return bytes(raw)


def identity(text):
    return text, []


class TranscriberTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=Path(__file__).resolve().parent / "fixtures")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.spool = self.root / "talk" / "stt"
        self.now = 1234

    def start(self, engine=lambda path: "draft", corrector=identity, limits=stt.Limits()):
        transcriber = stt.Transcriber(engine, corrector, lambda: self.now, self.spool, limits)
        self.assertIsInstance(transcriber, stt.Transcriber)
        self.addCleanup(transcriber.close)
        return transcriber

    def refused(self, response, reason):
        self.assertIsInstance(response, stt.Refusal)
        self.assertEqual(response.reason, reason)

    def terminal(self, transcriber, job):
        self.assertRegex(job, r"^[0-9a-f]{32}$")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = transcriber.result(job)
            if result.status != "pending":
                return result
            time.sleep(0.005)
        self.fail("worker did not publish a terminal result")

    def assert_no_audio(self):
        self.assertEqual(list(self.spool.glob("*.wav")) + list(self.spool.glob("*.part")), [])

    def test_wav_matrix_and_size_cap(self):
        engine = self.start(limits=stt.Limits(max_wav_bytes=10000))
        for label, (value, reason) in {
            "rate": (wav(rate=44100), "invalid_wav"), "8-bit": (wav(bits=8), "invalid_wav"),
            "float": (wav(encoding=3), "invalid_wav"), "header": (wav()[:40], "invalid_wav"),
            "truncated": (wav()[:-2], "invalid_wav"), "empty_pcm": (wav(frames=0), "wav_duration"),
            "huge_claim": (wav(claim=10**9), "invalid_wav"),
            "too_short": (wav(frames=4799), "wav_duration"),
            "over_cap": (wav(frames=5000), "wav_too_large"),
            "not_bytes": (bytearray(wav()), "not_bytes"), "empty_bytes": (b"", "invalid_wav"),
            "null": (None, "not_bytes"),
        }.items():
            with self.subTest(label=label), patch.object(stt, "_write_audio") as write:
                self.refused(engine.submit(value), reason)
                write.assert_not_called()
        self.assertEqual(self.terminal(engine, engine.submit(wav())).status, "done")
        self.assert_no_audio()

    def test_wav_channels_and_max_duration_under_default_cap(self):
        engine = self.start()
        self.assertEqual(stt._MAX_FRAMES, 30 * 60 * 16000)
        # 2400 stereo frames = 4800 samples, so only the mono check can refuse it
        stereo = {
            "stereo": wav(channels=2), "stereo_min": wav(frames=2400, channels=2),
            "channels_field": channels_field_only(2), "extensible_stereo": extensible(2),
        }
        for label, value in stereo.items():
            with self.subTest(label=label), patch.object(stt, "_write_audio") as write:
                self.refused(engine.submit(value), "invalid_wav")
                write.assert_not_called()
        self.assertEqual(self.terminal(engine, engine.submit(extensible())).status, "done")
        with patch.object(stt, "_MAX_FRAMES", 4800):
            with patch.object(stt, "_write_audio") as write:
                self.refused(engine.submit(wav(frames=4801)), "wav_duration")
                write.assert_not_called()
            self.assertEqual(self.terminal(engine, engine.submit(wav(frames=4800))).status, "done")
        self.assert_no_audio()

    def test_start_refuses_unsafe_spool_paths(self):
        stem = str(self.spool)
        outside = self.root / "other" / "stt"
        parts = (*HOSTILE_PATH_PARTS[:14], "NUL .tmp", "COM\u00b9", "..")
        candidates = [outside, r"\\host\share\talk\stt", r"\\?\C:\talk\stt"]
        candidates.extend(stem + "/" + part for part in parts)
        for index, candidate in enumerate(candidates):
            with self.subTest(index=index):
                self.refused(stt.Transcriber(None, identity, lambda: 0, candidate, stt.Limits()),
                             "invalid_spool")
        self.assertFalse(self.spool.exists())
        self.assertFalse(outside.exists())

    def test_start_clears_owned_orphans_and_refuses_live_owner(self):
        self.spool.mkdir(parents=True)
        for filename in ("a" * 32 + ".wav", "b" * 32 + ".part", "keep.txt"):
            (self.spool / filename).write_bytes(b"")
        engine = self.start()
        self.assert_no_audio()
        self.assertTrue((self.spool / "keep.txt").is_file())
        self.refused(stt.Transcriber(None, identity, lambda: 0, self.spool, stt.Limits()),
                     "spool_busy")
        engine.close()
        self.start()

    def test_start_tracks_denied_orphan_and_next_start_retries(self):
        self.spool.mkdir(parents=True)
        orphan = self.spool / ("a" * 32 + ".part")
        orphan.write_bytes(b"")
        with patch.object(Path, "unlink", side_effect=PermissionError):
            engine = self.start()
            self.refused(engine.submit(wav()), "cleanup_pending")
            self.refused(engine.close(), "cleanup_failed")
        self.start()
        self.assert_no_audio()

    def test_corrects_cleans_caps_and_never_exposes_draft_in_repr(self):
        corrected = Glossary((GlossaryRow("Predator", ("preditor",)),)).correct
        hostile = "".join(text for text in HOSTILE_TEXT[:29])
        raw = "preditor\r\n" + hostile + "x" * 33000
        engine = self.start(lambda path: raw, corrected)
        result = self.terminal(engine, engine.submit(wav()))
        self.assertEqual(result.status, "done")
        self.assertTrue(result.corrected)
        self.assertTrue(result.truncated)
        self.assertEqual(len(result.text), 32000)
        self.assertTrue(result.text.startswith("Predator\n"))
        self.assertTrue(all(ch == "\n" or not unicodedata.category(ch).startswith("C")
                            for ch in result.text))
        self.assertNotIn("Predator", repr(result))
        self.assert_no_audio()

    def test_bad_corrector_falls_back_and_empty_text_fails(self):
        def broken(text):
            raise ValueError(text)

        replies = iter(["a\x00b", "\u202e\n", "  "])
        engine = self.start(lambda path: next(replies), broken)
        result = self.terminal(engine, engine.submit(wav()))
        self.assertEqual((result.status, result.text, result.corrected), ("done", "ab", False))
        for _ in range(2):
            self.assertEqual(self.terminal(engine, engine.submit(wav())).reason, "empty")
        self.assertEqual(engine.counters["corrector_failed"], 1)
        self.assert_no_audio()

    def test_failure_matrix_and_recovery(self):
        replies = iter([RuntimeError("private"), 5, "x" * 10_000_000, "ok"])

        def fake(path):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        engine = self.start(fake)
        for expected in ("engine_error", "not_text", "text_too_large", None):
            with self.subTest(reason=expected):
                result = self.terminal(engine, engine.submit(wav()))
                self.assertEqual((result.status, result.reason),
                                 ("failed" if expected else "done", expected))
                self.assert_no_audio()

    def test_timeouts_allow_recovery_then_trip_engine_stuck(self):
        entered = threading.Semaphore(0)
        release = threading.Event()
        counter = iter([True, False, True])

        def fake(path):
            if next(counter):
                entered.release()
                release.wait(5)
            return "ok"

        engine = self.start(fake)
        try:
            with patch.object(stt, "_engine_timeout", return_value=0.25):
                first = engine.submit(wav())
                self.assertTrue(entered.acquire(timeout=5))
                self.assertEqual(self.terminal(engine, first).reason, "timeout")
            self.assert_no_audio()
            self.assertEqual(self.terminal(engine, engine.submit(wav())).status, "done")
            with patch.object(stt, "_engine_timeout", return_value=0.25):
                third = engine.submit(wav())
                self.assertTrue(entered.acquire(timeout=5))
                self.assertEqual(self.terminal(engine, third).reason, "timeout")
            self.refused(engine.submit(wav()), "engine_stuck")
            self.assertEqual(engine.counters["abandoned"], 2)
            self.assert_no_audio()
        finally:
            release.set()

    def test_timeout_tracks_denied_wav_and_helper_retries(self):
        release = threading.Event()
        entered = threading.Event()
        removed = threading.Event()
        unlink = Path.unlink

        def fake(path):
            entered.set()
            release.wait(5)
            return "ok"

        def unlink_after_release(path, **kwargs):
            if not release.is_set():
                raise PermissionError
            unlink(path, **kwargs)
            removed.set()

        engine = self.start(fake)
        with patch.object(Path, "unlink", unlink_after_release):
            try:
                with patch.object(stt, "_engine_timeout", return_value=0.25):
                    job = engine.submit(wav())
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(self.terminal(engine, job).reason, "timeout")
                self.assertTrue((self.spool / f"{job}.wav").is_file())
                self.refused(engine.submit(wav()), "cleanup_pending")
                self.assertEqual(engine.counters["accepted"], 1)
            finally:
                release.set()
            self.assertTrue(removed.wait(5))
        self.assert_no_audio()
        self.assertEqual(self.terminal(engine, engine.submit(wav())).status, "done")

    def test_close_retries_denied_wav_after_timeout(self):
        release = threading.Event()
        entered = threading.Event()
        unlink = Path.unlink
        denied = threading.Event()
        denied.set()

        def fake(path):
            entered.set()
            release.wait(5)
            return "late"

        def unlink_if_allowed(path, **kwargs):
            if denied.is_set():
                raise PermissionError
            unlink(path, **kwargs)

        engine = self.start(fake)
        try:
            with patch.object(Path, "unlink", unlink_if_allowed):
                with patch.object(stt, "_engine_timeout", return_value=0.25):
                    job = engine.submit(wav())
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(self.terminal(engine, job).reason, "timeout")
                self.refused(engine.close(), "cleanup_failed")
                denied.clear()
                self.assertIsNone(engine.close())
                self.assert_no_audio()
                self.assertEqual(engine.result(job).status, "unknown")
                self.start()
        finally:
            release.set()

    def test_atomic_write_and_concurrent_fifo_with_four_waiting(self):
        release = threading.Event()
        entered = threading.Event()
        write_order = []
        run_order = []
        write = stt._write_audio

        def record_write(path, audio):
            write(path, audio)
            write_order.append(path.stem)

        def fake(path):
            try:
                self.assertEqual(path.read_bytes(), wav())
                self.assertFalse(path.with_suffix(".part").exists())
                run_order.append(path.stem)
                entered.set()
                release.wait(5)
                return "ok"
            except Exception:
                entered.set()
                raise

        engine = self.start(fake)
        with patch.object(stt, "_write_audio", side_effect=record_write):
            first = engine.submit(wav())
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(engine.result(first).status, "pending")
                with ThreadPoolExecutor(max_workers=8) as pool:
                    replies = list(pool.map(engine.submit, [wav()] * 8))
                queued = [reply for reply in replies if type(reply) is str]
                busy = [reply for reply in replies if type(reply) is not str]
                self.assertEqual(len(queued), 2)  # STTQUEUE1: two waiting per source (was one shared cap of 4)
                self.assertEqual(busy, [stt.Refusal("busy")] * 6)
            finally:
                release.set()
            for job in (first, *queued):
                self.assertEqual(self.terminal(engine, job).status, "done")
        self.assertEqual(run_order, write_order)
        self.assert_no_audio()

    def test_close_removes_active_and_waiting_audio(self):
        entered = threading.Event()
        release = threading.Event()

        def fake(path):
            entered.set()
            release.wait(5)
            return "late"

        engine = self.start(fake)
        try:
            first = engine.submit(wav())
            self.assertTrue(entered.wait(5))
            second = engine.submit(wav())
            engine.close()
            self.assert_no_audio()
            self.assertEqual(engine.result(first).status, "unknown")
            self.assertEqual(engine.result(second).status, "unknown")
            self.refused(engine.submit(wav()), "closed")
        finally:
            release.set()

    def test_expiry_capacity_forget_and_unknown_ids(self):
        engine = self.start()
        jobs = []
        for _ in range(9):
            jobs.append(engine.submit(wav()))
            self.assertEqual(self.terminal(engine, jobs[-1]).status, "done")
        self.assertEqual(engine.result(jobs[0]).status, "unknown")
        self.assertEqual(engine.forget(jobs[1]).status, "forgotten")
        self.assertEqual(engine.result(jobs[1]).status, "unknown")
        self.now += 599
        self.assertEqual(engine.result(jobs[-1]).status, "done")
        self.now += 1
        self.assertEqual(engine.result(jobs[-1]).status, "unknown")
        for value in ("f" * 32, "A" * 32, "malformed", [], None, 10):
            self.assertEqual(engine.result(value).status, "unknown")
            self.assertEqual(engine.forget(value).status, "unknown")

    def test_no_engine_refuses_even_malformed_submits(self):
        engine = self.start(None)
        for value in (wav(), None):
            self.refused(engine.submit(value), "no_engine")
        self.assert_no_audio()

    def test_timeout_formula_and_offline_imports(self):
        self.assertEqual(stt._engine_timeout(0.3), 130)
        self.assertEqual(stt._engine_timeout(45), 130)
        self.assertEqual(stt._engine_timeout(1800), 3600)
        module = ast.parse(Path(stt.__file__).read_text(encoding="utf-8"))
        imports = set()
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                imports.update(item.name.split(".")[0] for item in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add(node.module.split(".")[0])
        self.assertLessEqual(imports, {
            "__future__", "collections", "collections.abc", "dataclasses", "jarvis",
            "math", "os", "pathlib", "re", "secrets", "stat", "struct", "threading",
            "time", "typing", "unicodedata",
        })


class EngineTimeoutFloorTests(unittest.TestCase):  # DICTREASON1: a cold model load (worker: 120 s) is waited for
    def test_floor_is_130_seconds(self):
        for seconds, want in ((0, 130), (0.3, 130), (65, 130), (65.5, 131), (1800, 3600)):
            with self.subTest(seconds=seconds):
                self.assertEqual(stt._engine_timeout(seconds), want)
        self.assertGreater(stt._engine_timeout(0), 120)


class ForgetQueuedTests(unittest.TestCase):
    """PK5TGIN1: a voice message given up while it waits frees its place at once."""

    setUp, start = TranscriberTests.setUp, TranscriberTests.start
    refused, terminal = TranscriberTests.refused, TranscriberTests.terminal
    assert_no_audio = TranscriberTests.assert_no_audio

    def held(self):
        """A transcriber whose engine holds the first job; (transcriber, running id, files the engine saw)."""
        begun, self.go, seen = threading.Event(), threading.Event(), []
        self.addCleanup(self.go.set)

        def engine(path):
            seen.append(Path(path).stem)
            begun.set()
            self.go.wait(30)
            return "draft"
        one = self.start(engine)
        running = one.submit(wav(), source="phone")
        self.assertTrue(begun.wait(30))
        return one, running, seen

    def test_running_job_keeps_its_place_and_is_forgotten_as_before(self):
        one, running, seen = self.held()
        self.assertEqual(one.forget(running).status, "forgotten")
        self.assertEqual(one.result(running).status, "unknown")
        self.assertEqual(one.forget(running).status, "unknown")
        self.assertEqual(seen, [running])
        self.assertEqual([p.stem for p in self.spool.glob("*.wav")], [running])  # the engine still reads it

    def test_timed_out_voice_frees_its_place(self):
        one, running, seen = self.held()
        first, second = one.submit(wav(mark=1), source="phone"), one.submit(wav(mark=2), source="phone")
        self.refused(one.submit(wav(mark=3), source="phone"), "busy")
        self.assertEqual(one.forget(second).status, "forgotten")
        self.assertEqual(one.forget(second).status, "unknown")
        self.assertEqual(one.result(second).status, "unknown")
        self.assertEqual({p.stem for p in self.spool.glob("*.wav")}, {running, first})  # its audio is gone
        third = one.submit(wav(mark=3), source="phone")
        self.assertRegex(third, r"^[0-9a-f]{32}$")
        self.go.set()
        for job in (running, first, third):
            self.assertEqual(self.terminal(one, job).status, "done")
        self.assertEqual(seen, [running, first, third])  # the given up one never ran

    def test_forget_against_the_engine_taking_the_job(self):
        for _ in range(20):
            ran = []
            one = self.start(lambda path: ran.append(Path(path).stem) or "draft")
            gate = threading.Barrier(2)
            with ThreadPoolExecutor(2) as pool:
                def give():
                    gate.wait(30)
                    return one.submit(wav(), source="phone")

                def drop():
                    gate.wait(30)
                    return one.forget(job)
                job = one.submit(wav(mark=1), source="phone")
                other, gone = pool.submit(give), pool.submit(drop)
                self.assertEqual(gone.result(30).status, "forgotten")  # whoever wins, it is forgotten once
                self.assertEqual(self.terminal(one, other.result(30)).status, "done")
            self.assertEqual(one.result(job).status, "unknown")
            self.assertLessEqual(ran.count(job), 1)
            one.close()
        self.assert_no_audio()
