"""N6GROUPDRILL1: rehearse giving one behaviour group back to the conveyor, and write its receipt.

``rehearse`` copies the group's events out of an inbox file into a temp folder under ``root`` and
plays one hand-back on that copy, in file order: the first third arrives while N6 owns the group;
in the second third N6 stops with its last event claimed but not finished; the last third arrives
after the switch. The conveyor side sees only the copy and the ledger on disk. Every event is then
counted from that ledger: handled by N6, by the conveyor, lost, or doubled. "Handled" means the
group's own shadow adapter reaches a decision on the event (which side was right is the gate's
question); no decision means lost. Rows are compared after parsing: one id with one content is one
event; one id with two contents is one lost event and is not replayed. The four counts must add up to
the distinct ids, or no receipt is written.

A drill runs only on an inbox whose every line is a whole event with its line end: exactly event_id,
origin and inputs, for this group or under known ports of other groups. With one line that is not,
nothing is replayed, the receipt says passed False, lost is the number of such lines and the result's
reason names the first. Blank lines hold no event and are allowed.

The receipt ``<receipts>/<group>.json`` is {group, passed, kind, lost, doubled, ts}, the shape
scripts/n6_group_gate.py reads. ``rehearse`` always writes kind "rehearsal"; only ``record_live``
writes "live", from counts and an approval id its caller gives. It checks the form of that id, not
whether the approval exists. ``<receipts>/<group>.lock`` is held around "check the old receipt, then
replace it"; the inbox may be neither of these two files. It stays open from its one read until the
receipt is written, and a path that is that open file is never deleted or replaced (on Windows nobody
can rename or delete the inbox meanwhile). Bad input and disk errors never raise: they are a
``Refused`` and write nothing (after a disk error in the replace itself, read the file). A bug in this
code still raises, after the lock is gone; the command line exits through argparse on wrong options.
No network, no process start, no default path. CLI exit: 0 passed, 1 not passed, 2 refused.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import stat
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for _dir in (str(ROOT), str(ROOT / "scripts")):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from n6_group_gate import GROUPS  # noqa: E402
from n6_shadow_run import INBOX_MAX_BYTES, PORTS  # noqa: E402

from jarvis.conv_request import _READ_FLAGS, Refused, _linked, _moved, _pairs, _plain, _write  # noqa: E402

RECEIPT_MAX_BYTES = 4096
MAX_COUNT = 10 ** 9  # keeps every receipt far below RECEIPT_MAX_BYTES
LOCK_WAIT_S, LOCK_GAP_S, LOCK_STALE_S = 2.0, 0.05, 60.0
MIN_EVENTS = 3  # one before, one during and one after the switch
EVENT_KEYS = {"event_id", "origin", "inputs"}
RECEIPT_KEYS = {"group", "passed", "kind", "lost", "doubled", "ts"}
KINDS = ("rehearsal", "live")
N6, CONVEYOR = "n6", "conveyor"
_ADAPTERS = {group: (port, judge) for port, group, judge in PORTS}
_KNOWN_PORTS = {port for port, _, _ in PORTS}


@dataclass(frozen=True)
class Drill:
    receipt: dict[str, Any]
    n6: int
    conveyor: int
    approval_id: str | None = None
    reason: str | None = None  # why nothing was replayed; not in the receipt, the gate knows its keys


def _shut(fd: int) -> None:
    with contextlib.suppress(OSError):  # it was only read: a failed close loses nothing
        os.close(fd)


def _hold(path: Any, cap: int) -> tuple[contextlib.ExitStack, bytes, os.stat_result] | None:
    """A plain file of at most ``cap`` bytes, left open: (what closes it, its bytes, its fstat); None for
    anything else."""
    if not isinstance(path, (str, Path)):  # any other path object runs its own code when used
        return None
    try:
        before = os.lstat(path)
        if not _plain(before):
            return None
        flags = _READ_FLAGS | getattr(os, "O_NONBLOCK", 0)  # a FIFO swapped in must not block the open
        with contextlib.ExitStack() as stack:
            fd = os.open(path, flags)
            stack.callback(_shut, fd)
            st = os.fstat(fd)
            if (st.st_ino, st.st_dev) != (before.st_ino, before.st_dev):
                return None
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw = handle.read(cap + 1)
            return (stack.pop_all(), raw, st) if len(raw) <= cap else None
    except (OSError, ValueError, TypeError):
        return None


def _read(path: Any, cap: int) -> bytes | None:
    """The bytes of such a file, closed again."""
    held = _hold(path, cap)
    if held is None:
        return None
    with held[0]:
        return held[1]


def _object(raw: bytes) -> tuple[dict[str, Any], str]:
    """One UTF-8 JSON object without duplicate keys, NaN or infinities, and its text in one fixed form
    (key order and spaces gone); ({}, ""), no valid shape here, for anything else."""
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
        same = json.dumps(value, sort_keys=True, allow_nan=False)
    except (ValueError, RecursionError):
        return {}, ""
    return (value, same) if isinstance(value, dict) else ({}, "")


def _folder(path: Any) -> tuple[Path, os.stat_result] | None:
    """A plain folder by its real path, so a link above it cannot lead elsewhere later, and its lstat, by
    which ``_moved`` sees a later swap; None for anything else."""
    if not isinstance(path, (str, Path)):
        return None
    try:
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or _linked(st):
            return None
        real = Path(os.path.realpath(path, strict=True))
        return None if _moved(real, st) else (real, st)
    except (OSError, ValueError, TypeError):
        return None


def _own_file(seen: os.stat_result | None, *paths: Path) -> bool:
    """True unless the open inbox (its fstat; None when there is none) is surely none of ``paths``, which
    publishing deletes or replaces."""
    for path in paths if seen else ():
        try:
            if os.path.samestat(seen, os.stat(path)):
                return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _events(raw: bytes, port: str) -> tuple[dict[str, str | None], list[int]]:
    """({event_id: content, None when it cannot be said} in file order, the numbers of the unreadable
    lines)."""
    found: dict[str, str | None] = {}
    bad: list[int] = []
    lines = raw.split(b"\n")
    for number, line in enumerate(lines, 1):
        if not line.strip(b" \t\r"):
            continue
        row, same = _object(line)
        eid, inputs = row.get("event_id"), row.get("inputs")
        if (number < len(lines) and set(row) == EVENT_KEYS and isinstance(eid, str) and eid.strip()
                and isinstance(row["origin"], str) and row["origin"].strip() and isinstance(inputs, dict)):
            if port in inputs:
                if found.setdefault(eid, same) != same:
                    found[eid] = None  # one id, two contents: which one was handled cannot be said
                continue
            if inputs and all(name in _KNOWN_PORTS and isinstance(given, dict)
                              for name, given in inputs.items()):
                continue  # another group's event
        bad.append(number)  # it may have been this group's event
    return found, bad


def _decided(group: str, line: str | None) -> bool:
    port, judge = _ADAPTERS[group]
    try:
        judged = judge(json.loads(line)["inputs"][port])
    except Exception:  # noqa: BLE001  an adapter that cannot read the event has not handled it
        return False
    return judged is not None and judged[0] in ("agree", "disagree")


def _mark(ledger: Path, rows: list[tuple[str, str, str]]) -> None:
    with open(ledger, "a", encoding="ascii", newline="\n") as handle:
        handle.writelines(json.dumps(row) + "\n" for row in rows)


def _done(ledger: Path) -> dict[str, list[str]]:
    """{event_id: owners that finished it}, read back from disk."""
    done: dict[str, list[str]] = {}
    for line in ledger.read_text(encoding="ascii").splitlines():
        eid, owner, state = json.loads(line)
        if state == "done":
            done.setdefault(eid, []).append(owner)
    return done


def _open(group: str, copy: Path, ledger: Path) -> list[tuple[str, str | None]]:
    done = _done(ledger)
    events, _ = _events(copy.read_bytes(), _ADAPTERS[group][0])
    return [(eid, line) for eid, line in events.items() if eid not in done]


def _n6_run(group: str, copy: Path, ledger: Path, stop: bool) -> None:
    """N6 works its open events; with ``stop`` it goes away holding the last one unfinished."""
    todo = _open(group, copy, ledger)
    rows = []
    for number, (eid, line) in enumerate(todo, 1):
        rows.append((eid, N6, "claimed"))
        if stop and number == len(todo):
            break
        if _decided(group, line):
            rows.append((eid, N6, "done"))
    _mark(ledger, rows)


def _conveyor_run(group: str, copy: Path, ledger: Path) -> None:
    """The conveyor after the switch: every event without a finished row, claimed ones included."""
    _mark(ledger, [(eid, CONVEYOR, "done") for eid, line in _open(group, copy, ledger)
                   if _decided(group, line)])


def _tally(ids: Sequence[str], done: dict[str, list[str]]) -> dict[str, int]:
    counts = {N6: 0, CONVEYOR: 0, "lost": 0, "doubled": 0}
    for eid in dict.fromkeys([*ids, *done]):  # an id only the ledger knows must break the sum
        owners = done.get(eid, [])
        if len(owners) > 1:
            counts["doubled"] += 1
        elif owners in ([N6], [CONVEYOR]):
            counts[owners[0]] += 1
        else:
            counts["lost"] += 1
    return counts


def _play(group: str, events: dict[str, str | None], root: Path) -> dict[str, int]:
    lines = [line + "\n" for line in events.values() if line is not None]
    first, second = len(lines) // 3, 2 * len(lines) // 3
    with tempfile.TemporaryDirectory(prefix="n6drill-", dir=root) as temp:
        copy, ledger = Path(temp) / "inbox.jsonl", Path(temp) / "ledger.jsonl"
        ledger.touch()

        def arrive(part: list[str]) -> None:
            with open(copy, "ab") as handle:
                handle.write("".join(part).encode("utf-8"))

        arrive(lines[:first])
        _n6_run(group, copy, ledger, stop=False)
        arrive(lines[first:second])
        _n6_run(group, copy, ledger, stop=True)
        arrive(lines[second:])
        _conveyor_run(group, copy, ledger)
        return _tally(list(events), _done(ledger))


def _known(group: Any) -> bool:
    return type(group) is str and group in GROUPS


def _count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_COUNT


def _zoned(text: Any) -> bool:
    try:
        return type(text) is str and datetime.fromisoformat(text).utcoffset() is not None
    except ValueError:
        return False


def _stamp(now: Any) -> str | None:
    """``now`` as a receipt's ts; None when it is not a time with a usable time zone."""
    try:
        text = datetime.isoformat(now)
    except Exception:  # noqa: BLE001  a tzinfo is its caller's code
        return None
    return text if _zoned(text) else None


