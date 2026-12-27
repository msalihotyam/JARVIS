"""The answers of the human about the manual examples of a run, kept on disk (AC7ACCEPT1).

One accept card names only its own examples, but ``work_finish.finish_run`` wants every
number accepted so far, and the window and the child that finishes are two processes.
This file is what both read:

- record adds the Answer of one card;
- collected gives one Answer with all numbers of one exact result;
- missing gives the numbers that still need a card, in groups that a card can show;
- forget moves the file of an ended run into the "ended" subfolder, or leaves an empty
  mark there when the run has no file.

A run has one file. It lists the results of the run (plan, brief, commit) that got an
answer. The last one is the current one, and only that one is given out. Numbers of two
results never mix. Only the first answer for a new result changes which one is current:
an earlier result stays in the list as it is and takes no new answer.

A file that is not exactly what this module writes is refused and never repaired or
written over. Every step holds an OS lock on "<file>.lock"; that file is never deleted.

It makes no acceptance itself, grants nothing and shows nothing. The folder is given by
the caller and must exist. Not wired yet.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Any
import unicodedata

from jarvis import accept_card
from jarvis.accept_card import Answer, Pending
from jarvis.card_flow import MAX_SHOWN
from jarvis.clarify import MAX_EXAMPLES
from jarvis.work_plan import Refusal

ENDED = "ended"
MAX_BYTES = 64 * 1024  # more than a hundred results of one run
REPLACE_WAITS = (0.01, 0.02, 0.05, 0.1, 0.2)  # a reader or a scanner holds the file for a moment
LOCK_WAIT_S = 5.0

_FORM = 1
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_HASH = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)


@dataclass(frozen=True, slots=True)
class Missing:
    """The numbers without an answer: one group per card, and those no card can show."""

    cards: tuple[tuple[int, ...], ...] = ()
    too_long: tuple[int, ...] = ()


class _Stop(Exception):
    """Carries a refusal out to the public function."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(code)
        self.refusal = Refusal(code, detail)


def record(folder: str | os.PathLike[str], answer: Answer) -> bool | Refusal:
    """Add the answer of one card; True only when it is on disk; never raises.

    An accept for a number that was rejected before is refused as a whole, and so is a new
    answer for a result that is no longer the current one. What is known already is not
    written again.
    """
    try:
        answer = _checked(answer)
        if bool(answer.accepted) == bool(answer.rejected):
            raise _Stop("input", "a card accepts its examples or rejects them")
        with _locked(folder, answer.run_id) as target:
            results = _load(target, answer.run_id)
            old = next((r for r in results if _same_result(r, answer)), None)
            new = answer
            if old is not None:
                if set(answer.accepted) & set(old.rejected):
                    raise _Stop("rejected", "an example of this card was rejected before")
                rejected = set(old.rejected) | set(answer.rejected)
                new = replace(answer, rejected=tuple(sorted(rejected)), accepted=tuple(sorted(
                    (set(old.accepted) | set(answer.accepted)) - rejected)))
                if new == old:
                    return True
                if old is not results[-1]:
                    raise _Stop("other_result", "the run has a newer result")
            _write(target, _dump(answer.run_id, (*(r for r in results if r is not old), new)))
        return True
    except _Stop as stop:
        return stop.refusal
    except Exception as exc:  # noqa: BLE001 - fail closed
        return Refusal("unavailable", f"not recorded: {type(exc).__name__}")


def collected(folder: str | os.PathLike[str], run_id: str, plan_hash: str, brief_hash: str,
              commit: str) -> Answer | None | Refusal:
    """One Answer with all numbers so far, None when nobody answered yet; never raises.

    Everything else is a Refusal. Do not read it as "no answer yet".
    """
    try:
        asked = Answer(run_id, plan_hash, brief_hash, commit)
        _check_result(asked)
        with _locked(folder, run_id) as target:
            results = _load(target, run_id)
        if not results:
            return None
        if not _same_result(results[-1], asked):
            raise _Stop("other_result", "the last answer is for another result of the run")
        return results[-1]
    except _Stop as stop:
        return stop.refusal
    except Exception as exc:  # noqa: BLE001 - fail closed
        return Refusal("unavailable", f"no answer: {type(exc).__name__}")


def missing(pending: Pending, collected: Answer | None) -> Missing | Refusal:
    """The numbers of ``pending`` without an answer, split into cards; never raises.

    ``collected`` is what collected() gave; a Refusal is given back as it is. Ask for
    one group with ``accept_card.ask_card(replace(pending, numbers=group))``.
    """
    try:
        if type(collected) is Refusal:
            return collected
        whole = accept_card.ask_card(pending)  # checks every field
        if type(whole) is Refusal:
            return whole
        said: set[int] = set()
        if collected is not None:
            answer = _checked(collected)
            if not _same_result(answer, pending):
                raise _Stop("other_result", "the answer is for another result")
            said = {*answer.accepted, *answer.rejected}
        cards: list[tuple[int, ...]] = []
        too_long: list[int] = []
        for number in sorted(set(pending.numbers) - said):
            if not _fits(pending, (number,)):
                too_long.append(number)
            elif cards and _fits(pending, (*cards[-1], number)):
                cards[-1] = (*cards[-1], number)
            else:
                cards.append((number,))
        return Missing(tuple(cards), tuple(too_long))
    except _Stop as stop:
        return stop.refusal
    except Exception as exc:  # noqa: BLE001 - fail closed
        return Refusal("unavailable", f"no cards: {type(exc).__name__}")


