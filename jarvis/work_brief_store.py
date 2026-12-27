"""Writes the approved brief of one work item: <folder>/work_briefs/<item id>.json.

``jarvis/face/service_host.py`` asks for that file before it starts a job and
``jarvis/work_intake.py`` reads it. The text written is the text checked: it is
read back with ``clarify.fill_brief``, the reader's own field table, and every
check runs on what came back. No refusal carries any text of the brief.
"""
from __future__ import annotations

import json
import os
import secrets
import stat
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path

from jarvis import clarify, work_intake

DIR_NAME = "work_briefs"
_HEX = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class Refused:
    """bad_item, bad_brief, no_example, empty_slot, other_hash, too_big,
    bad_folder, bad_place, exists or write_failed."""

    reason: str


def _is_item(value: object) -> bool:
    """The item id ``service_host._is_item`` takes."""
    return type(value) is str and len(value) == 16 and set(value) <= _HEX


def _plain(path: Path, is_kind) -> bool:
    """True for a real folder or file, never a link or junction; raises OSError."""
    st = os.lstat(path)
    reparse = getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return is_kind(st.st_mode) and not reparse


def _home(folder: object) -> Path:
    """The given folder; raises unless it is a full local path to a real one."""
    path = Path(folder)  # type: ignore[arg-type]
    if not path.is_absolute() or path.drive.startswith("\\\\") or not _plain(path, stat.S_ISDIR):
        raise ValueError("not a plain local folder")
    return path


def _checked(brief: object, approved_hash: object) -> bytes | Refused:
    """The bytes of the approved, complete brief."""
    if type(brief) is not clarify.ProjectBrief:
        return Refused("bad_brief")
    try:
        raw = json.dumps(asdict(brief), ensure_ascii=False, sort_keys=True).encode("utf-8")
        own = clarify.fill_brief(clarify.ProjectBrief(), json.loads(raw))
    except (TypeError, ValueError, RecursionError):
        return Refused("bad_brief")
    if not own.acceptance_examples:
        return Refused("no_example")
    if clarify.empty_slots(own):
        return Refused("empty_slot")
    if type(approved_hash) is not str or approved_hash != clarify.brief_hash(own):
        return Refused("other_hash")
    if approved_hash != clarify.brief_hash(brief):  # the rebuilding filled something in
        return Refused("other_hash")
    if len(raw) > work_intake.BRIEF_CAP:
        return Refused("too_big")
    return raw


def _same(target: Path, raw: bytes) -> bool | None:
    """Whether the file holds these bytes; None when there is no file yet."""
    try:
        with open(target, "rb") as f:
            return f.read(len(raw) + 1) == raw
    except FileNotFoundError:
        return None


def _put(target: Path, raw: bytes, over: bool) -> None:
    """The whole file or nothing: written beside the target, flushed, moved."""
    tmp = target.with_name(f"brief.{secrets.token_hex(8)}.tmp")
    try:
        with open(tmp, "xb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        # On Windows rename refuses a file that came in the meantime.
        (os.replace if over else os.rename)(tmp, target)
    finally:
        with suppress(OSError):
            os.unlink(tmp)


def write_brief(folder: str | os.PathLike[str], item_id: str, brief: clarify.ProjectBrief,
                approved_hash: str, *, replace: bool = False) -> Path | Refused:
    """Write the brief the operator said yes to; the file's path, or why not."""
    if not _is_item(item_id):
        return Refused("bad_item")
    raw = _checked(brief, approved_hash)
    if isinstance(raw, Refused):
        return raw
    try:
        home = _home(folder)
    except (OSError, TypeError, ValueError):
        return Refused("bad_folder")
    place = home / DIR_NAME
    target = place / f"{item_id}.json"
    try:
        with suppress(FileExistsError):
            os.mkdir(place)
        if not _plain(place, stat.S_ISDIR):
            return Refused("bad_place")
        with suppress(FileNotFoundError):
            if not _plain(target, stat.S_ISREG):
                return Refused("bad_place")
        same = _same(target, raw)
        if same:
            return target
        if same is False and replace is not True:
            return Refused("exists")
        _put(target, raw, over=same is False)
    except FileExistsError:
        return Refused("exists")
    except OSError:
        return Refused("write_failed")
    return target


def read_brief_state(folder: str | os.PathLike[str], item_id: str) -> str:
    """"missing", "ready" (the intake reads it) or "broken"; never raises."""
    try:
        if not _is_item(item_id):
            return "broken"
        home = _home(folder)
        if not _plain(home / DIR_NAME, stat.S_ISDIR):
            return "broken"
        target = home / DIR_NAME / f"{item_id}.json"
        if not _plain(target, stat.S_ISREG):
            return "broken"
        return "broken" if work_intake._read_brief(target) is None else "ready"
    except FileNotFoundError:
        return "missing"
    except Exception:  # the button asks this: any doubt is "broken"
        return "broken"
