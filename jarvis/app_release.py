# pyright: strict
"""E7REL1: the three release actions of the start command, over ``app_store`` and ``app_switch``.

``newest`` makes the copy of a commit when it is missing and makes it active, ``back`` returns to the
version before, ``tidy`` deletes old copies. One lock file of the operating system in the store folder
covers all three, so neither the copies nor the switch file change between a look and a step. The
lock belongs to the store, not to the switch file: give each store a switch file of its own. With one
file for two stores, the other store can change it between the look of ``tidy`` and a deletion.

A version is only handed out after its files were read and compared with their list. Start it with
``env`` set, because a copy that Python wrote bytecode into counts as damaged, and pass ``extra`` to
every other check of it: the marker file may be there without being listed.

The logon entry of Windows names one version's folder, so a switch has to move it: ``newest`` and
``back`` need a ``logon`` step and call it with the code folder of every version they hand out, still
under the lock. It marks that folder (``app_home.write``) and returns ``face.autostart.renew(folder)``.
When the step fails but the folder is marked, the version stays active: ``Ready.logon`` says why, and the
next start tries again. A folder that is not marked as a copy of this home is never handed out, because it
would work with a data folder of its own: the switch is undone, ``newest`` answers with the last good
version or ``Refused``, ``back`` with ``Refused``. ``home`` is that home, and the mark is read and compared
with it after every step, also after one that answers None: nobody vouches for it.

``command`` is the same lock over a whole command of the start program, in a folder and file of its own: each
action above takes the lock of the store inside it. ``restore`` is for that program: it puts an earlier state back
when the version that was made active did not open.

The store folder and the folder of the switch file must exist, and the switch file lies in no folder
of the store: ``tidy`` would delete it with the copy. No path has a default. No function raises:
it returns ``Refused`` with a fixed reason and no path. ``stage_git`` and ``n6_lease`` are used
directly, but both modules above need them anyway, so nothing more can break here.
"""
from __future__ import annotations

import contextlib
import dataclasses
import functools
import math
import os
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path

from jarvis.app_store import _OLD, _delete  # pyright: ignore[reportPrivateUsage]
from jarvis.app_store import KEEP, AppCopy, StoreRefused, check_copy, list_copies, make_copy
from jarvis.app_switch import _SCHEMA, _place, _switch  # pyright: ignore[reportPrivateUsage]
from jarvis.app_switch import _state as _written  # pyright: ignore[reportPrivateUsage]
from jarvis.app_switch import State, SwitchRefused, activate, go_back, read
from jarvis.n6_lease import _locked  # pyright: ignore[reportPrivateUsage]
from jarvis.stage_git import _linked, run  # pyright: ignore[reportPrivateUsage]

__all__ = ["ENV", "EXTRA", "MAX_WAIT", "Ready", "Refused", "Tidied", "back", "command", "newest", "restore", "tidy"]

#: ``app_home.MARKER``; written out here so that this module does not need that one.
EXTRA = ("app_home.json",)
#: Bytecode writing off. A variable and not ``-B``, because child processes get it too.
ENV = (("PYTHONDONTWRITEBYTECODE", "1"),)
#: Seconds; a longer wait for the lock is refused as a mistake.
MAX_WAIT = 600.0
_LOCK = ".app_release"  # the lock helper adds ".lock"
_COMMAND = "command"
_STEP = 0.2

_Check = Callable[[str], AppCopy | StoreRefused]
#: Gets the code folder, marks it as a copy of the home and moves the logon entry; None when the entry fits, else
#: an object with a ``reason``.
_Logon = Callable[[Path], object]


@dataclass(frozen=True, slots=True)
class Ready:
    """The active version, checked just now."""

    commit: str
    #: The code folder to start.
    folder: Path
    #: Why the version asked for is not the active one and the last good one stays; None when it is.
    kept_because: str | None = None
    #: Why the version that was active before is not the way back; None when nothing was passed over.
    passed_over: str | None = None
    extra: tuple[str, ...] = EXTRA
    env: tuple[tuple[str, str], ...] = ENV
    #: Why the logon entry may still name another version; None when it was seen to.
    logon: str | None = None


