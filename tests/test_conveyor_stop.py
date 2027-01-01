"""CONVSTOP2: a pass that stops between a file and its record does the thing once: neither lost nor twice.

A stop is a KeyboardInterrupt out of one patched point (`write_atomic`, or the command runner for gh) and then
a new Conveyor over the same folder. Everything is fake or in a temp folder: no network, no real state.
"""
import contextlib
import json
import os
import stat
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import test_conveyor as tc  # noqa: E402
from tests import test_conveyor_rebasegate as rg  # noqa: E402

conveyor, SHA_A, SHA_B = tc.conveyor, tc.SHA_A, tc.SHA_B
RUN_URL = "https://github.com/x/y/actions/runs/10"


def only_own_tests(cls):
    """The helpers of the base class without its tests: those run in their own module."""
    for n in dir(cls):
        if n.startswith("test") and n not in vars(cls):
            setattr(cls, n, None)
    return cls


class Stops:
    """What the three classes share."""

    def again_from_start(self):
        self.tearDown()
        self.setUp()

    def restart(self):
        """The process ended: a new Conveyor over the same folder, clock and fakes."""
        old = self.c
        old.release_lock()
        self.c = tc.Conveyor(self.root, self.fake, now=lambda: self.t,
                             send=lambda text, **kw: self.pushes.append(text) or "sent", post=self.fake_post,
                             key=lambda: self.key, cmd=old.cmd, disk=self.fake_disk,
                             projects=self.root / "projects", mem=lambda: self.memory, idle=lambda: self.idle,
                             procs=self.procs, net=lambda: self.net, popen=self.fake_popen)
        self.c.codex.reader = lambda: tc.CODEX_CATALOGUE
        self.c.chain_pending = []
        self.assertTrue(self.c.acquire_lock())
        self.t += 60

    def stop_at_write(self, nth, after, first=""):
        """The process ends at write number `nth` (from 0) counted from the first write of a file named `first`,
        before or after that write. Returns the list of the names written since then."""
        real, seen = self.c.write_atomic, []

        def write(path, text):
            if seen or not first or Path(path).name == first:
                seen.append(Path(path).name)
                if len(seen) == nth + 1:
                    if after:
                        real(path, text)
                    raise KeyboardInterrupt
            return real(path, text)
        self.c.write_atomic = write
        return seen


