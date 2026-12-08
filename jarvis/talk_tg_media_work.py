"""TGMEDIAWORK1B: the phone media worker and the media source in the Telegram inbox slot.

Worker works the queued Telegram media (voice notes, photos, documents) of the ONE MediaQueue the wire
built and handed in (K33: this module never constructs a queue), on one thread, one download at a time,
started entries first, then the oldest queued. A voice note is downloaded to a temp file under
talk/state/tg_voice/, handed to the injected transcriber, and the audio is deleted after done or failed.
A photo or document is stored under a sanitized name in data/tg_media/ and is never run: its item is only
the label line plus the caption, and the stored path appears in no item, log or view. TGMEDIAINDEX1: a
stored photo whose bytes read_header calls an image (within PHOTO_MAX) is also added to the handed-in
attachment index (K33: never built here) as device "telegram" and bound at once to its own turn's log key
"in:pc:tg.<update_id>", so only that turn's brain manifest holds it; documents are never indexed. Every failure (over the K31 caps, a download error, no
engine, a timeout, an empty transcript) is one failure item plus one phone line through the injected
send. The line follows only a successful move to failed, which is terminal, so a restart never repeats
it; an entry is tried once per process, so nothing storms. MediaSource is a raw inbox port (take/ack)
over the finished entries; its acked cursor is persisted, so a restart offers nothing twice. talk_tg_wire's
Background puts the Telegram text inbox first and MediaSource second in the tg_inbox slot; shut stops
the worker before anything is closed. No public function raises.
"""

from __future__ import annotations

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
PHOTO_MAX = 10 * 1024 * 1024
FILE_MAX = 20 * 1024 * 1024
MAX_TEXT = 4000  # the queue's done-text cap
MEDIA_DIR = ("data", "tg_media")
VOICE_DIR = ("talk", "state", "tg_voice")
SIZE_LINE = "Çok büyük, PC'den ekle"
VOICE_LINE = "Sesli not şimdilik çevrilemiyor, yazıyla gönder"
FILE_LINE = "Dosya alınamadı, PC'den ekle"
VOICE_FAIL = "[sesli not çevrilemedi]"
FILE_FAIL = "[dosya alınamadı]"
SIZE_REASONS = frozenset(("size_over_cap", "duration_over_cap", "too_large"))
COUNT_KEYS = ("done", "failed", "lines", "line_errors", "move_refused", "errors")
_REASON_RE = re.compile(r"[a-z0-9_]{1,40}")
_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}")
_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: a symlink or a junction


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
    return text.replace("\x00", "")[:MAX_TEXT]


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass  # already gone, or held open elsewhere: left behind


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
        self._stop, self._fd = stop, None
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
        view = memoryview(chunk)
        while view:
            n = os.write(self._fd, view)
            if type(n) is not int or n <= 0:
                raise OSError("short write")
            view = view[n:]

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
                 timeout=120.0, poll=0.5, attach=None, jobs=None):
        # is_ok(result), plan(desc, ...) and is_plan(p) come from the wire, the only module that may name the client
        self._q, self._client, self._send, self._stt, self._is_ok = queue, client, send, transcriber, is_ok
        self._attach = attach  # the one AttachIndex of the process (K33), or None: no photo is indexed
        self._plan_download, self._is_plan = plan, is_plan
        self._root = Path(root)
        self._rroot = os.path.realpath(self._root)
        self._media, self._voice = self._root.joinpath(*MEDIA_DIR), self._root.joinpath(*VOICE_DIR)
        self._clock, self._timeout, self._poll = clock, timeout, poll
        self._stop, self._gate, self._one = threading.Event(), threading.Lock(), threading.Lock()
        self._tried, self._thread = set(), None
        self.counts = dict.fromkeys(COUNT_KEYS, 0)
        self._jobs = jobs  # end(uid, ok) of the phone_media job records, or None
        self._cl, self._cancels, self._ends = threading.Lock(), {}, []  # per-item stops; never under _one
        # uids a stop moved to failed: the inbox skips by this, never by the reason text; _gl -> queue only
        # shortcut: in memory, one uid per stop; a restart before the skip shows a stopped item as a failure line
        self._gl, self._gone = threading.Lock(), set()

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
        self._stop.set()
        with self._gate:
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
            try:
                entry = self._next()
            except Exception:  # noqa: BLE001
                entry = None
            if entry is None or self._stop.is_set():
                return False
            self._tried.add(entry.update_id)
            try:
                self._work(entry)
            except Exception:  # noqa: BLE001 - one failure item, the worker goes on
                self.counts["errors"] += 1
                self._fail(entry, "error")
            return True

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
        if entry.kind == "photo" and self._attach is not None:
            self._index(final, name, uid)
        label = "[%s: %s, %s]" % ("fotoğraf" if entry.kind == "photo" else "dosya", name, _size(size))
        caption = getattr(entry.descriptor, "caption", None)
        return self._done(entry, label + ("\n" + caption if type(caption) is str and caption else ""))

    def _index(self, path, name, uid):
        """Add the stored photo to the index and bind it to "in:pc:tg.<uid>"; the index counts its own refusals.
        Never raises: on any refusal the photo item still goes out, unindexed."""
        try:
            if not _plain(path):
                return
            with open(path, "rb") as f:
                if not (_same(f.fileno(), path) and self._inside(f.fileno(), path)):
                    return  # a .part swapped for a link before the rename is never read
                data = f.read(PHOTO_MAX + 1)
            head = image_header.read_header(data) if len(data) <= PHOTO_MAX else None
            if type(head) is not image_header.ImageHeader:
                return
            ix = self._attach
            for stale in ix.pending(TG_DEVICE):  # a crash between add and bind must not ride into this turn
                ix.remove(TG_DEVICE, stale.attachment_id)
            ext = {"png": "png", "jpeg": "jpg", "webp": "webp"}[head.kind]  # the index matches name to bytes
            rec = ix.add(data, name.rsplit(".", 1)[0] + "." + ext, TG_DEVICE, TG_DEVICE)
            if type(getattr(rec, "attachment_id", None)) is str and type(ix.bind(TG_DEVICE, TG_ENTRY % uid)) is not tuple:
                ix.remove(TG_DEVICE, rec.attachment_id)
        except Exception:  # noqa: BLE001
            return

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
                job = self._stt.submit(audio, cancel=cancel)  # the decoder ends its process tree on a stop
            else:
                job = self._stt.submit(audio)
            if type(job) is not str:
                return self._fail(entry, _reason(job, "no_engine"), path)
            end = self._clock() + self._timeout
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
                if self._clock() >= end:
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

    def _done(self, entry, text, path=None):
        if self._stopped(entry, path):
            return None
        got = self._q.move(entry.update_id, "done", text=_clip(text))
        if getattr(got, "state", None) != "done":
            return self._fail(entry, "text", path)  # the audio goes only with an accepted failed move
        if path is not None:
            _remove(path)
        self.counts["done"] += 1
        self._end(entry.update_id, True)
        return None

    def _fail(self, entry, reason, path=None):
        """Move to failed and send one phone line; a refused move (already finished) sends nothing.
        path is removed only once the queue accepted failed: a refused move keeps it for the restart.

        Once stop is set nothing moves, is removed or is sent: the entry stays unfinished and the next start
        resumes it."""
        if self._stopped(entry, path) or self._stop.is_set():
            return None
        reason = reason if type(reason) is str and _REASON_RE.fullmatch(reason) else "error"
        if getattr(self._q.move(entry.update_id, "failed", reason=reason), "state", None) != "failed":
            self.counts["move_refused"] += 1
            return None
        if path is not None:
            _remove(path)
        self.counts["failed"] += 1
        self._end(entry.update_id, False)
        line = SIZE_LINE if reason in SIZE_REASONS else VOICE_LINE if entry.kind == "voice" else FILE_LINE
        try:
            self._send(line)
            self.counts["lines"] += 1
        except Exception:  # noqa: BLE001
            self.counts["line_errors"] += 1
        return None


