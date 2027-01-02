"""JOBSRC1: real job sources and stoppers (temp dirs and fakes only)."""

import ast
import contextlib
import itertools
import json
import os
import pathlib
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from jarvis import clarify, day_summary, dora_screen, job_day
from jarvis import job_registry as jr
from jarvis import job_sources as src
from jarvis import turn_jobs as tj
from jarvis import talk_redact, work_card, work_inbox, work_proc
from jarvis.work_ledger import RunState, StepState, WorkRun, WorkStep, step_key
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


ID1, ID2, ID3 = "a" * 32, "b" * 32, "c" * 32


class Result:
    def __init__(self, status):
        self.status = status


class Queue:
    """Fake talk_stt.Transcriber: submit answers the next id; result answers by id."""

    def __init__(self, ids=(ID1, ID2, ID3)):
        self.ids, self.status, self.calls = list(ids), {}, []

    def submit(self, body):
        return self.ids.pop(0)

    def result(self, blob_id):
        if self.status.get(blob_id) == "boom":
            raise RuntimeError("x")
        return Result(self.status.get(blob_id, "pending"))

    def forget(self, blob_id):
        self.calls.append(("forget", blob_id))

    def close(self):
        self.calls.append(("close",))


class Ok:
    pass


class Client:
    def __init__(self, answer=None, boom=False):
        self.calls, self.answer, self.boom = [], answer, boom

    def call(self, method, body):
        self.calls.append(method)
        if self.boom:
            raise OSError("net")
        return self.answer if self.answer is not None else Ok()


class FastPort:
    """Answers at once; its runner counts cancel() calls."""

    def __init__(self):
        self._runner, self.cancels = self, 0

    def cancel(self):
        self.cancels += 1
        return True

    def ask(self, text):
        return "answer"


class WrapperTest(Base):
    """JOBSRC1FIX: the service-setup wrappers (F1) and the brain stopper bound to its call (F2)."""

    def states(self, kind):
        return [j.state for j in self.sources.jobs() if j.kind == kind]

    def test_stop_after_the_turn_ended_does_not_cancel(self):
        port = FastPort()
        turns = src.BrainTurns(port, self.sources)
        self.assertEqual(turns.ask("q"), "answer")
        job = self.sources.jobs()[-1]
        self.assertEqual(turns._stop(job), src.Refused("not_running"))
        self.assertEqual(port.cancels, 0)
        self.assertEqual(self.record(job.id).state, "failed")  # a non-Reply answer

    def test_second_turn_is_busy_and_its_stop_spares_the_live_one(self):
        port = Port()
        turns = src.BrainTurns(port, self.sources)
        out = []
        t = threading.Thread(target=lambda: out.append(turns.ask("first")))
        t.start()
        self.assertTrue(port.asked.wait(10))
        self.assertEqual(turns.ask("second"), src.Refused("busy"))  # the fake port has no counters()
        self.assertEqual(len(self.sources.jobs()), 1)
        stale = type("J", (), {"id": "other"})()
        self.assertEqual(turns._stop(stale), src.Refused("not_running"))
        self.assertFalse(port._runner.cancelled.is_set())
        self.assertEqual(self.sources.stop(self.sources.jobs()[-1].id).state, "stopped")
        t.join(10)
        self.assertEqual(out, ["cancelled"])

    def test_dictation_upload_is_a_job_until_its_result_is_final(self):
        queue = Queue()
        d = src.Dictations(queue, self.sources, 16)
        self.assertEqual((d.submit(b"1"), d.submit(b"2"), d.submit(b"3")), (ID1, ID2, ID3))
        self.assertEqual(self.states("dictation"), ["running"] * 3)
        self.assertEqual(d.result(ID1).status, "pending")
        queue.status.update({ID1: "done", ID2: "failed"})
        d.result(ID1)
        d.result(ID2)
        d.forget(ID3)
        self.assertEqual(self.states("dictation"), ["done", "failed", "failed"])
        self.assertEqual([j.title for j in self.sources.jobs()], ["dictation"] * 3)  # no transcript text
        d.close()
        self.assertEqual(queue.calls, [("forget", ID3), ("close",)])

    def test_dictation_negative_paths(self):
        refused = src.Dictations(type("Q", (), {"submit": lambda self, b: src.Refused("no_engine")})(),
                                 self.sources, 16)
        self.assertEqual(refused.submit(b"x"), src.Refused("no_engine"))
        self.assertEqual(src.Dictations(Queue(["A" * 32]), self.sources, 16).submit(b"x"), "A" * 32)
        self.assertFalse(self.sources.jobs())  # neither a refusal nor a bad id is a job
        queue = Queue()
        d = src.Dictations(queue, self.sources, 2)
        d.submit(b"1"), d.submit(b"2"), d.submit(b"3")
        self.assertEqual(self.states("dictation"), ["failed", "running", "running"])  # pushed out of view
        queue.status[ID2] = "boom"
        with self.assertRaises(RuntimeError):
            d.result(ID2)
        self.assertEqual(self.states("dictation"), ["failed", "failed", "running"])
        d.result(ID1), d.result(None), d.forget(None)  # untracked ids change nothing
        self.assertEqual(self.states("dictation"), ["failed", "failed", "running"])
        d.close()  # the closed queue never answers again: no job stays running
        self.assertEqual(self.states("dictation"), ["failed", "failed", "failed"])
        self.assertEqual(queue.calls[-1], ("close",))

    def test_str_subclass_source_refused(self):
        class Text(str):
            pass

        calls = []
        inner = type("Q", (), {"submit": lambda self, body, source="pc": calls.append(source) or ID1})()
        d = src.Dictations(inner, self.sources, 16)
        for source in (Text("pc"), Text("phone"), None, b"pc"):
            with self.subTest(source=source):
                self.assertEqual(d.submit(b"x", source), src.Refused("bad argument"))
        self.assertEqual(calls, [])
        self.assertFalse(self.sources.jobs())
        self.assertEqual((d.submit(b"x", "phone"), calls), (ID1, ["phone"]))

    def test_phone_send_is_a_job_titled_by_its_method(self):
        client = Client()
        sends = src.PhoneSends(client, self.sources)
        self.assertIsInstance(sends.call("sendMessage", {"text": "secret"}), Ok)
        self.assertEqual(self.states("send_to_phone"), ["done"])
        self.assertEqual(self.sources.jobs()[-1].title, "Telefona mesaj")
        refused = type("Refused", (), {})()
        self.assertIs(src.PhoneSends(Client(refused), self.sources).call("sendMessage", {}), refused)
        with self.assertRaises(OSError):
            src.PhoneSends(Client(boom=True), self.sources).call("sendPhoto", {})
        self.assertEqual(self.states("send_to_phone"), ["done", "failed", "failed"])

    def test_phone_send_stopped_before_the_call_is_never_sent(self):
        client = Client()
        self.sources.sending = lambda job_id: (self.sources.stop(job_id), src.Refused("stopped"))[1]
        got = src.PhoneSends(client, self.sources).call("sendMessage", {})
        self.assertEqual(got, src.Refused("stopped"))
        self.assertEqual(client.calls, [])
        self.assertEqual(self.states("send_to_phone"), ["stopped"])
        broken = src.make(self.dir, clock=lambda: float("nan"))
        self.assertEqual(src.PhoneSends(client, broken).call("sendMessage", {}), src.Refused("clock_error"))
        self.assertEqual(client.calls, [])


class StaticTest(unittest.TestCase):
    def test_imports_and_wiring(self):
        text = (ROOT / "jarvis" / "job_sources.py").read_text("utf-8")
        for name in ("telegram_" + "client", "brain_" + "fs", "talk_" + "card", "project_folders", "def heartbeat"):
            self.assertNotIn(name, text)
        host = (ROOT / "jarvis" / "face" / "service_host.py").read_text("utf-8")
        self.assertEqual(host.count("job_sources.BrainTurns("), 1)
        self.assertEqual(host.count("job_sources.make("), 1)
        self.assertEqual(host.count("job_sources.Dictations("), 1)
        self.assertEqual(host.count("job_sources.PhoneSends("), 1)


class WaitingYesTest(unittest.TestCase):
    """V2RESTARTKEEP3 4: the record of an approved run that did not start, read back as bytes that anyone may have written."""
    GOOD = {"run": "item-" + "ab" * 8, "plan_hash": "cd" * 32, "size": "small", "until": "1800000000", "told": False}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / "start_waits" / ("ab" * 8)

    def read(self, raw):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_bytes(raw if type(raw) is bytes else json.dumps(raw).encode())
        return src.waiting_yes(self.path)

    def test_neg_bytes_that_are_no_record_are_none(self):
        self.assertIsNone(src.waiting_yes(self.path))  # no file
        good = json.dumps(self.GOOD).encode()
        for name, raw in (("empty", b""), ("text", b"evet"), ("not utf-8", b"\xff\xfe"), ("deep", b"[" * 1000),
                          ("list", b"[]"), ("too long", good + b" " * src.WAIT_CAP)):
            with self.subTest(name):
                self.assertIsNone(self.read(raw))

    def test_neg_a_record_with_a_wrong_field_is_none(self):
        for name, change in (("more", {"ok": 1}), ("told", {"told": 1}), ("until", {"until": "morgen"}), ("until number", {"until": 1800000000}),
                             ("hash", {"plan_hash": "x"}), ("size", {"size": "huge"}), ("run", {"run": "item-../x"}),
                             ("another row", {"run": "item-" + "ef" * 8})):
            with self.subTest(name):
                self.assertIsNone(self.read({**self.GOOD, **change}))
        for key in self.GOOD:
            with self.subTest(missing=key):
                self.assertIsNone(self.read({k: v for k, v in self.GOOD.items() if k != key}))

    def test_neg_a_record_with_a_key_twice_is_none(self):
        good = json.dumps(self.GOOD)
        self.assertEqual(self.GOOD, self.read(good.encode()))
        for key, value in self.GOOD.items():
            with self.subTest(key):
                self.assertIsNone(self.read(f"{good[:-1]}, {json.dumps(key)}: {json.dumps(value)}}}".encode()))

    def test_neg_a_record_that_cannot_be_written_raises_nothing(self):
        self.path.mkdir(parents=True)
        src.keep_yes(self.path, self.GOOD)
        self.assertTrue(self.path.is_dir())

    def test_a_kept_record_comes_back_as_it_was(self):
        for record in (self.GOOD, {**self.GOOD, "size": None, "told": True}):
            with self.subTest(size=record["size"]):
                src.keep_yes(self.path, record)
                self.assertEqual(record, src.waiting_yes(self.path))
                self.assertEqual([self.path], list(self.path.parent.iterdir()))


if __name__ == "__main__":
    unittest.main()

class PhoneMediaJobTest(Base):
    """JOBSRC2: queued phone media are phone_media jobs, stopped through MediaQueue.move only."""

    def rig(self, stt=None):
        from tests import test_talk_tg_media_work as tw
        from jarvis import talk_tg_media_queue, talk_tg_media_work
        (self.dir / "talk" / "state").mkdir(parents=True)
        self.q = talk_tg_media_queue.MediaQueue(self.dir / "talk" / "state" / "telegram_media.jsonl")
        self.addCleanup(self.q.close)
        self.lines, self.cancels = [], []
        clock = iter(range(0, 10**6, 50))
        self.w = talk_tg_media_work.Worker(self.q, tw.Client(), self.dir, self.lines.append, stt, poll=0,
                                           clock=lambda: next(clock), is_ok=tw.IS_OK, **tw.PLAN)
        self.addCleanup(self.w.stop)

        def cancel(uid):
            self.cancels.append(uid)
            return self.w.cancel(uid)
        self.pm = src.PhoneMedia(self.sources, cancel)
        self.w._jobs = self.pm
        self.put = self.pm.put(self.q.put)
        return tw

    def job(self, uid):
        return next(j for j in self.sources.jobs() if self.sources.handle(j.id) == uid)

    def test_titles_are_the_kind_only(self):
        tw = self.rig()
        self.put(1, tw.voice(1))
        self.put(2, tw.photo(2, caption="gizli metin"))
        self.put(3, tw.doc(3))
        self.put(3, tw.doc(3))  # the same item again: one job
        self.assertEqual([(j.kind, j.title, j.state) for j in self.sources.jobs()],
                         [("phone_media", "Telefon sesi", "running"), ("phone_media", "Telefon fotoğrafı", "running"),
                          ("phone_media", "Telefon dosyası", "running")])
        for j in self.sources.jobs():
            self.assertNotIn("gizli", j.title)
            self.assertNotIn("-", j.title)  # no file id

    def test_bad_ids_refused(self):
        self.rig()
        for bad in [*HOSTILE_NUMBERS, *HOSTILE_TEXT, *HOSTILE_JSON, -1, 2**63, True, 1.0, "1", None]:
            self.assertEqual(self.pm.begin(bad, "voice"), src.Refused("bad_id"))
            self.assertEqual(self.pm.end(bad, True), src.Refused("bad_id"))
            self.assertEqual(self.w.cancel(bad), "bad_id")
        self.assertEqual(self.pm.begin(1, "sticker"), src.Refused("bad_id"))
        self.assertEqual(self.sources.jobs(), [])

    def test_queued_stop_leaves_the_queue_stopped(self):
        tw = self.rig()
        self.put(5, tw.voice(5))
        self.sources.stop(self.job(5).id)
        got = self.q.get(5)
        self.assertEqual((got.state, got.reason), ("failed", "stopped"))
        self.assertEqual(self.job(5).state, "stopped")
        self.assertFalse(self.w.step())  # never re-enters
        self.assertEqual(self.q.pending(10), [])
        self.assertEqual(self.q.unfinished(10), [])
        self.assertEqual(self.lines, [])  # nothing to the phone

    def test_in_progress_stop_ends_and_cleans(self):
        stops = []

        class Stt(tw_stt := __import__("tests.test_talk_tg_media_work", fromlist=["Stt"]).Stt):
            cancellable = True

            def submit(inner, audio, cancel=None, **kw):
                inner.cancel = cancel
                return super().submit(audio, **kw)

            def result(inner, job):
                if not stops:
                    stops.append(self.sources.stop(self.job(7).id))  # the window's Stop mid-transcription
                return tw_stt.result(inner, job)
        stt = Stt([__import__("tests.test_talk_tg_media_work", fromlist=["PENDING"]).PENDING])
        tw = self.rig(stt)
        self.put(7, tw.voice(7))
        self.assertTrue(self.w.step())
        got = self.q.get(7)
        self.assertEqual((got.state, got.reason), ("failed", "stopped"))
        self.assertTrue(stt.cancel.is_set())  # the decoder got the stop
        self.assertEqual(self.job(7).state, "stopped")
        self.assertEqual(self.lines, [])
        left = [p.name for p in self.dir.rglob("*") if p.is_file() and p.suffix not in (".jsonl", ".lock")]
        self.assertEqual(left, [])  # no partial audio or text

    def test_finished_stop_is_a_no_op(self):
        tw = self.rig()
        self.put(9, tw.photo(9))
        self.assertTrue(self.w.step())
        self.assertEqual(self.q.get(9).state, "done")
        jid = self.job(9).id
        self.sources.stop(jid)
        self.assertEqual(self.cancels, [])  # the stopper never ran
        self.assertEqual(self.job(9).state, "done")
        self.assertEqual(self.w.cancel(9), "finished")
        self.assertEqual(self.q.get(9).state, "done")

    def test_ck10_two_windows_one_mark_one_cancel(self):
        tw = self.rig()
        self.put(11, tw.voice(11))
        jid, go = self.job(11).id, threading.Barrier(2)

        def window():
            go.wait(5)
            self.sources.stop(jid)
        ts = [threading.Thread(target=window) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(self.cancels, [11])
        self.assertEqual(self.job(11).state, "stopped")
        self.assertEqual((self.q.get(11).state, self.q.get(11).reason), ("failed", "stopped"))
        self.assertEqual(self.q.counts.get("refused", 0), 0)  # one move, no second writer


class PhoneMediaDefaultTest(Base):
    """JOBSRC2B F2: make() alone refuses a phone_media stop; PhoneMedia replaces that default."""

    def test_make_alone_refuses_a_phone_media_stop(self):
        self.assertIs(self.sources._engine._stoppers.get("phone_media"), src._not_stoppable)
        job_id = self.sources.begin("phone_media", "Telefon sesi", stoppable=True, handle=1)
        got = self.sources.stop(job_id)
        self.assertEqual((got.state, got.reason), ("stop_failed", "refused"))
        self.assertEqual(self.record(job_id).state, "stop_failed")

    def test_phone_media_replaces_the_default(self):
        cancels = []
        pm = src.PhoneMedia(self.sources, lambda uid: (cancels.append(uid), True)[1])
        pm.begin(4, "voice")
        self.sources.stop(next(j for j in self.sources.jobs() if self.sources.handle(j.id) == 4).id)
        self.assertEqual(cancels, [4])


class LinkPort(FastPort):
    """TURNJOBLINK1: a stoppable port whose ask() records what the link file held when it ran."""

    def __init__(self, links):
        super().__init__()
        self.links, self.seen = links, []

    def ask(self, text, entry=""):
        self.seen.append((entry, self.links.load()))
        return "answer"


class TurnLinkTest(Base):
    """TURNJOBLINK1: each brain turn's job root is linked to its record key before the call."""

    PC, TG = "in:pc:0123456789abcdef-000000001", "in:pc:tg.5"  # window turn, phone turn

    def setUp(self):
        super().setUp()
        self.port = LinkPort(tj.FileTurnLinks(self.dir))
        self.turns = src.BrainTurns(self.port, self.sources)

    def test_link_is_on_disk_before_the_brain_call(self):
        self.assertEqual(self.turns.ask("q", entry=self.PC), "answer")
        self.assertEqual(self.turns.ask("q", entry=self.TG), "answer")
        roots = [j.id for j in self.sources.jobs()]
        self.assertEqual([e for e, _ in self.port.seen], [self.PC, self.TG])
        self.assertEqual(self.port.seen[0][1], ({self.PC: roots[0]}, 0))
        self.assertEqual(self.port.seen[1][1], ({self.PC: roots[0], self.TG: roots[1]}, 0))

    def test_unwritable_link_file_means_no_turn(self):
        (self.dir / tj.LINKS_FILE).mkdir()
        self.assertEqual(self.turns.ask("q", entry=self.TG), src.Refused("link_write_failed"))
        self.assertEqual(self.port.seen, [])
        self.assertEqual(self.record(self.sources.jobs()[-1].id).state, "failed")
        (self.dir / tj.LINKS_FILE).rmdir()
        self.assertEqual(self.turns.ask("q", entry=self.TG), "answer")  # the failed turn left no busy slot

    def test_bad_entry_or_missing_link_store_refuses_before_the_call(self):
        bad = tuple(v for v in HOSTILE_TEXT if v) + ("in:pc:A", "in:tg:5")
        each(self, bad, lambda v: self.assertEqual(self.turns.ask("q", entry=v), src.Refused("link_write_failed")))
        del self.sources._links
        self.assertEqual(self.turns.ask("q", entry=self.TG), src.Refused("link_write_failed"))
        self.assertEqual(self.port.seen, [])

    def test_turn_without_entry_writes_no_link(self):
        self.assertEqual(self.turns.ask("q"), "answer")
        self.assertFalse((self.dir / tj.LINKS_FILE).exists())


class PhoneMediaKindTest(Base):
    """JOBSRC2POL1 F11: a kind that is not a str is refused before the title lookup (no TypeError)."""

    def test_non_str_kind_is_bad_id(self):
        pm = src.PhoneMedia(self.sources, lambda uid: True)

        def check(kind):
            self.assertEqual(pm.begin(1, kind), src.Refused("bad_id"))
        each(self, [[], {}, 7, ["voice"], {"voice": 1}, b"voice", *HOSTILE_NUMBERS, *HOSTILE_TEXT, *HOSTILE_JSON],
             check)
        self.assertEqual(self.sources.jobs(), [])


class Child:
    """Fake owned child: alive until close() or until the test ends it."""

    def __init__(self):
        self.live = True

    def alive(self):
        if self.live is None:
            raise OSError("gone")
        return self.live

    def close(self):
        self.live = False


class WorkReportTest(unittest.TestCase):
    """AC7CHILD1FIX: the two optional keys of the work child's report."""

    def read(self, value):
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root) / "report.json"
            path.write_text(json.dumps(value), encoding="utf-8")
            return src.read_work_report(path)

    def test_optional_keys_are_read(self):
        for extra in ({}, {"reason": "x" * src.REASON_CAP}, {"lost_notices": src.LOST_CAP},
                      {"reason": "ş \U0001f600", "lost_notices": 1}, {"delivery": "x" * src.REASON_CAP},
                      {"stuck": [2, 5, "review"]}, {"stuck": [1, 1, "worker"]}):
            report = {"end": "failed", "runs": [], **extra}
            self.assertEqual(self.read(report), report)

    def test_bad_optional_key_drops_the_whole_report(self):
        for extra in ({"reason": ""}, {"reason": "x" * (src.REASON_CAP + 1)}, {"reason": "a\nb"}, {"reason": None},
                      {"reason": ["a"]}, {"reason": "\u202e"}, {"lost_notices": 0}, {"lost_notices": True},
                      {"lost_notices": -1}, {"lost_notices": 1.0}, {"lost_notices": src.LOST_CAP + 1},
                      {"lost_notices": "1"}, {"lost": 1}, {"reason": "a", "more": 1}, {"delivery": ""},
                      {"delivery": "x" * (src.REASON_CAP + 1)}, {"delivery": "a\nb"}, {"delivery": 7},
                      {"stuck": [6, 5, "review"]}, {"stuck": [2, 5]}, {"stuck": [2, 5, "review", 1]},
                      {"stuck": [2, 5, 7]}, {"stuck": "abc"}, {"stuck": None}):
            with self.subTest(extra=extra):
                self.assertIsNone(self.read({"end": "failed", "runs": [], **extra}))


class WaitsTest(unittest.TestCase):
    """E3FACTS1: what a report says of the runs that stand still."""

    LOST = {"r": ("unknown", 0), "s": ("unknown", 0)}

    def test_the_closed_words_are_read(self):
        for word, at in (("blocked", 0), ("decision", 5), ("acceptance", src._WAIT_MS_MAX), ("unknown", 0)):
            self.assertEqual({"s": (word, at)}, src._read_waits([["s", word, at]], ("r", "s")))
        full = [[f"r{n}", "blocked", n] for n in range(src.RUNS_CAP)]
        self.assertEqual(src.RUNS_CAP, len(src._read_waits(full, [row[0] for row in full])))

    def test_neg_one_damaged_entry_makes_every_run_unknown(self):
        good = ["r", "blocked", 5]
        for bad in (None, {}, "r", 7, [], [good, None], [good, "abc"], [good, ["s", "blocked"]],
                    [good, ["s", "blocked", 5, "why"]], [good, ("s", "blocked", 5)], [good, [7, "blocked", 5]],
                    [good, [["s"], "blocked", 5]], [good, ["s", ["blocked"], 5]], [good, ["s", None, 5]],
                    [good, ["x", "blocked", 5]], [good, good], [good, ["s", "over", 5]], [good, ["s", "Blocked", 5]],
                    [good, ["s", "a worker wrote this", 5]], [good, ["s", "blocked", True]],
                    [good, ["s", "blocked", 5.0]], [good, ["s", "blocked", "5"]], [good, ["s", "blocked", -1]],
                    [good, ["s", "blocked", src._WAIT_MS_MAX + 1]]):
            with self.subTest(bad=bad):
                self.assertEqual(self.LOST, src._read_waits(bad, ("r", "s")))

    def test_neg_a_list_over_the_cap_is_not_read(self):
        rows = [[f"r{n}", "blocked", n] for n in range(src.RUNS_CAP + 1)]
        got = src._read_waits(rows, [row[0] for row in rows])
        self.assertEqual({("unknown", 0)}, set(got.values()))

    def test_neg_hostile_values_never_raise(self):
        def check(value):
            for waits in (value, [value], [["r", value, 5]], [[value, "blocked", 5]], [["r", "blocked", value]]):
                got = src._read_waits(waits, ("r",))
                self.assertEqual(["r"], list(got))
                self.assertIn(got["r"][0], ("blocked", "unknown"))
        for value in (*HOSTILE_NUMBERS, *HOSTILE_TEXT):
            with self.subTest(value=repr(value)[:60]):
                check(value)


TEXT_REPORT = {"end": "text", "run": "item-" + "0a" * 8, "plan_hash": "b" * 64, "text": "Amaç: tarif"}


