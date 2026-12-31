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

TGCARDOUT1FIX: a title is redacted whole before it is cleaned or clipped; the cards list and each card are
copied once before any check; only private rows built from checked lines are forwarded; resend() is the same
card check around talk_tg_out.resend; an over-long reply is clipped (after a whole-text redact) so the PC
lines stay; only the first plan card may get buttons, whether its id is valid or not.

TGMEDIAWORK1B: _build makes ONE MediaQueue (talk/state/telegram_media.jsonl) and hands that instance to
TgInbox (put) and to the media worker; the tg_inbox slot is a two-source composite (the Telegram text inbox
first, the finished media second) whose close() stops the worker, then closes the inbox and the queue.
K24 off returns Off before any queue, thread or source exists.

TGSTATUSWIRE1: a text that is only a status question (tg_status.is_status) is answered once by the intake
thread from the service's job list, through the same gated send; it is never held for the brain.

TGPHOTO1: Pictures is talk_tg_out's pictures port: a chart or large table drawn by the renderer it is
given and sent with sendPhoto. No Telegram module imports the face package, so the service host has to make it (with
md_blocks.parse and tg_render.render) and hand it to talk_tg_out.step and resend; nothing does that yet.
TGPHOTO1FIX: the picture stands in for the table's text, so a table it would not show whole stays text.
TGPHOTO1FIX2: it stays text too unless the picture shows every cell as the source has it, compared cell by cell.

TGDOC1: Documents is talk_tg_out's documents port: a file JARVIS wrote, read from the output folder it is given,
put through the phone filter and sent with sendDocument.
TGDOC1FIX: the filter sees every byte of the file raw, with character references resolved and as a reader sees it;
a container or a page that is not exactly in the form its producer writes is not sent.
TGDOC1FIX2: a key counts whatever stands glued to it, and the only data a file may embed is a plain picture.
TGDOCWIRE1: the service host makes Documents once, with documents_wiring. The long fixed names every Word or Excel file
has in [Content_Types].xml, which the filter takes for a credential, are left out of the look at that one part.
SKMID1: an "sk-" inside a word (risk-..., disk-...) is a key only with a digit and an upper case letter behind it.
"""
from __future__ import annotations

import base64
import html
import os
import copy
import re
import secrets
import stat
import struct
import tempfile
import threading
import urllib.parse
import weakref
import zlib
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from xml.parsers import expat

from jarvis import contracts, egress_one, job_sources, phone_approve, phone_card_source
from jarvis import talk_boundary as tb
from jarvis import talk_attach_index, talk_phone_send, talk_redact, talk_tg_in, talk_tg_media_queue, talk_tg_media_work, talk_tg_out
from jarvis import telegram_client, telegram_offset, telegram_token, tg_status
from jarvis.telegram_out import MAX_CALLBACK_BYTES, Request, build_request

CHAT_MAX = 2**52
OFFSET_NAME = "telegram_offset.txt"
DELIVERY_NAME = "telegram_delivery.jsonl"
QUEUE_NAME = "telegram_media.jsonl"
MEDIA_TAKEN_NAME = "telegram_media_taken.txt"
INTAKE_NAME = "telegram_intake.txt"
KEYS = ("client", "tg_inbox", "delivery_log", "chat_id", "redact")
# tg_render's table picture, in pixels; the tests hold these equal to the renderer's own numbers
PIC_LINE_CHARS, PIC_WIDTH, PIC_HEIGHT, PIC_PAD, PIC_GAP = 24, 1080, 2400, 24, 24
PIC_HEAD, PIC_ROW, PIC_LINE = 64, 52, 30
_PIC_BREAK = re.compile("\r\n|[\n\r\u2028\u2029\ufdd0\ufdd1]")  # where the picture starts a new line in a cell
# characters the picture's bundled font has; any other one is drawn as the same empty box
_PIC_CHARS = re.compile("[ -~\xa0-\xac\xae-\u0148\u014a-\u017f\u0391-\u03a1\u03a3-\u03c9\u0400-\u045f\u2010-\u2027"
                        "\u2030-\u203a\u20ac\u20ba\u2122\u2190-\u2199\u2212\u221e\u2248\u2260\u2264\u2265\u2605\u2606"
                        "\u26a0\u2713\u2717]*")
_PIC_MARKS = {"code": "`", "bold": "**"}  # the marks a picture may leave out; any other one keeps the table text
_PIC_ARROW = re.compile("->|<-|=>|<==")  # the font draws these, and longer ones with them, as one arrow
# a file JARVIS wrote: a plain name directly in the output folder, with one of the kinds it writes
_DOC_NAME = re.compile(r'[^\\/:*?"<>|\x00-\x1f]{1,95}\.(?:csv|md|html|svg|docx|xlsx)')
DOC_PARTS, DOC_UNPACKED, DOC_TEXT = 1000, 32 * 2**20, 4 * 2**20  # members, their bytes, characters to screen
_DOC_FONT = "\uff2d\uff33 \uff30\u30b4\u30b7\u30c3\u30af"  # in every .xlsx theme; the filter sees a look-alike word
_DOC_VALUE = re.compile('="([^"<>]*)"')
# the content types and relationship types python-docx, python-pptx and openpyxl write: public names of the file format,
# left out of [Content_Types].xml alone and only as a whole attribute value. Any other name stays in the look
_DOC_TYPES = frozenset((
    "application/xml", "image/jpeg", "image/png", "image/gif", "image/bmp", "image/tiff", "image/x-emf", "image/x-wmf",
    "application/vnd.ms-word.stylesWithEffects+xml", "application/vnd.openxmlformats-officedocument.vmlDrawing",
    "application/vnd.openxmlformats-officedocument.presentationml.printerSettings",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    *(f"application/vnd.openxmlformats-package.{name}+xml" for name in ("relationships", "core-properties")),
    *(f"application/vnd.openxmlformats-officedocument.{name}+xml" for name in (
        "theme", "drawing", "extended-properties", "custom-properties", "customXmlProperties", "drawingml.chart",
        "drawingml.chartshapes",
        *("wordprocessingml." + part for part in (
            "document.main", "styles", "settings", "webSettings", "fontTable", "numbering", "footnotes", "endnotes",
            "comments", "header", "footer")),
        *("presentationml." + part for part in (
            "presentation.main", "slide", "slideLayout", "slideMaster", "notesSlide", "notesMaster", "presProps",
            "viewProps", "tableStyles")),
        *("spreadsheetml." + part for part in (
            "sheet.main", "worksheet", "chartsheet", "styles", "sharedStrings", "comments", "table", "externalLink",
            "pivotTable", "pivotCacheDefinition", "pivotCacheRecords")))),
    "http://schemas.microsoft.com/office/2007/relationships/stylesWithEffects",
    *(f"http://schemas.openxmlformats.org/package/2006/relationships/metadata/{name}" for name in (
        "core-properties", "thumbnail")),
    *(f"http://schemas.openxmlformats.org/officeDocument/2006/relationships/{name}" for name in (
        "officeDocument", "extended-properties", "custom-properties", "customXml", "customXmlProps", "theme", "styles",
        "settings", "webSettings", "fontTable", "numbering", "footnotes", "endnotes", "comments", "header", "footer",
        "image", "hyperlink", "chart", "drawing", "vmlDrawing", "package", "slide", "slideLayout", "slideMaster",
        "notesSlide", "notesMaster", "presProps", "viewProps", "tableStyles", "printerSettings", "worksheet",
        "chartsheet", "sharedStrings", "table", "externalLink", "externalLinkPath", "pivotTable",
        "pivotCacheDefinition", "pivotCacheRecords"))))
DOC_PIECE, DOC_KEY = 2**18, 2**13  # the raw look goes in pieces that overlap by more than the longest key
# the only members a .docx or .xlsx may have: what the two producers' libraries write, and Word's own text parts
_DOC_MEMBERS = {
    ".docx": re.compile(
        r"\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:(?:app|core|custom)\.xml|thumbnail\.jpeg)"
        r"|word/(?:document|styles|stylesWithEffects|settings|webSettings|fontTable|numbering|footnotes|endnotes"
        r"|comments|(?:header|footer)\d{1,2}|theme/theme1)\.xml|word/_rels/document\.xml\.rels"
        r"|customXml/(?:item|itemProps)\d\.xml|customXml/_rels/item\d\.xml\.rels", re.ASCII),
    ".xlsx": re.compile(
        r"\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:app|core|custom)\.xml"
        r"|xl/(?:workbook|styles|sharedStrings|theme/theme1|worksheets/sheet\d{1,3})\.xml"
        r"|xl/_rels/workbook\.xml\.rels|xl/worksheets/_rels/sheet\d{1,3}\.xml\.rels", re.ASCII)}
_ZIP_END = struct.Struct("<4s4H2LH")  # mark, disk, directory's disk, entries here, entries, size, start, comment
_ZIP_ENTRY = struct.Struct("<4s4x2H4x3L4H6xL")  # mark, flags, method, crc, packed, full, name, extra, comment, disk, at
_ZIP_HEAD = struct.Struct("<4s2x2H4x3L2H")  # mark, flags, method, crc, packed, full, name, extra
# readable text among other bytes: UTF-8 and Latin-1 write it alike, UTF-16 with a zero byte beside each character
_DOC_RUN = re.compile(rb"[\x20-\x7e]{10,}|(?:[\x20-\x7e]\x00){9,}[\x20-\x7e]?")
_DOC_BLOCK = frozenset(
    "p br tab cr tc tr row c si rPh div li td th h1 h2 h3 h4 h5 h6 text title script style".split())
# what can stand between two words or inside one: the text is read both ways. In a page it is every tag but these
_DOC_SOFT = frozenset("ptab sym drawing pict object fldChar footnoteReference endnoteReference commentReference".split())
_DOC_INLINE = frozenset("a abbr acronym b bdi bdo big cite code data del dfn em font i ins kbd mark nobr q s samp small "
                        "span strike strong sub sup time tt u var wbr".split())
_DOC_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|([nrtbfv])|([/\"'\\]))")  # JSON's and a script's
# embedded data, looked for with every escape resolved and all white space and backslashes gone: where a data: link or
# its data begins, and the one form it may have
_DOC_LINK = re.compile(r"data:(?=[;,]|[\w.+*-]{1,64}/[\w.+*-]{1,64}[;,])|[;:]base64,", re.ASCII | re.IGNORECASE)
_DOC_PICTURE = re.compile(r"data:image/(png|jpeg|gif|webp);base64,([a-z0-9+/]+={0,2})(?=[\"'`)<>\]]|\Z)",
                          re.ASCII | re.IGNORECASE)
_DOC_SIGNS = {"png": re.compile(rb"\x89PNG\r\n\x1a\n"), "jpeg": re.compile(rb"\xff\xd8\xff"),
              "gif": re.compile(rb"GIF8[79]a"), "webp": re.compile(rb"RIFF.{4}WEBP", re.DOTALL)}
_DOC_MARKDOWN = re.compile(r"\\([!-/:-@\[-`{-~])")  # a backslash before punctuation is not shown


def _bare(shapes):
    """The key patterns without the word edge in front or behind: right in a chat's text, but in a file a layout code, a
    line number or a tag's neighbour can be glued to a key. A look-behind that only marks where a run starts stays: such
    a pattern skips to the key inside the run by itself."""
    edge = r"\\b|\(\?<?!\[(?:a-z|A-Za-z)0-9\]\)"
    return tuple(re.compile(re.sub(rf"\A(?:{edge})|(?:{edge})\Z", "", shape.pattern), shape.flags) for shape in shapes)


# the phone filter's own tables, no second list: (asked of the folded lower case, asked of the folded text). Of the
# table it borrows only the patterns with an edge: the others find a glued key already
_DOC_KEYS = (_bare(shape for _kind, shape in talk_redact._LOWER_SHAPES),
             _bare([*(shape for _kind, shape in talk_redact._CASED_SHAPES),
                    *(shape for shape in contracts._CREDENTIAL_VALUE_PATTERNS if shape.pattern.startswith(r"\b"))]))
_SK_FREE = dict(talk_redact._LOWER_SHAPES)["openai_key"]  # with its edge: no letter or digit in front
_SK_GLUED, = _bare([_SK_FREE])
_SK_START = re.compile(r"(?<![a-z0-9])(?=s[^\w-]*+k[^\w-]*+-)", re.IGNORECASE)  # free before the line ends go
_PIC_NARROW = frozenset("abcdefghijklnopqrstuvxyzçğıöşü0123456789 .,:;'!|()/-")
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
        return self._replace(text)

    def _replace(self, text):
        """Atomic write of text; False when closed or on any failure."""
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


INTAKE_BOUND = 4  # TGINTAKE1: unanswered phone items held at once (one running turn + 3 waiting, as QUEUE_DEPTH 3)
INTAKE_SECONDS = 0.5  # the intake thread's round interval; a worker ack wakes it early
CLOSE_SECONDS = 1.0  # close() joins the intake thread at most this long
BUSY = "Şu an meşgulüm; bu mesaj alınmadı, biraz sonra yeniden yaz."
INTAKE_MAX_REFUSED = talk_tg_in.MAX_LIMIT  # refused uids kept: they lie inside one fetch window
INTAKE_MAX_BYTES = 20 * (INTAKE_MAX_REFUSED + 1)  # 19 digits and a space per uid


def _intake_state(data):
    """(H, R) from intake bytes "H r1 r2 ...": H the highest decided uid, R the refused uids, strictly
    ascending, each 1..H, at most INTAKE_MAX_REFUSED; anything else raises ValueError."""
    if len(data) > INTAKE_MAX_BYTES or not re.fullmatch(rb"(?:0|[1-9][0-9]{0,18})(?: [1-9][0-9]{0,18})*", data):
        raise ValueError("intake file is not uid text")
    top, *refused = map(int, data.split(b" "))
    if (top > telegram_offset.MAX_UPDATE_ID or len(refused) > INTAKE_MAX_REFUSED
            or refused != sorted(set(refused)) or (refused and refused[-1] > top)):
        raise ValueError("intake file uids are out of order or range")
    return top, frozenset(refused)


class IntakeFile(OffsetFile):
    """Background's saved BUSY/admit decisions (TGINTAKE1FIX2), replaced atomically like the offset file."""

    def load(self):
        """(H, R), None when there is no file; raises on a non-regular, oversized or malformed file."""
        try:
            if not stat.S_ISREG(os.lstat(self._path).st_mode):
                raise OSError("intake path is not a regular file")
        except FileNotFoundError:
            return None  # first run: nothing decided yet
        with open(self._path, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):  # swapped between lstat and open
                raise OSError("intake file was swapped for a non-regular file")
            return _intake_state(f.read(INTAKE_MAX_BYTES + 1))

    def keep(self, state):
        """Write (H, R) as load() reads it back; False (never raises) for a state load() would refuse."""
        try:
            text = " ".join(map(str, (state[0], *sorted(state[1]))))
            _intake_state(text.encode("ascii"))  # never write a file the next load refuses
        except Exception:  # noqa: BLE001
            return False
        return self._replace(text) is True


