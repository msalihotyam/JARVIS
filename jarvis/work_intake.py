"""AC2INTAKE1: one remaining-work item becomes a project run that awaits its plan card, and the
approved plan becomes a building run with its slice tasks.

Meant to run as its own job-object process, like work_proc: the service never imports it, so it
never opens the ledger and a crash here stays outside it. Five modes:

  intake   brief -> plan (the plan model) -> run in awaiting_approval. Never approves.
  show     only reads: the run of this item that already waits for its card, to show it again.
  approve  the plan hash the operator saw -> building -> one task per slice, exactly once. The
           launcher passes this only for the operator's own approval of the shown plan.
  reject   the plan hash the operator saw -> cancelled. The next intake makes a new run and plan.
  check    only reads: did the operator's yes to this run and plan hash reach the ledger? For a caller
           that lost the answer of "approve".

Only the exit code and one small JSON report line go back. The only ends a caller may enqueue are
"building" and, after a lost answer, "approved"; every other end, or no report at all, means "do not
start this run".
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis import app_home, clarify, work_planner
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore, for_job_child
from jarvis.registry import ToolRegistry
from jarvis.work_ledger import RunSize, RunState, StepState, WorkLedgerError, step_key
from jarvis.work_plan import Plan, Refusal, classify
from jarvis.work_provider import slice_steps

GOOD_ENDS = ("awaiting_approval", "building", "rejected", "approved", "still_waiting")
ENDS = GOOD_ENDS + (
    "bad_args", "no_model", "no_db", "already_taken", "bad_brief", "no_target", "plan_failed",
    "ledger_refused", "unknown_run", "approval_refused", "tasks_incomplete", "not_known",
    "failed", "phone_off")
PHONE_ON = b"on"  # all a phone switch file holds while the switch is on; anything else, or no file, is off
PHONE_SWITCH = "--phone-switch"  # only with a decision that came from the phone: the file the switch state is in
BRIEF_CAP = 64 * 1024  # bytes of brief JSON
APPROVAL_TTL_S = 86_400  # as long as the core's read-back approval; the plan's own expiry can shorten it
PLAN_MAX_S = 30 * 86_400  # a plan that lives longer is a wrong answer, not a plan
MAX_CODES = 5  # refusal codes in one report
MAX_RUNS = 99  # runs one item may have: each one after the first follows a rejected plan
_END_S = 10.0  # how long a killed program and its last output are waited for
ERROR_CAP = 2000  # last bytes of a program's error text that are kept, and only for a runner with a ``tell``
_ERROR_S = 1.0  # how long an ended program's error text is waited for; a handle still open costs no more
# A last name Windows gives no new folder. Blank ends are judged on the whole real path.
_BAD_NAME = re.compile(
    r'[<>"|?*\x00-\x1f\x7f-\x9f]|\.\Z'
    r'|^(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[1-9\u00b9\u00b2\u00b3]) *(\.|\Z)', re.IGNORECASE)
_HEX16 = re.compile(r"[0-9a-f]{16}", re.ASCII)
_VALUES = {  # closed patterns for every value that is not a path
    "--item": _HEX16,
    "--boot": _HEX16,
    "--run": re.compile(r"item-[0-9a-f]{16}(-([2-9]|[1-9][0-9]))?", re.ASCII),
    "--plan-hash": re.compile(r"[0-9a-f]{64}", re.ASCII),
}
_COMMON = ("--mode", "--db", "--boot", "--report")
_FLAGS = {"intake": frozenset(_COMMON + ("--item", "--brief")),
          "show": frozenset(_COMMON + ("--item", "--brief")),
          "approve": frozenset(_COMMON + ("--run", "--plan-hash")),
          "reject": frozenset(_COMMON + ("--run", "--plan-hash")),
          "check": frozenset(_COMMON + ("--run", "--plan-hash"))}


def _utc_now():
    return datetime.now(timezone.utc)


class _Runner:
    """The ProcessRunner of jarvis.workers.claude over a real process: no shell, no window."""

    def __init__(self, cap):
        self._cap = cap  # bytes of output kept; the rest is read and dropped
        self.tell = None  # called with the handle of each started program; without it no error text is read

    def start(self, argv, cwd, env, stdin, verify_cwd):
        verify_cwd()
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL if self.tell is None else subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        kept, last = bytearray(), [(b"", False)]
        reader = threading.Thread(target=self._read, args=(proc.stdout, kept), daemon=True)
        errors = threading.Thread(target=self._read_last, args=(proc.stderr, last), daemon=True)
        handle = (proc, reader, kept, errors, last)
        try:
            reader.start()
            if self.tell is not None:
                errors.start()
            threading.Thread(target=self._write, args=(proc.stdin, stdin.encode("utf-8")), daemon=True).start()
        except BaseException:
            self.kill(handle)
            raise
        if self.tell is not None:
            self.tell(handle)
        return handle

    def _read(self, pipe, kept):
        with pipe:
            while block := pipe.read1(65536):
                kept += block[:self._cap - len(kept)]

    @staticmethod
    def _read_last(pipe, last):
        """Reads to the end, so the program never waits for a full pipe, and keeps the last ERROR_CAP bytes.
        ``last`` holds one pair (bytes, whether earlier ones were dropped), replaced whole: read it any time."""
        with pipe:
            while block := pipe.read1(ERROR_CAP):
                kept, cut = last[0]
                last[0] = ((kept + block)[-ERROR_CAP:], cut or len(kept) + len(block) > ERROR_CAP)

    @staticmethod
    def _write(pipe, data):
        try:
            with pipe:
                pipe.write(data)
        except OSError:
            pass  # the program ended first; its exit code says how

    def poll(self, handle):
        return handle[0].poll()

    def kill(self, handle):
        handle[0].kill()
        handle[0].wait(_END_S)  # its folder is removed next

    def output(self, handle):
        handle[1].join(_END_S)
        if handle[1].is_alive():
            raise OSError("output still open")
        return bytes(handle[2]).decode("utf-8", "replace")

    @staticmethod
    def error_tail(handle):
        """(last error bytes, whether earlier ones were dropped) of a program started with a ``tell``. A child
        of the program can keep the handle open after its end: then what came so far is the answer."""
        handle[3].join(_ERROR_S)
        return handle[4][0]


class PlanModel:
    """The production plan model. Nothing is looked up or started before the first call, and only a new
    plan calls it. ``refused`` is the code of its first refusal; nothing is started after one."""

    def __init__(self, *, find=None, runner=None):
        self._find, self._runner, self._command, self.refused = find, runner, None, None

    def __call__(self, context):
        if self.refused is None:
            answer = self._ask(context)
            if type(answer) is not Refusal:
                return answer
            self.refused = answer.code
        return Refusal(self.refused, "no plan model")

    def _ask(self, context):
        from jarvis import brain_runtime, work_plan_model  # here: only a new plan needs them

        if self._command is None:
            try:  # the brain's own lookup of the program, no second one
                found = (self._find or brain_runtime.production_config)({}, Path.cwd())
            except Exception:  # noqa: BLE001 - a broken lookup is no program
                found = None
            command = getattr(found, "command", None)
            if type(command) is not str or not command:
                return Refusal("no_program", "plan model program not found")
            self._command = command
        runner = self._runner or _Runner(4 * (work_plan_model.MAX_OUTPUT_CHARS + 1))
        return work_plan_model.plan_model(context, runner=runner, command=self._command)


def _wrong_end(plan, at):
    """The refusal of an end time that is past or too far ahead, else None. Whole numbers only: the model may
    answer an expiry no float holds. Its own number is not repeated."""
    now = int(at.timestamp())
    if 0 < plan.expires_at - now <= PLAN_MAX_S:
        return None
    return Refusal("bad_expires_at", f"expires_at must be after {now} and at most {now + PLAN_MAX_S}")


class _InTime:
    """The plan model with the end time of its answer judged too, for the planner has no clock. A wrong end goes
    back as a refusal, so it uses up one of the planner's own asks, and the next one hears all that was wrong.
    ``judge(answer)`` gives the planner's refusals of an answer; ``refusals`` holds those of a wrong end."""

    def __init__(self, model, clock, judge):
        self._model, self._clock, self._judge, self.refusals = model, clock, judge, ()

    def __call__(self, context):
        told, self.refusals = self.refusals, ()
        if told:
            context = {**context, "refusals": [{"code": r.code, "detail": r.detail} for r in told]}
        answer = self._model(context)
        try:
            text = answer if type(answer) is str else json.dumps(answer, allow_nan=False)
            if len(text.encode("utf-8", "replace")) > work_planner.MAX_PLAN_BYTES:
                return answer  # never parsed; the planner refuses it, as every answer that is no plan
            plan = Plan.from_json(text)
        except (ValueError, TypeError, RecursionError):
            return answer
        wrong = _wrong_end(plan, self._clock())
        if wrong is None:
            return answer
        self.refusals = (*self._judge(answer), wrong)
        return wrong