class ReportFileTest(unittest.TestCase):
    """PK3JOBSRC1: what both report readers refuse before they look at the fields."""

    GOOD = ((src.read_work_report, b'{"end": "failed", "runs": []}', b'{"end": "done", "end": "failed", "runs": []}'),
            (src.read_intake_report, b'{"end": "no_model"}', b'{"end": "building", "end": "no_model"}'),
            (src.read_card_text, json.dumps(TEXT_REPORT).encode("utf-8"),
             b'{"end": "failed", ' + json.dumps(TEXT_REPORT).encode("utf-8")[1:]))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / "report.json"

    def test_number_as_report_path_refused(self):
        for read, good, _twice in self.GOOD:
            self.path.write_bytes(good)
            with self.subTest(read=read.__name__), open(self.path, "rb") as held:
                self.assertIsNone(read(held.fileno()))
                self.assertEqual(held.read(), good)  # neither read nor closed
            for path in (True, 1.5, None, [], {}, os.fsencode(self.path)):
                with self.subTest(read=read.__name__, path=path):
                    self.assertIsNone(read(path))
            for path in (self.path, str(self.path)):
                self.assertEqual(read(path), json.loads(good))

    def test_report_with_repeated_key_refused(self):
        for read, _good, twice in self.GOOD:
            self.path.write_bytes(twice)
            with self.subTest(read=read.__name__):
                self.assertIsNone(read(self.path))


class CardTextTest(unittest.TestCase):
    """AC7WIRE1: the report with the contract text of a plan card."""

    GOOD = TEXT_REPORT

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)

    def read(self, value):
        path = self.root / "text.json"
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode("utf-8"))
        return src.read_card_text(path)

    def test_a_good_text_is_read_as_written(self):
        for value in (self.GOOD, {**self.GOOD, "run": self.GOOD["run"] + "-2"}):
            self.assertEqual(self.read(value), value)

    def test_neg_a_report_of_another_form_is_refused(self):
        for more in ({"end": "failed"}, {"more": 1}, {"run": "item-1"}, {"run": 3}, {"run": self.GOOD["run"] + "\n"},
                     {"plan_hash": "B" * 64}, {"plan_hash": None}, {"text": ""}, {"text": " \n\t"}, {"text": 3}, {"text": ["x"]}):
            with self.subTest(more=more):
                self.assertIsNone(self.read({**self.GOOD, **more}))
        for gone in self.GOOD:
            with self.subTest(gone=gone):
                self.assertIsNone(self.read({k: v for k, v in self.GOOD.items() if k != gone}))
        each(self, HOSTILE_JSON, lambda value: self.assertIsNone(self.read(
            value if isinstance(value, bytes) else str(value).encode("utf-8", "replace"))))

    def test_neg_a_text_over_the_cap_is_refused_before_it_is_parsed(self):
        good = json.dumps(self.GOOD).encode("utf-8")
        pad = b" " * (src.CARD_TEXT_CAP - len(good))
        self.assertEqual(self.read(good + pad), self.GOOD)
        self.assertIsNone(self.read(good + pad + b" "))


class RowDialogTest(unittest.TestCase):
    """AC7WIRE1: the dialog of one row; nothing is started here."""

    ITEM = "0a" * 8

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)

    def test_the_child_code_names_the_dialog_module_only(self):
        self.assertIn("'jarvis.start_dialog'", src.DIALOG_CODE)
        self.assertNotIn(src.INTAKE_MODULE, src.DIALOG_CODE)

    def test_a_turn_starts_the_child_of_its_row(self):
        seen = []
        def start(argv):
            seen.append(argv)
            raise OSError("no child here")
        box = src.row_dialog(str(self.root / "work.db"), self.root, self.ITEM, "0123456789abcdef", start, 1.0)
        self.assertEqual(box.turn("start-1", "Bunu proje olarak başlat: x", 1).code, "spawn_failed")
        self.assertEqual(seen[0][1:8], ["-I", "-c", src.DIALOG_CODE, "--item", self.ITEM, "--folder", str(self.root)])
        self.assertTrue((self.root / "work_dialog").is_dir())

    def test_neg_only_a_saved_brief_has_a_hash(self):
        path, values = self.root / "b.json", {"goal": "tarif", "constraints": "yok"}
        path.write_text(json.dumps(values), encoding="utf-8")
        self.assertEqual(src.saved_brief_hash(path),
                         clarify.brief_hash(clarify.fill_brief(clarify.ProjectBrief(), values)))
        for raw in (b"", b"{", b"[]", b"3", b"null", b"\xff\xfe", b'{"goal": "a", "goal": "b"}', b'{"other": "x"}', b'{"goal": 3}',
                    json.dumps({**values, "users": "x"}).encode() + b" " * src.BRIEF_CAP):
            with self.subTest(raw=raw[:30]):
                path.write_bytes(raw)
                self.assertIsNone(src.saved_brief_hash(path))
        path.unlink()
        for gone in (path, self.root, None):
            self.assertIsNone(src.saved_brief_hash(gone))

    def test_neg_a_mark_differs_with_each_part_and_needs_all(self):
        mark = src.start_mark("a", "iş", "7" * 64)
        self.assertEqual(mark, src.start_mark("a", "iş", "7" * 64))
        for other in (("b", "iş", "7" * 64), ("a", "iş ", "7" * 64), ("a", "iş", "8" * 64)):
            self.assertNotEqual(src.start_mark(*other), mark)
        for odd in ((None, "iş", "7"), ("a", None, "7"), ("a", "iş", None), ("a", b"x", "7")):
            self.assertIsNone(src.start_mark(*odd))
        self.assertIsNotNone(src.start_mark("a", "\ud800", "7"))

    def test_neg_a_folder_that_cannot_be_made_is_none(self):
        (self.root / "file").write_text("x", encoding="utf-8")
        for folder in (self.root / "file", None, 3, "a\0b"):
            with self.subTest(folder=folder):
                self.assertIsNone(src.row_dialog("x.db", folder, self.ITEM, "0123456789abcdef", print, 1.0))


class IntakeReportTest(unittest.TestCase):
    """AC2WIRE1: the report of an intake child, {"end", ...facts}."""

    RUN = "item-" + "0a" * 8
    HASH = "b" * 64

    def read(self, value):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root) / "report.json"
            path.write_bytes(raw)
            return src.read_intake_report(path)

    def waiting(self, **more):
        return {"end": "awaiting_approval", "run": self.RUN, "plan_hash": self.HASH,
                "plan_size": "medium", **more}

    def building(self, **more):
        return {"end": "building", "run": self.RUN, "session": "s-1", "plan_hash": self.HASH, **more}

    def test_a_good_report_is_read_as_written(self):
        for value in (self.waiting(), self.building(), {"end": "no_model"},
                      {"end": "plan_failed", "run": self.RUN}):
            with self.subTest(value=value):
                self.assertEqual(self.read(value), value)

    def test_a_rejected_run_and_a_later_try_of_a_row_are_read(self):
        for run in (self.RUN, self.RUN + "-2", self.RUN + "-99"):
            for value in (self.waiting(run=run), self.building(run=run),
                          {"end": "rejected", "run": run, "plan_hash": self.HASH}):
                with self.subTest(value=value):
                    self.assertEqual(self.read(value), value)

    def test_neg_a_run_of_another_form_is_refused(self):
        for tail in ("-1", "-0", "-02", "-100", "-", "-2-2", "-2 ", "-2\n", "/2", "-x"):
            with self.subTest(tail=tail):
                self.assertIsNone(self.read(self.waiting(run=self.RUN + tail)))
        self.assertIsNone(self.read({"end": "rejected", "run": self.RUN}))
        self.assertIsNone(self.read({"end": "rejected", "plan_hash": self.HASH}))

    def test_the_refusal_codes_of_a_failed_plan_are_read(self):
        for value in ({"end": "plan_failed", "refusals": ["schema"]},
                      {"end": "plan_failed", "run": self.RUN, "refusals": ["a", "b_c", "d", "e", "f" * 40]}):
            with self.subTest(value=value):
                self.assertEqual(self.read(value), value)

    def test_neg_refusals_of_another_form_are_refused(self):
        for bad in ([], list("abcdef"), ["schema", "schema"], ["Schema"], ["two words"], ["schema\n"], ["f" * 41],
                    [""], [1], [None], [["schema"]], [{}], "schema", {"schema": 1}, None, 1, True):
            with self.subTest(bad=bad):
                self.assertIsNone(self.read({"end": "plan_failed", "refusals": bad}))
        self.assertIsNone(self.read({"end": "plan_failed", "refusals": ["schema"], "why": "schema"}))
        self.assertIsNone(self.read({"end": "plan_failed", "refusals": ["schema"], "run": "x"}))
        for good in (self.waiting(refusals=["schema"]), self.building(refusals=["schema"])):
            with self.subTest(good=good["end"]):
                self.assertIsNone(self.read(good))

    def test_a_missing_or_broken_file_is_none(self):
        self.assertIsNone(src.read_intake_report(pathlib.Path("no-such-dir") / "none.json"))
        for path in (None, 3, "", "a\0b"):
            self.assertIsNone(src.read_intake_report(path))
        for raw in (b"", b"{", b"\xff\xfe{}", b"[" * 20000):
            with self.subTest(raw=raw[:8]):
                self.assertIsNone(self.read(raw))
        each(self, HOSTILE_JSON, lambda value: self.assertIsNone(self.read(
            value if isinstance(value, bytes) else str(value).encode("utf-8", "replace"))))

    def test_an_oversized_report_is_refused_before_it_is_parsed(self):
        good = json.dumps(self.waiting()).encode("utf-8")
        pad = b" " * (src.REPORT_CAP - len(good))
        self.assertEqual(self.read(good + pad), self.waiting())
        self.assertIsNone(self.read(good + pad + b" "))

    def test_an_unknown_end_or_no_dict_is_refused(self):
        for value in ([], "building", 3, None, {}, {"end": "BUILDING"}, {"end": "done"}, {"end": None},
                      {"end": ["building"]}, {"end": {"a": 1}}, {"run": self.RUN}):
            with self.subTest(value=value):
                self.assertIsNone(self.read(value))

    def test_a_missing_or_extra_fact_is_refused(self):
        for good in (self.waiting(), self.building()):
            for key in set(good) - {"end"}:
                with self.subTest(end=good["end"], missing=key):
                    self.assertIsNone(self.read({k: v for k, v in good.items() if k != key}))
        self.assertIsNone(self.read(self.waiting(session="s-1")))
        self.assertIsNone(self.read(self.building(plan_size="small")))
        self.assertIsNone(self.read({"end": "no_model", "note": "x"}))

    def test_a_fact_of_a_bad_form_is_refused(self):
        bad = {"run": ("item-" + "0A" * 8, "item-0a", "run-" + "0a" * 8, self.RUN + "\n", 3, None, [self.RUN]),
               "plan_hash": ("B" * 64, "b" * 63, "b" * 65, 0, None),
               "plan_size": ("huge", "Small", "", 1, True)}
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assertIsNone(self.read(self.waiting(**{key: value})))
        for value in ("", "a b", "s" * 65, "s\n", 1, None):
            with self.subTest(session=value):
                self.assertIsNone(self.read(self.building(session=value)))


class WorkDetailTest(Base):
    """AC3RUNS1: detail rows from the child's snapshot, and corrections for an owned live run."""

    AT = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        self.children = []
        self.runs = self.make()
        self.reports = self.dir / "state" / "work_runs"

    def make(self, sources=None, **more):
        def launch(_argv):
            self.children.append(Child())
            return self.children[-1]
        # poll=60: the watcher does not look again before close_all, so no test here depends on its timing
        args = {"launch": launch, "available": lambda: True, "poll": 60, "redact": talk_redact.redact,
                "now": lambda: self.AT + timedelta(seconds=5), **more}
        runs = src.WorkRuns(sources or self.sources, self.dir, self.dir / "state", "0123456789abcdef", **args)
        self.addCleanup(join_watchers)  # runs after close_all: an ended run writes its journal row
        self.addCleanup(runs.close_all)
        return runs

    def test_a_run_gets_the_two_usage_paths_of_the_service_and_none_without_them(self):
        for usage, want in (((self.dir / "status.json", self.dir / "usage.jsonl"),
                             ["--usage-status", str(self.dir / "status.json"),
                              "--usage-ledger", str(self.dir / "usage.jsonl")]), (None, [])):
            seen = []

            def launch(argv):
                seen.append(list(argv))
                self.children.append(Child())
                return self.children[-1]
            runs = self.make(launch=launch, usage=usage)
            self.assertIsInstance(runs.start("item-" + "1" * 16), str)
            at = [n for n, part in enumerate(seen[0]) if str(part).startswith("--usage")]
            self.assertEqual([part for n in at for part in seen[0][n:n + 2]], want)
            runs.close_all()

    def test_a_run_started_with_a_title_shows_it_and_keeps_its_run_id(self):
        for run_id, shown, title in (("item-" + "1" * 16, "Tarif defteri", "Tarif defteri"), ("item-" + "2" * 16, None, "item-" + "2" * 16),
                                     ("item-" + "3" * 16, "x" * 500, "x" * (jr.TITLE_CAP - 1) + "…"), ("item-" + "4" * 16, 7, "work_run")):
            job_id = self.runs.start(run_id, shown)
            self.assertEqual([j.title for j in self.sources.jobs() if j.id == job_id], [title])
            self.assertIn(run_id, self.runs._live)  # the title never names the run
            self.assertEqual(self.runs.start(run_id, "başka"), src.Refused("busy"))

    def end(self, runs, report, shown="Tarif defteri", run_id="item-" + "1" * 16):
        """One child of run_id that leaves this report and exits. Its job id."""
        argvs = []

        def launch(argv):
            argvs.append(argv)
            self.children.append(Child())
            return self.children[-1]
        runs._launch = launch
        job_id = runs.start(run_id, shown)
        self.assertIsInstance(job_id, str)
        pathlib.Path(argvs[0][argvs[0].index("--report") + 1]).write_text(json.dumps(report), encoding="utf-8")
        self.children[-1].live = False
        join_watchers()
        return job_id

    def test_a_wait_is_kept_with_the_title_of_the_row_and_ends_with_the_run(self):
        run_id = "item-" + "1" * 16
        for word, state, resume, asks in (("blocked", RunState.BLOCKED_BUDGET, RunState.BUILDING, ()),
                                          ("decision", RunState.NEEDS_INPUT, RunState.BUILDING, ()),
                                          ("acceptance", RunState.ACCEPTING, None, (run_id,))):
            with self.subTest(word=word):
                runs = self.make(poll=0.01)
                waits = {"end": "done", "runs": [], "waits": [[run_id, word, 1500]]}
                job_id = self.end(runs, waits)
                self.assertEqual((src.RunFact(run_id, "Tarif defteri", word, 1500),), runs.facts())
                (row,), waiting, quiet = runs.attention()
                self.assertEqual((row.run_id, row.state, row.resume_state), (run_id, state, resume))
                self.assertEqual(datetime(1970, 1, 1, 0, 0, 1, 500000, tzinfo=timezone.utc), row.updated_at)
                self.assertEqual((waiting, quiet), (asks, frozenset({job_id})))
                for end in sorted({*src.WORK_ENDS} - {"done", "failed"}):  # these say nothing about the wait
                    self.end(runs, {"end": end, "runs": []})
                    self.assertEqual(word, runs.facts()[0].word, end)
                self.end(runs, {"end": "done", "runs": []})  # it went on: the wait is over, its last job is told
                (row,), waiting, now_quiet = runs.attention()
                self.assertEqual((row.state, waiting, now_quiet), (RunState.DONE, (), quiet))
                runs.close_all()

    def test_neg_an_unknown_wait_is_a_none_row_and_a_run_without_one_waits_for_nothing(self):
        run_id = "item-" + "1" * 16
        runs = self.make(poll=0.01)
        self.end(runs, {"end": "done", "runs": []})
        (row,), waiting, quiet = runs.attention()  # E3FACTS1FIX: an ended run is a DONE row, it raises nothing
        self.assertEqual((row.run_id, row.state, row.resume_state, waiting, quiet), (run_id, RunState.DONE, None, (), frozenset()))
        job_id = self.end(runs, {"end": "done", "runs": [], "waits": [[run_id, "a worker wrote this", 5]]}, shown=None)
        self.assertEqual((src.RunFact(run_id, run_id, "unknown", 0),), runs.facts())
        self.assertEqual(((None,), (), frozenset({job_id})), runs.attention())

    def test_an_end_without_a_wait_is_over_also_with_no_earlier_fact(self):
        # E3FACTS1FIX F1: after a restart the wait is known only to the ladder; the row of the ended run closes it
        run_id = "item-" + "1" * 16
        for end in ("done", "failed"):
            with self.subTest(end=end):
                runs = self.make(poll=0.01)
                self.end(runs, {"end": end, "runs": []})
                self.assertEqual((src.RunFact(run_id, "Tarif defteri", "over", 0),), runs.facts())
                (row,), waiting, quiet = runs.attention()
                self.assertEqual((row.run_id, row.state, waiting, quiet), (run_id, RunState.DONE, (), frozenset()))
                runs.close_all()

    def test_neg_an_end_that_says_nothing_of_the_wait_keeps_no_fact(self):
        for end in sorted({*src.WORK_ENDS} - {"done", "failed"}):
            with self.subTest(end=end):
                runs = self.make(poll=0.01)
                self.end(runs, {"end": end, "runs": []})
                self.assertEqual(((), ((), (), frozenset())), (runs.facts(), runs.attention()))
                runs.close_all()

    def test_neg_the_ended_runs_kept_are_bounded_and_a_waiting_run_is_never_dropped(self):
        runs = self.make()
        ids = ["item-%016d" % n for n in range(src.OVER_CAP + 3)]
        runs._learn(ids[0], None, {"end": "done", "waits": [[ids[0], "decision", 5]]}, ())
        for run_id in ids[1:]:
            runs._learn(run_id, None, {"end": "done"}, ())
        self.assertEqual([ids[0], *ids[3:]], [fact.run_id for fact in runs.facts()])  # the two oldest ended ones went
        runs._learn(ids[3], None, {"end": "failed"}, ())  # ended again: now the newest
        runs._learn(ids[1], None, {"end": "done"}, ())
        self.assertEqual([ids[0], *ids[5:], ids[3], ids[1]], [fact.run_id for fact in runs.facts()])
        self.assertEqual("decision", runs.facts()[0].word)

    def test_race_an_ended_job_is_never_seen_without_its_wait(self):
        run_id, seen = "item-" + "1" * 16, []
        runs = self.make(poll=0.01)
        real = self.sources.end

        def ended(job_id, *args, **more):
            seen.append((runs.attention()[2], job_id))  # a pass that reads just before the job ends
            return real(job_id, *args, **more)
        with mock.patch.object(self.sources, "end", ended):
            job_id = self.end(runs, {"end": "done", "runs": [], "waits": [[run_id, "acceptance", 5]]})
        self.assertEqual([(frozenset({job_id}), job_id)], seen)

    def test_the_waits_of_a_recovery_are_kept_and_a_damaged_one_is_unknown(self):
        ids = ["item-" + "1" * 16, "item-" + "2" * 16]
        for waits, words in (([[ids[0], "decision", 5]], {ids[0]: "decision"}),
                             ([[ids[0], "decision", 5], ["x", "decision", 5]], dict.fromkeys(ids, "unknown"))):
            def launch(argv, waits=waits):
                pathlib.Path(argv[argv.index("--report") + 1]).write_text(
                    json.dumps({"end": "done", "runs": ids, "waits": waits}), encoding="utf-8")
                child = Child()
                child.live = False
                return child
            with self.subTest(words=words):
                sources = src.make(self.dir / f"state{len(words)}")
                runs = self.make(sources, launch=launch)
                runs._db = self.dir / "ledger-of-the-test"  # there is a ledger: the child runs
                runs._db.touch()
                self.assertEqual(ids, runs.recover())
                self.assertEqual(words, {fact.run_id: fact.word for fact in runs.facts()})
                self.assertEqual({fact.run_id for fact in runs.facts()}, {fact.title for fact in runs.facts()})
                jobs = [job.id for job in sources.jobs()]
                self.assertEqual((2, len(words)), (len(jobs), len(runs.attention()[2])))
                self.assertLessEqual(runs.attention()[2], set(jobs))

    def test_neg_a_run_that_waited_for_him_is_not_called_cut(self):
        """HOSTPACK6FIX: the recovery closes both runs, but one only waited for his decision: nothing of it was cut."""
        waited, cut, unread = ("item-" + n * 16 for n in "123")

        def launch(argv):
            pathlib.Path(argv[argv.index("--report") + 1]).write_text(json.dumps(
                {"end": "done", "runs": [waited, cut, unread],
                 "waits": [[waited, "decision", 5], [unread, "unknown", 0]]}), encoding="utf-8")
            child = Child()
            child.live = False
            return child
        runs = self.make(launch=launch)
        runs._db = self.dir / "ledger-of-the-test"
        runs._db.touch()
        self.assertEqual([waited, cut, unread], runs.recover())
        self.assertEqual((cut, unread), tuple(runs.cut))  # a wait that nobody could read hides no cut job

    def test_live_count_is_the_number_of_owned_runs(self):
        self.assertEqual(self.runs.live_count(), 0)
        for n, run_id in enumerate(("item-" + "1" * 16, "item-" + "2" * 16), 1):
            self.assertIsInstance(self.runs.start(run_id), str)
            self.assertEqual(self.runs.live_count(), n)
        self.runs.close_all()  # the second runner's cleanup joins every watcher, these two included
        runs = self.make(poll=0.01)
        self.assertIsInstance(runs.start("item-" + "3" * 16), str)
        self.assertEqual(runs.live_count(), 1)
        self.children[-1].live = False  # the child ended: its watcher takes it out of the count
        self.assertTrue(any(runs.live_count() == 0 or time.sleep(0.01) for _ in range(2000)))

    def row(self, run_id, job_id, **more):
        step = WorkStep(run_id, step_key(run_id, 1, "write"), 1, "write", StepState.RUNNING, self.AT)
        row = work_card.build_row(WorkRun(run_id, RunState.BUILDING, self.AT, self.AT), (step,),
                                  job_id=job_id, at=self.AT, redact=talk_redact.redact, **more)
        self.assertIs(type(row), dict)
        return row

    def snap(self, run_id, job_id, **more):
        row = self.row(run_id, job_id, **more)
        self.assertIs(work_card.write_snapshot(src.snapshot_path(self.reports, job_id), run_id, row), True)
        return row

    def started(self, run_id="r1", runs=None):
        job_id = (runs or self.runs).start(run_id)
        self.assertIs(type(job_id), str)
        return job_id

    def stored(self, run_id="r1"):
        return [(c.id, c.text) for c in work_inbox.read(self.reports, run_id)]

    def refused(self, job_id, reason, text="daha kısa yaz"):
        self.assertEqual(self.runs.correct(job_id, "c1", text), src.Refused(reason))

    def test_start_names_the_inbox_and_the_snapshot_and_recover_does_not(self):
        sent = []

        def launch(argv):
            sent.append(argv)
            return Child()
        runs = self.make(launch=launch)
        job_id = self.started(runs=runs)
        parts = ["--inbox", str(self.reports), "--snapshot", str(src.snapshot_path(self.reports, job_id))]
        self.assertEqual(sent[0][-4:], parts)
        self.assertEqual([a for a in sent[0] if a in ("--inbox", "--snapshot")], ["--inbox", "--snapshot"])
        db = self.dir / "data" / "jarvis.db"  # in this test's temp folder; recover starts a child only when it exists
        db.parent.mkdir()
        db.write_bytes(b"not a database")
        with mock.patch.object(runs, "_spawn", return_value=src.Refused("stop here")) as spawn:
            runs.recover()
        self.assertNotIn("--inbox", str(spawn.call_args_list))
        self.assertEqual(spawn.call_args.args[0], "recover")

    def test_detail_never_opens_the_work_db(self):
        db = self.dir / "data" / "jarvis.db"
        db.parent.mkdir()
        db.write_bytes(b"not a database")
        row, seen = self.snap("r1", self.started()), []

        def spy(real):
            def call(path, *a, **k):
                seen.append(str(path))
                return real(path, *a, **k)
            return call
        with mock.patch("builtins.open", spy(open)), mock.patch("os.open", spy(os.open)), \
                mock.patch.object(sqlite3, "connect", side_effect=AssertionError("ledger opened")):
            self.assertEqual(self.runs.detail(), [row])
            self.assertIsNone(self.runs.correct(row["id"], "c1", "kısa"))
        self.assertTrue(seen)
        self.assertEqual([p for p in seen if pathlib.Path(p).parent != self.reports], [])
        self.assertEqual(db.read_bytes(), b"not a database")

    def test_correction_for_an_unowned_or_ended_run_is_refused(self):
        self.refused("nope", "not_owned")
        foreign = self.sources.begin("work_run", "r9", stoppable=True)  # a job record, but no child of ours
        self.refused(foreign, "not_owned")
        runs = self.runs = self.make(poll=0.01)
        job_id = self.started(runs=runs)
        self.snap("r1", job_id)
        self.children[-1].live = False
        limit = time.monotonic() + 30
        while self.record(job_id).state == "running" and time.monotonic() < limit:
            time.sleep(0.01)
        self.assertEqual(self.record(job_id).state, "failed")  # no report line
        self.refused(job_id, "not_owned")
        self.assertEqual(self.runs.detail(), [])
        self.assertFalse(src.snapshot_path(self.reports, job_id).exists())
        self.assertEqual(self.stored(), [])

    def test_correction_for_a_dead_child_is_refused_before_the_watcher_sees_it(self):
        job_id = self.started()
        self.snap("r1", job_id)
        for state in (False, None, 1):  # exited, alive() raises, not a real True
            with self.subTest(state=state):
                self.children[-1].live = state
                self.refused(job_id, "not_running")
                self.assertEqual(self.runs.detail(), [])
        self.assertEqual(self.stored(), [])

    def test_correction_for_a_stopping_run_is_refused(self):
        job_id = self.started()
        self.sources.stop(job_id)
        self.assertEqual(self.record(job_id).state, "stopping")
        self.refused(job_id, "not_running")
        self.assertEqual(self.stored(), [])

    def test_correction_after_close_is_refused(self):
        job_id = self.started()
        self.runs._closed = True  # close_all has marked it but the child is not dead yet
        self.refused(job_id, "closed")
        self.assertEqual(self.stored(), [])

    def test_child_free_text_reaches_the_window_only_redacted(self):
        secret, job_id = "password: hunter2hunter2", self.started()
        clean = {"blocked": "onay bekliyor", "preview": "taslak hazır"}
        self.assertEqual(self.snap("r1", job_id, **clean)["preview"], "taslak hazır")
        self.assertEqual(self.runs.detail()[0]["preview"], "taslak hazır")  # control: harmless text is shown
        self.snap("r1", job_id, **{**clean, "preview": secret})
        shown = self.runs.detail()[0]["preview"]
        self.assertTrue(shown)
        self.assertNotIn("hunter2", shown)
        raw = self.row("r1", job_id, **clean)
        for name in ("step", "next", "blocked", "preview"):  # a child that skipped the redactor
            with self.subTest(name=name):
                src.snapshot_path(self.reports, job_id).write_text(
                    json.dumps({"run": "r1", "row": {**raw, name: secret}}), "utf-8")
                self.assertEqual(self.runs.detail(), [])

    def test_no_redactor_gives_no_detail(self):
        for bad in (None, "x"):
            runs = self.make(src.make(self.dir / f"other{bad}", clock=Clock()), redact=bad)
            self.assertEqual(runs.detail(), src.Refused("no_redactor"))

    def test_no_snapshot_gives_no_detail_row(self):
        self.assertEqual(self.runs.detail(), [])
        first, second = self.started("r1"), self.started("r2")
        self.assertEqual(self.runs.detail(), [])
        row = self.snap("r2", second)
        self.assertEqual(self.runs.detail(), [row])
        self.snap("r2", first)  # the snapshot of another run under r1's name
        self.assertEqual(self.runs.detail(), [row])

    def test_old_or_undated_snapshot_gives_no_row(self):
        self.snap("r1", self.started())
        for now in (self.AT + timedelta(seconds=src.DETAIL_AGE + 1), self.AT - timedelta(seconds=1),
                    self.AT.replace(tzinfo=None), None):
            with self.subTest(now=now):
                self.runs._now = lambda now=now: now
                self.assertEqual(self.runs.detail(), [])
        self.runs._now = lambda: self.AT + timedelta(seconds=src.DETAIL_AGE)
        self.assertEqual(len(self.runs.detail()), 1)

    def test_broken_wall_clock_refuses(self):
        self.runs._now = mock.Mock(side_effect=OSError("clock"))
        self.assertEqual(self.runs.detail(), src.Refused("clock_error"))

    def test_detail_is_capped_newest_first(self):
        ids = [self.started(f"r{n}") for n in range(src.DETAIL_CAP + 2)]
        for n, job_id in enumerate(ids):
            self.snap(f"r{n}", job_id)
        self.assertEqual([r["id"] for r in self.runs.detail()], ids[::-1][:src.DETAIL_CAP])

    def test_bad_setup_and_bad_input_are_typed_refusals(self):
        bad = src.WorkRuns(self.sources, None, None, "0123456789abcdef", redact=talk_redact.redact)
        self.assertEqual(bad.detail(), src.Refused("bad argument"))
        self.assertEqual(bad.correct("j", "c1", "x"), src.Refused("bad argument"))
        job_id = self.started()

        class Same:
            def __eq__(self, other):
                return True
            __hash__ = None
        numbers = [v for v in HOSTILE_NUMBERS if type(v) is not str]
        each(self, [Same(), None, b"x", [], {}, *numbers], lambda v: self.refused(v, "bad job id"))
        each(self, [None, b"x", "", *numbers], lambda v: self.refused(job_id, "bad text", v))
        self.assertEqual(self.runs.correct(job_id, "../x", "kısa"), src.Refused("bad id"))
        self.assertEqual(self.stored(), [])

    def test_snapshot_path_refuses_a_bad_job_id(self):
        self.assertEqual(src.snapshot_path(self.reports, "../x"), src.Refused("bad job id"))
        self.assertEqual(src.snapshot_path(self.reports, "a\n"), src.Refused("bad job id"))
        self.assertEqual(src.snapshot_path(self.reports, None), src.Refused("bad argument"))
        self.assertEqual(src.snapshot_path(None, "a"), src.Refused("bad argument"))

    def test_detail_and_correct_round_trip(self):
        one, two = self.started("r1"), self.started("r2")
        rows = [self.snap("r2", two, preview="taslak"), self.snap("r1", one, blocked="onay bekliyor")]
        self.assertEqual(self.runs.detail(), rows)
        self.assertEqual(set(rows[0]), {"id", "step", "next", "blocked", "done", "total", "preview", "at", "openable"})
        self.assertIsNone(self.runs.correct(one, "c1", "daha kısa yaz"))
        self.assertIsNone(self.runs.correct(one, "c1", "daha kısa yaz"))  # a retry stores nothing twice
        self.assertEqual(self.runs.correct(one, "c1", "başka"), src.Refused("id taken"))
        self.assertEqual((self.stored("r1"), self.stored("r2")), ([("c1", "daha kısa yaz")], []))
        self.assertEqual(self.record(one).state, "running")


