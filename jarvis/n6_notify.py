# pyright: strict
"""N6 importance filter in front of ``notify.NotificationCore`` (G18, matrix R22).

Every event is classified SALIH (pages the phone), DAILY (evening summary only)
or ORCHESTRATOR (never pages; the caller routes it to the attention list, O39).
Unknown kinds are ORCHESTRATOR, so nothing unexpected ever pages (fail closed).
An ask without a recommendation is refused (O21). At most ``ASKS_PER_DAY`` asks
are paged per Istanbul day; the rest stay pending for the next day's batch (O16).
At night (``NIGHT_HOURS``, Istanbul) only ``NIGHT_KINDS`` page; every other SALIH
item stays pending, in order and off the ledger, for the first flush after 08:00
(R22). One ``flush`` sends at most one phone message; each item
is first deduped through the NotificationCore ledger, so a replay never pages
twice. A message whose send raised is kept and resent once by the next flush.

State is a small JSON file whose path the caller passes in; writes are atomic
(temp file + ``os.replace``). A missing file is empty state; a malformed one
raises StateError and nothing is sent or overwritten. There is no lock: callers
serialize calls per state file. Time is always the ``at`` argument.
"""

from __future__ import annotations

import contextlib
import enum
import json
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, astuple, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import cast

from jarvis import dora_screen
from jarvis.notify import NotificationCore
from jarvis.work_controls import ISTANBUL

ASKS_PER_DAY = 4
MAX_CHARS = 1000

# N6-WIRE2: the work_driver kinds that must reach Salih in N6 mode map onto their own points.
_SALIH_POINTS = {"ask": "needs_input", "job_finished": "done", "urgent": "interrupted",
                 "needs_input": "needs_input", "slice_failed_after_cap": "slice_failed_after_cap",
                 # G18 (R22): caller submits breaker_open only after conveyor BREAKER_PAGE_S.
                 "breaker_open": "interrupted", "api_down": "interrupted"}
NIGHT_HOURS = range(2, 8)  # Istanbul 02:00-08:00, as scripts/conveyor.py NIGHT_HOURS
NIGHT_KINDS = frozenset({"breaker_open", "api_down"})  # by kind: urgent shares their point, waits
_DAILY = frozenset({"status", "progress", "slice_started", "slice_accepted"})
_LINK = re.compile(
    r"\S*://\S*|\bwww\.\S+|\b\d{1,3}(?:\.\d{1,3}){3}\b\S*|(?:[\w-]+\.)+[^\W\d_]{2,}\b(?:/\S*)?",
    re.IGNORECASE,
)
_DOTS = {0x3002: ".", 0xFF61: "."}
_KEYS = {"version", "pending", "daily", "ask_day", "asks", "outbox", "outbox_asks"}
_ITEM_KEYS = ("kind", "key", "text", "recommendation")


class Route(enum.Enum):
    SALIH = "salih"
    DAILY = "daily"
    ORCHESTRATOR = "orchestrator"


class StateError(ValueError):
    """The state file is unreadable or malformed; nothing is sent (fail closed)."""


class AskRefused(ValueError):
    """An ask to Salih must carry a recommendation (O21)."""


@dataclass(frozen=True)
class Event:
    kind: str
    key: str
    text: str
    recommendation: str = ""


@dataclass
class _State:
    pending: list[Event]
    daily: list[str]
    ask_day: str
    asks: int
    outbox: str
    outbox_asks: int = 0


def classify(kind: str) -> Route:
    if kind in _SALIH_POINTS:
        return Route.SALIH
    if kind in _DAILY:
        return Route.DAILY
    return Route.ORCHESTRATOR


def clean(text: str) -> str:
    """One line with no control/format characters and no link of any form."""
    text = unicodedata.normalize("NFKC", text).translate(_DOTS)
    text = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in text)
    return " ".join(_LINK.sub(" ", text).split())


