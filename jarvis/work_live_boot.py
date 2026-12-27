"""AC2LIVEGIVE1: what a live run needs at the start of a process, for one run at a time.

``boot_ports`` gives the three callables that ``work_driver`` asks for before a step starts, in the
shapes of ``n6_boot``. A step is cut when its last ledger event says that it still ran and no later
row of the step says how it ended. The scan reports a cut step of this run once; ``boot_record``
writes that its outcome is unknown; ``boot_resume`` always refuses. The driver may then start a new
session for a step that is still pending; the cut session itself is never continued.

``small_job_budget`` gives the budget of a run whose plan is small. The intake makes every run large,
because only a large run may wait for a card, so the size in the ledger does not say this.

Nothing here starts a process, takes a lease or ends a step.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from jarvis.memory import SQLiteMemoryStore
from jarvis.n6_boot import UNKNOWN_OUTCOME, Action, Item, Report
from jarvis.work_controls import Budget, budget_for
from jarvis.work_ledger import (
    EventKind, StepState, WorkEvent, WorkLedgerError, event_payload_json, step_key)
from jarvis.work_plan import Plan, Refusal, classify

_OPEN = (StepState.RUNNING.value, StepState.ACCEPTING.value)


class BootRefused(RuntimeError):
    """A boot port did nothing; ``code`` names why. Raised, because ``n6_boot.act`` drops results."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, eq=False)
class _Cut(Item):
    """An item of the scan, equal to the plain one, that knows the event where its step was cut."""

    cut_seq: int = 0

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Item) and (
            (self.kind, self.ref, self.action, self.reason, self.sha)
            == (other.kind, other.ref, other.action, other.reason, other.sha))

    __hash__ = Item.__hash__


def _now(clock: Callable[[], datetime]) -> datetime:
    now: object = clock()
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise BootRefused("clock_invalid")
    return now


def _cuts(memory: SQLiteMemoryStore, run_id: str) -> dict[str, tuple[int, bool]]:
    """Step key -> (seq of the event where it was cut, whether that is recorded), for this run only."""
    last: dict[str, tuple[int, object, object]] = {}
    recorded: set[tuple[str, object]] = set()
    for event in memory.work_events(run_id):
        if event.step_key is None:
            continue
        payload = json.loads(event.payload_json)
        if event.kind is EventKind.STEP_STATE:
            last[event.step_key] = (event.seq, payload.get("state"), payload.get("attempt"))
        elif event.kind is EventKind.INTERRUPTED:
            if type(payload.get("cut_seq")) is int:
                recorded.add((event.step_key, payload["cut_seq"]))
    # The row is saved when a drive returns: an accepting row equal to the event is a wait, not a cut.
    saved = {step.key: (step.state.value, step.attempt) for step in memory.work_steps(run_id)}
    return {key: (seq, (key, seq) in recorded) for key, (seq, state, attempt) in last.items()
            if state in _OPEN and key in saved
            and not (state == StepState.ACCEPTING.value and saved[key] == (state, attempt))}


def boot_ports(memory: SQLiteMemoryStore, run_id: str, *, boot_id: str, lease_path: Path,
               clock: Callable[[], datetime]) -> dict[str, Callable[..., object]]:
    """``boot_scan``, ``boot_record`` and ``boot_resume`` of ``run_id``, by the names of the driver."""
    try:
        step_key(run_id, 1, "run")  # the ledger's own check of the id
    except WorkLedgerError as exc:
        raise BootRefused("run_id_invalid") from exc

    def boot_scan() -> Report:
        now = _now(clock)
        items = tuple(_Cut("slice", key, Action.ATTENTION, UNKNOWN_OUTCOME, cut_seq=seq)
                      for key, (seq, recorded) in _cuts(memory, run_id).items() if not recorded)
        return Report(boot_id, "", None, items, lease_path, now.timestamp())

    def boot_record(item: Item) -> None:
        given: object = item
        if not isinstance(given, Item) or type(given.ref) is not str or given.kind != "slice":
            raise BootRefused("not_a_cut_step_of_this_run")
        cut = _cuts(memory, run_id).get(given.ref)
        # The step may have been started and cut again since the scan: that session is not this item.
        if cut is None or (isinstance(given, _Cut) and given.cut_seq != cut[0]):
            raise BootRefused("not_a_cut_step_of_this_run")
        cut_seq, recorded = cut
        if recorded:
            return
        payload = event_payload_json({"outcome": "unknown", "cut_seq": cut_seq, "boot_id": boot_id})
        memory.append_work_event(
            WorkEvent(run_id, memory.work_events(run_id)[-1].seq + 1, EventKind.INTERRUPTED, _now(clock),
                      step_key=item.ref, payload_json=payload),
            idempotency_key=f"boot-cut:{run_id}:{item.ref}:{cut_seq}")

    def boot_resume(_item: Item) -> None:
        raise BootRefused("cut_session_is_not_continued")

    return {"boot_scan": boot_scan, "boot_record": boot_record, "boot_resume": boot_resume}


def small_job_budget(plan: Plan, facts: dict[str, object]) -> Budget | Refusal:
    """The ``large_budget`` of a run whose plan is small: the small envelope, cut to the plan's caps.

    ``facts`` are the facts of ``work_planner.brief_facts`` as they stood at the intake. Read again
    after the run made its folder, they say that the project exists, and the plan is no longer small."""
    given: object = plan
    if not isinstance(given, Plan):
        return Refusal("plan_invalid", "not a Plan")
    size, reasons = classify(facts, plan)
    if size != "small":  # until AC2LIVEBUDGET1
        return Refusal("too_large", f"{size}: {', '.join(reasons)}")
    small, caps = budget_for("small", model_calls=plan.budgets.model_calls), plan.budgets
    return Budget(min(small.sessions, caps.worker_sessions),
                  min(small.wall_seconds, caps.wall_clock_seconds), small.model_calls)
