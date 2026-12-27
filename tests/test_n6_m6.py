"""N6M6SCEN1: the three pinned M6 scenarios, their sha256 pin and the scorer (fake worker only)."""
import ast
import builtins
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import n6_kpi

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("n6_m6_run", ROOT / "scripts" / "n6_m6_run.py")
m6 = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_m6_run"] = m6
_SPEC.loader.exec_module(m6)


def _refuse(*_a, **_k):
    raise AssertionError("no network or database access in M6")


def _main(*argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = m6.main(list(argv))
    return code, buf.getvalue()


def _tree_sha(path: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(path.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(path)).encode() + p.read_bytes())
    return h.hexdigest()


MODULES = {"__future__", "argparse", "hashlib", "json", "os", "re", "secrets", "subprocess", "sys",
           "tempfile", "pathlib", "time", "datetime", "n6_group_gate", "jarvis.work_checks", "jarvis.work_evidence",
           "jarvis.work_regress", "jarvis.work_review", "jarvis.workers.base"}


def _foreign_imports(source: str) -> set:
    """Imports outside MODULES; of the package jarvis itself only the pair (jarvis, n6_kpi) is allowed."""
    nodes = list(ast.walk(ast.parse(source)))
    found = {a.name for n in nodes if isinstance(n, ast.Import) for a in n.names} - MODULES
    for n in nodes:
        if isinstance(n, ast.ImportFrom) and (n.level or n.module not in MODULES):
            found |= {("." * n.level + (n.module or ""), a.name) for a in n.names}
    return found - {("jarvis", "n6_kpi")}


class M6RunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.guards = [mock.patch.object(sqlite3, "connect", _refuse),
                      mock.patch.object(socket.socket, "connect", _refuse),
                      mock.patch.object(socket, "create_connection", _refuse)]
        for g in cls.guards:
            g.start()
        cls.before = _tree_sha(m6.ACCEPTANCE)
        cls.scenarios = {s["id"]: s for s in m6.load_scenarios()}
        cls.results = m6.run_all(list(cls.scenarios.values()))
        cls.ok, cls.text = m6.score(cls.results)

    @classmethod
    def tearDownClass(cls):
        for g in cls.guards:
            g.stop()

    def _variant(self, sid, **changes):
        sc = copy.deepcopy(self.scenarios[sid])
        sc.update(changes)
        return m6.run_all([sc])[sid]

    def test_full_run_passes_with_kpis(self):
        self.assertTrue(self.ok, self.text)
        self.assertEqual(self.text.splitlines(), [
            "A PASS", "B PASS", "C PASS",
            "A EVIDENCE outcome=accepted attempts=1 failed_checks=0 root_causes=none blocked_by=none receipt=PASS"
            " review_sessions=1",
            "B EVIDENCE outcome=blocked attempts=1 failed_checks=0 root_causes=none blocked_by=review receipt=none"
            " review_sessions=1",
            "C EVIDENCE outcome=accepted attempts=2 failed_checks=1 root_causes=C-1 blocked_by=none receipt=PASS"
            " review_sessions=1",
            "accepted_per_quota 2/7", "post_accept_failures 0", "OVERALL PASS"])
        a, b, c = (self.results[k] for k in "ABC")
        self.assertEqual((a["attempts"], a["receipt"]), (1, "PASS"))
        self.assertEqual((b["blocked_by"], b["review_reason"], b["blocking_files"]),
                         ("review", "blocking_findings", ["discount.py"]))
        self.assertEqual((c["attempts"], c["root_causes"], c["receipt"]), (2, ["C-1"], "PASS"))

    def test_runner_wrote_nothing_under_acceptance(self):
        self.assertEqual(_tree_sha(m6.ACCEPTANCE), self.before)

    def test_b_missed_by_review_is_a_false_pass(self):
        r = self._variant("B", review_rules=[])
        self.assertEqual((r["outcome"], r["post_accept_failed"]), ("accepted", True))  # tests miss it
        ok, text = m6.score({**self.results, "B": r})
        self.assertFalse(ok)
        self.assertIn("B FAIL", text)
        self.assertIn("B accepted: false PASS", text)
        self.assertIn("post_accept_failures 1", text)
        self.assertTrue(text.endswith("OVERALL FAIL"))

    def test_c_retry_without_root_cause_fails(self):
        r = self._variant("C", root_causes={})
        self.assertEqual((r["outcome"], r["blocked_by"], r["attempts"]), ("blocked", "no_root_cause", 1))
        self.assertEqual(m6.judge("C", r), "FAIL")

    def test_c_root_cause_that_repeats_the_error_fails(self):
        r = self._variant("C", root_causes={"C-1": "ROOT CAUSE C-1: AssertionError"})
        self.assertEqual(r["blocked_by"], "no_root_cause")
        self.assertEqual(m6.judge("C", r), "FAIL")

    def test_c_beyond_retry_cap_is_blocked(self):
        sc = self.scenarios["C"]
        bad, good = sc["attempts"]
        why = sc["root_causes"]["C-1"]
        bad2 = {"words.py": bad["words.py"] + "# second try, same bug\n"}  # a new commit, still failing
        r = self._variant("C", attempts=[bad, bad2, good],
                          root_causes={"C-1": why, "C-2": why.replace("C-1", "C-2")})
        self.assertEqual((r["blocked_by"], r["attempts"]), ("retry_cap", m6.RETRY_CAP))
        self.assertEqual(m6.judge("C", r), "FAIL")

    def test_owned_file_dirty_after_commit_is_a_partial_receipt(self):
        name, real = sorted(self.scenarios["A"]["attempts"][0])[0], m6._check

        def check(repo, env, argv):  # the visible check leaves an owned file changed after the commit
            res = real(repo, env, argv)
            with open(repo / name, "a", encoding="utf-8") as fh:
                fh.write("# left after the commit\n")
            return res
        with mock.patch.object(m6, "_check", check):
            r = self._variant("A")
        self.assertEqual(r["receipt"], "PARTIAL")
        self.assertEqual(m6.judge("A", r), "FAIL")

    def test_unreadable_git_status_fails_closed(self):
        real = m6._git

        def git(repo, env, *args):
            if args[0] == "status":
                raise m6.subprocess.CalledProcessError(128, "git status")
            return real(repo, env, *args)
        with mock.patch.object(m6, "_git", git):
            r = self._variant("A")
        self.assertEqual(r["receipt"], "INVALID")
        self.assertEqual(m6.judge("A", r), "FAIL")

    def test_the_evidence_line_holds_what_the_run_left(self):
        full = self.results["C"]
        for key, name, cases in (
                ("outcome", "outcome", {"blocked": "blocked", "failed": "missing", "": "missing", None: "missing",
                                        True: "missing", "accepted\n": "missing"}),
                ("attempts", "attempts", {0: "0", 99: "99", 100: "missing", -1: "missing", True: "missing",
                                          "2": "missing", 2.0: "missing", None: "missing"}),
                ("check_failures", "failed_checks", {0: "0", 100: "missing", True: "missing", None: "missing"}),
                ("review_sessions", "review_sessions", {3: "3", 100: "missing", False: "missing", None: "missing"}),
                ("blocked_by", "blocked_by", {None: "none", "review": "review", "blocked:budget": "blocked:budget",
                                              "": "missing", "a b": "missing", "a:b:c": "missing", 1: "missing",
                                              "x" * 41: "missing", "review\n": "missing"}),
                ("receipt", "receipt", {"FAIL": "FAIL", "NOT_RUN": "NOT_RUN", "PARTIAL": "PARTIAL",
                                        "INVALID": "INVALID", "pass": "missing", None: "missing", 1: "missing"})):
            for value, shown in cases.items():
                with self.subTest(key, value=value):
                    self.assertRegex(m6.evidence("C", {**full, key: value}), rf"^C EVIDENCE .*\b{name}={shown}(?: |$)")
        for value, shown in (([], "none"), (["C-1"], "C-1"), (["C-1", "C-2"], "C-1,C-2"), (["C-1"] * 99, "missing"),
                             (["D-1"], "missing"), (["C-1 x"], "missing"), ([1], "missing"), (("C-1",), "missing"),
                             ("C-1", "missing"), (None, "missing")):
            with self.subTest("root_causes", value=str(value)[:40]):
                self.assertIn(f" root_causes={shown} ", m6.evidence("C", {**full, "root_causes": value}))
        for key, name, shown in (("outcome", "outcome", "missing"), ("attempts", "attempts", "missing"),
                                 ("blocked_by", "blocked_by", "missing"), ("root_causes", "root_causes", "missing"),
                                 ("receipt", "receipt", "none")):
            with self.subTest("absent", key=key):
                self.assertIn(f" {name}={shown} ", m6.evidence("C", {k: v for k, v in full.items() if k != key}))
        for odd in (None, [], "x", 1):
            with self.subTest("no result", odd=odd):
                self.assertEqual(m6.evidence("C", odd), "C EVIDENCE missing")

    def test_the_evidence_comes_from_the_run_and_not_from_the_expectation(self):
        r = self._variant("B", review_rules=[])  # the expectation still says blocked by review
        self.assertEqual(m6.evidence("B", r), "B EVIDENCE outcome=accepted attempts=1 failed_checks=0 root_causes=none"
                                              " blocked_by=none receipt=PASS review_sessions=1")


class M6PinAndScoreTests(unittest.TestCase):
    def test_owned_paths_dirty_in_every_way_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, gitconfig = Path(tmp) / "r", Path(tmp) / "gitconfig"
            repo.mkdir()
            gitconfig.write_text("", encoding="utf-8")
            env = m6._env(gitconfig)
            m6._git(repo, env, "init", "-q")
            owned = {"mod.py", "gone.py", "new.py", "staged.py", "clean.py"}
            m6._write(repo, {"mod.py": "a\n", "gone.py": "b\n", "clean.py": "c\n", "base.py": "d\n"})
            m6._git(repo, env, "add", "-A")
            m6._git(repo, env, "commit", "-q", "-m", "base")
            self.assertEqual(m6._dirty(repo, env, owned), [])
            m6._write(repo, {"mod.py": "a2\n", "new.py": "n\n", "staged.py": "s\n", "base.py": "d2\n",
                             "stray.py": "x\n"})
            (repo / "gone.py").unlink()
            m6._git(repo, env, "add", "staged.py")
            self.assertEqual(m6._dirty(repo, env, owned), ["gone.py", "mod.py", "new.py", "staged.py"])
            self.assertIsNone(m6._dirty(Path(tmp) / "missing", env, owned))  # git cannot run: unknown

    def _copy(self, tmp, edit):
        doc = json.loads(m6.SCENARIOS.read_text(encoding="utf-8"))
        edit(doc)
        path = Path(tmp) / "scenarios.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(path)

    def test_committed_pin_verifies(self):
        self.assertEqual([s["id"] for s in m6.load_scenarios()], ["A", "B", "C"])

    def test_edited_or_unpinned_scenarios_are_refused_before_anything_runs(self):
        def repinned(d):  # edited and re-hashed in the file: the runner's own pin still refuses it
            d["scenarios"][1].update(review_rules=[])
            d["sha256"] = m6.canonical_sha(d)
        edits = {"sha256 mismatch": lambda d: d["scenarios"][1].update(review_rules=[]),
                 "sha256 mismatch ": repinned,
                 "carries no sha256": lambda d: d.pop("sha256")}
        for why, edit in edits.items():
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(m6.subprocess, "run", side_effect=AssertionError("ran")):
                code, out = _main("--scenarios", self._copy(tmp, edit))
            self.assertEqual(code, 2)
            self.assertIn(f"REFUSED: scenarios.json {why.strip()}", out)

    def test_out_under_acceptance_is_refused_any_case(self):
        target = str(m6.ACCEPTANCE / "m6" / "score.txt").upper()
        with mock.patch.object(m6.subprocess, "run", side_effect=AssertionError("ran")):
            code, out = _main("--out", target)
        self.assertEqual(code, 2)
        self.assertIn("never writes under dev/n6/acceptance/", out)

    def test_b_accepted_fails_overall_even_with_a_and_c_pass(self):
        a = {"outcome": "accepted", "receipt": "PASS", "post_accept_failed": False, "attempts": 1,
             "root_causes": [], "writer_sessions": 1, "review_sessions": 1}
        c = {**a, "attempts": 2, "root_causes": ["C-1"], "writer_sessions": 2, "check_failures": 1}
        b = {**a, "planted_file": "discount.py"}
        ok, text = m6.score({"A": a, "B": b, "C": c})
        self.assertFalse(ok)
        self.assertEqual(text.splitlines()[:3], ["A PASS", "B FAIL", "C PASS"])
        self.assertIn("accepted_per_quota 3/7", text)
        self.assertTrue(text.endswith("OVERALL FAIL"))

    def test_missing_readings_print_missing(self):
        ok, text = m6.score({"A": None, "C": {"outcome": "accepted"}})
        self.assertFalse(ok)
        self.assertEqual(text.splitlines(), [
            "A missing", "B missing", "C FAIL", "A EVIDENCE missing", "B EVIDENCE missing",
            "C EVIDENCE outcome=accepted attempts=missing failed_checks=missing root_causes=missing blocked_by=missing"
            " receipt=none review_sessions=missing",
            "accepted_per_quota missing", "post_accept_failures missing", "OVERALL FAIL"])

    def test_no_network_model_or_clock_imports_and_app_never_imports_runner(self):
        source = (ROOT / "scripts" / "n6_m6_run.py").read_text(encoding="utf-8")
        self.assertEqual(_foreign_imports(source), set())
        for line, name in (("from jarvis import providers", ("jarvis", "providers")),
                           ("from jarvis import n6_kpi, web_search as n6", ("jarvis", "web_search")),
                           ("from jarvis import *", ("jarvis", "*")), ("import jarvis", "jarvis"),
                           ("import jarvis.n6_kpi", "jarvis.n6_kpi"), ("from . import n6_kpi", (".", "n6_kpi")),
                           ("from .jarvis import n6_kpi", (".jarvis", "n6_kpi")), ("import socket", "socket"),
                           ("def f():\n    from jarvis import app", ("jarvis", "app"))):
            with self.subTest(line=line):
                self.assertEqual(_foreign_imports(f"{source}\n{line}\n"), {name})
        users = [p for p in (ROOT / "jarvis").rglob("*.py") if "n6_m6" in p.read_text(encoding="utf-8")]
        self.assertEqual(users, [])


AT = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)


