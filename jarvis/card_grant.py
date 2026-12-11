"""Single-use grant from an approved card (WIRECARD1A, N3 D3 "Etki").

An approved tap yields a grant bound to the card's digest that expires with the
card and is consumed at most once (compare-and-set issued -> consumed). A changed
action needs a new card. A consumed grant settles to done (receipt seen) or
unknown_outcome (no receipt); neither is ever retried (K95).

Pure: no I/O, no clock, no randomness of its own; time and random bytes are
arguments. The book is an immutable value rebuilt only from its own insert-only
records. Public functions never raise: they return a typed Refused(reason).
Threat model FRONT_20261130-0850: every argument is untrusted.
"""

import hmac
import re
from dataclasses import dataclass
from types import MappingProxyType

MIN_RANDOM_BYTES = 16
MAX_RANDOM_BYTES = 64
MAX_TTL_SECONDS = 24 * 3600.0  # the card's own lifetime cap; a grant never outlives it
MAX_RECORDS = 100_000
MAX_TIME = 2.0**53  # exact in float; bigger numbers are refused, never rounded

ISSUED = "issued"
CONSUMED = "consumed"
DONE = "done"
UNKNOWN_OUTCOME = "unknown_outcome"
APPROVED = "APPROVED"

_CARD_ID = re.compile(r"card-[0-9a-f]{32}")  # the card store's shape: prefix + 16 random bytes in hex
_DIGEST = re.compile(r"[0-9a-f]{64}")
_GRANT_ID = re.compile(r"grant-(?:[0-9a-f]{2}){%d,%d}" % (MIN_RANDOM_BYTES, MAX_RANDOM_BYTES))
_MAX_ID_CHARS = len("grant-") + 2 * MAX_RANDOM_BYTES
_KEYS = {
    "issued": frozenset({"event", "grant_id", "card_id", "digest", "expires_at"}),
    "consumed": frozenset({"event", "grant_id", "digest", "at"}),
    "settled": frozenset({"event", "grant_id", "outcome"}),
}


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Grant:
    grant_id: str
    card_id: str
    digest: str
    expires_at: float
    state: str


@dataclass(frozen=True)
class Book:
    grants: MappingProxyType  # grant_id -> Grant


@dataclass(frozen=True)
class Issued:
    grant: Grant
    book: Book
    record: dict


@dataclass(frozen=True)
class Consumed:
    grant: Grant
    book: Book
    record: dict


@dataclass(frozen=True)
class Settled:
    grant: Grant
    book: Book
    record: dict


EMPTY = Book(MappingProxyType({}))


def _text(value, pattern):
    """The str itself when it is an exact str within the cap matching pattern, else None."""
    if type(value) is not str or len(value) > _MAX_ID_CHARS or pattern.fullmatch(value) is None:
        return None
    return value


def _time(value):
    """A finite non-negative float from an exact int/float (bool, NaN, inf and huge ints refused)."""
    if type(value) is int:
        return float(value) if 0 <= value <= MAX_TIME else None
    if type(value) is float and 0.0 <= value <= MAX_TIME:  # NaN fails both comparisons
        return value
    return None


def _book(book):
    """The book when every entry is a well-formed Grant under its own id, else None (forged books refused)."""
    if type(book) is not Book or type(book.grants) is not MappingProxyType:
        return None
    for key, g in book.grants.items():
        if (type(g) is not Grant or _text(key, _GRANT_ID) is None or g.grant_id != key
                or _text(g.card_id, _CARD_ID) is None or _text(g.digest, _DIGEST) is None
                or type(g.expires_at) is not float or _time(g.expires_at) is None
                or g.state not in (ISSUED, CONSUMED, DONE, UNKNOWN_OUTCOME)):
            return None
    return book


def _with(book, grant):
    grants = dict(book.grants)
    grants[grant.grant_id] = grant
    return Book(MappingProxyType(grants))


