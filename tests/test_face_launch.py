"""SVCLAUNCH1: python -m jarvis.face.launch starts the service if needed, waits for loopback, then the window.

Fakes only: the runner, the probe, the clock and the sleep are injected; no real process, socket or
file write happens; the real talk/ folder and data/jarvis.db are never opened.
"""
from __future__ import annotations

import ast
import contextlib
import inspect
import io
import os
import runpy
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from jarvis.face import launch  # noqa: E402
from jarvis import run_registry  # noqa: E402
from jarvis.trusted_exec import NO_CONSOLE_WINDOW  # noqa: E402
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each, narrow_stdout  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
WINDOW = [sys.executable, "-m", "jarvis.face.shell"]

_SEEN: list[str] = []
_RECORD = [False]


def _audit(event: str, args: tuple) -> None:
    if not _RECORD[0]:
        return
    if event == "open":
        path, mode = str(args[0]), str(args[1] or "")
        if "jarvis.db" in path or any(c in mode for c in "wax+") \
                or path.startswith(str(REPO / "talk")) or path.startswith(str(REPO / "data")):
            _SEEN.append(f"open {path!r} {mode!r}")
    elif event.split(".")[0] in ("socket", "subprocess", "winreg") or event in _WRITES:
        _SEEN.append(event)


_WRITES = {"os.mkdir", "os.remove", "os.rename", "os.replace", "os.rmdir", "os.symlink", "os.link", "os.truncate",
           "os.chmod", "os.system", "os.startfile", "os.kill", "os.putenv", "os.posix_spawn", "os.spawn"}


sys.addaudithook(_audit)


@contextlib.contextmanager
def watched(case):
    _SEEN.clear()
    _RECORD[0] = True
    try:
        yield
    finally:
        _RECORD[0] = False
    case.assertEqual(_SEEN, [])


class FakeProc:
    """poll() walks codes (the last one repeats); an exception in codes is raised by poll()."""

    def __init__(self, code=None, codes=None):
        self.codes, self.stopped = list(codes or [code]), []

    def poll(self):
        code = self.codes.pop(0) if len(self.codes) > 1 else self.codes[0]
        if isinstance(code, Exception):
            raise code
        return code

    def kill(self):
        self.stopped.append("kill")

    def terminate(self):
        self.stopped.append("terminate")


class Rig:
    """Fake runner, probe, clock and sleep; the clock only moves when sleep is called."""

    def __init__(self, answers, proc=None, fail_on=()):
        self.answers, self.proc, self.fail_on = list(answers), proc or FakeProc(), fail_on
        self.started, self.probed, self.slept, self.now = [], [], [], 0.0

    def runner(self, argv):
        self.started.append(list(argv))
        if argv[2] in self.fail_on:
            raise OSError("spawn refused")
        return self.proc

    def check(self, port):
        self.probed.append(port)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        patcher = mock.patch.object(launch, "ROOT", self.root)  # never the repo root, so never the real talk/
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = [sys.executable, "-m", "jarvis.face.watch", "--root", str(self.root)]
        self.run_regs = []

        def _register(root, kind, **_kw):
            self.run_regs.append((root, kind))
            return run_registry.Ok()
        run_patch = mock.patch.object(run_registry, "register", side_effect=_register)
        self.run_reg = run_patch.start()
        self.addCleanup(run_patch.stop)

    def config(self, raw: bytes) -> None:
        state = self.root / "talk" / "state"
        state.mkdir(parents=True)
        (state / "service.json").write_bytes(raw)

    def lock(self, raw: bytes, name="local_service.lock") -> Path:
        path = self.root / "talk" / "state" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return path

    def go(self, rig, argv=None, lock=None):
        out = io.StringIO()
        files = sorted(self.root.rglob("*"))
        with contextlib.redirect_stdout(out), watched(self):
            code = launch.main([] if argv is None else argv, runner=rig.runner, clock=rig.clock,
                               check=rig.check, sleep=rig.sleep, lock=lock)
        self.assertEqual(sorted(self.root.rglob("*")), files)  # the launcher writes no file, no lock, no state
        return code, out.getvalue()


