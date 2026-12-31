"""Open one output of a job in its default Windows app (AC3OPEN1).

Only a document, picture or text file inside the job's own folder; folders,
programs, scripts and links never. Every folder from the job folder down to the
file must be a plain one (_is_plain), so Windows finds there what the disk
shows. The opener is passed in: nothing here starts an app and nothing calls
this yet. No public function raises: every failure is a typed Refused(reason)
and then nothing was opened, except "not opened", where the opener itself
failed.

The file is held open from the checks until the opener returns, so no file or
folder on its path can be renamed, deleted or replaced in that time. What the
started app opens by name after the opener returned is not covered.
"""

import contextlib
import ctypes
import itertools
import mmap
import os
import re
import stat
from dataclasses import dataclass


@dataclass(frozen=True)
class Refused:
    reason: str


# Closed on purpose, and by extension only: the content is never read. Types that commonly carry a script, a macro or
# a command are left out (html, svg, docm, xls, csv, rtf, ...); a PDF can still hold JavaScript, its reader decides.
OPENABLE = frozenset({
    ".pdf", ".docx", ".xlsx", ".pptx",
    ".txt", ".md", ".log",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp",
})
_NOFOLLOW = 0x00200000  # hold a link itself, not what it links to
_LONG = "\\\\?\\"  # how Windows starts the full path of a held object
_DRIVE = re.compile(r"[A-Za-z]:[\\/]")  # a plain local path: no UNC, \\?\, \\.\ or relative form
_MARKED = stat.FILE_ATTRIBUTE_READONLY | stat.FILE_ATTRIBUTE_SYSTEM | stat.FILE_ATTRIBUTE_REPARSE_POINT
# the shell shows "x.{class id}" as another object and reads "sub " or "sub.." as the folder "sub" beside it
_ODD_END = re.compile(r"([ .]|\.\{[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}\})\Z")

if os.name == "nt":
    import msvcrt
    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _K32.CreateFileW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                 ctypes.c_uint32, ctypes.c_void_p)
    _K32.CreateFileW.restype = ctypes.c_void_p
    _K32.CloseHandle.argtypes = (ctypes.c_void_p,)
    _K32.GetFinalPathNameByHandleW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32)
    _K32.GetFinalPathNameByHandleW.restype = ctypes.c_uint32


def _close(close, *args):
    """Release one hold. An error here comes after the opener ran, so it must not change or hide its result."""
    with contextlib.suppress(Exception):
        close(*args)


def _hold(held, path, flags=0):
    """An fd on `path` that `held` closes; until then Windows refuses to rename or delete it or any folder above it."""
    # 0x81 reads data: Windows ignores the share mode of an attributes-only handle. Share 3: others may read and write
    handle = _K32.CreateFileW(path, 0x81, 3, None, 3, 0x02000000 | flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except BaseException:
        _K32.CloseHandle(handle)
        raise
    held.callback(_close, os.close, fd)
    return fd


def _held_path(fd):
    """Where the held object really is: links resolved, letter case as on disk, starting with _LONG."""
    buf = ctypes.create_unicode_buffer(32768)
    size = _K32.GetFinalPathNameByHandleW(msvcrt.get_osfhandle(fd), buf, len(buf), 0)
    if not 0 < size < len(buf):
        raise ctypes.WinError(ctypes.get_last_error())
    return buf.value


def _is_plain(folder):
    """False for a folder that Windows may show as something else, such as a shortcut to another folder.

    That takes a link, a read-only or system mark, a desktop.ini or a name with an _ODD_END: none may be there.
    """
    return (not os.lstat(folder).st_file_attributes & _MARKED and _ODD_END.search(folder) is None
            and "desktop.ini" not in map(str.lower, os.listdir(folder))
            and not os.path.lexists(os.path.join(folder, "desktop.ini")))  # the short 8.3 name of another file


def open_output(root, path, opener):
    """None once opener(path) was called for the file `path` in the job folder `root`, else Refused.

    Both are full paths as Windows itself spells them: one that goes through a
    link, "..", a short 8.3 name or a mapped drive is refused, not repaired. An
    empty file is refused, it cannot be held in place. An opener that raises or
    returns False did not open.
    """
    with contextlib.ExitStack() as held:
        return _open_held(held, root, path, opener)


def _open_held(held, root, path, opener):
    try:
        if type(root) is not str or type(path) is not str:
            return Refused("bad path")
        if not callable(opener):
            return Refused("bad opener")
        if _DRIVE.match(root) is None:
            return Refused("bad root")
        wanted = os.path.normcase(path)
        if not (wanted + os.sep).startswith(os.path.normcase(os.path.join(root, ""))):
            return Refused("outside the job folder")
        if ":" in path[2:]:  # "a.txt:b.txt" names a hidden stream, not a file
            return Refused("bad path")
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            return Refused("bad root")
        fd = _hold(held, path)
        place = _held_path(fd)
        if os.path.normcase(place) != _LONG + wanted:
            return Refused("not a plain path")
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or os.path.splitext(path)[1].lower() not in OPENABLE:
            return Refused("type not allowed")
        top = _held_path(_hold(held, root, _NOFOLLOW))
        inside = os.path.join(top, "")
        if not place.startswith(inside):  # letter for letter: "job" and "JOB", or "job" and "job ", can be two folders
            return Refused("outside the job folder")
        names = place[len(inside):].split(os.sep)
        if not all(map(_is_plain, itertools.accumulate(names[:-1], os.path.join, initial=top))):
            return Refused("not a plain path")
        if info.st_nlink != 1:  # a hard link is a second name of a file that may live outside
            return Refused("not a plain path")
        if info.st_size == 0:
            return Refused("empty")
        # a mapped file cannot be emptied, and only an empty one can be turned into a link in place
        held.callback(_close, mmap.mmap(fd, 1, access=mmap.ACCESS_READ).close)
        if not stat.S_ISREG(os.lstat(path).st_mode):  # turned into one before it was mapped
            return Refused("not a plain path")
    except FileNotFoundError:
        return Refused("missing")
    except Exception:
        return Refused("io")
    try:
        opened = opener(path)
    except Exception:
        return Refused("not opened")
    return Refused("not opened") if opened is False else None
