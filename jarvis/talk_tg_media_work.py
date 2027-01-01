"""TGMEDIAWORK1B: the phone media worker and the media source in the Telegram inbox slot.

Worker works the queued Telegram media (voice notes, photos, documents) of the ONE MediaQueue the wire
built and handed in (K33: this module never constructs a queue), on one thread, one download at a time,
started entries first, then the oldest queued. A voice note is downloaded to a temp file under
talk/state/tg_voice/, handed to the injected transcriber, and the audio is deleted after done or failed.
A photo or document is stored under a sanitized name in data/tg_media/ and is never run: its item is only
the label line plus the caption, and the stored path appears in no item, log or view. TGMEDIAINDEX1: a
stored photo whose bytes read_header calls an image (within PHOTO_MAX) is also added to the handed-in
attachment index (K33: never built here) as device "telegram" and bound at once to its own turn's log key
"in:pc:tg.<update_id>", so only that turn's brain manifest holds it. V2TGDOCIN1: a stored document whose
bytes fit the type its plan allowed (within INDEX_MAX) is added and bound the same way under the sender's
own file name, which is display only and never names the stored file; a type the plan does not accept
gets its own phone line (TYPE_LINE) and no turn. Every failure (over the K31 caps, a download error, no
engine, a timeout, an empty transcript) is one failure item plus one phone line through the injected
send. The line follows only a successful move to failed, which is terminal; the move and the stop check
share stop()'s lock, so no failed move starts once stop is set. An empty pending-notice mark
(talk/state/tg_media_notice/<update_id>) is written before the move and removed only after a sent line,
so a line a crash or a send error lost is sent once by the next start; an entry is tried once per
process, so nothing storms. MediaSource is a raw inbox port (take/ack) over the finished entries, paging
past acked ones; an ack is True only once the cursor holds it, so a restart offers nothing twice. talk_tg_wire's
Background puts the Telegram text inbox first and MediaSource second in the tg_inbox slot; shut stops
the worker before anything is closed. No public function raises.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from jarvis import image_header

TG_DEVICE = "telegram"  # the index origin and device of every phone photo
TG_ENTRY = "in:pc:tg.%d"  # talk_core's log key of the phone turn (K44): "in:pc:" + talk_tg_in's "tg.<update_id>"
VOICE_MAX = 20 * 1024 * 1024  # K31
VOICE_SECONDS = 30 * 60
WAIT_SECONDS = 30 * 60  # the longest a voice message waits for the engine to take it
PHOTO_MAX = 10 * 1024 * 1024
FILE_MAX = 20 * 1024 * 1024
INDEX_MAX = 20 * 1024 * 1024  # the cap of one attachment at the PC: a larger document is stored, not indexed
MAX_TEXT = 4000  # the queue's done-text cap
_CUT = " … [kesildi]"  # ends a text that did not fit: a cut one must not read as the whole
MEDIA_DIR = ("data", "tg_media")
VOICE_DIR = ("talk", "state", "tg_voice")
NOTICE_DIR = ("talk", "state", "tg_media_notice")  # one empty file per failed entry whose phone line is unsent
SIZE_LINE = "Çok büyük, PC'den ekle"
VOICE_LINE = "Sesli not şimdilik çevrilemiyor, yazıyla gönder"
FILE_LINE = "Dosya alınamadı, PC'den ekle"
TYPE_LINE = "Bu tür desteklenmiyor, PC'den ekle"
VOICE_FAIL = "[sesli not çevrilemedi]"
FILE_FAIL = "[dosya alınamadı]"
SIZE_REASONS = frozenset(("size_over_cap", "duration_over_cap", "too_large"))
TYPE_REASONS = frozenset(("mime_not_allowed", "mime_name_mismatch"))  # the plan's two type refusals
# the closed answer of Worker._index for one entry: a document that is not BOUND gets FILE_LINE, in _work only
BOUND, NOT_BOUND, NO_TURN_FILE = "bound", "not_bound", "no_turn_file"
_IMAGE = {"png": "png", "jpeg": "jpg", "webp": "webp"}  # read_header's kind -> the index's
COUNT_KEYS = ("done", "failed", "lines", "line_errors", "move_refused", "errors")
_REASON_RE = re.compile(r"[a-z0-9_]{1,40}")
_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}")
_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: a symlink or a junction
_UID_RE = re.compile(r"0|[1-9][0-9]{0,18}")  # a notice mark name: ASCII digits only, no sign or padding
_CURSOR_RE = re.compile(r"(-1|0|[1-9][0-9]{0,18})( (0|[1-9][0-9]{0,18})){0,31}")
_CURSOR_MAX = 64  # telegram_offset.MAX_STATE_CHARS: the longest cursor text the offset file keeps
_PAGES = 50  # finished() pages one take reads past acked entries
_NOTICES = 200  # marks one start reads
_NOTICE = threading.Lock()  # a pending line is sent and cleared under this, so two workers never both send it


def _is_plain(st):
    return stat.S_ISREG(st.st_mode) and not getattr(st, "st_file_attributes", 0) & _REPARSE


def _plain(path):
    """True when lstat of path shows a regular file, no link or reparse point."""
    try:
        return _is_plain(os.lstat(path))
    except OSError:
        return False


def _same(fd, path):
    """True when the open fd is the plain file now at path: nothing was opened through a link."""
    try:
        a, b = os.fstat(fd), os.lstat(path)
    except OSError:
        return False
    return _is_plain(b) and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


@dataclass(frozen=True)
class Refused:
    reason: str


def safe_name(hint, uid, ext):
    """<uid>_<stem><ext> from a hostile name hint: no path parts, no reserved name, no ':' or '~'.

    Only ASCII letters, digits, '_' and '-' of the NFKC basename survive (bidi, dots, colons, tildes
    and separators are dropped), cut to 64; the uid prefix keeps CON/NUL/LPT9 from ever standing alone.
    ext comes from the download plan's allowlist and is used only when it is a plain dot extension.
    """
    stem = ""
    if type(hint) is str:
        base = unicodedata.normalize("NFKC", hint).replace("\\", "/").rsplit("/", 1)[-1]
        base = base.rsplit(".", 1)[0] if "." in base else base
        stem = "".join(c for c in base if c in _SAFE)[:64]
    if type(ext) is str and ext and not ext.startswith("."):
        ext = "." + ext
    ext = ext if type(ext) is str and _EXT_RE.fullmatch(ext) else ""
    uid = uid if type(uid) is int and 0 <= uid < 2 ** 63 else 0  # a huge int would fail the %d below
    return "%d_%s%s" % (uid, stem, ext) if stem else "%d%s" % (uid, ext)


def _reason(value, fallback):
    """A queue-safe reason ([a-z0-9_]{1,40}) from a refusal or a failure, else fallback."""
    got = getattr(value, "reason", None) or getattr(value, "kind", None) or getattr(value, "value", None)
    if got == "too_large":
        return "size_over_cap"
    return got if type(got) is str and _REASON_RE.fullmatch(got) else fallback


def _size(n):
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024)
    return "%.1f MB" % (n / (1024 * 1024))


def _clip(text):
    text = text.replace("\x00", "")
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - len(_CUT)] + _CUT


def _with_caption(text, entry):
    """text, and under it what Salih wrote with the file."""
    caption = getattr(entry.descriptor, "caption", None)
    return _clip(text + ("\n" + caption if type(caption) is str and caption else ""))


GROUP_WAIT = 3  # seconds on the worker's clock with no further file: the album is complete
GROUP_CAP = 4  # files one turn takes (the attachment index's pending cap); the rest get CAP_LINE and no turn
GROUPS_MAX = 64  # albums remembered in memory; the oldest closed one goes first
CAP_LINE = "ilk %d dosyayı aldım" % GROUP_CAP
_RIDER_MARK = "+tg.%d\n"  # first line of a done rider's text: no other done text starts with "+"
_RIDER_TEXT = re.compile(r"\+tg\.(0|[1-9][0-9]{0,18})\n", re.ASCII)
_RIDER_FAIL = re.compile(r"g(0|[1-9][0-9]{0,18})_(size|type|file|cap|more)", re.ASCII)
_RIDER_LINES = {"size": SIZE_LINE, "type": TYPE_LINE, "file": FILE_LINE, "cap": CAP_LINE, "more": None}


def _group_of(entry):
    """(chat_id, album id) of a photo or document that came in an album, else None."""
    desc = getattr(entry, "descriptor", None)
    gid, chat = getattr(desc, "media_group_id", None), getattr(desc, "chat_id", None)
    if entry.kind == "voice" or type(gid) is not str or not gid or type(chat) is not int:
        return None
    return chat, gid


def _words(entry):
    """True when the file came with a caption the user wrote."""
    caption = getattr(getattr(entry, "descriptor", None), "caption", None)
    return type(caption) is str and bool(caption.strip())


def _rides(entry):
    """(leader uid, how) of a finished album file that rode on an earlier file's turn, else None. how is ""
    for a done one, else the failure class. Read from the queue's own text and reason, so it outlives a
    restart; a file with no album id is never a rider, whatever its text says."""
    if _group_of(entry) is None:
        return None
    if entry.state == "done":
        m = _RIDER_TEXT.match(entry.text) if type(entry.text) is str else None
        got = (int(m.group(1)), "") if m else None
    elif entry.state == "failed":
        m = _RIDER_FAIL.fullmatch(entry.reason) if type(entry.reason) is str else None
        got = (int(m.group(1)), m.group(2)) if m else None
    else:
        got = None
    return got if got is not None and got[0] < entry.update_id else None


def _rider_part(entry, how):
    """What a rider adds to its leader's turn text."""
    if how == "":
        return entry.text.split("\n", 1)[1]
    if how in ("cap", "more"):
        caption = getattr(entry.descriptor, "caption", None)
        return caption if type(caption) is str else ""
    return _with_caption(FILE_FAIL, entry)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass  # already gone, or held open elsewhere: left behind