def _codes(refusals):
    """The closed codes alone, each once and in their order: a detail can hold the model's own text."""
    return list(dict.fromkeys(r.code for r in refusals))[:MAX_CODES]


def _pairs(argv):
    """{flag: value} when argv is exactly one known flag set with non-empty values, else None.
    Every path is a full one, and on Windows surely on a local drive: no file is touched before that."""
    if type(argv) is not list or not all(type(a) is str for a in argv):
        return None
    pairs = dict(zip(argv[0::2], argv[1::2]))
    flags = _FLAGS.get(pairs.get("--mode"))
    named = set(pairs) - {PHONE_SWITCH} if pairs.get("--mode") in ("approve", "reject") else set(pairs)
    if len(pairs) * 2 != len(argv) or named != flags:
        return None
    if any(not v or "\x00" in v for v in pairs.values()) or not pairs["--report"].endswith(".json"):
        return None
    try:
        for flag in {"--brief", "--db", "--report", PHONE_SWITCH} & set(pairs):
            pairs[flag] = os.path.join(os.getcwd(), pairs[flag])
            if os.name == "nt" and not app_home.plain_local(pairs[flag]):
                return None
        # the report replaces its file, so it may name none that this call reads
        same = any(_same_file(pairs["--report"], pairs[flag]) for flag in ("--brief", "--db", PHONE_SWITCH)
                   if flag in pairs)
    except (OSError, ValueError):
        return None
    return None if same else pairs


