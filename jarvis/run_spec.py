"""CMDRUN2: run one typed operation on the silent path (K180, K95).

``execute`` builds the RunSpec itself with ``typed_ops.build`` (a RunSpec handed in is refused), then
resolves the real exe and cwd (links, junctions) and re-checks them before anything starts: the exe
must be the trusted-table value and the cwd must stay inside the work folder; every request path is
resolved too and must stay inside the work folder and pass build() again as its real path (the child
gets the real paths). The child runs as an
argv list with shell=False inside ``cmd_run``'s kill-on-close job. A card-kind refusal is
"card_required" and never spawns there.
An exit code known is "done"; a lost child, a crash after spawn or a timeout is "unknown_outcome"
and is never retried by this module. No public function raises.

Card path (CMDRUN2C): ``card`` shows the RunSpec a card-kind request would run, after the same real
path checks, with ``action_digest`` of it and of the script's content (sha256); the card is bound to
that digest. ``run_card`` rebuilds and re-checks the RunSpec, opens the script once by handle (read
sharing only: until the child exits nobody can write it or rename it or a folder above it) at exactly
its checked real path, hashes those bytes, consumes the single-use grant against that digest
(compare-and-set, expiry), has the caller's ``commit`` write that consume durably and only then
spawns once; a spawn refusal after the consume is UNKNOWN; the grant settles to done or
unknown_outcome and is never retried (K95). Any change in exe, argv, cwd or script content changes
the digest: nothing runs and a new card is required.
"""

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from jarvis import card_grant, cmd_run, typed_ops

__all__ = ["CARD_REQUIRED", "DONE", "REFUSED", "UNKNOWN", "CardRun", "Result", "action_digest", "card", "execute",
           "run_card"]

DONE, UNKNOWN, REFUSED, CARD_REQUIRED = "done", "unknown_outcome", "refused", "card_required"
_GRACE_S = 30.0
_CHUNK = 1 << 16
_GIT_OPS = (typed_ops.GitStatus, typed_ops.GitLog, typed_ops.GitDiff, typed_ops.GitShow)
_TABLE_KEYS = ("python", "git")
_DRIVE_ABS = re.compile(r"[A-Za-z]:[\\/]")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FILE_SHARE_READ, _OPEN_EXISTING = 1, 3


@dataclass(frozen=True, slots=True)
class Result:
    status: str  # DONE | UNKNOWN | REFUSED | CARD_REQUIRED
    reason: str | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class CardRun:
    result: Result
    book: Any  # the grant book after this run (unchanged when nothing was consumed)
    records: tuple = ()  # grant records the caller still appends to its ledger (the consume went via commit)


def action_digest(spec: Any, content_sha: Any = None) -> str | None:
    """sha256 hex of [exe, [argv...], cwd, content_sha] as ASCII JSON; else None.

    ``content_sha`` is the script's sha256 (64 lowercase hex); without it there is no digest, so a
    card bound to the older three-part digest never matches and never runs.
    """
    try:
        if (type(spec) is not typed_ops.RunSpec or type(spec.exe) is not str or type(spec.cwd) is not str
                or type(spec.argv) is not tuple or not all(type(a) is str for a in spec.argv)
                or type(content_sha) is not str or not _SHA256.fullmatch(content_sha)):
            return None
        blob = json.dumps([spec.exe, list(spec.argv), spec.cwd, content_sha], ensure_ascii=True,
                          separators=(",", ":"))
        return hashlib.sha256(blob.encode("ascii")).hexdigest()
    except Exception:  # noqa: BLE001 - a str subclass trick or a huge argv: no digest
        return None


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
            return Result(CARD_REQUIRED, spec.reason if grant is None else "use_run_card")
        return Result(REFUSED, spec.reason)
    if grant is not None:
        return Result(REFUSED, "grant_not_needed")  # a grant never widens the silent path
    real = _real(request, workdir, trusted, spec, typed_ops.build)
    if isinstance(real, Result):
        return real
    return list(real.argv), real.cwd, *limits