def _old_kind(group: str, target: Path) -> str | None:
    """The kind of the receipt on disk, "" when there is none, None when it is not a valid one."""
    try:
        os.lstat(target)
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    old, _ = _object(_read(target, RECEIPT_MAX_BYTES) or b"")
    valid = (set(old) == RECEIPT_KEYS and old["group"] == group and type(old["passed"]) is bool
             and old["kind"] in KINDS and _count(old["lost"]) and _count(old["doubled"])
             and _zoned(old["ts"]))
    return old["kind"] if valid else None


def _take_lock(lock: Path, first: os.stat_result, seen: os.stat_result | None = None) -> int | None:
    """An open handle on ``lock``, created by this call; None when it stays taken for LOCK_WAIT_S or its
    folder is no longer the one ``first`` was read from, or the lock is the open inbox (its fstat ``seen``)."""
    # shortcut: only Windows keeps a held lock from being deleted as left over, use flock to run elsewhere
    # shortcut: a folder swapped between the last check and a delete is not seen, delete by handle if
    # someone hostile can write next to the receipts
    end, taken_over = time.monotonic() + LOCK_WAIT_S, False
    while True:
        if _moved(lock.parent, first):  # neither create nor take over a lock in another folder
            return None
        try:
            return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except (FileExistsError, PermissionError):  # Windows says the second while a delete is pending
            pass
        with contextlib.suppress(OSError):  # gone by now, or its writer still has it open
            if (not taken_over and time.time() - os.lstat(lock).st_mtime > LOCK_STALE_S
                    and not _moved(lock.parent, first)):
                if _own_file(seen, lock):
                    return None
                taken_over = True
                os.unlink(lock)
                continue
        if time.monotonic() >= end:
            return None
        time.sleep(LOCK_GAP_S)


