"""Shared strict-input checks (STRICTIN1): exact types, bounds and strict JSON.

Pure stdlib, no I/O, no logging, no other jarvis import. No function raises:
every failure is a ``Refused(reason)`` with a short machine reason. Arguments
are type-checked with ``type(x) is ...`` before any comparison, hash or len, so
objects with hostile ``__eq__`` / ``__hash__`` / ``__class__`` are refused first.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

SAFE_INT = 2**53  # bounds and int->float conversions stay within +-2**53
MAX_DEPTH_CAP = 64  # strict_json never allows deeper nesting, whatever the caller asks
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SURROGATE = re.compile(r"[\ud800-\udfff]")  # never encodable as UTF-8
_BOM = b"\xef\xbb\xbf"
_JSON_TOKEN = re.compile(r'[\[\]{}"\\]')


@dataclass(frozen=True)
class Refused:
    """A refusal; ``reason`` is a short machine word (see each function)."""

    reason: str


def _int_type(v: object) -> str | None:
    """None when v is an exact int, else the refusal reason."""
    t = type(v)
    if t is int:
        return None
    if t is bool:
        return "bool"
    if issubclass(t, int):
        return "subclass"
    return "type"


def _safe_int(v: object) -> bool:
    return type(v) is int and -SAFE_INT <= v <= SAFE_INT


def exact_int(v: object, lo: int, hi: int) -> int | Refused:
    """Return v when it is an exact int with lo <= v <= hi.

    Refusals: "range" (lo/hi not exact ints within +-2**53, lo > hi, or v out
    of [lo, hi]); "bool" (v is True/False); "subclass" (int subclass);
    "type" (anything else).
    """
    if not (_safe_int(lo) and _safe_int(hi) and lo <= hi):
        return Refused("range")
    reason = _int_type(v)
    if reason is not None:
        return Refused(reason)
    if not lo <= v <= hi:
        return Refused("range")
    return v


def exact_str(v: object, max_len: int, pattern: str | None = None) -> str | Refused:
    """Return v when it is an exact str of at most max_len characters.

    Refusals: "range" (max_len not an exact int in 0..2**53); "pattern"
    (pattern is not None/str/re.Pattern, does not compile, or v does not
    fully match it);
    "subclass" (str subclass); "type" (not a str); "size" (len(v) > max_len);
    "control" (any C0 control including tab/CR/LF, DEL, or C1 control);
    "utf8" (any surrogate code point U+D800..U+DFFF).
    """
    if not (_safe_int(max_len) and max_len >= 0):
        return Refused("range")
    if pattern is not None and type(pattern) not in (str, re.Pattern):
        return Refused("pattern")
    t = type(v)
    if t is not str:
        return Refused("subclass" if issubclass(t, str) else "type")
    if len(v) > max_len:
        return Refused("size")
    if _CONTROL.search(v):
        return Refused("control")
    if _SURROGATE.search(v):
        return Refused("utf8")
    if pattern is not None:
        try:
            matched = re.fullmatch(pattern, v)
        except Exception:  # bad caller pattern (re.error, OverflowError, ...)
            return Refused("pattern")
        if matched is None:
            return Refused("pattern")
    return v


def _bound(b: object) -> bool:
    if type(b) is int:
        return -SAFE_INT <= b <= SAFE_INT
    return type(b) is float and math.isfinite(b)


def finite_float(v: object, lo: float, hi: float) -> float | Refused:
    """Return v as a float when it is a finite int/float with lo <= v <= hi.

    Refusals: "range" (lo/hi not finite floats or ints within +-2**53,
    lo > hi, an int v with abs > 2**53, or v out of [lo, hi]); "bool"
    (True/False); "subclass" (int or float subclass); "nan" (NaN, +inf or
    -inf); "type" (anything else).
    """
    if not (_bound(lo) and _bound(hi) and lo <= hi):
        return Refused("range")
    t = type(v)
    if t is int:
        if not -SAFE_INT <= v <= SAFE_INT:
            return Refused("range")
        v = float(v)
    elif t is float:
        if not math.isfinite(v):
            return Refused("nan")
    elif t is bool:
        return Refused("bool")
    elif issubclass(t, (int, float)):
        return Refused("subclass")
    else:
        return Refused("type")
    if not lo <= v <= hi:
        return Refused("range")
    return v


def _names(keys: object) -> frozenset[str] | None:
    """Caller key list as a set; None unless a tuple/list/set/frozenset of exact strs."""
    if type(keys) not in (tuple, list, set, frozenset):
        return None
    snap = tuple(keys)  # one C-level pass: another thread's mutation cannot raise mid-check
    if not all(type(k) is str for k in snap):
        return None
    return frozenset(snap)


def exact_keys(d: object, required: object, optional: object = ()) -> dict | Refused:
    """Return d when it is an exact dict whose keys are exactly allowed strs.

    Refusals: "subclass" (dict subclass); "type" (not a dict); "keys"
    (required/optional not a tuple/list/set/frozenset of exact strs, a key
    of d that is not an exact str, a required key missing, or a key outside
    required + optional).
    """
    need = _names(required)
    may = _names(optional)
    if need is None or may is None:
        return Refused("keys")
    t = type(d)
    if t is not dict:
        return Refused("subclass" if issubclass(t, dict) else "type")
    snap = tuple(d)  # same snapshot rule as _names
    if not all(type(k) is str for k in snap):
        return Refused("keys")
    have = frozenset(snap)
    if not need <= have or not have <= need | may:
        return Refused("keys")
    return d


class _Reject(Exception):
    """Internal: a JSON hook refusal carrying its reason (never escapes this module)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _pairs(pairs: list) -> dict:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise _Reject("duplicate")
    return dict(pairs)


