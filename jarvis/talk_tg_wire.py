"""TGWIRE1C: the one place the service host's Telegram pieces are built (stage B, behind K24).

build(root, config, reader, keyed=, clock=) gives the host its phone pieces (client, inbox, delivery log,
allowed chat, redact) or Off(reason). On needs all three: config.telegram_live is True, config.telegram_chat
is an int in 1..2**52, and the Windows Credential Manager target "telegram-bot" gives a Token. Any other
case is Off with one ASCII reason word. The token is read once per build, held only inside the client's
getter, and never stored in a file, an attribute of this module, a repr or a log line.
build never raises and makes no network call itself: the client calls out only when the host's loops use it.

TGWIRE1CFIX: the inbox fetches on its own thread (Background), so a slow or hung getUpdates never delays
PC items or stop(); Gate refuses every send once the host halts; OffsetFile never follows a temp name.

TGCARDOUT1: step() is the phone copy with approval cards (ADR K1-K3). cards(reply_key) gives the reply's
cards as a list of dicts {card_id, card_class, title, secret}; card_class is the resolved class. Only the first
card whose class is exactly "plan" (with a short ASCII id) gets Onayla/Reddet; every other card is one line
"Onay PC'de: <title>". A secret card, a non-dict card or a port that fails makes the copy HELD_LINE alone.
The copy is still sent at most once by talk_tg_out (its attempt record); the buttons ride on that send.
"""
from __future__ import annotations

import os
import re
import stat
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from jarvis import talk_boundary as tb
from jarvis import talk_redact, talk_tg_in, talk_tg_out, telegram_client, telegram_offset, telegram_token
from jarvis.telegram_out import MAX_CALLBACK_BYTES, Request, build_request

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
    """TgInbox's offset store: one small regular text file under talk/state, replaced atomically."""

    def __init__(self, path):
        self._path = Path(path)
        self._lock = threading.Lock()  # held over the whole write, so close() waits out a save in flight
        self._closed = False

    def load(self):
        """The text, None when there is no file; raises on a non-regular or oversized file (TgInbox takes nothing)."""
        try:
            if not stat.S_ISREG(os.lstat(self._path).st_mode):
                raise OSError("offset file is not a regular file")
        except FileNotFoundError:
            return None  # first run: offset 0
        with open(self._path, encoding="utf-8") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):  # swapped between lstat and open
                raise OSError("offset file is not a regular file")
            text = f.read(telegram_offset.MAX_STATE_CHARS + 1)
        if len(text) > telegram_offset.MAX_STATE_CHARS:
            raise ValueError("offset file too long")
        return text  # a corrupt text is refused by telegram_offset.load_state

    def save(self, text):
        with self._lock:
            if self._closed:
                return False  # a fetch finishing after stop() writes nothing
            tmp = None
            try:
                fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name + ".", suffix=".tmp")
                try:
                    f = os.fdopen(fd, "w", encoding="utf-8")
                except BaseException:
                    os.close(fd)
                    raise
                with f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self._path)
                return True
            except Exception:  # noqa: BLE001 - TgInbox keeps the update pending and retries the save later
                if tmp is not None:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass  # already replaced or never made
                return False

    def close(self):
        with self._lock:
            self._closed = True


class Background:
    """TgInbox behind one fetch thread: take() never waits on the client.

    take starts at most one fetch (no loop) and hands out a finished fetch's items on a later take; ack
    reaches the inner inbox only between that take and the next one, as MergedInbox routes acks per take."""

    def __init__(self, inner, store):
        self.inner, self._store = inner, store
        self._mutex = threading.Lock()
        self._thread = self._ready = None
        self._closed = False

    @property
    def counts(self):
        return self.inner.counts

    def take(self, limit):
        with self._mutex:
            if self._closed:
                return []
            if self._ready is not None:
                got, self._ready = self._ready, None
                return got
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._fetch, args=(limit,), name="tg-fetch", daemon=True)
                self._thread.start()
            return []

    def _fetch(self, limit):
        try:
            got = self.inner.take(limit)
        except Exception:  # noqa: BLE001 - TgInbox counts its own failures; nothing to hand out
            got = []
        with self._mutex:
            if not self._closed and type(got) is list and got:
                self._ready = got

    def ack(self, handle):
        with self._mutex:
            return False if self._closed else self.inner.ack(handle)

    def close(self):
        """No item and no offset write after this returns; a fetch still in the client is left to finish."""
        with self._mutex:
            self._closed, self._ready = True, None
        self._store.close()


class Gate:
    """The client or delivery log as the phone sender sees it: once halt is set nothing more leaves.

    A halted log append answers None ("unknown" to talk_tg_out), so the step ends before an attempt record
    and queued replies stay unsent for the next start; a halted call is Refused for the window after one."""

    def __init__(self, inner, halt):
        self.inner, self._halt = inner, halt

    def call(self, method, body):
        if self._halt.is_set():
            return telegram_client.Refused("stopped")
        return self.inner.call(method, body)

    def read(self):
        return self.inner.read()

    def append(self, key, record):
        return None if self._halt.is_set() else self.inner.append(key, record)


PLAN = "plan"
PC_LINE = "Onay PC'de: "
NO_TITLE = "(başlıksız)"
_TITLE_MAX = 200
_CARD_ID_RE = re.compile(r"[A-Za-z0-9_-]+")  # no colon, dot or slash: callback data cannot form a token or URL


