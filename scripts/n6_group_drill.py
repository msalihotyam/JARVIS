"""N6GROUPDRILL1: rehearse giving one behaviour group back to the conveyor, and write its receipt.

``rehearse`` copies the group's events out of an inbox file into a temp folder under ``root`` and
plays one hand-back on that copy, in file order: the first third arrives while N6 owns the group;
in the second third N6 stops with its last event claimed but not finished; the last third arrives
after the switch. The conveyor side sees only the copy and the ledger on disk. Every event is then
counted from that ledger: handled by N6, by the conveyor, lost, or doubled. An event is the group's when
it holds input for at least one of the group's shadow ports; "handled" means that the adapter of every such
port it holds reaches a decision (which side was right is the gate's question); no decision means lost.
Rows are compared after parsing: one id with one content is one event; one id with two contents is one
lost event and is not replayed. The four counts must add up to the distinct ids, or no receipt is written.

The reader (R26) judges only the statuses in jarvis/n6_reader.py STATUS_WORDS, and the shadow writes no row
for any other. A well-formed reader event with another status is therefore left out before the play, like a
row of another group; the result's reason says how many were. Every other undecided event is lost, and so is
an id that has such a content and a second one.

The CI watch (R17R18) cannot judge an event without the list of required checks, and none of a green finish
without the check runs; the first events were written before the writers stored them. An undecided event whose
ci_watch input has no "required", or has it, has no "checks" and has a GREEN finish, is therefore left out
before the play in the same way, and the result's reason says how many there were of each. This holds only for
old events: one that stands in the inbox after the first ci_watch event with "checks" is never left out, and
without such an event none is. An event with another fault beside the missing field is lost: it is left out only
if N6 decides it once good values stand in for what is missing, the check runs only for a GREEN finish. So a
finish that is no record or has an unknown status, a bad sha or ledger text that settles nothing keep it lost.
So is every other undecided event.

The train order (R31) cannot judge an intseq event when a candidate lacks a field that jarvis/n6_intseq.py
requires; the first events were written before their writer stored them all. An undecided event with at least
one such candidate is therefore left out before the play in the same way, and the result's reason says how
many there were. This holds only for old events: one that stands in the inbox at or after the first intseq
event whose candidates all hold every required field is never left out, and without such an event none is.
An event with another fault beside the missing field is lost: it is left out only if N6 decides it once good
values stand in for the missing fields. So an unexpected field, a wrong value in any candidate, two candidates
with one id or one patch-id, an unreadable main_sha, or dispatch records that N6 cannot read or that name none
of the candidates keep it lost. So is every other undecided event.

A drill runs only on an inbox that is empty or whose every line is one or more bytes 0x20 to 0x7E with
its line end (LF or CRLF; the writers emit ASCII JSON) and a whole event: exactly event_id, origin and
inputs, for this group or under known ports of other groups. With one line that is not, a blank one
included, nothing is replayed, the receipt says passed False, lost is the number of such lines and the
result's reason names the first. The rows are then read by the reader N6 itself uses, from a private copy
of the checked bytes; one row more or less than there are lines is a refusal.

The receipt ``<receipts>/<group>.json`` is {group, passed, kind, lost, doubled, ts}, the shape
scripts/n6_group_gate.py reads. This tool writes kind "rehearsal" and nothing else. It knows kind "live",
the receipt of a real hand-back, only to leave it alone: a rehearsal never replaces one.

Retract first, then measure: under the lock and before the first byte of the inbox is read, the older
receipt is replaced by one with passed False, lost 0 and doubled 0. A refusal before the retraction writes
nothing; after it the receipt says passed False until a result replaces it. So a drill that goes wrong
never leaves an older pass for the gate. An older receipt that says passed True with lost or doubled above
0 is as unreadable as any other broken one: the drill refuses and leaves it as it is.

``<receipts>/<group>.lock`` is held from before the retraction until the result is written, so of two
rehearsals the later receipt has the later inbox; the inbox may be neither of these two files. It is open,
not read, during the retraction and again from its one read until the result is written, and a path that is
that file is never deleted or replaced (on Windows nobody can rename or delete an open inbox). Bad input
and disk errors never raise: they are a ``Refused``. A bug in this code still raises, after the lock is
gone; the command line exits through argparse on wrong options.

A left-over lock is taken over only when it is a plain regular file that holds LOCK_MARK and nothing else,
which every lock gets when it is made. A folder or a link there is a refusal, and so is any other file, an
empty one included: it can be another run's inbox and is kept. An inbox that was moved away by mistake is put
back, but never over a file that has its place by then: it stays beside it and the refusal names it.
Accepted limits: a crash between the making of a lock and the write of its mark, or an older version of this
tool, leaves an empty lock that has to be removed by hand; a power cut between the rename of a receipt and
the write of its folder entry can bring the older receipt back; and a second local program that swaps files in
the same moment can get past the checks.
No network, no process start, no default path. CLI exit: 0 passed, 1 not passed, 2 refused.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import itertools
import json
import os
import re
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for _dir in (str(ROOT), str(ROOT / "scripts")):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from n6_group_gate import GROUPS  # noqa: E402
from n6_shadow_run import INBOX_MAX_BYTES, PORTS, _jsonl  # noqa: E402

from jarvis.conv_request import _READ_FLAGS, Refused, _linked, _moved, _pairs, _plain, _write  # noqa: E402
from jarvis.n6_intseq import _INT, _LANE, _REQUIRED  # noqa: E402
from jarvis.n6_reader import STATUS_WORDS, valid  # noqa: E402

RECEIPT_MAX_BYTES = 4096
MAX_COUNT = 10 ** 9  # keeps every receipt far below RECEIPT_MAX_BYTES
LOCK_WAIT_S, LOCK_GAP_S, LOCK_STALE_S = 2.0, 0.05, 60.0
LOCK_MARK = b"n6-group-drill lock\n"  # no line of an inbox: those are JSON objects
MIN_EVENTS = 3  # one before, one during and one after the switch
EVENT_KEYS = {"event_id", "origin", "inputs"}
RECEIPT_KEYS = {"group", "passed", "kind", "lost", "doubled", "ts"}
KINDS = ("rehearsal", "live")
N6, CONVEYOR = "n6", "conveyor"
_LINE = re.compile(rb"[\x20-\x7e]+\r?\n")  # every inbox line, its end included
# {group: {port: judge}}, all ports of each group
_ADAPTERS = {group: {port: judge for port, owner, judge in PORTS if owner == group} for _, group, _ in PORTS}
_KNOWN_PORTS = {port for port, _, _ in PORTS}
_OPEN_FLAGS = _READ_FLAGS | getattr(os, "O_NONBLOCK", 0)  # a FIFO swapped in must not block the open


@dataclass(frozen=True)
class Drill:
    receipt: dict[str, Any]
    n6: int
    conveyor: int
    reason: str | None = None  # why nothing was replayed, or how many events were left out; not in the
    # receipt, the gate knows its keys


def _shut(fd: int) -> None:
    with contextlib.suppress(OSError):  # it was only read: a failed close loses nothing
        os.close(fd)


def _look(path: Any) -> os.stat_result | None:
    """The lstat of a plain file; None for anything else."""
    if not isinstance(path, (str, Path)):  # any other path object runs its own code when used
        return None
    try:
        st = os.lstat(path)
        return st if _plain(st) else None
    except (OSError, ValueError, TypeError):
        return None


def _hold(path: Any, before: os.stat_result, cap: int) -> tuple[contextlib.ExitStack, bytes] | None:
    """The file ``_look`` saw as ``before``, left open: (what closes it, its bytes); None when it is another
    file now, cannot be read or has more than ``cap`` bytes."""
    try:
        with contextlib.ExitStack() as stack:
            fd = os.open(path, _OPEN_FLAGS)
            stack.callback(_shut, fd)
            st = os.fstat(fd)
            if (st.st_ino, st.st_dev) != (before.st_ino, before.st_dev):
                return None
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw = handle.read(cap + 1)
            return (stack.pop_all(), raw) if len(raw) <= cap else None
    except (OSError, ValueError, TypeError):
        return None


def _read(path: Any, cap: int) -> bytes | None:
    """The bytes of a plain file of at most ``cap`` bytes, closed again."""
    before = _look(path)
    held = _hold(path, before, cap) if before else None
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


def _own_file(seen: os.stat_result, *paths: Path) -> bool:
    """True unless the inbox (its stat) is surely none of ``paths``, which the drill deletes or replaces."""
    for path in paths:
        try:
            if os.path.samestat(seen, os.stat(path)):
                return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _held(group: str, inputs: dict[str, Any]) -> list[str]:
    """The group's ports that an event has input for."""
    return [port for port in _ADAPTERS[group] if port in inputs]


