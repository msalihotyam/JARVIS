"""FACEBIND1: the window's local service (stage A): the conversation core runs in the window process.

The window sees the same shape as port.FakeService: view() and send(command). A send_text
becomes one PC inbox item ("<boot>-<n>", never the user's text); one worker thread runs the
core steps of jarvis.talk_core through jarvis.talk_boundary and publishes the latest
ViewModel. set_mode / resize stay local; topic_open switches an injected focus store
(talk_focus.FocusState.apply; recap has no summary producer on main); every other command is
refused, never dropped.
One service per log directory: an OS file lock under <root>/talk/state, released by the OS
when its process dies. No network, no process start: the brain port is injected.
"""
from __future__ import annotations

import json
import os
import queue
import secrets
import threading
import time
from pathlib import Path

import jarvis.as_picture as as_picture
import jarvis.brain_local as brain_local
import jarvis.brain_warm as brain_warm
import jarvis.conv_request as conv_request
import jarvis.correction_target as correction_target
import jarvis.face.board_src as board_src
import jarvis.face.jobs_view as jobs_view
import jarvis.face.outbox as face_outbox
import jarvis.face.pane_feed as pane_feed
import jarvis.face.proposals as face_proposals
import jarvis.face.voice_cmd as voice_cmd
import jarvis.output_file as output_file
import jarvis.owned_process as owned_process
import jarvis.router_tr as router_tr
import jarvis.talk_topics_src as talk_topics_src
import jarvis.voice_job as voice_job
from jarvis.brain_port import FAILURES, BrainPort, Failure, Packets, Reply, _landed
from jarvis.brain_standby import BrainStandby
from jarvis.face.port import (CHIP_KINDS, CHIP_STATES, HOLO_KINDS, JOB_RUNNING_CAP, LOCAL_DEVICE, MAX_HOLO_CHARS,
                              MAX_LABEL_CHARS, MAX_SIZE,
                              PHONE_STATES, SENT_IDS, SPEECH_STATES, WINDOW_ROWS, Chip, Command, Refusal, Row, ViewModel,
                              common_view, device_view, is_canonical_alert, is_canonical_holo, is_device,
                              is_workbook, present, validate)
from jarvis.face.port import clean as _clean_text
from jarvis.job_registry import TITLE_CAP, Job, build_view, make_job
from jarvis.talk_boundary import REPLY_CAP, KeyedLog, config, wrap
from jarvis.talk_core import start
from jarvis.talk_focus import Action, Decision, Intent, Proposal
from jarvis.talk_packet import DELIMITER, HEADER, Packet, build_packet, turn_size

if os.name == "nt":
    import msvcrt
else:
    import fcntl

POLL_SECONDS = 0.05  # items still in the inbox: look again soon, never spin
IDLE_SECONDS = 1.0  # nothing to do: sleep until a send wakes the worker
BACKOFF_SECONDS = 0.5  # after a step raised
LOG_NAME = "pc_keyed.jsonl"
LOCK_NAME = "local_service.lock"
LOCK_OFFSET = 1 << 20  # the locked byte lies past the pid / boot text (msvcrt locks are mandatory)
MAX_AFTER_MS = 2**50  # a larger stored time has no exact successor through float seconds: refuse to start
FEED_SECONDS = 5.0  # FACEPANEHOOK1: the pane feed is read at most this often
_NEVER_FED = object()  # not None: a clock that returns None must not reopen the gate
DETAIL_SECONDS = 2.0  # AC3WIRE1: the running jobs' detail is read at most this often while nothing is sent
CORRECTIONS_DEPTH = 8  # AC3WIRE1: corrections accepted and not yet handed to their job
PANE_KEYS = frozenset({"board", "remaining", "topics"})
BOARD_NAME = "conveyor_board.json"  # under <root>/build/pano
PAGE_ROWS = 100  # FACECILA4C: one show_older step
REFEED_BUDGET_CHARS = 150_000  # N5REFEED1: the whole brain packet's character budget, counted after its cleaning
REFEED_MAX_TURNS = 100_000  # large on purpose: the budget alone decides how many past turns ride along
REFEED_FOCUS = "pc"  # one packet focus for PC and phone turns; TOPICWIRE1 leaves out other topics' turns before it
_ATT_KINDS = frozenset({"png", "jpg", "webp"})  # ATTBRAIN1: the brain's viewable kinds (a test pins them to its map)
_ATT_MAX = 64  # ATTBRAIN1: the brain's per-turn attachment cap (a test pins it)


class _NoFocus:
    """Topics holder until a focus store is wired in: an empty topics pane."""
    focus = None


def _holder(focus):
    """The focus holder (a .focus and a callable .apply), else None."""
    try:
        return focus if hasattr(focus, "focus") and callable(getattr(focus, "apply", None)) else None
    except Exception:  # a hostile holder is no holder
        return None


def _no_time():
    return None  # no datetime clock here: the board pane shows its values flagged stale


def default_feed(root, clock, focus=None):
    """FACEPANEHOOK1 / HOSTFEED1: one pane feed over <root>/build/pano's board file, the topics of
    focus (none: an empty topics pane) and <root>/talk/state. Builds without reading; a Feed or None, never raises.
    """
    try:
        pano, talk = Path(root) / "build" / "pano", Path(root) / "talk"
        feed = pane_feed.make(board_src.loader(pano / BOARD_NAME, _no_time, pano_dir=pano),
                              talk_topics_src.loader(_NoFocus() if focus is None else focus), talk / "state", clock,
                                     proposals_load=lambda: face_proposals.newest(talk / "inbox"), inbox_dir=talk / "inbox", item_id=face_proposals.item_id)
        return feed if type(feed) is pane_feed.Feed else None
    except Exception:  # a bad root or a raising source factory: no feed, the service still starts
        return None


def _readable(text):
    """The text as a window shows it whole: an odd space is a space, an emoji's joiner is not drawn. Any other hidden
    character stays, so such a text never equals the shown one."""
    return "".join(" " if c.isspace() and c not in "\n\t" else c for c in text if c not in "\u200d\ufe0e\ufe0f")


def _speech_error(reason):
    """A speech error the view shape accepts (a clean str of 1..40 chars), else engine_error."""
    ok = type(reason) is str and 0 < len(reason) <= 40 and reason.isascii() and reason.isprintable()
    return reason if ok else "engine_error"


SEND_IDS = 64  # NITROONCE1: send ids remembered per device, the oldest answered one goes first
SEND_WAIT = 2.0  # NITROONCE1: how long a second press waits for the answer of the first (the window gives up at 5)
_HOLO_SUFFIXES = {".md": "text", ".csv": "table", ".svg": "image"}  # any other suffix goes to the opener as it is


def _holo_card(got, name, root):
    """E2WIRE1: the checked file of the opener's answer as the card of the view model, or a Refusal.

    The bytes come from output_file with its own checks (one link, no reparse point, same file), never by got.path.
    A picture is refused: the model's own svg is never drawn unchecked, and nothing here hands over a checked copy."""
    if got.kind not in HOLO_KINDS:
        return Refusal("picture_not_checked")
    if type(got.path) is not str:  # an opener without a path has checked nothing
        return Refusal("unreadable")
    data = output_file.read(root, name)
    if type(data) is not bytes:
        return Refusal("not_available")
    if len(data) > MAX_HOLO_CHARS:
        return Refusal("too_large")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return Refusal("not_text")
    card = {"kind": got.kind, "title": _clean_text(name, MAX_LABEL_CHARS, newlines=False),
            "text": _clean_text(text.replace("\r\n", "\n").replace("\r", "\n"), MAX_HOLO_CHARS)}
    return card if is_canonical_holo(card) else Refusal("empty")


QUEUE_DEPTH = 3  # TURNQUEUE1R: typed turns that may wait behind the one being asked
TURN_LANE = True  # TURNLANE1: brain asks run on a lane thread; False is the single-worker path (rollback)


class _Claim:
    """NITROONCE1: one send id a device claimed: its text and, once done is set, what the first send was answered
    (None: it raised, so nobody knows)."""

    __slots__ = ("text", "done", "answer")

    def __init__(self, text):
        self.text, self.done, self.answer = text, threading.Event(), None


