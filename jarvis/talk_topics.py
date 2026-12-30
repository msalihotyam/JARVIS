"""Topic store (TOPICNEW1): the topic list, the current topic, and which turn belongs to which topic.

open_store(path) answers the topic store of that file or a Refused. The store keeps the .focus and .apply
of talk_focus.FocusState, so talk_topics_src and the service's topic switch read it unchanged.
"Genel" is always the first topic. A turn that was never bound (all history before this store) is unknown:
it belongs to no topic, not to "Genel" either. The project part of the focus lives in memory only.

The file is one JSON object, written whole (.part, fsync, os.replace), and it is the only truth. A change
is one step under the locks: read the file, apply, write, and only then change what is in memory. A read
looks at the file again whenever its size or time changed. Nothing is remembered about a failure: a file
that cannot be read or written now is Refused("unreadable") for this one call (a read by turn key answers
unknown), and the next call tries again. A damaged file is refused and never written. No file is an empty
store.
A process has one store object per file. Every change also locks the file (<path>.lock), so two processes
keep each other's changes and the file's current topic wins. While another process holds the lock a change
answers "busy" after about 2 s, plus 2 s for each change of this process that waits before it. A read waits
for no lock file, but about 1 s for a changed file that another program holds open, and for a write of this
process that waits for such a file, plus the same for each read that waits before it.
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
from jarvis.talk_focus import Action, Decision, Focus, Intent, Proposal, decide
from jarvis.talk_remaining import _retry_busy
from jarvis.talk_tg_media_queue import _lock_writer, _unlock_writer

GENEL = "Genel"
MAX_TOPICS = talk_topics_src.MAX_TOPICS
TITLE_MAX = talk_topics_src.TITLE_MAX
MAX_BOUND = 16384  # about 8 months of talk; bind then drops the oldest quarter (LONGCAPS1)
MAX_BYTES = 4 * 1024 * 1024  # above a file full to every cap (about 2.4 MB), so a full store loads again
LOCK_TRIES, LOCK_STEP_S = 100, 0.02
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class _State:
    """One snapshot, never changed in place."""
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
            if _look(path) == Refused("bad_path"):
                return Refused("bad_path")
            store = _STORES[key] = _TopicStore(path)
        return store


class _TopicStore:
    """Topics of one file; only open_store makes one."""

    def __init__(self, path):
        self._path = path
        self._lock = threading.Lock()  # one writer at a time in this process; _file_lock is for the others
        self._io = threading.Lock()  # one user of the file and the fields below; taken only after the lock file
        self._seen = None  # (signature, _State) of the last good read, good only while the file has that signature
        self._project = None

    @property
    def problem(self):
        """Why the file cannot be used right now, or None."""
        state = self._now()
        return state.reason if type(state) is Refused else None

    @property
    def topics(self):
        """Every topic title, "Genel" first, then in the order they were opened; or a Refused."""
        state = self._now()
        return state if type(state) is Refused else state.topics

    @property
    def focus(self):
        """The Focus, or a Refused."""
        state = self._now()
        return state if type(state) is Refused else _focus(state)

    def open(self, title):
        """Make title the current topic, new or existing (case and end marks aside): the Focus, or a Refused.

        "topic_unclear" when title is none of the topics itself and sounds like more than one: none is guessed."""
        def step(state):
            new = _opened(state, title, state.project)
            return new if type(new) is Refused else (new, _focus(new))
        return self._change(step)

    def apply(self, proposal, projects):
        """FocusState.apply over this store: a talk_focus.Decision (ASK changes nothing), or a Refused."""
        try:
            # a plain copy: nothing of the caller's runs under the locks; decide takes any truthy explicit
            asked = Proposal(proposal.intent, proposal.topic, _copied(proposal.candidates),
                             proposal.explicit is True)
            projects = _copied(projects)
        except Exception:  # not a Proposal, or not a list of names in it
            return Refused("bad_proposal")
        if type(asked.intent) is not Intent:
            return Refused("bad_proposal")

        def step(state):
            try:
                decision = decide(_focus(state), asked, projects)
            except Exception:  # no projects to look in
                return Refused("bad_proposal")
            if decision.action is Action.ASK:
                return state, decision
            new = _opened(state, asked.topic, decision.focus.project)
            if new == Refused("topic_unclear"):
                return state, Decision(Action.ASK, _focus(state), question="Which topic?")
            return new if type(new) is Refused else (new, replace(decision, focus=_focus(new)))
        return self._change(step)

    def bind(self, entry):
        """Bind the turn key "in:pc:<id>" to the current topic: the title it belongs to, or a Refused.

        The first binding wins, so a turn sent again after a topic switch stays where it was. A full store
        drops its oldest quarter in the same change: those turns then have no known topic."""
        if not _entry_ok(entry):
            return Refused("bad_entry")

        def step(state):
            if entry in state.bound:
                return state, state.topics[state.bound[entry]]
            bound = state.bound
            if len(bound) >= MAX_BOUND:  # a dict keeps its order, on disk too: oldest first
                bound = dict(list(bound.items())[max(1, MAX_BOUND // 4):])
            return replace(state, bound={**bound, entry: state.current}), state.topics[state.current]
        return self._change(step)

    def prune(self, gone):
        """Drop the binding of every turn in gone, the turns the log no longer holds (reply keys may be in it):
        how many went, or a Refused with nothing dropped.

        A turn bound after that list was read is not in it, so it always stays."""
        try:
            if type(gone) not in (list, tuple, set, frozenset):
                return Refused("bad_entries")
            names = frozenset(gone)  # the caller's own may still grow: only the copy is looked at
        except Exception:  # an entry without a hash, or with a hostile one
            return Refused("bad_entries")
        if not all(type(e) is str and KEY_RE.fullmatch(e) for e in names):
            return Refused("bad_entries")

        def step(state):
            bound = {entry: topic for entry, topic in state.bound.items() if entry not in names}
            return replace(state, bound=bound), len(state.bound) - len(bound)
        return self._change(step)

    def topic_of(self, entry, state=None):
        """The title of the topic the turn key was bound to; None for a turn never bound, a bad key, or a
        file that cannot be read now. state: the read turn_topics() did."""
        if not _entry_ok(entry):
            return None
        state = self._now() if state is None else state
        at = state.bound.get(entry) if type(state) is _State else None
        return None if at is None else state.topics[at]

    def turn_topics(self):
        """LONGFAST1: topic_of over one read of the file: every key asked of the answer sees the same state."""
        state = self._now()
        return lambda entry: self.topic_of(entry, state)

    def same_topic(self, entry):
        """True when the turn key was bound to the current topic; an unknown turn, a bad key, or a file
        that cannot be read now is False."""
        state = self._now() if _entry_ok(entry) else None
        return type(state) is _State and state.bound.get(entry) == state.current

    def _now(self):
        """The _State the file holds now, or a Refused."""
        with self._io:
            got = _load(self._path, self._seen)
            if type(got) is Refused:
                return got
            self._seen = got
            return replace(got[1], project=self._project)

    def _change(self, step):
        """Run step on what the file holds now, save, then change memory: step's answer, or a Refused with
        nothing changed. step(state) answers (new state, answer) or a Refused."""
        with self._lock, _file_lock(self._path) as refused:
            if refused:
                return refused
            with self._io:
                saved = _load(self._path)
                if type(saved) is Refused:
                    return saved
                got = step(replace(saved[1], project=self._project))
                if type(got) is Refused:
                    return got
                new, answer = got
                if _doc(new) != _doc(saved[1]):
                    if not _save(self._path, _doc(new)):
                        return Refused("unreadable")
                    self._seen = None  # the next read takes it from the file
                self._project = new.project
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
    if key not in keys:  # speech writes one spoken title with and without a full stop: still one topic
        bare = talk_topics_src.said_key(title)
        alike = [k for t, k in zip(topics, keys) if bare and talk_topics_src.said_key(t) == bare]
        if len(alike) > 1:
            return Refused("topic_unclear")
        key = alike[0] if alike else key
    if key not in keys:
        if len(topics) >= MAX_TOPICS:
            return Refused("topics_full")
        topics, keys = topics + (title,), keys + [key]
    return replace(state, topics=topics, current=keys.index(key), project=project)


def _copied(items):
    """A caller's names as they are now, so their owner may go on changing the list; None stays None."""
    if items is None:
        return None
    if issubclass(type(items), str):
        raise TypeError  # one name is no list of names: its letters would be taken as names
    len(items)  # raises on an iterator, which may have no end
    items = tuple(items)
    if not all(type(item) is str for item in items):
        raise TypeError
    return items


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
    if type(_look(path)) is not Refused:
        return os.path.realpath(path)
    folder, name = os.path.split(path)
    return os.path.join(os.path.realpath(folder), name)


