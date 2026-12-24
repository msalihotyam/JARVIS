"""Card core: create a card, show it, check the tap, act once.

Everything outside is injected: the durable card store, the card layer
(``card_api``: Tap, verify and the verdict names), the source check, the row
writer and one action per card kind. Nothing here opens a path or a socket.

Contracts for the caller:
- ``write_row(row)`` and ``action(ref, ref_hash)`` succeed only by returning
  exactly True. An exception or any other value is a failure.
- a tap entry carries card_id, choice, source ("pc" or "telegram") and sequence.
- the row writer adds the row's own id, ts and source.
- a row with "replaces" is the closing row of that card: it replaces the pending
  row with the same card_id. A writer that only appends must, in the same step,
  drop the older rows of that card_id or take their buttons away (state, open
  ids), or have its reader count only the closing row. A tap can arrive while the
  pending row is still being written, so a pending row that comes after the
  closing row of its card_id must be dropped too.
- the note ROW_LOST on any tap result means: the closing row was not written, the
  card on the screen is stale.
- created with the reason "card not shown" means: the row write failed, but the
  card had been tapped by then; that tap's own result says what happened.
- refused with "card not shown" means: the row write failed and the card can never
  act. A tap still being checked at that moment gets the same answer when the store
  takes it or finds the card expired; any other tap gets another refusal.

The durable store decides single use, and a card that was closed here stays
closed for the life of the process, even if the store file is put back.
shortcut: what a card approves is kept in memory only, so a card from before a
restart is refused; store it when cards have to survive a restart.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, replace

CREATED = "created"
APPROVED = "approved"
REJECTED = "rejected"
FAILED = "failed"
REFUSED = "refused"

# The face cuts a card body here; longer text would be approved without being seen.
MAX_SHOWN = 2000
# Closed cards remembered; an older one is an unknown card, which is refused as well.
MAX_CLOSED = 256
ROW_LOST = "sonuç satırı yazılamadı"

# Every line or paragraph separator beside "\n", and the unit separator (a space to str.isspace).
_SEPARATOR = re.compile("[\r\v\f\x1c-\x1f\x85\u2028\u2029]")
_ODD_SPACE = re.compile(r"[^\S\n\t]")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_HASH = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Result:
    verdict: str
    reason: str = ""
    note: str = ""
    card_id: str | None = None


@dataclass
class _Bound:
    kind: str
    shown: str
    ref: str
    ref_hash: str
    action: object
    claimed: bool = False  # a tap that waits still holds this object when its id has left the closed ones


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
        self._lock = threading.Lock()  # guards the two dicts only; never held during a call out
        self._bound = {}
        self._closed = {}  # card ids, oldest first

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
        if _SEPARATOR.search(shown):
            return _refused("line separator in text")
        # The digest is taken over this form and the face draws it unchanged.
        shown = _ODD_SPACE.sub(" ", unicodedata.normalize("NFC", shown))
        if len(shown) > MAX_SHOWN:  # the normal form can be longer
            return _refused("text too long to show")
        out = self._store.create(shown, kind, [ref, ref_hash], self._clock(), self._ttl, self._random_bytes)
        if out.verdict != self._api.CREATED:
            return _refused(out.reason)
        card_id = out.card.card_id
        bound = _Bound(kind, shown, ref, ref_hash, action)
        with self._lock:
            if card_id in self._bound or card_id in self._closed:
                return _refused("card id already used", card_id)
            self._bound[card_id] = bound  # before the row: a tap can come as soon as the row is out
        if self._show(card_id, bound, self._api.PENDING):
            return Result(CREATED, card_id=card_id)
        # Only a shown card can act. A tap that got in first has closed it already.
        with self._lock:
            taken_back = self._bound.pop(card_id, None) is not None
        return Result(REFUSED if taken_back else CREATED, "card not shown", card_id=card_id)

    def _tap(self, entry):
        if not isinstance(entry, Mapping):
            return _refused("not a record")
        entry = dict(entry)  # one read: what is checked is what is resolved
        card_id = entry.get("card_id")
        if type(card_id) is not str:
            return _refused("unknown card")
        with self._lock:
            bound = self._bound.get(card_id)
            closed = card_id in self._closed
        if closed:
            return _refused("already resolved", card_id)
        if bound is None:
            return _refused("unknown card")
        decision = self._check_tap({"card_id": card_id, "card_class": bound.kind}, entry)
        if decision.allowed is not True:
            return _refused(decision.reason, card_id, decision.note)
        out = self._store.resolve(self._api.Tap(
            card_id, entry.get("choice"), entry.get("source"), entry.get("sequence"), self._clock()))
        expired = out.reason == "card expired"
        if out.verdict not in (self._api.APPROVED, self._api.REJECTED) and not expired:
            return _refused(out.reason, card_id)
        # The one claim, before anything acts and never given back: whatever the store says later, this card is done.
        lost = self._claim(card_id, bound)
        if lost:
            return _refused(lost, card_id)
        if expired:
            return self._close(card_id, bound, self._api.EXPIRED, _refused(out.reason, card_id))
        if out.verdict == self._api.REJECTED:
            return self._close(card_id, bound, self._api.REJECTED, Result(REJECTED, card_id=card_id))
        if self._api.verify(out.card, bound.shown, bound.kind, [bound.ref, bound.ref_hash]) is not True:
            return self._close(card_id, bound, "FAILED", Result(FAILED, "content mismatch", card_id=card_id))
        try:
            reason = "" if bound.action(bound.ref, bound.ref_hash) is True else "action refused"
        except Exception as exc:  # noqa: BLE001 - the type name only; a message may hold private text
            reason = f"action raised {type(exc).__name__}"
        if reason:
            return self._close(card_id, bound, "FAILED", Result(FAILED, reason, card_id=card_id))
        return self._close(card_id, bound, self._api.APPROVED, Result(APPROVED, card_id=card_id))

    def _claim(self, card_id, bound):
        """Turn a live card into a closed one in one step; "" when that worked, else why it is not live any more."""
        with self._lock:
            if self._bound.pop(card_id, None) is None:
                # Only a claim closes a card. Not live and not claimed: create took it back, its row was never written.
                return "already resolved" if bound.claimed else "card not shown"
            bound.claimed = True
            self._closed[card_id] = True
            if len(self._closed) > MAX_CLOSED:
                del self._closed[next(iter(self._closed))]
            return ""

    def _close(self, card_id, bound, state, result):
        """Show the final state. A lost row does not change what happened; the note always tells it."""
        if self._show(card_id, bound, state):
            return result
        return replace(result, reason=result.reason or "result not shown", note=ROW_LOST)

    def _show(self, card_id, bound, state):
        row = {"kind": "approval_card", "who": "jarvis", "card_id": card_id,
               "text": bound.shown, "state": state}
        if state != self._api.PENDING:
            row["replaces"] = card_id
        if state == "FAILED":
            row["failed"] = True
        try:
            return self._write_row(row) is True
        except Exception:  # noqa: BLE001 - reported by the caller
            return False
