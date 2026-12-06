"""JOBSRC1: real job sources and stoppers (temp dirs and fakes only)."""

import pathlib
import tempfile
import threading
import time
import unittest

from jarvis import job_registry as jr
from jarvis import job_sources as src
from jarvis import job_stop as js
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        self.now += 1.0
        return self.now


class Speaker:
    """Fake talk_tts.Speaker: speak_stop(device) -> an ok answer; counts calls."""

    def __init__(self, answer=None, delay=0.0, boom=False):
        self.calls, self.answer, self.delay, self.boom = [], answer, delay, boom

    def speak_stop(self, device):
        self.calls.append(device)
        if self.boom:
            raise RuntimeError("boom")
        if self.delay:
            time.sleep(self.delay)  # keeps the first stop in flight so the second one joins it
        return self.answer if self.answer is not None else type("Stopped", (), {"ok": True})()


class Runner:
    def __init__(self):
        self.cancelled = threading.Event()

    def cancel(self):
        self.cancelled.set()
        return True


class Port:
    """Fake brain port: ask blocks until the runner is cancelled, then answers a non-Reply."""

    def __init__(self):
        self._runner, self.asked = Runner(), threading.Event()

    def ask(self, text):
        self.asked.set()
        self._runner.cancelled.wait(10)
        return "cancelled"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.sources = src.make(self.dir, clock=Clock())
        self.assertIsInstance(self.sources, src.Sources)

    def record(self, job_id):
        return next(j for j in self.sources.jobs() if j.id == job_id)


class TitleTest(unittest.TestCase):
    def test_hostile_titles_pass_the_registry_rule(self):
        def check(value):
            got = src.title(value)
            self.assertTrue(jr._title_ok(got), got)
            self.assertIsInstance(jr.make_job("a", "speech", got, "running", None, True, 1, None), jr.Job)
        each(self, HOSTILE_TEXT + HOSTILE_JSON, check)
        not_text = tuple(v for v in HOSTILE_NUMBERS if type(v) is not str) + (None, b"x", ["x"])
        each(self, not_text, lambda v: self.assertEqual(src.title(v), "job"))

    def test_cut_with_ellipsis_and_default(self):
        got = src.title("x" * 500)
        self.assertEqual((len(got), got[-1]), (jr.TITLE_CAP, src.ELLIPSIS))
        self.assertEqual(src.title("x" * jr.TITLE_CAP), "x" * jr.TITLE_CAP)
        self.assertEqual(src.title("​͏\x00 ᠋", "speech"), "speech")
        self.assertEqual(src.title("a\nb‮c"), "a b c")


class AcceptanceTest(Base):
    def test_every_kind_records_start_end_and_has_a_stopper(self):
        src.BrainTurns(Port(), self.sources)
        self.sources.register("speech", src.speech_stopper(Speaker(), self.sources))
        for kind in ("brain_turn", "speech", "dictation", "phone_media", "send_to_phone"):
            with self.subTest(kind=kind):
                job_id = self.sources.begin(kind, f"{kind} text", stoppable=True, handle="dev1")
                self.assertEqual(self.record(job_id).state, "running")
                self.assertEqual(self.record(job_id).title, f"{kind} text")
                self.assertIsNone(self.sources.end(job_id, True))
                job = self.record(job_id)
                self.assertEqual(job.state, "done")
                self.assertGreaterEqual(job.ended, job.started)
                self.assertIn(kind, self.sources._engine._stoppers)

    def test_kind_without_cancel_path_is_not_stoppable(self):
        for kind in src.NO_CANCEL_KINDS:
            job_id = self.sources.begin(kind, "t", stoppable=False)
            got = self.sources.stop(job_id)
            self.assertEqual((got.state, got.reason), ("stop_failed", "not_stoppable"))
            self.assertEqual(self.record(job_id).state, "stop_failed")
        turns = src.BrainTurns(object(), self.sources)  # a port without a runner cancel
        self.assertFalse(turns._stoppable)

    def test_send_to_phone_after_sending_is_already_sent(self):
        seen = []

        def send(text):
            seen.append(self.sources.stop(self.sources.jobs()[-1].id))
            return "sent"
        self.assertEqual(self.sources.send_to_phone("hello", send), "sent")
        self.assertEqual((seen[0].state, seen[0].reason), ("stop_failed", "already_sent"))
        self.assertEqual([o.reason for o in seen[0].items], ["already_sent"])
        self.assertEqual(self.sources.jobs()[-1].state, "done")

    def test_send_to_phone_stopped_before_sending_never_sends(self):
        job_id = self.sources.begin("send_to_phone", "hello", stoppable=True)
        self.assertEqual(self.sources.stop(job_id).state, "stopped")
        self.assertEqual(self.sources.sending(job_id), src.Refused("stopped"))
        self.assertEqual(self.record(job_id).state, "stopped")

    def test_stopped_brain_turn_ends_stopped(self):
        port = Port()
        turns = src.BrainTurns(port, self.sources)
        out = []
        t = threading.Thread(target=lambda: out.append(turns.ask("why?")))
        t.start()
        self.assertTrue(port.asked.wait(10))
        job_id = self.sources.jobs()[-1].id
        got = self.sources.stop(job_id)
        t.join(10)
        self.assertEqual(got.state, "stopped")
        self.assertEqual(out, ["cancelled"])
        self.assertEqual(self.record(job_id).state, "stopped")


