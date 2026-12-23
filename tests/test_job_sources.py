"""JOBSRC1: real job sources and stoppers (temp dirs and fakes only)."""

import json
import os
import pathlib
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from jarvis import job_registry as jr
from jarvis import job_sources as src
from jarvis import turn_jobs as tj
from jarvis import talk_redact, work_card, work_inbox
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
        self.assertEqual(self.sources.jobs()[-1].title, "sendMessage")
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
                      {"reason": "ş \U0001f600", "lost_notices": 1}):
            report = {"end": "failed", "runs": [], **extra}
            self.assertEqual(self.read(report), report)

    def test_bad_optional_key_drops_the_whole_report(self):
        for extra in ({"reason": ""}, {"reason": "x" * (src.REASON_CAP + 1)}, {"reason": "a\nb"}, {"reason": None},
                      {"reason": ["a"]}, {"reason": "\u202e"}, {"lost_notices": 0}, {"lost_notices": True},
                      {"lost_notices": -1}, {"lost_notices": 1.0}, {"lost_notices": src.LOST_CAP + 1},
                      {"lost_notices": "1"}, {"lost": 1}, {"reason": "a", "more": 1}):
            with self.subTest(extra=extra):
                self.assertIsNone(self.read({"end": "failed", "runs": [], **extra}))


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
        self.addCleanup(runs.close_all)
        return runs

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