def _publish(group: str, place: tuple[Path, os.stat_result], kind: str, counts: dict[str, int], now: Any,
             approval_id: str | None = None, seen: os.stat_result | None = None,
             reason: str | None = None) -> Drill | Refused:
    ts = _stamp(now)
    if ts is None:
        return Refused("now must be a datetime with a time zone")
    # A side that handled nothing means the group was never handed back.
    passed = counts["lost"] == 0 and counts["doubled"] == 0 and counts[N6] > 0 and counts[CONVEYOR] > 0
    receipt = {"group": group, "passed": passed, "kind": kind, "lost": counts["lost"],
               "doubled": counts["doubled"], "ts": ts}
    folder, first = place
    target, lock = folder / f"{group}.json", folder / f"{group}.lock"
    try:
        handle = _take_lock(lock, first, seen)
        if handle is None:
            return Refused(f"{lock.name} is taken, is the inbox, cannot be created or its folder was "
                           "swapped")
        try:
            if _moved(folder, first):  # from here on the open lock keeps Windows from renaming the folder
                return Refused("the receipt folder was swapped")
            old = _old_kind(group, target)
            if old is None:
                return Refused("the existing receipt is unreadable; it is left as it is")
            if old == "live" and kind != "live":
                return Refused(f"a rehearsal does not replace a live receipt (this one: {counts})")
            if _own_file(seen, target):
                return Refused("the receipt is the inbox now, or cannot be told apart from it")
            _write(folder, target, (json.dumps(receipt) + "\n").encode("ascii"))
        finally:
            with contextlib.suppress(OSError):
                mine = os.fstat(handle)
                os.close(handle)
                if os.path.samestat(mine, os.lstat(lock)):  # never a file that a swapped folder has there
                    os.unlink(lock)
    except (OSError, ValueError) as error:
        return Refused(f"receipt not written: {type(error).__name__}")
    return Drill(receipt, counts[N6], counts[CONVEYOR], approval_id, reason)