class TrialMarkTest(Base):
    """AC2LIVEWIRE1: the trial mark, the reason in the row and the three folder roots of the child."""

    BOOT, RUN, OTHER, HASH = "0123456789abcdef", "item-" + "1" * 16, "item-" + "2" * 16, "a" * 64
    AT = datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        self.state, self.children, self.sent = self.dir / "state", [], []
        self.mark = self.state / src.TRIAL_FILE
        self.addCleanup(join_watchers)  # once, so it runs after every close_all

    def write(self, run=RUN, boot=BOOT, plan_hash=HASH, size="small"):
        return src.write_trial(self.state, boot, run, plan_hash, size, self.AT)

    def runs(self, **more):
        def launch(argv):
            self.sent.append(list(argv))
            self.children.append(Child())
            return self.children[-1]
        args = {"launch": launch, "available": lambda: True, "poll": 0.01, "redact": talk_redact.redact, **more}
        runs = src.WorkRuns(self.sources, self.dir, self.state, self.BOOT, **args)
        self.addCleanup(runs.close_all)
        return runs

    def ended(self, runs, end, reason=None, run=RUN, title="Tarif defteri"):
        """Start run, let its child write this report and end; the row afterwards."""
        job_id = runs.start(run, title)
        self.assertIs(type(job_id), str, job_id)
        body = {"end": end, "runs": [run]} | ({} if reason is None else {"reason": reason})
        (self.state / "work_runs" / f"{job_id}.json").write_text(json.dumps(body), encoding="utf-8")
        self.children[-1].live = False
        join_watchers()
        return self.record(job_id)

    def test_the_mark_is_read_back_by_its_own_run_and_boot_only(self):
        self.assertIsNone(src.read_trial(self.state, self.BOOT, self.RUN))
        self.assertIsNone(self.write())
        self.assertEqual(src.read_trial(self.state, self.BOOT, self.RUN),
                         {"boot": self.BOOT, "run": self.RUN, "plan_hash": self.HASH, "size": "small",
                          "at": self.AT.isoformat()})
        self.assertIsNone(src.read_trial(self.state, "f" * 16, self.RUN))
        self.assertIsNone(src.read_trial(self.state, self.BOOT, self.OTHER))
        self.assertEqual([p.name for p in self.state.iterdir()], [src.TRIAL_FILE])  # no part file stays

    def test_neg_the_trial_mark_serves_one_job_only(self):
        self.assertIsNone(self.write())
        self.assertEqual(self.write(self.OTHER), src.Refused("trial_taken"))
        self.assertIsNotNone(src.read_trial(self.state, self.BOOT, self.RUN))
        self.assertIsNone(src.read_trial(self.state, self.BOOT, self.OTHER))
        self.assertIsNone(self.write())  # the same job may say it again
        runs = self.runs()
        self.ended(runs, "failed", "live: closed", run=self.OTHER)
        self.assertTrue(self.mark.exists())  # the end of another job leaves it
        self.ended(runs, "done")
        self.assertFalse(self.mark.exists())  # its own job ended
        self.assertIsNone(self.write(self.OTHER))

    def test_neg_the_finish_door_waits_for_his_own_click(self):
        """AC7ACCEPT4FIX4: finish() goes behind every live run and behind his click, and never ends his mark."""
        ready = [True]
        runs = self.live_runs(available=lambda: ready[0])
        self.assertIs(type(runs.start(self.OTHER)), str)
        self.assertEqual(runs.finish(self.RUN), src.Refused("busy"))
        self.children[-1].live = False
        join_watchers()
        self.assertIsNone(self.write())  # his click on this very run is on its way
        self.assertEqual(runs.finish(self.RUN), src.Refused("trial_taken"))
        with mock.patch.object(src, "_trial", side_effect=PermissionError("held")):
            self.assertEqual(runs.finish(self.RUN), src.Refused("io"))
        ready[0] = False
        self.assertEqual(runs.finish(self.RUN), src.Refused("not_available"))
        ready[0] = True
        runs.close_all()
        self.assertEqual(runs.finish(self.RUN), src.Refused("closed"))
        self.assertTrue(self.mark.exists())
        self.assertEqual(len(self.sent), 1)

    def test_a_mark_of_an_older_boot_is_replaced(self):
        self.assertIsNone(self.write(self.OTHER, boot="f" * 16))
        self.assertIsNone(self.write())
        self.assertIsNotNone(src.read_trial(self.state, self.BOOT, self.RUN))

    def test_a_wrong_mark_is_never_written_and_never_read(self):
        for bad in ({"run": "item-1"}, {"run": "../x"}, {"run": self.RUN + "\n"}, {"boot": "x"}, {"plan_hash": "A" * 64},
                    {"size": "tiny"}, {"size": None}, {"run": 7}):
            with self.subTest(bad=bad):
                self.assertEqual(self.write(**bad), src.Refused("bad_argument"))
        self.assertEqual(src.write_trial(None, self.BOOT, self.RUN, self.HASH, "small"), src.Refused("bad_argument"))
        for at in ("2026-12-30T09:00:00+00:00", datetime(2026, 12, 30, 9, 0), 7, True):
            with self.subTest(at=at):
                self.assertEqual(src.write_trial(self.state, self.BOOT, self.RUN, self.HASH, "small", at),
                                 src.Refused("bad_argument"))
        self.assertFalse(self.state.exists())
        self.assertIsNone(self.write())
        good = json.loads(self.mark.read_text(encoding="utf-8"))
        for bad in ({**good, "size": "tiny"}, {**good, "more": 1}, {k: v for k, v in good.items() if k != "size"},
                    {k: v for k, v in good.items() if k != "at"}, {**good, "at": None}, {**good, "at": "yarın"},
                    {**good, "at": "2026-12-30T09:00:00"}, {**good, "at": good["at"] + "\n"},
                    {**good, "at": "2026-02-30T09:00:00+00:00"}, {**good, "at": "2026-13-01T09:00:00+00:00"},
                    [good], None, 7):
            with self.subTest(file=bad):
                self.mark.write_text(json.dumps(bad), encoding="utf-8")
                self.assertIsNone(src.read_trial(self.state, self.BOOT, self.RUN))
                self.assertTrue(src.end_trial(self.state, self.RUN, self.BOOT))
        self.mark.write_bytes(b"\xff{")
        self.assertIsNone(src.read_trial(self.state, self.BOOT, self.RUN))
        self.assertIsNone(self.write())  # a file that is no mark does not block the next one
        self.assertIsNone(src.read_trial(None, self.BOOT, self.RUN))

    def test_neg_the_end_of_an_older_service_leaves_the_mark_of_this_one(self):
        """CDX F7: the same run may be started again after a restart; the old end must not take its mark."""
        self.assertIsNone(self.write())
        src.end_trial(self.state, self.RUN, "f" * 16)
        src.end_trial(self.state, self.RUN, None)  # no boot is not any boot
        self.assertTrue(self.mark.exists())
        self.assertTrue(src.end_trial(self.state, self.RUN, self.BOOT))
        self.assertFalse(self.mark.exists())

    def test_neg_two_writers_make_one_mark(self):
        """CDX F6: read and replace are one step, so the second of two jobs sees the mark of the first."""
        inside, go, got, real = threading.Event(), threading.Event(), [], src.os.replace

        def replace(*args):
            inside.set()
            go.wait(5)
            return real(*args)

        with mock.patch.object(src.os, "replace", replace):
            first = threading.Thread(target=lambda: got.append(self.write()))
            first.start()
            self.assertTrue(inside.wait(5))
            second = threading.Thread(target=lambda: got.append(self.write(self.OTHER)))
            second.start()
            go.set()
            first.join(10)
            second.join(10)
        self.assertEqual(got, [None, src.Refused("trial_taken")])
        self.assertIsNotNone(src.read_trial(self.state, self.BOOT, self.RUN))

    def live_runs(self, **more):
        return self.runs(live=tuple(self.dir / name for name in "swd"), **more)

    def test_the_click_opens_one_run_and_only_with_the_three_roots(self):
        off = self.runs()
        self.assertIs(off.live, False)
        self.assertEqual(off.open_trial(self.RUN, self.HASH, "small"), src.Refused("closed"))
        self.assertFalse(self.mark.exists())
        runs = self.live_runs()
        self.assertIs(runs.live, True)
        self.assertEqual(runs.open_trial(self.RUN, self.HASH, "tiny"), src.Refused("bad_argument"))
        self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small"))
        self.assertEqual(runs.open_trial(self.OTHER, self.HASH, "small"), src.Refused("trial_taken"))
        self.assertIs(runs.drop_trial(self.OTHER), True)
        self.assertTrue(self.mark.exists())  # another job's word leaves it
        self.assertIs(runs.drop_trial(self.RUN), True)
        self.assertFalse(self.mark.exists())
        self.assertIs(self.runs(live=7).live, False)
        runs.close_all()
        self.assertEqual(runs.open_trial(self.RUN, self.HASH, "small"), src.Refused("closed"))

    def test_the_runs_that_ended_last_are_asked_about_first(self):
        """AC7ACCEPT4FIX: the cap of the waiting report must not leave out the run whose child just ended."""
        runs, many = self.live_runs(), [f"item-{n:016x}" for n in range(1, src.WAITING_CAP + 2)]
        plain = runs.waiting_args()
        self.assertNotIn("--first", plain)
        told = queue.Queue()
        runs.on_end(lambda run, _report: told.put((run, runs.waiting_args())))
        for n, run in enumerate([*many, many[1]]):
            with self.subTest(n):
                self.assertIs(type(runs.start(run)), str)
                self.children[-1].live = False
                want = (many[1], *reversed(many[2:])) if n == len(many) else tuple(reversed(many[:n + 1]))[:src.WAITING_CAP]
                self.assertEqual(told.get(timeout=30), (run, (*plain, "--first", ",".join(want))))
        argv = [*map(str, runs.waiting_args()), "--report", str(self.dir / "waiting.json")]
        self.assertIsNotNone(work_proc._pairs(argv))  # the child takes them

    def test_the_mark_takes_the_moment_it_is_given(self):
        """CDX F2: the moment of the click, not of the writing."""
        self.assertIsNone(self.live_runs().open_trial(self.RUN, self.HASH, "small", datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc)))
        self.assertEqual(json.loads(self.mark.read_bytes())["at"], "2026-12-30T09:00:00+00:00")

    def test_neg_no_second_mark_while_a_job_runs(self):
        runs = self.live_runs()
        self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small"))
        self.assertIs(type(runs.start(self.RUN, "x")), str)
        for run in (self.RUN, self.OTHER):
            self.assertEqual(runs.open_trial(run, self.HASH, "small"), src.Refused("busy"))
        self.assertIs(runs.drop_trial(self.RUN), True)
        self.assertTrue(self.mark.exists())  # a job that runs keeps its mark until it ends

    def test_five_hours_in_the_queue_leave_the_job_its_whole_time(self):
        """V2RESTARTKEEP3: he clicked at 17:16, the queue let it go at 22:16. The time of the job counts from there."""
        click = datetime(2026, 12, 31, 14, 16, tzinfo=timezone.utc)
        times = [click + timedelta(hours=5), click + timedelta(hours=6)]
        runs = self.live_runs(start_now=lambda: times.pop(0))
        self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small", click))
        opened = json.loads(self.mark.read_bytes())
        self.assertIs(type(runs.start(self.RUN, "x")), str)
        self.assertEqual(json.loads(self.mark.read_bytes()), {**opened, "at": "2026-12-31T19:16:00+00:00"})
        self.assertEqual(runs.start(self.RUN, "x"), src.Refused("busy"))  # once: the job has begun
        self.assertEqual(json.loads(self.mark.read_bytes())["at"], "2026-12-31T19:16:00+00:00")
        self.assertEqual(len(self.children), 1)

    def test_neg_a_start_moves_no_mark_but_its_own(self):
        later = self.AT + timedelta(hours=5)
        for name, boot, run in (("another boot", "f" * 16, self.RUN), ("another run", self.BOOT, self.OTHER)):
            with self.subTest(name):
                self.assertIsNone(self.write(run, boot))
                was = self.mark.read_bytes()
                runs = self.live_runs(start_now=lambda: later)
                self.assertIs(type(runs.start(self.RUN, "x")), str)
                self.assertEqual(self.mark.read_bytes(), was)
                self.children[-1].live = False
                join_watchers()
                self.mark.unlink()

    def test_neg_an_unreadable_mark_starts_nothing(self):
        for fault in (OSError("disk"), ValueError("text")):
            with self.subTest(type(fault).__name__):
                runs = self.live_runs()
                self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small", self.AT))
                with mock.patch.object(src, "_trial", side_effect=fault):
                    self.assertEqual(runs.start(self.RUN, "x"), src.Refused("spawn_failed"))  # no mark at all would start the fixture run
                self.assertEqual(self.children, [])
                self.mark.unlink(missing_ok=True)

    def test_neg_a_mark_that_cannot_take_the_start_starts_nothing(self):
        for name, where, broken in (("refused", "src", {"return_value": src.Refused("io")}),
                                    ("raises", "src", {"side_effect": OSError("disk")}),
                                    ("no clock", "runs", {"side_effect": OverflowError("clock")})):
            with self.subTest(name):
                runs = self.live_runs()
                self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small", self.AT))
                with mock.patch.object(*((src, "_put_trial") if where == "src" else (runs, "_start_now")), **broken):
                    self.assertEqual(runs.start(self.RUN, "x"), src.Refused("spawn_failed"))
                self.assertEqual(self.children, [])
                self.assertFalse(self.mark.exists())  # a new click may open it again
                self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small", self.AT))
                self.assertIs(type(runs.start(self.RUN, "x")), str)
                self.children.pop().live = False
                join_watchers()

    def test_the_row_says_in_which_step_the_job_ended(self):
        runs, path = self.live_runs(), src.step_path(self.dir / "w", self.RUN)
        path.parent.mkdir(parents=True)
        path.write_text("test", encoding="ascii")
        job_id = runs.start(self.RUN, "Tarif defteri")
        self.assertFalse(path.exists())  # the step of an earlier try is not this one's
        path.write_text("write", encoding="ascii")
        (self.state / "work_runs" / f"{job_id}.json").write_text(
            json.dumps({"end": "failed", "runs": [self.RUN], "reason": "live: needs_input"}), encoding="utf-8")
        self.children[-1].live = False
        join_watchers()
        self.assertIn("Yazma adımında: ", json.dumps(self.record(job_id), ensure_ascii=False, default=str))

    def test_neg_a_step_file_holds_one_known_word_or_nothing(self):
        work = self.dir / "w"
        path = src.step_path(work, self.RUN)
        self.assertIsNone(src.read_step(work, self.RUN))
        path.parent.mkdir(parents=True)
        for data, want in ((b"write", "write"), (b"delivery", "delivery"), (b"write\n", None), (b"", None),
                           (b"\xff", None), (b"write" + b"x" * 10**4, None), (b"Write", None)):
            with self.subTest(data=data[:12]):
                path.write_bytes(data)
                self.assertEqual(src.read_step(work, self.RUN), want)
        self.assertIsNone(src.read_step(None, self.RUN))

    def test_every_end_has_a_step_or_a_sentence(self):
        for reason, step, want in (
                ("live: needs_input", "write", "Yazma adımında: " + src.LIVE_WHY["needs_input"]),
                ("live: check_failed", None, "Test adımında: " + src.LIVE_WHY["check_failed"]),
                ("live: not_delivered", "write", "Teslim adımında: " + src.LIVE_WHY["not_delivered"]),
                ("live: run_failed", "review", "İnceleme adımında: " + src.LIVE_WHY["run_failed"]),
                ("live: no_program", "write", src.LIVE_WHY["no_program"]),
                ("live: never_heard", None, src.LIVE_OTHER), ("live: ", None, src.LIVE_OTHER),
                ("live: never_heard", "test", "Test adımında: " + src.LIVE_OTHER),
                ("live: never_heard", "elsewhere", src.LIVE_OTHER), ("live: never_heard", ["test"], src.LIVE_OTHER),
                *((f"live: {code}", "delivery", "Teslim adımında: " + src.LIVE_OTHER)  # CDX F10: the codes of the finish step
                  for code in ("unavailable", "input", "approval", "brief", "repo")),
                *((f"live: {code}", "review", "Teslim adımında: " + src.LIVE_OTHER)
                  for code in ("unavailable", "input", "approval", "brief", "repo")),
                ("live: stopped", "delivery", "Teslim adımında: " + src.LIVE_WHY["stopped"]),
                ("live: root_invalid: work_root_in_code", None, "Klasör uygun değil: kayıt klasörü JARVIS koduyla iç içe"),
                ("live: root_invalid: delivery_root_in_code", None, "Klasör uygun değil: teslim klasörü JARVIS koduyla iç içe"),
                ("live: root_invalid: stage_root", None, "Klasör uygun değil: yazma klasörü"),
                ("live: root_invalid: work_root_x", None, "Klasör uygun değil: kayıt klasörü"),
                ("live: root_invalid: delivery_root", None, "Klasör uygun değil: teslim klasörü"),
                ("live: root_invalid: odd", None, src.LIVE_WHY["root_invalid"])):
            with self.subTest(reason=reason, step=step):
                self.assertEqual(src.live_why(reason, step), want)

    def test_a_rejection_names_the_example_in_its_words_on_one_line(self):
        no, long = "live: needs_input: rejected: example 2", "kahve " * 40
        for more, want in (
                (" 'pencere düzgün'", "2. örnek “pencere düzgün”"), ("", "2. örnek"), (" ''", "2. örnek"),
                (" 'bir\\niki   üç'", "2. örnek “bir iki üç”"), (""" "Ali'nin sayfası" """, "2. örnek “Ali'nin sayfası”"),
                (r""" 'Ali\'nin "sayfası"'""", "2. örnek “Ali'nin \"sayfası\"”"),
                (" 'bir', example 3 'iki'", "2. örnek “bir”"),
                (" 'yarım kal", "2. örnek “yarım kal…”"), (" 'yarım kal\\", "2. örnek “yarım kal…”"),
                (f" {long!r}", f"2. örnek “{long[:src.SAID_CAP - 1].strip()}…”")):
            with self.subTest(more=more[:20]):
                self.assertEqual(src.live_why(no + more), f"{src.REJECTED}: {want}")

    def test_neg_the_facts_of_the_click_come_all_four_or_none_and_only_with_a_yes(self):
        path = self.dir / "r.json"
        more = {"sessions": "6", "corrections": "0", "until": "1798620000", "folder": "Tarif defteri"}
        base = {"end": "approved", "run": self.RUN, "plan_hash": self.HASH}

        def read(body):
            path.write_text(json.dumps(body), encoding="utf-8")
            return src.read_intake_report(path)

        self.assertEqual(read(base), base)
        self.assertEqual(read(base | more), base | more)
        for key in more:
            with self.subTest(missing=key):
                self.assertIsNone(read(base | {k: v for k, v in more.items() if k != key}))
        for bad in ({"sessions": "0"}, {"sessions": 6}, {"corrections": "-1"}, {"until": "7"}, {"until": "1e9"},
                    {"folder": "a/b"}, {"folder": ""}, {"folder": "a" * 65}):
            with self.subTest(bad=bad):
                self.assertIsNone(read(base | more | bad))
        waiting = {"end": "awaiting_approval", "run": self.RUN, "plan_size": "small", "plan_hash": self.HASH}
        self.assertEqual(read(waiting), waiting)
        self.assertIsNone(read(waiting | more))
        self.assertIsNone(read({**base, "end": "building", "session": "1" * 32} | more))

    def test_a_mark_that_cannot_be_read_is_neither_replaced_nor_called_gone(self):
        self.mark.mkdir(parents=True)  # opens with an error that is not "missing"
        self.assertEqual(self.write(), src.Refused("io"))
        self.assertIsNone(src.read_trial(self.state, self.BOOT, self.RUN))
        self.assertIs(src.end_trial(self.state, self.RUN, self.BOOT), False)

    def test_the_mark_goes_when_the_child_dies_or_never_starts(self):
        def boom(_argv):
            raise OSError("no")
        self.assertIsNone(self.write())
        self.assertIs(type(self.runs(launch=boom).start(self.RUN)), src.Refused)
        self.assertFalse(self.mark.exists())
        self.assertIsNone(self.write())
        with mock.patch.object(src.threading, "Thread", side_effect=RuntimeError("no thread")):
            self.assertEqual(self.runs().start(self.RUN), src.Refused("spawn_failed"))
        self.assertFalse(self.mark.exists())
        self.assertIsNone(self.write())
        self.assertIs(type(self.runs().start(self.RUN)), str)
        self.children[-1].live = False  # no report at all
        join_watchers()
        self.assertFalse(self.mark.exists())

    def test_reason_of_refusal_reaches_the_row(self):
        runs = self.runs()
        for reason, shown in (("live: closed", "Gerçek çalıştırma henüz kapalı"),
                              ("live: other_slice_running", "Önceki iş yarım kaldı"),
                              ("live: too_large", "Şimdilik yalnız küçük işler gerçekten çalışır"),
                              ("live: some_new_word", src.LIVE_OTHER),
                              (f"live: delivery_unknown: adder-teslim-{self.RUN}",
                               f"Teslim belirsiz: adder-teslim-{self.RUN}")):
            with self.subTest(reason=reason):
                row = self.ended(runs, "failed", reason)
                self.assertEqual((row.state, row.title), ("failed", f"Tarif defteri · {shown}"))
        row = self.ended(runs, "failed", "live: closed", title="x" * 500)
        self.assertEqual(len(row.title), jr.TITLE_CAP)
        self.assertTrue(row.title.endswith(" · Gerçek çalıştırma henüz kapalı"))
        for end, reason in (("failed", None), ("failed", "no_finish"), ("done", "live: closed")):
            with self.subTest(end=end, reason=reason):
                self.assertEqual(self.ended(runs, end, reason).title, "Tarif defteri")

    def test_every_reason_fits_a_title_and_a_folder_name_is_never_a_path(self):
        for text in (*src.LIVE_WHY.values(), src.LIVE_OTHER, src.LIVE_UNKNOWN):
            self.assertTrue(jr._title_ok(text), text)
            self.assertLess(len(text), jr.TITLE_CAP // 2)
        tail = f"-teslim-{self.RUN}"
        self.assertEqual(src.live_why("live: delivery_unknown: " + "x" * 90 + tail),
                         "Teslim belirsiz: " + "x" * 39 + src.ELLIPSIS + tail)
        for more in ("", "C:\\Users\\x" + tail, "a/b" + tail, "x" * 121 + tail, "a\nb" + tail, "adder", "a\u202eb" + tail):
            self.assertEqual(src.live_why("live: delivery_unknown: " + more), src.LIVE_UNKNOWN, more)
        for reason in (None, 7, "", "closed", "Live: closed"):
            self.assertIsNone(src.live_why(reason))

    def test_a_run_gets_the_three_roots_and_none_without_them(self):
        want = [part for flag, name in zip(src.LIVE_FLAGS, "swd") for part in (flag, str(self.dir / name))]
        self.assertIs(type(self.runs(live=tuple(self.dir / name for name in "swd")).start(self.RUN)), str)
        self.assertEqual(self.sent[-1][-6:], want)
        self.assertIs(type(self.runs().start(self.OTHER)), str)
        self.assertFalse(set(src.LIVE_FLAGS) & set(self.sent[-1]))
        for bad in ((self.dir,), (self.dir,) * 4, (None,) * 3, 7):
            with self.subTest(live=bad):
                self.assertEqual(self.runs(live=bad).start(self.RUN), src.Refused("bad argument"))

    def test_neg_the_mark_ends_when_a_start_begins_no_job(self):
        closed = self.runs()
        closed.close_all()
        unregistered = mock.patch.object(self.sources, "begin", return_value=None)
        for word, runs, patch in (("not_available", self.runs(available=lambda: False), contextlib.nullcontext()),
                                  ("closed", closed, contextlib.nullcontext()),
                                  ("no_jobs", self.runs(), unregistered)):
            with self.subTest(word=word), patch:
                self.assertIsNone(self.write())
                self.assertEqual(runs.start(self.OTHER), src.Refused(word))
                self.assertTrue(self.mark.exists())  # the refusal of another job leaves it
                self.assertEqual(runs.start(self.RUN), src.Refused(word))
                self.assertFalse(self.mark.exists())
                self.assertIsNone(self.write(self.OTHER))  # the next job may have one
                src.end_trial(self.state, self.OTHER, self.BOOT)
        self.assertEqual(self.sent, [])

    def test_neg_a_begin_that_raises_is_a_start_that_began_no_job(self):
        runs = self.runs()
        self.assertIsNone(self.write())
        with mock.patch.object(self.sources, "begin", side_effect=OSError("disk")):
            self.assertEqual(runs.start(self.OTHER), src.Refused("no_jobs"))
            self.assertTrue(self.mark.exists())  # the refusal of another job leaves it
            self.assertEqual(runs.start(self.RUN), src.Refused("no_jobs"))
        self.assertFalse(self.mark.exists())
        self.assertEqual(self.sent, [])
        self.assertIs(type(runs.start(self.RUN)), str)  # nothing is left behind that says busy

    def test_neg_a_refused_second_start_leaves_the_mark_of_the_live_run(self):
        ready = [True]
        runs = self.runs(available=lambda: ready[0])
        self.assertIsNone(self.write())
        self.assertIs(type(runs.start(self.RUN)), str)
        self.assertEqual(runs.start(self.RUN), src.Refused("busy"))
        self.assertTrue(self.mark.exists())
        ready[0] = False
        self.assertEqual(runs.start(self.RUN), src.Refused("not_available"))
        self.assertTrue(self.mark.exists())

    def test_neg_a_mark_that_cannot_be_removed_refuses_the_next_live_start(self):
        roots = tuple(self.dir / name for name in "swd")
        runs, held = self.runs(live=roots), [9]
        real = src.end_trial

        def end_trial(state, run_id, boot):
            held[0] -= 1
            return False if held[0] >= 0 else real(state, run_id, boot)
        with mock.patch.object(src, "end_trial", end_trial):
            self.assertIsNone(self.write())
            self.ended(runs, "done")
            self.assertTrue(self.mark.exists())
            self.assertEqual(runs.start(self.RUN, "Tarif defteri"), src.Refused("spawn_failed"))
            self.assertEqual(len(self.sent), 1)  # no second child
            shown = [r for r in self.sources.jobs() if src.LIVE_WHY["trial_left"] in r.title]
            self.assertEqual([r.state for r in shown], ["failed"])
            self.assertIs(type(runs.start(self.OTHER)), str)  # the mark is not for this one
            held[0] = 0
            self.assertIs(type(runs.start(self.RUN)), str)  # removable again
            self.assertFalse(self.mark.exists())

    def test_neg_a_mark_that_opens_but_cannot_be_read_is_not_told_as_removed(self):
        runs, real = self.runs(live=tuple(self.dir / name for name in "swd")), open
        self.assertIsNone(self.write())
        job_id = runs.start(self.RUN, "Tarif defteri")  # HOSTPACK3 F7: a mark that cannot be read starts nothing, so it reads till here
        self.assertIs(type(job_id), str, job_id)

        def torn(path, *args, **kwargs):
            got = real(path, *args, **kwargs)
            if str(path) != str(self.mark):
                return got
            got.close()
            held = mock.MagicMock()
            held.__enter__.return_value.read.side_effect = OSError("a read fault")
            return held
        with mock.patch.object(src, "open", torn, create=True):
            self.assertIs(src.end_trial(self.state, self.RUN, self.BOOT), False)
            (self.state / "work_runs" / f"{job_id}.json").write_text(json.dumps({"end": "done", "runs": [self.RUN]}), encoding="utf-8")
            self.children[-1].live = False
            join_watchers()
            self.assertEqual(self.record(job_id).state, "done")
            self.assertEqual(runs.start(self.RUN), src.Refused("spawn_failed"))
        self.assertTrue(self.mark.exists())

    def test_a_mark_is_tried_a_second_time(self):
        real, tries = src.end_trial, []

        def end_trial(state, run_id, boot):
            tries.append(run_id)
            return len(tries) > 1 and real(state, run_id, boot)
        with mock.patch.object(src, "end_trial", end_trial):
            self.assertIsNone(self.write())
            self.ended(self.runs(), "done")
        self.assertEqual((len(tries), self.mark.exists()), (2, False))


TR = timezone(timedelta(hours=3))


def join_watchers():
    """A hang guard over close_all's own bounded wait: a watcher's last step writes the day journal."""
    for thread in threading.enumerate():
        if thread.name.endswith("(_watch)"):
            thread.join(30)
            if thread.is_alive():
                raise AssertionError("a watcher still runs")


def wall(day, h, m):
    return datetime(2026, 12, day, h, m, tzinfo=TR).timestamp()


def deny_list(test, folder):
    """A temp screen list, so a journal title never depends on the repo's own list."""
    path = pathlib.Path(folder) / "deny.json"
    path.write_text(json.dumps({"version": 1, "shapes": [], "words": ["yasakkelime"]}), encoding="utf-8")
    patch = mock.patch.object(dora_screen, "DENY_PATH", path)
    patch.start()
    test.addCleanup(patch.stop)


class ResumeClickTest(Base):
    """PROJRESUME2: the claim of resume_trial(), with children that only leave a report behind."""

    BOOT, RUN, OTHER, HASH = TrialMarkTest.BOOT, TrialMarkTest.RUN, TrialMarkTest.OTHER, TrialMarkTest.HASH
    ROW = {"run": RUN, "plan_hash": HASH, "size": "medium"}
    ROW2 = {**ROW, "run": OTHER}
    runs, live_runs = TrialMarkTest.runs, TrialMarkTest.live_runs

    def setUp(self):
        Base.setUp(self)  # by name: RowWordsTest borrows this
        self.state, self.children, self.sent = self.dir / "state", [], []
        self.mark = self.state / src.TRIAL_FILE
        self.db = self.dir.joinpath(*src.WORK_DB)
        self.db.parent.mkdir(parents=True, exist_ok=True)
        self.db.touch()
        self.modes, self.hooks = [], {}
        self.reports = {"cut": {"end": "done", "runs": [], "cut": [self.ROW, self.ROW2]},
                        "resume": {"end": "done", "runs": [self.RUN]}}
        patched = mock.patch.object(src, "reviewer_present", return_value=True)
        self.reviewer = patched.start()
        self.addCleanup(patched.stop)
        self.addCleanup(join_watchers)

    def click_runs(self, **more):
        def launch(argv):
            mode = argv[argv.index("--mode") + 1]
            self.modes.append(mode)
            self.hooks.pop(mode, lambda: None)()
            child = Child()
            if mode == "run":
                self.children.append(child)
                return child
            report = pathlib.Path(argv[argv.index("--report") + 1])
            if self.reports[mode] is not None:
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text(json.dumps(self.reports[mode]), "utf-8")
            child.live = False
            return child
        runs = self.live_runs(**{"launch": launch, **more})
        self.addCleanup(runs.close_all)
        return runs

    def refused(self, runs, reason, modes, run=None):
        self.modes.clear()
        self.assertEqual(runs.resume_trial(run or self.RUN), src.Refused(reason))
        self.assertEqual(self.modes, modes)
        self.assertEqual(self.children, [])

    def test_neg_a_click_that_changed_nothing_can_be_made_again(self):
        """Each sure "no" gives the claim back and leaves no mark; then the same service takes the click."""
        runs, good = self.click_runs(), dict(self.reports)
        for bad in ("r", "item-1", None, self.RUN.encode(), self.RUN + "\n"):
            self.assertEqual(runs.resume_trial(bad), src.Refused("bad run id"))
        self.assertEqual(self.modes, [])
        self.reviewer.return_value = False
        self.refused(runs, "no_reviewer", [])
        self.reviewer.return_value = True
        self.reports["cut"] = {"end": "done", "runs": [], "cut": [self.ROW2]}
        self.refused(runs, "not_cut", ["cut"])
        for report in (None, {"end": "failed", "runs": []}, {"end": "done", "runs": []},
                       {"end": "failed", "runs": [], "cut": [self.ROW]}):
            self.reports["cut"] = report
            self.refused(runs, "cut_failed", ["cut"])
        self.reports["cut"] = good["cut"]

        def broken():
            raise OSError("no child")
        self.hooks["cut"] = broken
        self.refused(runs, "spawn_failed", ["cut"])  # the word of the launch, not "nobody knows"
        for end, named, reason in (("busy", [], "lease_held"), ("failed", [], "resume_failed"),
                                   ("unknown_run", [], "resume_failed"), ("busy", [self.RUN], "lease_held"),
                                   ("failed", [self.RUN], "resume_failed")):  # the end counts, not the list
            self.reports["resume"] = {"end": end, "runs": named}
            self.refused(runs, reason, ["cut", "resume"])
            self.assertFalse(self.mark.exists(), end)
        self.reports.update(good)
        self.modes.clear()
        self.assertIs(type(runs.resume_trial(self.RUN)), str)
        self.assertEqual(self.modes, ["cut", "resume", "run"])
        self.assertEqual(json.loads(self.mark.read_bytes())["size"], "medium")

    def test_neg_a_cut_run_keeps_its_first_start(self):
        """V2RESTARTKEEP3: "Devam et" is no first start. Its mark keeps the click, and the child counts from the first
        start in the run's own record (test_work_proc: test_neg_a_resume_after_the_clock_ran_out_starts_nothing)."""
        click = datetime(2026, 12, 31, 14, 16, tzinfo=timezone.utc)
        runs = self.click_runs(start_now=lambda: click + timedelta(hours=5))
        self.assertIs(type(runs.resume_trial(self.RUN, click)), str)
        self.assertEqual(json.loads(self.mark.read_bytes())["at"], "2026-12-31T14:16:00+00:00")
        self.assertEqual(self.modes, ["cut", "resume", "run"])

    def test_neg_the_claim_stays_when_nobody_knows_how_far_it_came(self):
        for name, change in (("no report", lambda: self.reports.update(resume=None)),
                             ("another run", lambda: self.reports.update(resume={"end": "done", "runs": [self.OTHER]})),
                             ("it raises", lambda: None)):
            with self.subTest(name):
                self.reports["resume"] = {"end": "done", "runs": [self.RUN]}
                change()
                runs = self.click_runs()
                raising = mock.patch.object(runs, "_resume_child", side_effect=RuntimeError("after the act"))
                with raising if name == "it raises" else contextlib.nullcontext():
                    self.assertEqual(runs.resume_trial(self.RUN), src.Refused("resume_failed"))
                self.assertFalse(self.mark.exists())
                self.refused(runs, "once", [])
                self.assertEqual(runs.cut_runs(), [self.ROW2])  # and it is not offered again

    def test_neg_nothing_else_starts_while_a_resume_is_on_its_way(self):
        runs, got = self.click_runs(), []

        def others():
            got.extend((runs.open_trial(self.OTHER, self.HASH, "small"), runs.start(self.OTHER), runs.start(self.RUN),
                        runs.resume(self.RUN), runs.drop_trial(self.RUN)))
        self.hooks["cut"] = others  # a second click at this moment: the test with two threads
        self.hooks["resume"] = lambda: (got.append(runs.resume_trial(self.OTHER)), others())
        self.assertIs(type(runs.resume_trial(self.RUN)), str)
        self.assertEqual(got, [*[src.Refused("busy")] * 4, True, *[src.Refused("busy")] * 5, True])
        self.assertEqual(self.modes, ["cut", "resume", "run"])
        self.assertIsNotNone(src.read_trial(self.state, self.BOOT, self.RUN))  # drop_trial took no mark from it

    def test_neg_a_refused_resume_takes_no_mark_of_an_open_trial(self):
        """Only the mark that the call itself wrote ends with it."""
        runs, good = self.click_runs(), dict(self.reports)
        self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small"))
        mark = self.mark.read_bytes()
        self.reviewer.return_value = False
        self.refused(runs, "no_reviewer", [])
        self.reviewer.return_value = True
        self.reports["cut"] = None
        self.refused(runs, "cut_failed", ["cut"])
        self.reports["cut"] = {**good["cut"], "cut": [self.ROW2]}
        self.refused(runs, "not_cut", ["cut"])
        self.reports.update(good)
        with mock.patch.object(src, "write_trial", return_value=src.Refused("io")):
            self.refused(runs, "io", ["cut"])
        self.assertEqual(self.mark.read_bytes(), mark)
        self.assertIs(type(runs.start(self.RUN)), str)  # the start it was made for
        self.children.pop().live = False
        join_watchers()
        self.reports["resume"] = {"end": "failed", "runs": []}
        self.refused(runs, "resume_failed", ["cut", "resume"])
        self.assertFalse(self.mark.exists())  # its own

    def test_neg_a_yes_taken_back_during_a_refused_resume_leaves_no_mark(self):
        runs, got, good = self.click_runs(), [], dict(self.reports)
        for report, reason in ((None, "cut_failed"), ({**good["cut"], "cut": [self.ROW2]}, "not_cut")):
            with self.subTest(reason):
                self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small"))
                self.reports["cut"] = report
                self.hooks["cut"] = lambda: got.append(runs.drop_trial(self.RUN))
                self.refused(runs, reason, ["cut"])
                self.assertFalse(self.mark.exists())
        self.assertEqual(got, [True, True])
        self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small"))
        self.refused(runs, "not_cut", ["cut"])
        self.assertTrue(self.mark.exists())  # an earlier drop does not count for this one

    def test_neg_a_mark_that_was_made_is_never_an_io_error(self):
        """A resume that hears "io" leaves the mark, so none may be there of its own."""
        runs = self.click_runs()
        with mock.patch.object(type(self.mark), "unlink", side_effect=PermissionError("held")):
            self.assertIsNone(src.write_trial(self.state, self.BOOT, self.RUN, self.HASH, "small"))
        self.assertTrue(self.mark.exists())
        self.mark.unlink()
        with mock.patch.object(src.os, "replace", side_effect=PermissionError("held")):
            self.refused(runs, "io", ["cut"])
        self.assertEqual([p.name for p in self.mark.parent.glob(f"{self.mark.name}*")], [])

    def test_neg_a_plain_resume_claims_the_run(self):
        runs, got = self.click_runs(), []
        self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "small"))

        def others():
            got.extend((runs.resume(self.RUN), runs.resume(self.OTHER), runs.resume_trial(self.RUN),
                        runs.resume_trial(self.OTHER), runs.open_trial(self.OTHER, self.HASH, "small"),
                        runs.start(self.OTHER)))
            got.extend((runs.drop_trial(self.RUN), self.mark.exists()))  # that mark is not the resume's
        self.hooks["resume"] = others
        self.assertEqual(runs.resume(self.RUN), self.RUN)
        self.assertEqual(got, [*[src.Refused("busy")] * 6, True, False])
        self.assertEqual(self.modes, ["resume"])
        self.reports["resume"] = {"end": "failed", "runs": []}  # the claim ends with the call, however that ends
        self.assertEqual(runs.resume(self.RUN), src.Refused("resume_failed"))
        with mock.patch.object(runs, "_resume_child", side_effect=RuntimeError("x")), self.assertRaises(RuntimeError):
            runs.resume(self.RUN)
        self.reports["resume"] = {"end": "done", "runs": [self.RUN]}
        self.assertIs(type(runs.resume_trial(self.RUN)), str)

    def test_neg_a_start_that_fails_meanwhile_takes_no_mark_from_a_resume(self):
        ready, got = [True], []
        runs = self.click_runs(available=lambda: ready[0])

        def failing_start():
            ready[0] = False
            got.extend((runs.start(self.RUN), self.mark.exists()))
            ready[0] = True
        self.hooks["resume"] = failing_start
        self.assertIs(type(runs.resume_trial(self.RUN)), str)
        self.assertEqual(got, [src.Refused("not_available"), True])
        self.assertTrue(self.mark.exists())

    def test_neg_an_old_mark_that_stayed_does_not_cost_the_new_one(self):
        runs = self.click_runs()
        self.reports["resume"] = {"end": "failed", "runs": []}
        with mock.patch.object(src, "end_trial", return_value=False):
            self.refused(runs, "resume_failed", ["cut", "resume"])
        self.assertTrue(self.mark.exists())  # it could not be removed
        self.reports["resume"] = {"end": "done", "runs": [self.RUN]}
        self.assertIs(type(runs.resume_trial(self.RUN)), str)
        self.assertIsNotNone(src.read_trial(self.state, self.BOOT, self.RUN))  # the child finds the mark of its click

    def test_neg_a_service_that_closes_or_has_no_folders_resumes_nothing(self):
        self.assertEqual(self.runs().resume_trial(self.RUN), src.Refused("closed"))
        runs = self.click_runs()
        self.hooks["cut"] = lambda: setattr(runs, "_closed", True)
        self.refused(runs, "closed", ["cut"])
        self.refused(runs, "closed", [])
        self.reviewer.reset_mock()
        self.refused(runs, "closed", [])
        self.reviewer.assert_not_called()  # a closed service looks at nothing more
        self.assertEqual(runs.cut_runs(), src.Refused("closed"))
        self.assertFalse(self.mark.exists())

    def test_neg_the_question_refuses_and_is_empty_without_a_ledger(self):
        self.assertEqual(self.click_runs(available=lambda: False).cut_runs(), src.Refused("not_available"))
        with mock.patch.object(type(self.db), "is_file", side_effect=PermissionError):
            self.assertEqual(self.click_runs().cut_runs(), src.Refused("no_db"))
        self.db.unlink()
        self.assertEqual(self.click_runs().cut_runs(), [])
        for state in (object(), None):  # a service without its folders has no question either
            self.assertIs(type(src.WorkRuns(self.sources, self.dir, state, self.BOOT).cut_runs()), src.Refused)
        self.assertEqual(self.modes, [])

    def test_a_run_that_lives_or_went_on_is_not_offered(self):
        runs = self.click_runs()
        self.assertEqual(runs.cut_runs(), [self.ROW, self.ROW2])
        self.assertIs(type(runs.start(self.OTHER)), str)
        self.assertEqual(runs.cut_runs(), [self.ROW])
        self.children.pop().live = False
        join_watchers()
        self.assertIs(type(runs.resume_trial(self.RUN)), str)
        self.children.pop().live = False
        join_watchers()
        self.assertEqual(runs.cut_runs(), [self.ROW2])

    def test_neg_the_report_takes_only_whole_rows(self):
        good = {"end": "done", "runs": [], "cut": [self.ROW]}
        self.assertEqual(src._checked_report(good), good)
        rows = [{**self.ROW, "run": "r"}, {**self.ROW, "plan_hash": "A" * 64}, {**self.ROW, "size": "tiny"},
                {**self.ROW, "size": None}, {**self.ROW, "more": 1}, {"run": self.RUN}, [self.RUN], None]
        for cut in ([row] for row in rows):
            self.assertIsNone(src._checked_report({**good, "cut": cut}), cut)
        for cut in (None, self.ROW, (), "x", [self.ROW] * (src.CUT_CAP + 1)):
            self.assertIsNone(src._checked_report({**good, "cut": cut}), cut)


