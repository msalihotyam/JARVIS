"""STRICTIN1: shared strict-input helpers refuse wrong types, ranges and hostile JSON."""

from __future__ import annotations

import ast
import dataclasses
import re
import sys
import threading
import unittest
from pathlib import Path

from jarvis.strict_input import (
    MAX_DEPTH_CAP,
    Refused,
    exact_int,
    exact_keys,
    exact_str,
    finite_float,
    strict_json,
)
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

MODULE = Path(__file__).resolve().parents[1] / "jarvis" / "strict_input.py"
BIG = 2**53


class _IntSub(int):
    pass


class _FloatSub(float):
    pass


class _StrSub(str):
    pass


class _DictSub(dict):
    pass


class _BytesSub(bytes):
    pass


class ExactIntTests(unittest.TestCase):
    def test_accepts_exact_int_in_inclusive_range(self):
        self.assertEqual(exact_int(5, 0, 10), 5)
        self.assertEqual(exact_int(0, 0, 10), 0)
        self.assertEqual(exact_int(10, 0, 10), 10)
        self.assertEqual(exact_int(BIG, -BIG, BIG), BIG)

    def test_refuses_bool_float_str_and_subclass(self):
        self.assertEqual(exact_int(True, 0, 10), Refused("bool"))
        self.assertEqual(exact_int(1.0, 0, 10), Refused("type"))
        self.assertEqual(exact_int("1", 0, 10), Refused("type"))
        self.assertEqual(exact_int(None, 0, 10), Refused("type"))
        self.assertEqual(exact_int(_IntSub(1), 0, 10), Refused("subclass"))

    def test_refuses_out_of_range(self):
        self.assertEqual(exact_int(11, 0, 10), Refused("range"))
        self.assertEqual(exact_int(-1, 0, 10), Refused("range"))

    def test_bound_beyond_2_53_is_refused_at_call_time(self):
        self.assertEqual(exact_int(0, 0, BIG + 1), Refused("range"))
        self.assertEqual(exact_int(0, -BIG - 1, 0), Refused("range"))

    def test_bad_bounds_are_range(self):
        for lo, hi in ((5, 1), (True, 5), (0, 5.0), (None, 5), (0, _IntSub(5))):
            with self.subTest(lo=lo, hi=hi):
                self.assertEqual(exact_int(1, lo, hi), Refused("range"))

    def test_hostile_numbers_all_refused(self):
        each(self, HOSTILE_NUMBERS, lambda v: self.assertIsInstance(exact_int(v, -BIG, BIG), Refused))


class ExactStrTests(unittest.TestCase):
    def test_accepts_plain_text_up_to_max_len(self):
        self.assertEqual(exact_str("abc", 3), "abc")
        self.assertEqual(exact_str("", 0), "")
        self.assertEqual(exact_str("çğış İ", 10), "çğış İ")

    def test_refuses_c0_del_c1_controls(self):
        for text in ("\x00", "\x7f", "\x85", "a\tb", "a\nb", "\x9f"):
            with self.subTest(text=repr(text)):
                self.assertEqual(exact_str(text, 10), Refused("control"))

    def test_refuses_surrogates_as_utf8(self):
        for text in ("\ud800", "\udfff", "a\udc00b", "\ud83d\ude00"):
            with self.subTest(text=repr(text)):
                self.assertEqual(exact_str(text, 10), Refused("utf8"))
        self.assertEqual(exact_str("\U0001f600", 10), "\U0001f600")

    def test_refuses_over_length_type_and_subclass(self):
        self.assertEqual(exact_str("abcd", 3), Refused("size"))
        self.assertEqual(exact_str(_StrSub("a"), 3), Refused("subclass"))
        self.assertEqual(exact_str(b"a", 3), Refused("type"))
        self.assertEqual(exact_str(None, 3), Refused("type"))

    def test_bad_max_len_is_range(self):
        for max_len in (-1, True, BIG + 1, 3.0, None):
            with self.subTest(max_len=max_len):
                self.assertEqual(exact_str("a", max_len), Refused("range"))

    def test_pattern_is_full_match(self):
        self.assertEqual(exact_str("ab12", 10, r"[a-z]+\d+"), "ab12")
        self.assertEqual(exact_str("ab12", 10, re.compile(r"[a-z]+\d+")), "ab12")
        self.assertEqual(exact_str("ab12x", 10, r"[a-z]+\d+"), Refused("pattern"))
        self.assertEqual(exact_str("xab12", 10, r"[a-z]+\d"), Refused("pattern"))

    def test_bad_pattern_is_refused_not_raised(self):
        self.assertEqual(exact_str("a", 10, "("), Refused("pattern"))
        self.assertEqual(exact_str("a", 10, 1), Refused("pattern"))
        self.assertEqual(exact_str("a", 10, _StrSub("a")), Refused("pattern"))

    def test_hostile_text_never_raises_and_controls_are_refused(self):
        def check(text):
            result = exact_str(text, 200_000)
            controlled = any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in text)
            surrogate = any(0xD800 <= ord(c) <= 0xDFFF for c in text)
            want = Refused("control") if controlled else Refused("utf8") if surrogate else text
            self.assertEqual(result, want)

        each(self, HOSTILE_TEXT, check)