def _clip(text: str, limit: int = MAX_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _rec_ok(rec: str) -> bool:
    return 0 < len(clean(rec)) <= MAX_CHARS // 2


def _line(ev: Event) -> str:
    """One page line; the recommendation is never clipped away (O21)."""
    tail = " | Öneri: " + clean(ev.recommendation) if ev.kind == "ask" else ""
    return clean(_clip(clean(ev.text) or ev.kind, MAX_CHARS - len(tail)) + tail)


def _iso_day(day: str) -> bool:
    try:
        return date.fromisoformat(day).isoformat() == day
    except ValueError:
        return False


def _bad(why: str) -> StateError:
    return StateError(f"notify state malformed: {why}")


def _load(path: Path) -> _State:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _State([], [], "", 0, "")
    except (OSError, UnicodeError) as exc:
        raise _bad(str(exc)) from exc
    try:
        data = cast(object, json.loads(raw))
    except ValueError as exc:
        raise _bad("not JSON") from exc
    if not isinstance(data, dict):
        raise _bad("not an object")
    d = cast("dict[str, object]", data)
    version, pending_raw, daily_raw = d.get("version"), d.get("pending"), d.get("daily")
    day, asks, outbox = d.get("ask_day"), d.get("asks"), d.get("outbox")
    oasks = d.get("outbox_asks")
    if set(d) != _KEYS or type(version) is not int or version != 1:
        raise _bad("keys or version")
    if not isinstance(pending_raw, list) or not isinstance(daily_raw, list):
        raise _bad("pending/daily")
    if not isinstance(day, str) or not isinstance(outbox, str):
        raise _bad("ask_day/outbox")
    if type(asks) is not int or type(oasks) is not int or not 0 <= oasks <= asks:
        raise _bad("asks")
    if (day and not _iso_day(day)) or (not day and asks):
        raise _bad("ask_day")
    lines_ok = all(x and x == clean(x) for x in outbox.split("\n")) if outbox else not oasks
    if len(outbox) > MAX_CHARS or not lines_ok:
        raise _bad("outbox")
    daily = cast("list[object]", daily_raw)
    if not all(isinstance(x, str) and x and x == clean(x) for x in daily):
        raise _bad("daily item")
    pending: list[Event] = []
    for item in cast("list[object]", pending_raw):
        if not isinstance(item, dict):
            raise _bad("pending item")
        it = cast("dict[str, object]", item)
        vals = [it.get(k) for k in _ITEM_KEYS]
        if set(it) != set(_ITEM_KEYS) or not all(isinstance(v, str) for v in vals):
            raise _bad("pending item fields")
        ev = Event(*cast("list[str]", vals))
        if classify(ev.kind) is not Route.SALIH or not _valid(ev):
            raise _bad(f"pending item {ev.kind!r}")
        pending.append(ev)
    return _State(pending, cast("list[str]", daily), day, asks, outbox, oasks)


def _save(path: Path, s: _State) -> None:
    data = {
        "version": 1, "pending": [asdict(e) for e in s.pending], "daily": s.daily,
        "ask_day": s.ask_day, "asks": s.asks, "outbox": s.outbox, "outbox_asks": s.outbox_asks,
    }  # exactly _KEYS: the 00f3a20 reader rejects any other key (refusal counts: sidecar)
    _write(path, data)


def _counts_path(path: Path) -> Path:
    return path.with_name(path.name + ".refused")


def _load_counts(path: Path) -> dict[str, int]:
    """Refusal counts by reason label only, from the sidecar beside the state file.

    The counts are diagnostic: they are written after the state, which is the source of
    truth, so a failed or interrupted sidecar write may lose them, never an event."""
    try:
        data = cast(object, json.loads(_counts_path(path).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise _bad("refused") from exc
    if not isinstance(data, dict) or not all(
            isinstance(k, str) and type(v) is int and v > 0
            for k, v in cast("dict[object, object]", data).items()):
        raise _bad("refused")
    return cast("dict[str, int]", data)


def _write(path: Path, data: object) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _valid(ev: Event) -> bool:
    return bool(ev.key.strip()) and (ev.kind != "ask" or _rec_ok(ev.recommendation))


def submit(state_path: Path | str, event: Event) -> Route:
    """Classify and store one event; ORCHESTRATOR items are never stored or paged."""
    fields: tuple[object, ...] = astuple(event)
    if not all(isinstance(v, str) for v in fields):
        raise ValueError("event fields must be str")
    route = classify(event.kind)
    if route is Route.ORCHESTRATOR:
        return route
    if event.kind == "ask" and not _rec_ok(event.recommendation):
        raise AskRefused(f"ask {event.key!r} carries no usable recommendation")
    if not event.key.strip():
        raise ValueError("event key must not be empty")
    path = Path(state_path)
    s = _load(path)
    if route is Route.DAILY:
        if (line := clean(event.text)) and line not in s.daily:
            s.daily.append(line)  # ponytail: dedupe by text, store keys if distinct items collide
    elif all((p.kind, p.key) != (event.kind, event.key) for p in s.pending):
        s.pending.append(event)
    _save(path, s)
    return route


def flush(
    state_path: Path | str,
    *,
    core: NotificationCore,
    run_id: str,
    next_seq: Callable[[], int],
    at: datetime,
    send: Callable[[str], None],
) -> str | None:
    """Send at most one phone message holding every due SALIH item; return it.

    DORAGATE1: every line is screened (jarvis.dora_screen) before it is sent; a refused
    item is dropped, never sent, and counted by reason label only in the ``<state>.refused``
    sidecar (the state keeps the keys the previous reader checks). An unreadable, empty or
    malformed deny list raises before state is touched: nothing sent or consumed.
    DORAGATE1FIX: the joined message is screened too; a line whose join is refused waits
    for the next flush, so the text sent is always the text screened.
    DORAGATE1FIX2: a persisted outbox is screened joined and per line; the state is saved
    before the sidecar, so a sidecar write error can lose a count, never an event.
    DORAGATE1FIX3: a refused outbox line is dropped alone; clean lines stay queued and are
    re-joined under the join screen; a line whose join is refused waits, with every later
    outbox line and before any pending event, for the next flush. Counts live only in the
    sidecar; the state keeps exactly the pre-DORAGATE1 keys.
    """
    if at.utcoffset() is None:
        raise ValueError("at must be timezone-aware")
    deny = dora_screen.load_deny()  # fail closed: raises, nothing sent
    path = Path(state_path)
    s, counts = _load(path), _load_counts(path)

    def refuse(text: str) -> bool:
        ok, why = dora_screen.screen(text, deny)
        if not ok:
            counts[why] = counts.get(why, 0) + 1
        return not ok

    lines: list[str] = []
    rest: list[str] = []  # clean outbox lines that wait for the next flush, in order
    old = s.outbox.split("\n") if s.outbox else []
    for x in old:
        if refuse(x):
            continue  # dropped alone, counted in the sidecar
        if rest or (lines and not dora_screen.screen("\n".join([*lines, x]), deny)[0]):
            rest.append(x)
        else:
            lines.append(x)
    if old and not lines:  # every outbox line refused: its asks were never sent, free them
        s.asks -= s.outbox_asks
        s.outbox_asks = 0
    # a partial drop frees no ask: which line was an ask is not stored (stricter cap only)
    local = at.astimezone(ISTANBUL)
    night = local.hour in NIGHT_HOURS
    day = local.date().isoformat()
    if day > s.ask_day:  # a clock going backwards never resets the cap
        s.ask_day, s.asks = day, s.outbox_asks  # unsent asks count against the send day
    queue, s.pending = s.pending, []
    try:
        while queue and not rest:  # deferred outbox lines are older: they go first
            ev = queue[0]
            # before the cap and the ledger: a held item spends no ask and is not deduped away
            if (night and ev.kind not in NIGHT_KINDS) or (
                    ev.kind == "ask" and s.asks >= ASKS_PER_DAY):
                s.pending.append(queue.pop(0))
                continue
            line = _line(ev)
            if refuse(line):
                _ = queue.pop(0)
                continue
            if lines and len("\n".join([*lines, line])) > MAX_CHARS:
                break  # does not fit: waits for the next flush, never clipped away
            if lines and not dora_screen.screen("\n".join([*lines, line]), deny)[0]:
                break  # the joined text is refused: this line waits and goes alone
            point = _SALIH_POINTS[ev.kind]
            if core.notify(run_id, point, f"{ev.kind}:{ev.key}", seq=next_seq(), at=at,
                           importance="high"):
                if ev.kind == "ask":
                    s.asks += 1
                    s.outbox_asks += 1
                lines.append(line)
            _ = queue.pop(0)
    finally:
        s.pending += queue
        s.outbox = "\n".join([*lines, *rest])
        _save(path, s)  # first: the sidecar may fail, the events must not
        if counts:
            _write(_counts_path(path), counts)
    if not lines:
        return None
    text = "\n".join(lines)  # every line and this join passed the screen
    send(text)
    # which sent line was an ask is not stored: keep the upper bound for the rest (rollover)
    # and count the gap to the lower bound now, so a later full drop never frees a sent ask
    low = max(0, s.outbox_asks - len(lines))
    s.outbox, s.outbox_asks = "\n".join(rest), min(s.outbox_asks, len(rest))
    s.asks += max(0, s.outbox_asks - low)
    _save(path, s)
    return text


def _head(i: int, n: int) -> str:
    return f"Akşam özeti {i}/{n}\n"


def _parts(items: list[str], joins: Callable[[str], bool]) -> list[list[str]]:
    """Pack items in order into parts that fit MAX_CHARS with any header; one line per item.
    A line joins a part only if ``joins`` passes the joined text."""
    room = MAX_CHARS - len(_head(len(items), len(items)))  # widest header: parts <= items
    parts: list[list[str]] = []
    size = 0
    for item in items:
        line = _clip(item, room)  # an item longer than a part is clipped, never dropped
        if parts and size + 1 + len(line) <= room and joins("\n".join([*parts[-1], line])):
            parts[-1].append(line)
            size += 1 + len(line)
        else:
            parts.append([line])
            size = len(line)
    return parts


def evening_summary(state_path: Path | str, deliver: Callable[[str], None]) -> list[str]:
    """Deliver the DAILY items as numbered parts of at most MAX_CHARS each; return them.

    An item leaves state only after ``deliver`` returned for the part holding it, so
    a failed delivery keeps every undelivered item for the next call (nothing dropped).
    DORAGATE1FIX2: every item and every delivered text is screened like flush; a refused
    item or part is dropped, never delivered, and counted by label in the sidecar.
    """
    deny = dora_screen.load_deny()  # fail closed: raises, nothing delivered or consumed
    path = Path(state_path)
    s, counts = _load(path), _load_counts(path)

    def ok(text: str) -> bool:
        good, why = dora_screen.screen(text, deny)
        if not good:
            counts[why] = counts.get(why, 0) + 1
        return good

    keep = [item for item in s.daily if ok(item)]
    if len(keep) < len(s.daily):
        s.daily = keep
        _save(path, s)  # state first, as in flush
        _write(_counts_path(path), counts)
    parts = _parts(s.daily, lambda t: dora_screen.screen(t, deny)[0])
    sent: list[str] = []
    for i, part in enumerate(parts, 1):
        text = "\n".join(part)
        if len(parts) > 1:
            text = _head(i, len(parts)) + text
        good = ok(text)  # the clipped line and the header are screened too
        if good:
            deliver(text)
            sent.append(text)
        s.daily = s.daily[len(part):]
        _save(path, s)
        if not good:
            _write(_counts_path(path), counts)
    return sent
