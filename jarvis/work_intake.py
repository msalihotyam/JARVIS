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
import secrets
import stat
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis import app_home, clarify, work_planner
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_ledger import RunSize, RunState, WorkLedgerError, step_key
from jarvis.work_plan import Plan, classify

GOOD_ENDS = ("awaiting_approval", "building")
ENDS = GOOD_ENDS + (
    "bad_args", "no_model", "no_db", "already_taken", "bad_brief", "no_target", "plan_failed",
    "ledger_refused", "unknown_run", "approval_refused", "tasks_incomplete", "failed")
BRIEF_CAP = 64 * 1024  # bytes of brief JSON
APPROVAL_TTL_S = 86_400  # as long as the core's read-back approval; the plan's own expiry can shorten it
PLAN_MAX_S = 30 * 86_400  # a plan that lives longer is a wrong answer, not a plan
# One colon, after the drive letter. A second one names a stream, or a drive that os.path.join would
# take for the start of the path.
_DRIVE_PATH = re.compile(r"[A-Za-z]:[\\/][^:]*")
# A last name Windows gives no new folder. Blank ends are judged on the whole real path.
_BAD_NAME = re.compile(
    r'[<>"|?*\x00-\x1f\x7f-\x9f]|\.\Z'
    r'|^(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[1-9\u00b9\u00b2\u00b3]) *(\.|\Z)', re.IGNORECASE)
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
    try:  # the report replaces its file, so it may name none that this call reads
        if "--brief" in pairs and _on_network(pairs["--brief"]):
            return None  # it cannot be compared with the report without asking the share
        same = any(_same_file(pairs["--report"], pairs[flag]) for flag in ("--brief", "--db") if flag in pairs)
    except (OSError, ValueError):
        return None
    return None if same else pairs


def _on_network(path):
    """Whether path may lead to a share, told from its name and Windows' own drive record: no file is touched."""
    if os.name != "nt":
        return False
    if path.replace("/", "\\").startswith("\\??\\"):
        return True  # abspath takes this native prefix for a folder; opening the path does not
    full = os.path.abspath(path)
    name = full[4:] if full.startswith(("\\\\?\\", "\\\\.\\")) else full
    if name[1:3] == ":\\":
        return app_home._drive_type(name[:3]) not in app_home._LOCAL_DRIVES
    # What is left is a share, or a lone device name such as \\.\NUL, which _read_brief refuses.
    return not full.startswith("\\\\.\\") or "\\" in name or ":" in name


def _same_file(one, other):
    if os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other)):
        return True
    try:
        return os.path.samefile(one, other)  # a name with a device prefix keeps it in its real path
    except OSError:
        return False  # one of them is not there


def _report(path, end, facts):
    """One ASCII JSON line written whole (temp file then replace); False when it cannot be."""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps({"end": end, **facts}, ensure_ascii=True) + "\n").encode("ascii")
        # Without the target's name: that may already be as long as a name can be.
        tmp = target.with_name(f"report.{secrets.token_hex(8)}.tmp")
        with open(tmp, "xb") as out:  # a file of its own, never one that waits there
            try:
                out.write(line)
                out.close()
                os.replace(tmp, target)
            except OSError:
                out.close()
                tmp.unlink()
                raise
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
    if not db.is_file() or not db.stat().st_size:
        return "no_db"  # never create a ledger, nor start one in an empty file
    core = AgentCore(ToolRegistry(), SQLiteMemoryStore(db))
    if intake:
        return _intake(core, pairs, plan_model, clock, facts)
    return _approve(core, pairs, clock, facts)


def _unique(pairs):
    """A JSON object whose keys are all different."""
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("duplicate key")
    return found


def _read_brief(path):
    """The complete brief in the JSON file, or None."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None  # a console or another device would wait for input
        with open(path, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None  # another file took the name after the first look
            raw = f.read(BRIEF_CAP + 1)
        if len(raw) > BRIEF_CAP:
            return None
        brief = clarify.fill_brief(clarify.ProjectBrief(), json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique))
    except (OSError, ValueError, RecursionError):
        return None
    return None if clarify.empty_slots(brief) else brief


def _real_target(text):
    """The one real path of a folder, or of a new folder directly in one that exists; None when there is
    none. Drive paths only: judging a UNC path would reach the network, and a relative one would land in
    this process's folder. Windows has many names for one folder, so only this path is judged and used."""
    if not _DRIVE_PATH.fullmatch(text):
        return None
    try:
        try:
            real = os.path.realpath(text, strict=True)
        except FileNotFoundError:
            path = Path(text)
            if _BAD_NAME.search(path.name):
                return None
            folder = os.path.realpath(path.parent, strict=True)
            real = os.path.join(folder, path.name)
            # the join kept both parts, and nothing is there: a dead link is there, yet not found
            if os.path.split(real) != (folder, path.name) or os.path.lexists(real):
                return None
        else:
            folder = real
        if not os.path.isdir(folder):
            return None
    except (OSError, ValueError):
        return None
    # no network folder behind a link, no stream name, and no blank end that brief_facts would strip
    return real if re.fullmatch(r"[A-Za-z]:\\[^:]*", real) and real == real.strip() else None


