"""CMDRUN2: run_spec.execute on the silent path; spawn is always faked, temp dirs only."""

import _winapi
import inspect
import os
import tempfile
import unittest
from unittest import mock

from jarvis import cmd_run, run_spec, typed_ops
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests.test_cmd_run import FakeChild, FakeSpawn

R = run_spec


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)  # TEMP may be an 8.3 short name
        self.wd = os.path.join(self.root, "trial")
        bin_dir = os.path.join(self.root, "bin")
        os.makedirs(self.wd)
        os.makedirs(bin_dir)
        self.py, self.git, self.note = (os.path.join(bin_dir, n) for n in ("python.exe", "git.exe", "notepad.exe"))
        for exe in (self.py, self.git, self.note):
            open(exe, "wb").close()
        self.trusted = {"python": self.py, "git": self.git, "apps": {"notepad": self.note}}

    def run_fake(self, request, child=None, error=None, workdir=..., trusted=..., **kw):
        spawn = FakeSpawn(child, error)
        result = R.execute(request, self.wd if workdir is ... else workdir,
                           self.trusted if trusted is ... else trusted, spawn=spawn, clock=lambda: 0.0, **kw)
        self.assertIs(type(result), R.Result)
        return result, spawn

    def assert_no_spawn(self, result, spawn, status, reason):
        self.assertEqual((result.status, result.reason), (status, reason))
        self.assertEqual(spawn.calls, [])


class RefuseAndCardTests(Base):
    def test_refuse_kind_never_spawns(self):
        result, spawn = self.run_fake(typed_ops.RunScript("notes.txt"))
        self.assert_no_spawn(result, spawn, R.REFUSED, "not_py")

    def test_card_kind_without_grant_is_card_required_no_spawn(self):
        result, spawn = self.run_fake(typed_ops.RunScript("job.py"))
        self.assert_no_spawn(result, spawn, R.CARD_REQUIRED, "script_record")

    def test_card_kind_with_grant_is_still_card_required_no_spawn(self):
        result, spawn = self.run_fake(typed_ops.RunScript("job.py"), grant=object())
        self.assert_no_spawn(result, spawn, R.CARD_REQUIRED, "card_path_not_built")

    def test_silent_op_with_grant_is_refused_no_spawn(self):
        result, spawn = self.run_fake(typed_ops.GitStatus(), grant="anything")
        self.assert_no_spawn(result, spawn, R.REFUSED, "card_path_not_built")

    def test_runspec_passed_directly_is_refused(self):
        spec = typed_ops.RunSpec(self.py, (self.py, "-c", "print(1)"), self.wd)
        result, spawn = self.run_fake(spec)
        self.assert_no_spawn(result, spawn, R.REFUSED, "not_a_request")
        result, spawn = self.run_fake(typed_ops.Refused("x", typed_ops.CARD))
        self.assert_no_spawn(result, spawn, R.REFUSED, "not_a_request")

    def test_unknown_request_type_is_refused(self):
        for request in (None, "git status", ["git", "status"], object()):
            result, spawn = self.run_fake(request)
            self.assert_no_spawn(result, spawn, R.REFUSED, "unknown_op")


