"""TALKTG1: Telegram text in for the PC talk core (receive only, default off).

TgInbox is a raw inbox port (take(limit) / ack(handle)) over one injected
Telegram client: plain text from the one allowed private chat becomes an item
{"id": "tg.<update_id>", "kind": "text", "text": ..., "handle": update_id};
every other update is consumed and counted by kind. The stored offset is
contiguous: it never passes a text update the core has not acked, so a lost
ack or a failed save brings the same item (same id) again and the core's keyed
log keeps it exactly once. MergedInbox puts the PC and Telegram raw ports
behind the one raw port talk_boundary.wrap takes. No network, no secrets, no
logging; counters carry kinds only, never message text. Nothing raises.

TGCARDIN1: with the decide, out and redact ports injected, a button press
"<card_id>:a|r" from the allowed user in the private chat becomes one request
{"id": "tg.<update_id>", "card_id", "choice", "origin": "phone"} to decide (the
core runs its source check: the phone decides plan class only) and gets one
answerCallbackQuery; only a real decision also gets one "(telefondan)" message.
Without the ports a press stays a plain "button" count. Nothing is retried.
TGCARDIN1FIX: each callback update_id is handled once per inbox (a held offset
refetches it as "button_repeat"); a callback id the outgoing builder refuses is
never decided; decide returns (verdict, title, secret) and the title is shown
only when secret is False (a bare (verdict, title) shows the held line).

TGMEDIAIN1: with the put port injected (the media queue's put), a voice note,
photo or document from the allowed user in the private chat (same sender rule
as text) is put under its update_id with the wire record as the descriptor
(captions inside it), then counted by kind and passed. A refused or raising put
holds the offset at that update (counted "media_held"), so the next take brings
it again and the queue's own update_id check keeps one entry. A put that can
never succeed (descriptor, update_id, too_long) is consumed as "media_refused"
instead, so one bad update cannot pin the offset. Without the port, media stays
a plain count.

TGMEDIAWORK1BFIX5: a queue that can no longer accept entries (file_full, or the
injected stuck() probe says it refuses every call) must not pin the offset
either: that media is consumed as "media_refused" and the notice port tells the
user once. With notice but no put (the queue never opened), allowed media is
consumed as "media_off" with the same one notice.
TGMEDIAWORK1BFIX6: a queue that opens but cannot write (read-only file, a hard
link or a directory swapped in while running) answers an unlatched write_failed
that the stuck() probe cannot see. Any held put except queue_full (flow control:
the worker drains it) counts toward a streak; MAX_FAILS failed puts in a row with
no accepted put between pass the media as "media_refused", told once. One
transient failure still holds.

V2TGSILENT1: nothing of the allowed user ends without a word. A forwarded text,
voice note or file is never his own word: no item, no put, one FORWARDED line.
An audio file, a video or a round video (the wire refuses the whole update) gets
one UNSUPPORTED line; nothing is put or downloaded. Each line goes out once per
update_id, through the notice port only, after the same chat and sender rules as
text. With wait set (seconds; None: off, as before), a photo or document without
a caption is not put at once: the next text of the chat becomes its caption (one
turn, the file first as sent) when it is at most CAPTION_MAX long; other media
after it, or wait seconds without a text, put it without one. While it waits the
offset stays at it ("media_wait"), so a restart loses nothing.

PK5TGIN1: whatever the allowed user sends after a waiting file (a refused kind, a
forwarded message, an unusable text) puts that file without a caption first, so
the next text is never joined to it. A text that became its own turn stays one
when a failed offset save brings it again.

PK6TGIN1: a text that comes after the wait of the file ran out is a new message,
also when the put of that file failed and it is still held: the file goes without
a caption and the text gets its own turn.
"""

from __future__ import annotations

import json

from jarvis import telegram_offset as off
from jarvis import telegram_wire as wire
from jarvis.talk_boundary import _ack_value

MAX_TEXT = 4096  # Telegram's own cap; 4001..4096 reach the core and are logged refused there
MAX_AGE = 86400  # process_batch wants one; lateness is not used here
MAX_LIMIT = 100  # getUpdates accepts 1..100
_BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_FORWARD = ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name",
            "forward_date", "is_automatic_forward", "sender_chat", "via_bot")