def _planning(core, run_id):
    """What the ledger stored when the run was made; {} when it holds no plan."""
    payloads = (json.loads(event.payload_json) for event in core.memory.work_events(run_id))
    return next((p for p in payloads if "plan" in p), {})


def _stored_size(stored, brief):
    """The size the stored plan has; the ledger's own size is the run's, always large. The brief alone
    knows of outgoing work and manual examples: when it cannot be read any more, the plan alone judges."""
    brief = replace(brief or clarify.ProjectBrief(outgoing_or_money=False),
                    target_location=stored["project_root"])
    known = work_planner.brief_facts(brief, large_forced=False)[1]
    return classify(known, Plan.from_dict(stored["plan"]))[0]


def _wait_for_card(core, run_id, stored, size, boot, at, facts):
    core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id=boot, at=at)
    facts.update(run=run_id, plan_hash=stored, plan_size=size)
    return "awaiting_approval"


def _intake(core, pairs, plan_model, clock, facts):
    run_id, boot = "item-" + pairs["--item"], pairs["--boot"]
    run = core.memory.latest_work_run(run_id)
    if run is not None:  # judged before the plan model is asked
        stored = _planning(core, run_id)
        if run.state is not RunState.PLANNING or not stored:
            return "already_taken"
        size = _stored_size(stored, _read_brief(pairs["--brief"]))
        try:  # an earlier intake stopped between its two ledger writes
            return _wait_for_card(core, run_id, stored["plan_hash"], size, boot,
                                  max(clock(), run.updated_at), facts)
        except WorkLedgerError:
            return "ledger_refused"
    brief = _read_brief(pairs["--brief"])
    if brief is None:
        return "bad_brief"
    target = _real_target(brief.target_location)
    if target is None:
        return "no_target"
    brief = replace(brief, target_location=target)  # planner, path rules, ledger and card see one path
    root, known = work_planner.brief_facts(brief, large_forced=False)  # it reads the manual examples itself
    planned = work_planner.plan_project(brief, root, known, plan_model)
    if type(planned) is not work_planner.Planned:
        return "plan_failed"
    at = clock()  # after the model calls
    # What approval will need, before the run exists, so a refused item can be taken in again. Whole
    # numbers only: the model may answer an expiry no float holds.
    if not planned.plan.slices or not 0 < planned.plan.expires_at - int(at.timestamp()) <= PLAN_MAX_S:
        return "plan_failed"
    try:  # the ledger names a step after its slice, and only once the run is building
        for ordinal, piece in enumerate(planned.plan.slices, start=1):
            step_key(run_id, ordinal, piece.slice_id.lower())
    except WorkLedgerError:
        return "plan_failed"
    try:  # large whatever the plan's shape: the ledger lets only a large run wait for a card
        core.create_project_run(run_id, planned.plan, project_root=root, jarvis_repo=known["jarvis_repo"],
                                size=RunSize.LARGE, boot_id=boot, at=at)
        return _wait_for_card(core, run_id, planned.plan_hash, planned.size, boot, at, facts)
    except WorkLedgerError:
        return "ledger_refused"  # e.g. another intake of this item got there first


def _approve(core, pairs, clock, facts):
    run_id, boot = pairs["--run"], pairs["--boot"]
    run = core.memory.latest_work_run(run_id)
    if run is None:
        return "unknown_run"
    stored = _planning(core, run_id)
    if run.state is not RunState.AWAITING_APPROVAL or pairs["--plan-hash"] != stored["plan_hash"]:
        return "approval_refused"
    plan = Plan.from_dict(stored["plan"])
    at = max(clock(), run.updated_at)
    left = plan.expires_at - int(at.timestamp())  # whole seconds, as the core judges it
    if left <= 0 or plan.plan_hash != stored["plan_hash"] \
            or _real_target(stored["project_root"]) != stored["project_root"]:
        return "approval_refused"  # the core would find a changed plan too, but only after the session
    expires_at = at + timedelta(seconds=min(left, APPROVAL_TTL_S))
    session = core.start_session(plan.goal)  # first: if this fails the run can still be approved
    try:
        core.approve_project_plan(run_id, pairs["--plan-hash"], approver="operator", boot_id=boot,
                                  at=at, expires_at=expires_at)
    except WorkLedgerError:
        return "approval_refused"
    facts["run"] = run_id
    try:
        core.create_project_slice_tasks(session.id, run_id, at=at)
        if core.memory.latest_work_run(run_id).state is not RunState.BUILDING:
            return "tasks_incomplete"  # another boot marked it interrupted meanwhile
    except Exception:  # noqa: BLE001 - the run is building with half its tasks: never enqueue it
        return "tasks_incomplete"
    facts.update(session=session.id, plan_hash=pairs["--plan-hash"])
    return "building"


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
