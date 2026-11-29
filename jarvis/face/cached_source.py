"""FACECACHE1B: a small cache for the window's slow sources (board file, remaining file).

make(load, clock, min_interval, fallback, max_age=None) -> Cached | Refused.
Cached.get() loads at most once per min_interval (or again when the clock went backwards), keeps the
last good dict on failure, falls back when there was never a good load or it is older than max_age,
returns a deep copy and never raises. One load at a time: a get during a load returns at once.
"""
import copy
import dataclasses
import threading


@dataclasses.dataclass(frozen=True)
class Refused:
    reason: str


def _number(value) -> bool:
    """int or float, not bool, finite (inf - inf and nan - nan are nan, which is != 0)."""
    return type(value) is int or (type(value) is float and value - value == 0)


@dataclasses.dataclass(eq=False)
class Cached:
    load: object
    clock: object
    min_interval: object
    fallback: dict
    max_age: object = None
    _gate: object = dataclasses.field(default_factory=threading.Lock, init=False, repr=False)
    _good: object = dataclasses.field(default=None, init=False, repr=False)  # last good dict (own copy)
    _good_at: object = dataclasses.field(default=None, init=False, repr=False)
    _last_attempt: object = dataclasses.field(default=None, init=False, repr=False)
    _shown: object = dataclasses.field(default=None, init=False, repr=False)  # current value, swapped whole
    _loads: int = dataclasses.field(default=0, init=False, repr=False)
    _failures: int = dataclasses.field(default=0, init=False, repr=False)
    _last_error: str = dataclasses.field(default="", init=False, repr=False)

    def __post_init__(self) -> None:
        self._shown = self.fallback

    def get(self) -> dict:
        try:
            if not self._gate.acquire(blocking=False):
                return copy.deepcopy(self._shown)
            try:
                return copy.deepcopy(self._refresh())
            finally:
                self._gate.release()
        except Exception:  # a value whose copy raises: hand out the fallback instead
            try:
                return copy.deepcopy(self.fallback)
            except Exception:
                return {}

    def counters(self) -> dict:
        return {"loads": self._loads, "failures": self._failures, "last_error": self._last_error}

    def _fail(self, error: str) -> None:
        self._failures += 1
        self._last_error = error

    def _refresh(self) -> dict:
        try:
            now = self.clock()
            if not _number(now):
                raise TypeError
            last = self._last_attempt
            due = last is None or now < last or now - last >= self.min_interval
        except Exception as exc:  # a failed clock read is an attempt: no load, last_attempt stays
            self._fail(type(exc).__name__)
            return self._shown
        if due:
            self._last_attempt = now
            self._loads += 1
            try:
                value = self.load()
            except Exception as exc:
                self._fail(type(exc).__name__)
            else:
                if not isinstance(value, dict):
                    self._fail("not_a_dict")
                else:
                    try:
                        self._good, self._good_at = copy.deepcopy(value), now
                    except Exception as exc:  # an uncopyable value: failure, this get hands out the fallback
                        self._fail(type(exc).__name__)
                        self._shown = self._current(now)
                        return self.fallback
        self._shown = self._current(now)
        return self._shown

    def _current(self, now) -> dict:
        try:
            if self._good_at is None or (self.max_age is not None and now - self._good_at > self.max_age):
                return self.fallback
        except Exception:  # e.g. a huge int clock against a float good_at: stale is the safe answer
            return self.fallback
        return self._good


def make(load, clock, min_interval, fallback, max_age=None):
    try:
        if not (callable(load) and callable(clock) and _number(min_interval) and 1 <= min_interval <= 3600
                and isinstance(fallback, dict)
                and (max_age is None or (_number(max_age) and max_age >= min_interval))):
            return Refused("argument")
        return Cached(load, clock, min_interval, copy.deepcopy(fallback), max_age)
    except Exception:
        return Refused("argument")
