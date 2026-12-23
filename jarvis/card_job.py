"""One approval, one job: the action a card flow calls with (ref, ref_hash) after an approved tap.

The job is looked up again at that moment. Only when it is still the same job, still waiting and still has the hash
the person saw is a single-use grant issued, made durable in the ledger and handed to ``start``. Not wired yet.

Everything outside is injected:
- ``read_job(ref)`` gives the Job as it is now, or None when it is gone.
- ``read_card(ref, ref_hash)`` gives the ShownCard of this pair, or None. The flow passes no card id, so the caller
  must know the pair before the card can be tapped. When several cards ask for the same pair it gives the approved one
  of this kind that has no grant yet; any other card is refused, so a wrong choice can lose an approval but never
  start a job.
- ``kind`` is the action class this CardJob is the action of. It is fixed here and never read from a card: an approved
  card of another kind (say, to discard the same job) is no approval to start it.
- ``verify(card, shown, kind, [ref, ref_hash])`` is the card layer's own check, the one the flow uses. Exactly True
  means the approval was given for this pair and kind; any other card is refused here, whatever the reader says.
- ``start(ref, ref_hash, grant)`` starts the job and returns exactly True. The job can end or change after read_job
  looked, so ``start`` must check again, in one step with taking the job, that it is still waiting and still has
  ref_hash; if not, it starts nothing and returns False. The grant is issued, not consumed: whoever runs the job
  consumes it first, and that is also the last expiry check.
- ``ledger`` is the absolute path of the grant ledger.

A second approval of the same job is refused either way: "already_started" once the first grant is in the ledger and
its start was called, "start_pending" while that is still open. The first can yet fail there and start nothing.

Use one CardJob for all approvals that can start a job: what it started is remembered per instance, so a second
instance on the same ledger could start the same job again from a second approved card.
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


@dataclass(frozen=True)
class ShownCard:
    card: object  # card_id, digest, status, expires_at
    shown: str  # the exact text the person saw: ``text`` of the card's row


class CardJob:
    def __init__(self, *, read_job, read_card, kind, verify, start, ledger, clock, random_bytes):
        self._read_job = read_job
        self._read_card = read_card
        self._kind = kind
        self._verify = verify
        self._start = start
        self._ledger = ledger
        self._clock = clock
        self._random_bytes = random_bytes
        self._lock = threading.Lock()
        # shortcut: one small entry per approved job, for the life of this instance; after a restart read_job decides
        self._started = set()
        self._committed = set()  # of those, the ones whose grant is in the ledger

    def approve(self, ref, ref_hash):
        """True only when the job was started, else Refused(reason). No Exception gets out; an interpreter exit does."""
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
        found_card = self._read_card(ref, ref_hash)
        if found_card is None:
            return Refused("card_gone")
        if type(found_card) is not ShownCard:
            return Refused("card_unreadable")
        card = found_card.card
        book = card_grant_store.load(self._ledger)
        if type(book) is Refused:
            return book
        issued = card_grant.issue(card.card_id, card.digest, card.status, card.expires_at,
                                  self._clock(), self._random_bytes(card_grant.MIN_RANDOM_BYTES), book=book)
        if type(issued) is Refused:  # first, for its exact reason; the grant is nothing until it is committed
            return issued
        if self._verify(card, found_card.shown, self._kind, [ref, ref_hash]) is not True:
            return Refused("other_card")
        # Two cards can ask for one job; read_job may still call it waiting while the first start is under way.
        # Claimed before the commit, so a second card leaves no unused grant in the ledger.
        with self._lock:
            if (ref, ref_hash) in self._started:
                return Refused("already_started" if (ref, ref_hash) in self._committed else "start_pending")
            self._started.add((ref, ref_hash))
        if card_grant_store.commit(self._ledger, issued.record) is not True:  # Refused is truthy
            with self._lock:
                self._started.discard((ref, ref_hash))  # start was not called, another card may try
            return Refused("not_committed")
        # From here the claim is never given back: a failed start may have started something.
        self._committed.add((ref, ref_hash))  # needs no lock: a look just before it hears "start_pending", still true
        try:
            done = self._start(ref, ref_hash, issued.grant) is True
        except Exception:  # noqa: BLE001 - no message goes out; it may hold private text
            done = False
        return True if done else Refused("start_failed")