@only_own_tests
class TestCIRerunStop(Stops, tc.TestCIHandoff):
    def dies_at(self, *head, after=False):
        """A pass that ends at the command `head`, before or after it ran; then a new process."""
        real = self.c.cmd

        def cmd(args, *a, **kw):
            if tuple(args[:len(head)]) == head:
                if after:
                    real(args, *a, **kw)
                raise KeyboardInterrupt
            return real(args, *a, **kw)
        self.c.cmd = cmd
        with self.assertRaises(KeyboardInterrupt):
            self.c.pass_once()
        self.c.cmd = real
        self.restart()

    def red(self, conclusion="failure", attempt=1):
        self.int_lane("INT1", SHA_A)
        self.pending("INT1", SHA_A)
        self.git.ci(SHA_A, conclusion, attempt=attempt)
        self.git.fail[("gh", "run", "rerun")] = (0, "")

    def claimed(self, conclusion="failure"):
        """INT1's rerun is claimed in autopilot.json and the process ended before gh was asked."""
        self.red(conclusion)
        self.dies_at("gh", "run", "rerun")
        self.assertIs(self.claim_row()["open"], True)
        self.assertEqual((self.reruns(), self.ev("ci_rerun")), ([], []))

    def claim_row(self, **change):
        """The ci_rerun record of SHA_A; `change`: fields to set first (None: taken out)."""
        p = self.base / "autopilot.json"
        ap = json.loads(p.read_text(encoding="utf-8"))
        rec = ap["ci_rerun"][SHA_A]
        for k, v in change.items():
            rec.pop(k, None)
            if v is not None:
                rec[k] = v
        if change:
            p.write_text(json.dumps(ap), encoding="utf-8")
        return rec

    def again(self, url=RUN_URL, attempt=1):
        self.c.ci_attempt = attempt
        return self.c.ci_rerun_again("INT1", SHA_A, url)

    def assert_blocked(self, reruns=0):
        self.assertEqual((len(self.reruns()), self.lanes()["INT1"]["status"]), (reruns, "BLOCKED"))

    def test_neg_one_failure_asks_for_one_rerun_over_a_restart(self):
        for conclusion, argv in (("failure", ["--failed"]), ("cancelled", [])):
            with self.subTest(conclusion):
                self.again_from_start()
                self.claimed(conclusion)
                self.c.pass_once()
                self.assertEqual(self.reruns(), [["gh", "run", "rerun", "10", *argv]])
                self.assertEqual(self.lanes()["INT1"]["status"], "CI_PENDING")
                self.assertEqual(len(self.ev("ci_rerun")), 1)
                self.assertNotIn("open", self.claim_row())
                self.restart()
                self.git.ci(SHA_A, "failure", attempt=2)
                self.c.pass_once()
                self.assert_blocked(reruns=1)

    def test_a_stop_at_every_write_around_the_rerun_asks_once(self):
        nth, ends = 0, 0
        while not ends:
            for after in (False, True):
                with self.subTest(nth=nth, after=after):
                    self.again_from_start()
                    self.red()
                    seen = self.stop_at_write(nth, after)
                    try:
                        self.c.pass_once()
                        ends += 1  # the pass has fewer writes: every one was played
                    except KeyboardInterrupt:
                        pass
                    self.restart()
                    if self.reruns():  # gh took it: GitHub shows the next attempt
                        self.git.ci(SHA_A, "failure", attempt=2)
                    self.c.pass_once()
                    self.assertEqual(len(self.reruns()), 1, seen)
                    self.git.ci(SHA_A, "failure", attempt=2)
                    for _ in range(2):
                        self.t += 60
                        self.c.pass_once()
                    self.assert_blocked(reruns=1)
            nth += 1
        self.assertGreaterEqual(nth, 2)  # the claim and "accepted" at least

    def test_neg_a_stop_after_gh_took_it_asks_no_second_time(self):
        self.red()
        self.dies_at("gh", "run", "rerun", after=True)
        self.assertEqual((len(self.reruns()), self.claim_row()["open"]), (1, True))
        self.git.ci(SHA_A, "failure", attempt=2)  # the attempt that grew is the rerun's result
        self.c.pass_once()
        self.assert_blocked(reruns=1)

    def test_neg_second_stop_at_the_rerun_asks_no_third_time(self):
        self.claimed()
        self.dies_at("gh", "run", "rerun")
        self.assertIs(self.claim_row()["again"], True)  # on disk before gh is asked
        self.c.pass_once()
        self.assert_blocked()

    def test_neg_rerun_that_was_answered_or_is_not_ours_is_not_asked_again(self):
        for change in ({"attempt": 2}, {"attempt": None}, {"attempt": True}, {"attempt": "1"}, {"lane": "INT2"},
                       {"open": None}, {"open": 1}, {"rc": 1}, {"rc": "TimeoutError"}, {"again": False}):
            with self.subTest(change):
                self.again_from_start()
                self.claimed()
                self.claim_row(**change)
                self.c.pass_once()
                self.assert_blocked()

    def test_neg_rerun_gh_refused_or_that_raised_is_not_asked_again(self):
        for how, rc in (("rc", 1), ("raise", "TimeoutError")):
            with self.subTest(how):
                self.again_from_start()
                self.claimed()
                if how == "rc":
                    self.git.fail[("gh", "run", "rerun")] = (1, "boom")
                else:
                    self.git.raise_on = ("gh", "run", "rerun")
                self.c.pass_once()
                self.assertEqual(self.claim_row()["rc"], rc)
                self.claim_row(again=None)
                self.restart()
                self.assertIs(self.again(), False)  # "rc" alone holds it

    def test_neg_claim_of_another_run_gives_no_rerun(self):
        for name, run, now in (("other run", RUN_URL, RUN_URL[:-2] + "777"), ("longer id", RUN_URL, RUN_URL + "7"),
                               ("old claim", None, RUN_URL), ("no url", RUN_URL, ""), ("both none", None, None)):
            with self.subTest(name):
                self.again_from_start()
                self.claimed()
                self.claim_row(run=run)
                self.assertIs(self.again(now), False)
                self.assertNotIn("again", self.claim_row())  # nothing is used up
        self.claim_row(run=RUN_URL)
        for attempt in (True, 1.0, None, 2):  # gh's own number is checked as the record's
            self.assertIs(self.again(attempt=attempt), False, attempt)
        self.assertIs(self.again(), True)

    def test_neg_second_caller_or_lost_write_gets_no_rerun(self):
        def no_claim():
            p = self.base / "autopilot.json"
            ap = json.loads(p.read_text(encoding="utf-8"))
            ap["ci_rerun"] = {}
            p.write_text(json.dumps(ap), encoding="utf-8")

        def first():
            self.c.ci_attempt = 1
            return self.c.ci_rerun_claim("INT1", SHA_A, url=RUN_URL)

        def broken(path, text):
            raise OSError("disk full")
        for name, ask, free in (("claim", first, no_claim), ("again", self.again, lambda: self.claim_row(again=None))):
            with self.subTest(name):
                self.again_from_start()
                self.claimed()
                free()
                real, won = self.c.write_atomic, []

                def second(path, text):  # another caller between the check and the act
                    self.c.write_atomic = real
                    won.append(ask())
                    return real(path, text)

                def late(path, text):  # the store raises after it wrote
                    real(path, text)
                    raise OSError("late")
                for write in (lambda path, text: False, broken):
                    self.c.write_atomic = write
                    self.assertIs(ask(), False)
                self.c.write_atomic = late
                self.assertIs(ask(), False)
                self.c.write_atomic = real
                self.assertIs(ask(), False)  # nobody knows what was saved: the claim is kept
                free()
                self.c.write_atomic = second
                won.append(ask())
                self.assertEqual(won, [False, True])
                self.assertIs(ask(), False)
                free()
                with mock.patch.object(conveyor, "file_lock", side_effect=OSError("held")):
                    self.assertIs(ask(), False)
                self.assertIs(ask(), True)

    def test_neg_the_process_that_claimed_never_asks_again(self):
        self.red()
        self.c.ci_attempt, real = 1, self.c.write_atomic

        def late(path, text):
            real(path, text)
            raise OSError("late")
        self.c.write_atomic = late
        self.assertIs(self.c.ci_rerun_claim("INT1", SHA_A, url=RUN_URL), False)
        self.c.write_atomic = real
        self.assertIs(self.claim_row()["open"], True)
        self.assertIs(self.again(), False)  # a save that failed is no stopped pass
        self.restart()
        self.assertIs(self.again(), True)

    def test_neg_malformed_claim_is_no_claim_to_repeat(self):
        self.claimed()
        p = self.base / "autopilot.json"
        good = p.read_text(encoding="utf-8")
        for rows in (None, [], {SHA_A: None}, {SHA_A: "open"}, {SHA_A: [1]}, {}):
            p.write_text(json.dumps({**json.loads(good), "ci_rerun": rows}), encoding="utf-8")
            self.assertIs(self.again(), False, rows)
            self.c.ci_rerun_refused(SHA_A, 1)  # never raises
        p.write_text("{", encoding="utf-8")
        p.with_name("autopilot.json.bak").unlink(missing_ok=True)
        self.assertIs(self.again(), False)
        self.c.ci_rerun_refused(SHA_A, 1)
        self.assertEqual(p.read_text(encoding="utf-8"), "{")


