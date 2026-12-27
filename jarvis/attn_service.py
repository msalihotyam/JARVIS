# pyright: strict
"""E3LOOP1: the loop around attn_run.tick. Not wired; E3SERVICE1 starts and stops it in the service.

AttnService gets everything as arguments. One thread runs one pass at the start, one after each changed(), and one at
the time the last pass asked for. Between passes it waits on one condition, so close() ends it at once; a pass that is
running is waited for.

- Mode "shadow" is the only one there is (attn_run.MODES): no output is called, the ledger says what would have been
  done. Any other mode counts as shadow.
- A fact source that raises or answers the wrong type is named once per pass in ``problems``; the other facts go on.
- A pass that fails is tried again RETRY_S later, not earlier, also when something changed or the clock is broken.
  After every other pass GAP_S goes by before the next one, so the loop cannot spin.
- What was seen is in the ledger only. unseen() and seen() read and write it from any thread.

Problems and refusals are fixed codes. No text of an alert, no path and no exception leaves this module.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from jarvis import attn_ledger, attn_plan, attn_run

RETRY_S = attn_plan.RECHECK_S  # after a pass that failed
GAP_S = 1  # after every other pass: a source that calls changed() or a clock that jumps cannot spin the loop
SLICE_S = 300  # look at the clock at least this often: a PC that slept does not count the wait


@dataclass(frozen=True)
class Sources:
    """The callables that give the facts, asked once per pass in the thread of the loop."""

    jobs: Callable[[], object]  # list or tuple of jobs
    runs: Callable[[], object]  # list or tuple of WorkRun
    waiting: Callable[[], object]  # list or tuple of run ids
    quota: Callable[[], object]  # (usage in percent, reset time, is it stale)


@dataclass(frozen=True)
class Unseen:
    """An alert that was not seen yet. It has no text: attn_tiers has the words for its kind."""

    alert_id: str
    tier: str
    raised_at: int
    age_s: int


class AttnService:
    """No public method raises on bad input. ``sources`` and the rest are checked by each pass, not here."""

    def __init__(self, ledger_path: object, clock: object, sources: object, focus_calls: object, outputs: object,
                 dora: object, mode: object = "shadow", waiting: threading.Condition | None = None) -> None:
        self._path, self._clock, self._sources = ledger_path, clock, sources
        self._focus, self._outputs, self._dora, self._mode = focus_calls, outputs, dora, mode
        self._cond = waiting if isinstance(waiting, threading.Condition) else threading.Condition()
        self._thread: threading.Thread | None = None
        self._changed = self._closed = self._holding = False
        self._problems: tuple[str, ...] = ()
        self._last: attn_run.Result | None = None

    @property
    def problems(self) -> tuple[str, ...]:
        """What the last pass could not do, each named once."""
        with self._cond:
            return self._problems

    @property
    def last(self) -> attn_run.Result | None:
        """The last pass that did not fail."""
        with self._cond:
            return self._last

    def start(self) -> bool:
        """True = the loop runs from now on. False = it was started or closed before, or no thread could begin."""
        with self._cond:
            if self._thread is not None or self._closed:
                return False
            thread = threading.Thread(target=self._loop, name="attention", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                return False
            self._thread = thread
            return True

    def changed(self) -> None:
        """A fact changed: the next pass begins now, or when the hold after the last one ends."""
        with self._cond:
            self._changed = True
            if not self._holding:
                self._cond.notify_all()

    def close(self) -> None:
        """End the loop; a pass that is running is waited for."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def unseen(self, now: object) -> tuple[Unseen, ...] | attn_ledger.Refused:
        """The alerts nobody has seen, the urgent ones first and then the oldest."""
        if not _time_ok(now):
            return attn_ledger.Refused("bad_time")
        alerts = cast(Any, attn_ledger).load(self._path)
        if isinstance(alerts, attn_ledger.Refused):
            return alerts
        return tuple(Unseen(alert.key, alert.tier, int(alert.raised_at), max(0, cast(int, now) - int(alert.raised_at)))
                     for alert in sorted(alerts.values(), key=lambda a: (a.tier, a.raised_at))  # by the exact time
                     if alert.state == "open")

    def seen(self, alert_id: object) -> bool | attn_ledger.Refused:
        """True = recorded now. Refused("already_seen") the second time: the first time stands."""
        got = cast(Any, attn_ledger).mark_seen(self._path, alert_id, self._now())  # None = refused
        if got is True:
            self.changed()
        return got

    def _now(self) -> int | None:
        """The time of the injected clock in whole seconds, None = it is broken."""
        try:
            now = cast(Any, self._clock)()
        except Exception:
            return None
        return now if _time_ok(now) else None

    def _loop(self) -> None:
        while True:
            with self._cond:
                if self._closed:
                    return
                self._changed = False
            now = self._now()
            try:
                result, problems = self._pass(now)
            except Exception:  # the loop never ends by an error
                result, problems = None, ["tick:internal"]
            with self._cond:
                self._problems = tuple(dict.fromkeys(problems))
                if result is None or now is None:
                    self._hold(RETRY_S)
                    continue
                self._last = result
                self._hold(GAP_S)
            self._wait(now, result.wake_at)

    def _hold(self, seconds: int) -> None:
        """Wait this long whatever changes, also when our clock is broken. Only close() notifies during a hold."""
        self._holding = True
        if not self._closed:
            self._cond.wait(seconds)
        self._holding = False

    def _wait(self, began: int, due: int | None) -> None:
        """Until something changed, the wake time came, or the clock was set back or broke.

        The clock is asked outside the condition: it may take a lock of its own or call changed() or close().
        A closed loop asks it no more: close() may be called under that lock.
        """
        while not self._closed and not self._changed:
            now = self._now()
            with self._cond:
                if self._closed or self._changed or now is None or now < began or due is not None and now >= due:
                    return
                self._cond.wait(SLICE_S if due is None else min(due - now, SLICE_S))

    def _pass(self, now: int | None) -> tuple[attn_run.Result | None, list[str]]:
        """One pass and its problems; no result = it failed."""
        if now is None:
            return None, ["clock:bad_time"]
        facts, problems, quota_lost = self._facts()
        # asked again under the lock: he may see an alert while the facts are read. A closed loop asks no more (_wait)
        got = attn_run.tick(self._path, lambda: now if self._closed else self._now(), facts, self._focus,
                            self._outputs, self._dora, self._mode)
        if isinstance(got, attn_run.Refusal):
            return None, [*problems, f"tick:{got.detail or got.reason}"]
        # the pass itself calls a quota that is not there stale; its source was named already
        return got, problems + [word for word in got.problems if not (quota_lost and word == "quota:stale")]

    def _facts(self) -> tuple[attn_run.Facts, list[str], bool]:
        problems: list[str] = []

        def ask(part: str) -> object:
            try:
                return getattr(self._sources, part)()
            except Exception:
                problems.append(f"{part}:source_failed")
                return None

        def rows(part: str) -> Any:
            got = ask(part)
            if type(got) in (list, tuple):
                return list(cast(Any, got))  # a copy: the source may go on with its own list
            if f"{part}:source_failed" not in problems:
                problems.append(f"{part}:bad_answer")
            return []

        jobs, runs, waiting = rows("jobs"), rows("runs"), rows("waiting")
        quota = ask("quota")
        if type(quota) is tuple and len(cast(Any, quota)) == 3:
            usage, reset_at, stale = cast(tuple[object, object, object], quota)
            return attn_run.Facts(jobs, runs, waiting, usage, reset_at, stale), problems, False
        if "quota:source_failed" not in problems:
            problems.append("quota:bad_answer")
        return attn_run.Facts(jobs, runs, waiting, None, None, True), problems, True


def _time_ok(now: object) -> bool:
    return type(now) is int and 0 < now <= attn_plan.MAX_TIME
