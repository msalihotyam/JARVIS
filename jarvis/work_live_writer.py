"""AC2LIVEWRITER1: the worker port of a live slice, around ``ClaudeWriterWorker``.

The driver builds its worker from the route alone, while ``ClaudeWriterWorker`` needs the
stage. So the writer is built late: ``verify_cwd(stage)`` (the driver's port of that name)
checks the stage and keeps it for exactly one ``start`` of the same thread. ``collect`` then waits for the
program, and it ends the program on the stop mark, the time limit or a lost lease. Only a
program that ended by itself and reported success is committed, once, by ``commit_stage``.

Every refusal is a ``WorkerRefused`` whose code is stable and value-free; the driver does not
retry one, so the slice ends with that word in its row. Nothing here is wired to anything, and
the process runner, the clock, the stop mark and the lease are the caller's.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import shutil
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePath
from typing import Any

from jarvis import stage_git
from jarvis.stage_commit import Committed, commit_stage
from jarvis.workers.base import AgentProfile, Worker, WorkerResult
from jarvis.workers.claude import ClaudeWriterWorker, ProcessRunner, WorkerRefused, stage_directory
from jarvis.write_stage import Stage, StageManager

MAX_TIME_LIMIT_S = 6 * 3600.0
MAX_POLL_S = 10.0
MAX_RENEW_S = 600.0  # A third of the driver's lease: two renewals may come late before it is lost.
MIN_SESSION_S = 60.0  # With less wall time than this no session starts.


class _Kept:
    """The caller's runner, remembering the handle so that the end of the program can be read back."""

    def __init__(self, runner: ProcessRunner) -> None:
        self._runner = runner
        self._handles: list[Any] = []
        self._folder = ""  # The run folder of the inner worker: the one that holds its settings file.
        self._unanswered = False  # True: the runner was asked for a program and never said whether one runs.
        self.unreadable = False
        self.given_up = False  # True: this start failed, and what had begun was told to end.
        self.muted = False  # True: the text is of no use any more, only the clean-up of its reader is.

    def start(self, argv: list[str], cwd: str, env: dict[str, str], stdin: str,
              verify_cwd: Callable[[], None]) -> Any:
        self._folder = os.path.dirname(argv[argv.index("--settings") + 1])
        self._unanswered = True
        try:
            self._handles.append(self._runner.start(argv, cwd, env, stdin, verify_cwd))
        except Exception:  # A plain error is its answer: no program. An interrupt is none.
            self._unanswered = False
            raise
        self._unanswered = False
        return self._handles[-1]

    def poll(self, handle: Any) -> int | None:
        """The exit code; an end that is no plain int (False and 0.0 equal 0 too) is a failure."""
        code = self._runner.poll(handle)
        return code if code is None or type(code) is int else -1

    def kill(self, handle: Any) -> None:
        self._runner.kill(handle)

    def output(self, handle: Any) -> str:
        """An error becomes a mark and no text: the inner worker drops its run folder only after this."""
        try:
            text = self._runner.output(handle)
        except Exception:
            self.unreadable = True
            return ""
        return "" if self.muted else text

    def ended(self) -> bool:
        """True only when every program started here is read back with an exit code; nothing is killed."""
        try:
            return not self._unanswered and all(self._runner.poll(handle) is not None for handle in self._handles)
        except Exception:  # An unreadable program is not a proven end.
            return False

    def end(self) -> bool:
        """Kill what is not known to have ended; True only when every program started here then has an exit code."""
        for handle in self._handles:
            with contextlib.suppress(Exception):
                if self._runner.poll(handle) is not None:
                    continue
            with contextlib.suppress(Exception):  # Also when it could not be asked: it may well still run.
                self._runner.kill(handle)
        return self.ended()

    def abandon(self) -> bool:
        """Clear away a start that never became a run; True when a program had, or may have, begun."""
        if self._handles and self.end():  # A program that still runs keeps its folder.
            shutil.rmtree(self._folder, ignore_errors=True)
        return bool(self._handles) or self._unanswered


