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
    """
    event, key = outcome_event(outcome), key_for(built_request, workdir, trusted)
    if event is None or key is None or type(promote_store.record(conn, key, event, ts)) is not int:
        return False
    return promote_store.should_ask(conn, key)