class PausedStepTest(Base):
    """VZPACK1: again_paused() and stop_paused(), with children that only leave a report behind."""

    BOOT, RUN, OTHER, HASH = TrialMarkTest.BOOT, TrialMarkTest.RUN, TrialMarkTest.OTHER, TrialMarkTest.HASH
    ROW, ROW2 = ResumeClickTest.ROW, ResumeClickTest.ROW2
    runs, live_runs, click_runs = TrialMarkTest.runs, TrialMarkTest.live_runs, ResumeClickTest.click_runs
    DONE = {"end": "done", "runs": [RUN]}
    REASONS = (("the run is not paused", "not_paused"), ("it is stuck for the second time", "stuck_twice"),
               ("the ledger refused the move", "ledger_refused"), ("approval refused: the time is over", "approval refused"),
               ("it was tried again already", "it was tried again already"), ("a word nobody knows", None),
               ("the operator stopped it: now", "the operator stopped it"))

    def setUp(self):
        ResumeClickTest.setUp(self)
        self.reports.update(again=self.DONE, stop=self.DONE)
        (self.state / "work_runs").mkdir(parents=True)  # the "recover" child of each service start makes it

    def again(self, runs, run=None, **more):
        self.modes.clear()
        return runs.again_paused(run or self.RUN, self.HASH, "medium", **more)

    def open_notes(self):
        return [row.text for row in work_inbox.read(self.state / "work_runs", self.RUN)]

    def test_neg_a_bad_run_id_asks_no_child(self):
        runs = self.click_runs()
        for bad in ("r", "item-1", None, 7, [self.RUN], self.RUN.encode(), self.RUN + "\n", "../" + self.RUN):
            self.assertEqual(runs.again_paused(bad, self.HASH, "medium"), src.Refused("bad run id"), bad)
            self.assertEqual(runs.stop_paused(bad), src.Refused("bad run id"), bad)
        self.assertEqual(self.modes, [])

    def test_neg_a_closed_or_not_live_service_asks_no_child(self):
        closed, plain = self.click_runs(), self.runs()
        closed.close_all()
        for runs in (closed, plain):
            self.assertEqual(self.again(runs), src.Refused("closed"))
            self.assertEqual(runs.stop_paused(self.RUN), src.Refused("closed"))
        self.assertEqual(self.modes, [])

    def test_neg_a_sure_no_gives_the_round_back(self):
        """Each refusal has its word, leaves no mark and no open sentence; then the same service takes the answer."""
        runs = self.click_runs()
        self.reviewer.return_value = False
        self.assertEqual((self.again(runs, text="önce tarih"), self.modes), (src.Refused("no_reviewer"), []))
        self.reviewer.return_value = True
        got = self.again(runs, text="x" * (work_inbox.TEXT_CAP + 1))
        self.assertEqual((type(got), self.modes), (src.Refused, []))
        with mock.patch.object(src, "write_trial", return_value=src.Refused("io")):
            self.assertEqual((self.again(runs, text="önce tarih"), self.modes), (src.Refused("io"), []))
        cases = [({"end": "busy", "runs": []}, "lease_held"), ({"end": "unknown_run", "runs": []}, "unknown_run")]
        cases += [({"end": "failed", "runs": [], "reason": why}, word or "resume_failed") for why, word in self.REASONS]
        for report, word in cases:
            with self.subTest(str(report)[:60]):
                self.reports["again"] = report
                self.assertEqual(self.again(runs, text="önce tarih"), src.Refused(word))
                self.assertEqual((self.modes, self.children, self.open_notes()), (["again"], [], []))
                self.assertFalse(self.mark.exists())
        self.reports["again"] = self.DONE
        self.assertIs(type(self.again(runs, text="önce tarih")), str)
        self.assertEqual((self.modes, self.open_notes()), (["again", "run"], ["önce tarih"]))
        self.assertEqual(json.loads(self.mark.read_bytes())["size"], "medium")

    def test_neg_the_round_stays_taken_when_nobody_knows_how_far_it_came(self):
        for name, report in (("no report", None), ("another run", {"end": "done", "runs": [self.OTHER]}),
                             ("no run", {"end": "done", "runs": []}), ("it raises", self.DONE)):
            with self.subTest(name):
                self.reports["again"] = report
                runs = self.click_runs()
                raising = mock.patch.object(runs, "_ask", side_effect=RuntimeError("after the act"))
                with raising if name == "it raises" else contextlib.nullcontext():
                    self.assertEqual(self.again(runs), src.Refused("resume_failed"))
                self.assertFalse(self.mark.exists())
                self.assertEqual((self.again(runs), self.modes, self.children), (src.Refused("once"), [], []))

    def test_neg_two_answers_take_one_round(self):
        """The second caller comes between the claim and the end of the first child."""
        runs, got = self.click_runs(), []
        self.hooks["again"] = lambda: got.extend((
            runs.again_paused(self.RUN, self.HASH, "medium"), runs.again_paused(self.OTHER, self.HASH, "medium"),
            runs.stop_paused(self.RUN), runs.resume_trial(self.OTHER), runs.start(self.OTHER)))
        self.assertIs(type(self.again(runs)), str)
        self.assertEqual(got, [src.Refused("busy")] * 5)
        self.assertEqual((self.modes, len(self.children)), (["again", "run"], 1))
        self.assertEqual(self.again(runs), src.Refused("busy"))  # it runs now
        self.assertEqual(runs.stop_paused(self.RUN), src.Refused("busy"))
        self.assertEqual(self.modes, [])

    def test_the_slot_tells_once_after_every_use(self):
        """AC7ACCEPT4FIX5: a run, the finish door, a stop, one more round, a resume; each also after an error."""
        ready, told, free = [True], [], []
        runs = self.click_runs(available=lambda: ready[0])
        self.reports["resume"] = self.DONE

        def heard(run, report):
            told.append((run, report))
            free.append(runs._resuming is None)  # whoever is told finds the place free
            if len(told) == 1:
                raise RuntimeError("the host is ill")  # its trouble keeps no slot
        runs.on_end(heard)
        uses = {"run": lambda: runs.resume_trial(self.RUN), "again": lambda: self.again(runs),
                "stop": lambda: runs.stop_paused(self.RUN), "resume": lambda: runs.resume(self.RUN),
                "finish": lambda: runs.finish(self.RUN)}

        def once(name, how):
            with self.subTest(f"{name}: {how}"):
                self.assertEqual((told, free), ([(self.RUN, None)], [True]))
                self.assertFalse(runs.lives(self.RUN))
            told.clear()
            free.clear()
        for name in ("run", "again", "stop", "resume"):
            with mock.patch.object(runs, "_ask", side_effect=RuntimeError("after the act")):
                with self.assertRaises(RuntimeError) if name == "resume" else contextlib.nullcontext():
                    self.assertIs(type(uses[name]()), src.Refused)
            once(name, "error")
            runs._resumed.clear()  # "once" after an unknown outcome is not the matter here
            runs._again.clear()
        for name in ("stop", "resume"):
            self.assertEqual(uses[name](), self.RUN)
            once(name, "good")
        for name in ("run", "again"):  # its child said yes, and then no job began
            mode = "resume" if name == "run" else "again"
            self.hooks[mode] = lambda: ready.__setitem__(0, False)
            self.assertIs(type(uses[name]()), src.Refused)
            once(name, "no job")
            ready[0] = True
        runs._resumed.clear()  # once per service is a rule of its own
        runs._again.clear()
        for name in ("run", "again", "finish"):  # a job began: its own end is the one word
            self.assertIs(type(got := uses[name]()), str, (name, got))
            self.assertEqual((told, runs.lives(self.RUN), runs._resuming), ([], True, None), name)
            self.children[-1].live = False
            join_watchers()
            once(name, "the job ended")

    def test_the_slot_tells_when_its_job_ended_before_it_was_given_back(self):
        runs, told = self.click_runs(), []
        runs.on_end(lambda run, report: told.append((report is None, runs._resuming is None)))
        for name, use in (("run", lambda: runs.resume_trial(self.RUN)), ("again", lambda: self.again(runs))):
            with self.subTest(name):
                told.clear()
                real = runs._start

                def quick(*a, **k):
                    job = real(*a, **k)
                    self.children[-1].live = False
                    join_watchers()
                    return job
                with mock.patch.object(runs, "_start", quick):
                    self.assertIs(type(use()), str)
                self.assertEqual(told[-1], (True, True))  # a run put off by the slot hears of it
                self.assertEqual(len(told), 2)

    def test_a_dropped_mark_tells_once_and_never_for_a_run_at_work(self):
        runs, told = self.click_runs(), []
        runs.on_end(lambda *a: told.append(a))
        self.assertIsNone(runs.open_trial(self.RUN, self.HASH, "medium"))
        with mock.patch.object(src, "end_trial", return_value=False):
            self.assertFalse(runs.drop_trial(self.RUN))
        self.assertEqual(told, [])  # the mark is still there
        self.assertTrue(runs.drop_trial(self.RUN))
        self.assertEqual(told, [(self.RUN, None)])
        told.clear()
        self.assertIs(type(runs.finish(self.RUN)), str)
        self.assertTrue(runs.drop_trial(self.RUN))
        self.assertEqual(told, [])
        self.children[-1].live = False
        join_watchers()
        self.assertEqual(told, [(self.RUN, None)])

    def test_neg_a_stop_says_it_ended_only_when_its_child_did(self):
        runs = self.click_runs()
        cases = [(None, "stop_failed"), ({"end": "done", "runs": []}, "stop_failed"),
                 ({"end": "done", "runs": [self.OTHER]}, "stop_failed"), ({"end": "busy", "runs": []}, "lease_held"),
                 ({"end": "unknown_run", "runs": []}, "unknown_run")]
        cases += [({"end": "failed", "runs": [], "reason": why}, word or "stop_failed") for why, word in self.REASONS]
        for report, word in cases:
            with self.subTest(str(report)[:60]):
                self.reports["stop"] = report
                self.assertEqual(runs.stop_paused(self.RUN), src.Refused(word))
        with mock.patch.object(runs, "_ask", side_effect=RuntimeError("after the act")):
            self.assertEqual(runs.stop_paused(self.RUN), src.Refused("stop_failed"))
        self.reports["stop"] = self.DONE
        self.modes.clear()
        self.assertEqual(runs.stop_paused(self.RUN), self.RUN)  # it may be asked again after a refusal
        self.assertEqual((self.modes, self.children, self.mark.exists()), (["stop"], [], False))

    def test_a_stop_may_run_beside_another_job_but_not_twice_at_once(self):
        runs, got = self.click_runs(), []
        self.assertIsNone(runs.open_trial(self.OTHER, self.HASH, "small"))
        self.assertIs(type(runs.start(self.OTHER)), str)
        self.hooks["stop"] = lambda: got.append(runs.stop_paused(self.RUN))
        self.assertEqual(runs.stop_paused(self.RUN), self.RUN)
        self.assertEqual((got, self.modes), ([src.Refused("busy")], ["run", "stop"]))


