"""Approval card store (CARDSTORE1, N3 D2): the insert-only card file the service writes.

One ASCII JSON object per line, each a talk_card log record ("created" or "tap":
card id, digest, expiry, single-use status). Lines are only ever appended; an
existing record is never rewritten. open_store() reads the file back (a plain
file only: no symlink, junction, hard link or folder, and no symlink or junction
among the folders above it, looked at again once the file is open; no name in the
path that ends in a space or a dot or is a Windows device name; at most MAX_BYTES;
whole printable-ASCII lines, no duplicate key, no NaN) and rebuilds the cards with
talk_card.rebuild(); anything else fails closed: a Refused and no cards.

What follows the last line end is a write that never finished (a power cut). A
read leaves it out, but it could have been the answer to any card before it, so
every card still open there is closed: only a card made later can be answered.
The next write puts those closings (ordinary "tap" records, a reject at the time
the card was made) and its own record in the place of that tail, and logs it. An
approved card needs no closing: its tap record is on file, no tap is taken again.

Every change goes through one funnel (CardStore._apply): reread and rebuild the
file, apply the card operation to that fresh state, check the file is still the
size just read, append, fsync, and only then swap the cards in memory. So a
second tap on one card is refused even from a stale store on the same file, and
a replayed or forged record makes the whole file unreadable instead of
approving twice. Only this module writes the file, from the service process;
nothing here sends anything, and card text, clock and random bytes all come
from the caller.
"""

import json
import logging
import os
import re
import stat
import sys
import threading
from dataclasses import dataclass, replace

from jarvis import talk_card

_log = logging.getLogger(__name__)
MAX_BYTES = 1024 * 1024
TAKEN_BACK = "TAKEN_BACK"  # the status of a decided card whose decision was taken back; also the verdict of take_back()
TAKEN_BACK_EVENT = "taken_back"  # this store's own record; the card rules know created and tap only
_LINES = re.compile(rb"(?:[\x20-\x7e]+\n)*")
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
# a name Windows reads in one way at the end of a path and in another in the middle of it
_ODD_NAME = re.compile(r".*[ .]|(?:con|prn|aux|nul|conin\$|conout\$|clock\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3])(?: *\..*)?",
                       re.IGNORECASE | re.DOTALL | re.ASCII)
_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)
# shortcut: one lock per process; the service is the only writer process, a second one is out of design
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Refused:
    reason: str


def open_store(path):
    """A CardStore with the cards rebuilt from path (absent file: none yet), or a Refused; never raises."""
    try:
        try:
            path = os.fspath(path)
        except TypeError:
            return Refused("bad_path")
        if type(path) is not str or not path or "\x00" in path:
            return Refused("bad_path")
        card_file = _CardFile(path)
        with _LOCK:
            got = _rebuilt(card_file)
        if isinstance(got, Refused):
            return got
        return CardStore(card_file, got[0])
    except Exception:  # noqa: BLE001 - fail closed
        return Refused("internal_error")


class CardStore:
    """Cards of one card file; create() and resolve() answer a talk_card.Outcome and never raise."""

    def __init__(self, card_file, cards):
        self._file = card_file
        self._cards = cards

    @property
    def cards(self):
        """The cards as of this store's last read (empty after a failed read)."""
        return dict(self._cards)

    def create(self, text, action_class, cited, now, ttl, random_bytes):
        return self._apply(lambda cards: talk_card.create(
            text, action_class, cited, now, ttl, random_bytes, cards=cards))

    def resolve(self, tap):
        return self._apply(lambda cards: talk_card.resolve(cards, tap))

    def take_back(self, card_id, now):
        """Close a decided card whose decision never reached the ledger: TAKEN_BACK, or REFUSED.

        The answer stays in the log and gets its own closing record after it, so the card is
        no longer approved (verify() says no) and cannot be pressed again.
        """
        return self._apply(lambda cards: _take_back(cards, card_id, now))

    def _apply(self, op):
        """The one write path: reread, rebuild, op, same size, append, fsync, then swap."""
        try:
            with _LOCK:
                got = _rebuilt(self._file)
                if isinstance(got, Refused):
                    self._cards = {}
                    return _refused(got.reason)
                cards, size, end, closings = got
                out = op(cards)
                if out.record is None:
                    self._cards = cards
                    return out
                data = b"".join(json.dumps(record, ensure_ascii=True, separators=(",", ":"),
                                           allow_nan=False).encode("ascii") + b"\n"
                                for record in (*closings, out.record))
                # shortcut: no rotation, new records are refused at MAX_BYTES; rotate when cards outgrow it
                if end + len(data) + (end < size) > MAX_BYTES:  # save() needs one byte more in the place of a tail
                    self._cards = cards
                    return _refused("store_full")
                failed = self._file.save(data, size, end)
                if failed is not None:
                    self._cards = cards
                    return _refused(failed.reason)
                self._cards = out.cards
                return out
        except Exception:  # noqa: BLE001 - fail closed, memory unchanged
            return _refused("internal_error")