def _look(path):
    """What changes when the plain file at path is written (size, time, file number), or why there is none."""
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
    return seen.st_size, seen.st_mtime_ns, seen.st_ino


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
        refused = Refused("unreadable")
    try:
        yield refused
    finally:
        if held is not None:
            _unlock_writer(held)


def _load(path, seen=None):
    """(signature, _State) of the file, or a Refused; no file is an empty store. The file is only read.

    seen, an earlier answer, is given back when the file still has its signature. The signature is taken before
    the content, so a file written in between is read again next time."""
    mark = _look(path)
    if mark == _ABSENT:
        return None, _State(bound={})
    if type(mark) is Refused:
        return mark
    if seen is not None and seen[0] == mark:
        return seen
    try:
        raw = _retry_busy(lambda: _read(path))
    except OSError:  # also gone since the look: this call cannot tell what it held
        return Refused("unreadable")
    if len(raw) > MAX_BYTES:
        return Refused("too_large")
    try:
        doc = json.loads(raw.decode("ascii"), object_pairs_hook=_unique)  # _save writes ASCII only
    except (ValueError, RecursionError):
        return Refused("corrupt_file")
    if not _valid(doc):
        return Refused("corrupt_file")
    return mark, _State(tuple(doc["topics"]), doc["current"], doc["bound"])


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
