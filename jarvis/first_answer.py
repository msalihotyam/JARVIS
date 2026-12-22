"""First-answer clock of one window: ms from a send to its first reply text and to its first sound.

Pure: no clock, file or thread of its own. Every stamp is an int from time.monotonic_ns() of the window process;
stamps of two processes or devices are never mixed. The turn id is known only after the send was accepted, so the
caller stamps the press first and hands it over with sent(). Call it from one thread. Rows hold numbers only.

The clock of a turn is the latest time any stamp of it has shown, accepted or refused; a later stamp below it gives
clock_went_back and the turn yields no number. A stamp with a bad time shows no time, one with a bad turn id has no turn.
"""
from dataclasses import dataclass

KEEP = 50
_NS_PER_MS = 1_000_000


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Row:
    text_ms: int | None  # None: not seen (yet)
    sound_ms: int | None


class _Turn:
    __slots__ = ("start", "last", "text_ms", "sound_ms")

    def __init__(self, at):
        self.start = self.last = at
        self.text_ms = self.sound_ms = None


def _bad(turn, at):
    if type(turn) is not str or not turn:
        return Refused("bad_turn")
    if type(at) is not int:
        return Refused("bad_time")
    return None


def _put(kept, turn, value):
    kept.pop(turn, None)
    kept[turn] = value
    if len(kept) > KEEP:
        del kept[next(iter(kept))]


class FirstAnswer:
    def __init__(self):
        self._turns = {}  # turn id -> _Turn, oldest first
        # shortcut: the last KEEP such ids only, raise KEEP if older ones can still get stamps
        self._idle = {}  # id of a turn not running -> its clock; None: it went back, no number any more

    def sent(self, turn, at):
        """Start the clock of an accepted send. None, or Refused."""
        bad = _bad(turn, at)
        if bad is not None:
            return bad
        t = self._turns.get(turn)
        if t is not None:
            if at < t.last:
                return self._went_back(turn)
            t.last = at
            return Refused("already_sent")
        last = self._idle.get(turn, at)
        if last is None or at < last:
            return self._went_back(turn)
        self._idle.pop(turn, None)
        if len(self._turns) == KEEP:
            self.cancel(next(iter(self._turns)))  # pushed out, but its clock stays
        self._turns[turn] = _Turn(at)
        return None

    def text_shown(self, turn, at):
        """ms to the first reply text of this turn, or Refused."""
        return self._stop(turn, at, "text_ms")

    def sound_started(self, turn, at):
        """ms to the first sound of this turn, or Refused."""
        return self._stop(turn, at, "sound_ms")

    def cancel(self, turn):
        """Drop the turn and any number it has. None, or Refused."""
        bad = _bad(turn, 0)
        if bad is not None:
            return bad
        t = self._turns.pop(turn, None)
        if t is None:
            return Refused("unknown_turn")
        _put(self._idle, turn, t.last)
        return None

    def rows(self):
        """The kept turns as numbers, oldest first."""
        return tuple(Row(t.text_ms, t.sound_ms) for t in self._turns.values())

    def _went_back(self, turn):
        self._turns.pop(turn, None)
        _put(self._idle, turn, None)
        return Refused("clock_went_back")

    def _stop(self, turn, at, field):
        bad = _bad(turn, at)
        if bad is not None:
            return bad
        t = self._turns.get(turn)
        if t is None:
            last = self._idle.get(turn, at)
            _put(self._idle, turn, None if last is None or at < last else at)
            return Refused("unknown_turn")
        if at < t.last:
            return self._went_back(turn)
        t.last = at
        if getattr(t, field) is not None:
            return Refused("already_stamped")
        ms = (at - t.start) // _NS_PER_MS
        setattr(t, field, ms)
        return ms