def rehearse(group: Any, root: Any, inbox: Any, receipts: Any, now: Any) -> Drill | Refused:
    """Play one hand-back of ``group`` on a temp copy of its inbox events; write the receipt."""
    if not _known(group):
        return Refused("unknown group")
    place = _folder(receipts)
    if place is None:
        return Refused("the receipt folder is not a plain folder")
    held = _hold(inbox, INBOX_MAX_BYTES)
    if held is None:
        return Refused("the inbox is not a readable plain file within the size cap")
    opened, raw, seen = held
    with opened:
        if _own_file(seen, place[0] / f"{group}.lock", place[0] / f"{group}.json"):
            return Refused("the inbox is this group's own lock or receipt, or cannot be told apart from it")
        events, bad = _events(raw, _ADAPTERS[group][0])
        if bad:
            counts = {N6: 0, CONVEYOR: 0, "lost": len(bad), "doubled": 0}
            return _publish(group, place, "rehearsal", counts, now, seen=seen,
                            reason=f"unreadable line {bad[0]}")
        if len(events) < MIN_EVENTS:
            return Refused(f"{len(events)} events for {group}, needs {MIN_EVENTS}")
        work = _folder(root)  # checked last, right before its use
        if work is None:
            return Refused("root is not a plain folder")
        try:
            counts = _play(group, events, work[0])
        except (OSError, ValueError) as error:
            return Refused(f"the rehearsal did not finish: {type(error).__name__}")
        if sum(counts.values()) != len(events):
            return Refused(f"the counts do not add up to {len(events)}: {counts}")
        return _publish(group, place, "rehearsal", counts, now, seen=seen)


def record_live(group: Any, receipts: Any, *, n6: Any, conveyor: Any, lost: Any, doubled: Any,
                approval_id: Any, now: Any) -> Drill | Refused:
    """Write the receipt of a real hand-back from its measured counts. No caller yet."""
    if not _known(group):
        return Refused("unknown group")
    if type(approval_id) is not str or not approval_id.strip():
        return Refused("a live receipt needs an approval id")
    counts = {N6: n6, CONVEYOR: conveyor, "lost": lost, "doubled": doubled}
    if not all(map(_count, counts.values())):
        return Refused(f"live counts must be whole numbers from 0 to {MAX_COUNT}")
    place = _folder(receipts)
    if place is None:
        return Refused("the receipt folder is not a plain folder")
    return _publish(group, place, "live", counts, now, approval_id)


def main(argv: Sequence[str] | None = None) -> int:
    if argv is not None and not (isinstance(argv, (list, tuple)) and all(isinstance(a, str) for a in argv)):
        print("REFUSED: argv must be a list of texts", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="Rehearse the hand-back of one N6 group.")
    parser.add_argument("--group", required=True)
    parser.add_argument("--root", required=True, help="existing folder for the temp copy")
    parser.add_argument("--inbox", required=True, help="inbox .jsonl file, only read")
    parser.add_argument("--receipts", required=True, help="existing folder for <group>.json")
    args = parser.parse_args(argv)
    result = rehearse(args.group, args.root, args.inbox, args.receipts, datetime.now(timezone.utc))
    if isinstance(result, Refused):
        print(f"REFUSED: {result.reason}", file=sys.stderr)
        return 2
    print(json.dumps(asdict(result)))
    return 0 if result.receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