@only_own_tests
class TestIntRerunStop(Stops, tc.TestChain):
    R1 = "INT-SRC-R1"

    def rerun_state(self):
        """The state as it was before INT-SRC-R1 was asked for, but its prompt is there."""
        self.stale_green()
        ap = self.state()
        new = next(s for s in ap["chain_slices"] if s["id"] == self.R1)
        ap["chain_slices"] = [s for s in ap["chain_slices"] if s["id"] != self.R1]
        (self.base / "autopilot.json").write_text(json.dumps(ap), encoding="utf-8")  # load_backlog reads it too
        self.c.chain_pending = []
        return ap, {"ci": {"sha": SHA_B, "cand": True}}, new

    def test_a_stop_at_every_write_of_the_rerun_gives_one_row(self):
        nth, recorded = 0, False
        while not recorded:
            for after in (False, True):
                with self.subTest(nth=nth, after=after):
                    self.again_from_start()
                    real_cand = self.cand

                    def cand():
                        real_cand()
                        self.seen = self.stop_at_write(nth, after, first=f"{self.R1}.md")
                    self.cand = cand
                    with self.assertRaises(KeyboardInterrupt):
                        self.stale_green()
                    self.cand = real_cand
                    self.assertEqual(self.ids().count(self.R1), int(after and self.seen[-1] == "autopilot.json"))
                    self.restart()
                    for _ in range(2):
                        self.c.pass_once()
                        self.t += 60
                    self.assertEqual(self.ids().count(self.R1), 1)
                    self.assertNotIn("INT-SRC-R2", self.ids())
                    self.assertLessEqual(len(self.reruns()), 1)
                    self.assertEqual(sorted(x.name for x in self.prompt(self.R1).parent.glob("*.old")), [])
                    recorded = self.seen[-1] == "autopilot.json"
            nth += 1

    def test_a_prompt_without_its_row_is_queued_once(self):
        ap, ln, new = self.rerun_state()
        text = self.prompt(self.R1).read_text(encoding="utf-8")
        self.prompt(self.R1).write_text("half a prom", encoding="utf-8")
        self.assertTrue(self.c.chain_int_rerun("INT-SRC", ln, ap, {"INT-SRC": {}}))
        self.assertEqual(self.prompt(self.R1).read_text(encoding="utf-8"), text)
        self.assertEqual((self.base / "prompts" / f"{self.R1}.md.old").read_text(encoding="utf-8"), "half a prom")
        self.assertEqual([s for s in ap["chain_slices"] if s["id"] == self.R1], [new])
        self.assertEqual((ln.get("rerun"), "auto_refused" in ln), (self.R1, False))
        self.assertEqual([p["id"] for p in self.c.chain_pending], [self.R1])

    def test_neg_a_prompt_somebody_knows_is_refused(self):
        ap, _, new = self.rerun_state()
        path, f = self.prompt(self.R1), self.base / "backlog.json"
        path.write_text("another prompt\n", encoding="utf-8")
        rows = json.loads(f.read_text(encoding="utf-8"))
        bad = {**rows, "slices": [*rows["slices"], {"id": "X", "files": "not a list"}]}
        for who, lanes, blob in (("lane", {"int-src-r1": {}}, rows), ("no lanes given", None, rows),
                                 ("backlog", {}, {**rows, "slices": [*rows["slices"], new]}), ("bad backlog", {}, bad)):
            with self.subTest(who):
                f.write_text(json.dumps(blob), encoding="utf-8")
                got, ln = json.loads(json.dumps(ap)), {"ci": {"sha": SHA_B, "cand": True}}
                self.assertTrue(self.c.chain_int_rerun("INT-SRC", ln, got, lanes))
                self.assertIn(f"{self.R1}.md already exists", ln["auto_refused"])
                self.assertEqual((got, path.read_text(encoding="utf-8")), (ap, "another prompt\n"))

    def test_neg_a_prompt_that_is_not_written_records_nothing(self):
        ap, ln, _ = self.rerun_state()
        before = json.dumps(ap)
        self.c.write_atomic = lambda path, text: False
        with self.assertRaisesRegex(OSError, "not written"):
            self.c.chain_int_rerun("INT-SRC", ln, ap, {})
        self.assertEqual((json.dumps(ap), "rerun" in ln, self.c.chain_pending), (before, False, []))

    def test_neg_a_prompt_that_cannot_be_kept_is_refused(self):
        ap, ln, _ = self.rerun_state()
        before, p = json.dumps(ap), self.prompt(self.R1)
        p.write_text("by hand\n", encoding="utf-8")
        p.with_name(p.name + ".old").mkdir()
        self.assertTrue(self.c.chain_int_rerun("INT-SRC", ln, ap, {}))
        self.assertIn("cannot be kept", ln["auto_refused"])
        self.assertEqual((json.dumps(ap), p.read_text(encoding="utf-8")), (before, "by hand\n"))


