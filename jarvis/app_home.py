"""E7HOME1: the home (data) folder of a code folder, named by a marker file inside a stored copy.

A stored copy of JARVIS runs its own code but keeps its data in the main checkout: <copy>/app_home.json,
exactly {"schema": 1, "home": <real path of the main checkout>}, says where that is. No marker = the code
folder itself, as before copies existed. Any doubt about a marker is a Refused, never the copy: data
written into a copy would be lost with it. No environment variable is read, so another program cannot
redirect the data folder. A reason never holds a path.
Stdlib only, no network, no process; no public function raises (a typed Refused instead).
Accepted limits of write(): a foreign program that ignores the lock can swap the marker just before it is taken
back, or the copy folder for a junction; a drive without hard links (FAT, exFAT) gets no marker: a Refused.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

SCHEMA = 1
MARKER = "app_home.json"
KEYS = frozenset(("schema", "home"))
CAP = 4096  # bytes of a marker read at most
BOM = b"\xef\xbb\xbf"
_LOCAL = re.compile(r"[A-Za-z]:\\")  # a drive path; never relative, UNC, device or rooted without a drive
_LOCAL_DRIVES = (2, 3, 6)  # GetDriveTypeW: removable, fixed, RAM disk; not 4, a drive mapped to a share
# One colon only (a second one names a stream, or another drive), and no character Windows gives no file.
_PLAIN = re.compile(r'[A-Za-z]:[\\/][^:<>"|?*\x00-\x1f]*')
_OWN_DRIVES = (2, 3)  # GetDriveTypeW: removable, fixed
_NO_FILE = 2  # ERROR_FILE_NOT_FOUND: the folder is there, the name is not; 3 = the folder is not there
_BUSY = 32  # ERROR_SHARING_VIOLATION
_NAME_SURROGATE = 0x20000000  # reparse tag bit: the entry stands for another path (symlink, junction)
_FIRST: dict[str, "Home | Refused"] = {}  # code folder -> the first answer of settled() in this process


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Home:
    path: Path
    marked: bool  # True: a marker named it, the code folder is a copy


@dataclass(frozen=True)
class Ok:
    path: str


class _Refuse(Exception):
    pass


def find(code_root):
    """The home folder of code_root -> Home | Refused. No marker: code_root itself, unchanged."""
    try:
        code = _code(code_root)
        home = _marked_home(code)
        return Home(Path(code_root), False) if home is None else Home(Path(home), True)
    except _Refuse as exc:
        return Refused(str(exc))
    except Exception as exc:
        return Refused(f"unexpected: {type(exc).__name__}")


def settled(code_root):
    """find(), but this process keeps the first answer: a refusal stays one when the marker goes or is
    mended, and a marker that names another home later is Refused."""
    found = find(code_root)
    first = _FIRST.setdefault(str(code_root), found)
    if type(first) is not Home:
        return first
    if type(found) is not Home:
        return found
    return found if (str(first.path), first.marked) == (str(found.path), found.marked) else Refused("home changed")


def no_bytecode(code_root):
    """In a stored copy: the children started from now on write no bytecode there (app_release.ENV, for a start
    that did not come from it)."""
    home = settled(code_root)
    if type(home) is Home and home.marked:
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def state_in_copy(root):
    """Whether root, or its talk/state or data, lies in a marked copy once every link is followed; any doubt: True.
    Folders that are not made yet count by where they would be made."""
    try:
        for folder in (os.path.realpath(os.path.join(root, *more)) for more in ((), ("talk", "state"), ("data",))):
            for part in (folder, *Path(folder).parents):
                try:
                    os.lstat(os.path.join(part, MARKER))
                except FileNotFoundError:
                    continue
                return True
        return False
    except Exception:
        return True


def write(code_root, *, home):
    """Mark code_root as a copy whose data lives in home -> Ok(marker path) | Refused.

    Writes only what find() accepts. The same home again is Ok; a broken marker or one that names
    another home is never replaced. One writer at a time per copy: a second one is refused, so it cannot
    get Ok for a marker that the first may still take back."""
    try:
        code = _code(code_root)
        if type(home) not in (str, type(Path())):
            raise _Refuse("home type")
        data = json.dumps({"schema": SCHEMA, "home": str(home)}).encode("utf-8")
        wanted = _parse(data, code)
        path = os.path.join(code, MARKER)
        with _only_writer(path):
            there = _marked_home(code)
            if there is None:
                made = _create(path, data)
                try:
                    # home may have been marked meanwhile: two writers, each naming the other
                    if _marked_home(code) != wanted:
                        raise _Refuse("marker changed meanwhile")
                except Exception as exc:
                    try:
                        _take_back(path, made)
                    except OSError as left:  # e.g. a reader holds it open; why we refuse stays the first reason
                        first = str(exc) if isinstance(exc, _Refuse) else f"unexpected: {type(exc).__name__}"
                        raise _Refuse(f"{first}; marker not removed: {type(left).__name__}") from None
                    raise
            elif there != wanted:
                raise _Refuse("marker names another home")
        return Ok(path)
    except _Refuse as exc:
        return Refused(str(exc))
    except Exception as exc:
        return Refused(f"unexpected: {type(exc).__name__}")


def _code(value):
    """The real path of an existing code folder."""
    if type(value) not in (str, type(Path())):
        raise _Refuse("code root type")
    if not os.path.isabs(value):
        raise _Refuse("code root not absolute")
    try:
        real = os.path.realpath(value, strict=True)
    except (OSError, ValueError):  # ValueError: a NUL in it
        raise _Refuse("code root missing") from None
    if not os.path.isdir(real):
        raise _Refuse("code root not a folder")
    return real


def _marker_stat(folder):
    """lstat of folder's marker, None only when folder is there without one; any other failure refuses."""
    try:
        return os.lstat(os.path.join(folder, MARKER))
    except FileNotFoundError as exc:
        # One answer about both: a later look at the folder misses one that was renamed away and back.
        if exc.winerror != _NO_FILE:
            raise _Refuse("folder gone") from None
        return None
    except OSError:
        raise _Refuse("marker unreadable") from None


