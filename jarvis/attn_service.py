# pyright: strict
"""E3LOOP1: the loop around attn_run.tick. Not wired; E3SERVICE1 starts and stops it in the service.

AttnService gets everything as arguments. One thread runs one pass at the start, one after each changed(), and one at
the time the last pass asked for. Between passes it waits on one condition, so close() ends it at once; a pass that is
running is waited for.

- Mode "shadow": no output is called, the ledger says what would have been done. Mode "live" (attention_live in the
  service settings) calls them. Any other mode counts as shadow.
- A fact source that raises or answers the wrong type is named once per pass in ``problems``; the other facts go on.
- A pass that fails is tried again RETRY_S later, not earlier, also when something changed or the clock is broken.
  After every other pass GAP_S goes by before the next one, so the loop cannot spin.
- What was seen is in the ledger only. unseen() and seen() read and write it from any thread.

- PUSHRING2: with a Ringer and in live passes, every open alert of tier A in the ledger waits for its ring from the
  moment it is raised, whether or not the pass gave it a step and whether or not Telegram is wired. It stops waiting
  by one of four ends only: push_ring accepted its ring, it was seen, its cause is over, or it is RING_LIMIT_S old.
  Every pass tries the oldest one that waits, one per pass and none while a ring runs (until stopped, or EXPIRE_S
  old); any refusal or failure (the gap, keys, the net, a stop still open) leaves it waiting, and push_ring's own gap
  and day limit hold the next try. A try that failed uses a ring of the day, so after one no alert is tried for a
  pause of push_ring.RING_GAP_S, doubled by every further failure of the last push_ring.DAY_S and set back by an
  accepted ring: a day of failures alone makes at most 9 tries, and a failure older than a day delays nothing.
  While one waits, or a stop is owed, the loop passes at least every RETRY_S. Only push_ring.TEXT goes out. The
  alert is read again right before its ring: he may see it while a stop of the same pass is on the net.
  A ring whose alert is no longer open (seen, answered, over) is stopped by its receipt; a stop that is
  refused for now only (keys that cannot be read, 429) is tried again by the next pass. An answer on the phone is not
  known here: such a ring counts as running until EXPIRE_S. A clock set back is no end of a ring: its receipt is kept
  and it counts EXPIRE_S from the new time. When a ring ends by that count, the phone is free for the next one, but its
  receipt is kept until EXPIRE_S of real time went by, and it is stopped like any other: the clock may have jumped.
  A ring or a stop takes at most RING_CALL_S, from before its worker starts to the last byte, then it failed; a worker
  that starts later sends nothing. An answer that breaks off or ends early failed too. Nothing of this can change the
  pass: a ring that is refused or fails is a problem "pushover:..." of that pass and nothing more. What rang and what
  waits is in memory only: after a restart an open, unseen alert younger than RING_LIMIT_S may ring once more (one
  ring too many, never too few).

Problems and refusals are fixed codes. No text of an alert, no path and no exception leaves this module.
"""

from __future__ import annotations

import contextlib
import threading
import time
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from jarvis import attn_ledger, attn_plan, attn_run, push_ring

RETRY_S = attn_plan.RECHECK_S  # after a pass that failed
GAP_S = 1  # after every other pass: a source that calls changed() or a clock that jumps cannot spin the loop
SLICE_S = 300  # look at the clock at least this often: a PC that slept does not count the wait
RING_LIMIT_S = push_ring.DAY_S  # an urgent alert this old no longer rings the phone
RING_CALL_S = 2 * push_ring.TIMEOUT_S  # one whole push call; push_ring's own limit is for each step of the socket
FAILED_KEPT = 12  # the times of failed tries kept at most: the newest ones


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
    held: bool = False  # attn_run.held_back: it is in the summary and not on the phone