class Background:
    """TgInbox behind one "tg-intake" thread (TGINTAKE1): take() and ack() never wait on the client.

    Every round fetches, holds at most INTAKE_BOUND unanswered items for the worker and answers each
    extra one once with BUSY. Offset rule: the inner inbox (its offset) is acked only for an item the
    worker acked after its keyed record and reply line, or one refused with BUSY after the send; a
    crash before that re-delivers the update and the keyed log records it once. Only the intake
    thread calls the inner inbox, so TgInbox stays single-threaded. With an intake file the decision
    (H, refused uids) is saved before anything shows, so after a restart a uid <= H is held again
    without the bound and a refused one is acked with no second BUSY (TGINTAKE1FIX2); so a crash
    between that save and the BUSY send drops that BUSY: the uid stays refused and is acked silently.
    A status question (status given: a callable that makes the answer text) takes the refused path too,
    whatever is held, with that answer in place of BUSY: saved first, sent once, never retried or held."""

    def __init__(self, inner, store, media=None, worker=None, queue=None, busy=None, intake=None, status=None):
        self.inner, self._store, self._busy, self._intake, self._status = inner, store, busy, intake, status
        self._state = None if intake is not None else (0, frozenset())  # (H, R); None until the file loads
        self.state_errors = 0
        self._media, self._worker, self._taken = media, worker, frozenset()
        self._mutex, self._round_lock, self._wake = threading.Lock(), threading.Lock(), threading.Event()
        self._admitted, self._handled, self.rounds = {}, set(), 0  # uid -> held item; uids done, maybe re-delivered
        self._thread, self._closed = None, False
        # media slot (TGMEDIAWORK1B): stop the worker, then close the store, the source and the queue
        self._closer = None if media is None else weakref.finalize(
            self, talk_tg_media_work.shut, worker, store, media, queue)

    @property
    def counts(self):
        return self.inner.counts

    def take(self, limit):
        with self._mutex:
            if self._closed:
                return []
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="tg-intake", daemon=True)
                self._thread.start()
            room = limit if type(limit) is int and limit > 0 else 0
            got = [dict(item) for item in self._admitted.values()][:room]  # held until acked: a take renews them
            if self._media is None:
                return got
            return got + self._take_media(room - len(got))

    def _take_media(self, room):
        """MediaSource items after the Telegram ones; a failing source gives nothing and blocks nothing."""
        self._worker.start()
        try:
            more = self._media.take(room) if room > 0 else []
        except Exception:  # noqa: BLE001
            more = []
        more = more[:room] if type(more) is list else []
        self._taken = frozenset(raw.get("id") for raw in more if type(raw) is dict)
        return more

    def _run(self):
        while not self._closed:
            self._wake.clear()
            try:
                self._round()
            except Exception:  # noqa: BLE001 - a failed round leaves everything to the next one
                pass
            self._wake.wait(INTAKE_SECONDS)

    def _round(self):
        """One fetch: hold new items up to the bound, BUSY the rest once, ack the done ones to the inner inbox."""
        with self._round_lock:
            if self._state is None:
                try:
                    loaded = self._intake.load()
                except Exception:  # noqa: BLE001 - a bad intake file decides nothing until it is fixed
                    self.state_errors += 1
                    return
                self._state = (0, frozenset()) if loaded is None else loaded
            try:
                got = self.inner.take(talk_tg_in.MAX_LIMIT)
            except Exception:  # noqa: BLE001 - TgInbox counts its own failures
                got = []
            top, refused = self._state[0], set(self._state[1])
            done, busy, asked, uids, hold = [], [], [], [], {}
            with self._mutex:  # decide on copies: nothing shows before the decision is saved
                if self._closed:
                    return
                for item in got if type(got) is list else []:
                    uid = item.get("handle") if type(item) is dict else None
                    if not (type(uid) is int and 1 <= uid <= telegram_offset.MAX_UPDATE_ID):
                        continue  # bool, 0, negative or past the update_id range: never held nor saved
                    uids.append(uid)
                    if uid in refused or uid in self._handled:
                        done.append(uid)  # answered or refused: re-delivered until the offset passes it
                    elif uid in self._admitted or uid in hold:
                        continue
                    elif self._status is not None and tg_status.is_status(item.get("text")):
                        asked.append(uid)  # answered below even at the bound; never held for the brain
                        refused.add(uid)
                    elif uid <= top or len(self._admitted) + len(hold) < INTAKE_BOUND:
                        hold[uid] = dict(item)  # <= H and not refused: held before a restart, held again
                    else:
                        busy.append(uid)
                        refused.add(uid)
            low = min(uids, default=None)  # below the oldest delivered uid the offset has passed: forget those
            state = (max([top] + uids), frozenset(uid for uid in refused if low is None or uid >= low))
            if state != self._state:
                if self._intake is not None:
                    try:
                        saved = self._intake.keep(state) is True
                    except Exception:  # noqa: BLE001
                        saved = False
                    if not saved:
                        return  # nothing shows: the next round decides again from the saved state
                self._state = state
            with self._mutex:
                if not self._closed:
                    self._admitted.update(hold)
                    if low is not None:
                        self._handled = {uid for uid in self._handled if uid >= low}
            for _ in busy:  # saved as refused: sent even when close() landed after the save
                try:
                    self._busy(BUSY)
                except Exception:  # noqa: BLE001 - a failed send still refuses: the update is dropped
                    pass
            for _ in asked:
                try:
                    self._busy(self._status())
                except Exception:  # noqa: BLE001 - as BUSY: nobody knows if it left, so no second try
                    pass
            with self._mutex:
                if self._closed:
                    return
                for uid in done + busy + asked:
                    try:
                        self.inner.ack(uid)
                    except Exception:  # noqa: BLE001 - still handled: the next round acks it again
                        pass
                self.rounds += 1

    def ack(self, handle):
        with self._mutex:
            if self._closed:
                return False
            try:
                mine = handle in self._taken
                uid = handle  # the TgInbox takes the item id "tg.<n>" as its handle too
                if (type(handle) is str and len(handle) <= 22 and handle.startswith("tg.")  # 19 digits at most
                        and handle[3:].isascii() and handle[3:].isdigit()):
                    uid = int(handle[3:])
                held = not mine and type(uid) is int and uid in self._admitted
            except TypeError:  # an unhashable handle is no one's
                return False
            if held:
                handle = uid
                del self._admitted[handle]
                self._handled.add(handle)
                self._wake.set()  # the intake thread acks it to the inner inbox on its next round
                return True
            if not mine:
                return False
            self._taken = self._taken - {handle}
        try:
            return self._media.ack(handle) is True
        except Exception:  # noqa: BLE001
            return False

    def close(self, timeout=None):
        """No item and no offset write after this returns; the intake thread is joined first (CLOSE_SECONDS)."""
        with self._mutex:
            self._closed, thread = True, self._thread
            self._admitted.clear()
        self._wake.set()
        if self._intake is not None:
            self._intake.close()  # a round still deciding saves nothing more
        wait = timeout if type(timeout) in (int, float) and 0 <= timeout <= CLOSE_SECONDS else CLOSE_SECONDS
        if thread is not None and thread is not threading.current_thread():
            thread.join(wait)
        if self._closer is None:
            self._store.close()
        else:
            self._closer()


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


