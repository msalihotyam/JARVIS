"""N6GATE2 (K183): N6 LIMITED is on only when build/n6/LIMITED_ON is a JSON record bound
to a valid Faz 1 sign-off record (build/n6/signoff/<signoff_id>.json, decision K171).

Both files are written by another process, so each is read as bytes under a size cap,
decoded as strict UTF-8 and parsed as a JSON object with strict keys (a bool is never a
str). Anything else is off, with its own reason; ``limited_gate`` never raises.
N6GATE2C (K197): the bytes must say exactly one thing - a link/junction, a BOM, a repeated
key at any depth or a non-finite number is off, so a self-contradicting record never reads
as signed.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

CAP = 4096
DECISION = "K171"
RECORD_KEYS = frozenset({"signoff_id", "decision", "opened_at"})
SIGNOFF_KEYS = frozenset({"id", "decision", "signed_at"})  # required; extra keys allowed
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Windows device names: "<name>.json" may open the device instead of a file
_RESERVED = frozenset({"CON", "PRN", "AUX", "NUL", *(f"{p}{n}" for p in ("COM", "LPT") for n in range(10))})
_lstat = os.lstat  # tests patch this alias, never os.lstat


@dataclass(frozen=True)
class Gate:
    on: bool
    reason: str
    signoff_id: str | None = None


class _Refused(Exception):
    pass


def _read_obj(path: Path, tag: str) -> dict:
    try:
        st = _lstat(path)  # never follows: a link or junction is refused, not read through
    except FileNotFoundError:
        raise _Refused(f"{tag}_missing") from None
    except OSError:
        raise _Refused(f"{tag}_unreadable") from None
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise _Refused(f"{tag}_link")
    if not stat.S_ISREG(st.st_mode):
        raise _Refused(f"{tag}_unreadable")
    try:
        with open(path, "rb") as f:
            raw = f.read(CAP + 1)
    except FileNotFoundError:
        raise _Refused(f"{tag}_missing") from None
    except OSError:
        raise _Refused(f"{tag}_unreadable") from None
    if len(raw) > CAP:
        raise _Refused(f"{tag}_oversize")
    if not raw.strip():
        raise _Refused(f"{tag}_empty")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise _Refused(f"{tag}_bom")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _Refused(f"{tag}_not_utf8") from None

    def pairs(items: list) -> dict:  # every depth: a repeated key means the bytes say two things
        obj = dict(items)
        if len(obj) != len(items):
            raise _Refused(f"{tag}_duplicate_key")
        return obj

    def nonfinite(_text: str) -> float:  # NaN, Infinity, -Infinity
        raise _Refused(f"{tag}_nonfinite")

    def finite(text: str) -> float:  # 1e400 overflows to inf without a constant
        value = float(text)
        if not math.isfinite(value):
            raise _Refused(f"{tag}_nonfinite")
        return value

    try:
        obj = json.loads(text, object_pairs_hook=pairs, parse_constant=nonfinite, parse_float=finite)
    except (ValueError, RecursionError):
        raise _Refused(f"{tag}_not_json") from None
    if type(obj) is not dict:
        raise _Refused(f"{tag}_not_object")
    return obj


def _utc(value: object, reason: str) -> datetime:
    if type(value) is not str or not (value.endswith("Z") or value.endswith("+00:00")):
        raise _Refused(reason)
    try:
        t = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        raise _Refused(reason) from None
    if t.utcoffset() != timedelta(0):
        raise _Refused(reason)
    return t


def _check(root: Path) -> tuple[str, datetime, datetime]:
    n6 = root / "build" / "n6"
    rec = _read_obj(n6 / "LIMITED_ON", "record")
    if set(rec) != RECORD_KEYS:
        raise _Refused("record_keys")
    sid = rec["signoff_id"]
    if type(sid) is not str:
        raise _Refused("record_signoff_id_type")
    if not _ID.fullmatch(sid):
        raise _Refused("record_signoff_id_pattern")
    if sid.upper() in _RESERVED:
        raise _Refused("record_signoff_id_reserved")
    if type(rec["decision"]) is not str or rec["decision"] != DECISION:
        raise _Refused("record_decision")
    opened = _utc(rec["opened_at"], "record_opened_at")
    so = _read_obj(n6 / "signoff" / f"{sid}.json", "signoff")  # sid is validated above
    if not SIGNOFF_KEYS <= set(so):
        raise _Refused("signoff_keys")
    if type(so["id"]) is not str or so["id"] != sid:
        raise _Refused("signoff_id_mismatch")
    if type(so["decision"]) is not str or so["decision"] != DECISION:
        raise _Refused("signoff_decision")
    signed = _utc(so["signed_at"], "signoff_signed_at")
    return sid, opened, signed


def limited_gate(root: Path | str) -> Gate:
    """On only for a valid record bound to a valid sign-off and opened at or after it."""
    try:
        sid, opened, signed = _check(Path(root))
    except _Refused as exc:
        return Gate(False, str(exc))
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise
        return Gate(False, f"error_{type(exc).__name__}")
    if opened < signed:
        return Gate(False, "older_than_signoff", sid)
    return Gate(True, "signed", sid)
