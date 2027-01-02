"""Read the conveyor board into immutable data for the Konveyör tab."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISLNK, S_ISREG

import jarvis.app_home as app_home

UNKNOWN = None


def _pano_dir(code: Path) -> Path | None:
    """The conveyor writes in the main checkout, so a marked copy reads there; None (an empty board) when its
    marker cannot be trusted."""
    home = app_home.find(code)
    return home.path / "build" / "pano" if type(home) is app_home.Home else UNKNOWN


CODE = Path(__file__).absolute().parents[2]
PANO_DIR = _pano_dir(CODE)
MAX_BYTES = 1024 * 1024
MAX_COUNT = 2**53
MAX_TEXT = 400
MAX_AGE = timedelta(minutes=15)
LANES_MAX = 12  # port.LANES_MAX, pinned equal by a test; copied because this reader imports no face module
_PATH_PART = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]|DATA)(?:\..*)?", re.I)
_ISO_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
# BOARDIDS1: same rules as pane_values (pinned equal by a test); copied because this reader imports no face module.
_SLICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_RECEIPT_ID = re.compile(r"[0-9a-f]{32}")
_ACTIONS = frozenset({"pause", "resume", "set_lanes", "hold_slice", "release_slice", "stop_slice",
                      "prio_up", "prio_down"})
_RESULTS = ("applied", "refused")
_MAX_REASON = 80
_MAX_RECEIPTS = 20
_AT = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


@dataclass(frozen=True, slots=True)
class Lane:
    id: str | None
    title: str | None
    doing: str | None
    model: str | None = UNKNOWN
    effort: str | None = UNKNOWN
    started: datetime | None = UNKNOWN


@dataclass(frozen=True, slots=True)
class Queued:
    title: str | None = UNKNOWN
    state: str | None = UNKNOWN
    wait_on: tuple[str | None, ...] | None = UNKNOWN
    why: str | None = UNKNOWN
    id: str | None = UNKNOWN


@dataclass(frozen=True, slots=True)
class Board:
    lanes_running: int | None = UNKNOWN
    lanes_max: int | None = UNKNOWN
    waiting_for_salih: int | None = UNKNOWN  # The board has no Salih-facing source (K41).
    usage_pct: int | float | None = UNKNOWN
    plan_pct: int | float | None = UNKNOWN
    reset_at: datetime | None = UNKNOWN
    projected_pct: int | float | None = UNKNOWN
    today_finished: int | None = UNKNOWN
    today_passed: int | None = UNKNOWN
    lanes: tuple[Lane, ...] | None = UNKNOWN
    queue_head: tuple[str | None, ...] | None = UNKNOWN
    updated: datetime | None = UNKNOWN
    stale: bool = True
    queue: tuple[Queued, ...] | None = UNKNOWN
    paused: bool | None = UNKNOWN
    alive: bool | None = UNKNOWN
    band: str | None = UNKNOWN
    error: str | None = UNKNOWN
    control_receipts: tuple[dict, ...] | None = UNKNOWN


def _inside_pano(path: str | Path, pano_dir: str | Path) -> Path | None:
    raw = str(path)
    if raw.startswith(("//", "\\")) or ("/" in raw and "\\" in raw):
        return UNKNOWN
    raw_parts = re.split(r"[/\\]", raw)
    if any(part in (".", "..") for part in raw_parts) or "" in raw_parts[1:]:
        return UNKNOWN
    root = Path(pano_dir).absolute()
    candidate = Path(path)
    if candidate.drive and not candidate.is_absolute():
        return UNKNOWN
    candidate = candidate.absolute()
    relative = candidate.relative_to(root)
    if not relative.parts or any(
        not _PATH_PART.fullmatch(part) or _RESERVED.fullmatch(part) for part in relative.parts
    ):
        return UNKNOWN
    current = root
    for part in ("", *relative.parts):
        current /= part
        info = current.lstat()
        if S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
            return UNKNOWN
    resolved_root = root.resolve(strict=True)
    target = candidate.resolve(strict=True)
    if resolved_root != root or target.parts[:len(resolved_root.parts)] != resolved_root.parts:
        return UNKNOWN
    return target


def _parse_int(raw: str) -> int | None:
    # Constrain conversion per field, including integers above Python's digit limit.
    return int(raw) if len(raw) <= 17 else UNKNOWN


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        result[key] = UNKNOWN if key in result else value
    return result


def _mapping(value: object) -> dict:
    return value if type(value) is dict else {}


def _records(value: object) -> list[dict] | None:
    return value if type(value) is list and all(type(item) is dict for item in value) else UNKNOWN


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_COUNT else UNKNOWN


def _percent(value: object) -> int | float | None:
    return value if type(value) in (int, float) and 0 <= value <= 200 else UNKNOWN


def _text(value: object) -> str | None:
    if type(value) is str and 0 < len(value) <= MAX_TEXT and value.isprintable() and value.strip():
        return value
    return UNKNOWN


def _timestamp(value: object) -> datetime | None:
    if type(value) is not str or len(value) > 32 or not _ISO_TIMESTAMP.fullmatch(value):
        return UNKNOWN
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is not None:
            stamp.astimezone(timezone.utc)  # Reject offsets that overflow at the bounds.
            return stamp
    except (ValueError, OverflowError):
        return UNKNOWN
    return UNKNOWN


def _short(value: object, limit: int) -> str | None:
    text = _text(value)
    return text if text is not UNKNOWN and len(text) <= limit else UNKNOWN


def _flag(value: object) -> bool | None:
    return value if type(value) is bool else UNKNOWN


def _queued(row: dict) -> Queued:
    state = row.get("state")
    waits = row.get("wait_on")
    sid = row.get("id")
    return Queued(
        title=_text(row.get("title")),
        state=state if type(state) is str and state in ("ready", "waiting") else UNKNOWN,
        wait_on=tuple(map(_text, waits)) if type(waits) is list and len(waits) <= 3 else UNKNOWN,
        why=_text(row.get("why")),
        id=sid if type(sid) is str and _SLICE_ID.fullmatch(sid) else UNKNOWN,
    )


def _receipt_at(value: object) -> bool:
    match = _AT.fullmatch(value) if type(value) is str else None
    if match is None:
        return False
    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    if not 1 <= month <= 12 or hour > 23 or minute > 59 or second > 59:
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    return 1 <= day <= (_DAYS[month - 1] if month != 2 or leap else 28)


def _receipts(items: list) -> tuple[dict, ...]:
    kept = []
    for item in items:
        if type(item) is not dict:
            continue
        rid, action, result, reason, at = (item.get(key) for key in ("id", "action", "result", "reason", "at"))
        if not (type(rid) is str and _RECEIPT_ID.fullmatch(rid)):
            continue
        if not (type(action) is str and action in _ACTIONS and type(result) is str and result in _RESULTS):
            continue
        if reason is not None and not (type(reason) is str and len(reason) <= _MAX_REASON and reason.isprintable()):
            continue
        if _receipt_at(at):
            kept.append({"id": rid, "action": action, "result": result, "reason": reason, "at": at})
    return tuple(kept[-_MAX_RECEIPTS:])


def _stale(updated: datetime | None, now: datetime) -> bool:
    if updated is UNKNOWN or type(now) is not datetime:
        return True
    try:
        if now.utcoffset() is not None:
            age = now.astimezone(timezone.utc) - updated.astimezone(timezone.utc)
            return not timedelta() <= age <= MAX_AGE
    except Exception:
        return True
    return True


def read(path: str | Path, now: datetime, *, pano_dir: str | Path | None = PANO_DIR) -> Board:
    """Read a file inside the trusted pano directory using an injected aware clock."""
    try:
        if pano_dir is PANO_DIR and _pano_dir(CODE) != PANO_DIR:  # the marker broke or changed after the import
            return Board()
        target = _inside_pano(path, pano_dir)
        if target is UNKNOWN:
            return Board()
        info = target.stat()
        if not S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            return Board()
        with target.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return Board()
        payload = _mapping(json.loads(raw, parse_int=_parse_int, object_pairs_hook=_object))
    except Exception:
        return Board()

    usage = _mapping(payload.get("usage"))
    today = _mapping(payload.get("today"))
    conveyor = _mapping(payload.get("conveyor"))
    lanes_max = _count(conveyor.get("lanes_max"))
    lanes = _records(payload.get("lanes"))
    queue = _records(payload.get("queue"))
    updated = _timestamp(payload.get("updated"))
    receipts = payload.get("control_receipts")
    running =len(lanes) if lanes is not UNKNOWN else UNKNOWN
    if running is not UNKNOWN and lanes_max is not UNKNOWN and running > lanes_max:
        running = UNKNOWN
    return Board(
        lanes_running=running,
        lanes_max=lanes_max,
        usage_pct=_percent(usage.get("pct")),
        plan_pct=_percent(usage.get("plan_pct")),
        reset_at=_timestamp(usage.get("reset_at")),
        projected_pct=_percent(usage.get("projected_pct_at_reset")),
        today_finished=_count(today.get("finished")),
        today_passed=_count(today.get("passed")),
        lanes=tuple(Lane(_text(row.get("id")), _text(row.get("title")), _text(row.get("activity")),
                         _text(row.get("model")), _text(row.get("effort")), _timestamp(row.get("started")))
                    for row in lanes[:LANES_MAX]) if lanes is not UNKNOWN else UNKNOWN,
        queue_head=tuple(_text(row.get("title")) for row in queue[:5]) if queue is not UNKNOWN else UNKNOWN,
        updated=updated,
        stale=_stale(updated, now),
        queue=tuple(map(_queued, queue[:8])) if queue is not UNKNOWN else UNKNOWN,
        paused=_flag(conveyor.get("paused")),
        alive=_flag(conveyor.get("alive")),
        band=_short(conveyor.get("band"), 40),
        error=_short(conveyor.get("error"), 100),
        control_receipts=_receipts(receipts) if type(receipts) is list else UNKNOWN,
    )


def _display(value: str | int | float | datetime | None) -> str:
    if value is UNKNOWN:
        return "bilinmiyor"
    if type(value) is datetime:
        return value.isoformat(sep=" ")
    if type(value) is float and value.is_integer():
        return str(int(value))
    return str(value)


def _display_pct(value: int | float | None) -> str:
    return _display(value) if value is UNKNOWN else f"%{_display(value)}"


def to_view(board: Board) -> dict[str, str]:
    """Format the summary as plain Turkish display strings."""
    usage = _display(UNKNOWN)
    if board.usage_pct is not UNKNOWN or board.plan_pct is not UNKNOWN:
        usage = f"Haftalık kota {_display_pct(board.usage_pct)} · plan {_display_pct(board.plan_pct)}"
    return {
        "lanes": f"Hat {_display(board.lanes_running)}/{_display(board.lanes_max)}",
        "waiting_for_salih": _display(board.waiting_for_salih),
        "usage": usage,
        "reset_at": _display(board.reset_at),
        "projected_pct": _display_pct(board.projected_pct),
        "today_finished": _display(board.today_finished),
        "today_passed": _display(board.today_passed),
        "lane_details": "\n".join(
            f"{_display(lane.id)} · {_display(lane.title)} · {_display(lane.doing)}" for lane in board.lanes
        ) if board.lanes is not UNKNOWN else _display(UNKNOWN),
        "queue_head": "\n".join(map(_display, board.queue_head)) if board.queue_head is not UNKNOWN else _display(UNKNOWN),
        "updated": _display(board.updated),
        "stale": "güncel değil" if board.stale else "güncel",
    }
