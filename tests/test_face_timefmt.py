"""FACETIME1B: the Turkish time phrases the window shows (jarvis/face/timefmt.py), exact outputs.

Fixed epochs only; the wall clock is never read. N = 2026-01-01 00:00 UTC (Thursday), 03:00 at tz 180.
"""
import ast
import math
import unittest
from decimal import Decimal
from enum import IntEnum
from fractions import Fraction
from pathlib import Path

from jarvis.face import timefmt
from jarvis.face.timefmt import age, ago, clock, day_clock, elapsed, left
from tests.adversarial import HOSTILE_NUMBERS, each

N = 1767225600
H, D = 3600, 86400
MID = N - 3 * H  # local (tz 180) midnight starting 2026-01-01
SOURCE = Path(timefmt.__file__).read_text(encoding="utf-8")


class _Str(str):
    pass


def _boom(*_):
    raise ZeroDivisionError("operator ran")


_OPS = ("__ge__", "__le__", "__lt__", "__gt__", "__eq__", "__ne__", "__sub__", "__rsub__", "__add__", "__radd__",
        "__mul__", "__floordiv__", "__mod__", "__divmod__", "__floor__", "__int__", "__float__", "__index__", "__bool__")
_HostileInt = type("_HostileInt", (int,), {**dict.fromkeys(_OPS, _boom), "__hash__": int.__hash__})
_HostileFloat = type("_HostileFloat", (float,), {**dict.fromkeys(_OPS, _boom), "__hash__": float.__hash__})
_PlainInt = type("_PlainInt", (int,), {})
_PlainFloat = type("_PlainFloat", (float,), {})
_Level = IntEnum("_Level", {"ONE": 1, "SIXTY": 60})


class _LiarInt:  # isinstance(x, int) is True through __class__; type(x) is not
    __class__ = property(lambda _self: int)
    __ge__ = __le__ = __lt__ = __gt__ = __sub__ = __rsub__ = _boom


class _LiarFloat:
    __class__ = property(lambda _self: float)
    __ge__ = __le__ = __lt__ = __gt__ = __sub__ = __rsub__ = _boom


_EqTrue = type("_EqTrue", (type,), {"__eq__": lambda *_: True, "__hash__": type.__hash__})  # type(x) == int is True
_EqBoom = type("_EqBoom", (type,), {"__eq__": _boom, "__ne__": _boom, "__hash__": type.__hash__})
_MetaInt = _EqTrue("_MetaInt", (int,), {**dict.fromkeys(_OPS, _boom), "__hash__": int.__hash__})
_MetaFloat = _EqTrue("_MetaFloat", (float,), {**dict.fromkeys(_OPS, _boom), "__hash__": float.__hash__})
_MetaBoomInt = _EqBoom("_MetaBoomInt", (int,), {**dict.fromkeys(_OPS, _boom), "__hash__": int.__hash__})

# numeric look-alikes: each must be refused before any of its own operators (or its metaclass's) runs
SUBCLASSES = [_HostileInt(1), _HostileFloat(1.0), _PlainInt(1), _PlainFloat(1.0), _Level.ONE, _LiarInt(),
              _LiarFloat(), Decimal(1), Fraction(1), _MetaInt(1), _MetaFloat(1.0), _MetaBoomInt(1)]


