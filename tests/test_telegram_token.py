"""TGTOKEN1: the Telegram bot token from Windows Credential Manager, through fake readers only.

No test touches the real credential store: setUp replaces the default reader with a mock
that every test (but the one that swaps in its own recorder) asserts was never called.
"""

import ast
import contextlib
import copy
import copyreg
import dataclasses
import inspect
import io
import json
import pathlib
import pickle
import unittest
from unittest import mock

from jarvis import telegram_token
from jarvis.telegram_token import TARGET, Refused, Token, decode_blob, read_token, well_formed
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = ROOT / "jarvis" / "telegram_token.py"
SECRET = "987654321:" + "Zx9_-Qw" * 4  # 38 chars, well formed
REASONS = ("not_windows", "missing", "malformed", "read_error")


def forms(obj):
    """Every text form a log line, f-string or container repr could take."""
    return [repr(obj), str(obj), format(obj, ""), f"{obj!s:>50}", "%s" % (obj,),
            "%r" % (obj,), f"{obj}", f"{obj!r}", f"{obj!s}", str([obj]), repr({"k": obj})]


class _Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(telegram_token, "_cred_read",
                                    side_effect=AssertionError("real store touched"))
        self.real_reader = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.assertEqual(self.real_reader.call_count, 0)

    def refused(self, raw, reason):
        result = read_token(lambda target: raw)
        self.assertEqual(result, Refused(reason))
        if type(raw) is str and len(raw) >= 2:
            for text in forms(result):
                self.assertFalse(raw in text, "input leaked into a refusal form")


class ReadTokenTests(_Base):
    def test_target_and_well_formed_token(self):
        seen = []
        result = read_token(lambda target: seen.append(target) or SECRET)
        self.assertEqual(TARGET, "telegram-bot")
        self.assertEqual(seen, [TARGET])
        self.assertIsInstance(result, Token)
        self.assertTrue(result.value() == SECRET)

    def test_token_is_frozen(self):
        token = read_token(lambda target: SECRET)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            token._value = "x"

    def test_bounds(self):
        tail = "a" * 100
        for size, ok in ((29, False), (30, True), (100, True), (101, False)):
            raw = "12:" + tail[: size - 3]
            with self.subTest(size=size):
                self.assertEqual(len(raw), size)
                self.assertEqual(isinstance(read_token(lambda target: raw), Token), ok)

    def test_none_is_missing(self):
        self.refused(None, "missing")

    def test_raising_reader_is_read_error_without_value(self):
        def reader(target):
            raise RuntimeError("boom " + SECRET)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = read_token(reader)
        self.assertEqual(result, Refused("read_error"))
        self.assertEqual(dataclasses.astuple(result), ("read_error",))
        for text in forms(result) + [out.getvalue(), err.getvalue()]:
            self.assertFalse(SECRET in text, "value leaked from the reader error")

    def test_not_windows_skips_default_reader(self):
        with mock.patch.object(telegram_token.sys, "platform", "linux"):
            self.assertEqual(read_token(), Refused("not_windows"))

    def test_windows_uses_default_reader_with_target(self):
        recorder = mock.Mock(return_value=SECRET)
        with mock.patch.object(telegram_token.sys, "platform", "win32"), \
                mock.patch.object(telegram_token, "_cred_read", recorder):
            result = read_token()
        recorder.assert_called_once_with(TARGET)
        self.assertTrue(result.value() == SECRET)

    def test_no_module_state_keeps_the_value(self):
        read_token(lambda target: SECRET)
        for value in vars(telegram_token).values():
            self.assertFalse(isinstance(value, str) and SECRET in value)


class MalformedTests(_Base):
    def test_named_bad_inputs(self):
        cases = {
            "bytes": SECRET.encode(), "one_mb": "1" * 1_000_000 + ":a", "nul": "\x00",
            "nul_inside": SECRET[:20] + "\x00" + SECRET[21:], "spaces": " " * 40,
            "space_inside": SECRET[:20] + " " + SECRET[21:], "lead_space": " " + SECRET,
            "trail_space": SECRET + " ", "trail_newline": SECRET + "\n",
            "fullwidth_digits": "９８７" + SECRET[3:],
            "arabic_digits": "٩٨٧" + SECRET[3:],
            "non_ascii": SECRET[:-1] + "é", "empty": "", "no_digits": ":" + "a" * 40,
            "empty_tail": "1" * 35 + ":", "two_colons": SECRET[:20] + ":" + SECRET[21:],
            "letters_before_colon": "a" + SECRET, "no_colon": "1" * 40,
            "str_subclass": type("S", (str,), {})(SECRET), "int": 123, "list": [SECRET],
        }
        for name, raw in cases.items():
            with self.subTest(case=name):
                self.refused(raw, "malformed")

    def test_hostile_text_alone_and_inside_a_token(self):
        each(self, HOSTILE_TEXT, lambda h: self.refused(h, "malformed"))
        each(self, HOSTILE_TEXT, lambda h: self.refused(SECRET[:30] + h, "malformed"))

    def test_hostile_numbers(self):
        each(self, HOSTILE_NUMBERS,
             lambda v: self.refused(v, "missing" if v is None else "malformed"))

    def test_hostile_objects_never_raise(self):
        class Bomb:
            def __len__(self):
                raise RuntimeError(SECRET)

            __bool__ = __eq__ = __str__ = __hash__ = __len__

        self.refused(Bomb(), "malformed")
        self.assertFalse(well_formed(Bomb()))
        self.assertEqual(decode_blob(Bomb()), "")


