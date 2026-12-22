"""SVCLAUNCH1: one launcher - python -m jarvis.face.launch [--root R].

If the loopback service already answers, only the window starts. Otherwise the service starts as its
own process (python -m jarvis.face.service_host --root R), the launcher waits until its loopback port
answers (READY_TIMEOUT, polled every POLL seconds), then starts the window (python -m jarvis.face.shell).
A started service that exits early may have lost the service's own lock to another launch whose
service is still booting, and the exit code cannot tell that from a real failure: the launcher keeps
polling until the deadline and opens the window if loopback answers. Only then does a start failure
or timeout print one line "servis başlamadı: <reason>" ("exited" when the started service is gone)
and return 2; the window is never started against a dead service and no service is ever stopped.

The launcher holds no lock, owns no state and writes no file. Started from a console, the service and
the window share it: Ctrl+C there or closing it stops them too, so leave that console open. Started
without one (pythonw, jarvis_ctl), they run with no console window (NOWINDOW1). A second
launch while the service is up starts only a second window; the shell's own window lock decides
whether it opens. Double-clicking this file works too (a script run puts the repo root first on
sys.path; both processes start in the repo root). No autostart, no scheduled task, no registry or
Startup entry: deleting this file leaves the manual two-command start unchanged.

SVCWATCH1: the service is started through its watcher (python -m jarvis.face.watch --root R), which
runs service_host as its own child and restarts it after a crash (see jarvis/face/watch.py).
SUPERVISE = False starts service_host directly instead; a manual service_host start is unchanged.
"""
from __future__ import annotations

import socket
import subprocess  # nosec B404 - starts this repo's own two modules with a fixed argv, never a shell
import sys
import time
from dataclasses import dataclass
from pathlib import Path

if not __package__:  # run as a file (double-click): jarvis is importable only from the repo root
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import jarvis.face.service_config as service_config  # noqa: E402
import jarvis.run_registry as run_registry  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]  # the shell has no --root; it always uses this root
LOOPBACK = "127.0.0.1"
READY_TIMEOUT = 20.0
POLL = 0.25
PROBE_TIMEOUT = 0.5
FAIL = "servis başlamadı: {}"
REASONS = ("argv", "root", "config", "spawn", "exited", "timeout", "window")
SUPERVISE = True  # SVCWATCH1 rollback: False starts service_host directly, as in SVCLAUNCH1
UNRECORDED = "kayıtsız servis portu tutuyor"  # SVCCTL4: the port answers, no recorded service_host holds it
LOCK_CAP = 4096  # bytes of the service lock file read at most; its text {"pid": N, ...} is far shorter
# trusted_exec.NO_CONSOLE_WINDOW's value, spelled here because this module's import set is pinned (tested)
NO_CONSOLE_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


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


def run(argv, *, has_console=run_registry.has_console_window):
    """The default runner: a separate process, fixed argv list, no shell, cwd = ROOT (a double-click
    starts in jarvis/face, where -m would not find jarvis). NOWINDOW1: on Windows a launcher with no
    console window (pythonw, jarvis_ctl) starts the child without one, so no console pops up; a launcher
    with a console shares it as before."""
    hidden = sys.platform == "win32" and not has_console()
    return subprocess.Popen(argv, shell=False, cwd=str(ROOT),  # nosec B603 - fixed argv of our own modules
                            creationflags=NO_CONSOLE_WINDOW if hidden else 0)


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