@dataclass(frozen=True, slots=True)
class Tidied:
    #: Commits whose copy was deleted.
    removed: tuple[str, ...]
    #: Commits whose copy should go but stayed whole: a file in it is open or not ours.
    stuck: tuple[str, ...]
    #: Commits of leftovers of an earlier, cut off deletion. A good copy of the same commit may be here.
    leftovers_removed: tuple[str, ...]
    leftovers_stuck: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Refused:
    reason: str


class _No(Exception):
    """Internal: carries the fixed reason to the public function."""


def newest(repo: str | Path, base: str | Path, file: str | Path, commit: str, *, home: str | Path,
           wait: float, logon: _Logon, clock: Callable[[], float] = time.monotonic,
           sleep: Callable[[float], None] = time.sleep) -> Ready | Refused:
    """Make ``commit`` (the main commit) the active version, or say why the last good one stays.

    After ``back`` only a descendant of the version that was left becomes active.
    """
    def newer(commit: str, held: str) -> bool:
        run(repo, "merge-base", "--is-ancestor", held, commit)  # raises when it is not one
        return True

    try:
        file, home = _path(file, "bad_path"), _path(home, "bad_home")
        with _alone(base, file, wait, clock, sleep) as root:
            check = _checker(root)
            made = make_copy(repo, commit, root)
            if made == StoreRefused("exists") and not _is_repo(repo):  # not looked at when the copy exists
                return _bound(_last_good(file, check, "bad_repo"), home, logon)
            if isinstance(made, StoreRefused) and made.reason != "exists":
                return _bound(_last_good(file, check, made.reason), home, logon)
            before = _state(file)
            done = activate(file, commit, check, newer)
            if isinstance(done, SwitchRefused):
                return _bound(_last_good(file, check, done.reason), home, logon)
            ready = _ready(check, commit, passed_over=done.passed_over)
            answer = _bound(ready, home, logon)
            if isinstance(ready, Refused) or isinstance(answer, Ready) or before.active == commit:
                return answer
            # The version passed on the way was damaged: then the last good one is the one before it.
            good = done.state.previous
            _undo(file, before if good in (None, before.active) else State(good))
            return _bound(_last_good(file, check, answer.reason), home, logon)
    except _No as no:
        return Refused(str(no))
    except Exception:  # every failure here is an answer
        return Refused("failed")


