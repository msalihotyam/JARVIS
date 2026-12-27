"""Dictation in the service process: audio uploads go to the offline transcription queue
and their transcripts show in the view, under the upload id, until cleared.

The wrapper keeps upload ids only (no text) and no lock: deque append/remove and a
tuple() snapshot are each one step, and a lost race only drops or re-reads an id.
"""

import collections
import time

import jarvis.engine_conf as engine_conf
import jarvis.engine_proc as engine_proc
import jarvis.face.port as port
import jarvis.talk_stt as talk_stt

_TRACKED = 2 * port.MAX_TRANSCRIPTS  # ids the queue may still answer; present() shows the last 8
# only the blob id is checked here: the server already checked origin and link for this command
_CLEARABLE = port.ViewModel((), "idle", "", "yazili", "ring", link="ok")
# every reason jarvis/engine_proc.py can put in a Refused ("timeout" goes through its _fault); a test compares them
ENGINE_CODES = frozenset(("bad_frame", "bad_input", "bad_request", "crashed", "engine_down", "engine_error",
                          "no_engine", "relative_path", "stale_reply", "timeout"))


def _code(reason):
    """A short ASCII identifier reason as is, else "refused": a path, a long or a Unicode-trick text never
    reaches the log (str.isidentifier alone admits joiners and combining marks)."""
    ok = type(reason) is str and reason.isascii() and reason.isidentifier() and len(reason) <= 32
    return reason if ok else "refused"


def _warn(reason):
    """One line, a reason code only: a path never reaches the log."""
    try:
        print(f"stt: no_engine {_code(reason)}", flush=True)
    except Exception:
        pass  # no console: the engine is still off


class _EngineRefused(Exception):
    """DICTREASON1: raised for an engine Refused so the queue's job reason is "engine_error", not "not_text"."""


class _Checked(engine_proc.Stt):
    """The queue's engine (still an Stt): a Refused prints one line with its code only (never .detail; a
    reason outside ENGINE_CODES prints "refused") and raises _EngineRefused; any other answer passes unchanged."""

    def __init__(self, inner):
        super().__init__(getattr(inner, "engine", None))
        self.inner = inner

    def __call__(self, path):
        got = self.inner(path)
        if isinstance(got, engine_proc.Refused):
            code = _code(got.reason)
            try:
                print(f"stt: engine_refused {code if code in ENGINE_CODES else 'refused'}", flush=True)
            except Exception:
                pass  # no console: the job still fails engine_error
            raise _EngineRefused()
        return got


def _engine(talk, home):
    """The stt section of the protected <home>/.jarvis/engines.json (read only; never talk/state/service.json,
    spec A1/A3), or None: no file or section (silent) or a refused file, section or engine (one warning line,
    a code only)."""
    stt, reason = engine_conf.load(engine_conf.engines_path(home))["stt"]
    if not reason and stt:
        venv, script, model_dir = stt
        args = ("--adapter", "faster_whisper", "--model-dir", model_dir, "--spool-root", str(talk / "stt"))
        got = engine_proc.stt(venv, script, args=args, timeout=engine_proc.TIMEOUTS["stt"])
        if not isinstance(got, engine_proc.Refused):
            return _Checked(got)  # the worker starts on the first upload, not here
        reason = got.reason  # never got.detail: it may hold path text
    if reason:
        _warn(reason)
    return None


def default_transcriber(talk, home=None):
    """The queue on <talk>/stt with the configured engine; with none every upload is refused "no_engine".
    None when the queue cannot start. Never raises. The corrector stays None, as before this engine.
    home: the profile folder holding .jarvis/engines.json; None = the user's own (tests always pass a temp one)."""
    try:
        engine = _engine(talk, home)
    except Exception:
        engine = None
    try:
        got = talk_stt.Transcriber(engine, None, time.monotonic, talk / "stt", talk_stt.Limits())
        return got if type(got) is talk_stt.Transcriber else None
    except Exception:
        return None


def _has_engine(transcriber):
    """DICTAVAIL1: False only for a Transcriber built without an engine (it refuses every upload "no_engine").
    No transcriber (the queue could not start) or any other queue keeps today's view: the press fails late."""
    try:
        queue = getattr(transcriber, "_inner", transcriber)  # the host serves job_sources.Dictations over it (JOBSRC1FIX)
        return not (type(queue) is talk_stt.Transcriber and queue._engine is None)
    except Exception:
        return True  # unknown: today's view


def _is_id(got):
    return type(got) is str and len(got) == 32 and set(got) <= set("0123456789abcdef")


class AudioSink:
    """The server's blob sink: audio goes to transcriber.submit (the job id is the upload id);
    a file goes to the file store's put under the server's authenticated device id."""

    def __init__(self, transcriber, files=None):
        self.transcriber, self.files = transcriber, files
        self.ids = collections.deque(maxlen=_TRACKED)  # audio ids only: the view asks the queue for each

    def __call__(self, kind, name, body, device=""):  # device: the server's authenticated id, unused by audio
        try:
            if kind == "file" and self.files is not None:
                blob_id, reason = self.files.put(device, name, body)
                if _is_id(blob_id):
                    return blob_id
                return port.Refusal(reason if type(reason) is str and reason else "sink_error")
            if kind != "audio":
                return port.Refusal("not_available")
            submit = getattr(self.transcriber, "submit", None)
            if not callable(submit):
                return port.Refusal("no_engine")
            got = submit(body, source="pc")  # the per-source queue: a PC upload waits in the PC lane
            if _is_id(got):
                self.ids.append(got)
                return got
            reason = getattr(got, "reason", None)
            return port.Refusal(reason if type(reason) is str and reason else "sink_error")
        except Exception:
            return port.Refusal("sink_error")