class LeakScanTests(_Base):
    def test_token_forms_are_masked(self):
        token = read_token(lambda target: SECRET)
        for text in forms(token) + [format(token, ">50"), f"{token:x<9}"]:
            self.assertFalse(SECRET in text, "value leaked into a Token form")
            self.assertFalse(SECRET[11:] in text, "value tail leaked into a Token form")
        self.assertEqual(repr(token), "Token(****)")
        self.assertEqual(str(token), "Token(****)")

    def test_every_refusal_form_is_input_free(self):
        for reason in REASONS:
            for text in forms(Refused(reason)):
                self.assertFalse(SECRET in text)
                self.assertFalse(SECRET[11:] in text)


@dataclasses.dataclass
class _Record:
    """An enclosing record of the kind jarvis/ feeds to asdict() and json.dumps."""

    name: str
    token: object
    extra: list


class SerializeTests(_Base):
    """TGTOKEN1FIX: no generic serializer or introspection path reaches the value."""

    def setUp(self):
        super().setUp()
        self.token = read_token(lambda target: SECRET)
        self.record = _Record("bot", self.token, [self.token, {"t": self.token}])

    def assert_no_value(self, obj):
        text = repr(obj) + str(obj)
        self.assertFalse(SECRET in text or SECRET[11:] in text, "value leaked")

    def test_asdict_and_astuple_of_enclosing_record(self):
        for out in (dataclasses.asdict(self.record), dataclasses.astuple(self.record)):
            self.assert_no_value(out)
            self.assertNotIn(SECRET, json.dumps(out, default=str))
            with self.assertRaises(TypeError):
                json.dumps(out)
        self.assertIs(dataclasses.asdict(self.record)["token"], self.token)

    def test_json_defaults_never_reach_the_value(self):
        data = dataclasses.asdict(self.record)
        for default in (str, repr, format):
            self.assertNotIn(SECRET, json.dumps(data, default=default))
        for default in (vars, lambda o: o.__dict__):
            with self.assertRaises((TypeError, AttributeError)):
                json.dumps(data, default=default)

    def test_token_is_not_a_dataclass(self):
        self.assertFalse(dataclasses.is_dataclass(self.token))
        for call in (dataclasses.asdict, dataclasses.astuple, dataclasses.fields,
                     dataclasses.replace):
            with self.subTest(call=call.__name__), self.assertRaises(TypeError):
                call(self.token)

    def test_vars_and_dict_refused(self):
        with self.assertRaises(TypeError):
            vars(self.token)
        with self.assertRaises(AttributeError):
            self.token.__dict__

    def test_pickle_refused_every_protocol(self):
        for proto in range(pickle.HIGHEST_PROTOCOL + 1):
            for obj in (self.token, self.record, [self.token]):
                with self.subTest(proto=proto, obj=type(obj).__name__), \
                        self.assertRaises(TypeError):
                    pickle.dumps(obj, protocol=proto)
        for name in ("__reduce__", "__reduce_ex__", "__getstate__"):
            with self.subTest(name=name), self.assertRaises(TypeError):
                getattr(self.token, name)(2)
        with self.assertRaises(TypeError):
            copyreg._reduce_ex(self.token, 1)

    def test_copies_are_the_same_object(self):
        self.assertIs(copy.copy(self.token), self.token)
        self.assertIs(copy.deepcopy(self.token), self.token)
        self.assertIs(copy.deepcopy(self.record).token, self.token)

    def test_attribute_walk_finds_no_value(self):
        for name, value in inspect.getmembers(self.token):
            with self.subTest(name=name):
                self.assertFalse(isinstance(value, str) and SECRET in value)
                self.assert_no_value(value)

    def test_set_and_delete_refused(self):
        for action in (lambda: setattr(self.token, "_read", None),
                       lambda: setattr(self.token, "new", 1),
                       lambda: delattr(self.token, "_read"),
                       lambda: self.token.__init__("x")):
            with self.assertRaises(dataclasses.FrozenInstanceError):
                action()
        self.assertTrue(self.token.value() == SECRET)


class DecodeBlobTests(_Base):
    def test_utf16le_and_utf8_blobs(self):
        self.assertTrue(decode_blob(SECRET.encode("utf-16-le")) == SECRET)
        self.assertTrue(decode_blob(SECRET.encode("utf-8")) == SECRET)

    def test_bad_blobs_are_refused_downstream(self):
        for blob in (b"", b"\x00", b"\xff", b"\xff\xfe\xfd", b"\x00" * 80, bytearray(b"ab"),
                     SECRET, None, 7):
            with self.subTest(blob=type(blob).__name__):
                text = decode_blob(blob)
                self.assertIs(type(text), str)
                self.assertFalse(well_formed(text))


class StaticTests(unittest.TestCase):
    def setUp(self):
        self.text = SOURCE.read_text(encoding="utf-8")
        self.tree = ast.parse(self.text)

    def test_imports_are_local_only(self):
        names = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module)
        self.assertLessEqual(names, {"ctypes", "dataclasses", "re", "sys"})

    def test_no_file_write_output_or_environment(self):
        banned_calls = {"open", "print", "exec", "eval", "write", "write_text", "write_bytes",
                        "getenv", "putenv"}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                self.assertNotIn(name, banned_calls)
        for word in ("environ", "getenv", "socket", "urllib", "http", "logging", "subprocess"):
            self.assertNotIn(word, self.text)

    def test_credential_api_only_in_this_module(self):
        users = [p.relative_to(ROOT).as_posix() for p in (ROOT / "jarvis").rglob("*.py")
                 if "CredReadW" in p.read_text(encoding="utf-8", errors="replace")]
        self.assertEqual(users, ["jarvis/telegram_token.py"])


if __name__ == "__main__":
    unittest.main()