class Switched:
    """PHONETOGGLE1: the client next to the network: a message with buttons leaves only while the phone switch is on.

    It wraps the bare client, inside every wrapper that may wait (job setup, locks), so the switch is read as the
    last thing before the call; off answers Refused "phone_off" and nothing is sent."""

    def __init__(self, inner, phone_approve_on):
        self.inner, self._flag = inner, phone_approve_on

    def call(self, method, body):
        if type(body) is dict and "reply_markup" in body and not _on(self._flag):
            return telegram_client.Refused("phone_off")
        return self.inner.call(method, body)


PLAN = "plan"
PC_LINE ="Onay PC'de: "
NO_TITLE = "(başlıksız)"
_TITLE_MAX = 200
_CARD_ID_RE = re.compile(r"[A-Za-z0-9_-]+")  # no colon, dot or slash: callback data cannot form a token or URL


class _Held(Exception):
    """A card we cannot read safely: the whole copy is held."""


def step(reply_lines, delivery_log, client, clock, settings, *, redact=None, cards=None,
         phone_approve_on: bool = False):
    """talk_tg_out.step with approval cards; cards=None is talk_tg_out.step unchanged. Never raises.

    Buttons only where phone_approve.decide allows them (off by default, K191)."""
    return _carded(talk_tg_out.step, (), reply_lines, delivery_log, client, clock, settings, redact, cards,
                   phone_approve_on)


def resend(key, reply_lines, delivery_log, client, clock, settings, *, redact=None, cards=None,
           phone_approve_on: bool = False):
    """talk_tg_out.resend through the same card check as step(); cards=None is talk_tg_out.resend unchanged."""
    return _carded(talk_tg_out.resend, (key,), reply_lines, delivery_log, client, clock, settings, redact, cards,
                   phone_approve_on)


def _carded(send, head, reply_lines, delivery_log, client, clock, settings, redact, cards, phone_approve_on=False):
    try:
        # One private copy: talk_tg_out reads settings again, and the caller's dict may change in between.
        settings = dict(settings) if type(settings) is dict else settings
        # Disabled or bad settings touch no port, the cards port included.
        if cards is None or not callable(redact) or type(talk_tg_out._settings(settings)) is talk_tg_out.Refusal:
            return send(*head, reply_lines, delivery_log, client, clock, settings, redact=redact)
        lines, markups = _with_cards(reply_lines, cards, redact, phone_approve_on is True)
        port = _Buttons(delivery_log, client, markups)
        return send(*head, lines, port, port, clock, settings, redact=redact)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:
        return talk_tg_out.Refusal("internal_error")


