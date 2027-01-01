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
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jarvis.codex import CODEX_DISABLED_FEATURES, CODEX_WEB_SEARCH_OFF
from jarvis.work_review import ARGUMENTS_REFUSED, REVIEW_TOOLS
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
    real_path,
    scrubbed_env,
    stage_directory,
)

SANDBOX = "read-only"
CONFIGS = ("approval_policy=never", FORCED_LOGIN, CODEX_WEB_SEARCH_OFF, WINDOWS_SANDBOX,
           EFFORT_KEY + CODEX_EFFORT_DEFAULT)
TEMP_KEYS = ("TEMP", "TMP", "TMPDIR")
FOLDER_PREFIX = "codex-review-"
# The one accepted Windows form, drive letter and root. \\?\, \\.\, UNC and stream names can name
# the same file with other text, and the stage guards compare text.
DRIVE_FORM = re.compile(r"[A-Za-z]:[\\/][^:]*")
MOUNT_POINT = 0xA0000003  # reparse tag of a junction; the name in ``stat`` exists on Windows only
# Events that carry neither an answer nor a failure: only these are skipped with a key twice.
NOISE_EVENTS = frozenset({"thread.started", "turn.started", "turn.completed", "item.started", "item.updated"})
KNOWN_EVENTS = NOISE_EVENTS | {"item.completed", "turn.failed", "error"}
# A line that is no JSON must hold none of these to count as plain text. Nothing looks further into it. The
# last one is what the runner puts where it could not decode a byte.
NOT_PLAIN = ("{", "\\u", "\\x", "\ufffd")
STOP_POLLS, STOP_POLL_S = 50, 0.1 # how long stop() waits for a killed program to end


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
    return _absolute(real_path(_absolute(path, code), code), code)


def _clear_of_stage(path: Any, stage: str, form: str, inside: str) -> str:
    """``path`` with every link resolved, for the caller to use in place of the given text.

    Refuses with ``inside`` when any place on the way touches ``stage`` (resolved, existing):
    each folder of the given text from the drive down, and each folder of every link target
    met there. So a way through the stage to somewhere outside refuses too, since the writer
    can turn a link in the stage. A place that cannot be read refuses; only a place that is
    not there passes. ``form`` is the code for a path outside the one accepted form.
    """
    real = _real(path, form)
    ways, seen = [_absolute(path, form)], set()
    while ways:
        way = Path(os.path.abspath(ways.pop()))
        for step in map(str, (*reversed(way.parents), way)):
            if step in seen:
                continue
            seen.add(step)
            if _inside(_real(step, form), stage):
                raise WorkerRefused(inside)
            target = ""
            try:
                info = os.lstat(step)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == MOUNT_POINT:
                    target = os.readlink(step)
                same = os.path.samefile(step, stage)
            except FileNotFoundError:
                same = False
            except (OSError, ValueError):
                same = True
            if same:
                raise WorkerRefused(inside)
            if target:
                # Windows gives a link target back as \\?\C:\...; any other such form (a volume GUID,
                # UNC) refuses here: without its prefix it would read as a folder next to the link.
                if target.startswith(("\\\\?\\", "\\??\\")):
                    target = target[4:]
                    if not DRIVE_FORM.fullmatch(target):
                        raise WorkerRefused(form)
                ways.append(_absolute(os.path.join(real_path(os.path.dirname(step), form), target), form))
    return real


def _new_folder(root: str, given: str) -> str:
    """A fresh empty folder below ``root``, the resolved form of ``given``: a real directory, not a link."""
    if not os.path.isdir(root):
        raise WorkerRefused("work_root_missing")
    if os.path.normcase(root) != os.path.normcase(os.path.abspath(given)):
        raise WorkerRefused("work_root_escape")
    try:
        return tempfile.mkdtemp(prefix=FOLDER_PREFIX, dir=root)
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


class _RepeatedKey(Exception):
    """Not a ValueError: a line with a key twice fails the run, unless ``_noise`` knows its event."""


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise _RepeatedKey
    return data


def _noise(line: str) -> bool:
    """Whether a line with a key twice is an event of ``NOISE_EVENTS``, named by exactly one type."""
    try:
        pairs = json.loads(line, object_pairs_hook=tuple)  # an object becomes a tuple, a list stays one
    except (ValueError, RecursionError):
        return False
    kinds = [value for key, value in pairs if key == "type"] if type(pairs) is tuple else []
    return len(kinds) == 1 and type(kinds[0]) is str and kinds[0] in NOISE_EVENTS


