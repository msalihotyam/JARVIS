"""E7OLDAPP1: move the desktop link of the old packaged app into an archive folder; not wired yet.

The old release manager (``JarvisRelease.psm1``) writes one link, ``JARVIS.lnk``, and its target is
always ``<old app>\\current\\JARVIS.exe``. Only a link with exactly that target is moved. A link with
another target, or one that cannot be read without doubt, stays where it is.

The move is one rename: nothing is deleted, nothing in the archive is replaced, and no file of the
old app is opened or changed. Without ``apply`` nothing changes at all.

The link is read as bytes ([MS-SHLLINK]), because asking Windows would mean COM or a new process. A
link names its target twice, as a list of shell items (which Windows opens) and as a path; both must
agree. No path has a default. ``retire`` never raises on bad input: it returns ``Refused`` with a
fixed reason and no path.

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
_TARGET_IN_VARIABLES = 0x200  # the target is a text such as %X%\a.exe
_LOCAL_PATH_ONLY = 1
_LONG_NAME = 0xBEEF0004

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
        if os.path.normcase(_target(_read(link))) != os.path.normcase(app / "current" / "JARVIS.exe"):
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
    except OSError:
        raise _No("unreadable_link") from None
    if len(raw) > _CAP:
        raise _No("unreadable_link")
    return raw


def _target(raw: bytes) -> str:
    """The path that the link opens, if both of its records name the same one."""
    try:
        size, kind, flags = struct.unpack_from("<I16sI", raw)
        if size != 76 or kind != _LINK_CLASS:
            raise ValueError("not a link")
        if flags & _IDS_AND_INFO != _IDS_AND_INFO or flags & _TARGET_IN_VARIABLES:
            raise ValueError("no plain target")
        (length,) = struct.unpack_from("<H", raw, size)
        info = size + 2 + length
        where, _volume, base, _network, suffix = struct.unpack_from("<5I", raw, info + 8)
        if where != _LOCAL_PATH_ONLY:
            raise ValueError("not a local target")
        target = _ascii(raw, info + base) + _ascii(raw, info + suffix)
        if not _agree(raw[size + 2:info], target):
            raise ValueError("two targets")
        return target
    except (ValueError, struct.error):
        raise _No("unreadable_link") from None


def _ascii(raw: bytes, start: int) -> str:
    return raw[start:raw.index(b"\0", start)].decode("ascii")


def _agree(ids: bytes, target: str) -> bool:
    """Whether the shell items lead to ``target``, from "This PC" or from the user's own folder."""
    items: list[bytes] = []
    at = 0
    while size := struct.unpack_from("<H", ids, at)[0]:
        items.append(ids[at:at + size])
        at += size
    parts = os.path.normcase(target).split("\\")
    root = items[0][4:20] if items else b""
    if root == _THIS_PC and len(items) > 1:
        drive = items[1][3:5].decode("ascii")
        return [os.path.normcase(drive), *map(_name, items[2:])] == parts
    if root == _USER_FOLDER:  # it stands for C:\Users\<name>
        return parts[1:2] == ["users"] and [*map(_name, items[1:])] == parts[3:]
    return False


def _name(item: bytes) -> str:
    """The long name in one file or folder item; the last two bytes say where its block starts."""
    (block,) = struct.unpack_from("<H", item, len(item) - 2)
    kind, start = struct.unpack_from("<I8xH", item, block + 4)
    if kind != _LONG_NAME:
        raise ValueError("no long name")
    text = item[block + start:].decode("utf-16-le", "replace")
    return os.path.normcase(text.partition("\0")[0])


def _move(link: Path, archive: Path) -> Path:
    try:
        with contextlib.suppress(FileExistsError):
            archive.mkdir()
        for number in range(1, _MAX_ARCHIVED + 1):
            goal = archive / (_LINK_NAME if number == 1 else f"JARVIS ({number}).lnk")
            with contextlib.suppress(FileExistsError):
                os.rename(link, goal)  # on Windows this never replaces an existing file
                return goal
    except OSError:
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
