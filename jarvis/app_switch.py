# pyright: strict
"""E7ROLL1: which stored version is active, which one is the way back, which one is held; not wired yet.

One small JSON file keeps the three commits. ``activate`` makes a version active and keeps the one
before it as the way back. ``go_back`` returns to that one and holds the version it left: a held
version is not activated again, and only a newer one ends the hold (or ``release``).

A version becomes active, or is named as the way back, only when ``check`` says at that moment that
its copy is whole (``app_store.check_copy`` bound to its base). Commit ids have no order, so the
caller also passes ``newer(commit, held)``; only an exact ``True`` counts.

The new text is written beside the file and renamed over it, so a crash leaves the old state. A file
that is not exactly what this module writes is refused and left as it is, never reset. The file path
has no default and its folder must exist. No public function raises on bad input: it returns
``SwitchRefused`` with a fixed reason and no path.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import cast

from jarvis.app_store import AppCopy, StoreRefused
from jarvis.n6_lease import _locked  # pyright: ignore[reportPrivateUsage]
from jarvis.stage_git import _OID  # pyright: ignore[reportPrivateUsage]

__all__ = ["Activated", "State", "SwitchRefused", "activate", "go_back", "read", "release"]

_SCHEMA = 1
_CAP = 4096  # bytes read at most; the longest valid text is far shorter
_PLACE = re.compile(r"[A-Za-z]:\\[^:\x00-\x1f]+")
_REASON = re.compile(r"[a-z_]{1,40}")

Check = Callable[[str], AppCopy | StoreRefused]
Newer = Callable[[str, str], bool]


@dataclass(frozen=True, slots=True)
class State:
    active: str | None = None
    #: The way back.
    previous: str | None = None
    #: The version that was left by going back.
    held: str | None = None


@dataclass(frozen=True, slots=True)
class Activated:
    state: State
    #: Why the version that was active before is not the way back; None when nothing was passed over.
    passed_over: str | None


@dataclass(frozen=True, slots=True)
class SwitchRefused:
    reason: str


class _No(Exception):
    """Internal: carries the fixed reason to the public function."""


def read(file: str | Path) -> State | SwitchRefused:
    """The stored state; an empty one when there is no file yet. Creates nothing."""
    try:
        return _load(_place(file))
    except _No as no:
        return SwitchRefused(str(no))


def activate(file: str | Path, commit: str, check: Check, newer: Newer) -> Activated | SwitchRefused:
    """Make ``commit`` the active version. The one that is active already changes nothing."""
    def change(state: State) -> tuple[State, str | None]:
        bad = _damage(check, commit)
        if commit == state.active:
            if bad:
                raise _No(bad)
            return state, None
        if commit == state.held:
            raise _No("held")
        if state.held is not None and not _is_newer(newer, commit, state.held):
            raise _No("not_newer_than_held")
        if bad:
            raise _No(bad)
        passed_over = None
        for old in (state.active, state.previous):
            if old is None or old == commit:
                continue
            why = _damage(check, old)
            if why is None:
                return State(commit, old), passed_over
            passed_over = passed_over or why
        return State(commit), passed_over

    try:
        if type(commit) is not str or not _OID.fullmatch(commit):
            raise _No("bad_commit")
        return Activated(*_switch(file, change))
    except _No as no:
        return SwitchRefused(str(no))


def go_back(file: str | Path, check: Check) -> State | SwitchRefused:
    """Make the previous version active and hold the one that was active. There is no second step back."""
    def change(state: State) -> tuple[State, str | None]:
        if state.previous is None:
            raise _No("no_previous")
        bad = _damage(check, state.previous)
        if bad:
            raise _No(bad)
        return State(state.previous, None, state.active), None

    try:
        return _switch(file, change)[0]
    except _No as no:
        return SwitchRefused(str(no))


def release(file: str | Path) -> State | SwitchRefused:
    """End the hold, so the held version may be activated again."""
    def change(state: State) -> tuple[State, str | None]:
        if state.held is None:
            raise _No("nothing_held")
        return replace(state, held=None), None

    try:
        return _switch(file, change)[0]
    except _No as no:
        return SwitchRefused(str(no))


def _damage(check: Check, commit: str) -> str | None:
    """None when the check says that this very copy is whole, else the reason."""
    try:
        answer: object = check(commit)
    except Exception:  # the check is the caller's code: its text may be private
        return "copy_check_failed"
    if type(answer) is AppCopy and answer.commit == commit:
        return None
    if type(answer) is StoreRefused and type(answer.reason) is str and _REASON.fullmatch(answer.reason):
        return f"copy_{answer.reason}"
    return "copy_check_unclear"


def _is_newer(newer: Newer, commit: str, held: str) -> bool:
    try:
        return newer(commit, held) is True
    except Exception:  # not known to be newer
        return False


def _place(file: object) -> Path:
    """The path itself, once it is a plain local one in a folder that exists, with no link on the way."""
    try:
        path = Path(cast(str, file))
        if not _PLACE.fullmatch(str(path)):
            raise _No("bad_path")
        if os.path.normcase(os.path.realpath(path)) != os.path.normcase(path):
            raise _No("link")
        if not path.parent.is_dir():
            raise _No("no_folder")
        return path
    except _No:
        raise
    except Exception:  # a path object is the caller's code: it may raise anything
        raise _No("bad_path") from None


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    body = dict(pairs)
    if len(body) != len(pairs):
        raise ValueError("duplicate key")
    return body


def _load(path: Path) -> State:
    try:
        with open(path, "rb") as src:
            raw = src.read(_CAP + 1)
    except FileNotFoundError:
        return State()
    except OSError:
        raise _No("unreadable") from None
    if len(raw) > _CAP:
        raise _No("broken_state")
    try:
        body: object = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise _No("broken_state") from None
    state = _state(body)
    if state is None:
        raise _No("broken_state")
    return state


def _state(body: object) -> State | None:
    """The state this module could have written as ``body``, else None."""
    if type(body) is not dict:
        return None
    fields = cast("dict[str, object]", body)
    if fields.keys() != {"schema", "active", "previous", "held"}:
        return None
    if type(fields["schema"]) is not int or fields["schema"] != _SCHEMA:
        return None
    commits = [fields[name] for name in ("active", "previous", "held")]
    if any(one is not None and (type(one) is not str or not _OID.fullmatch(one)) for one in commits):
        return None
    named = [one for one in commits if one is not None]
    if commits[0] is None or len(set(named)) != len(named):
        return None
    if commits[1] is not None and commits[2] is not None:  # going back sets held and empties previous
        return None
    return State(*cast("list[str | None]", commits))


def _switch(file: object, change: Callable[[State], tuple[State, str | None]]) -> tuple[State, str | None]:
    """Read, decide and write as one step: a second switch at the same time is refused."""
    path = _place(file)
    try:
        with _locked(path) as mine:
            if not mine:
                raise _No("busy")
            old = _load(path)
            new, note = change(old)
            if new != old:
                _write(path, new)
            return new, note
    except _No:
        raise
    except Exception:  # not only OSError: every failure here is an answer, and the old state stays
        raise _No("not_written") from None


def _write(path: Path, state: State) -> None:
    """Replace the file in one step. One fixed name is enough under the lock, and leftovers never pile up."""
    half = Path(f"{path}.half")
    half.unlink(missing_ok=True)
    try:
        with open(half, "xb") as out:
            out.write(json.dumps({"schema": _SCHEMA, **asdict(state)}).encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(half, path)
    except BaseException:
        with contextlib.suppress(OSError):
            half.unlink(missing_ok=True)
        raise