# (call, expected): every branch edge of the spec
TABLE = [
    (lambda: ago(N, N), "az önce"),
    (lambda: ago(N - 59, N), "az önce"),
    (lambda: ago(N - 60, N), "1 dk önce"),
    (lambda: ago(N, N - 60), "az önce"),  # d = -60 is not < -60
    (lambda: ago(N, N - 61), ""),
    (lambda: ago(N - 90.5, N), "1 dk önce"),
    (lambda: ago(N - 3599, N), "59 dk önce"),
    (lambda: ago(N - 3600, N), "1 saat önce"),
    (lambda: ago(MID + D - 3601, MID + D), "1 saat önce"),  # crosses local midnight, d < 6 h
    (lambda: ago(MID + D + H - 21599, MID + D + H), "5 saat önce"),  # previous local day, d just under 6 h
    (lambda: ago(MID + D + H - 21600, MID + D + H), "dün"),  # previous local day, d = 6 h
    (lambda: ago(MID, MID + D - 1), "23 saat önce"),  # same local day, d >= 6 h
    (lambda: ago(MID, MID + 2 * D - 60), "dün"),  # one local day earlier, d ~ 48 h
    (lambda: ago(MID - H, MID + D + H), "2 gün önce"),
    (lambda: ago(N - 2 * H, N + 5 * H), "7 saat önce"),  # tz 180: same local day
    (lambda: ago(N - 2 * H, N + 5 * H, 0), "dün"),  # tz 0: midnight lies between
    (lambda: ago(N - 6 * D, N), "6 gün önce"),
    (lambda: ago(N - 7 * D + 1, N), "7 gün önce"),  # d < 7 days, calendar difference 7
    (lambda: ago(N - 7 * D, N), "25.12.2025"),
    (lambda: ago(0, N), "01.01.1970"),
    (lambda: ago(0, N, -720), "31.12.1969"),
    (lambda: left(N, N), "süresi doldu"),
    (lambda: left(N - 1, N), "süresi doldu"),
    (lambda: left(N + 0.5, N), "1 dk kaldı"),
    (lambda: left(N + 59, N), "1 dk kaldı"),
    (lambda: left(N + 120, N), "2 dk kaldı"),
    (lambda: left(N + 3599, N), "59 dk kaldı"),
    (lambda: left(N + 3600, N), "1 sa kaldı"),
    (lambda: left(N + 47 * H, N), "47 sa kaldı"),
    (lambda: left(N + 48 * H - 1, N), "47 sa kaldı"),
    (lambda: left(N + 48 * H, N), "2 gün kaldı"),
    (lambda: left(N + 10 * D - 1, N), "9 gün kaldı"),
    (lambda: clock(0), "03:00"),
    (lambda: clock(0, 0), "00:00"),
    (lambda: clock(0, -720), "12:00"),
    (lambda: clock(0, 840), "14:00"),
    (lambda: clock(0, 330), "05:30"),
    (lambda: clock(59.9), "03:00"),
    (lambda: clock(MID), "00:00"),
    (lambda: clock(MID - 1), "23:59"),
    (lambda: clock(4102444800), "03:00"),
    (lambda: day_clock(0), "Prş 03:00"),
    (lambda: day_clock(0, -720), "Çar 12:00"),
    (lambda: day_clock(MID - 1), "Çar 23:59"),
    (lambda: day_clock(MID + D), "Cum 00:00"),
    (lambda: day_clock(N + 2 * D), "Cmt 03:00"),
    (lambda: day_clock(N + 3 * D), "Paz 03:00"),
    (lambda: day_clock(N + 4 * D), "Pzt 03:00"),
    (lambda: day_clock(N + 5 * D), "Sal 03:00"),
    (lambda: day_clock(4102444800), "Cum 03:00"),
    (lambda: elapsed(0), "0:00"),
    (lambda: elapsed(-0.0), "0:00"),
    (lambda: elapsed(59.9), "0:59"),
    (lambda: elapsed(60), "1:00"),
    (lambda: elapsed(3599), "59:59"),
    (lambda: elapsed(3600), "1:00:00"),
    (lambda: elapsed(3661), "1:01:01"),
    (lambda: elapsed(8640000), "2400:00:00"),
    (lambda: age(0), "<1 dk"),
    (lambda: age(59), "<1 dk"),
    (lambda: age(60), "1 dk"),
    (lambda: age(3599), "59 dk"),
    (lambda: age(3600), "1 sa"),
    (lambda: age(3660), "1 sa 1 dk"),
    (lambda: age(7199), "1 sa 59 dk"),
    (lambda: age(8640000), "2400 sa"),
]

# Rule 6 for every parameter except tz; -0.0 is a valid zero, so it is left out of the hostile corpus here.
BAD = [v for v in HOSTILE_NUMBERS if not (isinstance(v, float) and v == 0)] + [-1, -0.5, _Str("1"), [], 1j]
BAD += SUBCLASSES
BAD_TS = BAD + [4102444801, 4102444800.5]
BAD_SPAN = BAD + [8640001, 8640000.5]
CALLS = [  # (name, call with the probed value in one non-tz position, extra out-of-range values)
    ("ago.then", lambda v: ago(v, N), BAD_TS),
    ("ago.now", lambda v: ago(N, v), BAD_TS),
    ("left.until", lambda v: left(v, N), BAD_TS),
    ("left.now", lambda v: left(N, v), BAD_TS),
    ("clock.ts", clock, BAD_TS),
    ("day_clock.ts", day_clock, BAD_TS),
    ("elapsed.seconds", elapsed, BAD_SPAN),
    ("age.seconds", age, BAD_SPAN),
]
BAD_TZ = [None, "60", _Str("60"), True, False, math.nan, math.inf, -math.inf, 10**400, -721, 841, 60.0, [],
          _HostileInt(60), _PlainInt(60), _Level.SIXTY, _LiarInt(), _HostileFloat(60.0)]
