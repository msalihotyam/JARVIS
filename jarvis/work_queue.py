"""AC2QUEUE1: first-in first-out start queue for work runs, at most MAX_RUNNING at once.

Everything it touches is injected: start(run_id), live_count(), gate() (an e6_gate answer)
and memory() (a memory_hold Decision; its caller owns `held` and the release timer).
Waiting items live in memory only: a restart starts nothing by itself. Only pump() starts
work, and the queue never calls it by itself: its owner does (face/service_host.WorkStarts).
"""
from __future__ import annotations

import re
import threading
from typing import NamedTuple

from jarvis.work_supervisor import _LINE_STATES, Decision, E6State, Refused

MAX_RUNNING = 3
MAX_WAITING = 20
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")  # == job_sources._RUN_ID (pinned by test)


class Waiting(NamedTuple):
    run_id: str
    reason: str | None  # why the last pump() started nothing more; None = not held so far


def _ask(check):
    """An injected check's answer; one that raises is None, which every caller reads as unknown."""
    try:
        return check()
    except Exception:  # noqa: BLE001
        return None


def _text(value, fallback):
    """value when it is a non-empty str. A reason of None would otherwise read as "go"."""
    return value if type(value) is str and value else fallback


def _known(gate):
    """A known state and two percentages (NaN is none). The reserve limit stays e6_gate's own check."""
    return (type(gate.state) is str and gate.state in _LINE_STATES.values()
            and all(type(pct) is float and 0 <= pct <= 100 for pct in (gate.usage_pct, gate.line_pct)))


class WorkQueue:
    """Public methods raise no Exception (an exit signal passes); a refusal is work_supervisor.Refused.

    One lock is held across start(), so the cap and cancel() hold under concurrent calls.
    start(), live_count(), gate() and memory() must not call back into the queue, and live_count() must count a run as soon
    as start() has returned its job id."""

    def __init__(self, start, live_count, gate, memory):
        self._start, self._live_count, self._gate, self._memory = start, live_count, gate, memory
        self._lock, self._waiting, self._reason = threading.Lock(), [], None
        # shortcut: a started id stays refused until the service restarts, because live_count()
        # names no runs; free it when the wiring can say which run ended.
        self._started = set()

    def submit(self, run_id):
        """Queue run_id: None when accepted (it is not running yet), else Refused."""
        if type(run_id) is not str or not _RUN_ID.fullmatch(run_id):
            return Refused("bad run id")
        with self._lock:
            if run_id in self._waiting:
                return Refused("waiting")
            if run_id in self._started:
                return Refused("started")
            if len(self._waiting) >= MAX_WAITING:
                return Refused("queue_full")
            self._waiting.append(run_id)
        return None

    def cancel(self, run_id):
        """Drop a waiting item so it never starts: None, or Refused when it is not waiting."""
        with self._lock:
            if type(run_id) is not str or run_id not in self._waiting:
                return Refused("not_waiting")
            self._waiting.remove(run_id)
            if not self._waiting:
                self._reason = None  # the next item was never checked against it
        return None

    def waiting(self):
        """The waiting items, oldest first. The oldest holds back the rest, so they share its reason."""
        with self._lock:
            return tuple(Waiting(run_id, self._reason) for run_id in self._waiting)

    def pump(self):
        """Start the oldest items while every check allows it: ((run_id, job id or Refused), ...).

        A held item keeps its place. A failed start leaves the queue, is reported here and
        may be submitted again."""
        done = []
        with self._lock:
            while self._waiting:
                self._reason = self._hold()
                if self._reason is not None:
                    break
                run_id = self._waiting.pop(0)
                got = self._launch(run_id)
                if type(got) is str:
                    self._started.add(run_id)
                done.append((run_id, got))
        return tuple(done)

    def _hold(self):
        """Why nothing may start now, or None. An unknown answer holds."""
        live = _ask(self._live_count)
        if type(live) is not int or live < 0:
            return "live_unknown"
        if live >= MAX_RUNNING:
            return "slots_full"
        gate = _ask(self._gate)
        if type(gate) is not E6State:
            return _text(gate.reason if type(gate) is Refused else None, "usage_unknown")
        if not _known(gate):
            return "usage_unknown"
        memory = _ask(self._memory)
        if type(memory) is not Decision or type(memory.action) is not str:
            return "mem.unknown"
        if memory.action != "dispatch":
            return _text(memory.rule_id, "mem.unknown")
        return None

    def _launch(self, run_id):
        """The job id, or Refused. The runner refuses with job_stop's own Refused type."""
        try:
            got = self._start(run_id)
            if type(got) is str and got:
                return got
            reason = getattr(got, "reason", None)
        except Exception:  # noqa: BLE001
            return Refused("start_error")
        return Refused(_text(reason, "start_failed"))
