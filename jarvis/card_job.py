"""One approval, one job: the action a card flow calls with (ref, ref_hash) after an approved tap.

The job is looked up again at that moment. Only when it is still the same job, still waiting and still has the hash
the person saw is a single-use grant issued, made durable in the ledger and handed to ``start``. Not wired yet.

Everything outside is injected:
- ``read_job(ref)`` gives the Job as it is now, or None when it is gone.
- ``read_card(ref, ref_hash)`` gives the approved card of this pair (card_id, digest, status, expires_at), or None.
  The flow passes no card id, so the caller must know the pair before the card can be tapped. When two cards ask for
  the same pair it may give either one: a card that is not approved, or that has a grant already, is refused.
- ``start(ref, ref_hash, grant)`` starts the job and returns exactly True. The grant is issued, not consumed: whoever
  runs the job consumes it first, and that is also the last expiry check.
- ``ledger`` is the absolute path of the grant ledger.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from jarvis import card_grant, card_grant_store
from jarvis.card_flow import _HASH, _REF
from jarvis.card_grant import Refused

WAITING = "waiting"  # the only state an approval can start; a running job is not waiting any more
ENDED = "ended"


@dataclass(frozen=True)
class Job:
    ref: str
    ref_hash: str
    state: str


class CardJob:
    def __init__(self, *, read_job, read_card, start, ledger, clock, random_bytes):
        self._read_job = read_job
        self._read_card = read_card
        self._start = start
        self._ledger = ledger
        self._clock = clock
        self._random_bytes = random_bytes
        self._lock = threading.Lock()
        # shortcut: one small entry per approved job, for the life of the process; after a restart read_job decides
        self._started = set()

    def approve(self, ref, ref_hash):
        """True only when the job was started, else Refused(reason). Never raises."""
        try:
            return self._approve(ref, ref_hash)
        except Exception:  # noqa: BLE001 - fail closed; nothing raises once start was called
            return Refused("internal_error")

    def _approve(self, ref, ref_hash):
        if type(ref) is not str or not _REF.fullmatch(ref):
            return Refused("bad_ref")
        if type(ref_hash) is not str or not _HASH.fullmatch(ref_hash):
            return Refused("bad_hash")
        job = self._read_job(ref)
        if job is None:
            return Refused("job_gone")
        if type(job) is not Job:
            return Refused("job_unreadable")
        found, found_hash, state = job.ref, job.ref_hash, job.state
        if not type(found) is type(found_hash) is type(state) is str:
            return Refused("job_unreadable")
        if found != ref:
            return Refused("other_job")
        if state == ENDED:
            return Refused("job_ended")
        if state != WAITING:
            return Refused("job_not_waiting")
        if found_hash != ref_hash:
            return Refused("job_changed")
        card = self._read_card(ref, ref_hash)
        if card is None:
            return Refused("card_gone")
        book = card_grant_store.load(self._ledger)
        if type(book) is Refused:
            return book
        issued = card_grant.issue(card.card_id, card.digest, card.status, card.expires_at,
                                  self._clock(), self._random_bytes(card_grant.MIN_RANDOM_BYTES), book=book)
        if type(issued) is Refused:
            return issued
        if card_grant_store.commit(self._ledger, issued.record) is not True:  # Refused is truthy
            return Refused("not_committed")
        # Two cards can ask for one job; read_job may still call it waiting while the first start is under way.
        with self._lock:
            if (ref, ref_hash) in self._started:
                return Refused("already_started")
            self._started.add((ref, ref_hash))  # never given back: a failed start may have started something
        try:
            done = self._start(ref, ref_hash, issued.grant) is True
        except Exception:  # noqa: BLE001 - no message goes out; it may hold private text
            done = False
        return True if done else Refused("start_failed")