class _CardFile:
    """The card file's only reader and writer (plain file, size cap, append only but for a tail)."""

    def __init__(self, path):
        self._path = path

    def load(self):
        """(records, size, end of the last line) from the file ([], 0, 0 when absent), or a Refused."""
        parents = _parents(self._path)
        if parents is None:
            return Refused("not_plain_file")
        try:
            seen = os.lstat(self._path)
        except FileNotFoundError:
            return [], 0, 0
        except (OSError, ValueError):
            return Refused("unreadable")
        if not _plain(seen):
            return Refused("not_plain_file")  # symlink, junction, hard link or folder: never read
        if seen.st_size > MAX_BYTES:
            return Refused("too_large")
        try:
            with open(os.open(self._path, os.O_RDONLY | _FLAGS), "rb") as fh:
                if not _in_place(self._path, fh.fileno(), parents):
                    return Refused("file_changed")
                if not _same(seen, os.fstat(fh.fileno())):
                    return Refused("not_plain_file")
                raw = fh.read(MAX_BYTES + 1)
        except OSError:
            return Refused("unreadable")
        if len(raw) > MAX_BYTES:
            return Refused("too_large")
        end = raw.rfind(b"\n") + 1
        records = _records(raw[:end])
        return Refused("corrupt_file") if records is None else (records, len(raw), end)

    def save(self, data, expected_size, end=None):
        """Append data, in the place of what follows end, if the file is still expected_size bytes: None, or a Refused."""
        torn = end is not None and end < expected_size
        parents = _parents(self._path)
        if parents is None:
            return Refused("not_plain_file")
        try:
            seen = os.lstat(self._path)
        except FileNotFoundError:
            seen = None
        except (OSError, ValueError):
            return Refused("write_failed")
        if seen is not None and not _plain(seen):
            return Refused("not_plain_file")
        flags = (os.O_RDWR if torn else os.O_WRONLY | os.O_APPEND) | _FLAGS
        if seen is None:
            flags |= os.O_CREAT | os.O_EXCL  # never follows a link planted since the lstat
        try:
            fd = os.open(self._path, flags, 0o600)
        except FileExistsError:
            return Refused("file_changed")
        except OSError:
            return Refused("write_failed")
        try:
            with open(fd, "r+b" if torn else "ab") as fh:
                if not _in_place(self._path, fh.fileno(), parents):
                    return Refused("file_changed")  # a file just created there stays, empty
                now = os.fstat(fh.fileno())
                if (seen is not None and not _same(seen, now)) or now.st_size != expected_size:
                    return Refused("file_changed")
                if torn:
                    _replace_tail(fh, data, end)
                    return None
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            return Refused("write_failed")
        return None


def _replace_tail(fh, data, end):
    """Put data in the place of the tail that starts at end; raises OSError.

    A file that lost its tail but not yet got every closing would show cards as open again, and a line that landed in
    part would damage the whole file. So the text goes in first without its line ends and one byte longer: whichever
    part of it lands, all of it is still a tail. Then each line end goes in, the next only once this one is on the disk,
    and the rest of the tail goes last: wherever this stops, whole lines and a tail are left, and it closes them again.
    """
    _put(fh, end, data.replace(b"\n", b" ") + b" ")
    at = end
    for line in data.split(b"\n")[:-1]:
        at += len(line) + 1
        _put(fh, at - 1, b"\n")
    fh.truncate(end + len(data))
    os.fsync(fh.fileno())
    _log.warning("card store: yarım kalan kayıt atıldı")


def _put(fh, at, data):
    """data at that place of the file, on the disk; raises OSError."""
    fh.seek(at)
    fh.write(data)
    fh.flush()
    os.fsync(fh.fileno())


