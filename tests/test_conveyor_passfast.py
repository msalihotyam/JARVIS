"""CONVPACK2 PART 1 (the short pass) and PART 4 (the API lane in full burn)."""
import contextlib
import itertools
import json
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests import test_conveyor as tc

conveyor = tc.conveyor
setUpModule = tc.setUpModule


class Stop(BaseException):
    """Ends _loop from the fake sleep; not an Exception, so no pass guard swallows it."""


@contextlib.contextmanager
def twin(case):
    """A second, separate root of the same test class: the reference side of a comparison."""
    other = type(case)(case._testMethodName)
    other.setUp()
    try:
        yield other
    finally:
        other.tearDown()
        other.doCleanups()


def drive(case, passes):
    """Run _loop with a sleep that moves the test clock; returns the sleeps."""
    slept = []

    def sleep(s):
        slept.append(s)
        case.t += s
        if len(slept) >= passes:
            raise Stop

    with contextlib.ExitStack() as st:
        for name in ("heartbeat", "usage_ledger", "n6_shadow", "n6_limited", "night_tick", "ctl_tick",
                     "flush_pages", "restart_go"):
            st.enter_context(mock.patch.object(case.c, name))
        st.enter_context(mock.patch.object(conveyor.time, "sleep", sleep))
        with case.assertRaises(Stop):
            case.c._loop(False)
    return slept


class TestReportIndex(tc.Base):
    def test_neg_report_index_never_older_than_pass(self):
        self.report("OLD", "PASS", where="OLD")
        seen = []

        def one():
            seen.append((self.c.report_index is not None, self.c.find_report("NEW")))
            return True

        with mock.patch.object(self.c, "_pass", one):
            self.c.pass_once()
            self.report("NEW", "PASS", where="elsewhere")
            self.assertEqual(self.c.find_report("NEW")[1], "PASS")  # outside a pass: the disk
            self.c.pass_once()
        self.assertEqual([i for i, _ in seen], [True, True])
        self.assertIsNone(seen[0][1])
        self.assertEqual(seen[1][1][1], "PASS")

    def test_lane_folder_is_read_live_inside_a_pass(self):
        self.report("OLD", "PASS", where="OLD")
        self.c.report_index = self.c.scan_reports()
        self.report("LATE", "PASS", where="LATE")
        self.assertEqual(self.c.find_report("LATE")[1], "PASS")

    def test_neg_newer_malformed_review_copy_still_blocks(self):
        self.report("CLREV-A", "PASS", where="CLREV-A", mtime=1000)
        bad = self.report("CLREV-A", "PASS", where="other", mtime=2000)
        for index in (None, "scan"):
            with self.subTest(index=index):
                bad.write_text("draft\nSTATUS: PASS\n", encoding="utf-8")
                os.utime(bad, (2000, 2000))
                self.c.report_index = self.c.scan_reports() if index else None
                self.assertIsNone(self.c.find_report("CLREV-A"))
                os.utime(bad, (500, 500))  # now the older copy: the good one counts again
                self.assertEqual(self.c.find_report("CLREV-A")[1], "PASS")

    def test_find_report_scans_worktrees_once_per_pass(self):
        for n in ("OLD", "D1", "D2"):
            self.report(n, "PASS", where=n)
        self.backlog(*({"id": f"B{i}", "depends_on": [f"D{i}"]} for i in range(1, 6)))
        globbed, asked, glob, find = [], [], Path.glob, self.c.find_report

        def spy(path, pattern, *a, **kw):
            if self.c.report_index is not None and "build/reports" in str(pattern):
                globbed.append(pattern)
            return glob(path, pattern, *a, **kw)

        def count(*a, **kw):
            asked.append(self.c.report_index is not None)
            return find(*a, **kw)

        with mock.patch.object(Path, "glob", spy), mock.patch.object(self.c, "find_report", count), \
                mock.patch.object(self.c, "scan_reports", wraps=self.c.scan_reports) as scan:
            self.c.pass_once()
        self.assertGreaterEqual(sum(asked), 3)
        self.assertEqual(globbed, [])
        self.assertEqual(scan.call_count, 1)

    def test_find_report_index_same_as_glob(self):
        self.report("ONE", "PASS", where="ONE")
        self.report("TWO", "BLOCKED", where="TWO", mtime=1000)
        self.report("TWO", "PASS", where="x", mtime=2000)
        self.report("CANON", "PASS", where="", mtime=3000)
        self.report("CANON", "BLOCKED", where="CANON", mtime=2000)
        self.report("MOVED", "PASS", where="else1", mtime=1500)
        self.report("CDX-R", "PASS", where="CDX-R", mtime=1000)
        self.report("CDX-R", "BLOCKED", where="y", mtime=900)
        names = ["ONE", "TWO", "CANON", "MOVED", "CDX-R", "NONE"]
        if os.name == "nt":  # a case-insensitive disk finds the other-case file, the index must too
            self.report("mixed", "PASS", where="else2")
            names.append("MIXED")
        for name, since in itertools.product(names, (0.0, 1800.0)):
            with self.subTest(name=name, since=since):
                self.c.report_index = None
                want = self.c.find_report(name, since)
                self.c.report_index = self.c.scan_reports()
                got = self.c.find_report(name, since)
                self.assertEqual(got and (str(got[0]).lower(), got[1]), want and (str(want[0]).lower(), want[1]))
                if since == 0.0 and name != "NONE":
                    self.assertIsNotNone(got)

    def test_index_gone_after_a_raising_pass(self):
        self.report("OLD", "PASS", where="OLD")

        def boom():
            self.assertIsNotNone(self.c.report_index)
            raise RuntimeError("x")

        with mock.patch.object(self.c, "_pass", boom), self.assertRaises(RuntimeError):
            self.c.pass_once()
        self.assertIsNone(self.c.report_index)

    def test_neg_autopilot_searches_the_disk_itself(self):
        self.report("OLD", "PASS", where="OLD")
        seen, status = [], []
        write = self.c.write_status

        def late(*a, **kw):
            status.append(self.c.report_index is not None)
            return write(*a, **kw)

        with mock.patch.object(self.c, "autopilot", lambda lanes: seen.append(self.c.report_index)), \
                mock.patch.object(self.c, "write_status", late):
            self.c.pass_once()
        self.assertEqual(seen, [None])
        self.assertEqual(status, [True])  # back for the rest of the pass