class MediaSource:
    """A raw inbox port (take/ack) over the finished entries; the acked cursor survives a restart.

    The cursor file holds "<after> [acked uid above after ...]"; after never passes an entry still queued
    or being worked, so an older entry finishing late is still offered.
    """

    def __init__(self, queue, cursor, stopped=None):
        self._q, self._cursor, self._lock = queue, cursor, threading.Lock()
        self._is_stopped = stopped if callable(stopped) else None  # Worker.stopped(uid), or nothing is skipped
        self._after, self._acked, self._ids = -1, set(), {}
        try:
            nums = [int(t) for t in (cursor.load() or "-1").split()]
            if nums and nums[0] >= -1 and all(n > nums[0] for n in nums[1:]):
                self._after, self._acked = nums[0], set(nums[1:])
        except Exception:  # noqa: BLE001 - an unreadable cursor offers from the start; done ids dedupe downstream
            pass

    def _was_stopped(self, uid):
        try:
            return self._is_stopped is not None and self._is_stopped(uid) is True
        except Exception:  # noqa: BLE001 - an unsure check offers the failure line
            return False

    def take(self, limit):
        """At most limit raw text items, lowest update_id first; never raises."""
        try:
            with self._lock:
                self._ids = {}
                if type(limit) is not int or limit < 1:
                    return []
                got = self._q.finished(self._after, 200)
                out, skipped = [], False
                for entry in got if isinstance(got, list) else ():
                    if len(out) >= limit:
                        break
                    if entry.update_id in self._acked:
                        continue
                    if entry.state == "failed" and self._was_stopped(entry.update_id):
                        self._acked.add(entry.update_id)  # a stopped item says nothing anywhere
                        skipped = True
                        continue
                    if entry.state == "done":
                        item = entry.item
                    else:
                        fail = VOICE_FAIL if entry.kind == "voice" else FILE_FAIL
                        item = {"id": "tg.%d" % entry.update_id, "kind": "text", "text": fail}
                    self._ids[item["id"]] = entry.update_id
                    out.append(item)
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
                after, acked = self._advance(self._after, self._acked | {uid})
                extra = ""
                for n in sorted(acked):
                    if len(str(after)) + len(extra) + len(" %d" % n) > 64:
                        break  # shortcut: acks past 64 chars are kept in memory only; a restart may re-offer them
                    extra += " %d" % n
                if self._cursor.save(str(after) + extra) is not True:
                    return False  # nothing committed: the handle stays usable for a retry
                self._ids.pop(value, None)
                self._after, self._acked = after, acked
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
        got = self._q.finished(after, 200)
        for entry in got if isinstance(got, list) else ():
            uid = entry.update_id
            if uid not in acked or (low is not None and uid > low):
                break
            after = uid
            acked.discard(uid)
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