_KINDS = {wire.VoiceNote: "voice", wire.Photo: "photo", wire.Document: "document",
          wire.ButtonCallback: "button"}
_FINAL = frozenset({"descriptor", "update_id", "too_long"})  # put refusals a retry cannot change
_GONE = frozenset({"file_full"})  # the queue file only grows: no later put fits either
MAX_FAILS = 3  # failed puts in a row (one per take) before a non-sticky refusal stops holding the offset
FORWARDED = "İletilen mesajı kendi sözün saymıyorum; içeriğini soruyla birlikte gönder."
UNSUPPORTED = "Ses dosyası ve video alamıyorum; sesli not ya da yazı gönder."
_UNSUPPORTED = ("audio", "video", "video_note")  # message kinds the wire refuses whole
CAPTION_WAIT = 5  # seconds a file without a caption waits for the next text; the wiring passes it as wait
CAPTION_MAX = 1024  # Telegram's own caption cap: a longer text stays its own turn
GROUPS = 8  # forwarded albums remembered so each gets the FORWARDED line once
MEDIA_OFF = "Sesli not ve dosyalar şu an alınamıyor; yalnız metin işleniyor."
MAX_CALLBACK = 64  # Telegram's cap for callback data and the K30 cap for a callback query id
MAX_TITLE = 200
STALE = "Bu kart artık geçerli değil"
HELD = "[gizli içerik var; PC'de bak]"
_WORDS = {"approved": "Onaylandı", "rejected": "Reddedildi"}
_LETTERS = {"a": "approve", "r": "reject"}
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def _parse(data):
    """(card_id, choice) from "<card_id>:a" or "<card_id>:r", else None."""
    if type(data) is not str or not data.isascii() or len(data) > MAX_CALLBACK or data.count(":") != 1:
        return None
    card_id, letter = data.split(":")
    if not card_id or not set(card_id) <= _ID_CHARS or letter not in _LETTERS:
        return None
    return card_id, _LETTERS[letter]