def _same_file(one, other):
    if os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other)):
        return True
    try:
        return os.path.samefile(one, other)  # one file can have two names (a hard link)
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
    facts = {}  # ids, hash, size and a few codes only, so the line stays far below the reader's 4096-byte cap
    try:
        end = _work(pairs, plan_model, clock, facts)
    except Exception:  # noqa: BLE001 - the child never raises; the report says how it ended
        end = "failed"
    written = _report(pairs["--report"], end, facts)
    return 0 if written and end in GOOD_ENDS else 1


def _work(pairs, plan_model, clock, facts):
    if not all(_VALUES[flag].fullmatch(v) for flag, v in pairs.items() if flag in _VALUES):
        return "bad_args"
    mode = pairs["--mode"]
    if mode == "intake" and not callable(plan_model):
        return "no_model"
    db = Path(pairs["--db"])
    if not db.is_file() or not db.stat().st_size:
        return "no_db"  # never create a ledger, nor start one in an empty file
    if mode == "check":  # before the store is opened for writing
        said = read_approval(db, pairs["--run"], pairs["--plan-hash"], clock=clock).said
        if said != "not_known":
            facts.update(run=pairs["--run"], plan_hash=pairs["--plan-hash"])
        return said
    store = SQLiteMemoryStore(db)
    if PHONE_SWITCH not in pairs:  # a longer wait after the last read of the switch lets a stopped press through
        store = for_job_child(store)
    core = AgentCore(ToolRegistry(), store)
    if mode == "intake":
        return _intake(core, pairs, plan_model, clock, facts)
    if mode == "show":
        return _show(core, pairs, facts)
    return (_approve if mode == "approve" else _reject)(core, pairs, clock, facts)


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
    none. Plain local paths only: judging a UNC path would reach the network, and a relative one would land
    in this process's folder. Windows has many names for one folder, so only this path is judged and used."""
    if not app_home.plain_local(text):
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
    return real if app_home.plain_local(real) and real == real.strip() else None


def _payloads(core, run_id):
    return [json.loads(event.payload_json) for event in core.memory.work_events(run_id)]


def _planning(core, run_id):
    """What the ledger stored when the run was made; {} when it holds no plan."""
    return next((p for p in _payloads(core, run_id) if "plan" in p), {})


def _item_run(core, item):
    """(id, run) of the item's current run: the first one whose plan the operator did not reject. The
    run is None when that id is still free."""
    for number in range(1, MAX_RUNS + 1):
        run_id = f"item-{item}" + (f"-{number}" if number > 1 else "")
        run = core.memory.latest_work_run(run_id)
        if run is None or run.state is not RunState.CANCELLED \
                or not any(p.get("rejected") is True for p in _payloads(core, run_id)):
            break
    return run_id, run


