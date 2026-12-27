# pyright: strict
"""E7STORE1: complete code copies of single commits, checked by a hash list; not wired yet.

One copy is ``<base>/<commit>/`` with the code in ``app`` and the list ``manifest.json`` beside
it, so the list never mixes with the code. A copy comes from the commit (``stage_git``), never
from the working files. It is built under a ``.half-`` name and renamed last: a listed copy was
finished. The list finds damage and leftovers; it is not signed, so it is no proof against
someone who can write to ``base``.

``prune`` deletes only what ``make_copy`` made. A copy that holds any other file (say, data that
a program wrote there) stays and is reported. It renames to ``.old-`` first, which Windows refuses
while a file in the copy is open, and the next ``prune`` finishes a deletion that was cut off. After
the rename it unlinks one by one the files that belong to the copy, and removes only empty folders,
the lists last: a file that somebody adds meanwhile stays, and so does its folder, which is reported.
Each folder is held open while files in it go, so that nobody can put a link to other files in its place.
It also removes the ``.half-`` folder of a ``make_copy`` that was cut off. While that call is alive
it holds a lock file beside the folder open, and ``prune`` leaves such a folder alone. Windows
removes the lock file together with the handle, also when the process is killed. Such a folder says
in ``names.json``, later in ``manifest.json``, which files belong to it: with any other file in it, or
with files and no readable list, it stays whole and is reported.

``base`` has no default. No public function raises on bad input: it returns ``StoreRefused`` with
a fixed reason and no path or file name.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator
from collections.abc import Set as AbstractSet
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from jarvis.app_version import _pairs, copy_list  # pyright: ignore[reportPrivateUsage]
from jarvis.open_output import _NOFOLLOW, _held_path, _hold  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
from jarvis.stage_git import _OID, StageGitError, _linked, export_commit, run  # pyright: ignore[reportPrivateUsage]

__all__ = ["KEEP", "AppCopy", "Pruned", "StoreRefused", "check_copy", "list_copies", "make_copy", "prune"]

#: As many versions as the old packaged app kept.
KEEP = 3
_SCHEMA = 1  # as copy_list reads it
_APP = "app"
_LIST = "manifest.json"
#: The names of the files to come, only in an unfinished folder that has no ``_LIST`` yet.
_NAMES = "names.json"
_MAX_LIST = 16 * 1024 * 1024
_OLD = re.compile(r"\.old-([0-9a-f]{40}|[0-9a-f]{64})-[0-9a-f]{8}")
_HALF = re.compile(r"\.half-([0-9a-f]{40}|[0-9a-f]{64})-[0-9a-f]{8}")
#: ERROR_SHARING_VIOLATION: somebody holds the file open.
_BUSY = 32
#: Folders at the root of the repository that hold operator data or build output.
_PRIVATE_ROOTS = frozenset({"data", "data-gws-gmail", "talk", "build"})
_FAILURES = (StageGitError, ValueError, OSError, RecursionError)


@dataclass(frozen=True, slots=True)
class AppCopy:
    commit: str
    #: The code folder inside the copy.
    folder: Path
    #: Grows with every copy made in this base; no clock is involved.
    order: int


@dataclass(frozen=True, slots=True)
class Pruned:
    #: Commits that no longer have a copy here. The rest of an older copy may go while a new one stays.
    removed: tuple[str, ...]
    #: Commits whose copy, or a leftover of it, should go but stayed: a file in it is open, or it
    #: holds files that are not ours.
    stuck: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StoreRefused:
    reason: str


class _No(Exception):
    """Internal: carries the fixed reason to the public function."""


class _Busy(_No):
    """Another call is at work in this unfinished folder."""


@dataclass(frozen=True, slots=True)
class _Record:
    order: int
    files: dict[str, str]


def make_copy(repo: str | Path, commit: str, base: str | Path) -> AppCopy | StoreRefused:
    """Copy ``commit`` of ``repo`` into ``base``. An existing copy is never touched ("exists")."""
    try:
        root, commit = _root(base), _id(commit)
        if os.path.lexists(root / commit):
            raise _No("exists")
        names = _committed(repo, commit)
        planned = _fits(json.dumps(sorted(names)))
        # Longer than the final name, so a path that is too long fails here, not after the rename.
        half = root / f".half-{commit}-{secrets.token_hex(4)}"
        with _at_work(half):  # before the folder is there, so prune never sees it without its lock
            half.mkdir()
            try:
                with open(half / _NAMES, "x", encoding="utf-8", newline="\n") as out:
                    out.write(planned)
                export_commit(repo, commit, half / _APP)
                files = {name: _sha256(half / _APP / name) for name in _files(half / _APP)}
                if files.keys() != names:
                    raise _No("incomplete")
                order = 1 + max((copy.order for copy in _copies(root)), default=0)
                body = {"schema": _SCHEMA, "commit": commit, "order": order, "files": files}
                _fits(json.dumps(body))
                with open(half / _LIST, "x", encoding="utf-8", newline="\n") as out:
                    json.dump(body, out)
                os.unlink(half / _NAMES)
                os.rename(half, root / commit)  # on Windows this never replaces an existing target
            finally:
                with suppress(_No, *_FAILURES):  # only this call's own unfinished folder, gone after the rename
                    _clear(half, names, {_LIST, _NAMES})
        return AppCopy(commit, root / commit / _APP, order)
    except _No as no:
        return StoreRefused(str(no))
    except _FAILURES:
        return StoreRefused("copy_failed")


def list_copies(base: str | Path) -> tuple[AppCopy, ...] | StoreRefused:
    """The finished copies, newest first. The files are not read: see ``check_copy``."""
    try:
        return _copies(_root(base))
    except _No as no:
        return StoreRefused(str(no))
    except _FAILURES:
        return StoreRefused("unreadable")


def check_copy(base: str | Path, commit: str, *, extra: tuple[str, ...] = ()) -> AppCopy | StoreRefused:
    """Read every file of the copy again and compare it with the list.

    ``extra`` names files at the root of the code folder that may be there without being listed.
    Anything else that is not listed is refused, Python's own ``__pycache__`` included, because
    Python would run it: start a copy with bytecode writing off.
    """
    try:
        folder, allowed = _root(base) / _id(commit), _extra(extra)
        record = _record(folder, commit)
        found = _files(folder / _APP)
        if record.files.keys() - found:
            raise _No("missing_file")
        if found - record.files.keys() - allowed or set(os.listdir(folder)) != {_APP, _LIST}:
            raise _No("extra_file")
        if any(_sha256(folder / _APP / name) != sha for name, sha in record.files.items()):
            raise _No("changed_file")
        return AppCopy(commit, folder / _APP, record.order)
    except _No as no:
        return StoreRefused(str(no))
    except _FAILURES:
        return StoreRefused("unreadable")


def prune(base: str | Path, *, active: str, previous: str | None,
          extra: tuple[str, ...] = ()) -> Pruned | StoreRefused:
    """Delete the oldest copies until ``KEEP`` are left, never ``active`` or ``previous``.

    ``active`` must be a listed copy; otherwise the state and this base do not belong together
    and nothing is deleted. ``extra`` is as in ``check_copy``. What a cut-off ``make_copy`` left
    goes too; it was never a copy, so it is not in ``removed``.
    """
    try:
        root, allowed = _root(base), _extra(extra)
        used = {_id(active)} if previous is None else {_id(active), _id(previous)}
        copies = _copies(root)
        if active not in {copy.commit for copy in copies}:
            raise _No("active_unknown")
        names = sorted(os.listdir(root))
        halves = [(half, match[1]) for half in names if (match := _HALF.fullmatch(half))]
        going = [(old, match[1]) for old in names if (match := _OLD.fullmatch(old))]
        spare = [copy.commit for copy in reversed(copies) if copy.commit not in used]
        going += [(commit, commit) for commit in spare[:max(0, len(copies) - KEEP)]]
    except _No as no:
        return StoreRefused(str(no))
    except _FAILURES:
        return StoreRefused("unreadable")
    removed: list[str] = []
    stuck: list[str] = []
    for name, commit in going:
        try:
            _delete(root, name, commit, allowed)
            if _gone(root / commit):  # else only a leftover of it went: the copy itself is still here
                removed.append(commit)
        except (_No, *_FAILURES):
            stuck.append(commit)
    for name, commit in halves:
        try:
            with _at_work(root / name):
                if not _gone(root / name):  # else its maker ended after the listing above
                    _drop_half(root, name, commit)
        except _Busy:
            continue  # being made right now: not ours to touch, and nothing is wrong with it
        except (_No, *_FAILURES):
            stuck.append(commit)
    return Pruned(tuple(dict.fromkeys(removed)), tuple(dict.fromkeys(stuck)))  # two leftovers of one commit: once


def _gone(path: Path) -> bool:
    """True only when nothing has this name; a look that fails says nothing about it and raises."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


