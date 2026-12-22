"""First-answer clock of one window: ms from a send to its first reply text and to its first sound.

Pure: no clock, file or thread of its own. Every stamp is an int from time.monotonic_ns() of the window process;
stamps of two processes or devices are never mixed. The turn id is known only after the send was accepted, so the
caller stamps the press first and hands it over with sent(). Call it from one thread. Rows hold numbers only.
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


class FirstAnswer:
    def __init__(self):
        self._turns = {}  # turn id -> _Turn, oldest first

    def sent(self, turn, at):
        """Start the clock of an accepted send. None, or Refused."""
        bad = _bad(turn, at)
        if bad is not None:
            return bad
        if turn in self._turns:
            return Refused("already_sent")
        self._turns[turn] = _Turn(at)
        if len(self._turns) > KEEP:
            del self._turns[next(iter(self._turns))]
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
        if self._turns.pop(turn, None) is None:
            return Refused("unknown_turn")
        return None

    def rows(self):
        """The kept turns as numbers, oldest first."""
        return tuple(Row(t.text_ms, t.sound_ms) for t in self._turns.values())

    def _stop(self, turn, at, field):
        bad = _bad(turn, at)
        if bad is not None:
            return bad
        t = self._turns.get(turn)
        if t is None:
            return Refused("unknown_turn")
        if at < t.last:  # no number of this turn can be trusted any more
            del self._turns[turn]
            return Refused("clock_went_back")
        if getattr(t, field) is not None:
            return Refused("already_stamped")
        t.last = at
        ms = (at - t.start) // _NS_PER_MS
        setattr(t, field, ms)
        return ms
