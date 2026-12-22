"""REBASEGATE1: a member origin/main moved under goes back as ONE rebase lane before it can board a train."""
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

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
        self.assertIn("SMALL (aim at about 15 minutes; C0).", self.text("ARB"))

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


class TestRebaseAuto(TestRebaseGate):
    """STACKAUTO1: before an RB lane, a model-free replay of the picks onto origin/main in a temp worktree."""

    def setUp(self):
        super().setUp()
        self.wt = str(self.c.root / ".claude" / "worktrees" / "A-auto")
        self.pick_rc, self.test_rc, self.test_raise, self.new, self.diffs, self.calls = 0, 0, None, [NEW], {}, []
        inner = self.c.cmd

        def cmd(args, *x, **k):  # the replay's git and test runs; everything else as TestRebaseGate fakes it
            a = list(args)
            self.calls.append(a)
            if "worktree" in a and ("add" in a or "remove" in a):
                return 0, ""
            if self.wt in a and "cherry-pick" in a:  # self.wt follows the source stale() set up
                return self.pick_rc, "CONFLICT (content)" if self.pick_rc else ""
            if self.wt in a and "rev-list" in a:
                return 0, "".join(s + "\n" for s in self.new)
            if "diff-tree" in a:
                return 0, self.diffs.get(a[-1], "diff --git a/x b/x\n+x\n")
            if a[0] == sys.executable:
                self.test_timeout = k.get("timeout")
                if self.test_raise:
                    raise self.test_raise
                return self.test_rc, "FAILED (failures=1)\n" if self.test_rc else "Ran 4 tests in 0.1s\n\nOK\n"
            if a[:2] == ["git", "branch"]:
                return 0, ""
            return inner(args, *x, **k)
        self.c.cmd = cmd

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

    def test_neg_patch_id_change_falls_back(self):
        self.diffs[NEW] = "diff --git a/x b/x\n+y\n"  # the replay changed the pick's content
        ap = self.train(self.stale())
        self.assert_skipped(ap, "patch-id changed")
        self.assertFalse([a for a in self.calls if a[0] == sys.executable])

    def test_neg_red_tests_fall_back(self):
        self.test_rc = 1
        ap = self.train(self.stale())
        self.assert_skipped(ap, "tests red rc=1")
        self.assertFalse([a for a in self.calls if a[:2] == ["git", "branch"]])
        run = next(a for a in self.calls if a[0] == sys.executable)
        self.assertEqual(run[1:], [str(Path(self.wt) / "scripts" / "test_parallel.py"),
                                   "tests.test_mod_a", "tests.test_mod_b"])  # the Run line's modules, in the worktree
        self.assertEqual(self.test_timeout, conveyor.REBASE_AUTO_TEST_S)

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
                         [("A@" + OLD, [OLD], [NEW], ORIGIN, "Ran 4 tests in 0.1s")])
        self.assertNotIn("ARB", self.backlog_ids())
        self.assertEqual(self.kinds("rebase_queued") + self.kinds("rebase_auto_skipped"), [])
        self.assertIn(["git", "branch", f"rebase-auto/A-{ORIGIN[:12]}", NEW], self.calls)
        self.assertEqual(self.removes(), [["git", "worktree", "remove", "--force", self.wt]])
        self.assertEqual(self.git.pushes(), [])


for _n in dir(tt.TestTrain):  # only the rebase-gate tests run here
    if _n.startswith("test_"):
        setattr(TestRebaseGate, _n, None)
for _n in dir(TestRebaseGate):  # only the auto-replay tests run in TestRebaseAuto
    if _n.startswith("test_") and _n not in TestRebaseAuto.__dict__:
        setattr(TestRebaseAuto, _n, None)

if __name__ == "__main__":
    unittest.main()
