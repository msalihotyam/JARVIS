"""CMDRUN2S: run approved shell text once, bound to its card digest (K231-3).

Pure orchestration over jarvis.cmd_guard, jarvis.card_grant and jarvis.cmd_run: this
module starts no process itself and reaches one only through cmd_run.run. It is not
a new authority: every command needs its own card every time, the grant is consumed
before the spawn and never retried (K208/K221/K95), the K160-2 forbidden list and
anything unparseable never get a card, and nothing is ever promoted to silent.

The child sees only an allow-listed environment (SystemRoot, windir, ComSpec, PATHEXT,
TEMP, TMP, USERPROFILE) plus a PATH built from the folder the OS reports, never the
parent PATH; that env is digested with the text, shell and real folder.

This slice wires NOTHING. A later wiring slice must pass the output to the brain only
through dora_screen and to the phone only through the phone redaction filter (K231-3).
Public functions never raise; every failure is a typed refusal.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any, Callable

from jarvis import card_grant, cmd_guard, cmd_run
from jarvis.risk_table import Lane

__all__ = ["CARD_REQUIRED", "DONE", "REFUSED", "UNKNOWN", "ShellRun", "card", "run_card"]

DONE, UNKNOWN, REFUSED, CARD_REQUIRED = "done", "unknown_outcome", "refused", "card_required"
TIMEOUT_S = 120
MAX_ROOTS = 64
MAX_ROOT_CHARS = 1024

_ENV_NAMES = ("SystemRoot", "windir", "ComSpec", "PATHEXT", "TEMP", "TMP", "USERPROFILE")


@dataclass(frozen=True, slots=True)
class ShellRun:
    status: str  # DONE | UNKNOWN | REFUSED | CARD_REQUIRED
    reason: str | None
    result: cmd_run.Result | None
    book: Any
    records: tuple = ()


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _inside(child: str, root: str) -> bool:
    try:
        return os.path.commonpath([child, root]) == root
    except ValueError:  # other drive, or mixed absolute/relative
        return False


def _roots(forbidden_roots: Any) -> list[str] | None:
    """Each root lexically and as its realpath, from a bounded list/tuple of absolute local folder strs, else None.

    The cwd is compared as its realpath, so a junction/symlink/8.3/subst alias root needs its real form too.
    """
    if type(forbidden_roots) not in (list, tuple) or len(forbidden_roots) > MAX_ROOTS:
        return None
    out = []
    for root in tuple(forbidden_roots):
        if type(root) is not str or not 0 < len(root) <= MAX_ROOT_CHARS or "\x00" in root:
            return None
        pure = PureWindowsPath(root)
        if pure.drive.startswith("\\") or not pure.is_absolute():
            return None
        try:
            real = os.path.realpath(root)  # non-strict: a missing root keeps its resolved prefix
        except (OSError, ValueError):
            return None
        out += [_norm(root), _norm(real)]
    return out


def _child_env() -> dict[str, str] | None:
    """The allow-listed env with the system-folder PATH, or None when the OS folder is unusable."""
    size, folder = cmd_run._os_system_dir()
    root = PureWindowsPath(folder)
    if not 0 < size < cmd_run._MAX_PATH or not root.is_absolute() or root.drive.startswith("\\"):
        return None
    env = {name: os.environ[name] for name in _ENV_NAMES if name in os.environ}
    env["PATH"] = f"{folder};{folder}\\Wbem;{folder}\\WindowsPowerShell\\v1.0"
    return env


def _digest(text: str, shell_kind: str, cwd: str, env: dict[str, str]) -> str:
    env_hash = hashlib.sha256(_canon([[k, v] for k, v in sorted(env.items())])).hexdigest()
    body = {"v": 1, "kind": "shell", "shell": shell_kind, "text": text.encode("utf-8").hex(),
            "cwd": cwd, "env": env_hash}
    return hashlib.sha256(_canon(body)).hexdigest()


def _prepare(text: Any, shell_kind: Any, workdir: Any, forbidden_roots: Any) -> tuple[dict, dict] | str:
    """(card payload, child env) or a refusal reason; the env is computed once here."""
    refusal = cmd_run._input_refusal(text, shell_kind, workdir)
    if refusal is not None:
        return refusal
    if shell_kind == "cmd" and ("\r" in text or "\n" in text):
        return "bad_command"
    roots = _roots(forbidden_roots)
    if roots is None:
        return "bad_roots"
    if cmd_run._RUNAS.search(text.translate(cmd_run._ESCAPES)):
        return "needs_admin"  # no UAC path
    real = os.path.realpath(workdir, strict=True)
    if _norm(real) != _norm(workdir):
        return "cwd_link"
    if any(_inside(_norm(real), root) for root in roots):
        return "cwd_forbidden"
    verdict = cmd_guard.classify(text, shell_kind, real)
    if verdict.action_class == cmd_guard.UNPARSEABLE:
        return "unparseable"
    if verdict.lane is Lane.FORBIDDEN:
        return "forbidden"
    env = _child_env()
    if env is None:
        return "no_system_dir"
    payload = {"text": text, "shell": shell_kind, "folder": real, "reason": ", ".join(verdict.reasons),
               "env": sorted(env), "digest": _digest(text, shell_kind, real, env)}
    return payload, env


def _checked(text: Any, shell_kind: Any, workdir: Any, forbidden_roots: Any) -> tuple[dict, dict] | str:
    try:
        return _prepare(text, shell_kind, workdir, forbidden_roots)
    except Exception:  # noqa: BLE001 - never raises: any fault is a typed refusal
        return "failed"


def card(text: Any, shell_kind: Any, workdir: Any, forbidden_roots: Any) -> dict | cmd_run.Result:
    """The card payload {text, shell, folder, reason, env (names), digest}, or a refused cmd_run.Result."""
    prepared = _checked(text, shell_kind, workdir, forbidden_roots)
    if type(prepared) is str:
        return cmd_run._refused(prepared)
    return prepared[0]


def run_card(text: Any, shell_kind: Any, workdir: Any, forbidden_roots: Any, grant_id: Any, book: Any,
             now: Callable[[], float], *, commit: Callable[[dict], Any], timeout_s: Any = TIMEOUT_S,
             out_cap: Any = cmd_run.MAX_OUT_CAP, spawn: Callable[..., Any] = cmd_run._spawn_owned,
             clock: Callable[[], float] = time.monotonic) -> ShellRun:
    """Run the carded text once under ``grant_id``; never raises.

    Order: every card() check and the digest again, consume the grant (a changed action is
    card_required), ``commit(record)`` must return True, then cmd_run.run once with the
    allow-listed env. After the consume every outcome but done is unknown_outcome and the
    grant settles; nothing is retried (K95). A command that ended with an exit code is done,
    also when Windows denied it something (``result.refused_reason`` keeps needs_admin).
    ``spawn``/``clock`` are injected by tests only.
    """
    if not callable(commit):
        return ShellRun(REFUSED, "grant:no_commit", None, book)
    if not callable(now) or not callable(spawn) or not callable(clock):
        return ShellRun(REFUSED, "grant:bad_clock", None, book)
    if cmd_run._limits(timeout_s, cmd_run.MAX_TIMEOUT_S, out_cap) is None:
        return ShellRun(REFUSED, "bad_limit", None, book)
    prepared = _checked(text, shell_kind, workdir, forbidden_roots)
    if type(prepared) is str:
        return ShellRun(REFUSED, prepared, None, book)
    payload, env = prepared
    try:
        at = now()
    except Exception:  # noqa: BLE001
        return ShellRun(REFUSED, "grant:bad_clock", None, book)
    used = card_grant.consume(grant_id, payload["digest"], at, book=book)
    if type(used) is not card_grant.Consumed:
        if used.reason == "action_changed":
            return ShellRun(CARD_REQUIRED, "action_changed", None, book)
        return ShellRun(REFUSED, "grant:" + used.reason, None, book)
    try:
        committed = commit(dict(used.record)) is True
    except Exception:  # noqa: BLE001 - a failed commit is a refusal: nothing runs
        committed = False
    if not committed:
        return ShellRun(REFUSED, "grant:not_committed", None, book)
    started = []

    def spawn_noted(*args: Any, **kwargs: Any) -> Any:
        child = spawn(*args, **kwargs)
        started.append(True)
        return child

    try:
        result = cmd_run.run(payload["text"], payload["shell"], payload["folder"], timeout_s,
                             cmd_run.MAX_TIMEOUT_S, out_cap, spawn=spawn_noted, clock=clock, env=env)
    except Exception:  # noqa: BLE001 - run never raises; belt and braces
        result = None
    if result is None:
        status, reason = UNKNOWN, "lost_child"
    elif result.refused_reason is not None and result.exit_code is None:  # with a code it ran: say so
        # a fault after the spawn (kill_tree raised) comes back as a refusal too, but a child was started
        status, reason = UNKNOWN, "lost_child" if started else "spawn_refused:" + result.refused_reason
    elif result.timed_out or result.exit_code is None:
        status, reason = UNKNOWN, "timed_out"
    else:
        status, reason = DONE, None
    settled = card_grant.settle(grant_id, status == DONE, book=used.book)
    if type(settled) is not card_grant.Settled:
        return ShellRun(status, reason, result, used.book, (used.record,))
    return ShellRun(status, reason, result, settled.book, (used.record, settled.record))