def _whole(row: dict[str, Any], group: str) -> bool:
    """One whole event, of this group or of another known one."""
    if set(row) != EVENT_KEYS or not isinstance(row["inputs"], dict):
        return False
    if not all(isinstance(row[key], str) and row[key].strip() for key in ("event_id", "origin")):
        return False
    return bool(_held(group, row["inputs"])) or (bool(row["inputs"]) and all(
        name in _KNOWN_PORTS and isinstance(given, dict) for name, given in row["inputs"].items()))


def _bad_lines(raw: bytes, group: str) -> tuple[int, int]:
    """The number of the first unreadable line and how many there are, (0, 0) for none: each may have been
    this group's event."""
    first = count = 0
    for number, line in enumerate(io.BytesIO(raw), 1):  # splits at "\n" only and keeps it; no list of lines
        if not _LINE.fullmatch(line) or not _whole(_object(line)[0], group):
            first, count = first or number, count + 1
    return first, count


def _rows(path: Path) -> list[dict[str, Any]]:
    """The rows of a checked file as N6's own reader gives them."""
    rows, lines = _jsonl(path), path.read_bytes().count(b"\n")
    if len(rows) != lines:
        raise ValueError(f"N6 reads {len(rows)} rows from {lines} lines")
    return rows


def _events(rows: list[dict[str, Any]], group: str) -> dict[str, str | None]:
    """{event_id: content, None when it cannot be said} of this group's rows, in file order."""
    found: dict[str, str | None] = {}
    for row in rows:
        same = json.dumps(row, sort_keys=True)
        if _held(group, row["inputs"]) and found.setdefault(row["event_id"], same) != same:
            found[row["event_id"]] = None  # one id, two contents: which one was handled cannot be said
    return found


