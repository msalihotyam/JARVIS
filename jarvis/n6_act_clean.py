# pyright: strict
"""N6ACTCLEAN1: R21 act step. Removes exactly the finished lane worktrees a plan names, NOT wired.

Only the adapter table of the cede script names this, and nothing runs that table yet. ``act``
does nothing unless the injected ``taken_over`` check answers exactly ``True`` for group ``R21``
(fail closed), and asks it again before each removal, between its two probes: a takeover lost
meanwhile keeps the worktree, and what changed while it was asked shows in the second probe. It
never runs git itself: the caller injects ``probe(worktree, branch)`` (the live state, read twice just before
each removal) and ``remove(worktree, branch)`` (``git worktree remove`` without ``--force``,
then ``git branch -d``, never ``-D``; ``True`` only when both worked, ``False`` when one did
not). No file is read or written here; the only filesystem touch is ``os.lstat`` on the path
components (link check, folder identity) and on the worktree after its removal, ``os.scandir`` of
the folders inside it, and, for the other named worktrees, ``os.readlink``, ``os.stat`` and
``os.path.realpath``.

Plan entry (exact keys, and ``prunable`` when git gave one): ``lane``, ``verdict`` (only
``remove`` acts), ``worktree``, ``branch``, ``head`` (40 hex),
``commits`` (None, or the branch commits oldest first ending at ``head``)
and ``on_main`` (the shas the plan proved on main, picks already resolved by the planner);
``prunable`` is True only for an entry that ``git worktree list --porcelain`` itself marks so.
After the takeover answer and before the first probe every entry is read once into plain checked
values, so no callback can change what was checked. A lane, worktree or branch named by two
entries (whatever their verdicts, compared as the planner's one-owner check does) refuses the
whole plan; a lane id that ``n6_cleanup._LANE`` does not fully match is recorded as ``#<index>``.
An entry whose folder holds another entry's worktree is refused: git calls it clean (the inner
one is ignored) and deletes both. Every other entry's path is walked one component at a time from
its drive root, each link followed by its own target; then the folder is opened once and its final
path taken. Each folder on the walk, and the final one with its parents, is compared by device and
file number, before the probe and again right before the removal. A path that is not sure refuses:
not an exact str, not a plain absolute local path (``..``, UNC, ``\\\\?\\``, a stream, a trailing dot),
a drive that is an alias (subst, mapped) or missing, a link that leads to anything but such a path,
an unreadable part, a file, a folder that is not there. Only a missing folder of a ``prunable`` entry, with
no link on the way, is no doubt; a folder this run removed is no longer asked for. An entry that
names no worktree at all refuses too: nobody can tell where it is. The list cannot tell of an inner
worktree or repository that no entry names, that was moved there by hand (git lists its old path,
prunable) or made with ``--separate-git-dir`` (git lists the store). So the disk is asked last: the
folder is walked once, ignored folders too and no link followed, and any ``.git`` in it but its own
``.git`` file refuses, as does a folder that cannot be listed (one that Windows cannot name too:
a last dot or space) or a walk above its fixed limits.
A store without a ``.git`` entry (a bare repository) is not seen.
Each ``remove`` entry must hold: branch not protected and well formed; worktree directly under
the ``worktrees`` folder (absolute, by the planner's root rule; spelled exactly as given here) and
named exactly as the lane; on main by the plan's own proof; and, one at a time just before its
removal: an existing directory with no link or reparse point in any path component; the probe says
clean, not running, same branch and head; then a second probe and the folder's identity (device and
file number) both read as before; then the walk, and the identity once more. Any doubt keeps the
worktree and records why.

The outcome of a removal is what is on the disk, not what ``remove`` answered (``git branch -d``
refuses a cherry-picked branch after its folder is gone): folder gone is ``removed`` and the
reason says what is known of the branch, folder still there is ``kept`` (it may be partly
emptied), anything else is ``unclear``. A failed removal stops that entry only,
but a folder it leaves unreadable refuses the later entries: a path through it cannot be walked.
"""

from __future__ import annotations

import itertools
import os
import stat
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple, cast

