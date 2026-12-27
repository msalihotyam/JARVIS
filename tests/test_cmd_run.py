"""CMDRUN1: bounded command runner (jarvis/cmd_run.py) - fakes only, plus one real PowerShell run."""

import codecs
import io
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import cmd_run, owned_process, talk_redact
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

PS_TAIL = ["-NoProfile", "-NonInteractive", "-Command"]


class FakeChild:
    def __init__(self, out=b"", err=b"", code=0, wait_error=None, kill_error=None, stdout=None):
        self.stdout = stdout if stdout is not None else io.BytesIO(out)
        self.stderr = io.BytesIO(err)
        self.code, self.wait_error, self.kill_error = code, wait_error, kill_error
        self.waits, self.kills = [], 0

    def wait(self, timeout):
        self.waits.append(timeout)
        if self.wait_error is not None:
            raise self.wait_error
        return self.code

    def kill_tree(self):
        self.kills += 1
        if self.kill_error is not None:
            raise self.kill_error


class FakeSpawn:
    def __init__(self, child=None, error=None):
        self.child, self.error, self.calls = child or FakeChild(), error, []

    def __call__(self, argv, cwd):
        self.calls.append((argv, cwd))
        if self.error is not None:
            raise self.error
        return self.child


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def run_fake(self, text="Write-Output ok", kind="powershell", workdir=..., child=None, **kw):
        spawn = FakeSpawn(child)
        result = cmd_run.run(text, kind, self.dir if workdir is ... else workdir, spawn=spawn,
                             clock=kw.pop("clock", lambda: 0.0), **kw)
        return result, spawn

    def assert_refused(self, result, spawn, code):
        self.assertEqual(result, cmd_run.Result(None, "", "", False, False, code))
        self.assertEqual(spawn.calls, [])


def plant_exes(folder):
    """A fake system folder holding empty cmd.exe and powershell.exe files."""
    for parts in (("cmd.exe",), ("WindowsPowerShell", "v1.0", "powershell.exe")):
        exe = folder.joinpath(*parts)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"")


