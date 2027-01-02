"""E7HOME3: the Face start paths run from a stored copy, with the main checkout its marker names as home.

* Code folder and home are two folders only for a marked copy; every other root stays refused.
* State, locks and the logon start belong to the home; nothing is written into a copy.
* Everything here is in process on temp folders: no process, registry, port, network or real talk/.
"""
from __future__ import annotations

import _winapi
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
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

from jarvis import app_home, app_release, job_sources, model_catalog, run_registry  # noqa: E402
from jarvis.face import autostart, board, launch, local_service, mic, mic_qt, service_config, service_host, shell, watch  # noqa: E402
from tests import test_app_store, test_face_autostart, test_face_board, test_face_launch, test_face_service_host, test_face_watch  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
BYTECODE = "PYTHONDONTWRITEBYTECODE"
BROKEN = ("", "{", '{"schema": 1}', '{"schema": 2, "home": "C:\\\\x"}')


class Base(unittest.TestCase):
    """base/depot/Main Checkout is the checkout, base/copies/c1 and c2 are stored copies marked with it."""

    def setUp(self):
        test_face_autostart.no_limit(self)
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
        real, marker = os.lstat, str(self.main.resolve() / app_home.MARKER)
        def lstat(path, **more):
            if str(path) == marker:
                raise PermissionError(13, "x")
            return real(path, **more)
        self.assertEqual(service_host._data_root(str(self.main)), self.main)
        with mock.patch.object(os, "lstat", lstat):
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

    def test_only_a_stored_copy_passes_no_bytecode_on_to_its_children(self):
        for folder, expected in ((self.main, None), (self.copy, "1")):
            with mock.patch.object(launch, "ROOT", folder), mock.patch.dict(os.environ), \
                    mock.patch.object(launch.subprocess, "Popen") as popen:
                os.environ.pop(BYTECODE, None)
                popen.side_effect = lambda *_a, **_kw: seen.append(os.environ.get(BYTECODE))
                seen = []
                launch.run(["x"])
                self.assertEqual(seen, [expected])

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
            self.assertTrue(test_face_service_host.until((self.main / "talk" / "state" / "plan_cards.jsonl").is_file))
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

    def test_neg_only_the_home_of_a_copy_gets_the_provider_catalog(self):
        self.patch(service_host.Path, "home", lambda: self.base / "user")
        good = model_catalog.default_catalog_path(self.base / "user" / ".jarvis" / "ui-preferences.json")
        self.assertEqual(service_host._catalog(self.main), good)
        self.assertEqual(service_host._catalog(str(self.main)), good)
        for root in (self.copy, self.next, self.other, self.main / "talk"):
            with self.subTest(root=root):
                self.assertIsNone(service_host._catalog(root))
        self.mark("{")
        for root in (self.main, self.copy):
            self.assertIsNone(service_host._catalog(root))

    def test_the_door_reader_of_a_copy_reads_the_service_file_of_the_home(self):
        with mock.patch.object(shell, "network_door") as door:
            self.window_face().setDoorReader.call_args.args[0]()
        self.assertEqual(door.call_args.args[1], self.main / "talk" / "state" / "service.json")

    def test_neg_the_service_the_probe_and_the_start_never_use_the_copy(self):
        with mock.patch.object(shell.connect, "choose", wraps=shell.connect.choose) as choose:
            face = self.window_face()
        factory = choose.call_args_list[0].args[2]
        with self.subTest("service"), mock.patch.object(shell, "SERVICE_OFF_SCREEN", False), \
                mock.patch.object(local_service.LocalService, "default") as service:
            self.assertIs(factory(), service.return_value)
            self.assertEqual(service.call_args.args[0], self.main)
        with self.subTest("probe"), mock.patch.object(shell, "SERVICE_OFF_SCREEN", True), \
                mock.patch.object(local_service.InstanceLock, "take") as take:
            self.assertIs(factory(), take.return_value)
            self.assertEqual(take.call_args.args, (self.main / "talk" / "state", "face-probe"))
        with self.subTest("start"), mock.patch.object(launch, "start", return_value=1) as start:
            self.assertEqual(face.setServiceStarter.call_args.args[0](), "")
            self.assertEqual(start.call_args.args[0], self.main)
        self.assertEqual(self.files(self.copy), [app_home.MARKER])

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

    def test_neg_save_and_read_dialogs_protect_a_data_folder_that_is_a_link(self):
        real = self.base / "elsewhere"
        real.mkdir()
        link = self.main / "data"
        if link.exists():
            link.rmdir()
        _winapi.CreateJunction(str(real), str(link))
        self.addCleanup(link.rmdir)
        self.assertEqual(shell._pick(str(real / "a.txt"), self.copy, self.base / "user"), "protected")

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

    def test_neg_the_import_time_board_folder_empties_when_the_marker_breaks_later(self):
        path = self.main / "build" / "pano" / "conveyor_board.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(test_face_board.GOOD), encoding="utf-8")
        file = self.copy / "jarvis" / "face" / "board.py"
        file.parent.mkdir(parents=True)
        shutil.copyfile(board.__file__, file)
        good = (self.copy / app_home.MARKER).read_text(encoding="utf-8")

        def load():
            spec = importlib.util.spec_from_file_location("jarvis.face._e7home3_board", file)
            module = importlib.util.module_from_spec(spec)
            self.enterContext(mock.patch.dict(sys.modules, {spec.name: module}))
            spec.loader.exec_module(module)
            return module
        copied = load()
        self.assertEqual(copied.PANO_DIR, path.parent)
        self.assertNotEqual(copied.read(path, test_face_board.NOW), copied.Board())
        self.mark("{")
        self.assertEqual(copied.read(path, test_face_board.NOW), copied.Board())
        broken = load()                                                # broken before the import: no folder at all
        self.assertIsNone(broken.PANO_DIR)
        self.assertEqual(broken.read(path, test_face_board.NOW), broken.Board())
        self.mark(good)
        self.assertEqual(broken.read(path, test_face_board.NOW), broken.Board())

    def test_neg_a_second_window_loses_the_lock_of_the_home(self):
        lock = self.main / "talk" / "state" / "window.lock"
        lock.parent.mkdir(parents=True)
        held = shell.QLockFile(str(lock))
        self.assertTrue(held.tryLock(0))
        for folder in (self.copy, self.next, self.main):               # both versions and the checkout share one lock
            self.code(folder)
            code, store, said = self.shell_main()
            self.assertEqual((code, store), (3, None), folder.name)
            self.assertIn(shell.BUSY, said)
        held.unlock()
        self.assertIsNotNone(self.shell_main()[1])

    def test_neg_state_that_a_link_leads_into_a_copy_starts_nothing(self):
        for name in ("talk", "data"):
            with self.subTest(name):
                (self.next / name).mkdir()
                link = self.main / name
                _winapi.CreateJunction(str(self.next / name), str(link))
                self.assertIs(app_home.state_in_copy(self.main), True)
                self.assertEqual(self.host(), (2, ["start_failure: root"]))
                self.assertEqual(self.launched()[:2], (2, []))
                code, store, said = self.shell_main()
                self.assertEqual((code, store), (2, None))
                self.assertIn(shell.NO_HOME, said)
                self.assertEqual(self.files(self.next / name), [])
                link.rmdir()
        self.assertIs(app_home.state_in_copy(self.main), False)

    def test_neg_a_root_below_a_copy_is_refused_from_unmarked_code(self):
        self.code(self.other)
        below = self.copy / "a" / "b"
        below.mkdir(parents=True)
        link = self.base / "link"
        _winapi.CreateJunction(str(below), str(link))
        for given in (self.copy, below, link, self.copy / "missing" / "x"):
            self.assertEqual(self.host("--root", str(given)), (2, ["start_failure: root"]), given)
        self.assertEqual(self.files(below), [])
        self.assertEqual(service_host._data_root(str(self.main)), self.main)

    def test_neg_a_marker_that_names_another_home_later_is_not_followed(self):
        config = {"stage_root": str(self.base / "stage")}
        self.assertEqual(shell.data_root(), self.main)
        self.assertEqual(service_host._data_root(None), self.main)
        self.mark(json.dumps({"schema": 1, "home": str(self.other)}))
        self.assertEqual(app_home.find(self.copy).path, self.other)    # valid, but not the first answer
        self.assertIsNone(shell.data_root())
        self.assertIsNone(service_host._data_root(None))
        self.assertEqual(service_host._live_roots(config), "stage_root")
        self.assertEqual(self.launched()[:2], (2, []))
        (self.copy / app_home.MARKER).unlink()                         # nor is a marker that went away
        self.assertIsNone(shell.data_root())

    def test_neg_a_refusal_stays_when_the_marker_goes(self):
        self.mark("{")
        said = app_home.settled(self.copy)
        self.assertIs(type(said), app_home.Refused)
        (self.copy / app_home.MARKER).unlink()
        self.assertEqual(app_home.settled(self.copy), said)
        self.assertEqual(launch.parse_root([]), launch.Refused("root"))
        self.assertIs(type(app_home.write(self.copy, home=self.main)), app_home.Ok)
        self.assertEqual(app_home.settled(self.copy), said)
        self.assertEqual(app_home.settled(self.next), app_home.find(self.next))     # another folder has its own answer

    def test_neg_a_marked_copy_without_the_marker_reader_has_no_home(self):
        with mock.patch.dict(sys.modules, {"jarvis.app_home": None}):  # the import fails as in the client-only pack
            self.assertIsNone(shell.data_root())
            self.code(self.other)
            self.assertEqual(shell.data_root(), self.other)

    def test_a_root_typed_in_another_case_gives_the_spelling_of_the_marker(self):
        odd = str(self.main).swapcase()
        for got in (service_host._data_root(odd), launch.parse_root(["--root", odd])):
            self.assertEqual(str(got), str(self.main))
        for name in ("python.exe", "pythonw.exe"):
            (self.base / name).touch()
        self.assertTrue(autostart.command(self.base / "python.exe", odd).endswith(f'--root "{self.main}"'))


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


