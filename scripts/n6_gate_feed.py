"""N6GATEFEED1: builds scripts/n6_group_gate.py's input for one group from the real sources.

Sources, each an explicit path with no default: the Phase 4 shadow history (phase4.jsonl, written by
n6_shadow_run.feed), the drill receipt ``<drills>/<group>.json``, the takeover records
``<takeover>/<group>.json`` of the groups before it and the gate outputs ``<gates>/<group>.txt`` they
sign. A record counts only when the module that owns it accepts it: jarvis.n6_takeover is asked for a
takeover, on a private temp copy of the bytes that were read here, so a file changed meanwhile
decides nothing; the drill tool and the shadow writer have no strict reader, so their full rule stands here
with its lines. Accepted rows go on with their own origin and the gate decides. A source that is
missing or refused goes in as "not there" and is named in a note, so it can only make the gate say
NOT_READY.

The signed restart file (``--restarts``, optional) goes to the gate as it is; it is not part of the
``--out`` JSON, so a gate run on that JSON needs its own ``--restarts``.

The E8 reading is left to the gate: the input has no "e8" key and the verdict printed here says
"no E8 reading". Read-only except for an explicit ``--out`` (a new file only) and that temp folder,
which is removed again (a note says so when it could not be); no network, no DB, no process. CLI exit: 0 printed, 2 refused.
"""

from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # for jarvis
sys.path.insert(0, str(Path(__file__).resolve().parent))

import n6_group_gate as gate  # noqa: E402
from jarvis.n6_takeover import GATE_CAP, is_taken_over  # noqa: E402
from n6_accept import Refused, _json, _read_capped  # noqa: E402
from n6_shadow_run import PORTS, REHEARSAL_PORTS  # noqa: E402

# shortcut: the append-only history (~200 bytes a row) stops being readable past this, rotate it before ~80k rows
SHADOW_CAP = 16 * 1024 * 1024
RECORD_CAP = 64 * 1024  # takeover record; the gate output is read up to its owner's GATE_CAP
ROW_KEYS = frozenset({"group", "event_id", "n6_decision", "conveyor_decision", "safe", "origin", "port"})
DRILL_KEYS = frozenset({"group", "passed", "kind", "lost", "doubled", "ts"})
_PORT_GROUPS = frozenset((port, group) for port, group, _ in PORTS)
# The drill tool has no reader to ask: this is its full rule (_old_kind), lines of 24c3bc7:scripts/n6_group_drill.py
RECEIPT_CAP = 4096  # :51
MAX_COUNT = 10 ** 9  # :52
DRILL_KINDS = ("rehearsal", "live")  # :57
# \\.\x, \\?\x and \\host\pipe\x name devices and pipes; only \\?\C:\ and \\?\UNC\ are long spellings of a plain path
_DEVICE = re.compile(r"\\\\(\.\\|\?\\(?![a-z]:\\|unc\\)|(\?\\unc\\)?[^\\]+\\(pipe|mailslot)\\)", re.IGNORECASE)


@dataclass(frozen=True)
class Feed:
    """``data`` is the gate's ``--input`` object; ``notes`` say what was read and what was not there."""

    data: dict[str, list[Any]]
    notes: tuple[str, ...]


def _kind(value: object) -> str:
    """The type's own name; a metaclass can replace ``__name__`` with something that raises."""
    return type.__dict__["__name__"].__get__(type(value))


def _checked_path(name: str, path: object) -> Path | Refused:
    """The absolute path that was checked, for the caller to open; Refused unless ``path`` is a Path below
    a drive or share root. Looks at the text only, never at the disk."""
    if type(path) is not type(Path()):  # a subclass or a mock may answer os.fspath with anything
        return Refused(f"{name}: not a path: {_kind(path)}")
    try:
        full = Path(os.path.abspath(path))  # NUL, CON, COM1... become \\.\NUL, which is its own parent
    except Exception as error:  # noqa: BLE001 - a Path that never got its __init__ has no text
        return Refused(f"{name}: not a path: {_kind(error)}")
    if full.parent == full or _DEVICE.match(str(full)):
        return Refused(f"{name}: a drive root, share root or device")
    if re.search("[:?]", str(full)[len(full.anchor):]):  # link:s hides the link from islink; \??\ is a device prefix
        return Refused(f"{name}: a stream or device name")
    return full