from jarvis.n6_cleanup import (  # pyright: ignore[reportPrivateUsage]
    _LANE, _bad_branch, _branch, _leaf, _protected, _root, _sha)

GROUP = "R21"
ACTIONS = ("removed", "kept", "refused", "unclear")
_ENTRY = frozenset({"lane", "verdict", "worktree", "branch", "head", "commits", "on_main"})
_PROBE = frozenset({"clean", "running", "branch", "head"})
_LINKS = 40  # links followed on the way to one worktree; more is a loop
_MAX_PATH = 260  # Windows may answer "not found" for a longer path that is there
_INSIDE = "another entry's worktree is inside it"  # git would delete both, exit 0
_NOT_PLAIN = "another entry's worktree is not a plain absolute path"
_LOST = "another entry's worktree path cannot be followed"
_GONE = f"{_LOST}: a folder on it is not there"
_ENTRIES = 200_000  # a lane folder with more entries is not walked to its end, and stays
_SECONDS = 20
_SLOW = f"worktree not searched to its end: too slow (over {_SECONDS} s)"
_JUNCTION = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT, which ``stat`` names on Windows only
_clock = time.monotonic
_OWNED = (("lane", _leaf), ("worktree", _leaf), ("branch", _branch))  # one target, one entry


class Outcome(NamedTuple):
    action: str  # one of ACTIONS
    reason: str


class _Job(NamedTuple):
    """One ``remove`` entry whose own fields are all checked."""
    path: Path
    worktree: str
    branch: str
    head: str


class Result(NamedTuple):
    acted: bool  # False: nothing was probed or removed
    reason: str
    outcomes: dict[str, Outcome]  # lane (or "#<index>") -> outcome, in plan order


def _refused(reason: str) -> Result:
    return Result(False, reason, {})


def _shas(value: object) -> list[str] | None:
    if not isinstance(value, (list, tuple)):
        return None
    items = list(cast("list[object]", value))
    return cast("list[str]", items) if all(_sha(s) for s in items) else None


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _junction(st: os.stat_result) -> bool:
    return getattr(st, "st_reparse_tag", 0) == _JUNCTION


def _linked(path: Path) -> str | None:
    """Why ``path`` is unusable (a link or reparse point in any component, or not a real
    directory), else None. lstat never follows a link; an lstat error is a doubt."""
    try:
        for part in itertools.chain((path,), path.parents):  # one at a time: a long path has many
            if _is_link(os.lstat(part)):
                return f"link in path: {part}"
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return "worktree is not a directory"
    except (OSError, ValueError) as exc:  # ValueError: a NUL in the path
        return f"path unreadable: {type(exc).__name__}"
    return None


def _identity(path: Path) -> tuple[int, int] | str:
    """Which folder is at ``path`` now, or why that cannot be read."""
    try:
        st = os.lstat(path)
    except (OSError, ValueError) as exc:
        return f"path unreadable: {type(exc).__name__}"
    if not st.st_ino:  # Windows gives 0 for a folder it may not open: that tells nothing
        return "path unreadable: no file number"
    return st.st_dev, st.st_ino


def _holds(taken_over: Callable[[str], object]) -> bool:
    try:
        return taken_over(GROUP) is True
    except Exception:  # noqa: BLE001 - an unreadable takeover record is a no
        return False


def _plain(value: object) -> bool:
    """An exact str that spells one local path from its drive root, the same to every reader."""
    if _root(value) is None:
        return False
    text = cast(str, value)
    if not Path(text).is_absolute() or ":" in text[2:] or "\0" in text:
        return False
    return not any(part.endswith((".", " ")) for part in Path(text).parts)  # Windows drops these


class _Named(NamedTuple):
    """What one entry, whatever its verdict or faults, says of its worktree."""
    worktree: object
    prunable: bool  # git itself says that the folder is gone


