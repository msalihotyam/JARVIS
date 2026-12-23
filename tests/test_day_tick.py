"""DAYTICK1: the evening day summary goes to the talk log once a day from 21:30 local (AC9).

Fake wall clock, temp root, real KeyedFile talk log; no real talk/, no live DB, no network."""
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import day_summary, job_sources, talk_tg_out
from jarvis.face import local_service, service_host
from tests.test_job_sources import deny_list

TR = timezone(timedelta(hours=3))


def wall(day, h, m, s=0):
    return datetime(2026, 12, day, h, m, s, tzinfo=TR).timestamp()


class FakeSources(job_sources.Sources):
    def __init__(self, rows):  # noqa: D107 - no real job store: only jobs() is read
        self._rows = rows

    def jobs(self):
        return list(self._rows)


class RaisingLog:
    def __init__(self, inner):
        self.inner, self.calls = inner, 0

    def read(self):
        return self.inner.read()

    def append(self, _key, _line):
        self.calls += 1
        raise OSError("disk")


class DayTickTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = [wall(17, 21, 30)]
        self.state = self.root / "talk" / "state" / "day_tick.txt"
        self.log = local_service.KeyedFile(self.root / "talk" / local_service.LOG_NAME)

    def host(self, jobs=None, log=None, **parts):
        host = service_host.build(self.root, NS(), {"wall": lambda: self.now[0], **parts})
        host._log = self.log if log is None else log
        host._jobs = FakeSources([]) if jobs is None else jobs
        return host

    def summaries(self):
        return [x for x in self.log.read() if x["key"].startswith("reply:daysum-")]

    def job(self, title):
        return NS(title=title, state="done", started=int(wall(17, 9, 0) * 1000), ended=int(wall(17, 9, 5) * 1000))

    def test_day_tick_dora_hit_sends_refused_line(self):
        seen = []
        host = self.host(FakeSources([self.job("rapor")]), screen=lambda t: seen.append(t) or (False, "deny"))
        host._day_tick()
        self.assertEqual(seen, ["Bugün 1 iş: 1 bitti\n• rapor — bitti"])  # the summary itself is screened
        self.assertEqual([x["text"] for x in self.summaries()], [day_summary.REFUSED])
        self.assertEqual(host._counts["day_tick_errors"], 0)

    def test_day_tick_screen_error_fails_closed(self):
        class Str(str):
            pass

        class Tup(tuple):
            pass

        class Any:
            def __eq__(self, other):
                return True

            __hash__ = None

        # DAYSHOW1FIX2: each of these == (True, "") but is not exactly it
        from decimal import Decimal
        bads = (mock.Mock(side_effect=RuntimeError("screen")), lambda t: None, lambda t: (True, "x"),
                lambda t: [True, ""], lambda t: True, lambda t: (1, ""), lambda t: (1.0, ""), lambda t: (1 + 0j, ""),
                lambda t: (Decimal(1), ""), lambda t: (True, Str("")), lambda t: Tup((True, "")), lambda t: Any(),
                lambda t: (True, "", None), lambda t: (True,))
        for n, bad in enumerate(bads):
            with self.subTest(n=n):
                self.log = local_service.KeyedFile(self.root / f"talk{n}" / local_service.LOG_NAME)  # a fresh day
                self.state.unlink(missing_ok=True)
                host = self.host(FakeSources([self.job("rapor")]), screen=bad)
                host._day_tick()
                self.assertEqual([x["text"] for x in self.summaries()], [day_summary.REFUSED])
                self.assertNotIn("rapor", " ".join(x["text"] for x in self.summaries()))
                self.assertEqual(host._counts["day_tick_errors"], 0)

    def test_day_tick_secret_shaped_title_not_sent(self):
        secret = "sk-" + "ant-" + "x" * 40
        host = self.host(FakeSources([self.job(secret)]))  # the real Dora screen
        host._day_tick()
        self.assertEqual([x["text"] for x in self.summaries()], [day_summary.REFUSED])
        self.assertNotIn(secret, " ".join(x["text"] for x in self.log.read()))
        self.assertEqual(self.state.read_text(encoding="ascii"), "2026-12-17")

    def test_day_tick_clean_summary_unchanged(self):
        job = self.job("rapor")
        self.host(FakeSources([job]))._day_tick()  # the real Dora screen lets a clean summary through as it is
        want = day_summary.summarize_at([("rapor", "done", job.started, job.ended)], self.now[0])
        self.assertEqual([x["text"] for x in self.summaries()], [want])

    def test_before_2130_sends_nothing(self):
        self.now[0] = wall(17, 21, 29, 59)
        host = self.host()
        host._day_tick()
        self.assertEqual((self.summaries(), self.state.exists(), host._counts["day_tick_errors"]), ([], False, 0))

    def test_at_2130_appends_one_entry(self):
        job = NS(title="rapor", state="done", started=int(wall(17, 9, 0) * 1000), ended=int(wall(17, 9, 5) * 1000))
        self.log.append("in:pc:b-000000001", {"key": "in:pc:b-000000001", "kind": "text", "text": "x", "time": 41})
        host = self.host(FakeSources([job]))
        host._day_tick()
        got = self.summaries()
        self.assertEqual(got, [{"key": "reply:daysum-2026-12-17", "kind": "reply", "time": 42,
                                "text": day_summary.summarize_at([("rapor", "done", job.started, job.ended)], self.now[0])}])
        self.assertEqual(got[0]["text"], "Bugün 1 iş: 1 bitti\n• rapor — bitti")
        self.assertEqual(self.state.read_text(encoding="ascii"), "2026-12-17")
        self.assertEqual(host._counts["day_tick_errors"], 0)

    def test_second_pass_same_day_appends_nothing(self):
        host = self.host()
        host._day_tick()
        self.now[0] = wall(17, 23, 59, 59)
        host._day_tick()
        self.assertEqual(len(self.summaries()), 1)

    def test_restart_same_day_appends_nothing(self):
        self.host()._day_tick()
        self.now[0] = wall(17, 22, 0)
        with mock.patch.object(day_summary, "summarize_at", side_effect=AssertionError("not asked")):
            fresh = self.host()
            fresh._day_tick()
        self.assertEqual((len(self.summaries()), fresh._counts["day_tick_errors"]), (1, 0))

    def test_next_day_appends_again(self):
        host = self.host()
        host._day_tick()
        self.now[0] = wall(18, 9, 0)
        host._day_tick()  # the 18th before 21:30: nothing yet
        self.assertEqual(len(self.summaries()), 1)
        self.now[0] = wall(18, 21, 30)
        host._day_tick()
        self.assertEqual([x["key"] for x in self.summaries()], ["reply:daysum-2026-12-17", "reply:daysum-2026-12-18"])
        self.assertEqual(self.state.read_text(encoding="ascii"), "2026-12-18")

    def test_clock_moved_back_does_not_resend_or_rewrite(self):
        self.state.parent.mkdir(parents=True)
        self.state.write_text("2026-12-18", encoding="ascii")
        before = self.state.stat().st_mtime_ns
        host = self.host()
        host._day_tick()
        self.assertEqual((self.summaries(), self.state.read_text(encoding="ascii")), ([], "2026-12-18"))
        self.assertEqual(self.state.stat().st_mtime_ns, before)

    def test_malformed_file_writes_today_and_sends_nothing(self):
        self.state.parent.mkdir(parents=True)
        for bad in (b"garbage", b"2026-12-1x", b"2026/12/16", b"\xff\xfe", b"2026-12-16\n", b""):
            with self.subTest(bad=bad):
                self.state.write_bytes(bad)
                host = self.host()
                host._day_tick()
                self.assertEqual(self.summaries(), [])
                self.assertEqual(self.state.read_text(encoding="ascii"), "2026-12-17")

    def test_empty_day_sends_fixed_empty_line(self):
        old = NS(title="dün", state="done", started=int(wall(16, 9, 0) * 1000), ended=None)
        self.host(FakeSources([old]))._day_tick()
        self.assertEqual([x["text"] for x in self.summaries()], [day_summary.EMPTY])

    def test_neg_refused_source_without_rows_sends_the_refused_line(self):
        self.host(job_sources.Refused("marks_unreadable"))._day_tick()
        self.assertEqual([x["text"] for x in self.summaries()], [day_summary.REFUSED])

    def test_file_written_before_entry(self):
        bad = RaisingLog(self.log)
        host = self.host(log=bad)
        host._day_tick()
        self.assertEqual((bad.calls, host._counts["day_tick_errors"]), (1, 1))
        self.assertEqual(self.state.read_text(encoding="ascii"), "2026-12-17")
        host._day_tick()  # no retry the same day
        self.assertEqual((bad.calls, host._counts["day_tick_errors"], self.summaries()), (1, 1, []))

    def test_halt_set_appends_nothing(self):
        host = self.host()
        host._halt.set()
        host._day_tick()
        self.assertEqual((self.summaries(), self.state.exists()), ([], False))


