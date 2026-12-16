"""FACETALK1: one window's dictation flow as a pure state machine.

States: idle | recording | uploading | transcribing | failed (reason, has_audio).
The only output is on_draft(text, truncated); this module never sends a message.
The mic, the service, the clock and on_draft are injected; no public method raises.
"""

from jarvis.face import mic, port

MIN_DEADLINE = 150.0  # seconds without a result before "timeout"; 3 x audio seconds when longer (above the queue's 130)
LEVELS = 24
MAX_STALE = 16  # ids to clear later; the view keeps at most port.MAX_TRANSCRIPTS
MAX_SCAN = 64  # transcripts read per tick
SOURCES = ("button", "hotkey")
AUDIO_REFUSALS = ("malformed",)  # the only upload refusal about the audio itself (data not bytes / bad name)
KEEP_AUDIO = ("busy", "engine_stuck", "timeout", "engine_error")  # failures where retry() with the same audio can help
LIMIT_NOTE = "30 dakika sınırına ulaşıldı, kayıt durduruldu"
MESSAGES = {
    "no_engine": "Dikte motoru kurulu değil",
    "busy": "Sırada bekleyen var, biraz sonra dene",
    "empty": "Ses anlaşılamadı",
    "all_zero": "Ses anlaşılamadı",
    "timeout": "Dikte zaman aşımına uğradı, tekrar dene",
    "engine_stuck": "Dikte motoru takıldı, tekrar dene",
    "engine_error": "Dikte motoru hata verdi, tekrar dene",
    "upload": "Ses gönderilemedi, tekrar dene",
    "audio": "Ses gönderilemedi",
    "record": "Kayıt alınamadı",
}
GENERIC = "Dikte başarısız oldu"
_FAILED = object()  # _call result when the callee raised or was not callable


def _number(value):
    """A finite int or float as float, else None (NaN and inf fail the range check)."""
    if (type(value) is int or type(value) is float) and -1e15 < value < 1e15:
        return float(value)
    return None


