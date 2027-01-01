"""The child process behind "Başlat" on a row that has no brief yet: one dialog turn, or its plan card's text."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from jarvis import contract_dialog, memory, work_brief_store, work_contract, work_intake
from jarvis.core import AgentCore, RunState
from jarvis.registry import ToolRegistry
from jarvis.work_plan import Plan, Refusal

_TURN = ("--item", "--folder")  # then the three flags of contract_dialog
_TEXT = ("--text-of", "--plan-hash", "--db", "--brief", "--report")


def open_core(db):
    return AgentCore(ToolRegistry(), memory.for_job_child(memory.SQLiteMemoryStore(db)))


def _no_plan(context):
    return Refusal("intake_plans", "the intake child makes the one plan of the row, after the dialog")


def _models():
    """The real slot model, or None when its program is not installed."""
    from jarvis import brain_runtime, work_plan_model

    try:  # the brain's own lookup of the program
        command = getattr(brain_runtime.production_config({}, Path.cwd()), "command", None)
    except Exception:  # noqa: BLE001 - a broken lookup is no program
        return None
    runner = work_intake._Runner(4 * (work_plan_model.MAX_OUTPUT_CHARS + 1))
    return (lambda kind, context: work_plan_model.propose(kind, context, runner=runner, command=command)) if command else None


def _keep(item, folder, db, request, at):
    """An approved brief goes to the row's file; its clarify run is closed: the intake child makes the row's own run."""
    core = open_core(db)
    found = core._clarify_active(request["conversation_id"], request["boot_id"])
    if found is None or found[1].confirmed_turn is None:
        return
    run, state = found
    if work_intake._real_target(state.brief.target_location) is not None:  # else the intake refuses it for good
        work_brief_store.write_brief(folder, item, state.brief, state.readback.brief_hash)
    core.advance_project_run(run.run_id, RunState.CANCELLED, boot_id=request["boot_id"], at=at)


def _card_text(run, plan_hash, db, brief_path):
    if not Path(db).is_file():
        return "no_db", {}  # never create a ledger
    with open(db, "rb") as held:  # on Windows nobody can remove or rename the ledger while it is open
        if not os.fstat(held.fileno()).st_size:
            return "no_db", {}  # an empty file is no ledger: opening it would make one
        core = open_core(db)
        plan = Plan.from_dict(work_intake._planning(core, run).get("plan"))
    brief = work_intake._read_brief(brief_path)
    if plan.plan_hash != plan_hash:  # without a brief contract_text refuses
        return "no_text", {}
    text = work_contract.contract_text(brief, plan)
    return ("text", {"run": run, "plan_hash": plan_hash, "text": text}) if type(text) is str else ("no_text", {})


def main(argv, *, propose=None, now=lambda: datetime.now(timezone.utc)):
    """0 when the turn was answered or the text was reported. Never raises."""
    if tuple(argv[0:10:2]) == _TEXT and len(argv) == 10:
        try:
            end, facts = _card_text(*argv[1:8:2])
        except Exception:  # noqa: BLE001 - the report says how it ended
            end, facts = "failed", {}
        return 0 if work_intake._report(argv[9], end, facts) and end == "text" else 1
    if tuple(argv[0:4:2]) != _TURN or len(argv) != 10:
        return 2
    rest = argv[4:]
    return contract_dialog.main(rest, open_core=open_core, propose=propose or _models(), plan_model=_no_plan, now=now,
                                keep=lambda request, at: _keep(argv[1], argv[3], rest[1], request, at))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