def start(root, runner, clock, check, sleep, lock=None):
    """LOCALOFF1: the service half of launch: probe first, start the fixed argv if down, wait for ready.

    Returns the loopback port once the service answers, else Refused(reason). Never raises and
    never kills a service, neither one it found running nor one it started. SVCCTL4: lock is the service
    lock file; this module does not know its name, and without it an unrecorded holder is not named."""
    try:
        try:
            config = service_config.load(str(root / "talk" / "state" / "service.json"))
        except Exception:
            config = None
        port = getattr(config, "port", None)
        if type(config) is not service_config.ServiceConfig or type(port) is not int:
            return Refused("config")
        if _up(check, port):  # probe first: a running service is used, never started twice
            line = _holder(root, lock)
            if line is not None:  # SVCCTL4: named only; never ended, never a second start
                _print(line)
            return port
        service = "jarvis.face.watch" if SUPERVISE else "jarvis.face.service_host"
        proc = _start(runner, [sys.executable, "-m", service, "--root", str(root)])
        if type(proc) is Refused:
            return proc
        deadline = clock() + READY_TIMEOUT
        while not _up(check, port):  # an early exit may be a lost lock race: wait for the winner too
            if clock() >= deadline:  # the started service keeps running if alive: never killed here
                return Refused("exited" if _exited(proc) else "timeout")
            sleep(POLL)
        return port
    except Exception:  # a raising clock or sleep: the same "spawn" main's own guard gave launch()
        return Refused("spawn")


def launch(argv, runner, clock, check, sleep, lock=None) -> int:
    root = parse_root(argv)
    if type(root) is Refused:
        return _fail(root.reason)
    registered = run_registry.register(root, "launch")
    if type(registered) is run_registry.Refused:
        print(f"run_registry: {registered.reason}", flush=True)
    port = start(root, runner, clock, check, sleep, lock)
    if type(port) is Refused:
        return _fail(port.reason)
    window = _start(runner, [sys.executable, "-m", "jarvis.face.shell"])
    return _fail("window") if type(window) is Refused else 0


def lock_pid(lock):
    """SVCCTL4: the pid that the service lock file names, else None. Read-only and capped: strict ASCII
    text that starts with {"pid": <digits>; no other field is read (the lock text outlives a dead holder)."""
    try:  # read_bytes: this module's source may spell no open or write call (tested)
        lock = Path(lock)
        raw = lock.read_bytes() if lock.stat().st_size <= LOCK_CAP else b""
        text = raw.decode("ascii") if len(raw) <= LOCK_CAP else ""  # re-checked: it may grow after stat
    except Exception:
        return None
    head, _, rest = text.partition('{"pid": ')
    digits = rest.split(",", 1)[0].split("}", 1)[0]
    if head or not digits.isdigit() or len(digits) > 10:
        return None
    return int(digits) or None


def unrecorded_line(lock) -> str:
    """SVCCTL4: the one line naming a port holder no live service_host record covers."""
    return _line(lock_pid(lock))


def _line(pid) -> str:
    return UNRECORDED if pid is None else f"{UNRECORDED} (pid {pid})"


def _holder(root, lock):
    """SVCCTL4: the unrecorded line when the lock names a pid that no service_host record has, else None.
    shortcut: launch has no Win32 liveness probe, so it speaks only on this positive evidence (silent
    without a lock pid or with an unreadable registry); jarvis_ctl probes liveness."""
    pid = lock_pid(lock)  # read once: the pid printed is the pid compared
    recs = run_registry.read_all(root)
    if pid is None or type(recs) is not run_registry.Records:
        return None
    if any(r.kind == "service_host" and r.pid == pid for r in recs.records):
        return None
    return _line(pid)


def _print(line) -> None:
    try:
        print(line, flush=True)
    except Exception:  # a console that cannot encode "ş" / "ı" still gets the line
        try:
            print(line.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:  # nosec B110 - no usable stdout: the exit code still says it
            pass


def _fail(reason) -> int:
    _print(FAIL.format(reason if reason in REASONS else "spawn"))
    return 2


def main(argv=None, runner=None, clock=None, check=None, sleep=None, lock=None) -> int:
    """0 window started, 2 refused or the service did not start; never raises."""
    try:
        return launch(sys.argv[1:] if argv is None else argv, runner or run, clock or time.monotonic,
                      check or probe, sleep or time.sleep, lock)
    except Exception:
        return _fail("spawn")


if __name__ == "__main__":
    raise SystemExit(main())
