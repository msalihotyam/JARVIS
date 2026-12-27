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
from jarvis import n6_shadow
from jarvis.n6_pushpaths import MAX_RECORDS
from tests import test_conveyor as tc
from tests.test_n6_pushjudge import git_bytes

conveyor, MAIN, ORIGIN = tc.conveyor, tc.MAIN, tc.ORIGIN
_spec = importlib.util.spec_from_file_location(
    "n6_shadow_run_wire", Path(__file__).resolve().parents[1] / "scripts" / "n6_shadow_run.py")
assert _spec and _spec.loader
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)

PUSH = ["git", "push", f"--force-with-lease=refs/heads/main:{ORIGIN}", "origin", f"{MAIN}^{{commit}}:refs/heads/main"]
PASS, REFUSED = ({"sha": MAIN, "status": x} for x in ("pass", "refused"))
TRAIN = "INT-TRAIN7"
URL = "https://github.com/x/y/actions/runs/1"
HANDED = {"sha": MAIN, "main": ORIGIN, "ci": "p2b", "train": TRAIN, "state": "success", "url": URL,
          "pause": False, "breaker": False, "ci_scope": "alone", "ci_branch": "ci/p2b"}  # what the gate judged by


def answer_facts(git, committed, subject="docs: README"):
    """The three git answers only the N6 side asks for."""
    diff, tree = git_bytes("jarvis/core.py")
    git.fail.update({("git", "show", "-s", "--format=%ct"): (0, f"{int(committed)}\n"),  # the first match counts
                     ("git", "show", "-s"): (0, f"{int(committed)}\n{subject}\n"),
                     ("git", "diff-tree"): (0, diff.decode()), ("git", "ls-tree"): (0, tree.decode())})


def manifest(root, *authors, train=TRAIN, start=ORIGIN):
    """The train manifest, with the keys chain_train writes."""
    path = root / "build" / "conveyor" / "trains" / f"{train}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id": train, "start": start, "files": [], "at": 1, "members": [
        {"src": a, "sha": MAIN, "picks": [], "patch_id": "p", "reports": []} for a in authors]}), encoding="utf-8")
    return path