class DayTickLoopTests(DayTickTests.__base__):
    """The tick runs inside the phone loop, before the phone step, and never stops it."""

    setUp = DayTickTests.setUp
    host = DayTickTests.host

    def run_phone(self, host):
        seen = []

        def step(lines, *_a, **_k):
            seen.append(lines)
            host._halt.set()
        host._p["phone_step"], host._p["phone_interval"] = step, 0.01
        host._tg = {"client": NS(), "delivery_log": NS(), "chat_id": 1, "redact": None}
        host._phone()
        return seen

    def test_tick_error_does_not_stop_phone_step(self):
        host = self.host()
        with mock.patch.object(day_summary, "summarize_at", side_effect=RuntimeError("x")):
            seen = self.run_phone(host)
        self.assertEqual((len(seen), host._counts["day_tick_errors"], host._counts["phone_steps"]), (1, 1, 1))

    def test_entry_goes_through_phone_step_unchanged(self):
        host = self.host()
        seen = self.run_phone(host)
        entry = {"key": "reply:daysum-2026-12-17", "kind": "reply", "text": day_summary.EMPTY, "time": 1}
        self.assertEqual(seen, [[entry]])
        self.assertIn(entry["key"], talk_tg_out._replies(seen[0]))  # the real step's own line check takes it
        refused = talk_tg_out.step(seen[0], NS(), NS(), NS(now=lambda: 0), {"enabled": True, "chat_id": 0})
        self.assertEqual(getattr(refused, "reason", None), "bad_settings")  # a wrong chat id is still refused


