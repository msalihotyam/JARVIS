# pyright: strict
"""PM26A S3: production ports for jarvis.work_driver, judged on JARVIS's side.

The worker owns every byte of the stage: its config, refs, objects and hooks.
So no port runs git in the stage. The first judgement port (scope_check, which
the driver calls before any other judgement) reads the stage tip by pure
Python, imports it with stage_git.import_commit into the per-run JARVIS repo
and pins it at refs/jarvis/judged/<run>/<slice>. Every later port reads only
that pin, so a stage that moves after the pin changes nothing that was judged.

scope comes from diff-tree in the JARVIS repo; checks, regression and the
fixture hash run on a git-free export of the pinned commit; review, evidence
and the tree hash read the pinned commit. All git goes through stage_git.run.

S4: apply moves the pin onto refs/heads/jarvis/<run>/main in the target in one
atomic update-ref transaction with its record, refs/jarvis/applied/<run>/
<sha256(key)>/{old,new}. applied reads only that record; undo restores the
recorded old under the same expected-value transaction.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import re
import sqlite3
import tempfile
import time
import types
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast

from jarvis import n6_lease, stage_git, write_scope
from jarvis.notify import NotificationCore
from jarvis.work_checks import CheckResult, PrecheckResult, run_check as _run_check
from jarvis.work_evidence import EvidenceReceipt
from jarvis.work_ledger import EventKind, WorkEvent, WorkLedgerError, WorkStep, event_payload_json
from jarvis.work_regress import RegressionVerdict, TestResult, compare_results, parse_output
from jarvis.write_stage import Stage, StageError, StageManager

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from datetime import datetime, timedelta

    from jarvis.contracts import MemoryStore
    from jarvis.work_review import GateDecision

_T = TypeVar("_T")
_Repo = str | os.PathLike[str]

_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_RESUMED_CUT = "resumed_cut"  # the mark the resume of a run writes for the slice a restart cut
_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
# DRIVERLEASE1: life of the per-run driver lease. DRIVERLEASE1-PSFIX F1: longer than the longest
# single blocking call (a check's 900 s timeout), and renewed around every non-write port call.
_DRIVER_TTL_S = 1800.0
# DRIVERLEASE1-PSFIX F4/F6: the lease lock is non-blocking, so momentary contention is retried.
_LOCK_TRIES = 5
_LOCK_WAIT_S = 0.05
_BRANCH = re.compile(rf"jarvis/({_ID})/({_ID})")


def _renewing(port: Any, keep: Callable[[], None]) -> Any:
    """Wrap a port so the leases of the slice are renewed before and after each call."""
    if port is None:
        return None

    def call(*args: Any, **kwargs: Any) -> Any:
        keep()
        try:
            return port(*args, **kwargs)
        finally:
            keep()
    return call


class _Kept:
    """A worker whose every method call renews the leases of the slice (F1: long start and collect)."""

    def __init__(self, inner: Any, keep: Callable[[], None]) -> None:
        self._inner, self._keep = inner, keep

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        return _renewing(attr, self._keep) if callable(attr) else attr

# Casefolded. These pass _ID but name git refs, update-ref's stdin verbs or Windows devices.
_RESERVED = frozenset({
    "head", "fetch_head", "orig_head", "merge_head", "refs", "main", "update", "start", "delete",
    "prepare", "commit", "verify", "create", "option", "con", "prn", "aux", "nul",
    *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))})


class _StageFields(Protocol):
    """A stage as _identity sees it: rebuilt from the ledger, so no field is trusted yet."""

    @property
    def target(self) -> object: ...
    @property
    def path(self) -> object: ...
    @property
    def branch(self) -> object: ...
    @property
    def base(self) -> object: ...

def _payload(event: WorkEvent) -> dict[str, Any]:
    return json.loads(event.payload_json)


_CALL = "model_call"  # the gate name of the row that one model call leaves in the run's record
CALLS_USED_UP = "the job's model-call budget is used up"
_SPEND_TRIES = 20  # each lost try is a row another writer of this record put first


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """One JSON object of a row; a key that stands there twice hides its first value, so it is refused."""
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("repeated key")
    return found


def model_calls(store: Any, run_id: str) -> int | None:
    """How many model calls the run's own record holds (VXBUDGET1): one row per writer or reviewer start.

    None when the record, or one row of it, cannot be read: the caller counts that as budget spent."""
    try:
        rows: list[Any] = [json.loads(event.payload_json, object_pairs_hook=_once)
                           for event in store.work_events(run_id)]
        return sum(1 for row in rows if row.get("gate") == _CALL)  # a row that is no object has no get
    except Exception:  # noqa: BLE001 - an unreadable count is unknown
        return None


def cut_sessions(events: Any, key: str) -> tuple[int, int]:
    """What a restart took from the slice: its cut marks, and the sessions its events tell of (PROJRESUME3).

    A child that is killed writes no last row of its slice, so the attempt of the row knows nothing of the
    sessions it had; each of them left a "running" event. (0, 0) for a slice that no resume has marked."""
    rows = [(event, _payload(event)) for event in events if event.step_key == key]
    cuts = sum(_RESUMED_CUT in row for _event, row in rows)
    return cuts, cuts and sum(
        row.get("state") == "running" and event.kind == EventKind.STEP_STATE for event, row in rows)


class _Counted:
    """A worker whose every start is first counted as one model call."""

    def __init__(self, inner: Any, spend: Callable[[str], None]) -> None:
        self._inner, self._spend = inner, spend

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def start(self, *args: Any, **kwargs: Any) -> Any:
        self._spend("writer")
        return self._inner.start(*args, **kwargs)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(repo: _Repo, *args: str, input: bytes | None = None) -> bytes:
    try:
        return stage_git.run(repo, *args, input=input)  # pyright: ignore[reportUnknownMemberType]
    except (stage_git.StageGitError, ValueError) as exc:
        raise StageError(str(exc)) from exc


def _oid(value: object) -> str:
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace").strip()
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise StageError("git returned no object id")
    return value


def _identity(manager: StageManager, stage: _StageFields) -> tuple[str, str]:
    """Return (run, slice) when the stage is exactly what the manager derives."""
    branch, path, target = stage.branch, stage.path, stage.target
    match = _BRANCH.fullmatch(branch) if isinstance(branch, str) else None
    # A None path would raise TypeError from Path() instead of refusing.
    if (match is None
            or match[2].casefold() == "main"
            or not _OID.fullmatch(str(stage.base))
            or not isinstance(path, (str, PurePath))
            or not isinstance(target, (str, PurePath))):
        raise StageError("stage identity mismatch")
    expected = Path(manager.root) / match[1] / match[2]
    if (Path(path) != expected
            or Path(path).resolve() != expected.resolve()
            or Path(target).resolve() == Path(path).resolve()):
        raise StageError("stage identity mismatch")
    return match[1], match[2]


def _changes(repo: _Repo, base: str, commit: str) -> list[dict[str, object]]:
    """Rebuild write_scope.check change dicts from the JARVIS repo."""
    raw = _git(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames",
               "--end-of-options", base, commit).split(b"\0")
    numstat = _git(repo, "diff-tree", "-r", "-z", "--numstat", "--no-renames",
                   "--end-of-options", base, commit).split(b"\0")
    try:
        binary: dict[bytes, bool] = {}
        for line in numstat[:-1]:
            added, deleted, path = line.split(b"\t", 2)
            binary[path] = added == b"-" and deleted == b"-"
        if raw[-1] or len(raw) % 2 != 1:
            raise ValueError("odd raw diff")
        changes: list[dict[str, object]] = []
        for meta, path in zip(raw[:-1:2], raw[1:-1:2]):
            old, new, _, oid, status = meta.decode("ascii").split(" ")
            old = old.removeprefix(":")
            # ponytail: one cat-file per changed file; --batch-check if scope slows.
            size = 0 if new in ("000000", "160000") else int(
                _git(repo, "cat-file", "-s", _oid(oid)))
            changes.append({
                "status": status, "path": path.decode("utf-8"), "old_path": None,
                "old_mode": old, "new_mode": new, "size": size,
                "binary": binary[path], "reparse": new == "120000"})
    except (ValueError, KeyError) as exc:
        raise StageError("unparseable git diff") from exc
    return changes


def _ref(repo: _Repo, ref: str) -> str | None:
    """The value of a plain ref, None when absent; a symbolic ref fails closed."""
    listing = ("for-each-ref", "--format=%(refname) %(objectname) %(symref)")
    lines = _git(repo, *listing, ref).decode("utf-8", "replace").splitlines()
    if not lines:
        # for-each-ref skips a broken ref with rc 0, so absence needs checks that fail on one.
        try:
            # The full name tells ref itself from what rev-parse would guess, like refs/tags/<ref>.
            named = _git(repo, "rev-parse", "--revs-only", "--symbolic-full-name",
                         "--end-of-options", ref).decode("utf-8", "replace").strip()
            # A named lookup binary-searches a "sorted" packed-refs and can step over a bad line.
            rows = _git(repo, *listing).decode("utf-8", "replace").splitlines()
            # rev-parse steps past a zero OID file to a same-named tag, and the transaction misses it.
            present = named == ref or (Path(repo) / ".git" / ref).is_file()
            if not present:
                _git(repo, "update-ref", "--no-deref", "--stdin",
                     input=f"start\nverify {ref}\nprepare\nabort\n".encode())
        except StageError as exc:
            raise StageError(f"broken ref refused: {ref}: {exc}") from exc
        if not present:
            return None
        # ref exists but the named listing missed it: a broken file, listed nowhere, or a loose
        # ref under a directory another branch spelled in another case, listed by that name.
        lines = [row for row in rows if row.split(" ")[0].casefold() == ref.casefold()]
        if not lines:
            raise StageError(f"broken ref refused: {ref}")
    fields = lines[0].split(" ")
    if len(lines) != 1 or len(fields) != 3 or fields[0].casefold() != ref.casefold():
        raise StageError("unexpected ref listing")
    if fields[2]:
        raise StageError(f"symbolic ref refused: {ref}")
    return _oid(fields[1])


def _refuse_checked_out(target: _Repo, ref: str) -> None:
    """Raise when any worktree of target has ref checked out, or may have it."""
    # git reports a garbage, directory, missing or over-deep worktree HEAD as rc 0 with a
    # zero HEAD, and skips an unreadable worktree record, so neither reads as "not checked out".
    records = _git(target, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    gitdir = Path(target) / ".git"
    try:
        linked: list[str] = os.listdir(gitdir / "worktrees")
    except FileNotFoundError:
        linked = []
    except OSError as exc:
        raise StageError("unreadable worktree records") from exc
    if records.pop() or len(records) != 1 + len(linked):
        raise StageError("worktree records do not match git's listing")
    for record in records:
        attrs = record.decode("utf-8", "surrogateescape").split("\0")
        head = next((a[5:] for a in attrs if a.startswith("HEAD ")), "")
        branches = [a[7:] for a in attrs if a.startswith("branch ")]
        if not _OID.fullmatch(head) or not head.strip("0") or not (branches or "detached" in attrs):
            raise StageError("unreadable worktree HEAD")
        # NTFS and APFS fold ref names: HEAD naming Int moves when int moves.
        if any(branch.casefold() == ref.casefold() for branch in branches):
            raise StageError(f"integration ref is checked out: {ref}")
    # A paused rebase lists as detached, and finishing it force-moves the branch it names.
    for base in (gitdir, *(gitdir / "worktrees" / name for name in linked)):
        for state in ("rebase-merge", "rebase-apply"):
            try:
                head = (base / state / "head-name").read_bytes()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                raise StageError("unreadable rebase state") from exc
            if head.decode("utf-8", "surrogateescape").strip().casefold() == ref.casefold():
                raise StageError(f"integration ref is checked out: {ref}")


def _transact(repo: _Repo, *lines: str) -> None:
    body = "\n".join(("start", *lines, "prepare", "commit")) + "\n"
    _git(repo, "update-ref", "--no-deref", "--stdin", input=body.encode())


def keep_row(store: MemoryStore, name: str, run_id: str, boot_id: str, clock: Callable[[], datetime],
             lease: timedelta) -> None:
    """Renew the ledger lease of one target, which ends sooner than the driver lease.

    A port call without a time limit (a review) or a machine asleep may outlast it. Then the store takes it again,
    unless another run had an overlapping target in between. A busy store is waited for only while our last stored
    row is still live. Raises WorkLedgerError for a lost row.
    """
    ledger = cast(Any, store)
    try:
        ledger.keep_work_lease(name, run_id, boot_id, now=clock(), lease=lease)
    except sqlite3.Error as exc:
        rows: list[dict[str, Any]]
        try:
            rows = ledger.work_leases(name.replace("\\", "/").upper().casefold())  # the key the store keeps
        except sqlite3.Error:
            rows = []  # it cannot be shown to be ours
        last = rows[-1] if rows else None
        if (last is None or (last["run_id"], last["boot_id"]) != (run_id, boot_id)
                or last["expires_at"] <= clock()):  # read again: the wait took time
            raise WorkLedgerError("work lease ran out while the store was busy") from exc


def build_ports(*, store: MemoryStore, manager: StageManager, target: _Repo,
                lease_target: str | Sequence[str],
                run_id: object, boot_id: object, clock: Callable[[], datetime], lease: timedelta,
                targets: dict[str, str], jarvis_repo: bool, checks: Sequence[Sequence[str]],
                base_result: TestResult, locked_fixture_hash: str,
                fixture_hash: Callable[[Path], str], review: Callable[[Stage, str], GateDecision],
                plan_hash: str, worker: Callable[..., object], route: Callable[..., object],
                task: Callable[..., object], budget_exhausted: Callable[[], object],
                needs_input: Callable[..., object], verify_cwd: Callable[[Stage], object],
                link_rescan: Callable[[Stage], Iterable[str]],
                run_check: Callable[..., CheckResult] = _run_check,
                binary_targets: Iterable[str] = (),
                lease_dir: object = None, held_lease: object = None,
                wrap_checks: Callable[..., Callable[..., Any]] | None = None,
                wrap_regress: Callable[..., Callable[..., Any]] | None = None,
                model_call_cap: object = None,
                reserve_review: Callable[[Callable[[], None]], None] | None = None) -> types.SimpleNamespace:
    """Return the ports object jarvis.work_driver.drive expects.

    lease_target is the literal relative name the lease is held under, or a
    sequence of them, all claimed per step or none.
    lease_dir (DRIVERLEASE1) adds a fenced cross-process driver lease per run at
    <lease_dir>/<run_id>.json, taken before the targets; None keeps the old ports.
    held_lease (AC2CHILD1) is that lease when the caller already holds it: the ports check
    and renew it, but never take a new one and never release it.
    review(stage, diff) returns a work_review.GateDecision; fixture_hash(dir)
    hashes the fixtures of a git-free export of the judged commit.
    wrap_checks and wrap_regress (AC2LIVEWIRE1) get the finished check port and give the one to use
    instead: work_live_review.LiveReview holds there what the reviewer has to see. Both or neither.
    model_call_cap (VXBUDGET1) is the plan's model-call limit: every writer start and every review
    writes one row to the run's record before it runs, and at the limit none starts. None counts nothing.
    reserve_review (PROJLIVE1) is handed the act that writes the row of a review; whoever starts the
    reviewer does it as the last thing before the start, so a review refused earlier costs no call.
    None: the row is written before the review port is asked.
    """
    if (wrap_checks is None) is not (wrap_regress is None):
        raise StageError("wrap_checks and wrap_regress belong together")
    # run_id reaches ref names and update-ref's stdin, so a newline would inject transaction lines.
    if (type(run_id) is not str or not re.fullmatch(_ID, run_id)
            or run_id.casefold() in _RESERVED):
        raise StageError("invalid run or slice identifier")
    # PSFIX: a non-str owner persisted in the lease file would refuse every later claim of the run.
    if type(boot_id) is not str or not boot_id:
        raise StageError("boot_id must be a non-empty string")
    if lease_dir is not None and not isinstance(lease_dir, PurePath):
        raise StageError("lease_dir must be a path")
    if held_lease is not None and (
            not isinstance(held_lease, n6_lease.Lease) or lease_dir is None
            or held_lease.owner != boot_id or held_lease.slice_id != run_id):
        raise StageError("held_lease must be this run's driver lease in lease_dir")
    # _ID admits no '.', so the run's lease file cannot leave lease_dir.
    driver = None if lease_dir is None else Path(lease_dir) / f"{run_id}.json"
    target = Path(target)
    notifier = NotificationCore(write=store.append_work_event, events=store.work_events)

    def events():
        return store.work_events(run_id)

    def next_seq():
        history = events()
        return history[-1].seq + 1 if history else 1

    def append_event(kind: EventKind, step_key: str | None, payload: Mapping[str, object],
                     idempotency_key: str | None = None):
        event = WorkEvent(run_id, next_seq(), kind, clock(), step_key, event_payload_json(payload))
        return store.append_work_event(event, idempotency_key=idempotency_key)

    def notify(point: str, dedupe_key: str, step_key: str | None, seq: int | None = None):
        return notifier.notify(run_id, point, dedupe_key, seq=next_seq() if seq is None else seq,
                               at=clock(), step_key=step_key)

    leased = (lease_target,) if isinstance(lease_target, str) else tuple(lease_target)
    if not leased:
        raise StageError("no lease target")

    # The driver lease these ports write under, at most one.
    held: list[n6_lease.Lease] = [] if held_lease is None else [held_lease]
    rows: list[str] = []  # the targets this slice has leased now: between its claim and its release
    lost: list[str] = []  # those of them another run may have had since: no fenced write of this slice after that

    def _lease_call(fn: Callable[..., _T], *args: object) -> _T:
        # F5: an unusable lease_dir or lock file is a typed refusal, never a raw OSError.
        try:
            return fn(driver, *args)
        except OSError as exc:
            raise n6_lease.Fenced(f"driver lease for {run_id} unusable: {exc}") from exc

    def _renew() -> n6_lease.Lease | None:
        # PSFIX2 F2: None is a stale epoch or momentary lock contention; only the latter is retried.
        for _ in range(_LOCK_TRIES):
            got = _lease_call(n6_lease.renew, held[0], _DRIVER_TTL_S, clock().timestamp())
            if got is not None or not lease_check(held[0]):
                return got
            time.sleep(_LOCK_WAIT_S)
        return None

    def driver_claim() -> n6_lease.Lease | None:
        if driver is None:
            return None
        # A lease still held (a fenced step skipped its release) is renewed, never re-acquired.
        if held:
            got = _renew()
            if got is None:
                # The token is dropped only once lost; a still-current one stays for the next claim.
                # The caller's lease stays even then: a new claim would drive a run the caller has lost.
                if held_lease is None and not lease_check(held[0]):
                    held.clear()
                raise n6_lease.Fenced(f"driver lease for {run_id} could not be renewed")
            held[0] = got
            return got
        got = _lease_call(n6_lease.acquire, boot_id, run_id, _DRIVER_TTL_S, clock().timestamp())
        if got is None:  # live elsewhere, stale, locked or unreadable: fail closed
            raise n6_lease.Fenced(f"driver lease for {run_id} is not ours")
        held.append(got)
        return got

    def keep() -> None:
        # F1: renew around every non-write port call; a lost lease is left to the next fenced write.
        if held:
            with contextlib.suppress(n6_lease.Fenced):
                got = _renew()
                if got is not None:
                    held[0] = got
                elif not lease_check(held[0]):
                    return
                # else its lock was busy and the lease is still ours: the rows end sooner and are seen to all the same
                for name in rows:
                    try:
                        keep_row(store, name, run_id, boot_id, clock, lease)
                    except Exception:  # noqa: BLE001 - told by the next fenced write, whatever it was
                        lost.append(name)

    def driver_release() -> None:
        if held_lease is not None:
            return  # the caller still needs it for the next step and releases it itself
        # F4: the token is dropped only once released, or once lost to expiry (nothing to give back).
        for _ in range(_LOCK_TRIES if held else 0):
            if (_lease_call(n6_lease.release, held[0], clock().timestamp())
                    or not _lease_call(n6_lease.check, held[0], clock().timestamp())):
                held.clear()
                return
            time.sleep(_LOCK_WAIT_S)
        if held:
            raise n6_lease.Fenced(f"driver lease release for {run_id} refused")

    def lease_claim(step: WorkStep):
        # All or nothing: the driver lease first, then every target; a refusal gives back all taken.
        driven = driver_claim()
        claims: list[dict[str, Any]] = []
        try:
            for name in leased:
                claims.append(store.claim_work_lease(name, run_id, boot_id, now=clock(), lease=lease))
            # F3: a claimant that stalled past the TTL here may have lost the run to a successor.
            if driven is not None and not lease_check(driven):
                raise n6_lease.Fenced(f"driver lease for {run_id} lost during the target claims")
        except BaseException:
            for name in leased[:len(claims)]:
                with contextlib.suppress(Exception):
                    store.release_work_lease(name, run_id, boot_id, now=clock())
            with contextlib.suppress(Exception):
                driver_release()
            raise
        rows[:] = leased
        lost.clear()
        if driven is not None:
            return driven
        return claims[0] if len(claims) == 1 else tuple(claims)

    def lease_release(step: WorkStep):
        failure: Exception | None = None
        rows.clear()
        for name in leased:
            try:
                store.release_work_lease(name, run_id, boot_id, now=clock())
            except Exception as error:  # every target is tried before the first failure surfaces
                failure = failure or error
        try:
            driver_release()
        except Exception as error:
            failure = failure or error
        if failure is not None:
            raise failure

    def lease_fenced(held_lease: n6_lease.Lease, write: Callable[[], object]) -> bool:
        if lost:
            return False
        started: list[bool] = []

        def run() -> object:
            started.append(True)
            return write()

        for _ in range(_LOCK_TRIES):
            try:
                # lease_fenced is only exposed when driver is not None (see the return below).
                if n6_lease.fenced(cast(Path, driver), held_lease, clock().timestamp(), run):
                    return True
            except OSError as exc:
                if started:  # the write's own error is not the lease's
                    raise
                raise n6_lease.Fenced(f"driver lease for {run_id} unusable: {exc}") from exc
            # F6: False is a stale epoch or momentary lock contention; only the latter is retried.
            if not lease_check(held_lease):
                return False
            time.sleep(_LOCK_WAIT_S)
        return False

    def lease_check(held_lease: n6_lease.Lease) -> bool:
        return _lease_call(n6_lease.check, held_lease, clock().timestamp())

    def stage_create(step: WorkStep):
        # A resumed step reattaches to its recorded stage; a slice never gets two that are alive.
        for event in reversed(events()):
            payload = _payload(event)
            if event.step_key != step.key:
                continue
            if payload.get("gate") == "stage":
                stage = Stage(Path(payload["target"]), Path(payload["path"]),
                              payload["branch"], payload["base"])
                _identity(manager, stage)
                return stage
            if _RESUMED_CUT in payload:
                # The session that wrote into the stage was cut: what it left is moved to a name of its
                # own (no slice can have it: a dot), never opened and never deleted; a fresh one follows.
                home = Path(manager.root) / run_id
                try:
                    if os.path.lexists(home / step.key):
                        if os.path.lexists(home / f"{step.key}.cut-{event.seq}"):
                            raise FileExistsError
                        os.rename(home / step.key, home / f"{step.key}.cut-{event.seq}")
                except OSError as exc:
                    raise StageError("stage of the cut slice cannot be set aside; operator") from exc
                break
        # A later slice builds on what the earlier ones applied; only the first starts at HEAD.
        current = _ref(target, f"refs/heads/jarvis/{run_id}/main")
        # The ledger says where the ref must be; anything else would drop or absorb foreign work.
        history = [_payload(event) for event in events()]
        receipts = [p for p in history if p.get("gate") == "apply" and p.get("passed") is True]
        stages = [p for p in history if p.get("gate") == "stage"]
        expected = stages[0]["base"] if stages else None
        if receipts:
            # A resumed apply's receipt holds "verified", not an OID; its apply record has the tip.
            expected = str(receipts[-1].get("ref"))
            if not _OID.fullmatch(expected):
                key = _sha256(receipts[-1]["idempotency_key"].encode())
                expected = _ref(target, f"refs/jarvis/applied/{run_id}/{key}/new")
        if current != expected or (current is None and stages):
            raise StageError("integration ref does not match the ledger; operator")
        stage = manager.create(target, run_id, step.key, base=current or "HEAD")
        append_event(EventKind.PROGRESS, step.key, {
            "gate": "stage", "target": str(stage.target), "path": str(stage.path),
            "branch": stage.branch, "base": stage.base})
        return stage

    def _pin(stage: Stage):
        run, slice_id = _identity(manager, stage)
        root = Path(manager.root)
        return root.parent / (root.name + "-repos") / run, f"refs/jarvis/judged/{run}/{slice_id}"

    def _judged(stage: Stage):
        # The only way a later port learns what was judged; never the stage.
        repo, ref = _pin(stage)
        try:
            return repo, _oid(_git(repo, "rev-parse", "--verify", "--end-of-options",
                                   f"{ref}^{{commit}}"))
        except StageError as exc:
            raise StageError("no judged commit pinned for this stage") from exc

    def pin_write(repo: _Repo, line: str) -> None:
        def write() -> None:
            _git(repo, "update-ref", "--no-deref", "--stdin", input=line.encode())
        if driver is None:
            write()
        # F2: apply trusts the pin, so a stale driver must never move it under a successor.
        elif not held or not lease_fenced(held[0], write):
            raise n6_lease.Fenced(f"judged ref write for {run_id} is fenced")

    def scope_check(stage: Stage) -> list[write_scope.Refusal]:
        repo, ref = _pin(stage)
        # This attempt's pin is earned below; a refused import leaves none.
        pin_write(repo, f"delete {ref}\n")
        manager._validate(stage)  # pyright: ignore[reportPrivateUsage]
        claim = manager._claim(stage)  # pyright: ignore[reportPrivateUsage]
        try:
            stage_git.import_commit(stage.path, repo, claim, stage.base)  # pyright: ignore[reportUnknownMemberType]
        except (stage_git.StageGitError, ValueError) as exc:
            raise StageError(str(exc)) from exc
        pin_write(repo, f"update {ref} {claim}\n")
        return write_scope.check(_changes(repo, stage.base, claim), targets,  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                                 jarvis_repo=jarvis_repo, binary_targets=binary_targets)

    def _with_export(stage: Stage, use: Callable[[Path], _T]) -> _T:
        # Fresh per call: a check that rewrites its export cannot reach the hash.
        repo, commit = _judged(stage)
        with tempfile.TemporaryDirectory(prefix="jarvis-export-",
                                         ignore_cleanup_errors=True) as tmp:
            tree = Path(tmp) / "tree"
            try:
                stage_git.export_commit(repo, commit, tree)  # pyright: ignore[reportUnknownMemberType]
            except (stage_git.StageGitError, ValueError, OSError) as exc:
                raise StageError(str(exc)) from exc
            return use(tree)

    def _judged_diff(stage: Stage):
        repo, commit = _judged(stage)
        return _git(repo, "diff-tree", "-r", "-p", "--binary", "--full-index", "--no-renames",
                    "--end-of-options", _oid(stage.base), commit)

    stage_holder: list[Stage | None] = [None]

    def run_checks(stage: Stage):
        stage_holder[0] = stage
        # PSFIX2 F1: renew around each check, so a batch of checks may outlast one driver TTL.
        each = _renewing(run_check, keep)
        return _with_export(stage, lambda tree: tuple(
            each(list(argv), stage=tree, jarvis_repo=jarvis_repo) for argv in checks))

    def regress(results: Iterable[CheckResult | RegressionVerdict]):
        checked = [r for r in results if not isinstance(r, RegressionVerdict)]
        if (not checked or stage_holder[0] is None
                or any(r.runner is None or r.timed_out or r.truncated or r.exit_code is None
                       for r in checked)):
            return RegressionVerdict(False, frozenset(), ("unparseable",))
        # The filter never fires: the guard above refused a None runner; it narrows the type.
        parsed = [parse_output(r.stdout + r.stderr, r.runner) for r in checked
                  if r.runner is not None]
        # A clean summary from a process that then crashed is not a pass.
        if any(r.exit_code != 0 and not p.failed_ids for r, p in zip(checked, parsed)):
            return RegressionVerdict(False, frozenset(), ("unparseable",))
        stage_result = TestResult(sum(p.total for p in parsed),
                                  frozenset[str]().union(*(p.failed_ids for p in parsed)))
        return compare_results(base_result, stage_result,
                               locked_fixture_hash=locked_fixture_hash,
                               stage_fixture_hash=_with_export(stage_holder[0], fixture_hash))

    def review_port(stage: Stage):
        decision = review(stage, _judged_diff(stage).decode("utf-8", "replace"))
        if decision.outcome == "accepted":
            return [{"severity": "MINOR", "detail": f"{f.file}:{f.line}:{f.text}"}
                    for f in decision.logged]
        if decision.outcome == "revise" and decision.blocking:
            return [{"severity": f.severity, "detail": f"{f.file}:{f.line}:{f.text}"}
                    for f in decision.blocking]
        return [{"severity": "BLOCKER", "detail": f"{decision.outcome}:{decision.reason}"}]

    def evidence(step: WorkStep, stage: Stage, results: Sequence[CheckResult],
                 verdict: RegressionVerdict):
        output = b"".join((r.stdout + r.stderr).encode("utf-8", "replace") for r in results)
        return EvidenceReceipt(
            plan_hash=plan_hash, diff_sha=_sha256(_judged_diff(stage)),
            check_argv=tuple(" ".join(r.argv) for r in results),
            exit_code=max(r.exit_code for r in results),  # pyright: ignore[reportArgumentType, reportUnknownArgumentType]
            output_sha=_sha256(output),
            base_result={"total": base_result.total, "failed_ids": sorted(base_result.failed_ids)},
            verdict="passed" if verdict.passed is True else "failed")

    def tree_hash(stage: Stage):
        repo, commit = _judged(stage)
        try:
            return stage_git.tree_of(repo, commit)  # pyright: ignore[reportUnknownMemberType]
        except (stage_git.StageGitError, ValueError) as exc:
            raise StageError(str(exc)) from exc

    def apply_intent(step: WorkStep):
        attempt, found = 1, None
        for event in events():
            if event.step_key != step.key:
                continue
            payload = _payload(event)
            if event.kind == EventKind.STEP_STATE:
                attempt = payload.get("attempt", attempt)
            elif payload.get("gate") == "apply_intent" and attempt == step.attempt:
                found = payload["idempotency_key"]
        if found is None:
            return None
        receipted = any(_payload(e).get("gate") == "apply" and _payload(e).get("passed") is True
                        and _payload(e).get("idempotency_key") == found
                        for e in events() if e.step_key == step.key)
        return found, receipted

    def _pending_key(stage: Stage):
        # The newest intent of the step that owns this stage (attempts only grow).
        history = events()
        owners = {e.step_key for e in history
                  if _payload(e).get("gate") == "stage" and _payload(e).get("branch") == stage.branch}
        for event in reversed(history):
            payload = _payload(event)
            if event.step_key in owners and payload.get("gate") == "apply_intent":
                return payload["idempotency_key"]
        raise StageError("no apply intent recorded for this stage")

    def _refs(stage: Stage, key: str):
        run, _ = _identity(manager, stage)
        return f"refs/heads/jarvis/{run}/main", f"refs/jarvis/applied/{run}/{_sha256(key.encode())}"

    def apply(stage: Stage, receipt: object):
        repo, commit = _judged(stage)
        try:
            empty = stage_git.tree_of(repo, commit) == stage_git.tree_of(repo, stage.base)  # pyright: ignore[reportUnknownMemberType]
        except (stage_git.StageGitError, ValueError) as exc:
            raise StageError(str(exc)) from exc
        if empty:
            raise StageError("nothing to apply")
        ref, records = _refs(stage, _pending_key(stage))
        # Early refusal only; the transaction's expected old is the authority.
        if _ref(target, ref) != stage.base:
            raise StageError(f"{ref} is not at the stage base; re-run")
        _refuse_checked_out(target, ref)
        try:
            stage_git.import_commit(repo, target, commit, stage.base)  # pyright: ignore[reportUnknownMemberType]
        except (stage_git.StageGitError, ValueError) as exc:
            raise StageError(str(exc)) from exc
        _refuse_checked_out(target, ref)  # a checkout may have appeared during the import
        _transact(target, f"update {ref} {commit} {stage.base}",
                  f"create {records}/old {stage.base}", f"create {records}/new {commit}")
        return commit

    def applied(stage: Stage, key: str):
        ref, records = _refs(stage, key)
        old, new, current = _ref(target, f"{records}/old"), _ref(target, f"{records}/new"), _ref(target, ref)
        if old is None and new is None and current == stage.base:
            return False
        if old is not None and new is not None and new == current and old == stage.base:
            return True
        raise StageError("apply record does not match the integration ref; operator decides")

    def undo(stage: Stage, key: str):
        ref, records = _refs(stage, key)
        old, new = _ref(target, f"{records}/old"), _ref(target, f"{records}/new")
        if old is None and new is None:
            if _ref(target, ref) != stage.base:
                raise StageError(f"no apply record and {ref} is not at the stage base")
            return
        if old is None or new is None:
            raise StageError("partial apply record; operator decides")
        # --no-deref would overwrite a symbolic ref, so read it here as apply does.
        if old != stage.base or _ref(target, ref) != new:
            raise StageError("apply record does not match the integration ref; operator decides")
        _refuse_checked_out(target, ref)
        _transact(target, f"update {ref} {old} {new}",
                  f"delete {records}/old {old}", f"delete {records}/new {new}")

    use_worker: Any = worker
    use_review: Callable[[Stage], Any] = review_port
    use_budget: Callable[[], object] = budget_exhausted
    if model_call_cap is not None:
        def calls_left() -> bool:
            used = model_calls(store, run_id)
            return type(model_call_cap) is int and used is not None and used < model_call_cap

        used_up = f"{CALLS_USED_UP} ({model_call_cap} calls)"
        refused: list[str] = []  # why the ledger gave the running review no call

        def spend(who: str) -> None:
            # The place in the record is read before the count, and the ledger's own transaction gives a
            # place to one row only: a row written after the count makes this one fail, so count again.
            for _ in range(_SPEND_TRIES):
                seq = next_seq()
                if not calls_left():
                    raise StageError(used_up)
                row = WorkEvent(run_id, seq, EventKind.PROGRESS, clock(), None,
                                event_payload_json({"gate": _CALL, "who": who}))
                try:
                    if store.append_work_event(row):
                        return
                except WorkLedgerError:
                    pass  # another row has the place
            raise StageError("the model call could not be counted")

        def spend_review() -> None:
            try:
                spend("reviewer")
            except StageError as exc:
                refused.append(str(exc))
                raise

        def no_call(why: str) -> list[dict[str, str]]:
            return [{"severity": "BLOCKER", "detail": f"blocked:budget:{why}"}]

        def counted_worker(*a: object, **k: object) -> object:
            return _Counted(worker(*a, **k), spend)

        def counted_review(stage: Stage) -> Any:
            refused.clear()
            if not calls_left():
                return no_call(used_up)
            try:
                if reserve_review is None:
                    spend_review()
                else:
                    reserve_review(spend_review)
                found = review_port(stage)
            except StageError:
                if not refused:
                    raise
                found = []
            return no_call(refused[0]) if refused else found

        def counted_budget() -> object:
            return budget_exhausted() if calls_left() else True

        use_review, use_budget = counted_review, counted_budget
        if worker is not None:
            use_worker = counted_worker

    unfenced: dict[str, Any] = dict(
        worker=use_worker, task=task, budget_exhausted=use_budget, verify_cwd=verify_cwd,
        needs_input=needs_input, link_rescan=link_rescan, scope_check=scope_check,
        run_checks=run_checks if wrap_checks is None else wrap_checks(run_checks),
        regress=regress if wrap_regress is None else wrap_regress(regress),
        review=use_review, tree_hash=tree_hash)
    if driver is not None:
        # F1: the non-write ports (and every call on the worker they hand out) renew the lease
        # before and after; the fenced writes and the lease ports are never wrapped (one lock).
        unfenced = {name: _renewing(port, keep) for name, port in unfenced.items()}
        if worker is not None:
            def kept_worker(*a: object, **k: object) -> object:
                return _Kept(use_worker(*a, **k), keep)

            unfenced["worker"] = _renewing(kept_worker, keep)
    return types.SimpleNamespace(
        clock=clock, append_event=append_event, notify=notify, lease_claim=lease_claim,
        lease_release=lease_release, stage_create=stage_create, route=route, evidence=evidence,
        apply=apply, apply_intent=apply_intent, applied=applied, undo=undo, **unfenced,
        # Only a driver lease exposes the fence ports: without them the driver runs as before.
        **({} if driver is None else {"lease_fenced": lease_fenced, "lease_check": lease_check}))


def precheck(slice_id: str, spec_text: str, changed_files: Sequence[object], *,
             texts: Mapping[str, object] | None = None, report: str | None = None,
             facts: Mapping[str, object] | None = None) -> PrecheckResult | None:
    """Default precheck port (N6 G06): scripts/slice_precheck's pure check, in-process.

    Every finding code counts; nothing is excluded, so a caller that omits the
    report gets a REPORT name (fail closed). An unparsable spec, or one for another
    lane, fails as SPEC. None when the checker cannot be loaded, answers junk or
    reports CHECKER_ERROR (e.g. no git facts); precheck_gate turns that into
    precheck_error. Never raises.
    """
    try:
        # Lazy: the packaged app has no scripts/ tree, so a missing checker is a refusal.
        checker = importlib.import_module("scripts.slice_precheck")
        spec, bad = checker.parse_spec(spec_text)
        if bad is not None or spec is None or spec.lane != slice_id:
            return PrecheckResult(False, ("SPEC",))
        answer: object = checker.check(spec, list(changed_files), dict(texts or {}), report, dict(facts or {}))
        if type(answer) is not list:  # an empty non-list answer must not read as ok
            return None
        findings = cast("list[object]", answer)  # items are untrusted; each code is checked below
        names: set[str] = set()
        for finding in findings:
            code: object = getattr(finding, "code", None)
            # CHECKER_ERROR is the checker failing (slice_precheck exit 2), not the slice.
            if type(code) is not str or code == "CHECKER_ERROR":
                return None
            names.add(code)
        return PrecheckResult(not names, tuple(sorted(names)))
    except Exception:  # the port contract is a typed result, never an exception
        return None