class PushWireTests(tc.Base):
    """The whole pass of a real Conveyor with an approved, green candidate."""

    def setUp(self):
        super().setUp()
        self.seen = []  # the receipt as it was when `git push` started
        self.c.cmd = self.cmd
        answer_facts(self.git, self.t - 3600)
        (self.base / "lanes.json").write_text(json.dumps({TRAIN: {
            "id": "", "name": TRAIN, "status": "GREEN", "finished": True, "ci": {"sha": MAIN, "branch": "ci/p2b", "state": "success"}}}),
            encoding="utf-8")
        manifest(self.root, "AUTHOR1")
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

    def reasons(self):
        self.assertEqual([e["sha"] for e in self.events() if e["event"] == "n6_receipt_none"],
                         [MAIN] * len([e for e in self.events() if e["event"] == "n6_receipt_none"]))
        return [e["reason"] for e in self.events() if e["event"] == "n6_receipt_none"]

    def no_receipt(self, reason):
        """The push goes out, no receipt is left and one event line says why."""
        self.pushed()
        self.assertEqual((self.seen, self.receipt()), ([None], None))
        (why,) = self.reasons()
        self.assertIn(reason, why)

    def test_neg_judge_error_never_blocks_push(self):
        boom = mock.Mock(side_effect=RuntimeError("boom"))
        for name, patch, why in (
                ("the helper raises", mock.patch.object(facts, "leave_receipt", boom), "RuntimeError: boom"),
                ("judge raises", mock.patch.object(facts, "judge_push", boom), "RuntimeError: boom"),
                ("import fails", mock.patch.dict(sys.modules, {"jarvis.n6_pushfacts": None}), "ModuleNotFoundError"),
                ("no thread", mock.patch.object(facts, "threading", SimpleNamespace(Thread=boom)), "boom")):
            with self.subTest(name), patch:
                self.again()
                self.no_receipt(why)
        with self.subTest("git show fails"):
            self.again()
            self.git.fail["git", "show", "-s", "--format=%ct"] = (128, "fatal")
            self.no_receipt("git show rc=128")
        with self.subTest("build/n6 is a file"):
            self.again()
            self.n6.write_text("x", encoding="utf-8")
            self.no_receipt("FileExistsError")
            self.assertEqual(self.n6.read_text(encoding="utf-8"), "x")
        with self.subTest("the event line cannot be written either"):
            self.again()
            event = self.c.event

            def full(kind, **kw):
                if kind == "n6_receipt_none":
                    raise OSError("disk full")
                event(kind, **kw)

            with mock.patch.object(facts, "leave_receipt", boom), mock.patch.object(self.c, "event", full):
                self.pushed()

    def test_neg_ci_is_the_gates_live_answer_not_the_ledger(self):  # CDX F1
        red = {"ts": "2026-12-23T09:00:00", "event": "ci_result", "lane": TRAIN, "sha": MAIN, "url": URL}
        for name, rows in {"empty": (), "no pending row": ({**red, "result": "success"},),
                           "a later red row": ({**red, "result": "success"}, {**red, "result": "failure"})}.items():
            with self.subTest(name):
                self.again()
                (self.base / "events.jsonl").write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf-8")
                self.pushed()
                self.assertEqual((self.seen, self.reasons()), ([PASS], []))

    def test_neg_subject_never_names_the_author(self):  # CDX F2, CLREV F1
        for author in ("AUTHOR1", "WIRE", "fixlane", "a.b-c_1"):
            for subject in ("fix: handle empty input", "Merge branch x", "docs: README", "fix(x): INT1 words"):
                with self.subTest(author=author, subject=subject):
                    self.again()
                    answer_facts(self.git, self.t - 3600, subject)
                    manifest(self.root, author)
                    self.pushed()
                    self.assertEqual((self.seen, self.reasons()), ([PASS], []))
        with self.subTest("a lying subject does not hide a self approval"):
            self.again()
            answer_facts(self.git, self.t - 3600, "fix(x): AUTHOR1 words")
            manifest(self.root, "AUTHOR1", "INT1")
            self.pushed()
            self.assertEqual(self.seen, [REFUSED])

    def test_neg_push_without_a_train_gives_no_receipt(self):
        (self.base / "lanes.json").write_text("{}", encoding="utf-8")
        self.no_receipt("no train manifest")

    def test_neg_linked_key1_gives_no_receipt(self):  # CDX F3
        self.approve()
        os.link(self.root / "build" / "approvals" / f"push-{MAIN}-p2b", self.root / "second")
        with mock.patch.object(self, "approve", lambda: self.root / f"push-{MAIN}-p2b"):
            self.no_receipt("key 1 ")

    def test_neg_unverified_outcome_is_not_moved(self):  # CDX F7
        def told(written):
            def ask(*args):
                self.assertTrue(judge.judge_push(*args).written)
                return judge.Outcome("refused", "receipt failed: OSError", written)
            return ask
        for written in (None, False):
            with self.subTest(written=written), mock.patch.object(facts, "judge_push", told(written)):
                self.again()
                self.no_receipt("no verified receipt")

    def test_neg_junction_never_redirects_the_receipt(self):  # CDX F8
        import _winapi
        for where in ("n6", "receipts", "swapped before the move"):
            with self.subTest(where):
                self.again()
                target = self.root / "elsewhere"
                (target / "ffpush").mkdir(parents=True)

                def swap(*args):
                    outcome = judge.judge_push(*args)
                    self.receipts.rmdir()
                    _winapi.CreateJunction(str(target), str(self.receipts))
                    return outcome

                ask = judge.judge_push
                if where == "n6":
                    _winapi.CreateJunction(str(target), str(self.n6))
                elif where == "receipts":
                    self.n6.mkdir()
                    _winapi.CreateJunction(str(target), str(self.receipts))
                else:
                    ask = swap
                with mock.patch.object(facts, "judge_push", side_effect=ask) as asked:
                    self.no_receipt("link")
                self.assertEqual(asked.call_count, int(ask is swap))  # a link found before the write asks no judge
                self.assertEqual([p.name for p in target.rglob("*")], ["ffpush"])
                os.rmdir(self.n6 if where == "n6" else self.receipts)  # the junction, not its target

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
                    with (args[2] / "held").open("wb"):  # so the box cannot be removed yet
                        at_limit.set()
                        release.wait(60)
                    return judge.judge_push(*args)

                self.addCleanup(release.set)
                with mock.patch.object(facts, "judge_push", slow), \
                        mock.patch.object(facts, "threading", SimpleNamespace(Thread=Late)):
                    self.pushed()
                    self.assertTrue(jobs[0].is_alive())
                    release.set()
                    threading.Thread.join(jobs[0], 60)
                self.assertFalse(jobs[0].is_alive())
                self.assertTrue(jobs[0].daemon)  # a stuck judge never holds the conveyor's exit
                self.assertEqual((limits, self.seen), ([10], [None]))
                self.assertEqual(list(self.receipts.iterdir()), [])
                self.assertEqual(self.reasons(), ["NoReceipt: the judge is slower than 10 s"])

    def test_neg_refused_push_has_its_receipt_too(self):
        with self.subTest("the judge refuses: the receipt says so and the push goes on"):
            manifest(self.root, "AUTHOR1", "INT1")  # approved by one of its own authors
            self.pushed()
            self.assertEqual((self.seen, self.receipt(), self.reasons()), ([REFUSED], REFUSED, []))

    def test_neg_receipt_of_the_latest_attempt_stands(self):  # CDX F4
        for name, authors, want in (("another verdict", ("INT1",), REFUSED), ("no verdict", (), None)):
            with self.subTest(name):
                self.again()
                self.git.fail["git", "push"] = (1, "rejected")
                self.approve()
                self.c.pass_once()
                self.assertEqual(self.seen, [PASS])
                self.assertEqual([e for e in self.events() if e["event"] == "push"], [])
                manifest(self.root, *authors)
                self.t += conveyor.PUSH_RETRY_S + 1
                self.c.pass_once()
                self.assertEqual((self.seen, self.receipt()), ([PASS, want], want))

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
        reads = {"show", "merge-base", "diff-tree", "ls-tree"}
        self.assertLessEqual({c[1] for c in after[at:at + extra]}, reads)  # N6 only reads
        # a candidate the gate blocks is not about to be pushed: nobody asks the judge
        before, events, _ = calls(red=True, wired=False)
        after, events2, asked = calls(red=True, wired=True)
        self.assertEqual((after, events2, asked, self.git.pushes()), (before, events, 0, []))
        self.assertFalse(self.n6.exists())

    def test_receipt_written_before_push(self):
        self.assertFalse(self.n6.exists())  # the folder is made when it is absent
        self.pushed()
        self.assertEqual(self.seen, [PASS])
        self.assertEqual(self.receipt(), self.seen[0])
        self.assertEqual([p.name for p in self.n6.iterdir()], ["ffpush"])  # no staging folder is left

    def test_neg_paused_open_breaker_or_stacked_never_reaches_the_receipt(self):
        """The gate hands over the values it judged by, and nothing while one of them is against the push."""
        def pause():
            (self.base / "PAUSE").write_text("", encoding="utf-8")

        def breaker():
            (self.base / "autopilot.json").write_text(
                json.dumps({"since": self.t, "breaker": {"reason": "x", "since": self.t}}), encoding="utf-8")
            self.assertEqual(self.c.auto_state()["breaker"]["reason"], "x")  # CDX F12: read, so the breaker holds the push

        def stacked():
            path = self.base / "lanes.json"
            lanes = json.loads(path.read_text(encoding="utf-8"))
            lanes["INT1"] = {"id": "", "name": "INT1", "status": "CI_PENDING", "finished": True,
                             "ci": {"sha": tc.SHA_A, "branch": "ci/int1", "state": "pending", "since": self.t}}
            path.write_text(json.dumps(lanes), encoding="utf-8")
            self.git = tc.StackGit([ORIGIN, tc.SHA_A, MAIN])
            answer_facts(self.git, self.t - 3600)

        for name, hold in (("clear", lambda: None), ("PAUSE", pause), ("breaker", breaker), ("stacked", stacked)):
            with self.subTest(name), mock.patch.object(facts, "leave_receipt") as left:
                self.again()
                hold()
                self.approve()
                self.c.push_gate()
                if name == "clear":
                    left.assert_called_once()
                    self.assertEqual(left.call_args.args[4], HANDED)
                    self.assertEqual(self.git.pushes(), [PUSH])
                    continue
                left.assert_not_called()
                self.assertEqual((self.git.pushes(), self.receipt()), ([], None))
                blocked = [e["reason"] for e in self.events() if e["event"] == "push_blocked"]
                self.assertEqual(blocked, [f"stacked on INT1 {tc.SHA_A[:7]} whose CI is pending"] if name == "stacked" else [])

    def test_stop_flag_set_after_the_deferral_step_keeps_the_receipt(self):  # CDX-FIX F2
        """The push goes out, so its receipt says what the deferral step found, not what came up since."""
        def pause():
            (self.base / "PAUSE").write_text("", encoding="utf-8")

        def breaker():
            self.c.breaker = "x"

        for name, stop in (("PAUSE", pause), ("breaker", breaker)):
            with self.subTest(name):
                self.again()
                self.approve()
                step, asked = self.c.push_deferred, []

                def deferred(*args, step=step, stop=stop, asked=asked):
                    answer = step(*args)
                    asked.append(answer)
                    if len(asked) == 2:  # once for the pass, once for this approval
                        stop()
                    return answer

                with mock.patch.object(self.c, "push_deferred", deferred), \
                        mock.patch.object(facts, "leave_receipt") as left:
                    self.c.push_gate()
                self.assertEqual((asked, self.git.pushes()), ([False, False], [PUSH]))
                left.assert_called_once()
                self.assertEqual(left.call_args.args[4], HANDED)

    def test_neg_no_receipt_without_the_lanes_own_branch(self):  # CDX F4
        """The approval names a branch the lane never recorded: the push goes as before, the receipt states no such fact."""
        own = {"sha": MAIN, "state": "success"}
        for name, lanes in (("no branch", {TRAIN: own}), ("branch is not text", {TRAIN: {**own, "branch": 1}}),
                            ("another lane's record", {TRAIN: own, "INT1": {**own, "branch": "ci/p2b"}})):
            with self.subTest(name):
                self.again()
                (self.base / "lanes.json").write_text(json.dumps({lane: {"id": "", "name": lane, "status": "DONE", "finished": True, "ci": ci}
                                                                  for lane, ci in lanes.items()}), encoding="utf-8")
                self.approve()
                self.c.push_gate()
                self.assertEqual((self.git.pushes(), self.receipt()), ([PUSH], None))
                self.assertEqual(self.reasons(), ["NoReceipt: facts: ci_branch is not the branch key 1 names"])

    def test_import_root_is_added_once(self):
        root = str(conveyor.ROOT)
        with mock.patch.object(sys, "path", [p for p in sys.path if p != root]):
            for _ in range(2):
                self.c.n6_receipt(self.root / f"push-{MAIN}-p2b", MAIN)
                self.assertEqual(sys.path.count(root), 1)


