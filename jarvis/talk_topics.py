"""Topic store (TOPICNEW1): the topic list, the current topic, and which turn belongs to which topic.

open_store(path) answers the topic store of that file or a Refused. The store keeps the .focus and .apply
of talk_focus.FocusState, so talk_topics_src and the service's topic switch read it unchanged.
"Genel" is always the first topic. A turn that was never bound (all history before this store) is unknown:
it belongs to no topic, not to "Genel" either. The project part of the focus lives in memory only.

The file is one JSON object, written whole (.part, fsync, os.replace) before memory changes, so a
failed write is a Refused and changes nothing. A file that cannot be read back is never written
again: the store starts empty, works in memory and names the reason in .problem.
A process has one store object per file. Every change locks the file (<path>.lock) and reads it again
first, so two processes keep each other's changes and the file's current topic wins; what another process
changed is seen here only after this object's next change. While another process holds the lock a change
answers "busy" after about 2 s, plus 2 s for each change of this process that waits before it.
Nothing here raises on bad input.
"""

import contextlib
import json
import os
import stat
import threading
import time
import unicodedata
import uuid
import weakref
from dataclasses import dataclass, replace

from jarvis import talk_label, talk_topics_src
from jarvis.talk_boundary import KEY_RE
from jarvis.talk_focus import Action, Focus, decide
from jarvis.talk_remaining import _retry_busy
from jarvis.talk_tg_media_queue import _lock_writer, _unlock_writer

GENEL = "Genel"
MAX_TOPICS = talk_topics_src.MAX_TOPICS
TITLE_MAX = talk_topics_src.TITLE_MAX
# shortcut: a store this full refuses new turns until prune drops those the log no longer holds; raise it
# (with MAX_BYTES) when the log itself keeps more than 16384 bound turns
MAX_BOUND = 16384
MAX_BYTES = 4 * 1024 * 1024  # above a file full to every cap (about 2.4 MB), so a full store loads again
LOCK_TRIES, LOCK_STEP_S = 100, 0.02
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


_ABSENT = Refused("absent")  # internal: no file yet, which is not a problem
_STORES = weakref.WeakValueDictionary()  # one store object per file in this process
_STORES_LOCK = threading.Lock()


def open_store(path):
    """The topic store kept in the file at path (absent: only "Genel"), or a Refused."""
    try:
        path = os.fspath(path)
        if type(path) is not str or not path or "\x00" in path:
            return Refused("bad_path")
        path = _resolve(path)
        if path.startswith("\\\\?\\") or ":" in os.path.basename(path):
            return Refused("bad_path")  # a second spelling of a file, or a stream inside one
        key = os.path.normcase(path)
    except Exception:  # not a path, a hostile __fspath__, or longer than the system takes
        return Refused("bad_path")
    with _STORES_LOCK:
        store = _STORES.get(key)
        if store is None:
            got = _first(path)
            if got == Refused("bad_path"):
                return got
            store = _STORES[key] = _TopicStore(path, got)
        return store


class _TopicStore:
    """Topics of one file; only open_store makes one."""

    def __init__(self, path, got):
        self._path = path
        self._lock = threading.Lock()  # one writer at a time in this process; _file_lock is for the others
        self._problem = got.reason if type(got) is Refused and got != _ABSENT else None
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
        return _focus(self._state)

    def open(self, title):
        """Make title the current topic, new or existing (case-insensitive): the Focus, or a Refused."""
        def step(state):
            new = _opened(state, title, state.project)
            return new if type(new) is Refused else (new, _focus(new))
        return self._change(step)

    def apply(self, proposal, projects):
        """FocusState.apply over this store: a talk_focus.Decision (ASK changes nothing), or a Refused."""
        def step(state):
            try:
                asked = replace(proposal, explicit=proposal.explicit is True)  # decide takes any truthy value
                decision = decide(_focus(state), asked, projects)
            except Exception:  # not a Proposal, or an unknown intent
                return Refused("bad_proposal")
            if decision.action is Action.ASK:
                return state, decision
            new = _opened(state, asked.topic, decision.focus.project)
            return new if type(new) is Refused else (new, replace(decision, focus=_focus(new)))
        return self._change(step)

    def bind(self, entry):
        """Bind the turn key "in:pc:<id>" to the current topic: the title it belongs to, or a Refused.

        The first binding wins, so a turn sent again after a topic switch stays where it was. A full store
        answers "full" and the turn stays unknown: prune makes room."""
        if not _entry_ok(entry):
            return Refused("bad_entry")

        def step(state):
            if entry in state.bound:
                return state, state.topics[state.bound[entry]]
            if len(state.bound) >= MAX_BOUND:
                return Refused("full")
            return replace(state, bound={**state.bound, entry: state.current}), state.topics[state.current]
        return self._change(step)

    def prune(self, entries):
        """Drop the binding of every turn that is not in entries, the list of all turns the log still holds
        (its reply keys may be in it): how many went, or a Refused with nothing dropped.

        Let no bind run between taking that list and this call: a turn bound in between would be dropped."""
        if (type(entries) not in (list, tuple, set, frozenset)
                or not all(type(e) is str and KEY_RE.fullmatch(e) for e in entries)):
            return Refused("bad_entries")
        held = frozenset(entries)

        def step(state):
            bound = {entry: topic for entry, topic in state.bound.items() if entry in held}
            return replace(state, bound=bound), len(state.bound) - len(bound)
        return self._change(step)

    def topic_of(self, entry):
        """The title of the topic the turn key was bound to; None for a turn never bound, or a bad key."""
        state = self._state
        at = state.bound.get(entry) if _entry_ok(entry) else None
        return None if at is None else state.topics[at]

    def same_topic(self, entry):
        """True when the turn key was bound to the current topic; an unknown turn or a bad key is False."""
        state = self._state
        return _entry_ok(entry) and state.bound.get(entry) == state.current

    def _change(self, step):
        """Run step on the newest state, save, then swap: step's answer, or a Refused with nothing changed.

        step(state) answers (new state, answer) or a Refused."""
        with self._lock:
            if self._problem is not None:  # this file is never written: memory only
                got = step(self._state)
                if type(got) is Refused:
                    return got
                self._state, answer = got
                return answer
            with _file_lock(self._path) as refused:
                return refused or self._change_file(step)

    def _change_file(self, step):
        saved = _load(self._path)
        if saved == _ABSENT:
            saved, state = _State(bound={}), self._state  # what this object knows is written again
        elif type(saved) is Refused:
            return saved
        else:
            state = replace(saved, project=self._state.project)
        got = step(state)
        if type(got) is Refused:
            return got
        new, answer = got
        if _doc(new) != _doc(saved) and not _save(self._path, _doc(new)):
            return Refused("write_failed")
        self._state = new
        return answer


