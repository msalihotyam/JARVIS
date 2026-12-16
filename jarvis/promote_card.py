"""PROMOTE1B1: the promotion card for a typed operation key (K184/K190, ÖN K228-6).

``PromotionCards.on_outcome`` is the hook run_spec.execute calls after a built request ran: it records
the outcome through promote_flow and, when a promotion is due and no promotion card is open, raises ONE
card. ``answer`` takes the operator's tap: "approve" reaches promote_store.promote only after
the card layer verifies it, "reject" records "rejected". Nothing here promotes by itself, delivers a card or
opens a database; the connection, the card layer (``card_api``), clock, random source and ``show`` callback
are the caller's.
"""

from __future__ import annotations

import datetime
import threading
from collections.abc import Callable
from typing import Any

from jarvis import promote_flow, promote_store

ACTION_CLASS = "promote_typed_op"
TTL_SECONDS = 3600.0
_VIEWS = ("pc", "telegram")


def card_text(key: str) -> str:
    """The exact text a promotion card binds to; every char outside printable ASCII, and "<" itself, shows as
    <U+XXXX>, so an invisible, control or look-alike char is visible and two keys never share one text."""
    shown = "".join(ch if " " <= ch <= "~" and ch != "<" else "<U+%04X>" % ord(ch) for ch in key)
    return "Promote " + shown + " to run without asking?"


class PromotionCards:
    """At most one pending promotion card at a time, across all keys and threads (one lock guards the state)."""

    def __init__(self, conn: Any, *, card_api: Any, clock: Callable[[], float], random_bytes: Callable[[int], bytes],
                 show: Callable[[str, str], Any] | None = None, ttl: float = TTL_SECONDS) -> None:
        self._conn, self._api, self._clock, self._random = conn, card_api, clock, random_bytes
        self._show, self._ttl = show, ttl
        self._lock = threading.RLock()
        self._cards: dict = {}
        self._open: tuple[str, str] | None = None  # (card_id, key) of the one pending card

    def pending(self) -> str | None:
        """The pending card's id, or None; a card past its expiry is dropped so the next due outcome re-asks."""
        with self._lock:
            if self._open is None:
                return None
            card = self._cards.get(self._open[0])
            if card is None or card.status != self._api.PENDING or self._clock() >= card.expires_at:
                self._open = None
            return self._open[0] if self._open else None

    def on_outcome(self, request: Any, workdir: Any, trusted: Any, outcome: Any) -> str | None:
        """Record the outcome; the id of a newly raised and delivered card, else None. Never raises."""
        try:
            with self._lock:
                now = self._clock()
                if not promote_flow.note(self._conn, request, workdir, trusted, outcome, _ts(now)):
                    return None
                key = promote_flow.key_for(request, workdir, trusted)
                if key is None or self.pending() is not None:
                    return None
                made = self._api.create(card_text(key), ACTION_CLASS, [], now, self._ttl, self._random, cards=self._cards)
                if made.verdict != self._api.CREATED:
                    return None
                card_id = made.card.card_id
                self._cards, self._open = made.cards, (card_id, key)
            delivered = False
            try:
                delivered = self._notify(card_id, key)
            finally:  # also on a BaseException from show (KeyboardInterrupt, CancelledError), which then propagates
                if not delivered:
                    with self._lock:
                        if self._open is not None and self._open[0] == card_id:
                            self._open = None  # undelivered: free the one slot so the next due outcome asks again
                        card = self._cards.get(card_id)
                        if card is not None and card.status == self._api.PENDING:
                            # a tap during a slow show already resolved it otherwise; an unshown card is never kept
                            self._cards.pop(card_id)
            return card_id if delivered else None
        except Exception:  # noqa: BLE001 - asking is best effort and never blocks the run
            return None

    def answer(self, card_id: Any, choice: Any, view: Any, sequence: Any) -> str:
        """Apply the operator's tap; returns "promoted", "rejected" or "refused". Never raises."""
        try:
            with self._lock:
                return self._answer(card_id, choice, view, sequence)
        except Exception:  # noqa: BLE001 - fail closed: nothing is promoted
            return "refused"

    def _answer(self, card_id: Any, choice: Any, view: Any, sequence: Any) -> str:
        if self._open is None or card_id != self._open[0]:
            return "refused"
        now = self._clock()
        out = self._api.resolve(self._cards, self._api.Tap(card_id, choice, view, sequence, now))
        if out.cards is not None:
            self._cards = out.cards
        if out.verdict not in (self._api.APPROVED, self._api.REJECTED):
            if out.card is not None and out.card.status != self._api.PENDING:
                self._open = None  # expired: dropped, re-asked at the next due outcome
            return "refused"
        key = self._open[1]
        self._open = None
        if out.verdict == self._api.REJECTED:
            return "rejected" if type(promote_store.record(self._conn, key, "rejected", _ts(now))) is int else "refused"
        if not self._api.verify(out.card, card_text(key), ACTION_CLASS, []):
            return "refused"
        return "promoted" if type(promote_store.promote(self._conn, key, _ts(now))) is int else "refused"

    def _notify(self, card_id: str, key: str) -> bool:
        """False when the show callback raised or returned exactly False (outside the lock, so a slow show never
        blocks a tap); any other return value counts as delivered."""
        if self._show is None:
            return True
        try:
            return self._show(card_id, card_text(key)) is not False
        except Exception:  # noqa: BLE001 - a failed delivery is reported to on_outcome, never raised
            return False


def _ts(now: float) -> str:
    return datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat()