def _real(request: Any, workdir: str, trusted: dict, spec: Any, make: Callable[..., Any]) -> typed_ops.RunSpec | Result:
    """The RunSpec that actually runs (real exe, real cwd, real request paths), or the refusal."""
    if type(spec) is not typed_ops.RunSpec:
        return Result(REFUSED, "internal")
    exe, cwd = os.path.realpath(spec.exe), os.path.realpath(spec.cwd)
    if _norm(exe) != _norm(_trusted_exe(request, trusted)):
        return Result(REFUSED, "exe_mismatch")
    if not _inside(_norm(cwd), _norm(workdir)):
        return Result(REFUSED, "cwd_outside_workdir")
    spec = _resolved(request, workdir, trusted, make)
    if isinstance(spec, Result):
        return spec
    return typed_ops.RunSpec(exe, (exe, *spec.argv[1:]), cwd)


def _card_prepare(request: Any, workdir: Any, trusted: Any, timeout_s: Any,
                  out_cap: Any) -> Result | tuple[typed_ops.RunSpec, str, float, int]:
    """(real RunSpec, card reason, timeout, cap) of a card-kind request, or the refusal; nothing runs here."""
    if isinstance(request, (typed_ops.RunSpec, typed_ops.Refused)):
        return Result(REFUSED, "not_a_request")
    refusal = _config_refusal(workdir, trusted)
    if refusal is not None:
        return Result(REFUSED, refusal)
    limits = _limits(timeout_s, out_cap)
    if limits is None:
        return Result(REFUSED, "bad_limit")
    spec = typed_ops.card_build(request, workdir, trusted)
    if type(spec) is not typed_ops.RunSpec:
        return Result(REFUSED, getattr(spec, "reason", "internal"))  # silent, forbidden or unbuildable
    real = _real(request, workdir, trusted, spec, typed_ops.card_build)
    if isinstance(real, Result):
        return real
    return real, typed_ops.build(request, workdir, trusted).reason, *limits


def _resolved(request: Any, workdir: str, trusted: dict,
              make: Callable[..., Any] = typed_ops.build) -> typed_ops.RunSpec | Result:
    """The RunSpec rebuilt from the real target paths (links, junctions), or the refusal.

    Each request path must resolve inside the work folder (the cwd check made it its own realpath) and
    the real relative path must pass the same builder for the same op again, so a link onto a protected name,
    into .git or onto a non-recorded script is refused like the name itself. A Git op's .git must not
    be a link.
    """
    # shortcut: on the silent path a link swapped in between this check and the child's open is not
    # caught, and a hardlinked file looks like a plain file (a card's script is pinned and hashed by
    # _pin instead); add handle-based opens here if the work folder ever holds content written by
    # someone other than this user.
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
    spec = make(dataclasses.replace(request, **real), workdir, trusted)
    if type(spec) is not typed_ops.RunSpec:
        return Result(REFUSED, "resolved:" + getattr(spec, "reason", "internal"))
    return spec


def _link_below(top: str) -> bool:
    """True when a link or junction sits anywhere below ``top``; what cannot be looked at counts."""
    # shortcut: walks the whole tree per Git op, fine for a work folder; cache if git ops get frequent.
    try:
        if not stat.S_ISDIR(os.stat(top).st_mode):
            return False
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):  # not os.path.isdir: it answers False for a folder it cannot inspect
        return True
    stack = [top]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink() or entry.is_junction():
                        return True
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except (OSError, ValueError, AttributeError):  # Python 3.11 has no is_junction: unknown counts as a link
            return True
    return False


def _pin(path: str) -> tuple[int, str] | None:
    """(fd, sha256 hex of its bytes) for the file at ``path``, else None; the caller closes the fd.

    The handle shares reading only, so while it is open the file cannot be written, renamed or
    deleted and no folder above it can be renamed (so not swapped for a link or junction); the child
    reads these same bytes. None when the open fails or lands anywhere but ``path`` itself (a link or
    junction swapped in after the path check).
    """
    import _winapi  # Windows only, like cmd_run's job object
    import ctypes
    import msvcrt
    from ctypes import wintypes

    fd = None
    try:
        handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, _FILE_SHARE_READ, 0, _OPEN_EXISTING, 0, 0)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise
        final_path = ctypes.WinDLL("kernel32").GetFinalPathNameByHandleW
        final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
        final_path.restype = wintypes.DWORD
        buf = ctypes.create_unicode_buffer(32768)
        n = final_path(handle, buf, len(buf), 0)  # 0: the DOS path, "\\?\C:\..."
        final = buf.value if 0 < n < len(buf) else ""
        if not final.startswith("\\\\?\\") or final.startswith("\\\\?\\UNC\\") or _norm(final[4:]) != _norm(path):
            os.close(fd)
            return None
        with open(fd, "rb", closefd=False) as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        return fd, sha
    except Exception:  # noqa: BLE001 - unreadable, missing or locked: no pin
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        return None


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
    out, err, over = bytearray(), bytearray(), [False]
    deadline = 0.0
    readers: list[threading.Thread] = []
    try:  # nothing that can raise stands before this: the finally below is what kills the child
        deadline = clock() + timeout + _GRACE_S
        readers = [threading.Thread(target=_drain, args=(stream, cap, sink, over), daemon=True)
                   for stream, sink in ((child.stdout, out), (child.stderr, err))]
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


