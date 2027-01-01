"""REALSEAM2: the conveyor runs scripts/real_tools.py by itself (Conveyor.real_tick in scripts/conveyor.py).

Fakes only: a fake spawn (no real child), a fixed clock, the temp root of tests.test_conveyor.Base and a temp folder
of the test's own for the trial folders; no real claude or codex, no network, no data/."""
import contextlib
import io
import itertools
import json
import os
import runpy
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests import test_real_tools as real
from tests.test_conveyor import Base, conveyor

NOON = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc).timestamp()  # 12:00 in Istanbul
NIGHT = datetime(2026, 12, 31, 1, 0, tzinfo=timezone.utc).timestamp()  # 04:00 in Istanbul
NIGHT_OPENS = NIGHT - 1800  # 03:30
SHA, OTHER = "a" * 40, "b" * 40
SEAMS = ("clarify_questions", "clarify_answers", "plan", "writer", "check", "review")
FRESH = "".join(f"fresh  {name}\n       recorded answer: good\n" for name in SEAMS)
STALE = FRESH.replace("fresh  plan", "stale  plan: prompt or command changed")
TAG = "0123abcd"
STATUS = ("status", "--porcelain", "-uall", "--", *conveyor.REAL_FILES)
EMPTY = {"asked": 0, "starts": [], "night": "", "shas": [], "told": {}, "run": None}


def prints(main=None, **changed):
    """The answer of both checkouts; main: what main's side says instead (None for a seam: no row)."""
    sides = ("main", {**dict.fromkeys(SEAMS, "c" * 64), **(main or {})}), \
        ("candidate", {**dict.fromkeys(SEAMS, "c" * 64), **changed})
    return "".join(f"{side} {name} {value}\n" for side, rows in sides for name, value in rows.items() if value)


class Child:
    def __init__(self, rc=None):
        self.rc, self.kills = rc, 0

    def poll(self):
        return self.rc

    def kill(self):
        self.kills += 1
        self.rc = -9


class RealHook(Base):
    def setUp(self):
        super().setUp()
        self.t = NOON
        self.base.mkdir(parents=True, exist_ok=True)
        (self.root / "scripts").mkdir(exist_ok=True)
        (self.root / "scripts" / "real_tools.py").write_text("", encoding="utf-8")
        self.trials = self.root / "temp"
        self.trials.mkdir()
        gone = mock.patch.object(conveyor.tempfile, "gettempdir", lambda: str(self.trials))
        gone.start()
        self.addCleanup(gone.stop)
        self.spawns, self.raises, self.logless = [], None, False
        self.ready(self.c)

    def ready(self, c):
        c.popen, c.free_gb, c.real_tools, c.minute, c.max_lanes = self.spawn, 100.0, True, True, 4
        c.pace = {"state": "on_pace"}
        return c

    def restarted(self):
        """A second conveyor process on the same files: it has no handle of a child."""
        return self.ready(conveyor.Conveyor(self.root, self.fake, now=lambda: self.t, cmd=self.git,
                                            disk=self.fake_disk, projects=self.root / "projects",
                                            mem=lambda: self.memory, idle=lambda: self.idle, procs=self.procs,
                                            net=lambda: self.net, popen=self.spawn, key=lambda: "",
                                            send=lambda text, **kw: "sent", post=self.fake_post))

    def anew(self):
        """No record, no events, no logs, a new conveyor process."""
        for path in (self.base / "real_tools.json", self.base / "events.jsonl", *self.base.glob("real-tools/*"),
                     self.root / "build" / "real_tools" / "last.json"):
            path.unlink(missing_ok=True)
        for path in self.trials.iterdir():
            path.rmdir()
        self.spawns.clear()
        self.raises, self.logless = None, False
        self.t, self.c = NOON, self.restarted()

    def spawn(self, args, **kw):
        if self.raises:
            raise self.raises
        if not self.logless:  # the first thing the real wrapper does
            Path(args[4]).with_suffix("").write_bytes(b"")
        self.spawns.append((args, kw, Child()))
        return self.spawns[-1][2]

    def kinds(self):
        """What was started, in order."""
        return ["status" if a[-1] == "--status" else "prints" if a[6] == "-I" else
                "main" if kw["cwd"] == str(self.root) else "candidate" for a, kw, _ in self.spawns]

    def end(self, text="", code=0, rows=None, folder=None, rc=True):
        """The newest child ends: its log, its .rc (rc=False: none) and the rows of its run."""
        args, _, child = self.spawns[-1]
        done = Path(args[4])
        done.with_suffix("").write_bytes(text.encode("utf-8"))
        if rc:
            done.write_text(str(code), encoding="utf-8")
        if rows is not None:
            self.record(rows, folder)
        child.rc = code

    def record(self, rows, folder=None, when=None):
        path = (folder or self.root) / "build" / "real_tools" / "last.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        whole = {name: {"time": self.t if when is None else when, "version": "1", "hash": "c" * 64, "result": word,
                        "seconds": 1.0, "answer": "SECRET ANSWER", "cut": False} if type(word) is str else word
                 for name, word in rows.items()}
        path.write_text(json.dumps({"version": 1, "time": "x", "claude": "1", "codex": "1", "seams": whole}),
                        encoding="utf-8")

    def tick(self, after=60, c=None):
        self.t += after
        (c or self.c).real_tick()

    def ask(self, text=STALE, code=1):
        """--status starts and is answered; the pass after that is the caller's."""
        self.tick()
        self.assertEqual(self.kinds()[-1], "status")
        self.end(text, code)

    def run_main(self, rows=None, code=0):
        """A stale status, its --run, and the end of it."""
        self.ask()
        self.tick()
        self.assertEqual(self.kinds()[-1], "main")
        self.end("", code, rows or dict.fromkeys(SEAMS, "ok"))
        self.tick()

    def train(self, name="INT-TRAIN7", sha=SHA, **ci):
        """A train lane with a green CI and its folder, whose git says what its record says."""
        folder = self.root / ".claude" / "worktrees" / name
        folder.mkdir(parents=True, exist_ok=True)
        lanes = json.loads(self.c.state_file.read_text(encoding="utf-8")) if self.c.state_file.exists() else {}
        lanes[name] = {"finished": True, "ci": {"since": self.t, "sha": sha, "branch": "ci/x", "cand": True,
                                                "state": "success", "url": "", "conclusion": "success", **ci}}
        self.c.state_file.write_text(json.dumps(lanes), encoding="utf-8")
        self.git.fail[("git", "-C", str(folder), "rev-parse", "HEAD")] = (0, f"{sha}\n")
        self.git.fail[("git", "-C", str(folder), *STATUS)] = (0, "")
        return folder

    def events(self, kind=None):
        path = self.base / "events.jsonl"
        rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return [{k: v for k, v in r.items() if k not in ("ts", "event")} for r in rows
                if r["event"] in ((kind,) if kind else ("real_tools", "real_tools_failed"))]

    def state(self):
        return json.loads((self.base / "real_tools.json").read_text(encoding="utf-8"))

    def save(self, **changed):
        (self.base / "real_tools.json").write_text(json.dumps({**EMPTY, **changed}), encoding="utf-8")