def _bad_name(line: str) -> bool:
    """Whether an event line with U+FFFD (a byte the runner could not decode) has it in a name, or is no known event.

    The names are every key, the event's type and the item's type. In the other texts a reviewer may quote it.
    """
    if "\ufffd" not in line:
        return False
    keys: list[str] = []

    def pairs_of(pairs: list[tuple[str, Any]]) -> tuple[tuple[str, Any], ...]:
        keys.extend(key for key, _ in pairs)
        return tuple(pairs)  # an object becomes a tuple, so a key twice stays; a list stays one

    try:
        event = json.loads(line, object_pairs_hook=pairs_of)
        kinds = [value for key, value in event if key == "type"]
        items = [value for key, value in event if key == "item" and type(value) is tuple]
        names = keys + [str(value) for item in items for key, value in item if key == "type"]
    except (ValueError, RecursionError):
        return True
    return not kinds or any(type(kind) is not str or kind not in KNOWN_EVENTS for kind in kinds) \
        or any("\ufffd" in name for name in names)


def _has_event(output: str) -> bool:
    """Whether the program got as far as an event line, a cut or odd one too. It refuses its arguments before.

    A readable list, string or number is no event line here, whatever it holds.
    """
    for line in output.split("\n"):
        try:
            if type(json.loads(line)) is dict:
                return True
        except (ValueError, RecursionError):
            if "{" in line:
                return True
    return False


def _answer(output: str) -> tuple[str, bool]:
    """Last agent message, whole, and whether a failure event or a line nobody can vouch for was seen.

    A line is blank, a JSON object (an event) or something else. Something else is skipped only as plain text:
    no JSON value and nothing of ``NOT_PLAIN`` in it. An event with a repeated key fails too, if it is no noise,
    and one with a byte that could not be decoded, if ``_bad_name`` says so.
    """
    answer, failed = "", False
    for line in output.split("\n"):  # not splitlines: U+2028 may stand raw inside a JSON string
        try:
            event = json.loads(line, object_pairs_hook=_unique_keys)
        except _RepeatedKey:  # two readers could take two different answers from it
            failed = failed or not _noise(line) or _bad_name(line)
            continue
        except RecursionError:  # nobody can say what it holds, a failure event too
            failed = True
            continue
        except json.JSONDecodeError:  # no JSON: blank, plain text or a failure
            failed = failed or any(mark in line for mark in NOT_PLAIN)
            continue
        except ValueError:  # a number too long to read, so nobody can say whether it is JSON
            failed = True
            continue
        if type(event) is not dict:
            failed = True
            continue
        if event.get("type") in ("turn.failed", "error") or _bad_name(line):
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
        self._lock = threading.Lock()  # guards _runs and _starting, so two starts share no id or slot
        self._starting = 0

    def start(self, task: str) -> str:
        if type(task) is not str or not task.strip():
            raise WorkerRefused("task_empty")
        with self._lock:
            if len(self._runs) + self._starting >= self.profile.budget_sessions:
                raise WorkerRefused("budget_sessions_exhausted")
            self._starting += 1
        run = None
        try:
            run = self._spawn(task)
        finally:
            with self._lock:
                self._starting -= 1
                run_id = f"codex-reviewer-{len(self._runs) + 1}"
                if run is not None:
                    self._runs[run_id] = run
        return run_id

    def _spawn(self, task: str) -> _Run:
        env = scrubbed_env(self._environ)
        # Windows reads a variable in any key case, so look it up that way.
        homes = [k for k in env if k.upper() == "CODEX_HOME"]
        if len(homes) > 1:
            raise WorkerRefused("codex_home_repeated")
        given = env.pop(homes[0]) if homes else ""
        stage = _real(self._stage, "stage_not_absolute")
        if not os.path.isdir(stage):
            raise WorkerRefused("stage_missing")  # nothing can be compared with it
        # The stage holds what the writer made: no program, login or work folder from there or
        # through there. Only the resolved paths of this check are used below.
        exe = _clear_of_stage(self._exe, stage, "command_not_absolute", "exe_in_stage")
        codex_home = _clear_of_stage(given or os.path.join(self._home, ".codex"), stage,
                                     "codex_home_not_absolute", "codex_home_in_stage")
        root = _clear_of_stage(self._root, stage, "work_root_not_absolute", "work_root_in_stage")
        if _inside(root, codex_home):
            raise WorkerRefused("work_root_in_codex_home")
        folder = _new_folder(root, self._root)
        env = {k: v for k, v in env.items() if k.upper() not in SANDBOX_DIRS}
        env.update(dict.fromkeys(TEMP_KEYS, folder))
        env["CODEX_HOME"] = codex_home  # exactly the checked folder, also when it is the default one
        try:
            # The prompt goes on stdin, never in argv: untrusted text must not parse as a flag.
            handle = self._runner.start(build_argv(exe, folder), folder, env, task,
                                        lambda: _verify_folder(folder))
        except Exception as exc:
            shutil.rmtree(folder, ignore_errors=True)
            if isinstance(exc, WorkerRefused):
                raise
            raise WorkerRefused("start_failed") from None
        return _Run(handle, folder)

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
        evidence = [f"exit_code={code}", UNVERIFIED]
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
                elif code != 0 and not _has_event(output):
                    evidence.append(ARGUMENTS_REFUSED)
        return WorkerResult(status=status, summary=summary, changed_files=(),
                            evidence=tuple(evidence))