def _refused(reason):
    return talk_card.Outcome(talk_card.REFUSED, reason)


def _parents(path):
    """(st_dev, st_ino) of every folder above path (None for a missing one), or None when path is refused.

    Refused: a folder that is a symlink or junction or cannot be looked at, and a path with an odd name in it
    (lstat would look at another folder than the open goes through).
    Accepted limit: the walk ends at the root of path; what a subst or mapped drive letter stands for is not seen.
    """
    given, path = path, os.path.abspath(path)
    if _odd_name(given) or _odd_name(path):  # as given, and with the current folder
        return None
    found = []
    while (folder := os.path.dirname(path)) != path:
        path = folder
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            found.append(None)
            continue
        except (OSError, ValueError):
            return None
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
            return None
        found.append((st.st_dev, st.st_ino))
    return found


def _odd_name(path):
    return any(_ODD_NAME.fullmatch(name) for name in re.split(r"[\\/:]", path))


def _in_place(path, fd, parents):
    """True when the open file fd is the plain file at path, below the same plain folders as before the open.

    Asked after the open and before the first byte: a folder swapped for a junction since the
    first look is seen here, and one swapped back again left another file (or none) at path.
    parents is the answer of that first look: a folder replaced while this walk runs is another one.
    Limit: the same folder, moved behind a junction by two timed swaps, keeps its identity and passes.
    """
    if _parents(path) != parents:
        return False
    try:
        return _same(os.lstat(path), os.fstat(fd))
    except (OSError, ValueError):
        return False


def _plain(st):
    return (stat.S_ISREG(st.st_mode) and not getattr(st, "st_file_attributes", 0) & _REPARSE
            and st.st_nlink == 1)


def _same(seen, now):
    return _plain(now) and (seen.st_dev, seen.st_ino) == (now.st_dev, now.st_ino)


def _unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def _no_constant(name):
    raise ValueError("not a JSON number: " + name)


def _records(raw):
    """The records of whole printable-ASCII lines, or None (control byte, empty line, bad JSON)."""
    if _LINES.fullmatch(raw) is None:
        return None
    try:
        return [json.loads(line, object_pairs_hook=_unique, parse_constant=_no_constant)
                for line in raw.decode("ascii").split("\n")[:-1]]
    except (ValueError, RecursionError):
        return None


def _is_back(record):
    return type(record) is dict and record.get("event") == TAKEN_BACK_EVENT


def _take_back(cards, card_id, now):
    """The Outcome of closing a decided card: TAKEN_BACK with its record and the new cards, or REFUSED."""
    card = cards.get(card_id) if type(card_id) is str else None
    if card is None or card.status not in (talk_card.APPROVED, talk_card.REJECTED):
        return _refused("not_decided")
    if type(now) not in (int, float) or not abs(now) <= sys.float_info.max or now < card.created_at:  # an int has no end
        return _refused("bad_time")
    record = {"event": TAKEN_BACK_EVENT, "card_id": card_id, "time": now}
    return talk_card.Outcome(TAKEN_BACK, "", None, record, {**cards, card_id: replace(card, status=TAKEN_BACK)})


def _rebuilt(card_file):
    """(cards, size, end of the last line, records that close the cards a tail leaves open), or a Refused."""
    got = card_file.load()
    if isinstance(got, Refused):
        return got
    backs = [(at, record) for at, record in enumerate(got[0]) if _is_back(record)]
    out = talk_card.rebuild([record for record in got[0] if not _is_back(record)])
    if out.verdict != talk_card.REBUILT:
        return Refused("corrupt_log")
    cards = dict(out.cards)
    for at, record in backs:  # each closes one decided card, once, and stands after that card's answer
        taken = _take_back(cards, record.get("card_id"), record.get("time"))
        answered = any(type(old) is dict and old.get("event") == "tap" and old.get("card_id") == record.get("card_id")
                       for old in got[0][:at])
        if taken.record != record or not answered:
            return Refused("corrupt_log")
        cards = taken.cards
    (_, size, end), closings = got, []
    if end < size:
        for card in list(cards.values()):
            if card.status == talk_card.PENDING:
                closed = talk_card.resolve(cards, talk_card.Tap(card.card_id, "reject", "pc", 0, card.created_at))
                cards = closed.cards
                closings.append(closed.record)
    return cards, size, end, closings