class TalkFlow:
    def __init__(self, mic_factory, service, clock, on_draft):
        self._mic_factory, self._service, self._clock, self._on_draft = mic_factory, service, clock, on_draft
        self.state = "idle"
        self.reason = ""
        self.message = ""
        self.has_audio = False
        self.note = ""
        self.ignored = 0
        self._mic = self._wav = self._blob = None
        self._deadline = 0.0
        self._uploads = 0
        self._stale = []

    # -- inputs ------------------------------------------------------------------------------------

    def toggle(self, source):
        """Start or stop one recording; every other press is ignored and counted, never queued."""
        try:
            if type(source) is not str or source not in SOURCES:
                self.ignored += 1
            elif self.state == "idle" or (self.state == "failed" and not self.has_audio):
                self._start()
            elif self.state == "recording":
                self._finish_recording()
            else:
                self.ignored += 1
        except Exception:
            pass

    def retry(self):
        """Upload the held audio again (only in failed with has_audio)."""
        try:
            if self.state == "failed" and self.has_audio and self._wav is not None:
                self._upload()
        except Exception:
            pass

    def cancel(self):
        """Discard the recording or the held audio; a late result is cleared and never drafted."""
        try:
            if self.state == "recording":
                session, self._mic = self._mic, None
                self._call(getattr(session, "cancel", None))
                self._close(session)
            self._forget(self._blob)
            self._wav = self._blob = None
            self._set("idle")
        except Exception:
            pass

    def tick(self, view):
        """Advance on the mic, the clock and the service view; bad shapes are ignored."""
        try:
            self._tick(view)
        except Exception:
            pass

    def ring(self):
        """("listening", levels) while recording, ("understanding", ()) while waiting, else None."""
        try:
            if self.state == "recording":
                got = self._call(getattr(self._mic, "levels", None), LEVELS)
                good = type(got) is list and len(got) <= LEVELS and all(
                    _number(v) is not None and 0.0 <= v <= 1.0 for v in got)
                return ("listening", tuple(float(v) for v in got) if good else ())
            if self.state in ("uploading", "transcribing"):
                return ("understanding", ())
        except Exception:
            pass
        return None

    # -- internals ---------------------------------------------------------------------------------

    @staticmethod
    def _call(fn, *args):
        try:
            return fn(*args) if callable(fn) else _FAILED
        except Exception:
            return _FAILED

    def _close(self, session):
        self._call(getattr(session, "close", None))

    def _now(self):
        return _number(self._call(self._clock))

    def _set(self, state, reason="", has_audio=False):
        self.state, self.reason, self.has_audio = state, reason, has_audio
        self.message = MESSAGES.get(reason, GENERIC) if reason else ""
        if state in ("idle", "recording") or (state == "failed" and not has_audio):
            self._wav = None  # audio is kept only in flight or as failed(has_audio)

    def _forget(self, blob_id):
        """A result that may still arrive for blob_id is cleared later, never drafted."""
        if type(blob_id) is str and blob_id and blob_id not in self._stale:
            self._stale.append(blob_id)
            del self._stale[:-MAX_STALE]

    def _clear(self, blob_id):
        self._call(getattr(self._service, "submit", None), {"name": "transcript_clear", "blob_id": blob_id})

    def _start(self):
        self._set("idle")
        self.note = ""
        session = self._call(self._mic_factory)
        if session is _FAILED or session is None:
            self._set("failed", "record")
        elif self._call(getattr(session, "start", None)) is not None:
            self._close(session)
            self._set("failed", "record")
        else:
            self._mic = session
            self._set("recording")

    def _finish_recording(self):
        session, self._mic = self._mic, None
        wav = self._call(getattr(session, "stop", None))
        if getattr(session, "limit_reached", False) is True:
            self.note = LIMIT_NOTE
        self._close(session)
        if (type(wav) is not mic.Wav or type(wav.bytes) is not bytes or not wav.bytes
                or _number(wav.seconds) is None or wav.seconds < 0):
            reason = wav.reason if type(wav) is mic.Refusal and wav.reason in ("empty", "all_zero") else "record"
            self._set("failed", reason)
            return
        self._wav = wav
        self._upload()

    def _upload(self):
        wav = self._wav
        self._uploads += 1
        self._set("uploading")  # set first: a press during the upload call is ignored
        got = self._call(getattr(self._service, "upload", None), "audio", "dictation-%d.wav" % self._uploads, wav.bytes)
        if self.state != "uploading" or self._wav is not wav:  # cancelled from inside the call
            self._forget(got)
        elif type(got) is port.Refusal:
            if got.reason in AUDIO_REFUSALS:
                self._set("failed", "audio")
            elif type(got.reason) is str and got.reason == "no_engine":  # DICTHIDE1: no engine, so a retry cannot help
                self._set("failed", "no_engine")
            else:
                self._set("failed", "upload", True)
        elif type(got) is not str or not got:
            self._set("failed", "upload", True)  # raised, or neither a blob id nor a Refusal: ServiceUnavailable
        else:
            now = self._now()
            if now is None:
                self._forget(got)
                self._set("failed", "timeout", True)
                return
            self._blob = got
            self._deadline = now + max(MIN_DEADLINE, 3 * wav.seconds)
            self._set("transcribing")

    def _tick(self, view):
        if self.state == "recording" and getattr(self._mic, "state", None) == "done":
            self._finish_recording()  # the 30-minute limit (or a halted source) acts like toggle off
        if self.state == "transcribing":
            now = self._now()
            if now is None or now >= self._deadline:
                self._forget(self._blob)
                self._blob = None
                self._set("failed", "timeout", True)
        if type(view) is not port.ViewModel:
            return
        items = view.transcripts
        if type(items) is not tuple and type(items) is not list:
            return
        for item in items[:MAX_SCAN]:
            if type(item) is not port.Transcript or type(item.blob_id) is not str or type(item.state) is not str:
                continue
            if self.state == "transcribing" and item.blob_id == self._blob:
                self._own(item)
            elif item.blob_id in self._stale and item.state in ("done", "failed"):
                self._stale.remove(item.blob_id)
                self._clear(item.blob_id)

    def _own(self, item):
        if item.state == "done" and type(item.text) is str and type(item.truncated) is bool:
            blob, self._blob = self._blob, None  # detached first: a re-entrant tick cannot draft twice
            self._call(self._on_draft, item.text, item.truncated)
            self._clear(blob)
            self._set("idle")
        elif item.state == "failed":
            reason = item.reason if type(item.reason) is str and item.reason in MESSAGES else "unknown"
            blob, self._blob = self._blob, None
            self._clear(blob)
            self._set("failed", reason, reason in KEEP_AUDIO)
