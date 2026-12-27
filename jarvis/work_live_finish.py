"""Finish one live run: stored brief, recorded approval, one new delivery folder (AC2LIVEFINISH1).

``finish`` gives ``work_finish.finish_run`` its real parts. The brief is the file that
``work_brief_store`` wrote for the item of the run, the approval is the operator's own record in
the ledger, and the result goes to ``<deliveries>/<project folder>-teslim-<run id>``. That name
depends on nothing but the run, so a call after a restart finds the first delivery there. The last
line of its page names the run; a folder that this run did not write is never its delivery.

The order of a delivery: the checks run again and the result is built beside its place; then,
under one lock per run, the short questions (run, stop, approval, place), the claim in the ledger,
one rename, the page read back, the receipt. The system gives the lock back when the process
dies, so whoever holds it knows that no other call is between a claim and its receipt.

Every folder is an argument without a default. Nothing calls this yet: AC2LIVEWIRE1 does.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

from jarvis import n6_lease, stage_git, work_brief_store, work_deliver, work_intake
from jarvis.clarify import ProjectBrief
from jarvis.work_checks import CheckRefused, run_check
from jarvis.work_contract import contract
from jarvis.work_finish import ABSENT, UNREADABLE, Answer, Delivered, Finished, _Call, _claims, _ended, _version
from jarvis.work_ledger import RunState, WorkRun
from jarvis.work_plan import Plan, Refusal

__all__ = ["finish"]

#: The run ids of the intake; the group is the item id, which names the brief file.
_RUN = re.compile(r"item-([0-9a-f]{16})(?:-(?:[2-9]|[1-9][0-9]))?", re.ASCII)
#: The last line of the page; the way back to a delivery whose receipt was lost.
_PAGE_RUN = "Bu teslimin iş numarası: "


def finish(
    core: Any,
    run_id: str,
    *,
    briefs: str | os.PathLike[str],
    deliveries: str | os.PathLike[str],
    scratch: str | os.PathLike[str],
    boot_id: str,
    clock: Callable[[], datetime],
    notify: Callable[[str, str, str | None, int | None], object],
    how_to_run: tuple[str, ...],
    answer: Answer | None = None,
    halt: Callable[[float], object] | None = None,
) -> Finished | Refusal:
    """Take one run as far towards its end as it may go; never raises.

    ``briefs`` is the folder given to ``work_brief_store.write_brief``. It, ``deliveries`` and
    ``scratch`` must exist and be plain local folders, so that a wrong or unmounted folder never
    reads as "there is no brief"; the first two must also be given by their real path, with no
    link on the way. ``scratch`` lies outside the project folder. ``answer.accepted`` holds every
    number accepted so far, over all cards. ``how_to_run`` may have one line fewer than
    ``work_deliver`` takes: the page also names the run. The other arguments and the results are those of ``finish_run``.

    A brief that is not there ends an ACCEPTING run in needs_input. A brief that cannot be read
    ends nothing, and neither does a missing one once the result is accepted: put the file back
    and call again. When the delivery was refused after the last yes, the acceptance is already
    recorded: call again without an answer. ``busy`` means that another call delivers this run.
    """
    try:
        return _Live(core, run_id, briefs, deliveries, scratch, boot_id, clock, notify,
                     how_to_run, answer, halt).finish()
    except Exception as exc:  # the store or an injected part failed: nothing is known to be done
        return Refusal("unavailable", f"the finish step stopped: {type(exc).__name__}")


@dataclass(slots=True)
class _Live:
    core: Any
    run_id: str
    briefs: Any
    deliveries: Any
    scratch: Any
    boot_id: str
    clock: Callable[[], datetime]
    notify: Callable[[str, str, str | None, int | None], object]
    how_to_run: tuple[str, ...]
    answer: Answer | None
    halt: Callable[[float], object] | None
    brief: ProjectBrief = ProjectBrief()  # an empty one has no hash that a run could have recorded
    plan: Plan | None = None
    home: str = ""  # the deliveries folder as this call found it
    prepared: work_deliver.Prepared | None = None  # built beside its place, not delivered yet
    jarvis_repo: bool = False
    last: datetime = datetime.min.replace(tzinfo=timezone.utc)  # the newest time seen
    refused: bool = False  # nothing was delivered: only the claim is still to be given back

    def finish(self) -> Finished | Refusal:
        named = _RUN.fullmatch(self.run_id) if type(self.run_id) is str else None
        if named is None:
            return Refusal("input", "invalid run id")
        if type(self.boot_id) is not str or not self.boot_id:  # each move records it for the recovery
            return Refusal("input", "invalid boot id")
        for name in ("briefs", "deliveries", "scratch"):
            refused = self._folder_refusal(name)
            if refused is not None:
                return refused
        events = self.core.memory.work_events(self.run_id)
        bound = next((payload for payload in _latest_first(events) if "plan" in payload), None)
        if bound is None:
            return Refusal("unknown_run", "no such run, or it has no plan")
        # The clock may have stepped back since the run wrote its last event.
        self.last = max(self.last, *(event.at for event in events))
        root = bound["project_root"]
        # Windows has many names for one folder; the approval was given for exactly this one.
        if type(root) is not str or work_intake._real_target(root) != root:
            return Refusal("repo", "the project folder is not one real local path")
        try:
            work_deliver._outside(Path(root), Path(self.scratch) / "export")
        except work_deliver.DeliverRefused:
            return Refusal("input", "scratch lies in the project folder")
        self.plan, self.jarvis_repo = Plan.from_dict(bound["plan"]), bound.get("jarvis_repo") is True

        state = work_brief_store.read_brief_state(self.briefs, named[1])
        if state == "missing":  # also the answer when the folder itself went away since the look above
            gone = self._folder_refusal("briefs")
            if gone is not None:
                return gone
            try:
                no_file = self._no_file(named[1])
            except OSError:
                return Refusal("input", "briefs is not a plain local folder")
            if no_file:
                return self._no_brief(root, _version(events))
            state = work_brief_store.read_brief_state(self.briefs, named[1])  # it is back by now
        file = Path(self.briefs) / work_brief_store.DIR_NAME / f"{named[1]}.json"
        brief = work_intake._read_brief(file) if state == "ready" else None
        if brief is None:
            return Refusal("brief", "the brief file cannot be read")
        # The intake bound the brief with the real path of its folder; finish_run compares the hash.
        self.brief = replace(brief, target_location=work_intake._real_target(brief.target_location))
        return self._finish_run(root)

    def _folder_refusal(self, name: str) -> Refusal | None:
        try:
            path = work_brief_store._home(getattr(self, name))
            real = os.path.realpath(path, strict=True)
            if name == "scratch":
                # The TEMP of the caller, which Windows may give by its short name, or a link that may
                # lead to a share: the real folder must be local too, and only that one is used.
                self.scratch = path = work_brief_store._home(real)
        except (OSError, ValueError, TypeError):
            real = path = None
        if path is None or os.path.normcase(real) != os.path.normcase(path):
            return Refusal("input", f"{name} is not a plain local folder")
        return None

    def _no_file(self, item: str) -> bool:
        """Whether the folder of the briefs is there without this one; no folder raises."""
        return f"{item}.json".casefold() not in _listed(Path(self.briefs) / work_brief_store.DIR_NAME)

    def _home_id(self) -> str:
        """The deliveries folder itself, not only its name: another one may take that later."""
        info = os.stat(self.deliveries)
        real = os.path.normcase(os.path.realpath(self.deliveries, strict=True))
        return f"{info.st_dev}:{info.st_ino}:{real}"

    def _finish_run(self, root: str) -> Finished | Refusal:
        self.home = self._home_id()
        return _ended(_LiveCall(
            self.core, self.run_id, self.brief, root, self.scratch, self.boot_id,
            self._time if callable(self.clock) else self.clock, self._approval, self._publish,
            self._delivered, self.notify, self.answer, self.halt, self.home, live=self))

    def _no_brief(self, root: str, version: int) -> Finished | Refusal:
        """End an ACCEPTING run; ``version`` was read before the run, so a later move wins."""
        run = self.core.memory.latest_work_run(self.run_id)
        # finish_run asks every other question first; "brief" is its answer to an empty brief when
        # only the brief is wrong, and up to there it writes nothing.
        got = self._finish_run(root)
        if type(got) is not Refusal or got.code != "brief":
            return got
        state = run.resume_state if run.state is RunState.INTERRUPTED else run.state
        if state is not RunState.ACCEPTING:  # accepted, perhaps delivered: this must not fail the run
            return Refusal("brief", "the brief file is missing")
        call = _Call(self.core, self.run_id, self.brief, root, self.scratch, self.boot_id, self._time,
                     self._approval, self._publish, self._delivered, self.notify, None, self.halt,
                     version=version)
        if run.state is RunState.INTERRUPTED:
            run = call._move(run, state)
        return call._stop(run, "the brief file is missing")

    def _approval(self, run_id: str, now: datetime) -> str | None:
        refused = self.core.project_approval_refusal(run_id, at=now)
        if refused is not None:
            return refused
        approval = next(payload["approval"] for payload in
                        _latest_first(self.core.memory.work_events(run_id)) if "approval" in payload)
        # core also takes a read-back for a small run; the live chain builds on the operator's yes only
        return None if approval["approver"] == "operator" else "the approval is not the operator's"

    def _place(self, root: str) -> Path:
        return Path(self.deliveries) / f"{Path(root).name}-teslim-{self.run_id}"

    def _time(self) -> datetime:
        """The newest time seen, never the raw clock: it may step back over the end of an approval."""
        try:
            self.last = max(self.clock(), self.last).astimezone(timezone.utc)
        except Exception:  # after a refusal a clock that fails may not keep the claim
            if not self.refused:
                raise
        return self.last

    @contextmanager
    def _alone(self) -> Iterator[bool]:
        """The lock of this run in the folder of its deliveries; False when another call holds it."""
        name = Path(self.deliveries) / f".teslim-{self.run_id}"
        try:
            with n6_lease._locked(name) as alone:
                yield alone
        finally:
            if os.name == "nt":  # Windows deletes no file that another call has open
                with suppress(OSError):
                    os.unlink(f"{name}.lock")

    def _held(self) -> bool:
        """Whether another call holds the lock now; creates no lock file, for a holder has made it."""
        try:
            if not os.path.lexists(Path(self.deliveries) / f".teslim-{self.run_id}.lock"):
                return False
            with self._alone() as alone:
                return not alone
        except OSError:  # the holder is just deleting it
            return False

    def _elsewhere(self, claims: list[dict], root: str) -> bool:
        """Whether this is not the folder of the open claim, or lies in the project."""
        claim = next(each for each in claims if each.get("delivery") == "claimed")
        try:
            work_deliver._outside(Path(root), self._place(root))
        except (work_deliver.DeliverRefused, OSError):
            return True
        return claim.get("home") != self.home

    def _prepare(self, commit: str, root: str) -> Refusal | None:
        """All that is slow or can fail, before anything is claimed; no trace at the place."""
        place = self._place(root)
        try:
            if os.path.lexists(place):  # it would cost the checks for nothing
                return _TAKEN
            checks = self._check_again(commit, root)
        except Exception as exc:
            return Refusal("check_not_run", f"the checks for the page stopped: {type(exc).__name__}")
        if type(checks) is Refusal:
            return checks
        how = self.how_to_run
        if type(how) is tuple and how:  # prepare refuses anything else
            how = (*how, f"{_PAGE_RUN}{self.run_id}")
        got = work_deliver.prepare(root, commit, place, brief=self.brief, checks=checks, how_to_run=how)
        if type(got) is work_deliver.DeliverRefused:
            return Refusal(got.code, f"{got.code}: {got}")
        self.prepared = got
        return None

    def _last_look(self, now: datetime, root: str) -> Refusal | None:
        """The preparation took time: ask again what may have changed, without anything slow."""
        refused = self._approval(self.run_id, now)
        if refused is not None:
            return Refusal("approval", f"the approval does not cover the delivery: {refused}")
        if self._home_id() != self.home:  # the claim would name a folder that is not the one in use
            return Refusal("input", "the deliveries folder was replaced")
        return _TAKEN if os.path.lexists(self._place(root)) else None

    def _publish(self, run_id: str, commit: str, _root: str) -> Delivered | Refusal | None:
        """Right after the claim. A Refusal gives it back, so there is none after the rename."""
        got = work_deliver.publish(self.prepared)
        if type(got) is work_deliver.DeliverRefused:
            self.refused = True
            return Refusal(got.code, f"{got.code}: {got}")
        page = work_deliver._read_page(got)  # an error keeps the claim, as None does
        return Delivered(got.commit, str(got.page)) if _names(page, run_id, commit) else None

    def _check_again(self, commit: str, root: str) -> tuple | Refusal:
        """The checks of the page, run on a fresh export of exactly this commit.

        finish_run keeps its results to itself. A check that does not pass now delivers nothing.
        """
        checks = {check.check_id: check for check in self.plan.checks}
        done: list[tuple] = []
        with tempfile.TemporaryDirectory(
                prefix="jarvis-page-", dir=os.fspath(self.scratch), ignore_cleanup_errors=True) as folder:
            stage = stage_git.export_commit(root, commit, folder)
            for item in contract(self.brief).items:
                if item.manual:
                    done.append((None, None))
                    continue
                check = checks[item.check_id]
                if self._halted(check.timeout_seconds):
                    return _STOPPED
                try:
                    result = run_check(
                        check.argv, stage=stage, timeout_s=check.timeout_seconds,
                        output_cap=check.output_cap_bytes, jarvis_repo=self.jarvis_repo)
                except CheckRefused as exc:
                    return Refusal("check_not_run", f"example {item.number}: {exc.code}")
                if result.timed_out or result.truncated or result.exit_code != 0:
                    return Refusal("check_failed", f"example {item.number} did not pass again")
                done.append((check.argv, result))
        return tuple(done)

    def _halted(self, seconds: float) -> bool:
        return self.halt is not None and self.halt(seconds) is not None

    def _delivered(self, run_id: str, commit: str, root: str) -> Delivered | str | None:
        """What this run delivered before its receipt was lost; starts no delivery.

        ABSENT: nothing is there. None: what is there is not from this run. UNREADABLE: nobody can
        say, and a link counts as that too; finish_run then keeps the claim.

        Accepted: when the program died between the rename and the receipt and a person moved the
        finished folder away before the next call, the same result of the same commit is written once
        more to the empty place. Only the page and the result folder are proved: a file that somebody
        took out of the export after the rename still ends in DONE.
        """
        place = self._place(root)
        done = work_deliver.Delivered(place, place / work_deliver.PAGE, commit)
        try:
            work_deliver._outside(Path(root), place)
            if not work_deliver._exists_unlinked(place):
                # publish renames once and the lock is ours, so nothing at the place is no delivery.
                # Only a listing says so, and only one of the folder that this call began with.
                if place.name.casefold() in _listed(self.deliveries) or self._home_id() != self.home:
                    return UNREADABLE
                return ABSENT
            if not stat.S_ISDIR(os.lstat(place).st_mode):
                return None
            try:
                page = work_deliver._read_page(done)
            except FileNotFoundError:  # only a listing says that a part is missing
                parts = {work_deliver.PAGE.casefold(), work_deliver.RESULT.casefold()}
                return UNREADABLE if parts <= _listed(place) else None
        except (work_deliver.DeliverRefused, OSError):  # a link or an unreadable folder proves nothing
            return UNREADABLE
        return Delivered(commit, str(done.page)) if _names(page, run_id, commit) else None


@dataclass(slots=True)
class _LiveCall(_Call):
    """finish_run with the delivery prepared before the lock of the run, and claimed under it."""

    live: Any = None

    def _deliver(self, run: WorkRun, commit: str) -> Finished | Refusal:
        live = self.live
        payloads = _latest_first(self.core.memory.work_events(self.run_id))
        claimed, returned = _claims(payloads)
        try:
            if claimed == returned:  # an open claim is only looked up, under the lock
                refused = live._prepare(commit, self.root)
                if refused is not None:
                    if refused.code == _TAKEN.code and live._held():  # it is that caller's delivery
                        return _BUSY
                    return Refusal("not_delivered", refused.detail)
            elif live._elsewhere(payloads, self.root):
                # A lock file here would keep nobody out, so none is written. Without the lock the
                # claim is never given back, so this call names no folder, and no new claim is made:
                # any later event makes it refuse.
                self.home = ""
                return _Call._deliver(self, run, commit)
            with live._alone() as alone:
                if not alone:
                    return _BUSY
                # The ledger is read again in there: this says which state the run went to.
                return self._moved(run) or _Call._deliver(self, run, commit)
        finally:
            if live.prepared is not None:
                work_deliver.discard(live.prepared)

    def _moved(self, run: WorkRun) -> Refusal | None:
        state = self.core.memory.latest_work_run(self.run_id).state
        return None if state is run.state else Refusal("not_delivered", f"the run is {state.value} now")

    def _ready(self, run: WorkRun) -> Refusal | None:
        try:
            refused = _STOPPED if self._halted() else self.live._last_look(self._now(run), self.root)
        except Exception as exc:  # nothing is claimed yet
            return Refusal("not_delivered", f"the last questions stopped: {type(exc).__name__}")
        return self._moved(run) if refused is None else Refusal("not_delivered", refused.detail)


def _names(page: bytes | None, run_id: str, commit: str) -> bool:
    """Whether one and the same page names this commit first and this run last."""
    head = f"{work_deliver._HEADER}{commit}\n".encode()
    last = f"\n  {_PAGE_RUN}{run_id}\n".encode()
    return page is not None and page.startswith(head) and page.endswith(last)


_TAKEN = Refusal("destination_exists", "destination_exists: this run did not write that folder")
_BUSY = Refusal("busy", "another caller is delivering this result")
_STOPPED = Refusal("stopped", "the caller stopped the finish step before the delivery")


def _listed(folder: str | os.PathLike[str]) -> set[str]:
    return {name.casefold() for name in os.listdir(folder)}


def _latest_first(events: list) -> list[dict]:
    return [json.loads(event.payload_json) for event in reversed(events)]