def _final(folder: tuple[int, int], other: str) -> str | None:
    """As ``_holds_it``, asked of the folder that opening ``other`` leads to and of its parents."""
    final = Path(os.path.realpath(other, strict=True))
    opened = os.stat(other)
    if not stat.S_ISDIR(opened.st_mode):
        return f"{_LOST}: it is not a folder"
    for part in itertools.chain((final,), final.parents):  # one at a time: a long path has many
        st = os.lstat(part)
        if not st.st_ino or (part is final and not os.path.samestat(st, opened)):
            return _LOST
        if (st.st_dev, st.st_ino) == folder:
            return _INSIDE
    return None


def _holds_it(folder: tuple[int, int], named: _Named) -> str | None:
    """Why ``folder`` may be on the way to the named worktree (or be it), else None."""
    other = named.worktree
    target = other
    try:
        for _ in range(_LINKS):
            if not _plain(target):
                return _NOT_PLAIN if target is other else _LOST
            at, *rest = Path(cast(str, target)).parts
            if os.path.realpath(at, strict=True).casefold() != at.casefold():
                return f"{_LOST}: its drive is an alias"  # of a folder or a share: subst, mapped
            for index, part in enumerate(rest, 1):
                at = os.path.join(at, part)
                try:
                    st = os.lstat(at)
                except FileNotFoundError:  # behind a link git's own word on the entry says nothing
                    sure = named.prunable and target is other and len(at) < _MAX_PATH
                    return None if sure else _GONE
                if (st.st_dev, st.st_ino) == folder:
                    return _INSIDE
                if not st.st_ino:
                    return _LOST
                if _is_link(st):
                    target = os.path.join(os.readlink(at).removeprefix("\\\\?\\"), *rest[index:])
                    break
            else:
                return _final(folder, cast(str, other))
    except (OSError, ValueError) as exc:
        return f"{_LOST}: {type(exc).__name__}"
    return _LOST


def _own(job: _Job, named: _Named) -> bool:
    """``named`` is ``job``'s own entry: no second entry can name the same worktree."""
    return type(named.worktree) is str and named.worktree == job.worktree


def _held(job: _Job, folder: tuple[int, int], named: list[_Named]) -> str | None:
    """Why ``job``'s folder may hold another worktree of the plan (``named``: one per entry), else None."""
    for other in named:
        if _own(job, other):
            continue
        if why := _holds_it(folder, other):
            return why
    return None


def _walk(root: Path) -> str | None:
    """Why another worktree or repository may live below ``root``, asked of the disk, else None."""
    start, count, waiting, at = _clock(), 0, [str(root)], str(root)
    below = len(at) + 1  # cut by hand: ``relpath`` raises on a device name such as ``nul``
    try:
        while waiting:
            at = waiting.pop()
            with os.scandir(at) as entries:
                for entry in entries:
                    count += 1
                    if count > _ENTRIES:
                        return f"worktree not searched to its end: too many entries (over {_ENTRIES})"
                    if _clock() - start > _SECONDS:
                        return _SLOW
                    st = entry.stat(follow_symlinks=False)
                    if entry.name.casefold() == ".git" and not (
                            at == str(root) and entry.name == ".git" and stat.S_ISREG(st.st_mode)):
                        return f"another worktree inside: {entry.path[below:]!r:.200}"
                    if not stat.S_ISDIR(st.st_mode) or _junction(st):
                        continue  # a file, or a link: what is behind it is not inside
                    # a cloud folder or the like: its listing may not tell all; and Windows drops a
                    # last dot or space, so the listing would be that of another folder
                    if _is_link(st) or entry.name.endswith((".", " ")):
                        return f"worktree cannot be listed: {entry.path[below:]!r:.200}"
                    waiting.append(entry.path)
            if _clock() - start > _SECONDS:  # an empty folder can be slow too
                return _SLOW
    except (OSError, ValueError) as exc:
        return f"worktree cannot be listed: {type(exc).__name__} at {at[below:] or '.'!r:.200}"
    return None


def _on_main(entry: Mapping[object, object]) -> str | None:
    """Why the plan's own proof does not put every branch commit on main, else None."""
    # a malformed on_main proves nothing, so every commit reads off main
    head, on_main, commits = entry["head"], set(_shas(entry["on_main"]) or ()), entry["commits"]
    if commits is None:
        return None if head in on_main else "not on main: head not proven and no commit list"
    listed = _shas(commits)
    if not listed or listed[-1] != head:
        return "not on main: commit list does not end at the head"
    off = [c for c in listed if c not in on_main]
    return f"not on main: {off[0][:12]} (+{len(off) - 1} more)" if off else None


