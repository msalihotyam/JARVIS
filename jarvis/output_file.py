"""One output name -> the bytes of one real file, and bytes -> one file under a free name.

Windows only, stdlib only. Both folders come from the caller: there is no default path here.
A refusal is a code from CODES; no name, path or content is ever in it, and nothing is logged.
"""

from __future__ import annotations

import os
import re
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path

from jarvis.brain_out import MAX_NAME, MAX_SUFFIX, MAX_TEXT_BYTES, name_refusal

MAX_BYTES = MAX_TEXT_BYTES

NOT_AVAILABLE = "not_available"  # no folder given, or the folder is not there
BAD_NAME = "bad_name"
BAD_DATA = "bad_data"  # save was given something that is not bytes
GONE = "gone"  # the folder is fine and the file is not there; nothing else gives this code
NOT_PLAIN = "not_plain"  # link, junction, second hard link, folder as file, another real path
TOO_LARGE = "too_large"
CHANGED = "changed"  # the opened file is not the file that was checked
NO_FREE_NAME = "no_free_name"
FAILED = "failed"  # any other error, "access denied" included
CODES = frozenset({NOT_AVAILABLE, BAD_NAME, BAD_DATA, GONE, NOT_PLAIN, TOO_LARGE, CHANGED,
                   NO_FREE_NAME, FAILED})

_NUMBERED = re.compile(r"(.+) \(([1-9][0-9]?)\)")  # the " (2)" that a taken name gets


@dataclass(frozen=True)
class Refused:
    code: str


def read(root, name):
    """The bytes of the output file `name` in `root`, or Refused."""
    if _bad_name(name):
        return Refused(BAD_NAME)
    folder = _folder(root)
    if isinstance(folder, Refused):
        return folder
    return _read_file(os.path.join(folder, name))


def save(folder, name, data):
    """The path that holds `data` under `name` (or "name (2)" ...) in `folder`, or Refused.

    Never overwrites. A file that already has a candidate name and the same bytes is the answer.
    A taken "name (2)" goes on with "name (3)": `read` knows one number, never "name (2) (2)".
    """
    if _bad_name(name):
        return Refused(BAD_NAME)
    if type(data) is not bytes:
        return Refused(BAD_DATA)
    if len(data) > MAX_BYTES:
        return Refused(TOO_LARGE)
    folder = _folder(folder)
    if isinstance(folder, Refused):
        return folder
    stem, first, kind = _split(name)
    for n in range(first, MAX_SUFFIX + 1):
        final = name if n == first else "%s (%d)%s" % (stem, n, kind)
        if len(final) > MAX_NAME:
            break
        path = os.path.join(folder, final)
        there = _read_file(path)
        if there == Refused(GONE):
            done = _create(folder, path, data)
            if done is not None:
                return done
            there = _read_file(path)  # taken meanwhile, maybe by the same bytes
        if there == data:
            return path
        if there == Refused(FAILED):  # nobody knows what is there: not the same as "taken"
            return there
    return Refused(NO_FREE_NAME)


def _split(name):
    """(stem, number, ending); a stem without a number from 2 to MAX_SUFFIX is whole and has 1."""
    stem, kind = os.path.splitext(name)
    numbered = _NUMBERED.fullmatch(stem)
    if numbered and 2 <= int(numbered[2]) <= MAX_SUFFIX:
        return numbered[1], int(numbered[2]), kind
    return stem, 1, kind


def _bad_name(name):
    """The rule of brain_out for the name that was asked for.

    brain_out writes "r (2).md" when "r.md" is taken, but its rule knows no parentheses: one
    such number (2 to MAX_SUFFIX) is taken off before the rule, as the chips already do.
    """
    if type(name) is not str or len(name) > MAX_NAME:
        return True
    stem, _, kind = _split(name)
    return name_refusal(stem + kind, kind) is not None


def _folder(folder):
    """The folder as a checked str path, or Refused."""
    if not isinstance(folder, (str, Path)):
        return Refused(NOT_AVAILABLE)
    path = os.path.normpath(folder)
    info = _plain(path, stat.S_ISDIR, NOT_AVAILABLE)
    return info if isinstance(info, Refused) else path


def _plain(path, right_type, missing):
    """The lstat of a path that is no link and is its own real path, or Refused."""
    try:
        info = os.lstat(path)
        # Symlinks and junctions both carry the reparse attribute; checked before realpath
        # follows them, so a link to nowhere is "not plain" and not "missing".
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return Refused(NOT_PLAIN)
        real = os.path.realpath(path, strict=True)
    except FileNotFoundError:
        return Refused(missing)
    except (OSError, ValueError):
        return Refused(FAILED)
    if os.path.normcase(real) != os.path.normcase(path):
        return Refused(NOT_PLAIN)
    if not right_type(info.st_mode):
        return Refused(NOT_PLAIN)
    return info


def _read_file(path):
    info = _plain(path, stat.S_ISREG, GONE)
    if isinstance(info, Refused):
        return info
    if info.st_nlink != 1:
        return Refused(NOT_PLAIN)
    if info.st_size > MAX_BYTES:
        return Refused(TOO_LARGE)
    try:
        with open(path, "rb") as handle:
            if not os.path.samestat(os.fstat(handle.fileno()), info):
                return Refused(CHANGED)
            data = handle.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return Refused(GONE)
    except OSError:
        return Refused(FAILED)
    if len(data) > MAX_BYTES:  # it grew after the check
        return Refused(TOO_LARGE)
    return data


def _create(folder, path, data):
    """path when data landed there, None when the name was taken meanwhile, or Refused.

    The bytes go to a new ".part" file first, so a write that stops half way, even by a
    crash, never leaves a file with the final name.
    """
    part = os.path.join(folder, uuid.uuid4().hex + ".part")
    try:
        handle = open(part, "xb")
    except OSError:
        return Refused(FAILED)  # nothing of ours is there, so nothing is removed
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(part, path)  # on Windows this refuses a taken name, it never replaces
        return path
    except FileExistsError:
        _drop(part)
        return None
    except OSError:
        _drop(part)
        return Refused(FAILED)


def _drop(part):
    try:
        os.unlink(part)
    except OSError:
        pass  # the leftover is named <hex>.part, not like an output
