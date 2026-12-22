# pyright: strict
"""N6ACTCLEAN1: R21 act step. Removes exactly the finished lane worktrees a plan names, NOT wired.

Nothing in scripts/ or jarvis/ calls this yet. ``act`` does nothing unless the injected
``taken_over`` check answers exactly ``True`` for group ``R21`` (fail closed). It never runs
git itself: the caller injects ``probe(worktree, branch)`` (the live state, read just before
each removal) and ``remove(worktree, branch)`` (``git worktree remove`` without ``--force``,
then ``git branch -d``, never ``-D``; ``True`` only on success). No file is read or written
here; the only filesystem touch is ``os.lstat`` on the path components (link check).

Plan entry (exact keys): ``lane``, ``verdict`` (only ``remove`` acts), ``worktree``, ``branch``,
``head`` (40 hex), ``commits`` (None, or the branch commits oldest first ending at ``head``)
and ``on_main`` (the shas the plan proved on main, picks already resolved by the planner).
Each entry is copied when its turn comes, so its own probe cannot change what was checked; a
lane id that ``n6_cleanup._LANE`` does not fully match is refused and recorded as ``#<index>``.
Each ``remove`` entry, one at a time and just before its removal, must still hold: branch not
protected and well formed; worktree directly under the absolute ``worktrees`` folder and named
after the lane; an existing directory with no link or reparse point in any path component;
on main by the plan's own proof; the probe says clean, not running, same branch and head.
Any doubt keeps the worktree and records why; a failed removal stops that entry only.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, cast

from jarvis.n6_cleanup import _LANE, _bad_branch, _protected, _sha  # pyright: ignore[reportPrivateUsage]

GROUP = "R21"
ACTIONS = ("removed", "kept", "refused")
_ENTRY = frozenset({"lane", "verdict", "worktree", "branch", "head", "commits", "on_main"})
_PROBE = frozenset({"clean", "running", "branch", "head"})


class Outcome(NamedTuple):
    action: str  # one of ACTIONS
    reason: str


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
    except OSError as exc:
        return f"path unreadable: {type(exc).__name__}"
    return None


def _on_main(entry: Mapping[str, object]) -> str | None:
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


def _probe(probe: object, worktree: str, branch: str) -> Mapping[str, object] | str:
    """The probe's answer, or why it is unreadable (it is an outer boundary)."""
    try:
        got = cast("object", probe(worktree, branch)) if callable(probe) else None
    except Exception as exc:  # noqa: BLE001 - a failing probe is a doubt, never a yes
        return f"probe raised {type(exc).__name__}"
    if not isinstance(got, Mapping) or set(cast("Mapping[object, object]", got)) != _PROBE:
        return "probe unreadable: not a mapping with exactly clean, running, branch, head"
    found = cast("Mapping[str, object]", got)
    if type(found["clean"]) is not bool or type(found["running"]) is not bool or not _sha(
            found["head"]) or type(found["branch"]) is not str:
        return "probe unreadable: wrong value types"
    return found


def _one(entry: object, base: Path, probe: object, remove: object) -> Outcome:
    """Re-check one plan entry just before its removal; any doubt keeps it."""
    if not isinstance(entry, Mapping) or set(cast("Mapping[object, object]", entry)) != _ENTRY:
        return Outcome("refused", "malformed entry: not a mapping with exactly the entry keys")
    rec = cast("Mapping[str, object]", entry)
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
    if os.path.normcase(str(path.parent)) != os.path.normcase(str(base)) or (
            os.path.normcase(path.name) != os.path.normcase(lane)):
        return Outcome("refused", f"not <worktrees>/{lane}: {worktree}")
    if why := _linked(path):
        return Outcome("refused", why)
    if why := _on_main(rec):
        return Outcome("kept", why)
    found = _probe(probe, worktree, branch)
    if isinstance(found, str):
        return Outcome("kept", found)
    if found["clean"] is not True:
        return Outcome("kept", "worktree is not clean")
    if found["running"] is not False:
        return Outcome("kept", "a running lane uses it")
    if found["branch"] != branch or found["head"] != rec["head"]:
        return Outcome("kept", "state changed since the plan: branch or head moved")
    if why := _linked(path):  # again: the probe takes time, the folder may have been swapped
        return Outcome("refused", why)
    try:
        done = cast("object", remove(worktree, branch)) if callable(remove) else None
    except Exception as exc:  # noqa: BLE001 - a failed removal stops this entry only
        return Outcome("kept", f"remove failed: raised {type(exc).__name__}")
    return Outcome("removed", "re-checked and removed") if done is True else Outcome(
        "kept", f"remove failed: returned {done!r:.40}")


def act(plan: object, taken_over: object, probe: object, remove: object, *,
        worktrees: object) -> Result:
    """Remove the ``remove`` entries of ``plan`` one at a time, each re-checked just before.
    Does nothing unless ``taken_over("R21")`` is exactly True. Never raises."""
    try:
        return _act(plan, taken_over, probe, remove, worktrees=worktrees)
    except Exception as exc:  # noqa: BLE001 - last net: typed refusal, never a crash
        return _refused(f"input raised {type(exc).__name__}")


def _act(plan: object, taken_over: object, probe: object, remove: object, *,
         worktrees: object) -> Result:
    try:
        yes = cast("object", taken_over(GROUP)) if callable(taken_over) else None
    except Exception:  # noqa: BLE001 - an unreadable takeover record is a no
        yes = None
    if yes is not True:
        return _refused(f"not taken over: group {GROUP} check did not answer True")
    if not isinstance(plan, (list, tuple)):
        return _refused("plan is not a list of entries")
    if type(worktrees) is not str or not Path(worktrees).is_absolute():
        return _refused("worktrees is not an absolute folder")
    base, out = Path(worktrees), dict[str, Outcome]()
    for index, entry in enumerate(list(cast("list[object]", plan))):
        key = f"#{index}"  # never a lane id: _LANE has no "#"
        try:
            if isinstance(entry, Mapping):
                entry = dict(cast("Mapping[object, object]", entry))
                lane = entry.get("lane")
                if type(lane) is str and _LANE.fullmatch(lane) and lane not in out:
                    key = lane
            out[key] = _one(entry, base, probe, remove)
        except Exception as exc:  # noqa: BLE001 - one hostile entry never erases the record of the others
            out[key] = Outcome("kept", f"check raised {type(exc).__name__}")
    return Result(True, f"group {GROUP} taken over", out)
