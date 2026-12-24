"""E7OLDAPP1: move the desktop link of the old packaged app into an archive folder; not wired yet.

The old release manager (``JarvisRelease.psm1``) writes one link, ``JARVIS.lnk``, and its target is
always ``<old app>\\current\\JARVIS.exe``. Only a link with exactly that target is moved. A link with
another target, or one that cannot be read without doubt, stays where it is.

The move is one rename: nothing is deleted, nothing in the archive is replaced, and no file of the
old app is read or changed. Without ``apply`` nothing changes at all.

The link is read as bytes ([MS-SHLLINK]), because asking Windows would mean COM or a new process. A
link names its target twice, as a list of shell items (which Windows opens) and as a path; both must
agree. Each byte that decides the target must have the value that Windows writes, or the link stays: a
link that says one thing here and another to Windows is not moved. A path that differs from the old
app's in letter case only can still be another file; there Windows is asked. No path has a default.
``retire`` never raises on bad input: it returns ``Refused`` with a fixed reason and no path.

    python scripts/retire_old_link.py --desktop DIR --old-app DIR --archive DIR [--apply]
"""
from __future__ import annotations

import argparse
import contextlib
import os
import re
import stat
import struct
from dataclasses import dataclass
from itertools import repeat
from pathlib import Path

__all__ = ["Refused", "Retired", "main", "retire"]

_LINK_NAME = "JARVIS.lnk"
_CAP = 64 * 1024  # bytes read at most; a real link of this kind has about 2,500
_MAX_ARCHIVED = 99
_PLACE = re.compile(r"[A-Za-z]:\\[^:\x00-\x1f]+")

_LINK_CLASS = bytes.fromhex("0114020000000000c000000000000046")
_THIS_PC = bytes.fromhex("e04fd020ea3a6910a2d808002b30309d")
_USER_FOLDER = bytes.fromhex("471a0359723fa74489c55595fe6b30ee")
_IDS_AND_INFO = 0x1 | 0x2
_ODD_TARGET = 0x200 | 0x1000  # the target is a text such as %X%\a.exe, or an id of Windows Installer
_LOCAL_PATH_ONLY = 1
_LONG_NAME = 0xBEEF0004
_FOLDER, _FILE = b"1\0", b"2\0"
#: Two class ids in the item that is first below the user's folder.
_IN_USER_FOLDER = bytes.fromhex("741a595e96dfd3488d671733bcee28bac5cdfadf9f6756418947c5c76bc0b67f")
#: Blocks at the end of a link that can put the items below another folder, and the user folder's own.
_SPECIAL_FOLDER = struct.pack("<I", 0xA0000005)
_KNOWN_FOLDER = struct.pack("<I", 0xA000000B)
_USER_SPECIAL = struct.pack("<I", 16) + _SPECIAL_FOLDER + b"\xff" * 4
_USER_KNOWN = struct.pack("<I", 28) + _KNOWN_FOLDER + bytes.fromhex("7c0fcef30149cc4a8648d5d44b04ef8f")

_TEXTS = {
    "no_link": "eski JARVIS linki masaüstünde yok",
    "other_target": "link eski uygulamayı açmıyor, yerinde kaldı",
    "unreadable_link": "link okunamadı, yerinde kaldı",
    "in_old_app": "klasör eski uygulamanın içinde, hiçbir şey değişmedi",
    "not_moved": "link taşınamadı, yerinde kaldı",
}


@dataclass(frozen=True, slots=True)
class Retired:
    #: False for a dry run: the link would be moved.
    moved: bool
    #: Where the link is now; None for a dry run.
    archived: Path | None


@dataclass(frozen=True, slots=True)
class Refused:
    reason: str


class _No(Exception):
    """Internal: carries the fixed reason to the public function."""


def retire(desktop: str | Path, old_app: str | Path, archive: str | Path, *,
           apply: bool = False) -> Retired | Refused:
    """Move the old link from ``desktop`` to ``archive``, which is made if only it is missing."""
    try:
        here, app, there = _place(desktop), _place(old_app), _place(archive)
        if here.is_relative_to(app) or there.is_relative_to(app):
            raise _No("in_old_app")
        if there == here:
            raise _No("bad_path")
        link = here / _LINK_NAME
        wanted = str(app / "current" / "JARVIS.exe")
        if not all(_same(path, wanted) for path in _targets(_read(link))):
            raise _No("other_target")
        if apply is not True:
            return Retired(False, None)
        return Retired(True, _move(link, there))
    except _No as no:
        return Refused(str(no))


def _place(folder: str | Path) -> Path:
    """A plain local path, given by its real name: no link, junction, UNC or ``..`` in it."""
    try:
        path = Path(folder)
        if not _PLACE.fullmatch(str(path)):
            raise _No("bad_path")
        if os.path.normcase(os.path.realpath(path)) != os.path.normcase(path):
            raise _No("bad_path")
        return path
    except (TypeError, ValueError, OSError):
        raise _No("bad_path") from None


def _read(link: Path) -> bytes:
    try:
        if not stat.S_ISREG(os.lstat(link).st_mode):
            raise _No("unreadable_link")
        with open(link, "rb") as src:
            raw = src.read(_CAP + 1)
    except FileNotFoundError:
        raise _No("no_link") from None
    except (OSError, ValueError):  # ValueError: a path too long for Windows
        raise _No("unreadable_link") from None
    if len(raw) > _CAP:
        raise _No("unreadable_link")
    return raw


def _same(path: str, wanted: str) -> bool:
    """Whether both name one file: a case-sensitive folder can hold ``Old`` and ``old``."""
    if os.path.normcase(path) != os.path.normcase(wanted):
        return False
    try:
        return path == wanted or os.path.samefile(path, wanted)
    except (OSError, ValueError):
        raise _No("unreadable_link") from None