def _no_constant(_name: str) -> object:
    raise _Reject("nan")  # NaN, Infinity, -Infinity


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # e.g. 1e400 overflows to inf
        raise _Reject("nan")
    return value


def _too_deep(text: str, max_depth: int) -> bool:
    """Linear bracket-depth scan that skips string contents and escapes.

    Runs before json.loads so hostile nesting never reaches the recursive parser.
    For malformed input the count may differ from JSON's, but the parser then
    fails at the first unmatched bracket, before nesting any deeper.
    """
    depth = 0
    in_str = False
    skip = -1
    for m in _JSON_TOKEN.finditer(text):
        i = m.start()
        if i == skip:
            continue
        c = m.group()
        if in_str:
            if c == "\\":
                skip = i + 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in "[{":
            depth += 1
            if depth > max_depth:
                return True
        elif c in "]}":
            depth -= 1
    return False


def strict_json(data: object, max_bytes: int, max_depth: int = 32) -> object | Refused:
    """Parse data as one strict JSON document.

    Checks run in this order, so size is refused before any decoding.
    Refusals: "range" (max_bytes not an exact int in 0..2**53, or max_depth
    not an exact int in 1..MAX_DEPTH_CAP); "subclass" (bytes subclass);
    "type" (not bytes: str, bytearray, memoryview, ...); "size"
    (len > max_bytes); "bom" (starts with a UTF-8 BOM); "utf8" (not strict
    UTF-8, or a parsed key/value holds a surrogate from a \\uD800..\\uDFFF
    escape that is not a valid pair); "depth" (arrays/objects nested deeper than max_depth); "nan"
    (NaN, Infinity, -Infinity, or a number that overflows to inf);
    "duplicate" (a repeated key in any object, at any depth); "json"
    (any other parse error, e.g. syntax or an int over the digit limit).
    """
    if not (_safe_int(max_bytes) and max_bytes >= 0):
        return Refused("range")
    if not (type(max_depth) is int and 1 <= max_depth <= MAX_DEPTH_CAP):
        return Refused("range")
    t = type(data)
    if t is not bytes:
        return Refused("subclass" if issubclass(t, bytes) else "type")
    if len(data) > max_bytes:
        return Refused("size")
    if data.startswith(_BOM):
        return Refused("bom")
    try:
        text = data.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return Refused("utf8")
    if _too_deep(text, max_depth):
        return Refused("depth")
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_constant=_no_constant,
            parse_float=_finite,
        )
    except _Reject as exc:
        return Refused(exc.reason)
    except RecursionError:
        return Refused("depth")
    except Exception:  # JSONDecodeError, int digit limit ValueError, ...
        return Refused("json")
    # json joins valid \u pairs; any surrogate left in a key or value is lone.
    # dumps(ensure_ascii=False) copies every str verbatim, so one regex pass sees them all.
    if _SURROGATE.search(json.dumps(value, ensure_ascii=False)):
        return Refused("utf8")
    return value
