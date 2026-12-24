"""CARDLEDGER1: the durable single-use record behind card_grant, one JSON line per grant event.

card_grant is pure and in memory; this file is what makes a spent grant stay spent after a restart. Insert-only:
nothing here edits or removes a line. The file is the only record, so every write rereads it, replays it through
card_grant.rebuild with the new record on the end and only then appends and fsyncs. One bad line refuses the whole
file: a ledger that cannot be read in full cannot prove that a grant is unspent.

"<ledger>.lock" is locked over that whole step, so one process at a time reads and writes. It also holds the mark:
how many lines were seen and a hash over them, so a ledger that lost lines is refused. The mark has two slots and a
write goes to the one without the newest mark, so writes cut short leave the older mark to read; only the very first
mark has no older one. Never delete, empty or restore the lock file: a new process cannot tell when both files were
changed, so an older copy of both reads as whole and a grant spent since then reads as unspent. A name ending in
".lock" is no ledger: it could be the lock of another one.
"""

import contextlib
import hashlib
import json
import os
import re
import stat
import threading
import time
from pathlib import Path

from jarvis import card_grant
from jarvis.card_grant import Refused

# shortcut: no rotation, a full ledger refuses new records; add a new file per period when 1 MiB gets close
MAX_BYTES = 1024 * 1024
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_SURROGATE = 0x20000000  # the reparse tag bit of a name that stands for another one: symlink, junction, mount point
_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)
_LOCK = threading.Lock()  # taken inside the file lock
_WAIT_S = 5.0
_SLOT = 74  # bytes of one mark
_SEEN = {}  # path -> the last mark this process made durable; outlives a deleted lock file


def load(path):
    """The card_grant.Book the ledger at this absolute path proves (absent file: empty book), else Refused."""
    try:
        path = _path(path)
        if type(path) is Refused:
            return path
        known = os.path.normcase(path) in _SEEN  # asked before the look: a first commit may land right after it
        with _locked(path, create=False) as fd:
            if type(fd) is Refused:
                return fd
            if fd is None:  # neither ledger nor lock file
                return Refused("corrupt_log") if known else card_grant.EMPTY
            with _LOCK:
                got = _load(path, fd)
            return got if type(got) is Refused else got[3]
    except Exception:
        return Refused("internal_error")


def commit(path, record):
    """True only once this issued, consumed or settled record is on disk, else Refused.

    Bound to a path it is run_card's commit. Refused is truthy: only `is True` means durable. "unknown" is a failure
    after the write began: the record may have landed, and the next read counts the grant as spent or refuses a half
    line.
    """
    try:
        path = _path(path)
        if type(path) is Refused:
            return path
        if type(record) is not dict or len(record) > len(card_grant._KEYS["issued"]):  # the widest event
            return Refused("malformed")
        record = record.copy()  # what is checked is what is written
        with _locked(path, create=True) as fd:
            if type(fd) is Refused:
                return fd
            with _LOCK:
                got = _load(path, fd)
                if type(got) is Refused:
                    return got
                records, raw, seen, _, at = got
                book = card_grant.rebuild([*records, record])  # the compare: a spent grant is already_consumed here
                if type(book) is Refused:
                    return book
                data = _line(record)
                if len(raw) + len(data) > MAX_BYTES:
                    return Refused("store_full")
                mark = _mark([*raw.splitlines(keepends=True), data])  # nothing after the write may fail untold
                done = _append(path, data, len(raw), seen)
                if done is not True:
                    return done
                return True if _save(path, fd, mark, at) else Refused("unknown")
    except Exception:
        return Refused("internal_error")


def _path(path):
    """The one absolute name of a local file as str, else Refused: a second name would be a second ledger."""
    try:
        path = os.fspath(path)
    except Exception:
        return Refused("bad_path")
    if not isinstance(path, str):
        return Refused("bad_path")
    if os.name == "nt":  # by shape, before any call that could reach a share; isabs takes a driveless path before 3.13
        ok = re.fullmatch(r"[A-Za-z]:[\\/][^:]*[^:. \\/]", path)
    else:
        ok = os.path.isabs(path) and not path.startswith("//")
    if not ok or os.path.normpath(path).lower().endswith(".lock"):
        return Refused("bad_path")
    try:
        for name in (*reversed(Path(path).parents), path):  # from the root down, before realpath follows a link
            with contextlib.suppress(FileNotFoundError):
                if _link(os.lstat(name)):
                    return Refused("not_plain_file")
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return Refused("unreadable")
    if os.path.normcase(real) != os.path.normcase(os.path.normpath(path)):  # a second spelling
        return Refused("not_plain_file")
    return real


def _os_lock(fd, unlock=False):
    """Lock or unlock byte 0 without waiting; OSError when another handle holds it."""
    os.lseek(fd, 0, os.SEEK_SET)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


