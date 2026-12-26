# pyright: strict
"""N6-03: the shadow comparator, N6's verdict against the conveyor's for each lane, read-only.

``load`` reads one conveyor snapshot (``build/conveyor/lanes.json``, ``build/conveyor/events.jsonl``,
``build/reports/<lane>.md``, and the slices' declared chains in ``build/conveyor/backlog.json`` and
``build/conveyor/autopilot.json``) through the REQUIRED injected reader, N6-01 sight's guarded
``N6.read`` (this module stays off the app's import graph, so it never imports the root);
it raises ``TornSnapshot`` when the state moves under it or any part does not parse. With
``wanted`` (N6SNAPFAST1, the runner's pass) it reads only the reports of the lanes the caller can still
judge, and a lanes.json that moved leaves out the lanes that moved and those that lean on them
(``_left``) instead of refusing them all. ``compare``
then records, per lane in ``lanes.json``, agree / disagree / false_pass / excluded with a reason
(the orchbot agreement pattern: records plus totals). This module writes nothing at all; the
caller persists the result through the N6 notes sink (``N6.note``), never under build/conveyor/.

The conveyor's FINAL verdict (kit: "the conveyor's final accept/block verdict") is chain-aware:
a lane that finished PASS is a block when a chained check it started (ledger ``chain`` event,
src == lane) finished blocked, as CDX-N6-01 overrode N6-01. N6 applies the same chain rule.
A row is final, so a finished PASS lane whose slice declares a chain passes only when that whole
chain is through: the newest lane of every declared review finished PASS and, with INT in it, its
newest landing step has landed. In every other moment it waits, unless a chained check already blocks
it. A lane of the single-review trial (a "tekinc" field on its chain events) waits until its CLREV and
its CDX both passed, for ever when the trial never samples it. A lane whose declared chain is not known
always waits; a chain the conveyor refused waits until the work lands. A lane handed to a REBASE lane
gets no row (that lane brings it), unless a check chained before that blocks it. N6ROWS1: a slice
handed to the fix of its prescreen (``with_handovers``) reads the same way, and a review lane counts
by its name too (``review_lanes``), for the orchestrator may queue one by hand; such a review is
judged by its own last ``finish`` event (``chain_index``), not by what heal() wrote on it. A block row says
"blocked at its first finish": it stays as written, although the conveyor's heal() may turn that
lane to PASS later.

B2+: N6 says PASS only when the report's first line is ``STATUS: PASS``, the lane state is
finished PASS, the report has exactly one 40-hex COMMIT and that sha equals the injected git
``head`` (the ledger's sha is copied from the report, so it is not evidence); a missing or
different head is "unknown", never agree. The one other PASS form is a single exact
``COMMIT: none`` line, bare or with one bracketed remark (``_no_commit``), on a lane whose
``files`` grant names nothing beyond build/reports/. A lane with a chain child absent or unfinished is
excluded until the conveyor's final verdict exists; N6 says unknown for it, never PASS. Report text alone never yields PASS.

G02 (R33, R25): ``supervise_shadow`` runs the supervisor over the same snapshot, one decision per
conveyor scheduling event (``dispatch`` = start; ``disk_hold`` / ``outage_hold`` / a ``pace_gate``
with a reason = hold), and records agree / disagree / false_pass (N6 would start where the
conveyor held) / unknown in the same records + totals + agreement shape. ``decide`` is injected
(the caller passes ``work_supervisor.supervise`` over a Situation built from the event, with no
pause file or n6 dir, so nothing is read or acted on); its decision counts as a start when its
``constraint`` is "any", or "non_claude_only" for a dispatch whose lane in ``lanes.json`` has
worker codex or jules (the event carries no worker; absent = claude, anything else fails closed to
hold), or for a ``disk_hold`` / ``outage_hold``: those stop every worker while N6 would still start
codex/jules, so they are false_pass. Only ``pace_gate`` is a Claude-only hold: there it holds and
agrees. It never raises on a bad decision: that is "unknown".
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast

BLOCK = frozenset({"BLOCKED", "DROPPED", "STUCK", "PARTIAL", "MISSING"})
# ponytail: CI-set statuses are excluded as orchbot does; judge them once N6 reads CI results.
EXCLUDED = frozenset({"GREEN", "COMPLETE", "INTEGRATED"})
VERDICTS = ("agree", "disagree", "false_pass", "excluded", "unknown")
# conveyor.py track: a report written later still finishes such a lane, so its status is not final
_LATE = ("DEAD", "MISSING")
# conveyor.py: the steps that move a lane's work to main; src names every lane they carry
_LANDING_STEPS = ("TRAIN-READY", "TRAIN", "TRAIN-LANDED", "TRAIN-RED", "TRAIN-PARKED", "TRAIN-INVALID",
                  "REBASE", "INT", "INT-RERUN")
_TRAIN = re.compile(r"(?i)INT-TRAIN\d+")  # conveyor.py TRAIN_RE
_LANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SHA = re.compile(r"[0-9a-f]{40}")
# the no-commit line with a remark: one pair of round brackets, not blank, nothing after it. Its
# characters are a closed set: printable ASCII without round brackets, and the Turkish letters
_TURKISH = "çğıöşüÇĞİÖŞÜ"
_REMARK = re.compile(rf"COMMIT: none (\( *[!-'*-~{_TURKISH}][ -'*-~{_TURKISH}]*\))")
_REMARK_MAX = 200  # brackets included
_HEX_WORD = re.compile(  # may name a commit
    rf"(?<![0-9a-zA-Z{_TURKISH}])[0-9a-fA-F]{{7,40}}(?![0-9a-zA-Z{_TURKISH}])")
# N6SNAP1: the byte cap on a report N6 reads, judges and keeps under build/n6/snap/.
SNAP_MAX_BYTES = 256 * 1024
# the cap on each of the conveyor's two slice files (conveyor.py POLISH_READ_MAX)
DECLARED_MAX_BYTES = 8 << 20
_CHILD = ("CLREV-", "CDX-", "INT-")  # conveyor.py names a chained check "<step>-<src>"
_RERUN = re.compile(r"(.+)R([1-9][0-9]{0,3})")  # "CDX-<src>R<n>": the review of <src> asked again
_AGAIN = re.compile(r"(.+)(?:R\d+|FIX\d*)")  # a rerun's or FIX lane's name, behind its slice's
# conveyor.py: the two events it writes when a prescreen finding sends a slice on to a fix lane
_PRESCREEN_ROUTE = "ön tarama"
_PRESCREEN_REFUSAL = "prescreen fix queued"
_LENT = " BLOCKED"  # chain_index: "<review> BLOCKED" is a review queued by hand that did not end PASS
NO_REPORT = " without a report"  # chain_index: "<review> without a report" waits for a late report
# conveyor.py ID_RE ([A-Za-z0-9_-]+) and LANE_RE together: the slice id that names a file
_SNAP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])")


def snap_id_ok(lane: object) -> bool:
    """True for a lane id that may name a snapshot file: the conveyor slice id pattern (no path
    part, drive, dot or separator) and no Windows device name."""
    return (isinstance(lane, str) and _SNAP_ID.fullmatch(lane) is not None
            and _RESERVED.fullmatch(lane) is None)


def _decode(data: bytes) -> str:
    """Report bytes as the judged text, as a text-mode utf-8 read gives it: strict utf-8 (a bad
    byte raises UnicodeDecodeError), no leading BOM, universal newlines."""
    return data.decode("utf-8").removeprefix("﻿").replace("\r\n", "\n").replace("\r", "\n")


class TornSnapshot(ValueError):
    """A snapshot that changed while it was read, or a part that does not parse."""


@dataclass(frozen=True)
class Snapshot:
    lanes: dict[str, dict[str, Any]]
    events: tuple[dict[str, Any], ...]
    reports: dict[str, str | None]
    padded: tuple[int, ...] = ()  # events.jsonl line numbers whose leading NUL fill was dropped
    unreadable: dict[str, str] = field(default_factory=dict)  # lane -> why its report did not read
    raw: dict[str, bytes] = field(default_factory=dict)  # lane -> the report bytes read (N6SNAP1)
    # lane -> the chain its slice declares, () = none; no entry or None (two chains, a bad one) = unknown
    declared: dict[str, tuple[str, ...] | None] = field(default_factory=dict)
    judge: frozenset[str] | None = None  # the lanes ``compare`` may judge; None = all, the full read
    left: frozenset[str] = frozenset()  # lanes that moved during the read, or lean on one that did


def _json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise TornSnapshot(f"{what} does not parse: {error}") from error


def _strict(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def _no_constant(name: str) -> Any:
    raise ValueError(f"not JSON: {name}")


def _declared(conveyor: Path, read: Callable[[Path], str]) -> dict[str, tuple[str, ...] | None]:
    """Slice id -> its declared chain, from every slice the conveyor knows. A file that is not
    there names no slice (legal for the conveyor; its lanes then wait), any other fault is torn."""
    found: dict[str, tuple[str, ...] | None] = {}
    for name, keys in (("backlog.json", ("slices",)), ("autopilot.json", ("slices", "chain_slices"))):
        try:
            text = read(conveyor / name)
            if len(text.encode("utf-8")) > DECLARED_MAX_BYTES:
                raise ValueError(f"over {DECLARED_MAX_BYTES} bytes")
            data: Any = json.loads(text, object_pairs_hook=_strict, parse_constant=_no_constant)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError) as error:  # ValueError: bad utf-8 or JSON too
            raise TornSnapshot(f"{name} does not read: {error}") from error
        if name == "backlog.json" and isinstance(data, list):  # conveyor.py load_backlog takes both
            data = {"slices": cast(list[Any], data)}
        if not isinstance(data, dict) or (name == "backlog.json" and "slices" not in data):
            raise TornSnapshot(f"{name} has no slices")
        for key in keys:
            rows = cast(dict[str, Any], data).get(key, [])
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in cast(list[Any], rows)):
                raise TornSnapshot(f"{name} {key} is not a list of objects")
            for row in cast(list[dict[str, Any]], rows):
                lane, steps = row.get("id"), row.get("chain", [])
                if type(lane) is not str:
                    continue  # it names no lane
                chain = (tuple(cast(list[str], steps)) if isinstance(steps, list)
                         and all(type(step) is str and step.strip() for step in cast(list[Any], steps)) else None)
                found[lane] = chain if found.get(lane, chain) == chain else None
    return found


def _lanes(text: str) -> dict[str, dict[str, Any]]:
    """One reading of lanes.json; anything but plain lane names -> state objects is torn."""
    lanes = _json(text, "lanes.json")
    if not isinstance(lanes, dict) or not all(isinstance(v, dict) for v in lanes.values()):  # pyright: ignore[reportUnknownVariableType]
        raise TornSnapshot("lanes.json is not a lane -> state mapping")
    for lane in cast(dict[str, Any], lanes):
        if not _LANE.fullmatch(lane):
            raise TornSnapshot(f"lanes.json names a malformed lane: {lane!r}")
    return cast(dict[str, dict[str, Any]], lanes)


def _events(raw: str) -> tuple[tuple[dict[str, Any], ...], tuple[int, ...]]:
    """The events of events.jsonl, and the line numbers whose NUL fill was dropped."""
    # A writer that dies mid-append can leave NUL zero fill; the next append lands after it.
    # Only that fill is dropped (leading, or trailing at EOF); any other bad line stays fatal.
    text = raw.rstrip("\x00")
    if raw and not text:
        raise TornSnapshot("events.jsonl is only NUL fill")  # a lost ledger is not an empty one
    if text and not text.endswith("\n"):
        raise TornSnapshot("events.jsonl ends in a partial line")
    # split on "\n" only: splitlines would cut a record at a U+2028 / U+0085 inside a string
    lines = text.split("\n")[:-1] if text else []
    parsed: list[Any] = []
    padded: list[int] = []
    for number, line in enumerate(lines, 1):
        body = line.lstrip("\x00")
        if body != line:
            padded.append(number)
        if body.strip():
            parsed.append(_json(body, f"events.jsonl line {number}"))
    if raw != text:
        padded.append(len(lines) + 1)  # NUL fill at EOF, reported as the line after the last
    if not all(isinstance(e, dict) for e in parsed):
        raise TornSnapshot("an events.jsonl line is not an object")
    return cast(tuple[dict[str, Any], ...], tuple(parsed)), tuple(padded)


def _named_after(name: str) -> Iterator[str]:
    """The lanes a lane's bare name points at: its review's or INT's slice ("CDX-S", "INT-S-R2"), the
    first run of a rerun ("SR2") and the slice of a FIX lane ("SFIX1", "S-FIX1")."""
    for prefix in _CHILD:
        if name.startswith(prefix):
            yield name.removeprefix(prefix)
    again = _AGAIN.fullmatch(name)
    if again:
        yield again[1]
        yield again[1].removesuffix("-")


def _touched(events: Iterable[dict[str, Any]]) -> Iterator[str]:
    """Every name the events give in a field of their own (lane, src, id, slice, lanes, ...), read
    without knowing the kinds: a landing step's src is a comma list, ``lanes`` a JSON list. What is
    no lane of lanes.json drops out in ``_left``."""
    for event in events:
        for value in event.values():
            for part in cast(list[Any], value) if isinstance(value, list) else [value]:
                if isinstance(part, str):
                    yield from part.split(",")


def _left(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]],
          events: tuple[dict[str, Any], ...], fresh: tuple[dict[str, Any], ...] = ()) -> frozenset[str]:
    """The lanes nobody may judge from ``before``: each one whose entry changed, came or went until
    ``after`` or that one of the ``fresh`` events (came during the read) names, and each one whose
    verdict or row can lean on such a lane, by a chain event or by name, at any distance. It rather
    names a lane too many: that lane waits for the next pass."""
    named = before.keys() | after.keys()
    # compared as JSON text, for 1 == True == 1.0 in Python and NaN is not even itself
    todo = [name for name in named if name not in before or name not in after
            or json.dumps(before[name], sort_keys=True) != json.dumps(after[name], sort_keys=True)]
    todo += _touched(fresh)
    carries: dict[str, set[str]] = {}  # chained child -> the lanes that wait for its result
    for event in with_handovers(events):
        if event.get("event") == "chain":
            carries.setdefault(str(event.get("id")), set()).update(src_lanes(event))
    left: set[str] = set()
    while todo:
        name = todo.pop()
        if name not in left:
            left.add(name)
            todo += [*carries.get(name, ()), *_named_after(name)]
    return frozenset(left & named)


def load(root: str | os.PathLike[str], *, read: Callable[[Path], str],
         read_bytes: Callable[[Path], bytes] | None = None,
         wanted: Callable[[Snapshot], Iterable[str]] | None = None) -> Snapshot:
    """One consistent snapshot: lanes.json is read first and last and must not change.

    With ``read_bytes`` (N6SNAP1) each report is read ONCE as bytes (the reader caps them at
    SNAP_MAX_BYTES + 1): the judged text is decoded from those bytes and the bytes are kept in
    ``raw``; a report over the cap is unreadable, never parsed.

    With ``wanted`` it names, from the snapshot without reports, the lanes to judge: only their reports
    are read. Behind them events.jsonl is read once more, and that text is the snapshot's: an event
    can come before its lanes.json entry does. A lanes.json that changed (but still parses) and an
    event that came between the two reads take the lanes of ``_left`` out of ``judge`` and of the
    reports instead of refusing the snapshot."""
    conveyor = Path(root) / "build" / "conveyor"
    first = read(conveyor / "lanes.json")
    lanes = _lanes(first)
    reports: dict[str, str | None] = {}
    unreadable: dict[str, str] = {}
    kept: dict[str, bytes] = {}

    def read_reports(names: Iterable[str]) -> None:
        for lane in names:
            path = Path(root) / "build" / "reports" / f"{lane}.md"
            try:
                if read_bytes is None:
                    # the conveyor reads reports as utf-8-sig, so a leading BOM is not report text
                    reports[lane] = read(path).removeprefix("﻿")
                else:
                    data = kept[lane] = read_bytes(path)
                    if len(data) > SNAP_MAX_BYTES:
                        reports[lane] = None
                        unreadable[lane] = f"report over {SNAP_MAX_BYTES} bytes"
                        continue
                    reports[lane] = _decode(data)
            except FileNotFoundError:
                reports[lane] = None
            except (UnicodeDecodeError, OSError) as error:  # one lane's bad report, not the pass
                reports[lane] = None
                unreadable[lane] = f"{type(error).__name__}: {error}"

    if wanted is None:
        read_reports(lanes)  # lanes.json names the lanes, never the reports directory
    log = read(conveyor / "events.jsonl")
    events, padded = _events(log)
    declared = _declared(conveyor, read)
    judge: frozenset[str] | None = None
    fresh: tuple[dict[str, Any], ...] = ()  # the events that came while the reports were read
    if wanted is not None:
        judge = frozenset(wanted(Snapshot(lanes, events, {}, padded, declared=declared))) & lanes.keys()
        read_reports(sorted(judge))
        again = read(conveyor / "events.jsonl")
        if again != log:
            if not again.startswith(log):  # not only appended to: which events are new is unknown
                raise TornSnapshot("events.jsonl was rewritten while the snapshot was read")
            known = len(events)
            events, padded = _events(again)
            fresh = events[known:]
            judge &= frozenset(wanted(Snapshot(lanes, events, {}, padded, declared=declared)))
    # ponytail: lanes.json is the re-read anchor. An event later than the last read of events.jsonl
    # is not seen: what is judged is the state at that read, and there is no further loop.
    left: frozenset[str] = frozenset()
    last = read(conveyor / "lanes.json")
    if last != first and judge is None:
        raise TornSnapshot("lanes.json changed while the snapshot was read")
    if judge is not None and (last != first or fresh):
        left = _left(lanes, _lanes(last), events, fresh)
        judge -= left
        for lane in reports.keys() - judge:  # what was read of a lane that is not judged is not kept or told
            for part in (reports, unreadable, kept):
                part.pop(lane, None)
    return Snapshot(lanes, events, reports, padded, unreadable, kept, declared, judge, left)


def src_lanes(event: dict[str, Any]) -> list[str]:
    """The lanes a chain event's src names: a landing step joins the lanes it carries by commas."""
    src = event.get("src")
    if not isinstance(src, str):
        return []
    return src.split(",") if event.get("step") in _LANDING_STEPS else [src]


