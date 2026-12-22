"""LOCALOFF1: the service-off screen and its Başlat button (offscreen Qt, fakes and TEMP only)."""

import ast
import inspect
import io
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QCoreApplication, QThreadPool  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from jarvis.face import connect, launch, local_service, net_client, shell, view  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.test_face_ui_gc import own_views  # noqa: E402

APP = QGuiApplication.instance() or QGuiApplication([])
LOOPBACK = view.LOCAL_ADDRESS
TAILSCALE = "100.64.0.5"
FAILED = "servis başlamadı: timeout"


class Clock:
    """The injected monotonic clock: it moves only when a test moves it."""

    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


class Cfg:
    """Stands in for service_config.ServiceConfig: only the loopback port is read."""

    port = 48100


def _tmp(test):
    folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    test.addCleanup(folder.cleanup)
    return Path(folder.name)


def _settle():
    QThreadPool.globalInstance().waitForDone(5000)
    QCoreApplication.processEvents()


class ShellFactoryTests(unittest.TestCase):
    """Acceptance 1 and 4: the local fallback shell.main hands connect.choose (TEMP root, keystore faked)."""

    def setUp(self):
        self.root = _tmp(self)
        self.default = mock.Mock(return_value="in-process")
        for patcher in (mock.patch.object(shell, "ROOT", self.root),
                        mock.patch.object(shell, "SAMPLE_LOCK", self.root / "sample.lock"),
                        mock.patch.object(sys, "argv", ["jarvis.face.shell"]),
                        mock.patch.object(shell.connect.keystore, "default", return_value=mock.Mock()),
                        mock.patch.object(local_service.LocalService, "default", self.default)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fallback(self):
        seen = []

        class Stop(Exception):
            """Raised by the fake choose: main stops there, so no window and no app loop."""

        def choose(store, remote, local_factory, *args, **kwargs):
            seen.append(local_factory())
            raise Stop

        with mock.patch.object(shell.connect, "choose", choose), redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()), self.assertRaises(Stop):
            shell.main(*([[]] if inspect.signature(shell.main).parameters else []))
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_screen_on_builds_no_in_process_service_and_frees_the_probe_lock(self):
        self.assertIs(shell.SERVICE_OFF_SCREEN, True)
        self.assertIs(type(self.fallback()), connect.ServiceOffService)
        self.default.assert_not_called()
        lock = local_service.InstanceLock.take(self.root / "talk" / "state", "test")
        self.assertIs(type(lock), local_service.InstanceLock)
        lock.release()

    def test_screen_on_with_a_held_lock_stays_busy(self):
        held = local_service.InstanceLock.take(self.root / "talk" / "state", "test")
        self.assertIs(type(held), local_service.InstanceLock)
        self.addCleanup(held.release)
        self.assertEqual(getattr(self.fallback(), "reason", None), "busy")
        self.default.assert_not_called()

    def test_rollback_off_is_the_in_process_fallback_exactly(self):
        with mock.patch.object(shell, "SERVICE_OFF_SCREEN", False):
            self.assertEqual(self.fallback(), "in-process")
        self.default.assert_called_once()
        root, brain = self.default.call_args.args
        self.assertEqual(root, self.root)
        self.assertIs(type(brain), shell._NoBrain)


class ConnectTests(unittest.TestCase):
    """Acceptance 1: no key plus the service-off fallback is the service_off mode on loopback."""

    def test_no_key_with_the_service_off_fallback_is_service_off_on_loopback(self):
        store, remote = mock.Mock(), mock.Mock()
        store.load.return_value = connect.keystore.Refusal("no key")
        store.load_address.return_value = None
        choice = connect.choose(store, remote, connect.ServiceOffService)
        self.assertEqual((choice.mode, choice.address), ("service_off", LOOPBACK))
        self.assertIs(type(choice.service), connect.ServiceOffService)
        self.assertIn("service_off", connect.MODES)
        remote.assert_not_called()

    def test_the_service_off_service_refuses_every_call(self):
        service = connect.ServiceOffService()
        self.assertIs(type(service.view()), connect.face_port.Refusal)
        self.assertIs(type(service.send("merhaba")), connect.face_port.Refusal)