def _waits(run):
    """Does the run wait for its card? The start of a new boot marks such a run interrupted."""
    return run.state is RunState.AWAITING_APPROVAL or (
        run.state is RunState.INTERRUPTED and run.resume_state is RunState.AWAITING_APPROVAL)


def _back_to_card(core, run, boot, at):
    if run.state is RunState.INTERRUPTED:
        core.advance_project_run(run.run_id, RunState.AWAITING_APPROVAL, boot_id=boot, at=at)


def _stored_size(stored, brief):
    """The size the stored plan has; the ledger's own size is the run's, always large. The brief alone
    knows of outgoing work and manual examples: when it cannot be read any more, the plan alone judges."""
    brief = replace(brief or clarify.ProjectBrief(outgoing_or_money=False), target_location=stored["project_root"])
    known = work_planner.brief_facts(brief, large_forced=False)[1]
    return classify(known, Plan.from_dict(stored["plan"]))[0]


def _wait_for_card(core, run_id, stored, size, boot, at, facts):
    core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id=boot, at=at)
    facts.update(run=run_id, plan_hash=stored, plan_size=size)
    return "awaiting_approval"


def _show(core, pairs, facts):
    """The facts of the card this item already waits for. Writes nothing and asks no model."""
    run_id, run = _item_run(core, pairs["--item"])
    if run is None or not _waits(run):
        return "already_taken"
    stored = _planning(core, run_id)
    brief = _read_brief(pairs["--brief"])  # unreadable: the card that comes back never says less than before
    facts.update(run=run_id, plan_hash=stored["plan_hash"],
                 plan_size="large" if brief is None else _stored_size(stored, brief))
    return "awaiting_approval"


def _intake(core, pairs, plan_model, clock, facts):
    boot = pairs["--boot"]
    run_id, run = _item_run(core, pairs["--item"])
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
    asked = _InTime(plan_model, clock, lambda answer: getattr(  # judging an answer again asks no model
        work_planner.plan_project(brief, root, known, lambda _context: answer), "refusals", ()))
    planned = work_planner.plan_project(brief, root, known, asked)
    if type(planned) is not work_planner.Planned:
        if getattr(plan_model, "refused", None):
            return "no_model"
        facts["refusals"] = _codes(asked.refusals or planned.refusals)
        return "plan_failed"
    at = clock()  # after the model calls
    # What approval will need, before the run exists, so a refused item can be taken in again.
    if not planned.plan.slices:
        return "plan_failed"
    wrong = _wrong_end(planned.plan, at)
    if wrong is not None:  # it ran out since its answer
        facts["refusals"] = _codes([wrong])
        return "plan_failed"
    try:  # the ledger names a step after its slice, and only once the run is building
        for ordinal, piece in enumerate(planned.plan.slices, start=1):
            step_key(run_id, ordinal, piece.slice_id.lower())
    except WorkLedgerError:
        return "plan_failed"
    try:  # large whatever the plan's shape: the ledger lets only a large run wait for a card
        core.create_project_run(run_id, planned.plan, project_root=root, jarvis_repo=known["jarvis_repo"],
                                size=RunSize.LARGE, boot_id=boot, at=at, brief_hash=clarify.brief_hash(brief))
        return _wait_for_card(core, run_id, planned.plan_hash, planned.size, boot, at, facts)
    except WorkLedgerError:
        return "ledger_refused"  # e.g. another intake of this item got there first


def _phone_on(pairs):
    """True for a decision made at the PC (no switch file was named). For one from the phone: is the switch on now?
    The file is another process's: read as bytes, one more than the word, never parsed; any error is off."""
    path = pairs.get(PHONE_SWITCH)
    if path is None:
        return True
    try:
        with open(path, "rb") as handle:
            return handle.read(len(PHONE_ON) + 1) == PHONE_ON
    except OSError:
        return False


