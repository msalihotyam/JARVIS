"""SVCLAUNCH1: one launcher - python -m jarvis.face.launch [--root R].

If the loopback service already answers, only the window starts. Otherwise the service starts as its
own process (python -m jarvis.face.service_host --root R), the launcher waits until its loopback port
answers (READY_TIMEOUT, polled every POLL seconds), then starts the window (python -m jarvis.face.shell).
A start failure or timeout prints one line "servis başlamadı: <reason>" and returns 2; the window is
never started against a dead service and an existing service is never stopped or killed.

The launcher holds no lock, owns no state and writes no file. Quitting the window leaves the service
running (stop it in its own console). A second launch while the service is up starts only a second
window; the shell's own window lock decides whether it opens. No autostart, no scheduled task, no
registry or Startup entry: deleting this file leaves the manual two-command start unchanged.
"""
from __future__ import annotations

import socket
import subprocess  # nosec B404 - starts this repo's own two modules with a fixed argv, never a shell
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import jarvis.face.service_config as service_config

ROOT = Path(__file__).resolve().parents[2]  # the shell has no --root; it always uses this root
LOOPBACK = "127.0.0.1"
READY_TIMEOUT = 20.0
POLL = 0.25
PROBE_TIMEOUT = 0.5
FAIL = "servis başlamadı: {}"
REASONS = ("argv", "root", "config", "spawn", "exited", "timeout", "window")


@dataclass(frozen=True)
class Refused:
    reason: str


def probe(port) -> bool:
    """True when something accepts a TCP connection on the loopback port; never raises."""
    try:
        conn = socket.create_connection((LOOPBACK, port), timeout=PROBE_TIMEOUT)
    except Exception:
        return False
    try:
        conn.close()
    except Exception:  # nosec B110 - a failed close still proves the port answered
        pass
    return True


def run(argv):
    """The default runner: a separate process, fixed argv list, no shell, default console."""
    return subprocess.Popen(argv, shell=False)  # nosec B603 - fixed argv of our own modules


def parse_root(argv) -> Path | Refused:
    """--root R (default ROOT); anything else is refused. R must be the shell's own root."""
    if type(argv) not in (list, tuple) or any(type(a) is not str for a in argv):
        return Refused("argv")
    if len(argv) == 0:
        return ROOT
    if len(argv) != 2 or argv[0] != "--root" or not argv[1] or "\x00" in argv[1]:
        return Refused("argv")
    try:
        root = Path(argv[1]).resolve()
    except Exception:
        return Refused("argv")
    return root if root == ROOT.resolve() else Refused("root")


def _start(runner, argv):
    try:
        return runner(argv)
    except Exception:
        return Refused("spawn")


def _exited(proc) -> bool:
    poll = getattr(proc, "poll", None)
    if not callable(poll):
        return False
    try:
        return poll() is not None
    except Exception:
        return False


def _up(check, port) -> bool:
    try:
        return check(port) is True
    except Exception:
        return False


def launch(argv, runner, clock, check, sleep) -> int:
    root = parse_root(argv)
    if type(root) is Refused:
        return _fail(root.reason)
    try:
        config = service_config.load(str(root / "talk" / "state" / "service.json"))
    except Exception:
        config = None
    port = getattr(config, "port", None)
    if type(config) is not service_config.ServiceConfig or type(port) is not int:
        return _fail("config")
    if not _up(check, port):
        proc = _start(runner, [sys.executable, "-m", "jarvis.face.service_host", "--root", str(root)])
        if type(proc) is Refused:
            return _fail(proc.reason)
        deadline = clock() + READY_TIMEOUT
        while not _up(check, port):
            if _exited(proc):
                return _fail("exited")
            if clock() >= deadline:
                return _fail("timeout")  # the started service keeps running: never killed here
            sleep(POLL)
    window = _start(runner, [sys.executable, "-m", "jarvis.face.shell"])
    return _fail("window") if type(window) is Refused else 0


def _fail(reason) -> int:
    line = FAIL.format(reason if reason in REASONS else "spawn")
    try:
        print(line, flush=True)
    except Exception:  # a console that cannot encode "ş" / "ı" still gets the line
        try:
            print(line.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:  # nosec B110 - no usable stdout: the exit code still says 2
            pass
    return 2


def main(argv=None, runner=None, clock=None, check=None, sleep=None) -> int:
    """0 window started, 2 refused or the service did not start; never raises."""
    try:
        return launch(sys.argv[1:] if argv is None else argv, runner or run, clock or time.monotonic,
                      check or probe, sleep or time.sleep)
    except Exception:
        return _fail("spawn")


if __name__ == "__main__":
    raise SystemExit(main())
