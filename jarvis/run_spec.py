"""CMDRUN2: run one typed operation on the silent path (K180, K95).

``execute`` builds the RunSpec itself with ``typed_ops.build`` (a RunSpec handed in is refused), then
resolves the real exe and cwd (links, junctions) and re-checks them before anything starts: the exe
must be the trusted-table value and the cwd must stay inside the work folder; every request path is
resolved too and must stay inside the work folder and pass build() again as its real path (the child
gets the real paths). The child runs as an
argv list with shell=False inside ``cmd_run``'s kill-on-close job. A card-kind refusal is
"card_required" and never spawns; the card path (grant, consume, settle) is not built here.
An exit code known is "done"; a lost child, a crash after spawn or a timeout is "unknown_outcome"
and is never retried by this module. No public function raises.
"""

import contextlib
import dataclasses
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from jarvis import cmd_run, typed_ops

__all__ = ["CARD_REQUIRED", "DONE", "REFUSED", "UNKNOWN", "Result", "execute"]

DONE, UNKNOWN, REFUSED, CARD_REQUIRED = "done", "unknown_outcome", "refused", "card_required"
_GRACE_S = 30.0
_CHUNK = 1 << 16
_GIT_OPS = (typed_ops.GitStatus, typed_ops.GitLog, typed_ops.GitDiff, typed_ops.GitShow)
_TABLE_KEYS = ("python", "git")
_DRIVE_ABS = re.compile(r"[A-Za-z]:[\\/]")


@dataclass(frozen=True, slots=True)
class Result:
    status: str  # DONE | UNKNOWN | REFUSED | CARD_REQUIRED
    reason: str | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False


def _abs(v: Any) -> bool:
    """A drive-letter absolute path (no UNC, device or \\\\?\\ form) without NUL."""
    return type(v) is str and "\x00" not in v and _DRIVE_ABS.match(v) is not None


def _config_refusal(workdir: Any, trusted: Any) -> str | None:
    if not _abs(workdir):
        return "workdir"
    if type(trusted) is not dict or not trusted:
        return "trusted_table"
    apps = trusted.get("apps", {})
    if type(apps) is not dict or not all(type(k) is str and _abs(v) for k, v in apps.items()):
        return "trusted_table"
    if not all(_abs(trusted[k]) for k in _TABLE_KEYS if k in trusted):
        return "trusted_table"
    return None


def _limits(timeout_s: Any, out_cap: Any) -> tuple[float, int] | None:
    if type(timeout_s) not in (int, float) or not 0 < timeout_s < float("inf") or type(out_cap) is not int:
        return None  # bool, NaN, inf and non-positive timeouts are refused
    return min(max(timeout_s, 1), cmd_run.MAX_TIMEOUT_S), min(max(out_cap, 0), cmd_run.MAX_OUT_CAP)


def _trusted_exe(request: Any, trusted: dict) -> str:
    """The trusted-table value build() took the exe from (same keys as typed_ops)."""
    if type(request) is typed_ops.LaunchApp:
        return trusted["apps"][request.app_id.lower().removesuffix(".exe")]
    return trusted["git"] if type(request) in _GIT_OPS else trusted["python"]


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _inside(child: str, root: str) -> bool:
    try:
        return os.path.commonpath([child, root]) == root
    except ValueError:  # another drive, or mixed absolute/relative
        return False


def _prepare(request: Any, workdir: Any, trusted: Any, grant: Any, timeout_s: Any,
             out_cap: Any) -> Result | tuple[list[str], str, float, int]:
    """(argv, cwd, timeout, cap) to spawn, or the refusal; nothing runs here."""
    if isinstance(request, (typed_ops.RunSpec, typed_ops.Refused)):
        return Result(REFUSED, "not_a_request")  # only build() makes a RunSpec
    refusal = _config_refusal(workdir, trusted)
    if refusal is not None:
        return Result(REFUSED, refusal)
    limits = _limits(timeout_s, out_cap)
    if limits is None:
        return Result(REFUSED, "bad_limit")
    spec = typed_ops.build(request, workdir, trusted)
    if isinstance(spec, typed_ops.Refused):
        if spec.kind == typed_ops.CARD:
            return Result(CARD_REQUIRED, spec.reason if grant is None else "card_path_not_built")
        return Result(REFUSED, spec.reason)
    if grant is not None:
        return Result(REFUSED, "card_path_not_built")  # a grant never widens the silent path
    if type(spec) is not typed_ops.RunSpec:
        return Result(REFUSED, "internal")
    exe, cwd = os.path.realpath(spec.exe), os.path.realpath(spec.cwd)
    if _norm(exe) != _norm(_trusted_exe(request, trusted)):
        return Result(REFUSED, "exe_mismatch")
    if not _inside(_norm(cwd), _norm(workdir)):
        return Result(REFUSED, "cwd_outside_workdir")
    spec = _resolved(request, workdir, trusted)
    if isinstance(spec, Result):
        return spec
    return [exe, *spec.argv[1:]], cwd, *limits