def _approve(core, pairs, clock, facts):
    run_id, boot = pairs["--run"], pairs["--boot"]
    run = core.memory.latest_work_run(run_id)
    if run is None:
        return "unknown_run"
    stored = _planning(core, run_id)
    if not _waits(run) or pairs["--plan-hash"] != stored["plan_hash"]:
        return "approval_refused"
    plan = Plan.from_dict(stored["plan"])
    at = max(clock(), run.updated_at)
    left = plan.expires_at - int(at.timestamp())  # whole seconds, as the core judges it
    if left <= 0 or plan.plan_hash != stored["plan_hash"] \
            or _real_target(stored["project_root"]) != stored["project_root"]:
        return "approval_refused"  # the core would find a changed plan too, but only at its ledger write
    expires_at = at + timedelta(seconds=min(left, APPROVAL_TTL_S))
    if not _phone_on(pairs):
        return "phone_off"  # nothing at all is written for a press the switch stopped
    try:
        if not _phone_on(pairs):  # nothing waits between this read and the session: a press stopped by now leaves none
            return "phone_off"
        try:
            session = core.start_session(plan.goal)
        except Exception:  # noqa: BLE001 - locked or full: the run still waits, so the same card can be pressed again
            return "approval_refused"
        if not _phone_on(pairs):  # read last: every wait of this child lies before it, only the ledger write follows
            return "phone_off"
        _back_to_card(core, run, boot, at)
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


def _reject(core, pairs, clock, facts):
    run_id, boot = pairs["--run"], pairs["--boot"]
    run = core.memory.latest_work_run(run_id)
    if run is None:
        return "unknown_run"
    if not _waits(run) or pairs["--plan-hash"] != _planning(core, run_id)["plan_hash"]:
        return "approval_refused"
    at = max(clock(), run.updated_at)
    if not _phone_on(pairs):  # read last, as in _approve
        return "phone_off"
    try:
        _back_to_card(core, run, boot, at)
        core.reject_project_plan(run_id, approver="operator", boot_id=boot, at=at)
    except WorkLedgerError:
        return "approval_refused"
    facts.update(run=run_id, plan_hash=pairs["--plan-hash"])
    return "rejected"


class _ReadOnlyStore(SQLiteMemoryStore):
    """The store's own readers over a connection that cannot write; it makes no file, folder or table."""

    def __init__(self, database_path):  # not the parent's: that one creates and migrates
        self.database_path = Path(database_path)

    def _connect(self):
        uri = self.database_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
        except BaseException:
            connection.close()
            raise
        return connection


@dataclass(frozen=True)
class ApprovalRead:
    """What the ledger says of one yes: "approved" (it stands, and the run is whole and not begun),
    "still_waiting", "rejected", or "not_known" for everything else."""
    said: str


def read_approval(db, run_id, plan_hash, *, clock=_utc_now):
    """Did the operator's yes to exactly this run and plan hash reach the ledger? Only reads, never raises.
    The core's own gate judges the approval; a card is bound to its run and plan hash, which are asked here."""
    try:
        return ApprovalRead(_approval_said(db, run_id, plan_hash, clock))
    except Exception:  # noqa: BLE001 - a failed read is no yes
        return ApprovalRead("not_known")


def _approval_said(db, run_id, plan_hash, clock):
    if type(run_id) is not str or type(plan_hash) is not str \
            or not _VALUES["--run"].fullmatch(run_id) or not _VALUES["--plan-hash"].fullmatch(plan_hash):
        return "not_known"
    core = AgentCore(ToolRegistry(), _ReadOnlyStore(db))
    run, payloads = core.memory.latest_work_run(run_id), _payloads(core, run_id)
    plans = [p for p in payloads if "plan" in p]
    if run is None or not plans or any(p["plan_hash"] != plan_hash for p in plans):
        return "not_known"
    if _waits(run):
        return "still_waiting"
    if run.state is RunState.CANCELLED and any(p.get("rejected") is True for p in payloads):
        return "rejected"
    yes = [p["approval"] for p in payloads if "approval" in p][-1:]
    if run.state is not RunState.BUILDING or not yes or yes[0]["approver"] != "operator" \
            or core.project_approval_refusal(run_id, at=max(clock(), run.updated_at)) is not None:
        return "not_known"
    # Every slice of the plan has its one step and task, and none has begun: a run with half of them would
    # build a part and end "done", and one that has begun was started already.
    steps = core.memory.work_steps(run_id)
    if [step.ordinal for step in steps] != list(range(1, len(Plan.from_dict(plans[-1]["plan"]).slices) + 1)) \
            or any(step.state is not StepState.PENDING for step in steps) \
            or type(slice_steps()(core, run_id)) is not tuple:
        return "not_known"
    return "approved"


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], plan_model=PlanModel()))