def _bytes(path: Path, cap: int) -> bytes | Refused:
    """The file's bytes; its folder and the file itself must be plain (no link, junction or hard link)."""
    try:
        full = Path(os.path.abspath(path))
        data = _read_capped(full.parent.parent, full, cap)
    except ValueError as error:  # a NUL in the path
        return Refused(str(error))
    return Refused("missing") if data is None else data


def _object(raw: bytes, keys: frozenset[str]) -> dict[str, Any] | None:
    """The JSON object with exactly ``keys``; None for anything else."""
    try:
        value = _json(raw)
        json.dumps(value, allow_nan=False)  # 1e999 parses to infinity, at any depth
    except (ValueError, RecursionError):  # not UTF-8, not JSON, a duplicate key, NaN, infinity, too deep
        return None
    return value if isinstance(value, dict) and value.keys() == keys else None


def _row_ok(r: dict[str, Any]) -> bool:
    """The rule of the only writer, scripts/n6_shadow_run.py feed(); its readers skip a bad line, so none can be asked."""
    return (all(type(r[key]) is str for key in ROW_KEYS - {"safe"})  # first: a list as port is unhashable
            and (r["port"], r["group"]) in _PORT_GROUPS  # :545-547
            and bool(r["event_id"].strip())  # :613
            and bool(r["origin"])  # :617
            and bool(r["n6_decision"] and r["conveyor_decision"])  # :551-553: " " can be written, "" cannot
            and r["safe"] is False  # :640
            and (r["port"] not in REHEARSAL_PORTS or r["origin"] == "rehearsal"))  # :641


def _shadow(path: Path) -> tuple[list[dict[str, Any]], str]:
    raw = _bytes(path, SHADOW_CAP)
    if isinstance(raw, Refused):
        return [], f"shadow rows not there: {raw.reason}"
    lines = [line for line in raw.split(b"\n") if line.strip()]
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for line in lines:
        row = _object(line, ROW_KEYS)
        if row is None or not _row_ok(row) or (row["group"], row["event_id"]) in seen:  # one row per event, :623
            continue  # a repeated event means two passes overlapped, and then rows can be missing too
        seen.add((row["group"], row["event_id"]))
        rows.append(row)
    dropped = len(lines) - len(rows)
    if dropped:  # a lost line may be the unsafe one, so the rest must not read READY without it
        return [], f"shadow rows not there: {dropped} of {len(lines)} lines unreadable or not as n6_shadow_run writes them"
    return rows, f"shadow rows: {len(rows)} read, 0 dropped"