def _launch(request: Any, argv: list[str], cwd: str, timeout: float, cap: int, spawn: Callable[..., Any],
            clock: Callable[[], float]) -> Result:
    """Spawn once and collect; a spawn refusal is REFUSED (nothing ran), any later fault UNKNOWN."""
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
        lines = result.stdout.split("\n")  # not splitlines(): a name may hold U+2028, U+2029 or U+0085
        if result.truncated and not lines[-1].endswith("\r"):  # with "\r" the name is whole, only its "\n" is cut
            del lines[-1]  # the cap cut this name: it is no real entry, and ".en" would pass where ".env" does not
        names = (line.removesuffix("\r") for line in lines)
        kept = "\n".join(name for name in names if typed_ops.visible(name))
        return Result(DONE, None, result.exit_code, kept, result.stderr, result.truncated)
    return result


def execute(request: Any, workdir: Any, trusted: Any, *, grant: Any = None, timeout_s: Any = 120,
            out_cap: Any = cmd_run.MAX_OUT_CAP, spawn: Callable[..., Any] = cmd_run.spawn_owned,
            clock: Callable[[], float] = time.monotonic, promote: Callable[..., Any] | None = None) -> Result:
    """Run one silent typed request once; every outcome is a ``Result``, never an exception.

    ``grant`` is accepted only to refuse it: a card-kind request runs through ``run_card``.
    ``promote(request, workdir, trusted, outcome)`` is told "approved_ok" or "approved_failed" after a
    run that was built and started; its fault or return value never changes the result (PROMOTE1B1).
    """
    try:
        plan = _prepare(request, workdir, trusted, grant, timeout_s, out_cap)
    except Exception:  # noqa: BLE001 - nothing has started yet
        return Result(REFUSED, "internal")
    if isinstance(plan, Result):
        return plan
    result = _launch(request, *plan, spawn, clock)
    _tell(promote, request, workdir, trusted, result)
    return result


def _tell(promote: Any, request: Any, workdir: Any, trusted: Any, result: Result) -> None:
    """Report a started run's outcome to the hook; a refusal ran nothing, an unknown outcome counts as failed."""
    if promote is None or result.status not in (DONE, UNKNOWN):
        return
    outcome = "approved_ok" if result.status == DONE and result.exit_code == 0 else "approved_failed"
    try:
        promote(request, workdir, trusted, outcome)
    except Exception:  # noqa: BLE001 - recording never blocks or changes the run's own result
        pass


def card(request: Any, workdir: Any, trusted: Any) -> dict | Result:
    """The card payload of a card-kind request, else a REFUSED ``Result``; never raises, nothing runs.

    {"command": [exe, *args], "folder": cwd, "reason": why a card is needed, "digest": action_digest}:
    the full command and folder are data for the detail view; the card is bound to the digest.
    """
    try:
        plan = _card_prepare(request, workdir, trusted, 120, 0)
        if isinstance(plan, Result):
            return plan
        spec, reason = plan[0], plan[1]
        pinned = _pin(spec.argv[-1]) if spec.argv else None
        if pinned is None:
            return Result(REFUSED, "script_unreadable")
        os.close(pinned[0])
        digest = action_digest(spec, pinned[1])
        if digest is None:
            return Result(REFUSED, "internal")
        return {"command": list(spec.argv), "folder": spec.cwd, "reason": reason, "digest": digest}
    except Exception:  # noqa: BLE001
        return Result(REFUSED, "internal")