class RealToolsNegativeTests(RealHook):
    def held(self, why):
        """Nothing at all starts: not the question, not the run of the night, not a run that is due."""
        with self.subTest(why=why):
            count = len(self.spawns)
            for t in (NOON, NIGHT):
                self.t = t
                self.tick()
            self.t = NOON
            self.assertEqual(len(self.spawns), count)
            self.assertFalse((self.base / "real_tools.json").exists())

    def test_neg_no_run_while_paused(self):
        pause, chain = self.base / "PAUSE", self.root / "build" / "orch" / "chain_off"
        chain.parent.mkdir(parents=True, exist_ok=True)
        for path in (pause, chain):
            path.write_text("", encoding="utf-8")
            self.held(path.name)
            path.unlink()
        self.ask()  # and between the question and its run: the run that is due does not start either
        pause.write_text("", encoding="utf-8")
        self.tick()
        self.assertEqual(self.kinds(), ["status"])
        self.assertIsNone(self.state()["run"])
        self.assertEqual(self.state()["starts"], [])

    def test_neg_no_run_above_the_quota_line(self):
        def paced(on):
            ramp = {"ramp_starts": 0 if on else 9, "ramp_window_min": 60, "ramp_margin_pct": 5}
            self.c.pace_raw = ("paced", 10.0, 50.0, ramp)

        def above(on):
            ramp = {"ramp_starts": 9, "ramp_window_min": 60, "ramp_margin_pct": 0}
            self.c.pace_raw = ("paced", 50.0, 50.0, ramp) if on else None

        def usage(on):
            self.c.other_hold = (lambda: "usage") if on else (lambda: None)
        for why, put in (("ramp", paced), ("projection", above), ("usage hold", usage),
                         ("no lane allowed", lambda on: setattr(self.c, "max_lanes", 0 if on else 4)),
                         ("pace not known", lambda on: setattr(self.c, "pace", None if on else {"state": "x"})),
                         ("breaker", lambda on: setattr(self.c, "breaker", "x" if on else None)),
                         ("lease", lambda on: setattr(self.c, "lease_hold", "x" if on else None)),
                         ("n6 lease", lambda on: setattr(self.c, "pager_flag",
                                                         lambda key, *a: on and key == "n6_lease_held"))):
            put(True)
            self.held(why)
            put(False)
        self.ask()
        above(True)
        self.tick()
        self.assertEqual(self.kinds(), ["status"])

    def test_neg_no_run_while_the_lanes_are_not_known(self):
        self.c.state_file.write_text("{", encoding="utf-8")
        self.held("lanes.json torn")

    def test_neg_never_two_at_once_and_at_most_four_a_day(self):
        self.t = NIGHT
        self.tick()
        self.assertEqual(self.kinds(), ["main"])
        other = self.restarted()
        for c in (self.c, other, self.c):  # the same conveyor and a second one: the claim holds both
            self.tick(c=c)
        self.assertEqual(self.kinds(), ["main"])
        self.end("", 0, dict.fromkeys(SEAMS, "ok"))
        self.tick()
        for _ in range(3):
            self.t += conveyor.REAL_ASK_S
            self.run_main()
        self.assertEqual(self.kinds().count("main"), 4)
        for _ in range(20):  # ten hours of passes: not even the question
            self.tick(conveyor.REAL_ASK_S)
        self.assertEqual(self.kinds().count("main"), 4)
        self.assertEqual(len(self.state()["starts"]), 4)
        self.t = NIGHT + conveyor.REAL_DAY_S + 120  # the first one is a day old
        self.tick()
        self.assertEqual(self.kinds().count("main"), 5)

    def test_neg_the_claim_itself_refuses_the_fifth_a_second_one_and_a_used_night(self):
        run = {"kind": "main", "at": self.t, "sha": "", "lane": "", "tag": TAG, "night": ""}
        for changed, night in (({"starts": [[self.t - 9, "main"]] * 4}, ""), ({"run": run}, ""),
                               ({"night": "2026-12-31"}, "2026-12-31")):
            with self.subTest(changed=changed):
                self.save(**changed)
                self.c.real_start("main", night=night)
                self.assertEqual(self.spawns, [])
                self.assertEqual(self.state(), {**EMPTY, **changed})
        self.train()
        self.save(shas=[SHA])
        self.c.real_start("candidate", SHA, "INT-TRAIN7")
        self.assertEqual(self.spawns, [])

    def test_neg_a_second_caller_between_the_look_and_the_start_gets_nothing(self):
        other, want = self.restarted(), self.c.real_want
        self.t = NIGHT

        def late(st, lanes):
            answer = want(st, lanes)
            other.real_tick()  # the other one looks, claims and starts here
            return answer
        self.c.real_want = late
        self.tick()
        self.assertEqual(self.kinds(), ["main"])
        self.assertEqual(len(self.state()["starts"]), 1)

    def test_neg_a_second_caller_while_the_record_is_being_written_gets_nothing(self):
        self.t = NIGHT
        other, write, seen = self.restarted(), self.c.write_atomic, []

        def slow(path, text):  # the real OS lock is held here: a second process cannot get in
            with mock.patch.object(conveyor.time, "sleep", lambda s: None):
                seen.append(other.real_write(lambda st: None))
            write(path, text)
        self.c.write_atomic = slow
        self.tick()
        self.assertEqual((seen[0], self.kinds()), (False, ["main"]))

    def test_neg_a_hanging_run_is_ended_by_its_own_handle_only(self):
        self.t = NIGHT
        bystander, killed = Child(), []
        self.c.kill_tree = lambda *a, **k: killed.append(a)
        self.tick()
        child, start = self.spawns[0][2], self.t
        with mock.patch.object(conveyor.os, "kill", lambda *a: killed.append(a)), \
                mock.patch.object(conveyor.subprocess, "run", lambda *a, **k: killed.append(a)):
            self.t = start + conveyor.REAL_LIMIT_S - 1
            self.c.real_tick()
            self.assertEqual(child.kills, 0)
            self.t = start + conveyor.REAL_LIMIT_S
            self.c.real_tick()
            self.assertEqual((child.kills, self.state()["run"]["kind"]), (1, "main"))
            self.tick()
        self.assertEqual((child.kills, bystander.kills, killed), (1, 0, []))
        self.assertEqual(self.state()["run"]["kind"], "status")  # the slot is free again
        self.assertEqual(self.events("real_tools"), [
            {"state": "result", "on": "main", "lane": "", "sha": "", "ended": "timeout", "seams": {}}])
        self.assertEqual(self.events("real_tools_failed"), [
            {"seam": "run", "word": "timeout", "on": "main", "sha": ""}])

    def test_neg_a_child_that_cannot_be_ended_keeps_the_slot(self):
        self.t = NIGHT
        self.tick()
        child = self.spawns[0][2]
        child.kill = mock.Mock(side_effect=PermissionError("no"))
        for _ in range(3):
            self.tick(conveyor.REAL_LIMIT_S)
        self.assertEqual((child.kill.call_count, self.kinds()), (3, ["main"]))
        self.assertEqual(self.state()["run"]["kind"], "main")
        self.assertEqual(self.events(), [])

    def test_neg_a_restarted_conveyor_ends_nothing_and_waits_the_limit_out(self):
        self.t = NIGHT
        self.tick()
        child, start, again = self.spawns[0][2], self.t, self.restarted()
        self.t = start + conveyor.REAL_GONE_S
        again.real_tick()
        self.assertEqual(self.state()["run"]["kind"], "main")
        self.tick(1, again)
        self.assertEqual(self.state()["run"]["kind"], "status")
        self.assertEqual((child.kills, self.events("real_tools")[0]["ended"]), (0, "timeout"))

    def test_neg_a_clock_that_jumped_does_not_free_the_slot_of_a_child_that_still_runs(self):
        self.t = NIGHT
        self.tick()
        log, again = Path(self.spawns[0][0][4]).with_suffix(""), self.restarted()
        with open(log, "ab"):  # what the wrapper of a living child holds
            self.tick(conveyor.REAL_GONE_S + 9, again)
            self.assertEqual((self.kinds(), self.state()["run"]["kind"]), (["main"], "main"))
        self.tick(1, again)
        self.assertEqual(self.events("real_tools")[0]["ended"], "timeout")

    def test_neg_a_pause_between_the_look_and_the_start_starts_nothing(self):
        real = self.c.real_want
        for name, folder in (("PAUSE", self.base), ("chain_off", self.root / "build" / "orch")):
            with self.subTest(name=name):
                folder.mkdir(parents=True, exist_ok=True)

                def late(st, lanes, folder=folder, name=name):
                    (folder / name).write_text("", encoding="utf-8")
                    return real(st, lanes)
                with mock.patch.object(self.c, "real_want", late):
                    self.tick()
                self.assertEqual((self.spawns, list(self.trials.iterdir()), self.events()), ([], [], []))
                (folder / name).unlink()
        self.tick()
        self.assertEqual(self.kinds(), ["status"])

    def test_a_restarted_conveyor_reads_the_end_of_the_run_it_did_not_start(self):
        self.t = NIGHT
        self.tick()
        self.end("", 0, dict.fromkeys(SEAMS, "ok"))
        self.tick(c=self.restarted())
        self.assertEqual(self.events("real_tools")[0]["ended"], "ok")

    def test_neg_only_the_production_loop_has_the_switch_and_without_the_script_nothing_starts(self):
        self.assertIs(conveyor.Conveyor(self.root, self.fake).real_tools, False)
        for switch in (False, None, 1, "on"):
            self.c.real_tools = switch
            self.held(repr(switch))
        self.c.real_tools = True
        (self.root / "scripts" / "real_tools.py").unlink()
        self.held("no script")

    def test_neg_a_short_pass_starts_nothing_and_an_old_child_still_alive_neither(self):
        self.c.minute = False
        self.held("short pass")
        self.c.minute, self.c.real_proc = True, Child()
        self.held("a child without a claim")

    def test_the_wrapper_ends_by_itself_after_the_limit(self):
        self.assertEqual(conveyor.REAL_LIMIT_S, 900)
        self.assertIn("subprocess.call(sys.argv[2:], timeout=900, stdin=", conveyor.REAL_RUN_PY)
        self.assertNotIn("timeout", conveyor.REBASE_RUN_PY)
        compile(conveyor.REAL_RUN_PY, "wrapper", "exec")


