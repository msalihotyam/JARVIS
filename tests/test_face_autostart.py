"""SVCAUTOSTART1: per-user logon autostart add/remove/status for the service watcher.

A fake registry object stands in for winreg; the real winreg functions are patched to fail, so the
real registry is never opened. TEMP dirs only: no network, no database; the one child process
(LogonTests) runs the registered watcher file against a TEMP root it refuses, so nothing starts.
"""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import os
import re
import subprocess  # nosec B404 - LogonTests runs this repo's watch.py with a fixed argv, no shell
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis import app_home  # noqa: E402
from jarvis.face import autostart, launch  # noqa: E402
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each, narrow_stdout  # noqa: E402

PATH = Path(autostart.__file__).resolve()
SRC = PATH.read_text(encoding="utf-8")
JARVIS = PATH.parents[1]
HKCU = 0x80000001


LIMIT = autostart.RUN_MAX


def no_limit(case):
    """The temp folders of a parallel run are long; the limit has its own test and is off in all others."""
    patcher = mock.patch.object(autostart, "RUN_MAX", sys.maxsize)
    patcher.start()
    case.addCleanup(patcher.stop)


class FakeKey:
    def __init__(self, reg):
        self.reg = reg

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.reg.calls.append("Close")
        return False


class FakeReg:
    """In-memory Run key: records every call; `fail` names one call that raises PermissionError."""
    HKEY_CURRENT_USER = HKCU
    KEY_QUERY_VALUE = 0x1
    KEY_SET_VALUE = 0x2
    REG_SZ = 1

    def __init__(self, values=None, key_exists=True, fail=None):
        self.values = dict(values or {})
        self.key_exists = key_exists
        self.fail = fail
        self.calls, self.opened, self.written = [], [], []

    def _call(self, name):
        self.calls.append(name)
        if self.fail == name:
            raise PermissionError(13, "Erişim engellendi C:\\gizli\\yol", None, 5)

    def _open(self, name, root, path, reserved, access):
        self._call(name)
        self.opened.append((name, root, path, reserved, access))
        if not self.key_exists:
            raise FileNotFoundError(2, "yok", None, 2)
        return FakeKey(self)

    def OpenKey(self, root, path, reserved=0, access=0x20019):
        return self._open("OpenKey", root, path, reserved, access)

    def CreateKeyEx(self, root, path, reserved=0, access=0x20006):
        self.key_exists = True
        return self._open("CreateKeyEx", root, path, reserved, access)

    def QueryValueEx(self, key, name):
        self._call("QueryValueEx")
        if name not in self.values:
            raise FileNotFoundError(2, "yok", None, 2)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, data):
        self._call("SetValueEx")
        self.written.append((name, reserved, kind, data))
        self.values[name] = data

    def DeleteValue(self, key, name):
        self._call("DeleteValue")
        if name not in self.values:
            raise FileNotFoundError(2, "yok", None, 2)
        del self.values[name]