class NegativeTest(Base):
    def test_new_brain_turn_under_stopped_root_refused(self):
        root = self.sources.begin("send_to_phone", "root", stoppable=True)
        self.assertEqual(self.sources.stop(root).state, "stopped")
        got = self.sources.begin("brain_turn", "child", stoppable=True, parent=root)
        self.assertEqual(got, src.Refused("stopped_root"))
        self.sources.end(root, False)
        self.assertEqual(self.sources.begin("brain_turn", "child", stoppable=True, parent=root),
                         src.Refused("stopped_root"))

    def test_raising_stopper_is_stop_failed_and_service_stays_up(self):
        self.sources.register("speech", src.speech_stopper(Speaker(boom=True), self.sources))
        job_id = self.sources.begin("speech", "say", stoppable=True, handle="dev1")
        got = self.sources.stop(job_id)
        self.assertEqual((got.state, got.reason), ("stop_failed", "stopper_error"))
        self.assertIsInstance(self.sources.begin("speech", "again", stoppable=True), str)
        self.assertIsNone(self.sources.end(job_id, True))

    def test_hostile_stopper_answers_are_stop_failed(self):
        def check(value):
            self.sources.register("speech", lambda job: value)
            got = self.sources.stop(self.sources.begin("speech", "s", stoppable=True))
            self.assertEqual(got.state, "stop_failed")
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS + (None, {}, b"stopped"), check)

    def test_broken_clock_and_bad_input_refuse(self):
        def boom():
            raise OverflowError
        for clock in (boom, lambda: float("nan"), lambda: -1.0, lambda: "1"):
            sources = src.make(self.dir, clock=clock)
            self.assertEqual(sources.begin("speech", "s", stoppable=True), src.Refused("clock_error"))
        each(self, HOSTILE_NUMBERS + HOSTILE_TEXT, lambda v: self.assertIsInstance(self.sources.stop(v), src.Refused))
        self.assertEqual(self.sources.end("nope", True), src.Refused("unknown job"))
        self.assertEqual(self.sources.begin("nope", "s", stoppable=True), src.Refused("unknown kind"))
        self.assertIsInstance(src.make(self.dir, limit=0), src.Refused)

    def test_brain_port_raising_is_a_failed_turn(self):
        class Bad:
            def ask(self, text):
                raise RuntimeError("x")
        turns = src.BrainTurns(Bad(), self.sources)
        self.assertEqual(turns.ask("q"), src.Refused("brain_error"))
        self.assertEqual(self.sources.jobs()[-1].state, "failed")

    def test_two_windows_stop_the_same_root_200_times(self):
        speaker = Speaker(delay=0.005)
        self.sources.register("speech", src.speech_stopper(speaker, self.sources))
        raced = 0
        for rep in range(200):
            with self.subTest(rep=rep):
                speaker.calls.clear()
                job_id = self.sources.begin("speech", f"s{rep}", stoppable=True, handle="dev1")
                barrier, results = threading.Barrier(2), [None, None]

                def run(i):
                    barrier.wait(10)
                    results[i] = self.sources.stop(job_id)
                threads = [threading.Thread(target=run, args=(i,)) for i in (0, 1)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(10)
                self.assertEqual([r.state for r in results], ["stopped", "stopped"])
                self.assertEqual(speaker.calls, ["dev1"])
                self.assertEqual(self.record(job_id).state, "stopped")
                raced += results[0] is results[1]
        self.assertGreaterEqual(raced, 100)
        marks = (self.dir / jr.STOPS_FILE).read_text("ascii").splitlines()
        self.assertEqual(len(marks), 200)


class StaticTest(unittest.TestCase):
    def test_imports_and_wiring(self):
        text = (ROOT / "jarvis" / "job_sources.py").read_text("utf-8")
        for name in ("telegram_" + "client", "brain_" + "fs", "talk_" + "card", "project_folders", "def heartbeat"):
            self.assertNotIn(name, text)
        host = (ROOT / "jarvis" / "face" / "service_host.py").read_text("utf-8")
        self.assertEqual(host.count("job_sources.BrainTurns("), 1)
        self.assertEqual(host.count("job_sources.make("), 1)


if __name__ == "__main__":
    unittest.main()
