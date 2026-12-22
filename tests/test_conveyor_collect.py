"""CONVPACK2 PART 6 (why a train is red) and PART 7 (small notes of CDX-CONVPACK1)."""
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