def _with_cards(reply_lines, cards, redact, phone_approve_on=False):
    """(private reply lines with card lines added, {reply key: reply_markup}); a non-sequence passes through.

    Every forwarded row is a new dict built from the checked line; rows talk_tg_out would ignore are dropped."""
    if type(reply_lines) not in (list, tuple):
        return reply_lines, {}
    out, markups, seen = [], {}, set()
    for raw in list(reply_lines):
        if type(raw) is tb.LogLine:
            raw = {"key": raw.key, "kind": raw.kind, "text": raw.text, "time": raw.time}
        elif type(raw) is dict:
            raw = dict(raw)  # one copy: tb._line reads the fields one by one, the caller's row may change between
        line = tb._line(raw)
        if line is None or line.kind not in tb.REPLY_KINDS or line.key in seen:
            continue
        seen.add(line.key)  # talk_tg_out keeps the first reply-kind line per key: only that one may get cards
        text, markup = line.text, None
        if line.kind == "reply":
            # shortcut: cards port called for every reply in the log each step, filter by delivery records if the port gets costly
            try:
                tail, markup = _card_lines(_call(lambda: cards(line.key)), redact, phone_approve_on)
                text = _fit(line.text, tail, redact)
            except Exception:  # _Held, or a card that broke while read: the copy is held, never sent bare
                text, markup = talk_tg_out.HELD_LINE, None
        out.append({"key": line.key, "kind": line.kind, "text": text, "time": line.time})
        if markup is not None:
            markups[line.key] = markup
    return out, markups


def _fit(text, tail, redact):
    """text plus the card lines within REPLY_CAP; an over-long reply is clipped, never the card lines."""
    if not tail:
        return text
    tail = "\n" + "\n".join(tail)
    if len(text) + len(tail) <= tb.REPLY_CAP:
        return text + tail
    room = tb.REPLY_CAP - len(tail) - 1
    # room 0 still fits: "…" plus the card lines fill REPLY_CAP exactly; the filter sees the whole reply before any cut
    if room < 0 or _flagged(text, redact):
        raise _Held
    return text[:room] + "…" + tail


def _card_lines(got, redact, phone_approve_on=False):
    """([card line], reply_markup or None) for one reply; raises _Held when the cards cannot be trusted.

    Buttons come only from phone_approve.decide; every card line is the exact str egress_render passed (K201)."""
    if type(got) not in (list, tuple):
        raise _Held
    got = list(got)  # one snapshot of the list and of each card: redact below cannot change what was checked
    if not all(type(card) is dict for card in got):
        raise _Held
    got = [dict(card) for card in got]
    # fail closed: a secret that is not exactly False (missing, None, 0, "", truthy) masks the whole copy
    if any(card.get("secret") is not False for card in got):
        raise _Held
    markup, lines, offered = None, [], False
    for card in got:
        card_id, plan = card.get("card_id"), type(card.get("card_class")) is str and card.get("card_class") == PLAN
        title = card.get("title")
        # cap first: decide cleans the whole title; an over-cap one is held by _title below and never reaches decide
        # the card's own mask, not a constant: decide keeps its masked/mask_unknown refusal reachable
        view = None if type(title) is str and len(title) > tb.REPLY_CAP else phone_approve.decide(
            card.get("card_class"), card.get("secret"), phone_approve_on is True, title)
        if (type(view) is phone_approve.PhoneView and view.buttons is True
                and plan and not offered and type(card_id) is str and card_id.isascii()
                and _CARD_ID_RE.fullmatch(card_id) and len(card_id) + 2 <= MAX_CALLBACK_BYTES):
            if _egress(card["title"]) is None:  # the title is not sent, but a flagged one never gets buttons
                lines.append(talk_tg_out.HELD_LINE)
            else:
                markup = {"inline_keyboard": [[{"text": "Onayla", "callback_data": card_id + ":a"},
                                               {"text": "Reddet", "callback_data": card_id + ":r"}]]}
        else:
            shown = _title(card.get("title"), redact)
            held = shown == talk_tg_out.HELD_LINE  # a held title is the bare held line, never "Onay PC'de: " + it
            lines.append(talk_tg_out.HELD_LINE if held else _egress(PC_LINE + shown) or talk_tg_out.HELD_LINE)
        offered = offered or plan  # only the first plan card may get buttons, valid id or not
    return lines, markup


def _egress(text):
    """text itself when egress_render passes exactly it as clean, else None (held or refused: fail closed)."""
    got = _call(lambda: egress_one.egress_render(text))
    return text if type(got) is egress_one.Rendered and got.verdict == "clean" else None


def _flagged(text, redact):
    return getattr(_call(lambda: redact(text)), "flagged", None) is not False


def _title(title, redact):
    """One redacted line, HELD_LINE when the filter flags it or it would not pass the link scan."""
    if type(title) is not str:
        return NO_TITLE
    # The filter sees the whole original first: cleaning or clipping could split a secret it would catch.
    if len(title) > tb.REPLY_CAP or _flagged(title, redact):
        return talk_tg_out.HELD_LINE
    # Controls/format chars (NUL, bidi) become spaces: the line must stay a valid one-line log text.
    flat = " ".join("".join(c if c.isprintable() else " " for c in title).split())[:_TITLE_MAX]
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


def _on(flag):
    """True only for exactly True, given or read now from a getter; a getter that raises is off."""
    return flag is True or (callable(flag) and _call(flag) is True)


def allowed(check, phone_approve_on):
    """PHONETOGGLE1: what check() gives while the phone switch is on, else None. The one place that joins the two:
    check may wait, so it runs first and the switch is read last; the caller acts on the answer at once."""
    got = check()
    return got if _on(phone_approve_on) else None


def _open_card(rows, card_id):
    """(PhoneCard, shown text, reply_markup) of one open card the phone may decide, or None when it gets no buttons.

    No card, a secret one or a closed one raises: call it inside _call only. The text is what the PC card shows under
    its technical head, line by line; a line the filter or the link scan does not pass as it stands gives None."""
    mine = [{**row, "reply_to": "card"} for row in rows  # its own message: the reply above it plays no part
            if type(row) is dict and type(row.get("kind")) is str and row["kind"] == "approval_card"
            and type(row.get("card_id")) is str and row["card_id"] == card_id]
    card = phone_card_source.card_for_reply(mine, "card", talk_redact.redact)
    _lines, markup = _card_lines([asdict(card)], talk_redact.redact, True)
    body = mine[0]["text"].split("\n\n", 1)[1]  # card_for_reply took one text only: all of these rows carry it
    # the card's own lines as they stand (card_text made them before the card was): no second form to compare
    if markup is None or any(not c.isprintable() and c not in "\n\t" for c in body) \
            or _flagged(body, talk_redact.redact) or _egress(body) is None:
        return None
    return card, body, markup


def card_text(text):
    """PHONETOGGLE1: the text a card is made with: the form that may go to the phone (lines kept, file names marked),
    or the given text when no such form exists - then the card stays at the PC, as before."""
    made = _call(lambda: talk_tg_out.card_text(text, talk_redact.redact))
    return made if type(made) is str else text


def phone_cards(rows, phone_approve_on):
    """PHONETOGGLE1: () -> [(card id, checked text, reply_markup)] of the open cards the phone may decide, for
    talk_tg_out.step, which asks again before each send. Both arguments are getters; the rows are not read while the
    switch is off, and it is read once more after them."""
    def found():
        got = rows()
        ids = dict.fromkeys(row.get("card_id") for row in got if type(row) is dict and type(row.get("card_id")) is str)
        cards = [_call(lambda cid=cid: _open_card(got, cid)) for cid in ids]
        return [(card.card_id, text, markup) for card, text, markup in filter(None, cards)]
    return lambda: (allowed(found, phone_approve_on) if _on(phone_approve_on) else None) or []


def phone_title(rows, card_id):
    """PHONETOGGLE1: the title of an open card the phone may decide now, else None: the press asks what the send asked."""
    found = _call(lambda: _open_card(rows(), card_id))
    return None if found is None else found[0].title


class _Inbox(talk_tg_in.TgInbox):
    """PHONETOGGLE1: an inbox whose decider may answer later, so a slow decision never holds the next update.

    A decider that returns a function has taken the press: that function starts the work on another thread and calls
    its one argument with the decision, and only then the answer and the message go out. Any other value is told now."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._counting = threading.Lock()  # counts are written by the inbox thread and by the deciding one

    def _count(self, kind):
        with self._counting:
            super()._count(kind)

    def _press(self, update, rec):
        begin, unsent = [], []

        def ask(request):
            got = self._ports[0](request)
            if callable(got):
                begin.append(got)
            return got

        kind = self._pressed_as(update, rec, ask, lambda *sending: unsent.append(sending))
        if not begin:
            for sending in unsent:
                self._call(*sending)
            return kind

        def answer(got):
            try:
                self._count(self._pressed_as(update, rec, lambda _request: got, self._call))
            except Exception:  # noqa: BLE001 - this is the deciding thread: nobody above it counts
                self._count("button_internal")

        begin[0](answer)
        return "button_taken"

    def _pressed_as(self, update, rec, decide, call):
        """The base press, with this decider and this sender in place of the inbox's own."""
        one = copy.copy(self)
        one._ports, one._call = (decide, *self._ports[1:]), call
        return super(_Inbox, one)._press(update, rec)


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
        # resend's numbered attempt "attempt:<key>#<n>": reply keys never hold "#"
        self._next = self._markups.get(key[len("attempt:"):].split("#", 1)[0]) if attempt else None
        return got

    def call(self, method, body):
        markup, self._next = self._next, None
        if markup is not None and method == "sendMessage" and type(body) is dict \
                and body.get("text") != talk_tg_out.HELD_LINE:  # a held copy never carries buttons
            body = {**body, "reply_markup": markup}
        return self._client.call(method, body)


