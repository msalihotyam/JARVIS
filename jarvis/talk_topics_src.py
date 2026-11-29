"""Topic values for PaneFeed from the stores TALKFOCUS1 and TALKLABEL1 keep.

Read-only mapping. The only store on main is talk_focus.FocusState, which holds
one Focus(project, topic); talk_label is pure text cleaning. So the feed carries
at most the focused topic. summary, last_at and needs_you have no source and
stay empty / False (nothing invented).
"""

from dataclasses import dataclass
import hashlib
import re
import unicodedata

from jarvis import talk_label

MAX_TOPICS = 64
TITLE_MAX = 400
_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")


@dataclass(frozen=True)
class Refused:
    reason: str


def _text(value):
    """Data text, not display text: NFC, controls/bidi/ignorables dropped, spaces
    collapsed; no lookalike swap, no length cap. "" when nothing is left."""
    try:
        # talk_label's own cleaning step, before its PC-title display formatting.
        cleaned = talk_label._clean(value)
    except talk_label._Refused:
        return ""
    # _clean normalizes before dropping, so a mark after a dropped char needs this pass.
    return unicodedata.normalize("NFC", cleaned)


def _field(focus, name):
    try:
        value = getattr(focus, name, None)
    except Exception:  # a hostile focus object's field, not the store read
        return None
    # type() cannot be spoofed by a __class__ attribute; str.__str__ copies a str
    # subclass to a plain str, so its overridden methods never run.
    return str.__str__(value) if issubclass(type(value), str) else None


def _topic_id(topic):
    # Topic text is free (Turkish, spaces); a digest of it always fits the id pattern.
    return "topic:" + hashlib.sha256(topic.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _view(state):
    focus = state.focus  # a store error propagates: the caller's cache counts it
    project, topic = _field(focus, "project"), _field(focus, "topic")
    topics = []
    title = _text(topic)
    if title:
        topic_id = _topic_id(topic)
        if _ID.fullmatch(topic_id) and len(title) <= TITLE_MAX:
            topics.append({"id": topic_id, "title": title, "last_at": "",
                           "summary": "", "current": True, "needs_you": False})
    return {"group": _text(project), "topics": topics[:MAX_TOPICS]}


def loader(state):
    """Callable with no arguments returning {"group", "topics"} for topics_view.

    state is a talk_focus.FocusState (anything with a .focus). A bad argument is
    a Refused, never an exception.
    """
    try:
        if not hasattr(type(state), "focus") and not hasattr(state, "focus"):
            return Refused("state_without_focus")
    except Exception:  # fail closed on a hostile object
        return Refused("state_invalid")
    return lambda: _view(state)