class ResolveTests(Base):
    def junction(self, name, target):
        os.makedirs(target, exist_ok=True)
        link = os.path.join(self.root, name)
        _winapi.CreateJunction(target, link)
        self.addCleanup(os.rmdir, link)  # removes the junction only, never the target
        return link

    def test_resolved_exe_not_the_trusted_value_is_refused(self):
        link = self.junction("binlink", os.path.join(self.root, "elsewhere"))
        trusted = dict(self.trusted, python=os.path.join(link, "python.exe"))
        result, spawn = self.run_fake(typed_ops.ListDir(), trusted=trusted)
        self.assert_no_spawn(result, spawn, R.REFUSED, "exe_mismatch")

    def test_cwd_outside_workdir_after_resolve_is_refused(self):
        link = self.junction("wdlink", os.path.join(self.root, "outside"))
        result, spawn = self.run_fake(typed_ops.GitStatus(), workdir=link)
        self.assert_no_spawn(result, spawn, R.REFUSED, "cwd_outside_workdir")

    def test_realpath_mismatch_is_refused_even_without_links(self):
        real = os.path.realpath

        def moved(p):
            return os.path.join(self.root, "moved", "python.exe") if p.endswith("python.exe") else real(p)
        with mock.patch("jarvis.run_spec.os.path.realpath", side_effect=moved):
            result, spawn = self.run_fake(typed_ops.ListDir())
        self.assert_no_spawn(result, spawn, R.REFUSED, "exe_mismatch")

    def test_exe_compare_is_case_insensitive_and_argv_is_a_list(self):
        trusted = dict(self.trusted, git=self.git.upper())
        result, spawn = self.run_fake(typed_ops.GitStatus(), trusted=trusted)
        self.assertEqual(result.status, R.DONE)
        (argv, cwd), = spawn.calls
        self.assertIs(type(argv), list)
        self.assertEqual(os.path.normcase(argv[0]), os.path.normcase(self.git))
        self.assertEqual(os.path.normcase(cwd), os.path.normcase(self.wd))

    def test_default_spawn_is_the_cmd_run_job_object_spawn(self):
        self.assertIs(inspect.signature(R.execute).parameters["spawn"].default, cmd_run.spawn_owned)


class ConfigTests(Base):
    def test_hostile_workdir_is_refused_without_spawn(self):
        def check(v):
            result, spawn = self.run_fake(typed_ops.GitStatus(), workdir=v)
            self.assertEqual((result.status, spawn.calls), (R.REFUSED, []))
        hostile = (v for v in HOSTILE_PATH_PARTS if v != "C:\\x")  # C:\x is a valid absolute folder
        each(self, (*hostile, *HOSTILE_TEXT, "", None, 5, b"C:\\x", self.wd + "\x00"), check)

    def test_missing_or_ill_typed_trusted_table_is_refused(self):
        def check(v):
            result, spawn = self.run_fake(typed_ops.GitStatus(), trusted=v)
            self.assertEqual((result.status, spawn.calls), (R.REFUSED, []))
        bad = ({}, [], "C:\\py.exe", 1, {"python": self.py, "git": None},
               {"git": self.git, "apps": ["notepad"]}, {"git": self.git, "apps": {"n": 3}},
               *({"git": v} for v in (*HOSTILE_PATH_PARTS, *HOSTILE_TEXT)))
        each(self, (None, *bad), check)

    def test_missing_key_is_refused(self):
        result, spawn = self.run_fake(typed_ops.GitStatus(), trusted={"python": self.py})
        self.assert_no_spawn(result, spawn, R.REFUSED, "untrusted_exe:git")

    def test_hostile_limits_never_raise_and_refusals_never_spawn(self):
        def check(v):
            for kw in ({"timeout_s": v}, {"out_cap": v}):
                result, spawn = self.run_fake(typed_ops.GitStatus(), **kw)
                self.assertIn(result.status, (R.REFUSED, R.DONE))
                self.assertEqual(len(spawn.calls), 0 if result.status == R.REFUSED else 1)
        each(self, HOSTILE_NUMBERS, check)

    def test_hostile_request_fields_never_raise(self):
        def check(v):
            for request in (typed_ops.ListDir(v), typed_ops.ReadFile(v), typed_ops.LaunchApp(v)):
                result, spawn = self.run_fake(request)
                if result.status != R.DONE:
                    self.assertEqual(spawn.calls, [])
        each(self, (*HOSTILE_PATH_PARTS, *HOSTILE_TEXT, None, 7), check)