def build(root, config, reader=None, *, keyed=None, clock=None, client=None, transcriber=None, halt=None,
          attach=None, jobs=None, phone_approve_on: bool = False, decide=None):
    """The phone pieces as a dict with KEYS, or Off(reason); never raises.

    keyed(path) makes the raw keyed delivery log, clock.now() gives wall seconds; client(getter, chat) makes
    the client (default telegram_client.TelegramClient) so tests never reach the real transport.
    transcriber (default None: voice notes fail as no_engine) turns voice audio into text; halt (a host
    threading.Event) gates the worker's failure lines like every other send; attach (the host's one attachment
    index, K33) goes to the worker unchanged."""
    try:
        return _build(root, config, reader, keyed, clock, client, decide, transcriber, halt, attach, jobs,
                      phone_approve_on=phone_approve_on)
    except Exception:  # noqa: BLE001 - no exception text: it could carry anything
        return Off("failed")


def _build(root, config, reader, keyed, clock, client, decide=None, transcriber=None, halt=None, attach=None, jobs=None, *,
           phone_approve_on: bool = False):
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
    store = str(Path(root) / "data" / "talk_attachments")  # PHONESENDSVC1: upload reads only inside the store
    make = (lambda value, c: telegram_client.TelegramClient(value, c, store_root=store)) if client is None else client
    tg = make(got.value, chat)  # the bound getter: the raw value is never held here
    if tg is None:
        return Off("failed")
    state = Path(root) / "talk" / "state"
    store = OffsetFile(state / OFFSET_NAME)
    # K33: the one queue, handed to both; a full one drops only what the media cursor below says the core took
    queue = talk_tg_media_queue.MediaQueue(state / QUEUE_NAME, taken=lambda uid: media.taken(uid))
    gated = tg if halt is None else Gate(tg, halt)

    def send(line):
        req = build_request({"chat_id": chat, "kind": "text", "text": line}, chat)
        if type(req) is Request:
            gated.call(req.method, req.body)

    def status():  # the answer to a status question: counts and states only, no job title
        try:
            return tg_status.answer(jobs.jobs())
        except Exception:  # noqa: BLE001 - no job source, or it failed: say so instead of staying silent
            return tg_status.UNKNOWN

    def deliver(line):  # the worker's send: it keeps its pending-notice mark unless Telegram answered Ok
        req = build_request({"chat_id": chat, "kind": "text", "text": line}, chat)
        if type(req) is not Request or type(gated.call(req.method, req.body)) is not telegram_client.Ok:
            raise RuntimeError("phone line not sent")

    work = talk_tg_media_work
    # JOBSRC2: jobs is the service's job_sources.Sources; each queued item becomes a stoppable phone_media job
    phone = None if jobs is None else job_sources.PhoneMedia(jobs, lambda uid: worker.cancel(uid))
    worker = work.Worker(queue, tg, root, deliver, transcriber,
                         is_ok=lambda r: type(r) is telegram_client.Ok,
                         plan=telegram_client.plan_download,
                         is_plan=lambda p: type(p) is telegram_client.DownloadPlan, attach=attach,
                         jobs=phone)

    def stuck():  # a broken queue refuses every call until reopened; "internal" is a one-off raise
        got = queue.pending(1)
        if type(got) is talk_tg_media_queue.Refused:
            return got.reason != "internal"
        return worker.blocked()  # FIX6: full and nothing left to drain (read-only file): queue_full is final

    # A queue that did not open would hold every media update: run text-only instead (told once).
    # PHONETOGGLE1: the switch is read at each press; off, or no decide at all, and the press decides nothing
    press = {} if decide is None else {"decide": lambda request: decide(request) if _on(phone_approve_on) else None,
                                       "out": build_request, "redact": talk_redact.redact}
    inbox = (_Inbox if press else talk_tg_in.TgInbox)(tg, store, chat, clock, enabled=True, **press, put=None if stuck() else queue.put if phone is None else phone.put(queue.put),
                               results=(telegram_client.Ok, telegram_client.Refused, telegram_client.Failed),
                               stuck=stuck, notice=send, wait=talk_tg_in.CAPTION_WAIT)

    media = work.MediaSource(queue, OffsetFile(state / MEDIA_TAKEN_NAME), stopped=worker.stopped, held=worker.held)
    slot = Background(inbox, store, media, worker, queue, busy=send,
                      intake=IntakeFile(state / INTAKE_NAME), status=status)
    return {"client": tg, "tg_inbox": slot, "delivery_log": keyed(state / DELIVERY_NAME),
            "chat_id": chat, "redact": talk_redact.redact}


def speech_redactor():
    """K41-d: the one phone redactor, for the PC speech path (Telegram on or off)."""
    return talk_redact.redact


# -- PHONESENDSVC1 / K39: one PC attachment to the operator's chat, at most once --------------------------------

PHONE_ORIGINS = ("local", "remote")  # a Telegram-origin file came from the phone: never sent back
PHONE_IMAGES = ("png", "jpg", "webp")
PHONE_KEY = "phone:"  # delivery-log key prefix; reply keys never start with it
_SENDABLE = ("", "failed")


@dataclass(frozen=True)
class PhoneRefused:
    reason: str
    note: str = ""


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


class PhoneSender:
    """claim() runs on the command thread: index checks, talk_phone_send.decide, mark "sending", then the
    attempt record (TALKDLV1: before the upload). It answers PhoneRefused or a thunk; the thunk uploads once
    and marks "sent" | "failed" (no retry) and is run off the command thread. The upload path comes only from
    the index record under store_root, never from the request. Never raises."""

    def __init__(self, index, tg, clock, store_root, *, jobs=None, token=secrets.token_hex):
        self._index, self._tg, self._clock, self._root = index, tg, clock, str(store_root)
        self._jobs, self._token, self._used = jobs, token, set()

    def claim(self, attachment_id):
        try:
            return self._claim(attachment_id)
        except Exception:  # noqa: BLE001 - no exception text: it could carry a path
            return PhoneRefused("internal")

    def __call__(self, attachment_id):
        """phone_send: claim, then the upload on this thread; "ok" or PhoneRefused."""
        got = self.claim(attachment_id)
        return got if type(got) is PhoneRefused else got()

    def _claim(self, attachment_id):
        rec = self._index.get(attachment_id)
        if type(rec) is not talk_attach_index.AttachRecord:
            return PhoneRefused("not_found")
        if rec.origin not in PHONE_ORIGINS:
            return PhoneRefused("not_pc")
        if not rec.entry_id:
            return PhoneRefused("not_sent")  # a draft chip: the file goes only with its sent message
        if rec.phone not in _SENDABLE:
            return PhoneRefused("already")
        rid = self._token(16)
        request = {"id": rid, "source": "pc_view", "by": "salih", "command": "send_to_phone",
                   "at": _iso(self._clock()), "attachment_id": rec.attachment_id}
        attachment = {"id": rec.attachment_id, "origin": "pc", "on_phone": rec.phone == "sent",
                      "kind": rec.kind, "bytes": rec.bytes, "path": rec.rel_path, "display_name": rec.name}
        config = {"telegram_enabled": True, "chat_id": self._tg["chat_id"], "kinds": list(talk_attach_index.KINDS),
                  "max_bytes": telegram_client.UPLOAD_CAPS["sendDocument"]}
        got = talk_phone_send.decide(request, attachment, config, redact=self._tg["redact"], used=self._used)
        if got.get("ok") is not True:
            return PhoneRefused("already_on_phone" if got.get("pointless") else str(got.get("reason")),
                                got.get("note") or "")
        self._used.add(rid)
        marked = self._index.mark_phone(rec.attachment_id, "sending")
        if type(marked) is talk_attach_index.Refused:
            return PhoneRefused("already" if marked.reason == "bad_transition" else marked.reason)
        action, log = got["action"], dict(got["log"])
        key = PHONE_KEY + rec.attachment_id + ":" + rid
        if self._tg["delivery_log"].append(key, {**log, "key": key, "kind": "attempt"}) != "ok":
            self._index.mark_phone(rec.attachment_id, "failed")  # no record, no upload (at most once)
            return PhoneRefused("log")
        method = "sendPhoto" if rec.kind in PHONE_IMAGES and rec.bytes <= telegram_client.UPLOAD_CAPS["sendPhoto"] \
            else "sendDocument"
        path = os.path.join(self._root, rec.rel_path)

        def upload(_title=None):
            return self._tg["client"].upload(method, action["chat_id"], path, action["file_name"])

        def run():
            try:
                sent = upload() if self._jobs is None else self._jobs.send_to_phone("dosya", upload)
            except Exception:  # noqa: BLE001
                sent = None
            ok = type(sent) is telegram_client.Ok or type(sent).__name__ == "Ok"
            self._index.mark_phone(rec.attachment_id, "sent" if ok else "failed")
            return "ok" if ok else PhoneRefused("failed")
        return run


