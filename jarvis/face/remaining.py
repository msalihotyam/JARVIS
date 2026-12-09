"""FACEREMSRC1B: the face's reader of the "what is left" file (QML contract item 13).

read(state_dir, now, tz=180) -> Remaining(view, problem); it never raises.
load_doc(state_dir) returns the raw, validated document and its problem string.
to_view(doc, now, tz=180) builds the view with the caller's clock and opens no file.
REMAININGADD1Q: to_view(..., ids=...) adds each row's host item id as "itemId"; proposals_view(items) is the strip.
view is always {"title", "updatedLabel", "rows": [{"part", "work", "status", "tone"}]} (at most 20 rows);
problem is "" or one of "path", "missing", "too_large", "malformed" (then view is empty).
<state_dir>/remaining.json is opened read-only, once per call; nothing is written, created or locked.
The writer is jarvis/talk_remaining.py; this module shares its file format, not its code.
"""
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from jarvis.face import port, timefmt

NAME = "remaining.json"
MAX_BYTES = 64 * 1024
MAX_ROWS = 20
MAX_TS = 4102444800
TITLE_CHARS = 60
TONES = frozenset({"normal", "needs_you", "later"})
TOP_KEYS = frozenset({"v", "title", "updated", "rows"})
ROW_KEYS = frozenset({"part", "work", "status", "tone"})
LIMITS = {"part": 40, "work": 160, "status": 24}

_SPACES = re.compile(" {2,}")
_SHORT = re.compile(r"~\d")
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{n}" for p in ("COM", "LPT") for n in range(1, 10)}


@dataclass(frozen=True)
class Remaining:
    view: dict
    problem: str


def empty() -> dict:
    return {"title": "", "updatedLabel": "", "rows": []}


def _directory(state_dir):
    """The resolved state directory, or None (same rule as the writer). Lexical checks run first."""
    if not isinstance(state_dir, (str, os.PathLike)):
        return None
    try:
        raw = os.fspath(state_dir)
        if type(raw) is not str or "\x00" in raw:
            return None
        path = Path(raw)
        if not (len(path.drive) == 2 and path.drive[1] == ":" and path.root) or ":" in raw[2:]:
            return None  # only X:\... paths: no UNC, device, \\?\, ADS or drive-relative form
        if str(path) != raw or ".." in path.parts:
            return None  # canonical form only
        for part in path.parts[1:]:
            if _SHORT.search(part) or part[-1] in ". " or part.split(".")[0].upper().rstrip(" ") in _RESERVED:
                return None
        resolved = path.resolve(strict=True)
        if str(resolved).startswith(("\\\\", "//")) or not resolved.is_dir():
            return None
        return resolved if resolved.parts[-2:] == ("talk", "state") else None
    except Exception:  # a hostile __fspath__, a bad path, a loop: all "path"
        return None


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _constant(name):
    raise ValueError(name)  # NaN, Infinity, -Infinity


def _stamp(value):
    """The value when it is an exact int/float, finite, in 0 .. MAX_TS; else None (bool is refused)."""
    kind = type(value)
    if (kind is not int and kind is not float) or (kind is float and not math.isfinite(value)):
        return None
    return value if 0 <= value <= MAX_TS else None


def _has_keys(value, keys) -> bool:
    return type(value) is dict and all(type(key) is str for key in value) and value.keys() == keys


def _valid(doc) -> bool:
    if not _has_keys(doc, TOP_KEYS):
        return False
    if type(doc["v"]) is not int or doc["v"] != 1 or type(doc["title"]) is not str:
        return False
    if _stamp(doc["updated"]) is None or type(doc["rows"]) is not list:
        return False
    for row in doc["rows"]:  # every row is checked, also those after the first 20
        if not _has_keys(row, ROW_KEYS) or any(type(v) is not str for v in row.values()):
            return False
        if row["tone"] not in TONES:
            return False
    return True