def _line(kind, reason):
    """The one phone line of a failure; None for an over-the-cap album file after the first."""
    m = _RIDER_FAIL.fullmatch(reason) if type(reason) is str and kind != "voice" else None
    if m:
        return _RIDER_LINES[m.group(2)]
    if kind != "voice" and reason in ("cap", "more"):
        return _RIDER_LINES[reason]  # over the cap of an album whose turn went out before it
    if reason in SIZE_REASONS:
        return SIZE_LINE
    if kind == "voice":
        return VOICE_LINE
    return TYPE_LINE if reason in TYPE_REASONS else FILE_LINE


def _untyped(entry):
    """True for a failed photo or document whose type the plan refused: it gets TYPE_LINE and no turn."""
    return entry.state == "failed" and entry.kind != "voice" and entry.reason in TYPE_REASONS


def _fits(kind, data):
    """True when the bytes of a document are what its allowed kind says, so the index is asked only then."""
    if kind == "pdf":
        return data.startswith(b"%PDF-")
    if kind in ("xlsx", "docx", "pptx"):
        return data.startswith(b"PK\x03\x04")
    if kind in ("txt", "md", "csv", "json"):
        if b"\x00" in data:
            return False
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return False
        return True
    head = image_header.read_header(data)
    return type(head) is image_header.ImageHeader and _IMAGE.get(head.kind) == kind


def _own(hint, stored, ext):
    """The sender's own file name ending in the plan's extension, or the stored name when there is none."""
    if type(hint) is not str or not hint:
        return stored
    if ext == ".jpg" and hint[-5:].lower() == ".jpeg":
        return hint[:-5] + ext  # the attachment store knows a JPEG only as jpg
    return hint if hint.lower().endswith(ext) else hint + ext


def _plan(entry, plan_download):
    """The download plan for an entry under the K31 caps, or the refusal (with a snake .value)."""
    rec, kind = entry.descriptor, entry.kind
    size = getattr(rec, "file_size", None)
    desc = {"file_id": getattr(rec, "file_id", None)}
    if kind == "voice":
        desc["duration"] = getattr(rec, "duration", None)
        desc["file_size"] = VOICE_MAX  # the bound get_file holds the real size to
        mime = getattr(rec, "mime_type", None)
        if mime is not None:
            desc["mime_type"] = mime
        return plan_download(desc, voice=True, max_bytes=VOICE_MAX, max_voice_seconds=VOICE_SECONDS)
    cap = PHOTO_MAX if kind == "photo" else FILE_MAX
    desc["file_size"] = cap if size is None else size
    desc["mime_type"] = "image/jpeg" if kind == "photo" else getattr(rec, "mime_type", None)
    if kind == "document" and size is not None and not (type(size) is int and 1 <= size <= cap):
        # the type is looked at before the size, whatever size is stated: every size that can be refused as a
        # size (0, above the cap, no int) is asked with the cap first, so an unsupported type gets the type line
        probe = plan_download(dict(desc, file_size=cap), max_bytes=cap)
        if getattr(probe, "value", None) == "mime_not_allowed":
            return probe
    own = getattr(rec, "file_name", None)
    if kind == "document" and type(own) is str:
        # the plan checks the name against the type and keeps it as a display hint only
        got = plan_download(dict(desc, file_name=own), max_bytes=cap)
        if getattr(got, "value", None) != "mime_name_mismatch":
            return got  # a name that does not fit the type is dropped, not the document: the type decides
    return plan_download(desc, max_bytes=cap)


