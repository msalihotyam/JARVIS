"""JOBPROC1: one work-run in its own job-object process, or the start-up recovery of open project runs.

Only job_sources.WorkRuns launches this module, by name, through owned_process.launch_owned
(python -I, kill-on-close job object); the service never imports it. The child builds its own
store on the DB path it is given, holds the DRIVERLEASE1 driver lease for the run and checks the
FileStopMarkStore mark at every step boundary. Only the exit code and one report line (a small
JSON file the service validates at byte level) go back; no child text reaches a window.

AC3CHILD1, off in main unless the caller passes the paths: a snapshot file with the run's row and the preview
of its newest checkpoint, written before every step and at the end, and an inbox whose corrections
join the findings of the next worker task. A correction is data for that prompt: it approves nothing.
JOBFEED1: a run started as a program has both on, at the paths of its --inbox and --snapshot flags, and
does not start without them. The redactor is chosen here; no flag names one.

AC2CHILD1: run as a program it passes the work_provider drive and steps. No operator grant and no live
worker, reviewer or stage manager reach a child yet, so that drive refuses every slice.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis import job_registry as jr
from jarvis import n6_lease

ENDS = ("done", "interrupted", "busy", "failed", "unknown_run", "no_db", "bad_args", "no_drive")
DRIVER_TTL_S = 1800.0  # the work_ports driver lease TTL: one lease file, one driver per run
RUNS_CAP = 64
REPORT_CAP = 4096  # == job_sources.REPORT_CAP: the reader drops a longer report whole
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", re.ASCII)
_BOOT = re.compile(r"[0-9a-f]{16}", re.ASCII)
_COMMON = ("--mode", "--db", "--state", "--lease-dir", "--boot", "--report")
_PARTS = frozenset(("--inbox", "--snapshot"))
_FLAGS = {"recover": frozenset(_COMMON), "run": frozenset(_COMMON + ("--run", "--job")) | _PARTS}


def _pairs(argv):
    """{flag: value} when argv is exactly one known flag set with non-empty values, else None.

    A run that lacks one of _PARTS still parses, so that _values_ok can refuse it in the report."""
    if type(argv) is not list or len(argv) % 2 or not all(type(a) is str for a in argv):
        return None
    pairs = dict(zip(argv[0::2], argv[1::2]))
    flags = _FLAGS.get(pairs.get("--mode"))
    if flags is None or len(pairs) * 2 != len(argv) or set(pairs) | (flags & _PARTS) != flags:
        return None
    if any(not v or "\x00" in v for v in pairs.values()) or not pairs["--report"].endswith(".json"):
        return None
    return pairs


def _values_ok(pairs):
    if not _BOOT.fullmatch(pairs["--boot"]):
        return False
    return pairs["--mode"] == "recover" or (_RUN_ID.fullmatch(pairs["--run"]) is not None
                                            and jr._id_ok(pairs["--job"]) and _parts_ok(pairs))


def _parts_ok(pairs):
    """Both parts are given and name the places job_sources.WorkRuns uses in the state folder.

    A run id has no dot, so <job>.snap.json is never a lease file (<run>.json). The ledger can have any
    name, so the files themselves are compared."""
    folder, job, snapshot = Path(pairs["--state"]) / "work_runs", pairs["--job"], pairs.get("--snapshot")
    if not folder.is_absolute() or pairs.get("--inbox") != str(folder):
        return False  # work_inbox refuses a relative folder: the corrections would be lost without a word
    if not _RUN_ID.fullmatch(job) or snapshot != str(folder / f"{job}.snap.json"):
        return False  # a job id may have ":" or ".", a file name here may not (job_sources.snapshot_path)
    return not _same_file(snapshot, pairs["--db"])


def _same_file(one, other):
    """True when both paths open one file, also when that cannot be told.

    The path text is not enough: realpath keeps a \\\\?\\ prefix and a UNC share, and a hard link has its own
    name. Two equal texts are one file even when it is not there yet. Path comes first because _work opens
    the ledger as a Path: it turns "/" and "\\.\\" after a \\\\?\\ prefix into a name that opens, samefile does not."""
    one, other = str(Path(one)), str(Path(other))
    if os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other)):
        return True
    try:
        return os.path.samefile(one, other)
    except FileNotFoundError:
        return False  # one of them is not there: no snapshot yet, or no ledger (_work ends with no_db)
    except (OSError, ValueError):
        return True


def _report(path, end, runs):
    """One ASCII JSON line of at most REPORT_CAP bytes (the oldest run ids drop first), written whole
    (temp file then replace); False when it cannot be."""
    try:
        line = json.dumps({"end": end, "runs": runs}, ensure_ascii=True) + "\n"
        while len(line) > REPORT_CAP and runs:
            runs = runs[1:]
            line = json.dumps({"end": end, "runs": runs}, ensure_ascii=True) + "\n"
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(line.encode("ascii"))  # bytes: text mode on Windows turns "\n" into "\r\n", one past the cap
        os.replace(tmp, target)
        return True
    except (OSError, ValueError, TypeError):
        return False


def main(argv, *, drive=None, steps=None, inbox=None, snapshot=None, redact=None, git=None, held=None):
    """0 when the end is "done", 1 for any other end, 2 when argv has no trusted report path.
    The end goes to the report file. Never raises.

    ``inbox`` is the absolute folder of the correction inbox and ``snapshot`` the snapshot file; None
    leaves that part off. ``redact`` and ``git`` are what work_card and work_preview take: without
    ``redact`` every text in the row is hidden, without ``git`` the preview is empty.

    ``held`` is a dict that always has the driver lease of this child, for work_provider.project_drive."""
    pairs = _pairs(argv)
    if pairs is None:
        return 2
    try:
        extras = (inbox, snapshot, redact, git, held)
        end, runs = _work(pairs, drive, steps, *extras) if _values_ok(pairs) else ("bad_args", [])
    except Exception:  # noqa: BLE001 - the child never raises; the report says how it ended
        end, runs = "failed", []
    _report(pairs["--report"], end, runs)
    return 0 if end == "done" else 1


def _now_after(run):
    now = datetime.now(timezone.utc)
    return max(now, run.updated_at) if run is not None else now


class _Sending:
    """The caller's worker; ``sent`` runs once ``start`` has returned, so never for a task that was not sent."""

    def __init__(self, worker, sent):
        self._worker, self._sent = worker, sent

    def __getattr__(self, name):
        return getattr(self._worker, name)

    def start(self, task):
        started = self._worker.start(task)
        self._sent()
        return started