def _load(folder):
    """The checked document, or a port.Refusal naming the problem."""
    try:
        handle = open(folder / NAME, "rb")
    except FileNotFoundError:
        return port.Refusal(reason="missing")
    except Exception:  # a directory, a locked file, a device: not a readable file
        return port.Refusal(reason="malformed")
    try:
        with handle:
            if os.fstat(handle.fileno()).st_size > MAX_BYTES:
                return port.Refusal(reason="too_large")
            data = handle.read(MAX_BYTES + 1)
    except Exception:
        return port.Refusal(reason="malformed")
    if len(data) > MAX_BYTES:  # grew after the size check
        return port.Refusal(reason="too_large")
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    except Exception:  # bad UTF-8, bad JSON, duplicate keys, NaN, deep nesting (RecursionError)
        return port.Refusal(reason="malformed")
    return doc if _valid(doc) else port.Refusal(reason="malformed")


def load_doc(state_dir) -> tuple[dict | None, str]:
    """Read the complete document from <state_dir>/remaining.json. Never raises."""
    try:
        folder = _directory(state_dir)
        if folder is None:
            return None, "path"
        doc = _load(folder)
        if isinstance(doc, port.Refusal):
            return None, doc.reason
        return doc, ""
    except Exception:
        return None, "malformed"


def _text(value, limit):
    return _SPACES.sub(" ", port.clean(value, MAX_BYTES, newlines=False)).strip()[:limit].rstrip()


def _day(ts, tz):
    return int((math.floor(ts) + tz * 60) // 86400)


def _label(updated, now, tz):
    tz = tz if type(tz) is int and -720 <= tz <= 840 else 180  # timefmt's rule for a bad tz
    if _stamp(now) is None:
        return ""
    if _day(updated, tz) == _day(now, tz):
        return "son güncelleme " + timefmt.clock(updated, tz)
    return timefmt.ago(updated, now, tz)


def _view(doc, now, tz, ids=()):
    rows = []
    for index, row in enumerate(doc["rows"]):
        part = _text(row["part"], LIMITS["part"])
        if not part:
            continue
        rows.append({"part": part, "work": _text(row["work"], LIMITS["work"]),
                     "status": _text(row["status"], LIMITS["status"]), "tone": row["tone"]})
        if ids:
            rows[-1]["itemId"] = ids[index]  # REMAININGADD1Q: the host's id, so Çıkar names this row
        if len(rows) == MAX_ROWS:
            break
    return {"title": _text(doc["title"], TITLE_CHARS), "updatedLabel": _label(doc["updated"], now, tz),
            "rows": rows}


def to_view(doc, now, tz=180, ids=()) -> dict:
    """Build a display mapping from a valid file-format document. Never raises."""
    try:
        if _valid(doc):
            ids = tuple(ids) if type(ids) in (list, tuple) else ()
            ok = 0 < len(ids) == len(doc["rows"]) and all(type(i) is str and i for i in ids)
            return _view(doc, now, tz, ids if ok else ())
    except Exception:
        pass
    return empty()


SUMMARY_CHARS = 400  # REMAININGADD1Q: one strip line's summary


def proposals_view(items) -> list:
    """REMAININGADD1Q: the Öneriler strip, [{"id", "summary"}] only (never reason, class or turns), at most 5."""
    try:
        out = []
        for item in items if type(items) in (list, tuple) else ():
            if type(item) is dict and type(item.get("id")) is str and item["id"] and type(item.get("summary")) is str:
                out.append({"id": item["id"], "summary": _text(item["summary"], SUMMARY_CHARS)})
                if len(out) == 5:
                    break
        return out
    except Exception:
        return []


def read(state_dir, now, tz=180) -> Remaining:
    """The display mapping for <state_dir>/remaining.json. Never raises."""
    doc, problem = load_doc(state_dir)
    return Remaining(to_view(doc, now, tz), problem)
