"""PPSHELL2: read exactly the file that was checked, and never touch a remote path.

The path is judged by its text first, then its drive letter by what it stands for, and only then the file system is
asked. Parents that are links are read one by one, never followed, so a link to a share ends here untouched.
The bytes come from one open handle that is the same file as the one checked and that the system names by the path
that was walked. Nothing here raises on bad input.
It stands under jarvis/face because shell.py needs it and the face pack carries only this folder.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePath

MAX_LINKS = 16
_DRIVE = re.compile(r"[A-Za-z]:[\\/]")   # a drive path; never relative, drive-relative, UNC, device or extended
_LOCAL_DRIVES = (2, 3, 6)                # GetDriveTypeW: removable, fixed, RAM disk; not 4, a mapped share
_VOLUME = re.compile(r"\\Device\\[^\\]+")   # what a real drive letter stands for; a SUBST letter names a folder
_LONGEST = 32768                         # the longest path Windows has, in characters
_NAME_SURROGATE = 0x20000000             # reparse tag bit: the entry stands for another path (symlink, junction)
_REPARSE = 0x400                         # FILE_ATTRIBUTE_REPARSE_POINT


@dataclass(frozen=True)
class Refused:
    reason: str   # bad_path, bad_limit, missing, not_plain, linked, too_big, changed, empty, read_failed


def _kernel(name: str, first: str | int, size: int, *rest: int) -> tuple[int, str]:
    """(number, text) one kernel32 call answers; size 0: it takes no text buffer. first: a path or a file handle.

    Our own library handle: argtypes never leak to other users."""
    import ctypes
    from ctypes import wintypes
    ask = getattr(ctypes.WinDLL("kernel32"), name)
    ask.restype = wintypes.DWORD
    kinds = [wintypes.HANDLE if type(first) is int else wintypes.LPCWSTR]
    if not size:
        ask.argtypes = kinds
        return int(ask(first)), ""
    ask.argtypes = [*kinds, wintypes.LPWSTR, *[wintypes.DWORD] * (1 + len(rest))]
    room = ctypes.create_unicode_buffer(size)
    return int(ask(first, room, size, *rest)), room.value


def _kernel_text(name: str, first: str | int, *rest: int) -> str:
    count, text = _kernel(name, first, _LONGEST, *rest)
    if not 0 < count < _LONGEST:
        raise OSError(f"{name} gave no answer")
    return text


def _drive_type(root: str) -> int:
    """GetDriveTypeW of "C:\\"; 0 (unknown) off Windows and for a letter that stands for a folder (SUBST)."""
    if os.name != "nt" or not _VOLUME.fullmatch(_kernel_text("QueryDosDeviceW", root[:2])):
        return 0                                           # the folder's own parents would go unchecked
    return _kernel("GetDriveTypeW", root, 0)[0]            # asked last: it opens what the letter stands for


def _split(text: str) -> tuple[str, list[str]] | None:
    """(root, parts) of an absolute path on a local drive, else None. Asks the drive, never the file system."""
    if "\x00" in text:
        return None
    if _DRIVE.match(text):
        text = ntpath.normpath(text)                       # Windows drops ".." by text, before any link
        parts = [part for part in text[3:].split("\\") if part]
        if any(":" in part or part[-1] in " ." for part in parts):
            return None                                    # ":" names a stream; Windows drops some end dots and spaces
        return (text[:3], parts) if _drive_type(text[:3]) in _LOCAL_DRIVES else None
    if os.name != "nt" and text[:1] == "/" and text[1:2] != "/":
        return "/", [part for part in text.split("/") if part not in ("", ".")]
    return None


def _is_link(path: str) -> bool:
    """Whether path stands for another path. Raises NotADirectoryError when it is neither a link nor a folder."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) & _NAME_SURROGATE:
        return True
    if not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(path)
    return False


def _link_target(path: str) -> str:
    """What the link at path names, by text. The link itself is read, its target is not touched."""
    target = os.readlink(path)
    if target.startswith("\\\\?\\") and _DRIVE.match(target[4:]):   # how Windows stores a local junction
        target = target[4:]
    return target