@only_own_tests
class TestPromptRowStop(Stops, rg.TestRebaseGate):
    def go(self, src="A", lanes=None):
        """One pass over the stale ready member `src`; its own save is lost each time (a new state)."""
        return self.train({"train_ready": [self.mem(src, "1" * 40, ["scripts/a.py"], 1)]}, lanes)

    def stale(self, *more, src="A"):
        self.backlog(self.source(src, ["scripts/a.py"]), *more)
        self.touched = {"scripts/a.py"}
        return self.base / "prompts" / f"{src}RB.md"

    def olds(self, p):
        return sorted(x.name for x in p.parent.glob("*.old"))

    def test_a_lost_row_comes_back_once(self):
        nth, ends = 0, 0
        while not ends:
            for after in (False, True):
                with self.subTest(nth=nth, after=after):
                    self.again_from_start()
                    p = self.stale()
                    seen = self.stop_at_write(nth, after, first="ARB.md")
                    try:
                        self.go()
                        ends += 1  # no more writes: every one was played
                    except KeyboardInterrupt:
                        self.assertEqual((p.exists(), self.backlog_ids()),
                                         (nth > 0 or after, ["A", "ARB"] if seen[:nth + after][1:] else ["A"]))
                    self.restart()
                    for _ in range(2):  # the second: that pass's own save is lost too
                        ap = self.go()
                        self.assertEqual((self.backlog_ids(), ap["rebase"]["A"]["id"]), (["A", "ARB"], "ARB"))
                    self.assertIsNone(conveyor.check_header(self.text("ARB"))[1])
                    self.assertEqual(self.olds(p), [])
                    self.assertLessEqual(len(self.kinds("rebase_queued")), 1)
                    self.assertEqual(self.kinds("rebase_refused"), [])
            nth += 1
        self.assertGreaterEqual(nth, 3)  # the prompt and backlog.json were both stopped at

    def test_neg_a_prompt_without_its_row_gets_no_second_replay(self):
        for there, calls in ((False, 1), (True, 0)):
            with self.subTest(there=there):
                self.again_from_start()
                p, asked = self.stale(), []
                if there:
                    p.write_text("from a stopped pass\n", encoding="utf-8")
                self.c.rebase_auto = lambda *a, asked=asked: asked.append(a)
                self.go()
                self.assertEqual((len(asked), self.backlog_ids()), (calls, ["A", "ARB"]))

    def test_neg_a_prompt_with_its_row_gets_no_second_row(self):
        for where in ("backlog", "left out", "own slice", "lanes"):
            for src, other in (("A", "ARB"), ("A", "arb"), ("a", "ARB")):
                with self.subTest(where, src=src, other=other):
                    self.again_from_start()
                    more = {"backlog": [self.source(other, ["scripts/a.py"])],
                            "left out": [{"id": other, "files": "not a list"}]}.get(where, [])
                    self.stale(*more, src=src)
                    if where == "own slice":  # the autopilot's, not in backlog.json
                        own = {"slices": [self.source(other, ["scripts/a.py"])]}
                        self.c.auto_state = lambda own=own: own
                    p, ids = self.base / "prompts" / f"{other}.md", self.backlog_ids()
                    p.write_text("its own\n", encoding="utf-8")
                    ap = self.go(src, {other: {"finished": 1}} if where == "lanes" else None)
                    self.assertEqual((p.read_text(encoding="utf-8"), self.olds(p), self.backlog_ids()), ("its own\n", [], ids))
                    self.assertEqual((self.kinds("rebase_queued"), [r["id"] for r in ap["rebase"].values()]), ([], [f"{src}RB"]))

    def test_neg_a_changed_prompt_text_is_kept_beside_it(self):
        p = self.stale()
        old, older = p.with_name("ARB.md.old"), p.with_name("ARB.md.old.old")
        p.write_bytes(b"by hand\r\n\xff")
        old.write_text("an earlier one\n", encoding="utf-8")
        ap = self.go()
        self.assert_queued(ap, "A", "ARB")
        self.assertIn("1" * 40, self.text("ARB"))
        self.assertEqual([x.read_bytes() for x in (old, older)], [b"an earlier one" + os.linesep.encode(), b"by hand\r\n\xff"])
        self.assertTrue(self.c.write_prompt(p, self.text("ARB")))  # the same text again keeps nothing more
        self.assertEqual(self.olds(p), ["ARB.md.old", "ARB.md.old.old"])
        p.write_bytes(b"by hand\r\n\xff")
        self.assertTrue(self.c.write_prompt(p, "new"))  # kept already: no second copy
        self.assertEqual(self.olds(p), ["ARB.md.old", "ARB.md.old.old"])

    @contextlib.contextmanager
    def link_at(self, path, target):
        """A real link where the OS allows one; else lstat reports one (same branch)."""
        try:
            os.symlink(target, path)
            yield
            self.assertTrue(path.is_symlink())
            return
        except OSError:
            pass
        real = os.lstat

        def lstat(p, *a, **kw):
            return types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0) if Path(p) == path else real(p, *a, **kw)
        with mock.patch.object(conveyor.os, "lstat", lstat):
            yield
        self.assertFalse(path.exists())

    def test_neg_a_link_at_the_backup_name_is_refused(self):
        for there in (True, False):  # a link to a file, and one that hangs
            with self.subTest(target_exists=there):
                self.again_from_start()
                p, target = self.stale(), self.root / "elsewhere.txt"
                p.write_text("by hand\n", encoding="utf-8")
                if there:
                    target.write_text("by hand\n", encoding="utf-8")
                with self.link_at(p.with_name("ARB.md.old"), target):
                    self.assertIsNone(self.c.write_prompt(p, "new"))
                    ap = self.go()
                self.assertEqual((p.read_text(encoding="utf-8"), target.exists()), ("by hand\n", there))
                self.assertEqual((self.backlog_ids(), ap["rebase"]), (["A"], {}))
                self.assertEqual([e["why"] for e in self.kinds("rebase_refused")], ["write failed"])

    def test_neg_a_link_at_the_prompt_itself_is_refused(self):
        p, target = self.stale(), self.root / "elsewhere.txt"
        target.write_text("theirs\n", encoding="utf-8")
        with self.link_at(p, target):
            self.assertIsNone(self.c.write_prompt(p, "new"))
        self.assertEqual((target.read_text(encoding="utf-8"), self.olds(p)), ("theirs\n", []))

    def test_neg_a_backup_made_by_another_between_look_and_act_is_not_written_over(self):
        p, real = self.stale(), conveyor.prompt_bytes
        old = p.with_name("ARB.md.old")
        p.write_bytes(b"by hand")

        def look(path):
            got = real(path)
            if path == old and got is None:
                old.write_bytes(b"theirs")
            return got
        with mock.patch.object(conveyor, "prompt_bytes", look):
            self.assertIs(self.c.write_prompt(p, "new"), False)
        self.assertEqual((p.read_bytes(), old.read_bytes()), (b"by hand", b"theirs"))
        self.assertIs(self.c.write_prompt(p, "new"), True)  # the next pass takes the next name
        self.assertEqual(old.with_name("ARB.md.old.old").read_bytes(), b"by hand")

    def test_neg_a_prompt_that_cannot_be_kept_is_not_written_over(self):
        p = self.stale()
        many = [p.with_name("ARB.md" + ".old" * n) for n in range(1, conveyor.PROMPT_OLD_N + 1)]
        for how in ("folder", "too big", "too many"):
            with self.subTest(how):
                text = b"x" * (conveyor.REBASE_READ_MAX + 1) if how == "too big" else b"by hand"
                p.write_bytes(text)
                if how == "folder":
                    many[0].mkdir()
                if how == "too many":
                    for n, x in enumerate(many):
                        x.write_bytes(b"%d" % n)
                self.assertIsNone(self.c.write_prompt(p, "new"))
                self.assertEqual(p.read_bytes() == text, True)
                if how == "folder":
                    many[0].rmdir()
        self.assertEqual(len(self.olds(p)), conveyor.PROMPT_OLD_N)

    def test_neg_a_failed_write_is_paged_and_tried_again(self):
        for name in ("backlog.json", "ARB.md"):
            with self.subTest(name):
                self.again_from_start()
                self.stale()
                real = self.c.write_atomic
                self.c.write_atomic = lambda p, t, name=name, real=real: Path(p).name != name and real(p, t)
                ap = self.go()
                self.assertEqual((self.backlog_ids(), ap["rebase"]), (["A"], {}))
                self.assertEqual([e["why"] for e in self.kinds("rebase_refused")], ["write failed"])
                self.c.write_atomic = real
                self.go()
                self.assertEqual(self.backlog_ids(), ["A", "ARB"])


if __name__ == "__main__":
    unittest.main()
