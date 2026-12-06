"""MUTATE: scripts/mutate.py on its own temp git repos (never this repo, never data/)."""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mutate  # noqa: E402

from tests import adversarial  # noqa: E402

CALC = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n\n\ndef dup():\n    return 1 + 1\n"
TEST = (
    "import unittest\nimport calc\n\n\nclass CalcTests(unittest.TestCase):\n"
    "    def test_add(self):\n        self.assertEqual(calc.add(1, 2), 3)\n"
)
RED_TEST = TEST + "    def test_red(self):\n        self.assertEqual(calc.add(1, 1), 3)\n"
ID = "test_calc.CalcTests.test_add"


def git(repo, *args):
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args]
    return subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, check=True)


class MutateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mutate-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.scratch = self.root / "repo", self.root / "scratch"
        self.repo.mkdir()
        self.scratch.mkdir()

    def make_repo(self, test=TEST):
        git(self.repo, "init", "-q")
        (self.repo / "calc.py").write_bytes(CALC.encode())
        (self.repo / "test_calc.py").write_bytes(test.encode())
        git(self.repo, "add", "calc.py", "test_calc.py")
        git(self.repo, "commit", "-q", "-m", "base")

    def run_main(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = mutate.main(["--repo", str(self.repo), "--scratch-root", str(self.scratch),
                                "--label", "t", *argv])
        return code, buf.getvalue()

    def one(self, old, new, file="calc.py", tests=(ID,)):
        return self.run_main("--file", file, "--old", old, "--new", new, "--tests", *tests)

    def assert_clean(self):
        self.assertEqual(list(self.scratch.iterdir()), [])
        listing = git(self.repo, "worktree", "list").stdout.strip().splitlines()
        self.assertEqual(len(listing), 1, listing)
        self.assertEqual((self.repo / "calc.py").read_bytes(), CALC.encode())

    # --- exit codes ---
    def test_caught_mutation_exits_0(self):
        self.make_repo()
        code, out = self.one("return a + b", "return a - b")
        self.assertEqual(code, 0, out)
        self.assertIn("M1 CAUGHT", out)
        self.assertIn("M1 RESTORED: True", out)
        self.assert_clean()

    def test_missed_mutation_exits_1(self):
        self.make_repo()
        code, out = self.one("return a - b", "return a + b")  # sub() is not tested
        self.assertEqual(code, 1, out)
        self.assertIn("M1 MISSED", out)
        self.assert_clean()

    def test_zero_matches_exits_2(self):
        self.make_repo()
        code, out = self.one("return a * b", "return 0")
        self.assertEqual(code, 2, out)
        self.assertIn("M1 NOT APPLIED: 0 matches", out)
        self.assert_clean()

    def test_two_matches_exit_2(self):
        self.make_repo()
        code, out = self.one("return a", "return b")  # matches add and sub
        self.assertEqual(code, 2, out)
        self.assertIn("NOT APPLIED: 2 matches", out)
        self.assert_clean()

    def test_empty_old_and_noop_exit_2(self):
        self.make_repo()
        self.assertEqual(self.one("", "x")[0], 2)
        self.assertEqual(self.one("return a + b", "return a + b")[0], 2)
        self.assert_clean()

    def test_red_baseline_exits_3_without_mutating(self):
        self.make_repo(RED_TEST)
        code, out = self.one("return a + b", "return a - b", tests=("test_calc.CalcTests",))
        self.assertEqual(code, 3, out)
        self.assertIn("BASELINE RED", out)
        self.assertNotIn("M1 CAUGHT", out)
        self.assert_clean()

    def test_syntax_error_is_error_caught_not_caught(self):
        self.make_repo()
        code, out = self.one("return a + b", "return (")
        self.assertEqual(code, 0, out)
        self.assertIn("M1 ERROR-CAUGHT", out)
        self.assertNotIn("M1 CAUGHT", out)
        self.assert_clean()

    def test_spec_file_shares_one_worktree(self):
        self.make_repo()
        spec = self.root / "spec.json"
        spec.write_text(json.dumps([
            {"name": "A", "file": "calc.py", "old": "return a + b", "new": "return 0", "tests": [ID]},
            {"name": "B", "file": "calc.py", "old": "return a - b", "new": "return 0", "tests": [ID]},
        ]), encoding="utf-8")
        code, out = self.run_main("--spec", str(spec))
        self.assertEqual(code, 1, out)
        self.assertIn("A CAUGHT", out)
        self.assertIn("B MISSED", out)
        self.assert_clean()

    # --- cleanup on failure ---
    def test_scratch_removed_when_the_test_run_raises(self):
        self.make_repo()
        with mock.patch.object(mutate, "run_tests", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.one("return a + b", "return a - b")
        self.assert_clean()

    def test_scratch_removed_on_ctrl_c_mid_mutation(self):
        self.make_repo()
        calls = []

        def fake(*a, **k):
            calls.append(1)
            if len(calls) == 2:  # baseline passed, the mutated run is interrupted
                raise KeyboardInterrupt
            return 0, ""

        with mock.patch.object(mutate, "run_tests", fake):
            code, out = self.one("return a + b", "return a - b")
        self.assertEqual(code, 3, out)
        self.assertIn("INTERRUPTED", out)
        self.assert_clean()

    def test_unremovable_scratch_is_reported_not_forced(self):
        self.make_repo()
        real = mutate._git

        def no_remove(repo, *args):
            if args[:2] == ("worktree", "remove"):
                assert "--force" not in args
                return subprocess.CompletedProcess(args, 1, "", "locked")
            return real(repo, *args)

        with mock.patch.object(mutate, "_git", no_remove):
            code, out = self.one("return a + b", "return a - b")
        self.assertEqual(code, 3, out)
        self.assertIn("SCRATCH LEFT:", out)
        git(self.repo, "worktree", "remove", "--force", str(next(self.scratch.iterdir())))

    # --- guards ---
    def test_file_escaping_the_worktree_is_refused(self):
        self.make_repo()
        outside = self.root / "outside.py"
        outside.write_bytes(b"x = 1\n")
        for bad in ("../../outside.py", str(outside), "..\\..\\outside.py"):
            code, out = self.one("x = 1", "x = 2", file=bad)
            self.assertEqual(code, 2, out)
            self.assertIn("file escapes the worktree", out)
        self.assertEqual(outside.read_bytes(), b"x = 1\n")
        self.assert_clean()

    def test_protected_and_missing_files_are_refused(self):
        root = self.root / "r"
        (root / "data").mkdir(parents=True)
        for rel in ("data/jarvis.db", "uv.lock", "sub/uv.lock"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(b"x")
            self.assertIsNone(mutate.check_target(root, rel)[0], rel)
        self.assertEqual(mutate.check_target(root, "nope.py")[1], "file not found")

    def test_file_over_64_mib_is_refused(self):
        big, ok = self.root / "big.py", self.root / "ok.py"
        mutate.sparse_file(big, mutate.MAX_BYTES + 1)  # sparse, never written (C11)
        ok.write_bytes(b"x = 1\n")
        self.assertEqual(mutate.check_target(self.root, "big.py"), (None, "file over 64 MiB"))
        self.assertEqual(mutate.check_target(self.root, "ok.py")[1], None)
        with self.assertRaises(ValueError):
            mutate.sparse_file(self.root / "huge", mutate.MAX_BYTES + 2)

    def test_crlf_checkout_still_single_match(self):
        data = b"a = 1\r\nb = 2\r\n"
        self.assertEqual(mutate.apply_text(data, "a = 1\nb = 2", "a = 9\nb = 2"), (b"a = 9\r\nb = 2\r\n", None))
        self.assertEqual(mutate.apply_text(b"x\nx\n", "x", "y"), (None, "2 matches"))

    # --- probe set ---
    def test_probe_set(self):
        git_stub = mutate.fake_git(128, "", "fatal")
        self.assertEqual(git_stub("status").returncode, 128)
        self.assertEqual(git_stub.calls[0][0], ("status",))
        self.assertEqual(len(mutate.grid(["ab"], prefixes=("", "x"), seps=("-", "_"))), 5 * 2 * 2)
        calls = []
        wrapped = mutate.interleave(lambda: calls.append("fn"), 2, lambda: calls.append("inject"))
        wrapped(), wrapped()
        self.assertEqual(calls, ["fn", "inject", "fn"])
        now = mutate.fake_clock(2.0, 10.0)
        self.assertEqual((now(), now(), now()), (10.0, 12.0, 14.0))
        scan = mutate.fake_scandir({"d": {"f": 3}, "g": 5})
        self.assertEqual(sorted(e.name for e in scan(".")), ["d", "g"])
        self.assertEqual([(e.name, e.is_file(), e.stat().st_size) for e in scan("d")], [("f", True, 3)])
        values = mutate.bad_values()
        self.assertIn(True, values)
        self.assertEqual(len(values), 8)
        replaced, winerror, _ = mutate.held_file_replace(self.root)
        self.assertIsInstance(replaced, bool)
        if not replaced:
            self.assertTrue(winerror is None or isinstance(winerror, int))


# --- MUTATE1: --guards mode ---
G_BASE = "def div(a, b):\n    return a / b\n\n\ndef neg(a):\n    return a, None\n"
G_HEAD = ('def div(a, b):\n    if b == 0:\n        raise ValueError(\n            "b is zero")\n'
          '    return a / b\n\n\ndef neg(a):\n    if a < 0:\n        return None, "negative"\n'
          '    return a, None\n')  # guards: line 3 (two-line raise, tested), line 10 (if-form, untested)
G_TEST = ("import unittest\nimport calc\n\n\nclass CalcTests(unittest.TestCase):\n"
          "    def test_div(self):\n        with self.assertRaises(ValueError):\n            calc.div(1, 0)\n")
GID = "tests.test_calc.CalcTests.test_div"
SUMMARY = "GUARDS: caught {}, missed {}, not applied {}, not run {}"


def hunk(path, *rows, start=1):
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1,1 +{start},{len(rows)} @@\n" + "\n".join(rows) + "\n")


class GuardTests(unittest.TestCase):
    setUp = MutateTests.setUp

    def commit(self, files, msg):
        for rel, text in files.items():
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_bytes(text.encode())
        git(self.repo, "add", *files)
        git(self.repo, "commit", "-q", "-m", msg)
        return git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def make(self, head=G_HEAD, base=G_BASE, extra=None):
        git(self.repo, "init", "-q")
        b = self.commit({"calc.py": base, "tests/__init__.py": "", "tests/test_calc.py": G_TEST}, "base")
        return b, self.commit({"calc.py": head, **(extra or {})}, "head")

    def guards(self, *argv, clock=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = mutate.guards_main(["--guards", "--repo", str(self.repo), "--scratch-root", str(self.scratch),
                                       "--label", "t", "--tests", GID, *argv], clock=clock or mutate.fake_clock(0.0))
        return code, buf.getvalue().splitlines()

    def assert_clean(self):
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(len(git(self.repo, "worktree", "list").stdout.strip().splitlines()), 1)

    # --- acceptance 1, 2, 5; negative 2, 5 ---
    def test_multiline_raise_caught_if_form_missed(self):
        base, head = self.make(extra={"tests/helper.py": "raise RuntimeError('t')\n", "notes.txt": "raise X\n"})
        code, lines = self.guards("--base", base, "--head", head)
        self.assertEqual(code, 1, lines)
        self.assertEqual(len(lines), 3, lines)
        self.assertTrue(lines[0].startswith("G1 calc.py:3 CAUGHT "), lines)  # not ERROR-CAUGHT: whole statement
        self.assertEqual(lines[1:], ["G2 calc.py:10 MISSED", SUMMARY.format(1, 1, 0, 0)])
        self.assertEqual((self.repo / "calc.py").read_bytes(), G_HEAD.encode())
        self.assert_clean()

    # --- acceptance 4; negative 4 ---
    def test_budget_stops_new_mutations(self):
        base, head = self.make()
        code, lines = self.guards("--base", base, "--head", head, "--budget-s", "10", clock=mutate.fake_clock(6.0))
        self.assertEqual(code, 0, lines)  # G2 would be MISSED, but it never ran
        self.assertTrue(lines[0].startswith("G1 calc.py:3 CAUGHT "), lines)
        self.assertEqual(lines[1:], ["G2 calc.py:10 NOT RUN (budget)", SUMMARY.format(1, 0, 0, 1)])
        self.assert_clean()

    # --- negative 3 ---
    def test_guard_text_twice_is_not_applied(self):
        f = '\n\ndef f{}(x):\n    if x:\n        raise ValueError("bad")\n'
        base, head = self.make(head=G_BASE + f.format(1) + f.format(2))
        code, lines = self.guards("--base", base, "--head", head)
        self.assertEqual(code, 2, lines)
        self.assertEqual(lines, ["G1 calc.py:11 NOT APPLIED: 2 matches", "G2 calc.py:16 NOT APPLIED: 2 matches",
                                 SUMMARY.format(0, 0, 2, 0)])
        self.assert_clean()

    # --- negative 1, 5 (via main) ---
    def test_no_guards_prints_none_and_makes_no_worktree(self):
        base, head = self.make(head=G_BASE + "\n\nX = 1\n", extra={"tests/helper.py": "raise RuntimeError('t')\n"})
        buf = io.StringIO()
        with mock.patch.object(mutate, "run_specs", side_effect=AssertionError("no worktree")), \
                contextlib.redirect_stdout(buf):
            code = mutate.main(["--guards", "--repo", str(self.repo), "--scratch-root", str(self.scratch),
                                "--base", base, "--head", head, "--tests", GID])
        self.assertEqual((code, buf.getvalue()), (0, "GUARDS: none\n"))
        self.assert_clean()

    # --- acceptance 3 ---
    def test_more_guards_than_max_is_sampled(self):
        base, head = self.make(head="".join(f"def f{n}():\n    raise ValueError({n})\n\n\n" for n in range(5)))
        code, lines = self.guards("--base", base, "--head", head, "--max", "2", "--budget-s", "10",
                                  clock=mutate.fake_clock(100.0))
        self.assertEqual((code, lines), (0, ["sampled 2 of 5", "G1 calc.py:2 NOT RUN (budget)",
                                             "G2 calc.py:10 NOT RUN (budget)", SUMMARY.format(0, 0, 0, 2)]))
        self.assert_clean()

    def test_unclosed_multiline_guard_is_not_applied(self):
        tail = '\n\ndef f():\n    {}(\n        "msg")\n'
        base, head = self.make(base=G_BASE + tail.format("foo"), head=G_BASE + tail.format("raise ValueError"))
        code, lines = self.guards("--base", base, "--head", head)
        self.assertEqual((code, lines), (2, ["G1 calc.py:10 NOT APPLIED: multi-line guard not closed in the diff",
                                             SUMMARY.format(0, 0, 1, 0)]))
        self.assert_clean()

    def test_ctrl_c_mid_mutation_cleans_up(self):
        base, head = self.make()
        with mock.patch.object(mutate, "run_tests", side_effect=[(0, ""), KeyboardInterrupt]):
            code, lines = self.guards("--base", base, "--head", head)
        self.assertEqual((code, lines[-2:]), (3, ["INTERRUPTED (scratch cleaned up)", SUMMARY.format(0, 0, 0, 0)]))
        self.assertEqual((self.repo / "calc.py").read_bytes(), G_HEAD.encode())
        self.assert_clean()

    # --- head as a worktree path: both path styles; nothing of the repo changes ---
    def test_head_worktree_path_takes_uncommitted_work_and_changes_nothing(self):
        _, head = self.make()
        (self.repo / "extra.py").write_bytes(b'def g(x):\n    if not x:\n        raise KeyError("x")\n')

        def state():
            return [git(self.repo, *a).stdout for a in (("status", "--porcelain"), ("for-each-ref",),
                                                         ("rev-parse", "HEAD"), ("stash", "list"))]
        before, index = state(), (self.repo / ".git" / "index").read_bytes()
        for style in (str(self.repo), self.repo.as_posix()):
            code, lines = self.guards("--base", head, "--head", style, "--budget-s", "10",
                                      clock=mutate.fake_clock(100.0))
            self.assertEqual((code, lines), (0, ["G1 extra.py:3 NOT RUN (budget)", SUMMARY.format(0, 0, 0, 1)]))
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)
        self.assertEqual(state(), before)
        self.assert_clean()

    # --- GİRDİ SÖZLEŞMESİ: boundaries accepted (clean tree: no guards) ---
    def test_boundaries_and_worktree_path_styles_are_accepted(self):
        _, head = self.make()
        for extra in (["--max", "1"], ["--max", "100"], ["--budget-s", "10"], ["--budget-s", "3600"],
                      ["--tests", *[GID] * 50], ["--label", "L" * 64]):
            with self.subTest(extra=extra):
                self.assertEqual(self.guards("--base", head, "--head", head, *extra), (0, ["GUARDS: none"]))
        for style in (str(self.repo), self.repo.as_posix()):
            with self.subTest(style=style):
                self.assertEqual(self.guards("--base", style, "--head", style), (0, ["GUARDS: none"]))
        self.assert_clean()

    # --- GİRDİ SÖZLEŞMESİ: everything else is refused, exit 3, one line, input not echoed ---
    def refused(self, argv):
        with adversarial.narrow_stdout() as s:
            code = mutate.guards_main(argv, clock=mutate.fake_clock(0.0))
        s.flush()
        lines = s.buffer.getvalue().decode("cp1252").splitlines()
        self.assertEqual(code, 3)
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("REFUSED: "), lines)
        self.assertEqual(list(self.scratch.iterdir()), [])
        return lines[0]

    def argv(self, base, head, *extra):
        return ["--guards", "--repo", str(self.repo), "--scratch-root", str(self.scratch), "--tests", GID,
                "--base", base, "--head", head, *extra]  # a later option wins

    # --- MUTATE1FIX F1, F7: git failures are refused, never "GUARDS: none" ---
    def test_git_diff_failure_and_oserror_are_refused(self):
        base, head = self.make()
        real = mutate._git

        def failing_diff(repo, *args):
            if args[:1] == ("diff",):
                return subprocess.CompletedProcess(args, 128, "", "fatal")
            return real(repo, *args)
        with mock.patch.object(mutate, "_git", side_effect=failing_diff):
            self.assertEqual(self.refused(self.argv(base, head)), "REFUSED: git diff failed")
        with mock.patch.object(mutate, "_git", side_effect=OSError("no git")):
            self.assertEqual(self.refused(self.argv(base, head)), "REFUSED: git could not be run")

    # --- MUTATE1FIX F2, F4: network / device / NUL paths never reach the OS ---
    def test_network_device_and_nul_paths_never_reach_isdir(self):
        base, head = self.make()
        bad = ("\\\\h\\s", "//h/s", "\\/h/s", "/\\h\\s", "\\\\?\\UNC\\h\\s", "\\\\.\\pipe\\x", "\\??\\UNC\\h\\s",
               "/??/UNC/h/s", " \t\\\\h\\s", "a\0b")
        with mock.patch.object(mutate.os.path, "isdir", side_effect=AssertionError("isdir reached")):
            for opt in ("--repo", "--base", "--head", "--scratch-root"):
                for v in bad:
                    with self.subTest(opt=opt, v=v):
                        self.assertTrue(self.refused(self.argv(base, head, opt, v)).startswith(f"REFUSED: {opt} "))

    # --- MUTATE1FIX F3: a worktree path must be the root of this repo ---
    def test_other_repo_root_and_subdirectory_are_refused(self):
        base, head = self.make()
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q")
        (other / "o.py").write_bytes(b"x = 1\n")
        git(other, "add", "o.py")
        git(other, "commit", "-q", "-m", "o")
        for v in (str(other), str(self.repo / "tests")):
            for opt in ("--base", "--head"):
                with self.subTest(v=v, opt=opt):
                    self.assertTrue(self.refused(self.argv(base, head, opt, v)).startswith(f"REFUSED: {opt} "))
        self.assert_clean()

    def test_bad_input_is_refused_with_exit_3(self):
        base, head = self.make()
        pre = ["--guards", "--repo", str(self.repo), "--scratch-root", str(self.scratch)]
        ok = {"--base": base, "--head": head, "--tests": [GID]}

        def argv(**over):
            got = {**ok, **over}
            return pre + [x for k, v in got.items() if v is not None
                          for x in ([k, *v] if isinstance(v, list) else [k, v])]
        hostile = adversarial.HOSTILE_PATH_PARTS + adversarial.HOSTILE_TEXT
        bad_sha = hostile + ("HEAD", "abc12", "g" * 7, "a" * 41, "deadbeef", "-x")
        adversarial.each(self, bad_sha, lambda v: self.refused(argv(**{"--base": v})))
        adversarial.each(self, bad_sha, lambda v: self.refused(argv(**{"--head": v})))
        bad_ids = [None, [], [GID] * 51, ["tests"], ["test_calc.X"], ["tests."], ["tests..a"], ["tests.a\n"],
                   ["tests.a-b"], ["tests.а"], *[[v] for v in adversarial.HOSTILE_TEXT]]
        adversarial.each(self, bad_ids, lambda v: self.refused(argv(**{"--tests": v})))
        bad_int = [str(v) for v in adversarial.HOSTILE_NUMBERS if v != "1"] + [
            "0", "1_0", "١", " 5", "+5", "0x5", "", "-1", "1" * 400]
        adversarial.each(self, bad_int + ["101"], lambda v: self.refused(argv(**{"--max": v})))
        adversarial.each(self, bad_int + ["9", "3601"], lambda v: self.refused(argv(**{"--budget-s": v})))
        adversarial.each(self, ["", "a b", "../x", "x" * 65, *adversarial.HOSTILE_TEXT],
                         lambda v: self.refused(argv(**{"--label": v})))
        for junk in (["--file", "x"], ["--spec", "[]"], ["--old", "x"], ["pos"], ["--max"], ["--ma", "2"]):
            with self.subTest(junk=junk):  # valid argv + one unknown: the _Refused raise path
                self.refused(argv() + junk)
        self.refused(argv(**{"--base": None}))
        for bad in (["--guards", 5], ["--guards", None], "--guards", None, 5):
            with self.subTest(bad=bad):
                self.refused(bad)
        self.refused(argv(**{"--repo": str(self.root)}))  # not a git repo
        self.assertEqual(len(git(self.repo, "worktree", "list").stdout.strip().splitlines()), 1)


class GuardLinesTests(unittest.TestCase):
    def test_plain_guards_found_and_non_guards_ignored(self):
        g = mutate.guard_lines
        self.assertEqual(g(hunk("m.py", "+    raise ValueError(1)")), [("m.py", 1, "    raise ValueError(1)")])
        self.assertEqual(g(hunk("m.py", "+    return Refused('x')")), [("m.py", 1, "    return Refused('x')")])
        for diff in (hunk("tests/t.py", "+raise X"), hunk("notes.txt", "+raise X"), hunk("m.py", " raise X"),
                     hunk("m.py", "-raise X"), hunk("m.py", "+raised = 1"), hunk("m.py", "+return None, 'w'"),
                     "+++ b/m.py\n+raise X\n", ""):
            with self.subTest(diff=diff):
                self.assertEqual(g(diff), [])
        self.assertEqual(g(hunk("m.py", "+raise X", start=10)), [("m.py", 10, "raise X")])
        self.assertEqual(g(hunk("pkg/tests/m.py", "+raise X")), [("pkg/tests/m.py", 1, "raise X")])
        back = "diff --git a/x b/x\n--- a/x\n+++ b/{}\n@@ -1,1 +1,1 @@\n+raise X\n"
        self.assertEqual(g(back.format("pkg\\m.py")), [("pkg/m.py", 1, "raise X")])
        self.assertEqual(g(back.format("tests\\x.py")), [])
        two = hunk("b.py", "+raise B") + hunk("a.py", "+x = 1", "+raise A")
        self.assertEqual(g(two), [("a.py", 2, "raise A"), ("b.py", 1, "raise B")])

    def test_if_form(self):
        g = mutate.guard_lines
        self.assertEqual(g(hunk("m.py", "+if x:", "+    return None, 'why'")), [("m.py", 2, "    return None, 'why'")])
        self.assertEqual(g(hunk("m.py", "+if x:", "-    old()", "+    raise E")), [("m.py", 2, "    raise E")])
        self.assertEqual(g(hunk("m.py", "+if x:", "+    raise E")), [("m.py", 2, "    raise E")])  # one entry
        for rows in (("+if x:", "+    return None"), (" if x:", "+    return None, 'w'"),
                     ("+if x:", "     y = 1", "+    return None, 'w'"), ("+if x:", "+return None, 'w'"),
                     ("+if x:", "+    y = 1", "+    return None, 'w'")):
            with self.subTest(rows=rows):
                self.assertEqual(g(hunk("m.py", *rows)), [])

    # --- MUTATE1FIX F6: commented and multi-line if headers ---
    def test_if_form_with_comment_or_multi_line_condition(self):
        g = mutate.guard_lines
        self.assertEqual(g(hunk("m.py", "+if x:  # why", "+    return None, 'w'")), [("m.py", 2, "    return None, 'w'")])
        self.assertEqual(g(hunk("m.py", "+if (a and", "+        b):  # c", "+    return None, 'w'")),
                         [("m.py", 3, "    return None, 'w'")])
        self.assertEqual(g(hunk("m.py", "+if(x):", "+    return None, 'w'")), [("m.py", 2, "    return None, 'w'")])
        for rows in (("+if x: y  # c", "+    return None, 'w'"), ("+if (a and", "+    return None, 'w'"),
                     ("+ifx:", "+    return None, 'w'"), ("+if x:  # c", " ctx", "+    return None, 'w'"),
                     ("+if x  # c:", "+    return None, 'w'")):
            with self.subTest(rows=rows):
                self.assertEqual(g(hunk("m.py", *rows)), [])

    # --- MUTATE1FIX F5: hunk numbers are bounded, never int() of 5000 digits ---
    def test_huge_hunk_start_is_skipped(self):
        self.assertEqual(mutate.guard_lines(hunk("m.py", "+raise X", start="1" * 5000)), [])
        self.assertEqual(mutate.guard_lines(hunk("m.py", "+raise X", start="9" * 9)), [("m.py", 999999999, "raise X")])
        self.assertEqual(mutate.guard_lines(hunk("m.py", "+raise X", start="١")), [])  # Arabic-Indic digit

    def test_never_closing_statement_join_is_bounded(self):
        with mock.patch.object(mutate, "_open", wraps=mutate._open) as spy:
            self.assertEqual(mutate.guard_lines(hunk("m.py", *["+if ("] * 200)), [])
        self.assertLessEqual(spy.call_count, 200 * 50)  # uncapped: ~20000 re-tokenizations

    def test_multi_line_statement_is_joined(self):
        rows = ("+    raise ValueError(", "-    old", "+        'a'", "+        'b')", "+    y = 1")
        self.assertEqual(mutate.guard_lines(hunk("m.py", *rows)),
                         [("m.py", 1, "    raise ValueError(\n        'a'\n        'b')")])
        self.assertEqual(mutate.guard_lines(hunk("m.py", "+raise E(", " ctx)")), [("m.py", 1, "raise E(")])

    def test_hostile_input_never_raises(self):
        values = (adversarial.HOSTILE_TEXT + adversarial.HOSTILE_NUMBERS + adversarial.HOSTILE_JSON
                  + (adversarial.deep_json(), b"+raise X", ["+raise X"]))

        def check(v):
            self.assertIsInstance(mutate.guard_lines(v), list)
            if isinstance(v, str):
                self.assertIsInstance(mutate.guard_lines(hunk("m.py", "+raise " + v, "+if " + v + ":", "+ " + v)),
                                      list)
        adversarial.each(self, values, check)


if __name__ == "__main__":
    unittest.main()