class FiniteFloatTests(unittest.TestCase):
    def test_accepts_float_and_converts_int(self):
        self.assertEqual(finite_float(1.5, 0.0, 2.0), 1.5)
        result = finite_float(2, 0, 10)
        self.assertIs(type(result), float)
        self.assertEqual(result, 2.0)
        self.assertEqual(finite_float(BIG, -1e300, 1e300), float(BIG))

    def test_refuses_non_finite(self):
        for v in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(v=v):
                self.assertEqual(finite_float(v, -1e300, 1e300), Refused("nan"))

    def test_refuses_bool_type_and_subclass(self):
        self.assertEqual(finite_float(True, 0.0, 2.0), Refused("bool"))
        self.assertEqual(finite_float("1", 0.0, 2.0), Refused("type"))
        self.assertEqual(finite_float(None, 0.0, 2.0), Refused("type"))
        self.assertEqual(finite_float(_FloatSub(1.0), 0.0, 2.0), Refused("subclass"))
        self.assertEqual(finite_float(_IntSub(1), 0.0, 2.0), Refused("subclass"))

    def test_refuses_unsafe_int_and_out_of_range(self):
        self.assertEqual(finite_float(BIG + 1, -1e300, 1e300), Refused("range"))
        self.assertEqual(finite_float(2.5, 0.0, 2.0), Refused("range"))
        self.assertEqual(finite_float(-0.1, 0.0, 2.0), Refused("range"))

    def test_bad_bounds_are_range(self):
        bad = ((float("nan"), 1.0), (0.0, float("inf")), (0, BIG + 1), (True, 1.0), (2.0, 1.0), ("0", 1.0))
        for lo, hi in bad:
            with self.subTest(lo=lo, hi=hi):
                self.assertEqual(finite_float(0.5, lo, hi), Refused("range"))

    def test_hostile_numbers_only_negative_zero_passes(self):
        def check(v):
            result = finite_float(v, -1.0, 1.0)
            if type(v) is float and v == 0.0:
                self.assertEqual(result, 0.0)
            else:
                self.assertIsInstance(result, Refused)

        each(self, HOSTILE_NUMBERS, check)