def forget(folder: str | os.PathLike[str], run_id: str) -> bool | Refusal:
    """End the run: its file, or an empty mark, stands in "ended"; never raises.

    The file is moved unread, so a bad one goes too. After that the run takes no answer.
    """
    try:
        _check_run(run_id)
        with _locked(folder, run_id) as target:
            ended = _ended(target)
            there = _stat(target) is not None
            if ended and there:
                raise _Stop("ended", "the run has a file in the ended folder already")
            if ended:
                return True
            home = target.parent / ENDED
            with contextlib.suppress(FileExistsError):
                os.mkdir(home)
            _folder(home)
            if there:
                _retry(os.rename, target, home / target.name)  # on Windows never over a file
            else:
                _make(home / target.name)
        return True
    except _Stop as stop:
        return stop.refusal
    except Exception as exc:  # noqa: BLE001 - fail closed
        return Refusal("unavailable", f"not moved: {type(exc).__name__}")


def _check_run(run_id: object) -> None:
    if type(run_id) is not str or not _RUN_ID.fullmatch(run_id):
        raise _Stop("input", "invalid run id")


def _check_result(answer: Answer) -> None:
    _check_run(answer.run_id)
    for value, form, what in ((answer.plan_hash, _HASH, "plan hash"),
                              (answer.brief_hash, _HASH, "brief hash"),
                              (answer.commit, _COMMIT, "result commit")):
        if type(value) is not str or not form.fullmatch(value):
            raise _Stop("input", f"invalid {what}")


def _checked(answer: object) -> Answer:
    """The answer, when it is one that the cards of one result can add up to."""
    if type(answer) is not Answer:
        raise _Stop("input", "expected an Answer")
    _check_result(answer)
    for numbers in (answer.accepted, answer.rejected):
        if type(numbers) is not tuple or any(type(n) is not int for n in numbers):
            raise _Stop("input", "the example numbers must be a tuple of int")
        if numbers != tuple(sorted(set(numbers))):
            raise _Stop("input", "the example numbers must be in order, each one once")
        if any(not 1 <= n <= MAX_EXAMPLES for n in numbers):
            raise _Stop("input", "no brief has an example with this number")
    if not answer.accepted and not answer.rejected:
        raise _Stop("input", "the answer names no example")
    if set(answer.accepted) & set(answer.rejected):
        raise _Stop("input", "an example is both accepted and rejected")
    return answer


def _same_result(one: Answer, other: Answer | Pending) -> bool:
    return ((one.run_id, one.plan_hash, one.brief_hash, one.commit)
            == (other.run_id, other.plan_hash, other.brief_hash, other.commit))


def _fits(pending: Pending, numbers: tuple[int, ...]) -> bool:
    """Whether the card flow shows one card with these examples."""
    card = accept_card.ask_card(replace(pending, numbers=numbers))
    if type(card) is Refusal:
        raise _Stop(card.code, card.detail)
    # What the flow puts together and measures, before and after the normal form.
    shown = f"{card.kind} {card.ref}\n{card.ref_hash}\n\n{card.text}"
    return max(len(shown), len(unicodedata.normalize("NFC", shown))) <= MAX_SHOWN


def _dump(run_id: str, results: tuple[Answer, ...]) -> bytes:
    return json.dumps({"form": _FORM, "run_id": run_id, "results": [
        [r.plan_hash, r.brief_hash, r.commit, r.accepted, r.rejected] for r in results
    ]}).encode("ascii")


def _parse(raw: bytes, run_id: str) -> tuple[Answer, ...]:
    """The results in the file; anything but the exact bytes of _dump is refused."""
    try:
        results = tuple(
            _checked(Answer(run_id, plan_hash, brief_hash, commit, tuple(accepted), tuple(rejected)))
            for plan_hash, brief_hash, commit, accepted, rejected in json.loads(raw)["results"])
        same = _dump(run_id, results) == raw  # also the run id, the form and a key given twice
    except (_Stop, ValueError, TypeError, LookupError, RecursionError):
        raise _Stop("bad_form", "the file has another form") from None
    once = {(r.plan_hash, r.brief_hash, r.commit) for r in results}
    if not same or not results or len(once) < len(results):
        raise _Stop("bad_form", "the file has another form")
    return results