class Inbox:
    """In-memory PC inbox: take() never removes an item, only ack(id) does."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items = []
        self.duplicates = 0  # TURNQUEUE1R: re-puts of an id already waiting, dropped

    def put(self, item):
        new = dict(item)
        with self._lock:
            rid = new.get("id")
            if type(rid) is str and any(type(old.get("id")) is str and old["id"] == rid for old in self._items):
                self.duplicates += 1  # TURNQUEUE1R: a recovery re-put racing its send is one turn, never asked twice
                return
            self._items.append(new)

    def take(self, limit):
        with self._lock:
            return [dict(item) for item in self._items[:limit]]

    def ack(self, item_id):
        with self._lock:
            self._items = [item for item in self._items if item["id"] != item_id]


class KeyedFile:
    """Keyed JSONL log: one ASCII JSON object per line, the first line under a key wins.

    Single writer (the instance lock), so the key index is loaded once and kept in memory.
    Stage A limit: when fsync fails after a flush, append answers "unknown" but a reload may
    still see the page-cached line, so the core can treat it as stored; the inbox is in memory,
    so holding the item would only allow an in-process retry, not durability.
    """

    def __init__(self, path):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._lines = None  # key -> line, in file order
        self._newline = False  # the file ends mid-line: start the next write on a new line
        self.beside = None  # DAYKEEP1: key -> the note line that goes into the same write, right after it; or None

    def _load(self):
        if self._lines is None:
            try:
                data = self._path.read_bytes()
            except FileNotFoundError:
                data = b""
            lines = {}
            for raw in data.split(b"\n"):
                try:
                    line = json.loads(raw.decode("ascii"))
                except (ValueError, RecursionError):  # one bad record never makes the whole log unreadable
                    continue
                if type(line) is dict and type(line.get("key")) is str:
                    lines.setdefault(line["key"], line)
            self._lines, self._newline = lines, bool(data) and not data.endswith(b"\n")
        return self._lines

    def read(self):
        with self._lock:
            return [dict(line) for line in self._load().values()]

    def get(self, key):
        with self._lock:
            line = self._load().get(key)
            return "absent" if line is None else dict(line)

    def append(self, key, line):
        with self._lock:
            lines = self._load()
            if key in lines:
                return "exists"
            blob = ("\n" if self._newline else "") + json.dumps(line) + "\n"  # ensure_ascii: lone surrogates escaped
            note = self.beside(key) if self.beside is not None else None
            if note is not None and note["key"] not in lines:  # one write: a cut leaves the line without its note, never the reverse
                blob += json.dumps(note) + "\n"
            else:
                note = None
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="ascii", newline="\n") as handle:
                    handle.write(blob)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                self._lines = None  # a partial write may have landed: reload before the next answer
                return "unknown"
            lines[key], self._newline = dict(line), False
            if note is not None:
                lines[note["key"]] = note
            return "ok"


class InstanceLock:
    """One service per log: an OS lock on one byte, held for the service's lifetime."""

    def __init__(self, fd):
        self._fd = fd

    @classmethod
    def take(cls, state_dir, boot):
        """An InstanceLock, or Refusal("busy") while another live service holds it."""
        state_dir = Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(state_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.lseek(fd, LOCK_OFFSET, os.SEEK_SET)  # past the pid / boot text, which stays readable
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return Refusal("busy")
        # a dead holder's lock was released by the OS: its pid / boot are simply overwritten
        data = json.dumps({"pid": os.getpid(), "boot": boot}).encode("ascii")
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, data)
            os.ftruncate(fd, len(data))
        except OSError:
            os.close(fd)  # closing releases the lock: never leak a held lock
            raise
        return cls(fd)

    def release(self):
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                os.lseek(fd, LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass  # nosec B110 - closing the handle releases the lock anyway
        os.close(fd)


class _BrainFailed(Exception):
    """The brain port answered a Failure: the boundary turns this into a failed reply.

    FAILCODE1: code is a brain_port.FAILURES key; anything else (unknown, non-str) is "internal".
    """

    def __init__(self, code="internal"):
        super().__init__()
        self.code = code if type(code) is str and code in FAILURES else "internal"


# N5DORAGATE1: the one system line of a turn the Dora gate kept from the brain (window and phone copy)
DORA_NOTE = "Dora verisi gibi görünüyor, beyne gönderilmedi"

# FAILSHOW1: a failed turn's row (window and phone copy) is one short word for its kept FAILCODE1 code
FAIL_WORDS = {"busy": "meşgul", "timeout": "zaman aşımı", "internal": "beyin hatası", "exit": "beyin hatası",
              "runner_failed": "beyin hatası", "dora": "Dora kapısı", "empty": "boş yanıt",
              "unreadable": "okunamadı", "limit_turns": "çok adım sürdü, sonuç çıkmadı",
              "limit_budget": "tur bütçesi doldu"}
UNKNOWN_FAIL_WORD = "bilinmeyen hata"
# AUTOUP1BC (K231-4, option C): a quality failure shows one fixed retry line; nothing is re-run
QUALITY_CODES = frozenset({"empty", "unreadable", "timeout"})
RETRY_HINT = "Yüksek çabayla denenebilir."


def fail_word(code):
    """The fixed word for a failure code; any other value (unmapped, non-str, absent) -> UNKNOWN_FAIL_WORD."""
    return FAIL_WORDS[code] if type(code) is str and code in FAIL_WORDS else UNKNOWN_FAIL_WORD


def fail_text(code):
    """fail_word plus RETRY_HINT for an exact-str quality code; never raises."""
    word = fail_word(code)
    return word + "\n" + RETRY_HINT if type(code) is str and code in QUALITY_CODES else word


# HONEYTOK1: a bait stop reaches the phone as STOP_WORD only and the window as one fixed system row.
STOP_WORD = "güvenlik durdurması"
STOP_ROW = "Güvenlik durdurması: beyin ayrılmış bir dosyaya uzandı"


# E1WIRE2: keep-warm pings stay off. Each one costs quota without a word from him, and he wants the measurement
# first (S50, 25 Dec). Off: nothing is sent and the session closes at its own time.
# FIRST THING TO DO before this is ever switched on (F7): bind the ping to the session it is due for. Today it goes
# through the port's general ping and the id is compared only afterwards, so it could reach another session.
PING = False
_PING_TEXT = "Yalnızca 'tamam' yaz."
_PING_TURN = object()  # a mark on the turn lane, never a turn key
_ONE_CHAT = "pc"  # the store keeps no turns per topic: every turn belongs to one conversation


def write_synced(path, data):
    """E1WIRE2RLFIX: data as the whole of path, on the disk before this returns; an OSError when that failed."""
    with open(path, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _chat_id(topic):
    """brain_warm's chat id of a topic title (the topic pane's own id: a title may hold any character); None stays."""
    return None if topic is None else talk_topics_src._topic_id(topic)


class WarmState:
    """E1WIRE2: the one warm-session state of a service. One leaf lock guards every change.

    A call that can end warm answers True when it did, exactly once per end: the caller then says the closing line.
    """

    def __init__(self, clock=time.monotonic):
        self._clock, self._lock = clock, threading.Lock()
        self._state, self._turn, self._last = brain_warm.OFF, 0, None
        self._seen = ("", frozenset())  # session id -> the question keys that session was sent
        self._round, self._ended = 0, threading.local()  # E1WIRE2RLFIX: one number per opening and per end of warm

    def _put(self, new):
        """Under the lock: take new, a refusal changes nothing; True when this ended warm."""
        if type(new) is brain_warm.Refused:
            return False
        was, self._state = self._state.on, new
        if was is not new.on:
            self._round += 1
            if was:
                self._ended.round = self._round  # the end this thread's caller is about to tell
        return was and not new.on

    def closing(self):
        """E1WIRE2RLFIX: called once by the thread that just ended warm, before it tells that end. False when warm was
        opened again in between: the new session is then not this end's to drop, and no closing line is due."""
        with self._lock:
            mine, self._ended.round = getattr(self._ended, "round", None), None
            return mine is None or mine == self._round

    def is_open(self):
        with self._lock:
            return self._state.on is True

    def kept(self):
        """The one session whose record may stay: "" for none; None while a warm turn runs (its id may still be new)."""
        with self._lock:
            return None if self._state.on and self._state.busy else self._state.session

    def leave(self, chat):
        """Before his word opens warm for chat: end a warm whose time has passed or that is another chat's."""
        with self._lock:
            if self._state.on and self._state.chat != chat:
                return self._put(brain_warm.turn_off())
            return self._put(brain_warm.tick(self._state, self._clock()))

    def local(self, chat):
        """An answer without the brain starts the silence count like any other; it never reopens an ended session.
        E1WIRE2RLFIX: such an answer in another topic ends the open session, as a brain turn there does. True when
        warm ended."""
        with self._lock:
            now = self._clock()
            live = brain_warm.tick(self._state, now)
            if type(live) is not brain_warm.State:
                return False
            if live.on and live.chat != chat:
                return self._put(brain_warm.turn_off())
            if live.chat == chat:  # turn_on refuses ""
                self._put(brain_warm.turn_on(live, chat, now))
            return False

    def on(self, chat):
        """True when warm is now on for chat."""
        with self._lock:
            self._put(brain_warm.turn_on(self._state, chat, self._clock()))
            return self._state.on and self._state.chat == chat

    def hold(self, chat, minutes):
        """Keep the session of chat open for minutes (brain_warm cuts them at its cap); turns warm on when needed.
        Minutes it refuses change nothing."""
        with self._lock:
            now, new = self._clock(), self._state
            if not (new.on and new.chat == chat):
                new = brain_warm.turn_on(new, chat, now)
            if type(new) is not brain_warm.Refused:
                new = brain_warm.hold(new, chat, minutes, now)
            self._put(new)
            return type(new) is not brain_warm.Refused and self._state.on

    def off(self):
        with self._lock:
            return self._put(brain_warm.turn_off())

    def begin(self, chat):
        """(turn number, session id to resume, warm just ended); 0 and "" for a turn outside the warm session."""
        with self._lock:
            if chat is None:  # a turn of an unknown topic: fail closed
                return 0, "", self._put(brain_warm.turn_off())
            now = self._clock()
            held = brain_warm.session_for(self._state, chat, now)
            self._turn += 1
            closed = self._put(brain_warm.begin(self._state, chat, now, self._turn))
            mine = self._state.turn == self._turn
            return (self._turn, held if type(held) is str else "", closed) if mine else (0, "", closed)

    def seen(self, session):
        with self._lock:
            return self._seen[1] if session and self._seen[0] == session else frozenset()

    def finish(self, chat, turn, ok, session, keys):
        """End turn: keys are the questions session now holds. True when warm ended."""
        try:
            held = frozenset(keys)
        except TypeError:  # unreadable keys: a failed turn, never one that runs for ever
            ok, session, held = False, "", frozenset()
        with self._lock:
            new = brain_warm.finish(self._state, chat, ok, session, self._clock(), turn)
            if type(new) is not brain_warm.Refused and new.on and ok:
                self._seen = (session, held)
            return self._put(new)

    def tick(self, job):
        """Once per worker step: the silence counter stands still while job runs. True when warm ended."""
        with self._lock:
            now, last = self._clock(), self._last
            self._last = now
            if not self._state.on:
                return False
            if job and last is not None and self._put(brain_warm.still(self._state, now - last, now)):
                return True
            return self._put(brain_warm.tick(self._state, now))

    def field(self):
        """The view's warm field, or None while warm is off. The minutes are those to the time that really ends the
        session if nobody writes: the silence time, cut by the safety time; a running turn counts as ending now."""
        with self._lock:
            if not self._state.on:
                return None
            now, state = self._clock(), self._state
            left = brain_warm.closes_at(state._replace(busy=False, idle_from=now) if state.busy else state) - now
            return {"on": True, "minutes": min(30, max(0, int(-(-left // 60))))}

    def due(self):
        """The session a ping is due for now, or ""."""
        with self._lock:
            now = self._clock()
            at = brain_warm.next_ping(self._state, now)
            return self._state.session if at is not None and at <= now else ""

    def pinged(self, ok, session):
        with self._lock:
            return self._put(brain_warm.pinged(self._state, ok, self._clock(), session))


class Refeed:
    """N5REFEED1FIX2: the hop beneath job_sources.BrainTurns over the brain port. It sends the refeed
    packet _PortBrain hands it for this thread's ask, so the job above records the raw question."""

    def __init__(self, port):
        self._port = port
        self._slot = threading.local()

    def __getattr__(self, name):  # _runner (stop), counters (busy) and the rest stay the port's
        return getattr(self.__dict__.get("_port"), name)  # never self._port: a half-built hop must not recurse

    def hand(self, entry, packet):
        self._slot.packet = (entry, packet) if entry and type(packet) in (str, Packets) else None

    def ask(self, text, entry=""):
        held, self._slot.packet = getattr(self._slot, "packet", None), None  # one use: never a later ask's
        send = held[1] if held is not None and entry and held[0] == entry else text
        return self._port.ask(send, entry=entry) if entry else self._port.ask(send)


_PORTS = (BrainPort, BrainStandby)  # BRAINSTANDBY1: exact types; the standby wrapper screens and refeeds like a port


class _PortBrain:
    """Raw brain over a jarvis.brain_port.BrainPort: ask(text) -> the reply text."""

    def __init__(self, port):
        self._port = port
        self._outputs, self._olock = {}, threading.Lock()  # BRAINOUTCHIP1: reply key -> (names, states)
        self._writers = {}  # TGMODELLINE2: reply key -> (model id, effort) of the call that wrote it; memory only

    def _hops(self):
        """The port, the one wrapper hop beneath it and, beneath a Refeed hop, its port."""
        second = getattr(self._port, "_port", None)
        return self._port, second, (second.__dict__.get("_port") if type(second) is Refeed else None)

    def screen(self, text):
        """N5DORAGATE1FIX: False when the BrainPort's Dora screen refuses text; a brain without one passes."""
        try:
            port = next((p for p in self._hops() if type(p) in _PORTS), None)
            return port.screen(text) is True if type(port) in _PORTS else True
        except Exception:  # noqa: BLE001 - fail closed
            return False

    def _feed(self):
        """N5REFEED1FIX2: the Refeed hop over a BrainPort (itself or beneath the one wrapper hop), else None."""
        for hop in self._hops()[:2]:
            if type(hop) is Refeed and type(hop.__dict__.get("_port")) in _PORTS:
                return hop
        return None

    def refeeds(self):
        """N5REFEED1: True when a BrainPort takes the packet with no job wrapper above it recording it."""
        try:
            return type(self._port) in _PORTS or self._feed() is not None
        except Exception:  # noqa: BLE001 - fail closed: the question alone, as before
            return False

    def ask(self, text, entry="", packet=None, ids=()):
        # A gated turn (or its retry) ends on the note; a refused retry target never reaches a job wrapper's record.
        halves = (packet.full, packet.new) if type(packet) is Packets else () if packet is None else (packet,)
        if text == DORA_NOTE or not self.screen(text) or not all(self.screen(half) for half in halves):
            return DORA_NOTE
        feed = self._feed() if packet is not None else None
        if packet is not None and ids and feed is None:  # ATTBRAIN1: image ids reach any port under a Refeed hop
            feed = next((h for h in self._hops()[:2] if type(h) is Refeed), None)
            if feed is None and getattr(self._port, "_port", None) is None:
                text = packet  # a bare port: nothing above it records the question
        if packet is not None and type(self._port) in _PORTS:
            text = packet  # no wrapper above the port: nothing records the question
        elif feed is not None:
            feed.hand(entry, packet)  # N5REFEED1FIX2: BrainTurns records text, the port beneath gets the packet
        try:
            if not entry:
                got = self._port.ask(text)
            else:
                try:
                    got = self._port.ask(text, entry=entry)
                except TypeError:  # BrainPort.ask never raises: only a one-argument port (_NoBrain) lands here
                    got = self._port.ask(text)
        finally:
            if feed is not None:
                feed.hand(entry, None)  # a busy or refused ask never leaves the packet for a later one
        if type(got) is Reply and got.text.strip() != STOP_WORD:  # a brain cannot fake the stop
            self._keep(entry, got.outputs, got.output_states)
            self._keep_writer(entry, got.writer)
            return got.text
        if type(got) is Failure and got.code == "dora":
            return DORA_NOTE  # N5DORAGATE1: the turn ends on this one line, never the refused text
        if type(got) is Failure and got.code == "security_stop":
            return STOP_WORD
        raise _BrainFailed(getattr(got, "code", None))  # FAILCODE1: Failure.code or a Refused's code

    def drop_session(self):
        """TOPICWIRE1: the port's next ask starts a fresh session; False when there is none to drop. Never raises."""
        try:
            port = next((p for p in self._hops() if type(p) in _PORTS), None)
            return port is not None and port.drop_session() is True
        except Exception:  # noqa: BLE001 - the switch or the turn that asked for it goes on
            return False

    def session(self):
        """E1WIRE2: the session id the port's next ask would resume, or ""."""
        try:
            port = next((p for p in self._hops() if type(p) in _PORTS), None)
            held = None if port is None else port.session
            return held if type(held) is str else ""
        except Exception:  # noqa: BLE001 - fail closed: the turn starts cold
            return ""

    def ping(self):
        """E1WIRE2: one keep-warm call, beneath the job hop: no job row, no talk line. True when it was answered."""
        try:
            port = next((p for p in self._hops() if type(p) in _PORTS), None)
            return port is not None and type(port.ask(_PING_TEXT)) is Reply
        except Exception:  # noqa: BLE001 - an unanswered ping
            return False

    def _keep(self, entry, names, states=()):
        if names and type(names) is tuple and type(entry) is str and entry.startswith("in:pc:"):
            whole = type(states) is tuple and len(states) == len(names)  # XLSXLABEL1: one state per file, or none
            kept = tuple(s if type(s) is str and s in CHIP_STATES else "" for s in states) if whole else ()
            with self._olock:
                self._outputs["reply:" + entry[6:]] = (names, kept)
                while len(self._outputs) > 256:
                    del self._outputs[next(iter(self._outputs))]

    def _keep_writer(self, entry, writer):
        """TGMODELLINE2: note it before the core writes the reply; an unknown one takes an earlier ask's away."""
        if type(entry) is not str or not entry.startswith("in:pc:"):
            return
        with self._olock:
            self._writers.pop("reply:" + entry[6:], None)
            if writer:
                self._writers["reply:" + entry[6:]] = writer
                while len(self._writers) > 256:
                    del self._writers[next(iter(self._writers))]

    def writer_of(self, key):
        """TGMODELLINE2: (model id, effort) of the call that wrote the reply key, or ()."""
        with self._olock:
            return self._writers.get(key, ()) if type(key) is str else ()

    def files_note(self, key):
        """DAYKEEP1: the note line that keeps a reply's file names and states beside it in the record, or None.

        A line of its own, like the recovery notes: talk_boundary takes a record of exactly four fields, so a fifth one in
        the reply's line would cost an older build the whole reply; a line it does not know it leaves out."""
        with self._olock:
            names, states = self._outputs.get(key, ((), ())) if type(key) is str else ((), ())
        if not names:
            return None
        return {"key": "files:" + key[len("reply:"):],
                "files": [[name, state] for name, state in zip(names, states or ("",) * len(names))]}

    def restore(self, log):
        """DAYKEEP1: fill the chips of the newest replies from the record at start, and keep the coming ones in it. A
        doubtful entry drops the chips of its own row only."""
        log.beside = self.files_note
        try:
            lines = log.read()
        except Exception:  # noqa: BLE001 - an unreadable record costs the chips, never the start
            return
        for line in lines:
            got = _noted_files(line)
            if got is not None:
                self._keep("in:pc:" + line["key"][len("files:"):], *got)

    def outputs_for(self, key):
        """BRAINOUTCHIP1: the file names a reply's turn wrote (names only, never read back); () when none."""
        with self._olock:
            return self._outputs.get(key, ((), ()))[0] if type(key) is str else ()

    def output_states(self, key, names):
        """XLSXLABEL1: one port.CHIP_STATES value per name; names is the very tuple outputs_for(key) gave. () when
        none is known or that tuple is no longer kept, so a state is never read beside another turn's file."""
        with self._olock:
            files, states = self._outputs.get(key, ((), ())) if type(key) is str else ((), ())
        return states if files is names else ()


def _noted_files(line):
    """DAYKEEP1: (names, states) of a files note, or None. The same check as what the brain gives (brain_port._landed), but a
    name it would leave out makes the whole note doubtful: a part of the files is never shown as all of them."""
    if type(line) is not dict or type(line.get("key")) is not str or not line["key"].startswith("files:"):
        return None
    files = line.get("files")
    if type(files) is not list or any(type(x) is not list or len(x) != 2 for x in files):
        return None
    names, states = tuple(x[0] for x in files), tuple(x[1] for x in files)
    if any(type(s) is not str or s not in CHIP_STATES for s in states) or not names or _landed(names, ())[0] != names:
        return None
    return None if len(set(names)) != len(names) else (names, states)


def local_offset(now):
    """E1LOCALWIRE1: the local UTC offset in whole minutes at the wall time now."""
    return time.localtime(now).tm_gmtoff // 60


def _waits(lines, entry, topic_of):
    """E1LOCALWIRE1: the last reply JARVIS gave in entry's conversation asks something, or cannot be told.

    Any "?" in its last line counts, so a smile or a quote after the mark hides no question. Failed and system
    lines are no replies of JARVIS. topic_of is None when the store keeps no turns: all is one conversation.
    """
    topic = None if topic_of is None else topic_of(entry)
    if topic_of is not None and topic is None:
        return True  # which conversation this is stays unknown
    for line in sorted(lines.values(), key=lambda x: (x.time, x.key), reverse=True):
        turn = lines.get("in:pc:" + line.key[6:]) if line.key.startswith("reply:") else None
        if turn is None or line.kind != "reply":
            continue
        asked = "in:pc:" + turn.text if turn.kind == "retry" else turn.key  # a retry belongs to its target's topic
        if topic_of is None or topic_of(asked) == topic:
            return "?" in line.text.rstrip().rpartition("\n")[2]
    return False


def _refeed_turns(lines, entry, screen, same=None, keys=None):
    """Answered earlier turns, oldest first, as packet turns; each text passes the Dora screen on its own.

    TOPICWIRE1: with same, only turns whose question key it answers True for (a retried turn: its target's key).
    LONGFAST1: walked from the newest; once the kept texts alone are over the packet's budget no older one can stand
    in it, so the walk ends. The text that went over stays in: the builder drops it, and the packet is as before.
    E1WIRE2RLFIX: keys, a list, gets the question key of each packet turn, in step with the answer.
    """
    turns, size = [], 0
    for line in sorted(lines.values(), key=lambda x: (x.time, x.key), reverse=True):
        if size > REFEED_BUDGET_CHARS:
            break
        if not line.key.startswith("in:pc:") or line.key == entry:
            continue  # reply lines, notes and this turn's own question
        ask = lines.get("in:pc:" + line.text) if line.kind == "retry" else line
        reply = lines.get("reply:" + line.key[6:])
        if ask is None or ask.kind != "text" or reply is None or reply.kind != "reply" or reply.text == DORA_NOTE:
            continue  # refused, failed, gated or unanswered: never fed
        if same is not None and same(ask.key) is not True:
            continue  # another topic's turn, or one whose topic is not known
        for role, said in (("jarvis", reply.text), ("user", ask.text)):
            if type(said) is str and said.strip() and said != DORA_NOTE and screen(said) is True:
                turns.append({"focus": REFEED_FOCUS, "role": role, "text": said})  # a Dora hit drops this text only
                size += turn_size(role, said)
                if keys is not None:
                    keys.append(ask.key)
    if keys is not None:
        keys.reverse()
    return turns[::-1]


def _attach_ids(source, entry, screen=None):
    """ATTBRAIN1: ids of the image attachments bound to entry, deduped and capped; () when none or on any error.

    ATTBRAIN1FIX F2: with a screen, an id it does not pass is left out here, so all-refused ids ask as no ids.
    """
    try:
        if source is None or not entry:
            return ()
        ids = (r.attachment_id for r in source.for_entry(entry) if r.kind in _ATT_KINDS)
        ids = tuple(dict.fromkeys(i for i in ids if type(i) is str))[:_ATT_MAX]
        return ids if screen is None else tuple(i for i in ids if screen(i) is True)
    except Exception:  # noqa: BLE001 - fail closed: the turn asks as it did before
        return ()


def _placed(packet, keys):
    """E1WIRE2RLFIX: the question keys whose every text stands in packet: the builder keeps the newest turns that
    fit its size and count caps, so only the tail of keys got in. An unexpected count places none."""
    kept = (packet.count(DELIMITER) - HEADER.count(DELIMITER)) // 2 - 2  # less the utterance and attachment blocks
    if not 0 < kept <= len(keys):
        return set()
    return set(keys[len(keys) - kept:]) - set(keys[:len(keys) - kept])


def _refeed(lines, entry, text, screen, ids=(), same=None, placed=None):
    """N5REFEED1: the brain question as a talk packet carrying the earlier turns of the one keyed log.

    Input is the log rows the core already holds (no new read). A retry asks its target as today (F4);
    a text the screen refuses ends on the note in _PortBrain.ask. With no earlier turn passing and no
    bound image id, the question goes alone as before. A packet refusal ends the turn failed: the raw
    text is never sent in its place (F3). _PortBrain.ask screens the whole packet once more.
    """
    if type(text) is str and len(text) > REFEED_BUDGET_CHARS:  # REFEED150K1: the raw question is capped before any screen
        raise _BrainFailed("bad_packet")
    stored = lines.get(entry)
    if stored is None or stored.kind != "text" or text == DORA_NOTE or screen(text) is not True:
        return text
    keys = []
    turns = _refeed_turns(lines, entry, screen, same, keys)
    ids = tuple(i for i in ids if screen(i) is True)  # ATTBRAIN1: a digit-run id the screen refuses is left out, not the turn
    if not turns and not ids:
        return text
    got = build_packet({"focus": REFEED_FOCUS, "utterance": text, "budget": REFEED_BUDGET_CHARS,
                        "max_turns": REFEED_MAX_TURNS, "turns": turns, "attachments": list(ids)})
    # REFEED150K1: the caller pins the cap itself, whatever the builder promised
    if type(got) is not Packet or type(got.text) is not str or len(got.text) > REFEED_BUDGET_CHARS:
        raise _BrainFailed("bad_packet")
    if placed is not None:  # E1WIRE2RLFIX: only what the packet really holds counts as given to the brain
        placed.update(_placed(got.text, keys))
    return got.text


class _Clock:
    """Raw clock in seconds that continues after the log: the first read lies past after_ms.

    A monotonic clock restarts near 0 at an OS boot; the core sorts turns by stored time, so
    without the offset new turns would sort before the persisted history.
    """

    def __init__(self, now, after_ms=0):
        self._now, self._start = now, now()
        self._base = (after_ms + 2) / 1000  # +2 ms: float rounding still ticks past after_ms

    def now(self):
        return self._base + (self._now() - self._start)


# RECOVERWIRE1R / K66b: the window text of a start-recovery note line, by its result
NOTE_TEXT = {"stopped": "Bu tur durduruldu.", "half": "Bu tur yarım kaldı. Yeniden gönderebilirsin.",
             "unknown": "Bu turun durumu okunamadı; yeniden gönderilmedi."}


def _notes(log):
    """{turn key: window text} of the record's recovery notes; an unreadable record gives {}."""
    try:
        return {line["turn"]: NOTE_TEXT[line["result"]] for line in log.read()
                if type(line) is dict and line.get("note") == "recover" and type(line.get("turn")) is str
                and type(line.get("result")) is str and line["result"] in NOTE_TEXT}
    except Exception:  # noqa: BLE001 - a note never stops the window
        return {}


def _kept(log):
    """V2RESTARTKEEP1: (rows, last, owed) of the record: its fixed receipts as voice rows, oldest first; the key of its last
    turn line; whether the phone approval was on when the last run ended and no line has said so since. Other lines are left out."""
    rows, last, owed = [], "", False
    try:
        for line in log.read():
            if type(line) is not dict:
                continue
            note, text, key, after = (line.get(name) for name in ("note", "text", "key", "after"))
            if note == "phone":
                owed = line.get("on") is True
            elif note == "voice":
                if type(text) is str and text in _KEPT_LINES:  # a closed list: nothing he typed can come in here
                    rows.append({"kind": "text", "after": after if type(after) is str and after else last, "who": "system",
                                 "text": text, "kept": True, "loaded": True})
                    owed = owed and text != _PHONE_OFF_AGAIN
            elif type(key) is str and key.startswith(("in:pc:", "reply:")):
                last = key
    except Exception:  # noqa: BLE001 - an unreadable record costs these rows, never the window
        return [], "", False
    return [{"id": f"voice:{n}", **row} for n, row in enumerate(rows[-_KEPT_ROWS:], 1)], last, owed


def _trimmed(rows):
    """The last _KEPT_ROWS rows that stand in the record and the last _VOICE_ROWS others, in their order."""
    kept = [row["id"] for row in rows if row.get("kept")][-_KEPT_ROWS:]
    rest = [row["id"] for row in rows if not row.get("kept")][-_VOICE_ROWS:]
    return [row for row in rows if row["id"] in kept or row["id"] in rest]


def _anchor_end(anchor, entries):
    """F5: the end index just past the anchored entry id; a note gone with its reply anchors on the reply, then the turn; None if gone."""
    pos = {e["id"]: i for i, e in enumerate(entries)}
    keys = (anchor,) + (("reply:" + anchor[5:], "in:pc:" + anchor[5:]) if anchor.startswith("note:") else ())
    for key in keys:
        if key in pos:
            return pos[key] + 1
    return None


def _current_topic(pane):
    """F7: the id of the current topic in a feed snapshot, or None."""
    try:
        return next((t.get("id") for t in pane["topics"]["topics"] if t.get("current") is True), None)
    except (KeyError, TypeError, AttributeError):
        return None


def _entries(model, notes=None, codes=None):
    """The core's turns as port.present entries: ids and roles only, the text as data.

    FAILCODE1: a failed reply row also carries "fail_code" (codes: entry -> code, "internal" when absent);
    port.present reads named keys only, so the code never reaches a Row or the wire.
    ASIMAGE2: a reply row carries "as_picture": did the message it answers ask for a picture. A retry holds the id
    of the message it asks again, so that message decides; one that is not in the model decides nothing.
    """
    rows = []
    asked = {turn["id"]: turn["text"] for turn in model.get("turns", ())}
    for turn in model.get("turns", ()):
        ident, kind = turn["id"], turn["kind"]
        if kind != "refused" and turn["text"] == DORA_NOTE:  # N5DORAGATE1FIX: a gated turn is one system row
            rows.append({"id": "in:pc:" + ident, "kind": "text", "who": "system", "text": DORA_NOTE})
            continue
        who = "system" if kind == "refused" else "salih"
        rows.append({"id": "in:pc:" + ident, "kind": "text", "who": who, "text": turn["text"]})
        if notes and turn["state"] == "pending" and "in:pc:" + ident in notes:
            rows.append({"id": "note:" + ident, "kind": "text", "who": "system", "text": notes["in:pc:" + ident]})
        if turn["state"] not in ("pending", "refused") and kind != "refused":
            stop = turn["state"] == "reply" and turn["reply"] == STOP_WORD  # HONEYTOK1: never a jarvis row
            who = "jarvis" if turn["state"] == "reply" and turn["reply"] != DORA_NOTE and not stop else "system"
            rows.append({"id": "reply:" + ident, "kind": "text", "who": who,
                         "text": STOP_ROW if stop else turn["reply"], "failed": turn["state"] == "failed",
                         "as_picture": who == "jarvis" and as_picture.wants_picture(
                             asked.get(turn["text"] if kind == "retry" else ident))})
            if turn["state"] == "failed":
                code = (codes or {}).get("in:pc:" + ident)
                rows[-1]["fail_code"] = "internal" if code is None else code
                rows[-1]["text"] = fail_text(code)  # FAILSHOW1: absent (e.g. after a restart) -> unknown word
    return rows


class LocalService:
    """view() / send(command) for the window; the core steps in one worker thread."""

    takes_send_id = True  # NITROONCE1: the window gives its send_text an id only when the service says this

    def __init__(self, inbox, log, brain, clock, view=None, lock=None, boot=None, max_pc=10, budget=100,
                 feed=None, feed_clock=time.monotonic, focus=None, outbox=None, jobs=None,
                 speaker=None, said=None, speak_wait=0.2, requests=None, wall=None, holo_open=None,
                 files=None, phone=None, phone_ready=None, attachments=None, runs=None, tz=None, day_text=None,
                 starts=None, brain_choice=None, attention=None, out_root=None,
                 brain_pick=None, own_device=None, warm=None, warm_tell=None, warm_clean=None):
        # ATTINTAKE1R: files is the uploaded-file store (FileBlobs), attachments the one AttachIndex writer;
        # either None refuses attach_blob / detach "not_available".
        self._files, self._attach = files, attachments
        # SPEAKPORT1S: speaker is a talk_tts.Speaker built by the host (None refuses no_engine); its read()
        # returns the said list, filled with the one requested row only while start() runs.
        self._speaker, self._said, self._speak_wait = speaker, said if said is not None else [], speak_wait
        self._speak_lock, self._speech = threading.Lock(), {}  # device -> its current job id
        self._focus = _holder(focus)  # FACETOPICSVC1: None keeps topic_switch False
        self._jobs, self._stop_reasons = _job_source(jobs), {}  # FACEJOBS1: no source draws no job section
        self.outbox = outbox if outbox is not None else face_outbox.Outbox()  # SPEAKBLOB0, memory only
        self._inbox, self._brain, self._show, self._lock = inbox, brain, view, lock
        self._feed, self._feed_clock, self._pane, self._fed_at = feed, feed_clock, None, _NEVER_FED
        self._feed_counts = {"polls": 0, "changes": 0, "failures": 0}
        self._boot = boot or secrets.token_hex(8)
        self._n = 0
        self._send_lock, self._vlock, self._count_lock = threading.Lock(), threading.Lock(), threading.Lock()
        self._wake, self._stop = threading.Event(), threading.Event()
        self._busy, self._took = False, 0
        self._head = None  # POLISHB-TURNLANE1RB2 F1: first id of the worker's newest take, until acked
        self._running = None  # TURNLANE1: (in key, "typed" | "phone" | "recovered") of the turn being asked
        self._queued = set()  # TURNQUEUE1R: typed ids sent and not yet acked
        self._owed, self._owed_lock = [], threading.Lock()  # V2RESTARTKEEP3: freed texts the inbox has not accepted yet
        self._typed = []  # V2RESTARTKEEP3FIX: texts a question holds, oldest first (_reserve); used under _voice_lock only
        self._tz = tz  # E1LOCALWIRE1: wall time -> local offset in minutes; None: no turn is answered locally
        # E1WIRE2: warm is the WarmState the brain port's getter reads too (None: no warm mode, as before);
        # warm_tell(text) carries the closing line to the phone
        self._warm, self._warm_tell, self._warm_shown, self._pinging = warm, warm_tell, None, False
        self._warm_clean = warm_clean  # E1WIRE2RL: warm_clean(kept) removes the CLI's record of every ended session
        self._day_text = day_text  # AC9ASK1: wall -> the host's screened day summary; None: the question stays chat
        self._brain_choice = brain_choice  # BRAINPICK3A: (family, effort) -> tuple saved, or a Refused; None: no catalog
        self._brain_saved = brain_pick  # BRAINPICK4: () -> {family, effort, menu}; None: no catalog
        self._attention = attention  # E3SERVICE1: the host's alert ladder (shown(), seen(id)); None: no alert
        self._out_root = out_root  # CHATFILEWIRE1: the folder of the brain's files; None refuses "not_available"
        self._no_local = set()  # E1LOCALWIRE1: typed ids that go to the brain whatever they say, until acked
        self._claim_lock, self._claims = threading.Lock(), {}  # NITROONCE1: device -> {send id: _Claim}, memory only
        self._holo_open = holo_open  # E2WIRE1: (open card, kind, file name) -> .kind and .path, or .reason; None: no card
        self._holo_turns = {}  # E2WIRE1: device -> how often its card was opened or closed; an overtaken open is dropped
        self._private = {}  # VIEWDEV1: device -> {private field: value}; v1 opens the places, nothing fills them
        self._ends = {}  # FACECILA4C: device -> absolute entry end index of its paged window; absent = newest
        self._requests, self._wall = requests, wall  # FACECONVCTL1: the conveyor request writer, an injectable wall clock
        self._phone, self._phone_ready, self._attach = phone, phone_ready, attachments  # PHONESENDSVC1: host-wired
        self._phone_approve = False  # PHONETOGGLESW1: memory only, so every start is off; only send() writes it
        self._mode, self._window, self._model = "yazili", "small", {"turns": []}
        self._record, self._card_lines = log, {}  # AC2WIRE2: card id -> the short line written before its card (reply_to)
        self._notes = _notes(log)  # RECOVERWIRE1R: written before the service exists, so read once
        self._fail_codes = {}  # FAILCODE1: entry ("in:pc:<id>") -> brain failure code, memory only
        self._voice_rows, last, owed = _kept(log)  # V2RESTARTKEEP1: the receipts of earlier runs
        self._voice_pending, self._voice_n, self._phone_n = {}, len(self._voice_rows), 0  # VOICECMD3: device -> pending confirm
        self._work_pages = {}  # AC7ACCEPT2: done row of a job -> (its summary page,); only rows _voice_rows still holds
        if owed:  # the approval itself is off, as at every start; only this one line says so, and it closes the debt
            self._voice_rows = _trimmed(self._voice_rows + [self._voice_row(_PHONE_OFF_AGAIN, last)])
        # lock order: _voice_lock first, then _send_lock -> _speak_lock, or _vlock; never the other way round
        # V2RESTARTKEEP3: _owed_lock stands between _voice_lock and _send_lock; a line said under it takes _vlock
        self._voice_lock = threading.Lock()  # VOICECMD3RBFIX: one voice command at a time; it also guards _voice_pending
        # AC3WIRE1: runs is the host's work-run source (detail(), correct()); None: no detail, and a correction is plain text
        self._runs, self._detail, self._fixer = _run_source(runs), (), None
        self._starts, self._cards = _start_source(starts), []  # AC2WIRE1: Başlat, the plan cards (memory only) and the waiting jobs
        self._own_cards = frozenset()  # AC7ACCEPT4: ids of the cards that only this PC's own window sees
        self.can_start = self._starts is not None  # the view shows Başlat only for exactly True
        # OWNWIN1: the id that the host paired for this PC; net_server takes its key from 127.0.0.1 only, so the id is this PC
        self._own = own_device if is_device(own_device) else LOCAL_DEVICE
        self._fix_n, self._fixes = 0, queue.Queue(CORRECTIONS_DEPTH)  # (job id, correction id, text)
        self._unread = True  # until the core has read the log once (its now is set then, a failed read leaves it 0)
        self._counts = {"steps": 0, "errors": 0, "refusals": 0, "brain_failures": 0, "last_error": None}
        self._built = None  # LONGFAST1: what self._view was built from (_sources); None: build at the next publish
        self._view = present([], {"ring": "idle"}, None, self._mode, self._window, link="ok",
                             topic_switch=self._focus is not None, jobs=self._job_pane(),
                             speech_available=self._speaker is not None)
        self._view = self._phone_view(self._view)
        cfg = config(max_pc, budget)
        if cfg.refused:
            raise ValueError("bad max_pc / budget")
        self._turns, self._lane = queue.Queue(), None
        self._monotonic = time.monotonic  # TURNLANE1FIX F5: stop()'s one deadline; tests inject it
        self._core = start(wrap(_Taking(self), log, _Thinking(self), _Sink(self), clock), cfg,
                           self._turns.put if TURN_LANE else None, threading.Lock() if TURN_LANE else None,
                           QUEUE_DEPTH + 1)  # POLISHB-TURNLANE1RB2 F3: one asked + QUEUE_DEPTH handed at most
        self._writer = self._core  # TURNLANE1: the one log writer; its lock serialises worker and lane
        if TURN_LANE:
            self._lane = threading.Thread(target=self._run_lane, name="face-turn-lane", daemon=True)
            self._lane.start()
        self._thread = threading.Thread(target=self._run, name="face-local-service", daemon=True)
        self._thread.start()
        if self._runs is not None:
            self._fixer = threading.Thread(target=self._run_fixes, name="face-work-runs", daemon=True)
            self._fixer.start()
        if self._starts is not None:
            self._starts.bind(self._say_row, self._show_card, self._starts_changed, self._row_text)

    @classmethod
    def default(cls, root, brain, clock=time.monotonic, view=None, feed=None, focus=None, files=None,
                attachments=None):
        """The real ports under <root>/talk, or a Refusal with the lock released.

        Refusal("busy") while another service holds them; "log_unavailable" when the log cannot
        be read (the clock would restart below the stored history); "log_time" when a stored
        time is past MAX_AFTER_MS. brain is a built jarvis.brain_port.BrainPort: building one
        starts processes, not here.
        """
        talk, boot, focus = Path(root) / "talk", secrets.token_hex(8), _holder(focus)
        lock = InstanceLock.take(talk / "state", boot)
        if type(lock) is Refusal:
            return lock
        try:
            log = KeyedFile(talk / LOG_NAME)
            lines = KeyedLog(log).read()  # only the lines the core sorts: a malformed time never counts
            if type(lines) is not tuple:
                lock.release()
                return Refusal("log_unavailable")
            after = max((line.time for line in lines), default=0)
            if after > MAX_AFTER_MS:
                lock.release()
                return Refusal("log_time")
            if feed is None:
                feed = default_feed(root, clock, focus)
            # ATTINTAKE1R: service_host injects the blob store and the index (import allowance); none -> not_available
            port_brain = _PortBrain(brain)
            port_brain.restore(log)
            return cls(Inbox(), log, port_brain, _Clock(clock, after),
                       view=view, lock=lock, boot=boot, feed=feed, feed_clock=clock, focus=focus,
                       requests=conv_request.Writer(Path(talk) / "state"), wall=time.time,
                       files=files, attachments=attachments, tz=local_offset)
        except BaseException:
            lock.release()
            raise

    def fail_word_for(self, key):
        """FAILSHOW1: the phone copy's word for a failed reply key "reply:<id>"; never raises."""
        if type(key) is not str or not key.startswith("reply:"):
            return UNKNOWN_FAIL_WORD
        return fail_text(self._fail_codes.get("in:pc:" + key[6:]))

    def model_for(self, key):
        """TGMODELLINE2: the phone copy's (model id, effort) of the call that wrote the reply key, or (). A brain that
        keeps no record (none, a test double) has none."""
        return self._brain.writer_of(key) if type(self._brain) is _PortBrain else ()

    def phone_approve_on(self):
        """PHONETOGGLESW1: True only while the switch is on at this PC; anything else is False; never raises."""
        return getattr(self, "_phone_approve", False) is True

    def view(self, device=None):
        """The latest ViewModel. VIEWDEV1: None is the common view (private fields empty) and never blocks;
        a device id adds that device's private layer and waits on _vlock: briefly while the worker presents
        one view, and it can wait for a topic open (_topic_open holds _vlock across focus.apply);
        any other value is Refusal("bad_device").
        """
        if device is not None and not is_device(device):
            return Refusal("bad_device")
        if device is None:
            return _without_go(_without_cards(common_view(self._with_turn_chips(self._view)), self._own_cards))  # FACECILA4C: never paged, folded/newer stay 0
        with self._vlock:  # F6: _ends/_model/_notes read as one consistent set
            paged, folded, newer = self._paged(device)
        shown = self._with_turn_chips(paged)
        layer = self._private.get(device, {})
        if self._attach is not None:  # ATTINTAKE1R: this device's pending chips only
            layer = {**layer, "draft_chips": tuple(_chip(r) for r in self._attach.pending(device))}
        vm = device_view(shown, layer)
        own = self._is_own(device)
        if not own:  # VXMARK1: the real run is offered in this PC's own window only
            vm = _without_go(_without_cards(vm, self._own_cards))  # AC7ACCEPT4: and a result is accepted there only
        with self._claim_lock:  # NITROONCE1FIX: the receipt a window clears its draft by: this device's accepted ids
            sent = tuple(i for i, c in self._claims.get(device, {}).items()
                         if c.done.is_set() and c.answer is not None and type(c.answer) is not Refusal)[-SENT_IDS:]
        return ViewModel(**{**{s: getattr(vm, s) for s in ViewModel.__slots__}, "folded": folded, "newer": newer,
                            "sent_ids": sent, "can_start": own and self.can_start is True})

    def _is_own(self, device):
        """OWNWIN1: is this device this PC itself, in process or as the window that the service paired for this PC?"""
        return type(device) is str and device in (LOCAL_DEVICE, self._own)

    def _with_turn_chips(self, vm):
        """ATTINTAKE1R: each PC turn row carries the attachments bound to it (ids; origin "phone" for a Telegram
        record, else "pc"); never a path."""
        names = getattr(self._brain, "outputs_for", None)  # BRAINOUTCHIP1: a reply row chips its written files
        states = getattr(self._brain, "output_states", None)  # XLSXLABEL1
        if self._attach is None and not callable(names) and not self._work_pages:
            return vm
        rows, changed = [], False
        for row in vm.rows:
            entry = str(row.entry_id)
            bound = self._attach.for_entry(row.entry_id) if self._attach is not None and entry.startswith("in:pc:") else ()
            if bound:
                row, changed = Row(**{**{s: getattr(row, s) for s in Row.__slots__},
                                      "chips": tuple(_chip(r) for r in bound)}), True
            files = self._files_of(entry, names)
            if files:
                known = (states(entry, files) if callable(states) and entry not in self._work_pages else ()) or \
                    ("",) * len(files)
                # brain-output chip: origin "" = no attachment behind it (port.CHIP_ORIGINS; BRAINOUTCHIP1R-PSFIX)
                row, changed = Row(**{**{s: getattr(row, s) for s in Row.__slots__},
                                      "chips": tuple(row.chips) + tuple(
                                          Chip(name=n, size=None, kind="file", state=s if is_workbook(n) else "")
                                          for n, s in zip(files, known))}), True
            rows.append(row)
        if not changed:
            return vm
        return ViewModel(**{**{s: getattr(vm, s) for s in ViewModel.__slots__}, "rows": tuple(rows)})

    def _files_of(self, entry, names):
        """The written files of one row: a job's own page, else what the brain wrote with that reply."""
        page = self._work_pages.get(entry)
        if page is not None:
            return page
        return names(entry) if callable(names) and entry.startswith("reply:") else ()

    def put_file(self, name, data):
        """ATTINTAKE1R local intake: the local window's file, in process, into the same store and caps as an
        upload (no HTTP). (blob_id, "") or ("", reason); never raises."""
        if self._files is None:
            return "", "not_available"
        return self._files.put(LOCAL_DEVICE, name, data)

    def forget(self, device):
        """VIEWDEV1: drop an unpaired device's private layer; True when one was held."""
        if not is_device(device):
            return False
        with self._vlock:  # FACECILA4CFIX2 F3: _ends is read under _vlock; a re-paired device starts at the newest
            self._ends.pop(device, None)
        with self._claim_lock:  # NITROONCE1FIX F3: a claim still being answered stays until its action ends, so the
            held = self._claims.get(device, {})  # same id does not act twice across a removal; _send_once holds this dict
            for done in [i for i, c in held.items() if c.done.is_set()]:
                del held[done]
            if not held:
                self._claims.pop(device, None)
        with self._speak_lock:  # F7: both pops under the lock, so no request or pump makes the layer again
            self._speech.pop(device, None)
            return self._private.pop(device, None) is not None

    def fetch(self, kind, job_id, index):
        """SPEAKBLOB0 local origin, in-process: (status, bytes | b"") with the network route's codes."""
        got = self.outbox.acquire("local", kind)  # CHATFILEWIRE1: a file read never takes a speech slot
        if got is not True:
            return face_outbox.status(got), b""
        try:
            data = self.outbox.get("local", kind, job_id, index)
        finally:
            self.outbox.release("local", kind)
        return (200, data) if type(data) is bytes else (face_outbox.status(data), b"")

    def fetch_speech(self, device, job, index):
        """FACESPEAKBIND1A: device's own speech chunk as bytes, or a Refusal; never raises, never on disk.
        Another device's job is Refusal("gone"), the same answer as a missing one (the outbox owner check)."""
        try:
            if not (is_device(device) is True and type(job) is str and len(job) == 32
                    and all(c in "0123456789abcdef" for c in job)
                    and type(index) is int and 0 <= index <= face_outbox.MAX_INDEX):
                return Refusal("malformed")
            if self.outbox.acquire(device) is not True:
                return Refusal("busy")
            try:
                data = self.outbox.get(device, "speech", job, index)
            finally:
                self.outbox.release(device)
            if type(data) is bytes:
                return data if len(data) <= face_outbox.ITEM_CAP else Refusal("too_large")
            return Refusal("not_ready" if getattr(data, "reason", None) == "not_ready" else "gone")
        except Exception:  # noqa: BLE001 - a broken outbox answers like a missing chunk
            return Refusal("gone")

    def devices(self):
        """VIEWDEV1C: the device ids holding a private layer (NITROONCE1: or send ids), so a prune needs no per-Server cache."""
        return (*self._private.copy(), *self._claims.copy())  # copy() is one step; iterating the live dict could race a pop

    def counters(self):
        """Counts and the last error class name; never message text."""
        with self._count_lock:
            return dict(self._counts)

    def feed_counters(self):
        """Pane feed polls, changed snapshots shown, and failures (raised, junk or refused values)."""
        with self._count_lock:
            return dict(self._feed_counts)

    def send(self, command, device=""):
        """The typed Command once handled, else a Refusal; never raises, never drops.

        device ("" is the local window) is used by speak_request / speak_stop only: the requesting device.
        """
        if self._stop.is_set():  # before validate: a stopped view's link is "unknown"
            return self._refuse(Refusal("stopped"))
        if type(command) is dict and command.get("name") == "attachment_to_phone" and not self._phone_on():
            return self._refuse(Refusal("kanal kapalı"))  # PHONESENDSVC1: before validate (no chip then)
        if type(command) is dict and command.get("name") in _START_COMMANDS and device not in ("", None, LOCAL_DEVICE):
            return self._refuse(Refusal("local_only"))  # AC2WIRE1: work is started and approved on this PC only
        shown = self._view
        if type(command) is dict and command.get("name") == "view_open":  # E2WIRE1: the asking window's own rows and card
            shown = self._voice_shown(LOCAL_DEVICE if device == "" or device is None else device)
        if type(command) is dict and command.get("name") in _ATTACH_COMMANDS:
            return self._attach_command(command, device)
        if type(command) is dict and command.get("name") in ("speak_request", "output_get"):  # F1: the requester's (maybe paged) rows
            who = LOCAL_DEVICE if device == "" or device is None else device
            if is_device(who):
                mine = self.view(who)
                if type(mine) is ViewModel:
                    shown = mine
        result = validate(command, shown)
        if type(result) is Refusal:
            return self._refuse(result)
        if self._attention is not None:
            try:
                self._attention.command()
            except Exception:  # noqa: BLE001 - only the ladder's "is he here" misses it
                pass
        if result.name in ("speak_request", "speak_stop"):
            device = LOCAL_DEVICE if device == "" or device is None else device
            if not is_device(device):
                return self._refuse(Refusal("bad_device"))
            if result.name == "speak_stop":
                return self._speak_stop(result, device)
            return self._speak_request(result, device, shown)
        if result.name == "output_get":
            return self._output_get(result, LOCAL_DEVICE if device == "" or device is None else device, shown)
        if result.name == "send_text":
            return self._send_once(result, LOCAL_DEVICE if device == "" or device is None else device)
        if result.name in ("set_mode", "resize"):
            with self._vlock:
                if result.name == "set_mode":
                    self._mode = result.mode
                else:
                    self._window = result.size
                self._rebuild()
            return result
        if result.name == "topic_open":
            return self._topic_open(result)
        if result.name == "stop_job":
            return self._stop_job(result)
        if result.name == "conveyor_control":
            return self._conveyor_control(result, device, shown)
        if result.name == "attachment_to_phone":
            return self._to_phone(result, LOCAL_DEVICE if device == "" or device is None else device)
        if result.name in ("show_older", "show_newest"):
            return self._page(result, device)
        if result.name in ("remaining_add", "remaining_remove"):
            return self._remaining_edit(result)
        if result.name in _START_COMMANDS:
            return self._start_or_tap(result)
        if result.name in ("phone_approve_on", "phone_approve_off"):  # PHONETOGGLESW1: a phone is stopped before
            with self._vlock:
                was, self._phone_approve = self._phone_approve, result.name == "phone_approve_on"  # send: net_server's
                if was is not self._phone_approve:  # list, port's local_only
                    self._phone_note()
            return result
        if result.name == "brain_choice":
            return self._choose_brain(result)
        if result.name == "alert_seen":
            return self._alert_seen(result)
        if result.name in ("view_open", "view_close"):
            device = LOCAL_DEVICE if device == "" or device is None else device
            if not is_device(device):
                return self._refuse(Refusal("bad_device"))
            return self._view_open(result, device, shown) if result.name == "view_open" else self._view_close(result, device)
        return self._refuse(Refusal("not_available"))  # recap too: no summary producer on main

    def _output_get(self, command, device, shown):
        """CHATFILEWIRE1: the bytes of one file of a shown reply go to the asking device's own outbox, memory only.

        The name comes from this service's own list, never from the command; a Refusal carries a code, no name."""
        try:
            if not is_device(device):
                return self._refuse(Refusal("bad_device"))
            row = next(r for r in shown.rows if r.entry_id == command.entry_id)  # validate found exactly one
            names = self._files_of(command.entry_id, getattr(self._brain, "outputs_for", None))
            at = command.index - (len(row.chips) - len(names))  # the files stand after the row's own chips
            if at < 0 or row.chips[command.index].name != names[at]:
                return self._refuse(Refusal("unknown_output"))
            data = output_file.read(self._out_root, names[at])  # no root is "not_available" there
            if type(data) is not bytes:
                return self._refuse(Refusal(data.code))
            put = self.outbox.put(device, "output", command.job, 0, data)
            return command if put is True else self._refuse(Refusal(put.reason))
        except Exception:  # noqa: BLE001 - a broken brain list or outbox is a refusal, never a raise
            return self._refuse(Refusal("not_available"))

    def _speak_request(self, command, device, shown):
        """SPEAKPORT1S: speak the shown JARVIS row for this device; the Speaker stops its old job itself."""
        if self._speaker is None:
            return self._refuse(Refusal("no_engine"))
        row = next((r for r in shown.rows if type(r.entry_id) is type(command.entry_id)
                    and r.entry_id == command.entry_id), None)
        if row is None or type(row.text) is not str or command.entry_id in self._work_pages:  # AC7ACCEPT4: no answer of his
            return self._refuse(Refusal("unknown_entry"))
        with self._speak_lock:
            self._said[:] = [{"id": 0, "who": "jarvis", "kind": "text", "text": row.text}]
            try:
                got = self._speaker.start(device, 0)
            except Exception:  # noqa: BLE001 - a broken speaker refuses, never raises
                got = None
            finally:
                self._said.clear()
            job = getattr(got, "job_id", None)
            if type(job) is not str:
                reason = getattr(got, "reason", None)
                return self._refuse(Refusal(reason if type(reason) is str else "engine_error"))
            self._speech[device] = job
            self._set_speech(device, job, "running", 0, None)
            # F6: no list keeps the pump; it ends with its job
            threading.Thread(target=self._pump, args=(device, job), name="speak-pump", daemon=True).start()
        return command

    def _speak_stop(self, command, device):
        """SPEAKPORT1S: stop this device's job; idempotent, nothing running is fine."""
        if self._speaker is not None:
            with self._speak_lock:
                try:
                    self._speaker.speak_stop(device)
                except Exception:  # noqa: BLE001, S110 - stop stays idempotent
                    pass
                job = self._speech.pop(device, None)
                if job is not None:
                    old = self._private.get(device, {}).get("speech") or {}
                    self._set_speech(device, job, "stopped", old.get("ready", 0), None)
        return command

    def _barge(self):
        """TTSBARGE1: an accepted new input stops reading aloud on every device; queued chunks are dropped."""
        if self._speaker is None:
            return
        with self._speak_lock:  # the pump checks _speech under this lock before each put: no old chunk after this
            try:
                self._speaker.stop_all()
            except Exception:  # noqa: BLE001, S110 - the input is still taken
                pass
            for device in list(self._speech):
                job = self._speech.pop(device, None)
                old = self._private.get(device, {}).get("speech") or {}
                self._set_speech(device, job, "stopped", old.get("ready", 0), None)
            for device, layer in list(self._private.items()):  # TTSBARGE1FIX2 F1: "done" = window still playing
                old = layer.get("speech") if type(layer) is dict else None
                if type(old) is dict and old.get("state") in ("running", "done"):
                    self._set_speech(device, old.get("job"), "stopped", old.get("ready", 0), None)

    def _conveyor_control(self, command, device, shown):
        """FACECONVCTL1: one conveyor request for this device through the request
        writer; the conveyor answers with a receipt on the board. A refused click
        writes no file. Typed refusal, never raises."""
        try:
            key = LOCAL_DEVICE if device in ("", None, LOCAL_DEVICE) else device  # view(LOCAL_DEVICE) reads it
            if key == LOCAL_DEVICE:
                origin, remote = "local", None
            elif type(key) is str and len(key) == 16 and all(c in "0123456789abcdefABCDEF" for c in key):
                origin, remote = "remote", key
            else:
                return self._refuse(Refusal("bad_device"))
            if command.action not in ("pause", "resume", "set_lanes", "hold_slice", "release_slice", "prio_up", "prio_down"):
                return self._refuse(Refusal("unsupported_action"))
            if self._requests is None:
                return self._refuse(Refusal("not_available"))
            board = getattr(shown, "board", None)
            board = board if hasattr(board, "get") else {}
            updated = board.get("updated")
            if type(updated) is str:
                expect = updated
            elif type(updated) in (int, float):
                expect = str(updated)
            else:
                expect = ""
            if not 1 <= len(expect) <= 40 or not set(expect) <= set("0123456789TZ:. +-"):
                return self._refuse(Refusal("no_board"))
            rows = board.get("queue_rows")
            ids = {row.get("id") for row in rows if hasattr(row, "get")} if type(rows) in (list, tuple) else set()
            if command.action in ("hold_slice", "release_slice", "prio_up", "prio_down"):
                if not command.slice or command.slice not in ids:
                    return self._refuse(Refusal("unknown_slice"))
            elif command.slice:
                return self._refuse(Refusal("unknown_slice"))
            request = self._requests.submit(
                command.action, slice=command.slice or None,
                n=command.n if command.action == "set_lanes" else None,
                origin=origin, device=remote, expect=expect,
                now=self._wall() if self._wall else None)
            if not isinstance(request, conv_request.Request):
                return self._refuse(Refusal(str(getattr(request, "reason", "refused"))))
            entry = {"id": request.id, "action": request.action, "slice": command.slice,
                     "created": request.created}
            with self._speak_lock:  # the private-layer lock (forget uses it too); _lock may be None
                mine = dict(self._private.get(key) or {})
                mine["conveyor_requests"] = (*(mine.get("conveyor_requests") or ()), entry)[-20:]
                self._private[key] = mine
            self._wake.set()
            return command
        except Exception:
            return self._refuse(Refusal("internal"))

    def _set_speech(self, device, job, state, ready, error):
        """Replace (never mutate) the device's private layer so a reader sees one whole speech value."""
        speech = {"job": job, "state": state, "ready": ready, "error": error}
        self._private[device] = {**self._private.get(device, {}), "speech": speech}
        self._wake.set()

    def _pump(self, device, job):
        """SPEAKPORT1S: move this job's chunks into the requesting device's outbox only; never raises."""
        ready = 0
        try:
            while not self._stop.is_set():
                got = self._speaker.chunk(device, job, ready)
                audio, reason = getattr(got, "audio", None), getattr(got, "reason", None)
                if reason == "pending":
                    self._speaker.state(device, job, wait=self._speak_wait)
                    continue
                with self._speak_lock:
                    if self._speech.get(device) != job:
                        return  # a newer job, a stop or a forget owns this device now
                    if type(audio) is bytes:
                        put = self.outbox.put(device, "speech", job, ready, audio)
                        if put is True:
                            ready += 1
                            last = getattr(got, "last", True) is not False
                            if not last and ready >= face_outbox.MAX_INDEX:  # F10: index 255 is never written
                                self._set_speech(device, job, "too_large", ready, "too_large")
                                self._speech.pop(device, None)
                                return
                            self._set_speech(device, job, "done" if last else "running", ready, None)
                            if not last:
                                continue
                            self._speech.pop(device, None)
                            return
                        reason = getattr(put, "reason", None)
                        state = "too_large" if reason in ("too_big", "device_cap", "total_cap") else "engine_error"
                    else:
                        state = "done" if reason == "no_chunk" else reason if reason in SPEECH_STATES else "engine_error"
                    error = None if state in ("done", "stopped", "expired") else _speech_error(reason)
                    self._set_speech(device, job, state, ready, error)
                    self._speech.pop(device, None)
                    return
        except Exception:  # noqa: BLE001 - the pump never raises; the job ends as engine_error
            with self._speak_lock:
                if self._speech.get(device) == job:  # F3: compare before pop; a newer job keeps its id
                    self._speech.pop(device, None)
                    self._set_speech(device, job, "engine_error", ready, "engine_error")

    def _topic_open(self, command):
        """Switch the focus store to a topic the last view showed; refusal reasons never name it."""
        if self._focus is None:
            return self._refuse(Refusal("not_available"))
        with self._vlock:
            topics = self._view.topics or {}
            items = topics.get("topics") or []
            item = next((t for t in items if t.get("id") == command.topic_id), None)
            if item is None:
                return self._refuse(Refusal("unknown_topic"))
            if item.get("current") is True:
                return command  # already current: no apply, no rebuild, the same view object
            try:
                decision = self._focus.apply(Proposal(Intent.CHAT, topic=item["title"]), ())
                moved = type(decision) is Decision and decision.action is not Action.ASK
            except Exception:
                moved = False
            if not moved:
                return self._refuse(Refusal("topic_switch_failed"))
            vm = self._topic_moved(command.topic_id)
        if self._warm is not None and self._warm.off():  # E1WIRE2: another topic ends warm
            self._warm_closed()
        self._wake.set()
        self._draw(vm)
        return command

    def _topic_moved(self, topic_id):
        """Under _vlock, once the store has switched: the rebuilt view. topic_id None: no shown row is current."""
        if type(self._brain) is _PortBrain:
            self._brain.drop_session()  # TOPICWIRE1: the old topic's session is never resumed
        last, topics = self._pane, self._view.topics
        if topics:
            shown = [dict(t, current=t.get("id") == topic_id) for t in topics.get("topics") or []]
            self._pane = dict(last or {}, topics=dict(topics, topics=shown))
        vm = self._rebuild()
        if type(vm) is not ViewModel:
            self._pane = last
        else:
            self._ends.clear()  # FACECILA4C: a topic change returns every device to the newest
        self._fed_at = _NEVER_FED  # the next worker wake re-reads the pane from the store
        return vm

    def _topics_named(self, text):
        """The listed topics whose title is these words."""
        with self._vlock:
            items = (self._view.topics or {}).get("topics") or []
        said = talk_topics_src.said_key(text)
        return [t for t in items if type(t) is dict and type(t.get("title")) is str
                and talk_topics_src.said_key(t["title"]) == said]

    def _topic_said(self, command, text, pending, key):
        """The title an open topic question got, or the one said with the command (VOICEUSE1)."""
        hits = self._topics_named(text)
        if not hits:
            return self._topic_unlisted(command, text, pending[0])
        if len(hits) > 1 or not talk_topics_src.said_key(text):  # equal in that form, or marks only: exact spelling
            hits = [t for t in hits if t["title"].strip() == text.strip()]
            if len(hits) != 1:
                ask = voice_cmd.ASK_TOPIC if pending == ("topic",) else voice_cmd.ASK_CHANGE
                return self._voice_say(command, ask.text, pending, key)
        done = self._topic_open(Command("topic_open", topic_id=hits[0].get("id")))
        return self._voice_say(command, _VOICE_FAILED if type(done) is Refusal else _VOICE_TOPIC)

    def _topic_unlisted(self, command, text, kind):
        """VOICEWIRE1: the title names no listed topic. "yeni konu" opens it, "konu değiştir" never does;
        None -> chat: a store that opens no topics, only marks, or a command word."""
        opener = getattr(self._focus, "open", None)
        if not callable(opener) or not talk_topics_src.said_key(text) or _is_command(text):
            return None
        if kind == "change":
            return self._voice_say(command, _VOICE_NO_TOPIC)
        title = talk_topics_src._text(text.strip())  # as the store writes it; it refuses an empty one itself
        if title and not self._screened(title):
            return self._voice_say(command, DORA_NOTE)
        with self._vlock:
            try:
                opened = type(getattr(opener(text.strip()), "topic", None)) is str  # a Refused has none
            except Exception:  # noqa: BLE001
                opened = False
            vm = self._topic_moved(None) if opened else None
        if not opened:
            return self._voice_say(command, _VOICE_NOT_OPENED)
        self._wake.set()
        self._draw(vm)
        return self._voice_say(command, _VOICE_TOPIC)

    def _job_pane(self):
        """FACEJOBS1: JOBVIEW1 output for the jobs field; None without a source or when it cannot be read."""
        if self._jobs is None:
            return None
        try:
            snapshot = list(self._jobs.jobs())
            live = {getattr(j, "id", None) for j in snapshot}
            for gone in [oid for oid in self._stop_reasons if oid not in live]:  # F2: a gone job frees its cap slot
                del self._stop_reasons[gone]
            can_cancel = callable(getattr(self._starts, "cancel", None))
            for run_id, title, since in () if self._starts is None else self._starts.waiting():  # AC2WIRE1: "sırada", with the reason
                job = make_job(run_id, "work_run", title[:TITLE_CAP], "queued", None, can_cancel, since, None)
                if type(job) is Job:  # a refused row is left out; the other jobs stay
                    snapshot.append(job)
            before = getattr(self._jobs, "finished_before", None)  # DAYKEEP1: what ended before this start
            snapshot += before() if callable(before) else []
            pane = jobs_view.build(build_view(snapshot), self._stop_reasons)
            offers = getattr(self._starts, "offers", None)  # VXMARK1: {run id: the question before a real run}
            asked = offers() if callable(offers) else {}
            if asked and type(pane) is dict:
                pane = dict(pane, queued=[dict(i, go=asked[i["id"]]) if i["id"] in asked else i for i in pane["queued"]])
        except Exception:
            return None
        if type(pane) is not dict:
            return None
        extra = len(pane["running"]) - JOB_RUNNING_CAP
        if extra > 0:  # shortcut: the first 200 running jobs only; page them if a real job set grows past that
            pane = dict(pane, running=pane["running"][:JOB_RUNNING_CAP], skipped=pane["skipped"] + extra)
        return pane

    def _stop_job(self, command, pane=None):
        """FACEJOBS1: stop a running, stoppable job the current view shows (or the given pane, which a voice
        confirm has just read); a finished one is a no-op."""
        if self._jobs is None:
            return self._refuse(Refusal("not_available"))
        asked = pane is None  # a look with a given pane is the last one: it neither cancels nor resolves again
        if asked:
            with self._vlock:
                pane = self._view.jobs or {}
        job_id = command.job_id
        item = next((i for i in pane.get("running", ()) if i["id"] == job_id), None)
        if item is None:
            if any(i["id"] == job_id for i in pane.get("done", ())):
                return command  # finished: nothing to stop, no mark
            if not asked:
                return self._refuse(Refusal("unknown_job"))
            queued = next((i for i in pane.get("queued", ()) if i["id"] == job_id), None)
            if queued is not None:
                return self._cancel_queued(command, queued)
            return self._stop_begun(command)  # JOBFAULTS1FIX: a waiting row that the pump has started since he saw it
        if item["stoppable"] is not True:
            return self._refuse(Refusal("not_stoppable"))
        if item["state"] not in _STOPPABLE:
            return command  # already stopping or stopped: no second stop
        try:  # outside _vlock: a second window's stop joins the same single flight (JOBSTOP1)
            outcomes = tuple(self._jobs.stop(job_id).items)  # a Refused has no items
        except Exception:
            return self._refuse(Refusal("unknown_job"))
        with self._vlock:
            for o in outcomes:
                oid, reason = getattr(o, "id", None), getattr(o, "reason", None)
                if type(oid) is not str:
                    continue
                if getattr(o, "state", None) == "stop_failed" and type(reason) is str:
                    if oid in self._stop_reasons or len(self._stop_reasons) < _REASONS_CAP:
                        self._stop_reasons[oid] = reason
                else:
                    self._stop_reasons.pop(oid, None)
            vm = self._rebuild()
        self._wake.set()
        self._draw(vm)
        return command

    def _voice(self, command, device):
        """VOICECMD3: an L0 voice command acts only through _stop_job / _conveyor_control / _topic_open /
        _topic_unlisted, and VOICEWIRE1's confirmed start and correction through _list_work.

        One pending confirm per device; any later message clears it (the pop also makes a confirm run once).
        VOICECMD3RBFIX: one command at a time, judged on the jobs of now. None -> the text goes to the inbox.
        VOICEUSE1: a waiting correction outlives such a text: its confirm is asked once more, and the question
        which job it means stays open.
        """
        key = _voice_key(device)
        with self._voice_lock:
            asked = self._voice_pending.get(key)
            done = self._voice_act(command, key)
            if done is None and asked is not None and key not in self._voice_pending:
                if asked[0] == "fix" and asked[2] is not None:
                    self._say_row(asked[2], ("fix", asked[1], None, asked[3]), key)
                elif asked[0] in _WHICH:
                    with self._vlock:
                        self._voice_pending[key] = asked
            return done

    def _voice_act(self, command, key):
        """Under _voice_lock: the answered receipt, or None.

        V2VOICECONFIRM1FIX: no text is sent by itself here: a dictated text also goes into the draft and leaves only
        by his own press, so a confirm is always his own act, heard echo or not. "speaking" is therefore the synthesis
        of now and nothing more, and a command carries no mark of typed or microphone.
        """
        if self._stop.is_set():
            return None  # _send_text refuses it as before
        pending = self._voice_pending.pop(key, None)
        with self._speak_lock:
            speaking = bool(self._speech)
        shown = self._dialog_open(key)
        if speaking and (pending is not None or shown):
            # one rule: with any question open, a text during a reading ends the reading and runs nothing; every
            # open question stays open. Words that would act or answer (a confirm, a bare yes, a command) get the
            # questions again in one row; FIX2: any other text is his message, one entry and one answer as ever.
            if self._would_act(command):
                return self._voice_say(command, _again(pending, shown), pending, key)
            if pending is not None:
                with self._vlock:
                    self._voice_pending[key] = pending
            return None
        if self._runs is not None:  # AC3WIRE1: before the barge-in rule; an accepted correction ends a reading too
            done = self._correction(command, key, pending)
            if done is not None:
                return done
        said = _voice_words(command.text)
        kind = _VOICE_CONFIRMS.get(said)  # V2VOICECONFIRM1 F3: one folded form for every confirm; the words stay exact
        if speaking:  # TTSBARGE1 first: while a reading runs, any text is the barge-in, never a command
            return None
        if pending is None:  # AC7WIRE1: before the router, which reads "iptal" as a word about the running job
            done = self._start_answer(command, key, True)
            if done is not None:
                return done
        elif said == "evet" and shown:  # F1: nobody knows which it answers; every kind of question (FIX F6)
            return self._voice_say(command, _both(pending), pending, key)
        elif said in _BARE_YES and pending[0] in _CONFIRM_SAY:  # FIX F5: never drops it; the exact words once more
            return self._voice_say(command, _VOICE_EXACT.format(said, _CONFIRM_SAY[pending[0]]), pending, key)
        if kind is not None and (pending is None or pending[0] not in _WHICH):  # there it is an answer like any other
            if pending is None:
                return None  # nothing asked: plain words for the inbox
            if pending[0] != kind:
                return self._voice_say(command, _VOICE_NO_PENDING)  # a confirm word for another action
            if kind == "resume":  # D1: the conveyor's resume, never N6's PAUSE
                done = self._conveyor_control(Command("conveyor_control", action="resume"), key, self._voice_shown(key))
                return self._voice_say(command, _VOICE_FAILED if type(done) is Refusal else _VOICE_RESUMED)
            if kind == "start":
                return self._voice_say(command, self._start_said(pending, key))
            if kind == "fix" and getattr(self._feed, "state_dir", None) is None:
                return self._voice_say(command, _VOICE_FAILED)  # nowhere to write it: the job is not stopped either
            pane = self._voice_jobs()
            if pane is None:  # unreadable: nothing is known about the job, so the question stays open
                return self._voice_say(command, _VOICE_FAILED, pending, key)
            found = [i for i in pane.get("running", ()) if type(i) is dict and i.get("id") == pending[1]]
            item = found[0] if len(found) == 1 else None  # a repeated id names no one job
            if item is None or item.get("state") != _RUNNING_LABEL or item.get("stoppable") is not True:
                # finished, stop_failed or unknown: never (re)stopped
                return self._voice_say(command, _VOICE_GONE if kind == "cancel" else _FIX_LOST)
            done = self._stop_job(Command("stop_job", job_id=pending[1]), {"running": [item]})  # the row judged above
            if kind == "fix":
                return self._voice_say(command, self._fix_stopped(done, pending[1], pending[3]))
            return self._voice_say(command, _VOICE_FAILED if type(done) is Refusal else _VOICE_STOPPED)
        title = _titled_topic(command.text)
        if pending in (("topic",), ("change",)) and (title is None or self._topics_named(command.text)):
            return self._topic_said(command, command.text, pending, key)
        if title is not None:
            return self._topic_said(command, title, ("topic",), key)
        try:
            pane, action = self._routed(command)
        except Exception:  # noqa: BLE001 - a raising route or pane never blocks chat
            return None
        if pane is None and self._jobs is not None and type(action) is voice_cmd.StatusText:
            return None  # the jobs could not be read: never say there are none
        if type(action) is voice_cmd.ConveyorControl:  # pause: D1 conveyor, no confirm needed
            done = self._conveyor_control(Command("conveyor_control", action=action.action), key, self._voice_shown(key))
            return self._voice_say(command, _VOICE_FAILED if type(done) is Refusal else _VOICE_PAUSED)
        if type(action) is voice_cmd.Confirm:
            inner = action.action
            if type(inner) is voice_cmd.StopJob:  # D2: iptal always asks first
                return self._voice_say(command, _VOICE_ASK_STOP, ("cancel", inner.job_id), key)
            if inner == voice_cmd.ConveyorControl("resume"):
                return self._voice_say(command, _VOICE_ASK_RESUME, ("resume",), key)
            return None
        if type(action) is voice_cmd.Ask:
            if action == voice_cmd.ASK_CANCEL and pending is None and pane is not None and not pane.get("running"):
                done = self._start_answer(command, key, None)  # VZPACK1: no job runs, so "durdur" may answer a stuck step
                if done is not None:
                    return done
            return self._voice_say(command, action.text, _VOICE_ASKS.get(action), key)
        if type(action) is voice_cmd.StatusText:
            return self._voice_say(command, action.text)
        if type(action) is voice_cmd.Warm and self._warm is not None:
            return self._voice_say(command, self._warm_word(action))
        if type(action) is voice_cmd.DaySummary and self._day_text is not None:
            return self._voice_say(command, self._day_answer())
        if action is None and pending is None:
            return self._start_answer(command, key, False)
        if action is None and pending is not None:  # a command word is never the answer to these questions
            if pending[0] == "start_text":
                return self._start_ask(command, key)
            if pending[0] == "fix_text":
                done = self._fix_target(command, _FIX_PREFIX + command.text, key, "fix_which", self._fix_ask)
                return self._voice_say(command, _FIX_NO_JOB) if done is None else done
            if pending[0] in _WHICH:
                return self._which_said(command, pending, key)
        return None  # TopicOpen (no title here), chat, DaySummary without a source: the inbox as today

    def _routed(self, command):
        """(the jobs pane or None, the router's voice action or None) of a text; it reads and acts on nothing."""
        pane = self._voice_jobs()
        shown = pane or ({"skipped": 0} if self._jobs is None else {})  # no source: surely no job
        rows = tuple(_voice_row(i) for part in ("running", "queued", "done") for i in shown.get(part, ()))
        return pane, voice_cmd.decide(router_tr.route(command.text), {"jobs": rows, "skipped": shown.get("skipped")})

    def _would_act(self, command):
        """V2VOICECONFIRM1FIX2: whether a text during a reading is words that would act or answer: a confirm of any
        kind, a bare yes, a voice command (a topic title and a correction of a running job too). It only reads; a
        raising route or pane makes it plain words, which run nothing either."""
        said = _voice_words(command.text)
        if said in _VOICE_CONFIRMS or said in _BARE_YES:
            return True
        try:
            if _titled_topic(command.text) is not None:
                return True
            if self._runs is not None:
                try:
                    jobs = self._jobs.jobs()
                except Exception:  # noqa: BLE001 - as _fix_target: decide refuses None for a correction only
                    jobs = None
                got = correction_target.decide(command.text, jobs)
                if type(got) is not correction_target.Decision or got.action is not correction_target.Action.NORMAL:
                    return True
            action = self._routed(command)[1]
        except Exception:  # noqa: BLE001 - never blocks chat
            return False
        kinds = (voice_cmd.ConveyorControl, voice_cmd.Confirm, voice_cmd.Ask, voice_cmd.StatusText)
        return type(action) in kinds or (type(action) is voice_cmd.DaySummary and self._day_text is not None)

    def _day_answer(self):
        """AC9ASK1: the host's day text of now; a fault or no text is the fixed line, never a turn of the brain."""
        try:
            text = self._day_text(self._wall())
        except Exception:  # noqa: BLE001 - a raising source or clock never reaches the window
            return _VOICE_FAILED
        return text if type(text) is str and text.strip() else _VOICE_FAILED

    def _start_ask(self, command, key):
        """VOICEWIRE1: show the new work as it would be written; only the confirm writes it. VOICESTART1: where the
        start button works, the question says that the same yes presses it, and the question remembers that it said so."""
        got = voice_job.start(_clean_text(command.text))  # as the pane shows it: one form for all
        if type(got) is not voice_job.Proposal:
            return self._voice_say(command, _VOICE_BAD_TEXT)
        if not self._screened(got.text):  # a turn's rule holds here too
            return self._voice_say(command, DORA_NOTE)
        starts = self._voice_starts(key)
        return self._voice_say(command, (_START_ASK_GO if starts else _START_ASK).format(got.text),
                               ("start", got.text, True) if starts else ("start", got.text), key)

    def _voice_starts(self, key):
        """VOICESTART1: may a yes of this window start work? The rule of the start button: this PC's own window only."""
        return self.can_start is True and self._is_own(key)

    def _start_said(self, pending, key):
        """VOICESTART1, under _voice_lock: write the job of this one yes, then press its start button; the receipt.

        The press is _start_or_tap, the very entry of the window's button: what it refuses it says in its own words,
        and the job stays in Kalanlar. A question that did not speak of a start is never answered with one.
        """
        if not self._list_work(pending[1]):
            return _VOICE_FAILED
        if pending[2:] != (True,) or not self._voice_starts(key):
            return _START_LISTED
        item_id = face_proposals.item_id(face_proposals.row_for(pending[1]))
        got = self._start_or_tap(Command("remaining_start", item_id=item_id))
        return _START_LISTED if type(got) is Refusal else _START_BEGUN

    def _fix_ask(self, command, job, text, key):
        """VOICEWIRE1: show the job and its correction; only the confirm stops and writes."""
        got = voice_job.correct(job, _clean_text(text))  # one form, as in _start_ask
        if type(got) is not voice_job.Proposal:  # no proposal, no yes to give
            lost = getattr(got, "reason", None) == "no running job"  # running, but nothing can stop it
            return self._voice_say(command, _FIX_LOST if lost else _VOICE_BAD_TEXT)
        # as it is shown and written, but without our own job id: its digits can look like a private number
        if not self._screened(got.text):
            return self._voice_say(command, DORA_NOTE)
        # the row carries the id, the only link to the stopped job; a row that does not fit is refused, never cut
        row = voice_job.start(f"Düzeltme ({got.job_id}): {got.text}")
        if type(row) is not voice_job.Proposal:
            return self._voice_say(command, _VOICE_BAD_TEXT)
        name = _clean_text(job.title, MAX_LABEL_CHARS, newlines=False)
        asked = _FIX_CONFIRM.format(name, row.text)
        return self._voice_say(command, asked, ("fix", got.job_id, asked, row.text), key)

    def _fix_stopped(self, done, job_id, text):
        """After the confirmed stop: write the correction only when the job of now is stopping or stopped."""
        pane = (self._voice_jobs() if type(done) is not Refusal else None) or {}
        states = [i.get("state") for part in ("running", "done") for i in pane.get(part, ())
                  if type(i) is dict and i.get("id") == job_id]
        if len(states) != 1 or _VOICE_STATE.get(states[0]) not in ("stopping", "stopped"):
            return _FIX_NOT_STOPPED
        return _FIX_LISTED if self._list_work(text) else _FIX_NOT_LISTED

    def _list_work(self, text):
        """Write one Kalanlar row; False when it was refused. add() answers a feed without a folder too."""
        now = self._wall() if callable(self._wall) else None
        if isinstance(face_proposals.add(getattr(self._feed, "state_dir", None), text, now), face_proposals.Refused):
            return False
        self._remaining_redraw(self._feed)
        return True

    def _correction(self, command, key, pending):
        """AC3WIRE1, under _voice_lock: the receipt of a correction for a running work run, or None (judge on).

        Only correction_target's closed list opens it. The text is data for that run's next task: it approves
        nothing. It is only queued here: correct() may wait for the inbox lock, and a send never does.
        """
        if pending is not None and pending[0] == "correct":
            hits = _jobs_said(command.text, pending[2])
            if len(hits) == 1:
                return self._queue_fix(command, hits[0][1], pending[1])
        return self._fix_target(command, command.text, key, "correct", self._queue_fix)

    def _fix_target(self, command, text, key, which, one):
        """The one rule for which job a correction means, typed or spoken: one(command, job, text, key) for a single
        target, the question (pending kind `which`) for several, None when the text corrects no running job."""
        try:
            jobs = self._jobs.jobs()
        except Exception:  # noqa: BLE001 - decide refuses None for a correction only; other text stays a turn
            jobs = None
        got = correction_target.decide(text, jobs)
        if type(got) is not correction_target.Decision:
            if got.reason == "bad correction":
                return self._refuse(Refusal("bad correction"))
            return self._voice_say(command, _VOICE_FAILED)  # jobs unreadable: never a guess, never a brain turn
        if got.action is correction_target.Action.NORMAL:
            return None
        if not self._screened(got.text):  # the run's worker does not screen it: a turn's rule holds here
            return self._voice_say(command, DORA_NOTE)
        if got.action is correction_target.Action.ATTACH:
            return one(command, got.jobs[0], got.text, key)
        asked = tuple((_clean_text(job.title, MAX_LABEL_CHARS, newlines=False), job) for job in got.jobs)
        return self._which_ask(command, (which, got.text, asked, _WHICH_REPEATS), key)

    def _which_ask(self, command, pending, key):
        """The question which job the correction means, with the names to answer with."""
        names = ", ".join(f"{name} ({word})" if word else name for name, word, _job in _ordered(pending[2]))
        return self._voice_say(command, _FIX_ASK.format(names), pending, key)

    def _which_said(self, command, pending, key):
        """VOICEUSE1: the answer to it. One job is taken; else the text is kept and the question asked again."""
        which, text, asked, left = pending
        hits = _jobs_said(command.text, asked)
        if len(hits) == 1:  # only "fix_which": _correction has already taken the one job of a "correct"
            return self._fix_ask(command, hits[0][1], text, key)
        if left < 1:
            return self._voice_say(command, _FIX_NO_MATCH)
        return self._which_ask(command, (which, text, hits or asked, left - 1), key)

    def _screened(self, text):
        """The brain's own check of a typed turn (a brain without one: True); a raising check is False."""
        try:
            screen = getattr(self._brain, "screen", None)
            return screen is None or screen(text) is True
        except Exception:  # noqa: BLE001
            return False

    def _queue_fix(self, command, job, text, key=None):
        self._fix_n += 1
        try:
            self._fixes.put_nowait((job.id, f"{self._boot}-c{self._fix_n:09d}", text))
        except queue.Full:
            return self._refuse(Refusal("busy"))
        return self._voice_say(command, _FIX_SENDING)

    def _run_fixes(self):
        """The one thread that calls correct() and detail(): both may wait for the inbox lock. Never raises."""
        item = None
        while not self._stop.is_set():
            if item is not None:
                self._say_row(self._deliver(*item))
            self._poll_detail()
            try:
                item = self._fixes.get(timeout=DETAIL_SECONDS)
            except queue.Empty:
                item = None

    def _deliver(self, job_id, ident, text):
        """Hand one correction to its run; the row that says what is known about it."""
        reason = "io"
        for _ in range(2):  # these two leave the outcome open: the same id again is stored once
            try:
                got = self._runs.correct(job_id, ident, text)
            except Exception:  # noqa: BLE001
                return _FIX_UNSURE
            if got is None:
                return _FIX_STORED
            reason = getattr(got, "reason", None)
            if reason not in ("io", "short write"):
                break
        if reason in ("too many", "too large"):
            return _FIX_FULL
        return _FIX_GONE if reason in ("closed", "not_owned", "not_running") else _FIX_UNSURE

    def _poll_detail(self):
        """Show changed detail rows; an unreadable detail shows none (never an old preview)."""
        try:
            got = self._runs.detail()
        except Exception:  # noqa: BLE001
            got = None
        rows = tuple(got) if type(got) is list else ()
        if rows == self._detail:
            return
        with self._vlock:
            self._detail = rows
            vm = self._rebuild()
        self._draw(vm)

    def _voice_jobs(self):
        """The jobs of now, not of the last built view; None without a source or when it cannot be read."""
        with self._vlock:
            return self._job_pane()

    def _voice_shown(self, key):
        mine = self.view(key)
        return mine if type(mine) is ViewModel else self._view

    def _voice_say(self, command, text, pending=None, key=None):
        """One system row (only _FIX_ASK, _FIX_CONFIRM and the day text name jobs); the receipt has no turn, so no window waits."""
        with self._send_lock:  # ends a reading as an accepted text does, also when its last chunk is synthesized
            self._barge()
        self._say_row(text, pending, key)
        return Command(**{**{s: getattr(command, s) for s in Command.__slots__}, "entry_id": None})

    def _cancel_queued(self, command, item):
        """AC2USE1: a job that waits in the queue has no process: only this one leaves the queue; the start object says so."""
        if item["stoppable"] is not True:
            return self._refuse(Refusal("not_stoppable"))
        try:
            if self._starts.cancel(item["id"]) is None:
                return command
        except Exception:  # noqa: BLE001
            return self._refuse(Refusal("unknown_job"))
        return self._stop_begun(command)  # JOBFAULTS1: it left the queue by starting in this very moment

    def _stop_begun(self, command):
        """JOBFAULTS1: stop the job that the queued run of this command became, once, in a fresh list of jobs."""
        try:
            job_id = self._starts.running(command.job_id)
        except Exception:  # noqa: BLE001
            job_id = None  # no job: the look below finds no row and refuses "unknown_job"
        pane = self._voice_jobs()  # JOBFAULTS1FIX: built under _vlock, which is free again when the stop runs
        if pane is None:  # HOSTPACK1: the jobs of now cannot be read, and an older list is no ground for a stop
            return self._refuse(Refusal("unknown_job"))
        fields = {s: getattr(command, s) for s in Command.__slots__}
        got = self._stop_job(Command(**{**fields, "job_id": job_id}), pane)
        return command if type(got) is Command else got  # stopped the way a running one is: never both, never neither

    def _refuse_start(self, reason):
        """The refusal of a start or a card tap, with its sentence in the talk: the window has no text of its own for it."""
        self._say_row(_START_TEXTS.get(reason, _START_TEXTS["not_available"]))
        return self._refuse(Refusal(reason))

    def _shown_work(self, item_id):
        """The text of a Kalanlar row in the pane, or None; under _vlock."""
        shown = (self._pane or {}).get("remaining") or {}
        rows = zip(shown.get("ids") or (), shown.get("rows") or ())  # the feed rides the row ids inside the document
        return next((r["work"] for shown_id, r in rows if shown_id == item_id), None)

    def _row_text(self, item_id):
        """The text a Kalanlar row has now, read from its file again; None when it is gone or cannot be read."""
        if self._feed is None or not self._remaining_redraw(self._feed):
            return None
        with self._vlock:
            return self._shown_work(item_id)

    def _start_or_tap(self, command):
        """AC2WIRE1: Başlat of a Kalanlar row or a tap on an open plan card; the work goes on in the start object's threads."""
        try:
            if command.name == "card_tap":
                got = self._starts.tap(command.card_id, command.choice)
            elif command.name == "work_go":
                got = self._starts.go(command.job_id)
            else:
                with self._vlock:
                    work = self._shown_work(command.item_id)
                if work is None:
                    return self._refuse_start("unknown_item")
                if not self._screened(work):  # the row's text is the first message of a dialog: it goes to a model
                    return self._refuse_start("screened")
                got = self._starts.start(command.item_id, work)
        except Exception:  # noqa: BLE001 - a broken start object is a refusal, never a dead window
            return self._refuse_start("not_available")
        return command if got is None else self._refuse_start(str(getattr(got, "reason", "not_available")))

    def _show_card(self, row):
        """CardFlow's row: True when it is on the screen. An answered row replaces its open one, never the other way round."""
        with self._vlock:
            if self._stop.is_set():
                return False
            old = next((r for r in self._cards if r["card_id"] == row["card_id"]), None)
            if old is not None and old["state"] != "PENDING":
                return False
            if old is None and len(self._cards) >= _CARD_ROWS:
                done = next((r for r in self._cards if r["state"] != "PENDING"), None)
                if done is None:
                    return False  # every row is an open question: none is dropped for a new one
            line = self._card_lines.get(row["card_id"]) or self._card_line(row["card_id"])
            if line is None:
                return False  # no line of its own in the record: no card without a reply_to
            if old is None and len(self._cards) >= _CARD_ROWS:
                self._cards.remove(done)
                self._card_lines.pop(done["card_id"], None)
            self._card_lines[row["card_id"]] = line
            row = dict(row)
            if row.pop("own_only", False) is not False:  # before the view is built: no window sees it in between
                self._own_cards |= {row["card_id"]}  # never dropped: an older view may still hold the card
            new = {**row, "id": f"card:{row['card_id']}", "after": line["id"], "reply_to": line["id"]}
            self._cards = [r for r in self._cards if r is not old] + [new]
            vm = self._rebuild()
        self._draw(vm)
        return True

    def _starts_changed(self):
        with self._vlock:
            vm = self._rebuild()
        self._draw(vm)

    def _card_line(self, card_id):
        """Under _vlock: write the service's short line for this card to the record; its row, or None when it is not there.
        The key names the card, so two cards never share it. It is a system note, not a turn: the core and the phone drop it."""
        key = f"card-line:{card_id}"
        try:
            if self._record.append(key, {"key": key, "who": "system", "note": "card", "text": _CARD_LINE}) not in ("ok", "exists"):
                return None
        except Exception:  # noqa: BLE001
            return None
        return {"id": key, "kind": "text", "after": self._newest(), "who": "system", "text": _CARD_LINE}

    def _phone_note(self):
        """V2RESTARTKEEP1, under _vlock: the record names the switch only so that the next start can say it is off again.
        Nothing ever sets the switch from it, and a note that cannot be written never changes the switch."""
        self._phone_n += 1
        key = f"phone-line:{self._boot}:{self._phone_n}"
        try:
            self._record.append(key, {"key": key, "who": "system", "note": "phone", "on": self._phone_approve})
        except Exception:  # noqa: BLE001
            pass

    def _voice_row(self, text, after, page=None):
        """Under _vlock: a new system row after that entry. A fixed receipt also goes into the record; any other text may be
        private or a question and stays in memory. A receipt that cannot be written is still shown."""
        self._voice_n += 1
        row_id = f"voice:{self._voice_n}" if page is None else f"reply:work-{self._voice_n}"  # port: only a reply has files
        row = {"id": row_id, "kind": "text", "after": after, "who": "system" if page is None else "jarvis", "text": text}
        if text in _KEPT_LINES:
            row["kept"], key = True, f"voice-line:{self._boot}:{self._voice_n}"
            try:
                self._record.append(key, {"key": key, "who": "system", "note": "voice", "text": text, "after": after})
            except Exception:  # noqa: BLE001
                pass
        return row

    def _say_row(self, text, pending=None, key=None, page=None):
        """page (AC7ACCEPT2): the file name in the output folder that this row's "Aç" opens; None: no open action.
        AC7WIRE1: True only when the view this window draws now holds the new row with its whole text."""
        with self._vlock:
            if pending is not None:
                self._voice_pending[key] = pending
            new = self._voice_row(text, self._newest(), page)
            row_id = new["id"]
            self._voice_rows = _trimmed(self._voice_rows + [new])
            if page is not None:
                held = {row["id"] for row in self._voice_rows}
                self._work_pages = {**{k: v for k, v in self._work_pages.items() if k in held}, row_id: (page,)}
            vm = self._rebuild()
        if not self._draw(vm) or self._stop.is_set():
            return False
        whole = _readable(text)
        views = [self.view(d) for d in {LOCAL_DEVICE, self._own}]  # OWNWIN1: also where the paired window of this PC stands now
        return all(type(seen) is ViewModel and any(r.entry_id == row_id and r.text == whole for r in seen.rows)
                   for seen in views)

    def _dialog_open(self, key):
        """V2VOICECONFIRM1 F1: whether the start dialog of a Kalanlar row waits for an answer typed here as well.
        The start object has no public question for it: its field is read, never written; anything odd means no.
        FIX F9: it waits only once its question was shown (a stage); a dialog still being prepared asks nothing."""
        try:
            talk = getattr(self._starts, "_talk", None)
            return self._is_own(key) and talk is not None and getattr(talk, "stage", None) is not None
        except Exception:  # noqa: BLE001 - a broken start object never blocks the chat
            return False

    def _start_answer(self, command, key, word):
        """AC7WIRE1: a message typed here may answer the open dialog of a Kalanlar row; None: it is not for the dialog.
        VZPACK1: word None offers it to the question of a stuck step alone."""
        take = getattr(self._starts, "answer" if word is not None else "answer_stuck", None)
        if not self._is_own(key):
            return None
        try:
            got = take(command.text, self._screened) if word is None else take(command.text, word, self._screened)
            text = {"taken": _ANSWER_TAKEN, "wait": _ANSWER_WAIT, "screened": DORA_NOTE}.get(got)
        except Exception:  # noqa: BLE001 - a start object without answer, or a broken one, never blocks the chat
            return None
        if got == "held":  # V2RESTARTKEEP1: its question is on the screen; until that is answered no chat turn runs from it
            with self._send_lock:
                self._barge()
            self._typed = [*self._typed, self._reserve(command.text, key)][-_TYPED_MAX:]
            return Command(**{**{s: getattr(command, s) for s in Command.__slots__}, "entry_id": None})
        freed = self._freed() if got == "taken" else None
        if freed is not None:
            return self._send_freed(command, key, freed)
        return None if text is None else self._voice_say(command, text)

    def _freed(self):
        """V2RESTARTKEEP1: the held text that this "hayır" sent back to the chat, or None."""
        try:
            text = self._starts.released()
        except Exception:  # noqa: BLE001 - a start object without it holds no text
            return None
        return text if type(text) is str else None

    def _reserve(self, text, key):
        """V2RESTARTKEEP3FIX: a turn id for a text that goes to the chat later, with the window and the topic of this moment."""
        with self._send_lock:
            self._n += 1
            held = {"id": f"{self._boot}-{self._n:09d}", "text": text, "device": key, "command": None, "entry_id": None,
                    "no_local": False, "files": False, "told": False}
            self._bind_topic("in:pc:" + held["id"])
        return held

    def _send_freed(self, command, key, text):
        """Send the held text to the chat; the receipt names its turn, so the window waits for that answer. While the inbox is
        full the text stays held (_send_owed) and the receipt names no turn. Its files are settled here, once: a file he adds
        while it waits belongs to his next message."""
        fields = {s: getattr(command, s) for s in Command.__slots__}
        # the very object he typed, so an equal text of an ended dialog is never taken for it; what is older is gone
        at = next((n for n, one in enumerate(self._typed) if one["text"] is text), None)
        held = self._reserve(text, key) if at is None else self._typed[at]
        self._typed = self._typed if at is None else self._typed[at + 1:]
        held["command"] = Command(**{**fields, "text": text})
        with self._send_lock:
            if not self._stop.is_set():  # after a stop the text is lost: its files stay for his next message
                bound = self._bind_files(held["device"], "in:pc:" + held["id"])
                held["no_local"], held["files"] = bound is None, bool(bound)
        with self._owed_lock:
            self._owed.append(held)
        self._send_owed()
        if held["entry_id"] is None:
            with self._send_lock:
                self._barge()
        return Command(**{**fields, "entry_id": held["entry_id"]})

    def _send_owed(self):
        """V2RESTARTKEEP3: give the inbox every freed text in order, each at most once, and say what became of it. Only a full
        inbox leaves a text held. The lock is held over the attempt, so a sender, the worker and stop() never take the same one,
        and over the line that names its result, so "it waits" never stands after "sent" or "lost"."""
        with self._owed_lock:
            while self._owed:
                held = self._owed.pop(0)
                try:
                    got = self._put(held["command"], held["device"], False, held)
                except Exception as exc:  # noqa: BLE001 - nobody knows whether it went in: never sent a second time
                    self._count("errors", exc)
                    got = None
                if type(got) is Command:
                    held["entry_id"] = got.entry_id
                    self._say_row(_HELD_SENT)
                elif type(got) is Refusal and got.reason == "busy":
                    self._owed.insert(0, held)
                    for one in self._owed:
                        if not one["told"]:
                            one["told"] = True
                            self._say_row(_HELD_WAITS)
                    break
                else:
                    self._say_row(_HELD_CLOSED if self._stop.is_set() else _HELD_NOT_SENT)
                    if held["files"]:
                        self._say_row(_HELD_FILES_LOST)

    def _send_once(self, command, device):
        """NITROONCE1: _send_text at most once per device and send id; a send without an id is handled as before.

        The id is claimed before anything acts. A send that did not happen gives it back; one that raised, or whose
        inbox raised, keeps it, because the turn may have begun. In memory only: the talk log's line has no place for it.
        """
        if command.send_id == "":
            return self._send_text(command, device)
        if not is_device(device):
            return self._refuse(Refusal("bad_device"))
        with self._claim_lock:
            held = self._claims.setdefault(device, {})
            claim = held.get(command.send_id)
            first = claim is None
            if first:
                if len(held) >= SEND_IDS:
                    old = next((i for i, c in held.items() if c.done.is_set()), None)
                    if old is None:  # every one is still being answered: none of them may be forgotten
                        return self._refuse(Refusal("busy"))
                    del held[old]
                claim = held[command.send_id] = _Claim(command.text)
        if not first:
            if claim.text != command.text:
                return self._refuse(Refusal("send_id_used"))
            if not claim.done.wait(SEND_WAIT):
                return self._refuse(Refusal("busy"))
            if claim.answer is None:
                return self._refuse(Refusal("outcome_unknown"))
            return self._refuse(claim.answer) if type(claim.answer) is Refusal else claim.answer
        try:
            claim.answer = self._send_text(command, device)
            if type(claim.answer) is Refusal and claim.answer.reason != "inbox_unavailable":
                with self._claim_lock:  # it did not happen: a later press may send it
                    if held.get(command.send_id) is claim:
                        del held[command.send_id]
            return claim.answer
        finally:
            claim.done.set()

    def _warm_word(self, action):
        """E1WIRE2: his word turns warm on or off, or holds it. The answer names the time that really ends the session:
        the silence time (20 minutes, or a hold and 5 more), never past the 30 minute safety time."""
        if action.action == "off":
            if not self._warm.off():
                return _WARM_IS_OFF
            self._warm_closed(row=False)  # the answer itself is the closing line
            return _WARM_CLOSED
        chat = self._warm_chat()
        if chat is None:
            return _WARM_NO_TOPIC
        if self._warm.tick(self._job_runs()) or self._warm.leave(chat):  # the old session's end is told first
            self._warm_closed()
        done = self._warm.hold(chat, action.minutes) if action.action == "hold" else self._warm.on(chat)
        left = self._warm.field()
        return _WARM_OPEN.format(left["minutes"]) if done and left else _VOICE_FAILED

    def _warm_chat(self):
        """The chat id of the topic that is current now; None when it is unknown."""
        if self._turn_topics() is None:
            return _ONE_CHAT
        try:
            topic = self._focus.focus.topic
        except Exception:  # noqa: BLE001 - fail closed: an unknown topic is never kept warm
            return None
        return _chat_id(topic) if type(topic) is str else None

    def _warm_closed(self, row=True):
        """Warm just ended: its session is dropped, its record removed, one line in the window, one on the phone."""
        last = True
        try:
            # E1WIRE2RLFIX: an end that warm was opened again after tells nothing and leaves the new session alone
            last = self._warm is None or self._warm.closing() is not False
            if type(self._brain) is _PortBrain and (last or self._warm.kept() == ""):
                self._brain.drop_session()
            if row and last:
                self._say_row(_WARM_CLOSED)
        except Exception as exc:  # the phone line must still go out
            self._count("errors", exc)
        self._warm_clear()
        try:
            if self._warm_tell is not None and last:
                self._warm_tell(_WARM_CLOSED)
        except Exception as exc:
            self._count("errors", exc)

    def _warm_clear(self):
        """E1WIRE2RL: the CLI's record of every ended session is removed; the open one's stays. Never raises."""
        try:
            if self._warm is not None and self._warm_clean is not None:
                self._warm_clean(self._warm.kept)
        except Exception as exc:
            self._count("errors", exc)

    def _warm_tick(self):
        """Once per worker step: the silence counter, the minutes in the view, and a due ping while PING is on."""
        if self._warm is None:
            return
        try:
            if self._warm.tick(self._warm.is_open() and self._job_runs()):  # the job list is a file: read only while warm
                return self._warm_closed()
            if self._warm.field() != self._warm_shown:
                with self._vlock:
                    vm = self._rebuild()
                self._draw(vm)
            if PING and self._lane is not None and not self._pinging and self._warm.due():
                self._pinging = True
                self._turns.put(_PING_TURN)  # the lane runs one thing at a time: never beside a turn
        except Exception as exc:
            self._count("errors", exc)

    def _job_runs(self):
        """True while a job runs that holds the silence count; approved work (work_run) never does."""
        try:
            return any(job.state == "running" and getattr(job, "kind", None) != "work_run"
                       for job in self._jobs.jobs())
        except Exception:  # noqa: BLE001 - no readable job list never keeps a session open
            return False

    def _ping(self):
        """On the turn lane: one keep-warm call, if it is still due. Nothing of it is logged or shown."""
        try:
            session = self._warm.due()
            if not session:
                return
            ok = self._brain.ping() and self._brain.session() == session
            if not ok:
                self._brain.drop_session()  # what the port holds now is not the warm session
            if self._warm.pinged(ok, session):
                self._warm_closed()
        except Exception as exc:
            self._count("errors", exc)
        finally:
            self._pinging = False

    def _send_text(self, command, device=LOCAL_DEVICE):
        try:
            command.text.encode("utf-8")
        except UnicodeError:
            return self._refuse(Refusal("text must be valid unicode"))
        waited = bool(self._voice_pending)  # E1LOCALWIRE1: read first, _voice ends the question it answers
        handled = self._voice(command, device)  # VOICECMD3: an L0 command acts here only
        if handled is not None:
            return handled
        return self._put(command, device, waited)

    def _put(self, command, device, waited, held=None):
        """One text into the inbox: the receipt with its turn, or a Refusal. A held text has its id, files and topic already."""
        with self._send_lock:  # stop() sets its flag under this lock: never between the check and the put
            if self._stop.is_set():
                return self._refuse(Refusal("stopped"))
            if self._waiting() >= QUEUE_DEPTH:  # TURNQUEUE1R: QUEUE_DEPTH typed waiters; no id consumed
                return self._refuse(Refusal("busy"))
            if held is None:
                self._n += 1
            item = {"id": f"{self._boot}-{self._n:09d}" if held is None else held["id"], "kind": "text", "text": command.text}
            self._queued.add(item["id"])  # TURNLANE1 F2: before the put, so an ack the put races with frees it
            if waited or held is not None and held["no_local"]:
                self._no_local.add(item["id"])
            if held is None:
                # ATTBRAIN1FIX F1: bound before the put, so the worker never takes the turn ahead of its chips
                if self._bind_files(device, "in:pc:" + item["id"]) is None:
                    self._no_local.add(item["id"])
                self._bind_topic("in:pc:" + item["id"])  # TOPICWIRE1: before the put, so the turn never runs unbound
            try:
                self._inbox.put(item)
            except Exception:
                self._queued.discard(item["id"])
                self._no_local.discard(item["id"])
                item = None
            if item is not None:  # TTSBARGE1: stop only on an accepted text; the core takes it under this lock order
                self._barge()
        if item is None:
            return self._refuse(Refusal("inbox_unavailable"))
        if self._busy:
            self._redraw()  # TURNQUEUE1R: the core is blocked in ask; show the waiting count now
        self._wake.set()
        # FACECILA4D K74: the receipt names the turn this send made, so a window waits for that answer only
        return Command(**{**{s: getattr(command, s) for s in Command.__slots__}, "entry_id": "in:pc:" + item["id"]})

    def _bind_files(self, device, entry):
        """The files this entry takes from the window's pending ones, () for none; None: refused or raised, so there may be
        attachments (E1LOCALWIRE1) and the turn is never answered locally."""
        if self._attach is None or not is_device(device):
            return ()
        try:
            bound = self._attach.bind(device, entry)
        except Exception:  # noqa: BLE001 - a raising bind never drops the turn; it asks without images
            return None
        return bound if type(bound) is tuple else None

    def _bind_topic(self, entry):
        """TOPICWIRE1: an accepted text keeps the topic that is current now. A store that refuses or raises never
        drops the turn: its topic stays unknown, so it runs without earlier turns and is fed to none."""
        try:
            self._focus.bind(entry)
        except Exception:  # noqa: BLE001 - also no store, or one that keeps no turns
            pass

    def _turn_topics(self):
        """TOPICWIRE1: turn key -> topic title or None, never raising; None when the store keeps no turns.
        LONGFAST1: one pass over the log asks one snapshot of the store, where the store gives one."""
        try:
            read = self._focus.topic_of
        except Exception:  # noqa: BLE001 - no store, or a FocusState: every turn is one conversation, as before
            return None
        try:
            read = getattr(self._focus, "turn_topics", lambda: read)()
        except Exception:  # noqa: BLE001 - fail closed: every topic is unknown
            read = None

        def topic_of(key):
            try:
                got = read(key)
            except Exception:  # noqa: BLE001 - fail closed: an unknown topic
                return None
            return got if type(got) is str else None
        return topic_of

    def _attach_command(self, command, device):
        """ATTINTAKE1R: attach_blob / detach / attach_screenshot for one device; a Refusal with a fixed word."""
        device = LOCAL_DEVICE if device == "" or device is None else device
        if not is_device(device):
            return self._refuse(Refusal("bad_device"))
        if command.get("name") == "attach_screenshot":
            return self._refuse(Refusal("use_blob"))
        if self._files is None or self._attach is None:
            return self._refuse(Refusal("not_available"))
        result = validate(command, self.view(device))  # shape only: remove() answers not_yours itself
        if type(result) is Refusal:
            return self._refuse(result)
        if result.name == "detach":
            got = self._attach.remove(device, result.attachment_id)
        else:
            taken = self._files.take(result.blob_id, device)  # once: the blob is gone, accepted or refused
            if taken is None:
                return self._refuse(Refusal("unknown_blob"))
            name, data = taken
            got = self._attach.add(bytes(data), name, "local" if device == LOCAL_DEVICE else "remote", device)
        if not isinstance(getattr(got, "attachment_id", None), str):  # the index's Refused carries only a reason
            reason = str(getattr(got, "reason", "kind"))
            return self._refuse(Refusal(_ATTACH_REASONS.get(reason, reason)))
        self._wake.set()
        return result

    def _phone_on(self):
        """PHONESENDSVC1: K24 on and a client wired (the host passes both only then)."""
        if self._phone is None or self._phone_ready is None:
            return False
        try:
            return self._phone_ready() is True
        except Exception:
            return False

    def _phone_view(self, vm):
        """phone_ready plus each sent PC row's chips from the attachment index, state included; vm on any fault."""
        if type(vm) is not ViewModel or self._phone is None or self._phone_ready is None:
            return vm
        try:
            rows = tuple(self._phone_chips(row) for row in vm.rows)
            return ViewModel(**{**{s: getattr(vm, s) for s in ViewModel.__slots__}, "rows": rows,
                                "phone_ready": self._phone_on()})
        except Exception:
            return vm

    def _phone_chips(self, row):
        entry = getattr(row, "entry_id", None)
        if type(row) is not Row or type(entry) is not str or not entry.startswith("in:pc:") or self._attach is None:
            return row
        chips = tuple(Chip(name=_clean_text(rec.name, MAX_LABEL_CHARS, newlines=False), size=rec.bytes,
                           kind=rec.kind if rec.kind in CHIP_KINDS else "file", attachment_id=rec.attachment_id,
                           origin="phone" if rec.origin == "telegram" else "pc", phone=rec.phone)
                      for rec in self._attach.for_entry(entry) or ())
        return Row(**{**{s: getattr(row, s) for s in Row.__slots__}, "chips": chips}) if chips else row

    def _to_phone(self, result, device):
        """K39: the claim runs here (index checks, decide, "sending", attempt record); the upload on its own
        thread, never under _vlock; the command answers at once and the view shows "sending", then the result.
        ATTOWN1: only the device that bound the chip may send it; no index record means refuse (fail closed)."""
        if not self._phone_on():
            return self._refuse(Refusal("kanal kapalı"))
        try:
            record = self._attach.get(result.attachment_id)
        except Exception:
            record = None
        if record is None or getattr(record, "device_id", None) != device:
            return self._refuse(Refusal("not_owner"))
        try:
            got = self._phone(result.attachment_id)
        except Exception:
            got = None
        if not callable(got):
            reason = getattr(got, "reason", None)
            return self._refuse(Refusal(reason if type(reason) is str and reason else "not_available"))

        def run():
            try:
                got()
            except Exception:
                pass  # the sender marks "failed" itself
            self._phone_redraw()
        threading.Thread(target=run, name="face-phone-send", daemon=True).start()
        self._phone_redraw()
        return result

    def _phone_redraw(self):
        with self._vlock:
            vm = self._rebuild()
        self._draw(vm)

    def _redraw(self):
        with self._vlock:
            vm = self._rebuild()
        self._draw(vm)

    def _refuse(self, refusal):
        self._count("refusals")
        return refusal

    def _shown_alert(self):
        """E3SERVICE1: the alert the ladder shows now, or None. Runs under _vlock, so shown() is a memory read only;
        a broken ladder or an odd alert is no alert, never a view that cannot be built."""
        if self._attention is None:
            return None
        try:
            alert = self._attention.shown()
            return dict(alert) if type(alert) is dict and is_canonical_alert(alert) else None
        except Exception:  # noqa: BLE001 - the window goes on without the alert
            return None

    def _alert_seen(self, command):
        """E3SERVICE1: "Gördüm" on the shown alert (validate has compared the id). The alert leaves the view only when
        the ladder says exactly True, so a close that was not written keeps the ring."""
        if self._attention is None:
            return self._refuse(Refusal("not_available"))
        try:
            got = self._attention.seen(command.alert_id)
            if got is not True:
                return self._refuse(Refusal(got.reason))
        except Exception:  # noqa: BLE001 - a raising ladder never reaches the window
            return self._refuse(Refusal("save_failed"))
        self._redraw()
        return command

    def redraw(self):
        """E3SERVICE1: the ladder calls this when the alert it shows has changed."""
        self._redraw()

    def _choose_brain(self, command):
        """BRAINPICK3A: save the brain pick for the next turn; the view does not change, the file is the only effect.

        This PC's window and a paired remote one (HOSTPACK2): net_server lets only a paired device in and judges the
        command (REMOTE_COMMANDS, then port.validate). No device check here, both are stored the same way."""
        if self._brain_choice is None:
            return self._refuse(Refusal("not_available"))
        try:
            got = self._brain_choice(command.family, command.effort)
            return command if type(got) is tuple else self._refuse(Refusal(got.reason))
        except Exception:  # noqa: BLE001 - a raising saver never reaches the window
            return self._refuse(Refusal("save_failed"))

    def brain_pick(self):
        """BRAINPICK4: the saved brain pick and its menu in the form the view reads, or None; read when asked."""
        try:
            return None if self._brain_saved is None else self._brain_saved()
        except Exception:  # noqa: BLE001 - no path and no file text of a failed read reaches the window
            return None

    def _view_open(self, command, device, shown):
        """E2WIRE1: show the file of the shown answer as this window's card; every failure is a Refusal and no card.

        This PC only: net_server judges the origin (REMOTE_COMMANDS, then port.validate). The file is read outside the lock; of two
        opens at the same moment the first one stays, and one that an open or a close overtook is refused."""
        if self._holo_open is None:
            return self._refuse(Refusal("not_available"))
        with self._speak_lock:
            turn = self._holo_turns.get(device, 0)
        try:
            name = next(row for row in shown.rows if row.entry_id == command.entry_id).chips[command.index].name
            suffix = "." + name.rpartition(".")[2].lower()
            got = self._holo_open(shown.holo, _HOLO_SUFFIXES.get(suffix, suffix), name)
            card = Refusal(got.reason) if hasattr(got, "reason") else _holo_card(got, name, self._out_root)
        except Exception:  # noqa: BLE001 - a raising opener or an unreadable file never reaches the window
            card = Refusal("unreadable")
        if type(card) is Refusal:
            return self._refuse(card)
        with self._speak_lock:
            layer = self._private.get(device, {})
            first = layer.get("holo") is None and self._holo_turns.get(device, 0) == turn
            if first:
                self._holo_turns[device] = turn + 1
                self._private[device] = {**layer, "holo": card}
        if not first:
            return self._refuse(Refusal("already_open"))
        self._wake.set()
        return command

    def _view_close(self, command, device):
        """E2WIRE1: take this window's card away; closing with no card open is not an error."""
        with self._speak_lock:
            self._holo_turns[device] = self._holo_turns.get(device, 0) + 1
            layer = self._private.get(device, {})
            if "holo" in layer:
                self._private[device] = {field: value for field, value in layer.items() if field != "holo"}
        self._wake.set()
        return command

    def _remaining_edit(self, command):
        """REMAININGADD1: a view-class edit of remaining.json; the pane refreshes at once.

        Single writer: proposals._WRITE_LOCK (taken before _vlock, never inside it).
        """
        feed = self._feed
        if getattr(feed, "state_dir", None) is None or getattr(feed, "inbox_dir", None) is None:
            return self._refuse(Refusal("not_available"))
        now = self._wall() if callable(self._wall) else None
        if command.name == "remaining_add":
            with self._vlock:
                listed = any(p.get("id") == command.proposal_id for p in ((self._pane or {}).get("proposals") or ()))
            got = face_proposals.summary_of(feed.inbox_dir, command.proposal_id)
            if not isinstance(got, face_proposals.Refused):
                got = face_proposals.add(feed.state_dir, got, now) if listed else face_proposals.Refused("unknown_proposal")
        else:
            got = face_proposals.remove(feed.state_dir, command.item_id, now)
        if isinstance(got, face_proposals.Refused):
            return self._refuse(Refusal(got.reason))
        self._remaining_redraw(feed)
        return command

    def _remaining_redraw(self, feed):
        try:
            feed.reload_remaining()
            snap = feed.snapshot()
            if type(snap) is dict and set(snap) - {"proposals"} == PANE_KEYS:
                with self._vlock:
                    self._pane = snap
                    vm = self._rebuild()
                self._draw(vm)
                return True
        except Exception:
            pass  # the next feed poll redraws the pane
        return False

    def _count(self, name, exc=None):
        with self._count_lock:  # senders and the worker both count
            self._counts[name] += 1
            if exc is not None:
                self._counts["last_error"] = type(exc).__name__

    def stop(self, timeout=2.0):
        """Ask the worker to stop between steps: "stopped" or "still_running"; never kills it.

        Stage A limit: the inbox is in memory, so every unacknowledged item (accepted but not yet
        taken, or taken but not acked, for example after a failed reply append) ends with the
        process; their sends returned the Command. A send after stop is refused.
        """
        with self._send_lock:  # a send in progress finishes its put first; later sends see the flag
            self._stop.set()
        self._send_owed()  # V2RESTARTKEEP3: every send is refused now, so a text still held is named as lost
        with self._vlock:
            self._rebuild()  # the link is "unknown" from now on
        self._wake.set()
        self._turns.put(None)
        try:
            self._fixes.put_nowait(None)  # AC3WIRE1: wakes the thread; a correction not handed over yet ends here
        except queue.Full:
            pass  # not empty: its next get returns at once
        end = None if timeout is None else self._monotonic() + timeout  # TURNLANE1FIX F5: one deadline for both
        self._thread.join(timeout)
        if self._lane is not None:
            self._lane.join(None if end is None else max(0.0, end - self._monotonic()))
        if self._fixer is not None:
            self._fixer.join(None if end is None else max(0.0, end - self._monotonic()))
        alive = any(t is not None and t.is_alive() for t in (self._thread, self._lane, self._fixer))
        return "still_running" if alive else "stopped"

    def _run_lane(self):
        """TURNLANE1: one turn at a time, in hand-over order; the core lock is the one log writer."""
        while not self._stop.is_set():
            key = self._turns.get()
            if key is None or self._stop.is_set():
                break
            if key is _PING_TURN:
                self._ping()
                continue
            done = False
            try:
                with self._writer.lock:
                    if self._stop.is_set():  # POLISHB-TURNLANE1RB2 F2: stop() came while this lane waited
                        break
                    done = self._writer.turn(key)
            except Exception as exc:
                self._count("errors", exc)
            if done:  # TURNLANE1FIX F1: an unanswered turn keeps the worker's paced wait
                self._wake.set()  # the worker publishes the answer and takes the next item now

    def _waiting(self):
        """TURNLANE1 F1: typed turns waiting; the one being asked counts only when it is typed and still queued."""
        running = self._running
        if running is not None and running[1] != "typed":
            return len(self._queued)
        if running is None:  # TURNLANE1FIX F4: the lane queue's head, held before its ask starts
            head = next(iter(list(self._writer.handed)), None)
            # POLISHB-TURNLANE1RB2 F1: nothing handed yet: the newest take's head (a take here would
            # reset the merged inbox's ack routes, so the send path never peeks the inbox itself)
            head = head[6:] if head is not None else self._head
            if type(head) is str and head not in self._queued:
                return len(self._queued)
        return max(0, len(self._queued) - 1)

    def _run(self):
        try:
            while not self._stop.is_set():
                self._wake.clear()
                self._poll_feed()
                self._warm_tick()
                failed = False
                try:
                    self._core.step()
                    self._count("steps")
                except Exception as exc:
                    self._count("errors", exc)
                    failed = True
                if self._stop.is_set():
                    break
                if self._owed and self._waiting() < QUEUE_DEPTH:  # V2RESTARTKEEP3: a turn ended, so a held text goes now
                    self._send_owed()
                self._wake.wait(BACKOFF_SECONDS if failed else POLL_SECONDS if self._writer.fresh else IDLE_SECONDS)
        finally:
            if self._lane is not None:  # TURNLANE1: the instance lock is held until the asked turn is done
                self._turns.put(None)
                self._lane.join()
            if self._lock is not None:
                self._lock.release()

    def _newest(self):
        """Under _vlock: the id of the core's last entry, "" while it has none."""
        entries = _entries(self._model, self._notes, self._fail_codes)
        return entries[-1]["id"] if entries else ""

    def _all_entries(self):
        """Under _vlock: the core's entries, each voice row right after the entry it followed."""
        entries = _entries(self._model, self._notes, self._fail_codes)
        for row in reversed(self._voice_rows):  # newest first: rows after the same entry keep their order
            entries.insert(_anchor_end(row["after"], entries) or 0, row)
        for row in reversed(list(self._card_lines.values())):
            entries.insert(_anchor_end(row["after"], entries) or 0, row)
        for row in reversed([r for r in self._cards if r["state"] != "PENDING"]):
            entries.insert(_anchor_end(row["after"], entries) or 0, row)
        return entries + [r for r in self._cards if r["state"] == "PENDING"]  # an open question stays last, in reach

    def _rebuild(self):
        """Under _vlock: present the last core model; swap only a ViewModel.

        This in-window service is the service: its link is "ok" while it runs, "unknown" once stopped.
        """
        sources = self._sources()  # taken before the build: a change during it is seen at the next publish
        built = self._present(self._all_entries(), sources[-1])
        bound = self._bound(built)
        vm = self._phone_view(built)
        if type(vm) is ViewModel:
            self._view, self._built = vm, (*sources, bound)
        return vm

    def _sources(self):
        """LONGFAST1, under _vlock: what a view is built from and can change, but for its rows' chips (_bound).
        Rows and codes that change in place are copied, so an old value is never compared with itself."""
        return (self._model, dict(self._fail_codes), [dict(r) for r in self._voice_rows],
                [dict(r) for r in self._card_lines.values()], [dict(r) for r in self._cards],
                self._phone_on(), self._inputs())

    def _bound(self, vm):
        """LONGFAST1: the attachment records behind the shown rows' chips, the upload state included.
        None: no index, no view, or an index that raises."""
        try:
            return [(row.entry_id, self._attach.for_entry(row.entry_id)) for row in vm.rows
                    if row.entry_id.startswith("in:pc:")]
        except Exception:
            return None

    def _inputs(self):
        """Under _vlock: what present() gets beside the entries, read once per build."""
        alert = self._shown_alert()
        ring = "needs_you" if alert is not None else "thinking" if self._busy else "idle"
        waiting = min(QUEUE_DEPTH, self._waiting()) if self._busy else 0
        link = "unknown" if self._stop.is_set() else "ok"
        pane = self._pane or {}
        return {"state": {"ring": ring}, "mode": self._mode, "window": self._window, "link": link, "alert": alert,
                "board": pane.get("board"), "remaining": pane.get("remaining"), "topics": pane.get("topics"),
                "proposals": pane.get("proposals"), "topic_switch": self._focus is not None, "recap": False,
                "jobs": self._job_pane(), "speech_available": self._speaker is not None, "waiting": waiting,
                "job_detail": self._detail,  # FACESPEAKBIND1A: shared, not private
                "warm": None if self._warm is None else self._warm.field()}  # E1WIRE2: None while warm is off

    def _present(self, entries, inputs=None):
        inputs = dict(self._inputs() if inputs is None else inputs)
        self._warm_shown = inputs["warm"]
        return present(entries, inputs.pop("state"), None, inputs.pop("mode"), inputs.pop("window"), **inputs)

    def _page(self, command, device):
        """FACECILA4C: move this device's window one step older or back to the newest; never another device's.

        The held value is the id of the last shown entry (F5), so a new answer or a row inserted before it
        never moves a paged window. At the record start show_older changes nothing and is still accepted.
        """
        device = LOCAL_DEVICE if device in ("", None) else device
        if not is_device(device):
            return self._refuse(Refusal("bad_device"))
        with self._vlock:
            if command.name == "show_newest":
                self._ends.pop(device, None)
                return command
            entries = self._all_entries()
            n = len(entries)
            held = self._ends.get(device)
            cur = _anchor_end(held, entries) if held is not None else None
            cur = n if cur is None else cur
            rows = WINDOW_ROWS[self._window]
            step = max(1, min(PAGE_ROWS, rows))  # LONGFAST1: no row between two pages
            end = min(cur, max(min(n, rows), cur - step))  # F4: never toward newer rows
            if 1 <= end < n:  # FACECILA4D F4: end 0 has no last shown entry (entries[-1] would be the newest)
                # never held on a voice row: only the last _VOICE_ROWS exist, a lost anchor jumps
                loose = [e["id"].startswith(("voice:", "card:")) for e in entries[:cur]]
                if step == rows and False in loose[end - 1:cur - 1]:  # LONGFAST1: pages do not overlap, so stop short
                    end += loose[end - 1:].index(False)
                while end > 1 and loose[end - 1]:
                    end -= 1
                self._ends[device] = entries[end - 1]["id"]
        return command

    def _paged(self, device):
        """FACECILA4C: (view, folded, newer) for a paged device, or (self._view, 0, 0) at the newest.

        FACECILA4D K72: newer counts the rows below the window; newer == 0 means not paged, so an anchor
        that reaches the newest entry is dropped here. Caller holds _vlock.
        """
        held = self._ends.get(device)  # F3: read once
        if held is None:
            return self._view, 0, 0
        entries = self._all_entries()
        end = _anchor_end(held, entries)
        if end is None:
            return self._view, 0, 0
        if end >= len(entries):
            self._ends.pop(device, None)
            return self._view, 0, 0
        vm = self._phone_view(self._present(entries[:end]))
        if type(vm) is not ViewModel:
            return self._view, 0, 0
        return vm, min(max(0, end - WINDOW_ROWS[vm.window]), MAX_SIZE), min(len(entries) - end, MAX_SIZE)

    def _poll_feed(self):
        """Worker only, never raises: at most every FEED_SECONDS, show a changed pane snapshot.

        A raising feed, a junk snapshot or values present() refuses keep the last good snapshot.
        An equal snapshot rebuilds nothing, so the view (and the server's version) stays put.
        """
        if self._feed is None:
            return
        try:
            now = self._feed_clock()
            # not >=: a NaN/inf clock keeps the gate closed instead of reading on every wake
            if self._fed_at is not _NEVER_FED and not (now - self._fed_at >= FEED_SECONDS):
                return
            self._fed_at = now
            self._feed_count("polls")
            snap = self._feed.snapshot()
            if type(snap) is not dict or set(snap) - {"proposals"} != PANE_KEYS:
                raise ValueError("pane snapshot")
            if snap == self._pane:
                return
            with self._vlock:
                last, self._pane = self._pane, snap
                vm = self._rebuild()
                if type(vm) is not ViewModel:
                    self._pane = last
                elif _current_topic(last) != _current_topic(snap):
                    self._ends.clear()  # F7: a topic change from the feed returns every device to the newest
            if type(vm) is not ViewModel:
                raise ValueError("pane values")
            self._feed_count("changes")
            self._draw(vm)
        except Exception:
            self._feed_count("failures")

    def _feed_count(self, name):
        with self._count_lock:
            self._feed_counts[name] += 1

    def _publish(self, model):
        with self._vlock:
            self._model = model
            if self._unread and self._writer.now:  # the first read log: rows said before it follow its old turns
                self._unread = False
                for row in (*self._voice_rows, *self._card_lines.values()):
                    if not row.get("loaded"):  # V2RESTARTKEEP1: a receipt of an earlier run has its place
                        row["after"] = self._newest()
            # LONGFAST1: nothing changed: the kept view is shown again (the host's phone loop wakes on it), none is built
            same = self._built == (*self._sources(), self._bound(self._view))
            vm = self._view if same else self._rebuild()
        self._draw(vm)

    def _draw(self, vm):
        if self._show is not None and type(vm) is ViewModel:
            try:
                self._show.show(vm)
            except Exception as exc:  # a window that cannot draw never fails a turn
                self._count("errors", exc)
                return False
        return True


# VOICECMD3: fixed reply lines; the confirm words; pane label -> registry state for voice_cmd
_VOICE_CONFIRMS = {"evet durdur": "cancel", "evet devam": "resume",
                   "evet yaz": "start", "evet düzelt": "fix", "evet duzelt": "fix"}  # VOICEWIRE1
_CONFIRM_SAY = {"cancel": "evet durdur", "resume": "evet devam", "start": "evet yaz", "fix": "evet düzelt"}
_AGAIN_HEAD = "Mesaj ben konuşurken geldi; sayılmadı, hiçbir şey yapılmadı."  # V2VOICECONFIRM1FIX: the one rule
_VOICE_AGAIN = _AGAIN_HEAD + " Soru hâlâ açık. Onay için bir kez daha: {}"  # V2VOICECONFIRM1 F2
_VOICE_AGAIN_ASK = _AGAIN_HEAD + " Soru hâlâ açık: {}"
_VOICE_AGAIN_DIALOG = "Kalanlar işinin sorusu hâlâ açık; yanıtını bir kez daha yaz."
_VOICE_BOTH = ("İki soru bekliyor: sesli komutun onayı ve Kalanlar işinin sorusu. \"evet\" tek başına hiçbirini "
               "yanıtlamadı. Sesli komut için: {}. İş sorusu ondan sonra \"evet\" ile yanıtlanır.")  # F1
_VOICE_BOTH_ASK = ("İki soru bekliyor: sesli komutun sorusu ve Kalanlar işinin sorusu. \"evet\" tek başına hiçbirini "
                   "yanıtlamadı. Önce sesli komutun sorusu: {} İş sorusu ondan sonra \"evet\" ile yanıtlanır.")  # FIX F6
_BARE_YES = ("evet", "tamam", "olur")  # FIX F5: a yes without the exact words
_VOICE_EXACT = "\"{}\" tek başına onay değil; hiçbir şey yapılmadı. Soru hâlâ açık. Onay için tam olarak: {}"
_VOICE_ASKS = {voice_cmd.ASK_TOPIC: ("topic",), voice_cmd.ASK_CHANGE: ("change",),  # question -> what its answer is
               voice_cmd.ASK_START: ("start_text",), voice_cmd.ASK_CORRECT: ("fix_text",)}
_ASK_TEXT = {kind[0]: ask.text for ask, kind in _VOICE_ASKS.items()}  # the question of a pending kind, to ask it again
_VOICE_STATE = {label: state for state, label in jobs_view._STATE_TEXT.items()}  # pane label -> registry state
_RUNNING_LABEL = voice_cmd._STATE_TEXT["running"]


def _without_cards(vm, cards):
    """AC7ACCEPT4: the same view without these cards: their rows, their lines and their open ids."""
    gone = cards | {f"card-line:{card}" for card in cards}
    rows = tuple(r for r in vm.rows if r.card_id not in cards and r.entry_id not in gone)
    if len(rows) == len(vm.rows) and not vm.open_cards & cards:
        return vm
    return ViewModel(**{**{s: getattr(vm, s) for s in ViewModel.__slots__}, "rows": rows,
                        "open_cards": vm.open_cards - cards})


def _without_go(vm):
    """VXMARK1: the same view without the question of a real run (`go` of a waiting job)."""
    queued = vm.jobs.get("queued") if type(vm.jobs) is dict else None
    if not queued or not any("go" in i for i in queued):
        return vm
    jobs = dict(vm.jobs, queued=[{k: v for k, v in i.items() if k != "go"} for i in queued])
    return ViewModel(**{**{s: getattr(vm, s) for s in ViewModel.__slots__}, "jobs": jobs})


_CARD_LINE = "Onayını bekleyen bir plan kartı var."  # fixed text: nothing of the job reaches the record
_CARD_ROWS = 20  # AC2WIRE1: plan cards kept on the screen; memory-only like the voice rows
_START_COMMANDS = ("remaining_start", "card_tap", "work_go")
_START_TEXTS = {"unknown_item": "Bu iş Kalanlar listesinde artık yok; başlatılmadı.",
                "not_available": "İş başlatma şu an kullanılamıyor.", "bad_item": "Bu satır başlatılabilir bir iş değil.",
                "no_brief": "Bu işin proje özeti yok; başlatılamadı.", "closed": "Servis kapanıyor; işlem yapılmadı.",
                "busy": "Bu iş için önceki istek sürüyor ya da kartı yanıt bekliyor.",
                "full": "Aynı anda en fazla üç iş hazırlanır; biri bitince yeniden dene.",
                "dialog": "Önce açık olan proje sorusunu yanıtla ya da “iptal” yaz.",
                "screened": "Bu satırın metni bir modele gönderilemez; iş başlatılmadı.",
                "bad_tap": "Kart yanıtı geçersiz; işlem yapılmadı.", "unknown card": "Bu kart artık açık değil; işlem yapılmadı.",
                # VXMARK1: the click on "Gerçekten çalıştır"
                "waiting": "Bu iş onaylandı; satırındaki “Gerçekten çalıştır” ile başlar.",
                "expired": "Bu işin onayının süresi doldu; işi Kalanlar'a başka sözlerle yeniden ekle.",
                "going": "Bu iş zaten başlatılıyor.",
                "running": "Bu iş zaten çalışıyor.",  # OWNWIN1: a second click while the first one's run is alive
                "not_offered": "Bu iş şu an gerçekten çalıştırılamaz; hiçbir şey başlatılmadı."}
_ANSWER_TAKEN = "Yanıtın alındı."
_ANSWER_WAIT = "Bir proje sorusu hazırlanıyor; mesajın alınmadı. Soru ekrana gelince yeniden yaz."
_VOICE_ROWS = 6  # questions and lines with his words: memory only, the last 6
_KEPT_ROWS = 50  # V2RESTARTKEEP1: the last receipts of _KEPT_LINES, which the record keeps over a restart
_PHONE_OFF_AGAIN = "Telefondan onay yeniden başlatmadan sonra yine kapalı; istersen yeniden aç."
_HELD_SENT = "Tamam, mesajını sohbete gönderdim; iş sorusu açık duruyor."
_HELD_NOT_SENT = "Beklettiğim mesajı sohbete gönderemedim; onu yeniden yaz. İş sorusu açık duruyor."
_HELD_WAITS = "Mesajın bekliyor: sohbet sırası dolu, yer açılınca gönderirim. İş sorusu açık duruyor."  # no result: not kept
_HELD_CLOSED = "Beklettiğim mesaj sohbete gitmedi, çünkü JARVIS kapandı. İstersen yeniden yaz."
_HELD_FILES_LOST = "Ona eklediğin dosya da gitmedi; onu yeniden ekle."  # V2RESTARTKEEP3FIX: after either line of a lost text
_TYPED_MAX = 16  # V2RESTARTKEEP3FIX: texts held by a question whose window and topic are remembered
_VOICE_ASK_STOP = "Çalışan işi durdurayım mı? Onay için: evet durdur"
_VOICE_ASK_RESUME = "Konveyöre devam edeyim mi? Onay için: evet devam"
_VOICE_NO_PENDING = "Bekleyen bir onay yok; hiçbir şey yapılmadı."
_VOICE_GONE = "O iş artık durdurulamaz; hiçbir şey durdurulmadı."
_VOICE_STOPPED = "Durdurma isteği gönderildi."
_VOICE_PAUSED = "Konveyöre duraklatma isteği gönderildi."
_VOICE_RESUMED = "Konveyöre devam isteği gönderildi."
# E1WIRE2: the warm mode's fixed words; the closing line is Salih's (20 Dec)
_WARM_CLOSED = "sıcak mod kapandı"
_WARM_OPEN = "Sıcak mod açık; yeni mesaj gelmezse {} dakika sonra kapanır."
_WARM_IS_OFF = "Sıcak mod zaten kapalı."
_WARM_NO_TOPIC = "Sıcak mod için önce bir konu aç."
_VOICE_TOPIC = "Konu açıldı."
_VOICE_FAILED = "Bu komutu şu an uygulayamadım."
_VOICE_NO_TOPIC = "Listede bu adla bir konu yok; konu değişmedi. Yeni bir konu için: yeni konu"  # VOICEWIRE1
_VOICE_NOT_OPENED = "Bu adla konu açılamadı; konu değişmedi."
_VOICE_BAD_TEXT = f"Metin boş, okunamıyor ya da {voice_job.MAX_TEXT} karakterlik satıra sığmıyor; hiçbir şey yapılmadı."
_START_ASK = "Yeni iş olarak anladığım: {}. Kalanlar'a yazayım mı? Onay için: evet yaz"
_START_ASK_GO = "Yeni iş olarak anladığım: {}. Kalanlar'a yazıp hazırlığını başlatayım mı? Onay için: evet yaz"
_START_LISTED = "Yeni iş Kalanlar'a yazıldı; başlatılmadı."
_START_BEGUN = "Yeni iş Kalanlar'a yazıldı, hazırlığı başladı; plan kartını onaylamadan çalışmaz."
_FIX_PREFIX = "düzelt: "  # correction_target's own opening: a spoken correction gets the typed rule and limit
_FIX_CONFIRM = "{} durdurulacak ve Kalanlar'a şu yazılacak: {}. Onay için: evet düzelt"
_FIX_NO_JOB = "Düzeltilecek çalışan bir iş yok; hiçbir şey yapılmadı."
_FIX_LOST = "O iş artık durdurulamaz; hiçbir şey durdurulmadı ve yazılmadı."
_FIX_NOT_STOPPED = "İşin durduğu doğrulanamadı; düzeltme yazılmadı."
_FIX_LISTED = "Durdurma isteği gönderildi; düzeltme Kalanlar'a yazıldı."
_FIX_NOT_LISTED = "Durdurma isteği gönderildi ama düzeltme Kalanlar'a yazılamadı."
_FIX_SENDING = "Düzeltme çalışan işe iletiliyor."  # AC3WIRE1
_FIX_STORED = "Düzeltme işin kutusuna yazıldı; iş bir sonraki görevinde okur."
_FIX_GONE = "O iş artık düzeltme almıyor; düzeltme iletilmedi."
_FIX_FULL = "İşin düzeltme kutusu dolu; düzeltme iletilmedi."
_FIX_UNSURE = "Düzeltmenin işe ulaştığı doğrulanamadı."
_FIX_ASK = "Birden çok iş çalışıyor: {}. Düzeltme hangisi için? İşin adını yaz."
_FIX_NO_MATCH = "Düzeltmenin hangi iş için olduğu anlaşılmadı; hiçbir şey değiştirilmedi."  # VOICEUSE1
# V2RESTARTKEEP1: the only texts written to and read from the record as voice receipts. Every one is a fixed sentence without a
# name or his words; a question is never here, because after a restart nothing waits for its answer,
# and neither is _FIX_SENDING: it is no result, and after a restart nothing is being sent.
_KEPT_LINES = frozenset((
    _VOICE_NO_PENDING, _VOICE_GONE, _VOICE_STOPPED, _VOICE_PAUSED, _VOICE_RESUMED, _VOICE_TOPIC, _VOICE_FAILED,
    _VOICE_NO_TOPIC, _VOICE_NOT_OPENED, _VOICE_BAD_TEXT, _START_LISTED, _START_BEGUN, _FIX_NO_JOB, _FIX_LOST,
    _FIX_NOT_STOPPED, _FIX_LISTED, _FIX_NOT_LISTED, _FIX_STORED, _FIX_GONE, _FIX_FULL, _FIX_UNSURE, _FIX_NO_MATCH,
    _ANSWER_TAKEN, _ANSWER_WAIT,
    *_START_TEXTS.values(), _PHONE_OFF_AGAIN, _HELD_SENT, _HELD_NOT_SENT, _HELD_CLOSED,
    _HELD_FILES_LOST, DORA_NOTE))
_WHICH = ("fix_which", "correct")  # the pending kinds of _FIX_ASK
_WHICH_REPEATS = 2
_ORDER = ("ilki", "ikincisi")  # shortcut: two jobs of one name; a third one has no word and cannot be named
_STOPPABLE = ("sürüyor", "durdurulamadı")  # the JOBVIEW1 states that draw Durdur (FACEJOBS1)
_REASONS_CAP = 256


def _voice_key(device):
    """The one device key of a voice command: a falsy or non-text device is the local window."""
    return device if type(device) is str and device else LOCAL_DEVICE


def _voice_words(text):
    """What was said, in the one form every confirm is compared in (V2VOICECONFIRM1 F3/F8): Turkish capitals folded,
    comma, full stop and exclamation mark read as blanks, extra blanks gone. A question mark is never folded (FIX F7):
    "evet durdur?" asks, it confirms nothing."""
    folded = text.replace("İ", "i").replace("I", "ı").casefold()
    return " ".join("".join(" " if c in ",.!" else c for c in folded).split())


def _asked(pending):
    """The question of a pending kind outside _CONFIRM_SAY, as it was asked (the names of a _FIX_ASK as of now)."""
    if pending[0] in _WHICH:
        return _FIX_ASK.format(", ".join(f"{name} ({word})" if word else name for name, word, _job in _ordered(pending[2])))
    return _ASK_TEXT.get(pending[0], "")


def _again(pending, shown):
    """V2VOICECONFIRM1FIX: the one row that asks every open question again after a text during a reading."""
    if pending is None:
        return f"{_AGAIN_HEAD} {_VOICE_AGAIN_DIALOG}"
    if pending[0] in _CONFIRM_SAY:
        text = _VOICE_AGAIN.format(_CONFIRM_SAY[pending[0]])
    else:
        text = _VOICE_AGAIN_ASK.format(_asked(pending))
    return f"{text} {_VOICE_AGAIN_DIALOG}" if shown else text


def _both(pending):
    """F1 / FIX F6: a bare "evet" with a voice question of any kind and a shown dialog question: one row names both."""
    if pending[0] in _CONFIRM_SAY:
        return _VOICE_BOTH.format(_CONFIRM_SAY[pending[0]])
    return _VOICE_BOTH_ASK.format(_asked(pending))


def _ordered(asked):
    """(name, order word or "", job) of each asked (name, job): only jobs that share a name have a word."""
    keys = [talk_topics_src.said_key(name) for name, _job in asked]
    return [(name, "".join(_ORDER[keys[:n].count(key):][:1]) if keys.count(key) > 1 else "", job)
            for n, (key, (name, job)) in enumerate(zip(keys, asked))]


def _jobs_said(text, asked):
    """The asked (name, job) pairs an answer names: by the name, else by the order word, alone or after the name."""
    said, form = talk_topics_src.said_key(text), talk_topics_src.said_key
    return (tuple((name, job) for name, job in asked if said and form(name) == said)
            or tuple((name, job) for name, word, job in _ordered(asked)
                     if word and said in (word, form(f"{name} {word}"), form(f"{name} ({word})"))))


def _titled_topic(text):
    """VOICEUSE1: the title in "Yeni konu, tatil planı." without its full stop; None when the text does not begin
    with that command and a comma or a colon, or is the command alone."""
    head = text.replace(":", ",").partition(",")[0]
    try:
        if voice_cmd.decide(router_tr.route(head), {}) != voice_cmd.ASK_TOPIC:
            return None
        if voice_cmd.decide(router_tr.route(text), {}) == voice_cmd.ASK_TOPIC:  # "Yeni konu, lütfen."
            return None
    except Exception:  # noqa: BLE001 - as in _is_command: what cannot be judged opens nothing
        return None
    return text[len(head) + 1:].strip().rstrip(" .")


def _is_command(text):
    """Whether these words are a voice command by themselves; what cannot be judged counts as one."""
    try:
        return voice_cmd.decide(router_tr.route(text), {}) is not None
    except Exception:  # noqa: BLE001
        return True


def _voice_row(item):
    """One pane row for voice_cmd, or None for a malformed one (status then says "en az", cancel asks)."""
    try:
        return item["id"], item["title"] or "", _VOICE_STATE.get(item["state"], "unknown"), item["stoppable"]
    except (KeyError, TypeError):
        return None


def _job_source(jobs):
    """FACEJOBS1: the one job Sources (jobs() and stop()), else None; a hostile object never raises here."""
    try:
        return jobs if callable(getattr(jobs, "jobs", None)) and callable(getattr(jobs, "stop", None)) else None
    except Exception:
        return None


def start_owned(argv):
    """AC2WIRE1: argv as a child that the OS ends with this process, or None when it cannot be owned or started."""
    try:
        return owned_process.launch_owned(argv) if owned_process.ownership_is_available() is True else None
    except Exception:  # noqa: BLE001 - the caller says "could not be started"
        return None


def _start_source(starts):
    """The start object when it can start work, else None."""
    try:
        calls = (starts.bind, starts.start, starts.tap, starts.waiting)
        return starts if starts.can_start is True and all(callable(c) for c in calls) else None
    except Exception:  # noqa: BLE001
        return None


def _run_source(runs):
    """AC3WIRE1: the host's work-run source (detail() and correct()), else None; a hostile object never raises here."""
    try:
        return runs if callable(getattr(runs, "detail", None)) and callable(getattr(runs, "correct", None)) else None
    except Exception:
        return None


class _Taking:
    """Raw inbox for the boundary."""

    def __init__(self, service):
        self._s = service
        self._phone = {}  # TTSBARGE1: phone ids that already stopped reading aloud (an unacked item comes back)

    def take(self, limit):
        got = self._s._inbox.take(limit)
        self._s._took = len(got) if type(got) is list else 0
        if type(got) is list and self._new_phone(got):
            self._s._barge()  # a phone turn taken: before the core queues it
        first = got[0] if type(got) is list and got and type(got[0]) is dict else {}
        self._s._head = first.get("id")  # POLISHB-TURNLANE1RB2 F1: read by _waiting before it is handed
        return [self._gate(item) for item in got] if type(got) is list else got

    def _new_phone(self, items):
        """True when a phone text item ("tg.<digits>"; PC ids are escaped by the merged inbox) is seen first.
        TTSBARGE1FIX2 F3: only a non-empty text turn counts here, not the upstream builder's promise."""
        new = False
        for item in items:
            if type(item) is not dict or item.get("kind") != "text" or type(item.get("text")) is not str \
                    or not item["text"].strip():
                continue
            ident = item.get("id")
            if type(ident) is str and ident[:3] == "tg." and ident[3:].isascii() and ident[3:].isdigit() \
                    and ident not in self._phone:
                if len(self._phone) >= 256:  # F4: forget the oldest id only (insertion order), never the recent ones
                    del self._phone[next(iter(self._phone))]
                self._phone[ident] = None
                self._s._bind_topic("in:pc:" + ident)  # TOPICWIRE1: one that comes back keeps its first topic
                new = True
        return new

    def _gate(self, item):
        """N5DORAGATE1FIX: a text the Dora screen refuses becomes the note under the same id, before the
        core writes its log line, so the refused text reaches no log, file, phone or brain."""
        if type(item) is not dict or item.get("kind") != "text" or type(item.get("text")) is not str:
            return item  # a retry's text is a turn id (its target was gated when taken); a bad shape is the boundary's
        screen = getattr(self._s._brain, "screen", None)
        try:
            ok = screen is None or screen(item.get("text")) is True
        except Exception:  # noqa: BLE001 - fail closed
            ok = False
        return item if ok else {**item, "text": DORA_NOTE}

    def ack(self, item_id):
        try:
            self._s._queued.discard(item_id)  # TURNQUEUE1R: an answered turn frees its queue place
            self._s._no_local.discard(item_id)
        except TypeError:  # an unhashable id from a hostile source
            pass
        if item_id == self._s._head:  # POLISHB-TURNLANE1RB2 F1: the next take names the new head
            self._s._head = None
        return self._s._inbox.ack(item_id)


class _Thinking:
    """Raw brain for the boundary: the ring shows "thinking" while the brain is asked."""

    def __init__(self, service):
        self._s = service
        self._topic = None  # TOPICWIRE1: the topic of the last turn asked

    def _same_topic(self, entry, stored):
        """TOPICWIRE1: the test _refeed keeps turns with; None when the store keeps no turns.

        A turn of another topic than the last one, or of an unknown one, starts a fresh session: a turn that waited
        behind a switch stored its session after the drop. A retry belongs to its target's topic."""
        s, topic_of = self._s, self._s._turn_topics()
        if topic_of is None:
            return None
        topic = topic_of("in:pc:" + stored.text if stored is not None and stored.kind == "retry" else entry)
        if topic is None or topic != self._topic:
            s._brain.drop_session()
        self._topic = topic
        return lambda key: topic is not None and topic_of(key) == topic

    def _local(self, text, entry, stored, lines, turn, before):
        """E1LOCALWIRE1: the fixed time or date answer of this turn, or None: the brain is asked as before.

        lines is None for a brain that takes no earlier turns: it would never see this pair, so it is asked.
        turn is (key, source) of this turn, before the turn that was still running when it began.
        """
        s = self._s
        try:
            if lines is None:
                return None
            if getattr(stored, "kind", None) != "text" or turn[1] == "recovered" or before is not None:
                return None  # a retry, a turn of an earlier run, or a second turn at once
            if entry[6:] in s._no_local or s._voice_pending or s._view.open_cards:
                return None  # a question or a card is or was open, or the attachments could not be bound
            if _waits(lines, entry, s._turn_topics()):
                return None
            files = () if s._attach is None else s._attach.for_entry(entry)
            now = s._wall()
            return brain_local.answer(text, files, now, s._tz(now))
        except Exception:  # noqa: BLE001 - fail closed: also no clock, no offset, unreadable attachments
            return None

    def _warm_packet(self, lines, entry, text, ids, same, stored, warm):
        """E1WIRE2: the packet of a turn while warm may be on: whole, plus the new text alone for a held session.

        New text means every earlier turn the held session was not sent (one answered outside it goes along here).
        The port sends that half only when it really resumes the session, else the whole one."""
        s = self._s
        chat = _ONE_CHAT if s._turn_topics() is None else _chat_id(self._topic)
        number, held, closed = s._warm.begin(chat)
        fed, fresh = set(), set()  # E1WIRE2RLFIX: the turns the whole packet holds, and those the short one holds
        if number:
            warm.append((chat, number, held, fed, fresh))  # first: whatever fails below, this turn is finished
            if held and held != s._brain.session():
                held = ""  # the port lost it: a fresh session, so every past turn goes along
            if not held:
                s._brain.drop_session()
        if closed:
            s._warm_closed()

        def every(key):
            return same is None or same(key) is True
        packet = _refeed(lines, entry, text, s._brain.screen, ids, every, fed)
        if not held or packet == text:
            return packet
        seen = s._warm.seen(held)
        new = _refeed(lines, entry, text, s._brain.screen, ids, lambda key: key not in seen and every(key), fresh)
        return Packets(packet, new, held)

    def _warm_local(self, entry):
        """E1WIRE2RL: a local answer was given in the topic of entry. Never raises."""
        s = self._s
        try:
            if s._warm is not None:
                topic_of = s._turn_topics()
                if s._warm.local(_ONE_CHAT if topic_of is None else _chat_id(topic_of(entry))):
                    s._warm_closed()  # E1WIRE2RLFIX: the answer was in another topic, so the open session ends
        except Exception as exc:  # noqa: BLE001 - the answer stands
            s._count("errors", exc)

    def _warm_done(self, warm, got, entry, stored):
        """The turn _warm_packet began has ended: note its session and what that session now holds. Never raises."""
        s = self._s
        try:
            chat, number, held, fed, fresh = warm[0]
            session = s._brain.session()
            ok = _sound(got) and got not in (DORA_NOTE, STOP_WORD) and session != ""
            own = "in:pc:" + stored.text if stored is not None and stored.kind == "retry" else entry
            keys = {own} | (fresh | s._warm.seen(held) if session == held else fed)  # only what was really sent
            if s._warm.finish(chat, number, ok, session if ok else "", keys):
                s._warm_closed()
        except Exception as exc:  # noqa: BLE001 - the answer is worth more than the session
            s._count("errors", exc)

    def ask(self, text, entry=""):
        s = self._s
        ident = entry[6:] if type(entry) is str and entry.startswith("in:pc:") else None
        source = "typed" if ident in s._queued else "phone" if ident is not None and ident.startswith("tg.") \
            else "recovered"
        before = s._running
        s._running, s._busy = (entry, source), True  # TURNLANE1 F1: key and source of the turn in ask
        got, warm = None, []
        try:
            ported = bool(entry) and type(s._brain) is _PortBrain
            # ATTBRAIN1: images bound to this turn; ATTBRAIN1FIX F2: screened before wants is decided
            ids = _attach_ids(s._attach, entry, s._brain.screen) if ported else ()
            wants = ported and (bool(ids) or s._brain.refeeds())  # N5REFEED1: past turns ride along
            with s._writer.lock:  # the lane asks with the lock released: snapshot the model and the log under it
                model = s._core.model()
                lines = dict(s._core.lines) if wants else None
                stored = s._core.lines.get(entry) if ported else None
                s._publish(model)  # POLISHB-TURNLANE1RB2 F4: under the lock, so no newer view is replaced
            got = self._local(text, entry, stored, lines, s._running, before)
            if got is not None:  # E1LOCALWIRE1: no brain call, so the session and its topic stay as they are
                self._warm_local(entry)
                return got
            same = self._same_topic(entry, stored) if ported else None
            if wants and s._warm is not None:
                packet = self._warm_packet(lines, entry, text, ids, same, stored, warm)
            else:
                packet = _refeed(lines, entry, text, s._brain.screen, ids, same) if wants else None
            if packet is not None and packet != text and ids:
                got = s._brain.ask(text, entry=entry, packet=packet, ids=ids)
            elif packet is not None and packet != text:  # N5REFEED1FIX2: the job above the port keeps text
                got = s._brain.ask(text, entry=entry, packet=packet)
            else:
                got = s._brain.ask(text, entry=entry) if entry else s._brain.ask(text)
        except BaseException as exc:  # TURNQUEUE2: a crash that is no Exception must not strand the turn
            s._count("brain_failures", exc)
            if entry:  # FAILCODE1: kept service-side only; any other exception is "internal"
                s._fail_codes[entry] = exc.code if type(exc) is _BrainFailed else "internal"
            if not isinstance(exc, Exception):
                # the boundary catches Exception only: unconverted, this would end the lane thread with the turn
                # unacked and its queue place held; as a failed turn the core writes the reply and acks it once
                raise _BrainFailed("internal") from exc
            raise
        finally:
            if warm:
                self._warm_done(warm, got, entry, stored)
            s._warm_clear()  # every turn's end: also a failed one, and one that warm was turned on or off beside
            s._running, s._busy = None, False
        if not _sound(got):
            s._count("brain_failures")
        return got


def _sound(got):
    """False for the answers talk_boundary.Brain refuses: no text, too long, a NUL, blank."""
    return type(got) is str and len(got) <= REPLY_CAP and "\x00" not in got and got.strip() != ""


class _Sink:
    def __init__(self, service):
        self._s = service

    def show(self, model):
        self._s._publish(model)


# ATTINTAKE1R: attachment commands answered per device; index refusals become the port's fixed words
_ATTACH_COMMANDS = ("attach_blob", "detach", "attach_screenshot")
_ATTACH_REASONS = {"too_large": "too_big", "empty": "kind", "unsupported_extension": "kind",
                   "kind_mismatch": "kind", "invalid_content": "kind"}


def _chip(rec):
    """A view chip for one index record: never its stored path."""
    phone = rec.phone if rec.phone in PHONE_STATES else ""
    return Chip(name=rec.name, size=rec.bytes, kind=rec.kind if rec.kind in CHIP_KINDS else "txt",
                attachment_id=rec.attachment_id, origin="phone" if rec.origin == "telegram" else "pc", phone=phone)
