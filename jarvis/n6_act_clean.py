# pyright: strict
"""N6ACTCLEAN1: R21 act step. Removes exactly the finished lane worktrees a plan names, NOT wired.

Nothing in scripts/ or jarvis/ calls this yet. ``act`` does nothing unless the injected
``taken_over`` check answers exactly ``True`` for group ``R21`` (fail closed). It never runs
git itself: the caller injects ``probe(worktree, branch)`` (the live state, read just before
each removal) and ``remove(worktree, branch)`` (``git worktree remove`` without ``--force``,
then ``git branch -d``, never ``-D``; ``True`` only when both worked, ``False`` when one did
not). No file is read or written here; the only filesystem touch is ``os.lstat`` on the path
components (link check) and on the worktree after its removal.

Plan entry (exact keys): ``lane``, ``verdict`` (only ``remove`` acts), ``worktree``, ``branch``,
``head`` (40 hex), ``commits`` (None, or the branch commits oldest first ending at ``head``)
and ``on_main`` (the shas the plan proved on main, picks already resolved by the planner).
After the takeover answer and before the first probe every entry is read once into plain checked
values, so no callback can change what was checked. A lane, worktree or branch named by two
entries (whatever their verdicts, compared as the planner's one-owner check does) refuses the
whole plan; a lane id that ``n6_cleanup._LANE`` does not fully match is recorded as ``#<index>``.
An entry whose folder holds another entry's worktree is refused: git calls it clean (the inner
one is ignored) and deletes both. One that no entry names is not seen here, so ``probe`` must
answer ``clean`` False when any other worktree lies inside.
Each ``remove`` entry must hold: branch not protected and well formed; worktree directly under
the ``worktrees`` folder (absolute, by the planner's root rule; spelled exactly as given here) and
named exactly as the lane; on main by the plan's own proof; and, one at a time just before its
removal: an existing directory with no link or reparse point in any path component; the probe says
clean, not running, same branch and head. Any doubt keeps the worktree and records why.

The outcome of a removal is what is on the disk, not what ``remove`` answered (``git branch -d``
refuses a cherry-picked branch after its folder is gone): folder gone is ``removed`` and the
reason says what is known of the branch, folder still there is ``kept`` (it may be partly
emptied), anything else is ``unclear``. A failed removal stops that entry only.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple, cast

from jarvis.n6_cleanup import (  # pyright: ignore[reportPrivateUsage]
    _LANE, _bad_branch, _branch, _leaf, _protected, _root, _sha)

GROUP = "R21"
ACTIONS = ("removed", "kept", "refused", "unclear")
_ENTRY = frozenset({"lane", "verdict", "worktree", "branch", "head", "commits", "on_main"})
_PROBE = frozenset({"clean", "running", "branch", "head"})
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


def _linked(path: Path) -> str | None:
    """Why ``path`` is unusable (a link or reparse point in any component, or not a real
    directory), else None. lstat never follows a link; an lstat error is a doubt."""
    try:
        for part in (path, *path.parents):
            st = os.lstat(part)
            if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return f"link in path: {part}"
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return "worktree is not a directory"
    except (OSError, ValueError) as exc:  # ValueError: a NUL in the path
        return f"path unreadable: {type(exc).__name__}"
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
    if set(rec) != _ENTRY:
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


def _one(job: _Job, probe: Callable[[str, str], object], remove: Callable[[str, str], object]) -> Outcome:
    """Re-check one entry against the live state just before its removal; any doubt keeps it."""
    if why := _linked(job.path):
        return Outcome("refused", why)
    found = _probe(probe, job.worktree, job.branch)
    if isinstance(found, str):
        return Outcome("kept", found)
    if found["clean"] is not True:
        return Outcome("kept", "worktree is not clean")
    if found["running"] is not False:
        return Outcome("kept", "a running lane uses it")
    if found["branch"] != job.branch or found["head"] != job.head:
        return Outcome("kept", "state changed since the plan: branch or head moved")
    if why := _linked(job.path):  # again: the probe takes time, the folder may have been swapped
        return Outcome("refused", why)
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
    Does nothing unless ``taken_over("R21")`` is exactly True. Never raises."""
    try:
        return _act(plan, taken_over, probe, remove, worktrees=worktrees)
    except Exception as exc:  # noqa: BLE001 - last net: typed refusal, never a crash
        return _refused(f"input raised {type(exc).__name__}")


def _act(plan: object, taken_over: Callable[[str], object], probe: Callable[[str, str], object],
         remove: Callable[[str, str], object], *, worktrees: object) -> Result:
    try:
        yes = taken_over(GROUP)
    except Exception:  # noqa: BLE001 - an unreadable takeover record is a no
        yes = None
    if yes is not True:
        return _refused(f"not taken over: group {GROUP} check did not answer True")
    if not isinstance(plan, (list, tuple)):
        return _refused("plan is not a list of entries")
    # the planner's rule also accepts "\wts", which hangs on the current drive
    if _root(worktrees) is None or not Path(cast(str, worktrees)).is_absolute():
        return _refused("worktrees is not an absolute folder")
    base, claimed = Path(cast(str, worktrees)), set[tuple[str, str]]()
    holders: set[str] = set()  # names of the folders that some entry's worktree lies inside
    above = {base, *base.parents}  # every lane's folder is below these, so none of them is a lane's
    jobs: dict[str, _Job | Outcome] = {}
    for index, entry in enumerate(list(cast("list[object]", plan))):
        key = f"#{index}"  # never a lane id: _LANE has no "#"
        try:
            rec = dict(cast("Mapping[object, object]", entry)) if isinstance(entry, Mapping) else {}
            for claim in _claims(rec):
                if claim in claimed:
                    return _refused(f"{claim[0]} named by two entries: {claim[1]!r:.80}")
                claimed.add(claim)
            if isinstance(worktree := rec.get("worktree"), str):
                holders.update(_leaf(str(folder)) for folder in Path(worktree).parents if folder not in above)
            lane = rec.get("lane")
            if type(lane) is str and _LANE.fullmatch(lane):
                key = lane
            jobs[key] = _checked(rec, base)
        except Exception as exc:  # noqa: BLE001 - one hostile entry never erases the record of the others
            jobs[key] = Outcome("kept", f"check raised {type(exc).__name__}")
    out: dict[str, Outcome] = {}
    for key, job in jobs.items():
        if isinstance(job, _Job) and _leaf(job.worktree) in holders:  # git would delete both, exit 0
            out[key] = Outcome("refused", "another entry's worktree is inside it")
            continue
        try:
            out[key] = job if isinstance(job, Outcome) else _one(job, probe, remove)
        except Exception as exc:  # noqa: BLE001 - after a remove nothing may lose the record or say "kept"
            out[key] = Outcome("unclear", f"check raised {type(exc).__name__}")
    return Result(True, f"group {GROUP} taken over", out)