class Base(unittest.TestCase):
    def setUp(self):
        no_limit(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "python.exe").write_bytes(b"")
        (self.dir / "pythonw.exe").write_bytes(b"")
        self.python = str(self.dir / "python.exe")
        self.root = self.dir / "repo kökü"
        self.data = f'"{self.dir / "pythonw.exe"}" "{autostart.WATCH}" --root "{self.root}"'
        try:
            import winreg
        except ImportError:
            return
        for name in ("OpenKey", "OpenKeyEx", "CreateKey", "CreateKeyEx", "SetValueEx", "SetValue",
                     "QueryValueEx", "QueryValue", "DeleteValue", "DeleteKey", "ConnectRegistry"):
            patcher = mock.patch.object(winreg, name, side_effect=AssertionError("real registry opened"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def go(self, argv, reg, python=None, root=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = autostart.main(argv, reg=reg, python_exe=python or self.python, root=root or self.root)
        return code, out.getvalue().splitlines()


class TableTests(Base):
    def test_add_fresh_writes_exactly_the_quoted_watch_line_under_hkcu_run(self):
        reg = FakeReg({"OneDrive": "x"})
        self.assertEqual(self.go(["add"], reg), (0, ["kaydedildi"]))
        self.assertEqual(reg.values, {"OneDrive": "x", "JARVIS": self.data})
        self.assertEqual(reg.written, [("JARVIS", 0, FakeReg.REG_SZ, self.data)])
        self.assertEqual([o[1:4] for o in reg.opened], [(HKCU, autostart.RUN_KEY, 0)])
        self.assertEqual(autostart.RUN_KEY, r"Software\Microsoft\Windows\CurrentVersion\Run")
        self.assertEqual(autostart.VALUE_NAME, "JARVIS")

    def test_add_same_is_a_no_op(self):
        reg = FakeReg({"JARVIS": self.data})
        self.assertEqual(self.go(["add"], reg), (0, ["zaten kayıtlı"]))
        self.assertNotIn("SetValueEx", reg.calls)

    def test_add_different_prints_the_old_data_on_one_line_then_replaces(self):
        reg = FakeReg({"JARVIS": "eski\r\nsatır", "OneDrive": "x"})
        code, lines = self.go(["add"], reg)
        self.assertEqual((code, lines), (0, ["eski kayıt: eski\\r\\nsatır", "kaydedildi (eski kayıt değiştirildi)"]))
        self.assertEqual(reg.values, {"JARVIS": self.data, "OneDrive": "x"})

    def test_add_creates_a_missing_run_key(self):
        reg = FakeReg(key_exists=False)
        self.assertEqual(self.go(["add"], reg), (0, ["kaydedildi"]))
        self.assertEqual(reg.opened[0][0], "CreateKeyEx")

    def test_remove_present_deletes_only_the_jarvis_value(self):
        reg = FakeReg({"JARVIS": self.data, "OneDrive": "x"})
        self.assertEqual(self.go(["remove"], reg), (0, ["kayıt silindi"]))
        self.assertEqual(reg.values, {"OneDrive": "x"})
        self.assertEqual(reg.opened[0][1:], (HKCU, autostart.RUN_KEY, 0, FakeReg.KEY_QUERY_VALUE | FakeReg.KEY_SET_VALUE))

    def test_remove_absent_value_or_key(self):
        for reg in (FakeReg({"OneDrive": "x"}), FakeReg(key_exists=False)):
            with self.subTest(key=reg.key_exists):
                self.assertEqual(self.go(["remove"], reg), (0, ["kayıt yok"]))
                self.assertNotIn("DeleteValue", reg.calls)

    def test_status_both_and_read_only(self):
        reg = FakeReg({"JARVIS": self.data})
        self.assertEqual(self.go(["status"], reg), (0, [f"kayıtlı: {self.data}"]))
        self.assertEqual(reg.opened[0][1:], (HKCU, autostart.RUN_KEY, 0, FakeReg.KEY_QUERY_VALUE))
        self.assertEqual(self.go(["status"], FakeReg({"JARVIS": "a\nb"})), (0, ["kayıtlı: a\\nb"]))
        for reg in (FakeReg(), FakeReg(key_exists=False)):
            self.assertEqual(self.go(["status"], reg), (0, ["kayıt yok"]))
            self.assertNotIn("SetValueEx", reg.calls)

    def test_the_default_registry_is_the_lazily_imported_winreg(self):
        fake = FakeReg()
        with mock.patch.dict(sys.modules, {"winreg": fake}):
            self.assertEqual(self.go(["add"], None), (0, ["kaydedildi"]))
        self.assertEqual(fake.values, {"JARVIS": self.data})

    def test_defaults_use_pythonw_beside_sys_executable_and_the_launch_root(self):
        self.assertEqual(autostart.ROOT, launch.ROOT)
        self.assertEqual(autostart.WATCH, launch.ROOT / "jarvis" / "face" / "watch.py")
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        expected = (f'"{pythonw}" "{autostart.WATCH}" --root "{launch.ROOT}"' if pythonw.is_file()
                    else autostart.Refused("pythonw_missing"))
        self.assertEqual(autostart.command(), expected)


class RefusalTests(Base):
    def test_bad_argv_is_usage_and_exit_2(self):
        for argv in ([], ["add", "add"], ["status", "x"], ["ADD"], ["add "], ["--help"], [None], 5, ["", "remove"]):
            with self.subTest(argv=argv):
                reg = FakeReg()
                self.assertEqual(self.go(argv, reg), (2, [autostart.USAGE]))
                self.assertEqual(reg.calls, [])

    def test_hostile_words_are_usage(self):
        def check(value):
            reg = FakeReg()
            code, lines = self.go([value], reg)
            self.assertEqual((code, len(lines), reg.calls), (2, 1, []))
        each(self, HOSTILE_TEXT, check)

    def test_argv_none_reads_sys_argv(self):
        with mock.patch.object(sys, "argv", ["autostart", "status"]):
            self.assertEqual(self.go(None, FakeReg()), (0, ["kayıt yok"]))

    def test_pythonw_missing_is_refused_before_the_registry(self):
        (self.dir / "pythonw.exe").unlink()
        reg = FakeReg()
        self.assertEqual(self.go(["add"], reg), (2, ["reddedildi: pythonw_missing"]))
        self.assertEqual(reg.calls, [])

    def test_quote_line_break_or_nul_in_either_path_is_refused(self):
        for bad in ('a"b', "a\nb", "a\rb", "a\0b"):
            for python, root in ((self.python, self.dir / bad), (str(self.dir / bad / "python.exe"), self.root)):
                with self.subTest(bad=bad, python=python):
                    reg = FakeReg()
                    self.assertEqual(self.go(["add"], reg, python=python, root=root), (2, ["reddedildi: path"]))
                    self.assertEqual(reg.calls, [])

    def test_quote_line_break_or_nul_in_the_watch_path_is_refused(self):
        for bad in ('a"b', "a\nb", "a\rb", "a\0b"):
            with self.subTest(bad=bad), mock.patch.object(autostart, "WATCH", self.dir / bad / "watch.py"):
                reg = FakeReg()
                self.assertEqual(self.go(["add"], reg), (2, ["reddedildi: path"]))
                self.assertEqual(reg.calls, [])

    def test_a_python_or_root_that_is_not_a_path_is_refused_not_raised(self):
        for python, root in ((5, self.root), (self.python, 5), (object(), self.root)):
            with self.subTest(python=python, root=root):
                reg = FakeReg()
                self.assertEqual(self.go(["add"], reg, python=python, root=root), (2, ["reddedildi: path"]))
                self.assertEqual(reg.calls, [])

    def test_hostile_roots_give_a_well_formed_line_or_a_refusal(self):
        def check(value):
            data = autostart.command(self.python, self.dir / value)
            if isinstance(data, autostart.Refused):
                self.assertIn(data.reason, ("path", "pythonw_missing"))
                return
            self.assertEqual(data.count('"'), 6)
            self.assertFalse(any(c in data for c in "\r\n\0"))
        each(self, HOSTILE_PATH_PARTS, check)
        each(self, HOSTILE_TEXT, check)

    def test_a_drive_or_share_root_survives_windows_command_line_parsing(self):
        import ctypes  # Windows parses the Run value with CommandLineToArgvW rules

        parse = ctypes.windll.shell32.CommandLineToArgvW
        parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
        parse.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
        for root in ("C:\\", "\\\\srv\\share\\", self.dir / "kökü x"):
            with self.subTest(root=root):
                data = autostart.command(self.python, root)
                n = ctypes.c_int()
                argv = parse(data, ctypes.byref(n))
                try:
                    got = [argv[i] for i in range(n.value)]
                finally:
                    ctypes.windll.kernel32.LocalFree(argv)
                want = [str(Path(self.python).with_name("pythonw.exe")), str(autostart.WATCH), "--root"]
                self.assertEqual(got, want + [str(Path(root))])

    def test_off_windows_prints_yalniz_windows(self):
        with mock.patch.dict(sys.modules, {"winreg": None}):
            for word in autostart.WORDS:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(autostart.main([word]), 2)
                self.assertEqual(out.getvalue().splitlines(), ["yalnız Windows"])

    def test_import_works_without_winreg(self):
        spec = importlib.util.spec_from_file_location("autostart_probe", PATH)
        probe = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"winreg": None, "autostart_probe": probe}):
            spec.loader.exec_module(probe)
        self.assertEqual(probe.VALUE_NAME, "JARVIS")

    def test_a_console_that_cannot_encode_the_line_still_gets_it(self):
        with narrow_stdout() as stream:
            code = autostart.main(["status"], reg=FakeReg())
            stream.flush()
            text = stream.buffer.getvalue().decode("cp1252")
        self.assertEqual((code, text.strip()), (0, "kay?t yok"))


class LogonTests(Base):
    """F1: the registered data starts the watcher with no working directory of its own."""

    def test_the_registered_form_runs_the_watcher_from_any_cwd_without_jarvis_on_the_path(self):
        self.root.mkdir()
        data = autostart.command(self.python, self.root)
        m = re.fullmatch(r'"([^"]+)" "([^"]+)" --root "([^"]+)"', data)
        self.assertIsNotNone(m, data)
        self.assertEqual(m.groups(), (str(self.dir / "pythonw.exe"), str(launch.ROOT / "jarvis" / "face" / "watch.py"),
                                      str(self.root)))
        env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONPATH", "PYTHONHOME")}
        env["PYTHONUTF8"] = "1"
        for decoy in (False, True):  # a cwd holding its own "jarvis" package must not be the one imported
            with self.subTest(decoy=decoy), tempfile.TemporaryDirectory() as cwd:
                if decoy:
                    (Path(cwd) / "jarvis").mkdir()
                    (Path(cwd) / "jarvis" / "__init__.py").write_text("raise SystemExit(9)\n", encoding="utf-8")
                # python.exe in place of pythonw.exe (the stub) so the refusal line can be read
                done = subprocess.run([sys.executable, m.group(2), "--root", m.group(3)], cwd=cwd, env=env,  # nosec B603
                                      capture_output=True, text=True, encoding="utf-8", timeout=60)
                self.assertNotIn("ModuleNotFoundError", done.stderr)
                self.assertEqual((done.returncode, done.stdout), (2, "izleyici başlamadı: root\n"), done.stderr)
        self.assertEqual(list(self.root.iterdir()), [])  # a refused root: nothing started, nothing written


class RenewTests(unittest.TestCase):
    """`renew`: the active version moved; the entry of the operator follows it or is left alone."""

    def setUp(self):
        no_limit(self)
        tmp = tempfile.TemporaryDirectory(prefix="e7renew ")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.main, self.old, self.new = (self.tmp / name for name in ("main", "old", "new"))
        self.main.mkdir()
        (self.tmp / "pythonw.exe").touch()
        for folder in (self.old, self.new):
            (folder / "jarvis" / "face").mkdir(parents=True)
            (folder / "jarvis" / "face" / "watch.py").touch()
            app_home.write(folder, home=self.main)

    def line(self, folder, root=None, flag=None):
        flag = flag or (" " if folder == self.main else " -B ")
        return f'"{self.tmp / "pythonw.exe"}"{flag}"{folder}\\jarvis\\face\\watch.py" --root "{root or self.main}"'

    def renew(self, value, folder=None, **kw):
        reg = FakeReg({} if value is None else {"JARVIS": value}, **kw)
        said = autostart.renew(folder or self.new, reg)
        return None if said is None else said.reason, reg

    def test_the_entry_names_the_new_version_and_a_second_call_writes_nothing(self):
        for old in (self.line(self.old), self.line(self.main), self.line(self.old, flag=" "),
                    self.line(self.new, flag=" ")):
            said, reg = self.renew(old)
            self.assertEqual((said, reg.values), (None, {"JARVIS": self.line(self.new)}))
            self.assertIsNone(autostart.renew(self.new, reg))
            self.assertEqual(len(reg.written), 1)

    def test_neg_no_entry_stays_no_entry(self):
        for kw in ({}, {"key_exists": False}):
            said, reg = self.renew(None, **kw)
            self.assertEqual((said, reg.values, reg.written), (None, {}, []))

    def test_neg_an_entry_that_is_not_ours_is_left_alone(self):
        for value in ("", "calc.exe", 5, b"x", '""""""', self.line(self.old) + " --more", self.line(self.old, self.tmp),
                      self.line(self.old).replace("watch.py", "other.py"), self.line(self.old) + '"',
                      self.line(self.old, flag=" -B -x "), self.line(self.old, flag=" -c ")):
            said, reg = self.renew(value)
            self.assertIn(said, ("other", "pythonw_missing"), value)
            self.assertEqual((reg.values, reg.written), ({"JARVIS": value}, []))

    def test_neg_a_foreign_entry_is_not_probed(self):
        unc = self.line(self.old).replace(str(self.tmp / "pythonw.exe"), r"\\server\share\pythonw.exe")
        nt = [unc.replace(r"\\server", start) for start in (r"\??\UNC\server", "/??/UNC/server", r"\GLOBAL??\UNC\server")]
        foreign = (unc, *nt, unc.replace("\\", "/"), unc.replace(str(self.main), r"\\server\share"),
                   self.line(self.old, r"\\server\share"), self.line(self.old) + " --more",
                   self.line(self.old, self.tmp), self.line(self.old).replace("watch.py", "other.py"))
        looked, real = [], Path.is_file

        def probe(path, *args, **kw):
            looked.append(str(path))
            return real(path, *args, **kw)
        with mock.patch.object(Path, "is_file", probe):
            for value in foreign:
                said, reg = self.renew(value)
                self.assertEqual((said, reg.values, reg.written, looked), ("other", {"JARVIS": value}, [], []), value)
            self.assertIsNone(self.renew(self.line(self.old))[0])            # control: an entry of ours is looked at
        self.assertIn(str(self.tmp / "pythonw.exe"), looked)

    def test_neg_a_run_command_over_the_limit_is_refused(self):
        self.assertEqual(LIMIT, 260)
        most = len(self.line(self.new)) + 9
        for name, fits in (("n" * 9, True), ("n" * 10, False), ("n" * 8 + "\U0001f600", False)):  # one sign, two for Windows
            folder = self.tmp / ("new" + name)
            (folder / "jarvis" / "face").mkdir(parents=True)
            (folder / "jarvis" / "face" / "watch.py").touch()
            self.assertIs(type(app_home.write(folder, home=self.main)), app_home.Ok)
            with self.subTest(name=name), mock.patch.object(autostart, "RUN_MAX", most):
                said, reg = self.renew(self.line(self.old), folder)
                line = self.line(folder if fits else self.old)
                self.assertEqual((said, reg.values), (None if fits else "too_long", {"JARVIS": line}))
                self.assertEqual(len(reg.written), int(fits))
                self.assertEqual(autostart.command(self.tmp / "python.exe", code=folder),
                                 line if fits else autostart.Refused("too_long"))

    def test_neg_a_folder_that_is_no_whole_marked_copy_is_refused(self):
        bare = self.tmp / "bare"
        bare.mkdir()
        (self.old / app_home.MARKER).write_text("{", encoding="utf-8")
        for folder in (bare, self.old, self.main, self.tmp / "missing", 5, "\0"):
            said, reg = self.renew(self.line(self.old), folder)
            self.assertEqual((said, reg.written), ("root", []), folder)
        (self.new / "jarvis" / "face" / "watch.py").unlink()
        self.assertEqual(self.renew(self.line(self.old))[0], "watch_missing")
        (self.tmp / "pythonw.exe").unlink()
        self.assertEqual(self.renew(self.line(self.old))[0], "pythonw_missing")

    def test_neg_a_registry_error_or_a_second_writer_is_told(self):
        for call in ("OpenKey", "QueryValueEx", "SetValueEx"):
            said, reg = self.renew(self.line(self.old), fail=call)
            self.assertEqual((said, reg.values), ("registry_PermissionError", {"JARVIS": self.line(self.old)}))
        reg = FakeReg({"JARVIS": self.line(self.old)})
        write = reg.SetValueEx

        def raced(*args):
            write(*args)
            reg.values["JARVIS"] = "calc.exe"
        reg.SetValueEx = raced
        self.assertEqual(autostart.renew(self.new, reg), autostart.Refused("changed_meanwhile"))

    def test_neg_without_winreg_it_is_told_and_with_it_the_real_module_is_used(self):
        with mock.patch.dict(sys.modules, {"winreg": None}):
            self.assertEqual(autostart.renew(self.new), autostart.Refused("windows_only"))
        fake = FakeReg({"JARVIS": self.line(self.old)})
        with mock.patch.dict(sys.modules, {"winreg": fake}):
            self.assertIsNone(autostart.renew(self.new))
        self.assertEqual(fake.values, {"JARVIS": self.line(self.new)})

    def test_neg_a_falsy_root_is_refused_not_replaced(self):
        for root in (False, 0, b"", [], {}):
            self.assertEqual(autostart.command(self.tmp / "python.exe", root), autostart.Refused("path"), root)
        with mock.patch.object(autostart, "ROOT", self.new):
            self.assertEqual(autostart.command(self.tmp / "python.exe", ""), autostart.Refused("root"))

    def test_only_a_stored_copy_is_started_without_bytecode(self):
        python = self.tmp / "python.exe"
        self.assertEqual(autostart.command(python, code=self.new), self.line(self.new))
        (self.main / "jarvis" / "face").mkdir(parents=True)
        (self.main / "jarvis" / "face" / "watch.py").touch()
        self.assertEqual(autostart.command(python, code=self.main), self.line(self.main))

    def test_the_file_run_directly_finds_its_package(self):
        done = subprocess.run([sys.executable, str(PATH), "no-such-word"], cwd=self.tmp,  # nosec B603 - fixed argv
                              env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual((done.returncode, "Traceback" in done.stderr), (2, False), done.stderr[-80:])


class ErrorTests(Base):
    def test_a_registry_error_prints_class_and_winerror_only_exit_3(self):
        cases = {"add": ("CreateKeyEx", "QueryValueEx", "SetValueEx"), "remove": ("OpenKey", "QueryValueEx", "DeleteValue"),
                 "status": ("OpenKey", "QueryValueEx")}
        for word, calls in cases.items():
            for call in calls:
                with self.subTest(word=word, call=call):
                    reg = FakeReg({"JARVIS": "eski"}, fail=call)
                    code, lines = self.go([word], reg)
                    self.assertEqual((code, lines[-1]), (3, "kayıt hatası: PermissionError 5"))
                    self.assertNotIn("gizli", "\n".join(lines))
                    self.assertEqual(len(lines), 2 if call == "SetValueEx" else 1)  # the old data line, then the error

    def test_a_non_oserror_from_the_registry_still_does_not_raise(self):
        reg = FakeReg()
        reg.QueryValueEx = mock.Mock(side_effect=TypeError("x"))
        self.assertEqual(self.go(["status"], reg), (3, ["kayıt hatası: TypeError None"]))


class RaceTests(Base):
    def test_concurrent_writer_after_our_write_is_detected_exit_3(self):
        reg = FakeReg()
        real_set = reg.SetValueEx

        def racing_set(key, name, reserved, kind, data):
            real_set(key, name, reserved, kind, data)
            reg.values[name] = "başka bir yazar"
        reg.SetValueEx = racing_set
        code, lines = self.go(["add"], reg)
        self.assertEqual((code, lines), (3, ["kayıt doğrulanamadı: değer başka biri tarafından değişti"]))

    def test_concurrent_remove_between_query_and_delete_is_kayit_yok(self):
        reg = FakeReg({"JARVIS": self.data})
        real_delete = reg.DeleteValue

        def racing_delete(key, name):
            reg.values.pop(name, None)  # the other remover won
            return real_delete(key, name)
        reg.DeleteValue = racing_delete
        self.assertEqual(self.go(["remove"], reg), (0, ["kayıt yok"]))


class StaticTests(unittest.TestCase):
    def test_no_process_shell_machine_hive_or_network_in_the_source(self):
        for word in ("subprocess", "os.system", "schtasks", "HKEY_LOCAL_MACHINE", "ShellExecute", "startfile",
                     "socket", "urllib", "http", "requests", "powershell", "Startup", "RunOnce", "jarvis.db",
                     "def heartbeat", "project_folders"):
            with self.subTest(word=word):
                self.assertNotIn(word.lower(), SRC.lower())

    def test_imports_are_exactly_the_stdlib_lines(self):
        used = set()
        for node in ast.walk(ast.parse(SRC)):
            if isinstance(node, ast.Import):
                used |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                used.add(node.module)
        self.assertEqual(used, {"__future__", "sys", "dataclasses", "pathlib", "winreg", "jarvis.app_home"})
        top = [n for n in ast.parse(SRC).body if isinstance(n, ast.Import) and any(a.name == "winreg" for a in n.names)]
        self.assertEqual(top, [])

    def test_nothing_else_in_the_app_imports_autostart(self):
        exempt = {JARVIS / "face" / name for name in ("pair_form.py", "wire.py", "board_view.py")}  # CK07
        for path in JARVIS.rglob("*.py"):
            if path == PATH or path in exempt:
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [a.name for a in node.names]
                with self.subTest(file=str(path.relative_to(JARVIS))):
                    self.assertFalse(any("autostart" in n for n in names))


if __name__ == "__main__":
    unittest.main()