@contextmanager
def _at_work(half: Path) -> Iterator[None]:
    """Hold the lock file of this unfinished folder, opened unshared; ``_Busy`` when another call does."""
    import _winapi
    open_always, delete_on_close, no_follow = 4, 0x04000000, 0x00200000
    try:
        handle = _winapi.CreateFile(f"{half}.lock", _winapi.GENERIC_WRITE, 0, 0, open_always,
                                    delete_on_close | no_follow, 0)
    except OSError as exc:
        if exc.winerror == _BUSY:
            raise _Busy("busy") from None
        raise
    try:
        yield
    finally:
        _winapi.CloseHandle(handle)


def _drop_half(root: Path, name: str, commit: str) -> None:
    """Delete what a cut-off ``make_copy`` left, unless it holds what ``make_copy`` never writes there."""
    folder = root / name
    _plain(folder)
    inside = set(os.listdir(folder))
    lists = inside - {_APP}
    if lists - {_LIST, _NAMES} or not all(stat.S_ISREG(os.lstat(folder / one).st_mode) for one in lists):
        raise _No("extra_file")
    files = _files(folder / _APP) if _APP in inside else set[str]()
    if any(_private(file) for file in files):
        raise _No("extra_file")
    if files and files - (_names(folder) if _NAMES in inside else _record(folder, commit).files.keys()):
        raise _No("extra_file")  # put there by hand
    # Renamed first, which Windows refuses while a file in it is open: it then stays whole.
    gone = root / f".half-{commit}-{secrets.token_hex(4)}"
    os.rename(folder, gone)
    _clear(gone, files, lists)