def _walk(text: str) -> str | None:
    """text with every linked parent replaced by what it names; the last part is not looked at."""
    split = _split(text)
    links = 0
    while split is not None:
        here, parts = split
        flavour = ntpath if here != "/" else posixpath
        split = None
        for at, part in enumerate(parts[:-1]):
            if part == "..":                               # POSIX only: here is free of links, so by text is right
                here = posixpath.dirname(here)
                continue
            step, rest = flavour.join(here, part), parts[at + 1:]
            try:
                linked = _is_link(step)
            except (FileNotFoundError, NotADirectoryError):  # no folder, so nothing below it can be a link
                return None if ".." in rest else flavour.join(step, *rest)
            if not linked:
                here = step
                continue
            if links == MAX_LINKS:
                return None
            links += 1
            split = _split(flavour.join(here, _link_target(step), *rest))
            break
        else:
            return flavour.join(here, *parts[-1:])
    return None


def local_path(path: object) -> str | Refused:
    """path as text on a local drive with no link among its parents. The last part may still be a link or missing."""
    try:
        if type(path) is not str and not isinstance(path, PurePath):
            return Refused("bad_path")
        found = _walk(str(path))
    except Exception:  # an unreadable parent or an odd path object: not known to be local
        return Refused("bad_path")
    return Refused("bad_path") if found is None else found


def _doubt(st: os.stat_result, max_bytes: int, one_name: bool) -> str:
    """Why this stat is not a file to read, "" when it is."""
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
        return "not_plain"
    if one_name and st.st_nlink > 1:
        return "linked"
    return "too_big" if st.st_size > max_bytes else ""


def _open(path: str) -> int:
    """A read descriptor; never waits for a FIFO's writer nor follows a link as the last part, where the system can."""
    flags = os.O_RDONLY
    for name in ("O_BINARY", "O_NONBLOCK", "O_NOFOLLOW", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    return os.open(path, flags)


def _opened_path(fd: int) -> str:
    """The path the system itself gives the open file, every link followed. Raises when it cannot name one."""
    if os.name != "nt":
        return os.readlink(f"/proc/self/fd/{fd}")
    import msvcrt
    return _kernel_text("GetFinalPathNameByHandleW", msvcrt.get_osfhandle(fd), 0).removeprefix("\\\\?\\")


def _is_walked(fd: int, text: str) -> bool:
    """Whether the open file lies at text, the walked path: a parent swapped for a link lands somewhere else."""
    opened = _opened_path(fd)
    if os.name != "nt":
        return opened == text
    if ntpath.normcase(opened) != ntpath.normcase(text) and "~" in text:
        text = _kernel_text("GetLongPathNameW", text)      # a short name, RUNNER~1; the system says the long one
    return ntpath.normcase(opened) == ntpath.normcase(text)


def read_checked(path: object, max_bytes: int, *, one_name: bool = False) -> bytes | Refused:
    """The bytes of the regular local file at path, at most max_bytes. one_name: a hard-linked file is refused.

    A linked parent on a local drive is accepted, a link as the last part is not."""
    # shortcut: the walk, the lstat and the open are separate calls, so a same-user process that swaps in a link to a
    # share between them can still make the lstat or the open reach it; its bytes are refused, because the open file is
    # not where the walk ended. A CreateFile that opens the link itself, folder by folder, is the upgrade
    if type(max_bytes) is not int or max_bytes < 0:
        return Refused("bad_limit")
    text = local_path(path)
    if type(text) is not str:
        return Refused("bad_path")
    try:
        before = Path(text).lstat()
    except (OSError, ValueError):                          # ValueError: a path the system cannot take
        return Refused("missing")
    try:
        doubt = _doubt(before, max_bytes, one_name)
        if doubt:
            return Refused(doubt)
        fd = _open(text)
        try:
            now = os.fstat(fd)
            doubt = _doubt(now, max_bytes, one_name)
            if doubt:
                return Refused(doubt)
            if not now.st_ino or ((before.st_ino, before.st_dev, before.st_size)
                                  != (now.st_ino, now.st_dev, now.st_size)):
                return Refused("changed")                  # no file id: nothing proves it is the same file
            if not _is_walked(fd, text):
                return Refused("changed")
            with open(fd, "rb", closefd=False) as handle:
                data = handle.read(max_bytes + 1)
        finally:
            os.close(fd)
    except Exception:  # OSError, or MemoryError on a big cap
        return Refused("read_failed" if before.st_size else "empty")
    return data if len(data) <= max_bytes else Refused("too_big")   # it grew after the check
