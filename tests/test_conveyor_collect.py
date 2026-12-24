"""CONVPACK2 PART 6 (why a train is red) and PART 7 (small notes of CDX-CONVPACK1)."""
import hashlib
import json
import unittest
from unittest import mock

from tests import test_conveyor as tc

conveyor = tc.conveyor
setUpModule = tc.setUpModule
URL = "https://github.com/o/r/actions/runs/123"
LOG = """unit\tRun tests\tok
unit\tRun tests\tFAIL: test_b (tests.test_a.TestA.test_b)
unit\tRun tests\tTraceback (most recent call last):
unit\tRun tests\tAssertionError: 1 != 2
unit\tRun tests\tERROR: test_c (tests.test_a.TestA)
unit\tRun tests\tdone
"""


class TestCiLog(tc.Base):
    def gh(self, rc=0, out=LOG, error=None, before=None):
        self.asked = []

        def cmd(args, timeout=120):
            self.asked.append((list(args), timeout))
            if before:
                before()
            if error:
                raise error
            return rc, out

        self.c.cmd = cmd

    def file(self, attempt=1):
        return self.base / "ci" / f"INT-TRAIN9-a{attempt}.txt"

    def test_failed_log_file_and_ids(self):
        self.gh()
        ids = self.c.ci_failed_log("INT-TRAIN9", {}, URL)
        self.assertEqual(ids, ["tests.test_a.TestA.test_b", "tests.test_a.TestA.test_c"])
        self.assertEqual(self.asked, [(["gh", "run", "view", "123", "--log-failed"], 60)])
        text = self.file().read_text(encoding="utf-8")
        self.assertTrue(text.startswith(URL + "\n"))
        self.assertIn("AssertionError: 1 != 2", text)

    def test_neg_ci_log_is_capped_and_asked_once_per_attempt(self):
        big = "".join(f"FAIL: test_{i} (tests.test_a.TestA.test_{i})\n" + "x" * 400 + "\n" for i in range(12_000))
        ci = {}
        self.gh(out=big, before=lambda: self.assertEqual(self.c.ci_failed_log("INT-TRAIN9", {}, URL), []))
        ids = self.c.ci_failed_log("INT-TRAIN9", ci, URL)  # a second caller while gh runs asks nothing
        self.assertEqual(len(ids), 20)
        self.assertNotIn("tests.test_a.TestA.test_0", ids)  # over 4 MB only the end is read
        self.assertLessEqual(self.file().stat().st_size, 200 * 1024)
        self.assertEqual(self.c.ci_failed_log("INT-TRAIN9", ci, URL), ids)
        self.assertEqual(self.c.ci_failed_log("INT-TRAIN9", {}, URL), [])  # the state was lost: the file is the claim
        self.assertEqual(len(self.asked), 1)
        self.gh()
        ci["rerun"] = True
        self.c.ci_failed_log("INT-TRAIN9", ci, URL)
        self.c.ci_failed_log("INT-TRAIN9", ci, URL)
        self.assertEqual(len(self.asked), 1)
        self.assertTrue(self.file(2).exists())

    def test_neg_one_huge_last_line_keeps_the_file_capped(self):
        self.gh(out=LOG + "y" * 300_000 + "\n")
        self.assertEqual(len(self.c.ci_failed_log("INT-TRAIN9", {}, URL)), 2)
        self.assertLessEqual(self.file().stat().st_size, 200 * 1024)
        self.assertIn("AssertionError: 1 != 2", self.file().read_text(encoding="utf-8"))

    def test_neg_only_a_train_and_a_run_url_are_asked(self):
        self.gh()
        for name, url in (("LANE1", URL), ("INT-TRAIN9", "https://evil.example/actions/runs/1"),
                          ("INT-TRAIN9", None), ("INT-TRAIN9", URL + "/../x")):
            with self.subTest(name=name, url=url):
                self.assertEqual(self.c.ci_failed_log(name, {}, url), [])
        self.assertEqual(self.asked, [])
        self.assertFalse((self.base / "ci").exists())

    def test_neg_gh_error_timeout_or_empty_log_is_one_line(self):
        for n, kw in enumerate(({"rc": 1, "out": "gone"}, {"error": TimeoutError("slow")}, {"out": " \n"}), 1):
            with self.subTest(**kw):
                self.gh(**kw)
                self.assertEqual(self.c.ci_failed_log(f"INT-TRAIN{n}", {}, URL), [])
                self.assertEqual(self.c.ci_failed_log(f"INT-TRAIN{n}", {}, URL), [])
                self.assertEqual(len(self.asked), 1)  # the claim stays when gh fails or raises
                text = (self.base / "ci" / f"INT-TRAIN{n}-a1.txt").read_text(encoding="utf-8")
                self.assertEqual(len(text.splitlines()), 1)
                self.assertIn("no failed log", text)


class TestRedTrain(unittest.TestCase):
    """The real pass over a train that is red twice; only what gh answers for the log differs."""

    def red(self, view=None, name="INT-TRAIN9"):
        h = tc.TestCIHandoff("reruns")
        h.setUp()
        try:
            h.int_lane(name, tc.SHA_A)
            h.pending(name, tc.SHA_A)
            h.git.fail[("gh", "run", "rerun")] = (0, "")
            if view is None:
                h.git.raise_on = ("gh", "run", "view")
            else:
                h.git.fail[("gh", "run", "view")] = view
            for _ in range(2):
                h.git.ci(tc.SHA_A, "failure")
                h.c.pass_once()
                h.t += 60
            seen = [e for e in h.events() if e["event"] in ("ci_rerun", "ci_result")]
            views = [c for c in h.git.calls if c[:3] == ["gh", "run", "view"]]
            return ([(e["event"], e.get("failed_tests")) for e in seen], len(views),
                    ([{k: v for k, v in e.items() if k not in ("ts", "failed_tests")} for e in h.events()
                      if not e["event"].startswith("ci_log")],
                     {n: ln["status"] for n, ln in h.lanes().items()},
                     [c for c in h.git.calls if c[:3] != ["gh", "run", "view"]]))
        finally:
            h.tearDown()
            h.doCleanups()

    def test_failed_test_ids_reach_the_event(self):
        ids = ["tests.test_a.TestA.test_b", "tests.test_a.TestA.test_c"]
        events, views, _ = self.red((0, LOG))
        self.assertEqual(events, [("ci_rerun", ids), ("ci_result", ids)])
        self.assertEqual(views, 2)  # once for the first failure, once for the final one

    def test_neg_ci_log_failure_changes_no_train_decision(self):
        want = self.red((0, LOG))[2]
        self.assertEqual(want[1]["INT-TRAIN9"], "BLOCKED")
        for view in ((1, "gone"), None, (0, "")):
            with self.subTest(view=view):
                events, _, got = self.red(view)
                self.assertEqual([e for e, _ in events], ["ci_rerun", "ci_result"])
                self.assertEqual([e["event"] for e in got[0]], [e["event"] for e in want[0]])
                self.assertEqual(got[1], want[1])
                self.assertEqual([c[:3] for c in got[2]], [c[:3] for c in want[2]])


