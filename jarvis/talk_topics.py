"""Topic store (TOPICNEW1): the topic list, the current topic, and which turn belongs to which topic.

open_store(path) answers a TopicStore or a Refused. The store keeps the .focus and .apply of
talk_focus.FocusState, so talk_topics_src and the service's topic switch read it unchanged.
"Genel" is always the first topic; a turn that was never bound (all history before this store)
belongs to it. The project part of the focus lives in memory only.

The file is one JSON object, written whole (.part, fsync, os.replace) before memory changes, so a
failed write is a Refused and changes nothing. A file that cannot be read back is never written
again: the store starts empty, works in memory and names the reason in .problem.
Nothing here raises on bad input.
"""

import json
import os
import stat
import threading
import unicodedata
import uuid
from dataclasses import dataclass, replace

from jarvis import talk_label, talk_topics_src
from jarvis.talk_boundary import KEY_RE
from jarvis.talk_focus import Action, Focus, decide

GENEL = "Genel"
MAX_TOPICS = talk_topics_src.MAX_TOPICS
TITLE_MAX = talk_topics_src.TITLE_MAX
# shortcut: past this the oldest binding drops, so that turn counts as "Genel"; raise it (with MAX_BYTES)
# when more than 4096 turns must stay separated
MAX_BOUND = 4096
MAX_BYTES = 1024 * 1024  # above a file full to every cap (about 0.9 MB), so a full store loads again
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class _State:
    """One snapshot, swapped whole and never changed in place, so readers need no lock."""
    topics: tuple = (GENEL,)
    current: int = 0
    bound: dict = None  # turn key -> topic index, oldest first
    project: str | None = None


def open_store(path):
    """The TopicStore kept in the file at path (absent: only "Genel"), or a Refused."""
    try:
        path = os.fspath(path)
    except Exception:  # not a path, or a hostile __fspath__: refused below
        path = None
    if type(path) is not str or not path or "\x00" in path:
        return Refused("bad_path")
    return TopicStore(path)


class TopicStore:
    """Topics of one file. shortcut: one store object per file (its lock is per object); share that object."""

    def __init__(self, path):
        self._path = path
        self._lock = threading.Lock()  # one writer at a time: read snapshot, save, swap
        got = _load(path)
        self._problem = got.reason if type(got) is Refused else None
        self._state = _State(bound={}) if type(got) is Refused else got

    @property
    def problem(self):
        """Why the file was not used (changes then stay in memory), or None."""
        return self._problem

    @property
    def topics(self):
        """Every topic title, "Genel" first, then in the order they were opened."""
        return self._state.topics

    @property
    def focus(self):
        state = self._state
        return Focus(state.project, state.topics[state.current])

    def open(self, title):
        """Make title the current topic, new or existing (case-insensitive): the Focus, or a Refused."""
        with self._lock:
            return self._open(title, self._state.project)

    def apply(self, proposal, projects):
        """FocusState.apply over this store: a talk_focus.Decision (ASK changes nothing), or a Refused."""
        with self._lock:
            try:
                decision = decide(self.focus, proposal, projects)
                topic = proposal.topic
            except Exception:  # not a Proposal, or an unknown intent
                return Refused("bad_proposal")
            if decision.action is Action.ASK:
                return decision
            focus = self._open(topic, decision.focus.project)
            return focus if type(focus) is Refused else replace(decision, focus=focus)

    def bind(self, entry):
        """Bind the turn key "in:pc:<id>" to the current topic: the title it belongs to, or a Refused.

        The first binding wins, so a turn sent again after a topic switch stays where it was."""
        if not _entry_ok(entry):
            return Refused("bad_entry")
        with self._lock:
            state = self._state
            if entry in state.bound:
                return state.topics[state.bound[entry]]
            bound = dict(list(state.bound.items())[-(MAX_BOUND - 1):])
            bound[entry] = state.current
            failed = self._swap(replace(state, bound=bound))
            return state.topics[state.current] if failed is None else failed

    def same_topic(self, entry):
        """True when the turn key belongs to the current topic; a bad key is False."""
        state = self._state
        return _entry_ok(entry) and state.bound.get(entry, 0) == state.current

    def _open(self, title, project):
        title = _title(title)
        if type(title) is Refused:
            return title
        state = self._state
        keys = [talk_label._key(t) for t in state.topics]
        key = talk_label._key(title)
        topics = state.topics
        if key not in keys:
            if len(topics) >= MAX_TOPICS:
                return Refused("too_many_topics")
            topics, keys = topics + (title,), keys + [key]
        failed = self._swap(replace(state, topics=topics, current=keys.index(key), project=project))
        return self.focus if failed is None else failed

    def _swap(self, state):
        """Save, then make state the current one: None, or a Refused with nothing changed."""
        if self._problem is None and _doc(state) != _doc(self._state):
            if not _save(self._path, _doc(state)):
                return Refused("write_failed")
        self._state = state
        return None