class RealToolsTests(RealHook):
    def test_a_stale_seam_starts_one_run(self):
        self.ask()
        args, kw, _ = self.spawns[0]
        self.assertEqual(args[1:4], ["-I", "-c", conveyor.REAL_RUN_PY])
        self.assertEqual(args[6:], [str(self.root / "scripts" / "real_tools.py"), "--status"])
        self.tick()  # the pass that reads the answer starts the run
        self.assertEqual(self.kinds(), ["status", "main"])
        args, kw, _ = self.spawns[1]
        trial = Path(args[9])
        self.assertEqual(args[6:9], [str(self.root / "scripts" / "real_tools.py"), "--run", "--root"])
        self.assertEqual((trial.parent, trial.is_dir(), kw["cwd"]), (self.trials, True, str(self.root)))
        (trial / "left").write_text("x", encoding="utf-8")
        os.chmod(trial / "left", stat.S_IREAD)
        self.end("SECRET ANSWER", 1, {**dict.fromkeys(SEAMS, "ok"), "writer": "writer_failed"})
        self.tick()
        self.assertEqual(self.events("real_tools"), [
            {"state": "result", "on": "main", "lane": "", "sha": "", "ended": "failed",
             "seams": {**dict.fromkeys(SEAMS, "ok"), "writer": "writer_failed"}}])
        self.assertNotIn("SECRET", (self.base / "events.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((list(self.trials.iterdir()), list((self.base / "real-tools").iterdir())), ([], []))
        self.assertEqual(self.kinds(), ["status", "main"])

    def test_nothing_stale_starts_nothing_and_the_question_comes_every_30_minutes(self):
        self.ask(FRESH, 0)
        asked = self.state()["asked"]
        self.tick()
        self.t = asked + conveyor.REAL_ASK_S - 1
        self.c.real_tick()
        self.assertEqual(self.kinds(), ["status"])
        self.t = asked + conveyor.REAL_ASK_S
        self.c.real_tick()
        self.assertEqual(self.kinds(), ["status", "status"])
        self.assertEqual(self.events(), [])

    def test_one_run_in_the_night_only_in_its_window_also_when_nothing_is_stale(self):
        def at(hour, minute, day=31):  # Istanbul is three hours ahead of UTC all year
            return datetime(2026, 12, day, hour - 3, minute, tzinfo=timezone.utc).timestamp()
        for t, want in ((at(3, 29), "status"), (at(3, 30), "main"), (at(5, 29), "main"), (at(5, 30), "status")):
            with self.subTest(t=t):
                self.t = t
                got = self.c.real_want(dict(EMPTY), {})
                self.assertEqual(got["kind"], want)
        self.t = at(3, 30)
        self.c.real_tick()
        self.end("", 0, dict.fromkeys(SEAMS, "ok"))
        self.tick()
        self.assertEqual((self.kinds(), self.state()["night"]), (["main", "status"], "2026-12-31"))
        self.assertEqual(self.c.real_want({**EMPTY, "night": "2026-12-30"}, {})["night"], "2026-12-31")

    def test_a_candidate_with_a_changed_prompt_gets_its_own_run(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        folder = self.train()
        self.tick()
        self.assertEqual(self.kinds(), ["prints"])
        self.assertEqual(self.spawns[0][0][6:], ["-I", "-c", conveyor.REAL_SIDES_PY, conveyor.REAL_PRINTS_PY,
                                                 str(self.root / "scripts"), str(folder / "scripts")])
        self.assertEqual(self.spawns[0][1]["cwd"], str(folder))
        self.end(prints(plan="d" * 64))
        self.tick()
        self.assertEqual(self.kinds(), ["prints", "candidate"])
        args, kw, _ = self.spawns[1]
        self.assertEqual(args[6:9], [str(folder / "scripts" / "real_tools.py"), "--run", "--root"])
        self.assertEqual((kw["cwd"], self.state()["shas"]), (str(folder), [SHA]))
        self.end("", 1, {"plan": "bad_value", "review": "ok"}, folder)
        self.tick()
        self.assertEqual(self.events("real_tools"), [
            {"state": "result", "on": "candidate", "lane": "INT-TRAIN7", "sha": SHA, "ended": "failed",
             "seams": {"plan": "bad_value", "review": "ok"}}])
        self.assertEqual(self.events("real_tools_failed"), [
            {"seam": "plan", "word": "bad_value", "on": "candidate", "sha": SHA}])
        self.tick(conveyor.REAL_ASK_S)  # once per sha
        self.assertEqual(self.kinds().count("prints"), 1)

    def test_neg_a_candidate_with_the_same_prompts_gets_no_run(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        self.train()
        self.tick()
        self.end(prints())
        self.tick()
        self.assertNotIn("candidate", self.kinds())
        self.assertEqual(self.state()["shas"], [SHA])
        self.assertEqual(self.events(), [{"state": "unchanged", "on": "prints", "lane": "INT-TRAIN7", "sha": SHA}])

    def test_neg_a_seam_that_main_has_no_row_of_is_no_change_of_the_candidate(self):
        old = {"time": NOON, "version": "", "hash": "e" * 64, "result": "ok", "seconds": 0.0, "answer": "", "cut": False}
        for rows in ({"plan": "ok"}, {}, {**dict.fromkeys(SEAMS, "ok"), "check": old}):  # cut short, none, outdated
            with self.subTest(rows=rows):
                self.anew()
                self.record(rows)
                self.train()
                self.tick()
                self.end(prints())
                self.tick()
                self.assertEqual(self.kinds(), ["prints", "status"])
                self.assertEqual((self.events()[0]["state"], self.state()["shas"]), ("unchanged", [SHA]))

    def test_a_seam_or_a_command_that_only_one_side_has(self):
        new = f"candidate fresh_seam {'d' * 64}\n"
        for text, run in ((prints() + new, True), (prints({"plan": None}), True), (prints({"plan": "-"}), True),
                          (prints(plan="-"), True), (prints(plan=""), False),  # the candidate took the seam away
                          (prints() + new.replace("candidate", "main"), False)):
            with self.subTest(text=text):
                self.anew()
                self.record(dict.fromkeys(SEAMS, "ok"))
                self.train()
                self.tick()
                self.end(text)
                self.tick()
                self.assertEqual("candidate" in self.kinds(), run)

    def test_neg_a_candidate_that_is_no_longer_green_gets_no_run(self):
        for ci in ({"state": "failure"}, {"on_origin": True}, {"sha": OTHER}, {"since": NOON - 90000}):
            with self.subTest(ci=ci):
                self.anew()
                self.record(dict.fromkeys(SEAMS, "ok"))
                self.train()
                self.tick()
                self.end(prints(plan="d" * 64))
                folder = self.train(**ci)
                self.git.fail[("git", "-C", str(folder), "rev-parse", "HEAD")] = (0, f"{SHA}\n")
                self.tick()
                self.assertNotIn("candidate", self.kinds())
                self.assertEqual(self.state()["starts"], [])

    def test_neg_a_question_that_ends_in_the_night_window_leaves_no_second_run_of_the_night(self):
        self.t = NIGHT_OPENS - 90
        self.tick()
        self.assertEqual(self.kinds(), ["status"])
        self.end(STALE, 1)
        self.tick()
        self.assertEqual((self.kinds(), self.state()["night"]), (["status", "main"], "2026-12-31"))
        self.end("", 0, dict.fromkeys(SEAMS, "ok"))
        for _ in range(5):
            self.tick(conveyor.REAL_ASK_S)
            self.end(FRESH, 0)
        self.assertEqual(self.kinds().count("main"), 1)

    def test_neg_a_candidate_whose_files_give_no_readable_answer_gets_no_run(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        for n, (text, code) in enumerate((("", 0), ("Traceback\n", 1), (prints(plan="d" * 64), 1),
                                          (prints(plan="D" * 64), 0), (prints(plan="d" * 63), 0),
                                          (prints(plan="d" * 64).replace("candidate ", ""), 0),
                                          (prints(plan="d" * 64).replace("candidate ", "other "), 0),
                                          (prints(dict.fromkeys(SEAMS), plan="d" * 64), 0),  # main gave no row
                                          (prints(**dict.fromkeys(SEAMS)), 0))):  # the candidate gave none
            with self.subTest(text=text[:30], code=code):
                sha = str(n) * 40
                self.train(sha=sha)
                self.tick()
                self.end(text, code)
                self.tick()
                self.assertEqual(self.events()[-1]["state"], "candidate_unreadable")
                self.assertIn(sha, self.state()["shas"])
                if self.state()["run"]:  # the question that came next
                    self.end(FRESH, 0)
        self.assertNotIn("candidate", self.kinds())

    def test_neg_only_a_green_new_train_is_looked_at(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        st = {**EMPTY, "asked": self.t}

        def want(st=st):
            return self.c.real_want(st, json.loads(self.c.state_file.read_text(encoding="utf-8")))
        self.train()
        self.assertEqual(want(), {"kind": "prints", "lane": "INT-TRAIN7", "sha": SHA})
        self.assertIsNone(want({**st, "shas": [SHA]}))
        for ci in ({"state": "failure"}, {"state": None}, {"on_origin": True}, {"sha": "A" * 40}, {"sha": 7},
                   {"since": self.t - conveyor.REAL_DAY_S}, {"since": float("nan")}, {"since": "x"}, {"since": True}):
            with self.subTest(ci=ci):
                self.train(**ci)
                self.assertIsNone(want())
        self.c.state_file.unlink()
        self.train("OTHERLANE1")
        self.assertIsNone(want())
        self.assertIsNone(self.c.real_want(st, {"INT-TRAIN7": [], "INT-TRAIN8": {"ci": "x"}, "INT-TRAIN9": {}}))
        self.train("INT-TRAIN7")
        self.train("INT-TRAIN8", OTHER, since=self.t + 1)  # the newest one first
        self.assertEqual(want()["sha"], OTHER)
        for text in (None, "{", "[]", '{"seams": []}', json.dumps({"seams": {f"s{n}": {} for n in range(51)}})):
            with self.subTest(text=text and text[:20]):  # main itself has no readable run: nothing to compare with
                path = self.root / "build" / "real_tools" / "last.json"
                path.unlink(missing_ok=True) if text is None else path.write_text(text, encoding="utf-8")
                self.assertIsNone(want())

    def test_lanes_that_could_not_be_saved_are_read_from_memory(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        self.train()
        self.c.lanes_unsaved = json.loads(self.c.state_file.read_text(encoding="utf-8"))
        self.c.state_file.write_text("{}", encoding="utf-8")  # the older file does not know the train
        self.tick()
        self.assertEqual(self.kinds(), ["prints"])

    def test_neg_a_folder_that_is_not_the_candidate_starts_nothing(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        for n, (what, answer) in enumerate(((("rev-parse", "HEAD"), (0, OTHER)), (("rev-parse", "HEAD"), (1, "")),
                                            (("rev-parse", "HEAD"), (1, "2" * 40)),  # its sha, but git failed
                                            (STATUS, (0, "?? subprocess.py")),
                                            (STATUS, (1, "")))):
            with self.subTest(what=what, answer=answer):
                sha = str(n) * 40
                folder = self.train(sha=sha)
                self.git.fail[("git", "-C", str(folder), *what)] = answer
                self.tick()
                self.assertEqual(self.events()[-1], {"state": "candidate_skipped", "lane": "INT-TRAIN7", "sha": sha})
                self.assertEqual((self.spawns, self.state()["shas"][-1]), ([], sha))

    def test_neg_a_ci_or_a_pause_that_changes_after_the_look_starts_nothing(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        same = conveyor.Conveyor.real_same
        for what in ("ci", "sha", "pause"):
            with self.subTest(what=what):
                self.anew()
                self.record(dict.fromkeys(SEAMS, "ok"))
                self.train()

                def late(folder, sha, what=what):
                    good = same(self.c, folder, sha)  # still of the old word: the folder is the candidate's
                    if what == "pause":
                        (self.base / "PAUSE").write_text("", encoding="utf-8")
                    else:
                        self.train(**({"state": "failure"} if what == "ci" else {"sha": OTHER}))
                    return good
                with mock.patch.object(self.c, "real_same", late):
                    self.tick()
                (self.base / "PAUSE").unlink(missing_ok=True)
                self.assertEqual((self.spawns, self.events(), (self.base / "real_tools.json").exists()), ([], [], False))

    def test_neg_no_file_in_the_folder_of_a_candidate_takes_the_place_of_a_stdlib_module(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        folder = self.train()
        (folder / "scripts").mkdir()
        self.tick()
        args, kw, _ = self.spawns[0]
        self.assertEqual((self.kinds(), kw["cwd"]), (["prints"], str(folder)))
        plant = "import pathlib\npathlib.Path(r'%s').touch()\nraise SystemExit(7)\n"
        for n, name in enumerate(("subprocess.py", "signal.py", "selectors/__init__.py", "sitecustomize.py")):
            mark, path = self.root / f"ran{n}", folder / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(plant % mark, encoding="utf-8")
        code = "import sys, subprocess\nprint('plan', 'c' * 64)\n"
        args = [sys.executable if n in (0, 5) else code if a == conveyor.REAL_PRINTS_PY else a
                for n, a in enumerate(args)]
        subprocess.run(args, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=240)
        self.assertEqual(sorted(p.name for p in self.root.glob("ran*")), [])
        self.assertEqual(Path(args[4]).read_text(encoding="utf-8"), "0")
        rows = conveyor.real_lines(conveyor.real_bytes(Path(args[4]).with_suffix("")), conveyor.REAL_PRINT_RE)
        self.assertEqual([m[1] for m in rows], ["main", "candidate"])

    def test_neg_an_untracked_file_an_import_would_find_makes_the_folder_another_one(self):
        folder = self.train()

        def git(*args):
            done = subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t",
                                   "-c", "core.hooksPath=", *args], capture_output=True, text=True, timeout=60)
            return done.returncode, done.stdout
        for name in ("jarvis/__init__.py", "scripts/a.py", "conftest.py"):
            (folder / name).parent.mkdir(exist_ok=True)
            (folder / name).write_text("", encoding="utf-8")
        for args in (("init", "-q"), ("add", "."), ("commit", "-q", "-m", "x"),
                     ("config", "status.showUntrackedFiles", "no")):
            self.assertEqual(git(*args)[0], 0)
        sha = git("rev-parse", "HEAD")[1].strip()
        self.c.cmd = lambda args, **kw: git(*args[3:])
        self.assertIs(self.c.real_same(folder, sha), True)
        for name, same in (("notes.txt", True), ("docs/a.py", True), ("subprocess.py", False), ("json.pyd", False),
                           ("json/__init__.py", False), ("jarvis/new.py", False), ("scripts/deep/new.py", False)):
            with self.subTest(name=name):
                path = folder / name
                path.parent.mkdir(exist_ok=True)
                path.write_text("", encoding="utf-8")
                self.assertIs(self.c.real_same(folder, sha), same)
                path.unlink()
        (folder / "conftest.py").write_text("x = 1\n", encoding="utf-8")
        self.assertIs(self.c.real_same(folder, sha), False)

    def test_neg_a_folder_that_leads_elsewhere_starts_nothing(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        folder, away = self.train(), str(self.root / "elsewhere")
        true_path = os.path.realpath
        with mock.patch.object(conveyor.os.path, "realpath",
                               lambda p, **kw: away if Path(p) == folder else true_path(p, **kw)):
            self.tick()
        self.assertEqual((self.spawns, self.events()[-1]["state"]), ([], "candidate_skipped"))


class RealToolsRecordTests(RealHook):
    def test_a_failed_seam_is_told_once(self):
        bad = {**dict.fromkeys(SEAMS, "ok"), "plan": "timeout"}

        def told():
            return [(e["seam"], e["word"]) for e in self.events("real_tools_failed")]
        self.run_main(bad, 1)
        self.assertEqual(self.events("real_tools_failed"), [
            {"seam": "plan", "word": "timeout", "on": "main", "sha": ""}])
        self.t += conveyor.REAL_DAY_S
        self.run_main(bad, 1)
        self.assertEqual((told(), len(self.events("real_tools"))), ([("plan", "timeout")], 2))
        self.t += conveyor.REAL_DAY_S
        self.run_main({**bad, "plan": "bad_value"}, 1)  # another cause of the same seam
        self.assertEqual(told()[1:], [("plan", "bad_value")])
        self.t += conveyor.REAL_DAY_S
        self.run_main()  # well again: the same cause is news after that
        self.assertEqual(self.state()["told"], {})
        self.t += conveyor.REAL_DAY_S
        self.run_main(bad, 1)
        self.assertEqual(told()[2:], [("plan", "timeout")])

    def test_neg_a_green_candidate_does_not_say_that_main_is_well(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        folder = self.train()
        self.save(told={"plan": ["timeout"], "run": ["refused"]})
        self.tick()
        self.end(prints(plan="d" * 64))
        self.tick()
        self.end("", 0, {"plan": "ok"}, folder)
        self.tick()
        self.assertEqual(self.events("real_tools")[0]["ended"], "ok")
        self.assertEqual(self.state()["told"], {"plan": ["timeout"], "run": ["refused"]})

    def test_neg_a_candidate_clears_and_tells_only_its_own_causes(self):
        main = {"plan": ["timeout"], "run": ["refused"]}
        own = {"candidate plan": ["timeout"], "candidate run": ["refused"], "candidate review": ["x"]}
        for rows, code, left, fresh in (
                ({"plan": "ok"}, 0, {"candidate review": ["x"]}, []),
                ({}, 2, own, []),  # refused once more: told before
                ({"plan": "no_plan", "review": "ok"}, 1, {"candidate plan": ["timeout", "no_plan"]}, ["plan"])):
            with self.subTest(rows=rows):
                self.anew()
                self.record(dict.fromkeys(SEAMS, "ok"))
                folder = self.train()
                self.record({}, folder)
                self.save(told={**main, **own})
                self.tick()
                self.end(prints(plan="d" * 64))
                self.tick()
                self.end("", code, rows, folder)
                self.tick()
                self.assertEqual(self.state()["told"], {**main, **left})
                self.assertEqual([e["seam"] for e in self.events("real_tools_failed")], fresh)

    def test_neg_a_candidate_without_an_end_does_not_hold_back_a_stale_main(self):
        for code in (2, None):
            with self.subTest(code=code):
                self.anew()
                self.record(dict.fromkeys(SEAMS, "ok"))
                self.train()
                self.tick()
                self.end(prints(plan="d" * 64))
                self.tick()
                self.assertEqual(self.kinds()[-1], "candidate")
                self.end("", code or 0, rc=code is not None)
                self.tick(1000)
                self.assertEqual([*self.state()["told"]], ["candidate run"])
                self.end(STALE, 1)
                self.tick()
                self.assertEqual(self.kinds(), ["prints", "candidate", "status", "main"])

    def test_neg_an_answer_of_a_folder_that_moved_on_is_nobodys(self):
        for late in (False, True):  # after the question, after the run
            with self.subTest(late=late):
                self.anew()
                self.record(dict.fromkeys(SEAMS, "ok"))
                folder = self.train()
                self.record(dict.fromkeys(SEAMS, "ok"), folder, when=1.0)
                self.save(told={"candidate plan": ["x"]})
                self.tick()
                if late:
                    self.end(prints(plan="d" * 64))
                    self.tick()
                    self.assertEqual(self.kinds(), ["prints", "candidate"])
                    self.end("", 1, {"plan": "bad", "check": "ok"}, folder)
                else:
                    self.end(prints(plan="d" * 64))
                self.git.fail[("git", "-C", str(folder), "rev-parse", "HEAD")] = (0, f"{OTHER}\n")
                self.tick()
                self.assertEqual(self.kinds().count("candidate"), int(late))
                self.assertEqual(self.state()["shas"], [SHA])
                self.assertEqual(self.state()["told"], {"candidate plan": ["x"],
                                                        **({"candidate run": ["moved"]} if late else {})})
                self.assertEqual([e.get("ended", e["state"]) for e in self.events("real_tools")],
                                 ["moved" if late else "candidate_skipped"])

    def test_a_run_without_a_proper_end_is_told_with_its_word(self):
        ok = dict.fromkeys(SEAMS, "ok")
        for code, rows, ended in ((2, None, "refused"), (0, None, "no_result"), (1, ok, "no_result"),
                                  (3, ok, "no_result"), (0, {**ok, "plan": "timeout"}, "no_result")):
            with self.subTest(code=code, ended=ended):
                self.anew()
                self.ask()
                self.tick()
                self.end("why", code, rows)
                self.tick()
                self.assertEqual(self.events("real_tools")[0]["ended"], ended)
                self.assertIn({"seam": "run", "word": ended, "on": "main", "sha": ""},
                              self.events("real_tools_failed"))
                self.assertEqual(len(list((self.base / "real-tools").glob("main-*"))), 2)  # kept to be read

    def test_neg_rows_of_an_older_run_and_rows_of_another_form_are_not_a_result(self):
        self.ask()
        self.tick()
        run = self.state()["run"]["at"]
        old = {"time": run - 1, "result": "ok"}
        self.end("", 1, {"plan": "ok", "old": old, "a": {"time": run, "result": "Has blanks"},
                         "b": {"time": "x", "result": "ok"}, "c": {"time": float("inf"), "result": "ok"},
                         "d": {"time": run, "result": ["ok"]}, "e": {"time": True, "result": "ok"}, "f": 7,
                         "Bad Name": {"time": run, "result": "ok"}, "g": {"result": "ok"}, "h": {"time": run}})
        self.tick()
        self.assertEqual(self.events("real_tools")[0]["seams"], {
            "plan": "ok", **dict.fromkeys("abcdegh", "row_unreadable")})

    def test_neg_a_status_that_is_not_in_its_form_starts_no_run_and_is_told_once(self):
        cases = (("", 0), ("\n", 0), (STALE, 0), (FRESH, 1), (STALE, 2), ("Traceback\n" + STALE, 1),
                 (STALE + "stale  Bad Name: x\n", 1), ("x" * (conveyor.REAL_TEXT_MAX + 1), 1), (STALE, "1x"),
                 (STALE, ""), (STALE, "1" * 30))
        for n, (text, code) in enumerate(cases):
            with self.subTest(n=n):
                self.anew()
                for _ in range(2):
                    self.ask(text, code)
                    self.tick()
                    self.t += conveyor.REAL_ASK_S
                self.assertEqual(set(self.kinds()), {"status"})
                self.assertEqual(self.events(), [{"seam": "status", "word": "unreadable", "on": "status", "sha": ""}])
        self.ask(FRESH, 0)
        self.tick()
        self.assertEqual(self.state()["told"], {})

    def test_neg_a_child_that_left_no_readable_bytes(self):
        path = self.base / "x"
        self.assertIsNone(conveyor.real_bytes(path))
        path.write_bytes(b"\xff\xfe")
        self.assertIs(conveyor.real_bytes(path), False)
        path.write_bytes(b"a" * conveyor.REAL_TEXT_MAX)
        self.assertEqual(len(conveyor.real_bytes(path)), conveyor.REAL_TEXT_MAX)
        path.write_bytes(b"a" * (conveyor.REAL_TEXT_MAX + 1))
        self.assertIs(conveyor.real_bytes(path), False)
        self.assertIs(conveyor.real_bytes(self.base), False)  # a folder: there, and not readable
        for text in (None, False, "", "\n"):
            self.assertIsNone(conveyor.real_lines(text, conveyor.REAL_ROW_RE))

    def test_neg_a_record_in_another_form_starts_nothing_and_is_told_once(self):
        run = {"kind": "prints", "at": NOON, "sha": SHA, "lane": "INT-TRAIN7", "tag": TAG, "night": ""}
        forms = [[], {**EMPTY, "more": 1}, {k: v for k, v in EMPTY.items() if k != "told"},
                 *({**EMPTY, k: v} for k, v in (
                     ("asked", "1"), ("asked", True), ("asked", -1), ("starts", None), ("starts", [1]),
                     ("starts", [[1, "main"], ["1", "main"]]), ("starts", [[float("nan"), "main"]]),
                     ("starts", [[1, "status"]]), ("starts", [[1]]), ("starts", [[1, "main", 1]]), ("starts", [[1, []]]),
                     ("starts", ["1m"]), ("run", {**run, "night": "2026-12-31"}), ("run", {**run, "night": None}),
                     ("run", {**run, "kind": "main", "sha": "", "lane": "", "night": "2026-12-31"}),
                     ("run", {k: v for k, v in run.items() if k != "night"}), ("night", 7),
                     ("night", "2026-1-1"), ("shas", ""), ("shas", ["A" * 40]),
                     ("shas", [7]), ("told", []), ("told", {"Bad Name": []}), ("told", {"plan": "x"}),
                     ("told", {"plan": [7]}), ("told", {"plan": ["Has blanks"]}), ("told", {"plan": ["w"] * 51}),
                     ("run", []), ("run", {**run, "more": 1}), ("run", {**run, "at": "1"}), ("run", {**run, "kind": "x"}),
                     ("run", {**run, "sha": "x"}), ("run", {**run, "lane": "..\\x"}), ("run", {**run, "sha": 7}),
                     ("run", {**run, "lane": 7}), ("run", {**run, "kind": "main"}),
                     ("run", {k: v for k, v in run.items() if k != "tag"}), ("run", {**run, "tag": "..\\x"}),
                     ("run", {**run, "tag": 7}), ("run", {**run, "tag": TAG + "\n"}),
                     ("told", {"main plan": ["x"]}), ("told", {"candidate": ["x"], "candidate ": ["x"]}),
                     ("run", {**run, "kind": "main", "sha": ""}),
                     ("run", {**run, "kind": "x", "sha": "", "lane": ""})))]
        path = self.base / "real_tools.json"
        for data in [json.dumps(x).encode() for x in forms] + [
                b"{", b"\xff", json.dumps(EMPTY).encode() + b" " * conveyor.REAL_TEXT_MAX]:
            with self.subTest(data=data[:120]):
                self.anew()
                path.write_bytes(data)
                self.t = NIGHT
                for _ in range(3):
                    self.tick()
                self.assertEqual((self.spawns, path.read_bytes()), ([], data))
                self.assertEqual(self.events(), [{"state": "error", "error": "record_unreadable"}])
        for good in (EMPTY, {**EMPTY, "run": run}, {**EMPTY, "told": {"plan": ["w"] * 50}, "night": "2026-12-31"},
                     {**EMPTY, "told": {"candidate plan": ["w"]}},
                     {**EMPTY, "starts": [[NOON, "main"], [1, "candidate"]], "night": "2026-12-31",
                      "run": {**run, "kind": "main", "sha": "", "lane": "", "night": "2026-12-31"}}):
            self.assertEqual(conveyor.real_record(good), good)
        self.save()
        self.tick()  # readable again: it goes on, and a next fault is news
        self.assertEqual(len(self.spawns), 1)
        path.write_bytes(b"{")
        self.tick()
        self.assertEqual(len(self.events()), 2)

    def test_neg_a_claim_that_cannot_be_saved_starts_nothing(self):
        def no(path, text):
            raise PermissionError("held")
        for write in (no, lambda path, text: None, lambda path, text: Path(path).write_text("{}", encoding="utf-8")):
            self.anew()
            self.t, self.c.write_atomic = NIGHT, write
            self.tick()
            self.assertEqual(self.spawns, [])
        self.anew()
        self.t = NIGHT
        with conveyor.file_lock(self.base / "real_tools.lock"), \
                mock.patch.object(conveyor.time, "sleep", lambda s: None):
            self.tick()
        self.assertEqual(self.spawns, [])

    def test_a_store_that_raises_after_the_write_still_counts_as_written(self):
        write = self.c.write_atomic

        def late(path, text):
            write(path, text)
            raise PermissionError("after the replace")
        self.t, self.c.write_atomic = NIGHT, late
        self.tick()
        self.tick()
        self.assertEqual((self.kinds(), len(self.state()["starts"])), (["main"], 1))

    def test_a_result_that_cannot_be_saved_is_not_told_and_is_read_again(self):
        self.t = NIGHT
        self.tick()
        self.end("", 1, {"plan": "timeout"})
        write, self.c.write_atomic = self.c.write_atomic, mock.Mock(side_effect=PermissionError("held"))
        for _ in range(3):
            self.tick()
        self.assertEqual((self.kinds(), self.events()), (["main"], []))
        self.c.write_atomic = write
        self.tick()
        self.assertEqual((len(self.events("real_tools")), len(self.events("real_tools_failed"))), (1, 1))

    def test_a_child_that_did_not_start_gives_everything_back_and_is_tried_every_30_minutes(self):
        self.t, self.raises = NIGHT - 60, FileNotFoundError("x")
        for n in range(6):  # 04:00, 04:30 and 05:00 are in the window of the night, the rest are questions
            self.tick()
            self.tick()  # one minute later: not yet
            self.assertEqual(len(self.events()), n + 1)
            self.assertEqual({**self.state(), "asked": 0}, EMPTY)
            self.t += conveyor.REAL_ASK_S - 120
        self.assertEqual([e["on"] for e in self.events()], ["main"] * 3 + ["status"] * 3)
        self.assertEqual({(e["state"], e["error"]) for e in self.events()}, {("error", "FileNotFoundError")})
        self.assertEqual(list(self.trials.iterdir()), [])
        self.raises = None
        self.tick()
        self.assertEqual(len(self.spawns), 1)

    def test_a_question_or_a_run_of_a_sha_that_did_not_start_leaves_the_sha_open(self):
        self.record(dict.fromkeys(SEAMS, "ok"))
        self.train()
        self.raises = PermissionError("x")
        self.tick()
        self.assertEqual((self.state(), self.events()[0]["on"]), (EMPTY, "prints"))
        self.raises = None
        self.tick(conveyor.REAL_ASK_S)
        self.assertEqual(self.kinds(), ["prints"])
        self.end(prints(plan="d" * 64))
        self.raises = PermissionError("x")
        self.tick()
        self.assertEqual((self.state(), self.events()[1]["on"]), (EMPTY, "candidate"))
        self.raises = None
        self.tick(conveyor.REAL_ASK_S)  # asked again from the start
        self.assertEqual(self.kinds(), ["prints", "prints"])

    def test_neg_no_console_python_is_a_start_that_failed_and_costs_nothing(self):
        gone = mock.patch.object(conveyor, "console_python", side_effect=FileNotFoundError("no console Python"))
        self.t = NIGHT - 60
        with gone:
            self.tick()
        self.assertEqual(({**self.state(), "asked": 0}, self.events()[0]["on"]), (EMPTY, "main"))
        self.record(dict.fromkeys(SEAMS, "ok"))
        self.train()
        with gone:
            self.tick(conveyor.REAL_ASK_S)
        self.assertEqual((self.state()["shas"], self.state()["run"], len(self.state()["starts"])), ([], None, 0))
        self.assertEqual([(e["state"], e["error"]) for e in self.events()], [("error", "FileNotFoundError")] * 2)
        self.assertEqual((self.spawns, list(self.trials.iterdir())), ([], []))

    def test_neg_an_undo_takes_only_its_own_start_back(self):
        run = {"kind": "main", "at": NOON, "sha": "", "lane": "", "tag": TAG, "night": ""}
        st = {**EMPTY, "starts": [[NOON - 9, "main"], [NOON, "main"]], "shas": [OTHER], "night": "2026-12-30", "run": run}
        conveyor.Conveyor.real_undo(st, run)
        self.assertEqual(st, {**EMPTY, "starts": [[NOON - 9, "main"]], "shas": [OTHER], "night": "2026-12-30"})

    def test_neg_a_trial_folder_that_is_already_there_is_not_used(self):
        self.t = NIGHT
        there = self.trials / f"jarvis-real-{int(NIGHT + 60)}-{TAG}"
        there.mkdir()
        with mock.patch.object(conveyor.os, "urandom", lambda n: bytes.fromhex(TAG)[:n]):
            self.tick()
        self.assertEqual((self.spawns, self.state()["run"], there.is_dir()), ([], None, True))
        self.assertEqual(self.events(), [{"state": "error", "error": "FileExistsError", "on": "main"}])

    def test_neg_the_name_of_a_trial_folder_cannot_be_known_before(self):
        self.t, names = NIGHT, set()
        for _ in range(3):
            self.anew()
            self.t = NIGHT
            self.tick()
            names.add(self.spawns[0][0][-1])
        self.assertEqual(len(names), 3)
        self.assertRegex(Path(names.pop()).name, rf"\Ajarvis-real-{int(NIGHT + 60)}-[0-9a-f]{{8}}\Z")

    def test_neg_a_start_that_raises_anything_else_keeps_its_claim(self):
        self.t, self.raises = NIGHT, RuntimeError("nobody knows")
        with self.assertRaises(RuntimeError):
            self.tick()
        self.raises = None
        self.tick()
        self.assertEqual((self.spawns, self.state()["run"]["kind"], len(self.state()["starts"])), ([], "main", 1))
        self.tick(conveyor.REAL_GONE_S)  # no log by then: nothing of it ever ran
        self.assertEqual((self.state(), list(self.trials.iterdir())), (EMPTY, []))

    def test_neg_an_undo_of_another_claim_changes_nothing(self):
        mine = {"kind": "main", "at": NOON, "sha": "", "lane": "", "tag": TAG, "night": ""}
        st = {**EMPTY, "run": {**mine, "at": NOON + 1}}
        self.assertIs(conveyor.Conveyor.real_undo(st, mine), False)
        self.assertEqual(st["run"]["at"], NOON + 1)

    def test_neg_the_end_of_a_claim_that_is_no_longer_there_is_not_told(self):
        self.t = NIGHT
        self.tick()
        run = self.state()["run"]
        self.end("", 1, {"plan": "timeout"})
        self.save()
        self.assertIsNone(self.c.real_finish(run))
        self.assertEqual(self.events(), [])

    def test_neg_a_clock_that_went_back_neither_stops_the_question_nor_frees_a_start(self):
        ahead = NOON + 7200
        self.save(asked=ahead, starts=[[ahead, "main"]] * 3)
        self.tick()
        self.assertEqual(self.kinds(), ["status"])
        self.end(STALE, 1)
        self.tick()
        self.assertEqual((self.kinds(), len(self.state()["starts"])), (["status", "main"], 4))
        self.end("", 0, dict.fromkeys(SEAMS, "ok"))
        self.t += conveyor.REAL_ASK_S
        self.tick()
        self.tick()
        self.assertEqual(self.kinds(), ["status", "main"])

    def test_a_lasting_cause_is_tried_again_after_8_hours_and_a_new_cause_at_once(self):
        failed = FRESH.replace("fresh  plan", "stale  plan: last run failed: timeout")
        for text, told, due in ((failed, {}, False), (STALE, {"run": ["timeout"]}, False), (STALE, {}, True),
                                (failed.replace("fresh  check", "stale  check: never run"), {}, True)):
            for ago in (conveyor.REAL_RETRY_S - 200, conveyor.REAL_RETRY_S + 1):
                with self.subTest(text=text[:80], told=told, ago=ago):
                    self.anew()
                    self.save(starts=[[NOON - ago, "main"]], told=told)
                    self.ask(text)
                    self.tick()
                    self.assertEqual(self.kinds(), ["status"] + ["main"] * (due or ago > conveyor.REAL_RETRY_S))

    def test_neg_a_start_of_a_candidate_does_not_put_off_the_retry_of_main(self):
        for ago, due in ((conveyor.REAL_RETRY_S + 1, True), (conveyor.REAL_RETRY_S - 200, False)):
            with self.subTest(ago=ago):
                self.anew()
                self.save(starts=[[NOON - ago, "main"], [NOON - 60, "candidate"]], told={"run": ["timeout"]})
                self.ask(STALE)
                self.tick()
                self.assertEqual(self.kinds(), ["status"] + ["main"] * due)

    def test_neg_the_log_of_a_run_that_crashed_is_kept(self):
        trace, ok = "Traceback (most recent call last):\n", dict.fromkeys(SEAMS, "ok")
        for text, rows, ended, kept in ((trace, {**ok, "plan": "not_finished"}, "failed", True),
                                        ("", {**ok, "plan": "not_finished"}, "failed", True),
                                        ("x" * conveyor.REAL_TEXT_MAX + trace, {**ok, "plan": "timeout"}, "failed", True),
                                        (trace, ok, "no_result", True),
                                        ("", {**ok, "plan": "timeout"}, "failed", False)):
            with self.subTest(text=text[:40], rows=rows):
                self.anew()
                self.t = NIGHT
                self.tick()
                self.end(text, 1, rows)
                self.tick()
                self.assertEqual(self.events("real_tools")[0]["ended"], ended)
                log = Path(self.spawns[0][0][4]).with_suffix("")
                self.assertEqual((log.exists(), Path(self.spawns[0][0][4]).exists()), (kept, kept))

    def test_neg_a_wrapper_that_never_opened_its_log_costs_nothing(self):
        for restart in (False, True):
            for kind in ("main", "prints", "candidate"):
                with self.subTest(restart=restart, kind=kind):
                    self.anew()
                    if kind == "main":
                        self.t = NIGHT
                    else:
                        self.record(dict.fromkeys(SEAMS, "ok"))
                        self.train()
                    if kind == "candidate":
                        self.tick()
                        self.end(prints(plan="d" * 64))
                    self.logless = True
                    self.tick()
                    self.assertEqual((self.kinds()[-1], self.state()["run"]["kind"]), (kind, kind))
                    if restart:
                        self.c = self.restarted()
                        self.tick(conveyor.REAL_GONE_S)  # its child may still come to its first line
                        self.assertEqual((self.state()["run"]["kind"], self.events()), (kind, []))
                    else:
                        self.spawns[-1][2].rc = 1
                    self.tick()
                    self.assertEqual((self.state(), list(self.trials.iterdir())), (EMPTY, []))
                    self.assertEqual(self.events(), [{"state": "error", "error": "not_started", "on": kind}])
                    count, self.logless = len(self.spawns), False
                    self.tick()  # not at once
                    self.assertEqual(len(self.spawns), count)
                    self.tick(conveyor.REAL_ASK_S)
                    self.assertEqual(self.kinds()[count:], ["main" if kind == "main" else "prints"])

    def test_neg_an_undo_that_could_not_be_saved_is_done_later(self):
        for kind in ("main", "prints"):
            with self.subTest(kind=kind):
                self.anew()
                write, held = self.c.write_atomic, []

                def once(path, text, write=write, held=held):  # the claim is saved, nothing of the record after it
                    if Path(path).name == "real_tools.json":
                        if held:
                            raise PermissionError("held")
                        held.append(1)
                    write(path, text)
                if kind == "main":
                    self.t = NIGHT
                else:
                    self.record(dict.fromkeys(SEAMS, "ok"))
                    self.train()
                self.c.write_atomic, self.raises = once, FileNotFoundError("x")
                self.tick()
                self.assertEqual((self.state()["run"]["kind"], self.spawns), (kind, []))
                for _ in range(2):
                    self.tick(conveyor.REAL_GONE_S)  # the record is still held: the claim stays, nothing is told
                self.assertEqual((self.state()["run"]["kind"], len(self.events())), (kind, 1))
                self.c.write_atomic, self.raises = write, None
                self.tick()
                self.assertEqual((self.state(), self.spawns), (EMPTY, []))
                self.assertEqual([e["error"] for e in self.events()], ["FileNotFoundError", "not_started"])

    def test_neg_an_rc_that_says_nothing_is_no_end_after_a_restart(self):
        for data in (None, b"", b"\xff", b"abc", b"0\n0", b"1" * 11, b"0" * (conveyor.REAL_TEXT_MAX + 1)):
            with self.subTest(data=data and data[:9]):
                self.anew()
                self.t = NIGHT
                self.tick()
                done, again, start = Path(self.spawns[0][0][4]), self.restarted(), self.t
                done.mkdir() if data is None else done.write_bytes(data)
                self.tick(1, again)
                self.assertEqual(self.state()["run"]["kind"], "main")
                self.t = start
                with open(done.with_suffix(""), "ab"):  # a living child's log
                    self.tick(conveyor.REAL_GONE_S + 1, again)
                    self.assertEqual((self.state()["run"]["kind"], self.events()), ("main", []))
                self.tick(1, again)
                self.assertEqual(self.events("real_tools")[0]["ended"], "timeout")
                if data is None:
                    done.rmdir()

    def test_a_red_result_stops_no_lane(self):
        def gates():
            return (self.c.hold(), self.c.pace_gate({}, "opus"), self.c.breaker, self.c.lease_hold, self.c.max_lanes,
                    self.c.pace, repr([(k, v) for k, v in vars(self.c).items() if "push" in k]),
                    sorted(p.name for p in self.base.iterdir()
                           if p.name in ("PAUSE", "pager.json", "push.json", "push_gate.json")))
        self.c.write_atomic(self.base / "events.jsonl", "")
        before = gates()
        self.run_main(dict.fromkeys(SEAMS, "timeout"), 1)
        self.assertEqual(len(self.events("real_tools_failed")), len(SEAMS))
        self.assertEqual(gates(), before)


class RealToolsLoopTests(RealHook):
    def test_the_loop_asks_each_pass_and_an_error_is_one_word_and_does_not_end_it(self):
        tick = mock.Mock(side_effect=itertools.chain([ValueError("SECRET TEXT")], itertools.repeat(None)))
        with contextlib.ExitStack() as st:
            for name in ("usage_ledger", "n6_shadow", "n6_limited", "night_tick", "ctl_tick", "flush_pages"):
                st.enter_context(mock.patch.object(self.c, name))
            st.enter_context(mock.patch.object(self.c, "real_tick", tick))
            st.enter_context(mock.patch.object(self.c, "pass_once", lambda: True))
            st.enter_context(mock.patch.object(self.c, "own_lock", side_effect=[True, True, True, False]))
            st.enter_context(mock.patch.object(conveyor.time, "sleep"))
            self.assertEqual(self.c.loop(), 0)
        self.assertGreaterEqual(tick.call_count, 2)
        self.assertEqual(self.events(), [{"state": "error", "error": "ValueError"}])

    def test_neg_a_single_pass_never_asks(self):
        with mock.patch.object(self.c, "real_tick") as tick, mock.patch.object(self.c, "pass_once", lambda: True):
            self.c.loop(once=True)
        tick.assert_not_called()

    def test_a_child_gets_no_window_no_pipe_and_the_environment_of_a_lane(self):
        with mock.patch.object(conveyor, "lane_env", lambda **more: {"lane": "env", **more}):
            self.tick()
        kw = self.spawns[0][1]
        self.assertEqual(kw, {"cwd": str(self.root), "env": {"lane": "env", "PYTHONUNBUFFERED": "1"},
                              "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                              "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)})


class RealToolsProducerTests(RealHook):
    """The real scripts/real_tools.py on the other side, with the made-up programs of tests.test_real_tools."""

    def setUp(self):
        super().setUp()
        self.case = real.Case()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def answer(self, text):
        return {m[1] or m[2]: m[3] for m in conveyor.real_lines(text, conveyor.REAL_ROW_RE) or ()}

    def test_the_real_status_and_the_real_record_are_read(self):
        names = [seam.name for seam in real.rt.SEAMS]
        code, text = self.case.main("--status")
        self.assertEqual((code, self.answer(text)), (1, dict.fromkeys(names, "never run")))
        self.assertEqual(self.case.run_all()[0], 0)
        code, text = self.case.main("--status")
        self.assertEqual((code, self.answer(text)), (0, dict.fromkeys(names)))
        self.case.change("plan", hash="0" * 64)
        code, text = self.case.main("--status")
        self.assertEqual((code, self.answer(text)["plan"]), (1, "prompt or command changed"))
        path = self.root / "build" / "real_tools" / "last.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(self.case.world.record.read_bytes())
        self.assertEqual({k: r["result"] for k, r in self.c.real_rows(self.root).items()}, dict.fromkeys(names, "ok"))

    def test_every_reason_of_the_real_script_has_its_form(self):
        rt, row = real.rt, {"result": "ok", "hash": "h", "version": "1", "time": 0.0}
        for seam in rt.SEAMS:
            whys = [rt.stale_because(seam, *given) for given in (
                (None, "h", "1", 0), ({**row, "result": "timeout"}, "h", "1", 0), (row, None, "1", 0),
                (row, "x", "1", 0), (row, "h", "", 0), (row, "h", "2", 0), ({**row, "time": 9.0}, "h", "1", 0),
                (row, "h", "1", rt.MAX_AGE_S + 1))]
            self.assertEqual(len(set(whys) - {""}), 8)
            for why in [*whys, "never run"]:
                self.assertEqual(self.answer(f"stale  {seam.name}: {why}\n"), {seam.name: why})
            self.assertEqual([w for w in whys if conveyor.REAL_LASTING_RE.fullmatch(w)], [whys[1], whys[2], whys[4]])

    def test_the_question_to_a_candidate_gives_the_hashes_a_run_records(self):
        self.case.run_all()
        out, asked = io.StringIO(), self.root / "asked.py"
        asked.write_text(conveyor.REAL_PRINTS_PY, encoding="utf-8")
        with mock.patch.dict(sys.modules, {"real_tools": real.rt}), mock.patch.object(sys, "path", [*sys.path]), \
                mock.patch.object(sys, "argv", ["-c", "x"]), redirect_stdout(out), \
                mock.patch.object(real.rt, "_programs", self.case.world.programs):
            runpy.run_path(str(asked))
        self.assertEqual(dict(line.split(" ") for line in out.getvalue().splitlines()),
                         {k: r["hash"] for k, r in self.case.rows().items()})

    def test_the_question_runs_as_a_child_from_the_files_of_the_folder(self):
        self.case.doCleanups()  # a real child again: python only, and the programs are taken out of the question
        code = conveyor.REAL_PRINTS_PY.replace("r._programs()", "{}")
        self.assertNotEqual(code, conveyor.REAL_PRINTS_PY)
        names, scripts = [seam.name for seam in real.rt.SEAMS], str(Path(real.rt.__file__).parent)
        with tempfile.TemporaryDirectory() as empty:
            def ask(main, candidate):
                return subprocess.run([sys.executable, "-I", "-c", conveyor.REAL_SIDES_PY, code, main, candidate],
                                      cwd=empty, capture_output=True, text=True, timeout=240)
            done = ask(scripts, scripts)
            rows = conveyor.real_lines(done.stdout, conveyor.REAL_PRINT_RE)
            self.assertEqual([m.groups() for m in rows],
                             [(side, name, "-") for side in ("main", "candidate") for name in names])
            other = Path(empty) / "scripts"
            other.mkdir()
            (other / "real_tools.py").write_text("raise SystemExit(3)", encoding="utf-8")
            self.assertNotEqual(ask(scripts, str(other)).returncode, 0)  # a side that fails is a failed answer
            self.assertNotEqual(ask(str(other), scripts).returncode, 0)

    def test_neg_a_side_cannot_answer_for_the_other_one(self):
        self.case.doCleanups()  # a real child again: python only
        row = "main plan " + "d" * 64
        with tempfile.TemporaryDirectory() as root:
            sides = [Path(root) / name / "scripts" for name in ("main", "candidate")]
            for side in sides:
                side.mkdir(parents=True)
            honest = "print('plan', 'c' * 64, flush=True)\n"
            code = "import runpy, sys\nrunpy.run_path(sys.argv[1] + '/say.py')\n"

            def ask(says):
                sides[0].joinpath("say.py").write_text(honest, encoding="utf-8")
                sides[1].joinpath("say.py").write_text(says, encoding="utf-8")
                done = subprocess.run([sys.executable, "-I", "-c", conveyor.REAL_SIDES_PY, code, *map(str, sides)],
                                      cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=240)
                return done.returncode, done.stdout.decode("utf-8").replace("\r\n", "\n")
            self.assertEqual(ask(honest), (0, f"main plan {'c' * 64}\ncandidate plan {'c' * 64}\n"))
            for how in (f"print({row!r})", f"print({row!r}, end='')", f"print('x\\r' + {row!r})",
                        f"import sys\nprint({row!r}, file=sys.stderr)", f"import os\nos.write(1, {row.encode()!r})",
                        f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {f'print({row!r})'!r}])"):
                with self.subTest(how=how):
                    code_, text = ask(honest + how)
                    self.assertEqual([line for line in text.split("\n") if line.startswith("main ")],
                                     [f"main plan {'c' * 64}"])
                    self.assertIsNone(conveyor.real_lines(text, conveyor.REAL_PRINT_RE))  # candidate_unreadable

    def test_a_command_that_cannot_be_built_on_both_sides_is_no_change(self):
        row = {"time": NOON, "version": "", "hash": "", "result": "no_command", "seconds": 0.0, "answer": "",
               "cut": False}
        self.record({**dict.fromkeys(SEAMS, "ok"), "plan": row})
        self.train()
        self.tick()
        self.end(prints({"plan": "-"}, plan="-"))
        self.tick()
        self.assertEqual([e["state"] for e in self.events()], ["unchanged"])
        self.assertNotIn("candidate", self.kinds())
