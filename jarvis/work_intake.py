"""AC2INTAKE1: one remaining-work item becomes a project run that awaits its plan card, and the
approved plan becomes a building run with its slice tasks.

Meant to run as its own job-object process, like work_proc: the service never imports it, so it
never opens the ledger and a crash here stays outside it. Nothing launches it yet. Two modes:

  intake   brief -> plan (the injected plan model) -> run in awaiting_approval. Never approves.
  approve  the plan hash the operator saw -> building -> one task per slice, exactly once. The
           launcher passes this only for the operator's own approval of the shown plan.

Only the exit code and one small JSON report line go back. The only end a caller may enqueue is
"building"; every other end, or no report at all, means "do not start this run".
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis import clarify, work_planner
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_ledger import RunSize, RunState, WorkLedgerError
from jarvis.work_plan import Plan

GOOD_ENDS = ("awaiting_approval", "building")
ENDS = GOOD_ENDS + (
    "bad_args", "no_model", "no_db", "already_taken", "bad_brief", "no_target", "plan_failed",
    "plan_expired", "ledger_refused", "unknown_run", "approval_refused", "tasks_incomplete", "failed")
BRIEF_CAP = 64 * 1024  # bytes of brief JSON
APPROVAL_TTL_S = 86_400  # as long as the core's read-back approval; the plan's own expiry can shorten it
_HEX16 = re.compile(r"[0-9a-f]{16}", re.ASCII)
_VALUES = {  # closed patterns for every value that is not a path
    "--item": _HEX16,
    "--boot": _HEX16,
    "--run": re.compile(r"item-[0-9a-f]{16}", re.ASCII),
    "--plan-hash": re.compile(r"[0-9a-f]{64}", re.ASCII),
}
_COMMON = ("--mode", "--db", "--boot", "--report")
_FLAGS = {"intake": frozenset(_COMMON + ("--item", "--brief")),
          "approve": frozenset(_COMMON + ("--run", "--plan-hash"))}


def _utc_now():
    return datetime.now(timezone.utc)


def _pairs(argv):
    """{flag: value} when argv is exactly one known flag set with non-empty values, else None."""
    if type(argv) is not list or not all(type(a) is str for a in argv):
        return None
    pairs = dict(zip(argv[0::2], argv[1::2]))
    flags = _FLAGS.get(pairs.get("--mode"))
    if len(pairs) * 2 != len(argv) or set(pairs) != flags:
        return None
    if any(not v or "\x00" in v for v in pairs.values()) or not pairs["--report"].endswith(".json"):
        return None
    return pairs


def _report(path, end, facts):
    """One ASCII JSON line written whole (temp file then replace); False when it cannot be."""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes((json.dumps({"end": end, **facts}, ensure_ascii=True) + "\n").encode("ascii"))
        os.replace(tmp, target)
        return True
    except Exception:  # noqa: BLE001 - whatever stops the write, the exit code says it
        return False


def main(argv, *, plan_model=None, clock=_utc_now):
    """0 for a reported good end, 1 for any other end, 2 when argv has no trusted report path.
    Never raises."""
    pairs = _pairs(argv)
    if pairs is None:
        return 2
    facts = {}  # ids, hash and size only, so the line stays far below the reader's 4096-byte cap
    try:
        end = _work(pairs, plan_model, clock, facts)
    except Exception:  # noqa: BLE001 - the child never raises; the report says how it ended
        end = "failed"
    written = _report(pairs["--report"], end, facts)
    return 0 if written and end in GOOD_ENDS else 1


def _work(pairs, plan_model, clock, facts):
    if not all(_VALUES[flag].fullmatch(v) for flag, v in pairs.items() if flag in _VALUES):
        return "bad_args"
    intake = pairs["--mode"] == "intake"
    if intake and not callable(plan_model):
        return "no_model"  # nothing in production passes a plan model yet
    db = Path(pairs["--db"])
    if not db.is_file():
        return "no_db"  # never create a ledger
    core = AgentCore(ToolRegistry(), SQLiteMemoryStore(db))
    if intake:
        return _intake(core, pairs, plan_model, clock, facts)
    return _approve(core, pairs, clock, facts)


def _read_brief(path):
    """The complete brief in the JSON file, or None."""
    try:
        with open(path, "rb") as f:
            raw = f.read(BRIEF_CAP + 1)
        if len(raw) > BRIEF_CAP:
            return None
        brief = clarify.fill_brief(clarify.ProjectBrief(), json.loads(raw.decode("utf-8")))
    except (OSError, ValueError, RecursionError):
        return None
    return None if clarify.empty_slots(brief) else brief


def _target_ok(target):
    """A folder, or a new folder directly in one that exists. Drive paths only: judging a UNC path
    would reach the network, and a relative one would land in this process's folder."""
    if not re.match(r"[A-Za-z]:[\\/]", target):
        return False
    path = Path(target)
    return path.parent.is_dir() and (path.is_dir() or not path.exists())


def _intake(core, pairs, plan_model, clock, facts):
    run_id = "item-" + pairs["--item"]
    if core.memory.latest_work_run(run_id) is not None:
        return "already_taken"  # before the plan model is asked
    brief = _read_brief(pairs["--brief"])
    if brief is None:
        return "bad_brief"
    if not _target_ok(brief.target_location.strip()):
        return "no_target"
    root, known = work_planner.brief_facts(brief, large_forced=False)  # it reads the manual examples itself
    planned = work_planner.plan_project(brief, root, known, plan_model)
    if type(planned) is not work_planner.Planned:
        return "plan_failed"
    at = clock()  # after the model calls
    if planned.plan.expires_at <= at.timestamp():
        return "plan_expired"  # before the run exists, so the item can be taken in again
    boot = pairs["--boot"]
    try:  # large whatever the plan's shape: the ledger lets only a large run wait for a card
        core.create_project_run(run_id, planned.plan, project_root=root, jarvis_repo=known["jarvis_repo"],
                                size=RunSize.LARGE, boot_id=boot, at=at)
        core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id=boot, at=at)
    except WorkLedgerError:
        return "ledger_refused"  # e.g. another intake of this item got there first
    facts.update(run=run_id, plan_hash=planned.plan_hash, plan_size=planned.size)
    return "awaiting_approval"


def _approve(core, pairs, clock, facts):
    run_id, boot = pairs["--run"], pairs["--boot"]
    run = core.memory.latest_work_run(run_id)
    if run is None:
        return "unknown_run"
    payloads = [json.loads(event.payload_json) for event in core.memory.work_events(run_id)]
    plan = Plan.from_dict(next(p["plan"] for p in reversed(payloads) if "plan" in p))
    at = max(clock(), run.updated_at)
    expires_at = at + timedelta(seconds=min(plan.expires_at - at.timestamp(), APPROVAL_TTL_S))
    session = core.start_session(plan.goal)  # first: if this fails the run can still be approved
    try:
        core.approve_project_plan(run_id, pairs["--plan-hash"], approver="operator", boot_id=boot,
                                  at=at, expires_at=expires_at)
    except WorkLedgerError:
        return "approval_refused"
    facts["run"] = run_id
    try:
        core.create_project_slice_tasks(session.id, run_id, at=at)
    except Exception:  # noqa: BLE001 - the run is building with half its tasks: never enqueue it
        return "tasks_incomplete"
    facts.update(session=session.id, plan_hash=pairs["--plan-hash"])
    return "building"


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
