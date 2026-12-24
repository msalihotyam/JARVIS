"""Correction inbox of one work run (AC3INBOX1).

append() adds a correction to the run's file in root (_path), read() returns those
not acknowledged yet, oldest first, and ack() marks one as handed on, after
which read() never returns it again. The writer and the reader may be different
processes: the file follows the job_registry rules (plain file, cross-process
lock, fsync, 4 MiB cap, a torn last line is never live).

A correction is data for the next task. It approves nothing and widens nothing.
Refused("io") from append() or ack() may still have stored the row: retry with
the same id and text. No public function raises: a failure is Refused(reason).
"""

import json
import os
import re
from dataclasses import dataclass

from jarvis import app_home, job_registry as jr

TEXT_CAP = 4096  # UTF-8 bytes of one correction
MAX_CORRECTIONS = 64  # per run, acknowledged ones included
Refused = jr.Refused
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")  # == job_sources._RUN_ID (pinned by test)
_DRIVE_ROOT = re.compile(r"[A-Za-z]:[\\/]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")  # all but tab, newline and return


@dataclass(frozen=True)
class Correction:
    id: str
    text: str


def _text_ok(text):
    # the length first: strip and encode would copy a text of any size
    if type(text) is not str or len(text) > TEXT_CAP or not text.strip():
        return False
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate
        return False
    return size <= TEXT_CAP and not _CONTROL.search(text)


def _path(root, run_id):
    if type(run_id) is not str or not _RUN_ID.fullmatch(run_id):
        return Refused("bad run id")
    root = os.fspath(root)
    if not os.path.isabs(root):
        return Refused("bad root")
    # By shape, before any call that could reach a share; isabs takes a UNC root, and before 3.13 a drive-less one.
    if os.name == "nt" and not _DRIVE_ROOT.match(root):
        return Refused("bad root")
    # A drive letter can stand for a share too; Windows' own record tells without asking the share.
    if os.name == "nt" and app_home._drive_type(root[:2] + "\\") not in app_home._LOCAL_DRIVES:
        return Refused("bad root")
    # NTFS ignores case: the places of the capitals keep "Abc" and "abc" in two files ("." is in no run id).
    capitals = sum(1 << n for n, char in enumerate(run_id) if char.isupper())
    return os.path.join(root, f"inbox-{run_id}{f'.{capitals:x}' if capitals else ''}.jsonl")


def _row(line, run_id):
    """The stored row, or None when it is corrupt or belongs to another run."""
    try:
        row = json.loads(line.decode("ascii"), object_pairs_hook=jr._no_dupes)
    except (ValueError, RecursionError):
        return None
    if type(row) is not dict or row.get("run") != run_id or not jr._id_ok(row.get("id")):
        return None
    if row.get("e") == "add":
        return row if set(row) == {"e", "run", "id", "text"} and _text_ok(row["text"]) else None
    return row if row.get("e") == "ack" and set(row) == {"e", "run", "id"} else None


def _replay(fd, run_id):
    """({id: text}, acknowledged ids, file size, torn tail or b""), or Refused."""
    os.lseek(fd, 0, os.SEEK_SET)  # the lock leaves the position past the content
    raw = os.read(fd, jr.FILE_CAP + 1)
    if len(raw) > jr.FILE_CAP:
        return Refused("too large")
    *lines, tail = raw.split(b"\n")
    texts, acked = {}, set()
    for line in lines:
        row = _row(line, run_id)
        if row is None:
            continue
        if row["e"] == "add":
            texts.setdefault(row["id"], row["text"])
        elif row["id"] in texts:  # an ack before its add must not hide a later correction
            acked.add(row["id"])
    return texts, acked, len(raw), tail


def _store(root, run_id, row):
    try:
        path = _path(root, run_id)
        if isinstance(path, Refused):
            return path
        if not jr._id_ok(row["id"]):
            return Refused("bad id")
        add = row["e"] == "add"
        fd = jr._open_plain(path, os.O_RDWR | os.O_APPEND | (os.O_CREAT if add else 0))
        if fd is None:
            return Refused("unknown correction")
        if isinstance(fd, Refused):
            return fd
        try:
            jr._lock(fd)
            try:
                got = _replay(fd, run_id)
                if isinstance(got, Refused):
                    return got
                texts, acked, size, tail = got
                known = texts.get(row["id"])
                if add:
                    if known is None and len(texts) >= MAX_CORRECTIONS:
                        return Refused("too many")
                    if known not in (None, row["text"]):
                        return Refused("id taken")
                    stored = known is not None
                else:
                    if known is None:
                        return Refused("unknown correction")
                    stored = row["id"] in acked
                if not stored:
                    line = json.dumps(row, separators=(",", ":")).encode("ascii") + b"\n"
                    if tail:
                        line = b"\xff\n" + line  # close a torn tail; it stays corrupt, never a live row
                    if size + len(line) > jr.FILE_CAP:
                        return Refused("too large")
                    if os.write(fd, line) != len(line):
                        return Refused("short write")
                os.fsync(fd)  # also for a stored row: the call that wrote it may have failed here
            finally:
                jr._unlock(fd)
        finally:
            os.close(fd)
    except Exception:
        return Refused("io")
    return None


def append(root, run_id, correction_id, text):
    """None once the correction is durable (the same id and text again is a no-op), or Refused."""
    if not _text_ok(text):
        return Refused("bad text")
    return _store(root, run_id, {"e": "add", "run": run_id, "id": correction_id, "text": text})


def ack(root, run_id, correction_id):
    """None once the acknowledgement is durable (again is a no-op), or Refused."""
    return _store(root, run_id, {"e": "ack", "run": run_id, "id": correction_id})


def read(root, run_id):
    """The Corrections not acknowledged yet, oldest first (a tuple), or Refused. Changes nothing."""
    try:
        path = _path(root, run_id)
        if isinstance(path, Refused):
            return path
        fd = jr._open_plain(path, os.O_RDONLY)
        if fd is None:
            return ()
        if isinstance(fd, Refused):
            return fd
        try:
            got = _replay(fd, run_id)
        finally:
            os.close(fd)
    except Exception:
        return Refused("io")
    if isinstance(got, Refused):
        return got
    texts, acked, _size, _tail = got
    return tuple(Correction(i, text) for i, text in texts.items() if i not in acked)