class SavedBriefTest(Base):
    """VZPACK1: what a row reads from the saved brief, and that a bad file is only "not known"."""

    def put(self, **more):
        path = self.dir / "brief.json"
        got = {"goal": "tarif  saklamak\nve bulmak", "users": "ben", "platform": "Windows",
               "target_location": str(self.dir / "tarif"), "definition_of_done": "tarif aranıyor", "constraints": "yok",
               "out_of_scope": "bulut", "data_sensitivity": "düşük", "outgoing_or_money": False, **more}
        path.write_text(json.dumps(got), "utf-8")
        return path

    def test_neg_a_brief_that_cannot_be_read_says_nothing(self):
        path = self.dir / "brief.json"
        self.assertIsNone(src.brief_goal(path))  # not there
        self.assertIsNone(src.brief_folder(path))
        for raw in (b"", b"[]", b"null", b"7", b"{", b"\xff", b'{"goal": 7}', b'{"target_location": ["tarif"]}'):
            path.write_bytes(raw)
            self.assertIsNone(src.brief_goal(path), raw)
            self.assertIsNone(src.brief_folder(path), raw)
        self.put(constraints="x" * src.BRIEF_CAP)
        self.assertIsNone(src.brief_goal(path))
        self.assertIsNone(src.brief_folder(path))

    def test_neg_a_folder_that_is_no_plain_local_path_is_not_named(self):
        for target in ("tarif", "\\\\server\\share\\tarif", "", None):
            self.assertIsNone(src.brief_folder(self.put(target_location=target)), target)

    def test_a_good_brief_names_its_goal_and_folder(self):
        path = self.put()
        self.assertEqual(src.brief_goal(path), "tarif saklamak ve bulmak")
        self.assertEqual(src.brief_folder(path), str(self.dir / "tarif"))
        self.assertEqual(len(src.brief_goal(self.put(goal="a" * 300))), 80)