class OutcomeTests(Base):
    def test_exit_known_is_done(self):
        result, spawn = self.run_fake(typed_ops.GitStatus(), FakeChild(out=b"clean\n", err=b"w", code=3))
        self.assertEqual((result.status, result.exit_code, result.stdout, result.stderr), (R.DONE, 3, "clean\n", "w"))
        self.assertEqual((len(spawn.calls), spawn.child.kills), (1, 1))

    def test_output_is_capped(self):
        result, _ = self.run_fake(typed_ops.GitStatus(), FakeChild(out=b"x" * 50), out_cap=10)
        self.assertEqual((result.stdout, result.truncated), ("x" * 10, True))

    def test_timeout_is_clamped(self):
        child = FakeChild()
        self.run_fake(typed_ops.GitStatus(), child, timeout_s=10**6)
        self.assertEqual(child.waits, [cmd_run.MAX_TIMEOUT_S])

    def test_list_dir_drops_lines_that_must_not_show(self):
        child = FakeChild(out=b"a.txt\r\n.env\r\nnotes\r\njarvis.db\r\n")
        result, _ = self.run_fake(typed_ops.ListDir(), child)
        self.assertEqual(result.stdout.splitlines(), ["a.txt", "notes"])

    def test_timeout_kill_is_unknown_outcome_spawn_once(self):
        child = FakeChild(wait_error=cmd_run.subprocess.TimeoutExpired("git", 1))
        result, spawn = self.run_fake(typed_ops.GitStatus(), child)
        self.assertEqual((result.status, result.reason), (R.UNKNOWN, "timeout"))
        self.assertEqual((len(spawn.calls), child.kills), (1, 1))

    def test_lost_child_is_unknown_outcome_spawn_once(self):
        for child in (FakeChild(wait_error=OSError("gone")), FakeChild(code=None),
                      FakeChild(code=True), FakeChild(wait_error=OSError("x"), kill_error=OSError("y"))):
            result, spawn = self.run_fake(typed_ops.GitStatus(), child)
            self.assertEqual((result.status, len(spawn.calls)), (R.UNKNOWN, 1))

    def test_crash_after_spawn_is_unknown_outcome_spawn_once(self):
        result, spawn = self.run_fake(typed_ops.GitStatus(), error=RuntimeError("died mid-spawn"))
        self.assertEqual((result.status, result.reason, len(spawn.calls)), (R.UNKNOWN, "spawn_fault", 1))
        result, spawn = self.run_fake(typed_ops.GitStatus(), child=object())  # no stdout: a broken child
        self.assertEqual((result.status, len(spawn.calls)), (R.UNKNOWN, 1))

    def test_kill_fault_after_a_known_exit_keeps_done(self):
        result, _ = self.run_fake(typed_ops.GitStatus(), FakeChild(code=0, kill_error=OSError("x")))
        self.assertEqual((result.status, result.exit_code), (R.DONE, 0))

    def test_spawn_refusal_code_is_refused(self):
        spawn = mock.Mock(return_value="ownership_failed")
        result = R.execute(typed_ops.GitStatus(), self.wd, self.trusted, spawn=spawn)
        self.assertEqual((result.status, result.reason, spawn.call_count), (R.REFUSED, "ownership_failed", 1))


class SpawnOwnedTests(unittest.TestCase):
    def test_non_list_argv_never_reaches_the_spawn(self):
        with mock.patch.object(cmd_run, "_spawn_owned") as inner:
            for argv in ("git status", ("git",), [], ["git", 1], None):
                self.assertEqual(cmd_run.spawn_owned(argv, "C:\\x"), "bad_argv")
        inner.assert_not_called()

    def test_refusal_becomes_a_code_and_the_child_passes_through(self):
        with mock.patch.object(cmd_run, "_spawn_owned", side_effect=cmd_run._Refused("ownership_failed")):
            self.assertEqual(cmd_run.spawn_owned(["git"], "C:\\x"), "ownership_failed")
        child = object()
        with mock.patch.object(cmd_run, "_spawn_owned", return_value=child) as inner:
            self.assertIs(cmd_run.spawn_owned(["git"], "C:\\x"), child)
        inner.assert_called_once_with(["git"], "C:\\x")


if __name__ == "__main__":
    unittest.main()
