"""Read the conveyor's control receipts from the board file bytes (pure, opens no file)."""
from dataclasses import dataclass
import json
import re

MAX_BYTES = 1024 * 1024
MAX_ITEMS = 20
MAX_REASON = 80
WAIT = 600  # seconds; same as the control request TTL
KEYS = frozenset({"id", "action", "result", "reason", "at"})
ACTIONS = frozenset({"pause", "resume", "set_lanes", "hold_slice", "release_slice", "stop_slice",
                     "prio_up", "prio_down"})
_ID = re.compile(r"[0-9a-f]{32}")
_AT = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_BAD = object()  # stands for a duplicated key: no receipt field accepts it


@dataclass(frozen=True, slots=True)
class Applied:
    word = "applied"


@dataclass(frozen=True, slots=True)
class Refused:
    reason: str | None
    word = "refused"


@dataclass(frozen=True, slots=True)
class Pending:
    word = "pending"


@dataclass(frozen=True, slots=True)
class NoReceipt:
    word = "no_receipt"


def _object(pairs):
    result = {}
    for key, value in pairs:
        result[key] = _BAD if key in result else value
    return result


def _at(value):
    if type(value) is not str:
        return False
    match = _AT.fullmatch(value)
    if match is None:
        return False
    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    if not 1 <= month <= 12 or hour > 23 or minute > 59 or second > 59:
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    return 1 <= day <= (_DAYS[month - 1] if month != 2 or leap else 28)


def _item(item):
    """One receipt as (id, Applied | Refused), or None when any field is off."""
    if type(item) is not dict or set(item) != KEYS:
        return None
    request_id, action, result, reason = item["id"], item["action"], item["result"], item["reason"]
    if type(request_id) is not str or not _ID.fullmatch(request_id):
        return None
    if type(action) is not str or action not in ACTIONS:
        return None
    if reason is not None and (type(reason) is not str or len(reason) > MAX_REASON or not reason.isprintable()):
        return None
    if not _at(item["at"]):
        return None
    if result == "applied":
        return request_id, Applied()
    if result == "refused":
        return request_id, Refused(reason)
    return None


class Receipts:
    """Receipts by request id; on a repeated id the first refusal wins (safe side)."""

    def __init__(self, results=None):
        self._results = dict(results or {})

    def lookup(self, request_id, now, requested=None):
        """Applied | Refused(reason) | Pending | NoReceipt; now and requested are epoch seconds."""
        try:
            if type(request_id) is not str or not _ID.fullmatch(request_id):
                return NoReceipt()
            found = self._results.get(request_id)
            if found is not None:
                return found
            if type(now) is not int or type(requested) is not int or now < requested:
                return NoReceipt()
            if now - requested >= WAIT:
                return NoReceipt()
            return Pending()
        except Exception:
            return NoReceipt()


def read(raw):
    """Receipts from the board file bytes; anything outside the contract is left out."""
    try:
        if type(raw) is not bytes or len(raw) > MAX_BYTES:
            return Receipts()
        board = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        items = board.get("control_receipts") if type(board) is dict else None
        if type(items) is not list or len(items) > MAX_ITEMS:
            return Receipts()
        results = {}
        for item in items:
            parsed = _item(item)
            if parsed is None:
                continue
            request_id, outcome = parsed
            if type(results.get(request_id)) is not Refused:
                results[request_id] = outcome
        return Receipts(results)
    except Exception:
        return Receipts()


def receipts(items):
    """FACECONVCTL1: the board's control receipts as a lookup, at most MAX_ITEMS;
    a refused receipt wins over any other for the same id. Never raises."""
    try:
        if type(items) not in (list, tuple) or len(items) > MAX_ITEMS:
            return Receipts({})
        results = {}
        for item in items:
            found = _item(item)
            if found is None:
                continue
            request_id, outcome = found
            if isinstance(results.get(request_id), Refused):
                continue
            results[request_id] = outcome
        return Receipts(results)
    except Exception:
        return Receipts({})
