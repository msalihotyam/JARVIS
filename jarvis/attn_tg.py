# pyright: strict
"""Attention ladder, Telegram step (E3TG1, design decision C11): send ONE alert.

An urgent alert (A) is audible, an important one (B) is silent; no other tier is
sent here. A Dora alert leaves the machine as one fixed sentence, whatever its
text says. The exact text that would go out must pass the injected redactor
first: no redactor, a flag or any doubt means nothing is sent.

At most one attempt per alert: ``store.claim(alert_id, "telegram")`` must record
the attempt in one atomic step and answer True before the transport is called.
The claim is released only when the transport says that nothing was delivered; a
timeout, a broken answer or an exception keeps it, because the message may have
reached the phone.

The only mode is "shadow": every check runs, then the answer says what would be
sent, and neither the store nor the transport is touched. Everything is
injected; nothing here opens a file or a socket or writes a log. Bad input gives
a ``Refusal`` with a fixed ASCII reason that never echoes the input.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from jarvis import telegram_out

CHANNEL = "telegram"  # the channel name of the ladder plan
# Sending is opened only after Salih answers S1-S4 of build/reports/V2GAPE3.md.
MODES: tuple[str, ...] = ("shadow",)
TIERS = ("A", "B")  # C and D never go to Telegram
DORA_TEXT = "Dora'da karar bekleyen bir iş var"  # C11, word for word
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")  # as in the ladder plan

REASONS = {
    "bad_mode": "mode must be shadow",
    "bad_alert": "alert is not an Alert",
    "bad_id": "alert id must be 1-128 letters, digits or _ . : -",
    "bad_tier": "tier must be A or B",
    "bad_dora": "dora must be true or false",
    "not_buildable": "the message could not be built; see detail",
    "no_redactor": "no redactor was given",
    "not_clean": "the redactor did not call the text clean",
    "no_store": "the store must have claim and release",
    "no_transport": "no transport was given",
    "already_claimed": "this alert was already tried on Telegram",
    "claim_failed": "the attempt could not be recorded",
    "internal": "the alert could not be sent",
}


@dataclass(frozen=True)
class Refusal:
    """Nothing was sent by this call."""
    reason: str
    detail: str = ""  # reason code of the message builder, never input

    @property
    def message(self) -> str:
        return REASONS.get(self.reason, REASONS["internal"])


@dataclass(frozen=True)
class Alert:
    """One alert; ``dora`` marks work whose content must stay on this machine."""
    id: str
    tier: str
    text: str
    dora: bool


@dataclass(frozen=True)
class Outcome:
    """shadow = would be sent; sent; not_sent = surely not delivered; unknown = may be delivered."""
    state: str
    silent: bool
    claimed: bool  # True = the attempt stands and this alert is not sent again


class _Refuse(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def send_alert(alert: object, chat_id: object, redact: object, store: object, send: object,
               mode: object = "shadow") -> Outcome | Refusal:
    """Send ``alert`` to ``chat_id`` once.

    ``redact(text)`` answers with ``flagged`` and ``text``; ``send(method, body)``
    answers with the Telegram client's result.
    """
    try:
        return _send(alert, chat_id, redact, store, send, mode)
    except _Refuse as stop:
        return Refusal(stop.reason, stop.detail)
    except Exception:  # hostile objects included; nothing after the claim gets here
        return Refusal("internal")


def _send(alert: object, chat_id: object, redact: object, store: object, send: object,
          mode: object) -> Outcome:
    if type(mode) is not str or mode not in MODES:
        raise _Refuse("bad_mode")
    alert_id, silent, text = _checked(alert)
    built = telegram_out.build_request(
        {"chat_id": chat_id, "kind": "text", "text": text, "silent": silent}, chat_id)
    if isinstance(built, telegram_out.Refusal):
        raise _Refuse("not_buildable", built.reason)
    body = cast("dict[str, object]", built.body)
    if not callable(redact):
        raise _Refuse("no_redactor")
    if not _clean(redact, body["text"]):
        raise _Refuse("not_clean")
    if mode == "shadow":
        return Outcome("shadow", silent, claimed=False)

    claim, release = getattr(store, "claim", None), getattr(store, "release", None)
    if not callable(claim) or not callable(release):
        raise _Refuse("no_store")
    if not callable(send):
        raise _Refuse("no_transport")
    claimed = _call(lambda: claim(alert_id, CHANNEL))
    if claimed is False:
        raise _Refuse("already_claimed")
    if claimed is not True:  # raised or unclear: it may be recorded, so it is not released
        raise _Refuse("claim_failed")
    state = _state(_call(lambda: send(built.method, body)))
    if state != "not_sent":
        return Outcome(state, silent, claimed=True)
    released = _call(lambda: release(alert_id, CHANNEL)) is True
    return Outcome(state, silent, claimed=not released)


def _checked(raw: object) -> tuple[str, bool, object]:
    """Id, silent flag and outgoing text; each field is read once."""
    if type(raw) is not Alert:
        raise _Refuse("bad_alert")
    alert_id, tier, dora = cast("tuple[object, ...]", (raw.id, raw.tier, raw.dora))
    if type(alert_id) is not str or not _ID.fullmatch(alert_id):
        raise _Refuse("bad_id")
    if type(tier) is not str or tier not in TIERS:
        raise _Refuse("bad_tier")
    if type(dora) is not bool:
        raise _Refuse("bad_dora")
    return alert_id, tier != "A", DORA_TEXT if dora else raw.text


def _call(act: Callable[[], object]) -> Any:
    """The answer, or None when it raised. KeyboardInterrupt and SystemExit pass through."""
    try:
        return act()
    except Exception:
        return None


def _clean(redact: Callable[..., Any], text: object) -> bool:
    """Clean = not flagged AND handed back unchanged (a masked text is not clean)."""
    def ask() -> bool:
        got = redact(text)
        return got.flagged is False and type(got.text) is str and got.text == text
    return _call(ask) is True


def _state(got: Any) -> str:
    """Class names of the Telegram client's results; only a sure "no" is not_sent."""
    name = type(got).__name__
    if name == "Ok":
        return "sent"
    if name == "Refused":  # stopped before the network
        return "not_sent"
    if name == "Failed" and _call(lambda: _rejected(got.kind, got.status)) is True:
        return "not_sent"
    return "unknown"


def _rejected(kind: object, status: object) -> bool:
    """Telegram itself said no (4xx). A 5xx may come after the message was accepted."""
    return kind == "http_status" and type(status) is int and 400 <= status < 500
