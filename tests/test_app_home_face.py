"""E7HOME3: the Face start paths run from a stored copy, with the main checkout its marker names as home.

* Code folder and home are two folders only for a marked copy; every other root stays refused.
* State, locks and the logon start belong to the home; nothing is written into a copy.
* Everything here is in process on temp folders: no process, registry, port, network or real talk/.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtGui import QGuiApplication  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

from jarvis import app_home, job_sources, run_registry  # noqa: E402
from jarvis.face import autostart, board, launch, local_service, service_config, service_host, shell, watch  # noqa: E402
from tests import test_face_autostart, test_face_board, test_face_launch, test_face_service_host, test_face_watch  # noqa: E402

BROKEN = ("", "{", '{"schema": 1}', '{"schema": 2, "home": "C:\\\\x"}')


class Base(unittest.TestCase):
    """base/depot/Main Checkout is the checkout, base/copies/c1 and c2 are stored copies marked with it."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="e7home3 ")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.base = Path(os.path.realpath(tmp))
        self.main = self.base / "depot" / "Main Checkout"
        self.main.mkdir(parents=True)
        self.copy, self.next, self.other = (self.base / "copies" / name for name in ("c1", "c2", "other"))
        for folder in (self.copy, self.next, self.other):
            folder.mkdir(parents=True)
        for folder in (self.copy, self.next):
            self.assertIs(type(app_home.write(folder, home=self.main)), app_home.Ok)
        self.registered = []

        def register(root, kind, **_kw):
            self.registered.append((root, kind))
            return run_registry.Ok()
        self.patch(run_registry, "register", register)
        self.code(self.copy)

    def patch(self, owner, name, value):
        patcher = mock.patch.object(owner, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def code(self, folder):
        """The program now runs from this folder."""
        for owner, name in ((launch, "ROOT"), (autostart, "ROOT"), (shell, "ROOT"), (service_host, "CODE")):
            self.patch(owner, name, folder)
        self.patch(autostart, "WATCH", folder / "jarvis" / "face" / "watch.py")

    def mark(self, text):
        (self.copy / app_home.MARKER).write_text(text, encoding="utf-8")

    def files(self, folder):
        return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))

    def host(self, *argv, quit=None, **extra):
        """service_host.main on fake parts but the real instance lock: (exit code, printed lines)."""
        extra.setdefault("attention_runs", lambda: ((), ()))  # known and empty: else the alert thread prints a line at any time
        parts, _ = test_face_service_host.fakes([], lock=local_service.InstanceLock.take, **extra)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = service_host.main(list(argv), parts=parts, quit=quit or NS(wait=lambda _s: True))
        return code, out.getvalue().splitlines()

    def launched(self, *argv, answers=(False, True)):
        rig, out = test_face_launch.Rig(answers), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = launch.main(list(argv), runner=rig.runner, clock=rig.clock, check=rig.check, sleep=rig.sleep)
        return code, rig.started, out.getvalue()

    def watched(self, *argv):
        rig, out = test_face_watch.Rig([test_face_watch.Proc(0)]), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = watch.main(list(argv), runner=rig.runner, clock=rig.clock, sleep=rig.sleep)
        return code, rig.started, out.getvalue()

    def window_face(self):
        """The stand-in face of a sample window whose start ended at setDoorReader."""
        class Stop(Exception):
            pass
        face = mock.Mock()
        face.setDoorReader.side_effect = Stop
        self.shell_main(Stop, return_value=(mock.Mock(), face))
        return face

    def shell_main(self, stop=None, **built):
        """shell.main in sample mode up to build, or up to stop: (exit code or None, build's ring store, stderr)."""
        class Stop(Exception):
            pass
        stop, built = stop or Stop, built or {"side_effect": Stop}
        store = mock.Mock()
        store.load.return_value = shell.connect.keystore.Refusal("no key")
        store.load_address.return_value = None
        err, code = io.StringIO(), None
        with mock.patch.object(shell, "SAMPLE_LOCK", shell.ROOT / "talk" / "state" / "window.lock"), \
                mock.patch.object(shell, "SERVICE_OFF_SCREEN", False), \
                mock.patch.object(shell.connect.keystore, "default", return_value=store), \
                mock.patch.object(shell, "_REAL_APP", type("NoApp", (), {})), \
                mock.patch.object(shell, "FileStore", side_effect=lambda path: path), \
                mock.patch.object(shell, "build", **built) as build, contextlib.redirect_stderr(err):
            try:
                code = shell.main(["--sample"])
            except stop:
                pass
        return code, build.call_args.args[3] if build.called else None, err.getvalue()