class DayTickRaceTests(DayTickTests.__base__):
    """CK10: the talk log has two writers now, the core worker and the phone thread's tick."""

    setUp = DayTickTests.setUp
    host = DayTickTests.host

    def test_core_append_and_tick_both_land(self):
        host = self.host()
        go = threading.Barrier(2)

        def core():
            go.wait(5)
            for n in range(50):
                key = f"reply:b-{n:09d}"
                self.log.append(key, {"key": key, "kind": "reply", "text": "ok", "time": n})
        t = threading.Thread(target=core)
        t.start()
        go.wait(5)
        host._day_tick()
        t.join(5)
        keys = [x["key"] for x in self.log.read()]
        self.assertEqual(len(keys), 51)
        self.assertEqual(keys.count("reply:daysum-2026-12-17"), 1)
        self.assertEqual(host._counts["day_tick_errors"], 0)


class DayJournalTickTests(DayTickTests.__base__):
    """AC9JOURNALWIRE1: the summary reads the day journal, so a restart or the 20-record cap loses no job."""

    host = DayTickTests.host
    summaries = DayTickTests.summaries

    def setUp(self):
        DayTickTests.setUp(self)
        deny_list(self, self.root)
        (self.root / "talk" / "state").mkdir(parents=True)

    def sources(self):
        got = job_sources.make(self.root / "talk" / "state", clock=lambda: wall(17, 9, 0))
        self.assertIsInstance(got, job_sources.Sources)
        return got

    def run_job(self, sources, title):
        self.assertIsNone(sources.end(sources.begin("send_to_phone", title, stoppable=True), True))

    def test_neg_unreadable_journal_gives_refused_line(self):
        sources = self.sources()
        self.run_job(sources, "rapor")
        with open(self.root / "talk" / "state" / "job_day-2026-12-17.jsonl", "ab") as f:
            f.write(b"{broken\n")
        host = self.host(sources, screen=lambda _t: (True, ""))
        host._day_tick()
        self.assertEqual([x["text"] for x in self.summaries()], [day_summary.REFUSED])
        self.assertEqual(host._counts["day_tick_errors"], 0)

    def test_neg_day_text_answers_bad_clock_values(self):
        host = self.host(self.sources(), screen=lambda _t: (True, ""))
        for bad in (None, "x", True, float("nan"), float("inf"), 10 ** 30, [], object()):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(host.day_text(bad), day_summary.REFUSED)

    def test_finished_job_in_summary_after_restart(self):
        self.run_job(self.sources(), "rapor")
        after = self.sources()  # the next process: no record in memory
        self.assertEqual(after.jobs(), [])
        host = self.host(after, screen=lambda _t: (True, ""))
        host._day_tick()
        self.assertEqual([x["text"] for x in self.summaries()], ["Bugün 1 iş: 1 bitti\n• rapor — bitti"])

    def test_refused_sources_send_the_refused_line_and_the_journal_rows(self):
        """CDX F5: no job sources at this start; the journal still holds the earlier process's job."""
        host = self.host(screen=lambda _t: (True, ""))
        host._jobs = job_sources.Refused("marks_unreadable")
        self.assertEqual(host.day_text(self.now[0]), day_summary.REFUSED)  # no rows: never "no jobs today"
        self.run_job(self.sources(), "rapor")
        host._day_tick()
        self.assertEqual([x["text"] for x in self.summaries()],
                         [day_summary.REFUSED + "\nBugün 1 iş: 1 bitti\n• rapor — bitti"])

    def test_neg_refused_sources_and_unreadable_journal_give_one_refused_line(self):
        self.run_job(self.sources(), "rapor")
        with open(self.root / "talk" / "state" / "job_day-2026-12-17.jsonl", "ab") as f:
            f.write(b"{broken\n")
        host = self.host(screen=lambda _t: (True, ""))
        host._jobs = job_sources.Refused("marks_unreadable")
        self.assertEqual(host.day_text(self.now[0]), day_summary.REFUSED)

    def test_neg_refused_sources_still_screen_the_text(self):
        self.run_job(self.sources(), "rapor")
        host = self.host(screen=lambda t: ("rapor" not in t, "deny"))
        host._jobs = job_sources.Refused("marks_unreadable")
        self.assertEqual(host.day_text(self.now[0]), day_summary.REFUSED)

    def test_summary_counts_more_than_20_jobs(self):
        sources = self.sources()
        for n in range(25):
            self.run_job(sources, f"iş {n}")
        self.assertEqual(len(sources.jobs()), 20)
        text = self.host(sources, screen=lambda _t: (True, "")).day_text(self.now[0])
        self.assertEqual(text.splitlines()[0], "Bugün 25 iş: 25 bitti")
        self.assertEqual(text.splitlines()[-1], "… ve 5 iş daha")


