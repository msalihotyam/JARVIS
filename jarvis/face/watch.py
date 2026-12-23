"""SVCWATCH1: the service watcher - python -m jarvis.face.watch [--root R]
(or python <repo>/jarvis/face/watch.py [--root R]: the logon Run value has no working directory).

Runs the service (python -m jarvis.face.service_host --root R) as its child with launch.run: fixed argv,
no shell, cwd = the repo root, the same console. --root is parsed and refused exactly as launch does.
When the child exits:
  0 or 3   an intentional stop: the watcher exits with that code, no restart;
  2        a start failure: no restart, the watcher exits 2;
  other    a crash: after RESTART_DELAY_S the service is started again, unless MAX_RESTARTS restarts
           already happened in the last WINDOW_S seconds (monotonic clock): then it gives up, exit 4.
Ctrl+C or closing the console (SIGINT / SIGBREAK) ends restarting: the watcher waits for the child and
exits with its code; a child still alive after GRACE_S is left running and the watcher exits 3. The
watcher never kills a process, never uses a shell and makes no network call.

The watcher is the single writer of talk/state/watch.json under R (atomic: <name>.<uuid>.tmp +
os.replace): {"version": 1, "state": "running" | "stopped" | "gave_up" | "start_failure",
"restarts": [{"at": "<UTC ISO-8601 Z>", "code": <int>}, ...] (last 10), "last_code": <int | null>}.
A failed write never stops supervising; it is counted and prints one line. Restart and give-up lines go
to the console and watch.json only: nothing to Telegram, nothing to the conversation log (K33). The
in-window system row and the board badge read watch.json in a later slice (LOCALOFF1 / SVCWATCH2).
Two watchers on one root (two launches racing while the service is down) are last-writer-wins: the one
whose service lost the lock writes "start_failure"; readers cross-check the loopback port.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path

if not __package__:  # run as a file (the logon Run value): jarvis is importable only from the repo root
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import jarvis.face.launch as launch  # noqa: E402
import jarvis.run_registry as run_registry  # noqa: E402

MAX_RESTARTS = 3
WINDOW_S = 600.0
RESTART_DELAY_S = 2.0
GRACE_S = 10.0
POLL_S = 0.25
KEEP = 10
GAVE_UP = 4
STILL_RUNNING = 3
RESTARTED = "servis yeniden başlatıldı ({}/3, kod {})"
GAVE_UP_LINE = "servis durdu: 10 dakikada 3 çökme"
WRITE_FAILED = "watch.json yazılamadı ({})"
REFUSED = "izleyici başlamadı: {}"


def _say(line) -> None:
    try:
        print(line, flush=True)
    except Exception:  # a console that cannot encode "ş" / "ı" still gets the line
        try:
            print(line.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:  # nosec B110 - no usable stdout: watch.json and the exit code still say it
            pass


def _code(proc):
    """The child's exit code, None while it runs; a broken poll counts as a crash (-1)."""
    try:
        code = proc.poll()
    except Exception:
        return -1
    if code is None:
        return None
    return code if type(code) is int else -1


class Watch:
    def __init__(self, root, runner, clock, sleep) -> None:
        self.root, self.runner, self.clock, self.sleep = root, runner, clock, sleep
        self.stop = False
        self.window = []  # monotonic times of the restarts still inside WINDOW_S
        self.restarts = []  # the last KEEP {"at", "code"} records
        self.write_failures = 0

    def write_state(self, state, last_code):
        """None once watch.json holds the state, else launch.Refused("write"); never raises.

        Not named "save": the offset single-writer test pins every such site in jarvis/.
        """
        path = self.root / "talk" / "state" / "watch.json"
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        body = {"version": 1, "state": state, "restarts": self.restarts[-KEEP:], "last_code": last_code}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as out:
                json.dump(body, out)
            os.replace(tmp, path)
            return None
        except Exception:
            try:
                os.remove(tmp)
            except Exception:  # nosec B110 - the tmp file was never created
                pass
            self.write_failures += 1
            _say(WRITE_FAILED.format(self.write_failures))
            return launch.Refused("write")

    def spawn(self):
        return launch._start(self.runner, [sys.executable, "-m", "jarvis.face.service_host", "--root",
                                           str(self.root)])

    def wait(self, proc):
        """The child's exit code; None when it is still alive GRACE_S after a stop request."""
        deadline = None
        while True:
            code = _code(proc)
            if code is not None:
                return code
            if self.stop:
                if deadline is None:
                    deadline = self.clock() + GRACE_S
                elif self.clock() >= deadline:
                    return None
            self.sleep(POLL_S)

    def pause(self) -> None:
        """RESTART_DELAY_S in POLL_S steps, cut short by a stop request."""
        for _ in range(int(RESTART_DELAY_S / POLL_S)):
            if self.stop:
                return
            self.sleep(POLL_S)

    def run(self) -> int:
        proc = self.spawn()
        if type(proc) is launch.Refused:
            self.write_state("start_failure", None)
            return 2
        self.write_state("running", None)
        while True:
            code = self.wait(proc)
            if code is None:  # a stop request and the child outlived GRACE_S: left running
                self.write_state("stopped", None)
                return STILL_RUNNING
            if code in (0, 3):
                self.write_state("stopped", code)
                return code
            if code == 2:
                self.write_state("start_failure", code)
                return 2
            now = self.clock()
            self.window = [t for t in self.window if now - t < WINDOW_S]
            if len(self.window) >= MAX_RESTARTS and not self.stop:  # a stop order wins over giving up
                self.write_state("gave_up", code)
                _say(GAVE_UP_LINE)
                return GAVE_UP
            self.pause()
            if self.stop:  # Ctrl+C may reach the child first: its exit looks like a crash
                self.write_state("stopped", code)
                return code
            self.window.append(now)
            self.restarts = (self.restarts + [{"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                               "code": code}])[-KEEP:]
            proc = self.spawn()
            if type(proc) is launch.Refused:
                self.write_state("start_failure", code)
                return 2
            _say(RESTARTED.format(len(self.window), code))
            self.write_state("running", code)


def main(argv=None, runner=None, clock=None, sleep=None) -> int:
    """0 / 3 the service stopped, 2 refused or a start failure, 4 gave up; never raises."""
    root = launch.parse_root(sys.argv[1:] if argv is None else argv)
    if type(root) is launch.Refused:
        _say(REFUSED.format(root.reason))
        return 2
    registered = run_registry.register(root, "watch")
    if type(registered) is run_registry.Refused:
        _say(f"run_registry: {registered.reason}")
    watch = Watch(root, runner or launch.run, clock or time.monotonic, sleep or time.sleep)
    old = {}
    for name in ("SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            old[sig] = signal.signal(sig, lambda *_: setattr(watch, "stop", True))
        except (ValueError, OSError):  # not the main thread: no console signals to take
            pass
    try:
        return watch.run()
    except Exception:
        return 2
    finally:
        for sig, handler in old.items():
            try:
                signal.signal(sig, handler)
            except Exception:  # nosec B110 - restoring is best effort
                pass


if __name__ == "__main__":
    raise SystemExit(main())