def _has_checks(given: Any) -> bool:
    return isinstance(given, dict) and "checks" in given


def _candidates(given: Any) -> list[dict[str, Any]]:
    """The candidates of an intseq input; [] when they are no list or one of them is no mapping."""
    raw = given.get("candidates") if isinstance(given, dict) else None
    return raw if isinstance(raw, list) and all(isinstance(one, dict) for one in raw) else []


def _has_fields(given: Any) -> bool:
    """An intseq input with candidates that all hold every required field."""
    held = _candidates(given)
    return bool(held) and all(_REQUIRED <= one.keys() for one in held)


# {group: (its port with old events, what the input of a new one shows)}
_NEW_FORM: dict[str, tuple[str, Callable[[Any], bool]]] = {
    "R17R18": ("ci_watch", _has_checks), "R31": ("intseq", _has_fields)}


def _old(rows: list[dict[str, Any]], group: str) -> set[str]:
    """The ids of the events that stand only before the group's first one of the new form; none without one."""
    if group not in _NEW_FORM:
        return set()
    port, is_new = _NEW_FORM[group]
    old: set[str] = set()
    new: set[str] = set()
    for row in rows:
        if port in row["inputs"]:
            (new if new or is_new(row["inputs"][port]) else old).add(row["event_id"])
    return old - new if new else set()


def _filled(given: dict[str, Any], seed: str) -> dict[str, Any]:
    """An intseq input with a good value for every required field that a candidate lacks; what it holds stays as
    it is. ``seed`` is 32 hex digits that the input does not hold, so no value made here repeats one of its own."""
    held, events = _candidates(given), given.get("events")
    ids = {one["id"] for one in held if isinstance(one.get("id"), str)}
    lanes = [one.get("lane") for one in events if isinstance(one, dict) and one.get("event") == "dispatch"] \
        if isinstance(events, list) else []
    # a candidate without an id may be the dispatched one
    free = iter(dict.fromkeys(lane for lane in lanes if isinstance(lane, str) and lane not in ids
                              and _LANE.fullmatch(lane) and _INT.match(lane)))
    shas = (f"{seed}{number:08x}" for number in itertools.count())
    out = []
    for one in held:
        pair = one.get("picks", one.get("patch_ids"))  # one patch-id per pick
        count = len(pair) if isinstance(pair, list) else 1
        good = {"id": next(free, f"INT-{next(shas)}") if "id" not in one else None,
                "picks": [next(shas) for _ in range(count)], "patch_ids": [next(shas) for _ in range(count)],
                "files": ["x"], "key": "manual", "protected": False, "age_s": 0, "base": given.get("main_sha")}
        out.append({**good, **one})
    return {**given, "candidates": out}