@dataclass
class _Live:
    worker: ClaudeWriterWorker
    inner_id: str
    kept: _Kept
    stage: Stage
    folder: str
    now: float
    deadline: float
    renewed: float
    outcome: WorkerResult | str | None = None  # A str is the code of a refusal.
    collecting: bool = False  # One collect() at a time works on the run; a second one is told so.
    cleared: bool = False  # The program has ended and its run folder is gone.
    committing: bool = False  # Never taken back: from here on the edits may be in the stage's history.


def _seconds(value: object, limit: float) -> bool:
    return type(value) in (int, float) and 0 < value <= limit  # type: ignore[operator]


def _folder(value: object, code: str) -> str:
    """An existing absolute folder; a root that does not exist would protect nothing."""
    if not isinstance(value, (str, PurePath)) or not os.path.isabs(value) or not os.path.isdir(value):
        raise WorkerRefused(code)
    return str(value)


def _line_end_files(stage: Stage, commit: str) -> str:
    """``k/n``: k of the n changed files differ from the base in line ends alone; or ``unknown``."""
    counts: list[dict[bytes, bytes]] = []
    try:
        for extra in ((), ("--ignore-cr-at-eol",)):
            raw = stage_git.run(stage.path, "diff-tree", "-r", "-z", "--numstat", "--no-renames", *extra,
                                stage.base, commit)
            rows = [line.split(b"\t", 2) for line in raw.split(b"\0") if line]
            counts.append({name: added + b"/" + removed for added, removed, name in rows})
    except (RuntimeError, OSError, ValueError):
        return "unknown"
    plain, folded = counts
    # An empty file that was added is 0/0 in both and is a real change.
    alone = sum(1 for name, count in plain.items() if count != b"0/0" and folded.get(name, b"0/0") == b"0/0")
    return f"{alone}/{len(plain)}"