def _with_corrections(drive, inbox, run_id):
    """``drive`` with the open corrections added to the findings each worker task gets.

    Only the task and worker ports change; grants, gates and budgets stay the caller's. An unreadable
    inbox leaves the task as it was. A failed acknowledgement means the correction is sent again."""
    from jarvis import work_inbox

    def corrected(*args):
        provided = drive(*args)
        if not isinstance(provided, Mapping):
            return provided  # a refusal: core reports it
        task, worker = provided.get("task"), provided.get("worker")
        if not callable(task) or not callable(worker):
            return provided  # core refuses it, as it does without an inbox
        pending = []

        def with_open(step, stage, findings):
            got = work_inbox.read(inbox, run_id)
            pending[:] = got if type(got) is tuple else ()
            return task(step, stage, (*findings, *({"gate": "correction", "detail": c.text} for c in pending)))

        def sent():
            for correction in pending:
                work_inbox.ack(inbox, run_id, correction.id)

        return {**provided, "task": with_open, "worker": lambda *a: _Sending(worker(*a), sent)}
    return corrected


def _checkpoint(events):
    """The ref of the newest passed apply gate in the run's events, or None."""
    for event in reversed(events):
        payload = json.loads(event.payload_json)
        if payload.get("gate") == "apply" and payload.get("passed") is True:
            return payload.get("ref")
    return None


def _row(memory, run_id, job_id, redact, git):
    """The run's row now, with the preview of its newest checkpoint, or work_card's refusal."""
    from jarvis import work_card, work_preview

    got = work_preview.build_preview(_checkpoint(memory.work_events(run_id)), git, redact)
    preview = got.text if type(got) is work_preview.Preview else ""  # refused, or no checkpoint yet
    run = memory.latest_work_run(run_id)  # after git, which may take long: the row says it is true now
    return work_card.build_row(run, memory.work_steps(run_id), job_id=job_id, at=_now_after(run),
                               redact=redact, preview=preview)