class RingBook:
    """PUSHRING2: what rang, in memory. One lock: of two callers only one gets an alert or the next ring."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: tuple[int, ...] = ()  # push_ring.State: the times of the rings
        self._rung: set[str] = set()

    @property
    def state(self) -> tuple[int, ...]:
        with self._lock:
            return self._state

    def claim(self, old: tuple[int, ...], new: tuple[int, ...]) -> bool:
        """push_ring.Claim: the next ring is taken only when nobody took one since ``old`` was read."""
        with self._lock:
            if self._state != old:
                return False
            self._state = new
            return True

    def reserve(self, alert_id: str) -> bool:
        """True = this caller has the one ring of the alert."""
        with self._lock:
            if alert_id in self._rung:
                return False
            self._rung.add(alert_id)
            return True

    def release(self, alert_id: str) -> None:
        with self._lock:
            self._rung.discard(alert_id)


@dataclass(frozen=True)
class Ringer:
    """PUSHRING2: what a ring needs. ``keys`` is asked at each ring and each stop; no alert is handed to any part."""

    keys: Callable[[], object]  # push_ring.Keys, or anything else = no ring
    transport: object  # push_ring.Transport
    book: RingBook


def ringer(reader: object = None, transport: object = None) -> Ringer:
    """The Ringer of a service: the keys are read at each ring and each stop only, by ``reader`` (see push_ring)."""
    return Ringer(lambda: push_ring.read_keys(cast(Any, reader)),
                  push_ring.https_transport if transport is None else transport, RingBook())


@dataclass(frozen=True)
class _Answer:
    """An answer that was read to its end, or to one byte over the cap of push_ring."""

    status: object
    raw: bytes

    def read(self, _size: int) -> bytes:
        return self.raw

    def close(self) -> None:
        """The worker closed the real one."""


def _body(response: object) -> bytes:
    """The body, to one byte over the cap of push_ring. What goes wrong here is the net, never the word of the service."""
    try:
        raw = cast(Any, response).read(push_ring.MAX_ANSWER_BYTES + 1)
    except urllib.error.HTTPError:  # push_ring would take it for the answer and give the stop up
        raise ConnectionError("body") from None
    left = getattr(response, "length", None)  # http.client: what Content-Length said and did not come
    if type(left) is int and left > 0 and len(raw) <= push_ring.MAX_ANSWER_BYTES:
        raise ConnectionError("short body")
    return raw


def _in_time(transport: object) -> object:
    """The transport with one limit for the whole call: a worker connects, reads and closes; after RING_CALL_S the
    caller gets a TimeoutError and what the worker still brings is dropped."""
    if not callable(transport):
        return transport  # push_ring refuses it before it takes a ring of the day

    def call(request: object, timeout: float) -> object:
        began = time.monotonic()  # a worker that starts slowly uses up the limit too
        done = threading.Event()
        box: list[_Answer | BaseException] = []

        def work() -> None:
            try:
                if time.monotonic() - began >= RING_CALL_S:
                    raise TimeoutError  # the caller gave up: a ring sent now has a receipt that nobody keeps
                try:
                    response = cast(Any, transport)(request, timeout)
                except urllib.error.HTTPError as err:  # an answer too: push_ring reads its status
                    response = cast(Any, err)
                try:
                    status = getattr(response, "status", None)
                    raw = _body(response) if status == 200 else b""
                    box.append(_Answer(status, raw))
                finally:
                    with contextlib.suppress(Exception):
                        response.close()
            except BaseException as err:  # raised again in the thread of the caller
                box.append(err)
            finally:
                done.set()

        threading.Thread(target=work, name="attn-push", daemon=True).start()
        if not done.wait(max(0.0, RING_CALL_S - (time.monotonic() - began))):
            raise TimeoutError
        if isinstance(box[0], BaseException):
            raise box[0]
        return box[0]

    return call


class AttnService:
    """No public method raises on bad input. ``sources`` and the rest are checked by each pass, not here."""

    def __init__(self, ledger_path: object, clock: object, sources: object, focus_calls: object, outputs: object,
                 dora: object, mode: object = "shadow", waiting: threading.Condition | None = None,
                 ringer: object = None) -> None:
        self._path, self._clock, self._sources = ledger_path, clock, sources
        self._focus, self._outputs, self._dora, self._mode = focus_calls, outputs, dora, mode
        self._cond = waiting if isinstance(waiting, threading.Condition) else threading.Condition()
        self._thread: threading.Thread | None = None
        self._changed = self._closed = self._holding = False
        self._problems: tuple[str, ...] = ()
        self._last: attn_run.Result | None = None
        self._ringer = ringer if isinstance(ringer, Ringer) else None
        self._ringing: tuple[str, str, int] | None = None  # (alert id, receipt, begun at) of the ring that runs
        self._rang = 0.0  # the real begin of that ring: time.monotonic, which no change of the clock moves
        # rings that ended by the count of a clock that may be wrong: alert id -> (receipt, real begin); loop thread only
        self._late: dict[str, tuple[str, float]] = {}
        self._stop_owed = False  # a ring has to be stopped and was not yet; the loop thread only
        self._waiting: set[str] = set()  # the open tier A alerts that still wait for their ring; the loop thread only
        self._ended: set[str] = set()  # those that wait no more though still open (see _end); the loop thread only
        # when the tries of the last push_ring.DAY_S failed, oldest first, since the last accepted ring; loop thread only
        self._failed: tuple[int, ...] = ()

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
        return tuple(Unseen(alert.key, alert.tier, int(alert.raised_at), max(0, cast(int, now) - int(alert.raised_at)),
                            attn_run.held_back(alert))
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
            due = result.wake_at
            # an alert that waits for its ring, or a ring still to be stopped, asks for a pass itself
            if self._ringer is not None and (self._waiting or self._stop_owed):
                due = now + RETRY_S if due is None else min(due, now + RETRY_S)
            self._wait(now, due)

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

        def at() -> int | None:
            """Asked again under the lock of the pass: he may see an alert while the facts are read. A closed loop asks
            its clock no more (_wait); the last record of the ledger then says what is certainly past."""
            if not self._closed:
                return self._now()
            last = attn_ledger.last_at(self._path)  # type and range are the ledger's own check
            return now if isinstance(last, attn_ledger.Refused) else max(now, -int(-last // 1))
        got = attn_run.tick(self._path, at, facts, self._focus, self._outputs, self._dora, self._mode)
        if isinstance(got, attn_run.Refusal):
            return None, [*problems, f"tick:{got.detail or got.reason}", *self._push(now, None)]
        # the pass itself calls a quota that is not there stale; its source was named already
        return got, (problems + [word for word in got.problems if not (quota_lost and word == "quota:stale")]
                     + self._push(now, got))

    def _push(self, now: int, got: attn_run.Result | None) -> list[str]:
        """PUSHRING2: stop and ring after the pass. It never raises and never changes the pass."""
        if self._ringer is None:
            return []
        try:
            return self._rings(self._ringer, now, got)
        except Exception:  # the ledger or a stop that raised; a ring that raises gives its alert back by itself
            return ["pushover:internal"]

    def _stop(self, ringer: Ringer, receipt: str, problems: list[str]) -> bool:
        """Stop one ring. False = not stopped and owed: the next pass tries again."""
        self._stop_owed = True  # also when the stop raises
        answer = push_ring.stop(cast(Any, ringer.keys()), receipt, cast(Any, _in_time(ringer.transport)))
        if isinstance(answer, push_ring.Failed):
            problems.append("pushover:stop_failed")
            return False
        if isinstance(answer, push_ring.Refused):
            problems.append(f"pushover:stop_{answer.reason}")
            return not _stop_again(answer)
        return True

    def _rings(self, ringer: Ringer, now: int, got: attn_run.Result | None) -> list[str]:
        """Stop the ring that is no longer needed, then try the oldest alert that waits.

        _ended and the RingBook live in this process only, an accepted limit: after a restart an open, unseen alert
        younger than RING_LIMIT_S may ring once more, also while its first ring runs. One ring too many, never one too
        few.
        """
        alerts = cast(Any, attn_ledger).load(self._path)
        if isinstance(alerts, attn_ledger.Refused):
            return ["pushover:ledger"]
        problems: list[str] = []
        owed = False
        if self._ringing is not None:
            alert_id, receipt, began = self._ringing
            alert = alerts.get(alert_id)
            if now < began:  # the clock was set back, the ring still runs: it counts from the new time
                began = now
                self._ringing = (alert_id, receipt, began)
            if now - began >= push_ring.EXPIRE_S:
                self._ringing = None  # it ended by itself, if the clock is right
                self._late[alert_id] = (receipt, self._rang)
            elif alert is None or alert.state != "open":
                if self._stop(ringer, receipt, problems):
                    self._ringing = None
                else:
                    owed = True
        for alert_id, (receipt, real) in list(self._late.items()):
            if time.monotonic() - real >= push_ring.EXPIRE_S:
                del self._late[alert_id]  # it is over on the phone too
                continue
            alert = alerts.get(alert_id)
            if alert is None or alert.state != "open":
                if self._stop(ringer, receipt, problems):
                    del self._late[alert_id]
                else:
                    owed = True
        self._stop_owed = owed
        if got is None or got.mode != "live":
            return problems  # shadow: the ledger alone says that it would ring
        # the ledger decides who waits, not the steps of the pass: seen and over leave by their state, and one that
        # attn_run held back from the phone does not ring there either
        open_a = [alert for alert in sorted(alerts.values(), key=lambda a: (a.raised_at, a.key))
                  if alert.tier == "A" and alert.state == "open" and not attn_run.held_back(alert)]
        # a failure counts for a day; a time after now is one a clock set back left behind
        self._failed = tuple(at for at in self._failed if 0 <= now - at < push_ring.DAY_S)[-FAILED_KEPT:]
        self._ended &= set(alerts)
        self._waiting = {alert.key for alert in open_a if alert.key not in self._ended}
        tried = False
        for alert in open_a:
            if alert.key in self._ended:
                continue
            if now - alert.raised_at >= RING_LIMIT_S:
                self._end(alert.key)  # its time limit passed
                continue
            if self._ringing is not None or tried:
                continue  # the phone is taken, or another one was tried in this pass: it waits
            if self._pausing(now):
                tried = True  # the pause is one for all alerts and is named once
                problems.append("pushover:pause")
                continue
            fresh = cast(Any, attn_ledger).load(self._path)  # the stop above may have taken its time on the net
            if isinstance(fresh, attn_ledger.Refused):
                tried = True
                problems.append("pushover:ledger")
                continue
            if alert.key not in fresh or fresh[alert.key].state != "open":
                self._waiting.discard(alert.key)
                continue
            if not ringer.book.reserve(alert.key):
                self._end(alert.key)  # another caller rang for it or is doing so
                continue
            tried = True
            try:
                answer = push_ring.ring(cast(Any, ringer.keys()), cast(Any, _in_time(ringer.transport)),
                                        state=ringer.book.state, now=now, claim=ringer.book.claim)
            except Exception:  # only the keys can raise here: nothing was sent
                ringer.book.release(alert.key)
                problems.append("pushover:internal")
                continue
            if isinstance(answer, push_ring.Ringing):
                self._end(alert.key)
                self._ringing = (alert.key, answer.receipt, now)
                self._rang = time.monotonic()
                self._failed = ()
                continue
            ringer.book.release(alert.key)  # it waits on: _pausing or push_ring's own gap holds the next try
            if isinstance(answer, push_ring.Failed):
                self._failed = (*self._failed, now)[-FAILED_KEPT:]
            problems.append(f"pushover:{answer.reason}" if isinstance(answer, push_ring.Refused) else "pushover:failed")
        return problems

    def _pausing(self, now: int) -> bool:
        """The last try failed and its pause still runs: one gap, doubled by each further failure _rings kept."""
        return (bool(self._failed)
                and now - self._failed[-1] < push_ring.RING_GAP_S * 2 ** (len(self._failed) - 1))

    def _end(self, key: str) -> None:
        """This alert waits no more: its ring was accepted, its time limit passed, or another caller has its ring."""
        self._ended.add(key)
        self._waiting.discard(key)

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


def _stop_again(answer: push_ring.Refused) -> bool:
    """A stop that was refused for now only: the keys could not be read, or Pushover asks for fewer calls (429)."""
    return answer.reason == "invalid_keys" or (answer.reason == "client_error" and answer.status == 429)


def _time_ok(now: object) -> bool:
    return type(now) is int and 0 < now <= attn_plan.MAX_TIME
