"""WINCLOSE2: Kapat ends the window too - the shell writes its identity record; jarvis_ctl stops it first.

Fakes only: the jarvis_ctl World from test_jarvis_ctl (no real process opened, ended or spawned), temp roots,
an injected clock; shell.main runs until build (which raises) with run_registry.register patched.
"""
import contextlib
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QLockFile  # noqa: E402

import jarvis.run_registry as R  # noqa: E402
from jarvis.face import local_service, shell, view  # noqa: E402
from tests import test_jarvis_ctl as T  # noqa: E402
from tests.test_jarvis_ctl import C, World, fresh, rec  # noqa: E402

setUpModule, tearDownModule = T.setUpModule, T.tearDownModule


def four(rt):
    rec(rt, "launch", 103, 3003)
    rec(rt, "watch", 102, 2002)
    rec(rt, "service_host", 101, 1001)
    rec(rt, "shell", 104, 4004)


def cmd(name, rt, w):
    return C.run([name, "--root", str(rt)], w.deps(), self_pid=T.SELF, parent_pid=T.PARENT)


class CtlTests(unittest.TestCase):
    def test_registry_accepts_shell_kind(self):
        self.assertIn("shell", R.KINDS)
        self.assertEqual(C.ORDER, ("shell", "service_host", "watch", "launch"))
        rt = fresh()
        got = R.register(rt, "shell", pid=104, create_time=4004)
        self.assertIs(type(got), R.Ok)
        self.assertEqual(Path(got.path).name, "shell.json")
        refused = R.register(rt, "window", pid=104, create_time=4004)
        self.assertIs(type(refused), R.Refused)
        self.assertEqual(refused.reason, "kind")

    def test_stop_ends_shell_first_then_service(self):
        rt = fresh()
        four(rt)
        w = World({101: 1001, 102: 2002, 103: 3003, 104: 4004})
        self.assertEqual(cmd("stop", rt, w), 0)
        self.assertEqual(w.terminated(), [104, 101, 102, 103])
        self.assertEqual(w.lines, ["durduruldu shell 104", "durduruldu service_host 101",
                                   "durduruldu watch 102", "durduruldu launch 103"])
        self.assertEqual(w.opened, [(C.ACCESS, p) for p in (104, 101, 102, 103)])
        self.assertTrue(all(h.closed and h.timed for h in w.handles))
        self.assertEqual((len(w.handles), w.errors), (4, []))

    def test_stop_shell_access_denied_refuses_all(self):
        rt = fresh()
        four(rt)
        w = World({101: 1001, 102: 2002, 103: 3003, 104: 4004}, denied={104})
        self.assertEqual(cmd("stop", rt, w), 3)
        self.assertTrue(any(line.startswith("belirsiz shell 104") for line in w.lines), w.lines)
        self.assertEqual((w.terminated(), w.errors), ([], []))

    def test_stop_shell_stale_is_skipped(self):
        rt = fresh()
        four(rt)
        w = World({101: 1001, 102: 2002, 103: 3003})  # 104 gone: OpenProcess says ERROR_INVALID_PARAMETER
        self.assertEqual(cmd("stop", rt, w), 0)
        self.assertEqual(w.lines, ["bayat shell 104", "durduruldu service_host 101",
                                   "durduruldu watch 102", "durduruldu launch 103"])
        self.assertEqual((w.terminated(), w.errors), ([101, 102, 103], []))
        w = World({101: 1001, 102: 2002, 103: 3003, 104: 9999})  # the pid is another process now
        four(rt)
        self.assertEqual(cmd("stop", rt, w), 0)
        self.assertEqual((w.lines[0], w.terminated()), ("bayat shell 104", [101, 102, 103]))

    def test_restart_closes_and_reopens_window(self):
        rt = fresh()
        rec(rt, "shell", 104, 4004)
        rec(rt, "service_host", 101, 1001)
        w = World({101: 1001, 104: 4004})

        def up():
            if 201 not in w.procs:
                w.procs[201] = [2001, True]
                rec(rt, "service_host", 201, 2001)
        w.on_spawn = up
        self.assertEqual(cmd("restart", rt, w), 0)
        self.assertEqual(w.events, [("terminate", 104), ("terminate", 101), ("spawn",)])
        self.assertEqual(len(w.spawns), 1)
        self.assertIn("jarvis.face.launch", w.spawns[0][0])
        self.assertEqual(w.errors, [])