def _work(pairs, drive, steps, inbox=None, snapshot=None, redact=None, git=None, held=None):
    db = Path(pairs["--db"])
    if not db.is_file():
        return "no_db", []  # never create a ledger
    if pairs["--mode"] == "run" and (not callable(drive) or not callable(steps)):
        return "no_drive", []  # before the store opens; only __main__ brings the production pair
    from jarvis.core import AgentCore
    from jarvis.memory import SQLiteMemoryStore
    from jarvis.registry import ToolRegistry
    from jarvis.work_ledger import RunState

    core = AgentCore(ToolRegistry(), SQLiteMemoryStore(db))
    boot = pairs["--boot"]
    if pairs["--mode"] == "recover":
        runs = core.recover_project_runs(boot, now=datetime.now(timezone.utc))
        return "done", [r for r in runs if type(r) is str and _RUN_ID.fullmatch(r)][-RUNS_CAP:]
    run_id, job_id = pairs["--run"], pairs["--job"]
    if core.memory.latest_work_run(run_id) is None:
        return "unknown_run", []
    core.project_drive = drive if inbox is None else _with_corrections(drive, inbox, run_id)
    path = Path(pairs["--lease-dir"]) / f"{run_id}.json"
    lease = n6_lease.acquire(path, boot, run_id, DRIVER_TTL_S, time.time())
    if lease is None:
        return "busy", []  # another driver holds this run (or held it and died before its TTL)
    if held is not None:
        # Once is enough: a renewal keeps the epoch, and the lease file has the newest expiry.
        held.update(lease_dir=path.parent, held_lease=lease)
    stops = jr.FileStopMarkStore(Path(pairs["--state"]))

    def stopped():
        """The end when the run must not step on, else None."""
        marks = stops.load()
        if type(marks) is not set:
            return "failed"  # an unreadable stop file: fail closed, never step blind
        run = core.memory.latest_work_run(run_id)
        if job_id in marks:
            core.advance_project_run(run_id, RunState.INTERRUPTED, boot_id=boot, at=_now_after(run))
            return "interrupted"
        if run is None or run.state is RunState.INTERRUPTED:
            return "interrupted"  # a newer boot's recovery took the run: stop driving it
        return None

    def snap():
        """Write the snapshot while this child still holds the run. A failure never reaches the run.
        True when a row was built, also when the lease was gone by then and nothing was written."""
        if snapshot is None:
            return False
        row = None
        try:
            from jarvis import work_card

            row = _row(core.memory, run_id, job_id, redact, git)  # git runs before the lease lock is taken
            n6_lease.fenced(path, lease, time.time(), lambda: work_card.write_snapshot(snapshot, run_id, row))
        except Exception:  # noqa: BLE001 - only the view is lost; the old file stays and grows stale
            pass
        return type(row) is dict

    try:
        end = stopped()  # also before the first step: an empty steps list never ends "done" unchecked
        if end is not None:
            return end, []
        for step in steps(core, run_id):
            end = stopped()
            if end is not None:
                return end, []
            lease = n6_lease.renew(path, lease, DRIVER_TTL_S, time.time())
            if lease is None:
                return "busy", []
            if snap():
                # both again: git may take long to build the preview, so the lease may be another driver's now
                lease = n6_lease.renew(path, lease, DRIVER_TTL_S, time.time())
                if lease is None:
                    return "busy", []
            end = stopped()
            if end is not None:
                return end, []
            step()
        return "done", []
    finally:
        if lease is not None:
            snap()
            n6_lease.release(path, lease, time.time())


def _production(argv):
    """The keyword arguments of main for a real child. Each part is built only when the run asks for it,
    so a run that is unknown, busy or stopped builds nothing. main checks the two paths before it uses them."""
    held, pairs = {}, _pairs(argv) or {}

    def drive(run_id, step):
        from jarvis import work_provider

        # shortcut: no source for the operator's grant or the live ports exists yet, so the grant is empty
        # and project_drive refuses; pass both in here when AC2WIRE1 brings them to the child.
        made = work_provider.project_drive(
            boot_id=_pairs(argv)["--boot"], clock=lambda: datetime.now(timezone.utc),
            lease=timedelta(seconds=DRIVER_TTL_S), granted_targets=(), usage=lambda _run: None,
            quota_available=lambda: False, deps=lambda _run, _step: {}, held=held)
        return made(run_id, step) if callable(made) else made

    def steps(core, run_id):
        from jarvis import work_provider

        return work_provider.slice_steps()(core, run_id)

    def redact(text):
        from jarvis import talk_tg_wire

        return talk_tg_wire.speech_redactor()(text)  # the redactor of the PC speech path

    # shortcut: no git runner reaches a child yet, so the preview in the snapshot is empty.
    return {"drive": drive, "steps": steps, "held": held, "redact": redact,
            "inbox": pairs.get("--inbox"), "snapshot": pairs.get("--snapshot")}


if __name__ == "__main__":
    try:  # no child text reaches a window: the report file is the only channel back
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    except OSError:
        pass
    sys.exit(main(sys.argv[1:], **_production(sys.argv[1:])))
