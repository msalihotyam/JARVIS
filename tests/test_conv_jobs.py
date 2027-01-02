"""CONVJOBS1: conveyor board slices as JOBREG1 job records."""

import ast
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import conveyor_board  # noqa: E402
from jarvis import conv_job_source, conv_jobs, job_sources, tg_status  # noqa: E402
from jarvis.conv_jobs import BOARD_CAP, ConvJobs, jobs_from_board  # noqa: E402
from jarvis.job_registry import Job, Refused, View, build_view  # noqa: E402
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each  # noqa: E402

T0 = "2026-12-06T09:15:00+03:00"
E0 = int(datetime(2026, 12, 6, 6, 15, tzinfo=timezone.utc).timestamp())


def lane(sid="S1", title="Slice one", started=T0):
    return {"id": sid, "title": title, "model": "opus", "effort": "high", "tier": 1, "wave": 1,
            "started": started, "activity": None}


def event(sid="S1", status="PASS", time=T0, kind="bitti"):
    return {"time": time, "lane": sid, "kind": kind, "status": status}


def raw(lanes=(), events=(), queue=(), **extra):
    board = {"version": 1, "lanes": list(lanes), "events": list(events), "queue": list(queue), **extra}
    return json.dumps(board, ensure_ascii=True, separators=(",", ":")).encode("ascii")


class AcceptanceTests(unittest.TestCase):
    def test_lane_becomes_running_job(self):
        got = jobs_from_board(raw(lanes=[lane()]))
        self.assertEqual(got, ConvJobs((Job("conv:S1", "conveyor_slice", "Slice one", "running", None, False, E0, None),), 0))

    def test_started_is_floor_epoch_utc(self):
        got = jobs_from_board(raw(lanes=[lane(started="2026-12-06T09:15:00.999+03:00")]))
        self.assertEqual(got.jobs[0].started, E0)

    def test_finish_event_pass_is_done_other_is_failed(self):
        events = [event("A1", "PASS"), event("B1", "BLOCKED"), event("C1", None), event("D1", "pass")]
        got = jobs_from_board(raw(events=events))
        self.assertEqual([(j.id, j.state) for j in got.jobs],
                         [("conv:A1", "done"), ("conv:B1", "failed"), ("conv:C1", "failed"), ("conv:D1", "failed")])
        self.assertEqual(got.jobs[0], Job("conv:A1", "conveyor_slice", "A1", "done", None, False, E0, E0))
        self.assertEqual(got.skipped, 0)

    def test_only_newest_twenty_finish_events(self):
        events = [event(f"S{i}") for i in range(30)]
        got = jobs_from_board(raw(events=events))
        self.assertEqual([j.id for j in got.jobs], [f"conv:S{i}" for i in range(20)])

    def test_other_event_kinds_are_ignored_not_counted(self):
        events = [event("A1", kind="basladi"), event("B1"), event("C1", kind=None)]
        got = jobs_from_board(raw(events=events))
        self.assertEqual(([j.id for j in got.jobs], got.skipped), (["conv:B1"], 0))

    def test_queue_is_not_a_job(self):
        got = jobs_from_board(raw(queue=[{"id": "Q1", "title": "Queued"}, lane("Q2")]))
        self.assertEqual(got, ConvJobs((), 0))

    def test_lane_wins_over_event(self):
        got = jobs_from_board(raw(lanes=[lane("S1")], events=[event("S1", "PASS")]))
        self.assertEqual([(j.id, j.state) for j in got.jobs], [("conv:S1", "running")])
        self.assertEqual(got.skipped, 0)

    def test_window_is_taken_before_lane_wins(self):
        events = [event("S1")] + [event(f"E{i}") for i in range(19)] + [event("LATE")]
        got = jobs_from_board(raw(lanes=[lane("S1")], events=events))
        ids = [j.id for j in got.jobs]
        self.assertEqual(len(ids), 20)
        self.assertNotIn("conv:LATE", ids)

    def test_repeated_ids_first_wins(self):
        got = jobs_from_board(raw(lanes=[lane("S1", "first"), lane("S1", "second")],
                                  events=[event("E1", "PASS"), event("E1", "BLOCKED")]))
        self.assertEqual([(j.id, j.title, j.state) for j in got.jobs],
                         [("conv:S1", "first", "running"), ("conv:E1", "E1", "done")])

    def test_result_builds_a_registry_view(self):
        got = jobs_from_board(raw(lanes=[lane("S1"), lane("S2")], events=[event("S1"), event("E1", "BLOCKED")]))
        self.assertIsInstance(build_view(got.jobs), View)