def _plain(st: os.stat_result) -> bool:
    """A regular file with one name: no link, no folder."""
    return (stat.S_ISREG(st.st_mode) and st.st_nlink == 1
            and not getattr(st, "st_file_attributes", 0) & _REPARSE)


def _folder(path: Path) -> None:
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
        raise _Stop("folder", "the folder is not a plain folder")


def _stat(target: Path) -> os.stat_result | None:
    """What stands at the name, None only when nothing does."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Stop("unreadable", f"the name cannot be looked at: {type(exc).__name__}") from None
    if not _plain(st):
        raise _Stop("not_plain", "the file is a link or no file")
    return st


def _ended(target: Path) -> bool:
    """Whether the run has a file in the ended folder."""
    home = target.parent / ENDED
    try:
        _folder(home)
    except FileNotFoundError:
        return False
    return _stat(home / target.name) is not None


def _load(target: Path, run_id: str) -> tuple[Answer, ...]:
    """The results of the run, the current one last; empty only when there is no file."""
    if _ended(target):
        raise _Stop("ended", "the run has ended")
    seen = _stat(target)
    if seen is None:
        return ()
    try:
        with open(os.open(target, os.O_RDONLY | _FLAGS), "rb") as handle:
            if not os.path.samestat(seen, os.fstat(handle.fileno())):
                raise _Stop("not_plain", "the file changed while it was opened")
            raw = handle.read(MAX_BYTES + 1)
    except OSError as exc:
        raise _Stop("unreadable", f"the file cannot be read: {type(exc).__name__}") from None
    if len(raw) > MAX_BYTES:
        raise _Stop("too_large", "the file is too large")
    return _parse(raw, run_id)


def _write(target: Path, raw: bytes) -> None:
    """The whole file or the old one."""
    if len(raw) > MAX_BYTES:
        raise _Stop("too_large", "the run has too many results")
    try:
        fd, temp = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            _retry(os.replace, Path(temp), target)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(temp)
    except OSError as exc:
        raise _Stop("write_failed", f"the file was not written: {type(exc).__name__}") from None


def _retry(step: Callable[..., Any], *args: Any) -> Any:
    for wait in REPLACE_WAITS:
        try:
            return step(*args)
        except PermissionError:
            time.sleep(wait)
    return step(*args)


def _make(path: Path) -> None:
    """An empty file at a free name; FileExistsError when anything stands there, a link too."""
    create = os.O_CREAT | os.O_EXCL | os.O_WRONLY | _FLAGS
    if os.name != "nt":
        os.close(os.open(path, create, 0o600))
        return
    # On Windows O_EXCL follows a dangling symbolic link and creates its target; a rename does not.
    temp = path.with_name(f".{os.urandom(16).hex()}.tmp")
    os.close(os.open(temp, create, 0o600))
    try:
        _retry(os.rename, temp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp)


def _home(folder: str | os.PathLike[str]) -> Path:
    """The folder of the caller: a full local path to a real one, no link on the way."""
    path = Path(folder)
    # By shape, before any call that could reach a share.
    # Windows looks up "a " and "a." as "a" in one place of a path and not in another; also "..".
    if (not path.is_absolute() or path.drive.startswith("\\\\")
            or any(part.endswith((" ", ".")) for part in path.parts)):
        raise _Stop("folder", "expected a full local path")
    try:
        for part in (*reversed(path.parents), path):
            _folder(part)
    except OSError as exc:
        raise _Stop("folder", f"the folder cannot be used: {type(exc).__name__}") from None
    return path


@contextlib.contextmanager
def _locked(folder: str | os.PathLike[str], run_id: str) -> Iterator[Path]:
    """The path of the run's file, for as long as this process alone may use it."""
    # Hashed: two run ids can differ in case only, and "con" or a dot at the end is no file name.
    target = _home(folder) / f"{hashlib.sha256(run_id.encode('ascii')).hexdigest()}.json"
    fd = _open_lock(target.with_suffix(".lock"))
    try:
        end = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                _os_lock(fd)
                break
            except OSError:
                if time.monotonic() >= end:
                    raise _Stop("locked", "another process holds the file") from None
            time.sleep(0.01)
        yield target
    finally:
        os.close(fd)  # this lets go of the lock too


def _open_lock(lock: Path) -> int:
    try:
        if _stat(lock) is None:
            with contextlib.suppress(FileExistsError):
                _make(lock)
        # Creates nothing, so nothing behind a link. Tried again: for a moment Windows refuses a
        # lock that another process is just making.
        fd = _retry(os.open, lock, os.O_RDWR | _FLAGS)
    except OSError as exc:
        raise _Stop("unreadable", f"the lock cannot be opened: {type(exc).__name__}") from None
    try:
        seen = _stat(lock)
        if seen is None or not os.path.samestat(seen, os.fstat(fd)):
            raise _Stop("not_plain", "the lock changed while it was opened")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _os_lock(fd: int) -> None:
    """Lock byte 0 without waiting; OSError when another handle holds it."""
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
