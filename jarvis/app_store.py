# pyright: strict
"""E7STORE1: complete code copies of single commits, checked by a hash list; not wired yet.

One copy is ``<base>/<commit>/`` with the code in ``app`` and the list ``manifest.json`` beside
it, so the list never mixes with the code. A copy comes from the commit (``stage_git``), never
from the working files. It is built under a ``.half-`` name and renamed last: a listed copy was
finished. The list finds damage and leftovers; it is not signed, so it is no proof against
someone who can write to ``base``.

Every file and the list are flushed to disk before that rename. Windows cannot flush the folder entry
itself, so after a power cut the newest copy may be missing or still have its ``.half-`` name. A copy
whose list is missing, short or damaged is no copy: ``make_copy`` moves it aside whole to a ``.bad-``
name, which nothing here deletes, and makes it again, so each commit can always become active.

``prune`` deletes only what ``make_copy`` made. A copy that holds any other file (say, data that
a program wrote there) stays and is reported. It renames to ``.old-`` first, which Windows refuses
while a file in the copy is open, and the next ``prune`` finishes a deletion that was cut off. After
the rename it unlinks one by one the files that belong to the copy, the lists last, and removes only
the folders that those files need (and Python's ``__pycache__`` with bytecode in it) once they are
empty. A file or an empty folder that somebody else adds stays, and so does its copy, which is reported.
Only in a ``.old-`` rest does an empty ``__pycache__`` go: the deletion itself leaves one when it is cut off.
It also removes the ``.half-`` folder of a ``make_copy`` that was cut off. While that call is alive
it holds a lock file beside the folder open, and ``prune`` leaves such a folder alone. Windows
removes the lock file together with the handle, also when the process is killed, but only when that
call created it: one that was there before (a user's file, or left by a power cut) is never deleted.
Such a folder says in ``names.json``, later in ``manifest.json``, which files belong to it: with
anything else in it, with files and no readable list, or with one of these two lists that
``make_copy`` cannot have written there, it stays whole and is reported.

The store survives a crash or a power cut at any line, a file or folder that the user puts there by
hand, a link or junction that stands there when a call looks, and
a second JARVIS. Accepted limit: another program with the same rights that swaps folders within the few
milliseconds of a call can lead a deletion or a rename elsewhere. Such a program can delete the
user's files by itself.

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
from bisect import bisect_left
from collections.abc import Iterator
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, cast

from jarvis.app_version import _inside, _pairs, copy_list  # pyright: ignore[reportPrivateUsage]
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
#: ERROR_CRC, ERROR_IO_DEVICE, ERROR_FILE_CORRUPT, ERROR_DISK_CORRUPT: the disk lost what the file held.
_LOST = frozenset({23, 1117, 1392, 1393})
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
    """Copy ``commit`` of ``repo`` into ``base``. A copy with a good list is never touched ("exists").

    Anything else with that name is moved aside whole to a ``.bad-`` name once the new copy is ready.
    """
    try:
        root, commit = _root(base), _id(commit)
        if _listed(root, commit):
            raise _No("exists")
        names = _committed(repo, commit)
        planned = _fits(json.dumps(sorted(names)))
        # Longer than the final name, so a path that is too long fails here, not after the rename.
        half = root / f".half-{commit}-{secrets.token_hex(4)}"
        with _at_work(half):  # before the folder is there, so prune never sees it without its lock
            half.mkdir()
            lists: set[str] = set()  # the ones this call wrote: a list that somebody else put there stays
            try:
                with open(half / _NAMES, "x", encoding="utf-8", newline="\n") as out:
                    lists.add(_NAMES)
                    out.write(planned)
                    _flush(out)
                export_commit(repo, commit, half / _APP)
                files = {name: _sha256(half / _APP / name) for name in _files(half / _APP)}
                if files.keys() != names:
                    raise _No("incomplete")
                for name in files:
                    with open(half / _APP / name, "r+b") as done:  # Windows flushes only a file open for writing
                        _flush(done)
                order = 1 + max((copy.order for copy in _copies(root)), default=0)
                body = {"schema": _SCHEMA, "commit": commit, "order": order, "files": files}
                _fits(json.dumps(body))
                with open(half / _LIST, "x", encoding="utf-8", newline="\n") as out:
                    lists.add(_LIST)
                    json.dump(body, out)
                    _flush(out)
                os.unlink(half / _NAMES)
                if _listed(root, commit):
                    raise _No("exists")
                if not _gone(root / commit):
                    os.rename(root / commit, root / f".bad-{commit}-{secrets.token_hex(4)}")
                os.rename(half, root / commit)  # on Windows this never replaces an existing target
            except BaseException:
                with suppress(_No, *_FAILURES):  # only this call's own unfinished folder
                    _clear(half, names, _folders(names), lists)
                raise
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


def _listed(root: Path, commit: str) -> bool:
    """Whether ``commit`` has a copy that ``list_copies`` shows, or one whose list cannot be read just now."""
    try:
        _record(root / commit, commit)
        _plain(root / commit / _APP)
    except (_No, FileNotFoundError):
        return False
    except OSError as exc:
        return (exc.winerror or _why(root / commit / _LIST)) not in _LOST
    return True


def _why(path: Path) -> int:
    """The Windows error that reading this list gives, 0 for none: ``open`` and ``read`` keep only an errno,
    and there a list that the disk lost looks like one that another program holds."""
    import _winapi
    share_all, no_follow = 7, 0x00200000
    try:
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, share_all, 0, _winapi.OPEN_EXISTING, no_follow, 0)
        try:
            _winapi.ReadFile(handle, _MAX_LIST + 1)
        finally:
            _winapi.CloseHandle(handle)
    except OSError as exc:
        return exc.winerror or 0
    return 0


def _flush(out: IO[Any]) -> None:
    """Have what was written to this file on the disk before the next step."""
    out.flush()
    os.fsync(out.fileno())


@contextmanager
def _at_work(half: Path) -> Iterator[None]:
    """Hold the lock file of this unfinished folder, opened unshared; ``_Busy`` when another call does.

    Only a lock file that this call created goes with the handle: one that was there stays.
    """
    import _winapi
    create_new, delete_on_close, no_follow = 1, 0x04000000, 0x00200000
    try:
        try:
            handle = _winapi.CreateFile(f"{half}.lock", _winapi.GENERIC_WRITE, 0, 0, create_new,
                                        delete_on_close | no_follow, 0)
        except FileExistsError:
            try:
                handle = _winapi.CreateFile(f"{half}.lock", _winapi.GENERIC_WRITE, 0, 0, _winapi.OPEN_EXISTING,
                                            no_follow, 0)
            except FileNotFoundError:  # the call that held it ended just now
                raise _Busy("busy") from None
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
    files, folders = _tree(folder / _APP) if _APP in inside else (set[str](), set[str]())
    if any(_private(file) for file in files):
        raise _No("extra_file")
    ours = _planned(folder, commit, inside)
    if files - ours or _unneeded(folders, ours):
        raise _No("extra_file")  # put there by hand
    # Renamed first, which Windows refuses while a file in it is open: it then stays whole.
    gone = root / f".half-{commit}-{secrets.token_hex(4)}"
    os.rename(folder, gone)
    _clear(gone, files, folders, lists)


def _planned(folder: Path, commit: str, inside: AbstractSet[str]) -> AbstractSet[str]:
    """The files that ``make_copy`` was going to write into this unfinished folder.

    Refused when a list in it is not one that ``make_copy`` wrote, whole or cut off: it was put there by hand.
    """
    if _NAMES not in inside:
        return _record(folder, commit).files.keys() if _LIST in inside else set()
    raw = _raw(folder / _NAMES)
    if inside == {_NAMES} and not raw.strip(b"\0"):  # cut off before its text was on the disk
        return set()
    names = _load(folder / _NAMES)
    if type(names) is not list or not all(type(name) is str for name in cast("list[object]", names)):
        raise _No("bad_list")
    ours = set(cast("list[str]", names))
    if raw != json.dumps(sorted(ours)).encode() or not all(_inside(name) and not _private(name) for name in ours):
        raise _No("bad_list")
    if _LIST in inside:  # maybe cut off, so only its start is sure; after a power cut the rest can be zeros
        head = b'{"schema": %d, "commit": "%s", "order": ' % (_SCHEMA, commit.encode())
        body = _raw(folder / _LIST)
        if not re.fullmatch(rb"\0*|" + re.escape(head) + rb"[\0 -~]*", body):
            raise _No("bad_list")
        with suppress(ValueError, RecursionError):  # cut off
            json.loads(body)
            if _record(folder, commit).files.keys() != ours:  # whole, so it has to be right
                raise _No("bad_list")
    return ours


def _clear(folder: Path, files: AbstractSet[str], folders: AbstractSet[str], lists: AbstractSet[str]) -> None:
    """Delete the app folder, and the lists only once it is gone: the next prune still needs them."""
    _plain(folder)
    if not _gone(folder / _APP):
        _remove(folder / _APP, files, folders)
    if not _gone(folder / _APP):  # put there again meanwhile
        raise _No("extra_file")
    _remove(folder, lists, set())


def _remove(folder: Path, files: AbstractSet[str], folders: AbstractSet[str]) -> None:
    """Delete these files below ``folder``, then these folders and itself; rmdir refuses when anything else is in one."""
    places = [(folder, "")]
    for place, prefix in places:  # grows on the way: a loop, because a commit may nest deeper than calls can
        _plain(place)
        for name in os.listdir(place):
            info = os.lstat(place / name)
            if stat.S_ISDIR(info.st_mode):
                places.append((place / name, f"{prefix}{name}/"))
            elif prefix + name in files and not _linked(info) and info.st_nlink == 1:
                os.unlink(place / name)
    for place, prefix in reversed(places):
        if not prefix or prefix in folders:
            os.rmdir(place)


def _delete(root: Path, name: str, commit: str, allowed: frozenset[str]) -> None:
    """Delete one copy, or the rest of one, if everything in it is ours. The list goes last."""
    folder = root / name
    if name != commit:
        _plain(folder)
        if not os.listdir(folder):  # cut off between the last two steps below
            return os.rmdir(folder)
    record = _record(folder, commit)
    inside = set(os.listdir(folder))
    found, folders = _tree(folder / _APP) if _APP in inside else (set[str](), set[str]())
    ours = record.files.keys() | allowed
    if inside - {_APP, _LIST} or any(file not in ours and not _bytecode(file) for file in found):
        raise _No("extra_file")
    if any(not ("/" + place).endswith("/__pycache__/") for place in _unneeded(folders, ours)):
        raise _No("extra_file")
    if name == commit and _unneeded(folders, ours | found):  # an empty __pycache__ that no deletion left
        raise _No("extra_file")
    if name == commit:
        folder = root / f".old-{commit}-{secrets.token_hex(4)}"
        os.rename(root / name, folder)
    _clear(folder, found, folders, {_LIST})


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
    """Every path in the commit; refused before anything is written if one is private or no list may name it."""
    if type(repo) is not str and not isinstance(repo, Path):
        raise _No("bad_repo")
    peeled = run(repo, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
    if peeled.decode("ascii").strip() != commit:  # the id of a tag
        raise _No("bad_commit")
    listing = run(repo, "ls-tree", "-r", "-z", "--end-of-options", commit)
    lines = (line.partition("\t") for line in listing.decode("utf-8").split("\0") if line)
    kinds = {name: kind for kind, _, name in lines}
    names = set(kinds)
    if any(_private(name) for name in names):
        raise _No("private_path")
    if not all(_inside(name) for name in names):
        raise _No("bad_name")
    if any(" commit " in kind for kind in kinds.values()):  # another repository: git exports only an empty folder
        raise _No("incomplete")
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


def _folders(files: AbstractSet[str]) -> set[str]:
    """The folders that these files need, as ``a/b/``."""
    return {name[:at + 1] for name in files for at, char in enumerate(name) if char == "/"}


def _unneeded(folders: AbstractSet[str], files: AbstractSet[str]) -> list[str]:
    """The ``folders`` that none of these files is in. A list may name a very deep file: its folders are never built."""
    names = sorted(files)
    return [place for place in folders if not "".join(names[(at := bisect_left(names, place)):at + 1]).startswith(place)]


def _files(top: Path) -> set[str]:
    return _tree(top)[0]


def _tree(top: Path) -> tuple[set[str], set[str]]:
    """Every file below ``top`` as ``a/b.py`` and every folder as ``a/``; a link or junction anywhere is refused."""
    _plain(top)
    found: set[str] = set()
    folders: set[str] = set()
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
                    folders.add(pending[-1])
                else:
                    found.add(prefix + entry.name)
    return found, folders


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
    """The JSON in one of our two lists."""
    try:
        return json.loads(_raw(path).decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise _No("bad_list") from None


def _raw(path: Path) -> bytes:
    """What one of our two lists holds, read from the very file that was looked at."""
    try:
        info = os.lstat(path)
        if _linked(info):
            raise _No("linked")
        if not stat.S_ISREG(info.st_mode):
            raise _No("bad_list")
        with open(path, "rb") as handle:
            if not os.path.samestat(os.fstat(handle.fileno()), info):  # another file, or a link, put in its place
                raise _No("bad_list")
            raw = handle.read(_MAX_LIST + 1)
    except FileNotFoundError:
        raise _No("bad_list") from None
    if len(raw) > _MAX_LIST:
        raise _No("bad_list")
    return raw