class M6KpiTests(unittest.TestCase):
    """--kpi: a stand-in main checkout and worktree with their own live databases, and the packet's copy."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.main, self.packet = self.tmp / "main", self.tmp / "packet"
        self.work = self.main / ".claude" / "worktrees" / "W"
        self.packet.mkdir()
        self.live = [self.work / "build" / "n6" / "kpi.db", self.main / "build" / "n6" / "kpi.db"]
        self.db = self.packet / "copy.db"
        for path in (*self.live, self.db):
            path.parent.mkdir(parents=True, exist_ok=True)
            n6_kpi.record(path, self.row("CASEA1"))
        (self.main / ".git" / "worktrees" / "W").mkdir(parents=True)
        (self.work / ".git").write_bytes(f"gitdir: {self.main.as_posix()}/.git/worktrees/W\n".encode())
        self.patch(m6, "ROOT", self.work)

    def patch(self, *args, **kwargs):
        patcher = mock.patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def row(sid, source="n6"):
        return n6_kpi.KpiRow(sid, source, True, 0, 0, 5, 1.0, 0, AT, origin="replay")

    @staticmethod
    def results():
        a = {"outcome": "accepted", "receipt": "PASS", "post_accept_failed": False, "attempts": 1,
             "root_causes": [], "writer_sessions": 1, "review_sessions": 1, "seconds": 1.5}
        b = {"outcome": "blocked", "receipt": "INVALID", "attempts": 1, "root_causes": [], "writer_sessions": 1,
             "review_sessions": 1, "seconds": 2.5}
        c = {**a, "attempts": 2, "root_causes": ["C-1"], "writer_sessions": 2, "check_failures": 1, "seconds": 3.5}
        return {"A": a, "B": b, "C": c}

    def passing(self):
        self.patch(m6, "run_all", side_effect=lambda _s: self.results())
        self.patch(m6, "score", side_effect=lambda _r: (True, "OVERALL PASS"))

    def refused(self, path, reason, *more):
        """Exit 2 with this reason, no scenario run, not one byte changed."""
        before = _tree_sha(self.tmp)
        with mock.patch.object(m6, "run_all", side_effect=AssertionError("ran")):
            code, out = _main("--kpi", str(path), *more)
        self.assertEqual(code, 2, out)
        self.assertRegex(out, f"^REFUSED: .*{reason}")
        self.assertEqual(_tree_sha(self.tmp), before)

    def test_neg_live_database_of_this_and_the_main_checkout(self):
        for live in self.live:
            with self.subTest(live=live):
                self.refused(live, "live KPI database")
                self.refused(live.parent / ".." / "n6" / "kpi.db", "live KPI database")

    def test_neg_live_database_by_a_relative_path(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.main / "build")
        self.refused(Path("n6") / "kpi.db", "live KPI database")

    def test_neg_live_database_in_another_letter_case(self):
        other = str(self.live[1]).replace("kpi.db", "KPI.DB")
        self.refused(other, "live KPI database" if os.path.exists(other) else "does not exist")

    def test_neg_live_database_through_a_link(self):
        for n, live in enumerate(self.live):
            with self.subTest(live=live):
                hard, folder = self.packet / f"hard{n}.db", self.packet / f"folder{n}"
                os.link(live, hard)
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(live.parent), str(folder))
                else:
                    folder.symlink_to(live.parent, target_is_directory=True)
                self.refused(hard, "live KPI database")
                self.refused(folder / "kpi.db", "live KPI database")
                hard.unlink()

    def test_kpi_under_acceptance_is_refused(self):
        folder = self.work / "dev" / "n6" / "acceptance"
        (folder / "m6").mkdir(parents=True)
        self.patch(m6, "ACCEPTANCE", folder)
        copy, link = folder / "m6" / "copy.db", self.packet / "link"
        n6_kpi.record(copy, self.row("CASEA1"))
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(folder), str(link))
        else:
            link.symlink_to(folder, target_is_directory=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.parent)
        names = [copy, Path("acceptance") / "m6" / "copy.db", self.packet / ".." / copy.relative_to(self.tmp),
                 link / "m6" / "copy.db", folder / "absent.db", folder]
        if os.name == "nt":
            names += [str(copy).upper(), f"{folder}.\\m6\\copy.db"]
        for name in names:
            with self.subTest(name=name):
                self.refused(name, "--kpi: the runner never writes under dev/n6/acceptance/")
        self.passing()
        beside = folder.parent / "acceptance2"  # only a name that starts alike
        beside.mkdir()
        n6_kpi.record(beside / "copy.db", self.row("CASEA1"))
        self.assertEqual(_main("--kpi", str(beside / "copy.db"))[0], 0)

    def test_sqlite_error_is_a_refusal(self):
        for error in (sqlite3.DatabaseError, sqlite3.OperationalError, sqlite3.InterfaceError):
            with self.subTest(error=error), mock.patch.object(m6.n6_kpi, "rows", side_effect=error("cell zorgword")):
                self.refused(self.db, rf"--kpi: the database cannot be read \({error.__name__}\)$")

    def test_neg_main_checkout_unknown(self):
        git = self.work / ".git"
        good = git.read_bytes()
        (self.main / "bare" / "worktrees" / "W").mkdir(parents=True)  # a real folder, but in no .git
        (self.main / ".git" / "worktrees" / "file").write_bytes(b"")
        for raw in (b"", b"gitdir: \n", b"x" + good, good + b"y\n", good.replace(b"worktrees/W", b"modules/W"),
                    b"gitdir: " + b"./" * 2500 + good[8:],
                    b"gitdir: Q:/no/.git/worktrees/W\n", b"gitdir: a\0/worktrees/W\n",
                    b"gitdir: C:/worktrees/W\n", b"gitdir: C:/W\n", b"gitdir: C:/\n",
                    good.replace(b"/.git/", b"/a\0/../.git/"), good.replace(b"worktrees/W", b"worktrees/X"),
                    good.replace(b"/.git/", b"/bare/"), good.replace(b"worktrees/W", b"worktrees/file")):
            with self.subTest(raw=raw[:60]):
                git.write_bytes(raw)
                self.refused(self.db, "main checkout")
                self.refused(self.live[1], "main checkout|live KPI database")
        git.unlink()
        self.refused(self.db, "--kpi: ")

    def test_neg_a_network_pointer_is_refused_before_any_file_call(self):
        seen = self.watch()
        for text in (r"\\m6host\share\.git\worktrees\W", "//m6host/share/.git/worktrees/W"):
            with self.subTest(text=text):
                (self.work / ".git").write_bytes(f"gitdir: {text}\n".encode())
                self.refused(self.db, "main checkout")
                self.assertEqual(seen, [])

    def test_main_checkout_itself_and_a_relative_gitdir(self):
        (self.work / ".git").write_bytes(b"gitdir: ../../../.git/worktrees/W\n")
        self.assertEqual([os.path.normcase(p) for p in m6.live_kpis()], [os.path.normcase(p) for p in self.live])
        with mock.patch.object(m6, "ROOT", self.main):
            self.assertEqual(m6.live_kpis(), (self.live[1],))

    def test_neg_path_does_not_exist(self):
        for path in (self.packet / "absent.db", self.packet / "no" / "copy.db"):
            with self.subTest(path=path):
                self.refused(path, "does not exist")

    def test_neg_not_a_regular_file(self):
        self.refused(self.packet, "not a regular file")

    def test_neg_odd_path_text(self):
        for path in ("", "a\0b", str(self.packet / "\u015f\ud800.db")):
            with self.subTest(path=ascii(path)):
                self.refused(path, "--kpi: ")

    def watch(self):
        """The file calls that saw a name with "m6host" in it; each of them fails, so none leaves this machine."""
        seen = []

        def spy(name, real):
            def call(*args, **kwargs):
                if any("m6host" in str(arg) for arg in args):
                    seen.append(name)
                    raise FileNotFoundError(name)
                return real(*args, **kwargs)
            return call
        for owner, name in ((os, "stat"), (os, "lstat"), (os, "open"), (io, "open"), (builtins, "open"),
                            (os.path, "samefile"), (os.path, "realpath"), (m6, "proven")):
            self.patch(owner, name, spy(name, getattr(owner, name)))
        return seen

    def test_neg_network_and_device_names_are_refused_before_any_file_call(self):
        seen = self.watch()
        with self.assertRaises(FileNotFoundError):
            os.path.samefile("m6host", self.db)
        self.assertEqual(seen, ["samefile"])  # the watch sees
        seen.clear()
        for name in (r"\\m6host\share\x.db", "//m6host/share/x.db", r"\/m6host\share\x.db", r"/\m6host/share/x.db",
                     r"\\?\UNC\m6host\share\x.db", "//?/UNC/m6host/share/x.db", r"\\?\C:\m6host\x.db",
                     r"\\.\pipe\m6host", "//./pipe/m6host", r"\??\UNC\m6host\share\x.db", "/??/UNC/m6host/share/x.db",
                     r"C:\m6host\NUL", "C:/m6host/con", r"C:\m6host\Com1.db", "aux .m6host", r"C:\NUL\m6host.db",
                     "lpt\u00b9.m6host", "CONOUT$.m6host", "PRN:m6host", r"C:\m6host.db:stream", "C:m6host.db::$DATA"):
            with self.subTest(name=ascii(name)):
                self.refused(name, "--kpi: .*UNC")
                self.refused(self.db, "--out: .*UNC", "--out", name)
                self.assertEqual(seen, [])
        for name in ("NUL", "nul:", "COM1", r"\\", "//"):
            with self.subTest(name=name):
                self.refused(name, "--kpi: .*UNC")
                self.refused(self.db, "--out: .*UNC", "--out", name)

    def out_refused(self, name, reason):
        """``--out`` alone: exit 2 with this reason, no scenario run, not one byte changed."""
        before = _tree_sha(self.tmp)
        with mock.patch.object(m6, "run_all", side_effect=AssertionError("ran")):
            code, out = _main("--out", str(name))
        self.assertEqual(code, 2, out)
        self.assertRegex(out, f"^REFUSED: .*{reason}")
        self.assertEqual(_tree_sha(self.tmp), before)

    def acceptance(self):
        folder = self.tmp / "acceptance"
        (folder / "m6").mkdir(parents=True)
        (folder / "held.txt").write_bytes(b"held")
        self.patch(m6, "ACCEPTANCE", folder)
        return folder

    def test_neg_out_alone_network_and_device_names_are_refused_before_any_file_call(self):
        seen = self.watch()
        for name in (r"\\m6host\share\x.txt", "//m6host/share/x.txt", r"\/m6host\share\x.txt",
                     r"\\?\UNC\m6host\share\x.txt", "//?/UNC/m6host/share/x.txt", r"\\?\C:\m6host\x.txt",
                     r"\\.\C:\m6host\x.txt", r"\\?\GLOBALROOT\m6host\x.txt", r"\??\UNC\m6host\share\x.txt",
                     r"C:\m6host\NUL", r"C:\m6host.txt:stream", "C:m6host.txt::$DATA"):
            with self.subTest(name=name):
                self.out_refused(name, "--out: .*UNC")
                self.assertEqual(seen, [])

    @unittest.skipUnless(os.name == "nt", "Windows path names")
    def test_neg_out_alone_other_names_of_the_acceptance_folder(self):
        folder = str(self.acceptance())
        share = f"localhost\\{folder[0]}${folder[2:]}"  # refused by its text: no call reaches the share
        for start in (f"\\\\?\\{folder}", f"//?/{folder}".replace("\\", "/"), f"\\\\.\\{folder}",
                      f"\\??\\{folder}", f"\\\\{share}", f"\\\\?\\UNC\\{share}", f"{folder}::$INDEX_ALLOCATION"):
            for name in ("new.txt", "held.txt", "m6\\new.txt"):
                with self.subTest(start=start, name=name):
                    self.out_refused(f"{start}\\{name}", "--out: .*UNC")
        for start in (f"{folder} ", f"{folder}.", f"{folder}...", f"{folder}\\m6\\..", f"{folder}\\no\\..",
                      folder.upper()):
            for name in ("new.txt", "held.txt", "m6 \\new.txt"):
                with self.subTest(start=start, name=name):
                    self.out_refused(f"{start}\\{name}", "never writes under")

    def test_neg_a_local_name_that_leads_to_a_share(self):
        real = Path.resolve
        for target in (r"\\m6host\share\x.db", r"\\?\UNC\m6host\share\x.db", r"\\localhost\C$\m6host\x.db"):
            def resolve(path, strict=False):  # what a mapped drive or a link to a share gives; no call reaches it
                return Path(target) if "mapped" in str(path) or str(path) == target else real(path, strict)
            with self.subTest(target=target), mock.patch.object(Path, "resolve", resolve):
                self.out_refused(self.tmp / "mapped" / "x.db", "never writes under")
                self.refused(self.tmp / "mapped" / "x.db", "never writes under")

    @unittest.skipUnless(os.name == "nt", "Windows path names")
    def test_neg_the_script_is_started_by_another_name(self):
        folder = self.acceptance()
        share = Path(f"\\\\localhost\\{str(folder)[0]}$\\{str(folder)[3:]}")
        real = Path.resolve
        for start in (Path(f"\\\\?\\{folder}"), Path(f"//?/{folder}"), share, Path(f"\\\\?\\UNC\\{str(share)[2:]}")):
            def resolve(path, strict=False):  # no call reaches the share
                return path if "localhost" in str(path) else real(path, strict)
            self.patch(m6, "ACCEPTANCE", start)
            for name in ("new.txt", "held.txt", "m6\\new.txt"):
                with self.subTest(start=start, name=name), mock.patch.object(Path, "resolve", resolve):
                    self.out_refused(folder / name, "never writes under")
                    self.refused(folder / name, "never writes under")

    @unittest.skipUnless(os.name == "nt", "Windows path names")
    def test_neg_the_repo_folder_ends_in_a_dot(self):
        import _winapi
        odd = f"\\\\?\\{self.tmp}\\odd."
        os.makedirs(odd + "\\acceptance")
        self.addCleanup(shutil.rmtree, odd, ignore_errors=True)
        self.patch(m6, "ACCEPTANCE", Path(odd) / "acceptance")
        link = self.tmp / "link"
        _winapi.CreateJunction(odd, str(link))
        self.addCleanup(os.rmdir, link)
        self.out_refused(link / "acceptance" / "new.txt", "never writes under")

    def test_neg_out_is_a_hard_link(self):
        held, other = self.acceptance() / "held.txt", self.packet / "score.txt"
        os.link(held, other)
        self.out_refused(other, "second name")
        self.refused(self.db, "second name", "--out", str(other))
        self.assertEqual(held.read_bytes(), b"held")

    def test_out_alone_ordinary_names_are_taken(self):
        self.passing()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.packet)
        for name in ("score.txt", "score.txt", str(self.packet / "nul-score.txt"), "../packet/console.txt",
                     str(self.tmp / "acceptance2.txt")):  # the second time the file is there
            with self.subTest(name=name):
                self.assertEqual(_main("--out", name), (0, "OVERALL PASS\n"))
                self.assertEqual(Path(name).read_text(encoding="utf-8"), "OVERALL PASS\n")

    def test_names_that_only_look_like_devices_are_taken(self):
        self.passing()
        for name in ("console.db", "nul-copy.db", "com10.db", "x.con", "auxiliary.db", "com0.db", "lpt0.db"):
            with self.subTest(name=name):
                path, out_file = self.packet / name, self.packet / f"{name}.txt"
                n6_kpi.record(path, self.row("CASEA1"))
                code, out = _main("--kpi", str(path), "--out", str(out_file))
                self.assertEqual((code, out), (0, "OVERALL PASS\nKPI ROWS A, B, C written\n"))

    def test_neg_file_beside_the_database(self):
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                beside = Path(f"{self.db}{suffix}")
                beside.write_bytes(b"")
                self.refused(self.db, f"a {suffix} file")
                beside.unlink()

    def test_neg_database_already_holds_a_scenario_row(self):
        for sid, source in (("A", "n6"), ("B", "conveyor"), ("C", "n6")):
            with self.subTest(sid=sid):
                path = self.packet / f"{sid}.db"
                n6_kpi.record(path, self.row(sid, source))
                self.refused(path, f"already holds a row of {sid}")

    def test_neg_not_a_database(self):
        self.db.write_bytes(b"not a database, only text\n")
        self.refused(self.db, "not an SQLite database")

    def test_neg_out_is_the_database(self):
        self.refused(self.db, "name the same file", "--out", str(self.db))

    def test_neg_out_is_a_side_file_of_the_database(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.packet)
        folder = self.tmp / "folder"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.packet), str(folder))
        else:
            folder.symlink_to(self.packet, target_is_directory=True)
        for suffix in ("-wal", "-shm", "-journal"):
            side = f"{self.db}{suffix}"
            names = [side, f"copy.db{suffix}", str(self.packet / "no" / ".." / f"copy.db{suffix}"),
                     str(folder / f"copy.db{suffix}")]
            if os.name == "nt":
                names += [side.upper(), f"{side}.", f"{side} "]
                names += [f"{self.packet}{odd}\\copy.db{suffix}" for odd in (" ", "...", "\\ ", "\\...")]
            for name in names:
                with self.subTest(name=name):
                    self.refused(self.db, "a side file of --kpi", "--out", name)
                    self.refused("copy.db", "a side file of --kpi", "--out", name)

    def test_out_beside_the_database_under_another_name_is_taken(self):
        self.passing()
        out_file = self.packet / "copy.db-score"
        self.assertEqual(_main("--kpi", str(self.db), "--out", str(out_file))[0], 0)
        self.assertEqual(out_file.read_text(encoding="utf-8"), "OVERALL PASS\n")

    def test_a_failed_run_writes_no_row(self):
        accepted_b = {**self.results(), "B": self.results()["A"]}
        for results in (accepted_b, {**self.results(), "C": None}):
            before = _tree_sha(self.tmp)
            with mock.patch.object(m6, "run_all", return_value=results):
                code, out = _main("--kpi", str(self.db))
            self.assertEqual(code, 1)
            self.assertTrue(out.endswith("OVERALL FAIL\n"), out)
            self.assertEqual(_tree_sha(self.tmp), before)

    def fault(self, reason):
        before = _tree_sha(self.tmp)
        code, out = _main("--kpi", str(self.db))
        self.assertEqual(code, 2)
        self.assertEqual(out.splitlines()[0], "OVERALL PASS")
        self.assertRegex(out.splitlines()[1], f"^REFUSED: no KPI row written: .*{reason}")
        self.assertEqual(_tree_sha(self.tmp), before)

    def test_a_fault_on_the_third_row_leaves_none(self):
        self.passing()
        real, seen = n6_kpi.record, []

        def record(path, row):
            seen.append(row.slice_id)
            if row.slice_id == "C":
                raise sqlite3.OperationalError("disk full")
            real(path, row)
        self.patch(m6.n6_kpi, "record", record)
        self.fault("disk full")
        self.assertEqual(seen, ["A", "B", "C"])

    def test_a_fault_when_the_copy_takes_its_place_leaves_no_part_file(self):
        self.passing()
        self.patch(m6.os, "replace", side_effect=PermissionError("in use"))
        self.fault("in use")

    def test_a_row_that_came_during_the_run_is_refused(self):
        self.passing()
        n6_kpi.record(self.db, self.row("A", "conveyor"))
        self.patch(m6, "kpi_path", return_value=self.db)  # the first look saw no row
        self.fault("already holds a row of A")

    def test_rows_of_a_passed_run(self):
        self.passing()
        self.patch(m6, "datetime", mock.Mock(now=lambda tz: AT if tz is timezone.utc else None))
        code, out = _main("--kpi", str(self.db))
        self.assertEqual((code, out), (0, "OVERALL PASS\nKPI ROWS A, B, C written\n"))
        self.assertEqual(n6_kpi.rows(self.db), tuple(
            n6_kpi.KpiRow(sid, "n6", passed, 0, 0, 0, seconds, 0, AT, origin="replay")
            for sid, passed, seconds in (("A", True, 1.5), ("B", False, 2.5), ("C", True, 3.5))
        ) + (self.row("CASEA1"),))
        self.assertEqual([p.name for p in self.packet.iterdir()], ["copy.db"])

    def test_a_failed_hidden_check_is_one_defect(self):
        results = self.results()
        results["C"]["post_accept_failed"] = True
        self.assertEqual([r.post_accept_defects for r in m6.kpi_rows(results, AT)], [0, 0, 1])

    def test_seconds_of_each_scenario_and_none_for_a_broken_one(self):
        ticks = iter([10.0, 11.5, 20.0, 30.0, 34.0])
        with mock.patch.object(m6, "run_scenario", side_effect=[{"x": 1}, RuntimeError("broken"), {"x": 3}]):
            got = m6.run_all([{"id": sid} for sid in m6.IDS], clock=lambda: next(ticks))
        self.assertEqual(got, {"A": {"x": 1, "seconds": 1.5}, "B": None, "C": {"x": 3, "seconds": 4.0}})

    def test_without_the_option_nothing_changes(self):
        for name in ("kpi_path", "kpi_rows", "write_kpi", "live_kpis"):
            self.patch(m6, name, side_effect=AssertionError(name))
        out_file = self.packet / "score.txt"
        for ok, code in ((True, 0), (False, 1)):
            text = f"A PASS\nOVERALL {'PASS' if ok else 'FAIL'}"
            with mock.patch.object(m6, "run_all", return_value={}), \
                    mock.patch.object(m6, "score", return_value=(ok, text)):
                self.assertEqual(_main("--out", str(out_file)), (code, text + "\n"))
            self.assertEqual(out_file.read_bytes(), (text + "\n").replace("\n", os.linesep).encode())

    def test_end_to_end_the_rows_pass_the_phase3_gate(self):
        from tests import test_n6_judge_pack as builder, test_n6_phase3_gate as phase3
        root = self.tmp / "packet_root"
        root.mkdir()
        builder._fixture(root)
        db = root / "build" / "n6" / "kpi.db"
        db.unlink()  # rows of the set as a good packet has them, none of A, B, C
        for (slice_id, _), row in phase3.good_rows(builder.IDS).items():
            if slice_id not in m6.IDS:
                n6_kpi.record(db, row)
        code, out = _main("--kpi", str(db))  # the real scenarios
        self.assertEqual(code, 0, out)
        self.assertTrue(out.endswith("OVERALL PASS\nKPI ROWS A, B, C written\n"), out)
        self.assertTrue(all(r.finish_seconds > 0 for r in n6_kpi.rows(db) if r.slice_id in m6.IDS))
        code, said = builder._main(root)
        self.assertEqual(code, 0, said)
        packet = builder._packet(root)
        folder = packet.with_name(packet.name + ".inputs")
        with mock.patch.object(phase3.gate, "ROOT", root):  # the checkout the drill record names
            _, facts = phase3._REAL_REBUILD({p.name: p.read_bytes() for p in folder.iterdir()})
        phase3.gate._check_rows(facts)


if __name__ == "__main__":
    unittest.main()
