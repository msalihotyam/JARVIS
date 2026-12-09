"""Deferred proposals for the remaining pane (REMAININGADD1): a bounded inbox reader and the row editor.

Every inbox file is written by another process, so each one is an outer boundary: only a regular
file is read (a symlink, junction or directory is skipped), its size is capped before any byte is
read, and the bytes go through talk_inbox.validate_record. Caps per scan: MAX_NAMES directory
entries looked at, MAX_OPENS files opened, SHOWN records kept. The reader never writes.

add/remove are the view commands' only path to remaining.json: under _WRITE_LOCK (in-process) and
talk_remaining.with_lock (the cross-process file lock scripts/remaining_set.py also takes) they read
the file strictly (talk_remaining.read_rows) and write it back through talk_remaining.write (temp
file + os.replace); a held lock past the bounded wait is Refused("busy"). Public functions never raise; a refusal is Refused(reason).

item_id(row): the first 16 lowercase hex characters of sha256 over the UTF-8 bytes of
json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")) for the 4-key row
{part, work, status, tone}. It is derived, never stored.
"""

import dataclasses
import hashlib
import json
import os
import stat
import threading
import time

from jarvis import talk_inbox, talk_remaining

MAX_NAMES = 4096
MAX_OPENS = 256  # F3: opens of candidate .json files per scan; <= 256 x 16 KiB = 4 MiB, at most once per feed TTL
SHOWN = 5
MAX_BYTES = talk_inbox.MAX_RECORD_BYTES
SUFFIX = ".json"
PART = "Sonraya"
TONE = "later"
MAX_WORK = 160
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
_HEX = frozenset("0123456789abcdef")
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
_WRITE_LOCK = threading.Lock()  # the single writer: local and remote edits of remaining.json queue here


@dataclasses.dataclass(frozen=True)
class Refused:
    reason: str


def valid_id(stem) -> bool:
    """A proposal id is an inbox file stem: 1..64 plain ASCII id characters, no leading dot."""
    return type(stem) is str and 1 <= len(stem) <= 64 and not stem.startswith(".") and set(stem) <= _ID_CHARS


def _names(folder):
    stems = []
    with os.scandir(folder) as entries:
        for count, entry in enumerate(entries):
            if count >= MAX_NAMES:
                break
            name = entry.name
            if name.endswith(SUFFIX) and valid_id(name[: -len(SUFFIX)]):
                stems.append(name[: -len(SUFFIX)])
    return sorted(stems, reverse=True)  # rec-<UTC stamp>-<hex>: the newest name sorts first


def _record(folder, stem):
    path = os.path.join(folder, stem + SUFFIX)
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE or info.st_size > MAX_BYTES:
        return None
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, size = [], 0
        while size <= MAX_BYTES:
            chunk = os.read(fd, MAX_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    finally:
        os.close(fd)
    if size > MAX_BYTES:
        return None
    record = talk_inbox.validate_record(b"".join(chunks))
    return record if isinstance(record, talk_inbox.InboxRecord) else None


def newest(inbox_dir) -> list:
    """The newest SHOWN deferred records as [{id, summary}], newest first; [] when none or unreadable."""
    try:
        stems = _names(inbox_dir)
    except Exception:
        return []
    shown = []
    for stem in stems[:MAX_OPENS]:
        try:
            record = _record(inbox_dir, stem)
        except Exception:
            continue
        if record is not None and record.kind == "deferred":
            shown.append({"id": stem, "summary": dict(record.text)["summary"]})
            if len(shown) == SHOWN:
                break
    return shown


def summary_of(inbox_dir, stem) -> str | Refused:
    """The summary of one deferred record; Refused("not_deferred") for another kind, else Refused("unknown_proposal")."""
    if not valid_id(stem):
        return Refused("unknown_proposal")
    try:
        record = _record(inbox_dir, stem)
    except Exception:
        record = None
    if record is None:
        return Refused("unknown_proposal")
    return dict(record.text)["summary"] if record.kind == "deferred" else Refused("not_deferred")


def item_id(row) -> str:
    """16 lowercase hex characters derived from the row's canonical JSON (see the module docstring)."""
    text = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def row_for(summary) -> dict:
    """The K75 row for one summary: cleaned work, cut to MAX_WORK - 1 characters plus an ellipsis when longer."""
    work = talk_remaining.clean(summary)
    if len(work) > MAX_WORK:
        work = work[: MAX_WORK - 1] + "…"
    return {"part": PART, "work": work, "status": "", "tone": TONE}


def _edit(state_dir, now, change):
    now = time.time() if now is None else now

    def locked():
        got = talk_remaining.read_rows(state_dir)
        if isinstance(got, talk_remaining.Refused):
            return got
        title, rows = got
        rows = change(rows)
        if isinstance(rows, Refused) or rows is None:
            return rows or "unchanged"
        written = talk_remaining.write(state_dir, title, rows, now)
        return written if isinstance(written, talk_remaining.Refused) else "written"

    with _WRITE_LOCK:  # in-process queue first; with_lock then holds the file lock across read-modify-write
        result = talk_remaining.with_lock(state_dir, locked)
    return Refused(result.reason) if isinstance(result, talk_remaining.Refused) else result


def add(state_dir, summary, now):
    """Append the row for summary: "written", "unchanged" (an equal row exists) or Refused("list_full" | ...)."""
    def change(rows):
        if row in rows:
            return None
        return Refused("list_full") if len(rows) >= talk_remaining.MAX_ROWS else [*rows, row]
    try:
        row = row_for(summary)
        return _edit(state_dir, now, change)
    except Exception:
        return Refused("internal")


def remove(state_dir, item, now):
    """Drop the one row whose item_id is item: "written" or Refused("unknown_item" | "ambiguous_item" | ...)."""
    def change(rows):
        found = [index for index, row in enumerate(rows) if item_id(row) == item]
        if len(found) > 1:
            return Refused("ambiguous_item")  # F5: equal rows (e.g. written by the CLI): never guess which one
        return rows[:found[0]] + rows[found[0] + 1:] if found else Refused("unknown_item")
    if not (type(item) is str and len(item) == 16 and set(item) <= _HEX):
        return Refused("unknown_item")
    try:
        return _edit(state_dir, now, change)
    except Exception:
        return Refused("internal")