def run_card(request: Any, workdir: Any, trusted: Any, grant_id: Any, book: Any, now: Any, *,
             commit: Any = None, timeout_s: Any = 120, out_cap: Any = cmd_run.MAX_OUT_CAP,
             spawn: Callable[..., Any] = cmd_run.spawn_owned, clock: Callable[[], float] = time.monotonic) -> CardRun:
    """Run one approved card-kind request once under its grant; every outcome is a ``CardRun``.

    The RunSpec is rebuilt and re-checked here and its digest consumed against the grant (single use,
    unexpired); a changed exe, argv, cwd or script content is "card_required"/"action_changed" and
    nothing runs. The script is pinned by handle (``_pin``) from its hash until the child has exited; a
    pin that fails (missing, locked, or a link swapped in) is "script_changed" before the consume.
    ``now`` is a zero-argument clock (grant time), read right before the consume, after the file checks.
    ``commit(record)`` is the caller's durable ledger write: it appends the consume record by an atomic
    compare-and-set (only while the stored grant is still issued) and returns True only once the record
    is durable. Anything but True (or a raise) is "grant:not_committed": nothing spawns, book unchanged.
    So a crash after the commit, or a second caller on the same book snapshot, can never run it again.
    After the commit the grant is spent and settles: done with an exit code, otherwise unknown_outcome
    (a spawn refusal included, so the status is UNKNOWN, not REFUSED); never retried, a new card is needed.
    ``records`` holds only what the caller still has to append (the settle record).
    """
    try:
        plan = _card_prepare(request, workdir, trusted, timeout_s, out_cap)
    except Exception:  # noqa: BLE001 - nothing has started yet
        plan = Result(REFUSED, "internal")
    if isinstance(plan, Result):
        return CardRun(plan, book)
    spec, _reason, timeout, cap = plan
    if not callable(commit) or not callable(now):
        return CardRun(Result(REFUSED, "grant:no_commit" if not callable(commit) else "grant:bad_clock"), book)
    pinned = _pin(spec.argv[-1]) if spec.argv else None
    if pinned is None:
        return CardRun(Result(REFUSED, "script_changed"), book)  # before the consume: the grant is untouched
    try:  # the script stays pinned from its hash until the child has exited
        return _run_pinned(request, spec, pinned[1], timeout, cap, grant_id, book, now, commit, spawn, clock)
    finally:
        os.close(pinned[0])


def _run_pinned(request: Any, spec: typed_ops.RunSpec, content_sha: str, timeout: float, cap: int,
                grant_id: Any, book: Any, now: Callable[[], Any], commit: Callable[..., Any],
                spawn: Callable[..., Any], clock: Callable[[], float]) -> CardRun:
    digest = action_digest(spec, content_sha)
    if digest is None:
        return CardRun(Result(REFUSED, "internal"), book)
    try:
        at = now()
    except Exception:  # noqa: BLE001 - no time, no consume
        return CardRun(Result(REFUSED, "grant:bad_clock"), book)
    used = card_grant.consume(grant_id, digest, at, book=book)
    if type(used) is not card_grant.Consumed:
        reason = getattr(used, "reason", "internal")
        if reason == "action_changed":
            return CardRun(Result(CARD_REQUIRED, reason), book)  # the approved action is not this one
        return CardRun(Result(REFUSED, "grant:" + reason), book)
    try:
        committed = commit(dict(used.record)) is True  # a copy: the caller cannot alter the settle input
    except Exception:  # noqa: BLE001 - a failed write may or may not have landed: nothing runs either way
        committed = False
    if not committed:
        return CardRun(Result(REFUSED, "grant:not_committed"), book)
    try:
        result = _launch(request, list(spec.argv), spec.cwd, timeout, cap, spawn, clock)
    except Exception:  # noqa: BLE001 - the grant is consumed: the run may or may not have happened
        result = Result(UNKNOWN, "lost_child")
    if result.status == REFUSED:
        result = Result(UNKNOWN, "spawn_refused:" + str(result.reason))  # the grant is spent all the same
    settled = card_grant.settle(grant_id, result.status == DONE, book=used.book)
    if type(settled) is not card_grant.Settled:
        return CardRun(result, used.book)  # stays consumed (already durable): never retried either
    return CardRun(result, settled.book, (settled.record,))