class RealCiRowTests(tc.AutopilotBase):
    """The judge reads the two CI events as the conveyor wrote them, not a copy of their shape."""

    def test_judge_accepts_the_real_ci_row(self):
        sha = tc.SHA_A
        self.git = self.c.cmd = tc.StackGit([ORIGIN, sha, tc.SHA_B])
        self.drop("INT1.md", tc.INT_HDR.format("INT1") + "INTEGRATE\n")
        self.c.pass_once()
        self.git.main = sha
        self.t += 60
        self.finish("INT1", "CI_PENDING", f"NEW MAIN SHA: {sha}\nCI: pushed ci/int1, run in progress\n")
        self.git.ci(sha)
        self.c.pass_once()
        (row,), (pending,) = self.ev("ci_result"), self.ev("ci_pending")
        self.assertEqual((row["result"], row["check_names"]), ("success", ["tests"]))

        inbox, out = self.root / "n6in", self.root / "build" / "n6out"
        inbox.mkdir()
        conveyor.write_key1(inbox, sha, "ci/int1", "INT1", "conveyor", ("ci",), now=self.t - 60)
        (inbox / f"key2-{sha}.json").write_text(json.dumps({
            "sha": sha, "main": ORIGIN, "author_lane": "AUTHOR1", "commit_time": int(self.t) - 3600,
            "fast_forward": True, "schema_main": [judge.SCHEMA_LINE], "schema_candidate": [judge.SCHEMA_LINE]}),
            encoding="utf-8")
        diff, tree = git_bytes("jarvis/core.py")

        def ask(ci_row):
            out.mkdir(exist_ok=True)
            return judge.judge_push(self.root, inbox, out, judge.Candidate(sha, ORIGIN, "int1", ci_row, pending, diff, tree),
                                    lambda: self.t)
        self.assertEqual(ask(row), judge.Outcome("pass", "key 1 and key 2 held", True))
        (out / f"{sha}.json").unlink()
        self.assertEqual(ask({**row, "other": 1}), judge.Outcome("refused", "CI row malformed", True))