class Stop(Exception):
    pass


class ShellTests(unittest.TestCase):
    """shell.main until build; the window lock and the service are fakes in a temp dir."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.lock_path = self.tmp / "face-sample.lock"
        store = mock.Mock()
        store.load.return_value = shell.connect.keystore.Refusal("no key")
        store.load_address.return_value = None
        self.register = mock.Mock(return_value=R.Ok(""))
        for patcher in (mock.patch.object(shell, "SAMPLE_LOCK", self.lock_path),
                        mock.patch.object(shell, "ROOT", self.tmp),
                        mock.patch.object(shell, "SERVICE_OFF_SCREEN", False),
                        mock.patch.object(shell.connect.keystore, "default", return_value=store),
                        mock.patch.object(R, "register", self.register)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, argv, service="unavailable", reached=True):
        err = io.StringIO()
        with mock.patch.object(local_service.LocalService, "default", return_value=view.port.Refusal(service)), \
                mock.patch.object(shell, "build", side_effect=Stop) as build, contextlib.redirect_stderr(err):
            if reached:
                with self.assertRaises(Stop):
                    shell.main(argv)
                code = None
            else:
                code = shell.main(argv)
        return code, build, err.getvalue()

    def test_shell_registers_only_for_a_shown_window(self):
        with self.subTest("lock held by another window"):
            held = QLockFile(str(self.lock_path))
            self.assertTrue(held.tryLock(0))
            try:
                code, build, err = self.main([], reached=False)
            finally:
                held.unlock()
            self.assertEqual((code, build.call_count), (3, 0))
            self.assertIn(shell.BUSY, err)
            self.register.assert_not_called()
        with self.subTest("service busy"):
            code, build, err = self.main([], service="busy", reached=False)
            self.assertEqual((code, build.call_count), (3, 0))
            self.register.assert_not_called()
        with self.subTest("--check"):
            self.main(["--check"])
            self.register.assert_not_called()
        with self.subTest("--shots"):
            self.main(["--shots", str(self.tmp / "shots")])
            self.assertEqual(self.main(["--shots", ""], reached=False)[0], 2)
            self.register.assert_not_called()
        with self.subTest("lock taken"):
            self.main([])
            self.register.assert_called_once_with(self.tmp, "shell")

    def test_shell_already_running_shows_it_and_registers_nothing(self):
        running = shell.instance_lock(self.tmp)                 # WINTRAY2: the first shell's one-shell lock
        self.assertIsNotNone(running)
        self.addCleanup(running.unlock)
        now = [0.0]
        for answered, want in ((True, 0), (False, 3)):
            def sleep(s, answered=answered):
                now[0] += s
                if answered:
                    self.assertTrue(shell.take_note(self.tmp))  # as the running shell's timer does
            clock = mock.Mock(wraps=time, monotonic=lambda: now[0], sleep=sleep)
            with self.subTest(answered=answered), mock.patch.object(shell, "_REAL_APP", object), \
                    mock.patch.object(shell, "time", clock):
                code, build, err = self.main([], reached=False)
                self.assertEqual((code, build.call_count), (want, 0))
                self.assertEqual(shell.BUSY in err, not answered)
                self.register.assert_not_called()
                self.assertFalse(shell.note_file(self.tmp).exists())

    def test_shell_register_refused_still_opens(self):
        self.register.return_value = R.Refused("io", None)
        code, build, err = self.main([])
        self.register.assert_called_once_with(self.tmp, "shell")
        build.assert_called_once()                       # the window path continues past the refusal
        lines = [line for line in err.splitlines() if line.startswith("run_registry:")]
        self.assertEqual(lines, ["run_registry: io"])
