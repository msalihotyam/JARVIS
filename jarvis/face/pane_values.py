"""Canonical plain values for the board, remaining document, and topic panes."""

import math
import re
from collections.abc import Mapping

_COUNTS = ("lanes_running", "lanes_max", "waiting_for_salih", "ready_count", "today_passed")
_PERCENTS = ("usage_pct", "plan_pct", "projected_pct")
_TIMES = ("reset_at", "updated")
_MAX_TIME = 4_102_444_800
_ROW_FIELDS = ("part", "work", "status")
_ROW_KEYS = {*_ROW_FIELDS, "tone"}
_DOCUMENT_KEYS = {"v", "title", "updated", "rows"}
_TONES = {"normal", "needs_you", "later"}
_TOPIC_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")


def _fields(value, exact_keys=None):
    if not isinstance(value, Mapping):
        return None
    fields = {}
    for key, item in value.items():
        if type(key) is str:
            fields[key] = item
        elif exact_keys is not None:
            return None
    if exact_keys is not None and fields.keys() != exact_keys:
        return None
    return fields


def _text(value, maximum, minimum=0):
    return type(value) is str and minimum <= len(value) <= maximum


def _number(value, maximum):
    if type(value) is int:
        return 0 <= value <= maximum
    return type(value) is float and math.isfinite(value) and 0 <= value <= maximum


def _lanes(items):
    lanes = []
    for item in items:
        fields = _fields(item)
        if not fields or not _text(fields.get("id"), 64, 1):
            continue
        doing = fields.get("doing")
        lane = {"id": fields["id"], "doing": doing if _text(doing, 200) else ""}
        for key in ("title", "model", "effort"):
            if _text(fields.get(key), 400, 1):
                lane[key] = fields[key]
        since = fields.get("since")
        if _number(since, _MAX_TIME):
            lane["since"] = since
        lanes.append(lane)
        if len(lanes) == 16:
            break
    return lanes


def _queue(items):
    ids = []
    for item in items:
        if _text(item, 64, 1):
            ids.append(item)
            if len(ids) == 8:
                break
    return ids


def _queue_rows(items):
    rows = []
    for item in items:
        fields = _fields(item)
        if fields is None:
            continue
        row = {key: fields[key] for key in ("title", "why") if _text(fields.get(key), 400, 1)}
        state = fields.get("state")
        if type(state) is str and state in ("ready", "waiting"):
            row["state"] = state
        waits = fields.get("wait_on")
        if type(waits) is list and len(waits) <= 3 and all(_text(name, 400, 1) for name in waits):
            row["wait_on"] = list(waits)
        rows.append(row)
        if len(rows) == 8:
            break
    return rows


def board(value) -> dict:
    """Keep valid board fields in pane order."""
    try:
        fields = _fields(value) or {}
        out = {}
        for key in _COUNTS:
            item = fields.get(key)
            if type(item) is int and 0 <= item <= 1_000_000:
                out[key] = item
        for keys, maximum in ((_PERCENTS, 200), (_TIMES, _MAX_TIME)):
            for key in keys:
                item = fields.get(key)
                if _number(item, maximum):
                    out[key] = item
        for key in ("stale", "paused", "alive", "unreadable"):
            if type(fields.get(key)) is bool:
                out[key] = fields[key]
        for key, maximum in (("band", 40), ("error", 100)):
            if _text(fields.get(key), maximum, 1):
                out[key] = fields[key]
        for key, normalize in (("lanes", _lanes), ("queue_head", _queue), ("queue_rows", _queue_rows)):
            items = fields.get(key)
            if isinstance(items, list):
                out[key] = normalize(items)
        return out
    except Exception:
        return {}


def remaining(value) -> dict | None:
    """Validate the full document and return copies of its first twenty rows."""
    try:
        fields = _fields(value, _DOCUMENT_KEYS)
        if fields is None or type(fields["v"]) is not int or fields["v"] != 1:
            return None
        title, updated, rows = fields["title"], fields["updated"], fields["rows"]
        if not (_text(title, 200) and _number(updated, _MAX_TIME) and isinstance(rows, list)):
            return None
        kept = []
        for item in rows:
            row = _fields(item, _ROW_KEYS)
            if row is None or not all(_text(row[key], 1000) for key in _ROW_FIELDS):
                return None
            tone = row["tone"]
            if type(tone) is not str or tone not in _TONES:
                return None
            if len(kept) < 20:
                kept.append({key: row[key] for key in (*_ROW_FIELDS, "tone")})
        return {"v": 1, "title": title, "updated": updated, "rows": kept}
    except Exception:
        return None


def _topics(items):
    topics = []
    seen = set()
    for item in items:
        fields = _fields(item)
        if not fields:
            continue
        topic_id, title = fields.get("id"), fields.get("title")
        if not (_text(topic_id, 64, 1) and _TOPIC_ID.fullmatch(topic_id) and _text(title, 400, 1)):
            continue
        if topic_id in seen:
            continue
        topic = {"id": topic_id, "title": title}
        last_at = fields.get("last_at")
        if _number(last_at, _MAX_TIME):
            topic["last_at"] = last_at
        summary = fields.get("summary")
        topic["summary"] = summary if _text(summary, 1000) else ""
        topic["current"] = fields.get("current") is True
        topic["needs_you"] = fields.get("needs_you") is True
        seen.add(topic_id)
        topics.append(topic)
        if len(topics) == 64:
            break
    return topics


def topics(value) -> dict:
    """Keep valid topics in input order, retaining the first entry per id."""
    try:
        fields = _fields(value) or {}
        group, items = fields.get("group"), fields.get("topics")
        return {"group": group if _text(group, 200) else "",
                "topics": _topics(items) if isinstance(items, list) else []}
    except Exception:
        return {"group": "", "topics": []}


def _same_plain_shape(expected, value):
    value_type = type(value)
    if type(expected) is dict:
        if value_type is not dict or len(expected) != len(value):
            return False
        # Check keys before looking them up so foreign keys never reach equality tests.
        return all(type(key) is str for key in value) and expected.keys() == value.keys() and all(
            _same_plain_shape(item, value[key]) for key, item in expected.items()
        )
    if type(expected) is list:
        return value_type is list and len(expected) == len(value) and all(
            _same_plain_shape(item, original) for item, original in zip(expected, value)
        )
    # Exact type first: a lookalike leaf (0 for False, an always-equal object) is not the plain form.
    return value_type is type(expected) and bool(expected == value)


def _is_canonical(value, normalize):
    if type(value) is not dict:
        return False
    try:
        expected = normalize(value)
        return expected is not None and _same_plain_shape(expected, value)
    except Exception:
        return False


def is_canonical_board(value) -> bool:
    """Check whether board normalization preserves a plain dict."""
    return _is_canonical(value, board)


def is_canonical_remaining(value) -> bool:
    """Check whether a remaining value is absent or a canonical document."""
    return value is None or _is_canonical(value, remaining)


def is_canonical_topics(value) -> bool:
    """Check whether topic normalization preserves a plain dict."""
    return _is_canonical(value, topics)