def _final(fd):
    """The final path of the open handle fd (every link and junction resolved), or None when it cannot be read."""
    try:
        if os.name == "nt":
            import ctypes
            import msvcrt
            buf = ctypes.create_unicode_buffer(32768)
            n = ctypes.windll.kernel32.GetFinalPathNameByHandleW(
                ctypes.c_void_p(msvcrt.get_osfhandle(fd)), buf, 32768, 0)
            if not 0 < n < 32768:
                return None
            name = buf.value
            if name.startswith("\\\\?\\UNC\\"):
                return "\\\\" + name[8:]
            return name[4:] if name.startswith("\\\\?\\") else name
        return os.readlink("/proc/self/fd/%d" % fd)
    except (OSError, ValueError, AttributeError):
        return None


class _Sink:
    """The download sink: writes to path, refuses past cap bytes or once stop is set; discard() removes the file."""

    def __init__(self, path, cap, stop=None, inside=None):
        self.path, self.cap, self.size, self.over, self.bad = path, cap, 0, False, False
        self._stop, self._fd, self._sha = stop, None, hashlib.sha256()
        try:
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                st = None
            if st is not None:
                if not _is_plain(st):
                    raise OSError("not a plain file")  # a link or junction is never opened
                os.remove(path)  # a stale .part (or a hard link) is unlinked, never written through
            self._fd = os.open(path, _FLAGS, 0o600)
            if not _same(self._fd, path):
                raise OSError("opened through a link")  # a link planted between the check and the open
            if inside is not None and not inside(self._fd, path):
                raise OSError("opened through a folder link")  # a folder swapped for a link after the check
        except OSError:
            self.close()
            self.bad = True

    def write(self, chunk):
        if self._fd is None or self.over:
            raise OSError("closed")
        if self._stop is not None and self._stop.is_set():
            raise OSError("stopped")  # shut closes the queue next: no download outlives the worker
        self.size += len(chunk)
        if self.size > self.cap:
            self.over = True
            raise OSError("over cap")
        self._sha.update(chunk)  # the digest of what was downloaded: _index binds these bytes and no others
        view = memoryview(chunk)
        while view:
            n = os.write(self._fd, view)
            if type(n) is not int or n <= 0:
                raise OSError("short write")
            view = view[n:]

    def digest(self):
        return self._sha.digest()  # of the bytes accepted so far

    def discard(self):
        self.close()
        _remove(self.path)

    def close(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


class _Either:
    """Set when the worker stops or this one item is stopped."""

    def __init__(self, *events):
        self._events = events

    def is_set(self):
        return any(e.is_set() for e in self._events)


class Worker:
    """One thread over the handed-in queue: one download at a time, started entries first, then the oldest."""

    def __init__(self, queue, client, root, send, transcriber=None, *, is_ok, plan, is_plan, clock=time.monotonic,
                 timeout=150.0, poll=0.5, attach=None, jobs=None):
        # is_ok(result), plan(desc, ...) and is_plan(p) come from the wire, the only module that may name the client
        self._q, self._client, self._send, self._stt, self._is_ok = queue, client, send, transcriber, is_ok
        self._attach = attach  # the one AttachIndex of the process (K33), or None: nothing is indexed
        self._sha = None  # the digest of the last whole download (the one worker thread only)
        self._plan_download, self._is_plan = plan, is_plan
        self._root = Path(root)
        self._rroot = os.path.realpath(self._root)
        self._media, self._voice = self._root.joinpath(*MEDIA_DIR), self._root.joinpath(*VOICE_DIR)
        self._clock, self._timeout, self._poll = clock, timeout, poll
        self._stop, self._gate, self._one = threading.Event(), threading.Lock(), threading.Lock()
        self._tried, self._thread, self._replayed = set(), None, False
        self.counts = dict.fromkeys(COUNT_KEYS, 0)
        self._jobs = jobs  # end(uid, ok) of the phone_media job records, or None
        self._cl, self._cancels, self._ends = threading.Lock(), {}, []  # per-item stops; never under _one
        # uids a stop moved to failed: the inbox skips by this, never by the reason text; _gl -> queue only
        # shortcut: in memory, one uid per stop; a restart before the skip shows a stopped item as a failure line
        self._gl, self._gone = threading.Lock(), set()
        # albums: {(chat, album id): group} and {leader uid: group}; in memory only, so after a restart a late
        # file is its own turn. _grl is a leaf lock: nothing is called under it but the clock.
        self._grl, self._groups, self._leads = threading.Lock(), {}, {}
        self._lead, self._grp = None, None  # the leader uid and group of the entry in work (worker thread only)

    def cancel(self, uid):
        """Stop one item: True, else a reason ("bad_id", "finished"). A queued item moves to failed "stopped"
        here, one being worked at its next check (the download sink, the decoder, the poll); either way through
        queue.move only, with no phone line. A finished item is left as it is. Never raises."""
        if type(uid) is not int or not 0 <= uid < 2**63:
            return "bad_id"
        try:
            state = getattr(self._q.get(uid), "state", None)
            if state not in ("queued", "fetching", "transcribing"):
                return "finished"
            self._event(uid).set()
            if state == "queued":
                with self._gl:  # marked before the move, so a take during the move already skips it
                    had = uid in self._gone
                    self._gone.add(uid)
                    moved = getattr(self._q.move(uid, "failed", reason="stopped"), "state", None) == "failed"
                    if not moved and not had:
                        self._gone.discard(uid)  # the worker took it first; its own stop check marks it
                if moved:
                    with self._cl:
                        self._ends.append(uid)  # told by the worker thread, not from inside the stopper
            return True
        except Exception:  # noqa: BLE001
            return "error"

    def _event(self, uid):
        with self._cl:
            return self._cancels.setdefault(uid, threading.Event())

    def _end(self, uid, ok):
        with self._cl:
            self._cancels.pop(uid, None)
        if self._jobs is not None:
            try:
                self._jobs.end(uid, ok)
            except Exception:  # noqa: BLE001
                pass

    def _stopped(self, entry, path=None):
        """True when a stop reached entry: it ends failed "stopped" with no file left and no phone line."""
        with self._cl:
            ev = self._cancels.get(entry.update_id)
        if ev is None or not ev.is_set():
            return False
        if path is not None:
            _remove(path)
        uid, moved = entry.update_id, False
        with self._gl:
            had = uid in self._gone
            self._gone.add(uid)
            try:
                moved = (getattr(self._q.move(uid, "failed", reason="stopped"), "state", None) == "failed"
                         or getattr(self._q.get(uid), "state", None) in ("done", "failed"))  # cancel() moved it
            finally:
                if not moved and not had:
                    self._gone.discard(uid)  # a refused move is not a stop: the entry stays open for a retry
        if moved:
            self._end(uid, False)
        return True  # either way no done move and no phone line for an item the user stopped

    def stopped(self, uid):
        """True when a stop (not a failure) ended uid; the inbox says nothing for it. Never raises."""
        if type(uid) is not int:
            return False
        with self._gl:
            return uid in self._gone

    def start(self):
        """Start the one worker thread (once; never after stop). Never raises."""
        try:
            with self._gate:
                if self._thread is None and not self._stop.is_set():
                    thread = threading.Thread(target=self._run, name="tg-media", daemon=True)
                    thread.start()
                    self._thread = thread  # kept only once started: a failed start is retried by the next call
        except Exception:  # noqa: BLE001
            self.counts["errors"] += 1

    def stop(self, wait=5.0):
        with self._gate:  # _fail checks the flag and moves under this lock: a started failed move ends first
            self._stop.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            ok = type(wait) in (int, float) and 0 <= wait < 3600  # NaN, inf or a non-number: the default
            thread.join(wait if ok else 5.0)

    def _run(self):
        while not self._stop.is_set():
            if not self.step():
                self._stop.wait(self._poll)

    def step(self):
        """Work one entry (each at most once per process, so nothing storms); True when one was worked."""
        with self._cl:
            ends, self._ends = self._ends, []
        for uid in ends:
            self._end(uid, False)
        with self._one:
            if not self._replayed and not self._stop.is_set():
                self._replayed = True
                try:
                    self._replay()
                except Exception:  # noqa: BLE001 - a broken mark folder never stops the queue
                    self.counts["errors"] += 1
            try:
                entry = self._next()
            except Exception:  # noqa: BLE001
                entry = None
            if entry is None or self._stop.is_set():
                return False
            self._tried.add(entry.update_id)
            try:
                over = self._join(entry)
                if over is not None:
                    self._fail(entry, over)  # over the cap: never fetched, no turn of its own
                else:
                    self._work(entry)
            except Exception:  # noqa: BLE001 - one failure item, the worker goes on
                self.counts["errors"] += 1
                self._fail(entry, "error")
            finally:
                self._settle()  # whatever happened to the file, its album stops waiting for it
            return True

    def _join(self, entry):
        """Put the entry into its album and set who leads it: the first file leads, later ones ride on its
        turn until the album is closed. Returns "cap" or "more" for a file over the cap, else None."""
        self._lead = self._grp = None
        key = _group_of(entry)
        if key is None:
            return None
        with self._grl:
            g = self._groups.get(key)
            if g is None or (g["closed"] and g["n"] < GROUP_CAP):  # a late file: its own turn, as today
                g = {"leader": entry.update_id, "n": 1, "over": 0, "busy": True, "closed": False, "last": 0}
                old = self._groups.pop(key, None)
                if old is not None:
                    self._leads.pop(old["leader"], None)
                self._groups[key], self._leads[entry.update_id] = g, g
                for k in list(self._groups)[:max(0, len(self._groups) - GROUPS_MAX)]:
                    if self._groups[k]["closed"]:
                        self._leads.pop(self._groups.pop(k)["leader"], None)
                self._grp = g
                return None
            self._lead, self._grp = g["leader"], g
            if g["n"] >= GROUP_CAP:
                g["over"] += 1
                if not g["closed"]:
                    g["busy"] = True  # the leader's turn waits for this file's words
                elif _words(entry):
                    self._lead = None  # that turn went out: the words get a turn of their own
                return "cap" if g["over"] == 1 else "more"
            g["n"] += 1
            g["busy"] = True
            return None

    def _settle(self):
        g, self._lead, self._grp = self._grp, None, None
        if g is None:
            return
        try:
            now = self._clock()
        except Exception:  # noqa: BLE001 - a broken clock closes the album at the next ask
            now = None
        with self._grl:
            g["busy"], g["last"] = False, now

    def held(self, uid):
        """True while uid leads an album that may still get a file: one is in work, or the cap is not reached
        and the last one ended under GROUP_WAIT ago. The first False closes the album for good (a later file
        is its own turn), so the turn is offered once and no file is bound to a turn already offered. A stop
        does not close it: the next start has no album and offers the turn with the files that finished.
        False for anything else and on a broken clock; never raises and never waits."""
        try:
            now = self._clock()
        except Exception:  # noqa: BLE001 - a broken clock closes the album: no turn waits on it
            now = None
        try:
            with self._grl:
                g = self._leads.get(uid) if type(uid) is int else None
                if g is None or g["closed"]:
                    return False
                if g["busy"]:
                    return True
                gone = now - g["last"] if type(now) in (int, float) and type(g["last"]) in (int, float) else -1
                if g["n"] < GROUP_CAP and 0 <= gone < GROUP_WAIT:
                    return True
                g["closed"] = True
                return False
        except Exception:  # noqa: BLE001 - an unsure album never holds a turn back
            return False

    def blocked(self):
        """True when the queue is full (200, the queue's MAX_OPEN) and this process already tried every open entry:
        nothing frees a slot until a restart, so a queue_full is final. Never raises."""
        if not self._one.acquire(blocking=False):  # a step is running: it may free a slot
            return False
        try:
            got = (self._q.unfinished(200), self._q.pending(200))
            if not all(type(g) is list for g in got):
                return False
            uids = [e.update_id for g in got for e in g]
            return len(uids) >= 200 and all(u in self._tried for u in uids)
        except Exception:  # noqa: BLE001
            return False
        finally:
            self._one.release()

    def _next(self):
        for got in (self._q.unfinished(200), self._q.pending(200)):
            for entry in got if isinstance(got, list) else ():
                if entry.update_id not in self._tried:
                    return entry
        return None

    def _work(self, entry):
        plan = _plan(entry, self._plan_download)
        if not self._checked(self._is_plan, plan):
            return self._fail(entry, _reason(plan, "refused"))
        if entry.kind == "voice" and self._stt is None:
            path = self._voice / safe_name(None, entry.update_id, plan.extension)
            return self._fail(entry, "no_engine", path if self._real(path) else None)  # a resumed note's audio goes too
        uid, state = entry.update_id, entry.state
        stop = _Either(self._stop, self._event(uid))
        if state == "queued":
            if getattr(self._q.move(uid, "fetching"), "state", None) != "fetching":
                self.counts["move_refused"] += 1
                return None
            state = "fetching"
        if entry.kind == "voice":
            path = self._voice / safe_name(None, uid, plan.extension)
            if state == "transcribing":
                ok = self._real(path) and _plain(path)  # never read through a link
                return self._transcribe(entry, path) if ok else self._fail(entry, "lost")
            reason = self._fetch(plan, path, stop)
            if reason:
                return self._fail(entry, reason)
            if getattr(self._q.move(uid, "transcribing"), "state", None) != "transcribing":
                self.counts["move_refused"] += 1
                return _remove(path)
            return self._transcribe(entry, path)
        # the start, before anything is asked or called: a document is not bound until its bytes are (no index,
        # no store folder and every other path end in the one line by themselves); a photo needs no line
        result = NO_TURN_FILE if entry.kind == "photo" else NOT_BOUND
        name = safe_name(plan.name_hint, uid, plan.extension)
        final, part = self._media / name, self._media / (name + ".part")
        reason = self._fetch(plan, part, stop)
        if reason:
            return self._fail(entry, reason)
        try:
            size = os.path.getsize(part)
            os.replace(part, final)
        except OSError:
            _remove(part)  # the queue never names the .part
            return self._fail(entry, "store")
        own = name if entry.kind == "photo" else _own(plan.name_hint, name, plan.extension)
        doc = None if entry.kind == "photo" else (own, plan.kind)
        if self._attach is not None and self._index(
                final, name, uid, doc, sha=None if doc is None else self._sha, entry=entry) == BOUND:
            result = BOUND  # the one place that has bound the bytes
        label = "[%s: %s, %s]" % ("fotoğraf" if entry.kind == "photo" else "dosya", name, _size(size))  # the line names the stored file
        # the one place of the one line: a document that is anything but BOUND; a photo never starts at NOT_BOUND
        return self._done(entry, _with_caption(label, entry), note=FILE_LINE if result == NOT_BOUND else None)

    def _index(self, path, name, uid, doc=None, sha=None, entry=None):
        """Add the stored photo to the index and bind it to "in:pc:tg.<uid>"; the index counts its own refusals.
        doc is None for a photo, else (own name, allowed kind) of a document; sha is the digest taken at
        download (None: none was taken). Never raises: on any refusal the item still goes out, unindexed.
        A document the index refuses under its own name is added once more under the stored one.
        The answer is closed: BOUND (the turn has its file), else NOT_BOUND for a document and NO_TURN_FILE
        for a photo, on every return and on every error."""
        miss = NO_TURN_FILE if doc is None else NOT_BOUND
        try:
            if not _plain(path):
                return miss
            cap = PHOTO_MAX if doc is None else INDEX_MAX
            with open(path, "rb") as f:
                if not (_same(f.fileno(), path) and self._inside(f.fileno(), path)):
                    return miss  # a .part swapped for a link before the rename is never read
                data = f.read(cap + 1)
            if len(data) > cap:
                return miss
            if doc is None:
                head = image_header.read_header(data)
                if type(head) is not image_header.ImageHeader:
                    return miss
                shown = name.rsplit(".", 1)[0] + "." + _IMAGE[head.kind]  # the index matches name to bytes
            else:
                shown, kind = doc
                if not _fits(kind, data):
                    return miss
                if sha is not None and hashlib.sha256(data).digest() != sha:
                    return miss  # the stored file was swapped after the download: its bytes are never bound
            ix = self._attach
            for stale in ix.pending(TG_DEVICE):  # a crash between add and bind must not ride into this turn
                if hasattr(ix.remove(TG_DEVICE, stale.attachment_id), "reason"):
                    return miss  # refused, so still pending: bind would give it to this turn too
            lead = self._lead  # an album rider: its file goes to the leader's turn, which already has files
            key = uid if lead is None else lead
            turn, bound = TG_ENTRY % key, getattr(ix, "for_entry", None)
            if lead is None and bound is not None and bound(turn):
                return BOUND  # a crash between bind and the done move: this turn already has its file
            if lead is None and bound is not None and self._has_file(bound, entry, data, (shown, name)):
                return BOUND  # the same crash of an album rider: the turn it rode on has the file
            rec = ix.add(data, shown, TG_DEVICE, TG_DEVICE)
            if doc is not None and shown != name and type(getattr(rec, "attachment_id", None)) is not str:
                rec = ix.add(data, name, TG_DEVICE, TG_DEVICE)  # the stored name is the plan's safe one
            if type(getattr(rec, "attachment_id", None)) is not str:
                return miss
            if type(ix.bind(TG_DEVICE, turn)) is not tuple:
                ix.remove(TG_DEVICE, rec.attachment_id)
                return miss
            return BOUND
        except Exception:  # noqa: BLE001
            return miss

    def _has_file(self, bound, entry, data, names):
        """True when a turn of the same album already holds this resumed file: the restart forgot the album."""
        key = None if entry is None or entry.state != "fetching" else _group_of(entry)
        if key is None:
            return False
        sha = hashlib.sha256(data).hexdigest()
        # shortcut: looks 200 update_ids back; an album's files arrive next to each other
        got = self._q.finished(max(-1, entry.update_id - 200), 200)
        return any(rec.sha256 == sha and rec.name in names
                   for e in (got if isinstance(got, list) else ()) if _group_of(e) == key
                   for rec in bound(TG_ENTRY % e.update_id))

    def _ok(self, result):
        return self._checked(self._is_ok, result)

    @staticmethod
    def _checked(check, value):
        try:
            return check(value) is True
        except Exception:  # noqa: BLE001 - a broken check refuses, never raises
            return False

    def _real(self, path, make=False):
        """True when every folder below root down to path's own folder is a real folder, no link or junction.
        With make, a missing folder is created only after its parent passed the check."""
        try:
            cur = self._root
            for part in path.parent.relative_to(self._root).parts:
                cur = cur / part
                if make:
                    try:
                        os.mkdir(cur)
                    except FileExistsError:
                        pass
                st = os.lstat(cur)
                if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
                    return False
            return True
        except (OSError, ValueError):
            return False

    def _inside(self, fd, path):
        """True when the open handle fd sits in path's own folder under the real root (no folder link followed)."""
        try:
            want = os.path.join(self._rroot, *path.parent.relative_to(self._root).parts)
        except ValueError:
            return False
        final = _final(fd)
        return final is not None and os.path.normcase(os.path.dirname(final)) == os.path.normcase(want)

    def _fetch(self, plan, path, stop=None):
        """None when path holds the whole file (1..plan.size bytes); else the reason, with no file left."""
        get, down = getattr(self._client, "get_file", None), getattr(self._client, "download", None)
        self._sha = None  # the digest of this download, for _index; set only when the whole file is at path
        if not callable(get) or not callable(down):
            return "no_client"
        stop = stop or self._stop
        got = get(plan)
        if not self._ok(got):
            return _reason(got, "download")
        if stop.is_set():
            return "stopped"  # a stop during get_file: no sink is opened
        if not self._real(path, make=True):
            return "store"  # a linked media or voice folder is never written into, nor made at its target
        sink = _Sink(path, plan.size, stop, self._inside)
        if sink.bad:
            return "store"
        try:
            done = down(got.value, sink)
        except Exception:  # noqa: BLE001
            done = None
        sink.close()
        reason = "size_over_cap" if sink.over else None
        if reason is None and not self._ok(done):
            reason = _reason(done, "download")
        if reason is None and sink.size == 0:
            reason = "empty"
        if reason:
            _remove(path)
        else:
            self._sha = sink.digest()
        return reason

    def _transcribe(self, entry, path):
        job = None
        try:
            try:
                with open(path, "rb") as fh:
                    plain = _same(fh.fileno(), path) and self._inside(fh.fileno(), path)
                    audio = fh.read(VOICE_MAX + 1) if plain else b""
            except OSError:
                return self._fail(entry, "lost", path)
            if not plain:
                return self._fail(entry, "lost")  # opened through a link: nothing read, the link is not followed
            if not audio:
                return self._fail(entry, "empty", path)
            if len(audio) > VOICE_MAX:
                return self._fail(entry, "size_over_cap", path)
            cancel = self._event(entry.update_id)
            if getattr(self._stt, "cancellable", False) is True:
                job = self._stt.submit(audio, cancel=cancel, source="phone")  # the decoder ends its process tree on a stop
            else:
                job = self._stt.submit(audio, source="phone")
            if type(job) is not str:
                return self._fail(entry, _reason(job, "no_engine"), path)
            # The clock starts when the engine takes the job, not while it waits behind others: that wait has its
            # own limit, give_up. The sender's claimed duration is not trusted: the transcriber measures the audio
            # itself, and this limit is never shorter than its own.
            limit_of, end = getattr(self._stt, "engine_limit", None), None
            give_up = self._clock() + WAIT_SECONDS
            while True:
                res = self._stt.result(job)
                status = getattr(res, "status", None)
                if status == "done":
                    text = getattr(res, "text", None)
                    text = text.replace("\x00", "").strip() if type(text) is str else ""  # NUL-only is empty
                    if not text:
                        return self._fail(entry, "empty", path)
                    return self._done(entry, "sesli not: " + text, path)
                if status != "pending":
                    return self._fail(entry, _reason(res, "failed"), path)
                if end is None:
                    now = self._clock()  # read before the question: a job taken while it is asked just started
                    limit = limit_of(job) if callable(limit_of) else 0
                    if limit is not None:
                        end = self._clock() + self._timeout + _engine_seconds(limit)
                    elif now >= give_up:
                        return self._fail(entry, "timeout", path)
                elif self._clock() >= end:
                    return self._fail(entry, "timeout", path)
                if cancel.is_set():
                    return self._fail(entry, "stopped", path)
                if self._stop.wait(self._poll):
                    return None  # stopping: the entry stays transcribing and its audio stays for the restart
        except Exception:  # noqa: BLE001 - a raising transcriber fails the entry; its audio goes with the move
            self.counts["errors"] += 1
            return self._fail(entry, "error", path)
        finally:
            if type(job) is str:
                try:
                    self._stt.forget(job)
                except Exception:  # noqa: BLE001
                    pass

    def _done(self, entry, text, path=None, note=None):
        """Move to done; note is one phone line sent only once the queue accepted done (a document that
        went out without its attachment)."""
        if self._stopped(entry, path):
            return None
        if self._lead is not None:
            text = _RIDER_MARK % self._lead + _clip(text)[:MAX_TEXT - 32]  # the mark names the leader's turn
        got = self._q.move(entry.update_id, "done", text=_clip(text))
        if getattr(got, "state", None) != "done":
            return self._fail(entry, "text", path)  # the audio goes only with an accepted failed move
        if path is not None:
            _remove(path)
        self.counts["done"] += 1
        self._end(entry.update_id, True)
        if note is not None:
            try:
                self._send(note)
                self.counts["lines"] += 1
            except Exception:  # noqa: BLE001 - the turn already went out; the line is not replayed
                self.counts["line_errors"] += 1
        return None

    def _fail(self, entry, reason, path=None):
        """Move to failed and send one phone line; a refused move (already finished) sends nothing.
        path is removed only once the queue accepted failed: a refused move keeps it for the restart.

        Once stop is set nothing moves, is removed or is sent: the entry stays unfinished and the next start
        resumes it. The stop check and the move share stop()'s lock (_gate; order _one -> _gate -> queue), so
        stop() returns only after a started move. A pending-notice mark written before the move outlives a
        crash or a send error; the next start sends that line once (_replay)."""
        if self._stopped(entry, path):
            return None
        reason = reason if type(reason) is str and _REASON_RE.fullmatch(reason) else "error"
        if self._lead is not None:  # an album rider: the reason carries its leader and the class of its line
            how = reason if reason in ("cap", "more") else (
                "size" if reason in SIZE_REASONS else "type" if reason in TYPE_REASONS else "file")
            reason = "g%d_%s" % (self._lead, how)
        line = _line(entry.kind, reason)
        mark = self._root.joinpath(*NOTICE_DIR, "%d" % entry.update_id)
        with self._gate:
            if self._stop.is_set():
                return None
            marked = line is not None and self._mark(mark)
            if getattr(self._q.move(entry.update_id, "failed", reason=reason), "state", None) != "failed":
                if marked:
                    with self._held(mark.parent) as held:
                        if held:  # a folder swapped since the mark is not removed through
                            _remove(mark)
                self.counts["move_refused"] += 1
                return None
        if path is not None:
            _remove(path)
        self.counts["failed"] += 1
        self._end(entry.update_id, False)
        if line is None:
            return None  # CAP_LINE already said it for the whole album
        with _NOTICE:
            if marked and not _plain(mark):
                return None  # another worker's start already sent this line and cleared the mark
            try:
                self._send(line)
                self.counts["lines"] += 1
            except Exception:  # noqa: BLE001 - the mark stays: the next start sends the line
                self.counts["line_errors"] += 1
                return None
            if marked:
                with self._held(mark.parent) as held:
                    if held:  # a folder swapped since the mark is not removed through
                        _remove(mark)
        return None

    def _mark(self, path):
        """Write the empty pending-notice mark at path; True when it is a plain file in the real mark folder."""
        if not self._real(path, make=True):
            return False
        with self._held(path.parent) as held:
            if not held:
                return False  # swapped after the check: nothing is removed or written through it
            _remove(path)  # a stale mark of the same entry
            try:
                fd = os.open(path, _FLAGS)
            except OSError:
                return False  # no mark: the line is still sent now, only a crash before it loses it
            try:
                return _same(fd, path) and self._inside(fd, path)
            finally:
                os.close(fd)

    @contextlib.contextmanager
    def _held(self, folder):
        """Yields True while an open handle holds folder and its final path is the real folder under root.
        On Windows the handle is shared without DELETE, so the folder cannot be renamed or swapped for a
        junction while it is held; elsewhere the final path check still refuses a link."""
        fd = None
        try:
            if os.name == "nt":
                import _winapi
                import msvcrt
                handle = _winapi.CreateFile(str(folder), 0x1 | 0x80, 0x1 | 0x2, 0, 3, 0x02000000, 0)
                try:
                    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
                except OSError:
                    _winapi.CloseHandle(handle)
                    raise
            else:
                fd = os.open(folder, os.O_RDONLY)
            want = os.path.join(self._rroot, *folder.relative_to(self._root).parts)
            final = _final(fd)
            held = final is not None and os.path.normcase(final) == os.path.normcase(want)
        except (OSError, ValueError):
            held = False
        try:
            yield held
        finally:
            if fd is not None:
                os.close(fd)

    def _replay(self):
        """Send the line of each failed entry whose mark a crash or a send error left; clear it once sent.

        A mark is trusted only as a plain empty file with an ASCII decimal name in the real mark folder; any
        other name or file is left alone. A mark of an entry that is not failed (or unknown) is removed
        unsent; one whose entry the queue cannot read now stays for the next start."""
        folder = self._root.joinpath(*NOTICE_DIR)
        if not self._real(folder / "x"):
            return
        with _NOTICE, self._held(folder) as held:
            if not held:
                return  # swapped after the check: nothing is read, sent or removed through it
            names = []
            try:
                with os.scandir(folder) as it:
                    for e in it:  # only valid marks count toward the cap: junk cannot hide a real mark
                        if not (_UID_RE.fullmatch(e.name) and int(e.name) < 2 ** 63):
                            continue
                        try:
                            st = os.lstat(folder / e.name)
                        except OSError:
                            continue
                        if _is_plain(st) and st.st_size == 0:
                            names.append(e.name)
                            if len(names) >= _NOTICES:
                                break
            except OSError:
                return
            for name in names:
                path = folder / name
                entry = self._q.get(int(name))
                state = getattr(entry, "state", None)
                if state != "failed" or getattr(entry, "reason", None) == "stopped":
                    if type(state) is str or getattr(entry, "reason", None) == "unknown":  # not queue_busy/internal
                        _remove(path)
                    continue
                try:
                    self._send(_line(entry.kind, entry.reason))
                    self.counts["lines"] += 1
                except Exception:  # noqa: BLE001 - kept for the next start
                    self.counts["line_errors"] += 1
                    continue
                _remove(path)


def _engine_seconds(limit):
    """A transcriber's own limit in seconds: anything odd is 0, never more than twice the longest voice message."""
    return min(limit, 2 * VOICE_SECONDS) if type(limit) in (int, float) and limit >= 0 else 0


class MediaSource:
    """A raw inbox port (take/ack) over the finished entries; the acked cursor survives a restart.

    The cursor file holds "<after> [acked uid above after ...]"; after never passes an entry still queued
    or being worked, so an older entry finishing late is still offered.
    """

    def __init__(self, queue, cursor, stopped=None, held=None):
        self._q, self._cursor, self._lock = queue, cursor, threading.Lock()
        self._is_held = held if callable(held) else None  # Worker.held(uid), or no turn waits for its album
        self._is_stopped = stopped if callable(stopped) else None  # Worker.stopped(uid), or nothing is skipped
        self._after, self._acked, self._ids = -1, set(), {}
        self._chats = {}  # update_id -> chat of each entry seen here; shortcut: one int per phone file, never pruned
        self._refused = set()  # handled but not yet in a saved cursor: take skips them, every save folds them in
        try:
            text = cursor.load()  # another process wrote it: ASCII form and size checked before int()
            if type(text) is str and len(text) <= _CURSOR_MAX and _CURSOR_RE.fullmatch(text):
                nums = [int(t) for t in text.split(" ")]
                if all(n < 2 ** 63 for n in nums) and all(n > nums[0] for n in nums[1:]):
                    self._after, self._acked = nums[0], set(nums[1:])
        except Exception:  # noqa: BLE001 - an unreadable cursor offers from the start; done ids dedupe downstream
            pass
        self._saved = (self._after, frozenset(self._acked))  # what the cursor file holds; replaced whole

    def taken(self, uid, chat_id=None):
        """True once the saved cursor holds uid: no restart offers it again. No lock and no queue call: the queue
        asks under its own lock, while take and ack call the queue under theirs. With chat_id, an id seen here from
        another chat is not taken; the cursor file holds no chat, so an id known only from it is judged alone.
        An identity that is no int is never taken."""
        if type(uid) is not int or (chat_id is not None and type(chat_id) is not int):
            return False
        after, acked = self._saved
        if chat_id is not None and self._chats.get(uid) not in (None, chat_id):
            return False
        return uid <= after or uid in acked

    def _was_stopped(self, uid):
        try:
            return self._is_stopped is not None and self._is_stopped(uid) is True
        except Exception:  # noqa: BLE001 - an unsure check offers the failure line
            return False

    def _waits(self, uid):
        try:
            return self._is_held is not None and self._is_held(uid) is True
        except Exception:  # noqa: BLE001 - an unsure check offers the turn
            return False

    def _riders(self, entry):
        """The finished riders of an album leader as [(rider, how)], oldest first; [] for any other entry."""
        key = _group_of(entry)
        if key is None:
            return []
        got = self._q.finished(entry.update_id, 200)  # shortcut: one page; an album is a handful of files
        out = []
        for e in got if isinstance(got, list) else ():
            ride = _rides(e)
            if ride is not None and ride[0] == entry.update_id and _group_of(e) == key:
                out.append((e, ride[1]))
        return out

    def take(self, limit):
        """At most limit raw text items, lowest update_id first; never raises."""
        try:
            with self._lock:
                self._ids = {}
                if type(limit) is not int or limit < 1:
                    return []
                out, skipped, after = [], False, self._after
                # shortcut: one take reads at most _PAGES*200 finished entries past after, raise _PAGES if the
                # acked backlog behind one open entry can exceed it
                for _ in range(_PAGES):
                    got = self._q.finished(after, 200)
                    if not isinstance(got, list) or not got:
                        break
                    for entry in got:
                        if len(out) >= limit:
                            break
                        self._chats[entry.update_id] = getattr(getattr(entry, "descriptor", None), "chat_id", None)
                        if entry.update_id in self._acked or entry.update_id in self._refused:
                            continue
                        if _rides(entry) is not None:
                            self._acked.add(entry.update_id)  # an album rider: its leader's turn carries it
                            skipped = True
                            continue
                        if self._waits(entry.update_id):
                            continue  # the album is not complete: offered by a later take, nothing acked
                        riders = self._riders(entry)
                        # no rider's file is on this turn, and no words of a rider the user did not stop
                        alone = not any(how == "" or (_words(e) and not self._was_stopped(e.update_id))
                                        for e, how in riders)
                        stopped = entry.state == "failed" and self._was_stopped(entry.update_id)
                        if alone and stopped:
                            self._acked.add(entry.update_id)  # a stopped item says nothing anywhere
                            skipped = True
                            continue
                        if alone and _untyped(entry) and not (riders and _words(entry)):
                            self._acked.add(entry.update_id)  # TYPE_LINE said it: no turn for a file never read
                            skipped = True
                            continue
                        if entry.state == "done":
                            item = entry.item
                        else:
                            fail = VOICE_FAIL if entry.kind == "voice" else FILE_FAIL
                            item = {"id": "tg.%d" % entry.update_id, "kind": "text",
                                    "text": _with_caption(fail, entry)}
                        parts = [p for p in (_rider_part(e, how) for e, how in riders) if p]
                        if parts:  # one turn for the album: every file's line and caption, in send order
                            own = [] if stopped else [item["text"]]  # a stopped leader only lends its id
                            item["text"] = _clip("\n".join(own + parts))
                        self._ids[item["id"]] = entry.update_id
                        out.append(item)
                    if len(out) >= limit or len(got) < 200:
                        break
                    after = got[-1].update_id
                if skipped:
                    self._after, self._acked = self._advance(self._after, self._acked)
                return out
        except Exception:  # noqa: BLE001
            return []

    def ack(self, value):
        """True when the cursor took the item; never raises."""
        try:
            with self._lock:
                uid = self._ids.get(value) if type(value) is str else None
                if uid is None:
                    return False
                # the caller handled it: until a saved cursor holds it, take skips it (newer items keep coming)
                # and a restart offers it again (the keyed log dedupes it)
                self._refused.add(uid)
                after, acked = self._advance(self._after, self._acked | self._refused)
                text = str(after) + "".join(" %d" % n for n in sorted(acked))
                if len(text) > _CURSOR_MAX:
                    return False  # no durable record fits: refused, retried by the next ack
                if self._cursor.save(text) is not True:
                    return False  # nothing committed: the handle stays usable for a retry
                self._ids.pop(value, None)
                self._after, self._acked, self._refused = after, acked, set()
                self._saved = (after, frozenset(acked))
                return True
        except Exception:  # noqa: BLE001
            return False

    def _advance(self, after, acked):
        """The (after, acked) the acked set moves the cursor to; reads the queue, changes nothing."""
        # pending first: an entry moving queued -> fetching between the reads is seen in one of them
        busy = [e.update_id for got in (self._q.pending(200), self._q.unfinished(200))
                for e in (got if isinstance(got, list) else ())]
        low = min(busy) if busy else None
        acked = set(acked)
        for _ in range(_PAGES):  # paged like take: a refused backlog can pass one page
            got = self._q.finished(after, 200)
            got = got if isinstance(got, list) else []
            for entry in got:
                uid = entry.update_id
                if uid not in acked or (low is not None and uid > low):
                    return after, {n for n in acked if n > after}
                after = uid
                acked.discard(uid)
            if len(got) < 200:
                break
        return after, {n for n in acked if n > after}

    def close(self):
        try:
            self._cursor.close()
        except Exception:  # noqa: BLE001
            pass


def shut(worker, tg, media, queue):
    """Stop the worker first, then close the Telegram side, the media source and the queue; never raises."""
    for obj, name in ((worker, "stop"), (tg, "close"), (media, "close"), (queue, "close")):
        try:
            getattr(obj, name)()
        except Exception:  # noqa: BLE001
            pass