class MicFolderTest(Base):
    def spool(self):
        """(talk folder, recording folder) of the microphone that the window start hands over."""
        class Stop(Exception):
            pass
        face = mock.Mock()
        face.setDictation.side_effect = Stop
        with mock.patch.dict(sys.modules, {"PySide6.QtMultimedia": mock.Mock()}), \
                mock.patch.object(mic_qt, "QtSource"), mock.patch.object(mic, "MicSession") as session:
            self.shell_main(Stop, return_value=(mock.Mock(), face))
            face.setDictation.assert_called_once()
            session.assert_not_called()
            face.setDictation.call_args.args[0]()
        session.assert_called_once()
        return session.call_args.kwargs["talk_root"], session.call_args.kwargs["temp_dir"]

    def test_the_mic_folder_lies_under_the_talk_folder_of_the_home(self):  # A1, E7HOME5
        before = self.files(self.copy)
        for code, home in ((self.copy, self.main), (self.other, self.other)):  # a stored copy; a plain checkout
            with self.subTest(code=code.name):
                self.code(code)
                self.assertEqual(self.spool(), (home / "talk", home / "talk" / "mic"))
                self.assertTrue((home / "talk" / "mic").is_dir())
        self.assertEqual(self.files(self.copy), before)  # a recording never lands in the copy