class TgInbox:
    def __init__(self, client, offset_store, allowed_chat, clock, enabled=False, results=None,
                 decide=None, out=None, redact=None, put=None, stuck=None, notice=None, wait=None):
        self._client, self._store, self._chat, self._clock = client, offset_store, allowed_chat, clock
        # The client's (Ok, Refused, Failed) result types, injected by the wiring: this module neither
        # imports nor looks up the client module (it carries the network stack). Missing -> client_bad.
        ok = type(results) is tuple and len(results) == 3 and all(type(t) is type for t in results)
        self._ok, self._refused, self._failed = results if ok else (None, None, None)
        # A bad allowed_chat would refuse every text and pass it for good: stay off instead.
        self._enabled = enabled is True and type(allowed_chat) is int and allowed_chat > 0
        self._offset = None  # last stored offset; None until loaded
        self._fetched = []  # (update_id, is_text) of the last take, ascending
        self._pending = set()  # text update_ids of the last take not yet acked
        self._pressed = set()  # callback update_ids already handled (decided, stale or malformed)
        # Injected like results (the import guard keeps the builder and redactor modules out): the
        # core's decide port, the outgoing request builder, the redactor. Any one missing: off.
        ports = (decide, out, redact)
        self._ports = ports if all(callable(p) for p in ports) else None
        self._put = put if callable(put) else None  # the media queue's put; missing: media is counted only
        self._held = set()  # media update_ids of the last take whose put failed: the offset stops there
        self._stuck = stuck if callable(stuck) else None  # True: the queue refuses every call until reopened
        self._notice = notice if callable(notice) else None  # sends one line to the user
        self._told = False
        self._fails = 0  # failed puts since the last accepted one (queue_full not counted)
        self._said = set()  # update_ids that got their FORWARDED or UNSUPPORTED line
        # seconds a caption-less file waits for a text; anything but a finite number >= 0 is off
        self._wait = wait if type(wait) in (int, float) and 0 <= wait < float("inf") else None
        self._groups = []  # the last GROUPS album ids that got the FORWARDED line (memory only)
        self._got = None  # the entry the last accepted put gave back
        self._lone = None  # (update_id, record) of the caption-less file of this take still waiting
        self._seen = {}  # update_id -> clock second such a file was first held
        self._alone = set()  # update_ids of texts that came after a waiting file but became their own turn
        self.counts = {}

    def _count(self, kind):
        self.counts[kind] = self.counts.get(kind, 0) + 1

    def take(self, limit):
        """A list of items; [] when off or on any failure (counted)."""
        if not self._enabled:
            return []
        try:
            return self._take(limit)
        except Exception:
            self._count("internal")
            return []

    def _take(self, limit):
        if type(limit) is not int or limit < 1:
            self._count("bad_limit")
            return []
        offset = self._load()
        if offset is None:
            return []
        self._pressed = {uid for uid in self._pressed if uid >= offset}  # Telegram never resends below it
        self._said = {uid for uid in self._said if uid >= offset}
        self._seen = {uid: at for uid, at in self._seen.items() if uid >= offset}
        self._alone = {uid for uid in self._alone if uid >= offset}
        now = self._clock.now()
        if type(now) is float and now - now == 0:  # finite float seconds, as the raw clock allows
            now = int(now)
        if type(now) is not int:
            self._count("clock_bad")
            return []
        batch = self._fetch(offset, min(limit, MAX_LIMIT))
        if batch is None:
            return []
        res = off.process_batch(batch, offset, now=now, max_age=MAX_AGE)
        if isinstance(res, off.Refusal):
            self._count("batch_refused")
            return []
        for _ in res.refused:
            self._count("bad_update_id")
        self._fetched, self._pending, self._held, items = [], set(), set(), []
        self._lone = None
        for handled in res.updates:
            uid = handled.update_id
            kind, text = self._classify(handled.update)
            if text is not None and self._lone is not None:
                kind, text = self._join(uid, text, now)
            self._count(kind)
            if kind == "media_held":
                self._held.add(uid)
            self._fetched.append((uid, text is not None))
            if text is not None:
                self._pending.add(uid)
                items.append({"id": "tg.%d" % uid, "kind": "text", "text": text, "handle": uid})
        if self._lone is not None:  # no text came after it in this batch
            first = self._seen.setdefault(self._lone[0], now)
            if self._open(first, now):
                self._held.add(self._lone[0])  # the offset stays: the next take brings it again
                self._lone = None
            else:
                self._flush()
        self._advance()  # passes a leading run of non-text updates
        return items

    def _open(self, first, now):
        """True while a file first held at second first still waits for its words; a clock gone back ends it."""
        return 0 <= now - first < self._wait

    def _flush(self):
        """Put the waiting file without a caption; counted by its own kind."""
        if self._lone is None:
            return
        (uid, rec), self._lone = self._lone, None
        kind = self._queue(uid, rec)
        self._count(kind)
        if kind == "media_held":
            self._held.add(uid)

    def _join(self, uid, text, now):
        """(kind, text) of a text that follows the waiting file: its caption, or its own turn."""
        # A text handed out before stays a turn when a failed offset save brings it again: as a caption too
        # it would reach the core twice. The same for one that came too late, whatever the clock says then.
        first = self._seen.get(self._lone[0])  # None: the file came in this very poll, or its caption is settled
        if first is not None and not self._open(first, now):
            self._alone.add(uid)
        if len(text) > CAPTION_MAX or uid in self._alone:
            self._flush()
            return "text", text
        (file, rec), self._lone = self._lone, None
        self._got = None
        kind = self._queue(file, type(rec)(**{n: text if n == "caption" else getattr(rec, n)
                                           for n, f in rec.__dataclass_fields__.items() if f.init}))
        self._count(kind)
        if kind == "media_held":
            self._held.add(file)  # both come again: the text is still the file's caption then,
            self._seen.pop(file, None)  # however long the queue cannot write
            return "caption", None
        # Used as the caption only when the entry the queue gave back holds it: a file that was queued
        # before (a refetch under a held offset, a restart) keeps its old caption and drops this one.
        kept = getattr(getattr(self._got, "descriptor", None), "caption", None)
        if kind == _KINDS[type(rec)] and type(kept) is str and kept == text:
            self._seen.pop(file, None)  # settled: an older unanswered text may bring both again after the wait
            return "caption", None
        self._alone.add(uid)
        return "text", text  # refused for good, or queued without these words: they still get their turn

    def _load(self):
        if self._offset is None:
            try:
                text = self._store.load()
            except Exception:
                self._count("store_load_failed")
                return None
            got = 0 if text is None else off.load_state(text)
            if isinstance(got, off.Refusal):
                self._count("offset_bad")
                return None
            self._offset = got
        return self._offset

    def _fetch(self, offset, limit):
        try:
            got = self._client.call("getUpdates", {"offset": offset, "limit": limit, "timeout": 0})
        except Exception:
            self._count("client_raised")
            return None
        if self._ok is not None and type(got) is self._ok and type(got.value) is list:
            return got.value
        if self._refused is not None and type(got) is self._refused:
            self._count("client_refused")
        elif self._failed is not None and type(got) is self._failed:
            self._count("client_failed")
        else:
            self._count("client_bad")
        return None

    def _classify(self, update):
        """(kind, text) where text is None unless the update is an item."""
        try:
            rec = wire.parse_update(json.dumps(update).encode("utf-8"), {self._chat})
        except Exception:
            return "invalid_json", None
        if isinstance(rec, wire.Refusal):
            edited = rec is wire.Refusal.INVALID_UPDATE and "edited_message" in update
            if self._own(update):
                self._flush()  # the user sent something else after the file: the next text is no caption of it
            mine = self._dropped(update)
            if mine == "forwarded":
                self._forward(update)
            elif mine is not None:
                self._say(update["update_id"], UNSUPPORTED)
            if mine is not None:
                return rec.value, None  # the count stays the wire's own
            return ("edited" if edited else rec.value), None
        if type(rec) is wire.ButtonCallback and self._ports is not None:
            uid = update["update_id"]
            if uid in self._pressed:  # a held offset brings it again: no second decide or answer
                return "button_repeat", None
            self._pressed.add(uid)  # before _press, so a raise is not retried either
            try:
                return self._press(update, rec), None
            except Exception:
                return "button_internal", None
        media = type(rec) in (wire.VoiceNote, wire.Photo, wire.Document) and (
            self._put is not None or self._notice is not None)
        if type(rec) is not wire.TextMessage and not media:
            return _KINDS.get(type(rec), "unknown"), None
        msg = update["message"]
        sender, text = msg.get("from"), getattr(rec, "text", None)
        if msg["chat"].get("type") != "private":
            return "group", None
        if type(sender) is not dict or sender.get("is_bot") is not False:
            return "bot", None
        if type(sender.get("id")) is not int or sender["id"] != rec.chat_id:
            return "sender", None
        if any(key in msg for key in _FORWARD):
            self._flush()
            self._forward(update)
            return "forwarded", None
        if media:
            self._flush()  # an earlier waiting file goes first: the send order is kept
            # an album file never waits for a caption: its album's turn waits for the files instead
            bare = type(rec) in (wire.Photo, wire.Document) and not rec.caption and rec.media_group_id is None
            if bare and self._wait is not None and self._put is not None:
                self._lone = (update["update_id"], rec)
                return "media_wait", None
            return self._queue(update["update_id"], rec), None
        bad = ("too_long" if len(text) > MAX_TEXT else "nul" if "\x00" in text
               else "bidi" if any(ch in _BIDI for ch in text) else "" if text.strip() else "empty")
        if bad:
            self._flush()
            return bad, None
        return "text", text

    def _own(self, update):
        """True for a new message of the allowed user in the private chat, whatever it holds."""
        msg = update.get("message")
        if type(msg) is not dict:
            return False
        chat, sender = msg.get("chat"), msg.get("from")
        if type(chat) is not dict or type(chat.get("id")) is not int or chat["id"] != self._chat:
            return False
        if chat.get("type") != "private":
            return False
        if type(sender) is not dict or sender.get("is_bot") is not False:
            return False
        return type(sender.get("id")) is int and sender["id"] == self._chat

    def _dropped(self, update):
        """ "forwarded" or "unsupported" for an audio, video or round video of the allowed user, else None."""
        if not self._own(update):
            return None
        msg = update["message"]
        if not any(key in msg for key in _UNSUPPORTED):
            return None
        return "forwarded" if any(key in msg for key in _FORWARD) else "unsupported"

    def _forward(self, update):
        """The FORWARDED line: once per update, and once per album (media_group_id) while it is remembered."""
        gid = update["message"].get("media_group_id")
        if type(gid) is not str or not 0 < len(gid) <= wire.GROUP_ID_MAX or not (gid.isascii() and gid.isdigit()):
            gid = None  # the wire's rule: anything else is no group
        if gid is not None and gid in self._groups:
            return
        self._say(update["update_id"], FORWARDED)
        if gid is not None:
            self._groups = (self._groups + [gid])[-GROUPS:]

    def _say(self, uid, line):
        """One line for one update, once per inbox; a failing send is counted and not retried."""
        if self._notice is None or uid in self._said:
            return
        self._said.add(uid)
        try:
            self._notice(line)
        except Exception:
            self._count("notice_failed")

    def _queue(self, uid, rec):
        """Put one media record: its kind when queued (or already there), else held or refused.

        After a held put the later media of the batch are held unput, so none is queued past it."""
        if self._put is None:
            self._tell()
            return "media_off"
        if self._held:
            return "media_held"
        reason, gone = None, False
        try:
            got = self._put(uid, rec)
            if type(getattr(got, "update_id", None)) is int and got.update_id == uid:
                self._fails, self._got = 0, got
                return _KINDS[type(rec)]
            reason = getattr(got, "reason", None)
            if type(reason) is str:
                if reason in _FINAL:
                    return "media_refused"
                gone = reason in _GONE or (self._stuck is not None and self._stuck() is True)
        except Exception:
            pass
        if not gone and reason != "queue_full":
            self._fails += 1
            gone = self._fails >= MAX_FAILS
        if gone:
            self._tell()
            return "media_refused"
        return "media_held"

    def _tell(self):
        """The media-off line, once per inbox; a failing send is counted and not retried."""
        if self._told or self._notice is None:
            return
        self._told = True
        try:
            self._notice(MEDIA_OFF)
        except Exception:
            self._count("notice_failed")

    def _press(self, update, rec):
        """One button press: at most one decide call, one answer, and a message only on a decision."""
        query = update["callback_query"]
        sender = query.get("from")
        if query["message"]["chat"].get("type") != "private":
            return "button_group"
        if type(sender) is not dict or sender.get("is_bot") is not False:
            return "button_bot"
        if type(sender.get("id")) is not int or sender["id"] != rec.chat_id:
            return "button_sender"
        cid = rec.callback_id
        if self._build(STALE, kind="answer", callback_query_id=cid) is None:
            return "button_bad_id"  # the builder's full id rule: what it refuses is never decided
        press, got = _parse(rec.data), None
        if press is not None:
            try:
                got = self._ports[0]({"id": "tg.%d" % update["update_id"], "card_id": press[0],
                                      "choice": press[1], "origin": "phone"})
            except Exception:
                got = None
        # Only (verdict, title) or (verdict, title, secret: bool) is a decision; anything else
        # (refused, a replayed id) is stale. The title is shown only when secret is exactly False.
        real = type(got) is tuple and len(got) in (2, 3) and type(got[0]) is str and got[0] in _WORDS \
            and type(got[1]) is str and (len(got) == 2 or type(got[2]) is bool)
        word = _WORDS[got[0]] if real else STALE
        self._call(self._build(word, kind="answer", callback_query_id=cid), "answer")
        if not real:
            return "button_stale" if press is not None else "button_bad_data"
        head = word + " (telefondan): "
        shown = self._title(got[1]) if len(got) == 3 and got[2] is False else HELD
        req = self._build(head + shown, kind="text") or self._build(head + HELD, kind="text")
        self._call(req, "message")
        return "button_" + got[0]

    def _title(self, title):
        """The title redacted first, then cleaned and clipped; the held line when flagged or unsure."""
        try:
            clean = self._ports[2](title).flagged is False
        except Exception:
            clean = False
        if not clean:
            return HELD
        line = "".join(ch if ch.isprintable() and ch not in _BIDI else " " for ch in title)
        return line.strip()[:MAX_TITLE] or HELD

    def _build(self, text, **fields):
        """(method, body) from the injected builder, or None when it refuses."""
        try:
            req = self._ports[1](dict(fields, chat_id=self._chat, text=text), self._chat)
            return req.method, req.body
        except Exception:
            return None

    def _call(self, req, kind):
        """Send once; a refusal or failure is counted and never retried."""
        if req is None:
            self._count(kind + "_refused")
            return
        try:
            got = self._client.call(*req)
        except Exception:
            got = None
        if self._ok is None or type(got) is not self._ok:
            self._count(kind + "_failed")

    def ack(self, handle):
        """True when the offset was stored; never raises."""
        if not self._enabled:
            return False
        try:
            uid = handle
            if type(handle) is str and handle.startswith("tg.") and handle[3:].isascii() \
                    and handle[3:].isdigit():
                uid = int(handle[3:])
            if type(uid) is not int or uid not in self._pending:
                self._count("bad_ack")
                return False
            self._pending.discard(uid)
            return self._advance()
        except Exception:
            self._count("internal")
            return False

    def _advance(self):
        """Store 1 + the highest fetched id with nothing pending at or below it."""
        new = self._offset
        for uid, is_text in self._fetched:
            if uid in self._held or (is_text and uid in self._pending):
                break
            new = uid + 1
        if new == self._offset:
            return False
        try:
            text = off.dump_state(new)
            ok = not isinstance(text, off.Refusal) and self._store.save(text) is not False
        except Exception:
            ok = False
        if not ok:
            self._count("store_failed")  # offset kept: the next take brings the item again
            return False
        self._offset = new
        return True