class _Held(Exception):
    """A card we cannot read safely: the whole copy is held."""


def step(reply_lines, delivery_log, client, clock, settings, *, redact=None, cards=None):
    """talk_tg_out.step with approval cards; cards=None is talk_tg_out.step unchanged. Never raises."""
    try:
        # Disabled or bad settings touch no port, the cards port included.
        if cards is None or not callable(redact) or type(talk_tg_out._settings(settings)) is talk_tg_out.Refusal:
            return talk_tg_out.step(reply_lines, delivery_log, client, clock, settings, redact=redact)
        lines, markups = _with_cards(reply_lines, cards, redact)
        port = _Buttons(delivery_log, client, markups)
        return talk_tg_out.step(lines, port, port, clock, settings, redact=redact)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:
        return talk_tg_out.Refusal("internal_error")


def _with_cards(reply_lines, cards, redact):
    """(reply lines with card lines added, {reply key: reply_markup}); a non-sequence passes through."""
    if type(reply_lines) not in (list, tuple):
        return reply_lines, {}
    out, markups, seen = [], {}, set()
    for raw in reply_lines:
        if type(raw) is tb.LogLine:
            raw = {"key": raw.key, "kind": raw.kind, "text": raw.text, "time": raw.time}
        line = tb._line(raw)
        if line is None or line.kind not in tb.REPLY_KINDS or line.key in seen:
            out.append(raw)
            continue
        seen.add(line.key)  # talk_tg_out keeps the first reply-kind line per key: only that one may get cards
        if line.kind != "reply":
            out.append(raw)
            continue
        # shortcut: cards port called for every reply in the log each step, filter by delivery records if the port gets costly
        try:
            text, markup = _card_copy(line.text, _call(lambda: cards(line.key)), redact)
        except Exception:  # _Held, or a card that broke while read: the copy is held, never sent bare
            text, markup = talk_tg_out.HELD_LINE, None
        new = {"key": line.key, "kind": line.kind, "text": text, "time": line.time}
        if tb._line(new) is None:  # too long with the card lines: the plain copy, no buttons
            new, markup = raw, None
        out.append(new)
        if markup is not None:
            markups[line.key] = markup
    return out, markups


def _card_copy(text, got, redact):
    """(copy text, reply_markup or None) for one reply; raises _Held when the cards cannot be trusted."""
    if type(got) not in (list, tuple) or not all(type(card) is dict for card in got):
        raise _Held
    if any(card.get("secret") is not None and card.get("secret") is not False for card in got):
        raise _Held
    markup, lines = None, []
    for card in got:
        card_id = card.get("card_id")
        if (markup is None and type(card.get("card_class")) is str and card.get("card_class") == PLAN
                and type(card_id) is str and card_id.isascii() and _CARD_ID_RE.fullmatch(card_id)
                and len(card_id) + 2 <= MAX_CALLBACK_BYTES):
            markup = {"inline_keyboard": [[{"text": "Onayla", "callback_data": card_id + ":a"},
                                           {"text": "Reddet", "callback_data": card_id + ":r"}]]}
        else:
            lines.append(PC_LINE + _title(card.get("title"), redact))
    return "\n".join([text, *lines]), markup


def _title(title, redact):
    """One redacted line, HELD_LINE when the filter flags it or it would not pass the link scan."""
    if type(title) is not str:
        return NO_TITLE
    # Controls/format chars (NUL, bidi) become spaces: the line must stay a valid one-line log text.
    flat = " ".join("".join(c if c.isprintable() else " " for c in title[:4 * _TITLE_MAX]).split())[:_TITLE_MAX]
    if not flat:
        return NO_TITLE
    got = _call(lambda: redact(flat))
    clean = getattr(got, "text", None) if getattr(got, "flagged", None) is False else None
    if type(clean) is not str or not clean.strip():
        return talk_tg_out.HELD_LINE
    probe = build_request({"chat_id": 1, "kind": "text", "text": clean}, 1)
    return clean if type(probe) is Request else talk_tg_out.HELD_LINE


def _call(fn):
    try:
        return fn()
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:
        return None


class _Buttons:
    """Delivery log and client in one: the first sendMessage after "attempt:<key>" carries that key's buttons.

    One send in, one send out, so the at-most-once count of talk_tg_out is untouched."""

    def __init__(self, log, client, markups):
        self._log, self._client, self._markups, self._next = log, client, markups, None

    def read(self):
        return self._log.read()

    def append(self, key, record):
        got = self._log.append(key, record)
        attempt = type(key) is str and key.startswith("attempt:") and got == "ok"
        self._next = self._markups.get(key[len("attempt:"):]) if attempt else None
        return got

    def call(self, method, body):
        markup, self._next = self._next, None
        if markup is not None and method == "sendMessage" and type(body) is dict \
                and body.get("text") != talk_tg_out.HELD_LINE:  # a held copy never carries buttons
            body = {**body, "reply_markup": markup}
        return self._client.call(method, body)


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
    store = OffsetFile(state / OFFSET_NAME)
    inbox = talk_tg_in.TgInbox(tg, store, chat, clock, enabled=True,
                               results=(telegram_client.Ok, telegram_client.Refused, telegram_client.Failed))
    return {"client": tg, "tg_inbox": Background(inbox, store), "delivery_log": keyed(state / DELIVERY_NAME),
            "chat_id": chat, "redact": talk_redact.redact}