class ExactKeysTests(unittest.TestCase):
    def test_accepts_required_and_optional(self):
        d = {"a": 1, "b": 2}
        self.assertIs(exact_keys(d, ("a",), ("b",)), d)
        only_required = {"a": 1}
        self.assertIs(exact_keys(only_required, ["a"], {"b"}), only_required)
        self.assertIs(exact_keys(only_required, frozenset({"a"})), only_required)

    def test_refuses_missing_extra_and_non_str_keys(self):
        self.assertEqual(exact_keys({"b": 1}, ("a",), ("b",)), Refused("keys"))
        self.assertEqual(exact_keys({"a": 1, "c": 2}, ("a",), ("b",)), Refused("keys"))
        self.assertEqual(exact_keys({"a": 1, 2: 2}, ("a",), ("b",)), Refused("keys"))
        self.assertEqual(exact_keys({"a": 1, _StrSub("b"): 2}, ("a",), ("b",)), Refused("keys"))

    def test_non_str_dict_key_reaches_dict_key_check(self):
        # Control: these key lists pass _names, so each refusal below comes from d's keys.
        ok = {"a": 1}
        self.assertIs(exact_keys(ok, ("a",), ("b",)), ok)
        for bad in (2, True, None, 1.5, b"b", ("b",), _StrSub("b")):
            with self.subTest(key=bad):
                self.assertEqual(exact_keys({"a": 1, bad: 2}, ("a",), ("b",)), Refused("keys"))
        # str subclass only, no exact str: only the dict-key type check can refuse it.
        self.assertEqual(exact_keys({_StrSub("a"): 1}, ("a",), ("b",)), Refused("keys"))

    def test_refuses_dict_subclass_and_non_dict(self):
        self.assertEqual(exact_keys(_DictSub(a=1), ("a",)), Refused("subclass"))
        self.assertEqual(exact_keys([("a", 1)], ("a",)), Refused("type"))
        self.assertEqual(exact_keys(None, ("a",)), Refused("type"))

    def test_bad_key_lists_are_refused(self):
        self.assertEqual(exact_keys({"a": 1}, "a"), Refused("keys"))
        self.assertEqual(exact_keys({"a": 1}, ("a", 1)), Refused("keys"))
        self.assertEqual(exact_keys({"a": 1}, ("a",), "b"), Refused("keys"))
        self.assertEqual(exact_keys({"a": 1}, ("a",), (None,)), Refused("keys"))

    def _race(self, target, mutate, call):
        """Run call() many times while a thread mutates target; it must never raise."""
        stop = threading.Event()

        def churn():
            i = 0
            while not stop.is_set():
                mutate(target, i)
                i += 1

        old = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        worker = threading.Thread(target=churn, daemon=True)
        worker.start()
        try:
            for _ in range(3000):
                result = call()
                self.assertTrue(type(result) is dict or result == Refused("keys"), repr(result)[:80])
        finally:
            stop.set()
            worker.join()
            sys.setswitchinterval(old)

    @staticmethod
    def _grow_shrink(target, i):
        key = f"k{i % 64}"
        if isinstance(target, dict):
            target[key] = i
            if len(target) > 32:
                target.clear()
                target["a"] = 0
        elif isinstance(target, set):
            target.add(key)
            if len(target) > 32:
                target.clear()
        else:
            target.append(key)
            if len(target) > 32:
                del target[1:]

    def test_dict_mutated_by_another_thread_never_raises(self):
        d = {"a": 0}
        self._race(d, self._grow_shrink, lambda: exact_keys(d, ("a",), ()))

    def test_required_list_mutated_by_another_thread_never_raises(self):
        req = ["a"]
        self._race(req, self._grow_shrink, lambda: exact_keys({"a": 1}, req))

    def test_optional_set_mutated_by_another_thread_never_raises(self):
        opt = set()
        self._race(opt, self._grow_shrink, lambda: exact_keys({"a": 1}, ("a",), opt))


def _nest(depth: int) -> bytes:
    return (b"[" * depth) + (b"]" * depth)


