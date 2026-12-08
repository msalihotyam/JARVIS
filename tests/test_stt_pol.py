"""STTPOL1: the helper's finish stamp decides timeout; close() retries leftovers."""

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from jarvis import talk_stt as stt
from tests.adversarial import HOSTILE_TEXT
from tests.test_talk_stt import identity, wav

RAW = "ok " + "".join(HOSTILE_TEXT[:5])


class _Base(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=Path(__file__).resolve().parent / "fixtures")
        self.addCleanup(scratch.cleanup)
        self.spool = Path(scratch.name) / "talk" / "stt"

    def start(self, engine=lambda path: RAW):
        transcriber = stt.Transcriber(engine, identity, lambda: 1234, self.spool, stt.Limits())
        self.assertIsInstance(transcriber, stt.Transcriber)
        self.addCleanup(transcriber.close)
        return transcriber

    def terminal(self, transcriber, job):
        self.assertRegex(job, r"^[0-9a-f]{32}$")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = transcriber.result(job)
            if result.status != "pending":
                return result
            time.sleep(0.005)
        self.fail("worker did not publish a terminal result")

    def audio(self):
        return list(self.spool.glob("*.wav")) + list(self.spool.glob("*.part"))


class FinishStampTests(_Base):
    """A third party holds the condition across the deadline (CK10 race)."""

    def run_held(self, stamp_at):
        now = [0.0]  # injected monotonic clock; deadline = 0 + 10
        entered, go, calls = threading.Event(), threading.Event(), []
        real_call = stt._Call

        def make_call():
            calls.append(real_call())
            return calls[-1]

        def fake(path):
            entered.set()
            go.wait(5)
            now[0] = stamp_at
            return RAW

        with patch.object(stt, "time", SimpleNamespace(monotonic=lambda: now[0])), \
                patch.object(stt, "_Call", make_call), \
                patch.object(stt, "_engine_timeout", return_value=10):
            engine = self.start(fake)
            job = engine.submit(wav())
            self.assertTrue(entered.wait(5))
            with engine._condition:
                go.set()
                # the helper publishes its stamp without the lock we hold
                self.assertTrue(calls[0].done.wait(5))
                now[0] = 20
                engine._condition.notify_all()
            return engine, self.terminal(engine, job)

    def test_engine_finished_before_deadline_returns_text_despite_lock_hold(self):
        engine, result = self.run_held(stamp_at=5)
        self.assertEqual((result.status, result.text), ("done", stt._clean(RAW)))
        self.assertEqual(engine.counters["abandoned"], 0)
        self.assertEqual(self.audio(), [])

    def test_waiter_checking_between_stamp_and_publish_returns_text(self):
        now, holder = [0.0], []

        class LateEvent(threading.Event):
            def set(inner):
                now[0] = 20  # the deadline passes between stamp and publish
                condition = holder[0]._condition
                if condition.acquire(timeout=0.5):  # else the waiter is already past its wait
                    condition.notify_all()
                    condition.release()
                time.sleep(0.2)
                super().set()

        def fake(path):
            now[0] = 5
            return RAW

        real_call = stt._Call
        with patch.object(stt, "time", SimpleNamespace(monotonic=lambda: now[0])), \
                patch.object(stt, "_Call", lambda: real_call(done=LateEvent())), \
                patch.object(stt, "_engine_timeout", return_value=10):
            engine = self.start(fake)
            holder.append(engine)
            result = self.terminal(engine, engine.submit(wav()))
        self.assertEqual((result.status, result.text), ("done", stt._clean(RAW)))
        self.assertEqual(engine.counters["abandoned"], 0)
        self.assertEqual(self.audio(), [])

    def test_engine_finished_after_deadline_still_times_out(self):
        engine, result = self.run_held(stamp_at=15)
        self.assertEqual((result.status, result.reason), ("failed", "timeout"))
        self.assertEqual(engine.counters["abandoned"], 1)
        self.assertEqual(self.audio(), [])


class CloseRetryTests(_Base):
    def denied_unlink(self):
        denied = threading.Event()
        denied.set()
        unlink = Path.unlink

        def maybe(path, **kwargs):
            if denied.is_set():
                raise PermissionError
            unlink(path, **kwargs)

        return denied, patch.object(Path, "unlink", maybe)

    def orphan(self):
        self.spool.mkdir(parents=True)
        orphan = self.spool / ("a" * 32 + ".part")
        orphan.write_bytes(b"")
        return orphan

    def test_close_retries_startup_orphan_after_guard_released(self):
        orphan = self.orphan()
        denied, unlink = self.denied_unlink()
        with unlink:
            engine = self.start()
            self.assertEqual(engine.close(), stt.Refusal("cleanup_failed"))
            self.assertIsNone(engine._guard)
            self.assertTrue(orphan.is_file())
            self.assertEqual(engine.close(), stt.Refusal("cleanup_failed"))
            denied.clear()
            self.assertIsNone(engine.close())
        self.assertFalse(orphan.exists())

    def test_close_retries_tracked_wav_after_normal_return(self):
        denied, unlink = self.denied_unlink()
        with unlink:
            engine = self.start()
            job = engine.submit(wav())
            result = self.terminal(engine, job)
            self.assertEqual((result.status, result.reason), ("failed", "cleanup_failed"))
            self.assertEqual(engine.close(), stt.Refusal("cleanup_failed"))
            self.assertIsNone(engine._guard)
            self.assertEqual(self.audio(), [self.spool / f"{job}.wav"])
            denied.clear()
            self.assertIsNone(engine.close())
        self.assertEqual(self.audio(), [])

    def test_concurrent_closes_after_release_both_succeed(self):
        orphan = self.orphan()
        denied, unlink = self.denied_unlink()
        with unlink:
            engine = self.start()
            self.assertEqual(engine.close(), stt.Refusal("cleanup_failed"))
            denied.clear()
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = list(pool.map(lambda _: engine.close(), range(2)))
        self.assertEqual(replies, [None, None])
        self.assertFalse(orphan.exists())


if __name__ == "__main__":
    unittest.main()