class ViewTests(unittest.TestCase):
    """Acceptance 1 and 2: which links read as service off, on an injected clock."""

    setUp = own_views  # UIGC1

    def test_service_off_mode_shows_the_screen_with_an_unreachable_link(self):
        face = view.FaceView(connect.ServiceOffService(), Clock())
        face.setConnection("service_off", LOOPBACK)
        self.assertTrue(face.property("serviceOff"))
        self.assertEqual(face._link, "unreachable")
        self.assertFalse(face.property("serviceStarting"))
        self.assertEqual(face.property("serviceNote"), "")

    def test_a_down_loopback_link_turns_service_off_only_after_one_probe_interval(self):
        clock = Clock()
        face = view.FaceView(connect.ServiceOffService(), clock)
        face.setConnection("remote", LOOPBACK)
        self.assertFalse(face.property("serviceOff"))
        self.assertTrue(face._probe_timer.isActive())
        self.assertEqual(face._probe_timer.interval(), view.SERVICE_PROBE_MS)
        clock.t += view.SERVICE_PROBE_MS / 1000 - 0.1
        face._probe_tick()
        self.assertFalse(face.property("serviceOff"))
        clock.t += 0.2
        face._probe_tick()
        self.assertTrue(face.property("serviceOff"))

    def test_a_loopback_link_that_answers_again_leaves_the_screen(self):
        clock = Clock()
        face = view.FaceView(connect.ServiceOffService(), clock)
        face.setConnection("remote", LOOPBACK)
        clock.t += view.SERVICE_PROBE_MS / 1000 + 1
        face._probe_tick()
        self.assertTrue(face.property("serviceOff"))
        face._service = shell.sample_service()
        face._probe_tick()
        self.assertFalse(face.property("serviceOff"))
        self.assertFalse(face._probe_timer.isActive())

    def test_a_tailscale_link_never_shows_the_start_screen(self):
        clock, start = Clock(), mock.Mock(return_value="")
        face = view.FaceView(connect.ServiceOffService(), clock)
        face.setConnection("remote", TAILSCALE)
        face.setServiceStarter(start, mock.Mock())
        clock.t += 60
        face.refresh()
        self.assertFalse(face.property("serviceOff"))
        self.assertFalse(face._probe_timer.isActive())
        face.startService()
        _settle()
        start.assert_not_called()