class StrictJsonTests(unittest.TestCase):
    def test_accepts_plain_document(self):
        self.assertEqual(strict_json(b'{"a": [1, 2.5, "x", null, true]}', 100), {"a": [1, 2.5, "x", None, True]})
        self.assertEqual(strict_json(b"[1]", 3), [1])

    def test_size_is_checked_before_decoding(self):
        payload = b"\xef\xbb\xbf\xff\xfe"  # would be "bom" and "utf8" if decoded
        self.assertEqual(strict_json(payload, len(payload) - 1), Refused("size"))
        self.assertEqual(strict_json(b"[1] ", 3), Refused("size"))

    def test_bom_and_bad_utf8(self):
        self.assertEqual(strict_json(b"\xef\xbb\xbf{}", 100), Refused("bom"))
        self.assertEqual(strict_json(b'"\xff"', 100), Refused("utf8"))
        self.assertEqual(strict_json(b'"\xed\xa0\x80"', 100), Refused("utf8"))  # encoded surrogate
        self.assertEqual(strict_json("{}".encode("utf-16"), 100), Refused("utf8"))

    def test_lone_surrogate_escapes_are_utf8(self):
        for doc in (
            rb'"\ud800"',
            rb'"\udc00"',
            rb'"\udc00\ud800"',
            rb'"\uD800"',
            rb'"a\udfffb"',
            rb'{"\ud800": 1}',
            rb'{"a": {"b": "\ud800"}}',
            rb'[1, ["\ud800"]]',
        ):
            with self.subTest(doc=doc):
                self.assertEqual(strict_json(doc, 100), Refused("utf8"))

    def test_valid_pair_and_escaped_backslash_pass(self):
        self.assertEqual(strict_json(rb'"\ud83d\ude00"', 100), "\U0001f600")
        self.assertEqual(strict_json(rb'"\\ud800"', 100), "\\ud800")
        self.assertEqual(strict_json(rb'{"\ud83d\ude00": "\\udc00"}', 100), {"\U0001f600": "\\udc00"})

    def test_duplicate_keys_at_any_depth(self):
        for doc in (b'{"a":1,"a":2}', b'{"x":{"a":1,"a":2}}', b'[[{"a":1,"b":{"c":1,"c":1}}]]'):
            with self.subTest(doc=doc):
                self.assertEqual(strict_json(doc, 100), Refused("duplicate"))

    def test_nan_infinity_and_overflow(self):
        for doc in (b"[NaN]", b"Infinity", b"-Infinity", b"1e400", b'{"a": [-1e400]}'):
            with self.subTest(doc=doc):
                self.assertEqual(strict_json(doc, 100), Refused("nan"))

    def test_depth_cap(self):
        self.assertNotIsInstance(strict_json(_nest(32), 1000), Refused)
        self.assertEqual(strict_json(_nest(33), 1000), Refused("depth"))
        self.assertEqual(strict_json(b'{"a":' * 33 + b"1" + b"}" * 33, 1000), Refused("depth"))
        bomb = deep_json().encode("ascii")
        self.assertEqual(strict_json(bomb, len(bomb)), Refused("depth"))
        self.assertEqual(strict_json(_nest(3), 100, max_depth=2), Refused("depth"))

    def test_brackets_inside_strings_do_not_count(self):
        doc = b'["' + b"[" * 40 + b'"]'
        self.assertEqual(strict_json(doc, 100), ["[" * 40])
        escaped = b'["\\"' + b"[" * 40 + b'", "\\\\"]'
        self.assertEqual(strict_json(escaped, 100), ['"' + "[" * 40, "\\"])

    def test_type_and_subclass(self):
        for data in ("{}", bytearray(b"{}"), memoryview(b"{}"), None):
            with self.subTest(data=type(data).__name__):
                self.assertEqual(strict_json(data, 100), Refused("type"))
        self.assertEqual(strict_json(_BytesSub(b"{}"), 100), Refused("subclass"))

    def test_other_parse_errors_are_json(self):
        for doc in (b"", b"{", b"[1,]", b"{'a': 1}", b"1" + b"0" * 5000):
            with self.subTest(doc=doc[:20]):
                self.assertEqual(strict_json(doc, 10_000), Refused("json"))

    def test_bad_limits_are_range(self):
        for max_bytes, max_depth in ((-1, 32), (True, 32), (BIG + 1, 32), (10, 0), (10, MAX_DEPTH_CAP + 1), (10, True)):
            with self.subTest(max_bytes=max_bytes, max_depth=max_depth):
                self.assertEqual(strict_json(b"[]", max_bytes, max_depth), Refused("range"))

    def test_hostile_json_corpus(self):
        refused = {HOSTILE_JSON[0]: "duplicate", "1e400": "nan", "NaN": "nan", "Infinity": "nan", "-Infinity": "nan"}

        def check(text):
            result = strict_json(text.encode("utf-8"), 10_000)
            if text in refused:
                self.assertEqual(result, Refused(refused[text]))
            else:
                self.assertNotIsInstance(result, Refused)

        each(self, HOSTILE_JSON, check)