def _names(folder: Path) -> set[str]:
    """The files that ``make_copy`` was going to write into this unfinished folder."""
    names = _load(folder / _NAMES)
    if type(names) is not list or not all(type(name) is str for name in cast("list[object]", names)):
        raise _No("bad_list")
    return set(cast("list[str]", names))


def _clear(folder: Path, files: AbstractSet[str], lists: AbstractSet[str]) -> None:
    """Delete the app folder, and the lists only once it is gone: the next prune still needs them."""
    with ExitStack() as held:
        _seize(held, folder)
        if not _gone(folder / _APP):
            _remove(folder / _APP, files)
        if not _gone(folder / _APP):  # put there again meanwhile
            raise _No("extra_file")
        _empty(folder, lists)
    os.rmdir(folder)


def _remove(folder: Path, files: AbstractSet[str]) -> None:
    """Delete these files below ``folder``, then the folders; rmdir refuses when anything else is in one."""
    with ExitStack() as held:
        _seize(held, folder)
        _empty(folder, files)
    os.rmdir(folder)


def _seize(held: ExitStack, folder: Path) -> None:
    """Hold ``folder``, a real one that is where its path says. Until ``held`` closes, Windows lets
    nobody rename or replace it or a folder above it."""
    fd = _hold(held, str(folder), _NOFOLLOW)
    info = os.fstat(fd)
    where = os.path.normcase(_held_path(fd)) == os.path.normcase(f"\\\\?\\{folder}")
    if not where or _linked(info) or not stat.S_ISDIR(info.st_mode):
        raise _No("linked")


def _empty(top: Path, files: AbstractSet[str]) -> None:
    """Delete these files below ``top``, which the caller holds, and the folders below it."""
    with ExitStack() as every:  # closes what is still held after an error
        # The way down, all of it held: a loop, because a commit may nest deeper than calls can.
        way = [(top, "", every.enter_context(ExitStack()), _unlink(top, "", files))]
        while way:
            place, prefix, held, folders = way[-1]
            if folders:
                name = folders.pop()
                held = every.enter_context(ExitStack())
                _seize(held, place / name)
                prefix = f"{prefix}{name}/"
                way.append((place / name, prefix, held, _unlink(place / name, prefix, files)))
                continue
            way.pop()
            held.close()  # rmdir needs that; the folder above is still held
            if way:
                with suppress(OSError):  # not empty: it stays, the rest goes, and the caller's rmdir fails
                    os.rmdir(place)


def _unlink(place: Path, prefix: str, files: AbstractSet[str]) -> list[str]:
    """Delete these files right in ``place``, which the caller holds; return the folders in it."""
    folders: list[str] = []
    for name in os.listdir(place):
        info = os.lstat(place / name)
        if stat.S_ISDIR(info.st_mode):
            folders.append(name)
        elif prefix + name in files and not _linked(info) and info.st_nlink == 1:
            os.unlink(place / name)
    return folders


def _delete(root: Path, name: str, commit: str, allowed: frozenset[str]) -> None:
    """Delete one copy, or the rest of one, if everything in it is ours. The list goes last."""
    folder = root / name
    if name != commit:
        _plain(folder)
        if not os.listdir(folder):  # cut off between the last two steps below
            return os.rmdir(folder)
    record = _record(folder, commit)
    inside = set(os.listdir(folder))
    found = _files(folder / _APP) if _APP in inside else set[str]()
    ours = record.files.keys() | allowed
    if inside - {_APP, _LIST} or any(file not in ours and not _bytecode(file) for file in found):
        raise _No("extra_file")
    if name == commit:
        folder = root / f".old-{commit}-{secrets.token_hex(4)}"
        os.rename(root / name, folder)
    _clear(folder, found, {_LIST})