def _shown(block):
    """Every word the picture of a chart or table block shows, as one text for the filter."""
    rows, chart = _drawn(block)
    return "\n".join(" | ".join(row) for row in rows) + "\n" + " ".join(chart)


def _drawn(block):
    """The strings the picture of a block shows: the cells row by row, then the texts and figures of a chart."""
    rows = [["".join(inline.text for inline in cell) for cell in row] for row in (block.header, *block.rows)]
    chart = [block.title, block.headline, block.delta, block.unit, block.range_label, *block.labels,
             *(name for name, _values in block.series)]
    return rows, [str(part) for part in chart if part not in (None, "")]


def _sendable(block):
    """True when the outbound text gate takes each string of the picture as it is; one by one, a joined text hits its
    cap. A string the gate would clean is refused: the picture shows it uncleaned (U+202E turns "em.t" into "t.me")."""
    rows, chart = _drawn(block)
    got = [build_request({"chat_id": 1, "kind": "text", "text": part}, 1)
           for part in (*(cell for row in rows for cell in row), *chart) if part.strip()]
    return all(type(one) is Request and not one.stripped for one in got)


def _advance(char):
    """At least as wide as the picture draws one of _PIC_CHARS (24 px font, header and body; measured)."""
    if char in _PIC_NARROW:
        return 18
    return 26 if char < "\x80" else 34 if char < "\u0250" else 44


def _pieces(line, room):
    """How many lines at most the picture makes of one cell line: cut at a blank, or anywhere in a longer word."""
    count = 1
    while line:
        size = used = 0
        for char in line:
            used += _advance(char)
            if used > room:
                break
            size += 1
        if size == len(line):
            break
        blank = line.rfind(" ", 1, size + 1)
        line = line[max(size, 1):] if blank < 0 else line[blank + 1:]
        count += 1
    return count


def _marked(cell):
    """The text of a parsed cell with its bold and code marks put back; None when ** may be no mark (2**3**4, **/a/**)."""
    text = ""
    for at, inline in enumerate(cell):
        mark = _PIC_MARKS.get(inline.kind, "")
        if mark == "**":
            after = cell[at + 1].text[:1] if at + 1 < len(cell) else ""
            if text[-1:] not in ("", " ", "(") or after not in ("", *" ,:;!?)%") \
                    or not {inline.text[0], inline.text[-1]}.isdisjoint("/\\"):
                return None
        text += mark + inline.text + mark
    return text


def _written(source, block):
    """True when the picture shows every cell of a table, header too, as source has it in that place, less its marks.

    The cells of source are cut here at every separator and nothing in them is read. The parsed cells get only their
    bold and code marks back: other markup, a link, an escape or a quote the parser took out, and a csv row it padded
    or cut, all leave a cell or a row that differs."""
    lines = source.replace("\r\n", "\n").replace("\r", "\n").strip("\n").split("\n")
    mark = {"csv": ",", "tsv": "\t"}.get(lines[0].strip(" `~").lower())
    if mark:
        rows = [line.split(mark) for line in lines[1:-1] if line]
    else:
        rows = [line.strip().removeprefix("|").removesuffix("|").split("|") for line in lines]
        del rows[1:2]  # the line of dashes
    drawn = [[_marked(cell) for cell in row] for row in (block.header, *block.rows)]
    return drawn == [[cell.strip() for cell in row] for row in rows]


def _whole(block):
    """True when the picture of a table surely holds its cells, a long line elided as tg_render does; False on doubt."""
    room = int((PIC_WIDTH - PIC_PAD * 2) / len(block.header) - PIC_GAP)
    height = PIC_PAD * 2 + PIC_HEAD + PIC_ROW * len(block.rows)
    for row in (block.header, *block.rows):
        tallest = 1
        for cell in row:
            if any(inline.href and inline.href != inline.text for inline in cell):
                return False  # the picture shows a link's words, not its address
            text = "".join(inline.text for inline in cell).replace("\t", " ")
            lines = [line if len(line) <= PIC_LINE_CHARS else line[:PIC_LINE_CHARS - 1] + "…"
                     for line in _PIC_BREAK.split(text)]
            if not all(map(_PIC_CHARS.fullmatch, lines)) or any(map(_PIC_ARROW.search, lines)):
                return False  # an empty box or an arrow in place of characters
            tallest = max(tallest, sum(_pieces(line, room) for line in lines))
        height += PIC_LINE * (tallest - 1)
    return height <= PIC_HEIGHT  # a taller table loses the last lines of its cells


_PICTURE_NAME = re.compile(r"tgphoto-[a-z0-9_]{8}\.png")  # mkstemp's names


def sweep_pictures(folder, only=None):
    """Remove the picture files _send could not remove from folder (None: nothing); only: just these names."""
    for left in () if folder is None else list(folder.iterdir()):
        if _PICTURE_NAME.fullmatch(left.name) and (only is None or left.name in only):
            try:
                left.unlink()
            except OSError:
                pass  # still held: the next stop or start tries again


def _ticked(block):
    """A table with the emoji check mark, which the picture's font lacks, as the check mark the font has."""
    def row(cells):
        return tuple(tuple(replace(inline, text=re.sub("\u2705\ufe0f?", "\u2713", inline.text)) for inline in cell)
                     for cell in cells)
    return replace(block, header=row(block.header), rows=tuple(map(row, block.rows)))


class Pictures:
    """talk_tg_out's pictures port (TGPHOTO1). folder gives, at each write, the checked folder inside the client's
    store root or None (nothing is sent): the picture is a file there only while it is uploaded. parse and render are
    md_blocks.parse and tg_render.render, redact is the phone filter, halt the host's stop event, jobs the Sources whose
    gate the upload goes through (as in PhoneSender). draw and send never raise; no reason is told or logged."""

    def __init__(self, client, redact, folder, halt, *, parse, render, jobs=None):
        self._client, self._redact, self._folder, self._halt = client, redact, folder, halt
        self._parse, self._render, self._jobs = parse, render, jobs
        self._left = set()  # names of own files _send could not remove

    def draw(self, source):
        """PNG bytes of the one chart or table in source, or None; a table only when its picture shows it as written,
        less bold and code marks and the end of a line over PIC_LINE_CHARS."""
        try:
            return self._draw(source)
        except Exception:  # noqa: BLE001 - no exception text: it could carry the reply
            return None

    def _draw(self, source):
        if self._halt.is_set():
            return None  # stop() does not wait for a drawing
        doc = self._parse(source)
        if doc.truncated or doc.refused or len(doc.blocks) != 1 or doc.blocks[0].kind not in ("chart", "table"):
            return None
        # dropped markup and JSON escapes can join a secret the filter did not see in the source
        if self._redact(_shown(doc.blocks[0])).flagged is not False:
            return None
        if not _sendable(doc.blocks[0]):  # a link the text gate refuses does not leave as a picture
            return None
        block = doc.blocks[0]
        if block.kind == "table":
            if not _written(source, block):
                return None
            block = _ticked(block)
            if not _whole(block):
                return None
        got = self._render(block)
        return got if type(got) is bytes and len(got) <= telegram_client.UPLOAD_CAPS["sendPhoto"] else None

    def send(self, picture, chat_id):
        """One upload, no retry; True only when Telegram took it."""
        try:
            return not self._halt.is_set() and self._send(picture, chat_id)
        except Exception:  # noqa: BLE001 - no exception text: it could carry a path
            return False

    def _send(self, picture, chat_id):
        folder = self._folder()
        if folder is None:
            return False  # mkstemp(dir=None) would write into TEMP
        handle, path = tempfile.mkstemp(prefix="tgphoto-", suffix=".png", dir=folder)
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(picture)

            def upload(_title=None):
                if self._halt.is_set():  # set while the job gate waited
                    raise RuntimeError("halt")  # the job ends as failed, send() answers False
                return self._client.upload("sendPhoto", chat_id, path, "resim.png")

            sent = upload() if self._jobs is None else self._jobs.send_to_phone("resim", upload)
        finally:
            self._drop(folder, path)  # never raises: the answer below stays true
        return type(sent) is telegram_client.Ok

    def _drop(self, folder, path):
        """Remove the file of one upload; one held by a scanner, or whose folder was swapped meanwhile, stays noted."""
        try:
            if self._folder() == folder:
                os.unlink(path)
                return
        except Exception:  # noqa: BLE001 - no exception text: it could carry a path
            pass
        self._left.add(Path(path).name)

    def sweep(self):
        """At the stop, after the sender: remove the own files left behind; one still there waits for the next stop, or
        for the next start. A removed name is forgotten: a later file under it is not this host's."""
        folder = self._folder()
        if folder is not None:
            sweep_pictures(folder, self._left)
            self._left = {name for name in self._left if os.path.lexists(folder / name)}


