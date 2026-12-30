"""Final acceptance: run the contract on the whole result and end the run (AC7FINAL1).

finish_run exports the run branch to an empty folder without .git, runs every check
of the recorded contract there and moves the run on:

- all pass and nothing is left for a human: INTEGRATING, one delivery, DONE;
- a check fails or a human rejects an example: NEEDS_INPUT with its name;
- examples only a human can check are left: the run waits in ACCEPTING.

NEEDS_INPUT ends the run, also after a restart or a resume. The work stays on the run
branch, and a correction is a new run with a new approval. The approval is checked
before anything else moves. The ledger has no INTEGRATING -> NEEDS_INPUT, so a run
whose approval ends in INTEGRATING goes to FAILED with the reason.

An attempt to deliver is claimed in the ledger first, once per run and attempt number.
The next attempt starts only after the delivery says that this one did not happen.
While a claim is open the result may be delivered already, so the claim is settled
first and the approval is not asked: a receipt ends the run in DONE, and without one
the run stays in INTEGRATING. Only the answer ``ABSENT``, given for the very folder that
the claim names, gives the claim back; the next call asks the approval and delivers again.

Not wired yet. The approval check, the delivery and the notices are injected.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import re
import tempfile
from typing import Any

from jarvis import stage_git
from jarvis.accept_card import Answer
from jarvis.clarify import ProjectBrief, brief_hash
from jarvis.work_checks import CheckRefused, run_check
from jarvis.work_contract import Contract, ContractItem, contract, uncovered
from jarvis.work_deliver import DeliverRefused
from jarvis.work_ledger import (
    EventKind, RunState, WorkEvent, WorkLedgerError, WorkRun, advance_run, event_payload_json)
from jarvis.work_plan import Plan, Refusal

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_HERE = (RunState.ACCEPTING, RunState.INTEGRATING)
_HELD = (RunState.PAUSED.value, RunState.BLOCKED_BUDGET.value, RunState.INTERRUPTED.value)
_CHANGED = Refusal("wrong_state", "the run changed since it was read")
_HALTED = Refusal("stopped", "the caller stopped the finish step")
#: The closed answers of ``delivered``. The folder was read and nothing stands at the place:
ABSENT = "absent"
#: The place cannot be read, so nobody knows whether the delivery is there; the claim stays:
UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class Delivered:
    """The receipt of a delivery that happened."""

    commit: str
    place: str


@dataclass(frozen=True, slots=True)
class Finished:
    """Where the run is now. ``waiting`` holds every example missing in the answer.

    ``lost`` counts the notices of this call that could not be stored.
    """

    state: RunState
    reason: str = ""
    commit: str = ""
    waiting: tuple[ContractItem, ...] = ()
    lost: int = 0


@dataclass(frozen=True)
class LostRefusal(Refusal):
    """A Refusal of a call that could not store ``lost`` notices."""

    lost: int = 0


def finish_run(
    core: Any,
    run_id: str,
    *,
    brief: ProjectBrief,
    repo: str | os.PathLike[str],
    scratch: str | os.PathLike[str],
    boot_id: str,
    clock: Callable[[], datetime],
    approval: Callable[[str, datetime], str | None],
    deliver: Callable[[str, str, str], Delivered | Refusal | DeliverRefused],
    delivered: Callable[[str, str, str], Delivered | str | None],
    notify: Callable[[str, str, str | None, int | None], object],
    answer: Answer | None = None,
    halt: Callable[[float], object] | None = None,
) -> Finished | Refusal:
    """Take one run as far towards its end as it may go; never raises.

    A Refusal means that this call could not decide: the run did not end, and the
    same call may be made again. Once the result is accepted (INTEGRATING), a call with
    an ``answer`` is refused; call without one to go on.
    ``answer.accepted`` is the full set of accepted numbers with every call: a call
    that ends in ``waiting`` stores nothing, and ``waiting`` names every number that
    this one answer left out.
    An event that anyone else writes for the run during a call makes that call refuse.
    A run that was paused or out of budget before a restart is not resumed here.
    ``repo`` is resolved once; the call uses only that folder, whatever a link in the
    given path points to later. ``scratch`` is an existing folder for the export.
    ``approval`` returns None only for a valid approval, else the reason. It is not
    asked while an earlier delivery is open; that call only looks the delivery up.
    ``deliver`` returns a Refusal, or the DeliverRefused of work_deliver as it is, only
    when nothing was delivered; ``delivered`` looks up an earlier delivery and starts
    none. It is also asked after a refusal: only None, ABSENT or
    the receipt of another commit gives the claim back; every other answer or an error
    keeps it for the next call. Both get the run id, the commit and the resolved folder. ``notify`` gets the
    point, the key, the step and the number the
    notice must take in the ledger (None: the next free one); it raises when that number
    is taken, drops a repeated key and returns True only when it stored the notice.
    ``halt`` is asked before and after every check, before the waiting notice, before the
    acceptance or the failed end is recorded and before a delivery is claimed, never after
    the claim; it gets the seconds that the next check may take. None means go on. Any other
    answer ends the call with the Refusal ``stopped``: that check decides nothing, and an
    acceptance already recorded stays.
    When a notice was lost before a Refusal, it is a LostRefusal with the count.
    """
    return _ended(_Call(core, run_id, brief, repo, scratch, boot_id, clock, approval,
                        deliver, delivered, notify, answer, halt))


def _ended(call: _Call) -> Finished | Refusal:
    try:
        got = call.finish()
    except Exception as exc:  # an injected part or the store failed: nothing is known to be done
        got = Refusal("unavailable", f"the finish step stopped: {type(exc).__name__}")
    return LostRefusal(got.code, got.detail, call.lost) if type(got) is Refusal and call.lost else got


@dataclass(slots=True)
class _Call:
    core: Any
    run_id: str
    brief: ProjectBrief
    repo: Any
    scratch: Any
    boot_id: str
    clock: Callable[[], datetime]
    approval: Callable[[str, datetime], str | None]
    deliver: Callable[[str, str, str], Delivered | Refusal | DeliverRefused]
    delivered: Callable[[str, str, str], Delivered | str | None]
    notify: Callable[[str, str, str | None, int | None], object]
    answer: Answer | None
    halt: Callable[[float], object] | None = None
    # Names the folder of the deliveries and is kept with the claim. ``delivered`` may answer
    # ABSENT, which counts only for a claim of the same ``home``; finish_run gives none.
    home: str = ""
    root: str = ""  # the resolved repo; everything after the identity check uses only this
    version: int = 0  # the seq of the last event of the run that this call has read or written
    lost: int = 0  # the notices that failed

    def finish(self) -> Finished | Refusal:
        if type(self.run_id) is not str or not _RUN_ID.fullmatch(self.run_id):
            return Refusal("input", "invalid run id")
        if self.answer is not None and not _well_formed(self.answer):
            return Refusal("input", "malformed answer")
        for name in ("clock", "approval", "deliver", "delivered", "notify"):
            if not callable(getattr(self, name)):  # found out later, it would leave a claim behind
                return Refusal("input", f"{name} is not callable")
        if self.halt is not None and not callable(self.halt):
            return Refusal("input", "halt is not callable")
        if self.core.execution_gate() is not True:
            return Refusal("policy", "execution is frozen")
        events = self.core.memory.work_events(self.run_id)  # before the run is read
        self.version = _version(events)
        run = self.core.memory.latest_work_run(self.run_id)
        if run is None:
            return Refusal("unknown_run", "no such run")
        state = run.resume_state if run.state is RunState.INTERRUPTED else run.state
        if state not in _HERE:
            return Refusal("wrong_state", f"the run is {run.state.value}")

        payloads = [json.loads(event.payload_json) for event in events]
        # A restart or a resume keeps only the phase, so the end is read from the moves.
        if any(p.get("from") == RunState.ACCEPTING.value and p.get("to") == RunState.NEEDS_INPUT.value
               for p in payloads):
            return Refusal("wrong_state", "the acceptance of this run ended in needs_input")
        if state is RunState.INTEGRATING and self.answer is not None:
            return Refusal("already_accepted", "the result is accepted; an answer changes nothing now")
        bound = next((p for p in reversed(payloads) if "plan" in p), {})
        plan = Plan.from_dict(bound["plan"])
        if plan.plan_hash != bound["plan_hash"]:
            return Refusal("plan", "the recorded plan does not match its hash")
        if run.state is RunState.INTERRUPTED:
            before = next((p.get("from") for p in reversed(payloads)
                           if p.get("to") == RunState.INTERRUPTED.value), None)
            if before != state.value:  # a held run goes on only by a resume
                return Refusal("wrong_state", f"the run was {before} before the restart; resume it first")
        self.root = _resolved(self.repo)
        if not self.root or not _same_folder(self.root, bound["project_root"]):
            return Refusal("repo", "the repository is not the project of this run")
        read = contract(self.brief)
        if type(read) is Refusal and read.code != "no_examples":
            return read
        problem = ""
        if "brief_hash" not in bound:
            problem = "the run has no recorded brief, so it has no acceptance contract"
        elif brief_hash(self.brief) != bound["brief_hash"]:
            return Refusal("brief", "this is not the brief of the run")
        else:
            missing = uncovered(self.brief, plan)
            if type(missing) is Refusal:
                problem = missing.detail
            elif missing:
                problem = "no check in the plan for " + ", ".join(map(_name, missing))

        claimed, returned = _claims(payloads)
        # An open claim may be a delivered result, so nothing here may fail the run before it is settled.
        # _deliver starts no delivery for it: a claim given back since this read changes the version.
        settle = state is RunState.INTEGRATING and claimed > returned
        refused = None if settle else self._approval(run)
        if run.state is RunState.INTERRUPTED:
            try:
                run = self._move(run, state)
            except WorkLedgerError:  # another caller moved or ended it during the approval check
                return _CHANGED
        if not settle and (refused is not None or problem):
            return self._stop(run, refused if refused is not None else problem)
        if run.state is RunState.INTEGRATING:
            # Only the move that entered this INTEGRATING counts; coming back from a hold is no entry.
            entry = next((p for p in reversed(payloads) if p.get("to") == RunState.INTEGRATING.value
                          and p.get("from") not in _HELD), {})
            commit = entry.get("result_commit")
            if type(commit) is not str or not _OID.fullmatch(commit):
                return Refusal("no_result", "the run has no recorded accepted result")
            return self._deliver(run, commit)
        return self._accept(run, plan, read, bound)

    def _accept(self, run: WorkRun, plan: Plan, read: Contract, bound: dict) -> Finished | Refusal:
        commit = self._branch_commit()
        if commit is None:
            return Refusal("no_result", "the run branch does not exist")
        manual = {item.number: item for item in read.items if item.manual}
        accepted: tuple[int, ...] = ()
        if self.answer is not None:
            told = self.answer
            if (told.run_id, told.plan_hash, told.brief_hash, told.commit) != (
                    self.run_id, plan.plan_hash, read.digest, commit):
                return Refusal("stale_answer", "the answer is for another result")
            if not manual.keys() >= {*told.accepted, *told.rejected}:
                return Refusal("input", "the answer names an example that is not manual")
            if told.rejected:
                names = ", ".join(_name(manual[number]) for number in sorted(set(told.rejected)))
                return self._stop(run, f"rejected: {names}", commit)
            accepted = told.accepted

        with tempfile.TemporaryDirectory(
                prefix="jarvis-finish-", dir=os.fspath(self.scratch), ignore_cleanup_errors=True) as folder:
            stage = stage_git.export_commit(self.root, commit, folder)
            checks = {check.check_id: check for check in plan.checks}
            for item in read.items:
                if item.manual:
                    continue
                check = checks[item.check_id]
                if self._halted(check.timeout_seconds):
                    return _HALTED
                try:
                    result = run_check(
                        check.argv, stage=stage, timeout_s=check.timeout_seconds,
                        output_cap=check.output_cap_bytes, jarvis_repo=bound.get("jarvis_repo") is True)
                except CheckRefused as exc:
                    if self._halted():
                        return _HALTED
                    return Refusal("check_not_run", f"{_name(item)}: {exc.code}")
                if self._halted():  # asked first: a stopped check decides nothing about the result
                    return _HALTED
                if result.timed_out or result.truncated or result.exit_code != 0:
                    why = ("timed out" if result.timed_out else "too much output" if result.truncated
                           else f"exit code {result.exit_code}")
                    return self._stop(run, f"failed: {_name(item)} ({why})", commit)

        refused = self._approval(run)  # the checks took time
        if refused is not None:
            return self._stop(run, refused, commit)
        waiting = tuple(item for number, item in manual.items() if number not in accepted)
        if self._halted():
            return _HALTED
        if waiting:
            # The number makes the store refuse the notice when anyone moved the run since it was read.
            told = self._tell("awaiting_acceptance", "acceptance", self.version + 1)
            if not told and _version(self.core.memory.work_events(self.run_id)) != self.version:
                return _CHANGED
            return Finished(run.state, commit=commit, waiting=waiting, lost=self.lost)
        run = self._move(run, RunState.INTEGRATING, result_commit=commit, accepted=sorted(set(accepted)))
        return self._deliver(run, commit)

    def _deliver(self, run: WorkRun, commit: str) -> Finished | Refusal:
        events = self.core.memory.work_events(self.run_id)
        # The claim below takes the next number after this version, so a later move makes it fail.
        if _version(events) != self.version:
            return _CHANGED
        payloads = [json.loads(event.payload_json) for event in events]
        claimed, attempt = _claims(payloads)
        if claimed > attempt:
            receipt = self.delivered(self.run_id, commit, self.root)
            claim = next(each for each in reversed(payloads) if each.get("delivery") == "claimed")
            if type(receipt) is str and receipt == ABSENT and self.home and claim.get("home") == self.home:
                self._give_back(run, commit, attempt)
                return Refusal("not_delivered", "the earlier attempt delivered nothing; call again")
        else:
            refused = self._ready(run)  # the last question: the claim is the commit point
            if refused is not None:
                return refused
            if not self._mark(run, self.version + 1, "claimed", commit, attempt):
                return Refusal("busy", "another caller is delivering this result")
            self.version += 1
            try:
                receipt = self.deliver(self.run_id, commit, self.root)
            except Exception as exc:  # nobody knows if it happened: the claim stays
                return Refusal("delivery_unknown", f"the delivery stopped: {type(exc).__name__}")
            if type(receipt) is DeliverRefused:  # its code names what stands in the way
                receipt = Refusal("not_delivered", str(receipt))
            if type(receipt) is Refusal:
                try:  # a rename can take effect and still report an error
                    found = self.delivered(self.run_id, commit, self.root)
                except Exception as exc:
                    return Refusal("delivery_unknown", f"the lookup stopped: {type(exc).__name__}")
                if type(found) is Delivered and found.commit == commit:  # the next call settles it
                    return Refusal("delivery_unknown", f"refused, but a delivery is there: {receipt.detail}")
                if type(found) is str and found == UNREADABLE:
                    return Refusal("delivery_unknown", f"refused, and the place cannot be read: {receipt.detail}")
                if not (found is None or (type(found) is str and found == ABSENT)
                        or (type(found) is Delivered and type(found.commit) is str)):
                    return Refusal("delivery_unknown", f"refused, and the lookup said nothing known: {receipt.detail}")
                self._give_back(run, commit, attempt)
                return Refusal("not_delivered", receipt.detail)
        if type(receipt) is not Delivered or receipt.commit != commit or type(receipt.place) is not str:
            return Refusal("delivery_unknown", "the delivery gave no receipt for this result")
        run = self._move(run, RunState.DONE, delivered_to=receipt.place)
        self._tell("done", "done")
        return Finished(run.state, commit=commit, lost=self.lost)

    def _ready(self, run: WorkRun) -> Refusal | None:
        """What stands against a first claim; the live finish asks more here."""
        return _HALTED if self._halted() else None

    def _halted(self, seconds: float = 0.0) -> bool:
        return self.halt is not None and self.halt(seconds) is not None

    def _give_back(self, run: WorkRun, commit: str, attempt: int) -> None:
        """Mark the attempt as not delivered; another event may take the number first."""
        while True:
            last = _version(self.core.memory.work_events(self.run_id))
            try:
                self._mark(run, last + 1, "not_delivered", commit, attempt)
                return
            except WorkLedgerError:
                if _version(self.core.memory.work_events(self.run_id)) == last:
                    raise  # the number is still free, so the store failed for another reason

    def _mark(self, run: WorkRun, seq: int, mark: str, commit: str, attempt: int) -> bool:
        """Write one delivery mark; the ledger holds each key once, over all callers."""
        payload = {"delivery": mark, "commit": commit, "attempt": attempt}
        if mark == "claimed" and self.home:
            payload["home"] = self.home
        event = WorkEvent(self.run_id, seq, EventKind.PROGRESS, self._now(run), None,
                          event_payload_json(payload))
        return self.core.memory.append_work_event(
            event, idempotency_key=f"finish:{self.run_id}:{attempt}:{mark}") is True

    def _now(self, run: WorkRun) -> datetime:
        # In UTC, because a local time in a repeated hour is not equal to the stored one.
        return max(self.clock(), run.updated_at).astimezone(timezone.utc)

    def _approval(self, run: WorkRun) -> str | None:
        """None for a valid approval, else the reason; any other answer raises."""
        verdict = self.approval(self.run_id, self._now(run))
        if verdict is None:
            return None
        if type(verdict) is not str:
            raise TypeError("the approval check gave no verdict")
        return f"approval refused: {verdict}"

    def _move(self, run: WorkRun, to: RunState, **extra: object) -> WorkRun:
        """Move exactly the run this call has read; raises if anyone moved it since.

        The store compares the version in one transaction, so one of two callers gets through.
        Core's own move reads the run again and would take over what another caller did.
        """
        moved = advance_run(run, to, at=self._now(run))
        self.version = self.core.memory.append_work_run_at(
            moved, version=self.version, event_kind=EventKind.RUN_STATE, event_payload={
                **extra, "from": run.state.value, "to": to.value, "boot_id": self.boot_id})
        return moved

    def _stop(self, run: WorkRun, reason: str, commit: str = "") -> Finished | Refusal:
        if self._halted():  # the last question before the run ends
            return _HALTED
        to = RunState.NEEDS_INPUT if run.state is RunState.ACCEPTING else RunState.FAILED
        run = self._move(run, to, reason=reason)
        self._tell("needs_input", "acceptance:stopped")
        return Finished(run.state, reason, commit, lost=self.lost)

    def _tell(self, point: str, key: str, seq: int | None = None) -> bool:
        """True when this call stored the notice; with ``seq`` only under that number."""
        try:
            return self.notify(point, key, None, seq) is True
        except Exception:  # the state is already in the ledger; a lost notice must not hide it
            self.lost += 1
            return False

    def _branch_commit(self) -> str | None:
        ref = f"refs/heads/jarvis/{self.run_id}/main"
        # for-each-ref takes the full name only; rev-parse would also guess a tag of that name.
        listed = stage_git.run(
            self.root, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", ref)
        for line in listed.decode("utf-8", "replace").splitlines():
            name, oid, symref = line.split(" ", 2)
            if name == ref and not symref:
                return oid
        return None


def _well_formed(answer: object) -> bool:
    return (type(answer) is Answer
            and all(type(numbers) is tuple and all(type(number) is int for number in numbers)
                    for numbers in (answer.accepted, answer.rejected)))


def _version(events: list[WorkEvent]) -> int:
    return events[-1].seq if events else 0


def _claims(payloads: list[dict]) -> tuple[int, int]:
    """How many deliveries were claimed and how many of them did not happen."""
    marks = [payload.get("delivery") for payload in payloads]
    return marks.count("claimed"), marks.count("not_delivered")


def _name(item: ContractItem) -> str:
    return f"example {item.number} {item.text!r}"


def _resolved(folder: str | os.PathLike[str]) -> str:
    """The real path without links, or "" when there is none."""
    try:
        path = os.fsdecode(folder)
        return os.path.realpath(path, strict=True) if path else ""  # "" would be the current folder
    except (OSError, ValueError, TypeError):
        return ""


def _same_folder(one: str | os.PathLike[str], other: str | os.PathLike[str]) -> bool:
    try:
        return os.path.samefile(one, other)  # two names that differ only in case can be two folders
    except (OSError, ValueError, TypeError):
        return False