def _count(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_COUNT  # :253-254


def _zoned(text: object) -> bool:
    try:
        return type(text) is str and datetime.fromisoformat(text).utcoffset() is not None  # :257-261
    except ValueError:
        return False


def _drill_ok(r: dict[str, Any]) -> bool:
    return (type(r["passed"]) is bool  # :285
            and r["kind"] in DRILL_KINDS  # :286
            and _count(r["lost"]) and _count(r["doubled"])  # :286
            and _zoned(r["ts"])  # :287
            and not (r["passed"] and (r["lost"] or r["doubled"])))  # :322, a pass that lost an event contradicts itself


def _receipt(folder: Path, group: str) -> dict[str, Any] | Refused:
    raw = _bytes(folder / f"{group}.json", RECEIPT_CAP)
    if isinstance(raw, Refused):
        return raw
    record = _object(raw, DRILL_KEYS)  # :56, :94-102, :282-285
    if record is None:
        return Refused("not a JSON object with exactly the expected keys")
    if record["group"] != group:  # :285
        return Refused("names another group")
    return record if _drill_ok(record) else Refused("holds a value it must not")


def _takeover(folder: Path, gates: Path, group: str, copies: Path) -> Refused | None:
    """None when jarvis.n6_takeover accepts the group's record, else why it does not count.

    ``copies`` gets the bytes read here and keeps them: the owner reads the earlier groups' files again."""
    output = gates / f"{group}.txt"
    for name, path, cap in (("", folder / f"{group}.json", RECORD_CAP), ("gate output ", output, GATE_CAP)):
        raw = _bytes(path, cap)  # the owner follows a hard link and a junction folder, this feed never does
        if isinstance(raw, Refused):
            return Refused(f"{name}{raw.reason}")
        try:
            (copies / path.name).write_bytes(raw)
        except OSError as error:
            return Refused(f"{name}not copied: {_kind(error)}")
    answer = is_taken_over(group, copies, copies / output.name)
    return None if answer.on is True else Refused(answer.reason)


def _group(group: object) -> str | Refused:
    """The plain entry of GROUPS: a str Enum equals it but names another file."""
    if not issubclass(type(group), str):  # its text may not be printable: a huge int, a very deep list
        return Refused(f"group: not a string: {_kind(group)}")
    plain = str.__str__(group)  # a subclass can override its own == and format
    return plain if plain in gate.GROUPS else Refused(f"unknown group: {plain}")


def _taken(folder: Path, gates: Path, group: str) -> tuple[list[str], list[str]]:
    """The groups before ``group`` that are taken over, and the notes on the first that is not."""
    taken: list[str] = []
    notes: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="n6_gate_feed_", ignore_cleanup_errors=True) as copies:
            for earlier in gate.GROUPS[:gate.GROUPS.index(group)]:
                refused = _takeover(folder, gates, earlier, Path(copies))
                if refused is not None:  # takeover is in order, so no later record can count either
                    notes.append(f"takeover record {earlier} not there: {refused.reason}; later groups not read")
                    break
                taken.append(earlier)
    except OSError as error:  # no temp folder
        return [], [f"takeover records not there: no temp folder: {_kind(error)}"]
    if os.path.lexists(copies):  # a file in it is held open: it decides nothing, but it is still there
        notes.append(f"temp folder not removed: {copies}")
    return taken, notes


def _same_text(path: Path) -> str:
    return os.path.normcase(str(path).removeprefix("\\\\?\\"))


def build(group: str, shadow: Path, drills: Path, takeover: Path, gates: Path) -> Feed | Refused:
    """The gate input for ``group``. Never raises; Refused only for an unknown group or a path no source can have."""
    plain = _group(group)
    if isinstance(plain, Refused):
        return plain
    group = plain
    checked: list[Path] = []
    try:
        where = os.getcwd()  # asked once: all relative sources belong to one folder
    except OSError as error:
        return Refused(f"no working folder: {_kind(error)}")
    for name, path in (("--shadow", shadow), ("--drills", drills), ("--takeover", takeover), ("--gates", gates)):
        full = _checked_path(name, path)  # the text as given first: below a folder NUL is a plain name
        if not isinstance(full, Refused):
            full = _checked_path(name, Path(os.path.join(where, path)))
        if isinstance(full, Refused):
            return full
        checked.append(full)
    # the text that was checked is the one that is read; a half-built Path has a text but no "/"
    shadow, drills, takeover, gates = checked
    earlier = gate.GROUPS[:gate.GROUPS.index(group)]
    others = [drills / f"{group}.json", *(takeover / f"{g}.json" for g in earlier), *(gates / f"{g}.txt" for g in earlier)]
    if _same_text(shadow) in map(_same_text, others):  # read twice, a writer in between could feed both readers
        return Refused("--shadow: also a drill receipt, takeover record or gate output")
    rows, note = _shadow(shadow)
    notes = [note]
    receipt = _receipt(drills, group)
    if isinstance(receipt, Refused):
        notes.append(f"drill receipt {group} not there: {receipt.reason}")
    taken, why = _taken(takeover, gates, group)
    notes += why
    return Feed({"shadow": rows, "drills": [] if isinstance(receipt, Refused) else [receipt], "taken_over": taken},
                tuple(notes))