class RootTests(Base):
    def test_neg_root_that_is_neither_code_nor_marked_home_is_refused(self):
        for given in (self.copy, self.next, self.other, self.base, self.main / "jarvis", self.base / "missing"):
            with self.subTest(given.name):
                self.assertEqual(launch.parse_root(["--root", str(given)]), launch.Refused("root"))
                self.assertEqual(self.launched("--root", str(given))[:2], (2, []))
                self.assertEqual(self.watched("--root", str(given))[:2], (2, []))
                self.assertEqual(self.host("--root", str(given)), (2, ["start_failure: root"]))
                self.assertEqual(autostart.command(sys.executable, given), autostart.Refused("root"))
        self.assertEqual(self.files(self.main), [])

    def test_neg_broken_marker_refuses_every_start(self):
        for text in (*BROKEN, json.dumps({"schema": 1, "home": str(self.base / "missing")})):
            self.mark(text)
            for argv in ((), ("--root", str(self.main)), ("--root", str(self.copy))):
                with self.subTest(text=text, argv=argv[1:]):
                    self.assertEqual(launch.parse_root(list(argv)), launch.Refused("root"))
                    self.assertEqual(self.launched(*argv)[:2], (2, []))
                    self.assertEqual(self.watched(*argv)[:2], (2, []))
                    self.assertEqual(self.host(*argv), (2, ["start_failure: root"]))
            with self.subTest(text=text):
                self.assertEqual(autostart.command(sys.executable), autostart.Refused("root"))
                self.assertEqual(autostart.command(sys.executable, self.main), autostart.Refused("root"))
                self.assertIsNone(board._pano_dir(self.copy))
                code, store, said = self.shell_main()
                self.assertEqual((code, store), (2, None))
                self.assertNotIn(str(self.base), said)
        self.assertEqual((self.files(self.copy), self.files(self.main)), ([app_home.MARKER], []))
        self.assertEqual(self.registered, [])

    def test_neg_bad_argv_is_refused_before_the_marker_is_read(self):
        with mock.patch.object(app_home, "find", side_effect=AssertionError("read")):
            for argv in (["--root"], ["--root", ""], ["--home", str(self.main)], ["--root", "a\x00b"]):
                self.assertEqual(launch.parse_root(argv), launch.Refused("argv"))

    def test_neg_unmarked_code_does_not_take_a_copy_as_root(self):
        self.code(self.main)
        self.assertEqual(self.host("--root", str(self.copy)), (2, ["start_failure: root"]))
        self.assertEqual(self.files(self.copy), [app_home.MARKER])

    def test_neg_root_that_cannot_be_checked_is_refused(self):
        self.code(self.other)
        self.assertEqual(self.host("--root", "a\x00b"), (2, ["start_failure: root"]))
        with mock.patch.object(Path, "lstat", side_effect=PermissionError(13, "x")):
            self.assertIsNone(service_host._data_root(str(self.main)))

    def test_copy_starts_the_service_and_the_window_with_home_as_root(self):
        for argv in ((), ("--root", str(self.main))):
            with self.subTest(argv=argv):
                code, started, _ = self.launched(*argv)
                self.assertEqual(code, 0)
                self.assertEqual(started, [[sys.executable, "-m", "jarvis.face.watch", "--root", str(self.main)],
                                           [sys.executable, "-m", "jarvis.face.shell"]])
                self.assertEqual(self.watched(*argv)[1],
                                 [[sys.executable, "-m", "jarvis.face.service_host", "--root", str(self.main)]])
                code, lines = self.host(*argv)
                self.assertEqual((code, lines[-1]), (0, "stopped"))
                self.assertIn("running", lines)

    def test_without_marker_start_is_as_today(self):
        self.code(self.main)
        for argv in ((), ("--root", str(self.main))):
            self.assertEqual(launch.parse_root(list(argv)), self.main)
            self.assertEqual(self.launched(*argv)[1][0][-2:], ["--root", str(self.main)])
            self.assertEqual(self.watched(*argv)[1][0][-2:], ["--root", str(self.main)])
            self.assertEqual(self.host(*argv)[0], 0)
        self.assertEqual(launch.parse_root(["--root", str(self.other)]), launch.Refused("root"))
        self.assertEqual(self.host("--root", str(self.other))[0], 0)       # the host itself always took any folder
        self.assertEqual(service_host._data_root(None), self.main)
        self.assertEqual(shell.data_root(), self.main)
        self.assertEqual(board._pano_dir(self.main), self.main / "build" / "pano")
        code, store, _ = self.shell_main()
        self.assertEqual((code, store), (None, self.main / "talk" / "state" / "ring.json"))
        self.assertTrue((self.main / "talk" / "state").is_dir())


