"""JOBPROC1: one work-run in its own job-object process, or the start-up recovery of open project runs.

Only job_sources.WorkRuns launches this module, by name, through owned_process.launch_owned
(python -I, kill-on-close job object); the service never imports it. The child builds its own
store on the DB path it is given, holds the DRIVERLEASE1 driver lease for the run and checks the
FileStopMarkStore mark at every step boundary. Only the exit code and one report line (a small
JSON file the service validates at byte level) go back; no child text reaches a window.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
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
_FLAGS = {"recover": frozenset(_COMMON), "run": frozenset(_COMMON + ("--run", "--job"))}


def _pairs(argv):
    """{flag: value} when argv is exactly one known flag set with non-empty values, else None."""
    if type(argv) is not list or len(argv) % 2 or not all(type(a) is str for a in argv):
        return None
    pairs = dict(zip(argv[0::2], argv[1::2]))
    flags = _FLAGS.get(pairs.get("--mode"))
    if flags is None or len(pairs) * 2 != len(argv) or set(pairs) != flags:
        return None
    if any(not v or "\x00" in v for v in pairs.values()) or not pairs["--report"].endswith(".json"):
        return None
    return pairs


def _values_ok(pairs):
    if not _BOOT.fullmatch(pairs["--boot"]):
        return False
    return pairs["--mode"] == "recover" or (_RUN_ID.fullmatch(pairs["--run"]) is not None
                                            and jr._id_ok(pairs["--job"]))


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


def main(argv, *, drive=None, steps=None):
    """0 when the end is "done", 1 for any other end, 2 when argv has no trusted report path.
    The end goes to the report file. Never raises."""
    pairs = _pairs(argv)
    if pairs is None:
        return 2
    try:
        end, runs = _work(pairs, drive, steps) if _values_ok(pairs) else ("bad_args", [])
    except Exception:  # noqa: BLE001 - the child never raises; the report says how it ended
        end, runs = "failed", []
    _report(pairs["--report"], end, runs)
    return 0 if end == "done" else 1


def _now_after(run):
    now = datetime.now(timezone.utc)
    return max(now, run.updated_at) if run is not None else now


def _work(pairs, drive, steps):
    db = Path(pairs["--db"])
    if not db.is_file():
        return "no_db", []  # never create a ledger
    if pairs["--mode"] == "run" and (not callable(drive) or not callable(steps)):
        # shortcut: no production project_drive/steps provider exists yet, so a production run ends
        # here before the store opens; wire one in when the drive deps get a factory.
        return "no_drive", []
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
    core.project_drive = drive
    path = Path(pairs["--lease-dir"]) / f"{run_id}.json"
    lease = n6_lease.acquire(path, boot, run_id, DRIVER_TTL_S, time.time())
    if lease is None:
        return "busy", []  # another driver holds this run (or held it and died before its TTL)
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
            step()
        return "done", []
    finally:
        if lease is not None:
            n6_lease.release(path, lease, time.time())


if __name__ == "__main__":
    try:  # no child text reaches a window: the report file is the only channel back
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    except OSError:
        pass
    sys.exit(main(sys.argv[1:]))