def _entry_ok(entry):
    return type(entry) is str and entry.startswith("in:pc:") and KEY_RE.fullmatch(entry) is not None


def _title(title):
    """The title as the topic reader shows it, or a Refused."""
    if type(title) is not str:
        return Refused("title_not_str")
    if len(title) > TITLE_MAX:  # before any per-character work
        return Refused("title_too_long")
    if any(unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") for ch in title):
        return Refused("title_control_character")
    text = talk_topics_src._text(title)
    if not text:
        return Refused("title_empty")
    if len(text) > TITLE_MAX:  # NFC can grow a text
        return Refused("title_too_long")
    return text


def _doc(state):
    return {"version": 1, "topics": list(state.topics), "current": state.current, "bound": state.bound}


def _load(path):
    """The saved _State (absent file: an empty one), or a Refused; the file is only read."""
    try:
        seen = os.lstat(path)
        if not stat.S_ISREG(seen.st_mode) or getattr(seen, "st_file_attributes", 0) & _REPARSE:
            return Refused("not_plain_file")  # a link, junction or folder is never opened
        with open(path, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return _State(bound={})
    except OSError:
        return Refused("unreadable")
    if len(raw) > MAX_BYTES:
        return Refused("too_large")
    try:
        doc = json.loads(raw.decode("ascii"), object_pairs_hook=_unique)  # _save writes ASCII only
    except (ValueError, RecursionError):
        return Refused("corrupt_file")
    return _State(tuple(doc["topics"]), doc["current"], doc["bound"]) if _valid(doc) else Refused("corrupt_file")


def _unique(pairs):
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError("duplicate key")
    return doc


def _valid(doc):
    if type(doc) is not dict or set(doc) != {"version", "topics", "current", "bound"}:
        return False
    topics, bound = doc["topics"], doc["bound"]
    if type(doc["version"]) is not int or doc["version"] != 1:
        return False
    if type(topics) is not list or not 1 <= len(topics) <= MAX_TOPICS or topics[0] != GENEL:
        return False
    if any(_title(t) != t for t in topics) or len({talk_label._key(t) for t in topics}) != len(topics):
        return False
    if type(bound) is not dict or len(bound) > MAX_BOUND or not all(_entry_ok(e) for e in bound):
        return False
    return all(type(i) is int and 0 <= i < len(topics) for i in (doc["current"], *bound.values()))


def _save(path, doc):
    """Write doc whole beside path and put it in place (a link there is replaced, not followed)."""
    part = "%s.%s.part" % (path, uuid.uuid4().hex)
    try:
        with open(part, "xb") as fh:
            fh.write(json.dumps(doc, ensure_ascii=True).encode("ascii"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part, path)
    except OSError:
        try:
            os.unlink(part)
        except OSError:
            pass  # never created, or left as litter
        return False
    return True
