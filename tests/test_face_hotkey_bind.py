"""FACEHOTKEYBIND1: the one talk key bound to the window through HotKey and a native filter."""

import ast
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from jarvis.face import hotkey, hotkey_bind, hotkey_msg  # noqa: E402
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])
ROOT = Path(__file__).resolve().parents[1]
GENERIC = b"windows_generic_MSG"


class FakeOS:
    def __init__(self, free=True):
        self.free = free
        self.register = Mock(side_effect=lambda ident, flags, vk: self.free)
        self.unregister = Mock(return_value=True)

    @property
    def pair(self):
        return self.register, self.unregister


def fake_app():
    return Mock(spec_set=["installNativeEventFilter", "removeNativeEventFilter", "aboutToQuit"])


class BindTests(unittest.TestCase):
    def setUp(self):
        platform = patch.object(sys, "platform", "win32")
        platform.start()
        self.addCleanup(platform.stop)

    def bind(self, app=None, os_=None, toggle=None):
        app = app or fake_app()
        os_ = os_ or FakeOS()
        toggle = toggle or Mock()
        binding = hotkey_bind.attach(app, toggle, os_.pair)
        if isinstance(binding, hotkey_bind.Binding):
            self.addCleanup(binding.detach)
        return app, os_, toggle, binding

    def test_talk_key_is_delete_alone_and_hotkey_keeps_no_default(self):
        self.assertEqual(hotkey_bind.TALK_KEY, "Delete")
        self.assertEqual(hotkey.parse(hotkey_bind.TALK_KEY), hotkey.KeySpec(0x2E, 0))
        self.assertEqual(hotkey.HotKey(Mock(), Mock(), Mock()).apply().state, "off")

    def test_attach_registers_once_and_installs_one_filter(self):
        app, os_, toggle, binding = self.bind()
        self.assertEqual((binding.state, binding.note), ("active", ""))
        os_.register.assert_called_once_with(hotkey._HOTKEY_ID, 0x4000, 0x2E)
        app.installNativeEventFilter.assert_called_once()
        app.aboutToQuit.connect.assert_called_once_with(binding.detach)
        toggle.assert_not_called()

    def test_real_app_takes_the_filter_and_gives_it_back(self):
        _, os_, _, binding = self.bind(app=_APP)
        self.assertEqual(binding.state, "active")
        binding.detach()
        self.assertEqual(binding.state, "off")
        os_.unregister.assert_called_once_with(hotkey._HOTKEY_ID)

    def test_hotkey_message_calls_toggle_once_and_is_never_consumed(self):
        app, _, toggle, binding = self.bind()
        filt = app.installNativeEventFilter.call_args.args[0]
        with patch.object(hotkey_msg, "from_native", return_value=hotkey._HOTKEY_ID) as decode:
            self.assertEqual(filt.nativeEventFilter(QByteArray(GENERIC), 1234), (False, 0))
        decode.assert_called_once_with(GENERIC, 1234)
        toggle.assert_called_once_with("hotkey")

    def test_other_ids_types_and_address_zero_pass_through_with_no_call(self):
        app, _, toggle, _ = self.bind()
        filt = app.installNativeEventFilter.call_args.args[0]
        with patch.object(hotkey_msg, "from_native", return_value=hotkey._HOTKEY_ID + 1):
            self.assertEqual(filt.nativeEventFilter(QByteArray(GENERIC), 1234), (False, 0))
        for event_type, address in ((b"xcb_generic_event_t", 1234), (QByteArray(b"NSEvent"), 1234),
                                    (QByteArray(GENERIC), 0), (GENERIC, None), (None, None)):
            with self.subTest(event_type=event_type, address=address):
                self.assertEqual(filt.nativeEventFilter(event_type, address), (False, 0))
        toggle.assert_not_called()

    def test_taken_is_quiet_one_log_line_no_retry_no_filter(self):
        os_ = FakeOS(free=False)
        with self.assertLogs("jarvis.face.hotkey_bind", "INFO") as logs:
            app, _, toggle, binding = self.bind(os_=os_)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(binding.state, "taken")
        self.assertEqual(binding.note, "Kısayol kullanılamıyor (Delete başka programda)")
        os_.register.assert_called_once()
        app.installNativeEventFilter.assert_not_called()
        binding.detach()
        os_.register.assert_called_once()
        os_.unregister.assert_not_called()
        toggle.assert_not_called()

    def test_register_failure_is_invalid_with_no_note_and_no_filter(self):
        os_ = FakeOS()
        os_.register.side_effect = OSError("boom")
        app, _, _, binding = self.bind(os_=os_)
        self.assertEqual((binding.state, binding.note), ("invalid", ""))
        app.installNativeEventFilter.assert_not_called()

    def test_second_attach_returns_the_same_binding_and_one_registration(self):
        app, os_, toggle, binding = self.bind()
        again = hotkey_bind.attach(app, toggle, os_.pair)
        self.assertIs(again, binding)
        os_.register.assert_called_once()
        app.installNativeEventFilter.assert_called_once()

    def test_detach_is_idempotent_and_safe_before_attach(self):
        hotkey_bind.Binding(fake_app()).detach()
        hotkey_bind.Binding(fake_app()).detach()
        app, os_, _, binding = self.bind()
        filt = app.installNativeEventFilter.call_args.args[0]
        binding.detach()
        binding.detach()
        os_.unregister.assert_called_once_with(hotkey._HOTKEY_ID)
        app.removeNativeEventFilter.assert_called_once_with(filt)
        app.aboutToQuit.disconnect.assert_called_once()
        self.assertEqual(binding.state, "off")
        fresh = hotkey_bind.attach(app, Mock(), os_.pair)
        self.addCleanup(fresh.detach)
        self.assertIsNot(fresh, binding)

    def test_quit_signal_detaches(self):
        app, os_, _, _ = self.bind()
        app.aboutToQuit.connect.call_args.args[0]()
        os_.unregister.assert_called_once_with(hotkey._HOTKEY_ID)
        app.removeNativeEventFilter.assert_called_once()

    def test_app_without_a_quit_signal_is_refused_before_registering(self):
        no_signal = Mock(spec_set=["installNativeEventFilter", "removeNativeEventFilter"])
        dead_signal = fake_app()
        dead_signal.aboutToQuit = Mock(spec_set=[])
        for app in (no_signal, dead_signal):
            with self.subTest(app=app):
                os_ = FakeOS()
                self.assertIsInstance(hotkey_bind.attach(app, Mock(), os_.pair), hotkey_bind.Refused)
                os_.register.assert_not_called()
                app.installNativeEventFilter.assert_not_called()
                self.assertNotIn(id(app), hotkey_bind._BOUND)

    def assert_rolled_back_and_retry_registers_once(self, app, os_, toggle):
        self.assertEqual((os_.register.call_count, os_.unregister.call_count), (1, 1))
        self.assertNotIn(id(app), hotkey_bind._BOUND)
        app.installNativeEventFilter.side_effect = None
        app.aboutToQuit.connect.side_effect = None
        app.removeNativeEventFilter.side_effect = None
        retry = hotkey_bind.attach(app, toggle, os_.pair)
        self.addCleanup(retry.detach)
        self.assertEqual((retry.state, os_.register.call_count, os_.unregister.call_count), ("active", 2, 1))
        toggle.assert_not_called()

    def test_install_raising_after_register_rolls_the_key_back(self):
        app = fake_app()
        app.installNativeEventFilter.side_effect = RuntimeError("boom")
        _, os_, toggle, result = self.bind(app=app)
        self.assertIsInstance(result, hotkey_bind.Refused)
        app.aboutToQuit.connect.assert_not_called()
        self.assert_rolled_back_and_retry_registers_once(app, os_, toggle)

    def test_quit_connect_raising_rolls_back_key_and_filter(self):
        app = fake_app()
        app.aboutToQuit.connect.side_effect = RuntimeError("boom")
        _, os_, toggle, result = self.bind(app=app)
        self.assertIsInstance(result, hotkey_bind.Refused)
        filt = app.installNativeEventFilter.call_args.args[0]
        app.removeNativeEventFilter.assert_called_once_with(filt)
        self.assert_rolled_back_and_retry_registers_once(app, os_, toggle)

    def test_a_filter_left_behind_after_rollback_never_toggles(self):
        app = fake_app()
        app.aboutToQuit.connect.side_effect = RuntimeError("boom")
        app.removeNativeEventFilter.side_effect = RuntimeError("gone")
        _, os_, toggle, result = self.bind(app=app)
        self.assertIsInstance(result, hotkey_bind.Refused)
        filt = app.installNativeEventFilter.call_args.args[0]
        with patch.object(hotkey_msg, "from_native", return_value=hotkey._HOTKEY_ID):
            self.assertEqual(filt.nativeEventFilter(QByteArray(GENERIC), 1234), (False, 0))
        toggle.assert_not_called()
        self.assert_rolled_back_and_retry_registers_once(app, os_, toggle)

    def test_a_key_the_os_will_not_release_is_never_registered_twice(self):
        for fail in ("install", "connect"):
            with self.subTest(fail=fail):
                app, os_ = fake_app(), FakeOS()
                (app.installNativeEventFilter if fail == "install" else app.aboutToQuit.connect).side_effect = OSError()
                os_.unregister.return_value = False
                _, _, toggle, result = self.bind(app=app, os_=os_)
                self.assertIsInstance(result, hotkey_bind.Refused)
                kept = hotkey_bind.attach(app, toggle, os_.pair)
                self.assertEqual((kept.state, os_.register.call_count), ("invalid", 1))
                os_.unregister.return_value = True
                kept.detach()
                self.assertEqual(kept.state, "off")
                self.assertNotIn(id(app), hotkey_bind._BOUND)
                toggle.assert_not_called()

    def test_not_windows_is_off_and_installs_nothing(self):
        for injected in (None, FakeOS()):
            with self.subTest(injected=injected), patch.object(sys, "platform", "linux"):
                app = fake_app()
                binding = hotkey_bind.attach(app, Mock(), None if injected is None else injected.pair)
                self.addCleanup(binding.detach)
                self.assertEqual((binding.state, binding.note), ("off", ""))
                app.installNativeEventFilter.assert_not_called()
                app.aboutToQuit.connect.assert_not_called()
                if injected is not None:
                    injected.register.assert_not_called()

    def test_hostile_inputs_never_raise(self):
        values = [*HOSTILE_TEXT, *HOSTILE_NUMBERS, None, object(), (1, 2), (print,)]
        app, os_, toggle, _ = self.bind()
        filt = app.installNativeEventFilter.call_args.args[0]

        def check(value):
            self.assertEqual(filt.nativeEventFilter(value, value), (False, 0))
            self.assertEqual(filt.nativeEventFilter(QByteArray(GENERIC), value), (False, 0))
            self.assertIsInstance(hotkey_bind.attach(value, Mock(), os_.pair), hotkey_bind.Refused)
            self.assertIsInstance(hotkey_bind.attach(fake_app(), value, os_.pair), hotkey_bind.Refused)
            if value is not None:  # None means the real OS functions; never reached from a test
                self.assertIsInstance(hotkey_bind.attach(fake_app(), Mock(), value), hotkey_bind.Refused)

        each(self, values, check)
        os_.register.assert_called_once()
        toggle.assert_not_called()


class StaticTests(unittest.TestCase):
    def test_talk_key_value_lives_only_in_hotkey_bind(self):
        holders = set()
        for path in (ROOT / "jarvis").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            if any(isinstance(node, ast.Constant) and node.value == hotkey_bind.TALK_KEY for node in ast.walk(tree)):
                holders.add(path.relative_to(ROOT).as_posix())
        self.assertEqual(holders, {"jarvis/face/hotkey_bind.py"})

    def test_no_keyboard_hook_raw_input_or_polling(self):
        source = (ROOT / "jarvis" / "face" / "hotkey_bind.py").read_text(encoding="utf-8")
        for name in ("SetWindowsHookEx", "WH_KEYBOARD_LL", "GetAsyncKeyState", "GetKeyState",
                     "RegisterRawInputDevices", "subprocess", "socket", "environ", "getenv", "ctypes"):
            with self.subTest(name=name):
                self.assertNotIn(name, source)


if __name__ == "__main__":
    unittest.main()