def _resolved(request: Any, workdir: str, trusted: dict) -> typed_ops.RunSpec | Result:
    """The RunSpec rebuilt from the real target paths (links, junctions), or the refusal.

    Each request path must resolve inside the work folder (the cwd check made it its own realpath) and
    the real relative path must pass build() for the same op again, so a link onto a protected name,
    into .git or onto a non-recorded script is refused like the name itself. A Git op's .git must not
    be a link.
    """
    # shortcut: a link swapped in between this check and the child's open is not caught, and a
    # hardlinked file looks like a plain file; close both with handle-based opens in the child if
    # the work folder ever holds content written by someone other than this user.
    real = {}
    for field in ("path", "src", "dst"):
        value = getattr(request, field, None)
        if type(value) is not str or value == "":
            continue  # "" is the work folder itself, already checked as the cwd
        target = os.path.realpath(os.path.join(workdir, value))
        if not _inside(_norm(target), _norm(workdir)):
            return Result(REFUSED, "link_escape")
        rel = os.path.relpath(target, workdir)
        real[field] = "" if rel == "." else rel
    if type(request) in _GIT_OPS:
        # git walks whole trees (the path, "" = all of it, and .git) and follows junctions inside them
        dot_git = os.path.join(workdir, ".git")
        tree = os.path.join(workdir, real.get("path", ""))
        if _norm(os.path.realpath(dot_git)) != _norm(dot_git) or _link_below(dot_git) or _link_below(tree):
            return Result(REFUSED, "link_escape")
    spec = typed_ops.build(dataclasses.replace(request, **real), workdir, trusted)
    if type(spec) is not typed_ops.RunSpec:
        return Result(REFUSED, "resolved:" + getattr(spec, "reason", "internal"))
    return spec


def _link_below(top: str) -> bool:
    """True when a link or junction sits anywhere below the folder ``top``; an unreadable folder counts."""
    # shortcut: walks the whole tree per Git op, fine for a work folder; cache if git ops get frequent.
    stack = [top] if os.path.isdir(top) else []
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink() or entry.is_junction():
                        return True
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except OSError:
            return True
    return False


def _drain(stream: Any, cap: int, sink: bytearray, over: list[bool]) -> None:
    # Keep reading past the cap so the child never blocks on a full pipe.
    try:
        while chunk := stream.read(_CHUNK):
            room = cap - len(sink)
            if len(chunk) > room:
                over[0] = True
            sink += chunk[:max(room, 0)]
    except Exception:  # noqa: BLE001 - a broken pipe ends the read; the output is then incomplete
        over[0] = True


def _collect(child: Any, timeout: float, cap: int, clock: Callable[[], float]) -> Result:
    """Wait for the owned child; any fault once it exists is UNKNOWN, never retried (K95)."""
    deadline = clock() + timeout + _GRACE_S
    out, err, over = bytearray(), bytearray(), [False]
    readers = [threading.Thread(target=_drain, args=(stream, cap, sink, over), daemon=True)
               for stream, sink in ((child.stdout, out), (child.stderr, err))]
    try:
        for reader in readers:
            reader.start()
        code = child.wait(timeout)
    except Exception as exc:  # noqa: BLE001 - timeout or lost child: the run may or may not have happened
        # cmd_run's subprocess: this module stays out of the subprocess-importer allow-list.
        timed_out = isinstance(exc, cmd_run.subprocess.TimeoutExpired)
        return Result(UNKNOWN, "timeout" if timed_out else "lost_child")
    finally:
        # The outcome above stands if the kill fails; the job closes with this process.
        with contextlib.suppress(Exception):
            child.kill_tree()  # always: a grandchild still holding a pipe goes with the tree
        for reader in readers:
            if reader.ident is not None:
                reader.join(max(0.0, deadline - clock()))
            if reader.is_alive():
                over[0] = True
    if type(code) is not int:
        return Result(UNKNOWN, "lost_child")
    # shortcut: UTF-8 with replacement; OEM-codepage output shows U+FFFD, set the encoding when wired.
    stdout, stderr = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    return Result(DONE, None, code, stdout, stderr, over[0])


def execute(request: Any, workdir: Any, trusted: Any, *, grant: Any = None, timeout_s: Any = 120,
            out_cap: Any = cmd_run.MAX_OUT_CAP, spawn: Callable[..., Any] = cmd_run.spawn_owned,
            clock: Callable[[], float] = time.monotonic) -> Result:
    """Run one silent typed request once; every outcome is a ``Result``, never an exception.

    ``grant`` is accepted only to refuse it: the card path is not built in this module.
    """
    try:
        plan = _prepare(request, workdir, trusted, grant, timeout_s, out_cap)
    except Exception:  # noqa: BLE001 - nothing has started yet
        return Result(REFUSED, "internal")
    if isinstance(plan, Result):
        return plan
    argv, cwd, timeout, cap = plan
    try:
        child = spawn(argv, cwd)
    except Exception:  # noqa: BLE001 - the spawn may have started the child: unknown, not refused
        return Result(UNKNOWN, "spawn_fault")
    if type(child) is str:
        return Result(REFUSED, child)  # the wrapper's code: nothing ran
    try:
        result = _collect(child, timeout, cap, clock)
    except Exception:  # noqa: BLE001 - a child existed
        return Result(UNKNOWN, "lost_child")
    if result.status == DONE and type(request) is typed_ops.ListDir:
        kept = "\n".join(line for line in result.stdout.splitlines() if typed_ops.visible(line))
        return Result(DONE, None, result.exit_code, kept, result.stderr, result.truncated)
    return result
