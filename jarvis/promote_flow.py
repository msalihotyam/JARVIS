"""PROMOTE1B0: pure adapter between a typed operation run and jarvis.promote_store (K184/K190).

outcome_event() maps a run outcome to a store event, key_for() gives the store key of a request
typed_ops.build accepted, note() records the event and answers "ask the operator now?".
It never promotes: the promotion is written only by the later wiring slice, on the operator's yes.

No I/O besides the caller's sqlite connection; the caller passes ts (no clock). No function raises.
"""

from __future__ import annotations

from jarvis import promote_store, typed_ops

_EVENT = {"approved_ok": "approved_ok", "approved_failed": "approved_failed", "rejected": "rejected"}


def outcome_event(outcome) -> str | None:
    """The promote_store event of a typed-op outcome; None for any other value."""
    return _EVENT.get(outcome) if type(outcome) is str else None


def key_for(built_request, workdir, trusted) -> str | None:
    """typed_ops.shape_key of a request typed_ops.build accepts; None for a refused request or raw text."""
    key = typed_ops.shape_key(built_request, workdir, trusted)
    return key if promote_store.is_typed_key(key) else None


def note(conn, built_request, workdir, trusted, outcome, ts) -> bool:
    """Record the outcome under the request's key; True exactly when a promotion must be asked now.

    False when the outcome or key is unusable (nothing is written) or the store refuses the row.
    The ask is decided as of the row this call wrote (every approved_ok row from the Nth of the streak
    on is due), so a later row of another writer on the same db cannot steal it and an earlier row
    cannot fire it. Whether a question is already open is the caller's rule (one pending at a time).
    """
    event, key = outcome_event(outcome), key_for(built_request, workdir, trusted)
    if event is None or key is None:
        return False
    row_id = promote_store.record(conn, key, event, ts)
    return type(row_id) is int and _ask_at(conn, key, row_id)


# approved_ok rows up to our row, inside the key's current streak (after its latest reset row, whoever wrote it)
_STREAK_UP_TO = (
    "SELECT COUNT(*) FROM cmd_shape_events WHERE shape_key = ? AND event = 'approved_ok' AND id <= ? AND id > "
    "COALESCE((SELECT MAX(id) FROM cmd_shape_events WHERE shape_key = ? "
    "AND event IN ('revoked', 'rejected', 'approved_failed')), 0)"
)


def _ask_at(conn, key, row_id) -> bool:
    """True when our row is the Nth or later approved_ok of a streak still unbroken and the key is not promoted."""
    try:
        count = conn.execute(_STREAK_UP_TO, (key, row_id, key)).fetchone()[0]  # a caller's row_factory may refuse [0]
    except Exception:
        return False
    return type(count) is int and count >= promote_store.N and not promote_store.is_promoted(conn, key)
