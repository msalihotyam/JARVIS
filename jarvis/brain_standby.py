"""Warm standby brain (BRAINSTANDBY1): a primary port and a standby port behind the one ask/screen surface.

Every turn goes to the primary first. A primary Failure whose code is in SWITCH_ON completes the same turn on
the standby; the next turn tries the primary again. dora, security_stop, cancelled, busy, bad_packet and the
rest never switch (a refused or unknown outcome is never re-run elsewhere). Both fail: the primary's Failure,
except a standby security_stop or cancelled, which is surfaced (BRAINSTANDBY1FIX: a bait stop is never masked).
The standby is only built at start (no ask, no session, no tokens) until a switch uses it. Never raises.
A stop recorded during the turn before the switch returns cancelled and never starts the standby (BRAINSTANDBY1FIX2).
drop_session drops the sessions of both BrainPorts, also in the middle of a turn: the wrapper and they share one topic
number, and a session is resumed only in the topic of the turn that stored it (BRAINTOPIC1). Any other port keeps its
own session, and drop_session is then False.
"""

from __future__ import annotations

import threading

from jarvis import brain_honey
from jarvis.brain_port import FAILURES, BrainPort, Counters, Failure, Reply, Topic

SWITCH_ON = frozenset({"timeout", "exit", "runner_failed", "unreadable", "empty", "internal"})
# BRAINSTANDBY1FIX: a standby bait stop or user cancel is surfaced in place of the primary's Failure (only an
# exact str code is compared, so a non-str code, even one whose == raises, never matches and never raises).
SURFACE = ("security_stop", "cancelled")


class _Cancel:
    """The runner's cancel(): ends whichever of the two ports' calls is running (the idle one answers False).
    BRAINSTANDBY1FIX2: it also records a per-turn stop, so a stop between the two calls never starts the standby."""

    def __init__(self, cancels):
        self._cancels = cancels
        self.stopped = threading.Event()  # set by cancel(), cleared by ask() at the start of each turn

    def cancel(self):
        self.stopped.set()  # first: a port cancel that raises never skips the record
        done = False
        for cancel in self._cancels:
            try:
                done = cancel() is True or done
            except Exception:  # noqa: BLE001 - a cancel never raises
                pass
        return done


class BrainStandby:
    def __init__(self, primary, standby):
        self.primary, self.standby = primary, standby
        self._lock = threading.Lock()  # one turn at a time across both ports: the two never run together
        cancels = [c for c in (getattr(getattr(p, "_runner", None), "cancel", None) for p in (primary, standby))
                   if callable(c)]
        self._topic = Topic()
        for one in (primary, standby):
            if isinstance(one, BrainPort):
                one.share_topic(self._topic)
        self._runner = _Cancel(cancels) if cancels else None  # job_sources.BrainTurns reads port._runner.cancel

    def __getattr__(self, name):  # dora_reason and the rest stay the primary's (a standby dora is never surfaced)
        return getattr(self.__dict__["primary"], name)

    def counters(self):
        """Both ports' turns, seconds, rotations and failures summed; a port whose counters() raises counts zero."""
        total = (0, 0.0, 0, 0)
        for one in (self.primary, self.standby):
            try:
                got = one.counters()
                total = tuple(a + b for a, b in zip(total, (got.turns, got.seconds, got.rotations, got.failures)))
            except Exception:  # noqa: BLE001 - counters never raise
                pass
        return Counters(*total)

    def drop_session(self):
        """One step for both ports. True only when both share the topic number, so a foreign port gives False."""
        self._topic.drop()
        return isinstance(self.primary, BrainPort) and isinstance(self.standby, BrainPort)

    def screen(self, text):
        return self.primary.screen(text)

    def ask(self, packet, entry=""):
        topic = self._topic.now  # read once, before the lock: both ports get this number, also after a drop
        if not self._lock.acquire(blocking=False):
            return Failure("busy", FAILURES["busy"], self.counters())
        try:
            if self._runner is not None:
                self._runner.stopped.clear()  # under the turn lock: a busy ask never clears a pending stop
            first = self._call(self.primary, topic, packet, entry)
            if type(first) is not Failure or type(first.code) is not str or first.code not in SWITCH_ON:
                return first
            if self._runner is not None and self._runner.stopped.is_set():
                # shortcut: a stop after this check and before the standby's Popen still reaches an idle runner
                # (not_running); closing it needs a pending-stop in the port runner, which is not this module's.
                return Failure("cancelled", FAILURES["cancelled"], self.counters())
            second = self._call(self.standby, topic, packet, entry)
            if type(second) is Reply or (type(second) is Failure and type(second.code) is str
                                         and second.code in SURFACE):
                return second
            return first
        finally:
            self._lock.release()

    def _call(self, port, topic, packet, entry):
        try:
            if isinstance(port, BrainPort):
                return port.ask_in(topic, packet, entry)
            return port.ask(packet, entry=entry) if entry else port.ask(packet)
        except Exception:  # noqa: BLE001 - BrainPort never raises; a port that does has failed internally
            return Failure("internal", FAILURES["internal"], self.counters())



class _Once:
    """One bait for both ports: a second prepare would replace the file and leave the first port's token stale."""

    def __init__(self, prepare):
        self._prepare, self._made = prepare, None

    def __call__(self, root):
        if self._made is None:
            self._made = self._prepare(root)
        return self._made


def _built(port):
    return getattr(port, "code", None) is None and callable(getattr(port, "ask", None))


def pair(build, prepare=brain_honey.prepare):
    """build(bait=...) -> a port or a refusal. A BrainStandby over two built ports; the primary alone (or its
    refusal) when it, or a second build, is refused: the service still serves, only without a standby."""
    shared = _Once(prepare)
    primary = build(bait=shared)
    if not _built(primary):
        return primary
    try:
        standby = build(bait=shared)
    except Exception:  # noqa: BLE001 - no standby, never no brain
        return primary
    return BrainStandby(primary, standby) if standby is not primary and _built(standby) else primary