def _members(raw, named):
    """Every member of a .docx or .xlsx, unpacked, as {name: bytes}; None unless the file is that and nothing else:
    members back to back from the first byte, the directory right behind them and then the end, no comment, no extra
    field, each name once and in the closed list."""
    mark, disk, first, here, count, size, start, note = _ZIP_END.unpack(raw[-_ZIP_END.size:])
    if (mark, disk, first, note) != (b"PK\5\6", 0, 0, 0) or here != count or count > DOC_PARTS \
            or start + size + _ZIP_END.size != len(raw):
        return None
    out, at, entry, left = {}, 0, start, DOC_UNPACKED
    for _ in range(count):
        mark, flags, how, crc, packed, full, long, extra, note, disk, where = _ZIP_ENTRY.unpack_from(raw, entry)
        entry += _ZIP_ENTRY.size
        name = raw[entry:entry + long]
        entry += long
        if (mark, flags, extra, note, disk, where) != (b"PK\1\2", 0, 0, 0, 0, at) or full > left \
                or _ZIP_HEAD.unpack_from(raw, at) != (b"PK\3\4", 0, how, crc, packed, full, long, 0):
            return None
        at += _ZIP_HEAD.size
        if raw[at:at + long] != name:
            return None
        at += long
        data, at, name = raw[at:at + packed], at + packed, name.decode("ascii")
        if name in out or not named.fullmatch(name) or how not in (0, 8):
            return None
        if how == 8:
            undo = zlib.decompressobj(-15)
            data = undo.decompress(data, full + 1)
            if not undo.eof or undo.unused_data:
                return None  # more than it says, or bytes behind the packed ones
        if len(data) != full or zlib.crc32(data) != crc:
            return None
        left -= full
        out[name] = data
    return out if (at, entry) == (start, start + size) else None


def _runs(data):
    """The readable text in bytes that are no text, one run a line; the space keeps two of them from being one word."""
    return " \n".join(run.replace(b"\0", b"").decode("ascii") for run in _DOC_RUN.findall(data))


class _Read(list):
    """What a reader sees, piece by piece; None where two pieces may be one word or two."""

    def append(self, piece):
        if len(self) >= DOC_TEXT:
            raise ValueError("too long")  # a small file can unpack to millions of tags
        if piece is not None or self and self[-1] not in (None, "\n"):
            super().append(piece)

    def ways(self):
        return ["".join(piece or "" for piece in self)] \
            + ["".join("\n" if piece is None else piece for piece in self)] * (None in self)

    def bare(self):
        """The same with every tag as nothing and as a space, for the key patterns alone: words run together here."""
        words = [piece.strip() for piece in self if piece and not piece.isspace()]
        return ["".join(words), " ".join(words)]


def _xml_read(text):
    """(the text of one office part as its reader sees it, the same for the key patterns): the runs of a paragraph
    joined. What is no shown text (a deleted word, a field's code, a number) is read on its own, so that it is not glued
    to the text around it."""
    shown, aside, every, last, was = _Read(), _Read(), _Read(), [""], [""]

    def edge(tag):
        if tag in _DOC_BLOCK:
            shown.append("\n")
            aside.append("\n")
        elif tag in _DOC_SOFT:
            shown.append(None)

    def start(tag, _attrs):
        last[0] = tag.rpartition(":")[2]
        edge(last[0])
        if last[0] == "noBreakHyphen":
            shown.append("-")
            every.append("-")

    def end(tag):
        last[0] = ""
        edge(tag.rpartition(":")[2])

    def data(got):
        every.append(got)
        if last[0] == "t":
            shown.append(got)
        elif got.isspace():
            return  # the line ends between two elements are not text
        else:
            if was[0] != last[0]:
                aside.append("\n")
            aside.append(got)
            shown.append(None)
        was[0] = last[0]
    parser = expat.ParserCreate()  # raises on anything that is not well formed: not sent
    parser.buffer_text = True
    parser.StartElementHandler, parser.EndElementHandler, parser.CharacterDataHandler = start, end, data
    parser.Parse(text, True)
    return shown.ways() + aside.ways(), shown.bare() + every.bare()


class _Page(HTMLParser):
    """The text of a page as its reader sees it: tags and comments dropped, blocks on lines of their own."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.line = _Read(), None

    def handle_starttag(self, tag, attrs):
        if tag in ("text", "tspan"):  # a picture's text: another height is another line
            at = dict(attrs)
            line, step = at.get("y", self.line), at.get("dy") or "0"
            if tag == "text" or line != self.line or not re.fullmatch(r"[-+]?[0.]+[a-z%]*", step):
                self.out.append("\n")
            elif "x" in at:
                self.out.append(None)
            self.line = line
        else:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in _DOC_BLOCK:
            self.out.append("\n")
        elif tag not in _DOC_INLINE and tag != "tspan":
            self.out.append(None)

    def handle_data(self, data):
        self.out.append(data)

    def unknown_decl(self, data):
        self.out.append(data.removeprefix("CDATA["))  # shown in an .svg


def _loose(text):
    """text with the escapes of a web address and of a script resolved."""
    def one(got):
        code = got[1] or got[2]
        return chr(int(code, 16)) if code else " " if got[3] else got[4]
    text = _DOC_ESCAPE.sub(one, urllib.parse.unquote(text))
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")  # an emoji is two escapes


def _decoded(lines):
    """The lines that say something else once character references, and then escapes too, are resolved."""
    plain = [html.unescape(line) for line in lines if "&" in line]
    loose = [_loose(html.unescape(line)) for line in lines if "%" in line or "\\" in line]
    return [" \n".join(form) for form in (plain, loose) if form]


def _embedded(text):
    """The looks at the pictures embedded in text; None when it embeds anything else. Raises for data that is not whole
    base64."""
    flat = re.sub(r"[\s\\]+", "", _loose(html.unescape(text)))
    looks, done = [], 0
    for link in _DOC_LINK.finditer(flat):
        if link.start() < done:
            continue  # the second half of the link just read
        got = _DOC_PICTURE.match(flat, link.start())
        if got is None:
            return None
        data, done = base64.b64decode(got[2], validate=True), got.end()
        if not _DOC_SIGNS[got[1].lower()].match(data):
            return None
        looks += (_runs(data), *_decoded([_runs(data)]))  # a picture's own notes are XML
    return looks


def _doc_text(name, raw):
    """([the file as a reader sees it], [the same raw and decoded], [as read, for the key patterns alone]), or None for a
    file that is not in the form its kind has. Raises for one that cannot be read at all."""
    named = _DOC_MEMBERS.get(name[-5:])
    if named is None:
        text = raw.decode("utf-8-sig")
        if len(text) > DOC_TEXT:
            return None  # before it is parsed
        reads, looks, bare = [text], [], []
        if name.endswith((".html", ".svg")):
            page = _Page()
            page.feed(text + "\n")
            if page.rawdata:
                return None  # a tag, comment or script without an end: what a reader sees cannot be told
            reads, looks, bare = page.out.ways(), [text], page.out.bare()
        elif name.endswith(".md"):
            looks.append(_DOC_MARKDOWN.sub(r"\1", text))
        inner = _embedded(text)
        return None if inner is None else (
            reads, looks + inner + [form for form in _decoded([text]) if form != text], bare)
    parts = _members(raw, named)
    if parts is None:
        return None
    reads, looks, bare = [], [_runs(raw)], []
    for part, data in parts.items():
        if part.endswith(".jpeg"):
            if not data.startswith(b"\xff\xd8\xff"):
                return None
            looks += (_runs(data), *_decoded([_runs(data)]))  # a picture's own notes are XML
            continue
        text = data.decode("utf-8")
        if "<!" in text:
            return None  # no producer writes a comment, CDATA or DOCTYPE
        if part == "[Content_Types].xml":
            text = _DOC_VALUE.sub(lambda value: '=""' if value[1] in _DOC_TYPES else value[0], text)
        read, glued = _xml_read(text)
        reads += read
        bare += glued
        # every character but the angle brackets stays; as line ends they keep a tag and a text two words
        bits, size = {}, 0  # each once: a sheet repeats its tags for every cell
        for bit in re.finditer("[^<>]+", text):
            if bit[0] not in bits:
                bits[bit[0]] = None
                size += len(bit[0])
                if size > DOC_TEXT:
                    return None
        inner = _embedded("<".join(bits))
        if inner is None:
            return None
        looks += inner
        looks += (form.replace(f'="{_DOC_FONT}"', '=""') for form in (" \n".join(bits), *_decoded(bits)))
    return ["\n".join(reads)], looks, bare


def _sk_key(form):
    """Whether an "sk-" key stands in form (folded, its case kept). One that stands free is a key as the phone filter
    has it; one glued to a letter or digit may be a word's end, so its run must hold a digit and an upper case letter."""
    look = talk_redact._lower(form)
    if _SK_FREE.search(look):
        return True
    for found in _SK_GLUED.finditer(look):
        run = slice(found.start() + len("sk-"), found.end())
        if len(look) != len(form):
            return True  # an ß became two letters: the run's own case cannot be told
        if re.search("[0-9]", look[run]) and any(map(str.isupper, form[run])):
            return True
    return False


