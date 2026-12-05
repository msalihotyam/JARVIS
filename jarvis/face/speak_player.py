"""FACEPLAY1: the window's pure speech player state machine.

Chunks of one job play strictly in index order; a missing chunk is waited for,
never skipped. stop() or mic_on() (recording starts) stops playback from any
state, and a new job stops the old one. Audio output is an injected adapter
with play(job_id, index) and stop(); this module holds no Qt, no port, no
clock and no thread. Public methods never raise: bad input or a failing
adapter comes back as Refused and leaves nothing playing.
"""
from dataclasses import dataclass

IDLE, BUFFERING, PLAYING, STOPPED = "idle", "buffering", "playing", "stopped"
STATES = (IDLE, BUFFERING, PLAYING, STOPPED)
MAX_JOB_ID = 128
MAX_CHUNKS = 10_000


@dataclass(frozen=True)
class Refused:
    reason: str


def _job_ok(value):
    return isinstance(value, str) and 0 < len(value) <= MAX_JOB_ID and bool(value.strip())


def _index_ok(value):
    return type(value) is int and 0 <= value < MAX_CHUNKS  # type(): a bool is not an index


class Player:
    def __init__(self, adapter):
        self._adapter = adapter
        self.state = IDLE
        self.job_id = None
        self._next = 0
        self._ready = set()

    def sustur_visible(self):
        """The "Sustur" (mute) button shows only while a chunk is audible."""
        return self.state == PLAYING

    def new_job(self, job_id):
        if not _job_ok(job_id):
            return Refused("bad job id")
        if self.state == PLAYING:
            failed = self._call_stop()
            if failed:
                return failed
        self.job_id, self._next, self._ready = job_id, 0, set()
        self.state = BUFFERING
        return self.state

    def chunk_ready(self, job_id, index):
        if not _job_ok(job_id) or not _index_ok(index):
            return Refused("bad chunk")
        if self.state in (IDLE, STOPPED) or job_id != self.job_id:
            return Refused("stale job")
        if index < self._next or (index == self._next and self.state == PLAYING):
            return Refused("already played")
        self._ready.add(index)
        return self._advance()

    def chunk_done(self, job_id, index):
        if not _job_ok(job_id) or not _index_ok(index):
            return Refused("bad chunk")
        if self.state != PLAYING or job_id != self.job_id or index != self._next:
            return Refused("not the playing chunk")
        self._next += 1
        self.state = BUFFERING
        return self._advance()

    def stop(self):
        return self._call_stop() or self.state

    def mic_on(self):
        """Recording starts: playback stops, from any state."""
        return self.stop()

    def _advance(self):
        if self.state != BUFFERING or self._next not in self._ready:
            return self.state  # the next chunk is missing: wait, never skip
        self._ready.discard(self._next)
        try:
            self._adapter.play(self.job_id, self._next)
        except Exception:
            return self._call_stop() or Refused("adapter play failed")
        self.state = PLAYING
        return self.state

    def _call_stop(self):
        """Go to stopped and stop the adapter; a Refused when the adapter fails, else None."""
        self.state, self._ready = STOPPED, set()
        try:
            self._adapter.stop()
        except Exception:
            return Refused("adapter stop failed")
        return None