class ShadowReadTests(tc.AutopilotBase):
    """From a train lane's candidate to the R19R20 event."""
    cand = tc.TestCandidate.cand

    def test_shadow_run_reads_the_receipt(self):
        self.git = self.c.cmd = tc.CandGit()
        answer_facts(self.git, self.t - 3600)
        self.cand(TRAIN, tc.SHA_B)
        manifest(self.root, "AUTHOR1")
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

    def test_the_shadow_verdict_counts_a_sha_once(self):  # PUSHSAFE1FIX4: a pair may stand in the log twice
        def verdict(pairs, sha=tc.SHA_B):
            chain = {"ts": "2026-12-20T19:02:47", "event": "chain", "src": "L", "sha": tc.SHA_A, "step": "INT", "id": "I1"}
            rows = [{"ts": "2026-12-20T19:03:00", "event": e, "sha": sha} for e in ("fast_forward", "push")] * pairs
            snap = n6_shadow.Snapshot(
                {"L": {"finished": True, "status": "PASS"},
                 "I1": {"finished": True, "status": "GREEN", "ci": {"sha": tc.SHA_B}}},
                (chain, *rows), {"L": f"STATUS: PASS\nCOMMIT: {tc.SHA_A}\n", "I1": None}, declared={"L": ()})
            return n6_shadow.conveyor_verdict(snap, "L"), n6_shadow.n6_verdict(snap, "L", lambda _lane: tc.SHA_A)

        one = verdict(1)
        self.assertEqual([v for v, _ in one], ["pass", "pass"])
        self.assertEqual([verdict(2), verdict(3)], [one, one])
        self.assertNotEqual(verdict(0), one)
        self.assertNotEqual(verdict(2, tc.SHA_A), one)  # two rows of another sha prove nothing

    def test_the_drill_replay_counts_a_sha_once(self):  # PUSHSAFE1FIX4: scripts/orchbot_replay.py lanes_at
        with mock.patch.object(sys, "path", [str(Path(run.__file__).parent), *sys.path]):
            replay = importlib.import_module("orchbot_replay")
        pair = [(n, {"event": e, "sha": tc.SHA_B, "lane": "I1"}) for n, e in enumerate(("fast_forward", "push"))]
        one = replay.lanes_at(pair, 9)
        self.assertEqual(one, {"I1": {"ci": {"sha": tc.SHA_B}, "files": []}})
        self.assertEqual(replay.lanes_at([*pair, *((n + 2, e) for n, e in pair)], 9), one)


