"""AC2LIVEREVW1: read-only Codex REVIEW worker for ``jarvis.work_review.review_slice``.

The prompt (``review_prompt``: brief, spec, diff) goes on stdin; the program runs in a
fresh empty folder, never in the stage. The argv is the read-only form of
``jarvis/codex.py``: sandbox read-only, no approval question, no web search and every
feature of ``CODEX_DISABLED_FEATURES`` off, because "read-only" alone stops writing, not
reading, and the diff is untrusted text. An answer over the output cap fails the run; it
is never cut, since a cut review could hide a finding. Nothing here starts a process
itself: the injected runner does. Nothing uses this module yet.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from jarvis.codex import CODEX_DISABLED_FEATURES
from jarvis.work_review import REVIEW_TOOLS
from jarvis.workers.base import AgentProfile, Worker, WorkerResult
from jarvis.workers.codex import (
    CODEX_EFFORT_DEFAULT,
    CODEX_MODEL_DEFAULT,
    EFFORT_KEY,
    FORCED_LOGIN,
    OUTPUT_LIMIT,
    SANDBOX_DIRS,
    UNVERIFIED,
    WINDOWS_SANDBOX,
    ProcessRunner,
    WorkerRefused,
    _inside,
    scrubbed_env,
    stage_directory,
)

SANDBOX = "read-only"
CONFIGS = ("approval_policy=never", FORCED_LOGIN, "web_search_mode=disabled", WINDOWS_SANDBOX,
           EFFORT_KEY + CODEX_EFFORT_DEFAULT)
TEMP_KEYS = ("TEMP", "TMP", "TMPDIR")
FOLDER_PREFIX = "codex-review-"
# The one accepted Windows form, drive letter and root. \\?\, \\.\, UNC and stream names can name
# the same file with other text, and the stage guards compare text.
DRIVE_FORM = re.compile(r"[A-Za-z]:[\\/][^:]*")
STOP_POLLS, STOP_POLL_S = 50, 0.1  # how long stop() waits for a killed program to end


def build_argv(exe: str, folder: str) -> list[str]:
    """The one command this worker runs; only the program and its folder vary."""
    argv = [exe, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
            "--skip-git-repo-check", "-s", SANDBOX, "-C", folder, "-m", CODEX_MODEL_DEFAULT]
    for config in CONFIGS:
        argv += ["-c", config]
    for feature in CODEX_DISABLED_FEATURES:
        argv += ["--disable", feature]
    return [*argv, "-"]


def _absolute(path: Any, code: str) -> str:
    """``path`` as absolute text in the one accepted form, or a refusal with ``code``."""
    try:
        text = os.fspath(path)
    except TypeError:
        raise WorkerRefused(code) from None
    if type(text) is not str or "\0" in text or not os.path.isabs(text) \
            or (os.name == "nt" and not DRIVE_FORM.fullmatch(text)):
        raise WorkerRefused(code)
    return text


def _real(path: Any, code: str) -> str:
    """``path`` with every link resolved; a link that leads out of the accepted form refuses."""
    return _absolute(os.path.realpath(_absolute(path, code)), code)


def _new_folder(root: str) -> str:
    """A fresh empty folder below ``root``, which must be a real directory, not a link."""
    if not os.path.isdir(root):
        raise WorkerRefused("work_root_missing")
    if os.path.normcase(os.path.realpath(root)) != os.path.normcase(os.path.abspath(root)):
        raise WorkerRefused("work_root_escape")
    try:
        return tempfile.mkdtemp(prefix=FOLDER_PREFIX, dir=os.path.abspath(root))
    except OSError:
        raise WorkerRefused("work_folder_failed") from None


def _verify_folder(folder: str) -> None:
    """Right before the spawn: still a real directory with nothing in it."""
    try:
        empty = not os.listdir(stage_directory(folder))
    except (WorkerRefused, OSError):
        empty = False
    if not empty:
        raise WorkerRefused("work_folder_changed")


def _answer(output: str) -> tuple[str, bool]:
    """Last agent message, whole, and whether a failure event was seen."""
    answer, failed = "", False
    for line in output.split("\n"):  # not splitlines: U+2028 may stand raw inside a JSON string
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if type(event) is not dict:
            continue
        if event.get("type") in ("turn.failed", "error"):
            failed = True
        item = event.get("item")
        if event.get("type") == "item.completed" and type(item) is dict and item.get("type") == "agent_message" \
                and type(item.get("text")) is str:
            answer = item["text"]
    return answer, failed


@dataclass
class _Run:
    handle: Any
    folder: str
    stopped: bool = False


class CodexReviewWorker(Worker):
    """Worker over a read-only ``codex exec``; ``summary`` of the result is the review text."""

    provider = "codex"

    def __init__(self, profile: AgentProfile, stage: Any, work_root: Any, *, runner: ProcessRunner, exe: Any,
                 home: Any, environ: Mapping[str, str] | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if type(profile) is not AgentProfile:
            raise WorkerRefused("profile_invalid")
        if not isinstance(profile.tools, (set, frozenset)) or not profile.tools <= REVIEW_TOOLS:
            raise WorkerRefused("profile_tools")
        if profile.network:
            raise WorkerRefused("profile_network")
        if environ is not None and not isinstance(environ, Mapping):
            raise WorkerRefused("environ_invalid")
        self.profile = profile
        self._exe = _absolute(exe, "command_not_absolute")
        self._stage = _absolute(stage, "stage_not_absolute")
        self._root = _absolute(work_root, "work_root_not_absolute")
        self._home = _absolute(home, "home_not_absolute")
        self._runner = runner
        self._environ = environ
        self._sleep = sleep
        self._runs: dict[str, _Run] = {}

    def start(self, task: str) -> str:
        if type(task) is not str or not task.strip():
            raise WorkerRefused("task_empty")
        if len(self._runs) >= self.profile.budget_sessions:
            raise WorkerRefused("budget_sessions_exhausted")
        env = scrubbed_env(self._environ)
        # Windows reads a variable in any key case, so look it up that way.
        homes = [k for k in env if k.upper() == "CODEX_HOME"]
        if len(homes) > 1:
            raise WorkerRefused("codex_home_repeated")
        given = env.pop(homes[0]) if homes else ""
        codex_home = _real(given or os.path.join(self._home, ".codex"), "codex_home_not_absolute")
        stage, root = _real(self._stage, "stage_not_absolute"), _real(self._root, "work_root_not_absolute")
        # The stage holds what the writer made: no program, login or work folder from there.
        for path, code in ((_real(self._exe, "command_not_absolute"), "exe_in_stage"),
                           (codex_home, "codex_home_in_stage"), (root, "work_root_in_stage")):
            if _inside(path, stage):
                raise WorkerRefused(code)
        if _inside(root, codex_home):
            raise WorkerRefused("work_root_in_codex_home")
        folder = _new_folder(self._root)
        env = {k: v for k, v in env.items() if k.upper() not in SANDBOX_DIRS}
        env.update(dict.fromkeys(TEMP_KEYS, folder))
        env["CODEX_HOME"] = codex_home  # exactly the checked folder, also when it is the default one
        try:
            # The prompt goes on stdin, never in argv: untrusted text must not parse as a flag.
            handle = self._runner.start(build_argv(self._exe, folder), folder, env, task,
                                        lambda: _verify_folder(folder))
        except Exception as exc:
            shutil.rmtree(folder, ignore_errors=True)
            if isinstance(exc, WorkerRefused):
                raise
            raise WorkerRefused("start_failed") from None
        run_id = f"codex-reviewer-{len(self._runs) + 1}"
        self._runs[run_id] = _Run(handle, folder)
        return run_id

    def _run(self, run_id: str) -> _Run:
        run = self._runs.get(run_id) if type(run_id) is str else None
        if run is None:
            raise WorkerRefused("unknown_run")
        return run

    def status(self, run_id: str) -> str:
        run = self._run(run_id)
        if run.stopped:
            return "stopped"
        return "running" if self._runner.poll(run.handle) is None else "exited"

    def stop(self, run_id: str) -> None:
        """Kill once, then wait a bounded time for the end: a caller may collect only once,
        and the folder cannot go while the program still runs in it."""
        run = self._run(run_id)
        if not run.stopped:
            if self._runner.poll(run.handle) is None:
                self._runner.kill(run.handle)
            run.stopped = True
        for _ in range(STOP_POLLS):
            if self._runner.poll(run.handle) is not None:
                shutil.rmtree(run.folder, ignore_errors=True)
                return
            self._sleep(STOP_POLL_S)

    def collect(self, run_id: str) -> WorkerResult:
        run = self._run(run_id)
        code = self._runner.poll(run.handle)
        if code is None:
            raise WorkerRefused("run_still_running")
        shutil.rmtree(run.folder, ignore_errors=True)
        status, summary = "failed", ""
        if run.stopped:
            summary = "worker was stopped before it finished"
        else:
            output = self._runner.output(run.handle)
            if len(output) > OUTPUT_LIMIT:
                summary = "worker output is over the cap"
            else:
                summary, failed = _answer(output)
                if code == 0 and not failed:
                    status = "completed"
        return WorkerResult(status=status, summary=summary, changed_files=(),
                            evidence=(f"exit_code={code}", UNVERIFIED))