class MergedInbox:
    """One raw port over the PC and Telegram raw ports; ack goes back to the source."""

    def __init__(self, pc_raw, tg_raw):
        self._src = (pc_raw, tg_raw)
        self._first = 0  # alternates so a limit of 1 starves neither source
        self._routes = []  # (ack value as handed out, source index, value for the source)
        self.counts = {}

    def _count(self, kind):
        self.counts[kind] = self.counts.get(kind, 0) + 1

    def take(self, limit):
        """A list of at most limit raw items; a failing source gives nothing."""
        self._routes = []  # PcInbox forgets its handles on every take too
        if type(limit) is not int or limit < 1:
            return []
        order = (self._first, 1 - self._first)
        self._first = 1 - self._first
        out = []
        for index, share in zip(order, ((limit + 1) // 2, limit // 2)):
            for raw in self._take(index, share):
                fwd = _ack_value(raw)
                if index == 0:
                    raw = self._escape(raw)
                self._routes.append((_ack_value(raw), index, fwd))
                out.append(raw)
        return out

    def _escape(self, raw):
        """A PC id of tg.<dots><digits> gets one more dot: tg.<digits> stays Telegram's.

        Always on, so a PC item keeps one log key whether Telegram is on or off. A 128-char one
        becomes 129 and fails ID_RE (refused): no one-to-one map exists inside ID_RE. Retry text
        is left as is: it names a turn by its log id (the view's id), which is already escaped.
        """
        try:
            value = raw.get("id") if type(raw) is dict else None
        except Exception:  # a key whose __eq__ raises: the boundary refuses the item
            return raw
        rest = value[3:].lstrip(".") if type(value) is str and value.startswith("tg.") else ""
        if not (rest.isascii() and rest.isdigit()):  # Telegram ids are exactly "tg." + ascii digits
            return raw
        self._count("pc_tg_id" if len(value) < 128 else "pc_tg_too_long")
        return dict(raw, id="tg.." + value[3:])

    def _take(self, index, share):
        if share < 1:
            return []
        try:
            got = self._src[index].take(share)
        except Exception:
            got = None
        if type(got) is not list:
            self._count(("pc", "tg")[index] + "_failed")
            return []
        return got[:share]

    def ack(self, value):
        """The source's answer, or False; never raises."""
        for pos, (key, index, fwd) in enumerate(self._routes):
            if key is value:
                del self._routes[pos]
                try:
                    return self._src[index].ack(fwd)
                except Exception:
                    self._count(("pc", "tg")[index] + "_ack_failed")
                    return False
        self._count("bad_ack")
        return False