class TestSmallNotes(tc.Base):
    def inbox(self):
        f = self.base / "orch_inbox.jsonl"
        return [json.loads(x)["text"] for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    def test_run_operands(self):
        for line, want in (("Run: python scripts/test_parallel.py tests.test_a tests/test_b.py", {"a", "b"}),
                           ("Run: `python -m unittest tests.test_a.TestX.test_y -v`", {"a"}),
                           ("Run: python -m unittest tests\\test_c.py; git diff --check", {"c"}),
                           ("Run: python scripts/test_parallel.py ./tests/test_a.py --workers 4", {"a"})):
            with self.subTest(line=line):
                self.assertEqual(conveyor.run_operands(line), ({f"tests/test_{x}.py" for x in want}, True))

    def test_neg_run_operand_that_cannot_be_read(self):
        for tok in ("$MODS", "<modules>", "tests", "scripts/x.py", "tests/test_*.py"):
            with self.subTest(tok=tok):
                self.assertIs(conveyor.run_operands(f"Run: python scripts/test_parallel.py tests.test_a {tok}")[1], False)

    def test_neg_unread_run_operand_starts_no_rebase(self):
        m = {"src": "SRC1", "key": "SRC1@" + tc.SHA_A, "sha": tc.SHA_A, "picks": [tc.SHA_A]}
        for operand, calls in (("$MODS", 0), ("tests.test_a", 1)):
            with self.subTest(operand), mock.patch.object(self.c, "rebase_auto", return_value=True) as auto:
                got = self.c.rebase_member(m, tc.SHA_B, ["c" * 40],
                                           f"Run: python scripts/test_parallel.py {operand}", {}, {}, mods=set())
                self.assertEqual(auto.call_count, calls)
                self.assertEqual(got == "rebase_auto", bool(calls))
        self.assertEqual([e["why"] for e in self.events() if e["event"] == "rebase_auto_skipped"],
                         ["a Run operand cannot be read"])

    def test_neg_api_switch_with_nan_is_refused(self):
        for text, want in (('{"max_lanes": 2}', {"max_lanes": 2}), ('{"max_lanes": NaN}', None),
                           ('{"max_lanes": Infinity}', None), ('{"max_lanes": -Infinity}', None)):
            with self.subTest(text):
                (self.base / "api_lane.json").write_text(text, encoding="utf-8")
                self.assertEqual(self.c.api_switch(), want)

    def test_neg_held_inbox_lock_writes_nothing(self):
        self.c.orch_note("one")
        with mock.patch.object(conveyor.time, "sleep"), conveyor.file_lock(self.base / "orch_inbox.lock"):
            self.c.orch_note("two")
        self.assertEqual(self.inbox(), ["one"])
        self.assertIn("orch_inbox_fail", [e["event"] for e in self.events()])
        self.c.orch_note("three")
        self.assertEqual(self.inbox(), ["one", "three"])

    def test_inbox_rewrite_runs_under_the_lock(self):
        write, held = self.c.write_atomic, []

        def spy(f, *a, **kw):
            if f.name == "orch_inbox.jsonl":
                with self.assertRaises(OSError), conveyor.file_lock(self.base / "orch_inbox.lock", tries=1, gap=0):
                    pass
                held.append(True)
            return write(f, *a, **kw)

        with mock.patch.object(self.c, "write_atomic", spy):
            self.c.orch_note("one")
        self.assertEqual((held, self.inbox()), ([True], ["one"]))

    def test_neg_long_text_is_never_cut_to_nothing(self):
        for ch in ("\x01", "a", "\U0001f600"):
            with self.subTest(ch=ch):
                self.c.orch_note(ch * conveyor.ORCH_LINE_MAX * 2)
                f = self.base / "orch_inbox.jsonl"
                line = f.read_text(encoding="utf-8").splitlines()[-1]
                self.assertLessEqual(len(line), conveyor.ORCH_LINE_MAX)
                self.assertGreater(len(line), conveyor.ORCH_LINE_MAX - 20)

    def test_neg_claim_epoch_is_exactly_an_int(self):
        n6 = self.root / "build" / "n6"
        n6.mkdir(parents=True, exist_ok=True)
        (n6 / "lease.json").write_text(json.dumps({"expires": self.t + 100, "owner": conveyor.N6_LIMITED_OWNER,
                                                   "epoch": 1, "slice_id": "S"}), encoding="utf-8")
        for epoch, want in ((True, "lease_held"), (1.0, "lease_held"), (1, conveyor.LEASE_CLAIM)):
            with self.subTest(epoch=epoch):
                (n6 / "claim.json").write_text(json.dumps({"epoch": epoch, "slice_id": "S"}), encoding="utf-8")
                self.assertEqual(self.c.lease_holder(self.t), want)


class TestRebaseMark(tc.Base):
    KEY, MAIN = "SRC1@" + "a" * 40, "b" * 40

    def replay(self):
        self.calls, self.mark = [], None

        def cmd(args, timeout=120, **kw):
            self.calls.append(list(args))
            if "worktree" in args and "add" in args:
                self.mark = json.loads(self.c.auto_file.read_text(encoding="utf-8")).get("rebase_auto")
                return 1, "no"
            return 0, ""

        self.c.cmd = cmd
        self.c.rebase_auto({"src": "SRC1", "key": self.KEY, "sha": "a" * 40, "picks": ["a" * 40]}, self.MAIN,
                           ["tests/test_mod_a.py"], {})
        return [e["why"] for e in self.events() if e["event"] == "rebase_auto_skipped"]

    def test_tried_mark_is_on_disk_before_the_replay(self):
        self.replay()
        self.assertEqual(self.mark, {self.KEY: self.MAIN})

    def test_neg_unsaved_mark_starts_no_replay(self):
        with mock.patch.object(self.c, "write_atomic", return_value=False):
            why = self.replay()
        self.assertFalse([c for c in self.calls if "worktree" in c])
        self.assertEqual(len(why), 1)

    def test_neg_unreadable_autopilot_starts_no_replay(self):
        self.c.auto_file.write_text("{", encoding="utf-8")
        why = self.replay()
        self.assertFalse([c for c in self.calls if "worktree" in c])
        self.assertEqual(self.c.auto_file.read_text(encoding="utf-8"), "{")
        self.assertIn("autopilot.json unreadable", why[0])

    def test_neg_failed_worktree_add_is_reported_and_removes_nothing(self):
        why = self.replay()
        self.assertEqual(len(why), 1)
        self.assertIn("worktree add rc=1", why[0])
        self.assertFalse([c for c in self.calls if "remove" in c])


class TestNoHalfReports(tc.AutopilotBase):
    """CONVCOMMIT1: a report finishes its lane when the lane has ended its turn or the file is stable."""

    def lane(self):
        self.drop("A.md", tc.HDR.format("A"))
        self.c.pass_once()
        return self.fake.agent("A")

    def write(self, mtime, status="PASS", extra="", busy=True):
        p = self.report("A", status, mtime=mtime, extra=extra)
        if busy:
            self.fake.agent("A")["status"] = "busy"
        return p

    def seen(self, dt=0):
        self.t += dt
        self.c.pass_once()
        return bool(self.lanes()["A"].get("finished"))

    def test_neg_fresh_status_line_not_finished(self):
        self.lane()
        self.write(self.t)
        self.assertFalse(self.seen())
        self.assertFalse(self.seen(conveyor.REPORT_SETTLE_S - 1))  # unchanged, but too young
        self.assertTrue(self.seen(1))

    def test_neg_first_look_and_changed_file_not_finished(self):
        self.lane()
        self.t += 500
        self.write(self.t - 100)
        self.assertFalse(self.seen())  # old enough, but never looked at before
        self.write(self.t - 100, extra="more\n")
        self.assertFalse(self.seen(1))  # other size
        self.write(self.t - 90, extra="more\n")
        self.assertFalse(self.seen(1))  # other mtime
        self.assertTrue(self.seen(1))

    def test_which_session_states_count_as_working(self):
        for status, state, ended in ((None, "done", True), (None, "blocked", True), (None, "failed", True),
                                     (None, "idle", True), ("idle", "running", True), ("busy", "done", False),
                                     ("busy", "running", False), (None, "running", False)):
            with self.subTest(status=status, state=state):
                self.tearDown()
                self.setUp()
                self.lane()
                self.write(self.t)
                mine = self.fake.agent("A")
                mine.pop("status", None)
                mine.update({"state": state, **({"status": status} if status else {})})
                self.assertIs(self.seen(), ended)

    def test_dead_lane_finishes_at_once(self):
        for how in ("idle", "stopped", "gone"):
            with self.subTest(how=how):
                self.tearDown()
                self.setUp()
                self.lane()
                self.write(self.t)
                mine = self.fake.agent("A")
                if how == "gone":
                    self.fake.agents.remove(mine)
                elif how == "stopped":
                    mine.pop("pid")
                else:
                    mine["status"] = "idle"
                self.assertTrue(self.seen())
                ln = self.lanes()["A"]
                self.assertEqual((ln["status"], ln["working"], "report_look" in ln), ("PASS", False, False))

    def test_neg_clock_back_bounded(self):
        self.lane()
        self.write(self.t + 9000)  # written before the clock went back
        self.assertFalse(self.seen())
        self.assertFalse(self.seen(conveyor.CLOCK_BACK_S - 1))
        self.assertTrue(self.seen(1))

    def test_neg_mtime_just_ahead_waits_no_longer_than_the_cap(self):
        self.lane()
        self.write(self.t + 590)
        self.assertFalse(self.seen())
        self.assertFalse(self.seen(599))
        self.assertTrue(self.seen(1))

    def test_settle_time_is_45_seconds(self):
        self.assertEqual(conveyor.REPORT_SETTLE_S, 45)

    def test_neg_look_from_the_future_or_damaged_is_no_look(self):
        p = self.write_alone()
        st = p.stat()
        for look in ([st.st_size, st.st_mtime, self.t + 1, 0], [st.st_size, st.st_mtime, "0", 0],
                     [st.st_size, st.st_mtime, True, 0], [st.st_size, st.st_mtime, 0], "x", 5, None):
            with self.subTest(look=look):
                self.assertFalse(self.c.settled({"report_look": look}, p, True))
        self.assertTrue(self.c.settled({"report_look": [st.st_size, st.st_mtime, self.t, 0]}, p, True))
        self.assertFalse(self.c.settled({}, p.with_name("none.md"), True))

    def test_neg_since_out_of_range_counts_as_absent(self):
        p = self.write_alone()
        st = p.stat()
        for since in (-(10 ** 400), 10 ** 400, float("nan"), float("inf"), float("-inf"), -1, self.t + 1):
            with self.subTest(since=str(since)[:9]):
                ln = {"report_look": [st.st_size, st.st_mtime, self.t, since]}
                self.assertFalse(self.c.settled(ln, p, True))
                self.assertEqual(ln["report_look"][3], self.t)
                self.assertTrue(self.c.settled(ln, p, True))

    def write_alone(self):
        p = self.root / "alone.md"
        p.write_text("STATUS: PASS\n", encoding="utf-8")
        tc.os.utime(p, (self.t - 100, self.t - 100))
        return p


class TestRecollect(tc.AutopilotBase):
    """CONVCOMMIT1: a collected report that grows is collected again once, never under a review."""

    def collected(self):
        self.drop("A.md", tc.HDR.format("A"))
        self.c.pass_once()
        self.p = self.report("A", "PASS", mtime=self.t)
        self.c.pass_once()
        return self.lanes()["A"]

    def grow(self, extra="FILES: more\n"):
        self.t += 5
        self.report("A", "PASS", mtime=self.t, extra=extra)
        return self.p.stat().st_size

    def late(self, ln=None, lanes=(), name="A"):
        """One regrown() on a copy of the collected lane; the names of what it did."""
        ln, did = ln or self.lanes()["A"], []
        with mock.patch.object(self.c, "finish", lambda *a, **k: did.append("finish")), \
                mock.patch.object(self.c, "event", lambda kind, **k: did.append(kind)):
            self.c.regrown(name, ln, None, dict.fromkeys(lanes))
        return did

    def test_recollect_once_logs_sizes(self):
        old = self.collected()["report_pin"]["size"]
        new = self.grow()
        self.c.pass_once()
        [e] = self.ev("recollect")
        self.assertEqual((e["lane"], e["old_size"], e["new_size"]), ("A", old, new))
        ln = self.lanes()["A"]
        self.assertEqual(ln["report_pin"]["size"], new)
        with open(ln["report"], encoding="utf-8") as f:
            self.assertIn("FILES: more", f.read())
        self.grow("FILES: more and more\n")
        self.c.pass_once()
        self.assertEqual(len(self.ev("recollect")), 1)
        self.assertEqual(self.lanes()["A"]["report_pin"]["size"], new)

    def test_neg_recollect_never_after_review_queued(self):
        ln = self.collected()
        self.backlog({"id": "CLREV-A", "files": [], "approved": False})
        self.grow()
        for _ in range(2):
            self.c.pass_once()
        d = self.lanes()
        self.assertIs(d["A"].pop("grew_late"), True)  # a lost flag: the claim still holds
        (self.base / "lanes.json").write_text(json.dumps(d), encoding="utf-8")
        self.c.pass_once()
        [e] = self.ev("report_grew_late")
        self.assertEqual((e["lane"], e["old_size"]), ("A", ln["report_pin"]["size"]))
        self.assertEqual(self.ev("recollect"), [])
        self.assertEqual(self.lanes()["A"]["report_pin"], ln["report_pin"])

    def test_neg_regrown_guards(self):
        ln = self.collected()
        size = ln["report_pin"]["size"]
        self.assertEqual(self.late(), [])  # did not grow
        self.grow()
        pin = ln["report_pin"]
        for bad in ({"report_src": None}, {"report_pin": None}, {"status": "DROPPED"}, {"grew_late": True},
                    {"report_pin": {**pin, "size": str(size)}}, {"report_pin": {**pin, "size": True}},
                    {"report_pin": {**pin, "size": 10 ** 6}}, {"report_src": str(self.root / "gone.md")},
                    {"report_src": __file__}, {"working": True}, {"report_src": ["x"]}, {"report_src": {"a": 1}},
                    {"report_src": "a\0b"}, {"report_src": None, "report": ["x"]},
                    {"report_src": None, "report": "a\0b"}):
            with self.subTest(bad=str(bad)[:80]):
                self.assertEqual(self.late({**ln, **bad}), [])
        for name in ("INT-A", "CLREV-A", "CDX-A", "TRAIN1"):
            with self.subTest(name=name), mock.patch.object(
                    self.c, "find_report", return_value=(self.p, "PASS")):
                self.assertEqual(self.late(name=name), [])
        for found in ((self.p, conveyor.INTERIM), None):
            with self.subTest(found=str(found)[-40:]), mock.patch.object(self.c, "find_report", return_value=found):
                self.assertEqual(self.late(), [])
        with mock.patch.object(self.c, "auto_state", return_value=None):
            self.assertEqual(self.late(), [])
        self.assertEqual(self.late(), ["finish", "recollect"])

    def test_ordinary_names_with_a_review_prefix_get_the_grown_check(self):
        self.collected()
        self.grow()
        with mock.patch.object(self.c, "find_report", return_value=(self.p, "PASS")):
            for name in ("TRAINHOLD1", "TRAINING-A", "CDXSTATUS1", "CLREVX", "cdx1b-A"):
                with self.subTest(name=name):
                    self.assertEqual(self.late(name=name), ["finish", "recollect"])
            for name in ("CLREV-A", "clrev2-A", "CDX2-A", "CDX", "TRAIN1", "TRAIN12-A", "INT-A", "INT-TRAIN1"):
                with self.subTest(name=name):
                    self.assertEqual(self.late(name=name), [])

    def alone(self):
        """A collected lane that wrote straight to build/reports: no separate source."""
        self.collected()
        d = self.lanes()
        d["A"].pop("report_src", None)
        d["A"]["report"] = str(self.p)
        (self.base / "lanes.json").write_text(json.dumps(d), encoding="utf-8")
        return d["A"]["report_pin"]["size"]

    def test_report_without_a_separate_source_is_recollected_once(self):
        old = self.alone()
        new = self.grow()
        self.c.pass_once()
        [e] = self.ev("recollect")
        self.assertEqual((e["old_size"], e["new_size"]), (old, new))
        self.assertEqual(self.lanes()["A"]["report_pin"]["size"], new)
        self.grow("FILES: more and more\n")
        self.c.pass_once()
        self.assertEqual(len(self.ev("recollect")), 1)

    def test_neg_report_without_a_separate_source_grows_under_a_review(self):
        old = self.alone()
        self.backlog({"id": "CLREV-A", "files": [], "approved": False})
        self.grow()
        self.c.pass_once()
        [e] = self.ev("report_grew_late")
        self.assertEqual((e["old_size"], self.ev("recollect")), (old, []))
        self.assertEqual(self.lanes()["A"]["report_pin"]["size"], old)

    def test_neg_grown_report_that_no_longer_parses_is_still_late(self):
        ln = self.collected()
        self.t += 5
        self.p.write_text("no status line here\n" * 200, encoding="utf-8")
        tc.os.utime(self.p, (self.t, self.t))
        self.assertGreater(self.p.stat().st_size, ln["report_pin"]["size"])
        self.assertEqual(self.late(), [])  # nothing built on it: never collected in that form
        self.assertEqual(self.late(lanes=("CLREV-A",)), ["report_grew_late"])

    def test_built_on(self):
        no, yes = self.c.built_on, self.assertTrue
        for ap in ({"chain": {"A@1": {}}}, {"train_open": {"members": ["A@1"]}},
                   {"train_failed": [{"id": "INT-TRAIN1", "members": ["B@1"], "status": "RED", "at": 1},
                                     {"id": "INT-TRAIN2", "members": ["B@2", "A@1"], "status": "RED", "at": 2}]}):
            with self.subTest(ap=ap):
                yes(no("A", (), ap))
        good = {"id": "INT-TRAIN1", "members": ["A@1"], "status": "RED", "at": 1}
        for i, bad in enumerate((None, 5, True, "A@1", ["A@1"], {}, {"members": None}, {"members": 5},
                                 {"members": "A@1"}, {"members": {"A@1": 1}},
                                 {"members": [None, 5, ["A@1"], {}, 10**5000]})):  # str(10**5000) raises
            with self.subTest(i=i):  # a damaged entry is passed over and hides no good one
                self.assertFalse(no("A", (), {"train_failed": [bad]}))
                yes(no("A", (), {"train_failed": [bad, good]}))
                self.assertFalse(no("A", (), {"train_failed": bad, "train_open": bad}))
        for i in ("CLREV-A", "CDX-A", "INT-A", "cdx2-A", "TRAIN-A"):
            yes(no("A", {i}, {}), i)
        yes(no("X-A", {"CLREV-X-A"}, {}))
        self.assertFalse(no("A", {"A", "B-A", "CLREV-BA", "CLREV-A-B", "CLREV-X-A", "TRAIN-X-A", "INTAKE-A",
                                  "TRAINING-A", "MYCDX-A"},
                            {"chain": {"AB@1": {}}, "train_open": None,
                             "train_failed": [{"id": "INT-TRAIN1", "members": ["BA@1"], "status": "RED", "at": 1}]}))

    def test_once_second_caller_between_check_and_act(self):
        self.collected()
        self.grow()
        key = f"recollect:A:{self.lanes()['A']['id']}"

        def other(*a):  # another caller claims while this one still checks
            self.assertTrue(self.c.once(key))
            return False
        with mock.patch.object(self.c, "built_on", other):
            self.assertEqual(self.late(), [])

    def test_once_claim_kept_when_the_store_raises_after_the_act(self):
        self.collected()
        self.grow()
        ln, did = self.lanes()["A"], []
        for want in (OSError, None):
            with mock.patch.object(self.c, "finish", lambda *a, **k: did.append("finish")), \
                    mock.patch.object(self.c, "event", side_effect=OSError("disk")):
                if want:
                    self.assertRaises(want, self.c.regrown, "A", ln, None, {})
                else:
                    self.c.regrown("A", ln, None, {})
        self.assertEqual(did, ["finish"])

    def test_neg_once_unclaimable_is_refused(self):
        self.base.mkdir(parents=True, exist_ok=True)
        (self.base / "once").write_text("a file", encoding="utf-8")
        self.assertFalse(self.c.once("k"))
        (self.base / "once").unlink()
        with mock.patch.object(tc.Path, "touch", side_effect=PermissionError("held")):
            self.assertFalse(self.c.once("k2"))

    def test_neg_once_folder_that_is_a_link_is_refused(self):
        away = self.root / "away"
        away.mkdir()
        self.base.mkdir(parents=True, exist_ok=True)
        try:
            import _winapi
            _winapi.CreateJunction(str(away), str(self.base / "once"))
        except ImportError:
            (self.base / "once").symlink_to(away, target_is_directory=True)
        self.assertFalse(self.c.once("k"))
        self.assertEqual(list(away.iterdir()), [])


class TestCommitGate(tc.TestReviewAutoFix):
    """CONVCOMMIT1: a review, a FIX or a train is built on the tip of the lane's branch or waits."""
    NEW = "d" * 40

    def tip(self, sha, *parents):
        """The branch tip; `parents` of NEW (default: those of SHA, so NEW is an amend)."""
        main = self.git.main
        for wt in ("SRC", "wt"):
            self.git.fail[self.PIN + ("rev-parse", "--verify", "--quiet", f"refs/heads/worktree-{wt}")] = (0, sha + "\n")
        for x, p in ((self.SHA, (main,)), (self.NEW, parents or (main,))):
            self.git.fail[self.PIN + ("rev-list", "--parents", "-n", "1", x)] = (0, " ".join((x, *p)) + "\n")
        self.git.fail[self.PIN + ("rev-parse", "--verify", "--quiet", f"{self.NEW}^{{commit}}")] = (0, self.NEW + "\n")
        self.git.fail[("git", "merge-base", "--is-ancestor", self.NEW, tc.ORIGIN)] = (1, "")

    def names(self, sha):
        return self.report("SRC", "PASS", mtime=self.t, extra=f"COMMIT: {sha}\n")

    def passes(self, n=2):
        for _ in range(n):
            self.t += 60
            self.c.pass_once()

    def moved(self):
        return [(e["src"], e["old"], e["new"], e["taken"]) for e in self.ev("commit_moved")]

    def src_text(self):
        with open(self.lanes()["SRC"]["report"], encoding="utf-8") as f:
            return f.read()

    def test_amend_before_the_review_new_sha_is_reviewed(self):
        self.tip(self.NEW)
        self.ready()  # collected with SHA, the branch is already at NEW
        self.assertEqual((self.ids(), self.moved()), ([], []))
        self.names(self.NEW)
        self.passes(3)
        self.assertEqual(self.ids(), ["CLREV-SRC"])
        txt = self.prompt("CLREV-SRC").read_text(encoding="utf-8")
        self.assertIn(self.NEW, txt)
        self.assertNotIn(self.SHA, txt)
        self.assertEqual(self.moved(), [("SRC", self.SHA, self.NEW, True)])

    def held_then_as_today(self, relation):
        """The tip is another commit: no step for ten minutes, then the review of the reported sha."""
        self.ready()
        self.names(self.NEW)
        t0 = self.lanes()["SRC"]["tip_wait"]
        while self.t + 60 < t0 + 600:
            self.passes(1)
            self.assertEqual((self.ids(), self.moved()), ([], []))
        self.t = t0 + 600
        self.c.pass_once()
        self.passes(3)
        self.assertEqual(self.ids(), ["CLREV-SRC"])
        txt = self.prompt("CLREV-SRC").read_text(encoding="utf-8")
        self.assertIn(self.SHA, txt)
        self.assertNotIn(self.NEW, txt)
        self.assertIn(self.SHA, self.src_text())
        self.assertEqual(self.moved(), [("SRC", self.SHA, self.NEW, False)])
        self.assertEqual(self.ev("commit_moved")[0]["relation"], relation)

    def test_direct_child_waits_ten_minutes_then_the_reported_sha(self):
        self.tip(self.NEW, self.SHA)
        self.held_then_as_today("a direct child")

    def test_neg_amend_the_report_never_names_is_no_silent_stop(self):
        self.tip(self.NEW)
        with mock.patch.object(self, "names", lambda sha: None):
            self.held_then_as_today("an amend the report does not name")

    def test_neg_error_while_the_amend_is_taken_is_no_silent_stop(self):
        real = self.names
        for error in (OSError("disk full"), conveyor.subprocess.TimeoutExpired("git", 1), ValueError("bad record")):
            def names(sha, error=error):
                real(sha)
                self.c.end_lane = mock.Mock(side_effect=error)
            with self.subTest(error=error), mock.patch.object(self, "names", names):
                self.tearDown()
                self.setUp()
                self.tip(self.NEW)
                self.held_then_as_today("an amend the report does not name")
                self.assertTrue(all(e["message"].startswith(f"commit SRC: {type(error).__name__}")
                                    for e in self.ev("error")))
                self.assertTrue(self.ev("error"))

    def test_amend_is_taken_after_one_error(self):
        self.tip(self.NEW)
        self.ready()
        self.names(self.NEW)
        with mock.patch.object(self.c, "end_lane", side_effect=OSError("locked")):
            self.passes(1)
        self.assertEqual((self.ids(), self.moved()), ([], []))
        self.passes(2)
        self.assertIn(self.NEW, self.prompt("CLREV-SRC").read_text(encoding="utf-8"))
        self.assertEqual(self.moved(), [("SRC", self.SHA, self.NEW, True)])

    def test_amend_after_the_review_was_queued_old_sha_stays_plus_the_event(self):
        self.tip(self.SHA)
        self.ready()
        self.assertEqual((self.ids(), self.moved()), (["CLREV-SRC"], []))
        before = self.prompt("CLREV-SRC").read_bytes()
        self.tip(self.NEW)
        self.names(self.NEW)
        self.passes(3)
        self.finish("CLREV-SRC", "PASS", extra=self.REVPICK)
        self.passes(1)
        self.assertEqual(self.moved(), [("SRC", self.SHA, self.NEW, False)])
        self.assertEqual(self.prompt("CLREV-SRC").read_bytes(), before)
        self.assertIn(self.SHA, self.src_text())
        self.assertEqual(self.ids(), ["CLREV-SRC", "INT-SRC"])
        self.assertNotIn(self.NEW, self.prompt("INT-SRC").read_text(encoding="utf-8"))

    def test_neg_any_other_tip_waits_ten_minutes(self):
        e = "e" * 40
        main = self.git.main
        for parents in ((e,), (main, e), (self.SHA, e)):
            with self.subTest(parents=[p[:4] for p in parents]):
                self.tearDown()
                self.setUp()
                self.tip(self.NEW, *parents)
                self.held_then_as_today("neither an amend nor a direct child")

    def test_taken_amend_ends_the_lane_once_without_the_reader(self):
        self.tip(self.NEW)
        self.ready()
        first = [(e["status"], e["report"]) for e in self.ev("finish")]
        self.names(self.NEW)
        with mock.patch.object(self.c, "read_report") as reader:
            self.passes(1)
            self.assertEqual(self.moved(), [("SRC", self.SHA, self.NEW, True)])
            reader.assert_not_called()
            ln, ends = self.lanes()["SRC"], self.ev("finish")
            self.assertEqual([(e["status"], e["report"]) for e in ends], first + [("PASS", ln["report"])])
            self.assertEqual((ln["finished"], ln["status"], ln["finished_ts"]), (True, "PASS", self.t))
            self.assertEqual(ln["report_pin"], dict(conveyor.report_pin(ln["report"])[1], decision="PASS"))
            self.assertIn(self.NEW, self.src_text())
            self.passes(2)
        self.assertEqual([e["lane"] for e in self.ev("finish")].count("SRC"), len(first) + 1)
        self.assertEqual(self.ids(), ["CLREV-SRC"])

    def test_gate_end_keeps_the_reason_and_an_ordinary_finish_its_reading(self):
        """One event with status and reason either way; only finish() reads, after the event, and only when due."""
        text = "STATUS: BLOCKED\nFINDINGS: one\n"
        path = self.root / "why.md"
        path.write_text(text, encoding="utf-8")
        due = (text, hashlib.sha256(path.read_bytes()).hexdigest())  # the reading names the bytes it was made of
        for how, status, started, reads in (
                ("end_lane", "BLOCKED", True, []), ("finish", "BLOCKED", True, [due]),
                ("finish", "PASS", True, [due]), ("finish", conveyor.CI_PENDING, True, []),
                ("finish", "BLOCKED", False, [])):
            with self.subTest(how=how, status=status, started=started):
                ln = {"id": "WHY", "started_ts": self.t} if started else {"id": "WHY", "finished": True}
                did = []
                with mock.patch.object(self.c, "guard_end", lambda n, ln, r, s: s), \
                        mock.patch.object(self.c, "collect", lambda n, r: r), \
                        mock.patch.object(self.c, "event", lambda kind, **k: did.append((kind, k))), \
                        mock.patch.object(self.c, "read_report", lambda n, ln, *t: did.append(t)):
                    getattr(self.c, how)("WHY", ln, path, status, reason="because")
                self.assertEqual(did, [("finish", {"lane": "WHY", "id": "WHY", "status": status,
                                                   "report": str(path), "reason": "because"}), *reads])
                self.assertEqual((ln["finished"], ln["status"], ln["report_pin"]["decision"]), (True, status, status))
                self.assertEqual(ln.get("findings"), "one" if status == "PASS" else None)

    def gate(self, ln=None, named=False):
        """commit_gate on a lane whose report names NEW: (answer, what it did)."""
        p, did = self.names(self.NEW), []
        with mock.patch.object(self.c, "end_lane", lambda *a, **k: did.append("finish")), \
                mock.patch.object(self.c, "find_report", return_value=(p, self.found)), \
                mock.patch.object(self.c, "commit_moved", lambda *a: did.append(a[3:])):
            return self.c.commit_gate("SRC", {"working": False} if ln is None else ln, self.SHA, named), did

    found = "PASS"

    def test_lane_still_working_no_step(self):
        self.tip(self.NEW)
        for ln in ({"working": True}, {}, {"working": None}, {"working": 0}, {"worker": "claude"}):
            with self.subTest(ln=ln):
                self.assertEqual(self.gate(ln), (False, []))
        for ln in ({"working": False}, {"worker": "codex"}, {"worker": "jules"}, {"worker": "api"},
                   {"working": True, "window_stopped": 1}):
            with self.subTest(ln=ln):
                self.assertEqual(self.gate(ln), (False, ["finish", ("an amend", True)]))

    def test_wait_starts_when_the_lane_has_ended(self):
        self.tip(self.NEW, "e" * 40)
        ln = {"working": True, "tip_wait": self.t - 9000}
        self.assertEqual(self.gate(ln), (False, []))
        self.assertNotIn("tip_wait", ln)
        ln["working"] = False
        self.assertEqual(self.gate(ln), (False, []))
        self.assertEqual(ln["tip_wait"], self.t)
        self.t += 599
        self.assertEqual(self.gate(ln), (False, []))
        self.t += 1
        self.assertEqual(self.gate(ln), (True, [("neither an amend nor a direct child",)]))

    def test_tip_back_on_the_sha_ends_the_wait(self):
        ln = {"working": False, "tip_wait": self.t - 9000}
        self.tip(self.SHA)
        self.assertEqual(self.gate(ln), (True, []))
        self.tip(self.NEW, "e" * 40)
        self.assertEqual(self.gate(ln), (False, []))  # a later move gets its own ten minutes

    def test_neg_damaged_or_future_wait_starts_again(self):
        self.tip(self.NEW, "e" * 40)
        for bad in ("0", True, None, [], self.t + 1, float("nan"), float("inf"), -1, -(10 ** 400), 10 ** 400):
            with self.subTest(bad=bad):
                ln = {"working": False, "tip_wait": bad}
                self.assertEqual(self.gate(ln), (False, []))
                self.assertEqual(ln["tip_wait"], self.t)

    def refused(self, extra="", why=None):
        """SRC collected from a half report (no COMMIT line) and refused for it, or for `why`."""
        self.tip(self.SHA)
        self.start()
        self.report("SRC", "PASS", mtime=self.t, extra=extra)
        self.passes(2)
        self.assertEqual(self.lanes()["SRC"]["chain_refused"], conveyor.NO_COMMIT_LINE)
        self.assertEqual(self.ids(), [])
        if why is not None:
            lanes = self.lanes()
            lanes["SRC"]["chain_refused"] = why
            (self.base / "lanes.json").write_text(json.dumps(lanes))

    def test_grown_report_clears_its_own_refusal(self):
        two = f"COMMIT: {self.SHA}\nCOMMIT: {self.NEW}\n"
        for extra, why in (("", None), (two, None), ("", "checklist: missing CHECKLIST line")):
            with self.subTest(extra=extra[:9], why=why):
                self.refused(extra, why)
                self.t += 60
                self.report("SRC", "PASS", mtime=self.t, extra=self.PICK + "FILES: a longer line\n" * 5)
                self.c.pass_once()
                self.assertEqual(len(self.ev("recollect")), 1)
                self.assertFalse({"chain_refused", "chain_refused_at"} & set(self.lanes()["SRC"]))
                self.assertEqual(self.ids(), ["CLREV-SRC"])  # in the same pass
            self.tearDown()
            self.setUp()

    def test_neg_grown_report_keeps_a_review_or_grant_refusal(self):
        for why in ("CLREV-SRC report has a finding line", "CDX-SRC did not PASS naming ccccccc",
                    "files outside the grant: scripts/x.py", "malformed chain record SRC@c",
                    "checklist: prompt unreadable", ["checklist: x"]):
            with self.subTest(why=why):
                self.refused(why=why)
                self.t += 60
                self.names(self.SHA)
                self.passes(3)
                self.assertEqual(len(self.ev("recollect")), 1)
                self.assertEqual((self.lanes()["SRC"]["chain_refused"], self.ids()), (why, []))
            self.tearDown()
            self.setUp()

    def test_neg_grown_report_without_its_commit_stays_refused(self):
        self.refused()
        self.t += 60
        self.report("SRC", "PASS", mtime=self.t, extra="FILES: a longer line\n" * 5)
        self.passes(3)
        self.assertEqual((len(self.ev("recollect")), len(self.ev("chain_refused"))), (1, 1))
        self.assertEqual((self.lanes()["SRC"]["chain_refused"], self.ids()), (conveyor.NO_COMMIT_LINE, []))

    def test_report_locked_after_the_recollect_is_judged_by_the_chain_step(self):
        ln = {"chain_refused": conveyor.NO_COMMIT_LINE, "chain_refused_at": 1, "report": "x"}
        with mock.patch.object(conveyor, "chain_report", side_effect=PermissionError("held")):
            self.c.lift_report_refusal(ln)
        self.assertEqual(ln, {"report": "x"})

    def test_lane_still_working_no_review(self):
        self.tip(self.NEW)
        self.start()
        self.report("SRC", "PASS", mtime=self.t, extra=self.PICK)
        self.fake.agent("SRC")["status"] = "busy"
        self.passes(3)
        self.assertTrue(self.lanes()["SRC"]["finished"])
        self.assertEqual((self.ids(), self.moved()), ([], []))

    def held(self, relation):
        """An ended lane: held at the first look, let go with the event after the wait."""
        ln = {"working": False}
        self.assertEqual(self.gate(ln), (False, []))
        self.t += conveyor.TIP_WAIT_S
        self.assertEqual(self.gate(ln), (True, [(relation,)]))

    def test_neg_gate_answers(self):
        self.tip(self.NEW)
        self.assertEqual(self.gate(named=True), (True, [("moved after the review",)]))
        self.found = conveyor.INTERIM
        self.held("an amend the report does not name")
        self.found = "PASS"
        for x in (self.SHA, self.NEW):  # git cannot say: not taken
            self.tip(self.NEW)
            self.git.fail[self.PIN + ("rev-list", "--parents", "-n", "1", x)] = (128, "fatal")
            self.held("unknown: git cannot read the commits")
        for x in (self.SHA, self.NEW):  # an amended merge
            self.git.fail[self.PIN + ("rev-list", "--parents", "-n", "1", x)] = (0, f"{x} {'a' * 40} {'b' * 40}")
        self.held("neither an amend nor a direct child")
        for x in (self.SHA, self.NEW):  # two root commits
            self.git.fail[self.PIN + ("rev-list", "--parents", "-n", "1", x)] = (0, x)
        self.held("unknown: git cannot read the commits")
        self.tip(self.SHA)
        self.assertEqual(self.gate(), (True, []))

    def test_branch_gone_todays_behaviour(self):
        self.ready()  # FakeGit: rc 1, no such ref
        self.assertEqual((self.ids(), self.moved()), (["CLREV-SRC"], []))
        self.assertEqual(self.gate(), (True, []))

    def test_neg_unreadable_tip_goes_on_with_the_reported_sha(self):
        ref = self.PIN + ("rev-parse", "--verify", "--quiet", "refs/heads/worktree-SRC")
        for ans in ((128, "fatal"), (128, "d" * 40), (0, "d" * 39 + "\n"), (0, "")):
            with self.subTest(ans=ans):
                self.git.fail[ref] = ans
                self.assertIsNone(self.c.branch_tip("SRC", {}))
        for error in (OSError("no git"), conveyor.subprocess.TimeoutExpired("git", 1)):
            with self.subTest(error=str(error)), mock.patch.object(self.c, "cmd", side_effect=error):
                self.assertIsNone(self.c.branch_tip("SRC", {}))
        self.tip("not a sha")
        self.ready()
        self.assertEqual((self.ids(), self.moved()), (["CLREV-SRC"], []))

    def head(self, wt, ans, git=True):
        """The lane's worktree folder; git -C there answers `ans` for HEAD."""
        wt.mkdir(parents=True, exist_ok=True)
        if git:
            (wt / ".git").write_text("gitdir: x\n", encoding="utf-8")
        self.git.fail[self.PIN + ("-C", str(wt), "rev-parse", "--verify", "--quiet", "HEAD")] = ans

    def test_lane_on_its_own_branch_gets_its_review_at_once(self):
        self.tip("e" * 40)  # the ref worktree-SRC stayed at the start commit
        self.start()
        self.head(tc.Path(self.lanes()["SRC"]["worktree"]), (0, self.SHA + "\n"))
        self.finish("SRC", "PASS", extra=self.PICK)
        self.assertEqual((self.ids(), self.moved()), (["CLREV-SRC"], []))

    def test_tip_is_the_worktree_head_and_the_ref_only_without_a_worktree(self):
        self.tip("e" * 40)
        wt = self.root / ".claude" / "worktrees" / "SRC"
        self.assertEqual(self.c.branch_tip("SRC", {}), "e" * 40)
        self.head(wt, (0, self.NEW + "\n"), git=False)  # a leftover folder is no worktree
        self.assertEqual(self.c.branch_tip("SRC", {}), "e" * 40)
        self.head(wt, (0, self.NEW + "\n"))
        for ln in ({}, {"worktree": str(wt)}):
            self.assertEqual(self.c.branch_tip("SRC", ln), self.NEW)
        for ans in ((128, "fatal"), (0, "HEAD"), (0, "")):  # there, but unreadable: the stale ref says nothing
            with self.subTest(ans=ans):
                self.head(wt, ans)
                self.assertIsNone(self.c.branch_tip("SRC", {}))

    def test_one_move_is_one_event(self):
        for relation, taken in (("a", False), ("b", True), ("c", False)):
            self.c.commit_moved("SRC", self.SHA, self.NEW, relation, taken)
        self.assertEqual(self.moved(), [("SRC", self.SHA, self.NEW, False)])
        self.c.commit_moved("SRC", self.SHA, "e" * 40, "a")
        self.assertEqual(len(self.moved()), 2)

    def test_fix_is_built_on_the_reviewed_sha_plus_the_event(self):
        self.ready()
        self.tip(self.NEW)
        self.blocked(self.PICK + self.FIX)
        self.assertEqual(self.moved(), [("SRC", self.SHA, self.NEW, False)])
        self.assertEqual(self.entry()[0]["stack"], [self.SHA])

    def test_train_is_built_on_the_reviewed_sha_plus_the_event(self):
        (self.base / "pace.json").write_text(json.dumps({"train": True}), encoding="utf-8")
        self.git.fail[("git", "diff-tree")] = (0, "diff --git a/x b/x\n+x\n")
        self.c.chain_pending = []
        self.tip(self.NEW)
        ap = {"train_ready": [{
            "key": f"SRC@{self.SHA}", "src": "SRC", "sha": self.SHA, "picks": [self.SHA], "files": ["scripts/a.py"],
            "tier": "T1", "approved": True, "g3": None, "reports": ["build/reports/CLREV-SRC.md"],
            "last": "CLREV-SRC", "at": 1}]}
        self.c.chain_train({}, ap, set())
        self.assertEqual(ap["train_open"]["members"], [f"SRC@{self.SHA}"])
        self.assertEqual(self.moved(), [("SRC", self.SHA, self.NEW, False)])

    def test_note_never_stops_the_step_and_says_nothing_without_a_move(self):
        self.tip(self.SHA)
        self.c.commit_note("SRC", None, self.SHA)
        self.git.fail.clear()  # branch gone
        self.c.commit_note("SRC", None, self.SHA)
        self.assertEqual(self.moved(), [])
        with mock.patch.object(self.c, "branch_tip", side_effect=OSError("no git")):
            self.c.commit_note("SRC", {}, self.SHA)

    def test_redispatched_lane_uses_its_own_worktree_branch(self):
        self.git.fail[self.PIN + ("rev-parse", "--verify", "--quiet", "refs/heads/worktree-SRC-W1")] = (0, self.NEW)
        self.assertEqual(self.c.branch_tip("SRC", {"worktree": "C:/x/.claude/worktrees/SRC-W1"}), self.NEW)


for _n in dir(tc.TestReviewAutoFix):  # only the tests above run here; the inherited ones in tests.test_conveyor
    if _n.startswith("test_"):
        setattr(TestCommitGate, _n, None)