def _focus(state):
    return Focus(state.project, state.topics[state.current])


def _opened(state, title, project):
    """state with title as its current topic, or a Refused."""
    title = _title(title)
    if type(title) is Refused:
        return title
    topics = state.topics
    keys = [talk_label._key(t) for t in topics]
    key = talk_label._key(title)
    if key not in keys:
        if len(topics) >= MAX_TOPICS:
            return Refused("too_many_topics")
        topics, keys = topics + (title,), keys + [key]
    return replace(state, topics=topics, current=keys.index(key), project=project)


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


def _resolve(path):
    """One absolute name per file. A link at the end is kept as it is, so it is refused and never followed."""
    path = os.path.abspath(path)
    if _look(path) is None:
        return os.path.realpath(path)
    folder, name = os.path.split(path)
    return os.path.join(os.path.realpath(folder), name)


def _look(path):
    """None when a plain file is at path, else why not."""
    try:
        seen = os.lstat(path)
    except FileNotFoundError:
        return _ABSENT
    except OSError:
        return Refused("unreadable")
    except ValueError:  # longer than the system takes
        return Refused("bad_path")
    if not stat.S_ISREG(seen.st_mode) or getattr(seen, "st_file_attributes", 0) & _REPARSE:
        return Refused("not_plain_file")  # a link, junction or folder is never opened
    return None


def _first(path):
    """_load for a new object: under the file lock when it can be had, as a file being replaced may not open."""
    refused = _look(path)
    if refused is not None:  # nothing to read, so no lock file is made
        return refused
    with _file_lock(path):
        return _load(path)


@contextlib.contextmanager
def _file_lock(path):
    """Hold the lock of path against other processes: yields None when held, else a Refused."""
    held = None
    try:
        for left in reversed(range(LOCK_TRIES)):
            held = _lock_writer(path)
            if held is not None or not left:
                break
            time.sleep(LOCK_STEP_S)
        refused = None if held is not None else Refused("busy")
    except (OSError, ValueError):  # no lock file can be made there
        refused = Refused("write_failed")
    try:
        yield refused
    finally:
        if held is not None:
            _unlock_writer(held)


def _load(path):
    """The saved _State, or a Refused (_ABSENT: no file); the file is only read."""
    refused = _look(path)
    if refused is not None:
        return refused
    try:
        raw = _retry_busy(lambda: _read(path))
    except FileNotFoundError:
        return _ABSENT
    except OSError:
        return Refused("unreadable")
    if len(raw) > MAX_BYTES:
        return Refused("too_large")
    try:
        doc = json.loads(raw.decode("ascii"), object_pairs_hook=_unique)  # _save writes ASCII only
    except (ValueError, RecursionError):
        return Refused("corrupt_file")
    return _State(tuple(doc["topics"]), doc["current"], doc["bound"]) if _valid(doc) else Refused("corrupt_file")


def _read(path):
    with open(path, "rb") as fh:
        return fh.read(MAX_BYTES + 1)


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
        _retry_busy(lambda: os.replace(part, path))  # a virus scanner or indexer may hold the file a moment
    except (OSError, ValueError):  # ValueError: the .part name is longer than the system takes
        try:
            os.unlink(part)
        except (OSError, ValueError):
            pass  # never created, or left as litter
        return False
    return True