class ArgvTest(Base):
    def setUp(self):
        super().setUp()
        self.sys = Path(self.dir) / "Sys32"  # the OS answer is faked: argv is exact on any machine
        plant_exes(self.sys)
        patcher = mock.patch.object(cmd_run, "_os_system_dir", return_value=(len(str(self.sys)), str(self.sys)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_powershell_argv_is_a_list_with_the_text_last(self):
        result, spawn = self.run_fake("Get-ChildItem | Select -First 1")
        exe = str(self.sys / "WindowsPowerShell" / "v1.0" / "powershell.exe")
        self.assertEqual(spawn.calls, [([exe, *PS_TAIL, "Get-ChildItem | Select -First 1"], self.dir)])
        self.assertIsNone(result.refused_reason)

    def test_cmd_argv(self):
        _, spawn = self.run_fake("dir & echo x", "cmd")
        self.assertEqual(spawn.calls, [(f'"{self.sys / "cmd.exe"}" /d /v:off /s /c "dir & echo x"', self.dir)])

    def test_cmd_switches_are_d_then_v_off_before_s_c(self):
        _, spawn = self.run_fake("echo !x!", "cmd")
        exe, switches = spawn.calls[0][0].split('" ', 1)
        self.assertEqual(switches, '/d /v:off /s /c "echo !x!"')

    def test_cwd_is_the_workdir_and_pathlike_is_accepted(self):
        _, spawn = self.run_fake(workdir=Path(self.dir))
        self.assertEqual(spawn.calls[0][1], self.dir)
        self.assertIs(type(spawn.calls[0][1]), str)


class SystemDirTest(Base):
    """The shell exe comes from the folder the OS reports, never from the SystemRoot environment variable."""

    def test_a_planted_system_root_is_never_launched(self):
        if os.name != "nt":
            return  # GetSystemDirectoryW exists only on Windows; the module refuses elsewhere
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        ctypes.WinDLL("kernel32").GetSystemDirectoryW(buf, 260)
        real = buf.value.lower()
        planted = Path(self.dir) / "Root"
        plant_exes(planted / "System32")
        for root in (str(planted), "\\\\evil\\share", "Windows", "", "\\\\?\\D:\\Win"):
            for kind in ("cmd", "powershell"):
                with self.subTest(root=root, kind=kind), mock.patch.dict(os.environ, {"SystemRoot": root}):
                    _, spawn = self.run_fake("echo x", kind)
                    argv = spawn.calls[0][0]
                    exe = (argv[1:].split('"', 1)[0] if kind == "cmd" else argv[0]).lower()
                    self.assertTrue(exe.startswith(real + "\\"), exe)
                    self.assertNotIn(str(planted).lower(), str(argv).lower())

    def test_a_bad_os_answer_or_missing_exe_is_a_typed_refusal(self):
        cases = [((0, self.dir), "no_system_dir"), ((260, self.dir), "no_system_dir"),
                 ((300, self.dir), "no_system_dir"), ((5, "Win32"), "no_system_dir"),
                 ((20, "\\\\?\\" + self.dir), "no_system_dir"), ((len(self.dir), self.dir), "no_system_exe")]
        for answer, code in cases:
            for kind in ("cmd", "powershell"):
                with self.subTest(answer=answer, kind=kind), \
                        mock.patch.object(cmd_run, "_os_system_dir", return_value=answer):
                    self.assert_refused(*self.run_fake("echo x", kind), code)

        def check(part):
            with mock.patch.object(cmd_run, "_os_system_dir", return_value=(len(part), part)):
                result, spawn = self.run_fake("echo x", "cmd")
            self.assertIn(result.refused_reason, ("no_system_dir", "no_system_exe"))
            self.assertEqual(spawn.calls, [])
        each(self, HOSTILE_PATH_PARTS, check)


class InputContractTest(Base):
    def test_command_text_type_and_nul(self):
        class S(str):
            pass
        for text in (None, b"echo", 1, ["echo"], S("echo"), "a\x00b", ""):
            with self.subTest(text=repr(text)):
                if text == "":
                    self.assertIsNone(self.run_fake(text)[0].refused_reason)
                    continue
                self.assert_refused(*self.run_fake(text), "bad_command")

    def test_command_text_bound_is_8_kib_of_utf8(self):
        self.assertIsNone(self.run_fake("a" * 8192)[0].refused_reason)
        self.assertIsNone(self.run_fake("\u00e7" * 4096)[0].refused_reason)  # 8192 bytes
        self.assert_refused(*self.run_fake("a" * 8193), "bad_command")
        self.assert_refused(*self.run_fake("\u00e7" * 4097), "bad_command")

    def test_hostile_text_is_refused_or_passed_verbatim(self):
        refused = {"a\x00b", "a\ud800b", "a\udfffb", "A" * 100_000}

        def check(text):
            result, spawn = self.run_fake(text)
            if text in refused:
                self.assert_refused(result, spawn, "bad_command")
            else:
                self.assertEqual(spawn.calls[0][0][-1], text)
        each(self, HOSTILE_TEXT, check)

    def test_shell_kind_is_one_of_two(self):
        for shell in ("PowerShell", "pwsh", "bash", "cmd.exe", "", None, b"cmd", 1):
            with self.subTest(kind=repr(shell)):
                self.assert_refused(*self.run_fake(kind=shell), "bad_shell")

    def test_workdir_must_be_an_existing_absolute_folder(self):
        afile = os.path.join(self.dir, "f.txt")
        Path(afile).write_text("x", encoding="utf-8")
        for workdir in (".", "rel\\dir", afile, os.path.join(self.dir, "missing"), self.dir + "\x00",
                        None, b"C:\\", 1, Path("rel")):
            with self.subTest(workdir=repr(workdir)):
                self.assert_refused(*self.run_fake(workdir=workdir), "bad_workdir")

    def test_hostile_paths_refused_and_unc_never_reaches_the_file_system(self):
        seen = []

        def isdir(path):
            seen.append(path)
            return False

        def check(part):
            self.assert_refused(*self.run_fake(workdir=part), "bad_workdir")
        with mock.patch.object(cmd_run.os.path, "isdir", isdir):
            each(self, HOSTILE_PATH_PARTS, check)
        self.assertEqual(seen, ["C:\\x"])  # only the drive-absolute value; UNC / \\?\ / \\.\ / // never


class LimitTest(Base):
    def test_timeout_clamped_to_1_600(self):
        for given, ceiling, expect in ((0, 600, 1), (-5, 600, 1), (0.5, 600, 1), (120, 600, 120), (10_000, 600, 600),
                                       (120, 30, 30), (120, 10_000, 120), (900, 10_000, 600), (5, 0, 1)):
            with self.subTest(given=given, ceiling=ceiling):
                child = FakeChild()
                self.run_fake(child=child, timeout_s=given, max_timeout_s=ceiling)
                self.assertEqual(child.waits, [expect])

    def test_default_timeout_is_120(self):
        child = FakeChild()
        self.run_fake(child=child)
        self.assertEqual(child.waits, [120])

    def test_hostile_numbers_as_timeout(self):
        clamps = {-0.0: 1, float("inf"): 600, float("-inf"): 1, 10**400: 600}

        def check(value):
            for name in ("timeout_s", "max_timeout_s"):
                child = FakeChild()
                result, spawn = self.run_fake(child=child, **{name: value})
                key = value if type(value) in (int, float) and value == value else None
                if key in clamps:
                    self.assertEqual(child.waits, [clamps[key] if name == "timeout_s" else min(120, clamps[key])])
                else:
                    self.assert_refused(result, spawn, "bad_limit")
        each(self, HOSTILE_NUMBERS, check)

    def test_hostile_numbers_as_out_cap(self):
        def check(value):
            result, spawn = self.run_fake(child=FakeChild(out=b"x" * 10), out_cap=value)
            if type(value) is int:
                self.assertEqual(result.stdout, "x" * 10)
            else:
                self.assert_refused(result, spawn, "bad_limit")
        each(self, HOSTILE_NUMBERS, check)


class OutputCapTest(Base):
    def test_stdout_capped_and_flagged(self):
        result, _ = self.run_fake(child=FakeChild(out=b"a" * 11, err=b"e"), out_cap=10)
        self.assertEqual((result.stdout, result.stderr, result.truncated), ("a" * 10, "e", True))

    def test_stderr_capped_and_flagged(self):
        result, _ = self.run_fake(child=FakeChild(out=b"o", err=b"b" * 11), out_cap=10)
        self.assertEqual((result.stdout, result.stderr, result.truncated), ("o", "b" * 10, True))

    def test_at_the_cap_is_not_truncated(self):
        result, _ = self.run_fake(child=FakeChild(out=b"a" * 10, err=b"b" * 10), out_cap=10)
        self.assertEqual((len(result.stdout), len(result.stderr), result.truncated), (10, 10, False))

    def test_default_and_max_cap_is_1_mib_per_stream(self):
        big = b"z" * (cmd_run.MAX_OUT_CAP + 70_000)
        for cap in (cmd_run.MAX_OUT_CAP, cmd_run.MAX_OUT_CAP * 10):
            with self.subTest(cap=cap):
                result, _ = self.run_fake(child=FakeChild(out=big, err=big), out_cap=cap)
                self.assertEqual((len(result.stdout), len(result.stderr)), (1 << 20, 1 << 20))
                self.assertTrue(result.truncated)
        result, _ = self.run_fake(child=FakeChild(out=big))
        self.assertEqual(len(result.stdout), 1 << 20)


class TimeoutAndKillTest(Base):
    def test_timeout_kills_the_tree(self):
        child = FakeChild(err=b"Access is denied", wait_error=subprocess.TimeoutExpired("x", 7))
        result, _ = self.run_fake(child=child, timeout_s=7)
        self.assertEqual(child.waits, [7])
        self.assertEqual(child.kills, 1)
        self.assertEqual((result.exit_code, result.timed_out, result.refused_reason), (None, True, None))

    def test_normal_exit_still_kills_the_tree(self):
        child = FakeChild(out=b"ok\n", code=0)
        result, _ = self.run_fake(child=child)
        self.assertEqual(child.kills, 1)
        self.assertEqual(result, cmd_run.Result(0, "ok\n", "", False, False, None))

    def test_a_held_pipe_cannot_outlive_the_clock_deadline(self):
        release = threading.Event()
        self.addCleanup(release.set)

        class Held:
            def read(self, _n):
                release.wait(5)
                return b""
        ticks = iter([0.0, 10_000.0, 10_000.0])
        child = FakeChild(stdout=Held())
        result, _ = self.run_fake(child=child, clock=lambda: next(ticks))
        self.assertEqual(child.kills, 1)
        self.assertTrue(result.truncated)


class NeedsAdminTest(Base):
    def test_runas_is_never_spawned(self):
        for text in ("runas /user:Administrator cmd", "Start-Process powershell -Verb RunAs",
                     "start-process notepad -verb runas", "Start-Process x -Verb 'RunAs'", "Start-Process x -Verb:RunAs",
                     "Ru`nAs /user:x y", "ru^nas /user:x y", "echo a && RUNAS /trustlevel:0x20000 x"):
            for shell in ("powershell", "cmd"):
                with self.subTest(text=text, kind=shell):
                    self.assert_refused(*self.run_fake(text, shell), "needs_admin")

    def test_lookalike_words_run(self):
        for text in ("Write-Output runaway", "echo rerunas", "echo runasx", "Start-Process notepad -Verb Open"):
            with self.subTest(text=text):
                result, spawn = self.run_fake(text)
                self.assertIsNone(result.refused_reason)
                self.assertEqual(len(spawn.calls), 1)

    def test_denied_exit_is_needs_admin_with_output_kept(self):
        for code, err in ((740, b""), (5, b""), (1, b"Access is denied.\r\n"), (1, b"Erisim".replace(b"s", b"s") + b""),
                          (1, b"System.UnauthorizedAccessException: x"), (1, b"The requested operation requires elevation.")):
            if err == b"Erisim":
                err = "Eri\u015fim engellendi.".encode("utf-8")
            with self.subTest(code=code, err=err):
                result, _ = self.run_fake(child=FakeChild(out=b"partial", err=err, code=code))
                self.assertEqual((result.exit_code, result.stdout, result.refused_reason), (code, "partial", "needs_admin"))
                self.assertEqual(result.stderr, err.decode("utf-8"))

    def test_other_failures_and_clean_exits_are_not_needs_admin(self):
        for code, err in ((1, b"nope"), (2, b""), (0, b"Access is denied")):
            with self.subTest(code=code, err=err):
                result, _ = self.run_fake(child=FakeChild(err=err, code=code))
                self.assertEqual((result.exit_code, result.refused_reason), (code, None))


class NeverRaisesTest(Base):
    def test_spawn_error_is_a_typed_refusal(self):
        result = cmd_run.run("echo x", "cmd", self.dir, spawn=FakeSpawn(error=RuntimeError("boom")), clock=lambda: 0.0)
        self.assertEqual(result, cmd_run.Result(None, "", "", False, False, "failed"))

    def test_wait_error_still_kills_the_tree(self):
        child = FakeChild(wait_error=RuntimeError("boom"))
        result, _ = self.run_fake(child=child)
        self.assertEqual((child.kills, result.refused_reason), (1, "failed"))

    def test_kill_error_and_clock_error_are_typed(self):
        self.assertEqual(self.run_fake(child=FakeChild(kill_error=OSError("x")))[0].refused_reason, "failed")

        def bad_clock():
            raise ValueError("clock")
        self.assertEqual(self.run_fake(clock=bad_clock)[0].refused_reason, "failed")

    def test_hostile_pathlike_is_typed(self):
        class Bad(os.PathLike):
            def __fspath__(self):
                raise OSError("x")
        self.assert_refused(*self.run_fake(workdir=Bad()), "failed")


class OwnershipTest(Base):
    """The default spawn always asks owned_process for a kill-on-close job before anything runs."""

    def test_default_spawn_is_the_owned_one(self):
        self.assertIs(cmd_run.run.__kwdefaults__["spawn"], cmd_run._spawn_owned)

    def test_no_ownership_means_no_process(self):
        with mock.patch.object(owned_process, "ownership_is_available", return_value=False), \
                mock.patch.object(cmd_run.subprocess, "Popen") as popen:
            result = cmd_run.run("echo x", "cmd", self.dir)
        self.assertEqual(result.refused_reason, "ownership_unavailable")
        popen.assert_not_called()

    def _kernel(self, job=77, set_ok=1):
        k = mock.Mock()
        k.CreateJobObjectW.return_value = job
        k.SetInformationJobObject.return_value = set_ok
        return k

    def test_job_failures_mean_no_process(self):
        for kernel in (self._kernel(job=0), self._kernel(set_ok=0)):
            with self.subTest(kernel=kernel), mock.patch.object(owned_process, "ownership_is_available", return_value=True), \
                    mock.patch.object(owned_process, "_kernel32", kernel), \
                    mock.patch.object(cmd_run.subprocess, "Popen") as popen:
                result = cmd_run.run("echo x", "cmd", self.dir)
            self.assertEqual(result.refused_reason, "ownership_failed")
            popen.assert_not_called()

    def test_any_fault_after_popen_kills_closes_the_job_and_never_resumes(self):
        boom = RuntimeError("boom")
        cases = {
            "OwnedProcess raises": {"make": {"side_effect": boom}},
            "assign raises": {"assign": {"side_effect": boom}},
            "assign false": {"assign": {"return_value": False}},
            "contained raises": {"view": {"contained.side_effect": boom}},
            "not contained": {"view": {"contained.return_value": False}},
            "inheritable check raises": {"view": {"job_is_inheritable.side_effect": boom}},
            "job inheritable": {"view": {"job_is_inheritable.return_value": True}},
            "resume raises": {"resume": {"side_effect": boom}},
            "resume fails": {"resume": {"return_value": False}},
            "kill raises too": {"assign": {"return_value": False}, "kill": OSError("kill")},
        }
        for name, case in cases.items():
            kernel = self._kernel()
            view = mock.Mock(**{"contained.return_value": True, "job_is_inheritable.return_value": False,
                                **case.get("view", {})})
            with self.subTest(name), mock.patch.object(owned_process, "ownership_is_available", return_value=True), \
                    mock.patch.object(owned_process, "_kernel32", kernel), \
                    mock.patch.object(owned_process, "OwnedProcess", **case.get("make", {"return_value": view})), \
                    mock.patch.object(owned_process, "_assign_to_job", **case.get("assign", {"return_value": True})), \
                    mock.patch.object(cmd_run, "_resume", **case.get("resume", {"return_value": True})) as resume, \
                    mock.patch.object(cmd_run.subprocess, "Popen") as popen:
                child = popen.return_value
                child.configure_mock(pid=1, _handle=5)
                child.kill.side_effect = case.get("kill")
                result = cmd_run.run("echo x", "cmd", self.dir)
                self.assertEqual(result, cmd_run.Result(None, "", "", False, False, "ownership_failed"))
                child.kill.assert_called_once()
                self.assertIn(77, [c.args[0].value for c in kernel.CloseHandle.call_args_list])  # the job is closed
                child.communicate.assert_called_once()  # pipes drained after the kill
                if "resume" not in case:
                    resume.assert_not_called()

    def test_interrupt_during_job_assign_kills_the_child_and_is_reraised(self):
        kernel = self._kernel()
        view = mock.Mock(**{"contained.return_value": True, "job_is_inheritable.return_value": False})
        with mock.patch.object(owned_process, "ownership_is_available", return_value=True), \
                mock.patch.object(owned_process, "_kernel32", kernel), \
                mock.patch.object(owned_process, "OwnedProcess", return_value=view), \
                mock.patch.object(owned_process, "_assign_to_job", side_effect=KeyboardInterrupt), \
                mock.patch.object(cmd_run, "_resume", return_value=True) as resume, \
                mock.patch.object(cmd_run.subprocess, "Popen") as popen:
            child = popen.return_value
            child.configure_mock(pid=1, _handle=5)
            with self.assertRaises(KeyboardInterrupt):
                cmd_run.run("echo x", "cmd", self.dir)
        child.kill.assert_called_once()
        self.assertIn(77, [c.args[0].value for c in kernel.CloseHandle.call_args_list])  # the job is closed
        child.communicate.assert_called_once()
        resume.assert_not_called()  # an unassigned child is never resumed

    def test_popen_gets_the_raw_cmd_line_shell_false_cwd_and_suspended(self):
        kernel = self._kernel()
        with mock.patch.object(owned_process, "ownership_is_available", return_value=True), \
                mock.patch.object(owned_process, "_kernel32", kernel), \
                mock.patch.object(cmd_run.subprocess, "Popen", side_effect=OSError("x")) as popen:
            result = cmd_run.run("echo x", "cmd", self.dir)
        self.assertEqual(result.refused_reason, "spawn_failed")
        (argv,), kw = popen.call_args
        self.assertEqual(argv, f'"{cmd_run._system_exe("cmd.exe")}" /d /v:off /s /c "echo x"')
        self.assertIs(kw["shell"], False)
        self.assertEqual(kw["cwd"], self.dir)
        self.assertTrue(kw["creationflags"] & owned_process._CREATE_SUSPENDED)
        kernel.CloseHandle.assert_called_once()  # the job is released when nothing was started


class RealPowerShellTest(Base):
    """The one real process allowed: PowerShell "Write-Output ok" in a temp folder."""

    def test_write_output_ok_inside_a_job(self):
        if os.name != "nt":
            return  # reason: job objects and PowerShell are Windows-only; test_parallel allows no new skip
        real = owned_process._assign_to_job
        with mock.patch.object(owned_process, "_assign_to_job", side_effect=real) as assign, \
                mock.patch.object(cmd_run.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            result = cmd_run.run("Write-Output ok", "powershell", self.dir, timeout_s=60)
        self.assertEqual((result.exit_code, result.stdout.strip(), result.refused_reason), (0, "ok", None))
        self.assertFalse(result.truncated or result.timed_out)
        assign.assert_called_once()
        (argv,), kw = popen.call_args
        self.assertEqual(argv[1:], [*PS_TAIL, "Write-Output ok"])
        self.assertTrue(os.path.isabs(argv[0]))
        self.assertEqual((kw["shell"], kw["cwd"]), (False, self.dir))

    def test_unowned_child_never_runs(self):
        if os.name != "nt":
            return  # reason: as above
        real, procs = subprocess.Popen, []

        def spy(*args, **kw):
            procs.append(real(*args, **kw))
            return procs[-1]
        with mock.patch.object(owned_process, "_assign_to_job", return_value=False), \
                mock.patch.object(cmd_run, "_resume", wraps=cmd_run._resume) as resume, \
                mock.patch.object(cmd_run.subprocess, "Popen", side_effect=spy):
            result = cmd_run.run("Set-Content -Path marker.txt -Value x", "powershell", self.dir, timeout_s=60)
        self.assertEqual(result, cmd_run.Result(None, "", "", False, False, "ownership_failed"))
        resume.assert_not_called()
        self.assertEqual(len(procs), 1)
        self.assertEqual(procs[0].returncode, 1)  # Popen.kill is TerminateProcess(h, 1): killed, not exited
        self.assertFalse(os.path.exists(os.path.join(self.dir, "marker.txt")))


def units(text):
    return len(text.encode("utf-16-le")) // 2


class CmdLineTest(Base):
    """cmd gets one raw line "<cmd.exe>" /d /v:off /s /c "<text>", never list2cmdline's backslash-quote escapes."""

    def setUp(self):
        super().setUp()
        self.prefix = cmd_run._argv("cmd", "")[:-1]  # ends in /c "

    def test_text_is_handed_over_verbatim(self):
        for text in ('"a b" & echo x^&y | find "%PATH%" ^', "dir C:\\", "", 'echo \\"q\\"', "echo !x! 100%"):
            with self.subTest(text=text):
                result, spawn = self.run_fake(text, "cmd")
                self.assertEqual(spawn.calls, [(self.prefix + text + '"', self.dir)])
                self.assertIsNone(result.refused_reason)

    def test_autorun_is_skipped_and_only_outer_quotes_are_stripped(self):
        self.assertTrue(self.prefix.endswith('cmd.exe" /d /v:off /s /c "'))

    def test_line_breaks_are_refused(self):
        for text in ("echo a\necho b", "echo a\r", "echo a\r\necho b", "\n"):
            with self.subTest(text=repr(text)):
                self.assert_refused(*self.run_fake(text, "cmd"), "bad_command")

    def test_line_limit_is_8191_utf16_units(self):
        room = 8191 - units(self.prefix) - 1
        result, spawn = self.run_fake("a" * room, "cmd")
        self.assertEqual(units(spawn.calls[0][0]), 8191)
        self.assertIsNone(result.refused_reason)
        self.assert_refused(*self.run_fake("a" * (room + 1), "cmd"), "bad_command")
        text = "a" * (room - 1) + "\U0001F600"  # 8191 code points, but the astral one is two UTF-16 units
        self.assertEqual(len(self.prefix + text + '"'), 8191)
        self.assert_refused(*self.run_fake(text, "cmd"), "bad_command")

    def test_hostile_text_for_cmd_is_refused_or_verbatim(self):
        def check(text):
            result, spawn = self.run_fake(text, "cmd")
            if spawn.calls:
                self.assertEqual(spawn.calls[0][0], self.prefix + text + '"')
                self.assertNotRegex(text, "[\r\n]")
                self.assertLessEqual(units(spawn.calls[0][0]), 8191)
            else:
                self.assertEqual(result.refused_reason, "bad_command")
        each(self, HOSTILE_TEXT, check)


class RealCmdTest(Base):
    """A real cmd.exe in a temp folder: quotes and carets arrive as typed; the line limit is cmd's own."""

    def test_quotes_and_escapes_arrive_verbatim(self):
        if os.name != "nt":
            return  # reason: cmd.exe and job objects are Windows-only; test_parallel allows no new skip
        result = cmd_run.run('echo "a b" & echo x^&y', "cmd", self.dir, timeout_s=60)
        self.assertEqual((result.exit_code, result.stdout, result.refused_reason), (0, '"a b" \r\nx&y\r\n', None))

    def test_the_longest_accepted_line_runs(self):
        if os.name != "nt":
            return  # reason: as above
        room = 8191 - units(cmd_run._argv("cmd", ""))  # _argv(text) is _argv("") plus len(text) units
        text = "rem " + "a" * (room - 4)
        self.assertEqual(units(cmd_run._argv("cmd", text)), 8191)
        result = cmd_run.run(text, "cmd", self.dir, timeout_s=60)
        self.assertEqual((result.exit_code, result.stderr, result.refused_reason), (0, "", None))
        self.assertEqual(cmd_run.run(text + "a", "cmd", self.dir, timeout_s=60).refused_reason, "bad_command")


class EnvTest(Base):
    """CMDRUN2S: env=None keeps spawn(argv, cwd); a dict reaches spawn(..., env=); a bad env spawns nothing."""

    class EnvSpawn(FakeSpawn):
        def __call__(self, argv, cwd, **kw):
            self.calls.append((argv, cwd, kw))
            return self.child

    def setUp(self):
        super().setUp()
        self.sys = Path(self.dir) / "Sys32"
        plant_exes(self.sys)
        patcher = mock.patch.object(cmd_run, "_os_system_dir", return_value=(len(str(self.sys)), str(self.sys)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_env_none_is_the_two_argument_spawn(self):
        result, spawn = self.run_fake()  # FakeSpawn takes (argv, cwd) only: an env kwarg would raise
        self.assertEqual(len(spawn.calls), 1)
        self.assertEqual((result.exit_code, result.refused_reason), (0, None))

    def test_a_dict_env_reaches_spawn_unchanged(self):
        env = {"SystemRoot": r"C:\Windows", "PATH": r"C:\Windows\System32"}
        spawn = self.EnvSpawn()
        result = cmd_run.run("Write-Output ok", "powershell", self.dir, spawn=spawn, clock=lambda: 0.0, env=env)
        self.assertIsNone(result.refused_reason)
        self.assertEqual(len(spawn.calls), 1)
        self.assertEqual(spawn.calls[0][2], {"env": env})
        self.assertIsNot(spawn.calls[0][2]["env"], env)  # a snapshot, not the caller's object

    def test_a_caller_mutation_after_validation_never_reaches_spawn(self):
        env = {"SystemRoot": r"C:\Windows"}
        real_limits = cmd_run._limits

        def mutate(*args):  # runs after the env check, before the spawn
            env["A=B"], env["SystemRoot"] = "c", "x\x00y"
            return real_limits(*args)
        spawn = self.EnvSpawn()
        with mock.patch.object(cmd_run, "_limits", side_effect=mutate):
            result = cmd_run.run("Write-Output ok", "powershell", self.dir, spawn=spawn, clock=lambda: 0.0, env=env)
        self.assertIsNone(result.refused_reason)
        self.assertEqual(spawn.calls[0][2], {"env": {"SystemRoot": r"C:\Windows"}})

    def test_a_bad_env_is_bad_env_and_spawns_nothing(self):
        for env in ({}.items(), [("A", "b")], "A=b", {1: "b"}, {"A": 1}, {"A": None}, {"": "b"}, {"A=B": "c"},
                    {"A\x00": "b"}, {"A": "b\x00c"}):
            with self.subTest(env=repr(env)[:30]):
                spawn = self.EnvSpawn()
                result = cmd_run.run("Write-Output ok", "powershell", self.dir, spawn=spawn, clock=lambda: 0.0,
                                     env=env)
                self.assert_refused(result, spawn, "bad_env")


class SpawnEnvReachesPopenTest(Base):
    """CMDRUN2SFIXF7: the allow-listed env given to run() is the env the real _spawn_owned hands Popen."""

    def test_the_dict_env_reaches_popen_and_the_parent_env_does_not(self):
        if os.name != "nt":
            return  # reason: job objects are Windows-only; test_parallel allows no new skip
        seen = []

        def recording_popen(*args, **kw):  # records, then fails: no process ever starts
            seen.append(kw)
            raise OSError("recorded")
        env = {"SystemRoot": r"C:\Windows", "PATH": r"C:\Windows\System32"}
        with mock.patch.dict(os.environ, {"CMDRUN2SFIXF7_PARENT_ONLY": "leak"}), \
                mock.patch.object(cmd_run.subprocess, "Popen", side_effect=recording_popen):
            result = cmd_run.run("Write-Output ok", "powershell", self.dir, timeout_s=60, env=env)
        self.assertEqual(result, cmd_run.Result(None, "", "", False, False, "spawn_failed"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["env"], env)  # same keys and values, nothing added
        self.assertIsNot(seen[0]["env"], os.environ)
        self.assertNotIn("CMDRUN2SFIXF7_PARENT_ONLY", seen[0]["env"])


class OpenPipe:
    """A pipe that gives its bytes and then stays open until it is released."""

    def __init__(self, data):
        self.chunks, self.waiting, self.release = [data], threading.Event(), threading.Event()

    def read(self, _n):
        if self.chunks:
            return self.chunks.pop()
        self.waiting.set()  # every byte is in the sink by now
        self.release.wait(30)
        return b""


class DecodeTest(Base):
    """CMDOEM1: each stream is strict UTF-8, else the OEM page if it gives only Turkish letters beyond ASCII, else
    UTF-8 with replacement; fakes only."""

    TURKISH = "ş ğ ı İ Ş Ğ ö ü Ç"
    #: Written out, not computed: the bytes that give one of the twelve Turkish letters in each page.
    LETTER_BYTES = {437: b"\x87\x94\x81\x80\x99\x9a", 850: b"\x87\xd5\x94\x81\x80\x99\x9a",
                    857: b"\x87\xa7\x8d\x94\x9f\x81\x80\xa6\x98\x99\x9e\x9a"}

    def run_page(self, out=b"", err=b"", page=857, code=0, **kw):
        source = {"side_effect": page} if isinstance(page, Exception) else {"return_value": page}
        with mock.patch.object(cmd_run, "_oem_code_page", **source):
            result, spawn = self.run_fake(child=FakeChild(out=out, err=err, code=code), **kw)
        self.assertEqual(len(spawn.calls), 1)
        return result

    def run_open(self, out, err, page=437, wait_error=None, kill_releases=True, **kw):
        """Run with streams given as bytes (ended before the wait returns) or as an OpenPipe (still open then)."""
        child, ended, drain = FakeChild(wait_error=wait_error), threading.Semaphore(0), cmd_run._drain
        pipes = [stream for stream in (out, err) if isinstance(stream, OpenPipe)]
        for pipe in pipes:
            self.addCleanup(pipe.release.set)
        child.stdout, child.stderr = (s if isinstance(s, OpenPipe) else io.BytesIO(s) for s in (out, err))
        fake_wait, fake_kill = child.wait, child.kill_tree

        def spy_drain(*args):
            drain(*args)
            ended.release()

        def wait(timeout):  # no clock: the order is fixed by the readers themselves
            for pipe in pipes:
                self.assertTrue(pipe.waiting.wait(30))
            for _ in range(2 - len(pipes)):
                self.assertTrue(ended.acquire(timeout=30))
            return fake_wait(timeout)

        def kill_tree():
            fake_kill()
            for pipe in pipes if kill_releases else ():
                pipe.release.set()
        child.wait, child.kill_tree = wait, kill_tree
        with mock.patch.object(cmd_run, "_oem_code_page", return_value=page), \
                mock.patch.object(cmd_run, "_drain", spy_drain):
            result, _ = self.run_fake(child=child, **kw)
        self.assertEqual(child.kills, 1)
        return result

    def test_neg_a_secret_word_in_a_mixed_stream_is_still_hidden(self):
        value = "ornek-deger-7"
        line = f"Şifre={value}\r\n".encode()
        for page in (437, 850, 857):
            for data in (line + b"\x9f", b"\x9f" + line, line + "ğ".encode("cp857") + b"\r\n" + line, b"\xff" + line):
                with self.subTest(page=page, data=data.hex()):
                    result = self.run_page(data, data, page=page)
                    self.assertEqual(result.decoded_as, ("replaced", "replaced"))
                    self.assertEqual(result.stdout, data.decode("utf-8", "replace"))
                    self.assertIn(value, result.stdout)
                    for text in (result.stdout, result.stderr):
                        self.assertNotIn(value, talk_redact.redact(text).text)

    def test_neg_access_denied_beside_a_broken_byte_is_seen(self):
        phrase = "Erişim engellendi.\r\n".encode()
        for page in (437, 850, 857):
            for data in (b"\x9f\r\n" + phrase, phrase + b"\x9f"):
                with self.subTest(page=page, data=data.hex()):
                    result = self.run_page(err=data, page=page, code=1)
                    self.assertEqual((result.refused_reason, result.decoded_as[1]), ("needs_admin", "replaced"))

    def test_neg_a_double_byte_page_does_not_hide_access_denied(self):
        for page in (932, 936, 949):  # there the broken byte and the "A" after it make one letter
            with self.subTest(page=page):
                result = self.run_page(err=b"\x81Access is denied.", page=page, code=1)
                self.assertEqual((result.refused_reason, result.decoded_as[1]), ("needs_admin", "replaced"))
                self.assertEqual(result.stderr, "\ufffdAccess is denied.")
        self.assertIsNone(self.run_page(err=b"\x81Access is denied.", page=932, code=0).refused_reason)

    def test_neg_a_cut_tail_nothing_can_complete_is_not_dropped(self):
        for tail in (b"\xed\xa0", b"\xed\xbf", b"\xe0\x80", b"\xf0\x80", b"\xf4\x90", b"\xc0", b"\xf5"):
            with self.subTest(tail=tail.hex()):
                result = self.run_page(b"ok " + tail + b"\x80", page=437, out_cap=3 + len(tail))
                self.assertEqual((result.stdout, result.decoded_as[0]),
                                 ((b"ok " + tail).decode("utf-8", "replace"), "replaced"))
                data = "ş ".encode() + tail
                result = self.run_page(data + b"\x80", page=437, out_cap=len(data))
                self.assertEqual((result.stdout, result.decoded_as[0]), (data.decode("utf-8", "replace"), "replaced"))
        for tail in (b"\xed", b"\xed\x9f", b"\xe0\xa0", b"\xf4\x8f"):  # one more byte can still make a letter
            with self.subTest(tail=tail.hex()):
                result = self.run_page(b"ok " + tail + b"\x80", page=437, out_cap=3 + len(tail))
                self.assertEqual((result.stdout, result.decoded_as[0]), ("ok ", "utf-8"))

    def test_neg_a_cut_binary_stream_keeps_its_broken_tail(self):
        for data in (b"A\x00\xe3", codecs.BOM_UTF16_LE + b"A", codecs.BOM_UTF16_BE + b"\xe3"):
            with self.subTest(data=data.hex()):
                result = self.run_page(data + b"\x81\x82", page=437, out_cap=len(data))
                self.assertEqual((result.stdout, result.decoded_as[0]), (data.decode("utf-8", "replace"), "replaced"))
                self.assertTrue(result.truncated)

    def test_neg_a_stream_that_ended_before_the_timeout_keeps_its_last_byte(self):
        late, ended, shown = subprocess.TimeoutExpired("x", 1), b"ok \xe3", "ok \ufffd"
        self.assertEqual(self.run_open(ended, OpenPipe(ended), wait_error=late),
                         cmd_run.Result(None, shown, "ok ", False, True, None, ("replaced", "utf-8"), ("", shown)))
        self.assertEqual(self.run_open(OpenPipe(ended), ended, wait_error=late),
                         cmd_run.Result(None, "ok ", shown, False, True, None, ("utf-8", "replaced"), (shown, "")))
        self.assertEqual(self.run_open(ended, ended, wait_error=late),
                         cmd_run.Result(None, shown, shown, False, True, None, ("replaced", "replaced")))

    def test_neg_a_reader_still_alive_cuts_only_its_own_stream(self):
        data, shown = b"ok \xe3", "ok \ufffd"
        ticks = iter([0.0, 10_000.0, 0.0])  # the stdout reader gets no time to join
        self.assertEqual(self.run_open(OpenPipe(data), data, kill_releases=False, clock=lambda: next(ticks)),
                         cmd_run.Result(0, "ok ", shown, True, False, None, ("utf-8", "replaced"), (shown, "")))
        ticks = iter([0.0, 0.0, 10_000.0])
        self.assertEqual(self.run_open(data, OpenPipe(data), kill_releases=False, clock=lambda: next(ticks)),
                         cmd_run.Result(0, shown, "ok ", True, False, None, ("replaced", "utf-8"), ("", shown)))

    def test_neg_a_pipe_that_breaks_cuts_only_its_own_stream(self):
        data, shown = b"ok \xe3", "ok \ufffd"

        for name, expected in (
                ("stdout", cmd_run.Result(0, "ok ", shown, True, False, None, ("utf-8", "replaced"), (shown, ""))),
                ("stderr", cmd_run.Result(0, shown, "ok ", True, False, None, ("replaced", "utf-8"), ("", shown)))):
            child = FakeChild(out=data, err=data)
            setattr(child, name, mock.Mock(read=mock.Mock(side_effect=[data, OSError("pipe")])))
            with self.subTest(broken=name), mock.patch.object(cmd_run, "_oem_code_page", return_value=437):
                self.assertEqual(self.run_fake(child=child)[0], expected)

    def test_neg_bytes_no_page_can_read_keep_the_replacement_marks(self):
        data = b"a\xd5b\xe7c"  # both bytes are undefined in cp857 and broken as UTF-8
        result = self.run_page(data)
        self.assertEqual(result, cmd_run.Result(0, "a\ufffdb\ufffdc", "", False, False, None, ("replaced", "utf-8")))

    def test_neg_an_unknown_code_page_number_falls_back(self):
        for page in (99999, 0, -1, None, 10 ** 5000, "x\x00", OSError("no api"), AttributeError("WinDLL")):
            with self.subTest(page=repr(type(page))):
                result = self.run_page(b"dosya \x9f", page=page)
                self.assertEqual((result.stdout, result.decoded_as), ("dosya \ufffd", ("replaced", "utf-8")))
                self.assertIsNone(result.refused_reason)

    def test_neg_a_cut_utf8_letter_does_not_switch_the_page(self):
        for letter in ("ş", "€", "😀"):
            raw = letter.encode()
            for kept in range(1, len(raw)):
                with self.subTest(letter=ascii(letter), kept=kept):
                    result = self.run_page(b"ab" + raw, page=437, out_cap=2 + kept)
                    self.assertEqual(result, cmd_run.Result(0, "ab", "", True, False, None, marked=("ab\ufffd", "")))

    def test_neg_a_letter_broken_by_the_timeout_does_not_switch_the_page(self):
        result = self.run_open(OpenPipe("ığ".encode()[:3]), OpenPipe("ş€".encode()[:4]),
                               wait_error=subprocess.TimeoutExpired("x", 1))
        self.assertEqual(result, cmd_run.Result(None, "ı", "ş", False, True, None,
                                                marked=("ı\ufffd", "ş\ufffd")))

    def test_neg_a_broken_tail_without_a_cut_is_not_dropped(self):
        result = self.run_page(b"ab\xc5", page=437)
        self.assertEqual((result.stdout, result.decoded_as[0]), ("ab\ufffd", "replaced"))
        result = self.run_page(b"ab\x94", page=437)
        self.assertEqual((result.stdout, result.decoded_as[0]), ("abö", "oem"))
        result = self.run_page(b"ab\xe7")
        self.assertEqual((result.stdout, result.decoded_as[0]), ("ab\ufffd", "replaced"))

    def test_neg_a_broken_byte_before_the_cut_is_not_hidden_by_it(self):
        result = self.run_page(b"\x9f" + "aş".encode(), out_cap=3)
        self.assertEqual((result.stdout, result.decoded_as[0]), ("\ufffda\ufffd", "replaced"))

    def test_neg_a_cut_in_one_stream_does_not_excuse_the_other(self):
        # stderr is over the cap, stdout is not: only stderr may drop its broken tail.
        result = self.run_page(b"a\xc5", b"ab\xc5\x9f", page=437, out_cap=3)
        self.assertEqual(result, cmd_run.Result(0, "a\ufffd", "ab", True, False, None,
                                                ("replaced", "utf-8"), ("", "ab\ufffd")))
        result = self.run_page(b"ab\xc5\x9f", b"a\xc5", page=437, out_cap=3)
        self.assertEqual(result, cmd_run.Result(0, "ab", "a\ufffd", True, False, None,
                                                ("utf-8", "replaced"), ("ab\ufffd", "")))

    def test_neg_nul_bytes_and_utf16_are_read_as_before(self):
        for data in (b"a\x00\x9f", "ş".encode("utf-16"), codecs.BOM_UTF16_LE + b"\x5f\x01",
                     codecs.BOM_UTF16_BE + b"\x01\x5f"):
            with self.subTest(data=data.hex()):
                result = self.run_page(data, page=437)
                self.assertEqual((result.stdout, result.decoded_as[0]), (data.decode("utf-8", "replace"), "replaced"))
        plain = "ok".encode("utf-16-le")  # valid UTF-8 with NULs in it
        self.assertEqual(self.run_page(plain).stdout, "o\x00k\x00")

    def test_turkish_letters_in_the_oem_page_are_read(self):
        data = f"{self.TURKISH}\r\n".encode("cp857")
        self.assertIn("\ufffd", data.decode("utf-8", "replace"))
        result = self.run_page(data)
        self.assertEqual(result, cmd_run.Result(0, f"{self.TURKISH}\r\n", "", False, False, None, ("oem", "utf-8"),
                                                (data.decode("utf-8", "replace"), "")))

    def test_utf8_output_stays_as_it_is(self):
        for text in ("", "plain", self.TURKISH, "\ufeffbom ş", "€ 😀"):
            with self.subTest(text=ascii(text)), \
                    mock.patch.object(cmd_run, "_oem_code_page", side_effect=AssertionError("not needed")) as page:
                result, _ = self.run_fake(child=FakeChild(out=text.encode(), err=text.encode()))
                self.assertEqual(result, cmd_run.Result(0, text, text, False, False, None))
                self.assertEqual(result.decoded_as, ("utf-8", "utf-8"))
                page.assert_not_called()

    def test_access_denied_in_turkish_is_seen(self):
        for encoding, way in (("cp857", "oem"), ("utf-8", "utf-8")):
            with self.subTest(encoding=encoding):
                data = "Erişim engellendi.\r\n".encode(encoding)
                marked = ("", data.decode("utf-8", "replace") if way == "oem" else "")
                result = self.run_page(err=data, code=1)
                self.assertEqual(result, cmd_run.Result(1, "", "Erişim engellendi.\r\n", False, False, "needs_admin",
                                                        ("utf-8", way), marked))
        english = self.run_page(err="ş: Access is denied.".encode("cp857"), code=1)
        self.assertEqual((english.refused_reason, english.decoded_as[1]), ("needs_admin", "oem"))
        self.assertIsNone(self.run_page(err="Erişim engellendi.".encode("cp857"), code=0).refused_reason)

    def test_each_stream_is_decided_on_its_own(self):
        utf, oem = "ğ".encode(), "ğ".encode("cp857")
        for out, err, ways in ((utf, oem, ("utf-8", "oem")), (oem, utf, ("oem", "utf-8"))):
            with self.subTest(ways=ways):
                result = self.run_page(out, err)
                self.assertEqual((result.stdout, result.stderr, result.decoded_as), ("ğ", "ğ", ways))
        # One stream is one decision: beside a UTF-8 letter an OEM line is marked, not read in the page.
        both = self.run_page(utf + b"\n" + oem)
        self.assertEqual((both.stdout, both.decoded_as[0]), ("ğ\n\ufffd", "replaced"))

    def test_the_real_page_source_gives_a_number(self):
        if os.name != "nt":
            return  # GetOEMCP exists only on Windows; elsewhere the fallback test covers it
        self.assertIs(type(cmd_run._oem_code_page()), int)
        self.assertGreater(cmd_run._oem_code_page(), 0)

    def test_a_refusal_has_the_default_way(self):
        result, _ = self.run_fake(None)
        self.assertEqual((result.refused_reason, result.decoded_as, result.marked),
                         ("bad_command", ("utf-8", "utf-8"), ("", "")))

    def readings(self, secret, data, page, way="oem", **kw):
        """Both streams from ``data``: the text alone lets ``secret`` out, the marked reading hides it."""
        result = self.run_page(data, data, page=page, **kw)
        self.assertEqual(result.decoded_as, (way, way))
        for text, marked in zip((result.stdout, result.stderr), result.marked, strict=True):
            self.assertIn(secret, talk_redact.redact(text).text)
            self.assertNotIn(secret, talk_redact.redact(marked).text)
            self.assertIn("\ufffd", marked)

    def test_neg_a_letter_of_the_page_before_a_key_is_seen_in_the_marked_reading(self):
        for key in ("sk-" + "a1B2" * 5, "ghp_" + "a1B2" * 5):
            for page, letters in self.LETTER_BYTES.items():
                for byte in range(0x80, 0x100):
                    data = b"key: " + bytes([byte]) + key.encode() + b"\r\n"
                    with self.subTest(key=key[:4], page=page, byte=hex(byte)):
                        if byte in letters:
                            self.readings(key, data, page)
                        else:  # any other letter or sign of the page: marked, so hidden in the text itself
                            result = self.run_page(data, page=page)
                            self.assertEqual((result.stdout, result.decoded_as[0], result.marked[0]),
                                             (data.decode("utf-8", "replace"), "replaced", ""))
                            self.assertNotIn(key, talk_redact.redact(result.stdout).text)

    def test_neg_no_single_byte_before_a_key_hides_it_from_both_readings(self):
        key = "sk-" + "a1B2" * 5
        for page in (437, 850, 857, 932, 936, 949):
            for byte in range(0x80, 0x100):
                with self.subTest(page=page, byte=hex(byte)):
                    result = self.run_page(bytes([byte]) + key.encode(), page=page)
                    seen = [talk_redact.redact(text).text for text in (result.stdout, result.marked[0]) if key in text]
                    self.assertTrue(any(key not in text for text in seen))  # the redactor hid it, not the page

    def test_neg_a_double_byte_page_that_takes_a_letter_of_the_word(self):
        value = "ornek-deger-7"
        for word in ("password", "token", "secret"):
            data = f"\udc81{word}={value}".encode("ascii", "surrogateescape")
            with self.subTest(word=word):
                for page in (932, 936, 949):
                    result = self.run_page(data, page=page)
                    self.assertEqual((result.stdout, result.decoded_as[0]), (f"\ufffd{word}={value}", "replaced"))
                    self.assertNotIn(value, talk_redact.redact(result.stdout).text)

    def test_neg_a_dropped_cut_tail_stays_in_the_marked_reading(self):
        for word in ("password1234", "token1234"):
            for tail in (b"\xc5", b"\xe2\x82", b"\xf0\x9f\x98"):
                data = word.encode() + tail
                with self.subTest(word=word, tail=tail.hex()):
                    self.readings(word, data + b"\x80" * 4, 437, way="utf-8", out_cap=len(data))

    def test_neg_a_stream_open_at_the_timeout_keeps_its_marked_reading(self):
        key = b"sk-" + b"a1B2" * 5
        result = self.run_open(OpenPipe(b"\x94" + key), OpenPipe(b"password1234\xc5"),
                               wait_error=subprocess.TimeoutExpired("x", 1))
        self.assertEqual(result.marked, ("\ufffd" + key.decode(), "password1234\ufffd"))
        self.assertEqual((result.stdout, result.stderr), ("ö" + key.decode(), "password1234"))
        self.assertEqual(result.decoded_as, ("oem", "utf-8"))

    def test_neg_a_byte_that_arrives_late_does_not_split_the_two_readings(self):
        sinks, real_sink, real_decode = [], cmd_run._Sink, cmd_run._decode

        def sink():
            sinks.append(real_sink())
            return sinks[-1]

        def decode(data, cut):
            read = real_decode(data, cut)
            for one in sinks:
                one.data += b"\x9f"  # a reader that is still alive completes the letter
            return read

        data, ticks = b"password1234\xc5", iter([0.0, 10_000.0, 10_000.0])  # neither reader gets time to join
        with mock.patch.object(cmd_run, "_Sink", sink), mock.patch.object(cmd_run, "_decode", decode):
            result = self.run_open(OpenPipe(data), OpenPipe(data), kill_releases=False, clock=lambda: next(ticks))
        self.assertEqual((result.stdout, result.stderr), ("password1234",) * 2)
        self.assertEqual(result.marked, ("password1234\ufffd",) * 2)

    def test_neg_a_word_only_the_page_spells_is_still_seen_in_the_text(self):
        result = self.run_page("şifre=ornek-deger-7".encode("cp857"))
        self.assertNotIn("ornek-deger-7", talk_redact.redact(result.stdout).text)
        self.assertIn("ornek-deger-7", talk_redact.redact(result.marked[0]).text)  # why both are needed

    def assert_as_on_main(self, data, page):
        """Both streams from ``data`` show the UTF-8 reading with replacement marks and no other reading."""
        result, shown = self.run_page(data, data, page=page), data.decode("utf-8", "replace")
        self.assertIn("\ufffd", shown)
        self.assertEqual(result, cmd_run.Result(0, shown, shown, False, False, None, ("replaced", "replaced")))
        return result

    def test_neg_an_ansi_stream_does_not_carry_a_password_in_the_oem_page(self):
        # CDX-CMDOEM1FIX2 F1: cp1254 "sifre=" (with the cedilla) and an all non-ASCII value on a cp857 computer.
        for label in ("şifre=", "Şifre: ", "parola şu: "):
            data = (label + "öü" * 6 + "\r\n").encode("cp1254")
            for page in (437, 850, 857):
                with self.subTest(label=ascii(label), page=page):
                    result = self.assert_as_on_main(data, page)
                    self.assertEqual({c for c in result.stdout if not c.isascii()}, {"\ufffd"})  # no byte comes back
        for letter in "çğıöşüÇĞİÖŞÜ":
            with self.subTest(letter=ascii(letter)):
                self.assert_as_on_main(b"dosya " + letter.encode("cp1254") + b" ad", 857)

    def test_neg_a_page_reading_with_any_other_letter_or_sign_is_not_taken(self):
        for page, text in ((857, "│ şifre │"), (857, "ş ─"), (857, "ş 5°"), (857, "ş é"), (857, "ñ"), (857, "ş\xa0ğ"),
                           (850, "Zugriff für Gäste"), (850, "groß"), (437, "ö £"), (437, "é"), (852, "ş ł"),
                           (852, "ş ő"), (932, "アクセス"), (936, "访问"), (936, "ü 问"), (949, "액세스")):
            with self.subTest(page=page, text=ascii(text)):
                self.assert_as_on_main(text.encode(f"cp{page}"), page)
        for data in (b"\xd5" + "ş".encode(), b"\xd5\x87 \x94", "é\n".encode() + b"\x9f", b"\x9f\x00", bytes(range(0x80, 0x100))):
            with self.subTest(data=data[:8].hex()):
                self.assert_as_on_main(data, 850 if data[:1] == b"\xd5" else 857)

    def test_each_of_the_twelve_letters_is_read_in_the_page(self):
        for page, letters in self.LETTER_BYTES.items():
            for byte in letters:
                data = b"ad " + bytes([byte]) + b" x"
                with self.subTest(page=page, byte=hex(byte)):
                    result = self.run_page(data, page=page)
                    self.assertEqual((result.decoded_as[0], result.marked[0]), ("oem", "ad \ufffd x"))
                    self.assertEqual(result.stdout, data.decode(f"cp{page}"))
                    self.assertIn(result.stdout[3], "çğıöşüÇĞİÖŞÜ")

    def test_neg_access_denied_the_page_spells_is_seen_when_the_marks_are_shown(self):
        phrase = "Erişim engellendi.\r\n".encode("cp857")
        for data in (b"\xc4\xc4\r\n" + phrase, phrase + "é\n".encode(), b"\xd5 " + phrase, b"\x00" + phrase):
            with self.subTest(data=data.hex()):
                result = self.run_page(err=data, code=1)
                self.assertEqual((result.refused_reason, result.decoded_as[1]), ("needs_admin", "replaced"))
                self.assertEqual(result.stderr, data.decode("utf-8", "replace"))
                self.assertIsNone(self.run_page(err=data, code=0).refused_reason)
                self.assertIsNone(self.run_page(out=data, code=1).refused_reason)

    def test_the_marked_reading_is_empty_when_the_text_is_that_reading(self):
        for data in (b"", b"plain", self.TURKISH.encode(), "ş ".encode() + b"\x9f", b"a\x00\x9f"):
            with self.subTest(data=data.hex()):
                result = self.run_page(data, data)
                self.assertEqual(result.marked, ("", ""))
                self.assertEqual(result.stdout, data.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