def back(base: str | Path, file: str | Path, *, home: str | Path, wait: float, logon: _Logon,
         clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> Ready | Refused:
    """Go to the previous version. With none, a damaged or an unmarked one, nothing changes."""
    try:
        file, home = _path(file, "bad_path"), _path(home, "bad_home")
        with _alone(base, file, wait, clock, sleep) as root:
            check = _checker(root)
            before = _state(file)
            state = go_back(file, check)
            if isinstance(state, SwitchRefused):
                return Refused(state.reason)
            ready = _ready(check, state.active)
            answer = _bound(ready, home, logon)
            if isinstance(ready, Ready) and isinstance(answer, Refused):
                _undo(file, before)
            return answer
    except _No as no:
        return Refused(str(no))
    except Exception:
        return Refused("failed")


def restore(base: str | Path, file: str | Path, state: State, *, wait: float,
            clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> Refused | None:
    """Make ``state``, read before or made of a commit that opened, the switch file; an empty one removes the file."""
    try:
        file = _path(file, "bad_path")
        fields = {"active": state.active, "previous": state.previous, "held": state.held}
        if state != State() and _written({"schema": _SCHEMA, **fields}) != state:  # else no later read takes it
            raise _No("bad_state")
        with _alone(base, file, wait, clock, sleep):
            _undo(file, state)
        return None
    except _No as no:
        return Refused(str(no))
    except Exception:
        return Refused("failed")


def tidy(base: str | Path, file: str | Path, *, wait: float, clock: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], None] = time.sleep) -> Tidied | Refused:
    """Delete the copies older than the newest ``KEEP`` whole ones, and leftovers of cut off deletions.

    Call it only after the new version has answered and ``Ready.logon`` was None: a logon entry that was
    not moved may name a copy that goes. ``app_store.prune`` counts damaged copies too,
    so the choice is made here; it is never more than ``prune`` would delete, and each deletion is
    the one of ``prune``, which leaves a folder alone when anything in it is not ours.
    """
    try:
        file = _path(file, "bad_path")
        with _alone(base, file, wait, clock, sleep) as root:
            state, copies = read(file), list_copies(root)
            if isinstance(state, SwitchRefused):
                return Refused(state.reason)
            if isinstance(copies, StoreRefused):
                return Refused(copies.reason)
            here = {copy.commit for copy in copies}
            if state.active not in here:  # this file and this store do not match
                return Refused("active_unknown")
            if state.previous is not None and state.previous not in here:  # another store shares this file
                return Refused("previous_unknown")
            going = [(old, match[1]) for old in sorted(os.listdir(root)) if (match := _OLD.fullmatch(old))]
            check, whole = _checker(root), 0
            for copy in copies:  # newest first
                if whole >= KEEP:
                    if copy.commit not in (state.active, state.previous):
                        going.append((copy.commit, copy.commit))
                elif isinstance(check(copy.commit), AppCopy):
                    whole += 1
            return _delete_all(root, going)
    except _No as no:
        return Refused(str(no))
    except Exception:
        return Refused("failed")


def _delete_all(root: Path, going: list[tuple[str, str]]) -> Tidied:
    gone: dict[bool, list[str]] = {False: [], True: []}  # by "is a leftover"
    stuck: dict[bool, list[str]] = {False: [], True: []}
    for name, commit in going:
        try:
            _delete(root, name, commit, frozenset(EXTRA))
            gone[name != commit].append(commit)
        except Exception:
            # A copy whose deletion was cut off halfway is a leftover from now on.
            stuck[name != commit or not os.path.lexists(root / commit)].append(commit)
    return Tidied(tuple(gone[False]), tuple(stuck[False]), tuple(gone[True]), tuple(stuck[True]))


def _bound(ready: Ready | Refused, home: str | Path, logon: _Logon) -> Ready | Refused:
    """``ready`` after the logon step for its folder; refused when that folder is no copy of ``home`` then."""
    if isinstance(ready, Refused):
        return ready
    why = None
    try:
        said = logon(ready.folder)
        if said is not None:
            why = str(getattr(said, "reason", "failed"))
    except Exception as error:
        why = type(error).__name__
    return dataclasses.replace(ready, logon=why) if _marked(ready.folder, home) else Refused(why or "not_marked")


def _marked(folder: Path, home: str | Path) -> bool:
    from jarvis import app_home  # only here: ``tidy`` does not need it

    found = app_home.find(folder)
    return type(found) is app_home.Home and found.marked and Path(found.path) == Path(home)


def _state(file: Path) -> State:
    state = read(file)
    if isinstance(state, SwitchRefused):
        raise _No(state.reason)
    return state


def _undo(file: Path, before: State) -> None:
    """Put ``before`` back, and no file when there was none: ``go_back`` would hold the new version for good."""
    def change(now: State) -> tuple[State, str | None]:
        if before.active is not None:
            return before, None
        file.unlink(missing_ok=True)
        return now, None

    _switch(file, change)


def _last_good(file: Path, check: _Check, why: str) -> Ready | Refused:
    state = read(file)
    if isinstance(state, SwitchRefused):
        return Refused(state.reason)
    if state.active is None:
        return Refused(why)
    return _ready(check, state.active, kept_because=why)