class LaunchTests(Base):
    def test_service_up_starts_only_the_window(self):
        rig = Rig([True])
        self.assertEqual(self.go(rig), (0, ""))
        self.assertEqual(rig.started, [WINDOW])
        self.assertEqual((rig.probed, rig.slept), ([48117], []))

    def test_launch_port_up_without_record_prints_unrecorded_line_and_starts_nothing(self):
        # SVCCTL4 18 Dec: the port answers, the lock names pid 4242, no service_host record has it
        lock = self.lock(b'{"pid": 4242, "boot": "x"}')
        rig = Rig([True])
        self.assertEqual(self.go(rig, lock=lock), (0, "kayıtsız servis portu tutuyor (pid 4242)\n"))
        self.assertEqual(rig.started, [WINDOW])  # no second service start; nothing is ended
        self.assertEqual((rig.probed, rig.slept), ([48117], []))

    def test_lock_file_is_a_required_parameter(self):
        # DECISION B: this module cannot name the lock file, so each reader is handed it and none has a default
        for func, args in ((launch.lock_pid, ()), (launch.unrecorded_line, ()), (launch._holder, (self.root,))):
            with self.subTest(func=func.__name__):
                param = inspect.signature(func).parameters["lock"]
                self.assertIs(param.default, inspect.Parameter.empty)
                with self.assertRaises(TypeError):
                    func(*args)
        lock = self.lock(b'{"pid": 4242}', "any.name")  # the file handed in is read, not one found under root
        line = "kayıtsız servis portu tutuyor (pid 4242)"
        self.assertEqual((launch.lock_pid(lock), launch.unrecorded_line(lock), launch._holder(self.root, lock)),
                         (4242, line, line))
        self.lock(b'{"pid": 4242}')
        self.assertEqual(self.go(Rig([True])), (0, ""))  # no lock handed in: no guess, no line

    def test_holder_is_silent_without_a_pid_or_registry_or_when_recorded(self):
        lock = self.lock(b'{"pid": 4242}')
        rec = mock.Mock(kind="service_host", pid=4242)
        for recs, said in ((run_registry.Records((rec,)), None), (run_registry.Refused("x"), None),
                           (run_registry.Records((mock.Mock(kind="watch", pid=4242),)), 4242),
                           (run_registry.Records((mock.Mock(kind="service_host", pid=7),)), 4242)):
            with self.subTest(recs=recs), mock.patch.object(run_registry, "read_all", return_value=recs):
                self.assertEqual(launch._holder(self.root, lock),
                                 said and "kayıtsız servis portu tutuyor (pid 4242)")
        self.assertIsNone(launch._holder(self.root, self.lock(b"{}")))

    def test_lock_text_is_strict_and_capped(self):
        ok = b'{"pid": 4242}'
        for raw, pid in ((ok, 4242), (ok.ljust(launch.LOCK_CAP), 4242), (ok.ljust(launch.LOCK_CAP + 1), None),
                         (b"", None), (b" " + ok, None), (b'{"boot": "x", "pid": 4242}', None),
                         (b'{"pid": 0}', None), (b'{"pid": -1}', None), (b'{"pid": 1234567890}', 1234567890),
                         (b'{"pid": 12345678901}', None), (ok + b"\xff", None), (ok + "ş".encode(), None),
                         ('{"pid": ٤}'.encode(), None), (b"\xef\xbb\xbf" + ok, None)):
            with self.subTest(raw=raw[:40], size=len(raw)):
                self.assertEqual(launch.lock_pid(self.lock(raw)), pid)
        lock = self.lock(ok)
        self.assertEqual(launch.lock_pid(str(lock)), 4242)
        for bad in (None, 7, "", "a\x00b", lock.parent, lock.parent / "absent"):
            with self.subTest(bad=bad):
                self.assertIsNone(launch.lock_pid(bad))

    def test_lock_that_grows_or_is_big_is_not_parsed(self):
        big = b'{"pid": 4242}'.ljust(launch.LOCK_CAP + 1)
        lock = self.lock(big)
        with mock.patch.object(Path, "read_bytes") as read:  # over the cap by stat: not read at all
            self.assertIsNone(launch.lock_pid(lock))
        read.assert_not_called()
        lock = self.lock(b'{"pid": 4242}')
        with mock.patch.object(Path, "read_bytes", return_value=big):  # grew between stat and read
            self.assertIsNone(launch.lock_pid(lock))

    def test_service_down_then_ready_starts_service_waits_then_window(self):
        self.config(b'{"net": {"port": 49001}}')
        rig = Rig([False, False, False, True])
        self.assertEqual(self.go(rig, ["--root", str(self.root)]), (0, ""))
        self.assertEqual(rig.started, [self.service, WINDOW])
        self.assertEqual(set(rig.probed), {49001})
        self.assertEqual(rig.slept, [launch.POLL] * 2)  # first probe decides "down", two more fail, the fourth answers
        self.assertEqual(rig.proc.stopped, [])

    def test_timeout_prints_one_line_exits_2_and_never_starts_the_window_or_kills(self):
        rig = Rig([False])
        self.assertEqual(self.go(rig), (2, "servis başlamadı: timeout\n"))
        self.assertEqual(rig.started, [self.service])
        self.assertEqual(rig.proc.stopped, [])
        self.assertTrue(rig.slept and all(s == launch.POLL > 0 for s in rig.slept))  # polls with sleep, no spin
        self.assertEqual(len(rig.slept), round(launch.READY_TIMEOUT / launch.POLL))

    def test_service_spawn_error(self):
        rig = Rig([False], fail_on=("jarvis.face.watch",))
        self.assertEqual(self.go(rig), (2, "servis başlamadı: spawn\n"))
        self.assertEqual(rig.started, [self.service])

    def test_service_exits_and_nothing_answers_reports_exited_at_the_deadline(self):
        rig = Rig([False], proc=FakeProc(code=2))  # a real start failure: still waits, since rc 2 is also a lost lock
        self.assertEqual(self.go(rig), (2, "servis başlamadı: exited\n"))
        self.assertEqual(rig.started, [self.service])
        self.assertEqual(rig.proc.stopped, [])
        self.assertEqual(len(rig.slept), round(launch.READY_TIMEOUT / launch.POLL))

    def test_race_child_exits_2_on_the_lock_while_the_other_service_answers_later_opens_one_window(self):
        rig = Rig([False, False, False, True], proc=FakeProc(code=2))  # start_failure: lock already_running
        self.assertEqual(self.go(rig), (0, ""))
        self.assertEqual(rig.started, [self.service, WINDOW])
        self.assertEqual((rig.slept, rig.proc.stopped), ([launch.POLL] * 2, []))

    def test_child_exiting_mid_wait_or_with_0_still_ends_in_the_window(self):
        for codes in ([None, None, 2], [None, 0], [0], [1]):
            rig = Rig([False] * 6 + [True], proc=FakeProc(codes=codes))
            with self.subTest(codes=codes):
                self.assertEqual(self.go(rig), (0, ""))
                self.assertEqual(rig.started, [self.service, WINDOW])
                self.assertEqual(rig.proc.stopped, [])

    def test_an_answer_on_the_last_probe_before_the_deadline_still_wins(self):
        polls = round(launch.READY_TIMEOUT / launch.POLL)
        for extra, expected in ((0, (0, "")), (1, (2, "servis başlamadı: exited\n"))):
            rig = Rig([False] * (polls + 1 + extra) + [True], proc=FakeProc(code=2))
            with self.subTest(extra=extra):
                self.assertEqual(self.go(rig), expected)
                self.assertEqual(len(rig.slept), polls)

    def test_a_poll_that_raises_counts_as_running(self):
        for answers, expected in (([False, False, True], (0, "")), ([False], (2, "servis başlamadı: timeout\n"))):
            rig = Rig(answers, proc=FakeProc(code=OSError("poll")))
            with self.subTest(answers=answers):
                self.assertEqual(self.go(rig), expected)
                self.assertEqual(rig.proc.stopped, [])

    def test_window_spawn_error(self):
        rig = Rig([True], fail_on=("jarvis.face.shell",))
        self.assertEqual(self.go(rig), (2, "servis başlamadı: window\n"))

    def test_config_refused_starts_nothing(self):
        self.config(b"{not json")
        rig = Rig([False])
        self.assertEqual(self.go(rig), (2, "servis başlamadı: config\n"))
        self.assertEqual((rig.started, rig.probed), ([], []))

    def test_two_launches_while_up_start_two_windows_and_no_service(self):
        rig = Rig([True])
        self.assertEqual(self.go(rig), (0, ""))
        self.assertEqual(self.go(rig), (0, ""))  # no launcher lock: the shell's own window lock decides
        self.assertEqual(rig.started, [WINDOW, WINDOW])

    def test_launch_racing_a_service_coming_up_starts_one_more_service_and_waits(self):
        rig = Rig([False, True], proc=FakeProc(code=None))  # the other launch's service answers first
        self.assertEqual(self.go(rig), (0, ""))
        self.assertEqual(rig.started, [self.service, WINDOW])  # the extra service refuses on its own lock
        self.assertEqual(rig.proc.stopped, [])

    def test_hostile_argv_is_refused_before_anything_starts(self):
        def check(value):
            rig = Rig([True])
            code, out = self.go(rig, value)
            self.assertEqual(code, 2)
            self.assertIn(out, ("servis başlamadı: argv\n", "servis başlamadı: root\n"))
            self.assertEqual(rig.started, [])

        each(self, [["--root", t] for t in (*HOSTILE_TEXT, *HOSTILE_PATH_PARTS) if type(t) is str]
             + [["--root"], ["--sample"], ["--root", str(self.root), "x"], "--root", 7, [None], [b"--root"],
                ["--root", str(REPO)]], check)

    def test_a_root_that_cannot_be_resolved_is_refused(self):
        for error in (OSError("bad path"), ValueError("bad path"), RuntimeError("loop")):
            rig = Rig([True])
            with self.subTest(error=repr(error)), mock.patch.object(launch, "Path", side_effect=error):
                self.assertEqual(self.go(rig, ["--root", "x"]), (2, "servis başlamadı: argv\n"))
                self.assertEqual(rig.started, [])

    def test_never_raises_on_a_broken_fake(self):
        def boom(*_):
            raise RuntimeError("x")

        for kwargs in ({"check": boom}, {"clock": boom}, {"runner": lambda argv: None}, {"sleep": boom}):
            rig = Rig([False])
            args = {"runner": rig.runner, "clock": rig.clock, "check": rig.check, "sleep": rig.sleep, **kwargs}
            with self.subTest(kwargs=sorted(kwargs)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(launch.main([], **args), 2)

    def test_narrow_console_still_gets_a_line_and_exit_2(self):
        rig = Rig([False])
        with narrow_stdout() as stream, watched(self):
            code = launch.main([], runner=rig.runner, clock=rig.clock, check=rig.check, sleep=rig.sleep)
        stream.flush()
        self.assertEqual(code, 2)
        self.assertEqual(stream.buffer.getvalue(), b"servis ba?lamad?: timeout\r\n" if os.linesep == "\r\n"
                         else b"servis ba?lamad?: timeout\n")


class RegistryTests(Base):
    def test_registers_once_as_launch(self):
        self.assertEqual(self.go(Rig([True])), (0, ""))
        self.assertEqual([k for _, k in self.run_regs], ["launch"])
        self.assertEqual(type(self.root)(self.run_regs[0][0]).resolve(), self.root.resolve())

    def test_failing_register_does_not_stop_main(self):
        self.run_reg.side_effect = lambda root, kind, **_kw: run_registry.Refused("io")
        code, out = self.go(Rig([True]))
        self.assertEqual((code, self.run_reg.call_count), (0, 1))
        self.assertIn("run_registry: io", out)


class DefaultsTests(unittest.TestCase):
    def test_default_runner_is_a_fixed_argv_without_shell(self):
        with mock.patch.object(launch.subprocess, "Popen") as popen:
            launch.run(WINDOW, has_console=lambda: True)
        popen.assert_called_once_with(WINDOW, shell=False, cwd=str(launch.ROOT),  # double-click cwd is jarvis/face
                                      creationflags=0)  # NOWINDOW1: a console parent is shared, no flag

    def _run_flags(self, platform, has_console):
        with mock.patch.object(launch.sys, "platform", platform), \
                mock.patch.object(launch.subprocess, "Popen") as popen:
            launch.run(WINDOW, has_console=has_console)
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args, (WINDOW,))
        self.assertEqual(set(popen.call_args.kwargs), {"shell", "cwd", "creationflags"})
        self.assertEqual(popen.call_args.kwargs["shell"], False)
        self.assertEqual(popen.call_args.kwargs["cwd"], str(launch.ROOT))
        return popen.call_args.kwargs["creationflags"]

    def test_launch_run_hides_child_console_without_parent_console(self):  # NOWINDOW1 W2
        self.assertEqual(launch.NO_CONSOLE_WINDOW, NO_CONSOLE_WINDOW)
        if sys.platform == "win32":
            self.assertEqual(NO_CONSOLE_WINDOW, 0x08000000)  # CREATE_NO_WINDOW, never a new console
        self.assertEqual(self._run_flags("win32", lambda: False), NO_CONSOLE_WINDOW)

    def test_launch_run_shares_console_when_parent_has_one(self):  # NOWINDOW1 W2
        self.assertEqual(self._run_flags("win32", lambda: True), 0)

    def test_launch_run_off_windows_never_asks_the_console_probe(self):  # NOWINDOW1 W2: non-win32 unchanged
        asked = []
        self.assertEqual(self._run_flags("linux", lambda: asked.append(1) or False), 0)
        self.assertEqual(asked, [])

    def test_default_console_probe_is_the_registry_one_and_a_failure_hides(self):  # NOWINDOW1 W2
        self.assertIs(inspect.signature(launch.run).parameters["has_console"].default,
                      run_registry.has_console_window)
        for error in (OSError, AttributeError, ValueError):
            with self.subTest(error=error), mock.patch("ctypes.WinDLL", side_effect=error, create=True):
                self.assertIs(run_registry.has_console_window(), False)  # never raises
                self.assertEqual(self._run_flags("win32", run_registry.has_console_window), NO_CONSOLE_WINDOW)
        self.assertIn(run_registry.has_console_window(), (True, False))  # the real probe never raises either

    def test_double_click_script_run_puts_the_repo_root_first_on_sys_path(self):
        out = io.StringIO()
        path = [p for p in sys.path if Path(p or ".").resolve() != REPO]  # as Explorer: only the script's folder
        with mock.patch.object(sys, "path", path), mock.patch.object(sys, "argv", ["launch", "--sample"]), \
                contextlib.redirect_stdout(out), watched(self), self.assertRaises(SystemExit) as stop:
            runpy.run_path(str(REPO / "jarvis" / "face" / "launch.py"), run_name="__main__")  # __package__ empty
        self.assertEqual((stop.exception.code, out.getvalue()), (2, "servis başlamadı: argv\n"))  # never reads talk/
        self.assertEqual(path[0], str(REPO))

    def test_default_probe_connects_to_loopback_only_and_never_raises(self):
        conn = mock.Mock()
        with mock.patch.object(launch.socket, "create_connection", return_value=conn) as connect:
            self.assertTrue(launch.probe(48117))
        connect.assert_called_once_with(("127.0.0.1", 48117), timeout=launch.PROBE_TIMEOUT)
        conn.close.assert_called_once_with()
        conn.close.side_effect = OSError
        with mock.patch.object(launch.socket, "create_connection", return_value=conn):
            self.assertTrue(launch.probe(48117))
        for error in (OSError, ConnectionRefusedError, TimeoutError, ValueError):
            with mock.patch.object(launch.socket, "create_connection", side_effect=error):
                self.assertFalse(launch.probe(48117))

    def test_module_entry_exits_with_the_code_of_main(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["launch", "--sample"]), contextlib.redirect_stdout(out), watched(self), \
                warnings.catch_warnings(), self.assertRaises(SystemExit) as stop:
            warnings.simplefilter("ignore", RuntimeWarning)  # runpy: the module is already imported by this test
            runpy.run_module("jarvis.face.launch", run_name="__main__")
        self.assertEqual((stop.exception.code, out.getvalue()), (2, "servis başlamadı: argv\n"))

    def test_no_autostart_kill_or_shell_in_the_source(self):
        # KORUMA NOWINDOW1 (Salih 14:53): a hidden child console is allowed; new console/detach stay forbidden
        source = (REPO / "jarvis" / "face" / "launch.py").read_text(encoding="utf-8")
        for word in ("winreg", "schtasks", "Startup\\", "RunOnce", "CurrentVersion", "shell=True", ".kill(",
                     ".terminate(", "QLockFile", "InstanceLock", " open(", ".open(", "write_", "CREATE_NEW_CONSOLE",
                     "DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "jarvis.face.port"):
            self.assertNotIn(word, source)
        tree = ast.parse(source)
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        self.assertEqual([kw for call in calls for kw in call.keywords if kw.arg is None], [])  # no **kwargs
        flags = [kw.value for call in calls for kw in call.keywords if kw.arg == "creationflags"]
        self.assertEqual(len(flags), 1)
        self.assertEqual(source.count("creationflags"), len(flags))  # spelled nowhere else
        values = [flags[0].body, flags[0].orelse] if isinstance(flags[0], ast.IfExp) else flags
        self.assertEqual({ast.unparse(v) for v in values} - {"NO_CONSOLE_WINDOW", "0"}, set())
        defined = [ast.unparse(node.value) for node in ast.walk(tree) if isinstance(node, ast.Assign)
                   and any(ast.unparse(t) == "NO_CONSOLE_WINDOW" for t in node.targets)]
        self.assertEqual(defined, ["getattr(subprocess, 'CREATE_NO_WINDOW', 0)"])
        self.assertEqual(launch.NO_CONSOLE_WINDOW, NO_CONSOLE_WINDOW)


class RollbackTests(Base):
    def test_both_manual_mains_parse_their_arguments_unchanged(self):
        rig = Rig([False, True])
        self.assertEqual(self.go(rig), (0, ""))
        service_argv, window_argv = rig.started
        self.assertEqual(window_argv, WINDOW)  # the window gets no extra argument
        self.config(b"{not json")  # service_host refuses before it starts anything
        from jarvis.face import service_host, shell
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(service_host.main(service_argv[3:]), 2)  # the launcher's argv, parsed by the real main
        self.assertEqual(out.getvalue(), "start_failure: config\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(shell.main(["--shots", ""]), 2)
        self.assertEqual(err.getvalue(), "--shots: refused path\n")
        # deleting launch.py leaves both manual starts untouched: service_host never names it, shell imports it only
        # directly inside a try/except ImportError (LOCALOFF1, orchestrator decision a)
        self.assertNotIn("launch", Path(service_host.__file__).read_text(encoding="utf-8").replace("relaunch", ""))
        import ast
        tree = ast.parse(Path(shell.__file__).read_text(encoding="utf-8"))
        guarded = {id(n) for t in ast.walk(tree) if isinstance(t, ast.Try)
                   and [getattr(h.type, "id", None) for h in t.handlers] == ["ImportError"] for n in t.body}
        launches = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                    and "launch" in ast.unparse(n).replace("relaunch", "")]
        self.assertEqual([id(n) in guarded for n in launches], [True])

    def test_supervise_true_starts_the_watcher_false_starts_service_host_directly(self):  # SVCWATCH1 rollback
        direct = [sys.executable, "-m", "jarvis.face.service_host", "--root", str(self.root)]
        for supervise, service in ((True, self.service), (False, direct)):
            with self.subTest(supervise=supervise), mock.patch.object(launch, "SUPERVISE", supervise):
                rig = Rig([False, True])
                self.assertEqual(self.go(rig, ["--root", str(self.root)]), (0, ""))
                self.assertEqual(rig.started, [service, WINDOW])
                self.assertEqual(rig.proc.stopped, [])
        self.assertIs(launch.SUPERVISE, True)


if __name__ == "__main__":
    unittest.main()