class DayJournalTest(unittest.TestCase):
    """AC9JOURNALWIRE1: ended jobs go to the day journal; day_rows gives each job of the day once."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name) / "state"
        self.dir.mkdir()
        deny_list(self, tmp.name)
        self.now = wall(17, 9, 0)
        self.sources = self.make()

    def make(self):
        got = src.make(self.dir, clock=lambda: self.now)
        self.assertIsInstance(got, src.Sources)
        return got

    def job(self, text, ok=True, sources=None):
        sources = sources or self.sources
        job_id = sources.begin("send_to_phone", text, stoppable=True)
        self.assertIsInstance(job_id, str)
        self.assertIsNone(sources.end(job_id, ok))
        return job_id

    def rows(self, sources=None, at=None):
        got = (sources or self.sources).day_rows(at or wall(17, 21, 30))
        self.assertIsInstance(got, list)
        return [(title, state) for title, state, _started, _ended in got]

    def stored(self):
        got = job_day.load(self.dir, wall(17, 21, 30))
        self.assertIsInstance(got, list)
        return [(title, state) for title, state, _started, _ended in got]

    def restarted(self, at=None):
        """A new service over the same day files, as a restart makes it."""
        sources = self.make()
        self.assertIsNone(sources.read_before(at or wall(17, 21, 30)))
        return sources

    def test_neg_a_running_record_of_yesterday_is_no_finished_job(self):  # HOSTPACK6FIX
        self.now = wall(16, 9, 0)
        done = self.job("rapor")
        start = int(wall(16, 9, 0) * 1000)
        row = {"kind": "work_run", "title": "yarıda", "state": "running", "started": start, "ended": None}
        file = next(self.dir.glob("job_day-*.jsonl"))
        with open(file, "a", encoding="utf-8", newline="") as day:
            for n, state in enumerate(("running", "queued")):
                day.write(json.dumps({"id": "work_run-" + str(n) * 16, **row, "state": state}) + "\n")
        self.now = wall(17, 9, 0)
        rows = src._stored(self.dir, wall(17, 21, 30))
        self.assertEqual(3, len(rows))  # the journal is readable and holds the two rows that never ended
        self.assertEqual([done], [job.id for job in self.restarted().finished_before()])

    def test_neg_a_held_job_is_listed_once(self):  # HOSTPACK6FIX
        job_id, other = "brain_turn-1", self.job("rapor")
        sources = self.make()
        sources.recovered({"in:pc:abc": job_id})
        self.assertIsNone(sources.read_before(wall(17, 21, 30)))
        self.assertIn(job_id, [job.id for job in sources.jobs()])  # this run has the row, and the day has it too
        self.assertEqual([other], [job.id for job in sources.finished_before()])
        self.assertEqual({other, job_id}, {job.id for job in self.restarted().finished_before()})  # the next run has none

    def test_neg_a_doubled_record_is_listed_once(self):  # HOSTPACK6FIX
        run, other = "item-" + "1" * 16, "item-" + "2" * 16
        self.sources.recovered_work([run, other])
        sources = self.restarted()
        old = {job.title: job.id for job in sources.finished_before()}
        self.assertEqual({run, other}, set(old))
        sources.recovered_work([run])  # a later job of the same run: a new id
        self.assertNotIn(old[run], [job.id for job in sources.jobs()])
        self.assertEqual([old[other]], [job.id for job in sources.finished_before()])
        sources.own_row = lambda key: key == old[other][:26]  # the other run has its own row in the window
        self.assertEqual([], sources.finished_before())

    def test_neg_dictation_and_speech_are_no_line_of_the_day(self):
        self.job("rapor")
        for kind in ("dictation", "speech"):
            for ok in (True, False):
                with self.subTest(kind, ok=ok):
                    job_id = self.sources.begin(kind, kind, stoppable=False)
                    self.assertEqual(self.rows(), [("rapor", "done")])  # running: no line either
                    self.assertIsNone(self.sources.end(job_id, ok))
                    self.assertEqual({j.id: j.state for j in self.sources.jobs()}[job_id], "done" if ok else "failed")
                    self.assertEqual((self.stored(), self.rows()), ([("rapor", "done")],) * 2)
        self.assertEqual(self.rows(self.make()), [("rapor", "done")])

    def test_neg_a_text_send_is_no_line_of_the_day(self):
        """JOBFAULTS1: the delivery of a text is a job of the list, never a line of the day, with a journal and
        without; a failed one stays in the list; the answer to a button press is no job at all."""
        plain = self.make()
        plain._journal = None  # a source not built by make()
        for sources in (self.sources, plain):
            with self.subTest(journal=sources._journal is not None):
                self.job("rapor", sources=sources)
                client = Client()
                sends = src.PhoneSends(client, sources)
                self.assertIsInstance(sends.call("sendMessage", {"text": "gizli"}), Ok)
                refused = type("Refused", (), {})()
                self.assertIs(src.PhoneSends(Client(refused), sources).call("sendMessage", {}), refused)
                self.assertEqual([(j.title, j.state) for j in sources.jobs()],
                                 [("rapor", "done"), ("Telefona mesaj", "done"), ("Telefona mesaj", "failed")])
                self.assertEqual(self.rows(sources), [("rapor", "done")])
                self.assertIsInstance(sends.call("answerCallbackQuery", {"callback_query_id": "1"}), Ok)
                self.assertEqual(client.calls, ["sendMessage", "answerCallbackQuery"])
                self.assertEqual(len(sources.jobs()), 3)  # the button answer began nothing
                self.assertEqual(self.rows(sources), [("rapor", "done")])
        self.assertEqual(self.stored(), [("rapor", "done")])  # nothing of the texts reached the file
        self.assertEqual(self.rows(self.make()), [("rapor", "done")])
        with mock.patch.object(job_day, "_write", side_effect=OSError("disk")) as write:
            src.PhoneSends(Client(), self.sources).call("sendMessage", {})
            self.assertEqual((write.call_count, self.sources._late), (0, {}))  # and none waits for it

    def test_neg_a_running_text_send_is_no_line_either(self):
        """A text on its way is in the list and not in the day; a pruned one leaves no mark behind."""
        seen = []

        class Slow(Client):
            def call(inner, method, body):
                seen.append(([j.title for j in self.sources.jobs() if j.state == "running"], self.rows()))
                return Ok()

        src.PhoneSends(Slow(), self.sources).call("sendMessage", {})
        self.assertEqual(seen, [(["Telefona mesaj"], [])])
        for n in range(jr.DONE_LIMIT + 1):
            src.PhoneSends(Client(), self.sources).call("sendMessage", {})
        with self.sources._lock:
            self.sources._prune()
            self.assertLessEqual(self.sources._talk, set(self.sources._jobs))

    def test_a_sent_picture_is_a_turkish_line(self):
        """A picture or a file sent is a line of the day under its short Turkish title; any other method keeps its
        own name in the one fixed form; a failed send is a line that says so."""
        sends = src.PhoneSends(Client(), self.sources)
        for method in ("sendPhoto", "sendDocument", "sendVoice"):
            self.assertIsInstance(sends.call(method, {"caption": "gizli"}), Ok)
        with self.assertRaises(OSError):
            src.PhoneSends(Client(boom=True), self.sources).call("sendPhoto", {})
        want = [("Telefona resim", "done"), ("Telefona dosya", "done"), ("Telefona gönderim: sendVoice", "done"),
                ("Telefona resim", "failed")]
        self.assertEqual([(j.title, j.state) for j in self.sources.jobs()], want)
        self.assertEqual((self.rows(), self.stored()), (want, want))
        self.assertEqual(self.rows(self.make()), want)
        self.assertEqual(src.SEND_TITLES, {"sendMessage": "Telefona mesaj", "sendPhoto": "Telefona resim",
                                           "sendDocument": "Telefona dosya"})

    def test_neg_talk_kinds_do_not_wait_for_the_journal(self):
        with mock.patch.object(job_day, "_write", side_effect=OSError("disk")) as write:
            for kind in ("dictation", "speech"):
                self.assertIsNone(self.sources.end(self.sources.begin(kind, kind, stoppable=False), True))
            self.assertEqual((write.call_count, self.sources._late), (0, {}))

    def test_neg_talk_kinds_are_no_line_without_a_journal(self):
        plain = self.make()
        plain._journal = None  # a source not built by make()
        for kind in ("dictation", "speech", "send_to_phone"):
            self.assertIsInstance(plain.begin(kind, kind, stoppable=True), str)
        self.assertEqual(len(plain.jobs()), 3)
        self.assertEqual(self.rows(plain), [("send_to_phone", "running")])

    def test_old_talk_row_in_the_file_is_still_read(self):
        old = jr.make_job("dictation-old", "dictation", "dictation", "done", None, False, int(self.now * 1000),
                          int(self.now * 1000))
        self.assertIs(type(old), jr.Job)
        self.assertNotIsInstance(job_day.append(self.dir, old, self.now), job_day.Refused)
        self.assertEqual(self.rows(), [("dictation", "done")])

    def test_the_other_kinds_are_still_written(self):
        kinds = ("brain_turn", "send_to_phone", "phone_media", "work_run")
        for kind in kinds:
            self.now += 1
            self.assertIsNone(self.sources.end(self.sources.begin(kind, kind, stoppable=True), True))
        self.assertEqual(self.stored(), [(kind, "done") for kind in kinds])
        self.assertEqual(self.rows(), self.stored())

    def test_neg_journal_write_error_does_not_break_job(self):
        with mock.patch.object(job_day, "_write", side_effect=OSError("disk")) as write:
            job_id = self.job("rapor")
            self.assertEqual(write.call_count, 1)
        self.assertEqual([(j.id, j.state) for j in self.sources.jobs()], [(job_id, "done")])
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.rows(), [("rapor", "done")])  # not in the file, so counted from memory
        self.job("ikinci")  # the next write works again
        self.assertEqual(sorted(self.rows()), [("ikinci", "done"), ("rapor", "done")])

    def test_neg_blocked_journal_path_refuses_rows_not_the_job(self):
        (self.dir / "job_day-2026-12-17.jsonl").mkdir()
        self.job("rapor")
        self.assertEqual([j.state for j in self.sources.jobs()], ["done"])
        self.assertIsInstance(self.sources.day_rows(wall(17, 21, 30)), src.Refused)

    def test_neg_bad_wall_is_refused(self):
        self.job("rapor")
        each(self, [v for v in HOSTILE_NUMBERS if type(v) is not int and type(v) is not float] + [None, "x", True,
             float("nan"), float("inf"), 10 ** 30], lambda v: self.assertIsInstance(self.sources.day_rows(v), src.Refused))

    def test_stopped_job_recorded(self):
        job_id = self.sources.begin("send_to_phone", "gönderi", stoppable=True)
        self.sources.stop(job_id)  # no end() call follows
        self.assertEqual([j.state for j in self.sources.jobs()], ["stopped"])
        self.assertEqual(self.stored(), [("gönderi", "stopped")])
        self.assertEqual(self.rows(self.make()), [("gönderi", "stopped")])

    def test_only_ended_jobs_are_recorded(self):
        job_id = self.sources.begin("send_to_phone", "gönderi", stoppable=True)
        self.assertIsNone(self.sources.sending(job_id))
        self.sources.stop(job_id)  # already sent: the stop fails and the job runs on
        self.assertEqual([j.state for j in self.sources.jobs()], ["stop_failed"])
        self.assertEqual((self.stored(), self.rows()), ([], [("gönderi", "stop_failed")]))
        self.assertIsNone(self.sources.end(job_id, True))
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(self.rows(), self.stored())

    def test_recovered_rows_are_recorded(self):
        self.assertEqual(self.sources.recovered({"in:pc:abc": "brain_turn-1"}), 1)
        self.assertEqual(self.sources.recovered_work(["r1"]), 1)
        self.assertEqual([state for _title, state in self.stored()], ["unknown_outcome"] * 2)
        self.assertEqual(self.rows(), self.stored())
        self.assertEqual(self.rows(self.make()), self.stored())

    def test_neg_a_cut_row_is_hidden_only_while_the_run_has_another_one(self):  # LIVEROWS1
        self.sources.run_titles = {"r1": "Defteri düzenle"}
        self.assertEqual(self.sources.recovered_work(["r1", "r2"]), 2)
        both = [("Defteri düzenle", "unknown_outcome"), ("İş", "unknown_outcome")]  # never the raw id of r2

        def rows():
            return [(job.title, job.state) for job in self.sources.jobs()]

        def broken(_key):
            raise RuntimeError("no answer")
        self.assertEqual(rows(), both)
        keys = []
        for answer in (None, False, "yes", 1):  # only an exact True hides
            with self.subTest(answer=answer):
                self.sources.own_row = lambda key, answer=answer: keys.append(key) or answer
                self.assertEqual(rows(), both)
        self.assertTrue(all(key.startswith("work_run-") and key.endswith("-") for key in keys), keys[:2])
        self.sources.own_row = broken
        self.assertEqual(rows(), both)
        self.sources.own_row = lambda key: key == keys[0]
        self.assertEqual(rows(), both[1:])
        self.sources.own_row = lambda _key: False
        self.assertEqual(rows(), both)  # the run's own row is gone: the record is seen again
        self.assertIsInstance(self.sources.begin("work_run", "r2", stoppable=True, shown="yeni"), str)
        self.assertEqual(rows(), [both[0], ("yeni", "running")])  # a later job of the same run is its one row

    def test_neg_the_day_keeps_a_hidden_cut_row(self):  # LIVEROWS1
        plain = src.Sources(self.sources._engine, lambda: self.now)  # no journal: the day reads memory
        self.assertEqual(plain.recovered_work(["r1"]), 1)
        plain.own_row = lambda _key: True
        self.assertEqual(plain.jobs(), [])
        self.assertEqual(self.rows(plain), [("r1", "unknown_outcome")])

    def test_running_job_and_subclass_rows_stay_in_the_rows(self):
        extra = jr.make_job("conv:1", "conveyor_slice", "hat", "running", None, False, int(self.now * 1000), None)
        self.assertIs(type(extra), jr.Job)

        class More(src.Sources):
            def _conv_jobs(self):  # the hook conv_job_source fills
                return [extra]
        more = object.__new__(More)
        vars(more).update(vars(self.sources))  # what conv_job_source.attach does
        self.job("biten", sources=more)
        self.assertIsInstance(more.begin("send_to_phone", "süren", stoppable=True), str)
        self.assertEqual(self.rows(more), [("biten", "done"), ("süren", "running"), ("hat", "running")])

    def test_sources_without_a_journal_write_nothing(self):
        engine = self.sources._engine
        plain = src.Sources(engine, lambda: self.now)
        self.job("rapor", sources=plain)
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.rows(plain), [("rapor", "done")])
        self.assertEqual(plain._late, {})  # nothing will ever take it, so nothing waits

    def test_saved_ids_are_pruned_with_the_records(self):
        for n in range(jr.DONE_LIMIT + 5):
            self.job(f"iş {n}")
        self.assertEqual(self.sources._saved, {j.id for j in self.sources.jobs()})
        self.assertEqual(len(self.sources._saved), jr.DONE_LIMIT)
        self.assertEqual(len(self.rows()), jr.DONE_LIMIT + 5)

    def test_broken_clock_at_the_end_still_records(self):
        job_id = self.sources.begin("send_to_phone", "rapor", stoppable=True)
        self.now = float("nan")
        self.assertIsNone(self.sources.end(job_id, True))
        self.assertEqual(self.stored(), [("rapor", "done")])

    def test_refused_title_is_not_written_to_disk(self):
        self.job("yasakkelime")
        self.assertEqual(self.stored(), [("", "done")])
        self.assertNotIn(b"yasakkelime", (self.dir / "job_day-2026-12-17.jsonl").read_bytes())

    def test_race_job_that_ends_during_the_read_is_not_lost(self):
        """CK10: the reader (phone thread) and an ending job (worker); the file and the memory are one moment."""
        job_id = self.sources.begin("send_to_phone", "rapor", stoppable=True)
        real, threads = src._stored, []

        def stored(folder, at):
            got = real(folder, at)
            threads.append(threading.Thread(target=self.sources.end, args=(job_id, True)))
            threads[0].start()
            threads[0].join(0.3)  # held back by the lock; were it not, the job would now be in neither place
            return got
        with mock.patch.object(src, "_stored", stored):
            self.assertEqual(self.rows(), [("rapor", "running")])
        threads[0].join(30)
        self.assertEqual(self.rows(), [("rapor", "done")])

    def test_race_every_job_is_counted_once_while_jobs_end(self):
        ids = [self.sources.begin("send_to_phone", f"iş {n}", stoppable=True) for n in range(12)]
        go = threading.Barrier(3)

        def end(part):
            go.wait(30)
            for job_id in part:
                self.sources.end(job_id, True)
        threads = [threading.Thread(target=end, args=(ids[n::2],)) for n in range(2)]
        for thread in threads:
            thread.start()
        go.wait(30)
        want = sorted(f"iş {n}" for n in range(12))
        while any(t.is_alive() for t in threads):
            self.assertEqual(sorted(title for title, _state in self.rows()), want)
        self.assertEqual(sorted(self.rows()), [(title, "done") for title in want])
        self.assertIn("Bugün 12 iş: 12 bitti", day_summary.summarize_at(
            self.sources.day_rows(wall(17, 21, 30)), wall(17, 21, 30)))

    def failing(self):
        return mock.patch.object(job_day, "_write", side_effect=OSError("disk"))

    def test_every_recovered_job_is_journalled_before_the_cap(self):
        """CDX F1: 25 turns and 25 runs recovered at one start; memory keeps the newest 20 of each call."""
        count = jr.DONE_LIMIT + 5
        turns = {f"in:pc:{n:04x}": f"brain_turn-{n}" for n in range(count)}
        self.assertEqual(self.sources.recovered(turns), jr.DONE_LIMIT)
        self.assertEqual(len(self.rows()), count)
        self.assertEqual(self.sources.recovered_work([f"r{n}" for n in range(count)]), jr.DONE_LIMIT)
        self.assertEqual([j.title for j in self.sources.jobs()], [f"r{n}" for n in range(5, count)])
        self.assertEqual((len(self.rows()), len(self.rows(self.make()))), (2 * count, 2 * count))

    def test_unsaved_ended_jobs_are_never_lost(self):
        """CDX F2a, CLREV F2: more ended jobs than memory holds while the disk refuses, then it works again."""
        want = sorted((f"iş {n}", "done") for n in range(jr.DONE_LIMIT + 5))
        with self.failing():
            for title, _state in want:
                self.job(title)
            self.assertEqual(len(self.sources.jobs()), jr.DONE_LIMIT)
            self.assertEqual(sorted(self.rows()), want)
        self.assertEqual(self.stored(), [])
        self.job("son")
        self.assertEqual(self.sources._late, {})  # every unsaved one is written with the next end
        self.assertEqual(sorted(self.rows()), sorted(want + [("son", "done")]))
        self.assertEqual(len(self.stored()), jr.DONE_LIMIT + 6)  # all that waited, then "son"

    def test_unsaved_recovered_jobs_are_never_lost(self):
        count = jr.DONE_LIMIT + 5
        with self.failing():
            self.sources.recovered_work([f"r{n}" for n in range(count)])
            self.assertEqual(sorted(self.rows()), sorted((f"r{n}", "unknown_outcome") for n in range(count)))

    def test_neg_refusing_journal_costs_one_retry_per_ended_job(self):
        """Each try may wait for the journal's lock: an ended job makes its own try and one for the waiting rows of
        the day, not one per row."""
        count = 2 * jr.DONE_LIMIT + 5
        with self.failing() as write:
            for n in range(count):
                self.job(f"iş {n}")
            write.reset_mock()
            self.job("son")
            self.assertEqual(write.call_count, 2)
            self.assertEqual(len(self.rows()), count + 1)

    def test_neg_late_retry_into_an_expired_day_is_counted_nowhere_and_removed_by_the_next_end(self):
        """CDX FIX2 F9: the file of 17 December refuses for days, so the retry writes that end on the 20th.

        The end is never dropped by the clock (series rule), so its old day file comes back until the next write."""
        old, day = pathlib.Path(job_day._path(self.dir, "2026-12-17")), wall(20, 21, 30)
        real = job_day._write

        def write(path, line):
            return jr.Refused("io") if str(path) == str(old) else real(path, line)
        with mock.patch.object(job_day, "_write", write):
            self.job("eski")
            self.now = wall(20, 9, 0)
            for n in range(jr.DONE_LIMIT):  # pushes "eski" out of the job list
                self.job(f"iş {n}")
        self.assertEqual([j.title for j in self.sources._late.values()], ["eski"])
        with mock.patch.object(job_day, "_write", side_effect=real) as spy:
            self.job("yeni")
        self.assertEqual(self.sources._late, {})
        self.assertEqual([str(c.args[0]) for c in spy.call_args_list if b'"title":"eski"' in c.args[1]],
                         [str(old)])  # the late retry made the expired file
        self.assertFalse(old.exists())  # and the line of "yeni" behind it removed it
        for sources in (self.sources, self.make()):
            self.assertNotIn(("eski", "done"), self.rows(sources, day))
        self.assertIn(f"Bugün {jr.DONE_LIMIT + 1} iş", day_summary.summarize_at(self.sources.day_rows(day), day))
        self.job("sonraki")
        self.assertFalse(old.exists())
        self.assertIn(f"Bugün {jr.DONE_LIMIT + 2} iş", day_summary.summarize_at(self.sources.day_rows(day), day))

    def test_neg_expired_day_file_is_gone_once_every_late_end_is_written(self):
        """F9 with more than one old end: all are written before the next end, whose own line removes the file."""
        old, day = pathlib.Path(job_day._path(self.dir, "2026-12-17")), wall(20, 21, 30)
        with self.failing():
            for n in range(3):
                self.job(f"eski {n}")
        self.now, back = wall(20, 9, 0), 0
        for n in range(1, jr.DONE_LIMIT + 2):
            self.job(f"iş {n}")
            back += old.exists()
            self.assertIn(f"Bugün {n} iş", day_summary.summarize_at(self.sources.day_rows(day), day))
        self.assertEqual((back, old.exists(), self.sources._late), (0, False, {}))

    def test_neg_one_refused_write_then_restart_loses_no_job(self):
        """CDX PSR2 F1: the next recorded end writes the refused one first, not only once it leaves memory."""
        with self.failing():
            first = self.job("ilk")
        second = self.job("ikinci")
        want = [("ilk", "done"), ("ikinci", "done")]
        self.assertEqual(self.stored(), want)
        self.assertEqual((self.sources._late, self.sources._saved), ({}, {first, second}))
        self.assertEqual((self.rows(), self.rows(self.make())), (want, want))

    def test_neg_the_unsaved_list_is_capped(self):
        """CDX PSR2 F4: past UNSAVED_CAP the oldest falls out, with one warning that names no title."""
        with self.failing():
            ids = [self.job(f"gizli {n}") for n in range(200)]
            self.assertEqual(list(self.sources._late), ids)
            with self.assertLogs("jarvis.job_sources", "WARNING") as logs:
                ids.append(self.job("gizli son"))
        self.assertEqual(list(self.sources._late), ids[1:])
        self.assertEqual(len(logs.output), 1)
        self.assertIn(ids[0], logs.output[0])
        self.assertNotIn("gizli", logs.output[0])
        self.job("yeni")
        self.assertEqual((self.sources._late, len(self.stored())), ({}, 201))

    def test_neg_a_refused_write_keeps_the_list_and_its_order(self):
        with self.failing():
            ids = [self.job(f"job {n}") for n in range(3)]
        real = job_day._write

        def write(path, line):  # one row is refused for its own sake; the ones behind it still go
            return jr.Refused("too large") if b"job 0" in line or b"job 2" in line else real(path, line)
        with mock.patch.object(job_day, "_write", write):
            self.job("job 3")
        self.assertEqual(list(self.sources._late), [ids[0], ids[2]])
        self.assertEqual(self.stored(), [("job 1", "done"), ("job 3", "done")])

    def test_neg_a_newer_end_with_a_refused_write_drops_the_older_waiting_one(self):
        """CDX PSR2 F1: the older end of the run must not land behind the newer line, however far that one got."""
        self.now = wall(18, 0, 1)
        self.job_run("r1", True, self.sources)
        self.now = wall(17, 23, 58)
        with self.failing():
            old = self.job_run("r1", True, self.sources)
        self.now = wall(17, 23, 59)
        real, shut = job_day._write, str(job_day._path(self.dir, self.file_days()[1]))
        with mock.patch.object(job_day, "_write",
                               lambda path, line: jr.Refused("io") if str(path) == shut else real(path, line)):
            new = self.job_run("r1", False, self.sources)
        self.assertNotIn(old, self.sources._late)
        self.assertEqual(list(self.sources._late), [new])
        self.job("son")
        for sources in (self.sources, self.make()):
            for at in (wall(17, 23, 59), wall(18, 21, 30)):
                self.assertIn(("r1", "failed"), self.rows(sources, at))
        self.assertIn('"state":"failed"', self.lines(self.file_days()[1])[-1])

    def test_write_unsaved_keeps_its_timeout_and_says_what_waits(self):
        with self.failing():
            ids = [self.job("ilk"), self.job("ikinci")]
            self.assertIs(self.sources.write_unsaved(5.0), False)
        for timeout in (0.0, -1.0):
            self.assertIs(self.sources.write_unsaved(timeout), False)
        self.assertEqual((list(self.sources._late), self.stored()), (ids, []))
        held, go, got = threading.Event(), threading.Event(), []

        def hold():
            with self.sources._lock:
                held.set()
                go.wait(300)  # longer than both joins below: a caller that waits for the lock never answers
        self.addCleanup(go.set)
        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.assertTrue(held.wait(30))
        for timeout in (0.0, -1.0):  # a lock wait of -1 would be one without an end
            caller = threading.Thread(target=lambda t=timeout: got.append(self.sources.write_unsaved(t)), daemon=True)
            caller.start()
            caller.join(30)
        self.assertEqual((got, self.stored()), ([False, False], []))
        go.set()
        holder.join(30)
        self.assertIs(self.sources.write_unsaved(30.0), True)
        self.assertEqual(self.stored(), [("ilk", "done"), ("ikinci", "done")])
        self.assertEqual((self.sources._late, self.sources._saved), ({}, set(ids)))
        self.assertIs(self.make().write_unsaved(5.0), True)

    def test_bad_timeout_refused(self):
        with self.failing():
            job_id = self.job("rapor")
        for timeout in (None, True, "5", b"5", [], {}, 1j, float("nan"), float("inf"), 10**400,
                        src.CLOSE_TIMEOUT_CAP + 1):
            with self.subTest(timeout=timeout):
                self.assertEqual(self.sources.write_unsaved(timeout), src.Refused("bad_timeout"))
        for timeout in (float("-inf"), -10**400):  # below zero is no wait, however far
            self.assertIs(self.sources.write_unsaved(timeout), False)
        self.assertEqual((list(self.sources._late), self.stored()), ([job_id], []))
        self.assertIs(self.sources.write_unsaved(src.CLOSE_TIMEOUT_CAP), True)

    def waiting_jobs(self):
        """One waiting job of each path to the journal: a run reads the day file first, a send only appends."""
        with self.failing():
            return [self.job("rapor"), self.job_run("r1", True, self.sources)]

    def test_deadline_covers_registry_lock(self):
        """Another process holds the day file: the stop gives up at its own deadline, not after LOCK_WAIT_S."""
        ids, clock = self.waiting_jobs(), mock.Mock(now=100.0)

        def sleep(seconds):
            clock.now += seconds

        def locking(fd, mode, size):
            if mode and clock.held:
                raise PermissionError(13, "held")
        fake_time = mock.Mock(monotonic=lambda: clock.now, sleep=sleep)
        fake = mock.Mock(LK_UNLCK=0, LK_NBLCK=2, locking=locking)
        with mock.patch.object(src, "time", fake_time), mock.patch.object(jr, "time", fake_time), \
                mock.patch.object(jr, "msvcrt", fake):
            for order in (ids, ids[::-1]):  # each path is the one that waits once
                self.sources._late = {i: self.sources._late[i] for i in order}
                clock.held, start = True, clock.now
                self.assertIs(self.sources.write_unsaved(5.0), False)
                self.assertGreaterEqual(clock.now, start + 5.0)
                self.assertLess(clock.now, start + 5.1)
                self.assertEqual(list(self.sources._late), order)
            start = clock.now
            self.assertIs(self.sources.write_unsaved(60.0), False)
            self.assertGreaterEqual(clock.now, start + jr.LOCK_WAIT_S)  # a later deadline makes no wait longer
            self.assertLess(clock.now, start + jr.LOCK_WAIT_S + 0.1)
            start = clock.now
            self.job("sonra")  # outside write_unsaved the full wait stands
            self.assertGreaterEqual(clock.now, start + jr.LOCK_WAIT_S)
            clock.held = False
            self.assertIs(self.sources.write_unsaved(5.0), True)
        self.assertEqual(sorted(self.stored()), [("r1", "done"), ("rapor", "done"), ("sonra", "done")])

    def test_deadline_covers_the_journals_thread_lock(self):
        ids = self.waiting_jobs()
        for order in (ids, ids[::-1]):
            self.sources._late, got = {i: self.sources._late[i] for i in order}, []
            caller = threading.Thread(target=lambda out=got: out.append(self.sources.write_unsaved(0.5)), daemon=True)
            with job_day._LOCK:
                caller.start()
                caller.join(30)  # a caller that waits for the lock itself never answers here
                self.assertEqual(got, [False])
            self.assertEqual(list(self.sources._late), order)
        self.assertFalse(job_day._LOCK.locked())
        self.assertIs(self.sources.write_unsaved(30.0), True)

    def test_neg_a_waiting_end_that_a_stop_replaces_writes_one_line(self):
        """The worker ends while its stopper runs; writing that end and the stop would put the job in twice."""
        waited = []

        def stopper(job):
            with self.failing():
                self.sources.end(job.id, False)
            waited.extend(self.sources._late)
            return src.js.CONFIRMED
        self.assertIsNone(self.sources.register("send_to_phone", stopper))
        job_id = self.sources.begin("send_to_phone", "rapor", stoppable=True)
        self.sources.stop(job_id)
        self.assertEqual(waited, [job_id])
        self.assertEqual((self.sources._late, self.stored()), ({}, [("rapor", "stopped")]))
        self.assertEqual(len(self.lines("2026-12-17")), 1)

    def test_neg_saved_ids_do_not_grow_with_late_writes(self):
        """A job that already left memory is written from the list; its id is not kept."""
        with self.failing():
            for n in range(jr.DONE_LIMIT + 5):
                self.job(f"iş {n}")
        self.job("son")
        self.assertEqual(self.sources._saved, {j.id for j in self.sources.jobs()})

    def test_neg_unreadable_journal_is_refused_with_the_reason_of_load(self):
        """The reader that keeps the ids names each fault as job_day.load does; no fault gives a short list."""
        self.job("rapor")
        at = wall(17, 21, 30)
        path = next(pathlib.Path(p) for p in (job_day._path(self.dir, d) for d in job_day._days(at)) if os.path.exists(p))
        good = path.read_bytes()
        cases = (("bad time", good, "17.12", None), ("unreadable", good + b"{}\n", at, None),
                 ("too large", good, at, mock.patch.object(job_day, "_read", return_value=jr.Refused("too large"))),
                 ("io", good, at, mock.patch.object(job_day, "_read", side_effect=OSError("disk"))))
        for reason, data, when, fault in cases:
            with self.subTest(reason=reason), fault or contextlib.nullcontext():
                path.write_bytes(data)
                self.assertEqual(job_day.load(self.dir, when).reason, reason)
                self.assertEqual(src.journal_rows(self.dir, when), src.Refused(reason))

    def test_later_state_wins_when_its_write_fails(self):
        """CDX F2b: a job already in the journal gets a new state that the disk refuses."""
        job_id = self.job("rapor", ok=False)
        self.assertEqual(self.stored(), [("rapor", "failed")])
        with self.failing(), self.sources._lock:
            self.sources._set(self.sources._jobs[job_id], "stopped", int(self.now * 1000))
        self.assertEqual((self.stored(), self.rows()), ([("rapor", "failed")], [("rapor", "stopped")]))

    def test_write_that_reports_failure_after_its_line_counts_once(self):
        """CDX F2c: the line is in the file, the append says no."""
        real = job_day._write

        def write(path, line):
            self.assertIsNone(real(path, line))
            return jr.Refused("io")
        with mock.patch.object(job_day, "_write", write):
            self.job("rapor")
        self.assertEqual((self.stored(), self.rows()), ([("rapor", "done")], [("rapor", "done")]))

    def test_recovered_turn_replaces_its_stored_row_when_the_write_fails(self):
        """CLREV F2: the earlier process journalled the same turn id."""
        self.assertEqual(self.sources.recovered({"in:pc:abc": "brain_turn-1"}), 1)
        path = self.dir / "job_day-2026-12-17.jsonl"
        path.write_bytes(path.read_bytes().replace(b"unknown_outcome", b"failed"))
        after = self.make()
        with self.failing():
            self.assertEqual(after.recovered({"in:pc:abc": "brain_turn-1"}), 1)
        self.assertEqual([state for _title, state in self.rows(after)], ["unknown_outcome"])

    def test_running_jobs_of_one_summary_ran_together(self):
        """CDX F3 / CK10: A ends and B starts after the snapshot was taken, whatever jobs() says later."""
        one = self.sources.begin("send_to_phone", "A", stoppable=True)
        real, hits = self.sources.jobs, []

        def jobs():
            hits.append(self.sources.end(one, True))
            self.sources.begin("send_to_phone", "B", stoppable=True)
            return real()
        with mock.patch.object(self.sources, "jobs", jobs):
            self.assertEqual(self.rows(), [("A", "running")])
        self.assertEqual(hits, [])

    def test_neg_broken_subclass_hook_keeps_the_own_rows(self):
        self.job("rapor")
        with mock.patch.object(src.Sources, "_conv_jobs", side_effect=OSError("board"), create=True):
            self.assertEqual(self.rows(), [("rapor", "done")])

    def test_one_run_counts_once_with_its_latest_row(self):
        """The run key joins the jobs of one run id; a late write of the older row never wins, other runs stay."""
        first = self.sources.begin("work_run", "r1", stoppable=True)
        with self.failing():
            self.sources.end(first, False)
        self.now += 60
        self.assertEqual(self.sources.recovered_work(["r1", "r2", "R1"]), 3)
        self.assertEqual(sorted(self.rows()), sorted((t, "unknown_outcome") for t in ("r1", "r2", "R1")))
        with self.sources._lock:
            self.sources._record(self.sources._jobs[first])  # the older row lands after the newer one
        after = self.make()
        self.assertEqual(sorted(self.rows(after)), sorted((t, "unknown_outcome") for t in ("r1", "r2", "R1")))

    def runs(self, sources, child, **more):
        args = {"launch": lambda _argv: child, "available": lambda: True, "poll": 60,
                "redact": talk_redact.redact, **more}
        runs = src.WorkRuns(sources, self.dir.parent, self.dir, "0123456789abcdef", **args)
        self.addCleanup(join_watchers)
        self.addCleanup(runs.close_all)
        return runs

    def test_run_ended_by_a_service_stop_counts_once_after_the_restart(self):
        """CLREV F1, CDX F4: the stop journals the run as failed, the next start recovers the same run."""
        runs = self.runs(self.sources, Child())
        self.assertIs(type(runs.start("r1")), str)
        self.assertIs(runs.close_all(), True)
        self.assertEqual(self.stored(), [("r1", "failed")])  # close_all waited for the watcher's last write
        self.now += 60
        after = self.make()
        self.assertEqual(after.recovered_work(["r1"]), 1)
        self.assertEqual(self.rows(after), [("r1", "unknown_outcome")])
        self.assertEqual(self.rows(self.make()), [("r1", "unknown_outcome")])

    def test_neg_close_all_names_a_run_that_still_runs(self):
        """CDX F4: the wait is bounded; the budget is 0 here, so nothing depends on time."""
        go = threading.Event()
        self.addCleanup(go.set)  # before join_watchers: cleanups run last in, first out
        real = self.sources.end

        def end(job_id, ok):
            go.wait(30)
            return real(job_id, ok)
        runs = self.runs(self.sources, Child())
        self.addCleanup(go.set)
        with mock.patch.object(self.sources, "end", end):
            self.assertIs(type(runs.start("r1")), str)
            self.assertEqual(runs.close_all(0.0), src.Refused("still_running: r1"))
            go.set()
            self.assertIs(runs.close_all(30.0), True)
        self.assertEqual(self.rows(), [("r1", "failed")])

    def test_run_started_again_counts_its_last_state_whatever_the_clock_did(self):
        """FIXR2 F1: recovered as unknown, then started again; the clock steps back, stands still or goes on."""
        ends = {"done": lambda s, i: s.end(i, True), "failed": lambda s, i: s.end(i, False),
                "stopped": lambda s, i: s.stop(i), "running": lambda s, i: None}
        for n, (step, state) in enumerate(itertools.product((-3600, 0, 3600), ends)):
            with self.subTest(step=step, state=state):
                self.now, run = wall(17, 9, 0), f"r{n}"
                sources = self.make()
                self.assertIsNone(sources.register("work_run", lambda job: src.js.CONFIRMED))
                self.assertEqual(sources.recovered_work([run]), 1)
                self.now += step
                ends[state](sources, sources.begin("work_run", run, stoppable=True))
                self.assertEqual([r for r in self.rows(sources) if r[0] == run], [(run, state)])
                if state != "running":  # a restart reads the same from the file alone
                    self.assertEqual([r for r in self.rows(self.make()) if r[0] == run], [(run, state)])

    def test_later_line_of_the_journal_wins_when_the_clock_stepped_back(self):
        """FIXR2 F1 in the file: two processes ended the same run, the second one with an earlier clock."""
        for ok in (False, True):
            self.job_run("r1", ok, self.make())
            self.now -= 60
        self.assertEqual(self.rows(self.make()), [("r1", "done")])
        self.assertEqual([row[:2] for row in src.journal_rows(self.dir, wall(17, 21, 30))], [("r1", "done")])

    def job_run(self, run, ok, sources):
        job_id = sources.begin("work_run", run, stoppable=True)
        self.assertIsNone(sources.end(job_id, ok))
        return job_id

    def test_late_row_wins_over_an_older_journal_row(self):
        """FIXR2 F2: the row waits in _late, the file holds this run's older row with a later start time."""
        self.job_run("r1", False, self.make())
        self.now -= 3600
        with self.failing():
            self.assertEqual(self.sources.recovered_work(["r1"]), 1)
            for n in range(jr.DONE_LIMIT):
                self.job(f"iş {n}")
            self.assertEqual([j.title for j in self.sources._late.values()],
                             ["r1"] + [f"iş {n}" for n in range(jr.DONE_LIMIT)])
            self.assertIn(("r1", "unknown_outcome"), self.rows())
            self.assertNotIn(("r1", "failed"), self.rows())
            self.assertEqual(len(self.rows()), jr.DONE_LIMIT + 1)

    def test_older_late_row_is_not_written_after_the_newer_one(self):
        """The later line wins in the file, so an older row of the run must not land behind the newer one."""
        with self.failing():
            self.job_run("r1", False, self.sources)
            for n in range(jr.DONE_LIMIT):
                self.job(f"iş {n}")
        self.assertEqual([j.title for j in self.sources._late.values()],
                         ["r1"] + [f"iş {n}" for n in range(jr.DONE_LIMIT)])
        self.now -= 3600
        self.assertEqual(self.sources.recovered_work(["r1"]), 1)
        self.assertNotIn("r1", [j.title for j in self.sources._late.values()])
        self.assertNotIn(("r1", "failed"), self.stored())
        for sources in (self.sources, self.make()):
            self.assertEqual([state for title, state in self.rows(sources) if title == "r1"], ["unknown_outcome"])

    def test_older_late_row_is_not_written_after_the_newer_one_in_the_same_pass(self):
        """Both rows of the run wait and one retry pass writes the newer first: the older one is skipped."""
        for n in range(jr.DONE_LIMIT - 1, jr.DONE_LIMIT + 3):  # refused retries turn the queue: either row comes first
            with self.subTest(others=n):
                sources, run = self.make(), f"r{n}"
                with self.failing():
                    self.job_run(run, False, sources)
                    self.job_run(run, True, sources)
                    for i in range(n):
                        self.job_run(f"x{n}-{i}", True, sources)
                self.job_run(f"x{n}-last", True, sources)
                for each in (sources, self.make()):
                    self.assertEqual([state for title, state in self.rows(each) if title == run], ["done"])

    def test_older_held_row_does_not_win_when_the_newer_one_left_memory(self):
        """The run's first job ends last and is pruned first; the older row that memory still holds is not newer."""
        first = self.sources.begin("work_run", "r1", stoppable=True)
        self.assertEqual(self.sources.recovered_work(["r1"]), 1)
        self.assertIsNone(self.sources.end(first, True))
        for n in range(jr.DONE_LIMIT - 1):
            self.job(f"iş {n}")
        self.assertNotIn(first, [j.id for j in self.sources.jobs()])
        self.assertIn(("r1", "unknown_outcome"), [(j.title, j.state) for j in self.sources.jobs()])
        for sources in (self.sources, self.make()):
            self.assertEqual([state for title, state in self.rows(sources) if title == "r1"], ["done"])

    def test_neg_a_second_stop_is_no_change_of_state(self):
        """Stopping an ended job again neither makes its row the newest nor writes a second line."""
        self.assertIsNone(self.sources.register("work_run", lambda job: src.js.CONFIRMED))
        first = self.sources.begin("work_run", "r1", stoppable=True)
        self.sources.stop(first)
        self.now -= 60
        self.job_run("r1", True, self.sources)
        self.sources.stop(first)
        self.assertEqual(self.rows(), [("r1", "done")])
        self.assertEqual(self.rows(self.make()), [("r1", "done")])
        self.assertEqual(len((self.dir / "job_day-2026-12-17.jsonl").read_bytes().splitlines()), 2)

    def test_order_numbers_leave_with_their_records(self):
        with self.failing():
            for n in range(jr.DONE_LIMIT + 5):
                self.job(f"iş {n}")
        self.assertEqual(set(self.sources._order), {j.id for j in self.sources.jobs()} | set(self.sources._late))
        for n in range(3):
            self.job(f"son {n}")
        self.assertEqual(self.sources._late, {})
        self.assertEqual(set(self.sources._order), {j.id for j in self.sources.jobs()})

    def test_neg_close_all_bad_timeout_still_closes_every_child(self):
        """FIXR2 F7: a timeout that is no usable number counts as the default; the children are closed first."""
        bad = [None, "5", True, [], 5j, 10 ** 400, 1e300, float("inf"), float("nan")]
        usable = [-1, -10 ** 400, float("-inf"), 0, 0.0, 30, 30.0]
        for timeout in bad + usable:
            with self.subTest(timeout=str(timeout)[:12]):
                child, waits = Child(), []
                runs = self.runs(self.make(), child)
                self.assertIs(type(runs.start("r1")), str)
                watcher = runs._watchers[0][1]
                real = watcher.join

                def join(left, real=real, waits=waits):
                    waits.append(left)
                    real(30)
                with mock.patch.object(watcher, "join", join):
                    try:
                        self.assertIs(runs.close_all(timeout), True)
                        self.assertTrue(runs._halt.is_set())
                    finally:
                        runs._halt.set()  # a close_all that raised must not leave its watcher running
                self.assertTrue(runs._closed and child.live is False)
                if timeout in usable:
                    self.assertTrue(0 <= waits[0] <= max(0, timeout))
                else:
                    self.assertTrue(0 <= waits[0] <= src.CLOSE_TIMEOUT)

    def test_neg_run_starts_again_only_after_its_end_is_recorded(self):
        """FIXR3 F1: a second start comes in while the first run's end is written; the running job stays the latest."""
        first, second = Child(), Child()
        first.live = False
        children = iter([first, second])
        runs = self.runs(self.sources, None, launch=lambda _argv: next(children), poll=0.001)
        real, begin, begun, got, seen = self.sources.end, self.sources.begin, threading.Event(), [], []
        again = threading.Thread(target=lambda: got.append(runs.start("r1")))

        def began(*args, **more):
            if threading.current_thread() is again:
                begun.set()
            return begin(*args, **more)

        def end(job_id, ok):
            if not seen:
                seen.append((runs._lock.locked(), "r1" in runs._live))
                again.start()
                begun.wait(0.5)  # only a start that does not wait for this end sets it
            return real(job_id, ok)
        with mock.patch.object(self.sources, "end", end), mock.patch.object(self.sources, "begin", began):
            self.assertIs(type(runs.start("r1")), str)
            runs._watchers[0][1].join(30)
            again.join(30)
            self.assertEqual((seen, [type(g) for g in got]), ([(True, True)], [str]))
            self.assertEqual([j.state for j in self.sources.jobs()], ["failed", "running"])
            self.assertEqual(self.rows(), [("r1", "running")])
            self.assertIs(runs.close_all(30.0), True)
        self.assertEqual(self.rows(), [("r1", "failed")])

    def test_neg_a_failing_end_still_frees_the_run(self):
        runs = self.runs(self.sources, Child())
        with mock.patch.object(self.sources, "end", side_effect=RuntimeError("x")), \
                mock.patch.object(threading, "excepthook"):
            self.assertIs(type(runs.start("r1")), str)
            self.assertIs(runs.close_all(30.0), True)
        self.assertEqual(runs._live, {})

    def lines(self, day):
        path = pathlib.Path(job_day._path(self.dir, day))
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def file_days(self):
        return job_day._days(wall(18, 12, 0))  # (17 December, 18 December)

    def back_over_midnight(self, *, restart=False):
        """r1 ends done at 00:01, the clock steps back over midnight, r1 ends failed at 23:59."""
        self.now = wall(18, 0, 1)
        self.job_run("r1", True, self.sources)
        if restart:
            self.sources = self.make()
        self.now = wall(17, 23, 59)
        self.job_run("r1", False, self.sources)

    def test_neg_clock_back_over_midnight_keeps_the_later_end_after_a_restart(self):
        """FIXR3 F2: the later end stands in the earlier day's file; the order of writing decides, not the date."""
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self.back_over_midnight(restart=restart)
                for sources in (self.sources, self.make()):
                    for at in (wall(17, 23, 59), wall(18, 0, 2), wall(18, 21, 30)):
                        self.assertEqual(self.rows(sources, at), [("r1", "failed")])
                self.assertEqual(list(src.journal_rows(self.dir, wall(18, 21, 30)))[0][:2], ("r1", "failed"))

    def test_the_next_end_after_the_clock_goes_on_wins_again(self):
        self.back_over_midnight()
        self.now = wall(18, 0, 5)
        self.job_run("r1", True, self.make())
        self.assertEqual(self.rows(self.make(), wall(18, 21, 30)), [("r1", "done")])

    def test_neg_only_a_run_with_a_row_in_the_next_file_is_written_twice(self):
        self.back_over_midnight()
        before, after = self.file_days()
        self.job_run("r2", False, self.sources)
        self.job("rapor")
        self.assertEqual((len(self.lines(before)), len(self.lines(after))), (3, 2))
        self.assertEqual(sorted(self.rows(self.make(), wall(18, 21, 30))),
                         [("r1", "failed"), ("r2", "failed"), ("rapor", "done")])

    def test_neg_second_write_refused_is_tried_again_without_a_double_line(self):
        self.now = wall(18, 0, 1)
        self.job_run("r1", True, self.sources)
        self.now = wall(17, 23, 59)
        real, calls = job_day._write, []

        def write(*args):
            calls.append(1)
            if len(calls) == 2:
                raise OSError("disk")
            return real(*args)
        with mock.patch.object(job_day, "_write", write):
            self.job_run("r1", False, self.sources)
            self.assertEqual(self.rows(at=wall(18, 21, 30)), [("r1", "failed")])
            for n in range(src.jr.DONE_LIMIT + 2):  # each ended job tries it again
                self.job(f"j{n}")
        before, after = self.file_days()
        self.assertEqual((len(self.lines(before)), len(self.lines(after))), (src.jr.DONE_LIMIT + 3, 2))
        for sources in (self.sources, self.make()):
            self.assertIn(("r1", "failed"), self.rows(sources, wall(18, 21, 30)))

    def test_neg_next_file_that_refuses_for_good_keeps_the_own_day_row_once(self):
        """A full or read-only next-day file: the end still stands in its own day, and retries add no second line."""
        self.now = wall(18, 0, 1)
        self.job_run("r1", True, self.sources)
        self.now = wall(17, 23, 59)
        before, after = self.file_days()
        real, shut, refused = job_day._write, str(job_day._path(self.dir, after)), []

        def write(path, line):
            if str(path) != shut:
                return real(path, line)
            refused.append(1)
            return src.Refused("too large")
        with mock.patch.object(job_day, "_write", write):
            self.job_run("r1", False, self.sources)
            for n in range(src.jr.DONE_LIMIT + 3):
                self.job(f"j{n}")
        self.assertGreaterEqual(len(refused), 3)  # the end and at least two retries
        self.assertEqual((len(self.lines(before)), len(self.lines(after))), (src.jr.DONE_LIMIT + 4, 1))
        self.assertIn(("r1", "failed"), self.rows(self.make(), wall(17, 23, 59)))

    def test_neg_an_unreadable_next_day_file_keeps_the_job_unsaved(self):
        """CDX PSR2 F2: "cannot be read" is not "is not there": the next day's file may hold an earlier end."""
        def fail(_path):
            raise OSError("held")
        for name, answer in (("refused", lambda _path: jr.Refused("unreadable")), ("raises", fail)):
            with self.subTest(name):
                self.setUp()
                before, after = self.file_days()
                self.now = wall(18, 0, 1)
                self.job_run("r1", False, self.sources)
                self.now = wall(17, 23, 59)
                real, shut = job_day._read, str(job_day._path(self.dir, after))
                with mock.patch.object(job_day, "_read",
                                       lambda path: answer(path) if str(path) == shut else real(path)):
                    job_id = self.job_run("r1", True, self.sources)
                    self.assertEqual((list(self.sources._late), job_id in self.sources._saved), ([job_id], False))
                    self.assertEqual((len(self.lines(before)), len(self.lines(after))), (1, 1))
                self.job("son")  # readable again
                self.assertEqual((self.sources._late, job_id in self.sources._saved), ({}, True))
                self.assertEqual((len(self.lines(before)), len(self.lines(after))), (2, 2))
                self.assertIn(("r1", "done"), self.rows(self.make(), wall(18, 21, 30)))

    def test_neg_a_bad_line_in_the_next_day_file_keeps_the_job_unsaved(self):
        """A line nobody can read may be the run's earlier end; a row of the run in the file decides again."""
        path = pathlib.Path(job_day._path(self.dir, self.file_days()[1]))
        path.write_text("{bad}\n", encoding="utf-8")
        self.now = wall(17, 23, 59)
        job_id = self.job_run("r1", True, self.sources)
        self.assertEqual((list(self.sources._late), self.sources._saved), ([job_id], set()))
        path.unlink()
        self.assertIs(self.sources.write_unsaved(30.0), True)
        self.assertEqual((len(self.lines(self.file_days()[0])), self.lines(self.file_days()[1])), (1, []))

    def test_neg_a_torn_next_day_file_keeps_its_own_reason(self):
        """Only "io" shuts a day for the rest of a pass; a torn file answers at once and says "unreadable"."""
        pathlib.Path(job_day._path(self.dir, self.file_days()[1])).write_text('{"id"\n', encoding="utf-8")
        self.now = wall(17, 23, 59)
        job_id = self.job_run("r1", True, self.sources)
        self.assertEqual(list(self.sources._late), [job_id])
        job, shut = self.sources._late[job_id], set()
        self.assertEqual(src._run_last(self.dir, job, wall(18, 12, 0)), src.Refused("unreadable"))
        self.assertEqual((src._journal_end(self.dir, job, shut), shut), (False, set()))

    def test_neg_an_unreadable_own_day_file_writes_no_second_line(self):
        """The end stands in its own day and waits only for the next one; a retry that cannot see that adds nothing."""
        before, after = self.file_days()
        paths = [str(job_day._path(self.dir, day)) for day in (before, after)]
        real, held = job_day._read, {paths[1]}
        self.now = wall(17, 23, 59)
        with mock.patch.object(job_day, "_read",
                               lambda path: jr.Refused("io") if str(path) in held else real(path)):
            job_id = self.job_run("r1", True, self.sources)
            self.assertEqual((list(self.sources._late), len(self.lines(before))), ([job_id], 1))
            held.clear()
            held.add(paths[0])
            self.assertIs(self.sources.write_unsaved(30.0), False)
            self.assertEqual((list(self.sources._late), len(self.lines(before))), ([job_id], 1))
            held.clear()
            self.assertIs(self.sources.write_unsaved(30.0), True)
        self.assertEqual((self.sources._late, len(self.lines(before)), self.lines(after)), ({}, 1, []))

    def test_neg_a_bad_line_in_the_own_day_file_does_not_stop_the_write(self):
        path = pathlib.Path(job_day._path(self.dir, self.file_days()[0]))
        path.write_text("{bad}\n", encoding="utf-8")
        self.now = wall(17, 23, 59)
        job_id = self.job_run("r1", True, self.sources)
        self.assertEqual((self.sources._late, self.sources._saved), ({}, {job_id}))
        self.assertEqual(len(self.lines(self.file_days()[0])), 2)

    def test_neg_a_day_file_that_answers_io_is_tried_once_in_a_pass(self):
        """Each try may wait for the journal's lock, so many waiting jobs of one day must not add up."""
        self.now = wall(18, 0, 1)
        self.job_run("r1", True, self.sources)
        self.now = wall(17, 23, 59)
        _before, after = self.file_days()
        real, shut, tried = job_day._write, str(job_day._path(self.dir, after)), []

        def write(path, line):
            if str(path) == shut:
                tried.append(1)
                raise OSError("disk")
            return real(path, line)
        with mock.patch.object(job_day, "_write", write):
            self.job_run("r1", False, self.sources)
            self.now = wall(18, 0, 2)
            waiting = [self.job(f"iş {n}") for n in range(4)]
            tried.clear()
            self.assertIs(self.sources.write_unsaved(30.0), False)
        self.assertEqual(len(tried), 1)
        self.assertEqual(list(self.sources._late)[1:], waiting)
        self.assertIs(self.sources.write_unsaved(30.0), True)
        self.assertEqual(self.lines(after)[1].count('"failed"'), 1)

    def test_neg_unreadable_next_file_does_not_stop_the_write(self):
        before, after = self.file_days()
        pathlib.Path(job_day._path(self.dir, after)).write_text("{bad\n", encoding="utf-8")
        self.now = wall(17, 23, 59)
        self.job_run("r1", False, self.sources)
        self.assertEqual((len(self.lines(before)), self.lines(after)), (1, ["{bad"]))
        self.assertEqual(self.rows(self.make(), wall(17, 23, 59)), [("r1", "failed")])

    def test_neg_close_all_does_not_wait_for_a_start_in_a_slow_launch(self):
        """FIXR3 F7: the launch holds the lock; close_all names the run and its child is closed once it is there."""
        inside, go, child, got = threading.Event(), threading.Event(), Child(), []

        def launch(_argv):
            inside.set()
            go.wait(30)
            return child
        runs = self.runs(self.sources, None, launch=launch)
        self.addCleanup(go.set)
        starter = threading.Thread(target=lambda: got.append(runs.start("r1")))
        starter.start()
        self.assertTrue(inside.wait(30))
        closer = threading.Thread(target=lambda: got.append(runs.close_all(0.0)))
        closer.start()
        closer.join(30)
        self.assertEqual(got, [src.Refused("still_running: r1")])
        go.set()
        starter.join(30)
        self.assertIs(runs.close_all(30.0), True)
        self.assertIs(child.live, False)
        self.assertEqual(runs.start("r2"), src.Refused("closed"))
        self.assertEqual(self.rows(), [("r1", "failed")])

    def test_neg_failed_close_of_a_watcher_is_reported(self):
        """FIXR3 F8: the watcher closes first; the child's second close says nothing (OwnedProcess does the same)."""
        class Stuck(Child):
            calls = 0

            def close(self):
                self.calls += 1
                if self.calls == 1:
                    raise OSError("close")
        child = Stuck()
        child.live = False
        runs = self.runs(self.sources, child)
        self.assertIs(type(runs.start("r1")), str)
        runs._watchers[0][1].join(30)
        self.assertEqual(runs._live, {})
        self.assertIs(runs.close_all(30.0), False)
        self.assertIs(runs.close_all(30.0), False)
        self.assertEqual(self.rows(), [("r1", "failed")])

    def test_neg_failed_close_of_a_child_that_cannot_be_watched_is_reported(self):
        child = mock.Mock(spec=["close"], close=mock.Mock(side_effect=OSError("close")))
        runs = self.runs(self.sources, child)
        self.assertEqual(runs.start("r1"), src.Refused("spawn_failed"))
        self.assertIs(runs.close_all(30.0), False)

    def test_neg_a_child_without_a_watcher_is_closed_and_a_failed_close_is_reported(self):
        for error in (None, OSError("close")):
            with self.subTest(error=error):
                child = mock.Mock(spec=["alive", "close"], close=mock.Mock(side_effect=error))
                sources = self.make()
                runs = self.runs(sources, child)
                with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
                    self.assertEqual(runs.start("r1"), src.Refused("spawn_failed"))
                child.close.assert_called_once_with()
                self.assertEqual((runs._live, [j.state for j in sources.jobs()]), ({}, ["failed"]))
                self.assertIs(runs.close_all(30.0), error is None)

    def test_neg_a_run_without_a_job_record_is_not_launched(self):
        launched = []
        runs = self.runs(self.sources, None, launch=launched.append)
        with mock.patch.object(self.sources, "begin", return_value=src.Refused("clock_error")):
            self.assertEqual(runs.start("r1"), src.Refused("no_jobs"))
        self.assertEqual((launched, runs._live), ([], {}))

    def test_neg_failed_close_of_the_recover_child_is_reported(self):
        child = mock.Mock(alive=mock.Mock(return_value=False), close=mock.Mock(side_effect=[OSError("close"), None]))
        runs = self.runs(self.sources, child)
        runs._db = self.dir / "ledger"
        runs._db.write_text("", encoding="utf-8")
        self.assertIsInstance(runs.recover(), src.Refused)
        self.assertIs(runs.close_all(30.0), False)