def verdict(group: str, feed: Feed, restarts: Path | None = None) -> tuple[str, list[str]] | Refused:
    """The gate's own verdict for ``group`` without an E8 reading (so never READY here). Never raises.

    ``restarts`` goes to the gate as it is; a file the gate refuses is Refused here, never a verdict without it.
    """
    plain = _group(group)
    if isinstance(plain, Refused):
        return plain
    if type(feed) is not Feed:
        return Refused(f"not a feed: {_kind(feed)}")
    try:
        return gate.check(feed.data["shadow"], {}, feed.data["drills"], feed.data["taken_over"],
                          restarts)[plain]
    except gate.GateError as error:
        return Refused(f"the gate refused the input: {error}")
    except Exception as error:  # noqa: BLE001 - fail closed, never raise; its text may not be printable (10**5000)
        return Refused(f"the gate refused the input: {_kind(error)}")


def write(feed: Feed, out: Path) -> Refused | None:
    """Writes the gate input to a new file, never raises; an existing path (a source, a link) is never touched."""
    if type(feed) is not Feed:
        return Refused(f"not a feed: {_kind(feed)}")
    full = _checked_path("--out", out)
    if isinstance(full, Refused):
        return full
    # shortcut: a link made between this check and the open is followed, use a handle-based open if --out gets untrusted
    try:
        # "x" follows a dangling link and creates its target; a linked folder above moves the file elsewhere
        # chain: one parent at a time, all of them at once is gigabytes for a path of 30,000 characters
        if any(os.path.islink(part) or os.path.isjunction(part) for part in itertools.chain((full,), full.parents)):
            return Refused("--out not written: a link")
        text = json.dumps(feed.data, allow_nan=False)  # before the open, so a failure leaves no half file
        f = open(full, "x", encoding="utf-8")
        made = os.fstat(f.fileno())
    except Exception as error:  # noqa: BLE001 - fail closed on whatever ``data`` holds
        return Refused(f"--out not written: {_kind(error)}")
    try:
        with f:
            f.write(text + "\n")
    except Exception as error:  # noqa: BLE001 - a full disk, often seen only at close
        with contextlib.suppress(OSError):
            if os.path.samestat(made, os.lstat(full)):  # by now the name may be somebody else's file
                os.unlink(full)
        return Refused(f"--out not written: {_kind(error)}")
    return None


def _say(text: str) -> None:
    print(gate._ascii(gate._escape(text)))


def main(argv: list[str] | None = None) -> int:
    if argv is not None and (type(argv) not in (list, tuple) or any(type(arg) is not str for arg in argv)):
        _say("REFUSED: argv: not a list of plain strings")
        return 2
    parser = argparse.ArgumentParser(description="Phase 4 gate input for one group, from the real sources")
    parser.add_argument("--group", required=True, help=" ".join(gate.GROUPS))
    parser.add_argument("--shadow", required=True, type=Path, help="the phase4.jsonl shadow history")
    parser.add_argument("--drills", required=True, type=Path, help="folder of <group>.json drill receipts")
    parser.add_argument("--takeover", required=True, type=Path, help="folder of <group>.json takeover records")
    parser.add_argument("--gates", required=True, type=Path, help="folder of <group>.txt gate outputs the takeover records sign")
    parser.add_argument("--out", type=Path, help="new file for the gate's --input JSON")
    parser.add_argument("--restarts", type=Path, help="the gate's signed restart file (not part of --out)")
    args = parser.parse_args(argv)
    feed = build(args.group, args.shadow, args.drills, args.takeover, args.gates)
    judged = feed if isinstance(feed, Refused) else verdict(args.group, feed, args.restarts)
    if not isinstance(judged, Refused) and args.out is not None:
        judged = write(feed, args.out) or judged
    if isinstance(judged, Refused):
        _say(f"REFUSED: {judged.reason}")
        return 2
    print(gate._ascii(gate.render({args.group: judged})), end="")
    for note in feed.notes:
        _say(f"  NOTE: {note}")
    _say("  NOTE: E8 is not read here, the gate reads it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
