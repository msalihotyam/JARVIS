"""FACEHOTMSG1: decoding Qt's Windows hotkey message."""

import ast
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from jarvis.face import hotkey_msg
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each


class HotkeyMessageTests(unittest.TestCase):
    def test_constants_and_valid_ids(self):
        event_types = (b"windows_generic_MSG", b"windows_dispatcher_MSG")
        self.assertEqual(hotkey_msg.WM_HOTKEY, 0x0312)
        self.assertEqual(hotkey_msg.EVENT_TYPES, event_types)
        for event_type in event_types:
            for value in (event_type, event_type.decode("ascii")):
                for hotkey in (0, 42, 0xBFFF):
                    with self.subTest(event_type=value, hotkey=hotkey):
                        self.assertEqual(hotkey_msg.hotkey_id(value, 0x0312, hotkey), hotkey)

    def test_refuses_other_messages_events_and_ids(self):
        event_type = b"windows_generic_MSG"
        self.assertIsNone(hotkey_msg.hotkey_id(event_type, 0x0100, 42))
        each(self, (b"other", bytearray(event_type), None, *HOSTILE_TEXT),
             lambda value: self.assertIsNone(hotkey_msg.hotkey_id(value, 0x0312, 42)))
        each(self, (-1, 0xC000, 42.0, *HOSTILE_NUMBERS),
             lambda value: self.assertIsNone(hotkey_msg.hotkey_id(event_type, 0x0312, value)))

    def test_from_native_checks_event_type_before_reading(self):
        with patch.object(hotkey_msg, "read") as read:
            self.assertIsNone(hotkey_msg.from_native(b"other", 1))
            self.assertIsNone(hotkey_msg.from_native("windows_generic_MS\ud800", 1))
            read.assert_not_called()
        self.assertIsNone(hotkey_msg.from_native(b"windows_generic_MSG", 0))

    def test_read_refuses_invalid_addresses(self):
        each(self, (0, -1, *HOSTILE_NUMBERS),
             lambda value: self.assertIsNone(hotkey_msg.read(value)))

    def test_read_returns_none_off_windows(self):
        with patch.object(hotkey_msg.sys, "platform", "linux"):
            self.assertIsNone(hotkey_msg.read(1))

    @unittest.skipUnless(sys.platform == "win32", "Windows MSG")
    def test_windows_msg_round_trip(self):
        import ctypes.wintypes

        msg = ctypes.wintypes.MSG()
        msg.message = 0x0312
        msg.wParam = 0xBFFF
        address = ctypes.addressof(msg)
        self.assertEqual(hotkey_msg.read(address), (0x0312, 0xBFFF))
        self.assertEqual(hotkey_msg.from_native("windows_dispatcher_MSG", address), 0xBFFF)
        msg.message = 0x0100
        self.assertIsNone(hotkey_msg.from_native(b"windows_generic_MSG", address))
        self.assertIsNone(hotkey_msg.read(1))

    def test_source_only_imports_sys_and_the_local_msg_reader(self):
        source = Path(hotkey_msg.__file__).read_text(encoding="utf-8")
        for name in ("SetWindowsHookEx", "WH_KEYBOARD_LL", "GetAsyncKeyState", "GetKeyState",
                     "RegisterRawInputDevices", "RegisterHotKey"):
            with self.subTest(name=name):
                self.assertNotIn(name, source)

        tree = ast.parse(source)
        read = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "read")
        local_nodes = set(ast.walk(read))
        imports = {node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))}
        self.assertEqual(len(imports), 2)
        for node in imports:
            self.assertIsInstance(node, ast.Import)
            self.assertEqual([alias.name for alias in node.names],
                             ["ctypes.wintypes"] if node in local_nodes else ["sys"])
            self.assertTrue(node in local_nodes or node in tree.body)