class StateTests(Base):
    def test_neg_state_and_locks_never_land_in_a_copy(self):
        held = []

        def look(_seconds):
            held.extend(self.files(self.main))
            return True
        self.assertEqual(self.host(quit=NS(wait=look))[0], 0)
        self.assertIn(str(Path("talk/state/local_service.lock")), held)
        self.assertEqual(self.launched()[0], 0)
        self.assertEqual(self.watched()[0], 0)
        code, store, _ = self.shell_main()
        self.assertEqual((code, store), (None, self.main / "talk" / "state" / "ring.json"))
        self.assertEqual(self.files(self.copy), [app_home.MARKER])
        self.assertTrue(self.registered)
        self.assertEqual({root for root, _ in self.registered}, {self.main})

    def test_neg_the_work_start_never_writes_into_a_copy(self):
        """Başlat in a service that runs from a copy: queue, brief, reports, cards, quota, runs and sensors are the home's."""
        intake, seen, disks = test_face_service_host.IntakeLaunch(), {}, []

        def starts(*args, **more):
            seen["starts"] = service_host._work_starts(*args, spawn=intake, every=0.01, **more)
            return seen["starts"]

        def press(_seconds):
            made = seen["starts"]
            test_face_service_host.put_brief(self.main)
            self.assertIsNone(made.start(test_face_service_host.ITEM, "Tarif defteri"))
            self.assertTrue(test_face_service_host.until(lambda: made.waiting() or intake.calls))
            self.assertEqual(made._sense().free_disk_gb, 500.0)
            return True
        self.patch(service_host, "disk_usage", lambda path: disks.append(path) or NS(free=500e9))
        code, lines = self.host(starts=starts, cards=service_host._card_pieces, quit=NS(wait=press))
        self.assertEqual((code, lines[-1]), (0, "stopped"))
        state, made = self.main / "talk" / "state", seen["starts"]
        call = intake.calls[0]
        self.assertEqual((Path(call["--db"]), Path(call["--brief"])),
                         (self.main.joinpath(*job_sources.WORK_DB), state / "work_briefs" / f"{test_face_service_host.ITEM}.json"))
        self.assertEqual((made._folder, set(disks)), (state, {self.main}))
        for path in (*made._usage, *(value for value in call.values() if ":" in value)):
            self.assertTrue(Path(path).is_relative_to(self.main), path)
        self.assertTrue((state / "plan_cards.jsonl").is_file())
        self.assertEqual(self.files(self.copy), [app_home.MARKER])

    def test_neg_a_command_never_works_in_the_copy_or_its_home(self):
        def roots():
            return service_host._command_broker(self.main, self.main / "talk" / "state", lambda: 0.0, lambda: 0.0)._roots
        own = str(Path.home() / ".jarvis")
        self.assertEqual(roots(), [str(self.main), own, str(self.copy)])
        self.mark("{")
        self.assertEqual(roots(), [str(self.main), own, str(self.copy)])
        self.code(self.main)
        self.assertEqual(roots(), [str(self.main), own])                      # control: unmarked code is as before

    def test_neg_a_real_run_lies_apart_from_the_copy_and_its_home(self):
        self.patch(service_host.Path, "home", lambda: self.base / "user")
        good = {}
        for name in ("live_stage_root", "live_work_root", "live_delivery_root"):
            good[name] = str(self.base / name)
        for folder in (*good.values(), self.main / "in", self.copy / "in"):
            Path(folder).mkdir()

        def live(**more):
            return service_host._live_roots(service_config.ServiceConfig(**{**good, **more}))
        self.assertEqual(live(), tuple(good.values()))                        # control
        for inside in (str(self.main / "in"), str(self.copy / "in")):
            for name, word in (("live_stage_root", "stage_root"), ("live_work_root", "work_root_in_code"),
                               ("live_delivery_root", "delivery_root_in_code")):
                with self.subTest(inside=inside, name=name):
                    self.assertEqual(live(**{name: inside}), word)
        self.assertIsNone(service_host._live_roots(service_config.ServiceConfig()))
        self.mark("{")
        self.assertEqual(live(), "stage_root")

    def test_the_door_reader_of_a_copy_reads_the_service_file_of_the_home(self):
        with mock.patch.object(shell, "network_door") as door:
            self.window_face().setDoorReader.call_args.args[0]()
        self.assertEqual(door.call_args.args[1], self.main / "talk" / "state" / "service.json")

    def test_window_lock_is_the_one_of_the_home(self):
        with mock.patch.object(shell, "QLockFile", wraps=shell.QLockFile) as lock:
            self.shell_main()
        self.assertEqual({Path(call.args[0]).parent for call in lock.call_args_list}, {self.main / "talk" / "state"})

    def test_neg_copy_and_checkout_never_run_two_services(self):
        for first, second in ((self.copy, self.main), (self.main, self.copy), (self.copy, self.next)):
            with self.subTest(first=first.name, second=second.name):
                seen = []

                def while_running(_seconds, second=second, seen=seen):
                    self.code(second)
                    seen.append(self.host())                                  # the same lock file, so one owner
                    seen.append(self.launched(answers=(True,))[1])            # the port answers: only a window
                    return True
                self.code(first)
                code, lines = self.host(quit=NS(wait=while_running))
                self.assertEqual((code, lines[-1]), (0, "stopped"))
                self.assertEqual(seen, [(2, ["start: lock", "start_failure: lock already_running"]),
                                        [[sys.executable, "-m", "jarvis.face.shell"]]])
                self.assertEqual(self.host()[0], 0)                           # control: free again after the stop

    def test_neg_save_and_read_dialogs_protect_the_home_too(self):
        user = self.base / "user"
        for path in (self.main / "a.txt", self.main / "data" / "a.txt", self.copy / "a.txt"):
            self.assertEqual(shell._pick(str(path), self.copy, user), "protected")
        outside = self.base / "a.txt"
        self.assertEqual(shell._pick(str(outside), self.copy, user), outside)
        self.mark("{")
        self.assertEqual(shell._pick(str(outside), self.copy, user), "protected")

    def confirm(self):
        """Evet in the window, "restart": the argv ctl was started with (or None) and the window's properties."""
        started, props, slot = [], {}, []
        for folder in (self.main, self.copy):
            (folder / "scripts").mkdir(exist_ok=True)
            (folder / "scripts" / "jarvis_ctl.py").touch()
        win = NS(ctlConfirmed=NS(connect=slot.append), quietMic=lambda: True, setProperty=props.__setitem__)
        starter = NS(run=None, _start=lambda _run, argv: started.append(argv) or object(), _exited=lambda _p: False,
                     Refused=launch.Refused)
        shell.wire_ctl(NS(applicationPid=lambda: 7), win, starter, True)
        slot[0]("restart")
        return started, props

    def test_restart_from_a_copy_runs_ctl_of_the_home(self):
        started, props = self.confirm()
        self.assertEqual(started[0][1:], [str(self.main / "scripts" / "jarvis_ctl.py"), "restart",
                                          "--root", str(self.main), "--from-window", "7"])
        self.assertIs(props["quitNow"], True)

    def test_neg_restart_with_a_broken_marker_starts_nothing_and_says_so(self):
        self.mark("{")
        started, props = self.confirm()
        self.assertEqual((started, props.get("notice"), "quitNow" in props), ([], shell.CTL_FAIL, False))

    def test_board_of_a_copy_is_the_one_of_the_home(self):
        self.assertEqual(board._pano_dir(self.copy), self.main / "build" / "pano")

    def test_neg_board_without_a_trusted_folder_is_empty(self):
        path = self.main / "build" / "pano" / "conveyor_board.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(test_face_board.GOOD), encoding="utf-8")
        now = test_face_board.NOW
        self.assertNotEqual(board.read(path, now, pano_dir=board._pano_dir(self.copy)), board.Board())
        self.mark("{")
        self.assertEqual(board.read(path, now, pano_dir=board._pano_dir(self.copy)), board.Board())


class LogonTests(Base):
    def test_logon_start_goes_through_the_active_version(self):
        python = self.base / "python.exe"
        for name in ("python.exe", "pythonw.exe"):
            (self.base / name).touch()
        reg = test_face_autostart.FakeReg()
        for active in (self.main, self.copy, self.next):                       # each `add` replaces the value before it
            with self.subTest(active.name):
                self.code(active)
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    self.assertEqual(autostart.main(["add"], reg=reg, python_exe=python), 0)
                self.assertEqual(list(reg.values), ["JARVIS"])
                self.assertIn(f'"{active / "jarvis" / "face" / "watch.py"}" --root "{self.main}"', reg.values["JARVIS"])


if __name__ == "__main__":
    unittest.main()