def _filled_ci(given: dict[str, Any]) -> list[dict[str, Any]]:
    """An old ci_watch input with a good list of required checks if it has none, and for a GREEN finish the same
    once more with green check runs for that list; what it holds stays as it is. Both, because N6 judges a red
    ledger only without green check runs and a green ledger only with them."""
    good = {"required": ["x"], **given}
    finish, names = good.get("finish"), good["required"]
    if not isinstance(finish, dict) or finish.get("status") != "GREEN":
        return [good]
    runs = [{"name": name, "head_sha": good.get("sha"), "status": "completed", "conclusion": "success"}
            for name in (names if isinstance(names, list) else [])]
    return [good, {**good, "checks": json.dumps({"total_count": len(runs), "check_runs": runs})}]


def _only_lacks_fields(group: str, event: dict[str, Any]) -> bool:
    """Whether an undecided old event is undecided only because its input lacks a field: N6's own adapter decides
    it with good values for the missing fields. The adapter reads the other values only after the fields, so
    nothing else shows a second fault."""
    port = _NEW_FORM[group][0]
    given = event["inputs"][port]
    if port == "ci_watch":
        filled = _filled_ci(given) if isinstance(given, dict) else []
    elif all(_REQUIRED <= one.keys() for one in _candidates(given)):  # true for none: nothing to fill
        return False
    else:
        filled = [_filled(given, hashlib.sha256(json.dumps(event).encode("ascii")).hexdigest()[:32])]
    return any(_decided(group, json.dumps({**event, "inputs": {**event["inputs"], port: one}})) for one in filled)


def _left_out(group: str, line: str | None, old: set[str]) -> str | None:
    """Why there is nothing to hand over, None for an event that is played. "status": a whole reader event whose
    status the reader does not judge, the shadow writes no row for it. The others are undecided events of
    ``old`` whose only fault is a missing field: "required" and "checks" are what a ci_watch event lacks,
    "fields": a candidate of an intseq event lacks a required one."""
    if line is None:
        return None
    event = json.loads(line)
    if group == "R26":
        given = event["inputs"].get("reader")
        return "status" if valid(given) and given["status"] not in STATUS_WORDS else None
    if event["event_id"] not in old or _decided(group, line) or not _only_lacks_fields(group, event):
        return None
    if group == "R31":
        return "fields"
    return "checks" if "required" in event["inputs"]["ci_watch"] else "required"


def _why_out(why: list[str]) -> str | None:
    """How many events were left out, in words; None for none."""
    if not why:
        return None
    if "status" in why:
        return f"{len(why)} events left out: the reader does not judge their status"
    if "fields" in why:
        return f"{len(why)} old train events without all candidate fields left out"
    return (f"{why.count('required')} old CI events without a required list and "
            f"{why.count('checks')} old green CI events without checks left out")


def _decided(group: str, line: str | None) -> bool:
    """Whether every port of the group that the event holds reaches a decision."""
    try:
        inputs = json.loads(line)["inputs"]
        judged = [_ADAPTERS[group][port](inputs[port]) for port in _held(group, inputs)]
    except Exception:  # noqa: BLE001  an adapter that cannot read the event has not handled it
        return False
    return bool(judged) and all(one is not None and one[0] in ("agree", "disagree") for one in judged)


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
    events = _events(_rows(copy), group)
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


def _read_rows(raw: bytes, root: Path) -> list[dict[str, Any]]:
    """The inbox's rows, read from a private copy: N6's reader takes a path, and the inbox's own path may
    lead to another file by now."""
    with tempfile.TemporaryDirectory(prefix="n6drill-", dir=root) as temp:
        copy = Path(temp) / "inbox.jsonl"
        copy.write_bytes(raw)
        return _rows(copy)


def _play(group: str, events: dict[str, str | None], root: Path) -> dict[str, int]:
    lines = [line + "\n" for line in events.values() if line is not None]
    first, second = len(lines) // 3, 2 * len(lines) // 3
    with tempfile.TemporaryDirectory(prefix="n6drill-", dir=root) as temp:
        copy, ledger = Path(temp) / "inbox.jsonl", Path(temp) / "ledger.jsonl"
        copy.touch()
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


def _old_receipt(group: str, target: Path) -> dict[str, Any] | None:
    """The receipt on disk, {} when there is none, None when it is not a valid one."""
    try:
        os.lstat(target)
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    old, _ = _object(_read(target, RECEIPT_MAX_BYTES) or b"")
    valid = (set(old) == RECEIPT_KEYS and old["group"] == group and type(old["passed"]) is bool
             and old["kind"] in KINDS and _count(old["lost"]) and _count(old["doubled"])
             and _zoned(old["ts"]) and not (old["passed"] and (old["lost"] or old["doubled"])))
    return old if valid else None