def _apply(book, record):
    """One record onto the book: (grant, new book) or Refused. The only path that changes a book."""
    if type(record) is not dict or not all(type(k) is str for k in record):
        return Refused("malformed")
    event = record.get("event")
    if type(event) is not str or event not in _KEYS or set(record) != _KEYS[event]:
        return Refused("malformed")
    grant_id = _text(record["grant_id"], _GRANT_ID)
    if grant_id is None:
        return Refused("malformed")
    old = book.grants.get(grant_id)
    if event == "issued":
        card_id = _text(record["card_id"], _CARD_ID)
        digest = _text(record["digest"], _DIGEST)
        expires_at = _time(record["expires_at"])
        if card_id is None or digest is None or expires_at is None:
            return Refused("malformed")
        if old is not None:
            return Refused("grant_id_taken")
        if any(g.card_id == card_id for g in book.grants.values()):
            return Refused("already_issued")
        grant = Grant(grant_id, card_id, digest, expires_at, ISSUED)
    elif event == "consumed":
        digest = _text(record["digest"], _DIGEST)
        at = _time(record["at"])
        if digest is None or at is None:
            return Refused("malformed")
        if old is None:
            return Refused("unknown_grant")
        if old.state != ISSUED:
            return Refused("already_consumed")
        if at >= old.expires_at:
            return Refused("expired")
        if not hmac.compare_digest(digest, old.digest):
            return Refused("action_changed")
        grant = Grant(grant_id, old.card_id, old.digest, old.expires_at, CONSUMED)
    else:
        outcome = record["outcome"]
        if type(outcome) is not str or outcome not in (DONE, UNKNOWN_OUTCOME):
            return Refused("malformed")
        if old is None:
            return Refused("unknown_grant")
        if old.state == ISSUED:
            return Refused("not_consumed")
        if old.state != CONSUMED:
            return Refused("already_settled")
        grant = Grant(grant_id, old.card_id, old.digest, old.expires_at, outcome)
    return grant, _with(book, grant)


def issue(card_id, digest, status, expires_at, now, random_bytes, *, book):
    """Issued(grant, book, record) for an APPROVED, unexpired card not issued before; else Refused."""
    book = _book(book)
    now_f, exp_f = _time(now), _time(expires_at)
    if (book is None or _text(card_id, _CARD_ID) is None or _text(digest, _DIGEST) is None
            or type(status) is not str or now_f is None or exp_f is None
            or type(random_bytes) is not bytes
            or not MIN_RANDOM_BYTES <= len(random_bytes) <= MAX_RANDOM_BYTES):
        return Refused("malformed")
    if status != APPROVED:
        return Refused("not_approved")
    if now_f >= exp_f:
        return Refused("expired")
    if exp_f - now_f > MAX_TTL_SECONDS:
        return Refused("expiry_too_far")
    record = {"event": "issued", "grant_id": "grant-" + random_bytes.hex(),
              "card_id": card_id, "digest": digest, "expires_at": exp_f}
    done = _apply(book, record)
    if type(done) is Refused:
        return done
    return Issued(done[0], done[1], record)


def consume(grant_id, action_digest, now, *, book):
    """Consumed(grant, book, record) once for an issued, unexpired grant whose digest matches; else Refused."""
    book = _book(book)
    now_f = _time(now)
    if book is None or now_f is None:
        return Refused("malformed")
    record = {"event": "consumed", "grant_id": grant_id, "digest": action_digest, "at": now_f}
    done = _apply(book, record)
    if type(done) is Refused:
        return done
    return Consumed(done[0], done[1], record)


def settle(grant_id, receipt_ok, *, book):
    """Settled: a consumed grant becomes done (receipt seen) or unknown_outcome (none); else Refused."""
    book = _book(book)
    if book is None or type(receipt_ok) is not bool:
        return Refused("malformed")
    record = {"event": "settled", "grant_id": grant_id, "outcome": DONE if receipt_ok else UNKNOWN_OUTCOME}
    done = _apply(book, record)
    if type(done) is Refused:
        return done
    return Settled(done[0], done[1], record)


def can_retry(book, grant_id):
    """True only for a known grant still issued; consumed, done and unknown_outcome never retry (K95)."""
    book = _book(book)
    if book is None or _text(grant_id, _GRANT_ID) is None:
        return False
    grant = book.grants.get(grant_id)
    return grant is not None and grant.state == ISSUED


def rebuild(records):
    """The book from its own records in order; any bad record refuses the whole rebuild (fail closed)."""
    if type(records) not in (list, tuple) or len(records) > MAX_RECORDS:
        return Refused("malformed")
    book = EMPTY
    for record in records:
        done = _apply(book, record)
        if type(done) is Refused:
            return done
        book = done[1]
    return book