class StartTests(unittest.TestCase):
    """Acceptance 3: Başlat runs the starter off the Qt thread once, then switches the same window to loopback."""

    def off_view(self, start, switch):
        face = view.FaceView(connect.ServiceOffService(), Clock())
        face.setConnection("service_off", LOOPBACK)
        face.setServiceStarter(start, switch)
        self.assertTrue(face.property("serviceOff"))
        return face

    def test_a_started_service_switches_the_window_to_remote_loopback(self):
        ok, calls = shell.sample_service(), []
        face = self.off_view(lambda: calls.append("start") or "", lambda: ok)
        face.startService()
        self.assertTrue(face.property("serviceStarting"))
        _settle()
        self.assertEqual(calls, ["start"])
        self.assertIs(face._service, ok)
        # the link is whatever the started service reports (the sample says "unknown"), never unreachable
        self.assertEqual((face._mode, face._address, face._link), ("remote", LOOPBACK, ok.view().link))
        self.assertNotEqual(face._link, "unreachable")
        self.assertFalse(face.property("serviceOff"))
        self.assertFalse(face.property("serviceStarting"))
        self.assertEqual(face.property("serviceNote"), "")

    def test_a_switch_closes_the_replaced_loopback_remote_service_once(self):
        old = mock.create_autospec(net_client.RemoteService, instance=True)
        old.view.return_value = connect.face_port.Refusal("unreachable")
        ok = shell.sample_service()
        face = view.FaceView(old, Clock())
        face.setConnection("remote", LOOPBACK)
        face._off_shown = True  # the loopback link stayed down past SERVICE_PROBE_MS
        face.setServiceStarter(lambda: "", lambda: ok)
        face.startService()
        _settle()
        self.assertIs(face._service, ok)
        old.close.assert_called_once_with()

    def test_a_raising_close_or_the_same_service_back_still_switches(self):
        old = mock.Mock()
        old.view.return_value = connect.face_port.Refusal("unreachable")
        old.close.side_effect = RuntimeError("close")
        face = self.off_view(lambda: "", lambda: old)
        face._service = old
        face.startService()
        _settle()
        old.close.assert_not_called()  # the switch handed back the live service: never closed
        ok = shell.sample_service()
        face.setConnection("service_off", LOOPBACK)
        face.setServiceStarter(lambda: "", lambda: ok)
        face.startService()
        _settle()
        old.close.assert_called_once_with()
        self.assertIs(face._service, ok)
        self.assertEqual(face.property("serviceNote"), "")
        self.assertEqual(face._mode, "remote")  # a raising close never stops the switch half way
        self.assertFalse(face.property("serviceOff"))

    def test_a_refused_switch_keeps_the_old_service_open(self):
        old = mock.Mock()
        face = self.off_view(lambda: "", lambda: "servis başlamadı: config")
        face._service = old
        face.startService()
        _settle()
        self.assertIs(face._service, old)
        old.close.assert_not_called()

    def test_a_failed_start_shows_the_reason_and_keeps_the_button(self):
        switch = mock.Mock()
        face = self.off_view(lambda: FAILED, switch)
        face.startService()
        _settle()
        self.assertEqual(face.property("serviceNote"), FAILED)
        self.assertTrue(face.property("serviceOff"))
        self.assertFalse(face.property("serviceStarting"))
        switch.assert_not_called()

    def test_a_refused_switch_or_a_raising_starter_is_a_note_not_an_exception(self):
        face = self.off_view(lambda: "", lambda: "servis başlamadı: config")
        face.startService()
        _settle()
        self.assertEqual(face.property("serviceNote"), "servis başlamadı: config")

        def boom():
            raise RuntimeError("spawn")

        face.setServiceStarter(boom, mock.Mock())
        face.startService()
        _settle()
        self.assertEqual(face.property("serviceNote"), view.SERVICE_FAIL)
        self.assertTrue(face.property("serviceOff"))

    def test_a_second_press_while_starting_is_ignored(self):
        gate, calls = threading.Event(), []

        def start():
            calls.append("start")
            gate.wait(5)
            return FAILED

        face = self.off_view(start, mock.Mock())
        face.startService()
        face.startService()  # pressed again while the first start still runs
        gate.set()
        _settle()
        self.assertEqual(len(calls), 1)
        face.startService()  # the button stays after a failure and works again
        _settle()
        self.assertEqual(len(calls), 2)

    def test_a_press_without_the_screen_is_ignored(self):
        start = mock.Mock(return_value="")
        face = view.FaceView(shell.sample_service(), Clock())
        face.setConnection("remote", LOOPBACK)
        face.setServiceStarter(start, mock.Mock())
        face.startService()
        _settle()
        start.assert_not_called()


