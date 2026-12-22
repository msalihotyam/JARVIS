"""Card core: create a card, show it, check the tap, act once.

Everything outside is injected: the durable card store, the card layer
(``card_api``: Tap, verify and the verdict names), the source check, the row
writer and one action per card kind. Nothing here opens a path or a socket.

Contracts for the caller:
- ``write_row(row)`` and ``action(ref, ref_hash)`` succeed only by returning
  exactly True. An exception or any other value is a failure.
- a tap entry carries card_id, choice, source ("pc" or "telegram") and sequence.
- the row writer adds the row's own id, ts and source.

The durable store decides single use. shortcut: what a card approves is kept in
memory only, so a card from before a restart is refused; store it when cards
have to survive a restart.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

CREATED = "created"
APPROVED = "approved"
REJECTED = "rejected"
FAILED = "failed"
REFUSED = "refused"

# The face cuts a card body here; longer text would be approved without being seen.
MAX_SHOWN = 2000

_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_HASH = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Result:
    verdict: str
    reason: str = ""
    note: str = ""
    card_id: str | None = None


@dataclass(frozen=True)
class _Bound:
    kind: str
    shown: str
    ref: str
    ref_hash: str
    action: object


def _refused(reason, card_id=None, note=""):
    return Result(REFUSED, reason, note, card_id)


class CardFlow:
    def __init__(self, *, store, card_api, check_tap, write_row, actions, clock, random_bytes, ttl):
        self._store = store
        self._api = card_api
        self._check_tap = check_tap
        self._write_row = write_row
        self._actions = actions
        self._clock = clock
        self._random_bytes = random_bytes
        self._ttl = ttl
        self._bound = {}

    def create(self, kind, text, ref, ref_hash):
        """Create a card and show it: created or refused. Never raises."""
        try:
            return self._create(kind, text, ref, ref_hash)
        except Exception:  # noqa: BLE001 - fail closed
            return _refused("internal error")

    def tap(self, entry):
        """Decide one tap: approved, rejected, failed or refused. Never raises."""
        try:
            return self._tap(entry)
        except Exception:  # noqa: BLE001 - fail closed; nothing raises after the action ran
            return _refused("internal error")

    def _create(self, kind, text, ref, ref_hash):
        action = self._actions.get(kind) if type(kind) is str else None
        if not callable(action):
            return _refused("unknown kind")
        if type(text) is not str or not text.strip():
            return _refused("invalid text")
        if type(ref) is not str or not _REF.fullmatch(ref):
            return _refused("invalid ref")
        if type(ref_hash) is not str or not _HASH.fullmatch(ref_hash):
            return _refused("invalid hash")
        # Ref and hash come first, so the text cannot push them out of sight.
        shown = f"{kind} {ref}\n{ref_hash}\n\n{text}"
        if len(shown) > MAX_SHOWN:
            return _refused("text too long to show")
        out = self._store.create(shown, kind, [ref, ref_hash], self._clock(), self._ttl, self._random_bytes)
        if out.verdict != self._api.CREATED:
            return _refused(out.reason)
        card_id = out.card.card_id
        bound = _Bound(kind, shown, ref, ref_hash, action)
        if not self._show(card_id, bound, self._api.PENDING):
            return _refused("card not shown", card_id)
        # Only a shown card can act.
        self._bound[card_id] = bound
        return Result(CREATED, card_id=card_id)

    def _tap(self, entry):
        if not isinstance(entry, Mapping):
            return _refused("not a record")
        entry = dict(entry)  # one read: what is checked is what is resolved
        card_id = entry.get("card_id")
        bound = self._bound.get(card_id) if type(card_id) is str else None
        if bound is None:
            return _refused("unknown card")
        decision = self._check_tap({"card_id": card_id, "card_class": bound.kind}, entry)
        if decision.allowed is not True:
            return _refused(decision.reason, card_id, decision.note)
        out = self._store.resolve(self._api.Tap(
            card_id, entry.get("choice"), entry.get("source"), entry.get("sequence"), self._clock()))
        if out.verdict == self._api.REJECTED:
            return self._close(card_id, bound, self._api.REJECTED, Result(REJECTED, card_id=card_id))
        if out.verdict != self._api.APPROVED:
            if out.reason == "card expired":
                self._show(card_id, bound, self._api.EXPIRED)
            return _refused(out.reason, card_id)
        if self._api.verify(out.card, bound.shown, bound.kind, [bound.ref, bound.ref_hash]) is not True:
            return self._close(card_id, bound, "FAILED", Result(FAILED, "content mismatch", card_id=card_id))
        try:
            reason = "" if bound.action(bound.ref, bound.ref_hash) is True else "action refused"
        except Exception as exc:  # noqa: BLE001 - the type name only; a message may hold private text
            reason = f"action raised {type(exc).__name__}"
        if reason:
            return self._close(card_id, bound, "FAILED", Result(FAILED, reason, card_id=card_id))
        return self._close(card_id, bound, self._api.APPROVED, Result(APPROVED, card_id=card_id))

    def _close(self, card_id, bound, state, result):
        """Show the final state. A lost row does not change what happened, only the reason."""
        if self._show(card_id, bound, state) or result.reason:
            return result
        return Result(result.verdict, "result not shown", card_id=card_id)

    def _show(self, card_id, bound, state):
        row = {"kind": "approval_card", "who": "jarvis", "card_id": card_id,
               "text": bound.shown, "state": state}
        if state == "FAILED":
            row["failed"] = True
        try:
            return self._write_row(row) is True
        except Exception:  # noqa: BLE001 - reported by the caller
            return False