class _Touched(BaseException):
    """BaseException so a module-level `except Exception` cannot hide a touch."""


def _boom(*_args, **_kwargs):
    raise _Touched()


class _Hostile:
    __eq__ = __ne__ = __lt__ = __le__ = __gt__ = __ge__ = _boom
    __hash__ = __len__ = __iter__ = __bool__ = __contains__ = _boom
    __index__ = __int__ = __float__ = _boom

    @property
    def __class__(self):
        raise _Touched()


class _HostileInt(int):
    __eq__ = __ne__ = __lt__ = __le__ = __gt__ = __ge__ = __hash__ = __index__ = _boom


class _HostileFloat(float):
    __eq__ = __ne__ = __lt__ = __le__ = __gt__ = __ge__ = __hash__ = _boom


class _HostileStr(str):
    __eq__ = __ne__ = __len__ = __iter__ = __getitem__ = _boom
    __hash__ = str.__hash__  # usable as a dict key; equality still explodes


class _HostileDict(dict):
    __iter__ = __len__ = __contains__ = keys = items = _boom


class _HostileBytes(bytes):
    __len__ = __getitem__ = startswith = decode = _boom


HOSTILES = (_Hostile(), _HostileInt(1), _HostileFloat(1.0), _HostileStr("a"), _HostileDict(a=1), _HostileBytes(b"[]"))


class HostileObjectTests(unittest.TestCase):
    """Every argument position refuses hostile objects without touching their dunders."""

    def test_no_function_raises_or_touches_hostile_arguments(self):
        def calls(h):
            return (
                lambda: exact_int(h, 0, 1), lambda: exact_int(0, h, 1), lambda: exact_int(0, 0, h),
                lambda: exact_str(h, 5), lambda: exact_str("a", h), lambda: exact_str("a", 5, h),
                lambda: finite_float(h, 0.0, 1.0), lambda: finite_float(0.0, h, 1.0),
                lambda: finite_float(0.0, 0.0, h),
                lambda: exact_keys(h, ("a",)), lambda: exact_keys({"a": 1}, h),
                lambda: exact_keys({"a": 1}, ("a",), h), lambda: exact_keys({"a": 1}, [h]),
                lambda: strict_json(h, 10), lambda: strict_json(b"[]", h), lambda: strict_json(b"[]", 10, h),
            )

        for h in HOSTILES:
            for i, call in enumerate(calls(h)):
                with self.subTest(hostile=type(h).__name__, call=i):
                    self.assertIsInstance(call(), Refused)

    def test_hostile_str_key_is_refused_without_equality(self):
        self.assertEqual(exact_keys({_HostileStr("a"): 1}, ("a",)), Refused("keys"))

    def test_refused_is_frozen(self):
        r = Refused("type")
        self.assertEqual(r, Refused("type"))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            r.reason = "x"


class StaticModuleTests(unittest.TestCase):
    ALLOWED = {"__future__", "dataclasses", "json", "math", "re"}
    BANNED_NAMES = {"open", "print", "eval", "exec", "compile", "__import__", "input"}

    def test_imports_only_stdlib_and_no_io(self):
        tree = ast.parse(MODULE.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                imported.add((node.module or "").split(".")[0])
            elif isinstance(node, ast.Name):
                self.assertNotIn(node.id, self.BANNED_NAMES)
            elif isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, {"open", "system", "popen"})
        self.assertLessEqual(imported, self.ALLOWED)
        self.assertLessEqual(imported - {"__future__"}, set(sys.stdlib_module_names))
        for banned in ("os", "socket", "jarvis", "logging", "subprocess", "io", "pathlib"):
            self.assertNotIn(banned, imported)