class _Drawn:
    """Each drawn view notifies a Condition, so the test waits on events, not time."""

    def __init__(self, inner, cond):
        self.inner, self.cond = inner, cond

    def show(self, model):
        self.inner.show(model)
        with self.cond:
            self.cond.notify_all()


class DayShowHostTests(unittest.TestCase):
    """CK13 / DAYSHOW1: service_host.build, the real talk log and core; the screened day line is one system row
    in the local window (port.LOCAL_DEVICE) and a paired remote (net_server Harness, FakeConn, no socket)."""

    def test_refused_day_is_shown_in_local_and_remote_views(self):
        from jarvis.face import port as fport
        from jarvis.face import service_config, wire
        from tests import test_face_service_host as tsh
        from tests.test_face_net_server import Harness, req
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ticks, cond = [1000.0], threading.Condition()

        def clock():
            ticks[0] += 0.01
            return ticks[0]

        def service(*a, view, **k):
            return local_service.LocalService(*a, view=_Drawn(view, cond), **k)

        def serve(*_a, **_k):
            listening = threading.Event()
            listening.set()
            return NS(listening=listening, stop=lambda *_a: "stopped")
        store = NS(load=lambda *_a: fport.Refusal("missing"), load_address=lambda *_a: fport.Refusal("missing"),
                   save=lambda *_a: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": tsh.Brain, "clock": clock, "wall": lambda: wall(17, 21, 30),
                 "service": service, "serve": serve, "server_options": {},
                 "dictation": tsh._no_home_dictation, "tts": tsh._no_tts}
        host = service_host.build(Path(tmp.name), service_config.ServiceConfig(), parts)
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5.0)
        secret = "sk-" + "ant-" + "x" * 40
        started = int(wall(17, 9, 0) * 1000)
        host._jobs = FakeSources([NS(title=secret, state="done", started=started, ended=started + 5000)])
        host._day_tick()  # the phone thread's tick, on the host's own talk log
        svc = host._service
        self.assertIs(type(svc.send({"name": "send_text", "text": "hi"}, device=fport.LOCAL_DEVICE)), fport.Command)

        def day(rows):
            return [(r.who, r.text) for r in rows if r.text == day_summary.REFUSED]
        with cond:  # every draw notifies; the timeout is only a hang guard, never asserted on
            self.assertTrue(cond.wait_for(lambda: day(svc.view(fport.LOCAL_DEVICE).rows), 60))
        local = svc.view(fport.LOCAL_DEVICE).rows
        h = Harness(self, service=svc)
        _dev, key = h.pair("remote")
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        self.assertEqual(status, 200)
        remote = wire.decode_view(body)[2].rows
        for name, rows in (("local", local), ("remote", remote)):
            with self.subTest(view=name):
                self.assertEqual(day(rows), [(fport.WHO["system"], day_summary.REFUSED)])
                self.assertFalse([r for r in rows if secret in (r.text or "")])

    def test_job_of_the_earlier_process_is_shown_in_local_and_remote_views(self):
        """AC9JOURNALWIRE1: two hosts on one root; the second one's own Sources reads the first one's journal."""
        self.earlier_job(False, "Bugün 1 iş: 1 bitti\n• rapor — bitti")

    def test_refused_sources_show_the_earlier_job_in_local_and_remote_views(self):
        """CDX F5 / CK13: the second host's job sources refuse (job_stops.jsonl is a directory)."""
        self.earlier_job(True, day_summary.REFUSED + "\nBugün 1 iş: 1 bitti\n• rapor — bitti")

    def earlier_job(self, blocked, want):
        from jarvis.face import port as fport
        from jarvis.face import service_config, wire
        from tests import test_face_service_host as tsh
        from tests.test_face_net_server import Harness, req
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        deny_list(self, tmp.name)
        ticks, cond = [1000.0], threading.Condition()

        def clock():
            ticks[0] += 0.01
            return ticks[0]

        def service(*a, view, **k):
            return local_service.LocalService(*a, view=_Drawn(view, cond), **k)

        def serve(*_a, **_k):
            listening = threading.Event()
            listening.set()
            return NS(listening=listening, stop=lambda *_a: "stopped")
        store = NS(load=lambda *_a: fport.Refusal("missing"), load_address=lambda *_a: fport.Refusal("missing"),
                   save=lambda *_a: None, save_address=lambda *_a: None)
        real = job_sources.make

        def started():
            parts = {"store": lambda: store, "brain": tsh.Brain, "clock": clock, "wall": lambda: wall(17, 21, 30),
                     "service": service, "serve": serve, "server_options": {}, "screen": lambda _t: (True, ""),
                     "dictation": tsh._no_home_dictation, "tts": tsh._no_tts}
            host = service_host.build(Path(tmp.name), service_config.ServiceConfig(), parts)
            with mock.patch.object(job_sources, "make", lambda state: real(state, clock=lambda: wall(17, 9, 0))):
                self.assertIsNone(host.start())
            self.addCleanup(host.stop, 5.0)
            return host
        first = started()
        self.assertIsNone(first._jobs.end(first._jobs.begin("send_to_phone", "rapor", stoppable=True), True))
        first.stop(5.0)
        if blocked:
            marks = Path(tmp.name) / "talk" / "state" / "job_stops.jsonl"
            marks.unlink(missing_ok=True)
            marks.mkdir()
        host = started()
        if blocked:
            self.assertNotIsInstance(host._jobs, job_sources.Sources)
        else:
            self.assertEqual(host._jobs.jobs(), [])
        host._day_tick()
        svc = host._service
        self.assertIs(type(svc.send({"name": "send_text", "text": "hi"}, device=fport.LOCAL_DEVICE)), fport.Command)

        def day(rows):
            return [(r.who, r.text) for r in rows if "Bugün " in (r.text or "")]
        with cond:  # every draw notifies; the timeout is only a hang guard, never asserted on
            self.assertTrue(cond.wait_for(lambda: day(svc.view(fport.LOCAL_DEVICE).rows), 60))
        h = Harness(self, service=svc)
        _dev, key = h.pair("remote")
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        self.assertEqual(status, 200)
        for name, rows in (("local", svc.view(fport.LOCAL_DEVICE).rows), ("remote", wire.decode_view(body)[2].rows)):
            with self.subTest(view=name):
                self.assertEqual(day(rows), [(fport.WHO["system"], want)])


if __name__ == "__main__":
    unittest.main()