def _marked_home(code):
    """The home that code's marker names; None when code has no marker."""
    info = _marker_stat(code)
    if info is None:
        return None
    if not stat.S_ISREG(info.st_mode):  # a folder, a junction or a symlink
        raise _Refuse("marker not a file")
    try:
        with open(os.path.join(code, MARKER), "rb") as src:
            if not os.path.samestat(os.fstat(src.fileno()), info):  # swapped after the lstat
                raise _Refuse("marker changed")
            raw = src.read(CAP + 1)
    except OSError:
        raise _Refuse("marker unreadable") from None
    return _parse(raw, code)


def _pairs(pairs):
    body = dict(pairs)
    if len(body) != len(pairs):
        raise _Refuse("marker duplicate key")
    return body


def _parse(raw, code):
    """The checked home in the raw bytes of code's marker."""
    if len(raw) > CAP:
        raise _Refuse("marker too large")
    if raw.startswith(BOM):
        raise _Refuse("marker bom")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):  # not utf-8 or not json
        raise _Refuse("marker bad json") from None
    if type(body) is not dict or set(body) != KEYS:
        raise _Refuse("marker keys")
    if type(body["schema"]) is not int or body["schema"] != SCHEMA:
        raise _Refuse("marker schema")
    return _home(body["home"], code)


def _drive_type(root):
    """Windows' own record of the drive; it does not ask the share behind a mapped drive."""
    return int(ctypes.WinDLL("kernel32").GetDriveTypeW(ctypes.c_wchar_p(root)))


