"""FACETOPICSVIEW1B: plain topic values -> the display-ready face.topics mapping (QML contract item 14).

Pure: only the supplied values and clock are read; nothing raises; bad parts are skipped.
"""
import re

from jarvis.face.timefmt import ago

_MAX_ITEMS = 30
_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_SPACE = re.compile(r"[\t\n\r]")
_DROP = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_RUNS = re.compile(" {2,}")
# type(x), never isinstance(x): isinstance reads x.__class__, which a hostile object can forge or make raise


def clean(s, limit) -> str:
    if not issubclass(type(s), str) or type(limit) is not int or limit < 0:
        return ""
    s = _RUNS.sub(" ", _DROP.sub("", _SPACE.sub(" ", str.__str__(s))))
    return s.strip(" ")[:limit]


def _get(m, key):
    try:
        return dict.get(m, key)  # base method: a dict subclass cannot override the lookup
    except Exception:
        return None


def _valid_ts(value) -> bool:
    kind = type(value)
    if kind is not int and kind is not float:
        return False
    try:
        return float(value) - float(value) == 0  # finite; an int too big for float raises
    except OverflowError:
        return False


def to_face(values, now, tz=180) -> dict:
    if not issubclass(type(values), dict):
        return {"groupLabel": "", "items": []}
    out = {"groupLabel": clean(_get(values, "group"), 40), "items": []}
    topics = _get(values, "topics")
    if not issubclass(type(topics), list):
        return out
    seen, dated, undated = set(), [], []
    for topic in list.copy(topics):
        if not issubclass(type(topic), dict):
            continue
        tid, title = _get(topic, "id"), clean(_get(topic, "title"), 60)
        if type(tid) is not str or not _ID.fullmatch(tid) or not title or tid in seen:
            continue
        seen.add(tid)
        last_at = _get(topic, "last_at")
        item = {"topicId": tid, "title": title, "ageLabel": ago(last_at, now, tz),
                "summary": clean(_get(topic, "summary"), 140), "current": _get(topic, "current") is True,
                "needsYou": _get(topic, "needs_you") is True}
        (dated if _valid_ts(last_at) else undated).append((last_at, item))
    dated.sort(key=lambda pair: pair[0], reverse=True)  # stable: ties keep input order
    items = [item for _, item in dated + undated][:_MAX_ITEMS]
    first = next((item for item in items if item["current"]), None)
    for item in items:
        item["current"] = item is first
    out["items"] = items
    return out