class StatusWordTests(unittest.TestCase):
    """CONVROW1: each status word of a finish event has its state on purpose."""

    def rows(self, *events, lanes=()):
        got = jobs_from_board(raw(lanes=lanes, events=events))
        self.assertIsInstance(got, ConvJobs)
        self.assertEqual(got.skipped, 0)
        return [(j.id, j.state) for j in got.jobs]

    def test_neg_an_unknown_word_is_failed(self):
        for word in ("NEWWORD", "green", "Stopped", " PASS", "PASS ", "ci_pending", "CI_PENDING2", "", None, 1, True,
                     1.5, [], ["PASS"], {}, {"PASS": 1}):
            with self.subTest(word=word):
                self.assertEqual(self.rows(event("A1", word)), [("conv:A1", "failed")])
        no_word = event("A1")
        del no_word["status"]
        self.assertEqual(self.rows(no_word), [("conv:A1", "failed")])

    def test_neg_a_train_that_waits_for_ci_is_not_failed(self):
        self.assertEqual(self.rows(event("INT-TRAIN970", "CI_PENDING"), event("A1", "PASS")), [("conv:A1", "done")])

    def test_neg_a_blocked_lane_is_not_done(self):
        for word in ("BLOCKED", "STOP", "FAIL", "FAILED", "RED", "PARTIAL", "DEAD", "STUCK", "MISSING"):
            with self.subTest(word=word):
                self.assertEqual(self.rows(event("A1", word)), [("conv:A1", "failed")])

    def test_neg_an_older_finish_does_not_come_back_while_the_train_waits(self):
        for older in ("BLOCKED", "GREEN"):
            with self.subTest(older=older):
                self.assertEqual(self.rows(event("T1", "CI_PENDING"), event("T1", older)), [])

    def test_neg_a_waiting_event_without_a_usable_time_or_id_is_skipped(self):
        got = jobs_from_board(raw(events=[event("T1", "CI_PENDING", time="soon"), event("t 1", "CI_PENDING")]))
        self.assertEqual(got, ConvJobs((), 2))

    def test_a_green_train_is_done(self):
        got = jobs_from_board(raw(events=[event("INT-TRAIN970", "GREEN")]))
        self.assertEqual(got, ConvJobs((Job("conv:INT-TRAIN970", "conveyor_slice", "INT-TRAIN970", "done", None,
                                            False, E0, E0),), 0))

    def test_the_real_board_of_a_train_that_waits_and_then_is_green(self):
        """events.jsonl -> conveyor_board -> jobs: no row while the train waits, then one row, done."""
        finishes = [("15:45", "CI_PENDING"), ("16:05", "GREEN")]
        for count, want in ((1, []), (2, [("conv:INT-TRAIN970", "done")])):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as root:
                base = Path(root) / "build" / "conveyor"
                base.mkdir(parents=True)
                lines = [json.dumps({"ts": f"2027-01-02T{at}:00+03:00", "event": "finish", "lane": "INT-TRAIN970",
                                     "status": word}) for at, word in finishes[:count]]
                (base / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
                now = conveyor_board.parse_time("2027-01-02T16:10:00+03:00")
                board = conveyor_board.build(root, now, write_samples=False)
                self.assertEqual(len(board["events"]), count)
                got = jobs_from_board(conveyor_board.dumps(board).encode("utf-8"))
                self.assertEqual(([(j.id, j.state) for j in got.jobs], got.skipped), (want, 0))

    def test_every_good_word_is_done(self):
        for word in ("PASS", "COMPLETE", "DONE", "GREEN", "OK", "INTEGRATED"):
            with self.subTest(word=word):
                self.assertEqual(self.rows(event("A1", word)), [("conv:A1", "done")])

    def test_an_asked_stop_is_stopped(self):
        for word in ("STOPPED", "DROPPED"):
            with self.subTest(word=word):
                got = jobs_from_board(raw(events=[event("A1", word)]))
                self.assertEqual(got, ConvJobs((Job("conv:A1", "conveyor_slice", "A1", "stopped", None, False,
                                                    E0, E0),), 0))

    def test_two_events_of_one_lane_give_the_newest(self):
        later = "2026-12-06T09:30:00+03:00"
        got = jobs_from_board(raw(events=[event("T1", "GREEN", time=later), event("T1", "CI_PENDING")]))
        self.assertEqual(got, ConvJobs((Job("conv:T1", "conveyor_slice", "T1", "done", None, False,
                                            E0 + 900, E0 + 900),), 0))
        self.assertEqual(self.rows(event("T1", "BLOCKED", time=later), event("T1", "CI_PENDING")),
                         [("conv:T1", "failed")])

    def test_a_running_lane_wins_over_its_waiting_event(self):
        self.assertEqual(self.rows(event("S1", "CI_PENDING"), lanes=[lane("S1")]), [("conv:S1", "running")])

    def test_the_module_text_names_every_word_of_the_table(self):
        words = set(conv_jobs.__doc__.replace('"', " ").replace(":", " ").split())
        self.assertLessEqual(set(conv_jobs.STATE_OF_WORD), words)

    def test_every_record_goes_through_make_job(self):
        """Each row is the very object that make_job returned, and a record that make_job refuses is no row."""
        board = raw(lanes=[lane("S1")], events=[event("A1", "GREEN"), event("B1", "BLOCKED"), event("C1", "STOPPED"),
                                                event("D1", "NEWWORD"), event("T1", "CI_PENDING")])
        made, real = [], conv_jobs.make_job

        def record(*args):
            made.append(real(*args))
            return made[-1]

        with mock.patch.object(conv_jobs, "make_job", record):
            got = jobs_from_board(board)
        self.assertEqual([(j.id, j.state) for j in got.jobs],
                         [("conv:S1", "running"), ("conv:A1", "done"), ("conv:B1", "failed"), ("conv:C1", "stopped"),
                          ("conv:D1", "failed")])
        for job in got.jobs:
            self.assertTrue(any(job is one for one in made), job)
        self.assertEqual(len(made), 6)  # the waiting train too, though it gives no row
        with mock.patch.object(conv_jobs, "make_job", lambda *args: Refused("no")):
            self.assertEqual(jobs_from_board(board), ConvJobs((), 6))

    def test_the_phone_says_the_same_words(self):
        """board.json -> the real job source -> the /durum text of the phone."""
        green, waits = event("T1", "GREEN"), event("T1", "CI_PENDING")
        idle = "Şu an çalışan iş yok."
        cases = [((), [event("A1", word)], f"{idle}\nSon işler (1):\n- konveyör işi: 1 {said}")
                 for word, said in (("PASS", "bitti"), ("GREEN", "bitti"), ("BLOCKED", "başarısız"),
                                    ("NEWWORD", "başarısız"), ("STOPPED", "durduruldu"), ("DROPPED", "durduruldu"))]
        cases += [((), [waits], idle), ((), [green, waits], f"{idle}\nSon işler (1):\n- konveyör işi: 1 bitti"),
                  ([lane("S1")], [waits], "Şu an açık iş: 1\n- konveyör işi: 1 sürüyor")]
        for lanes, events, want in cases:
            with self.subTest(events=events), tempfile.TemporaryDirectory(dir=ROOT / "tests" / "fixtures") as root:
                (Path(root) / "state").mkdir()
                path = Path(root) / "board.json"
                path.write_bytes(raw(lanes=lanes, events=events))
                inner = job_sources.make(Path(root) / "state", clock=lambda: E0 + 100)
                self.assertEqual(tg_status.answer(conv_job_source.attach(inner, path).jobs()), want)


class InputContractTests(unittest.TestCase):
    def test_non_bytes_refused(self):
        each(self, (None, raw().decode("ascii"), bytearray(raw()), memoryview(raw()), 1),
             lambda v: self.assertIsInstance(jobs_from_board(v), Refused))

    def test_size_cap(self):
        base = raw(lanes=[lane()])
        self.assertIsInstance(jobs_from_board(base + b" " * (BOARD_CAP - len(base))), ConvJobs)
        self.assertEqual(jobs_from_board(base + b" " * (BOARD_CAP - len(base) + 1)), Refused("too large"))

    def test_strict_utf8_json(self):
        board = json.dumps({"lanes": [lane()]})
        for bad in (b"\xef\xbb\xbf" + board.encode(), board.encode("utf-16"), b"\xff" + board.encode(), b"{\xed\xa0\x80}"):
            self.assertIsInstance(jobs_from_board(bad), Refused)

    def test_hostile_json_never_raises(self):
        def check(text):
            got = jobs_from_board(text.encode("utf-8"))
            if not isinstance(got, Refused):
                self.assertEqual(got, ConvJobs((), 0))  # a well-formed object without lanes/events
        each(self, HOSTILE_JSON, check)
        refused = (HOSTILE_JSON[0], HOSTILE_JSON[2], HOSTILE_JSON[3], HOSTILE_JSON[4], HOSTILE_JSON[5],
                   deep_json(), "[]", "null", HOSTILE_JSON[1], '{"lanes": [], "lanes": []}')
        each(self, refused, lambda v: self.assertIsInstance(jobs_from_board(v.encode("utf-8")), Refused))
        for const in ("NaN", "Infinity", "-Infinity"):
            self.assertEqual(jobs_from_board(b'{"lanes": [], "x": ' + const.encode() + b"}"), Refused("bad json"))
        for top in ("[]", "null", '"x"', "1"):
            self.assertEqual(jobs_from_board(top.encode()), Refused("not an object"))

    def test_lanes_events_not_a_list_are_empty(self):
        def check(v):
            board = json.dumps({"lanes": v, "events": v, "queue": v}).encode("ascii")
            self.assertEqual(jobs_from_board(board), ConvJobs((), 0))
        each(self, ({}, "x", 1, None, True, {"id": "S1"}), check)
        self.assertEqual(jobs_from_board(b"{}"), ConvJobs((), 0))

    def test_bad_ids_skipped_and_counted(self):
        def check(sid):
            got = jobs_from_board(raw(lanes=[lane(sid)], events=[event(sid)]))
            self.assertEqual(got, ConvJobs((), 2))
        each(self, HOSTILE_TEXT + ("../x", "", "s1", "S_1", "S.1", "S 1", "Ｓ1", None, 1, ["S1"]), check)

    def test_id_cap_59(self):
        ok, long = "A" * 59, "A" * 60
        got = jobs_from_board(raw(lanes=[lane(ok), lane(long)], events=[event(long)]))
        self.assertEqual(([j.id for j in got.jobs], got.skipped), (["conv:" + ok], 2))

    def test_title_cut_at_120(self):
        got = jobs_from_board(raw(lanes=[lane("A1", "x" * 120), lane("B1", "y" * 121), lane("C1", "z" * 10_240)]))
        a, b, c = (j.title for j in got.jobs)
        self.assertEqual(a, "x" * 120)
        self.assertEqual((len(b), b[-1], b[:-1]), (120, "…", "y" * 119))
        self.assertEqual((len(c), c[-1]), (120, "…"))

    def test_hostile_titles_never_raise(self):
        def check(title):
            got = jobs_from_board(raw(lanes=[lane(title=title)]))
            self.assertIsInstance(got, ConvJobs)
            self.assertEqual(len(got.jobs) + got.skipped, 1)
            for job in got.jobs:
                self.assertLessEqual(len(job.title), 120)
        each(self, HOSTILE_TEXT + (None, 1, ["t"], ""), check)
        bidi = jobs_from_board(raw(lanes=[lane(title="a‮b"), lane("S2", title="a​b")]))
        self.assertEqual(bidi, ConvJobs((), 2))

    def test_bad_timestamps_skipped_and_counted(self):
        def check(when):
            got = jobs_from_board(raw(lanes=[lane(started=when)], events=[event("E1", time=when)]))
            self.assertEqual(got, ConvJobs((), 2))
        finite = tuple(v for v in HOSTILE_NUMBERS if not isinstance(v, float) or abs(v) < 1)  # NaN/inf would refuse the whole board
        each(self, finite + ("2026-12-06T09:15:00", "x", "", "1969-12-31T23:59:59.5+00:00", "0001-01-01T00:00:00+00:00"), check)

    def test_non_dict_items_counted(self):
        got = jobs_from_board(raw(lanes=[1, "S1", None, [lane()]], events=[1, None, "bitti"]))
        self.assertEqual(got, ConvJobs((), 7))


class NegativeTests(unittest.TestCase):
    def test_dotdot_id_skipped(self):
        self.assertEqual(jobs_from_board(raw(lanes=[lane("../x")])), ConvJobs((), 1))

    def test_ten_kb_title_cut(self):
        got = jobs_from_board(raw(lanes=[lane(title="A" * 10_240)]))
        self.assertEqual(got.jobs[0].title, "A" * 119 + "…")

    def test_ten_thousand_events_only_twenty_processed(self):
        bad = raw(events=[event("../x")] * 10_000)
        self.assertLess(len(bad), BOARD_CAP)  # under the cap: the bound comes from the window, not a refusal
        self.assertEqual(jobs_from_board(bad), ConvJobs((), 20))
        good = raw(events=[event(f"S{i}") for i in range(10_000)])
        self.assertLess(len(good), BOARD_CAP)
        self.assertEqual(len(jobs_from_board(good).jobs), 20)


class StaticTests(unittest.TestCase):
    ALLOWED = {"json", "re", "dataclasses", "datetime", "jarvis.job_registry"}

    def test_no_io_no_clock(self):
        tree = ast.parse(Path(conv_jobs.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertLessEqual({a.name for a in node.names}, self.ALLOWED)
            elif isinstance(node, ast.ImportFrom):
                self.assertIn(node.module, self.ALLOWED)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"open", "exec", "eval", "compile", "__import__", "getattr"})
            elif isinstance(node, ast.Attribute):
                self.assertFalse(node.attr.startswith("write"), node.attr)
                self.assertNotIn(node.attr, {"now", "utcnow", "today", "time", "open"})


if __name__ == "__main__":
    unittest.main()