def _probe(probe: Callable[[str, str], object], worktree: str, branch: str) -> dict[object, object] | str:
    """A copy of the probe's answer, or why it is unreadable (it is an outer boundary)."""
    try:
        got = probe(worktree, branch)
        found = dict(cast("Mapping[object, object]", got)) if isinstance(got, Mapping) else {}
    except Exception as exc:  # noqa: BLE001 - a failing probe is a doubt, never a yes
        return f"probe raised {type(exc).__name__}"
    if set(found) != _PROBE:
        return "probe unreadable: not a mapping with exactly clean, running, branch, head"
    if type(found["clean"]) is not bool or type(found["running"]) is not bool or not _sha(
            found["head"]) or type(found["branch"]) is not str:
        return "probe unreadable: wrong value types"
    return found


def _claims(rec: Mapping[object, object]) -> list[tuple[str, str]]:
    """(kind, canonical name) of what the entry names, whatever its verdict or other faults."""
    return [(kind, name) for kind, canon in _OWNED
            if isinstance(value := rec.get(kind), str) and (name := canon(value))]


def _checked(rec: Mapping[object, object], base: Path) -> _Job | Outcome:
    """Everything the entry alone can answer: no callback, no filesystem."""
    if set(rec) - {"prunable"} != _ENTRY or type(rec.get("prunable", False)) is not bool:
        return Outcome("refused", "malformed entry: not a mapping with exactly the entry keys")
    lane, verdict, worktree, branch = rec["lane"], rec["verdict"], rec["worktree"], rec["branch"]
    if not all(type(v) is str for v in (lane, verdict, worktree, branch)) or not _sha(rec["head"]):
        return Outcome("refused", "malformed entry: lane, verdict, worktree, branch, head types")
    lane, worktree, branch = cast(str, lane), cast(str, worktree), cast(str, branch)
    if not _LANE.fullmatch(lane):  # "..", "L1." or "L1::$DATA" name another folder than they spell
        return Outcome("refused", f"lane id not allowed: {lane!r:.80}")
    if verdict != "remove":
        return Outcome("kept", f"plan says {verdict}")
    if _protected(branch) or _bad_branch(branch):
        return Outcome("refused", f"protected or malformed branch: {branch!r}")
    path = Path(worktree)
    # exact name and parent: "l1" is another folder than "L1" where per-directory case sensitivity is on
    if _root(worktree) is None or path.name != lane or str(path.parent) != str(base):
        return Outcome("refused", f"not <worktrees>/{lane}: {worktree}")
    if why := _on_main(rec):
        return Outcome("kept", why)
    return _Job(path, worktree, branch, cast(str, rec["head"]))