def _root(base: object) -> Path:
    """An existing local folder, given by its real path: no link, junction, UNC or ``..`` in it."""
    if type(base) is not str and not isinstance(base, Path):
        raise _No("bad_base")
    root = Path(base)
    if not re.fullmatch(r"[A-Za-z]:\\[^:\0]+", str(root)):
        raise _No("bad_base")
    if os.path.normcase(os.path.realpath(root)) != os.path.normcase(root):
        raise _No("bad_base")
    if not root.is_dir():
        raise _No("base_missing")
    return root


def _id(commit: object) -> str:
    if type(commit) is not str or not _OID.fullmatch(commit):
        raise _No("bad_commit")
    return commit


def _extra(extra: object) -> frozenset[str]:
    if type(extra) is not tuple:
        raise _No("bad_extra")
    names = cast("tuple[object, ...]", extra)
    if not all(type(name) is str and re.fullmatch(r"[A-Za-z0-9._-]+", name) for name in names):
        raise _No("bad_extra")
    return frozenset(cast("tuple[str, ...]", names))


def _committed(repo: object, commit: str) -> set[str]:
    """Every path in the commit; refused before anything is written if one of them is private."""
    if type(repo) is not str and not isinstance(repo, Path):
        raise _No("bad_repo")
    peeled = run(repo, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
    if peeled.decode("ascii").strip() != commit:  # the id of a tag
        raise _No("bad_commit")
    listing = run(repo, "ls-tree", "-r", "-z", "--name-only", "--end-of-options", commit)
    names = set(listing.decode("utf-8").split("\0")) - {""}
    if any(_private(name) for name in names):
        raise _No("private_path")
    return names


def _private(name: str) -> bool:
    parts = name.casefold().split("/")
    return parts[0] in _PRIVATE_ROOTS or any(part.startswith(".env") for part in parts)


def _bytecode(name: str) -> bool:
    return name.endswith(".pyc") and name.split("/")[-2:-1] == ["__pycache__"]


def _copies(root: Path) -> tuple[AppCopy, ...]:
    copies: list[AppCopy] = []
    for name in os.listdir(root):
        if not _OID.fullmatch(name):
            continue
        try:
            record = _record(root / name, name)
            _plain(root / name / _APP)
        except (_No, OSError):
            continue  # not a finished copy of ours: never listed, so never deleted either
        copies.append(AppCopy(name, root / name / _APP, record.order))
    return tuple(sorted(copies, key=lambda copy: (copy.order, copy.commit), reverse=True))


def _plain(folder: Path) -> None:
    info = os.lstat(folder)
    if _linked(info) or not stat.S_ISDIR(info.st_mode):
        raise _No("linked")


def _files(top: Path) -> set[str]:
    """Every file below ``top`` as ``a/b.py``; a link or junction anywhere is refused."""
    _plain(top)
    found: set[str] = set()
    pending = [""]
    while pending:
        prefix = pending.pop()
        with os.scandir(top / prefix) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if _linked(info):
                    raise _No("linked")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(f"{prefix}{entry.name}/")
                else:
                    found.add(prefix + entry.name)
    return found


def _sha256(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _record(folder: Path, commit: str) -> _Record:
    """The list of the copy in ``folder``, if it is a valid one of ours for ``commit``."""
    try:
        _plain(folder)
    except FileNotFoundError:
        raise _No("no_copy") from None
    found = copy_list(_load(folder / _LIST), commit)
    if found is None:
        raise _No("bad_list")
    return _Record(*found)


def _fits(text: str) -> str:
    """The JSON ``text`` (ASCII only), if ``_load`` would read a list of this length again."""
    if len(text) > _MAX_LIST:
        raise _No("list_too_long")
    return text


def _load(path: Path) -> object:
    """The JSON in one of our two lists, read from the very file that was looked at."""
    try:
        info = os.lstat(path)
        if _linked(info):
            raise _No("linked")
        with open(path, "rb") as handle:
            if not os.path.samestat(os.fstat(handle.fileno()), info):  # another file, or a link, put in its place
                raise _No("bad_list")
            raw = handle.read(_MAX_LIST + 1)
    except FileNotFoundError:
        raise _No("bad_list") from None
    if len(raw) > _MAX_LIST:
        raise _No("bad_list")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise _No("bad_list") from None