def _targets(raw: bytes) -> tuple[str, str]:
    """The path in each of the link's two records, if they differ in letter case at most."""
    try:
        size, kind, flags = struct.unpack_from("<I16sI", raw)
        if size != 76 or kind != _LINK_CLASS:
            raise ValueError("not a link")
        if flags & _IDS_AND_INFO != _IDS_AND_INFO or flags & _ODD_TARGET:
            raise ValueError("no plain target")
        (length,) = struct.unpack_from("<H", raw, size)
        info = size + 2 + length
        where, _volume, base, _network, suffix = struct.unpack_from("<5I", raw, info + 8)
        if where != _LOCAL_PATH_ONLY:
            raise ValueError("not a local target")
        target = _ascii(raw, info + base) + _ascii(raw, info + suffix)
        return target, _item_path(raw[size + 2:info], raw[info:], target)
    except (ValueError, struct.error):
        raise _No("unreadable_link") from None


def _ascii(raw: bytes, start: int) -> str:
    return raw[start:raw.index(b"\0", start)].decode("ascii")


def _item_path(ids: bytes, rest: bytes, target: str) -> str:
    """``target`` as the shell items spell it, from "This PC" or from the user's own folder.

    ``rest`` is the link after the items: no block in it may put them below another folder.
    """
    items: list[bytes] = []
    at = 0
    while size := struct.unpack_from("<H", ids, at)[0]:
        items.append(ids[at:at + size])
        at += size
    parts = target.replace("/", "\\").split("\\")
    if len(items) < 3:
        raise ValueError("no file")
    root = items[0][2:20]
    if root == b"\x1f\x50" + _THIS_PC:
        if _SPECIAL_FOLDER in rest or _KNOWN_FOLDER in rest:
            raise ValueError("another folder")
        if len(items[1]) != 25 or items[1][2:7].lower() != f"/{parts[0]}\\\0".lower().encode("ascii"):
            raise ValueError("another drive")
        head, names = parts[:1], []
    elif root == b"\x1f\x49" + _USER_FOLDER:  # it stands for C:\Users\<name>
        end = struct.pack("<I", len(items[0]))
        for kind, own in ((_SPECIAL_FOLDER, _USER_SPECIAL + end), (_KNOWN_FOLDER, _USER_KNOWN + end)):
            if rest.count(kind) != rest.count(own):
                raise ValueError("another folder")
        if [*map(os.path.normcase, parts[1:2])] != ["users"]:
            raise ValueError("not below a user")
        head, names = parts[:3], [_first_name(items[1])]
    else:
        raise ValueError("another root")
    names += [*map(_name, items[2:-1], repeat(_FOLDER)), _name(items[-1], _FILE)]
    if [*map(os.path.normcase, names)] != [*map(os.path.normcase, parts[len(head):])]:
        raise ValueError("two targets")
    return "\\".join([*head, *names])


def _first_name(item: bytes) -> str:
    """The long name in the item below the user's folder: a folder item inside an item of another kind."""
    outer, sign, inner = struct.unpack_from("<H4sH", item, 4)
    end = 4 + outer
    if (item[2:4] != b"t\0" or sign != b"CFSF" or inner != outer - 6 or item[12:14] != _FOLDER
            or b"\0" not in item[24:end] or item[end:end + 34] != bytes(2) + _IN_USER_FOLDER):
        raise ValueError("not a folder of the user")
    return _long_name(item, end + 34)


def _name(item: bytes, kind: bytes) -> str:
    """The long name in one file or folder item; the last two bytes say where its block starts."""
    if item[2:4] != kind:
        raise ValueError("another kind of item")
    return _long_name(item, struct.unpack_from("<H", item, len(item) - 2)[0])


def _long_name(item: bytes, block: int) -> str:
    """The name in the block; Windows takes the short name instead when one of these fields is odd."""
    size, version, kind, start, zero, second = struct.unpack_from("<HHI8xHH16xH", item, block)
    if (kind != _LONG_NAME or version != 9 or block + size != len(item) or start != 46 or zero or second
            or item[-2:] != struct.pack("<H", block)):
        raise ValueError("no long name")
    name, end, _rest = item[block + start:-2].decode("utf-16-le", "replace").partition("\0")
    if not end:  # the last two bytes are the block's offset, no part of the name
        raise ValueError("no end of the name")
    return name


def _move(link: Path, archive: Path) -> Path:
    try:
        with contextlib.suppress(FileExistsError):
            archive.mkdir()
        for number in range(1, _MAX_ARCHIVED + 1):
            goal = archive / (_LINK_NAME if number == 1 else f"JARVIS ({number}).lnk")
            with contextlib.suppress(FileExistsError):
                os.rename(link, goal)  # on Windows this never replaces an existing file
                return goal
    except (OSError, ValueError):
        pass
    raise _No("not_moved")


def _say(line: str) -> None:
    try:
        print(line)
    except UnicodeEncodeError:  # a console that cannot encode "ı" / "ş" still gets the line
        print(line.encode("ascii", "replace").decode("ascii"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Eski JARVIS masaüstü linkini arşive taşır.")
    parser.add_argument("--desktop", required=True)
    parser.add_argument("--old-app", required=True)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--apply", action="store_true", help="olmadan yalnız ne yapacağını söyler")
    args = parser.parse_args(argv)
    result = retire(args.desktop, args.old_app, args.archive, apply=args.apply)
    if isinstance(result, Refused):
        _say(_TEXTS.get(result.reason, "klasör yolu uygun değil, hiçbir şey değişmedi"))
        return 0 if result.reason == "no_link" else 1
    _say("eski link arşive taşındı" if result.moved else "eski link taşınacak (deneme, değişiklik yok)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