class PausedWordsTest(unittest.TestCase):
    """PROJPAUSE2: the words the child refuses a click on a paused job with, each with its text, ready for VZPACK1."""

    WORDS = ("the run is not paused", "the stop marks cannot be read", "the operator stopped it", "not one stuck slice",
             "it was tried again already", "it is stuck for the second time", "the finding cannot be read",
             "the slice cannot be tried again", "approval refused", "the time of the job ran out",
             "the brief is not ready", "the budget is spent", "the inbox cannot be read",
             "the sentence says nothing new", "the ledger refused the move", "busy", "unknown_run")

    def test_every_refusal_of_a_paused_job_has_one_clean_text(self):
        self.assertEqual(set(src.PAUSED_WHY), set(self.WORDS))
        for word, text in {**src.PAUSED_WHY, "stuck_twice": src.LIVE_WHY["stuck_twice"]}.items():
            with self.subTest(word=word):
                self.assertTrue(jr._title_ok(text), text)
                self.assertNotIn(word, text)
                self.assertLess(len(text), 90)
                self.assertFalse(text.endswith("."))

    def test_the_child_says_no_word_that_has_no_text(self):
        """Read from the code of the child: a new refusal there without a text here turns this red."""
        tree = ast.parse(pathlib.Path(work_proc.__file__).read_text(encoding="utf-8"))
        parts = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        said = set()
        for node in ast.walk(parts["_why_not_again"]):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "no":
                word = node.args[0].values[0] if isinstance(node.args[0], ast.JoinedStr) else node.args[0]
                said.add(word.value.removesuffix(": "))
        self.assertEqual(len(said), 14)
        for name in ("_stop", "_again"):
            for node in ast.walk(parts[name]):
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                    said.add(node.value.value)
                if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple):
                    said.add(node.value.elts[0].value)
        self.assertEqual(said - {"done", "failed"}, set(src.PAUSED_WHY))

    def test_a_job_that_is_stuck_twice_says_so_in_its_row(self):
        self.assertEqual(src.live_why("live: stuck_twice"), src.LIVE_WHY["stuck_twice"])


