"""E3FOCUS1: focus from injected reads. No test calls Windows; every DLL is a fake."""

import ast
import ctypes
import re
import struct
import unittest
from pathlib import Path
from unittest import mock

from jarvis import attn_focus as af

LIMIT = af.IDLE_LIMIT_MS
SECRET = "Gizli Firma A.S."


def boom():
    raise OSError(SECRET)


def calls(idle=0, locked=False, screen=5, age=LIMIT * 10):
    """A value is answered as it is; a function is used as the reader itself."""
    def reader(value):
        return value if callable(value) else lambda: value
    return af.FocusCalls(reader(idle), reader(locked), reader(screen), reader(age))


def focus(**kw):
    got = af.read_focus(calls(**kw))
    return got.state, got.reason


class FocusTest(unittest.TestCase):
    def test_neg_failed_read_is_unknown_not_away(self):
        away = {"idle": LIMIT * 2}  # every other signal says away
        for name, reason in (("locked", "lock_unreadable"), ("screen", "screen_unreadable"),
                             ("idle", "idle_unreadable"), ("age", "command_unreadable")):
            for bad in (None, boom, "1", 1.0, float("nan"), [], object()):
                with self.subTest(name=name, bad=repr(bad)[:20]):
                    self.assertEqual(focus(**{**away, name: bad}), ("unknown", reason))
        self.assertEqual(focus(**away), ("away", "idle"))

    def test_neg_wrong_exact_type_or_negative_is_unknown(self):
        self.assertEqual(focus(locked=1), ("unknown", "lock_unreadable"))
        self.assertEqual(focus(locked=0), ("unknown", "lock_unreadable"))
        self.assertEqual(focus(screen=True), ("unknown", "screen_unreadable"))
        self.assertEqual(focus(idle=True), ("unknown", "idle_unreadable"))
        self.assertEqual(focus(idle=-1), ("unknown", "idle_unreadable"))
        self.assertEqual(focus(idle=LIMIT, age=False), ("unknown", "command_unreadable"))
        self.assertEqual(focus(idle=LIMIT, age=-1), ("unknown", "command_unreadable"))

    def test_neg_screen_state_outside_the_closed_list_is_unknown(self):
        for screen in (-1, 0, 7, 8, 2**40):
            with self.subTest(screen=screen):
                self.assertEqual(focus(screen=screen), ("unknown", "screen_unreadable"))

    def test_neg_wrong_bundle_is_unknown(self):
        for bad in (None, {}, "x", af.FocusCalls):
            self.assertEqual(af.read_focus(bad), af.Focus("unknown", "bad_calls"))
        self.assertEqual(af.read_focus(af.FocusCalls(None, None, None, None)).state, "unknown")

    def test_neg_no_private_text_in_the_answer(self):
        self.assertNotIn(SECRET, repr(af.read_focus(calls(locked=boom))))

    def test_neg_no_window_title_or_process_name_is_read(self):
        tree = ast.parse(Path(af.__file__).read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))
                and isinstance(n.body[0], ast.Expr)}
        names, imports, dlls = set(), set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                names.add(node.value)
            elif isinstance(node, ast.Import):
                imports |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imports.add(node.module)
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_dll":
                dlls.add(node.args[0].value)
        self.assertEqual(imports, {"__future__", "ctypes", "struct", "collections.abc", "dataclasses",
                                   "typing", "jarvis.attn_plan"})
        self.assertEqual(dlls, {"wtsapi32", "shell32"})
        self.assertEqual({n for n in names if re.match(r"(WTS|SH|Get|Enum|Find|Open|Query)[A-Za-z]", n)},
                         {"WTSQuerySessionInformationW", "WTSFreeMemory", "SHQueryUserNotificationState"})
        self.assertFalse({"getattr", "windll", "oledll", "cdll", "CDLL", "OleDLL", "__import__", "eval",
                          "exec"} & names)

    def test_idle_limit(self):
        self.assertEqual(LIMIT, 300_000)
        self.assertEqual(focus(idle=0), ("active", "input"))
        self.assertEqual(focus(idle=LIMIT - 1), ("active", "input"))
        self.assertEqual(focus(idle=LIMIT), ("away", "idle"))

    def test_recent_window_command_counts_as_present(self):
        self.assertEqual(focus(idle=LIMIT, age=LIMIT - 1), ("active", "command"))
        self.assertEqual(focus(idle=LIMIT, age=LIMIT), ("away", "idle"))

    def test_screen_saver_counts_as_idle(self):
        self.assertEqual(focus(idle=0, screen=1), ("away", "idle"))
        self.assertEqual(focus(idle=0, screen=1, age=0), ("active", "command"))

    def test_locked_is_away(self):
        self.assertEqual(focus(locked=True), ("away", "locked"))
        self.assertEqual(focus(locked=True, idle=0, age=0, screen=2), ("away", "locked"))

    def test_fullscreen_is_meeting(self):
        for screen in (2, 3, 4):
            for idle in (0, LIMIT * 2):
                with self.subTest(screen=screen, idle=idle):
                    self.assertEqual(focus(screen=screen, idle=idle), ("meeting", "fullscreen"))
        for screen in (5, 6):
            self.assertEqual(focus(screen=screen), ("active", "input"))