def _drop_lock(handle: int, lock: Path) -> None:
    """Close ``handle`` and delete ``lock`` if that is still its file."""
    with contextlib.suppress(OSError):
        mine = os.fstat(handle)
        os.close(handle)
        if os.path.samestat(mine, os.lstat(lock)):  # never a file that a swapped folder has there
            os.unlink(lock)


def _make_lock(lock: Path) -> int:
    """An open handle on ``lock``, created here and marked as a lock of this tool."""
    handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0))
    try:
        if os.write(handle, LOCK_MARK) != len(LOCK_MARK):
            raise OSError("the lock's mark was cut short")
    except OSError:
        _drop_lock(handle, lock)
        raise
    return handle


def _put_back(aside: Path, lock: Path) -> Refused | None:
    """Give the file ``aside`` its name ``lock`` again; a refusal that names it when it has to stay."""
    try:
        os.link(aside, lock)  # unlike a rename it never replaces a file, on any system
        os.unlink(aside)
    except OSError:
        return Refused(f"a file found at {lock.name} is kept as {aside.name}: if {lock.name} is "
                       "not that file, move it back by hand")
    return None


def _take_lock(lock: Path, first: os.stat_result, seen: os.stat_result) -> int | Refused | None:
    """An open handle on ``lock``, created by this call; None when it stays taken for LOCK_WAIT_S or its
    folder is no longer the one ``first`` was read from, or the lock is the inbox (its stat ``seen``); a
    refusal of its own when a file there is not a lock of this tool."""
    # shortcut: only Windows keeps a held lock from being deleted as left over, use flock to run elsewhere
    # shortcut: a folder swapped between the last check and a delete is not seen, delete by handle if
    # someone hostile can write next to the receipts
    end, taken_over = time.monotonic() + LOCK_WAIT_S, False
    while True:
        if _moved(lock.parent, first):  # neither create nor take over a lock in another folder
            return None
        try:
            if not os.path.lexists(lock):  # Windows creates the missing target of a link that leads nowhere
                return _make_lock(lock)
        except (FileExistsError, PermissionError):  # Windows says the second while a delete is pending
            pass
        with contextlib.suppress(OSError):  # gone by now, or its writer still has it open
            left = os.lstat(lock)  # no writer of this tool leaves a folder or a link there
            if (not taken_over and _plain(left) and time.time() - left.st_mtime > LOCK_STALE_S
                    and not _moved(lock.parent, first)):
                if _own_file(seen, lock):
                    return None
                held = _read(lock, len(LOCK_MARK)) if left.st_size == len(LOCK_MARK) else b""
                if held is None:  # gone by now, or not readable: that says nothing about whose it is
                    raise OSError("unreadable lock")
                if held != LOCK_MARK:
                    return Refused(f"{lock.name} is taken by a file that is not a lock of this tool; if no "
                                   "run uses it, move it away by hand")
                taken_over = True
                # An inbox, this run's or another's, could be renamed to the lock's name right here. A rename
                # destroys nothing, so what was moved away is looked at once more before it is deleted.
                aside = lock.with_name(f"{lock.name}.{os.urandom(8).hex()}")
                os.rename(lock, aside)
                held, own = _read(aside, len(LOCK_MARK)), _own_file(seen, aside)
                if held == LOCK_MARK and not own:
                    os.unlink(aside)
                    continue
                back = _put_back(aside, lock)
                if held is not None or own or (back and os.path.lexists(aside)):
                    return back
                taken_over = False  # another run moved the same left-over lock at the same time: look again
        if time.monotonic() >= end:
            return None
        time.sleep(LOCK_GAP_S)


def _locked(group: str, place: tuple[Path, os.stat_result], work: Callable[[], Drill | Refused],
            seen: os.stat_result) -> Drill | Refused:
    """What ``work`` returns, done while this call holds the group's lock."""
    folder, first = place
    lock = folder / f"{group}.lock"
    try:
        handle = _take_lock(lock, first, seen)
        if isinstance(handle, Refused):
            return handle
        if handle is None:
            return Refused(f"{lock.name} is taken, is the inbox, cannot be created or its folder was "
                           "swapped")
        try:
            return work()
        finally:
            _drop_lock(handle, lock)
    except (OSError, ValueError) as error:
        return Refused(f"receipt not written: {type(error).__name__}")