M = 4102444800  # the largest accepted timestamp
# each pair puts the out-of-range value next to its bound, so no other branch (d < -60, date text) can hide a lost bound
BOUND_PAIRS = [
    (lambda: ago(M + 1, M), ""), (lambda: ago(M + 0.5, M), ""), (lambda: ago(M, M + 1), ""),
    (lambda: ago(M, M + 0.5), ""), (lambda: ago(0, -1), ""), (lambda: ago(0, -0.5), ""),
    (lambda: ago(-1, 0), ""), (lambda: ago(-0.5, 0), ""),
    (lambda: left(M + 1, M), ""), (lambda: left(M, M + 1), ""), (lambda: left(0, -1), ""), (lambda: left(-1, 0), ""),
    (lambda: ago(M, M), "az önce"), (lambda: ago(0, 0), "az önce"), (lambda: left(M, M), "süresi doldu"),
    (lambda: left(0, 0), "süresi doldu"),
]
# names whose call or attribute would read the wall clock, the locale or the environment
CLOCK_NAMES = {"now", "utcnow", "today", "time", "time_ns", "monotonic", "perf_counter", "localtime", "gmtime",
               "fromtimestamp", "utcfromtimestamp", "astimezone", "tzname", "environ", "getenv", "getattr",
               "__import__", "import_module", "open", "locale", "setlocale", "eval", "exec", "vars", "globals",
               "__dict__", "__getattribute__", "attrgetter", "methodcaller"}


class TimefmtTableTests(unittest.TestCase):
    def test_exact_outputs_on_every_branch_edge(self) -> None:
        self.assertGreaterEqual(len(TABLE), 40)
        for i, (call, expected) in enumerate(TABLE):
            with self.subTest(i=i, expected=expected):
                self.assertEqual(call(), expected)


class TimefmtRefusalTests(unittest.TestCase):
    def test_bad_values_give_empty_text_and_never_raise(self) -> None:
        for name, call, values in CALLS:
            with self.subTest(param=name):
                each(self, values, lambda v, call=call: self.assertEqual(call(v), ""))

    def test_a_bad_tz_means_180(self) -> None:
        self.assertEqual(clock(0, None), "03:00")
        for call in (lambda tz: ago(MID - H, MID + D + H, tz), lambda tz: clock(N, tz),
                     lambda tz: day_clock(MID - 1, tz), lambda tz: ago(N - 2 * H, N + 5 * H, tz)):
            each(self, BAD_TZ, lambda tz, call=call: self.assertEqual(call(tz), call(180)))

    def test_numeric_subclasses_are_refused_before_their_operators_run(self) -> None:
        for name, call, _values in CALLS:
            with self.subTest(param=name):
                each(self, SUBCLASSES, lambda v, call=call: self.assertEqual(call(v), ""))
        for value in (_HostileInt(60), _LiarInt(), _Level.SIXTY, _MetaInt(60), _MetaBoomInt(60)):
            with self.subTest(tz=type(value).__name__):
                self.assertEqual(clock(0, value), "03:00")
                self.assertEqual(day_clock(0, value), "Prş 03:00")
                self.assertEqual(ago(0, N, value), "01.01.1970")

    def test_an_out_of_range_value_next_to_its_bound_still_gives_empty_text(self) -> None:
        for i, (call, expected) in enumerate(BOUND_PAIRS):
            with self.subTest(i=i, expected=expected):
                self.assertEqual(call(), expected)


class TimefmtStaticTests(unittest.TestCase):
    def test_imports_only_datetime_and_math_and_reads_no_clock_locale_or_environment(self) -> None:
        tree = ast.parse(SOURCE)
        modules = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        modules |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(modules, {"datetime", "math"})
        for banned in ("locale", "time.time", "environ", "getenv", "now(", "today(", "fromtimestamp",
                       "def heartbeat", "project_folders", "subprocess", "socket", "open("):
            self.assertNotIn(banned, SOURCE)

    def test_no_name_or_attribute_reaches_the_clock_locale_or_environment(self) -> None:
        # AST, not text: "datetime.now ()" or "datetime . now" still names the attribute now
        def names(source: str) -> set:
            tree = ast.parse(source)
            found = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            # a called bare name; "now" stays a fine parameter name
            found |= {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            found |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            return found | {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}

        self.assertEqual(names(SOURCE) & CLOCK_NAMES, set())
        for probe in ("datetime.now ()", "datetime . today()", "x = getattr(datetime, 'now')", "from time import time",
                      "vars(datetime)['now']()", "datetime.__dict__['today']", "from datetime import datetime as d\nd.now()"):
            with self.subTest(probe=probe):
                self.assertTrue(names(probe) & CLOCK_NAMES, probe)