def _ready(check: _Check, commit: str | None, *, kept_because: str | None = None,
           passed_over: str | None = None) -> Ready | Refused:
    """``commit`` as the version to start; a damaged active version is never handed out."""
    copy = check(commit or "")
    if isinstance(copy, StoreRefused):
        return Refused(f"active_{copy.reason}")
    return Ready(copy.commit, copy.folder, kept_because, passed_over)


def _checker(root: Path) -> _Check:
    """``check_copy`` for this store, reading each copy once per action: nothing changes under the lock."""
    def check(commit: str) -> AppCopy | StoreRefused:
        return check_copy(root, commit, extra=EXTRA)
    return functools.cache(check)


def _path(value: str | Path, reason: str) -> Path:
    """Our own path object, so that every later step sees the same one."""
    try:
        return Path(value)
    except Exception:
        raise _No(reason) from None


def _is_repo(value: object) -> bool:
    """Cheap, because every start comes here: git itself is not asked. A number would be an open file."""
    return isinstance(value, (str, Path)) and os.path.isdir(value) and os.path.isdir(os.path.join(value, ".git"))


def _outside(root: Path, file: Path) -> None:
    """Refuse a switch file in any folder below the store folder; directly in the store folder is fine."""
    try:
        place = _place(file)  # a plain local path with no link on the way, so comparing names is enough
    except Exception as no:  # its fixed reason
        raise _No(str(no)) from None
    if Path(os.path.normcase(root)) in Path(os.path.normcase(place)).parent.parents:
        raise _No("file_in_store")


def _now(clock: Callable[[], float]) -> float:
    now = clock()
    if not math.isfinite(now):  # NaN would never end the wait
        raise _No("bad_clock")
    return now


@contextlib.contextmanager
def _alone(base: str | Path, file: Path, wait: float, clock: Callable[[], float],
           sleep: Callable[[float], None]) -> Generator[Path]:
    """The store folder while no other action runs in it. The lock goes with the process that has it."""
    root = _path(base, "bad_base")
    copies = list_copies(root)
    if isinstance(copies, StoreRefused):
        raise _No(copies.reason)
    _outside(root, file)
    with _turn(root, _LOCK, wait, clock, sleep):
        yield root


@contextlib.contextmanager
def command(folder: str | Path, *, wait: float, clock: Callable[[], float] = time.monotonic,
            sleep: Callable[[float], None] = time.sleep) -> Generator[Refused | None]:
    """None while no other command works in ``folder``, which must exist; ``Refused("busy")`` after ``wait``."""
    with contextlib.ExitStack() as held:
        refused = None
        try:
            held.enter_context(_turn(_path(folder, "bad_base"), _COMMAND, wait, clock, sleep))
        except _No as no:
            refused = Refused(str(no))
        except Exception:
            refused = Refused("failed")
        yield refused


@contextlib.contextmanager
def _turn(root: Path, name: str, wait: float, clock: Callable[[], float],
          sleep: Callable[[float], None]) -> Generator[None]:
    """Inside, this is the only holder of the lock file ``name`` in ``root``."""
    if type(wait) not in (int, float) or not 0 <= wait <= MAX_WAIT:  # NaN would wait for ever
        raise _No("bad_wait")
    seen = os.stat(root)
    end, naps = _now(clock) + wait, math.ceil(wait / _STEP) + 1  # counted too: a clock can stand still
    while True:
        # Before each try, because the lock helper creates a missing folder and follows a link.
        if not root.is_dir():
            raise _No("base_missing")
        with contextlib.suppress(FileNotFoundError):
            if _linked(os.lstat(root / f"{name}.lock")):
                raise _No("lock_linked")
        with _locked(root / name) as mine:
            if mine:
                if not os.path.samestat(seen, os.lstat(root)):  # removed and made again, or a link by now
                    raise _No("base_changed")
                yield
                return
        if _now(clock) >= end or naps <= 0:
            raise _No("busy")
        naps -= 1
        sleep(_STEP)
