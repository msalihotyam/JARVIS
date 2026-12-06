"""CONVJOBS1: conveyor board slices as JOBREG1 job records."""

import ast
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from jarvis import conv_jobs
from jarvis.conv_jobs import BOARD_CAP, ConvJobs, jobs_from_board
from jarvis.job_registry import Job, Refused, View, build_view
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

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