def _one(job: _Job, named: list[_Named], taken_over: Callable[[str], object],
         probe: Callable[[str, str], object], remove: Callable[[str, str], object]) -> Outcome:
    """Re-check one entry against the live state just before its removal; any doubt keeps it."""
    if why := _linked(job.path):
        return Outcome("refused", why)
    folder, first = _identity(job.path), None
    if isinstance(folder, str):
        return Outcome("refused", folder)
    if why := _held(job, folder, named):
        return Outcome("refused", why)
    for _ in range(2):  # the second look, right before the removal, must read as the first
        found = _probe(probe, job.worktree, job.branch)
        if first is not None and found != first:
            return Outcome("refused", "changed between the probe and the removal")
        if isinstance(found, str):
            return Outcome("kept", found)
        if found["clean"] is not True:
            return Outcome("kept", "worktree is not clean")
        if found["running"] is not False:
            return Outcome("kept", "a running lane uses it")
        if found["branch"] != job.branch or found["head"] != job.head:
            return Outcome("kept", "state changed since the plan: branch or head moved")
        # again, as earlier removals and the probe take time; the second probe sees what changed meanwhile
        if first is None and not _holds(taken_over):
            return Outcome("kept", f"takeover lost: group {GROUP} check did not answer True")
        first = found
        # again, last: the disk may have changed meanwhile
        if why := _held(job, folder, named) or _linked(job.path):
            return Outcome("refused", why)
        if _identity(job.path) != folder:
            return Outcome("refused", "another folder is there now than before the probe")
    if why := _walk(job.path):  # the last look: the disk itself, not what git lists
        return Outcome("refused", why)
    if _identity(job.path) != folder:  # the walk takes time as well
        return Outcome("refused", "another folder is there now than before the probe")
    branch = "unclear"
    try:
        done = remove(job.worktree, job.branch)
        answer = f"returned {done if type(done) is bool else type(done).__name__}"
        if type(done) is bool:
            branch = "deleted" if done else "kept"
    except Exception as exc:  # noqa: BLE001 - a failed removal stops this entry only
        answer = f"raised {type(exc).__name__}"
    try:
        os.lstat(job.path)
    except FileNotFoundError:
        return Outcome("removed", f"folder gone, branch {branch}: remove {answer}")
    except OSError as exc:
        return Outcome("unclear", f"folder unreadable ({type(exc).__name__}): remove {answer}")
    return Outcome("kept", f"folder still there: remove {answer}")


def act(plan: object, taken_over: Callable[[str], object], probe: Callable[[str, str], object],
        remove: Callable[[str, str], object], *, worktrees: object) -> Result:
    """Remove the ``remove`` entries of ``plan`` one at a time, each re-checked just before.
    Does nothing unless ``taken_over("R21")`` is exactly True, asked first and before each removal.
    Never raises."""
    try:
        return _act(plan, taken_over, probe, remove, worktrees=worktrees)
    except Exception as exc:  # noqa: BLE001 - last net: typed refusal, never a crash
        return _refused(f"input raised {type(exc).__name__}")


def _act(plan: object, taken_over: Callable[[str], object], probe: Callable[[str, str], object],
         remove: Callable[[str, str], object], *, worktrees: object) -> Result:
    if not _holds(taken_over):
        return _refused(f"not taken over: group {GROUP} check did not answer True")
    if not isinstance(plan, (list, tuple)):
        return _refused("plan is not a list of entries")
    # the planner's rule also accepts "\wts", which hangs on the current drive
    if _root(worktrees) is None or not Path(cast(str, worktrees)).is_absolute():
        return _refused("worktrees is not an absolute folder")
    base, claimed = Path(cast(str, worktrees)), set[tuple[str, str]]()
    named: list[_Named] = []
    jobs: dict[str, _Job | Outcome] = {}
    for index, entry in enumerate(list(cast("list[object]", plan))):
        key = f"#{index}"  # never a lane id: _LANE has no "#"
        try:
            rec = dict(cast("Mapping[object, object]", entry)) if isinstance(entry, Mapping) else {}
            for claim in _claims(rec):
                if claim in claimed:
                    return _refused(f"{claim[0]} named by two entries: {claim[1]!r:.80}")
                claimed.add(claim)
            named.append(_Named(rec.get("worktree"), rec.get("prunable") is True))
            lane = rec.get("lane")
            if type(lane) is str and _LANE.fullmatch(lane):
                key = lane
            jobs[key] = _checked(rec, base)
        except Exception as exc:  # noqa: BLE001 - one hostile entry never erases the record of the others
            named.append(_Named(None, False))  # its worktree may not have been read
            jobs[key] = Outcome("kept", f"check raised {type(exc).__name__}")
    out: dict[str, Outcome] = {}
    for key, job in jobs.items():
        try:
            if isinstance(job, Outcome):
                out[key] = job
                continue
            out[key] = _one(job, named, taken_over, probe, remove)
            if out[key].action == "removed":  # gone by our own hand: no doubt for the later entries
                named = [n for n in named if not _own(job, n)]
        except Exception as exc:  # noqa: BLE001 - after a remove nothing may lose the record or say "kept"
            out[key] = Outcome("unclear", f"check raised {type(exc).__name__}")
    return Result(True, f"group {GROUP} taken over", out)