class TestHealLookup(tc.Base):
    def world(self):
        def lane(status, **kw):
            return {"status": status, "finished": True, "finished_ts": self.t - 5000,
                    "started_ts": self.t - 9000, "files": [], "model": "sonnet", **kw}

        self.report("E2", "PASS", where="E2", mtime=self.t - 10)
        lanes = {"A": lane("DROPPED"), "A2": lane("PASS"), "B": lane("BLOCKED"), "B2": lane("BLOCKED"),
                 "B3": lane("PASS"), "C": lane("DROPPED"), "C2": lane("PASS", ci_why="red"),
                 "INT4": lane("DROPPED"), "INT41": lane("PASS"), "D": lane("DROPPED"), "D22": lane("PASS"),
                 "E2": lane("DROPPED"), "E": lane("DROPPED"), "F": lane("BLOCKED"), "F2": lane("DROPPED")}
        for n, ln in lanes.items():
            ln["id"] = n.lower()
        self.c.state_file.write_text(json.dumps(lanes), encoding="utf-8")
        self.c.pass_once()
        return ({n: (ln["status"], ln.get("healed_by")) for n, ln in self.lanes().items() if n in lanes},
                [(e["lane"], e["was"], e["status"], e["by"]) for e in self.events() if e["event"] == "heal"])

    def test_heal_lookup_same_as_scan(self):
        got, events = self.world()
        with twin(self) as ref:
            heal = ref.c.heal
            with mock.patch.object(ref.c, "heal", lambda n, ln, lanes, conts=None: heal(n, ln, lanes)):
                self.assertEqual(ref.world(), (got, events))
        self.assertEqual({n: by for n, (_, by) in got.items() if by},
                         {"A": "A2", "B": "B3", "D": "D22", "E2": "E2", "E": "E2"})
        self.assertEqual(got["C"], ("DROPPED", None))  # its continuation is CI-red
        self.assertEqual(got["INT4"], ("DROPPED", None))  # a name that ends in a digit