class RowWordsTest(Base):
    """PROJPAUSE1: the stage, the part, the folder and the stop behind the title of a live job."""

    BOOT, RUN, OTHER, HASH = TrialMarkTest.BOOT, TrialMarkTest.RUN, TrialMarkTest.OTHER, TrialMarkTest.HASH
    ROW, ROW2, setUp = ResumeClickTest.ROW, ResumeClickTest.ROW2, ResumeClickTest.setUp
    runs, live_runs, click_runs = TrialMarkTest.runs, TrialMarkTest.live_runs, ResumeClickTest.click_runs
    AT, NAME, TITLE = datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc), "defter-teslim-" + RUN, "Tarif defteri"

    def start(self, run=RUN, **more):
        """A living job whose watcher rests, so that only the test looks at the record: (runs, its job id)."""
        runs = self.click_runs(poll=60, now=lambda: self.AT + timedelta(seconds=5), **more)
        with mock.patch.object(runs, "_tell_stage", return_value=""):
            job_id = runs.start(run, self.TITLE)
            self.assertIs(type(job_id), str, job_id)
        return runs, job_id

    def stage(self, step=None, part=None, run=RUN):
        for path, raw in ((src.step_path(self.dir / "w", run), step), (src.part_path(self.dir / "w", run), part)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink(missing_ok=True)
            if raw is not None:
                path.write_bytes(raw if type(raw) is bytes else raw.encode("ascii"))

    def look(self, runs, job_id):
        runs._tell_stage(self.RUN, job_id, None)
        return self.record(job_id).title

    def finish(self, job_id, run=RUN, end="done", **more):
        """The child leaves this report and ends; the row afterwards."""
        (self.state / "work_runs" / f"{job_id}.json").write_text(json.dumps({"end": end, "runs": [run], **more}), "utf-8")
        self.children[-1].live = False
        return job_id

    def ended(self, name=NAME, run=RUN, end="done", **more):
        runs = self.live_runs()
        with mock.patch.object(src.WorkRuns, "_tell_stage", return_value=""):
            job_id = runs.start(run, self.TITLE)
            self.finish(job_id, run, end, **({} if name is None else {"delivery": name}), **more)
            join_watchers()
        return self.record(job_id)

    def snap(self, run, job_id):
        step = WorkStep(run, step_key(run, 1, "write"), 1, "write", StepState.BLOCKED_BY_GATE, self.AT)
        row = work_card.build_row(WorkRun(run, RunState.PAUSED, self.AT, self.AT, None, RunState.BUILDING), (step,), job_id=job_id, at=self.AT,
                                  redact=talk_redact.redact, blocked="defter takıldı")
        self.assertIs(work_card.write_snapshot(src.snapshot_path(self.state / "work_runs", job_id), run, row), True)
        return row

    def test_neg_a_torn_or_strange_stage_reads_as_running(self):
        runs, job_id = self.start()
        for raw in (None, "", "wri", "WRITE", "write\n", " write", "deploy", b"\xff\xfe", b"\x00" * 16, "write" * 4000):
            with self.subTest(step=str(raw)[:20]):
                self.stage("write")
                self.assertEqual(self.look(runs, job_id), f"{self.TITLE} · yazılıyor")
                self.stage(raw)
                self.assertEqual(self.look(runs, job_id), self.TITLE)
        for raw in (None, "", "2/", "0/5", "6/5", "1/1", "2/100", "02/5", "2/5\n", "-1/5", b"\xff/5", "2/5" * 4000):
            with self.subTest(part=str(raw)[:20]):  # the part goes, the stage stays
                self.stage("write", raw)
                self.assertEqual(self.look(runs, job_id), f"{self.TITLE} · yazılıyor")
        self.stage("write")
        src.step_path(self.dir / "w", self.RUN).unlink()
        src.step_path(self.dir / "w", self.RUN).mkdir()
        self.assertEqual(self.look(runs, job_id), self.TITLE)
        for bad in (None, 7, [], b"write"):
            self.assertEqual(src.stage_words(bad), "")
            self.assertEqual(src.stage_words("write", bad), "yazılıyor")
            self.assertIsNone(src.read_part(bad, self.RUN))

    def test_neg_a_finished_job_shows_no_stage(self):
        for end, state, why in (("done", "done", ""), ("failed", "failed", " · Yazma")):
            with self.subTest(end=end):
                runs, job_id = self.start()
                self.stage("write")
                self.assertEqual(self.look(runs, job_id), f"{self.TITLE} · yazılıyor")
                self.finish(job_id, end=end)
                runs._halt.set()  # the watcher rests between two looks; this ends its rest
                join_watchers()
                row = self.record(job_id)
                self.assertEqual(row.state, state)
                self.assertTrue(row.title.startswith(self.TITLE + why), row.title)
                self.assertNotIn("yazılıyor", row.title)
                self.assertEqual(self.sources.tell(job_id, "yazılıyor"), src.Refused("not_running"))
                self.assertEqual(self.look(runs, job_id), row.title)

    def test_neg_a_new_job_does_not_begin_with_the_stage_of_the_last(self):
        self.stage("delivery", "5/5")
        runs, job_id = self.start()
        self.assertEqual(self.look(runs, job_id), self.TITLE)
        self.assertFalse(src.part_path(self.dir / "w", self.RUN).exists())

    def test_neg_the_words_of_a_row_are_few_and_of_a_running_job(self):
        job_id = self.sources.begin("work_run", "x" * 200, stoppable=True)
        own = self.record(job_id).title
        for bad in (None, 7, b"a", ["a"], "x" * (src.TELL_CAP + 1)):
            self.assertEqual(self.sources.tell(job_id, bad), src.Refused("bad words"))
        for bad in (None, 7, [], "job-x"):
            self.assertEqual(self.sources.tell(bad, "a"), src.Refused("unknown job"))
        self.assertEqual(self.record(job_id).title, own)
        self.assertIsNone(self.sources.tell(job_id, "x" * src.TELL_CAP))
        self.assertLessEqual(len(self.record(job_id).title), jr.TITLE_CAP)
        self.assertIsNone(self.sources.tell(job_id, "b"))
        self.assertTrue(self.record(job_id).title.endswith("xx · b"), self.record(job_id).title[-9:])  # not one behind another
        self.assertIsNone(self.sources.tell(job_id, ""))
        self.assertEqual(self.record(job_id).title, own)

    def test_the_row_names_each_stage(self):
        runs, job_id = self.start()
        for step, words in (("write", "yazılıyor"), ("test", "test ediliyor"), ("review", "inceleniyor"),
                            ("delivery", "teslim ediliyor")):
            self.stage(step)
            self.assertEqual(self.look(runs, job_id), f"{self.TITLE} · {words}")
            self.assertEqual(self.record(job_id).state, "running")
        self.assertEqual(set(src.STAGE_WORDS), set(src.LIVE_STEPS))

    def test_the_row_names_the_part_of_a_larger_job(self):
        runs, job_id = self.start()
        self.stage("write", "2/5")
        self.assertEqual(self.look(runs, job_id), f"{self.TITLE} · 2/5. parça yazılıyor")
        self.stage("review", "12/99")
        self.assertEqual(self.look(runs, job_id), f"{self.TITLE} · 12/99. parça inceleniyor")
        self.stage("delivery", "5/5")  # of the whole job
        self.assertEqual(self.look(runs, job_id), f"{self.TITLE} · teslim ediliyor")

    def test_the_watcher_looks_at_most_once_a_second_and_only_for_a_live_run(self):
        for live, looks in ((True, 3), (False, 0)):
            with self.subTest(live=live):
                times, told = iter((0.0, 0.0, 0.5, 0.99, 1.0, 1.0, 1.5, 2.1, 2.1)), []
                runs = (self.live_runs if live else self.runs)(clock=lambda: next(times))
                child = mock.Mock()
                child.alive.side_effect = [True] * 7 + [False]
                runs._tell_stage = lambda run, job, was: told.append((run, was)) or f"w{len(told)}"
                with mock.patch.object(runs, "_shut"):
                    runs._watch(self.RUN, "job-x", child, self.dir / "none.json")
                self.assertEqual(told, [(self.RUN, was) for was in ("", "w1", "w2")][:looks])

    def test_a_finished_job_names_its_folder(self):
        (self.dir / "d" / self.NAME).mkdir(parents=True)
        row = self.ended()
        self.assertEqual((row.state, row.title), ("done", f"{self.TITLE} · Teslim: {self.NAME}"))
        long = "k" * 60 + "-teslim-" + self.RUN
        (self.dir / "d" / long).mkdir()
        self.assertEqual(self.ended(long).title, f"{self.TITLE} · Teslim: {'k' * 39}…-teslim-{self.RUN}")

    def test_neg_a_folder_outside_the_delivery_root_is_not_named(self):
        root = self.dir / "d"
        for name in (self.NAME, "x-teslim-" + self.OTHER, "x"):
            (root / name).mkdir(parents=True)
        (self.dir / self.NAME).mkdir()
        (root / ("f-teslim-" + self.RUN)).write_text("a file", "utf-8")
        for name in (f"../{self.NAME}", f"..\\{self.NAME}", str(self.dir / self.NAME), "x-teslim-" + self.OTHER, "x",
                     "f-teslim-" + self.RUN, "none-teslim-" + self.RUN, None):
            with self.subTest(name=str(name)[-40:]):
                row = self.ended(name)
                self.assertEqual((row.state, row.title), ("done", self.TITLE))
        self.assertNotIn("Teslim:", self.ended(self.NAME, end="failed").title)  # only a job that is done
        with mock.patch.object(src.os.path, "realpath", lambda p: str(p).replace(self.NAME, "elsewhere")):  # a link
            self.assertEqual(self.ended().title, self.TITLE)
        with mock.patch.object(src.os.path, "realpath", side_effect=OSError("no disk")):
            self.assertEqual(self.ended().title, self.TITLE)
        self.assertEqual(self.ended().title, f"{self.TITLE} · Teslim: {self.NAME}")  # the same folder, unharmed

    def test_a_stopped_row_says_where_it_stands_and_its_card_stays(self):
        runs, job_id = self.start()
        card = self.snap(self.RUN, job_id)
        self.finish(job_id, end="failed", reason=src.LIVE + "paused", stuck=[2, 5, "review"])
        runs._halt.set()
        join_watchers()
        row = self.record(job_id)
        self.assertEqual(row.state, "failed")
        self.assertTrue(row.title.endswith("(2/5. parça, inceleme)"), row.title)
        self.assertEqual(runs.detail(), [card])
        runs.detail()[0]["blocked"] = "x"
        self.assertEqual(runs.detail(), [card])  # a copy each time

    def test_neg_only_a_stopped_job_leaves_a_card_and_at_most_the_cap(self):
        runs, job_id = self.start()
        self.snap(self.RUN, job_id)
        self.finish(job_id, end="failed", reason=src.LIVE + "run_failed")
        runs._halt.set()
        join_watchers()
        self.assertEqual(runs.detail(), [])
        report = self.state / "work_runs" / "r.json"
        ids = [f"item-{n:016x}" for n in range(src.DETAIL_CAP + 2)]
        done = Child()
        done.live = False
        for run in ids:
            self.snap(run, "job-" + run)
            report.write_text(json.dumps({"end": "failed", "runs": [run], "stuck": [1, 1, "review"]}), "utf-8")
            runs._watch(run, "job-" + run, done, report)
        self.assertEqual([row["id"] for row in runs.detail()], ["job-" + run for run in ids[:1:-1]])
        self.assertEqual(len(runs._paused), src.DETAIL_CAP)

    def test_neg_a_card_from_before_the_end_is_no_paused_card(self):
        runs, job_id = self.start()
        self.snap(self.RUN, job_id)
        old = {**runs._card(self.RUN, job_id), "blocked": ""}  # a sound card, only an old one
        for card, kept in ((old, []), ({**old, "blocked": "the import is wrong"}, [self.RUN])):
            done = Child()
            done.live = False
            with self.subTest(kept=kept), mock.patch.object(runs, "_card", return_value=card):
                self.finish(job_id, end="failed", reason=src.LIVE + "paused", stuck=[1, 1, "review"])
                runs._watch(self.RUN, job_id, done, self.state / "work_runs" / f"{job_id}.json")
                self.assertEqual(list(runs._paused), kept)

    def test_neg_a_stage_that_moves_between_the_reads_is_not_told(self):
        runs, job_id = self.start()
        self.stage("write", "1/5")
        old = self.look(runs, job_id)
        for steps, parts in ((["review", "write"], ["1/5", "2/5"]), (["write", "write"], ["1/5", "2/5"]),
                             (["review", "write"], ["2/5", "2/5"])):
            with self.subTest(steps=steps, parts=parts), mock.patch.object(src, "read_step", side_effect=steps), \
                    mock.patch.object(src, "read_part", side_effect=parts):
                self.assertEqual(runs._tell_stage(self.RUN, job_id, "old words"), "old words")
                self.assertEqual(self.record(job_id).title, old)
        self.stage("write", "2/5")
        self.assertNotEqual(self.look(runs, job_id), old)  # the next look tells it

    def test_neg_a_run_without_a_readable_brief_is_named_by_a_fixed_word(self):  # LIVEROWS1
        runs = self.click_runs()
        with mock.patch.object(src, "brief_goal", return_value="Defter") as read:
            for run in ("r1", "", "work-../../../secret0-1", "work-" + "A" * 16 + "-1"):
                self.assertEqual(runs._goal(run), "İş", run)
            self.assertEqual(read.call_count, 0)  # no file is opened for a key that is none
            self.assertEqual(runs._goal("work-" + "a" * 16 + "-1"), "Defter")
        self.assertEqual(runs._goal("work-" + "a" * 16 + "-1"), "İş")  # there is no such file

    def test_a_refused_resume_names_its_end(self):
        runs = self.click_runs()
        for why, word in (("it waits at a stuck slice", "at_pause"), ("the ledger refused the move", "ledger_refused"),
                          ("it is stuck for the second time", "stuck_twice"), ("brief_changed", "brief_changed"),
                          ("something else", "resume_failed"),
                          (None, "resume_failed")):
            with self.subTest(why=why):
                self.reports["resume"] = {"end": "failed", "runs": [], **({} if why is None else {"reason": why})}
                self.assertEqual(runs.resume_trial(self.RUN), src.Refused(word))
                self.assertIn(word, src.RESUME_WHY)
        self.assertEqual(self.children, [])

    def test_neg_live_and_stopped_cards_together_stay_under_the_cap(self):
        runs, job_id = self.start()
        card = self.snap(self.RUN, job_id)
        runs._paused = {f"item-{n:016x}": {"id": f"p{n}"} for n in range(src.DETAIL_CAP)}
        rows = runs.detail()
        self.assertEqual(len(rows), src.DETAIL_CAP)
        self.assertEqual(rows[:2], [card, {"id": f"p{src.DETAIL_CAP - 1}"}])  # the running job first
        self.finish(job_id, end="done")
        runs._halt.set()
        join_watchers()

    def test_neg_a_new_job_of_a_run_takes_its_old_card_away(self):
        runs = self.click_runs(poll=60)
        runs._paused = {self.RUN: {"id": "a"}, self.OTHER: {"id": "b"}}
        self.assertIs(type(runs.start(self.RUN)), str)
        self.assertEqual(list(runs._paused), [self.OTHER])

    def test_neg_an_owner_that_cannot_be_judged_names_the_wait(self):
        runs = self.click_runs()
        self.reports["resume"] = {"end": "busy", "runs": []}
        self.assertEqual(runs.resume_trial(self.RUN), src.Refused("lease_held"))
        self.assertEqual(src.RESUME_WHY["lease_held"].count("30 dakika"), 1)
        self.assertNotIn(".", src.RESUME_WHY["lease_held"].rstrip("."))  # one sentence
        self.assertFalse(self.mark.exists())
        self.assertEqual(self.children, [])
        self.assertIn(self.ROW, runs.cut_runs())  # still offered
        self.reports["resume"] = {"end": "done", "runs": [self.RUN]}
        self.assertIs(type(runs.resume_trial(self.RUN)), str)  # and taken once the owner is judged

    def test_two_boots_name_two_resume_reports(self):
        names = []

        def launch(argv):
            names.append(pathlib.Path(argv[argv.index("--report") + 1]).name)
            child = Child()
            child.live = False
            return child
        for boot in (self.BOOT, "f" * 16):
            with mock.patch.object(self, "BOOT", boot):
                runs = self.live_runs(launch=launch)
            runs._resume_child(self.RUN)
        self.assertEqual(names, [f"resume-{self.RUN}-{boot}.json" for boot in (self.BOOT, "f" * 16)])


ACCEPT_RUN = "item-" + "0a" * 8
WAITS = {"run": ACCEPT_RUN, "state": "accepting", "plan_hash": "b" * 64, "brief_hash": "c" * 64, "commit": "a" * 40,
         "plan_size": "small", "numbers": [2]}


class WaitingReportTest(unittest.TestCase):
    """AC7ACCEPT4-PS: the caps of the report about the runs that wait."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / "waiting.json"

    def read(self, runs, pad=0):
        self.path.write_bytes(json.dumps({"end": "done", "runs": runs}).encode("utf-8") + b" " * pad)
        return src.read_waiting_report(self.path)

    def test_neg_a_report_with_more_runs_than_the_cap_is_refused(self):
        runs = [{**WAITS, "run": f"item-{n:016x}"} for n in range(src.WAITING_CAP + 1)]
        self.assertEqual(self.read(runs[:-1]), {run["run"]: run for run in runs[:-1]})
        self.assertIsNone(self.read(runs))

    def test_neg_an_entry_that_is_not_well_formed_hides_no_other(self):
        bad = {"run": "item-" + "0b" * 8}
        for name, entry in (("no example for him", {**WAITS, **bad, "numbers": []}), ("no dict", [WAITS]),
                            ("nothing", None), ("a key less", bad), ("a key more", {**WAITS, **bad, "x": 1}),
                            ("a run id of another form", {**WAITS, "run": "r"}),
                            ("a run id that is a list", {**WAITS, "run": [ACCEPT_RUN]}),
                            ("a state of another run", {**WAITS, **bad, "state": "done"}),
                            ("yes as a number", {**WAITS, **bad, "numbers": [True]}),
                            ("the same run again", {**WAITS, "commit": "d" * 40})):
            with self.subTest(name):
                self.assertEqual(self.read([WAITS, entry]), {ACCEPT_RUN: WAITS})
                if name != "the same run again":
                    self.assertEqual(self.read([entry, WAITS]), {ACCEPT_RUN: WAITS})
        going_on = {**WAITS, **bad, "state": "integrating", "numbers": []}
        self.assertEqual(self.read([going_on, WAITS]), {bad["run"]: going_on, ACCEPT_RUN: WAITS})

    def test_neg_a_report_over_the_byte_cap_is_refused(self):
        self.assertEqual(self.read([WAITS]), {ACCEPT_RUN: WAITS})
        pad = src.WAITING_BYTES - self.path.stat().st_size
        self.assertEqual(self.read([WAITS], pad), {ACCEPT_RUN: WAITS})
        self.assertIsNone(self.read([WAITS], pad + 1))


class KeepPageTest(unittest.TestCase):
    """AC7ACCEPT4-PS: which summary page of a delivery reaches the folder that "Aç" reads."""

    NAME, KEPT = f"tarif-teslim-{ACCEPT_RUN}", f"teslim-{ACCEPT_RUN}.md"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.deliveries, self.out = self.root / "teslim", self.root / "cikti"
        self.deliveries.mkdir()

    def page(self, folder, raw=b"Teslim"):
        folder.mkdir()
        (folder / src.PAGE).write_bytes(raw)

    def keep(self):
        return src.keep_page(self.deliveries, self.NAME, ACCEPT_RUN, self.out)

    def refused(self):
        self.assertIsNone(self.keep())
        self.assertFalse(self.out.exists())

    def test_neg_a_run_id_of_another_type_keeps_no_page(self):
        self.page(self.deliveries / self.NAME)
        for odd in (None, 7, b"x", ["x"]):
            with self.subTest(odd):
                self.assertIsNone(src.keep_page(self.deliveries, self.NAME, odd, self.out))
        self.assertFalse(self.out.exists())

    def test_neg_a_page_over_the_cap_is_not_kept(self):
        self.page(self.deliveries / self.NAME, b"x" * (src.PAGE_CAP + 1))
        self.refused()
        (self.deliveries / self.NAME / src.PAGE).write_bytes(b"x" * src.PAGE_CAP)
        self.assertEqual(self.keep(), self.KEPT)
        self.assertEqual([p.name for p in self.out.iterdir()], [self.KEPT])
        self.assertEqual((self.out / self.KEPT).stat().st_size, src.PAGE_CAP)

    def link(self, other, link):
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(other), str(link))
        else:
            link.symlink_to(other, target_is_directory=True)

    def test_neg_a_page_with_a_second_name_is_not_kept(self):
        """A hard link shows no link: the text could be that of any file on the disk."""
        self.page(self.deliveries / self.NAME)
        page, other = self.deliveries / self.NAME / src.PAGE, self.root / "baska.txt"
        page.unlink()
        other.write_bytes(b"not a page")
        os.link(other, page)
        self.refused()
        other.unlink()  # one name again
        self.assertEqual(self.keep(), self.KEPT)

    def test_neg_a_page_changed_for_another_file_while_it_is_opened_is_not_kept(self):
        self.page(self.deliveries / self.NAME)
        other, real = self.root / "baska.txt", open
        other.write_bytes(b"not a page")

        def opened(path, *args):
            return real(other if pathlib.Path(path).name == src.PAGE else path, *args)
        with mock.patch.object(src, "open", opened, create=True):
            self.refused()

    def test_neg_a_linked_output_folder_is_not_written_to(self):
        self.page(self.deliveries / self.NAME)
        other = self.root / "baska"
        (other / "alt").mkdir(parents=True)
        self.link(other, self.root / "bag")
        for name, out in (("the folder", self.root / "bag"), ("the folder above it", self.root / "bag" / "alt"),
                          ("one that is to be made", self.root / "bag" / "yeni" / "cikti")):
            with self.subTest(name):
                self.out = out
                self.assertIsNone(self.keep())
                self.assertEqual([p.name for p in other.rglob("*")], ["alt"])

    def test_neg_an_output_folder_changed_for_a_link_just_before_the_write_gets_no_text(self):
        self.page(self.deliveries / self.NAME)
        other, real, written = self.root / "baska", pathlib.Path.mkdir, []
        other.mkdir()

        def made(path, *args, **more):
            real(path, *args, **more)
            if path == self.out:  # after the first look at the folder
                path.rmdir()
                self.link(other, path)

        def opened(path, mode):
            f = open(path, mode)
            if mode == "xb":
                write = mock.Mock(wraps=f)
                write.__enter__ = lambda _f: write
                write.__exit__ = lambda _f, *_a: f.close()
                write.write = written.append
                return write
            return f
        with mock.patch.object(pathlib.Path, "mkdir", made), mock.patch.object(src, "open", opened, create=True):
            self.assertIsNone(self.keep())
        self.assertTrue(src._linked(self.out))
        self.assertEqual((written, list(other.iterdir())), ([], []))

    def test_neg_a_linked_delivery_folder_is_not_followed(self):
        other, link = self.root / "baska", self.deliveries / self.NAME
        self.page(other)
        self.link(other, link)
        self.assertTrue((link / src.PAGE).is_file())  # only the rule keeps it out
        self.refused()

    def test_neg_a_linked_page_is_not_followed(self):
        # A file link needs a right that not every Windows user has: only the answer about the page is faked.
        self.page(self.deliveries / self.NAME)
        with mock.patch.object(pathlib.Path, "is_symlink", lambda path: path.name == src.PAGE):
            self.refused()
        self.assertEqual(self.keep(), self.KEPT)


class NextCardRefusalTest(unittest.TestCase):
    """AC7ACCEPT4-PS: each way the next accept card of a result is refused by name, not lost."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = pathlib.Path(tmp.name) / "state"
        (self.state / "work_briefs").mkdir(parents=True)
        self.folder, self.accepts = self.state / src.ACCEPT_DIR, src.Accepts(self.state)

    def facts(self, text="liste açılır"):
        got = {"goal": "tarif saklamak", "users": "ben", "platform": "Windows",
               "target_location": os.path.realpath(self.state.parent / "tarif"),
               "definition_of_done": "tarif aranıyor", "constraints": "yok", "out_of_scope": "bulut",
               "data_sensitivity": "düşük", "outgoing_or_money": False,
               "acceptance_examples": [{"text": "tarif ekle", "check": "test_add"},
                                       {"text": text, "check": "aç ve bak", "manual": True}]}
        name = ACCEPT_RUN.removeprefix("item-") + ".json"
        (self.state / "work_briefs" / name).write_text(json.dumps(got), encoding="utf-8")
        read = src.work_contract.contract(clarify.fill_brief(clarify.ProjectBrief(), got))
        self.assertIs(type(read), src.work_contract.Contract)
        return {**WAITS, "brief_hash": read.digest}

    def test_a_good_result_gets_its_card(self):
        card = self.accepts.next_card(self.facts())
        self.assertIs(type(card), src.accept_card.AskCard)
        self.assertIn("liste açılır", card.text)

    def test_neg_a_folder_that_cannot_be_made_is_io(self):
        self.folder.write_bytes(b"")
        self.assertEqual(self.accepts.next_card(self.facts()), src.Refused("io"))

    def test_neg_answers_for_another_result_are_named(self):
        facts = self.facts()
        self.folder.mkdir()
        old = src.accept_card.Answer(ACCEPT_RUN, facts["plan_hash"], facts["brief_hash"], "d" * 40, accepted=(2,))
        self.assertIs(src.accept_store.record(self.folder, old), True)
        self.assertEqual(self.accepts.next_card(facts), src.Refused("other_result"))

    def test_neg_an_example_that_fits_no_card_is_too_long(self):
        facts = self.facts("\\" * 1500)  # the card writes each of them twice
        self.assertEqual(self.accepts.next_card(facts), src.Refused("too_long"))
        self.assertIsNone(self.accepts._asked(ACCEPT_RUN))

    def test_neg_a_card_that_is_refused_keeps_its_code(self):
        facts = self.facts()
        real = src.accept_card
        with mock.patch.object(src, "accept_card", mock.Mock(wraps=real, AskCard=real.AskCard, Pending=real.Pending)) as card:
            card.ask_card = lambda asked: src.accept_store.Refusal("unsafe", "a test")  # the store asks the real module, so only this step fails
            self.assertEqual(self.accepts.next_card(facts), src.Refused("unsafe"))
        self.assertIsNone(self.accepts._asked(ACCEPT_RUN))
