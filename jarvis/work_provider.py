"""AC2PROV1: the production project drive and slice steps for one work child.

work_proc.main takes both: project_drive() makes the mapping AgentCore.drive_project_step
asks for before each slice, slice_steps() makes one step per slice in plan order. Nothing
is started here and no worker, reviewer or stage manager is built: the caller passes them
in through ``deps``. Bad input is a Refused; core and work_proc both refuse one.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from jarvis.contracts import VISIBILITY_MAX_LIMIT, RunStatus
from jarvis.job_registry import Refused
from jarvis.work_controls import Budget, Usage


class SliceNotAccepted(RuntimeError):
    """A slice did not end accepted; work_proc ignores a step's return value, so the step must raise."""


def project_drive(*, boot_id: str, clock: Callable[[], datetime], lease: timedelta,
                  granted_targets: object, usage: Callable[[str], Usage],
                  quota_available: Callable[[], bool], deps: Callable[[str, Any], Mapping[str, object]],
                  large_budget: Budget | None = None) -> Callable[[str, Any], object] | Refused:
    """The value for AgentCore.project_drive.

    granted_targets is the operator's grant and never derived from the plan. usage, quota
    and deps are asked again for every slice. deps returns the build_ports arguments that
    core does not supply itself; core refuses a missing one or a target outside the grant.
    """
    # A bare string would split into characters; an empty grant reaches nothing.
    grant = tuple(granted_targets) if isinstance(granted_targets, (list, tuple, set, frozenset)) else ()
    if not grant or not all(type(item) is str and item.strip() for item in grant):
        return Refused("granted_targets")

    def drive(run_id: str, step: Any) -> object:
        try:
            provided = dict(deps(run_id, step))
            now = clock()
            if now.utcoffset() is None:
                return Refused("naive_clock")
            # work_proc already holds <lease_dir>/<run_id>.json, so the ports' own claim of it would always fail.
            if "lease_dir" in provided:
                return Refused("lease_dir")
            # Last, so deps can never replace the grant, the budget inputs or the boot.
            provided.update(boot_id=boot_id, now=now, clock=clock, lease=lease, granted_targets=grant,
                            usage=usage(run_id), quota_available=quota_available(), large_budget=large_budget)
            return provided
        except Exception as exc:
            return Refused(f"deps: {type(exc).__name__}")

    return drive


def _drive_slice(core: Any, session_id: str, task_id: str) -> None:
    run = core.resume(session_id, task_id)
    if run.status is not RunStatus.COMPLETED:
        raise SliceNotAccepted(run.result.summary if run.result else run.status.value)


def slice_steps(session_id: str) -> Callable[[Any, str], tuple[Callable[[], None], ...] | Refused]:
    """The ``steps`` argument of work_proc.main, for the session that holds the run's slice tasks.

    It uses the tasks create_project_slice_tasks stored and never makes new ones. A ledger
    step without exactly one task refuses the run: an empty or partial tuple would end "done".
    """
    def steps(core: Any, run_id: str) -> tuple[Callable[[], None], ...] | Refused:
        try:
            ordinals = [step.ordinal for step in core.memory.work_steps(run_id)]
            found = []
            # shortcut: sees the session's newest VISIBILITY_MAX_LIMIT tasks and refuses if a slice is not
            # among them; look tasks up by run id when a session can outgrow that.
            for summary in core.memory.list_tasks(session_id, VISIBILITY_MAX_LIMIT):
                if summary.capability != "project_slice":
                    continue
                task = core.memory.load_task(summary.id)
                if task.preferences.get("project_run") == run_id:
                    found.append((task.preferences.get("project_step"), task.id))
            found.sort()
        except Exception as exc:
            return Refused(f"slice_tasks: {type(exc).__name__}")
        if not ordinals or [ordinal for ordinal, _ in found] != ordinals:
            return Refused("slice_tasks")
        return tuple(partial(_drive_slice, core, session_id, task_id) for _, task_id in found)

    return steps