class LiveClaudeWriter(Worker):
    """One route's writer for one slice; ``verify_cwd`` and the Worker methods are the driver's ports."""

    def __init__(
        self,
        profile: AgentProfile,
        *,
        manager: StageManager,
        runner: ProcessRunner,
        command: str,
        max_budget_usd: float,
        jarvis_repo: str | os.PathLike[str],
        home: str | os.PathLike[str],
        environ: Mapping[str, str],
        time_limit_s: float,
        stop_requested: Callable[[], bool],
        renew_lease: Callable[[], bool],
        clock: Callable[[], float],
        sleep: Callable[[float], object],
        poll_s: float = 1.0,
        renew_s: float = 300.0,
        model: str | None = None,
        effort: str | None = None,
        parent: AgentProfile | None = None,
        time_left: Callable[[], float] | None = None,
        session: Callable[[Callable[[], bool]], None] | None = None,
    ) -> None:
        if type(profile) is not AgentProfile or type(profile.budget_sessions) is not int:
            raise WorkerRefused("profile_invalid")
        if type(manager) is not StageManager:
            raise WorkerRefused("manager_invalid")
        if not all(callable(getattr(runner, name, None)) for name in ("start", "poll", "kill", "output")):
            raise WorkerRefused("runner_invalid")
        if type(command) is not str or not command.strip():
            raise WorkerRefused("no_program")
        if not os.path.isabs(command):
            raise WorkerRefused("command_not_absolute")
        # None would mean the real environment to the inner worker.
        if not isinstance(environ, Mapping):
            raise WorkerRefused("environ_invalid")
        if not _seconds(time_limit_s, MAX_TIME_LIMIT_S):
            raise WorkerRefused("time_limit_invalid")
        if not _seconds(poll_s, MAX_POLL_S):
            raise WorkerRefused("poll_invalid")
        if not _seconds(renew_s, MAX_RENEW_S):
            raise WorkerRefused("renew_invalid")
        if not all(callable(call) for call in (stop_requested, renew_lease, clock, sleep)):
            raise WorkerRefused("callback_invalid")
        if any(call is not None and not callable(call) for call in (time_left, session)):
            raise WorkerRefused("callback_invalid")
        self._profile = profile
        self._manager = manager
        self._runner = runner
        self._denied_roots = (_folder(jarvis_repo, "jarvis_repo_invalid"),)
        self._options: dict[str, Any] = {
            "command": command, "max_budget_usd": max_budget_usd, "model": model, "effort": effort,
            "environ": environ, "home": _folder(home, "home_invalid"), "parent": parent,
        }
        self._time_limit_s = float(time_limit_s)
        self._time_left = time_left  # Wall time that is left for the whole run, in seconds.
        self._session = session  # Told ``busy`` before each launch; it may refuse the session.
        self._poll_s = float(poll_s)
        self._renew_s = float(renew_s)
        self._stop_requested = stop_requested
        self._renew_lease = renew_lease
        self._clock = clock
        self._sleep = sleep
        # One slot per thread: ``start`` names no stage, and the driver checks and starts a stage on one thread.
        self._verified = threading.local()
        self._runs: dict[str, _Live] = {}
        self._starting: list[str] = []  # The folders of starts that hold a slot and have no run.
        self._launching: list[_Kept] = []  # The programs of those starts; a failed one stays when it had begun.
        self._count = 0
        self._made: dict[str, str] = {}  # Folder of a stage -> the commit this writer made there last.
        # Guards all of the above, and stop() against the start of a commit. Reentrant: a signal handler may stop in the same thread.
        self._lock = threading.RLock()

    def verify_cwd(self, stage: Stage) -> None:
        """Check the stage and keep it for the next ``start`` of this thread, and only for that one."""
        self._verified.stage = None
        if type(stage) is not Stage or not isinstance(stage.path, Path):
            raise WorkerRefused("stage_invalid")
        # The home and denied-root checks compare text with plain drive paths, so a second spelling of
        # the same folder (extended, device, UNC) would pass them. Refused before the path is opened.
        if not re.fullmatch(r"[A-Za-z]:", stage.path.drive):
            raise WorkerRefused("stage_not_drive_path")
        self._verified.stage = stage, os.path.normcase(stage_directory(stage.path))

    def busy(self) -> bool:
        """Is a session live: one that starts, one without a result, or a program without a proven end?"""
        with self._lock:
            return any((run.outcome is None and not run.kept.given_up) or not run.kept.ended()
                       for run in self._runs.values()) \
                or any(not kept.given_up or not kept.ended() for kept in self._launching)

    def start(self, task: str) -> str:
        # The slot is taken under one lock, before the launch: two starts at once never share the last one.
        with self._lock:
            verified: tuple[Stage, str] | None = getattr(self._verified, "stage", None)
            self._verified.stage = None
            if verified is None:
                raise WorkerRefused("stage_not_verified")
            stage, folder = verified
            # Counted here: each start has a new inner worker, whose own count begins at zero.
            if len(self._runs) + len(self._starting) >= self._profile.budget_sessions:
                raise WorkerRefused("budget_sessions_exhausted")
            # The commit takes the whole stage, so it would take the half-done edits of a second program too.
            if folder in self._starting or any(
                    run.folder == folder and (run.outcome is None or not run.kept.ended())
                    for run in self._runs.values()):
                raise WorkerRefused("stage_busy")
            self._starting.append(folder)
            self._count += 1
            run_id = f"live-writer-{self._count}"
        kept = _Kept(self._runner)
        try:
            with self._lock:
                self._launching.append(kept)
            if self._session is not None:
                self._session(self.busy)
            run = self._launch(stage, folder, task, kept)
            with self._lock:  # The slot becomes the run.
                self._runs[run_id] = run
                self._launching.remove(kept)
                self._starting.remove(folder)
            return run_id
        except BaseException:  # Nobody gets the id, so nobody else could end the program of an interrupted start.
            kept.given_up = True  # First: a second interrupt below must not leave a run that never ends.
            began = kept.abandon()
            with self._lock:
                self._runs.pop(run_id, None)
                if kept in self._launching:
                    self._launching.remove(kept)
                if folder in self._starting:
                    self._starting.remove(folder)
                if began:  # It was a session and may have edited the stage: its slot is not given back.
                    self._starting.append(folder)
                    self._launching.append(kept)
            raise

    def _launch(self, stage: Stage, folder: str, task: str, kept: _Kept) -> _Live:
        word = self._blocked()
        if word is not None:
            raise WorkerRefused(word)
        limit = self._limit()
        now = self._now(None)
        try:
            worker = ClaudeWriterWorker(self._profile, stage.path, runner=kept,
                                        denied_roots=self._denied_roots, **self._options)
            inner_id = worker.start(task)
        except WorkerRefused:
            raise
        except Exception as exc:
            raise WorkerRefused("program_start_failed") from exc
        return _Live(worker, inner_id, kept, stage, folder, now, now + limit, now)

    def _limit(self) -> float:
        """The time limit of the session that starts now: never more than the wall time that is left."""
        if self._time_left is None:
            return self._time_limit_s
        try:
            raw: object = self._time_left()
            left = float(raw) if type(raw) in (int, float) else math.nan  # type: ignore[arg-type]
        except Exception:  # An int can be too large for a float.
            left = math.nan
        if not left >= MIN_SESSION_S:  # NaN is refused too.
            raise WorkerRefused("no_time_left")
        return min(self._time_limit_s, left)

    def status(self, run_id: str) -> str:
        return self._state(self._run(run_id))

    def stop(self, run_id: str) -> None:
        """End the program; a run that has no result yet is never committed after this.

        While the commit is made it is too late: refused as ``commit_started``, and ``collect`` has the result.
        A run that has its result keeps it.
        """
        run = self._run(run_id)
        with self._lock:
            if run.outcome is None:
                if run.committing:
                    raise WorkerRefused("commit_started")
                run.outcome = "stopped"
        self._end(run)

    def collect(self, run_id: str) -> WorkerResult:
        """Wait for the end of the program and commit its edits; a second call repeats the first answer.

        A call while another one is still at it is refused as ``running`` and changes nothing."""
        run = self._run(run_id)
        with self._lock:
            mine = run.outcome is None
            if mine and run.collecting:
                raise WorkerRefused("running")
            run.collecting = run.collecting or mine
        if mine:
            try:
                outcome = self._finish(run)
            except WorkerRefused as exc:
                outcome = exc.code
            except BaseException:  # An interrupt during the wait must not leave the program behind.
                with self._lock:
                    if run.outcome is None and run.committing:  # The tip may have moved or not.
                        run.outcome = "commit_interrupted"
                with contextlib.suppress(WorkerRefused):
                    self.stop(run_id)
                raise
            # A stop() that came in meanwhile keeps its word.
            with self._lock:
                if run.outcome is None:
                    run.outcome = outcome
        if isinstance(run.outcome, str):
            if not run.cleared:  # The stop() that set this word was interrupted, or the program did not end then.
                with contextlib.suppress(WorkerRefused):
                    self._end(run)
            raise WorkerRefused(run.outcome)
        return run.outcome

    def _run(self, run_id: object) -> _Live:
        run = self._runs.get(run_id) if type(run_id) is str else None
        if run is None:
            raise WorkerRefused("run_unknown")
        return run

    @staticmethod
    def _state(run: _Live) -> str:
        try:
            return run.worker.status(run.inner_id)
        except Exception as exc:
            raise WorkerRefused("program_state_unknown") from exc

    def _now(self, previous: float | None) -> float:
        try:
            raw = self._clock()
            now = float(raw) if type(raw) in (int, float) else math.nan
        except Exception as exc:
            raise WorkerRefused("clock_invalid") from exc
        if not math.isfinite(now) or (previous is not None and now < previous):
            raise WorkerRefused("clock_invalid")
        return now

    def _stopped(self) -> bool:
        """Anything but a clear False is a stop."""
        try:
            return self._stop_requested() is not False
        except Exception:
            return True

    def _lost(self) -> bool:
        """Renew the lease; anything but a clear True is a lost one."""
        try:
            return self._renew_lease() is not True
        except Exception:
            return True

    def _blocked(self) -> str | None:
        """Why nothing may begin now. The stop mark is read last: renewing can take a while."""
        if self._lost():
            return "lease_lost"
        return "stopped" if self._stopped() else None

    def _end(self, run: _Live) -> None:
        """Stop the program, read back that it ended and drop its run folder."""
        # Whether it ended is read next: the inner worker calls the kill only once and takes it as done.
        with contextlib.suppress(Exception):
            run.worker.stop(run.inner_id)
        if not run.kept.end():
            raise WorkerRefused("program_still_running")
        self._drop(run)

    @staticmethod
    def _drop(run: _Live) -> None:
        """Have the inner worker remove its run folder. It parses first, so it gets no text that could raise."""
        run.kept.muted = True
        with contextlib.suppress(Exception):
            run.worker.collect(run.inner_id)
            run.cleared = True

    def _wait(self, run: _Live) -> str | None:
        """None when the program ended by itself, else why it has to end now."""
        while True:
            state = self._state(run)
            if state == "exited":
                return None
            if state != "running" or self._stopped():
                return "stopped"
            run.now = self._now(run.now)
            if run.now >= run.deadline:
                return "time_limit"
            if run.now - run.renewed >= self._renew_s:
                if self._lost():
                    return "lease_lost"
                run.renewed = run.now
            try:
                self._sleep(min(self._poll_s, run.deadline - run.now))
            except Exception as exc:
                raise WorkerRefused("clock_invalid") from exc

    def _finish(self, run: _Live) -> WorkerResult:
        try:
            word = self._wait(run)
        except WorkerRefused:
            self._end(run)
            raise
        if word is not None:
            self._end(run)
            if word == "time_limit":
                return WorkerResult("timeout", "the time limit ended the program", (), ("time_limit",))
            raise WorkerRefused(word)
        try:
            result = run.worker.collect(run.inner_id)
        except Exception as exc:
            self._drop(run)
            raise WorkerRefused("output_unreadable") from exc
        run.cleared = True
        if run.kept.unreadable:
            raise WorkerRefused("output_unreadable")
        if result.status != "completed":
            return result
        # The commit reads the whole stage and can take longer than one renewal interval.
        word = self._blocked()
        if word is not None:
            raise WorkerRefused(word)
        with self._lock:
            # Marked before the look, so a stop() from here on is refused and an earlier one is seen.
            run.committing = True
            if run.outcome is not None:
                raise WorkerRefused("stopped")
        done = commit_stage(self._manager, replace(run.stage, base=self._onto(run)), run.worker, run.inner_id)
        if not isinstance(done, Committed):
            raise WorkerRefused(f"commit_refused_{done.reason}")
        if done.changed:
            self._made[run.folder] = done.commit
        return replace(result, evidence=(*result.evidence, *self._evidence(run.stage, done)))

    def _onto(self, run: _Live) -> str:
        """The commit to build on: the base, or for a revision the judged commit of the slice.

        The scope check of this run pins the latter in the run's own repo, out of the worker's reach, so it is
        found again after a restart. ``commit_stage`` then wants the tip to be exactly it. A commit that this
        writer made and that is not the judged one leaves the base, so a stage that has moved on is refused."""
        root = self._manager.root
        _, run_name, slice_name = run.stage.branch.split("/")
        try:
            raw = stage_git.run(root.parent / (root.name + "-repos") / run_name, "rev-parse", "--verify",
                                "--end-of-options", f"refs/jarvis/judged/{run_name}/{slice_name}^{{commit}}")
        except (RuntimeError, OSError, ValueError):
            return run.stage.base
        judged = raw.decode("ascii", "replace").strip()
        return judged if self._made.get(run.folder) in (None, judged) else run.stage.base

    @staticmethod
    def _evidence(stage: Stage, done: Committed) -> tuple[str, ...]:
        facts = (f"commit={done.commit}", f"changed={done.changed}")
        if not done.changed:
            return facts
        # Git's text rules can turn CRLF into LF in files that the worker never touched.
        return (*facts, f"line_ends_only_files={_line_end_files(stage, done.commit)}")
