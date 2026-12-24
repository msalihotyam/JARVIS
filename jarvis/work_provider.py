"""AC2PROV1: the production project drive and slice steps for one work child.

work_proc.main takes both: project_drive() makes the mapping AgentCore.drive_project_step
asks for before each slice, slice_steps() makes one step per slice in plan order. Nothing
is started here and no worker, reviewer or stage manager is built: the caller passes them
in through ``deps``. Bad input is a Refused; core and work_proc both refuse one.
"""
from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from functools import partial
from pathlib import PurePath
from typing import Any

from jarvis.contracts import RunStatus
from jarvis.job_registry import Refused
from jarvis.n6_lease import Lease
from jarvis.work_controls import Budget, Usage
from jarvis.work_regress import TestResult
from jarvis.write_stage import StageManager

_CALLABLE_PORTS = ("fixture_hash", "review", "worker", "route", "task", "budget_exhausted", "needs_input",
                   "verify_cwd", "link_rescan", "run_check")


class SliceNotAccepted(RuntimeError):
    """A slice did not end accepted; work_proc ignores a step's return value, so the step must raise."""


def _checks_ok(value: object) -> bool:
    """A non-empty argv of strings per check; a bare string would split into characters."""
    return isinstance(value, (list, tuple)) and all(
        isinstance(argv, (list, tuple)) and argv and all(type(part) is str for part in argv) for argv in value)


_PORT_TYPES: dict[str, Callable[[Any], bool]] = {
    "manager": lambda value: isinstance(value, StageManager),
    # fspath: a PathLike may stand for bytes, which Path() takes no more than bytes itself
    "target": lambda value: isinstance(value, (str, os.PathLike)) and isinstance(os.fspath(value), str),
    "checks": _checks_ok,
    "base_result": lambda value: isinstance(value, TestResult),
    "locked_fixture_hash": lambda value: type(value) is str,
    "binary_targets": lambda value: (isinstance(value, (list, tuple, set, frozenset))
                                     and all(type(item) is str for item in value)),
    **dict.fromkeys(_CALLABLE_PORTS, callable),
}


def project_drive(*, boot_id: str, clock: Callable[[], datetime], lease: timedelta,
                  granted_targets: object, usage: Callable[[str], Usage],
                  quota_available: Callable[[], bool], deps: Callable[[str, Any], Mapping[str, object]],
                  large_budget: Budget | None = None,
                  held: Mapping[str, object] | None = None) -> Callable[[str, Any], object] | Refused:
    """The value for AgentCore.project_drive.

    granted_targets is the operator's grant and never derived from the plan. usage, quota
    and deps are asked again for every slice. deps returns the build_ports arguments that
    core does not supply itself; core refuses a missing one or a target outside the grant,
    and one of the wrong type is refused here, before the run moves on.
    held is the mapping work_proc.main keeps its driver lease in: the ports then check and
    renew that lease around every write.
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
            # work_proc already holds <lease_dir>/<run_id>.json, so the ports' own claim of it would always
            # fail; that lease comes only through ``held``.
            for name in ("lease_dir", "held_lease"):
                if name in provided:
                    return Refused(name)
            for name, right in _PORT_TYPES.items():
                if name in provided and not right(provided[name]):
                    return Refused(f"port_type: {name}")
            if held is not None:
                lease_dir, held_lease = held["lease_dir"], held["held_lease"]
                # build_ports refuses these too, but only after the run has moved; a None would drop the lease check.
                if not isinstance(lease_dir, PurePath):
                    return Refused("held: lease_dir")
                if not isinstance(held_lease, Lease):
                    return Refused("held: held_lease")
                provided.update(lease_dir=lease_dir, held_lease=held_lease)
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


# json_valid first: json_extract raises on a broken row, which may belong to another run.
_RUN_TASKS = """SELECT id, session_id FROM tasks WHERE CASE WHEN json_valid(state_json)
    THEN json_extract(state_json, '$.preferences.project_run') END = ?"""


def slice_steps(session_id: str | None = None) -> Callable[[Any, str], tuple[Callable[[], None], ...] | Refused]:
    """The ``steps`` argument of work_proc.main, for the session that holds the run's slice tasks.

    None takes each task in the session it is stored under: a run id names one run whatever the session.
    It uses the tasks create_project_slice_tasks stored and never makes new ones. A ledger
    step without exactly one task refuses the run: an empty or partial tuple would end "done".
    """
    def steps(core: Any, run_id: str) -> tuple[Callable[[], None], ...] | Refused:
        try:
            ordinals = [step.ordinal for step in core.memory.work_steps(run_id)]
            found = []
            with core.memory._connection() as connection:
                rows = connection.execute(_RUN_TASKS, (run_id,)).fetchall()
            for task_id, owner in rows:
                task = core.memory.load_task(task_id)
                if task.capability != "project_slice" or (session_id is not None and owner != session_id):
                    continue
                ordinal = task.preferences.get("project_step")
                if type(ordinal) is not int:  # True and 1.0 both equal 1
                    return Refused("slice_tasks")
                found.append((ordinal, task_id, owner))
            found.sort()
        except Exception as exc:
            return Refused(f"slice_tasks: {type(exc).__name__}")
        if not ordinals or [ordinal for ordinal, _, _ in found] != ordinals:
            return Refused("slice_tasks")
        return tuple(partial(_drive_slice, core, owner, task_id) for _, task_id, owner in found)

    return steps