class TestDispatchOnce(tc.Base):
    ROWS = ({"id": "R1", "model": "opus", "files": ["scripts/r1.py"]},
            {"id": "R2", "files": ["scripts/r2.py"]},
            {"id": "R3", "model": "opus", "files": ["scripts/r1.py"]},
            {"id": "R4", "files": ["scripts/r4.py"], "depends_on": ["R1"]},
            {"id": "R5", "files": ["scripts/r5.py"], "worker": "codex", "class": "A"},
            {"id": "R6", "files": ["scripts/r2.py", "scripts/r6.py"]},
            {"id": "R7", "model": "opus", "files": ["scripts/r7.py"]},
            {"id": "R8", "files": ["scripts/r8.py"]})

    def judged(self):
        """Count the judgings of the whole backlog."""
        return mock.patch.object(self.c, "pick_slice", wraps=self.c.pick_slice)

    def test_capped_rows_judge_backlog_once(self):
        self.backlog(*({"id": f"Q{i}", "files": [f"scripts/q{i}.py"]} for i in range(6)))
        with self.judged() as pick, mock.patch.object(self.c, "cap_full", return_value=True):
            self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), [])
        self.assertEqual(pick.call_count, 1)

    def test_a_started_lane_judges_again(self):
        self.backlog(*({"id": f"Q{i}", "files": [f"scripts/q{i}.py"]} for i in range(6)))
        with self.judged() as pick, \
                mock.patch.object(self.c, "cap_full", lambda lanes, worker=None: bool(lanes)):
            self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), ["Q0"])
        self.assertEqual(pick.call_count, 2)

    def test_same_starts_as_before(self):
        def cap(case):
            case.c.max_lanes = 2

        def codex_full(case):
            case.enterContext(mock.patch.object(case.c, "cap_full", lambda lanes, worker=None: worker == "codex"))

        def pace(case):
            case.enterContext(mock.patch.object(case.c, "pace_gate", lambda lanes, model: "pace: opus" if model == "opus" else None))

        def claim(case):
            run = case.c.dispatch_backlog

            def claimed(*a, **kw):
                case.c.claim_paced, case.c.claim_files = True, ["scripts/r2.py"]
                return run(*a, **kw)

            case.enterContext(mock.patch.object(case.c, "dispatch_backlog", claimed))

        def rejudge(case):
            """The rule before CONVPACK2: after each refusal the whole backlog is judged again."""
            pick = case.c.pick_slice

            def slow(slices, lanes, busy, skip=()):
                first, view = pick(slices, lanes, busy, skip)
                rows, done, row = [], set(skip), first
                while row is not None:
                    rows.append(row)
                    done.add(row["id"])
                    row = pick(slices, lanes, busy, done)[0]
                case.c.ready_rows = rows
                return first, view

            case.enterContext(mock.patch.object(case.c, "pick_slice", slow))

        def starts(case, *setups):
            for s in setups:
                s(case)
            case.backlog(*self.ROWS)
            out = []
            for _ in range(2):
                case.c.pass_once()
                out.append((case.fake.bg_names(), case.c.backlog_view))
            return out

        for rule in (cap, codex_full, pace, claim):
            with self.subTest(rule=rule.__name__), twin(self) as new, twin(self) as old:
                got = starts(new, rule)
                self.assertTrue(got[-1][0])
                self.assertEqual(got, starts(old, rule, rejudge))


class TestPassTimes(tc.Base):
    def clock(self, step):
        t = itertools.count(0, step)
        self.c.mono = lambda: float(next(t))

    def test_pass_ms_written(self):
        self.clock(0.001)
        self.c.pass_once()
        self.c.pass_once()
        s = self.status()
        self.assertTrue({"index", "agents", "dispatch", "status"} <= set(s["pass_ms"]))
        self.assertTrue(all(type(v) is int for v in s["pass_ms"].values()))
        self.assertIs(type(s["pass_total_ms"]), int)
        self.assertEqual([e for e in self.events() if e["event"] == "slow_pass"], [])

    def test_slow_pass_writes_its_three_slowest_steps(self):
        self.clock(20)
        self.c.pass_once()
        e, = [e for e in self.events() if e["event"] == "slow_pass"]
        self.assertGreater(e["ms"], 60_000)
        self.assertEqual(len(e["steps"]), 3)

    def test_busy_and_idle_sleep(self):
        self.c.pass_once()
        self.assertEqual(self.c.pass_sleep(True), conveyor.PASS_S)  # nothing runs, waits or is ready
        self.backlog({"id": "R1"})
        with mock.patch.object(self.c, "cap_full", return_value=True):
            self.c.pass_once()  # a ready row
        self.assertEqual(self.c.pass_sleep(True), 15)
        self.assertEqual(self.c.pass_sleep(False), conveyor.PASS_S)  # a failed pass
        self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), ["R1"])
        self.assertEqual(self.c.pass_sleep(True), 15)  # a running lane

    def test_a_waiting_chain_step_is_busy(self):
        with mock.patch.object(self.c, "autopilot", lambda lanes: setattr(self.c, "chain_waits", True)):
            self.c.pass_once()
        self.assertEqual(self.c.pass_sleep(True), 15)


