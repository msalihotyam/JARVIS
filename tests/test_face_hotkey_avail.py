"""Exercise the shell's Delete registration through its normal startup and quit."""

import unittest
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock, patch

from PySide6.QtCore import QObject, Signal

import jarvis.run_registry as run_registry
from jarvis.face import hotkey, hotkey_bind, shell
from tests.adversarial import each


class _Signals(QObject):
    changed = Signal()


class HotkeyAvailabilityTest(unittest.TestCase):
    def setUp(self):
        self.dict_changed = _Signals()
        self.quitting = _Signals()
        self.face = Mock(talkAvailable=True, dictChanged=self.dict_changed.changed)
        self.app = Mock(aboutToQuit=self.quitting.changed)
        self.events = []
        self.live = set()
        self.peak = 0
        self.key_free = True
        self.refusals = []  # per unregister call: "false" | "raise"; empty = the OS releases the key

    def register(self, ident, modifiers, key):
        self.events.append("register")
        self.assertEqual((modifiers, key), (0x4000, 0x2E))  # MOD_NOREPEAT, VK_DELETE
        if not self.key_free:
            return False
        self.assertNotIn(ident, self.live)
        self.live.add(ident)
        self.peak = max(self.peak, len(self.live))
        return True

    def unregister(self, ident):
        self.events.append("unregister")
        failure = self.refusals.pop(0) if self.refusals else None
        if failure == "raise":
            raise OSError("unregister refused")
        if failure == "false":
            return False
        self.live.remove(ident)
        return True

    def change(self, available):
        self.face.talkAvailable = available
        self.dict_changed.changed.emit()

    def run_shell(self, inspect):
        def event_loop():
            try:
                inspect()
            finally:
                self.quitting.changed.emit()
            return 0

        self.app.exec.side_effect = event_loop
        choice = SimpleNamespace(mode="local", address="", service=Mock(spec=["upload"]))
        with (
            patch.object(shell, "QGuiApplication") as app_type,
            patch.object(shell, "QQmlApplicationEngine"),
            patch.object(shell.connect.keystore, "default"),
            patch.object(shell.connect, "choose", return_value=choice),
            patch.object(shell, "FileStore"),
            patch.object(run_registry, "register", return_value=run_registry.Ok("")),  # never the real build/run
            patch.object(shell, "build", return_value=(Mock(), self.face)),
            patch.object(hotkey, "default_os", return_value=(self.register, self.unregister)),
            patch.object(hotkey_bind, "sys", SimpleNamespace(platform="win32")),
            patch.object(hotkey_bind.Binding, "detach", autospec=True,
                         side_effect=hotkey_bind.Binding.detach) as detach,
        ):
            app_type.instance.return_value = self.app
            try:
                self.assertEqual(shell.main([]), 0)
            finally:
                leftover = hotkey_bind._BOUND.get(id(self.app))
                if leftover is not None:
                    leftover.detach()
        return detach

    def test_unavailable_at_start_never_registers(self):
        self.face.talkAvailable = False
        detach = self.run_shell(lambda: self.assertEqual(self.events, []))
        self.assertEqual(self.events, [])
        detach.assert_not_called()

    def test_edges_alternate_and_quit_after_false_does_not_detach_again(self):
        def inspect():
            self.assertEqual((self.events, len(self.live)), (["register"], 1))

            def check(step):
                available, expected = step
                self.change(available)
                self.assertEqual((self.events, len(self.live)), (expected, int(available)))

            each(self, (
                (False, ["register", "unregister"]),
                (True, ["register", "unregister", "register"]),
                (False, ["register", "unregister", "register", "unregister"]),
            ), check)

        detach = self.run_shell(inspect)
        self.assertEqual(self.peak, 1)
        self.assertEqual(self.events, ["register", "unregister", "register", "unregister"])
        self.assertEqual(detach.call_count, 2)

    def test_level_updates_keep_the_binding_and_quit_detaches_it_once(self):
        def inspect():
            for _ in range(20):
                self.change(True)
            self.assertEqual(self.events, ["register"])
            binding = hotkey_bind._BOUND[id(self.app)]
            binding._key.on_message(next(iter(self.live)))
            self.face.talkToggle.assert_called_once_with("hotkey")

        detach = self.run_shell(inspect)
        self.assertEqual(self.events, ["register", "unregister"])
        detach.assert_called_once()

    def test_refused_attach_retries_only_on_next_true_edge(self):
        real_attach = hotkey_bind.attach
        with patch.object(hotkey_bind, "attach", side_effect=[
            hotkey_bind.Refused("unavailable"), DEFAULT,
        ], wraps=real_attach) as attach:
            def inspect():
                self.change(True)
                self.change(False)
                self.assertEqual(attach.call_count, 1)
                self.assertEqual(self.events, [])
                self.change(True)
                self.assertEqual(attach.call_count, 2)
                self.assertEqual(self.events, ["register"])

            self.run_shell(inspect)

    def test_taken_key_retries_only_on_next_true_edge(self):
        self.key_free = False

        def inspect():
            self.assertEqual((self.events, self.live), (["register"], set()))
            self.assertNotIn(id(self.app), hotkey_bind._BOUND)
            self.key_free = True
            self.change(True)
            self.change(False)
            self.assertEqual(self.events, ["register"])
            self.change(True)
            self.assertEqual((self.events, len(self.live)), (["register", "register"], 1))

        with self.assertLogs(hotkey_bind.__name__, "WARNING") as logs:
            self.run_shell(inspect)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.events, ["register", "register", "unregister"])

    def check_refused_false_edge_is_retried_before_attach(self, failure):
        def inspect():
            self.refusals = [failure]
            self.change(False)
            self.assertEqual((self.events, len(self.live)), (["register", "unregister"], 1))
            self.change(True)
            self.assertEqual((self.events, len(self.live)),
                             (["register", "unregister", "unregister", "register"], 1))

        self.run_shell(inspect)
        self.assertEqual(self.peak, 1)
        self.assertEqual((self.events[-1], self.live), ("unregister", set()))

    def test_false_edge_unregister_returning_false_is_retried_before_attach(self):
        self.check_refused_false_edge_is_retried_before_attach("false")

    def test_false_edge_unregister_raising_is_retried_before_attach(self):
        self.check_refused_false_edge_is_retried_before_attach("raise")

    def test_unregister_still_refused_blocks_new_attach_and_quit_retries(self):
        def inspect():
            self.refusals = ["false", "false", "raise"]
            self.change(False)
            self.change(True)
            self.assertEqual((self.events, len(self.live)), (["register", "unregister", "unregister"], 1))
            self.change(False)
            self.assertEqual((self.events, len(self.live)), (["register"] + ["unregister"] * 3, 1))

        self.run_shell(inspect)
        self.assertEqual(self.peak, 1)
        self.assertEqual((self.events, self.live), (["register"] + ["unregister"] * 4, set()))

    def test_quit_retries_a_detach_the_os_refused(self):
        def inspect():
            self.refusals = ["false"]

        detach = self.run_shell(inspect)
        self.assertEqual((self.events, self.live), (["register", "unregister", "unregister"], set()))
        self.assertEqual(detach.call_count, 2)