class LaunchStartTests(unittest.TestCase):
    """Acceptance 3 and 5: launch.start is the SVCLAUNCH1 service half: probe first, fixed argv, ready wait, no kill."""

    def setUp(self):
        self.root = _tmp(self)
        self.clock = Clock(0.0)
        for patcher in (mock.patch.object(launch.service_config, "ServiceConfig", Cfg),
                        mock.patch.object(launch.service_config, "load", return_value=Cfg())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def sleep(self, seconds):
        self.clock.t += seconds

    def start(self, runner, check):
        return launch.start(self.root, runner, self.clock, check, self.sleep)

    def test_a_running_service_is_used_and_never_started_again(self):
        runner, check = mock.Mock(), mock.Mock(return_value=True)
        self.assertEqual(self.start(runner, check), Cfg.port)
        runner.assert_not_called()
        check.assert_called_once_with(Cfg.port)

    def started_argv(self):  # a down service started once with the fixed argv and awaited until it answers
        runner, check = mock.Mock(return_value=mock.Mock()), mock.Mock(side_effect=[False, False, True])
        self.assertEqual(self.start(runner, check), Cfg.port)
        runner.assert_called_once()
        self.assertEqual(check.call_count, 3)
        return runner.call_args.args[0]

    def test_a_down_service_is_started_with_the_fixed_argv_and_awaited(self):  # SVCWATCH1: default SUPERVISE
        self.assertIs(launch.SUPERVISE, True)
        self.assertEqual(self.started_argv(),
                         [sys.executable, "-m", "jarvis.face.watch", "--root", str(self.root)])

    def test_supervise_off_starts_service_host_with_the_fixed_argv_and_awaited(self):  # SVCWATCH1 rollback
        with mock.patch.object(launch, "SUPERVISE", False):
            argv = self.started_argv()
        self.assertEqual(argv, [sys.executable, "-m", "jarvis.face.service_host", "--root", str(self.root)])

    def test_no_answer_in_time_is_refused_and_the_started_service_is_not_killed(self):
        proc = mock.Mock(returncode=None)
        proc.poll.return_value = None
        result = self.start(mock.Mock(return_value=proc), mock.Mock(return_value=False))
        self.assertEqual(result, launch.Refused("timeout"))
        self.assertGreaterEqual(self.clock.t, launch.READY_TIMEOUT)
        proc.kill.assert_not_called()
        proc.terminate.assert_not_called()

    def test_a_missing_config_is_refused_before_any_probe_or_start(self):
        runner, check = mock.Mock(), mock.Mock()
        with mock.patch.object(launch.service_config, "load", side_effect=OSError("missing")):
            self.assertEqual(self.start(runner, check), launch.Refused("config"))
        runner.assert_not_called()
        check.assert_not_called()

    def test_a_raising_clock_is_a_typed_refusal_not_an_exception(self):
        clock = mock.Mock(side_effect=RuntimeError("clock"))
        result = launch.start(self.root, mock.Mock(return_value=mock.Mock()), clock,
                              mock.Mock(return_value=False), self.sleep)
        self.assertEqual(result, launch.Refused("spawn"))


class ImportTests(unittest.TestCase):
    """CK07: the shell reaches the launcher only lazily; the launcher stays free of Qt and the face port."""

    @staticmethod
    def tree(module):
        return ast.parse(Path(module.__file__).read_text(encoding="utf-8"))

    @staticmethod
    def names(node):
        if isinstance(node, ast.Import):
            return {alias.name for alias in node.names}
        if isinstance(node, ast.ImportFrom):
            return {f"{node.module}.{alias.name}" for alias in node.names} | {node.module or ""}
        return set()

    def test_the_shell_imports_the_launcher_only_inside_an_importerror_guard(self):
        tree = self.tree(shell)
        self.assertFalse(any("launch" in name for node in tree.body for name in self.names(node)))
        guards = [node for node in ast.walk(tree) if isinstance(node, ast.Try)
                  and any("jarvis.face.launch" in self.names(inner) for inner in node.body)]
        self.assertEqual(len(guards), 1)
        self.assertEqual([ast.unparse(handler.type) for handler in guards[0].handlers], ["ImportError"])

    def test_the_launcher_imports_neither_qt_nor_the_face_port(self):
        found = set().union(*(self.names(node) for node in ast.walk(self.tree(launch))))
        self.assertEqual({name for name in found
                          if name.startswith("PySide6") or name.startswith("jarvis.face.port")}, set())


class QmlTests(unittest.TestCase):
    """CK06: the new screen keeps the QML contract and its one button calls the view."""

    def test_the_service_off_screen_keeps_the_qml_contract(self):
        path = Path(view.__file__).with_name("qml") / "ServiceOff.qml"
        self.assertEqual(qml_contract.check_file(path), [])
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count("Text {"), text.count("Text.PlainText"))
        self.assertIn("onClicked: face.startService()", text)
        self.assertIn("ServiceOff {", path.with_name("FaceWindow.qml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