class Func:
    """A fake DLL function: takes argtypes/restype like a real one."""

    def __init__(self, body):
        self.body = body

    def __call__(self, *args):
        return self.body(*args)


class FakeWts:
    def __init__(self, level=1, session=4, flags=1, ok=1, size=232, null=False):
        raw = struct.pack("<I4xIII", level, session, 0, flags) + SECRET.encode("utf-16-le")
        self.buffer = ctypes.create_string_buffer(raw, 232)
        self.asked, self.freed = [], []

        def query(server, sid, info, data, length):
            self.asked.append((server, sid, info))
            data._obj.value = None if null else ctypes.addressof(self.buffer)
            length._obj.value = size
            return ok
        self.WTSQuerySessionInformationW = Func(query)
        self.WTSFreeMemory = Func(lambda data: self.freed.append(data.value))


class FakeShell:
    def __init__(self, state, hresult=0):
        def query(out):
            out._obj.value = state
            return hresult
        self.SHQueryUserNotificationState = Func(query)


class ReaderTest(unittest.TestCase):
    def test_neg_lock_read_failures_are_none(self):
        for name, fake in (("call failed", FakeWts(ok=0)), ("no buffer", FakeWts(null=True)),
                           ("short buffer", FakeWts(size=19)), ("other level", FakeWts(level=2)),
                           ("service session", FakeWts(session=0)), ("unknown flag", FakeWts(flags=0xFFFFFFFF)),
                           ("no such function", object())):
            with self.subTest(name):
                self.assertIsNone(af.read_locked(fake))

    def test_neg_null_buffer_is_neither_read_nor_freed(self):
        fake = FakeWts(null=True)
        with mock.patch.object(af.ctypes, "string_at", side_effect=AssertionError) as read:
            self.assertIsNone(af.read_locked(fake))
        read.assert_not_called()
        self.assertEqual(fake.freed, [])

    def test_neg_only_the_head_before_the_names_is_read(self):
        with mock.patch.object(af.ctypes, "string_at", wraps=ctypes.string_at) as read:
            self.assertIs(af.read_locked(FakeWts()), False)
        self.assertEqual([c.args[1] for c in read.call_args_list], [20])

    def test_neg_string_at_is_the_only_way_to_foreign_memory(self):
        """POLISH E3FOCUS1 F5: a second reader (wstring_at, cast, from_address) could take the names behind the head."""
        tree = ast.parse(Path(af.__file__).read_text(encoding="utf-8"))
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id == "ctypes"}
        self.assertLessEqual(used, {"POINTER", "WinDLL", "byref", "c_int", "c_int32", "c_uint32", "c_void_p",
                                    "string_at"})
        self.assertFalse([node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                          and node.module == "ctypes"])
        self.assertEqual([node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                          and node.attr in ("contents", "from_address", "from_buffer", "string_at")], ["string_at"])

    def test_lock_flag_and_buffer_is_freed(self):
        for flags, want in ((0, True), (1, False)):
            fake = FakeWts(flags=flags, size=20)
            self.assertIs(af.read_locked(fake), want)
            self.assertEqual(fake.asked, [(None, 0xFFFFFFFF, 25)])
            self.assertEqual(fake.freed, [ctypes.addressof(fake.buffer)])
        short = FakeWts(size=19)
        af.read_locked(short)
        self.assertEqual(len(short.freed), 1)

    def test_notification_state(self):
        self.assertEqual(af.read_notification_state(FakeShell(2)), 2)
        self.assertIsNone(af.read_notification_state(FakeShell(5, hresult=-2147467259)))
        self.assertIsNone(af.read_notification_state(object()))

    def test_real_dll_is_loaded_by_name_and_a_missing_one_is_none(self):
        with mock.patch.object(af, "_dll", side_effect=[FakeWts(flags=0), FakeShell(3)]) as load:
            self.assertIs(af.read_locked(), True)
            self.assertEqual(af.read_notification_state(), 3)
        self.assertEqual([c.args for c in load.call_args_list], [("wtsapi32",), ("shell32",)])
        with mock.patch.object(af, "_dll", side_effect=OSError(SECRET)):
            self.assertIsNone(af.read_locked())
            self.assertIsNone(af.read_notification_state())


if __name__ == "__main__":
    unittest.main()