class SwitchTests(unittest.TestCase):
    """A real store, switch file and copies: the logon entry follows the active version without a second `add`."""

    def setUp(self):
        test_face_autostart.no_limit(self)
        tmp = tempfile.mkdtemp(prefix="e7home3 ")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.tmp = Path(os.path.realpath(tmp))
        self.repo, self.base = test_app_store.new_repo(self.tmp / "repo"), self.tmp / "store"
        self.base.mkdir()
        self.commits = [test_app_store.commit(self.repo, {"jarvis/face/watch.py": b"n = %d\n" % n}) for n in range(5)]
        self.main, self.python = self.tmp / "Main Checkout", self.tmp / "python.exe"
        self.main.mkdir()
        for name in ("python.exe", "pythonw.exe"):
            (self.tmp / name).touch()
        self.reg = test_face_autostart.FakeReg()

    def logon(self, folder):
        marked = app_home.write(folder, home=self.main)
        return autostart.renew(folder, self.reg) if type(marked) is app_home.Ok else marked

    def code(self, index):
        return self.base / self.commits[index] / "app"

    def newest(self, index, logon=None):
        return app_release.newest(self.repo, self.base, self.tmp / "switch.json", self.commits[index], home=self.main,
                                  wait=0, logon=logon or self.logon)

    def back(self, logon=None):
        return app_release.back(self.base, self.tmp / "switch.json", home=self.main, wait=0, logon=logon or self.logon)

    def add(self):
        """The operator's `add`, once, from the main checkout."""
        with mock.patch.object(autostart, "ROOT", self.main), \
                mock.patch.object(autostart, "WATCH", self.main / "jarvis" / "face" / "watch.py"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(autostart.main(["add"], reg=self.reg, python_exe=self.python), 0)

    def watch(self):
        """The watch.py a logon starts now; the rest of the entry is as `add` wrote it."""
        parts = self.reg.values["JARVIS"].split('"')
        self.assertEqual((parts[1], parts[5]), (str(self.tmp / "pythonw.exe"), str(self.main)))
        return Path(parts[3])

    def test_the_logon_entry_follows_every_change_of_the_active_version(self):
        self.add()
        self.assertEqual(self.watch(), self.main / "jarvis" / "face" / "watch.py")
        for index in (0, 1):
            ready = self.newest(index)
            self.assertEqual((ready.commit, ready.logon), (self.commits[index], None))
            self.assertEqual(self.watch(), ready.folder / "jarvis" / "face" / "watch.py")
            self.assertEqual(self.watch().read_bytes(), b"n = %d\n" % index)
        ready = self.back()
        self.assertEqual((ready.commit, ready.logon), (self.commits[0], None))
        self.assertEqual(self.watch().read_bytes(), b"n = 0\n")

    def test_a_start_from_the_entry_leaves_the_copy_whole_for_the_next_switch(self):
        names = ("__init__", "app_home", "conditions", "contracts", "run_registry", "schedules", "work_plan",
                 "face/__init__", "face/launch", "face/service_config", "face/watch")
        real = {f"jarvis/{name}.py": (REPO / "jarvis" / f"{name}.py").read_bytes() for name in names}
        self.commits += [test_app_store.commit(self.repo, {**real, "n.txt": b"%d" % n}) for n in range(2)]
        env = {k: v for k, v in os.environ.items() if k not in (BYTECODE, "PYTHONPYCACHEPREFIX")}
        self.add()
        copy = self.newest(5).folder
        _, _, flags, watch_py, *_ = self.reg.values["JARVIS"].split('"')
        self.assertEqual(Path(watch_py).parents[2], copy)

        def start(*flags):                                       # another root: refused before anything is started
            done = subprocess.run([sys.executable, *flags, watch_py, "--root", str(self.tmp)], cwd=self.tmp, env=env,
                                  capture_output=True, timeout=60)
            self.assertEqual(done.returncode, 2, done.stderr[-80:])
            return len(list(copy.rglob("*.pyc")))
        self.assertEqual(start(*flags.split()), 0)
        ready = self.newest(6)
        self.assertEqual((ready.commit, ready.logon), (self.commits[6], None))
        self.assertEqual(self.back().commit, self.commits[5])
        self.assertGreater(start(), 0)                           # control: without the flag the copy is spoiled

    def test_the_entry_never_names_a_folder_that_tidy_deleted(self):
        self.add()
        for index in range(5):
            self.assertIsNone(self.newest(index).logon)
        tidied = app_release.tidy(self.base, self.tmp / "switch.json", wait=0)
        self.assertIn(self.commits[0], tidied.removed)
        self.assertEqual(self.watch().read_bytes(), b"n = 4\n")

    def test_neg_a_failed_step_is_told_and_the_next_start_tries_again(self):
        self.add()
        self.newest(0)

        def broken(_folder):
            raise PermissionError("C:/secret")
        for step, why in ((broken, "PermissionError"), (lambda _folder: autostart.Refused("other"), "other"),
                          (lambda _folder: False, "failed")):
            ready = self.newest(1, lambda folder, step=step: (app_home.write(folder, home=self.main), step(folder))[1])
            self.assertEqual((ready.commit, ready.logon), (self.commits[1], why))   # marked: active, and says so
            self.assertEqual(self.watch().read_bytes(), b"n = 0\n")
        self.assertIsNone(self.newest(1).logon)                                      # nothing new to switch to
        self.assertEqual(self.watch().read_bytes(), b"n = 1\n")

    def test_neg_each_last_good_answer_carries_the_logon_step(self):
        self.add()
        self.newest(0)
        self.newest(1)
        self.back()                                                                  # 0 is active, 1 is held
        for why, repo, commit in (("bad_repo", self.main, self.commits[1]), ("copy_failed", self.repo, "0" * 40),
                                  ("held", self.repo, self.commits[1])):
            with self.subTest(why):
                self.add()
                ready = app_release.newest(repo, self.base, self.tmp / "switch.json", commit, home=self.main, wait=0,
                                           logon=self.logon)
                self.assertEqual((ready.commit, ready.kept_because, ready.logon), (self.commits[0], why, None))
                self.assertEqual(self.watch().read_bytes(), b"n = 0\n")

    def failing(self):
        """Steps that leave the folder unmarked, or marked for another home, and the reason each one gives."""
        other = self.tmp / "Other Checkout"
        other.mkdir(exist_ok=True)

        def broken(_folder):
            raise PermissionError("C:/secret")

        def foreign(folder):
            self.assertIs(type(app_home.write(folder, home=other)), app_home.Ok)
            return self.logon(folder)
        return ((broken, "PermissionError"), (lambda _folder: app_home.Refused("another writer"), "another writer"),
                (lambda _folder: autostart.Refused("other"), "other"), (lambda _folder: False, "failed"),
                (foreign, "marker names another home"))

    def test_neg_an_unmarked_folder_is_never_ready(self):
        self.add()
        file = self.tmp / "switch.json"
        for step, why in self.failing():                                             # no version before it
            self.assertEqual(self.newest(0, step), app_release.Refused(why))
            self.assertFalse(file.exists())
            (self.code(0) / app_home.MARKER).unlink(missing_ok=True)
        for active in (0, 1):                                                        # with one, then with two
            self.assertEqual(self.newest(active).commit, self.commits[active])
            was = file.read_bytes()
            for step, why in self.failing():
                new = self.code(2)
                ready = self.newest(2, lambda folder, step=step, new=new: step(folder) if folder == new else None)
                self.assertEqual((ready.commit, ready.kept_because, ready.logon), (self.commits[active], why, None))
                self.assertEqual(file.read_bytes(), was)
                (new / app_home.MARKER).unlink(missing_ok=True)
            ready = self.newest(2, lambda _folder: False)                            # the last good one is marked
            self.assertEqual((ready.commit, ready.kept_because, ready.logon), (self.commits[active], "failed", "failed"))
            self.assertEqual(file.read_bytes(), was)
        (self.code(1) / app_home.MARKER).unlink()
        self.assertEqual(self.newest(1, lambda _folder: False), app_release.Refused("failed"))
        self.assertEqual(file.read_bytes(), was)                                     # it was active before: no switch to undo
        (self.newest(1).folder / "jarvis" / "face" / "watch.py").write_bytes(b"damaged")
        ready = self.newest(2, lambda folder: self.logon(folder) if folder != new else autostart.Refused("other"))
        self.assertEqual((ready.commit, ready.kept_because), (self.commits[0], "other"))   # the last whole one
        (ready.folder / app_home.MARKER).unlink()
        self.assertEqual(self.newest(0, lambda _folder: False), app_release.Refused("failed"))   # active, and unmarked
        self.assertIsNone(self.newest(2).logon)                                      # not held: the next start takes it
        self.assertEqual(self.watch().read_bytes(), b"n = 2\n")

    def test_neg_back_to_an_unmarked_folder_is_refused(self):
        file, old = self.tmp / "switch.json", self.newest(0).folder
        self.newest(1)
        was = file.read_bytes()
        for step, why in self.failing():
            (old / app_home.MARKER).unlink(missing_ok=True)
            self.assertEqual(self.back(step), app_release.Refused(why))
            self.assertEqual(file.read_bytes(), was)
        (old / app_home.MARKER).unlink()
        self.assertEqual(self.back().commit, self.commits[0])

    def test_neg_a_switch_that_cannot_be_undone_is_refused(self):
        self.newest(0)
        with mock.patch.object(app_release, "_switch", side_effect=PermissionError):
            self.assertEqual(self.newest(1, lambda _folder: False), app_release.Refused("failed"))

    def test_neg_a_switch_file_that_cannot_be_read_first_is_not_switched(self):
        self.newest(0)
        self.newest(1)
        was = (self.tmp / "switch.json").read_bytes()
        for call in (lambda: self.newest(2), self.back):
            with mock.patch.object(app_release, "read", return_value=app_release.SwitchRefused("unreadable")):
                self.assertEqual(call(), app_release.Refused("unreadable"))
            self.assertEqual((self.tmp / "switch.json").read_bytes(), was)

    def test_neg_without_an_entry_a_switch_adds_none(self):
        for exists in (True, False):
            self.reg.key_exists = exists
            self.assertIsNone(self.newest(0 if exists else 1).logon)
        self.assertEqual((self.reg.values, self.reg.written), ({}, []))


if __name__ == "__main__":
    unittest.main()