def _open_lock(path, create):
    """An fd on the lock file; None when it may not be created and there is no ledger either; Refused for a link."""
    lock, flags = path + ".lock", os.O_RDWR | _FLAGS
    with contextlib.suppress(FileNotFoundError):  # before any open: on Windows a create follows a dangling link
        if not _plain(os.lstat(lock)):
            return Refused("not_plain_file")
    try:
        return os.open(lock, flags)
    except FileNotFoundError:
        if not create:
            try:
                os.lstat(path)
            except FileNotFoundError:
                return None
    try:
        return os.open(lock, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:  # another process made it first
        return os.open(lock, flags)


def _take(path, create):
    """The locked fd, None as _open_lock gives it, else Refused."""
    try:
        fd = _open_lock(path, create)
    except FileNotFoundError:
        return Refused("write_failed")
    except (OSError, ValueError):
        return Refused("unreadable")
    if type(fd) is not int:
        return fd
    why = "unreadable"
    try:
        if not _same(os.lstat(path + ".lock"), os.fstat(fd)):
            why = "not_plain_file"
        else:
            why, end = "locked", time.monotonic() + _WAIT_S
            while True:
                try:
                    _os_lock(fd)
                    return fd
                except OSError:
                    if time.monotonic() >= end:
                        break
                time.sleep(0.01)
    except OSError:
        pass
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return Refused(why)


@contextlib.contextmanager
def _locked(path, create):
    fd = _take(path, create)
    try:
        yield fd
    finally:
        if type(fd) is int:
            try:
                with contextlib.suppress(Exception):  # the answer is already known; closing lets go too
                    _os_lock(fd, unlock=True)
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _link(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0) & _SURROGATE)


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


def _marks(lines):
    """The mark after no line, after the first and so on: the line count and a hash chained over the lines."""
    chain, marks = bytes(32), []
    for n, line in enumerate((b"", *lines)):
        if n:
            chain = hashlib.sha256(chain + line).digest()
        marks.append(b"%08d %s\n" % (n, chain.hex().encode()))
    return marks


def _mark(lines):
    return _marks(lines)[-1]


def _torn(slot, marks, newest):
    """True for what cut writes leave: the start of one of these marks, then nothing, NULs or the end of one of them.
    Two cuts: the start of the last mark, a piece of newest, then nothing, NULs or the end of the mark before newest.
    A last line swapped for one whose mark starts the same passes: the bytes equal such a legal two-cut state."""
    k = max(len(os.path.commonprefix([slot, mark])) for mark in marks)
    if not slot[k:].strip(b"\0") or any(slot[k:] == mark[k:] for mark in marks):
        return True
    if len(marks) < 3 or newest != marks[-2]:  # the mark of no line is never written
        return False
    k = len(os.path.commonprefix([slot, marks[-1]]))
    k += len(os.path.commonprefix([slot[k:], newest[k:]]))
    return not slot[k:].strip(b"\0") or any(slot[k:] == mark[k:] for mark in marks[1:-2][-1:])


def _save(path, fd, mark, at):
    """True once the mark is durable at this offset of the lock file; _SEEN moves only then."""
    try:
        os.lseek(fd, at, os.SEEK_SET)
        if os.write(fd, mark) != len(mark):
            return False
        os.fsync(fd)
    except Exception:
        return False
    _SEEN[os.path.normcase(path)] = mark
    return True


def _sync(path, seen):
    """True once the ledger _load read is on disk: a mark must never be ahead of it after a power loss."""
    try:
        with open(os.open(path, os.O_WRONLY | os.O_APPEND | _FLAGS), "ab") as fh:
            if not _same(seen, os.fstat(fh.fileno())):
                return False
            os.fsync(fh.fileno())
        return True
    except OSError:
        return False


def _load(path, fd):
    """(records, raw, stat or None when absent, book, where the next mark goes), else Refused; both locks are held."""
    seen, raw = None, b""
    try:
        seen = os.lstat(path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return Refused("unreadable")
    if seen is not None:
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
    lines = raw.splitlines(keepends=True)
    marks, mine = _marks(lines), _SEEN.get(os.path.normcase(path), b"")
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        old = os.read(fd, 2 * _SLOT + 1)
    except OSError:
        return Refused("unreadable")
    slots, mark = (old[:_SLOT], old[_SLOT:]), marks[-1]
    newest = max((slot for slot in slots if slot in marks), default=b"")  # the count comes first and has a fixed width
    if len(old) > 2 * _SLOT or old and not (
            newest and all(slot in marks or _torn(slot, marks, newest) for slot in slots)):
        return Refused("corrupt_log")
    if mine and mine not in marks:
        return Refused("corrupt_log")
    at = _SLOT if newest and slots[0] == newest else 0  # never over the newest mark
    if lines and not newest == mine == mark:  # what is read as spent stays spent
        if not (newest == mark or _sync(path, seen)) or not _save(path, fd, mark, at):
            return Refused("write_failed")
        at = _SLOT - at
    return records, raw, seen, book, at


def _append(path, data, size, seen):
    """True once data is fsynced onto the very file _load read; the caller holds both locks."""
    flags, wrote = os.O_WRONLY | os.O_APPEND | _FLAGS, False
    if seen is None:
        flags |= os.O_CREAT | os.O_EXCL
    try:
        with open(os.open(path, flags, 0o600), "ab") as fh:
            now = os.fstat(fh.fileno())
            if now.st_size != size or not _same(seen or now, now):
                return Refused("file_changed")
            wrote = True
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        return True if _same(now, os.lstat(path)) else Refused("unknown")
    except Exception as exc:
        return Refused("unknown" if wrote else "file_changed" if isinstance(exc, FileExistsError) else "write_failed")