def with_handovers(events: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """The events, and behind each complete prescreen handover one REBASE step that says the same.
    Complete is the pair the conveyor writes, in its order: ``autofix_queued`` by the prescreen
    route, then ``chain_refused`` for that fix, of one src. One of them alone, or a src or id that
    is no plain lane name, hands nothing over."""
    fixes: dict[str, str] = {}  # src -> the fix lane its prescreen queued
    for event in events:
        yield event
        kind, src, fix = event.get("event"), event.get("src"), event.get("id")
        if type(src) is not str:
            continue
        if (kind == "autofix_queued" and event.get("route") == _PRESCREEN_ROUTE and type(fix) is str
                and _LANE.fullmatch(src) and _LANE.fullmatch(fix)):
            fixes[src] = fix
        elif kind == "chain_refused" and event.get("reason") == _PRESCREEN_REFUSAL and src in fixes:
            yield {"event": "chain", "step": "REBASE", "src": src, "id": fixes.pop(src), "prescreen": True}


def _review_of(snap: Snapshot, name: str) -> tuple[str, str, int] | None:
    """(slice, step, run) of a review lane's name, or None. The whole rest of the name is the slice
    when there is one of that name: CDX-AR2 reviews AR2, and only without an AR2 is it A's rerun."""
    step, _, src = name.partition("-")
    if step not in ("CLREV", "CDX"):
        return None
    if src in snap.lanes or src in snap.declared:
        return src, step, 0
    again = _RERUN.fullmatch(src)
    if step == "CDX" and again and again[1] in snap.lanes:
        return again[1], step, int(again[2])
    return None


def review_lanes(snap: Snapshot, belongs: Callable[[str, str], bool] = lambda lane, name: True,
                 ) -> dict[tuple[str, str], tuple[int, str]]:
    """(slice, "CLREV" | "CDX") -> (run, the lane of lanes.json that is this review by its name),
    with or without a chain event. Of the CDX runs that belong to the slice the highest number decides."""
    best: dict[tuple[str, str], tuple[int, str]] = {}
    for name in snap.lanes:
        found = _review_of(snap, name)
        if found and belongs(found[0], name):
            src, step, run = found
            best[src, step] = max(best.get((src, step), (-1, "")), (run, name))
    return best


def _step_is_final(snap: Snapshot, step: str, child_id: str, pushed: set[str]) -> bool:
    """Whether the lanes a landing step carries can no longer get another result."""
    child = snap.lanes.get(child_id, {})
    status, ci = child.get("status"), child.get("ci")
    sha = cast(dict[str, object], ci).get("sha") if isinstance(ci, dict) else None
    if step == "TRAIN-LANDED":
        return True
    if step == "TRAIN-PARKED":  # a parked train that reads GREEN is a contradiction: wait
        return status != "GREEN"
    if step in ("INT", "INT-RERUN"):  # a GREEN INT that lost its fast-forward gets a rerun
        return status != "GREEN" or (type(sha) is str and sha in pushed)
    return False  # queued or riding; a red or invalid train is rebuilt from the same members


def chain_index(snap: Snapshot) -> dict[str, list[str]]:
    """src lane -> its chained child ids in event order, built in one pass over the events
    (DETOX-N6SHADOWDIAG1: a scan per lane was O(lanes x events) and ran past the 120 s kill).
    A lane's newest landing step decides alone, also when its INT took that step.
    While the step is not final the child is "<step> <id>": a lane id has no space, so that child
    stays pending and no KPI row is written, for a row is written once and never corrected. The
    other waits have the same form: "refused chain" (until a landing step), "chain unknown",
    "declared chain", "second review", "<review> without a finish event" (or "a report") and, for ever,
    "handed to <REBASE lane>": a REBASE ends the lane's own story, later steps are not read. A
    prescreen's fix lane ends it in the same way.
    A finished review queued by hand is judged by its own last finish event alone: heal() gives a
    blocked CDX-AFIX the status of CDX-AFIX2, the review of another slice, so the status in lanes.json
    is not asked. No report is read, so every reader of the event log gets the same answer. Without a
    finish event nobody knows its own result, and after MISSING or DEAD a report may still come: the
    lane waits. To a slice that was handed over belong the reviews that finished before that or that
    its chain events name; a later one is its heir's."""
    index: dict[str, list[str]] = {}
    newest: dict[str, tuple[str, str]] = {}  # lane -> its newest landing step and that step's id
    carried: dict[str, list[str]] = {}  # INT -> the lanes whose work it carries
    handed: dict[str, int] = {}  # lane whose work a REBASE lane took -> the position of that event
    pushed: set[str] = set()
    refused: dict[str, None] = {}
    checks: dict[tuple[str, str], str] = {}  # (lane, review step) -> its newest child
    trial: set[str] = set()  # lanes whose second review the conveyor may chain after the landing
    finishes: dict[str, list[tuple[int, object]]] = {}  # lane -> position and status of its own finish events
    untold: dict[str, str] = {}  # lane -> its review queued by hand with no result of its own yet, and why
    proven: set[tuple[str, str]] = set()  # (lane, review step) queued by hand that ended PASS

    def told(lane: str, name: str) -> tuple[int, object] | None:
        """The last finish of review ``name`` that counts for ``lane``: until its handover, if it has one."""
        ends = finishes.get(name, [])
        last = bisect_left(ends, handed[lane], key=lambda end: end[0]) if lane in handed else len(ends)
        return ends[last - 1] if last else None

    for at, event in enumerate(with_handovers(snap.events)):
        src, step, child_id = event.get("src"), event.get("step"), str(event.get("id"))
        sha, lane = event.get("sha"), event.get("lane")
        if event.get("event") == "finish" and type(lane) is str:
            finishes.setdefault(lane, []).append((at, event.get("status")))
        if event.get("event") == "push" and type(sha) is str:
            pushed.add(sha)
        if event.get("event") == "chain_refused" and isinstance(src, str):
            refused[src] = None
        if event.get("event") != "chain" or not isinstance(src, str):
            continue
        if src in handed:
            continue
        if "prescreen" in event and snap.lanes.get(src, {}).get("status") in tuple(BLOCK):
            continue  # its own block row stands
        if step not in _LANDING_STEPS:
            checks[src, str(step)] = child_id
            index.setdefault(src, []).append(child_id)
            if "tekinc" in event:
                trial.add(src)
            continue
        lanes = list(dict.fromkeys(m for lane in src_lanes(event) for m in (lane, *carried.get(lane, []))))
        if "tekinc" in event:
            trial.update(lanes)
        newest.update({lane: (str(step), child_id) for lane in lanes if lane not in handed})
        if step == "REBASE":
            for member in lanes:
                handed.setdefault(member, at)
        elif not str(step).startswith("TRAIN"):
            carried[child_id] = lanes
    reviews = review_lanes(snap, lambda lane, name: (
        lane not in handed or told(lane, name) is not None or name in index.get(lane, ())))
    for (lane, step), (run, child_id) in reviews.items():
        if snap.lanes.get(lane, {}).get("status") in tuple(BLOCK):
            continue  # a blocked lane has its verdict: a review queued by hand must not make it wait
        parsed = [(c, _review_of(snap, c)) for c in index.get(lane, [])]
        kept = [c for c, of in parsed if of is None or of[:2] != (lane, step) or of[2] >= run]
        if child_id not in kept:  # queued by hand
            ended = told(lane, child_id)
            if lane not in handed and snap.lanes[child_id].get("finished") is not True:
                kept.append(child_id)
            elif ended is None:
                untold.setdefault(lane, f"{child_id} without a finish event")  # a late report is waited for first
            elif ended[1] in _LATE:
                untold[lane] = f"{child_id}{NO_REPORT}"
            elif ended[1] == "PASS":
                proven.add((lane, step))
            else:
                kept.append(f"{child_id}{_LENT}")
        index[lane] = kept
        checks[lane, step] = child_id
    for lane, (step, child_id) in newest.items():
        if _step_is_final(snap, step, child_id, pushed):
            index.setdefault(lane, []).append(child_id)
        elif not _blocked_child(snap, lane, index):  # a blocked check decides, whatever lands
            index[lane] = ([f"handed to {child_id}"] if step == "REBASE"
                           else [*index.get(lane, []), f"{step} {child_id}"])
    for lane in refused:
        due = [name for name in snap.declared.get(lane) or () if name != "INT"]
        if due and all((lane, name) in reviews for name in due):
            continue  # every review was queued all the same: "declared chain" decides
        if (lane not in newest and snap.lanes.get(lane, {}).get("status") not in tuple(BLOCK)
                and not _blocked_child(snap, lane, index)):
            index.setdefault(lane, []).append("refused chain")
    for lane in snap.lanes:  # the one place that asks whether the declared chain is through
        if not _passed(snap, lane) or _blocked_child(snap, lane, index):
            continue
        steps = () if lane.startswith(_CHILD) else snap.declared.get(lane)
        step, child_id = newest.get(lane, ("", ""))
        # GREEN by name: an INT may end neither GREEN nor blocked; not pushed waits above
        landed = step == "TRAIN-LANDED" or (
            step in ("INT", "INT-RERUN") and snap.lanes.get(child_id, {}).get("status") == "GREEN")
        through = {name for name in ("CLREV", "CDX", *(steps or ()))
                   if (landed if name == "INT"
                       else (lane, name) in proven or _passed(snap, checks.get((lane, name), "")))}
        wait = (untold[lane] if lane in untold
                else "chain unknown" if steps is None else "declared chain" if not through.issuperset(steps)
                else "second review" if lane in trial and not through.issuperset(("CLREV", "CDX")) else "")
        if wait:
            index.setdefault(lane, []).append(wait)
    return index


def _passed(snap: Snapshot, lane: str) -> bool:
    state = snap.lanes.get(lane, {})
    return state.get("finished") is True and state.get("status") == "PASS"


def _children(snap: Snapshot, lane: str, chains: dict[str, list[str]] | None) -> list[str]:
    return chain_index(snap).get(lane, []) if chains is None else chains.get(lane, [])


def _blocked_child(snap: Snapshot, lane: str,
                   chains: dict[str, list[str]] | None = None) -> str | None:
    """A finished child with a blocking status; the conveyor calls a finished train red on every
    status but GREEN and CI_PENDING (DEAD too), so a train blocks on all of those."""
    for cid in _children(snap, lane, chains):
        if cid.endswith(_LENT):
            return cid
        child = snap.lanes.get(cid)
        if child and child.get("finished") is True:
            status = child.get("status")
            if (status not in ("GREEN", "CI_PENDING") if _TRAIN.fullmatch(cid)
                    else type(status) is str and status in BLOCK and status not in _LATE):
                return f"{cid} {status}"
    return None


def _pending_child(snap: Snapshot, lane: str,
                   chains: dict[str, list[str]] | None = None) -> str | None:
    """A chain child absent from lanes.json, unfinished, waiting for its CI (the conveyor sets
    finished on CI_PENDING before the CI result) or still without a report or a readable status
    (_LATE; for a train its own landing step decides that): the final verdict does not exist yet.
    The waits that chain_index adds are no lane ids, so they read as absent."""
    for cid in _children(snap, lane, chains):
        if cid.endswith(_LENT):
            continue
        child = snap.lanes.get(cid)
        if not child or child.get("finished") is not True or child.get("status") == "CI_PENDING":
            return cid
        status = child.get("status")
        if (type(status) is not str or status in _LATE) and not _TRAIN.fullmatch(cid):
            return cid
    return None


def conveyor_verdict(snap: Snapshot, lane: str, *,
                     chains: dict[str, list[str]] | None = None) -> tuple[str, str]:
    """(pass | block | excluded, reason): the conveyor's final, chain-aware verdict."""
    state = snap.lanes[lane]
    status = state.get("status")
    if state.get("finished") is not True:
        return "excluded", "lane has not finished"
    pending = _pending_child(snap, lane, chains)
    if pending:
        return "excluded", pending if pending.startswith("handed to ") else f"chained check {pending} pending"
    if (type(status) is not str or status in EXCLUDED or status in _LATE
            or (status != "PASS" and status not in BLOCK)):
        return "excluded", f"status {status} is not judged in the shadow stage"
    if status in BLOCK:
        return "block", f"lane finished {status}"
    child = _blocked_child(snap, lane, chains)
    return ("block", f"chained check {child}") if child else ("pass", "lane finished PASS")


def _report_only(entry: object) -> bool:
    """A grant entry that stays under build/reports/ after normalising separators and ``..``."""
    if not isinstance(entry, str):
        return False
    norm = posixpath.normpath(entry.replace("\\", "/"))
    return norm == "build/reports" or norm.startswith("build/reports/")


def _no_commit(raw: list[str]) -> bool:
    """The report's COMMIT lines are the one legal no-commit line (C7), bare or with a remark."""
    if len(raw) != 1:
        return False
    if raw[0] == "COMMIT: none":
        return True
    found = _REMARK.fullmatch(raw[0])
    if found is None or len(found[1]) > _REMARK_MAX:
        return False
    return _HEX_WORD.search(found[1]) is None


def n6_verdict(snap: Snapshot, lane: str,
               head: Callable[[str], str | None], *,
               chains: dict[str, list[str]] | None = None) -> tuple[str, str]:
    """(pass | block | unknown, reason): N6's own decision; PASS needs report, state and the
    git head to agree. The sha evidence is only ``head`` (never the ledger, whose chain/ci sha
    is copied from the report): missing or different is unknown, never pass."""
    if lane in snap.unreadable:  # the report exists but is not text N6 can judge
        return "unknown", f"report unreadable: {snap.unreadable[lane]}"[:200]
    report = snap.reports[lane]
    if report is None:
        return "block", "no report"
    lines = report.splitlines()
    if not lines or lines[0] != "STATUS: PASS":
        return "block", f"report says {lines[0] if lines else 'nothing'}"
    state = snap.lanes[lane]
    if state.get("finished") is not True or state.get("status") != "PASS":
        return "block", f"report PASS but lane state is {state.get('status')}"
    # "\n" alone ends a COMMIT line; one that splitlines cuts (U+2028, form feed) or finds inside
    # another line is refused, for the sha form too: strip() below would drop such a mark
    raw = [line.removesuffix("\r") for line in report.split("\n") if line.startswith("COMMIT:")]
    if raw != [line for line in lines if line.startswith("COMMIT:")]:
        return "block", "report needs exactly one 40-hex COMMIT"
    if _no_commit(raw):
        files = state.get("files")
        if not isinstance(files, list):  # no grant is no evidence of a report-only slice
            return "block", "COMMIT: none but the lane has no files grant"
        code = [f for f in cast(list[object], files) if not _report_only(f)]
        if code:
            return "block", f"COMMIT: none but the slice grants {code[0]}"
        child = _blocked_child(snap, lane, chains)
        if child:
            return "block", f"chained check {child}"
        pending = _pending_child(snap, lane, chains)
        if pending:  # EXAMSAFE1: no PASS before every chained check has finished
            return "unknown", f"chained check {pending} pending"
        return "pass", "no-commit report, lane state and report-only grant agree"
    commits = [line[len("COMMIT:"):].strip() for line in raw]
    if len(commits) != 1 or not _SHA.fullmatch(commits[0]):
        return "block", "report needs exactly one 40-hex COMMIT"
    child = _blocked_child(snap, lane, chains)
    if child:
        return "block", f"chained check {child}"
    pending = _pending_child(snap, lane, chains)
    if pending:  # EXAMSAFE1: no PASS before every chained check has finished
        return "unknown", f"chained check {pending} pending"
    evidence = head(lane)
    if evidence is None:
        return "unknown", "no independent sha (git head)"
    if evidence != commits[0]:
        return "unknown", f"report COMMIT {commits[0][:7]} is not the git head {evidence[:7]}"
    return "pass", "report, lane state and git head agree"


def _no_head(_lane: str) -> str | None:
    return None


def compare(root: str | os.PathLike[str], *, clock: Callable[[], datetime],
            read: Callable[[Path], str],
            head: Callable[[str], str | None] = _no_head,
            snap: Snapshot | None = None) -> dict[str, Any]:
    """One record per lane in lanes.json (of ``snap.judge`` when it names them), plus totals and the
    agreement rate over judged lanes; a given ``snap`` is judged as is (the caller loaded it once),
    else it is loaded here."""
    snap = load(root, read=read) if snap is None else snap
    chains = chain_index(snap)
    ts = clock().isoformat()
    records: list[dict[str, Any]] = []
    for lane in sorted(snap.lanes if snap.judge is None else snap.judge):
        conveyor, conveyor_reason = conveyor_verdict(snap, lane, chains=chains)
        n6, n6_reason = n6_verdict(snap, lane, head, chains=chains)
        if conveyor == "excluded":
            verdict = "excluded"
        elif n6 == "unknown":
            verdict = "unknown"
        elif n6 == conveyor:
            verdict = "agree"
        else:
            verdict = "false_pass" if n6 == "pass" else "disagree"
        records.append({"ts": ts, "verdict": verdict, "lane": lane,
                        "conveyor": {"verdict": conveyor, "reason": conveyor_reason},
                        "n6": {"verdict": n6, "reason": n6_reason}})
    return _summary(ts, records)


def _summary(ts: str, records: list[dict[str, Any]]) -> dict[str, Any]:
    totals = {v: sum(r["verdict"] == v for r in records) for v in VERDICTS}
    judged = totals["agree"] + totals["disagree"] + totals["false_pass"]
    return {"ts": ts, "records": records, "totals": totals,
            "agreement": totals["agree"] / judged if judged else None}


_HOLDS = frozenset({"disk_hold", "outage_hold"})


def conveyor_act(event: dict[str, Any]) -> tuple[str, str] | None:
    """(start | hold, reason) for a conveyor scheduling event, None for any other event."""
    kind = event.get("event")
    if not isinstance(kind, str):  # a list/dict kind would make the frozenset lookup raise
        return None
    if kind == "dispatch":
        return "start", "dispatch"
    if kind in _HOLDS:
        return "hold", str(kind)
    reason = event.get("reason")
    if kind == "pace_gate" and isinstance(reason, str) and reason:  # an empty reason is a release
        return "hold", f"pace_gate: {reason}"[:200]
    return None


_NON_CLAUDE = frozenset({"codex", "jules"})


def worker_of(snap: Snapshot, event: dict[str, Any]) -> object:
    """The dispatched lane's lanes.json worker (absent = claude); None for any other event or lane."""
    # shortcut: lanes.json keeps only the current worker, so a lane re-recorded with another worker
    # is judged by the new one; upgrade when the dispatch event records its worker.
    lane = event.get("lane")
    state = snap.lanes.get(lane) if isinstance(lane, str) else None
    if event.get("event") != "dispatch" or state is None:
        return None
    return state.get("worker", "claude")


def n6_act(decision: object, worker: object = None, kind: object = None) -> tuple[str, str]:
    """(start | hold | unknown, reason) from a work_supervisor Decision; anything else is unknown.

    "non_claude_only" starts only a codex/jules worker; a Claude, unrouted or unknown one holds.
    At a disk_hold / outage_hold ``kind`` (the conveyor stops every worker) it still starts
    codex/jules, so it counts as a start there; only pace_gate is a Claude-only hold.
    """
    constraint = getattr(decision, "constraint", None)
    if not isinstance(constraint, str) or constraint not in ("any", "non_claude_only", "none"):
        return "unknown", f"not a supervisor decision: {type(decision).__name__}"
    why = f"{getattr(decision, 'action', '?')} {getattr(decision, 'rule_id', '?')}"
    if constraint == "non_claude_only" and isinstance(kind, str) and kind in _HOLDS:
        return "start", f"{why} non-claude worker at {kind}"[:200]
    if constraint == "non_claude_only":
        free = isinstance(worker, str) and worker in _NON_CLAUDE  # isinstance first: a list is unhashable
        return ("start" if free else "hold"), f"{why} worker={worker!r}"[:200]
    return ("hold" if constraint == "none" else "start"), why[:200]


def supervise_shadow(root: str | os.PathLike[str], *, clock: Callable[[], datetime],
                     read: Callable[[Path], str],
                     decide: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
    """One record per conveyor scheduling event: the supervisor's decision against the conveyor's."""
    snap = load(root, read=read)
    ts = clock().isoformat()
    records: list[dict[str, Any]] = []
    for number, event in enumerate(snap.events, 1):
        act = conveyor_act(event)
        if act is None:
            continue
        try:
            # a copy: the snapshot stays as read
            n6, n6_reason = n6_act(decide(dict(event)), worker_of(snap, event), event["event"])
        except (ValueError, TypeError) as error:  # malformed situation: supervise refuses it
            n6, n6_reason = "unknown", f"{type(error).__name__}: {error}"[:200]
        if n6 == "unknown":
            verdict = "unknown"
        elif n6 == act[0]:
            verdict = "agree"
        else:
            verdict = "false_pass" if n6 == "start" else "disagree"
        lane = event.get("lane")
        records.append({"ts": ts, "verdict": verdict, "event": number, "kind": event["event"],
                        "lane": lane if isinstance(lane, str) else None,
                        "conveyor": {"verdict": act[0], "reason": act[1]},
                        "n6": {"verdict": n6, "reason": n6_reason}})
    return _summary(ts, records)
