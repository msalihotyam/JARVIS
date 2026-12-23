"""FACEPLAYQT1: the window's QtMultimedia audio output for the FACEPLAY1 Player.

play(job_id, index) takes the chunk's WAV bytes from an injected source, checks
them at byte level (RIFF/WAVE PCM16 mono, 16-48 kHz, at most 2 MiB; anything
else is Refused("bad_audio") and never played) and plays the PCM from memory
through a QBuffer and a QAudioSink; nothing is written to disk. stop() cuts
playback at once, and a finished event that arrives after it is dropped.
QtMultimedia is imported only when a chunk plays, so a machine without it or
without an output device still opens the window: play() returns
Refused("no_output"). The Player ignores play()'s return value, so every
refusal is also posted (never called inside play) to on_error, which the shell
wires to the Player's stop. Public methods never raise. No port, no disk.
"""
from dataclasses import dataclass

MAX_BYTES = 2 * 1024 * 1024
MIN_RATE, MAX_RATE = 16_000, 48_000


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Pcm:
    rate: int
    data: bytes


def _u(data, at, size):
    return int.from_bytes(data[at:at + size], "little")


def check_wav(data):
    """The PCM of a RIFF/WAVE PCM16 mono 16-48 kHz file of at most 2 MiB, else Refused("bad_audio")."""
    bad = Refused("bad_audio")
    if type(data) is not bytes or not 12 <= len(data) <= MAX_BYTES:
        return bad
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE" or _u(data, 4, 4) + 8 != len(data):
        return bad
    at, fmt = 12, None
    while at + 8 <= len(data):
        tag, size, body = data[at:at + 4], _u(data, at + 4, 4), at + 8
        if size > len(data) - body:
            return bad
        if tag == b"fmt ":
            if fmt is not None or size < 16:
                return bad
            fmt = tuple(_u(data, body + off, n) for off, n in ((0, 2), (2, 2), (4, 4), (8, 4), (12, 2), (14, 2)))
        elif tag == b"data":
            if fmt is None:
                return bad
            kind, channels, rate, byte_rate, align, bits = fmt
            if (kind, channels, bits, align) != (1, 1, 16, 2) or not MIN_RATE <= rate <= MAX_RATE \
                    or byte_rate != rate * 2 or size == 0 or size % 2:
                return bad
            return Pcm(rate, data[body:body + size])
        at = body + size + (size & 1)  # RIFF pads an odd chunk to an even length
    return bad


def _call(fn, *args):
    try:
        fn(*args)
    except Exception:  # nosec B110 - a failing callback must not break playback or the window
        pass


class _QtSink:
    """One QAudioSink pulling one in-memory QBuffer; reports "idle" (played out), "error" or "active"."""

    def __init__(self, sink, buffer, audio):
        self._sink, self._buffer, self._audio, self._slot = sink, buffer, audio, None
        self._on_state = None

    def start(self, on_state):
        # A zero-parameter slot: PySide6 then never converts the QAudio::State argument (TypeError otherwise).
        self._on_state, self._slot = on_state, self._changed
        self._sink.stateChanged.connect(self._slot)
        self._sink.start(self._buffer)

    def _changed(self):
        word = self._now()
        # FIRSTANSWIRE1: _now() also calls a suspended or cleanly stopped sink "active"; that is no device start
        self._on_state("other" if word == "active" and not self._started() else word)

    def _started(self):
        try:
            return self._sink.state().name == self._audio.State.ActiveState.name
        except Exception:
            return False

    def _now(self):
        try:
            return self._word(self._sink.state())
        except Exception:
            return "error"

    def _word(self, state):
        # By name: state() returns QtAudio enums, which never compare equal to the QAudio ones.
        if state.name == self._audio.State.IdleState.name:
            return "idle"
        if state.name == self._audio.State.StoppedState.name and \
                self._sink.error().name != self._audio.Error.NoError.name:
            return "error"
        return "active"

    def stop(self):
        if self._slot is not None:
            _call(self._sink.stateChanged.disconnect, self._slot)  # first: stop() emits stateChanged at once
        _call(self._sink.stop)
        # stay open at EOF, never closed: a late Qt pull after stop() reads 0 bytes, not a closed device
        _call(lambda: self._buffer.seek(self._buffer.size()))


def _qt_factory(rate, pcm):
    """A started-on-demand sink for the default output device, or None when there is none."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtMultimedia import QAudio, QAudioFormat, QAudioSink, QMediaDevices
    device = QMediaDevices.defaultAudioOutput()
    if device.isNull():
        return None
    fmt = QAudioFormat()
    fmt.setSampleRate(rate)
    fmt.setChannelCount(1)
    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    buffer = QBuffer()
    buffer.setData(QByteArray(pcm))
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        return None
    qsink = QAudioSink(device, fmt)
    buffer.setParent(qsink)  # the buffer dies with the sink, after its backend, whatever the GC order
    return _QtSink(qsink, buffer, QAudio)


def _qt_post(fn):
    from PySide6.QtCore import QTimer
    QTimer.singleShot(0, fn)


class QtOutput:
    """The Player's adapter: source(job_id, index) -> bytes, on_done(job_id, index), on_error(job_id, index, Refused),
    on_active(job_id, index): the audio device started on that chunk (not proof that sound was heard)."""

    def __init__(self, source, on_done, on_error=None, factory=None, post=None, on_active=None):
        self._on_active = on_active
        self._source, self._on_done, self._on_error = source, on_done, on_error
        self._factory, self._post = factory or _qt_factory, post or _qt_post
        self._sink, self._playing, self._gen = None, None, 0

    def play(self, job_id, index):
        self.stop()
        try:
            data = self._source(job_id, index)
        except Exception:
            data = None
        pcm = check_wav(data)
        if isinstance(pcm, Refused):
            return self._refuse(job_id, index, pcm)
        try:
            sink = self._factory(pcm.rate, pcm.data)
        except Exception:  # ImportError (no QtMultimedia) or a device error
            sink = None
        if sink is None:
            return self._refuse(job_id, index, Refused("no_output"))
        gen = self._gen
        self._sink, self._playing = sink, (job_id, index)
        try:
            sink.start(lambda word: self._state(gen, word))
        except Exception:
            self.stop()
            return self._refuse(job_id, index, Refused("no_output"))
        return "playing"

    def stop(self):
        sink, self._sink, self._playing = self._sink, None, None
        self._gen += 1  # every event or posted refusal of an older generation is dropped
        if sink is not None:
            _call(sink.stop)
        return "stopped"

    def _state(self, gen, word):
        if gen != self._gen or self._playing is None:
            return  # late: stopped or replaced
        if word == "active" and self._on_active is not None:
            _call(self._on_active, *self._playing)
        if word not in ("idle", "error"):
            return  # still playing
        (job_id, index), sink = self._playing, self._sink
        self.stop()  # clear first: on_done plays the next chunk from inside this slot
        if word == "idle":
            _call(self._on_done, job_id, index)
        else:
            self._refuse(job_id, index, Refused("no_output"))
        _call(self._post, lambda: sink)  # hold the old sink until its own signal emission has returned

    def _refuse(self, job_id, index, refused):
        on_error, gen = self._on_error, self._gen
        if on_error is not None:
            _call(self._post, lambda: gen == self._gen and _call(on_error, job_id, index, refused))
        return refused
