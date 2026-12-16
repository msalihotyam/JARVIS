"""QtMultimedia microphone source for MicSession; tests inject the factory.

A factory returns None (no input device) or (audio, format): audio has
start() -> io device in pull mode, stop(), error() and a stateChanged signal;
format is the (rate, channels, encoding) tuple MicSession checks.
"""

from dataclasses import dataclass


_PCM = (16000, 1, "s16le")  # MicSession's PCM format: rate, channels, signed little-endian
_ENCODINGS = {"UInt8": "u8", "Int16": "s16le", "Int32": "s32le", "Float": "f32le"}


@dataclass(frozen=True)
class Refused:
    reason: str


def _qt_factory():
    from PySide6.QtMultimedia import QAudioFormat, QAudioSource, QMediaDevices

    device = QMediaDevices.defaultAudioInput()
    if device.isNull():
        return None
    fmt = QAudioFormat()
    fmt.setSampleRate(_PCM[0])
    fmt.setChannelCount(_PCM[1])
    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    if not device.isFormatSupported(fmt):
        fmt = device.preferredFormat()  # reported as is; MicSession refuses it, nothing resamples here
    name = fmt.sampleFormat().name
    return QAudioSource(device, fmt), (fmt.sampleRate(), fmt.channelCount(), _ENCODINGS.get(name, name))


def _call(on_error, refused):
    try:
        on_error(refused)
    except Exception:  # nosec B110 - a failing callback must not escape the Qt event loop
        pass


def _on_owner_thread(obj, fn):
    """Run fn now on obj's Qt thread, else queue it there without waiting (MicSession's timer calls stop)."""
    owner = getattr(obj, "thread", None)
    if owner is None:  # not a QObject: no thread affinity
        return fn()
    try:
        from PySide6.QtCore import QThread, QTimer

        if QThread.currentThread() == owner():
            return fn()
        QTimer.singleShot(0, obj, fn)  # dropped by Qt if obj is destroyed first
    except Exception:  # nosec B110 - obj already deleted: nothing left to release
        pass


class QtSource:
    """MicSession source: `format`, `start(feed, on_error)`, `stop()`, `close()`."""

    def __init__(self, factory=None):
        self._factory = factory or _qt_factory
        self._audio = self._io = self._feed = self._on_error = None
        self._format = self._refused = None

    def _open(self):
        if self._audio is None and self._refused is None:
            try:
                made = self._factory()
                if made is None:
                    self._refused = Refused("no_device")
                else:
                    self._audio, self._format = made
                    if self._audio is None:
                        raise ValueError("no audio source")
            except ImportError:
                self._audio, self._refused = None, Refused("no_qtmultimedia")
            except Exception:
                self._audio, self._refused = None, Refused("device_error")
        return self._refused

    @property
    def format(self):
        # A refusal reports the requested format so MicSession reaches start, which hands the refusal over.
        return _PCM if self._open() else self._format

    def start(self, feed, on_error):
        if self._io is not None:
            return None  # already running: no second device
        refused = self._open()
        if refused is None:
            try:
                self._feed, self._on_error = feed, on_error
                self._io = self._audio.start()
                self._io.readyRead.connect(self._read)
                self._audio.stateChanged.connect(self._changed)
            except Exception:
                refused = Refused("device_error")
        if refused is None and not self._healthy():
            refused = Refused("device_error")
        if refused is not None:
            self.stop()
            _call(on_error, refused)
        return refused

    def _healthy(self):
        try:
            return self._audio.error().name == "NoError"
        except Exception:
            return False

    def _read(self):
        io, feed = self._io, self._feed
        if io is None:
            return
        try:
            feed(io.readAll().data())  # nothing touches self after feed: MicSession may stop re-entrantly
        except Exception:
            self._fail()

    def _changed(self):  # no parameter: PySide6 then never converts the QAudio::State argument
        if self._io is not None and not self._healthy():
            self._fail()

    def _fail(self):
        on_error = self._on_error
        self.stop()
        _call(on_error, Refused("device_error"))

    def stop(self):
        audio, io = self._audio, self._io
        # Cleared at once on any thread, so a late readyRead/stateChanged feeds and reports nothing.
        self._audio = self._io = self._feed = self._on_error = self._format = self._refused = None
        if audio is None:
            return

        def release():
            # Disconnect first: QAudioSource.stop emits stateChanged synchronously.
            for signal, slot in ((getattr(io, "readyRead", None), self._read),
                                 (getattr(audio, "stateChanged", None), self._changed)):
                try:
                    signal.disconnect(slot)
                except Exception:  # nosec B110 - never connected, or already gone
                    pass
            try:
                audio.stop()
            except Exception:  # nosec B110 - releasing is best effort and must not raise
                pass
        _on_owner_thread(audio, release)

    close = stop
