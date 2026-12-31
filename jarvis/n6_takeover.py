"""N6TAKEREC1: has Salih signed this behaviour group over to N6 (N6_KIT.md "Phase 4")?

``is_taken_over(group, folder, gate_file)`` is on only when ``folder/<group>.json`` is a complete
record signed by Salih, not revoked, whose ``gate_sha256`` is the SHA-256 of the raw bytes of
``gate_file``: the stored ``scripts/n6_group_gate.py`` output that says ``<group>: READY``. The same
must hold for every earlier group, whose stored output is the sibling ``<earlier group><suffix>``.
Under READY the gate may print one line, the note that the count was restarted and what it left out;
only its exact form is read, and as part of those bytes it is signed too.

Every file is read again on each call, so a revoked record gives the group back at the next read.
Anything missing, unreadable or malformed is off with a reason. Read-only and it never raises; both
paths come from the caller. The name in a record is a statement, not a proof of who wrote the file.
"""

from __future__ import annotations

import hashlib
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from jarvis import n6_gate
from jarvis.n6_gate import _Refused

GROUPS = ("R17R18", "R21", "R31", "R26", "R19R20")  # scripts/n6_group_gate.py order; a test pins it
RETIRED = "R10"  # the power plan switch: no group since 31 Dec 2026 (Salih), so no record of it is ever read
KEYS = frozenset({"group", "gate_sha256", "approved_by", "ts", "revoked"})
SIGNER = "Salih"
GATE_CAP = 1 << 20  # a READY output also names every unsafe event of the groups after it
_STAMP = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?"
          r"[+-][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{6})?)?")
_COUNT = r"(?:0|[1-9][0-9]{0,8})"


def _note(group: str) -> str:
    """The one line check() may print under a READY group: the count of ``group`` was restarted (N6RESTART1)."""
    return (rf"\n  REASON: NOTE: count restarts at (?P<{group}_at>{_STAMP}): {_COUNT} agreements"
            rf" and {_COUNT} disagreements before it left out \(Salih, [0-9a-f]{{7}}\)")


def _block(group: str) -> str:
    """What render() prints for one group; READY has at most the note, NOT_READY has some reasons."""
    return rf"{group}: (?:(?P<{group}>READY)(?:{_note(group)})?|NOT_READY(?:\n  REASON: [^\r\n]+)+)\n"


# exactly what render() prints: every group once, in order. The outputs signed before RETIRED left the order hold
# its block before the last group; their bytes are signed, so they are read as they are and the block says nothing.
_GATE = re.compile("".join(map(_block, GROUPS[:-1])) + f"(?:{_block(RETIRED)})?" + _block(GROUPS[-1]))


def _isoformat(stamp: str) -> bool:
    """Whether ``stamp`` is a real time in the very form isoformat writes, as the gate asks of a restart record."""
    try:
        return datetime.fromisoformat(stamp).isoformat() == stamp
    except ValueError:  # month 13
        return False


@dataclass(frozen=True)
class Takeover:
    on: bool
    reason: str

    def __bool__(self) -> bool:  # `if is_taken_over(...)` must not read a refusal as yes
        return self.on


def _read_gate(path: Path) -> bytes:
    try:
        st = n6_gate._lstat(path)  # never follows a link
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise _Refused("gate_link")
        if not stat.S_ISREG(st.st_mode):
            raise _Refused("gate_unreadable")
        with open(path, "rb") as f:
            raw = f.read(GATE_CAP + 1)
    except FileNotFoundError:
        raise _Refused("gate_missing") from None
    except OSError:
        raise _Refused("gate_unreadable") from None
    if len(raw) > GATE_CAP:
        raise _Refused("gate_oversize")
    return raw


def _check(group: str, folder: Path, gate_file: Path) -> None:
    """Refuse unless this one group's record and stored gate output are valid."""
    rec = n6_gate._read_obj(folder / f"{group}.json", "record")
    if set(rec) != KEYS:
        raise _Refused("record_keys")
    if rec["group"] != group:
        raise _Refused("record_group_mismatch")
    if rec["approved_by"] != SIGNER:
        raise _Refused("record_signer")
    n6_gate._utc(rec["ts"], "record_ts")
    if rec["revoked"] is True:
        raise _Refused("revoked")
    if rec["revoked"] is not False:  # identity: 0 == False
        raise _Refused("record_revoked_type")
    raw = _read_gate(gate_file)
    if rec["gate_sha256"] != hashlib.sha256(raw).hexdigest():
        raise _Refused("gate_hash_mismatch")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _Refused("gate_not_utf8") from None
    said = _GATE.fullmatch(text.replace("\r\n", "\n"))  # redirected stdout on Windows is CRLF
    if said is None or not all(_isoformat(said[f"{g}_at"]) for g in (*GROUPS, RETIRED) if said[f"{g}_at"] is not None):
        raise _Refused("gate_malformed")
    if said[group] != "READY":
        raise _Refused("gate_not_ready")


def is_taken_over(group: str, folder: Path | str, gate_file: Path | str) -> Takeover:
    """On only when `group` and every earlier group hold a valid signed record. Never raises."""
    try:
        if group not in GROUPS:  # before any path is built from it
            return Takeover(False, "unknown_group")
        group = GROUPS[GROUPS.index(group)]  # the plain str: a str Enum would name another record file
        folder, gate_file = Path(folder), Path(gate_file)
        if gate_file.stem != group:  # the earlier groups' outputs are found by this name
            return Takeover(False, "gate_file_name")
        _check(group, folder, gate_file)
        for earlier in GROUPS[:GROUPS.index(group)]:
            try:
                _check(earlier, folder, gate_file.with_name(earlier + gate_file.suffix))
            except _Refused as exc:
                return Takeover(False, f"out_of_order_{earlier}_{exc}")
    except _Refused as exc:
        return Takeover(False, str(exc))
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise
        return Takeover(False, f"error_{type(exc).__name__}")
    return Takeover(True, "signed")