class PushFactsTests(tc.Base):
    """jarvis/n6_pushfacts.py: what reaches the judge."""

    def setUp(self):
        super().setUp()
        answer_facts(self.git, 1_766_000_000)
        self.key = conveyor.write_key1(self.root / "build" / "approvals", MAIN, "ci/p2b", "INT1", "conveyor", ("ci",),
                                       now=self.t - 60)
        self.manifest = manifest(self.root, "AUTHOR1", "AUTHOR2")
        self.gate = dict(HANDED)

    def leave(self, gate=None, now=None):
        facts.leave_receipt(self.git, self.root, self.key, MAIN, gate or self.gate, now or (lambda: self.t), 60)

    def ask(self, now=None):
        """(the Candidate, key 2, key 1's bytes, the clock) the judge gets."""
        got = []

        def judged(root, inbox, out, candidate, now):
            self.assertEqual((root, inbox.name, out.name, inbox.parent), (self.root, "in", "out", out.parent))
            got.extend((candidate, json.loads((inbox / f"key2-{MAIN}.json").read_text(encoding="utf-8")),
                        (inbox / self.key.name).read_bytes(), now()))
            return judge.judge_push(root, inbox, out, candidate, now)

        with mock.patch.object(facts, "judge_push", judged):
            self.leave(now=now)
        return got

    def test_facts_are_copied_before_the_clock_is_asked(self):  # CDX-FACTS1FIX2 F4
        want = self.ask()[:2]
        first = dict(self.gate)

        def changed(key):
            def now():
                self.gate[key] = "changed"
                return self.t
            return now

        def emptied():
            self.gate.clear()
            return self.t

        for name, now in {**{key: changed(key) for key in first}, "all gone": emptied}.items():
            with self.subTest(name):
                self.gate = dict(first)
                self.assertEqual(self.ask(now)[:2], want)
                self.assertNotEqual(self.gate, first)  # the clock did change the caller's dict

    def none(self, reason, **kw):
        """No receipt, for that reason, and the judge is not asked."""
        with mock.patch.object(facts, "judge_push") as asked, self.assertRaisesRegex(Exception, reason):
            self.leave(**kw)
        asked.assert_not_called()
        self.assertFalse((self.root / "build" / "n6" / "ffpush" / f"{MAIN}.json").exists())

    def test_candidate_and_key2_hold_the_real_facts(self):
        candidate, key2, key1, clock = self.ask()
        diff, tree = git_bytes("jarvis/core.py")
        ts = datetime.fromtimestamp(self.t, timezone.utc).isoformat()
        row = {"ts": ts, "event": "ci_result", "lane": TRAIN, "sha": MAIN, "result": "success", "url": URL}
        pending = {"ts": ts, "event": "ci_pending", "lane": TRAIN, "sha": MAIN, "branch": "ci/p2b"}
        self.assertEqual(candidate, judge.Candidate(MAIN, ORIGIN, "p2b", row, pending, diff, tree))
        self.assertEqual(key2, {"sha": MAIN, "main": ORIGIN, "author_lane": "AUTHOR1", "commit_time": 1_766_000_000,
                                "fast_forward": True, "schema_main": [judge.SCHEMA_LINE],
                                "schema_candidate": [judge.SCHEMA_LINE]})
        self.assertEqual((key1, clock), (self.key.read_bytes(), self.t))
        manifest(self.root, "AUTHOR1", "INT1")  # key 2 names one author: key 1's lane when it is one of them
        self.assertEqual(self.ask()[1]["author_lane"], "INT1")

    def test_neg_merge_base_answers_zero_or_one_only(self):  # CDX F6
        self.git.fail["git", "merge-base"] = (1, "")
        self.assertIs(self.ask()[1]["fast_forward"], False)
        for rc in (128, 2, -1):
            with self.subTest(rc):
                self.git.fail["git", "merge-base"] = (rc, "")
                self.none(f"merge-base rc={rc}")

    def test_neg_unreadable_git_or_key1_asks_no_judge(self):
        for args in (("git", "show", "-s", "--format=%ct"), ("git", "show", MAIN + ":jarvis/memory.py"),
                     ("git", "show", ORIGIN + ":jarvis/memory.py"), ("git", "diff-tree"), ("git", "ls-tree")):
            with self.subTest(args), mock.patch.dict(self.git.fail, {args: (1, "1")}):
                self.none(f"git {args[1]} rc=1")
        for args, out, why in ((("git", "diff-tree"), "a\ufffd", "not UTF-8"), (("git", "ls-tree"), "\ufffd", "not UTF-8"),
                               (("git", "show", "-s", "--format=%ct"), "", "commit time"),
                               (("git", "show", "-s", "--format=%ct"), "-1", "commit time"),
                               (("git", "show", "-s", "--format=%ct"), "9" * 13, "commit time")):
            with self.subTest(args, out=out), mock.patch.dict(self.git.fail, {args: (0, out)}):
                self.none(why)
        key1 = self.key.read_bytes()
        for name, data in {"too large": b"x" * (judge.MAX_KEY_FILE_BYTES + 1), "unreadable": b"\xff"}.items():
            with self.subTest(name):
                self.key.write_bytes(data)
                self.none("key 1 .*" + name)
        self.key.write_bytes(key1)
        self.key.unlink()
        self.none("key 1 is gone")

    def test_neg_gate_facts_missing_or_of_another_push(self):
        for name, gate in {"none": "x", "a list": ["sha"], "one missing": {k: v for k, v in self.gate.items() if k != "url"},
                           "one more": {**self.gate, "x": "y"}, "url is None": {**self.gate, "url": None},
                           "sha is bytes": {**self.gate, "sha": MAIN.encode()}}.items():
            with self.subTest(name):
                self.none("no complete facts", gate=gate)
        for key in ("pause", "breaker", "ci_scope", "ci_branch"):  # CDX F3, F4: nothing here fills one in
            with self.subTest(missing=key):
                self.none("no complete facts", gate={k: v for k, v in self.gate.items() if k != key})
        class Name(str):
            """Equal to the name, with the same hash, but another type."""

        for key in self.gate:  # CDX-FIX F3: a copy with plain keys would hide it
            with self.subTest(odd_key=key):
                self.none("no complete facts", gate={Name(k) if k == key else k: v for k, v in self.gate.items()})
        for key, value in {"sha": ORIGIN, "ci": "other", "state": "failure"}.items():
            with self.subTest(key):
                self.none("another candidate", gate={**self.gate, key: value})
        for clock in (None, True, float("nan"), float("inf"), "1"):
            with self.subTest(clock=clock):
                self.none("clock gave no time", now=lambda clock=clock: clock)
        with self.assertRaisesRegex(facts.NoReceipt, "sha malformed"):
            facts.leave_receipt(self.git, self.root, self.key, "../x", self.gate, lambda: self.t, 60)

    def test_neg_the_push_gates_own_facts_must_hold(self):
        """The facts go through the push gate's own check; one it refuses means no receipt."""
        with mock.patch.object(facts, "facts_refusal", wraps=facts.facts_refusal) as seen:
            self.ask()
        seen.assert_called_once_with({"train_start": ORIGIN, "pause": False, "breaker": False, "ci_scope": "alone",
                                      "ci_branch": "ci/p2b"}, "ci/p2b")
        for key, value, why in (
                ("pause", True, "pause is set"), ("pause", None, "pause is not True or False"),
                ("breaker", True, "breaker is set"), ("breaker", 0, "breaker is not True or False"),
                ("ci_scope", "stacked", "ci_scope is stacked"), ("ci_scope", None, "ci_scope is not alone or stacked"),
                ("ci_branch", None, "ci_branch is not the branch"), ("ci_branch", "ci/other", "ci_branch is not the branch"),
                ("ci_branch", "p2b", "ci_branch is not the branch")):
            with self.subTest(key=key, value=value):
                self.none("^facts: " + why, gate={**self.gate, key: value})
        for start in ("short", ORIGIN[:39], ORIGIN.upper() + "0", ""):
            with self.subTest(start):
                manifest(self.root, "AUTHOR1", start=start)
                self.none("^facts: train_start is not a full sha$", gate={**self.gate, "main": start})

    def test_neg_bad_manifest_gives_no_receipt(self):
        good = json.loads(self.manifest.read_text(encoding="utf-8"))
        for name, data, why in (
                ("another main", {**good, "start": MAIN}, "another train or main"), ("a list", [good], "or main"),
                ("another train", {**good, "id": "INT-OTHER"}, "another train"),
                ("no members", {**good, "members": []}, "no author"), ("members is a dict", {**good, "members": {"src": "A"}}, "no author"),
                ("a member is text", {**good, "members": ["A1"]}, "no author"),
                ("one bad src", {**good, "members": [{"src": "A1"}, {"src": "a b"}]}, "no author"),
                ("src is a number", {**good, "members": [{"src": 1}]}, "no author"),
                ("too large", {**good, "x": "x" * facts.MAX_MANIFEST_BYTES}, "too large"),
                ("not JSON", b"{", "JSON|Expecting"), ("not UTF-8", b"\xff", "utf-8"), ("empty", b"", "Expecting"),
                ("too deep", b"[" * 200_000, "recursion")):
            with self.subTest(name):
                self.manifest.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
                self.none(why)
        for train in ("", "../x", "a/b", "x" * 81):
            with self.subTest(train=train):
                self.none("no train manifest", gate={**self.gate, "train": train})
        self.manifest.unlink()
        self.none("WinError 2|No such file")
        real = manifest(self.root, "AUTHOR1", train="other")
        try:
            os.symlink(real, self.manifest)
        except OSError:
            self.manifest.mkdir()  # no right to make links here: a folder is no plain file either
        self.none("link or not a plain file")

    def test_neg_linked_manifest_or_folder_is_never_read(self):
        import _winapi
        other = self.root / "other"  # a root whose "build" is the junction
        other.mkdir()
        _winapi.CreateJunction(str(self.root / "build"), str(other / "build"))
        with self.assertRaisesRegex(Exception, "folder is a link"):
            facts.leave_receipt(self.git, other, other / "build" / "approvals" / self.key.name, MAIN, self.gate,
                                lambda: self.t, 60)
        self.assertFalse((self.root / "build" / "n6").exists())  # nothing is written through it
        os.rmdir(other / "build")  # the junction, not its target
        for folder in (self.manifest.parent, self.key.parent):
            with self.subTest(folder.name):
                away = self.root / "away"
                folder.rename(away)
                _winapi.CreateJunction(str(away), str(folder))
                self.none("folder is a link")
                os.rmdir(folder)
                away.rename(folder)
        os.link(self.manifest, self.root / "second")
        self.none("train manifest is a link")

    def test_neg_judge_that_could_not_read_leaves_no_receipt(self):
        def gone(root, inbox, out, candidate, now):
            (inbox / self.key.name).unlink()
            return judge.judge_push(root, inbox, out, candidate, now)
        with mock.patch.object(facts, "judge_push", gone), self.assertRaisesRegex(facts.NoReceipt, "key 1"):
            self.leave()
        with mock.patch.object(facts, "judge_push", side_effect=SystemExit), \
                self.assertRaisesRegex(facts.NoReceipt, "no answer"):
            self.leave()

    def test_neg_cut_git_output_leaves_no_receipt(self):
        diff, tree = (x.decode() for x in git_bytes("jarvis/core.py", "jarvis/other.py"))
        good = {("git", "diff-tree"): (0, diff), ("git", "ls-tree"): (0, tree)}
        self.git.fail.update(good)
        self.leave()  # whole, it is judged
        for name, args, out in (
                ("no diff", "diff-tree", ""), ("no tree", "ls-tree", ""), ("diff cut in a path", "diff-tree", diff[:-3]),
                ("diff cut in a record", "diff-tree", diff[:diff.index("\0") + 1]), ("tree cut in a path", "ls-tree", tree[:-3]),
                ("tree cut in a record", "ls-tree", tree[:20] + "\0"), ("tree cut after a path", "ls-tree", tree[:tree.index("\0") + 1]),
                ("too large", "ls-tree", "\0" * (4 * MAX_RECORDS))):
            with self.subTest(name), mock.patch.dict(self.git.fail, {("git", args): (0, out)}), \
                    self.assertRaisesRegex(facts.NoReceipt, "no verified receipt: path check"):
                self.leave()
        for rev in (MAIN, ORIGIN):
            with self.subTest(schema=rev), mock.patch.dict(self.git.fail, {("git", "show", rev + ":jarvis/memory.py"): (0, "\n")}):
                self.none("memory.py came back empty")

    def test_neg_only_an_unread_refusal_is_no_receipt(self):
        receipt = self.root / "build" / "n6" / "ffpush" / f"{MAIN}.json"
        def told(status, reason):
            def ask(root, inbox, out, candidate, now):
                (out / f"{MAIN}.json").write_text(json.dumps({"sha": MAIN, "status": status}), encoding="ascii")
                return judge.Outcome(status, reason, True)
            return ask
        for reason in ("judge error: OSError", "key 1 unreadable", "key 1 changed while it was opened", "key 2 missing",
                       "key 2 unreadable", "key 2 changed while it was opened", "path check: diff-tree has a duplicate path",
                       "path check: diff-tree modes do not fit the status", "path check: diff-tree mode is not a tree mode",
                       "path check: a: deleted path is still in the candidate tree",
                       "path check: a: diff mode differs from the candidate tree"):
            with self.subTest(reason):
                with mock.patch.object(facts, "judge_push", told("refused", reason)), self.assertRaises(facts.NoReceipt):
                    self.leave()
                self.assertFalse(receipt.exists())
                with mock.patch.object(facts, "judge_push", told("pass", reason)):
                    self.leave()  # a pass is a pass, whatever its text
                self.assertEqual(json.loads(receipt.read_text(encoding="ascii")), PASS)
        for reason in ("key 1 is stale: written before the commit", "key 2 is for another commit or main",
                       "path check: .env: never-list path", "path check: ls-tree has a duplicate path: never-list path",
                       "path check: ls-tree record malformed: never-list path", "needs Salih's manual key 1: a: manual-key path"):
            with self.subTest(reason), mock.patch.object(facts, "judge_push", told("refused", reason)):
                self.leave()  # the facts were there and a rule said no
                self.assertEqual(json.loads(receipt.read_text(encoding="ascii")), REFUSED)


if __name__ == "__main__":
    unittest.main()
