"""TYPEGATE3: the files CI type-checks (scripts/type_gate.txt) stay a sane list.

CI's "types" job runs basedpyright on exactly these paths; an entry that is
missing, duplicated or outside jarvis/ or scripts/ would silently weaken it.

TRAINGUARD1B adds scripts/type_gate.py, that CI job run locally on a train's changed files:
fake venvs and fake repos in TEMP only; no real install, no network; the install path is never called here.
"""
import importlib.util
import json
import os
import pathlib
import posixpath
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import adversarial

ROOT = Path(__file__).resolve().parent.parent
LIST = ROOT / "scripts" / "type_gate.txt"
PATCH = ROOT / "build" / "reports" / "TYPEGATE3.tests.yml.patch"
PIN = "basedpyright==1.40.2"


def entry_problem(line: str) -> str:
    """Why a list line is not a valid gated path, or "" when it is."""
    if not line or line != line.strip():
        return "blank or padded"
    if "\\" in line or line.startswith("/") or ":" in line:
        return "not a relative posix path"
    if posixpath.normpath(line) != line:
        return "not normalized"
    if not line.startswith(("jarvis/", "scripts/")):
        return "outside jarvis/ or scripts/"
    if not line.endswith(".py"):
        return "not a .py file"
    return ""


class TypeGateTests(unittest.TestCase):
    def setUp(self):
        self.lines = LIST.read_text(encoding="utf-8").splitlines()

    def test_list_is_valid_unique_and_tracked(self):
        self.assertTrue(self.lines)
        self.assertEqual(len(self.lines), len(set(self.lines)))
        for line in self.lines:
            self.assertEqual(entry_problem(line), "", line[:80])
        tracked = subprocess.run(
            ["git", "ls-files", "--", *self.lines], cwd=ROOT,
            capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(sorted(tracked), sorted(self.lines))

    def test_entries_outside_jarvis_or_scripts_are_rejected(self):
        for bad in ("tests/test_x.py", "jarvis/../tests/x.py", "/jarvis/x.py",
                    "C:/jarvis/x.py", "jarvis\\x.py", " jarvis/x.py", "",
                    "jarvis/x.txt", "./jarvis/x.py", "docs/x.py"):
            self.assertNotEqual(entry_problem(bad), "", bad)

    def test_patch_runs_the_list_with_the_pinned_version(self):
        if PATCH.exists():  # build/ is not in git, so CI has no patch to read
            text = PATCH.read_text(encoding="utf-8")
            self.assertIn("scripts/type_gate.txt", text)
            self.assertIn(PIN, text)
            self.assertIn("--level error", text)


_SPEC = importlib.util.spec_from_file_location("type_gate", ROOT / "scripts" / "type_gate.py")
type_gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(type_gate)

LISTED = ("jarvis/a.py", "jarvis/b.py")
PROBE = "import os, sys; print('GHA=' + str('GITHUB_ACTIONS' in os.environ)); print('1 error, 0 warnings, 0 notes'); sys.exit(1)"


class _Base(unittest.TestCase):
    """A TEMP repo (scripts/type_gate.txt + the listed files) and a TEMP venv with the pinned record and exe."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="typegate_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "repo"
        (self.root / "scripts").mkdir(parents=True)
        (self.root / "jarvis").mkdir()
        (self.root / "scripts" / "type_gate.txt").write_text("\n".join(LISTED) + "\n", encoding="utf-8")
        for f in LISTED:
            (self.root / f).write_text("x = 1\n", encoding="utf-8")
        self.venv = self.tmp / "venv"
        self.venv.mkdir()
        self.record({"version": type_gate.VERSION, "sha256": "0" * 64, "at": "2026-12-12T00:00:00"})
        exe = type_gate.exe_in(self.venv)
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        self.calls, self.lines = [], []

    def record(self, rec):
        raw = rec if isinstance(rec, (str, bytes)) else json.dumps(rec)
        p = self.venv / "typegate.json"
        p.write_bytes(raw if isinstance(raw, bytes) else raw.encode("utf-8"))

    def runner(self, rc=0, out="0 errors, 0 warnings, 0 notes\n"):
        def run(cmd, env, cwd):
            self.calls.append((cmd, env, cwd))
            return rc, out
        return run

    def gate(self, files=LISTED, **kw):
        kw.setdefault("root", self.root)
        kw.setdefault("venv", self.venv)
        kw.setdefault("run", self.runner())
        kw.setdefault("environ", {"PATH": "x"})
        return type_gate.check(list(files), say=self.lines.append, **kw)

    def assert_skipped(self, rc):
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.lines), 1, self.lines)
        self.assertTrue(self.lines[0].startswith("type gate skipped: "), self.lines)
        self.assertEqual(self.calls, [], "a skipped gate never runs basedpyright")


class TestSkip(_Base):
    def test_missing_venv_prints_skipped_and_exits_0(self):
        shutil.rmtree(self.venv)
        self.assert_skipped(self.gate())
        self.assertIn("--" + "install", self.lines[0])

    def test_missing_record_is_skipped(self):
        (self.venv / "typegate.json").unlink()
        self.assert_skipped(self.gate())

    def test_wrong_version_is_skipped(self):
        self.record({"version": "1.40.1", "sha256": "0" * 64, "at": "x"})
        self.assert_skipped(self.gate())
        self.assertIn("not 1.40.2", self.lines[0])

    def test_missing_exe_is_skipped(self):
        type_gate.exe_in(self.venv).unlink()
        self.assert_skipped(self.gate())

    def test_main_skipped_line_on_narrow_stdout(self):
        shutil.rmtree(self.venv)
        with mock.patch.object(type_gate, "venv_dir", return_value=self.venv), adversarial.narrow_stdout() as out:
            rc = type_gate.check(list(LISTED), root=self.root)
        out.flush()
        self.assertEqual(rc, 0)
        self.assertTrue(out.buffer.getvalue().decode("cp1252").startswith("type gate skipped: "))


class TestRecordBytes(_Base):
    """CK09: typegate.json is written by another process; bytes are capped and validated before use."""

    def test_hostile_json_is_skipped(self):
        texts = [t.replace('"value"', '"version"') for t in adversarial.HOSTILE_JSON] + list(adversarial.HOSTILE_JSON)
        texts += [adversarial.deep_json(), '{"version": "1.40.2", "version": "1.40.2"}', "[]", ""]

        def check(text):
            self.lines.clear()
            self.record(text)
            self.assert_skipped(self.gate())
        adversarial.each(self, texts, check)

    def test_oversize_bad_utf8_and_directory_are_skipped(self):
        big = json.dumps({"version": type_gate.VERSION, "pad": "x" * (type_gate.CAP + 1)})

        def check(raw):
            self.lines.clear()
            p = self.venv / "typegate.json"
            if p.is_dir():
                p.rmdir()
            if raw is None:
                p.unlink()
                p.mkdir()
            else:
                self.record(raw)
            self.assert_skipped(self.gate())
        adversarial.each(self, [big, b'{"version": "1.40.2\xff"}', b"\xff\xfe", None], check)

    def test_bom_record_is_accepted(self):
        self.record(b"\xef\xbb\xbf" + json.dumps({"version": type_gate.VERSION}).encode())
        self.assertEqual(self.gate(), 0)
        self.assertEqual(len(self.calls), 1)


class TestListed(_Base):
    def test_files_not_in_type_gate_txt_check_nothing(self):
        (self.root / "jarvis" / "c.py").write_text("x = 1\n", encoding="utf-8")
        rc = self.gate(["jarvis/c.py", "scripts/conveyor.py", "README.md"])
        self.assertEqual((rc, self.lines, self.calls), (0, [type_gate.NONE], []))

    def test_no_files_checks_nothing(self):
        self.assertEqual((self.gate([]), self.lines, self.calls), (0, [type_gate.NONE], []))

    def test_only_listed_existing_files_are_passed_in_order(self):
        (self.root / "jarvis" / "b.py").unlink()  # deleted in the train: not checked
        self.gate(["README.md", ".\\jarvis\\a.py", "jarvis/b.py", "./jarvis/a.py"])
        self.assertEqual(len(self.calls), 1)
        cmd, _, cwd = self.calls[0]
        self.assertEqual(cmd, [str(type_gate.exe_in(self.venv)), "--level", "error", "jarvis/a.py"])
        self.assertEqual(cwd, str(self.root))

    def test_hostile_path_forms_are_not_picked(self):
        forms = ["jarvis/a.py" + s for s in (".", " ", ":stream", "::$DATA")]
        forms += ["JARVIS/A.PY", "jarvis/../jarvis/a.py", "/jarvis/a.py", "C:jarvis/a.py", None, 1, b"jarvis/a.py"]
        forms += ["jarvis/" + p for p in adversarial.HOSTILE_PATH_PARTS if isinstance(p, str)]

        def check(f):
            self.lines.clear()
            self.assertEqual(self.gate([f]), 0)
            self.assertEqual(self.lines, [type_gate.NONE])
        adversarial.each(self, forms, check)
        self.assertEqual(self.calls, [])

    def test_bad_type_gate_txt_refuses(self):
        txt = self.root / "scripts" / "type_gate.txt"

        def check(raw):
            self.lines.clear()
            txt.write_bytes(raw)
            self.assertEqual(self.gate(), 2)
            self.assertTrue(self.lines[0].startswith("type gate refused: "), self.lines)
        adversarial.each(self, [b"", b"\n \n", b"\xff\xfe", b"../x.py\n", b"jarvis/../x.py\n", b"a.txt\n",
                                b"jarvis/a.py\n" * (type_gate.CAP // 10)], check)
        txt.unlink()
        self.lines.clear()
        self.assertEqual(self.gate(), 2)
        self.assertEqual(self.calls, [])


class TestRun(_Base):
    def test_basedpyright_red_exits_1_with_its_summary(self):
        out = "jarvis/a.py:1:1 - error: x\n1 error, 0 warnings, 0 notes\n"
        self.assertEqual(self.gate(run=self.runner(1, out)), 1)
        self.assertEqual(self.lines, ["1 error, 0 warnings, 0 notes"])

    def test_basedpyright_green_exits_0(self):
        self.assertEqual(self.gate(), 0)
        self.assertEqual(self.lines, ["0 errors, 0 warnings, 0 notes"])
        self.assertFalse(self.lines[0].startswith("type gate skipped"))

    def test_runner_failure_blocks(self):
        def boom(exc):
            def run(cmd, env, cwd):
                raise exc
            return run
        for exc in (OSError("x"), subprocess.TimeoutExpired("x", 1), ValueError("x")):
            with self.subTest(exc=type(exc).__name__):
                self.lines.clear()
                self.assertEqual(self.gate(run=boom(exc)), 2)
                self.assertTrue(self.lines[0].startswith("type gate error: "))

    def test_odd_runner_results_never_pass(self):
        adversarial.each(self, [None, "0", 0.0, True], lambda rc: self.assertEqual(self.gate(run=self.runner(rc)), 2))

    def test_summary_is_ascii_safe_on_narrow_stdout(self):
        with adversarial.narrow_stdout() as out:
            rc = type_gate.check(list(LISTED), root=self.root, venv=self.venv, environ={},
                                 run=self.runner(1, "ış✓ 2 errors, 0 warnings\n"))
        out.flush()
        self.assertEqual(rc, 1)
        self.assertIn("2 errors, 0 warnings", out.buffer.getvalue().decode("cp1252"))


class TestEnv(_Base):
    def test_github_actions_is_removed_from_the_child_env(self):
        for env in ({"GITHUB_ACTIONS": "true", "PATH": "x"}, {"github_actions": "true", "Github_Actions": "1"}):
            with self.subTest(env=env):
                self.calls.clear()
                self.gate(environ=env)
                child = self.calls[0][1]
                self.assertNotIn("GITHUB_ACTIONS", {k.upper() for k in child})
        self.assertEqual(self.calls[0][1], {})
        self.assertEqual(env, {"github_actions": "true", "Github_Actions": "1"}, "caller env not mutated")

    def test_default_environ_is_os_environ_without_github_actions(self):
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "TYPEGATE_MARK": "1"}):
            type_gate.check(list(LISTED), root=self.root, venv=self.venv, run=self.runner(), say=self.lines.append)
        child = self.calls[0][1]
        self.assertEqual(child.get("TYPEGATE_MARK"), "1")
        self.assertNotIn("GITHUB_ACTIONS", {k.upper() for k in child})

    def test_real_child_process_does_not_see_github_actions(self):
        def run(cmd, env, cwd):
            return type_gate.run_child([sys.executable, "-c", PROBE, *cmd[1:]], env, cwd)
        environ = dict(os.environ, GITHUB_ACTIONS="true")
        self.assertEqual(self.gate(run=run, environ=environ), 1)
        self.assertEqual(self.lines, ["1 error, 0 warnings, 0 notes"])
        rc, out = run(["x"], type_gate.child_env(environ), str(self.root))
        self.assertEqual(rc, 1)
        self.assertIn("GHA=False", out)


class TestMain(_Base):
    def test_argparse_errors_return_a_code(self):
        def check(argv):
            with mock.patch("sys.stderr"):
                self.assertEqual(type_gate.main(argv, say=self.lines.append), 2)
        adversarial.each(self, [[], ["--bogus"], ["--check", "x", "--bogus"]], check)

    def test_check_with_no_files_is_ok(self):
        self.assertEqual(type_gate.main(["--check"], say=self.lines.append), 0)  # reads the repo's list only
        self.assertEqual(self.lines, [type_gate.NONE])

    def test_default_venv_is_in_the_main_checkout(self):
        main = self.tmp / "main"
        (main / ".git" / "worktrees" / "lane").mkdir(parents=True)
        wt = self.tmp / "wt"
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'lane'}\n", encoding="utf-8")
        self.assertEqual(type_gate.venv_dir(wt).resolve(), (main / "build" / "typegate_venv").resolve())
        self.assertEqual(type_gate.venv_dir(main), main / "build" / "typegate_venv")
        (wt / ".git").write_bytes(b"\xff")
        self.assertEqual(type_gate.venv_dir(wt), wt / "build" / "typegate_venv")


class TestNeverInstalls(unittest.TestCase):
    def test_no_test_calls_install(self):
        needles = ('"--' + 'install"', "'--" + "install'", "type_gate." + "install(", "type_gate, " + '"install"')
        for p in sorted((ROOT / "tests").glob("*.py")):
            text = p.read_text(encoding="utf-8", errors="replace")
            if "type_gate" not in text:
                continue  # other tools' own install flags are not this gate
            for n in needles:
                with self.subTest(file=p.name, needle=n):
                    self.assertNotIn(n, text)


class TestIntTemplate(unittest.TestCase):
    def test_int_runs_the_type_gate_after_checks_before_push(self):
        lines = (ROOT / "scripts" / "chain_templates" / "INT.md").read_text(encoding="utf-8").splitlines()
        heads = [ln.split(" ", 1)[0] for ln in lines]
        i_checks, i_gate, i_push = heads.index("2."), heads.index("2b."), heads.index("3.")
        self.assertLess(i_checks, i_gate)
        self.assertLess(i_gate, i_push)
        gate = lines[i_gate]
        for part in ("python scripts/type_gate.py --check", "--diff-filter=d {MAIN}..HEAD", "nonzero exit is BLOCKED",
                     '"TYPE GATE: skipped (<reason>)"', '"TYPE GATE: ok"', "Never run it with --" + "install"):
            self.assertIn(part, gate)


if __name__ == "__main__":
    unittest.main()
