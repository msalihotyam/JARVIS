"""CARDLEDGER1: the durable single-use record behind card_grant, one JSON line per grant event.

card_grant is pure and in memory; this file is what makes a spent grant stay spent after a restart. Insert-only:
nothing here edits or removes a line. The file is the only state, so every write rereads it, replays it through
card_grant.rebuild with the new record on the end and only then appends and fsyncs. One bad line refuses the whole
file: a ledger that cannot be read in full cannot prove that a grant is unspent.

A missing ledger is an empty one. A grant from a lost ledger is then unknown and cannot be spent, but the
history is gone too: the caller must not issue a second grant for an old card.
"""

import json
import os
import stat
import threading

from jarvis import card_grant
from jarvis.card_grant import Refused

# shortcut: no rotation, a full ledger refuses new records; add a new file per period when 1 MiB gets close
MAX_BYTES = 1024 * 1024
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)
# shortcut: one lock per process, the service is the only writer; needs a file lock once a second process writes
_LOCK = threading.Lock()


def load(path):
    """The card_grant.Book the ledger at this absolute path proves (absent file: empty book), else Refused."""
    try:
        path = _path(path)
        if path is None:
            return Refused("bad_path")
        with _LOCK:  # a read during an append would see half a line
            got = _load(path)
        return got if type(got) is Refused else got[3]
    except Exception:
        return Refused("internal_error")


def commit(path, record):
    """True only once this issued, consumed or settled record is on disk, else Refused.

    Bound to a path it is run_card's commit. Refused is truthy: only `is True` means durable. After a failed write
    the record may still have landed; the next read then counts the grant as spent, or refuses a half line.
    """
    try:
        path = _path(path)
        if path is None:
            return Refused("bad_path")
        if type(record) is not dict:
            return Refused("malformed")
        record = record.copy()  # what is checked is what is written
        with _LOCK:
            got = _load(path)
            if type(got) is Refused:
                return got
            records, size, seen, _ = got
            book = card_grant.rebuild([*records, record])  # the compare: a spent grant is already_consumed here
            if type(book) is Refused:
                return book
            data = _line(record)
            if size + len(data) > MAX_BYTES:
                return Refused("store_full")
            return _append(path, data, size, seen)
    except Exception:
        return Refused("internal_error")


def _path(path):
    """The path as an absolute str, else None: a relative one would look empty from another folder."""
    try:
        path = os.fspath(path)
    except Exception:
        return None
    return path if isinstance(path, str) and os.path.isabs(path) else None


def _plain(st):
    """A regular file with one name: no link, junction or folder."""
    return (stat.S_ISREG(st.st_mode) and not getattr(st, "st_file_attributes", 0) & _REPARSE
            and st.st_nlink == 1)


def _same(seen, now):
    return _plain(now) and (seen.st_dev, seen.st_ino) == (now.st_dev, now.st_ino)


def _line(record):
    return json.dumps(record, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"


def _parse(raw):
    """The records, or None unless writing them again gives exactly these bytes."""
    try:
        records = [json.loads(line) for line in raw.decode("ascii").split("\n")[:-1]]
        return records if b"".join(map(_line, records)) == raw else None
    except (ValueError, RecursionError):
        return None


def _load(path):
    """(records, size, stat or None when absent, book), else Refused; the caller holds _LOCK."""
    try:
        seen = os.lstat(path)
    except FileNotFoundError:
        return [], 0, None, card_grant.EMPTY
    except (OSError, ValueError):
        return Refused("unreadable")
    if not _plain(seen):
        return Refused("not_plain_file")
    try:
        with open(os.open(path, os.O_RDONLY | _FLAGS), "rb") as fh:
            if not _same(seen, os.fstat(fh.fileno())):
                return Refused("not_plain_file")
            raw = fh.read(MAX_BYTES + 1)
    except OSError:
        return Refused("unreadable")
    if len(raw) > MAX_BYTES:
        return Refused("too_large")
    records = _parse(raw)
    if records is None:
        return Refused("corrupt_file")
    book = card_grant.rebuild(records)
    if type(book) is Refused:
        return Refused("corrupt_log")
    return records, len(raw), seen, book


def _append(path, data, size, seen):
    """True once data is fsynced onto the very file _load read; the caller holds _LOCK."""
    flags = os.O_WRONLY | os.O_APPEND | _FLAGS
    if seen is None:
        flags |= os.O_CREAT | os.O_EXCL
    try:
        with open(os.open(path, flags, 0o600), "ab") as fh:
            now = os.fstat(fh.fileno())
            if now.st_size != size or (seen is not None and not _same(seen, now)):
                return Refused("file_changed")
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except FileExistsError:
        return Refused("file_changed")
    except OSError:
        return Refused("write_failed")
    return True