def _sk_run(folded):
    """Whether an "sk-" that stands free in folded starts a key once the line ends are gone. The next free "sk-" does not
    end its run: each part holds 3 characters or more, so five of them hold the 15 that a key needs."""
    parts = [talk_redact._lower(talk_redact._joined(part)) for part in _SK_START.split(folded)[1:]]
    return any(_SK_FREE.match("".join(parts[n:n + 5])) for n in range(len(parts)))


def _keyed(text):
    """Whether a key stands anywhere in text, whatever is glued to it; also with the line ends gone, as the filter does.
    The table has the "sk-" pattern twice, from both of its sources: _sk_key and _sk_run answer for both."""
    folded = talk_redact._fold(text)[1]
    joined = talk_redact._joined(folded)
    if any(map(_sk_key, {folded, joined})) or _sk_run(folded):
        return True
    return any(shape.search(look) for form in {folded, joined}
               for look, shapes in zip((talk_redact._lower(form), form), _DOC_KEYS) for shape in shapes
               if not shape.pattern.startswith("sk-"))


def _doc_pieces(text):
    """text in pieces that overlap, so that a key across a cut is whole in one of them."""
    at = 0
    while len(text) - at > DOC_PIECE:
        yield text[at:at + DOC_PIECE].rstrip()  # a word at the cut is no word at a line's end
        at += DOC_PIECE - DOC_KEY
    yield text[at:]


class Documents:
    """talk_tg_out's documents port (TGDOC1). out_folder is where JARVIS writes its files (job_sources.out_root),
    store_folder lies inside the client's store root and holds a copy only while it is uploaded; redact is the phone
    filter, halt the host's stop event, jobs the Sources whose gate the upload goes through. A web address in a file
    is no reason to hold it back; a key or token is. Never raises; no reason is told or logged."""

    def __init__(self, client, redact, out_folder, store_folder, halt, *, jobs=None):
        self._client, self._redact, self._halt, self._jobs = client, redact, halt, jobs
        self._out, self._store = out_folder, store_folder
        for left in Path(store_folder).glob("tgdoc-????????.*"):  # mkstemp's names: a copy _send could not remove
            try:
                left.unlink()
            except OSError:
                pass  # still held: the next start tries again

    def send(self, name, chat_id):
        """One upload, no retry; True only when Telegram took it."""
        try:
            if self._halt.is_set() or type(name) is not str or not _DOC_NAME.fullmatch(name):
                return False
            raw = self._read(name)
            return raw is not None and self._clean(name, raw) and self._send(name, raw, chat_id)
        except Exception:  # noqa: BLE001 - no exception text: it could carry a path or the file
            return False

    def _read(self, name):
        """The file's bytes, or None: only a regular file (no link) directly in the output folder, 20 MiB at most."""
        path, cap = os.path.join(self._out, name), telegram_client.UPLOAD_CAPS["sendDocument"]
        seen = os.lstat(path)
        if not stat.S_ISREG(seen.st_mode):
            return None
        with open(path, "rb") as file:
            if not os.path.samestat(seen, os.fstat(file.fileno())):
                return None  # swapped for a link after the look
            raw = file.read(cap + 1)
        return raw if 0 < len(raw) <= cap else None

    def _clean(self, name, raw):
        got = _doc_text(name, raw)
        if got is None or max(sum(map(len, form)) for form in got[:2]) > DOC_TEXT:
            return False
        looks = [*got[0], *(piece for look in got[1] for piece in _doc_pieces(look))]
        return all(self._redact(look).flagged is False for look in looks) and not any(map(_keyed, [*looks, *got[2]]))

    def _send(self, name, raw, chat_id):
        handle, path = tempfile.mkstemp(prefix="tgdoc-", suffix=Path(name).suffix, dir=self._store)
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(raw)  # the bytes that were screened, whatever happens to the file meanwhile

            def upload(_title=None):
                if self._halt.is_set():  # set while the job gate waited
                    raise RuntimeError("halt")  # the job ends as failed, send() answers False
                return self._client.upload("sendDocument", chat_id, path, name)

            sent = upload() if self._jobs is None else self._jobs.send_to_phone("dosya", upload)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass  # still held by a scanner: the answer below stays true
        return type(sent) is telegram_client.Ok


def phone_wiring(index, tg, wall, root, *, jobs=None):
    """service_host: LocalService's phone kwargs, {} when K24 is off (no client) or there is no index. An attempt
    a stopped process left "sending" turns "failed" first. The upload goes through PhoneSends' job gate
    (JOBSRC1FIX) when jobs is the Sources: the wrap covers call() only, so the sender asks send_to_phone itself."""
    try:
        if type(tg) is not dict or tg.get("client") is None or index is None:
            return {}
        phone_recover(index, tg["delivery_log"])
        sender = PhoneSender(index, tg, wall, Path(root) / "data" / "talk_attachments",
                             jobs=jobs if isinstance(jobs, job_sources.Sources) else None)
        return {"phone": sender.claim, "phone_ready": lambda: True, "attachments": index}
    except Exception:  # noqa: BLE001 - phone off, Telegram unchanged
        return {}


def documents_wiring(tg, out_root, root, halt, *, jobs=None):
    """service_host: the one Documents port of this start, or None without a client or an output folder. Its copies get
    a folder of their own inside the client's store root: Documents removes what an earlier process left there, and
    nothing else may live or be looked for in it (CDX-TGDOC1FIX2 F1, F2). The client is the bare one, as in
    phone_wiring: the job gate comes from jobs, the stop check from halt."""
    try:
        if type(tg) is not dict or tg.get("client") is None:
            return None
        out = out_root(root, root)
        if type(out) is not str or not out:
            return None
        store = Path(root) / "data" / "talk_attachments" / "telegram_documents"
        store.mkdir(parents=True, exist_ok=True)
        return Documents(tg["client"], tg["redact"], out, store, halt,
                         jobs=jobs if isinstance(jobs, job_sources.Sources) else None)
    except Exception:  # noqa: BLE001 - no documents, Telegram unchanged
        return None


def phone_recover(index, delivery_log):
    """At start: an attempt left "sending" by a stopped process is "failed" (never re-sent); the count."""
    try:
        lines = delivery_log.read()
    except Exception:  # noqa: BLE001
        return 0
    done = 0
    for line in lines if type(lines) in (list, tuple) else ():
        if type(line) is not dict:  # a foreign log line is skipped, never the whole recovery
            continue
        key, aid = line.get("key"), line.get("attachment_id")
        if type(key) is not str or not key.startswith(PHONE_KEY) or len(key) > 256 or type(aid) is not str:
            continue
        rec = index.get(aid)
        if type(rec) is talk_attach_index.AttachRecord and rec.phone == "sending":
            done += type(index.mark_phone(aid, "failed")) is talk_attach_index.AttachRecord
    return done
