"""N6PUSHWIRE1: the conveyor's push gate leaves N6's receipt before its push, and nothing else changes.

Fake git, temp folders and an injected clock only; the judge and the conveyor are the real ones."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import n6_pushfacts as facts
from jarvis import n6_pushjudge as judge
from tests import test_conveyor as tc
from tests.test_n6_pushjudge import git_bytes

conveyor, MAIN, ORIGIN = tc.conveyor, tc.MAIN, tc.ORIGIN
_spec = importlib.util.spec_from_file_location(
    "n6_shadow_run_wire", Path(__file__).resolve().parents[1] / "scripts" / "n6_shadow_run.py")
assert _spec and _spec.loader
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)

PUSH = ["git", "push", "origin", f"{MAIN}:refs/heads/main"]
RESULT = {"ts": "2026-12-23T09:00:00", "event": "ci_result", "lane": "INT1", "sha": MAIN, "result": "success",
          "url": "https://github.com/x/y/actions/runs/1"}
PENDING = {"ts": "2026-12-23T08:00:00", "event": "ci_pending", "lane": "INT1", "sha": MAIN, "branch": "ci/p2b"}


def answer_facts(git, committed, subject="fix(x): AUTHOR1 what and why"):
    """The three git answers only the N6 side asks for."""
    diff, tree = git_bytes("jarvis/core.py")
    git.fail.update({("git", "show", "-s"): (0, f"{int(committed)}\n{subject}\n"),
                     ("git", "diff-tree"): (0, diff.decode()), ("git", "ls-tree"): (0, tree.decode())})


class PushWireTests(tc.Base):
    """The whole pass of a real Conveyor with an approved, green candidate."""

    def setUp(self):
        super().setUp()
        self.seen = []  # the receipt as it was when `git push` started
        self.c.cmd = self.cmd
        answer_facts(self.git, self.t - 3600)
        self.log = self.root / "build" / "conveyor" / "events.jsonl"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_text("".join(json.dumps(r) + "\n" for r in (PENDING, {**RESULT, "check_names": ["a"]})),
                            encoding="utf-8")
        self.n6 = self.root / "build" / "n6"
        self.receipts = self.n6 / "ffpush"

    def cmd(self, args, timeout=120):
        if args[:2] == ["git", "push"]:
            self.seen.append(self.receipt())
        return self.git(args, timeout)

    def receipt(self):
        path = self.receipts / f"{MAIN}.json"
        return json.loads(path.read_text(encoding="ascii")) if path.is_file() else None

    def approve(self, lane="INT1"):
        return conveyor.write_key1(self.root / "build" / "approvals", MAIN, "ci/p2b", lane, "conveyor", ("ci",),
                                   now=self.t - 60)

    def pushed(self):
        """One pass; the push went out exactly as it does without N6."""
        name = self.approve().name
        self.c.pass_once()
        self.assertEqual(self.git.pushes(), [PUSH])
        self.assertEqual([(e["sha"], e["approval"]) for e in self.events() if e["event"] == "push"], [(MAIN, name)])
        self.assertTrue((self.root / "build" / "approvals" / "done" / name).is_file())

    def again(self):
        self.tearDown()
        self.setUp()

    def test_neg_judge_error_never_blocks_push(self):
        boom = mock.Mock(side_effect=RuntimeError("boom"))
        for name, patch in {
                "judge raises": mock.patch.object(facts, "judge_push", boom),
                "import fails": mock.patch.dict(sys.modules, {"jarvis.n6_pushfacts": None}),
                "no thread": mock.patch.object(conveyor, "threading", SimpleNamespace(Thread=boom)),
                "git show fails": mock.patch.dict(tc.FakeGit().fail)}.items():
            with self.subTest(name), patch:
                self.again()
                if name == "git show fails":
                    self.git.fail["git", "show", "-s"] = (128, "fatal")
                self.pushed()
                self.assertEqual((self.seen, self.receipt()), ([None], None))
        with self.subTest("build/n6 is a file"):
            self.again()
            self.n6.write_text("x", encoding="utf-8")
            self.pushed()
            self.assertEqual(self.n6.read_text(encoding="utf-8"), "x")

    def test_neg_receipt_is_never_written_after_the_push(self):
        self.assertEqual(conveyor.N6_JUDGE_S, 10)
        for early in (True, False):  # the late judge has written its receipt at the limit, or has not
            with self.subTest(written_at_the_limit=early):
                self.again()
                limits, jobs, at_limit, release = [], [], threading.Event(), threading.Event()

                class Late(threading.Thread):
                    def join(self, timeout=None):  # the limit passes: the judge is still running
                        limits.append(timeout)
                        jobs.append(self)
                        at_limit.wait(60)

                def slow(*args):
                    if early:
                        self.assertTrue(judge.judge_push(*args).written)
                    at_limit.set()
                    release.wait(60)
                    judge.judge_push(*args)

                self.addCleanup(release.set)
                with mock.patch.object(facts, "judge_push", slow), \
                        mock.patch.object(conveyor, "threading", SimpleNamespace(Thread=Late)):
                    self.pushed()
                    self.assertTrue(jobs[0].is_alive())
                    release.set()
                    threading.Thread.join(jobs[0], 60)
                self.assertFalse(jobs[0].is_alive())
                self.assertTrue(jobs[0].daemon)  # a stuck judge never holds the conveyor's exit
                self.assertEqual((limits, self.seen), ([10], [None]))
                self.assertEqual(list(self.receipts.iterdir()), [])

    def test_neg_refused_push_has_its_receipt_too(self):
        refused = {"sha": MAIN, "status": "refused"}
        with self.subTest("the judge refuses: the receipt says so and the push goes on"):
            answer_facts(self.git, self.t - 3600, "fix(x): INT1 approved by its own author")
            self.pushed()
            self.assertEqual((self.seen, self.receipt()), ([refused], refused))
        with self.subTest("the remote refuses the push"):
            self.again()
            self.git.fail["git", "push"] = (1, "rejected")
            self.approve()
            self.c.pass_once()
            self.assertEqual(self.seen, [{"sha": MAIN, "status": "pass"}])
            self.assertEqual([e for e in self.events() if e["event"] == "push"], [])
            answer_facts(self.git, self.t - 3600, "fix(x): INT1 now refused")
            self.t += conveyor.PUSH_RETRY_S + 1
            self.c.pass_once()  # the retry of the same sha keeps the first receipt
            self.assertEqual(self.seen, [{"sha": MAIN, "status": "pass"}] * 2)

    def test_neg_two_key_gate_is_asked_exactly_as_before(self):
        def calls(red, wired):
            self.again()
            if red:
                self.git.runs[0]["conclusion"] = "failure"
            self.approve()
            with mock.patch.object(facts, "judge_push", wraps=judge.judge_push) as asked:
                if wired:
                    self.c.pass_once()
                else:
                    with mock.patch.object(conveyor.Conveyor, "n6_receipt"):
                        self.c.pass_once()
            events = [{k: v for k, v in e.items() if k != "ts"} for e in self.events()]
            return self.git.calls, events, asked.call_count

        before, events, _ = calls(red=False, wired=False)
        after, events2, asked = calls(red=False, wired=True)
        at, extra = before.index(PUSH), len(after) - len(before)
        self.assertEqual((after[:at], after[at + extra:]), (before[:at], before[at:]))  # one block, before the push
        self.assertEqual((events2, asked), (events, 1))
        reads = {"rev-parse", "show", "merge-base", "diff-tree", "ls-tree"}
        self.assertLessEqual({c[1] for c in after[at:at + extra]}, reads)  # N6 only reads
        # a candidate the gate blocks is not about to be pushed: nobody asks the judge
        before, events, _ = calls(red=True, wired=False)
        after, events2, asked = calls(red=True, wired=True)
        self.assertEqual((after, events2, asked, self.git.pushes()), (before, events, 0, []))
        self.assertFalse(self.n6.exists())

    def test_receipt_written_before_push(self):
        self.assertFalse(self.n6.exists())  # the folder is made when it is absent
        self.pushed()
        self.assertEqual(self.seen, [{"sha": MAIN, "status": "pass"}])
        self.assertEqual(self.receipt(), self.seen[0])
        self.assertEqual([p.name for p in self.n6.iterdir()], ["ffpush"])  # no staging folder is left

    def test_import_root_is_added_once(self):
        root = str(conveyor.ROOT)
        with mock.patch.object(sys, "path", [p for p in sys.path if p != root]):
            for _ in range(2):
                self.c.n6_receipt(self.root / f"push-{MAIN}-p2b", MAIN)
                self.assertEqual(sys.path.count(root), 1)


class ShadowReadTests(tc.AutopilotBase):
    """From an INT lane's candidate to the R19R20 event: every ledger row is the conveyor's own."""
    cand = tc.TestCandidate.cand

    def test_shadow_run_reads_the_receipt(self):
        self.git = self.c.cmd = tc.CandGit()
        answer_facts(self.git, self.t - 3600)
        self.cand("INT1", tc.SHA_B)
        self.t += 3600  # the gate stamps key 1 with the real clock: never ahead of this one
        self.git.ci(tc.SHA_B)
        self.c.pass_once()
        self.assertEqual(self.git.main, tc.SHA_B)
        n6 = self.root / "build" / "n6"
        self.assertEqual(json.loads((n6 / run.FF_RECEIPT_DIR / f"{tc.SHA_B}.json").read_text(encoding="ascii")),
                         {"sha": tc.SHA_B, "status": "pass"})
        (n6 / "SHADOW_ON").write_text("on\n", encoding="utf-8")
        self.assertEqual(run.ff_inbox(self.root), 1)
        (event,) = run._jsonl(n6 / "phase4_inbox.jsonl")
        self.assertEqual(event["inputs"], {"ffpush": {"sha": tc.SHA_B, "status": "pass", "conveyor": "pass"}})
        run.feed(self.root, [event], clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc), origin="live")
        self.assertEqual([r["group"] for r in run.shadow_rows(self.root)], ["R19R20"])


class PushFactsTests(tc.Base):
    """jarvis/n6_pushfacts.py: what reaches the judge."""

    def setUp(self):
        super().setUp()
        answer_facts(self.git, 1_766_000_000)
        self.box = self.root / "box"
        self.log = self.root / "build" / "conveyor" / "events.jsonl"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.key = self.root / f"push-{MAIN}-p2b"
        self.key.write_bytes(b"KEY1\n")
        self.rows(PENDING, RESULT)

    def rows(self, *rows):
        self.log.write_bytes(b"".join((r if isinstance(r, bytes) else json.dumps(r).encode()) + b"\n" for r in rows))

    def ask(self, box="box"):
        """(the Candidate, key 2) the judge gets, or None when it is not asked. Never raises."""
        self.box = self.root / box
        self.box.mkdir()
        with mock.patch.object(facts, "judge_push") as asked:
            self.assertIsNone(facts.judge_candidate(self.git, self.root, self.box, self.key, lambda: self.t))
        if not asked.call_args:
            return None
        root, inbox, out, candidate, _ = asked.call_args.args
        self.assertEqual((root, inbox, out), (self.root, self.box / "in", self.box / "out"))
        return candidate, json.loads((inbox / f"key2-{MAIN}.json").read_text(encoding="utf-8"))

    def test_candidate_and_key2_hold_the_real_facts(self):
        candidate, key2 = self.ask()
        diff, tree = git_bytes("jarvis/core.py")
        self.assertEqual(candidate, judge.Candidate(MAIN, ORIGIN, "p2b", RESULT, PENDING, diff, tree))
        self.assertEqual(key2, {"sha": MAIN, "main": ORIGIN, "author_lane": "AUTHOR1", "commit_time": 1_766_000_000,
                                "fast_forward": True, "schema_main": [judge.SCHEMA_LINE],
                                "schema_candidate": [judge.SCHEMA_LINE]})
        self.git.fail["git", "merge-base"] = (1, "")
        self.assertIs(self.ask("b2")[1]["fast_forward"], False)

    def test_neg_unreadable_git_key1_or_ledger_asks_no_judge(self):
        for i, args in enumerate((("git", "rev-parse"), ("git", "show", "-s"), ("git", "show", MAIN + ":jarvis/memory.py"),
                                  ("git", "diff-tree"), ("git", "ls-tree"))):
            with self.subTest(args), mock.patch.dict(self.git.fail, {args: (1, "1\nfix: AUTHOR1 x")}):
                self.assertIsNone(self.ask(f"g{i}"))
        self.key.unlink()
        self.assertIsNone(self.ask("k"))
        self.key.write_bytes(b"KEY1\n")
        self.log.unlink()
        self.assertIsNone(self.ask("l"))

    def test_author_is_the_slice_id_of_the_subject_or_empty(self):
        for i, (subject, author) in enumerate({
                "fix: N6CEDECORE1FIX one": "N6CEDECORE1FIX", "feat(app)!: E7VER1 read": "E7VER1",
                "fix(x): README words": "", "fix(x): Word1 words": "", "AUTHOR1 words": "", "fix(x): the AUTHOR1": "",
                "fix(x): AUTHOR1: words": "", "": ""}.items()):
            with self.subTest(subject):
                answer_facts(self.git, 1, subject)
                self.assertEqual(self.ask(f"a{i}")[1]["author_lane"], author)

    def test_neg_large_key1_is_cut_one_byte_over_the_judges_limit(self):
        self.key.write_bytes(b"x" * (judge.MAX_KEY_FILE_BYTES + 500))
        self.ask()
        self.assertEqual((self.box / "in" / self.key.name).stat().st_size, judge.MAX_KEY_FILE_BYTES + 1)

    def test_neg_ledger_lines_that_do_not_count(self):
        other = {**PENDING, "branch": "ci/other"}
        big = {**RESULT, "url": "u" * facts.EVENTS_LINE_BYTES}
        none = (None, None)
        for name, rows, want in (
                ("another branch", (other, RESULT), none), ("another sha", (PENDING, {**RESULT, "sha": ORIGIN}), none),
                ("no pending", (RESULT,), none), ("another lane", ({**PENDING, "lane": "INT2"}, RESULT), none),
                ("line too long", (PENDING, big), none),
                ("event name escaped", (PENDING, json.dumps(RESULT).replace("ci_result", "\\u0063i_result").encode()), none),
                ("another event", (PENDING, {**RESULT, "event": "push", "x": "ci_", "ci_": 1}), none),
                ("extra keys are dropped", ({**PENDING, "x": 1}, {**RESULT, "check_names": ["a"]}), (RESULT, PENDING)),
                ("bad lines are skipped", (PENDING, b'{"ci_', b'"ci_"', b'{"event": "ci_result"}', b'\xff"ci_',
                                           b'{"event":"ci_pending","lane":[]}', b"[" * 60_000 + b'"ci_', RESULT),
                 (RESULT, PENDING)),
                ("the last result wins", (PENDING, {**RESULT, "result": "failure"}, RESULT), (RESULT, PENDING)),
                ("a newer pending of the lane", (PENDING, other, RESULT), none),
                ("two branches", (PENDING, RESULT, {**other, "lane": "INT2"}, {**RESULT, "lane": "INT2"}), (RESULT, PENDING))):
            with self.subTest(name):
                self.rows(*rows)
                self.assertEqual(facts._ci_rows(self.log, MAIN, "p2b"), want)

    def test_neg_only_the_tail_of_the_ledger_is_read(self):
        self.rows(PENDING, RESULT, b"x" * 200)
        with mock.patch.object(facts, "EVENTS_TAIL_BYTES", 210):
            self.assertEqual(facts._ci_rows(self.log, MAIN, "p2b"), (None, None))
        with mock.patch.object(facts, "EVENTS_TAIL_BYTES", os.path.getsize(self.log)):
            self.assertEqual(facts._ci_rows(self.log, MAIN, "p2b"), (RESULT, PENDING))


if __name__ == "__main__":
    unittest.main()
