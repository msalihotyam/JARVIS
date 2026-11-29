"""Work fuse (N6FUSE1): a breaker that spans works; only the operator closes it.

Pure: the store port is injected, this module opens no file and reads no
clock. Consecutive "fail"/"blocked" outcomes open the fuse at the threshold;
while open everything is held. Nothing but ``reset`` by the operator closes it
(no timer, no pass count, no expiry). Unreadable state counts as open. No
public function raises.
"""

import math
import unicodedata
from dataclasses import dataclass, replace

OUTCOMES = frozenset(("pass", "fail", "blocked"))
MAX_COUNT = 1000
NOTE_MAX = 200
_FIELDS = ("v", "count", "open", "opened_at", "reason", "last_reset")
_RESET_FIELDS = frozenset(("by", "at", "note"))
_DROP_CATEGORIES = frozenset(("Cc", "Cf", "Cs"))
# Same default-ignorable set as the brain's file-path policy (inlined: never import or name it here, its import guard scans text).
_IGNORABLE = frozenset(
    [0x00AD, 0x034F, 0x061C, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x2D7F, 0x3164, 0xFFA0, 0xFFFC, 0x1D159]
    + list(range(0x180B, 0x1810)) + list(range(0x200B, 0x2010)) + list(range(0x202A, 0x202F))
    + list(range(0x2060, 0x2070)) + list(range(0xFE00, 0xFE10)) + [0xFEFF] + list(range(0xFFF0, 0xFFF9))
    + list(range(0x1BCA0, 0x1BCA4)) + list(range(0x1D173, 0x1D17B)) + list(range(0xE0000, 0xE1000))
)


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class State:
    count: int
    open: bool
    opened_at: object  # finite int/float or None
    reason: str
    last_reset: object  # {"by": "operator", "at": number, "note": str} or None


def _number(value):
    # type() not isinstance(): bool is refused; isfinite only on float (huge ints overflow it).
    if type(value) is int:
        return True
    return type(value) is float and math.isfinite(value)


def _threshold_ok(threshold):
    return type(threshold) is int and 1 <= threshold <= 10


def _unreadable(threshold):
    return State(count=threshold, open=True, opened_at=None, reason="unreadable", last_reset=None)


def _decode(data):
    """Stored mapping -> State, or None when anything is off."""
    if type(data) is not dict or len(data) != len(_FIELDS) or any(k not in data for k in _FIELDS):
        return None
    version, count, is_open, opened_at, reason, last = (data[k] for k in _FIELDS)
    if type(version) is not int or version != 1:
        return None
    if type(count) is not int or count < 0 or type(is_open) is not bool or type(reason) is not str:
        return None
    if opened_at is not None and not _number(opened_at):
        return None
    if last is not None:
        if type(last) is not dict or len(last) != 3 or any(k not in last for k in _RESET_FIELDS):
            return None
        by, at, note = last["by"], last["at"], last["note"]
        if type(by) is not str or by != "operator" or not _number(at) or type(note) is not str:
            return None
        last = {"by": "operator", "at": at, "note": note}
    return State(count=count, open=is_open, opened_at=opened_at, reason=reason, last_reset=last)


def _load(store):
    """("missing", None) | ("ok", State) | ("failed", None); a raising store is "failed"."""
    try:
        answer = store.load()
        if type(answer) is tuple and len(answer) == 2:
            tag, data = answer
            if type(tag) is str and tag == "missing" and data is None:
                return "missing", None
            if type(tag) is str and tag == "ok":
                state = _decode(data)
                if state is not None:
                    return "ok", state
    except Exception:  # noqa: BLE001 - any store fault reads as unreadable (open)
        pass
    return "failed", None


def _save(store, state):
    last = state.last_reset
    mapping = {
        "v": 1,
        "count": state.count,
        "open": state.open,
        "opened_at": state.opened_at,
        "reason": state.reason,
        "last_reset": None if last is None else {"by": last["by"], "at": last["at"], "note": last["note"]},
    }
    try:
        answer = store.save(mapping)
        return type(answer) is str and answer == "ok"
    except Exception:  # noqa: BLE001 - a raising store is "failed"
        return False


def _clean_note(note):
    if type(note) is not str:
        return None
    kept = "".join(
        ch for ch in note
        if ch.isspace() or not (unicodedata.category(ch) in _DROP_CATEGORIES or ord(ch) in _IGNORABLE)
    )
    clean = " ".join(kept.split())
    return clean if 1 <= len(clean) <= NOTE_MAX else None


def read(store, threshold=3):
    """Current State; anything unreadable is an open fuse."""
    if not _threshold_ok(threshold):
        return _unreadable(3)
    tag, state = _load(store)
    if tag == "missing":
        return State(count=0, open=False, opened_at=None, reason="", last_reset=None)
    return state if tag == "ok" else _unreadable(threshold)


def allowed(store, threshold=3):
    """True only when read gives a closed fuse."""
    return read(store, threshold).open is False


def record(store, outcome, now, threshold=3):
    """Count one work outcome and save; returns the new State or Refused."""
    if type(outcome) is not str or outcome not in OUTCOMES:
        return Refused("outcome")
    if not _threshold_ok(threshold):
        return Refused("threshold")
    if not _number(now):
        return Refused("now")
    current = read(store, threshold)
    if outcome == "pass":
        new = current if current.open else replace(current, count=0)
    else:
        count = min(current.count + 1, MAX_COUNT)
        new = replace(current, count=count)
        if not current.open and count >= threshold:
            new = replace(new, open=True, opened_at=now, reason="threshold")
    if not _save(store, new):
        new = replace(new, open=True, reason="save_failed", opened_at=new.opened_at if new.open else now)
    return new


def reset(store, actor, note, now):
    """The one way to close the fuse: the operator, a note, a saved state."""
    if type(actor) is not str or actor != "operator":
        return Refused("actor")
    clean = _clean_note(note)
    if clean is None:
        return Refused("note")
    if not _number(now):
        return Refused("now")
    state = State(count=0, open=False, opened_at=None, reason="",
                  last_reset={"by": "operator", "at": now, "note": clean})
    return state if _save(store, state) else Refused("io")