def _publish(group: str, place: tuple[Path, os.stat_result], counts: dict[str, int] | None, now: Any,
             seen: os.stat_result, reason: str | None = None) -> Drill | Refused:
    """Check the old receipt and replace it; only inside ``_locked``. Without ``counts`` this is the
    retraction: nothing is measured yet, so it says passed False."""
    ts = _stamp(now)
    if ts is None:
        return Refused("now must be a datetime with a time zone")
    # A side that handled nothing means the group was never handed back.
    got = counts or {N6: 0, CONVEYOR: 0, "lost": 0, "doubled": 0}
    passed = got["lost"] == 0 and got["doubled"] == 0 and got[N6] > 0 and got[CONVEYOR] > 0
    receipt = {"group": group, "passed": passed, "kind": "rehearsal", "lost": got["lost"],
               "doubled": got["doubled"], "ts": ts}
    folder, first = place
    target = folder / f"{group}.json"
    if _moved(folder, first):  # the open lock keeps only Windows from renaming the folder
        return Refused("the receipt folder was swapped")
    old = _old_receipt(group, target)
    if old is None:
        return Refused("the existing receipt is unreadable; it is left as it is")
    if old.get("kind") == "live":
        return Refused(f"a rehearsal does not replace a live receipt (this one: {counts or 'not run'})")
    if _own_file(seen, target):
        return Refused("the receipt is the inbox now, or cannot be told apart from it")
    _write(folder, target, (json.dumps(receipt) + "\n").encode("ascii"))
    return Drill(receipt, got[N6], got[CONVEYOR], reason)


def _rehearse(group: str, root: Any, inbox: Any, before: os.stat_result, place: tuple[Path, os.stat_result],
              now: Any) -> Drill | Refused:
    if _folder(root) is None:
        return Refused("root is not a plain folder")
    with contextlib.ExitStack() as pin:  # open, not read: Windows lets nobody rename it onto the receipt
        with contextlib.suppress(OSError):
            pin.callback(_shut, os.open(inbox, _OPEN_FLAGS))
        retracted = _publish(group, place, None, now, before)
    if isinstance(retracted, Refused):
        return retracted  # the older receipt still counts, so there must be no result it could hide
    held = _hold(inbox, before, INBOX_MAX_BYTES)
    if held is None:
        return Refused("the inbox is not a readable plain file within the size cap")
    opened, raw = held
    with opened:
        first_bad, bad = _bad_lines(raw, group)
        if bad:
            counts = {N6: 0, CONVEYOR: 0, "lost": bad, "doubled": 0}
            return _publish(group, place, counts, now, before, f"unreadable line {first_bad}")
        work = _folder(root)  # checked again right before its use
        if work is None:
            return Refused("root is not a plain folder")
        try:
            rows = _read_rows(raw, work[0])
            found, old = _events(rows, group), _old(rows, group)
            out = {eid: why for eid, line in found.items() if (why := _left_out(group, line, old))}
            events = {eid: line for eid, line in found.items() if eid not in out}
            reason = _why_out(list(out.values()))
            if len(events) < MIN_EVENTS:
                few = f"{len(events)} events for {group}, needs {MIN_EVENTS}"
                return Refused(f"{few}; {reason}" if reason else few)
            counts = _play(group, events, work[0])
        except (OSError, ValueError) as error:
            return Refused(f"the rehearsal did not finish: {type(error).__name__}: {error}")
        if sum(counts.values()) != len(events):
            return Refused(f"the counts do not add up to {len(events)}: {counts}")
        return _publish(group, place, counts, now, before, reason)


def rehearse(group: Any, root: Any, inbox: Any, receipts: Any, now: Any) -> Drill | Refused:
    """Play one hand-back of ``group`` on a temp copy of its inbox events; write the receipt."""
    if not _known(group):
        return Refused("unknown group")
    place = _folder(receipts)
    if place is None:
        return Refused("the receipt folder is not a plain folder")
    # Which file the inbox is must be known before the lock: taking over a left-over lock deletes it.
    before = _look(inbox)
    if before is None:
        return Refused("the inbox is not a readable plain file within the size cap")
    if _own_file(before, place[0] / f"{group}.lock", place[0] / f"{group}.json"):
        return Refused("the inbox is this group's own lock or receipt, or cannot be told apart from it")
    return _locked(group, place, lambda: _rehearse(group, root, inbox, before, place, now), before)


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