def _item(blob_id, result):
    state = getattr(result, "status", None)
    if state == "done":
        text = result.text if type(result.text) is str else ""
        return {"blob_id": blob_id, "state": state, "text": port.clean(text, port.MAX_TRANSCRIPT_CHARS),
                "truncated": result.truncated is True, "reason": ""}
    if state == "failed":
        reason = result.reason if type(result.reason) is str and result.reason else "failed"
        return {"blob_id": blob_id, "state": state, "text": "", "truncated": False, "reason": reason}
    if state == "pending":
        return {"blob_id": blob_id, "state": state, "text": "", "truncated": False, "reason": ""}
    return None


class DictationService:
    """inner's service shape; view() adds the transcripts, transcript_clear is answered here."""

    def __init__(self, inner, transcriber, *, files=None):
        self._inner, self.sink = inner, AudioSink(transcriber, files)

    @property
    def files(self):
        """The file store the sink puts into (None: files refused "not_available")."""
        return self.sink.files

    def put_file(self, name, data):
        """ATTINTAKE1SFIX F1: inner's local in-process file intake, so the host-built window service reaches it.
        (blob_id, "") or ("", reason); ("", "not_available") when inner has none or fails; never raises."""
        try:
            put = getattr(self._inner, "put_file", None)
            got = put(name, data) if callable(put) else ("", "not_available")
        except Exception:
            got = ("", "not_available")
        return got if type(got) is tuple and len(got) == 2 else ("", "not_available")

    def _transcripts(self):
        items = []
        for blob_id in tuple(self.sink.ids):
            try:
                item = _item(blob_id, self.sink.transcriber.result(blob_id))
            except Exception:
                item = None
            if item is None:
                self._drop(blob_id)  # unknown: forgotten, expired or never accepted
            else:
                items.append(item)
        # present() checks each entry as given and keeps the last MAX_TRANSCRIPTS
        return port.present([], {"ring": "idle"}, None, "yazili", "ring", transcripts=items).transcripts

    def _drop(self, blob_id):
        try:
            self.sink.ids.remove(blob_id)
        except Exception:
            pass  # already gone, or a concurrent change; the next view drops it again

    def view(self, device=None):
        """inner.view(device) with the transcripts filled in; a Refusal from inner passes through. Never raises.

        VIEWDEV1: the device goes to the inner service unchanged (None keeps the old no-argument call).
        """
        if device is not None and not port.is_device(device):
            return port.Refusal("bad_device")
        try:
            transcripts = self._transcripts()
        except Exception:
            transcripts = ()
        try:
            got = self._inner.view() if device is None else self._inner.view(device)
        except Exception:
            got = None
        if type(got) is port.Refusal:
            return got
        if type(got) is not port.ViewModel:
            got = port.present([], {"ring": "idle"}, None, "yazili", "ring")
        # DICTAVAIL1: only the flag changes, and only while there is no engine (the wire writes it only then)
        dictation = {} if _has_engine(self.sink.transcriber) else {"dictation_available": False}
        return port.ViewModel(**{**{s: getattr(got, s) for s in port.ViewModel.__slots__},
                                 "transcripts": transcripts, **dictation})

    def forget(self, device):
        """VIEWDEV1: pass an unpaired device to the inner service; False when it keeps no layers."""
        try:
            forget = getattr(self._inner, "forget", None)
            return bool(forget(device)) if callable(forget) else False
        except Exception:
            return False

    def devices(self):
        """VIEWDEV1C: inner's devices holding a private layer; () when it keeps none or fails."""
        try:
            devices = getattr(self._inner, "devices", None)
            return tuple(devices()) if callable(devices) else ()
        except Exception:
            return ()

    @property
    def fetch_speech(self):
        """FACESPEAKBIND1A2S: inner's speech chunk fetch (bytes or a Refusal), so the local window can read aloud.
        None when inner has none, so the window sees no fetch path; never raises."""
        try:
            fetch = getattr(self._inner, "fetch_speech", None)
        except Exception:
            fetch = None
        if not callable(fetch):
            return None

        def call(*args, **kwargs):
            try:
                return fetch(*args, **kwargs)
            except Exception:
                return port.Refusal("gone")  # LocalService's answer for a broken outbox
        return call

    def fetch(self, kind, job_id, index):
        """CHATFILEWIRE1: inner's in-process blob fetch, (status, bytes | b""); never raises."""
        try:
            return self._inner.fetch(kind, job_id, index)
        except Exception:
            return 404, b""  # what a missing blob answers

    def send(self, command, device=""):
        if type(command) is not dict or command.get("name") != "transcript_clear":
            return self._inner.send(command, device=device)
        try:
            checked = port.validate(command, _CLEARABLE)
            forget = getattr(self.sink.transcriber, "forget", None)
            if type(checked) is port.Command and callable(forget):
                forget(checked.blob_id)
            if type(checked) is port.Command:
                self._drop(checked.blob_id)
            return checked
        except Exception:
            return port.Refusal("not_available")

    def counters(self):
        return self._inner.counters()

    def stop(self, timeout=2.0):
        """inner.stop(timeout), then the transcription queue closes; inner's answer is returned."""
        try:
            return self._inner.stop(timeout)
        finally:
            close = getattr(self.sink.transcriber, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass  # the queue's own close never raises; a stand-in's error must not hide inner's answer