class TestPassCounters(tc.Base):
    def times(self, *names):
        """Clock times at which each method runs; a method that returns a value keeps it."""
        out = {}
        for name in names:
            real, out[name] = getattr(self.c, name), []

            def rec(*a, _real=real, _at=out[name], **kw):
                _at.append(self.t)
                return _real(*a, **kw)

            self.enterContext(mock.patch.object(self.c, name, rec))
        return out

    def busy(self):
        self.enterContext(mock.patch.object(self.c, "pass_sleep", lambda ok: conveyor.PASS_BUSY_S))

    def test_neg_phone_and_gh_poll_not_faster(self):
        at = self.times("phone_tick", "ci_wait", "push_gate", "usage_pct", "pass_once")
        self.busy()
        drive(self, 13)  # 13 passes in 180 s
        self.assertEqual(len(at.pop("pass_once")), 13)
        for name, ts in at.items():
            with self.subTest(name=name):
                self.assertGreaterEqual(len(ts), 2)
                self.assertGreaterEqual(min(b - a for a, b in itertools.pairwise(ts)), conveyor.PASS_S)

    def test_neg_cleanup_waits_gap(self):
        at = self.times("cleanup", "archive_sessions")
        self.busy()
        drive(self, 40)  # 600 s
        for name, ts in at.items():
            with self.subTest(name=name):
                self.assertGreaterEqual(len(ts), 2)
                self.assertGreaterEqual(min(b - a for a, b in itertools.pairwise(ts)), 240)

    def test_neg_a_clock_that_goes_back_polls_at_once(self):
        at = self.times("ci_wait", "cleanup")
        self.enterContext(mock.patch.object(self.c, "pass_sleep", lambda ok: -3600))
        drive(self, 2)
        self.assertEqual([len(x) for x in at.values()], [2, 2])

    def test_neg_two_pass_guard_keeps_seconds(self):
        # CRASH_PAGE counts failed passes in a row: with 15 s passes it must still mean minutes
        results, noted, start = iter([True, False, False, False]), [], self.t

        def one():
            if not next(results):
                raise RuntimeError("x")
            return True

        self.c.work_waits = True
        with mock.patch.object(self.c, "pass_once", one), \
                mock.patch.object(self.c, "note_pass", lambda ok: noted.append((self.t - start, ok))):
            self.assertEqual(drive(self, 4), [15, 60, 60, 60])
        self.assertEqual(noted, [(0, True), (75, False), (135, False)])  # the failure at 15 s adds nothing


class TestFullBurnApi(tc.Base):
    def state(self, usage, limit=90):
        self.c.api_nag = lambda *a: {"at": self.t}
        self.c.pace_raw = ("full_burn", usage, None, {})
        self.c.pace = {"limit_pct": limit}
        self.t = datetime(2026, 12, 10, 12, tzinfo=timezone.utc).timestamp()  # the policy's early window ends with 2026
        self.today = datetime.fromtimestamp(self.t, timezone.utc).date()
        api = conveyor.conveyor_api
        with mock.patch.object(api, "read_ledger", return_value=[]), \
                mock.patch.object(api, "daily_target", return_value=(0.0, 5.0, [("c", 100.0, self.today + timedelta(days=2))])), \
                mock.patch.object(api, "_envelope_config", return_value={"overflow": 10.0}):
            return self.c.api_state({}, [{"id": "S1", "tier": "T1", "class": "B", "files": ["jarvis/x.py"], "api_ok": True}], 1.0)

    def test_neg_full_burn_unknown_usage_stays_unknown(self):
        for usage in (None, True, "40", float("nan")):
            with self.subTest(usage=usage):
                self.assertEqual(self.state(usage)["subscription_blocked"], "unknown")
        self.assertEqual(self.state(40.0, limit=None)["subscription_blocked"], "unknown")

    def test_neg_full_burn_at_its_limit_is_not_no(self):
        for usage in (90.0, 97.0):
            self.assertNotEqual(self.state(usage)["subscription_blocked"], "no")

    def test_full_burn_known_usage_opens_api(self):
        from scripts import api_lane_policy
        st = self.state(40.0)
        self.assertEqual(st["subscription_blocked"], "no")
        closed = api_lane_policy.decide({**st, "subscription_blocked": "unknown"})
        self.assertEqual((closed.kind, closed.reason), ("CLOSED", "quota line unknown"))
        self.assertEqual(api_lane_policy.decide(st)[:2], ("OPEN", ""))