def plain_local(text):
    """Whether text is surely a full path on a drive of this computer; asked before any file access, and
    itself none. It says what a good path is, not what a bad one is: X:\\folder\\... with either slash, and
    no part that Windows would change or drop (one with a dot or a blank at its end, so no ".." either).
    Everything else is False: a share, a device prefix, a stream, a relative path, a mapped drive.
    A link in the path is not looked at. A system without drive letters has no such path: False."""
    if os.name != "nt" or type(text) is not str or not _PLAIN.fullmatch(text):
        return False
    if any(part.endswith((".", " ")) for part in re.split(r"[\\/]", text)):
        return False
    return _drive_type(text[:2] + "\\") in _OWN_DRIVES


def _through_link(text):
    """Whether a part of text is a link; asked from the drive down, so no link is ever followed."""
    path = Path(text)
    return any(os.lstat(part).st_reparse_tag & _NAME_SURROGATE for part in (*reversed(path.parents), path))


def _inside(folder, code):
    """Whether folder is code or lies below it: by folder identity, one folder has many spellings."""
    copy = os.stat(code)
    return any(os.path.samestat(os.stat(part), copy) for part in (folder, *Path(folder).parents))


def _home(text, code):
    """text when it is the real path of an existing local folder outside code that is no copy itself."""
    if type(text) is not str:
        raise _Refuse("home type")
    if not _LOCAL.match(text):  # before any file access: asking about a UNC path is network traffic
        raise _Refuse("home not a local absolute path")
    if not _LOCAL.match(code.removeprefix("\\\\?\\")):  # a share may hide which local folder it is
        raise _Refuse("code root not local")
    if _drive_type(text[:3]) not in _LOCAL_DRIVES:
        raise _Refuse("home not on a local drive")
    try:
        if _through_link(text):  # before realpath, which would follow a link to a share
            raise _Refuse("home not canonical")
        real = os.path.realpath(text, strict=True)
    except (OSError, ValueError):
        raise _Refuse("home missing") from None
    if real != text:  # "..", a substituted drive, 8.3, other case, trailing dot or separator, a stream
        raise _Refuse("home not canonical")
    if not os.path.isdir(text):
        raise _Refuse("home not a folder")
    if _inside(text, code):
        raise _Refuse("home inside the copy")
    if _marker_stat(text) is not None:
        raise _Refuse("home is a copy itself")
    return text


@contextlib.contextmanager
def _only_writer(path):
    """Hold path's lock file, opened unshared; Windows removes it with the handle, also when we die.

    The open handle also keeps the copy folder from being renamed during the write. A link at that name
    is refused; it is opened itself, so what goes with the handle is the link and never its target."""
    import _winapi
    open_always, delete_on_close, no_follow = 4, 0x04000000, 0x00200000
    try:
        handle = _winapi.CreateFile(path + ".lock", _winapi.GENERIC_WRITE, 0, 0, open_always,
                                    delete_on_close | no_follow, 0)
    except OSError as exc:
        raise _Refuse("another writer" if exc.winerror == _BUSY else f"write: {type(exc).__name__}") from None
    try:
        if os.lstat(path + ".lock").st_reparse_tag & _NAME_SURROGATE:  # ours: nobody can swap it while it is open
            raise _Refuse("lock is a link")
        yield
    finally:
        _winapi.CloseHandle(handle)


def _take_back(path, made):
    """Remove the marker only while it is the file this call made."""
    try:
        if os.path.samestat(os.lstat(path), made):
            os.remove(path)
    except FileNotFoundError:
        pass


def _create(path, data):
    """Write path whole or not at all -> the stat of the new file; an existing file is never replaced
    (link refuses it). Windows removes the tmp name with its handle, also when we die: one that stayed
    in the copy would be a file that app_store.check_copy refuses for good."""
    folder, name = os.path.split(path)
    try:
        with tempfile.NamedTemporaryFile("wb", dir=folder, prefix=f"{name}.", suffix=".tmp") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.link(out.name, path)
            return os.fstat(out.fileno())
    except OSError as exc:
        raise _Refuse(f"write: {type(exc).__name__}") from None
