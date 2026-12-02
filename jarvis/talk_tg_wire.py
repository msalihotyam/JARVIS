"""TGWIRE1C: the one place the service host's Telegram pieces are built (stage B, behind K24).

build(root, config, reader, keyed=, clock=) gives the host its phone pieces (client, inbox, delivery log,
allowed chat, redact) or Off(reason). On needs all three: config.telegram_live is True, config.telegram_chat
is an int in 1..2**52, and the Windows Credential Manager target "telegram-bot" gives a Token. Any other
case is Off with one ASCII reason word. The token is read once per build, held only inside the client's
getter, and never stored in a file, an attribute of this module, a repr or a log line.
build never raises and makes no network call itself: the client calls out only when the host's loops use it.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from jarvis import talk_redact, talk_tg_in, telegram_client, telegram_token

CHAT_MAX = 2**52
OFFSET_NAME = "telegram_offset.txt"
DELIVERY_NAME = "telegram_delivery.jsonl"
KEYS = ("client", "tg_inbox", "delivery_log", "chat_id", "redact")
_STORE_REASONS = ("not_windows", "read_error", "missing", "malformed")


@dataclass(frozen=True)
class Off:
    reason: str  # off | chat | failed | not_windows | read_error | missing | malformed


def chat_ok(value) -> bool:
    return type(value) is int and 1 <= value <= CHAT_MAX  # bool is not int here


class OffsetFile:
    """TgInbox's offset store: one small text file under talk/state, replaced atomically."""

    def __init__(self, path):
        self._path = Path(path)

    def load(self):
        try:
            return self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None  # first run: offset 0; any other read error raises and TgInbox takes nothing
        # a corrupt file is refused by telegram_offset.load_state, so TgInbox fails closed there too

    def save(self, text):
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
            return True
        except Exception:  # noqa: BLE001 - TgInbox keeps the update pending and retries the save later
            return False


def build(root, config, reader=None, *, keyed=None, clock=None, client=None):
    """The phone pieces as a dict with KEYS, or Off(reason); never raises.

    keyed(path) makes the raw keyed delivery log, clock.now() gives wall seconds; client(getter, chat) makes
    the client (default telegram_client.TelegramClient) so tests never reach the real transport."""
    try:
        return _build(root, config, reader, keyed, clock, client)
    except Exception:  # noqa: BLE001 - no exception text: it could carry anything
        return Off("failed")


def _build(root, config, reader, keyed, clock, client):
    if getattr(config, "telegram_live", None) is not True:
        return Off("off")  # the store is not read
    chat = getattr(config, "telegram_chat", None)
    if not chat_ok(chat):
        return Off("chat")
    if not callable(keyed) or not callable(getattr(clock, "now", None)):
        return Off("failed")
    got = telegram_token.read_token(reader)
    if type(got) is not telegram_token.Token:
        reason = getattr(got, "reason", None)
        return Off(reason if reason in _STORE_REASONS else "failed")
    make = telegram_client.TelegramClient if client is None else client
    tg = make(got.value, chat)  # the bound getter: the raw value is never held here
    if tg is None:
        return Off("failed")
    state = Path(root) / "talk" / "state"
    inbox = talk_tg_in.TgInbox(tg, OffsetFile(state / OFFSET_NAME), chat, clock, enabled=True,
                               results=(telegram_client.Ok, telegram_client.Refused, telegram_client.Failed))
    return {"client": tg, "tg_inbox": inbox, "delivery_log": keyed(state / DELIVERY_NAME), "chat_id": chat,
            "redact": talk_redact.redact}
