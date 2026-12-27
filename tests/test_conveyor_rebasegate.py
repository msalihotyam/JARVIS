"""REBASEGATE1: a member origin/main moved under goes back as ONE rebase lane before it can board a train."""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import _winapi
from pathlib import Path
from unittest import mock

from tests import adversarial
from tests import test_conveyor as tc
from tests import test_conveyor_train as tt

conveyor, ORIGIN = tc.conveyor, tc.ORIGIN
PARENT, MAINC = "e" * 40, "f" * 40
RUN = "Run: python scripts/test_parallel.py tests.test_mod_a tests.test_mod_b.TestX (FOREGROUND); git diff --check."
PROTECTED = re.compile(r"(^|[\\/])(data[\\/]|jarvis\.db|\.jarvis([\\/]|$)|\.env[^\\/]*$|kpi\.db)", re.I)
WATCHED = {"open", "os.remove", "os.rmdir", "shutil.rmtree", "os.rename", "sqlite3.connect", "socket.connect",
           "socket.getaddrinfo", "socket.bind", "urllib.Request", "subprocess.Popen", "os.system", "os.startfile"}
_AUDIT = []  # (event, [path args], writes) recorded while _ARMED; cleared per recording
_ARMED = [False]
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _hook(event, args):  # audit hooks cannot be removed: record only while a NEG test arms it
    if _ARMED[0] and event in WATCHED:
        args = tuple(args or ())
        n = 2 if event == "os.rename" else 1  # open's 2nd arg is its mode, rename's is the target
        paths = [os.fsdecode(p) for p in args[:n] if isinstance(p, (str, bytes, os.PathLike))]
        mode, flags = (args + (None, None, None))[1:3]
        writes = event != "open" or bool(set(str(mode or "")) & set("wax+")) or (
            mode is None and isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
        _AUDIT.append((event, paths if event in ("open", "os.rename", "os.remove", "os.rmdir", "shutil.rmtree",
                                                 "sqlite3.connect") else [repr(args)[:80]], writes))


sys.addaudithook(_hook)


class TestRebaseGate(tt.TestTrain):
    def setUp(self):
        super().setUp()
        self.touched = set()  # paths origin/main changed since the member's parent
        self.logs = []
        real = self.c.cmd

        def cmd(args, *x, **k):  # a fake git log: main touched a path in self.touched
            a, n = list(args), len(self.PIN)
            verb = a[n] if tuple(a[:n]) == self.PIN and len(a) > n else None
            if verb == "rev-list" and "--parents" in a and a[-1] != "0" * 40:
                return 0, f"{a[-1]} {PARENT}\n"
            if verb == "log" and "--" in a:
                paths = a[a.index("--") + 1:]
                self.logs.append((a[a.index("--") - 1], paths))
                return 0, (MAINC + "\n") if set(paths) & self.touched else ""
            return real(args, *x, **k)
        self.c.cmd = cmd

    def source(self, src, files, run=RUN):
        (self.base / "prompts").mkdir(parents=True, exist_ok=True)
        (self.base / "prompts" / f"{src}.md").write_text(
            f"@jarvis lane={src} model=opus effort=high base={ORIGIN}\nTASK {src}\n{run}\n", encoding="utf-8")
        return {"id": src, "files": files + [f"build/reports/{src}.md"], "model": "opus", "effort": "high",
                "tier": "T2", "chain": ["CLREV", "CDX", "INT"]}

    def backlog_ids(self):
        return [s["id"] for s in json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"]]

    def kinds(self, kind):
        return [e for e in self.events() if e.get("event") == kind]

    def pending(self):
        return self.c.load_pager().get("pending", [])

    def orch(self):  # PAGESPLIT1: rebase pages are orchestrator-only (orch_inbox.jsonl), never the phone
        return tc.orch_pages(self.base)

    def assert_queued(self, ap, src, rb):
        self.assertIn(rb, self.backlog_ids())
        self.assertNotIn(src, [m["src"] for m in ap["train_ready"]])
        self.assertNotIn(src + "@", " ".join((ap.get("train_open") or {}).get("members", [])))
        self.assertEqual([e["id"] for e in self.kinds("rebase_queued")], [rb])
        self.assertEqual(self.c.chain_pending[0]["step"], "REBASE")
        self.assertEqual((ap.get("train_cap"), ap.get("train_failed")), (None, None))
        self.assertNotIn("TRAIN-RED", [p["step"] for p in self.c.chain_pending])
        self.assertEqual(self.git.pushes(), [])

    def test_the_rebase_of_a_max_source_is_capped_at_xhigh(self):  # CHAINEFF1
        self.backlog({**self.source("A", ["scripts/a.py"]), "effort": "max"})
        self.touched = {"scripts/a.py"}
        self.train({"train_ready": [self.mem("A", "1" * 40, ["scripts/a.py"], 1)]})
        rb = next(s for s in json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"]
                  if s["id"] == "ARB")
        self.assertEqual(rb["effort"], "xhigh")
        self.assertTrue(self.text("ARB").startswith(f"@jarvis lane=ARB model=opus effort=xhigh base={ORIGIN}\n"))
        self.assertIn("(CORE + FIX). SMALL (C0).\n", self.text("ARB"))

    def test_member_whose_file_main_changed_gets_rb_lane_train_without_it(self):
        a, b = "1" * 40, "2" * 40
        self.backlog(self.source("A", ["scripts/a.py"]), self.source("B", ["scripts/b.py"]))
        self.touched = {"scripts/a.py"}
        ap = self.train({"train_ready": [self.mem("A", a, ["scripts/a.py"], 1), self.mem("B", b, ["scripts/b.py"], 2)]})
        self.assert_queued(ap, "A", "ARB")
        self.assertEqual(ap["train_open"]["members"], ["B@" + b])
        rb = next(s for s in json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"]
                  if s["id"] == "ARB")
        self.assertEqual((rb["model"], rb["tier"], rb["chain"], rb["approved"]), ("opus", "T2", ["CLREV", "CDX", "INT"], True))
        self.assertNotIn("stack", rb)
        t = self.text("ARB")
        self.assertTrue(t.startswith(f"@jarvis lane=ARB model=opus effort=high base={ORIGIN}\n"))
        self.assertIn(f"git cherry-pick --no-commit {a};", t)
        self.assertIn(RUN, t)
        self.assertIn("conflict table", t)
        self.assertIn("Reviews of a pure rebase may be CLREV only.", t)
        self.assertIn(MAINC[:7], t)
        self.assertIn("build/reports/ARB.md (new)", t)
        self.assertIn('ONE commit "fix(conveyor): ARB rebase A onto main"', t)
        self.assertIsNone(conveyor.check_header(t)[1])

    def test_member_whose_run_line_module_main_changed_gets_rb_lane(self):
        self.backlog(self.source("A", ["scripts/a.py"]))
        self.touched = {"tests/test_mod_b.py"}  # tests.test_mod_b.TestX names the module tests/test_mod_b.py
        ap = self.train({"train_ready": [self.mem("A", "1" * 40, ["scripts/a.py"], 1)]})
        self.assert_queued(ap, "A", "ARB")
        self.assertIsNone(ap.get("train_open"))
        self.assertEqual(self.logs[0], (f"{PARENT}..{ORIGIN}", ["scripts/a.py", "tests/test_mod_a.py", "tests/test_mod_b.py"]))

    def test_untouched_member_boards_as_today(self):
        self.backlog(self.source("A", ["scripts/a.py"]))
        self.touched = {"scripts/other.py"}
        ap = self.train({"train_ready": [self.mem("A", "1" * 40, ["scripts/a.py"], 1)]})
        self.assertEqual(ap["train_open"]["members"], ["A@" + "1" * 40])
        self.assertNotIn("ARB", self.backlog_ids())
        self.assertEqual(self.kinds("rebase_queued") + self.kinds("rebase_bounce"), [])

    def test_second_bounce_pages_no_third_lane(self):
        self.backlog(self.source("A", ["scripts/a.py"]))
        self.touched = {"scripts/a.py"}
        ap = self.train({"train_ready": [self.mem("A", "1" * 40, ["scripts/a.py"], 1)]})
        self.assertIn("ARB", self.backlog_ids())
        ap["train_ready"] = [self.mem("ARB", "3" * 40, ["scripts/a.py"], 2)]  # the rebase lane is stale again
        self.train(ap)
        self.assertEqual(ap["train_ready"], [])
        self.assertNotIn("ARBRB", self.backlog_ids())
        self.assertEqual([(e["src"], e["root"]) for e in self.kinds("rebase_bounce")], [("ARB", "A")])
        self.assertTrue(any("ARB is stale again" in p for p in self.orch()))
        self.assertFalse(any("ARB is stale again" in p for p in self.pending()))
        ap["train_ready"] = [self.mem("A", "4" * 40, ["scripts/a.py"], 3)]  # the source itself bounces again
        self.train(ap)
        self.assertEqual(len(self.kinds("rebase_bounce")), 2)
        self.assertEqual([e["id"] for e in self.kinds("rebase_queued")], ["ARB"])
        self.assertEqual(self.git.pushes(), [])

    def test_stack_checked_as_one_unit(self):
        self.backlog(self.source("A", ["scripts/a.py", "scripts/b.py"]))
        m = self.mem("A", "2" * 40, ["scripts/a.py", "scripts/b.py"], 1)
        m["picks"] = ["1" * 40, "2" * 40]
        self.touched = {"scripts/b.py"}
        ap = self.train({"train_ready": [m]})
        self.assert_queued(ap, "A", "ARB")
        self.assertEqual(len(self.logs), 1)  # one query from the first pick's parent
        self.assertIn(f"git cherry-pick --no-commit {'1' * 40} {'2' * 40};", self.text("ARB"))

    def test_git_failure_member_boards(self):
        self.backlog(self.source("A", ["scripts/a.py"]))
        self.touched = {"scripts/a.py"}
        self.c.cmd = self.git  # rev-list/log unknown to the fake: rc 1, not proof of staleness
        ap = self.train({"train_ready": [self.mem("A", "1" * 40, ["scripts/a.py"], 1)]})
        self.assertEqual(ap["train_open"]["members"], ["A@" + "1" * 40])

    def test_no_run_line_stale_member_refused_and_paged_still_off_train(self):
        self.backlog(self.source("A", ["scripts/a.py"], run="no run here"))
        self.touched = {"scripts/a.py"}
        ap = self.train({"train_ready": [self.mem("A", "1" * 40, ["scripts/a.py"], 1)]})
        self.assertEqual((ap["train_ready"], ap.get("train_open")), ([], None))
        self.assertNotIn("ARB", self.backlog_ids())
        self.assertEqual([e["why"] for e in self.kinds("rebase_refused")], ["no Run line"])
        self.assertTrue(any("no ARB lane" in p for p in self.orch()))
        self.assertFalse(any("no ARB lane" in p for p in self.pending()))

    def test_run_line_file_hostile_bytes_never_raise(self):
        p = self.base / "prompts" / "H.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        rel = "build/conveyor/prompts/H.md"
        for raw in (b"Run: tests.test_x\x00\n", b"Run: tests.test_x \xff\xfe\n",
                    b"Run: tests.test_x\n" + b"a" * conveyor.REBASE_READ_MAX):
            with self.subTest(raw=raw[:24]):
                p.write_bytes(raw)
                self.assertEqual(self.c.run_modules([rel]), ([], None))
        for bad in ("build/conveyor/prompts", "/etc/passwd", "C:/x.md", "../x.md", "missing.md"):
            self.assertEqual(self.c.run_modules([bad]), ([], None))

        def check(value):
            p.write_text(f"Run: tests.test_x {value}\n", encoding="utf-8", errors="surrogatepass")
            got = self.c.run_modules([rel])  # NUL / non-UTF-8 (surrogate) files are skipped, the rest still parse
            self.assertTrue(got == ([], None) if ("\x00" in value or "\ud800" in value or "\udfff" in value)
                            else "tests/test_x.py" in got[0], got)
        adversarial.each(self, adversarial.HOSTILE_TEXT, check)

    def test_hostile_member_fields_never_raise(self):
        self.backlog(self.source("A", ["scripts/a.py"]))
        self.touched = {"scripts/a.py"}
        for picks in ([], ["short"], [None], ["0" * 40]):
            m = self.mem("A", "1" * 40, ["scripts/a.py"], 1)
            m["picks"] = picks
            self.assertEqual(self.c.train_stale(m, ORIGIN, []), [])

    def recorded(self):
        """The whole stale path under an armed audit hook: A stale -> ARB queued, untouched B boards, ARB stale
        again -> bounce, C stale with no Run line -> refused. Returns (git argvs, audit events, files before/after)."""
        for decoy in ("data/jarvis.db", ".jarvis/settings.json", ".env", ".env.local", "build/n6/kpi.db"):
            (self.root / decoy).parent.mkdir(parents=True, exist_ok=True)
            (self.root / decoy).write_bytes(b"decoy")
        self.backlog(self.source("A", ["scripts/a.py"]), self.source("B", ["scripts/b.py"]),
                     self.source("C", ["scripts/c.py"], run="no run here"))
        self.touched, argv, inner = {"scripts/a.py", "scripts/c.py"}, [], self.c.cmd
        self.c.cmd = lambda args, *x, **k: (argv.append(list(args)), inner(args, *x, **k))[1]
        before = {p for p in self.root.rglob("*") if p.is_file()}
        _AUDIT.clear()
        _ARMED[0] = True
        try:
            ap = self.train({"train_ready": [self.mem("A", "1" * 40, ["scripts/a.py"], 1),
                                             self.mem("C", "5" * 40, ["scripts/c.py"], 3)]})
            ap["train_ready"] = [self.mem("ARB", "3" * 40, ["scripts/a.py"], 4)]
            self.train(ap)
            ap["train_ready"] = [self.mem("B", "2" * 40, ["scripts/b.py"], 2)]
            self.train(ap)  # an open train is built last: it holds the gate until it lands
        finally:
            _ARMED[0] = False
        self.assertEqual(ap["train_open"]["members"], ["B@" + "2" * 40])
        self.assertEqual(([e["id"] for e in self.kinds("rebase_queued")], len(self.kinds("rebase_bounce")),
                          len(self.kinds("rebase_refused"))), (["ARB"], 1, 1))  # every branch of the gate ran
        return argv, list(_AUDIT), before, {p for p in self.root.rglob("*") if p.is_file()}

    def verbs(self, argv):
        n = len(self.PIN)
        return [a[n] if tuple(a[:n]) == self.PIN and len(a) > n else a[0] for a in argv]

    def test_neg_no_network(self):
        argv, audit, _, _ = self.recorded()
        net = {"socket.connect", "socket.getaddrinfo", "socket.bind", "urllib.Request", "subprocess.Popen",
               "os.system", "os.startfile"}
        self.assertEqual([e for e in audit if e[0] in net], [])
        self.assertEqual(set(self.verbs(argv)) & {"fetch", "pull", "push", "ls-remote", "clone", "remote"}, set())

    def test_neg_no_push(self):
        argv, _, _, _ = self.recorded()
        self.assertEqual(self.git.pushes(), [])
        self.assertEqual([a for a in argv if "push" in a], [])

    def test_neg_no_deletion(self):
        argv, audit, before, after = self.recorded()
        self.assertEqual([e for e in audit if e[0] in ("os.remove", "os.rmdir", "shutil.rmtree")], [])
        self.assertEqual(before - after, set())
        self.assertEqual(set(self.verbs(argv)) & {"rm", "clean", "reset", "restore", "stash", "update-ref"}, set())
        self.assertEqual([a for a in argv if {"-D", "-d", "--delete", "remove", "prune"} & set(a)], [])

    def test_neg_protected_paths_never_opened(self):
        _, audit, _, _ = self.recorded()
        self.assertTrue(any(e[0] == "open" for e in audit))  # the hook does see this path's file opens
        self.assertEqual([e for e in audit if e[0] == "sqlite3.connect"], [])
        self.assertEqual([e for e in audit if any(PROTECTED.search(p) for p in e[1])], [])
        self.assertTrue(PROTECTED.search(str(self.root / "data" / "jarvis.db")))  # the pattern itself bites
        self.assertTrue(PROTECTED.search(str(Path.home() / ".jarvis" / "x")))
        self.assertTrue(PROTECTED.search(str(self.root / "data" / "x.json")))
        self.assertFalse(PROTECTED.search(str(self.root / "AppData" / "build" / "x.json")))

    def test_neg_temp_repos_only(self):
        _, audit, _, _ = self.recorded()
        tmp, root = Path(tempfile.gettempdir()).resolve(), self.root.resolve()
        self.assertTrue(root.is_relative_to(tmp))
        touched = [p for e in audit if e[0] != "sqlite3.connect" for p in e[1]  # a lazy import only reads code
                   if e[2] or not p.endswith((".py", ".pyc", ".pyd"))]
        self.assertTrue(touched)
        self.assertEqual([p for p in touched if not Path(p).resolve().is_relative_to(root)], [])


NEW = "9" * 40  # the replayed commit
OLD = "1" * 40  # the member's reviewed pick


class FakeProcs:
    """The process table: pid -> start time. A run is ended only when both match."""

    def __init__(self):
        self.live, self.ended, self.held = {}, [], {}  # held: ended, but an open handle still answers for it

    def tree(self):
        return {p: (1, "python.exe") for p in self.live}

    def created(self, pid):
        if pid not in self.live and pid not in self.held:
            raise OSError("gone")
        return self.live.get(pid, self.held.get(pid))

    def terminate(self, pid, born):
        if pid not in self.live:
            raise OSError("gone")
        if self.live[pid] != born:
            return False
        self.live.pop(pid)
        self.ended.append(pid)
        return True


# what test_parallel.py prints for a green and for a red run
GREEN = "Ran 4 tests in 0.1s wall (skipped=0, failures=0, errors=0)"
GREEN_LOG = f"1 modules, 4 tests discovered\n\n{GREEN}\nOK\n"
RED_ID = "tests.test_mod_a.T.test_x"
RED_LOG = f"FAIL: test_x ({RED_ID})\n\nRan 4 tests in 0.1s wall (skipped=0, failures=1, errors=0)\nFAILED\n"


class TestRebaseAuto(TestRebaseGate):
    """STACKAUTO1: before an RB lane, a model-free replay of the picks onto origin/main in a temp worktree."""

    def setUp(self):
        super().setUp()
        self.wt = str(self.c.root / ".claude" / "worktrees" / "A-auto")
        self.pick_rc, self.test_rc, self.test_raise, self.new, self.diffs, self.calls = 0, 0, None, [NEW], {}, []
        self.hold, self.log_text, self.rm_rc, self.branch_rc = False, None, 0, 0
        self.runs, self.pid, self.killed = [], 4000, []
        self.procs = self.c.procs = FakeProcs()
        self.c.popen = self.popen
        inner = self.c.cmd

        def cmd(args, *x, **k):  # the replay's git and test runs; everything else as TestRebaseGate fakes it
            a = list(args)
            self.calls.append(a)
            auto = any("-auto" in str(p) for p in a)  # a replay's worktree, whatever its member
            if "worktree" in a and ("add" in a or "remove" in a):
                return (self.rm_rc if "remove" in a else 0), ""
            if auto and "cherry-pick" in a:
                return self.pick_rc, "CONFLICT (content)" if self.pick_rc else ""
            if auto and "rev-list" in a:
                return 0, "".join(s + "\n" for s in self.new)
            if "diff-tree" in a:
                return 0, self.diffs.get(a[-1], "diff --git a/x b/x\n+x\n")
            if a[:2] == ["git", "branch"]:
                return self.branch_rc, ""
            return inner(args, *x, **k)
        self.c.cmd = cmd

    def popen(self, argv, **k):
        """The run's wrapper: it writes the log and, unless the test holds the run open, the exit code."""
        self.runs.append((argv, k))
        if self.test_raise:
            raise self.test_raise
        self.pid += 1
        pid, self.procs.live[self.pid] = self.pid, 7000 + self.pid
        text = self.log_text
        if text is None:
            text = RED_LOG if self.test_rc else GREEN_LOG
        k["stdout"].write(text.encode())
        if not self.hold:
            Path(argv[4]).write_text(str(self.test_rc))

        def kill():
            self.killed.append(pid)
            self.procs.live.pop(pid)
        return types.SimpleNamespace(pid=pid, kill=kill)

    def one(self, ap, lanes=None):
        """One pass, in the order of chain_walk and chain_train."""
        self.c.chain_pending = []
        self.c.rebase_tick(ap)
        self.c.chain_train(lanes or {}, ap, set())
        return ap

    def train(self, ap, lanes=None):
        """Passes until the test run that this pass started has been read (or is held open by the test)."""
        self.c.chain_train(lanes or {}, ap, set())
        while ap.get("rebase_run") and not self.hold:
            self.one(ap, lanes)
        return ap

    def stale(self, run=RUN, src="A"):
        self.backlog(self.source(src, ["scripts/a.py"], run=run))
        self.wt = str(self.c.root / ".claude" / "worktrees" / f"{src}-auto")
        self.touched = {"scripts/a.py"}
        return {"train_ready": [self.mem(src, OLD, ["scripts/a.py"], 1)]}

    def assert_skipped(self, ap, why):
        self.assert_queued(ap, "A", "ARB")
        self.assertEqual([e["why"] for e in self.kinds("rebase_auto_skipped")], [why])
        self.assertEqual(self.kinds("rebase_auto"), [])

    def removes(self):
        return [a for a in self.calls if "worktree" in a and "remove" in a]

    def test_neg_conflict_falls_back_to_rb_lane(self):
        self.pick_rc = 1
        ap = self.train(self.stale())
        self.assert_skipped(ap, "cherry-pick conflict rc=1")
        self.assertFalse([a for a in self.calls if a[0] == sys.executable])  # no test run after a conflict
        self.assertEqual(self.runs, [])

    def test_neg_patch_id_change_falls_back(self):
        self.diffs[NEW] = "diff --git a/x b/x\n+y\n"  # the replay changed the pick's content
        ap = self.train(self.stale())
        self.assert_skipped(ap, "patch-id changed")
        self.assertFalse([a for a in self.calls if a[0] == sys.executable])
        self.assertEqual(self.runs, [])

    def test_neg_red_tests_fall_back(self):
        self.test_rc = 1
        ap = self.train(self.stale())
        self.assert_skipped(ap, "tests red rc=1: " + RED_ID)
        self.assertFalse([a for a in self.calls if a[:2] == ["git", "branch"]])
        run = self.runs[0][0][5:]
        self.assertEqual(run[0], sys.executable)
        self.assertEqual(run[1:], [str(Path(self.wt) / "scripts" / "test_parallel.py"),
                                   "tests.test_mod_a", "tests.test_mod_b"])  # the Run line's modules, in the worktree
        self.assertEqual(self.c.auto_state()["rebase_run"]["limit"], conveyor.REBASE_AUTO_TEST_S)

    def test_replayed_member_gathers_then_boards_with_its_replayed_pick(self):
        """CONVPACK1: STACKAUTO1 and TRAINBATCH1 in one chain_train: the replay runs once, the replayed
        member keeps its new pick through the gather wait and boards with it when the window closes."""
        inner = self.c.cmd

        def cmd(args, *x, **k):  # the replayed pick sits on origin/main, so nothing landed after its parent
            a = list(args)
            if "--parents" in a and a[-1] == NEW:
                return 0, f"{NEW} {ORIGIN}\n"
            if "log" in a and any(str(p).startswith(ORIGIN + "..") for p in a):
                return 0, ""
            return inner(args, *x, **k)
        self.c.cmd = cmd
        ap = self.stale()
        ap["train_ready"][0]["at"] = self.t
        ap["chain_slices"] = [{"id": "CLREV-X"}]
        lanes = {"CLREV-X": {"status": None}}  # a chain review still running: a train of one waits
        self.c.chain_pending = []
        self.c.chain_train(dict(lanes), ap, set())  # PASSBLOCK1: starts the test run, a later pass reads it
        self.c.rebase_tick(ap)
        for _ in range(2):  # the second pass must not replay it again
            self.c.chain_train(dict(lanes), ap, set())
            self.assertFalse(ap.get("train_open"))
            self.assertEqual([(m["key"], m["picks"]) for m in ap["train_ready"]], [("A@" + OLD, [NEW])])
        self.assertEqual([e["keys"] for e in self.kinds("train_gather")][:1], [["A@" + OLD]])
        self.t += conveyor.TRAIN_GATHER_S + 1
        self.c.chain_train(dict(lanes), ap, set())
        self.assertEqual(ap["train_open"]["members"], ["A@" + OLD])
        self.assertIn(NEW, (self.root / "build/conveyor/prompts" / f"{ap['train_open']['id']}.md").read_text("utf-8"))
        self.assertEqual(len(self.kinds("rebase_auto")), 1)
        self.assertEqual(self.kinds("rebase_auto_skipped"), [])

    def test_neg_no_run_line_falls_back(self):
        ap = self.train(self.stale(run="no run here"))
        self.assertEqual((ap["train_ready"], ap.get("train_open")), ([], None))
        self.assertEqual([e["why"] for e in self.kinds("rebase_refused")], ["no Run line"])
        self.assertEqual([e["why"] for e in self.kinds("rebase_auto_skipped")], ["no Run line"])
        self.assertFalse([a for a in self.calls if "worktree" in a])  # no worktree without a Run line

    def test_neg_worktree_removed_on_every_path(self):
        import subprocess
        cases = (("pick_rc", 1), ("diffs", {NEW: "diff --git a/x b/x\n+y\n"}), ("test_rc", 1),
                 ("test_raise", subprocess.TimeoutExpired("python", 600)), ("new", []), (None, None))
        for i, (attr, value) in enumerate(cases):  # a new source each: its own key and worktree
            with self.subTest(attr=attr):
                self.pick_rc, self.test_rc, self.test_raise, self.new, self.diffs, self.calls = \
                    0, 0, None, [NEW], {}, []
                if attr:
                    setattr(self, attr, value)
                self.train(self.stale(src="ABCDEF"[i]))
                adds = [a for a in self.calls if "worktree" in a and "add" in a]
                self.assertEqual(len(adds), 1)
                self.assertEqual(self.removes(), [["git", "worktree", "remove", "--force", self.wt]])
                self.assertEqual(len(self.kinds("rebase_auto") + self.kinds("rebase_auto_skipped")), i + 1)
        self.assertEqual(len(self.kinds("rebase_auto")), 1)  # the last case is the clean one
        self.assertEqual([e["why"].split(" ")[0] for e in self.kinds("rebase_auto_skipped")],
                         ["cherry-pick", "patch-id", "tests", "TimeoutExpired:", "replayed"])
        self.assertEqual(self.git.pushes(), [])

    def test_neg_one_try_per_main_sha(self):
        self.pick_rc = 1
        ap = self.train(self.stale())
        self.assertEqual(ap["rebase_auto"], {"A@" + OLD: ORIGIN})
        self.stale()  # the RB row and its bounce record gone, so the gate reaches the auto try again
        ap.pop("rebase")
        (self.base / "prompts" / "ARB.md").unlink()
        ap["train_ready"] = [self.mem("A", OLD, ["scripts/a.py"], 2)]  # the same member, still the same main
        self.train(ap)
        self.assertEqual([e["why"] for e in self.kinds("rebase_auto_skipped")],
                         ["cherry-pick conflict rc=1", "already tried on this main"])
        self.assertEqual(len([a for a in self.calls if "worktree" in a and "add" in a]), 1)
        for src in ("INT-TRAIN1", "CLREV-A", "CDX-A"):  # review/integration rows never replay
            self.assertFalse(self.c.rebase_auto({"src": src, "key": src + "@" + OLD, "picks": [OLD]},
                                                ORIGIN, ["tests/test_mod_a.py"], {}))
        self.assertEqual(self.kinds("rebase_auto_skipped")[-1]["why"], "not a source row")
        self.assertEqual(len([a for a in self.calls if "worktree" in a and "add" in a]), 1)

    def test_clean_replay_replaces_picks_and_keeps_key(self):
        ap = self.train(self.stale())
        self.assertEqual(ap["train_open"]["members"], ["A@" + OLD])  # same key: reviews carry over
        m = next(m for m in ap["train_ready"] if m["src"] == "A")
        self.assertEqual((m["key"], m["sha"], m["picks"]), ("A@" + OLD, OLD, [NEW]))
        ev = self.kinds("rebase_auto")
        self.assertEqual([(e["key"], e["old"], e["new"], e["main"], e["tests"]) for e in ev],
                         [("A@" + OLD, [OLD], [NEW], ORIGIN, GREEN)])
        self.assertNotIn("ARB", self.backlog_ids())
        self.assertEqual(self.kinds("rebase_queued") + self.kinds("rebase_auto_skipped"), [])
        self.assertIn(["git", "branch", f"rebase-auto/A-{ORIGIN[:12]}", NEW], self.calls)
        self.assertEqual(self.removes(), [["git", "worktree", "remove", "--force", self.wt]])
        self.assertEqual(self.git.pushes(), [])


class TestRebaseRun(TestRebaseAuto):
    """PASSBLOCK1: the test run of a clean replay is a child of its own; a pass starts it, a later pass reads it."""
    LIMIT = conveyor.REBASE_AUTO_TEST_S
    KEY = "A@" + OLD

    def open_run(self, **k):
        self.hold = True
        return self.train(self.stale(**k))

    def mine(self, ap, src="A"):
        return next(m for m in ap["train_ready"] if m["src"] == src)

    def end(self, rc=0):
        """The held run ends by itself with this exit code."""
        self.hold = False
        if rc:
            Path(self.runs[-1][0][4][:-3]).write_text(RED_LOG)
        Path(self.runs[-1][0][4]).write_text(str(rc))
        self.procs.live.clear()

    def replayed_is_fresh(self):
        """The replayed pick sits on origin/main, so nothing landed after its parent."""
        inner = self.c.cmd

        def cmd(args, *x, **k):
            a = list(args)
            if "--parents" in a and a[-1] == NEW:
                return 0, f"{NEW} {ORIGIN}\n"
            if "log" in a and any(str(p).startswith(ORIGIN + "..") for p in a):
                return 0, ""
            return inner(args, *x, **k)
        self.c.cmd = cmd

    def whys(self, kind="rebase_auto_skipped"):
        return [e["why"] for e in self.kinds(kind)]

    def test_neg_member_with_open_rebase_run_is_in_no_train(self):
        ap = self.open_run()
        rec = self.c.auto_state()["rebase_run"]  # on disk at once, not only in this pass's memory
        self.assertEqual(rec, ap["rebase_run"])
        self.assertEqual((rec["key"], rec["main"], rec["pid"], rec["born"], rec["limit"], rec["started"]),
                         (self.KEY, ORIGIN, 4001, 11001, self.LIMIT, self.t))
        self.assertEqual(self.runs[0][0][4], rec["log"] + ".rc")
        self.assertEqual(Path(rec["log"]).parent, self.base / "rebase-auto")
        for _ in range(3):
            self.t += 60
            self.one(ap)
            self.assertIsNone(ap.get("train_open"))
            self.assertEqual([(m["key"], m["picks"]) for m in ap["train_ready"]], [(self.KEY, [OLD])])
        self.assertEqual((len(self.runs), self.procs.ended, self.kinds("train_queued")), (1, [], []))
        self.assertEqual(self.kinds("rebase_auto") + self.kinds("rebase_auto_skipped") + self.kinds("rebase_queued"), [])
        self.assertEqual(self.removes(), [])  # its worktree is in use

    def test_open_rebase_run_does_not_hold_other_members(self):
        self.hold = True
        ap = self.stale()
        self.backlog(self.source("A", ["scripts/a.py"]), self.source("B", ["scripts/b.py"]))
        ap["train_ready"].append(self.mem("B", "2" * 40, ["scripts/b.py"], 2))
        self.train(ap)
        self.assertEqual(ap["train_open"]["members"], ["B@" + "2" * 40])
        self.assertEqual(self.mine(ap)["picks"], [OLD])
        self.assertEqual(ap["rebase_run"]["key"], self.KEY)

    def test_neg_red_run_is_a_skip(self):
        ap = self.open_run()
        self.end(1)
        self.one(ap)
        self.assert_skipped(ap, "tests red rc=1: " + RED_ID)
        self.assertNotIn("rebase_run", ap)
        self.assertEqual(self.removes(), [["git", "worktree", "remove", "--force", self.wt]])

    def test_green_run_gives_todays_result(self):
        ap = self.open_run()
        self.end()
        self.one(ap)
        self.assertEqual(ap["train_open"]["members"], [self.KEY])
        m = self.mine(ap)
        self.assertEqual((m["key"], m["sha"], m["picks"], "untested" in m), (self.KEY, OLD, [NEW], False))
        self.assertEqual([(e["key"], e["old"], e["new"], e["main"], e["tests"]) for e in self.kinds("rebase_auto")],
                         [(self.KEY, [OLD], [NEW], ORIGIN, GREEN)])
        self.assertIn(["git", "branch", f"rebase-auto/A-{ORIGIN[:12]}", NEW], self.calls)
        self.assertEqual(self.kinds("rebase_queued") + self.kinds("rebase_auto_skipped")
                         + self.kinds("rebase_auto_untested"), [])
        self.assertNotIn("rebase_run", ap)

    def test_timed_out_run_rides_untested_and_says_so(self):
        ap = self.open_run()
        self.t += self.LIMIT - 1
        self.one(ap)
        self.assertEqual((self.procs.ended, ap.get("train_open")), ([], None))
        self.t += 1
        self.one(ap)
        self.assertEqual(self.procs.ended, [4001])
        self.assertEqual(ap["train_open"]["members"], [self.KEY])
        self.assertEqual((self.mine(ap)["picks"], self.mine(ap)["untested"]), ([NEW], True))
        self.assertEqual([(e["key"], e["new"], e["tests"]) for e in self.kinds("rebase_auto_untested")],
                         [(self.KEY, [NEW], "time limit 600 s, no red test")])
        self.assertEqual(self.kinds("rebase_auto") + self.kinds("rebase_auto_skipped"), [])
        self.assertEqual(self.removes(), [["git", "worktree", "remove", "--force", self.wt]])

    def red_train(self, ap):
        tid = ap["train_open"]["id"]
        self.hold = False
        self.c.chain_pending = []
        self.c.chain_train({tid: {"finished": True, "status": "BLOCKED"}}, ap, set())
        return ap

    def test_neg_untested_member_of_a_red_train_goes_to_rebase(self):
        self.replayed_is_fresh()
        ap = self.open_run()
        self.t += self.LIMIT
        self.one(ap)
        self.red_train(ap)
        self.one(ap)
        self.assertIn("ARB", self.backlog_ids())
        self.assertEqual([m["src"] for m in ap["train_ready"]], [])
        self.assertIsNone(ap.get("train_open"))
        self.assertEqual((len(self.kinds("rebase_queued")), len(self.runs)), (1, 1))  # no second auto replay
        self.assertIn("its untested auto replay stood in a red train",
                      (self.base / "prompts" / "ARB.md").read_text("utf-8"))

    def test_neg_untested_member_leaves_a_red_train_of_two_and_the_other_stays(self):
        self.replayed_is_fresh()
        self.hold = True
        ap = self.stale()
        self.backlog(self.source("A", ["scripts/a.py"]), self.source("B", ["scripts/b.py"]))
        self.train(ap)
        ap["train_ready"].append(self.mem("B", "2" * 40, ["scripts/b.py"], 2))
        self.t += self.LIMIT
        self.one(ap)
        self.assertEqual(sorted(ap["train_open"]["members"]), [self.KEY, "B@" + "2" * 40])
        self.red_train(ap)
        self.one(ap)
        self.assertIn("ARB", self.backlog_ids())
        self.assertNotIn("BRB", self.backlog_ids())
        self.assertNotIn("A", [m["src"] for m in ap["train_ready"]])

    def test_tested_member_of_a_red_train_gets_no_rebase_lane(self):
        self.replayed_is_fresh()
        ap = self.train(self.stale())
        self.red_train(ap)
        self.one(ap)
        self.assertNotIn("ARB", self.backlog_ids())

    def test_neg_result_for_old_main_is_thrown_away(self):
        ap = self.open_run()
        new_main = "8" * 40
        self.git.origin = new_main
        self.one(ap)
        self.assertEqual(self.procs.ended, [4001])
        self.assertIsNone(ap.get("train_open"))
        self.assertEqual(self.whys("rebase_auto_dropped"), ["main moved"])
        self.assertEqual(self.mine(ap)["picks"], [OLD])
        self.assertEqual((self.kinds("rebase_auto"), self.kinds("rebase_queued")), ([], []))
        self.assertEqual((len(self.runs), ap["rebase_run"]["main"]), (2, new_main))  # tried under the new main

    def test_neg_finished_result_for_another_main_is_not_taken(self):
        for bad in ({"main": "8" * 40}, {"key": "B@" + OLD}, {"state": "passed"}, {"state": None}, {"new": []}):
            with self.subTest(bad=str(bad)[:80]):
                self.tearDown()
                self.setUp()
                ap = self.open_run()
                rec = ap.pop("rebase_run")
                self.mine(ap)["rebased"] = {**rec, "state": "green", "why": "", "tests": "", **bad}
                self.c.chain_train({}, ap, set())
                self.assertEqual(self.whys("rebase_auto_dropped"), ["the result is not for this main"])
                self.assertEqual(self.kinds("rebase_auto"), [])
                self.assertIsNone(ap.get("train_open"))
                self.assertNotIn("rebased", self.mine(ap) if ap["train_ready"] else {})

    def test_neg_foreign_pid_is_never_ended(self):
        for case in ("before the limit", "limit", "main moved", "member left"):
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                ap = self.open_run()
                self.procs.live[4001] = 99  # the pid now belongs to another process
                if case == "before the limit":
                    self.one(ap)
                    self.assert_skipped(ap, "the run ended without a result")  # not kept open by a stranger
                    continue
                if case == "limit":
                    self.t += self.LIMIT * 2
                elif case == "main moved":
                    self.git.origin = "8" * 40
                else:
                    ap["train_ready"] = []
                self.one(ap)
                self.assertEqual((self.procs.ended, self.procs.live.get(4001)), ([], 99))
                self.assertNotEqual((ap.get("rebase_run") or {}).get("pid"), 4001)
                self.assertEqual(self.kinds("rebase_auto") + self.kinds("rebase_auto_untested"), [])

    def test_neg_restart_without_result_is_no_pass(self):
        ap = self.open_run()
        self.procs.live.clear()
        self.c.rebase_proc = None
        self.assertTrue(self.c.write_atomic(self.c.auto_file, json.dumps({"since": 0, **ap})))
        ap = self.c.auto_state()  # what a restarted conveyor reads
        self.one(ap)
        self.assert_skipped(ap, "the run ended without a result")
        self.assertEqual(self.kinds("rebase_auto") + self.kinds("rebase_auto_untested"), [])

    def test_neg_ended_run_whose_handle_is_still_held_is_not_running(self):
        """The conveyor's own Popen keeps the handle: Windows still gives the start time of the ended process."""
        ap = self.open_run()
        self.procs.held = dict(self.procs.live)
        self.procs.live.clear()
        self.one(ap)
        self.assert_skipped(ap, "the run ended without a result")

    def test_ended_run_of_a_member_that_left_frees_the_slot(self):
        ap = self.open_run()
        ap["train_ready"] = []
        self.procs.live.clear()
        self.c.rebase_tick(ap)
        self.assertEqual((self.procs.ended, "rebase_run" in ap), ([], False))
        self.assertEqual(self.whys("rebase_auto_dropped"), ["the member left the train"])

    # ---- one run at a time, the record ----------------------------------
    def test_second_stale_member_waits_for_the_first_run(self):
        self.hold = True
        ap = self.stale()
        self.backlog(self.source("A", ["scripts/a.py"]), self.source("B", ["scripts/a.py"]))
        ap["train_ready"].append(self.mem("B", "2" * 40, ["scripts/a.py"], 2))
        for _ in range(3):
            self.one(ap)
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(list(ap["rebase_auto"]), [self.KEY])
        self.assertEqual([m["src"] for m in ap["train_ready"]], ["A", "B"])
        self.assertEqual(self.kinds("rebase_queued"), [])

    def test_neg_malformed_record_is_dropped_and_ends_nothing(self):
        out = str(self.base / "x.log")
        for bad in ({"key": 1}, {"src": None}, {"main": "x"}, {"pid": True}, {"pid": 0}, {"pid": 2 ** 32}, {"born": True},
                    {"born": -1}, {"born": 2 ** 63}, {"started": True}, {"started": "1"}, {"limit": False}, {"limit": 1e12},
                    {"new": []}, {"new": "9" * 40}, {"new": ["x"]}, {"wt": "../A-auto"}, {"wt": "main"}, {"log": out},
                    {"log": 5}, {"src": "B"}, {"src": "A\0"}, {"src": ""}, {"src": "A", "wt": "B-auto"}, {"started": 1.0},
                    {"wt": "A-auto-auto"}, {"wt": "A-autoX-auto"}, {"wt": "A-auto-000000000000"}, {"src": "", "wt": "-auto"},
                    *({"log": str(self.base / "rebase-auto" / n)} for n in
                      ("\0", "a\0.log", "A.log\0", "\ud800.log", "A.log:x", "NUL", "..", "", "*.log"))):
            with self.subTest(bad=str(bad)[:80]):
                self.tearDown()
                self.setUp()
                ap = self.open_run()
                ap["rebase_run"] = {**ap["rebase_run"], **bad}
                self.t += self.LIMIT * 2
                self.c.rebase_tick(ap)
                self.assertNotIn("rebase_run", ap)
                self.assertEqual(self.whys("rebase_auto_dropped"), ["unreadable run record"])
                self.assertEqual((self.procs.ended, self.removes(), "rebased" in self.mine(ap)), ([], [], False))

    def test_run_of_a_member_that_left_is_ended(self):
        ap = self.open_run()
        ap["train_ready"] = []
        self.c.rebase_tick(ap)
        self.assertEqual((self.procs.ended, "rebase_run" in ap), ([4001], False))
        self.assertEqual(self.whys("rebase_auto_dropped"), ["the member left the train"])

    def test_neg_start_time_in_the_future_does_not_keep_a_run_open(self):
        for step, bad, open_ in ((self.LIMIT, {}, False), (1, {"mono": None}, False), (1, {"mono": "1"}, False),
                                 (-1, {}, False), (self.LIMIT - 1, {}, True)):  # only a young monotonic age keeps it
            with self.subTest(step=step, bad=bad):
                self.tearDown()
                self.setUp()
                self.c.mono = lambda: 100.0
                ap = self.open_run()
                ap["rebase_run"].update(bad)
                self.t -= 5000
                self.c.mono = lambda: 100.0 + step
                self.one(ap)
                self.assertEqual((self.procs.ended, "rebase_run" in ap), ([] if open_ else [4001], open_))

    def test_run_is_on_disk_before_it_starts(self):
        seen, inner = [], self.c.popen
        self.c.popen = lambda argv, **k: seen.append(self.c.auto_state()["rebase_run"]) or inner(argv, **k)
        ap = self.open_run()
        self.assertEqual(seen, [{**ap["rebase_run"], "pid": None, "born": None}])
        ap["rebase_run"] = dict(seen[0])  # the pass stopped right after the start
        self.one(ap)
        self.assertEqual((ap["rebase_run"], len(self.runs), self.removes()), (seen[0], 1, []))
        self.past_limit(ap)
        self.assert_skipped(ap, "the run ended without a result")

    def test_neg_reserved_run_past_its_limit_is_a_skip_whatever_its_log_holds(self):
        """CONVLAND1FIX: nobody can say that the process of a record without a pid has ended, so it rides no train."""
        for name, log in (("unfinished", "9 modules, 40 tests discovered\r\n"), ("missing", None),
                          ("green", GREEN_LOG)):
            with self.subTest(log=name):
                self.tearDown()
                self.setUp()
                ap = self.open_run()
                rec = ap["rebase_run"] = {**ap["rebase_run"], "pid": None, "born": None}
                path = Path(rec["log"])
                path.unlink(missing_ok=True)
                if log is not None:
                    path.write_bytes(log.encode())
                self.t += self.LIMIT - 1
                self.one(ap)  # under its limit it stays open
                self.assertEqual((ap["rebase_run"], ap.get("train_open"), self.whys(), self.kinds("rebase_queued")),
                                 (rec, None, [], []))
                self.t += 1
                self.one(ap)
                self.assert_skipped(ap, "the run ended without a result")
                self.assertEqual((ap.get("train_open"), self.kinds("train_queued"), self.kinds("rebase_auto_untested")),
                                 (None, [], []))
                self.assertEqual((list(self.procs.live), self.procs.ended), ([4001], []))  # its runner is alive

    def test_neg_run_that_was_not_reserved_does_not_start(self):
        inner = self.c.write_atomic
        self.c.write_atomic = lambda path, text: '"rebase_run"' not in text and inner(path, text)
        ap = self.train(self.stale())
        self.assertEqual(self.runs, [])
        self.assert_skipped(ap, "OSError: the run record was not reserved")

    def test_save_in_the_middle_of_a_pass_keeps_what_the_pass_settled(self):
        ap = self.open_run()
        self.touched = {"scripts/a.py", "scripts/b.py"}
        self.backlog(self.source("A", ["scripts/a.py"]), self.source("B", ["scripts/b.py"]))
        ap["train_ready"].append(self.mem("B", "2" * 40, ["scripts/b.py"], 2))
        self.assertTrue(self.c.write_atomic(self.c.auto_file, json.dumps({"since": 0, **ap})))
        self.end(1)
        os.makedirs(os.path.join(self.wt, ".git"))
        self.hold, self.rm_rc = True, 255  # A's run was red, its worktree is still there; B's run starts
        self.one(ap)
        disk = self.c.auto_state()
        self.assertEqual((disk["rebase_run"]["src"], list(disk["rebase_wt"])), ("B", ["A-auto"]))
        self.assertEqual([m.get("rebased", {}).get("state") for m in disk["train_ready"]], ["skip", None])

    def test_neg_outcome_of_an_earlier_pass_is_not_saved_again(self):
        ap = self.open_run()
        self.end(1)
        self.c.rebase_tick(ap)
        self.assertEqual(self.mine(ap).pop("rebased")["state"], "skip")  # taken: the member has no outcome now
        self.c.rebase_tick(ap)  # the next pass of the same process settles nothing
        self.assertNotIn("rebased", self.mine(self.c.rebase_disk(ap, json.loads(json.dumps(ap)))))

    def test_neg_result_for_another_run_line_is_not_taken(self):
        ap = self.open_run()
        self.end()
        self.backlog(self.source("A", ["scripts/a.py"], run=RUN.replace("test_mod_a", "test_mod_c")))
        self.one(ap)
        self.assertEqual(self.whys("rebase_auto_dropped"), ["the result is for other test modules"])
        self.assert_skipped(ap, "already tried on this main")

    def test_branch_that_is_there_counts_only_at_the_same_commit(self):
        for got, taken in (((0, NEW + "\n"), True), ((0, OLD + "\n"), False), ((1, NEW), False), ((1, ""), False)):
            with self.subTest(got=got):
                self.tearDown()
                self.setUp()
                ap, inner, self.branch_rc = self.open_run(), self.c.cmd, 128
                self.end()
                ref = ["--verify", "--quiet", f"refs/heads/rebase-auto/A-{ORIGIN[:12]}"]
                self.c.cmd = lambda a, *x, **k: got if list(a)[-3:] == ref else inner(a, *x, **k)
                self.one(ap)
                self.assertEqual((len(self.kinds("rebase_auto")), self.whys()),
                                 (1, []) if taken else (0, ["git branch rc=128"]))

    # ---- what the run left behind ----------------------------------------
    def past_limit(self, ap):
        self.t += self.LIMIT
        self.one(ap)
        return ap

    def test_neg_red_test_before_the_limit_is_a_skip(self):
        for line, named in (
                ("FAIL: test_x (tests.test_a.T.test_x)", ": tests.test_a.T.test_x"),
                ("ERROR: test_x (tests.test_a.T)", ": tests.test_a.T"), ("PROBLEM: no tests", ""),
                ("===== FAILED tests.test_a", ""), ("===== FAILED: test_a.T (exit 1) python", ": test_a.T"),
                ("tests.test_a.T.test_x: FAIL alone", ": tests.test_a.T.test_x"),
                ("TIMEOUT: test_a.T after 120s; last test line: none", ": test_a.T"),
                ("kayıt eskidi: test_b: 1.0s -> 9.0sTIMEOUT: test_a.T after 120s; last test line: none", ": test_a.T"),
                ("NOT ACCOUNTED: test_a: ran 1 of 2", ""),
                ("MISMATCH: the units differ from the discovered set (1 vs 2)", ""),
                ("TRIPWIRE: data/jarvis.db* changed", "")):
            with self.subTest(line=line):
                self.tearDown()
                self.setUp()
                self.log_text = f"start\r\n{line}\r\n"
                self.assert_skipped(self.past_limit(self.open_run()), "tests red before the time limit" + named)

    def test_lines_of_a_run_with_no_red_test_still_ride_untested(self):
        self.log_text = ("9 modules, 40 tests discovered\r\nwaiting for a free test worker token (machine budget 4)\r\n"
                         "kayıt eskidi: test_a.TIMEOUT: 1.0s -> 9.0s\r\nWARNING: load-sensitive list: 0 ids\r\n")
        self.assertTrue(self.mine(self.past_limit(self.open_run()))["untested"])

    def test_real_test_parallel_timeout_line_is_red(self):
        """The line as run_unit itself prints it, before any other unit has ended."""
        from scripts import test_parallel
        out = io.StringIO()
        proc = mock.Mock(pid=1, returncode=1, stdout=io.BytesIO(), stderr=io.BytesIO(), poll=lambda: None)
        unit = test_parallel.Unit("test_a", ["T"], ["tests.test_a.T.test_x"], 1.0, False)
        with contextlib.redirect_stdout(out), mock.patch.object(test_parallel.subprocess, "Popen", return_value=proc), \
                mock.patch.object(test_parallel.subprocess, "run"), \
                mock.patch.object(test_parallel, "unit_timeout", return_value=0.0), \
                mock.patch.object(test_parallel.os, "killpg", create=True):
            self.assertFalse(test_parallel.run_unit(sys.executable, unit, {}, None).ok)
        self.assertRegex(out.getvalue(), conveyor.REBASE_RED_RE)

    def test_neg_log_that_cannot_be_read_is_no_untested_ride(self):
        ap = self.open_run()
        os.truncate(ap["rebase_run"]["log"], conveyor.REBASE_LOG_MAX + 1)
        self.assert_skipped(self.past_limit(ap), "time limit, run log unreadable")
        self.tearDown()
        self.setUp()
        ap = self.open_run()
        os.remove(ap["rebase_run"]["log"])
        self.assert_skipped(self.past_limit(ap), "time limit, run log unreadable")

    def test_neg_odd_exit_code_file_is_no_pass(self):
        for raw in (b"", b"0 0", b"zero", b"\xff\xfe0", b"0" * 40, b"\x00", b"+0"):
            with self.subTest(raw=raw[:20]):
                self.tearDown()
                self.setUp()
                ap = self.open_run()
                Path(ap["rebase_run"]["log"] + ".rc").write_bytes(raw)
                self.procs.live.clear()
                self.one(ap)
                self.assert_skipped(ap, "no clean result rc=unreadable, no failing test named")

    def test_locked_exit_code_file_is_read_again_then_a_skip(self):
        ap = self.open_run()
        os.mkdir(ap["rebase_run"]["log"] + ".rc")  # open() gives an OSError that is not "absent"
        self.procs.live.clear()
        with self.assertRaises(OSError):
            self.c.rebase_tick(ap)
        self.assertIn("rebase_run", ap)
        self.assert_skipped(self.past_limit(ap), "no clean result rc=unreadable, no failing test named")

    # ---- REBASELOG1: what an ended run says -------------------------------
    def ended(self, log, rc):
        """One pass over a run that ended with this log (bytes, None = no file) and this exit code (None = none)."""
        self.tearDown()
        self.setUp()
        ap = self.open_run()
        path = Path(ap["rebase_run"]["log"])
        os.remove(path)
        if log is not None:
            path.write_bytes(log)
        if rc is not None:
            Path(f"{path}.rc").write_text(str(rc))
        self.procs.live.clear()
        self.hold = False
        self.one(ap)
        return ap

    def test_neg_empty_log_is_untested_not_red(self):
        for log, rc in ((b"", 1), (b"", 0), (b"", None), (b"no job object\r\n", 1), (b"no job object\r\n", None),
                        (b"Traceback (most recent call last):\r\nImportError: x\r\n", 1), (b"\x00\xff\xfe", 1),
                        (b"2 modules, 4 tests discovered\r\n", 3221225786), (b"Ran 4 tests in 0.1s\n\nOK\n", 0)):
            with self.subTest(log=log, rc=rc):
                ap = self.ended(log, rc)
                self.assertEqual(self.kinds("rebase_auto_skipped") + self.kinds("rebase_auto"), [])
                self.assertEqual([(e["key"], e["tests"]) for e in self.kinds("rebase_auto_untested")],
                                 [(self.KEY, "no test result")])
                self.assertTrue(self.mine(ap)["untested"])
                self.assertEqual(self.kinds("rebase_queued"), [])  # no RB lane

    def test_neg_log_of_an_ended_run_that_cannot_be_read_is_a_skip(self):
        self.assert_skipped(self.ended(None, 0), "run log unreadable")
        with mock.patch.object(conveyor, "REBASE_LOG_MAX", len(GREEN_LOG) - 1):
            self.assert_skipped(self.ended(GREEN_LOG.encode(), 0), "run log unreadable")

    def test_neg_summary_without_a_clean_exit_is_no_pass(self):
        for rc, why in ((1, "no clean result rc=1, no failing test named"), (None, "the run ended without a result")):
            with self.subTest(rc=rc):
                self.assert_skipped(self.ended(GREEN_LOG.encode(), rc), why)

    def test_neg_named_failure_is_red_and_in_the_event(self):
        ids = [f"tests.test_mod_a.T.test_{i}" for i in range(7)]
        log = "".join(f"{'ERROR' if i % 2 else 'FAIL'}: test_{i} ({x})\r\n" for i, x in enumerate(ids))
        for text in (log, log + log, log + RED_LOG.replace("FAIL: ", "x ")):  # also without a summary, each id once
            with self.subTest(text=text[-40:]):
                self.assert_skipped(self.ended(text.encode(), 1), "tests red rc=1: " + ", ".join(ids[:5]))

    def test_neg_long_failing_ids_are_cut_in_the_event(self):
        log = "".join(f"FAIL: test_x (tests.test_{i}{'a' * 300}.T.test_x)\n" for i in range(9))
        self.ended(log.encode(), 1)
        why = self.whys()[0].removeprefix("tests red rc=1: ").split(", ")
        self.assertEqual([len(x) for x in why], [conveyor.REBASE_ID_MAX] * conveyor.REBASE_FAIL_N)

    def test_red_run_names_only_what_also_failed_alone(self):
        """Lines as test_parallel.py's rule D prints them: no "tests." there, one there in the trace."""
        log = ("===== FAILED: test_mod_a.T (exit 1) python -m unittest\n"
               "FAIL: test_load (tests.test_mod_a.T.test_load)\nFAIL: test_x (tests.test_mod_a.T.test_x)\n"
               "  test_mod_a.T.test_load: PASS alone (first run failed)\n"
               "  test_mod_a.T.test_x: FAIL alone (first run failed)\n"
               "Ran 4 tests in 0.1s wall (skipped=0, failures=2, errors=0)\nFAILED\n")
        self.assert_skipped(self.ended(log.encode(), 1), "tests red rc=1: tests.test_mod_a.T.test_x")
        log = "===== FAILED: test_mod_a.T (exit 1) python -m unittest\ncrash\n" + GREEN_LOG  # no trace: the unit
        self.assert_skipped(self.ended(log.encode(), 1), "tests red rc=1: test_mod_a.T")

    def real_run(self, body, gui_runner):
        """The conveyor's own start line, run by a Python without a console (as JARVIS-Konveyor.exe is one), on a
        worktree with two tiny modules. gui_runner: the runner itself has no console Python either."""
        for sub in ("scripts", "tests"):
            os.makedirs(os.path.join(self.wt, sub))
        shutil.copy(conveyor.ROOT / "scripts" / "test_parallel.py", os.path.join(self.wt, "scripts"))
        Path(self.wt, "tests", "__init__.py").write_text("")
        for mod, line in (("a", body), ("b", "pass")):
            Path(self.wt, "tests", f"test_mod_{mod}.py").write_text(
                f"import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        {line}\n")
        gui = Path(sys.executable).with_name("pythonw.exe")
        flags = 0 if gui.exists() else 0x8  # DETACHED_PROCESS: no console for a console Python
        gui = str(gui) if gui.exists() else sys.executable
        start = ("import subprocess, sys\nwith open(sys.argv[5][:-3], 'ab') as f:\n"
                 "    subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,\n"
                 "                    creationflags=0x08000000)\n")

        def popen(argv, **k):
            self.runs.append((argv, k))
            env = {n: v for n, v in k["env"].items() if n not in ("CI", "JARVIS_DB_TRIPWIRE")}
            subprocess.run([gui, "-c", start, gui if gui_runner else argv[0], *argv[1:]], cwd=self.wt, env=env,
                           stdin=subprocess.DEVNULL, creationflags=flags, timeout=300)
            return types.SimpleNamespace(pid=4001, kill=lambda: None)
        self.c.popen = popen
        with mock.patch.object(self.procs, "created", lambda pid: 11001):
            ap = self.train(self.stale())
        rc = Path(self.runs[0][0][4])
        return ap, rc.read_text(), Path(str(rc)[:-3]).read_text("utf-8")

    def test_runner_output_reaches_the_log_without_a_console(self):
        for gui in (False, True):
            with self.subTest(gui_runner=gui):
                self.tearDown()
                self.setUp()
                ap, rc, log = self.real_run("print('TINY-LINE'); self.fail('TINY-FAIL')", gui)
                self.assertEqual(rc, "1", log[-300:])
                for text in ("TINY-LINE", "TINY-FAIL", f"FAIL: test_x ({RED_ID})"):
                    self.assertIn(text, log)
                self.assert_skipped(ap, "tests red rc=1: " + RED_ID)

    def test_green_run_without_a_console_rides(self):
        for gui in (False, True):
            with self.subTest(gui_runner=gui):
                self.tearDown()
                self.setUp()
                ap, rc, log = self.real_run("print('TINY-LINE')", gui)
                self.assertEqual(rc, "0", log[-300:])
                self.assertRegex(self.kinds("rebase_auto")[0]["tests"], r"^Ran 2 tests in [\d.]+s wall \(")
                self.assertEqual(ap["train_open"]["members"], [self.KEY])

    # ---- what must be on disk before a run counts -------------------------
    def inside(self, caller, name, value):
        """self.c.<name> answers `value` when `caller` asks, everyone else gets the real answer."""
        real = getattr(self.c, name)
        setattr(self.c, name, lambda *a, **k: value if sys._getframe(1).f_code.co_name == caller else real(*a, **k))

    def test_neg_run_that_cannot_be_recorded_is_killed(self):
        for name, value, why in (("auto_state", None, "OSError: autopilot.json unreadable"),
                                 ("write_atomic", False, "OSError: the run record was not saved")):
            with self.subTest(name=name):
                self.tearDown()
                self.setUp()
                self.hold = True
                ap = self.stale()
                self.inside("rebase_spawn", name, value)
                self.c.chain_train({}, ap, set())
                self.assertEqual((len(self.runs), self.killed, "rebase_run" in ap), (1, [4001], False))
                self.assertEqual(self.whys(), [why])
                self.assertEqual(self.removes(), [["git", "worktree", "remove", "--force", self.wt]])

    def test_neg_missing_console_python_starts_no_rebase_run(self):
        """REBASELOG1 item 0: both interpreters of the run are the console python.exe, or nothing starts."""
        for twin in (True, False):
            with self.subTest(twin=twin), tempfile.TemporaryDirectory() as d:
                self.tearDown()
                self.setUp()
                self.hold = True
                gui, console = Path(d) / "JARVIS-Konveyor.exe", Path(d) / "python.exe"
                gui.write_bytes(b"")
                if twin:
                    console.write_bytes(b"")
                ap = self.stale()
                with mock.patch.object(tc.conveyor.sys, "executable", str(gui)):
                    self.c.chain_train({}, ap, set())
                if twin:
                    self.assertEqual([(a[0], a[5]) for a, _ in self.runs], [(str(console), str(console))])
                    self.assertEqual(self.whys(), [])
                else:
                    self.assertEqual((self.runs, "rebase_run" in ap), ([], False))
                    self.assertEqual(self.whys(), [f"FileNotFoundError: no console Python: {console}"])

    def test_neg_no_run_without_a_saved_tried_mark(self):
        for name, value, why in (("auto_state", None, "OSError: autopilot.json unreadable"),
                                 ("write_atomic", False, "OSError: the tried mark was not saved")):
            with self.subTest(name=name):
                self.tearDown()
                self.setUp()
                ap = self.stale()
                self.inside("rebase_auto", name, value)
                self.c.chain_train({}, ap, set())
                self.assertEqual((self.runs, self.whys()), ([], [why]))

    def test_neg_branch_failure_after_a_green_run_is_a_skip(self):
        ap = self.open_run()
        self.end()
        self.branch_rc = 128
        self.one(ap)
        self.assert_skipped(ap, "git branch rc=128")

    # ---- the temporary worktree ------------------------------------------
    def test_worktree_that_stays_is_tried_again_and_paged_once_at_the_third_try(self):
        pages = []
        self.c.page = lambda text, to="salih": pages.append(text)
        self.rm_rc = 255
        ap = self.open_run()
        self.end(1)
        os.makedirs(os.path.join(self.wt, ".git"))
        for want in (0, 0, 1, 1, 1):
            self.c.rebase_tick(ap)
            self.assertEqual(len(pages), want)
        self.assertEqual(ap["rebase_wt"], {"A-auto": 5})
        self.assertIn("A-auto", pages[0])
        self.rm_rc = 0
        self.c.rebase_tick(ap)
        self.assertFalse(ap.get("rebase_wt"))
        n = len(self.removes())
        self.c.rebase_tick(ap)
        self.assertEqual((len(self.removes()), len(pages)), (n, 1))

    def test_left_folder_goes_only_when_git_has_let_it_go(self):
        self.rm_rc = 128
        wt = Path(self.wt)
        wt.mkdir(parents=True)
        (wt / "a.txt").write_text("x")
        (wt / ".git").write_text("gitdir: x")
        ap = {"rebase_wt": {"A-auto": 1}}
        self.c.rebase_tick(ap)
        self.assertTrue((wt / "a.txt").exists())  # still git's: never removed behind its back
        self.assertEqual(ap["rebase_wt"], {"A-auto": 2})
        (wt / ".git").unlink()
        self.c.rebase_tick(ap)
        self.assertFalse(wt.exists())
        self.assertFalse(ap.get("rebase_wt"))

    def test_neg_unreadable_git_link_keeps_the_folder(self):
        self.rm_rc = 128
        wt = Path(self.wt)
        wt.mkdir(parents=True)
        (wt / ".git").write_text("gitdir: x")
        real = os.lstat

        def lstat(p, *a, **k):
            if os.fspath(p).endswith(".git"):
                raise PermissionError(13, "locked")
            return real(p, *a, **k)

        ap = {"rebase_wt": {"A-auto": 0}}
        with mock.patch.object(conveyor.os, "lstat", lstat):
            self.c.rebase_tick(ap)
        self.assertTrue((wt / ".git").exists())
        self.assertEqual(ap["rebase_wt"], {"A-auto": 1})

    def test_neg_junction_in_place_of_the_worktree_is_not_followed(self):
        self.rm_rc = 128
        target = self.root / "operator"
        target.mkdir()
        (target / "keep.txt").write_text("x")
        Path(self.wt).parent.mkdir(parents=True, exist_ok=True)
        _winapi.CreateJunction(str(target), self.wt)
        self.addCleanup(lambda: os.path.lexists(self.wt) and os.rmdir(self.wt))
        ap = {"rebase_wt": {"A-auto": 0}}
        self.c.rebase_tick(ap)
        self.assertTrue((target / "keep.txt").exists())
        self.assertTrue(os.path.lexists(self.wt))
        self.assertEqual(ap["rebase_wt"], {"A-auto": 1})

    def test_neg_foreign_worktree_name_is_only_forgotten(self):
        self.rm_rc = 128
        keep = self.c.root / ".claude" / "worktrees" / "PASSX1"
        keep.mkdir(parents=True)
        for name in ("PASSX1", "../PASSX1", "A-auto/../PASSX1", ""):
            with self.subTest(name=name):
                ap = {"rebase_wt": {name: 1}}
                self.c.rebase_tick(ap)
                self.assertFalse(ap.get("rebase_wt"))
                self.assertEqual((self.removes(), keep.exists()), ([], True))

    def test_next_replay_does_not_use_a_worktree_that_is_still_there(self):
        self.rm_rc, self.hold = 255, True
        ap = {**self.stale(), "rebase_wt": {"A-auto": 1}}
        self.c.chain_train({}, ap, set())
        self.assertEqual(ap["rebase_run"]["wt"], f"A-auto-{ORIGIN[:12]}")

    # ---- the pass --------------------------------------------------------
    def test_pause_still_ends_a_run_past_its_limit(self):
        ap = self.open_run()
        (self.base / "PAUSE").write_text("")
        self.t += self.LIMIT
        self.c.chain_walk({}, ap)
        self.assertEqual((self.procs.ended, self.mine(ap)["rebased"]["state"]), ([4001], "untested"))

    def test_error_in_the_look_does_not_stop_the_pass(self):
        def broken(ap):
            raise OSError("disk")
        self.c.rebase_tick = broken
        self.c.chain_walk({}, {"since": 0})
        self.assertEqual([e["message"] for e in self.kinds("error")], ["rebase run: OSError: disk"])

    def test_real_child_is_ended_with_its_workers_and_only_by_its_own_start_time(self):
        """Real processes: the wrapper, a worker of it, and the ending by pid and start time."""
        procs = conveyor.WinProcs()

        def wait(what):
            end = time.monotonic() + 90  # only a stop for a hung machine; nothing is timed
            while not what():
                self.assertLess(time.monotonic(), end, "no answer from the child")
                time.sleep(0.05)

        def gone(pid, born):
            try:
                return procs.created(pid) != born
            except OSError:
                return True
        with tempfile.TemporaryDirectory() as d:
            rc, note = Path(d, "x.log.rc"), Path(d, "pid")
            code = ("import os,subprocess,sys,time\n"
                    "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)'])\n"
                    f"open({str(note) + '.t'!r},'w').write(str(p.pid));os.replace({str(note) + '.t'!r},{str(note)!r})\n"
                    "time.sleep(120)")
            head = [sys.executable, "-I", "-c"]
            run = subprocess.Popen([*head, conveyor.REBASE_RUN_PY, str(rc), sys.executable, "-c", code])
            try:
                born = procs.created(run.pid)
                wait(note.exists)
                worker = int(note.read_text())
                wborn = procs.created(worker)
                self.assertFalse(procs.terminate(run.pid, born + 1))
                self.assertIsNone(run.poll())
                self.assertTrue(procs.terminate(run.pid, born))
                run.wait(90)
                wait(lambda: gone(worker, wborn))
                self.assertFalse(rc.exists())  # an ended run leaves no result
            finally:
                run.kill()
                run.wait(90)
            subprocess.run([*head, conveyor.REBASE_RUN_PY, str(rc), sys.executable, "-c", "raise SystemExit(3)"],
                           timeout=90)
            self.assertEqual(rc.read_bytes(), b"3")
            rc, tmp = Path(d, "y.log.rc"), Path(d, "y.log.rc.tmp")
            tmp.write_bytes(b"other")  # a file (or link) of someone else: not written, no result
            subprocess.run([*head, conveyor.REBASE_RUN_PY, str(rc), sys.executable, "-c", ""],
                           timeout=90, stderr=subprocess.DEVNULL)
            self.assertEqual((tmp.read_bytes(), rc.exists()), (b"other", False))
            self.assertTrue(Path(d, "y.log").exists())  # the log is in this folder too, nothing is made outside it

    def test_neg_windows_refusal_is_an_error_and_no_answer(self):
        """An unread start time or a refused ending raises; it is never taken as a time or as ended."""
        procs = conveyor.WinProcs()
        for fails in ("GetProcessTimes", "TerminateProcess"):
            k = mock.Mock()
            k.OpenProcess.return_value = 7
            k.GetProcessTimes.return_value = k.TerminateProcess.return_value = 1
            getattr(k, fails).return_value = 0
            with self.subTest(fails), mock.patch.object(procs, "k", k):
                with self.assertRaisesRegex(OSError, fails):
                    procs.terminate(4242, 0)
                k.CloseHandle.assert_called_once_with(7)


for _n in dir(tt.TestTrain):  # only the rebase-gate tests run here
    if _n.startswith("test_"):
        setattr(TestRebaseGate, _n, None)
for _n in dir(TestRebaseGate):  # only the auto-replay tests run in TestRebaseAuto
    if _n.startswith("test_") and _n not in TestRebaseAuto.__dict__:
        setattr(TestRebaseAuto, _n, None)
for _n in dir(TestRebaseAuto):  # and only the test-run tests in TestRebaseRun
    if _n.startswith("test_") and _n not in TestRebaseRun.__dict__:
        setattr(TestRebaseRun, _n, None)

if __name__ == "__main__":
    unittest.main()
