import ast
import inspect
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import shiboken6
from PySide6.QtCore import SIGNAL, QCoreApplication, QObject, Signal

from jarvis.face import mic, mic_qt
from jarvis.face.mic_qt import QtSource, Refused
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each


SOURCE = Path(mic_qt.__file__)


class FakeSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)

    def emit(self, *args):
        for slot in list(self.slots):  # like Qt: a slot taking fewer parameters gets the leading args only
            params = inspect.signature(slot).parameters.values()
            slot(*(args if any(p.kind is p.VAR_POSITIONAL for p in params) else args[:len(params)]))


class FakeIO:
    def __init__(self):
        self.readyRead = FakeSignal()
        self.pending = b""

    def readAll(self):
        data, self.pending = self.pending, b""
        return SimpleNamespace(data=lambda: data)


class FakeAudio:
    def __init__(self, error="NoError"):
        self.io = FakeIO()
        self.stateChanged = FakeSignal()
        self.error_name = error
        self.started = self.stopped = 0

    def start(self):
        self.started += 1
        return self.io

    def stop(self):
        self.stopped += 1
        self.stateChanged.emit("StoppedState")  # Qt emits synchronously from stop

    def error(self):
        return SimpleNamespace(name=self.error_name)

    def push(self, chunk):
        self.io.pending = chunk
        self.io.readyRead.emit()


class Harness:
    def __init__(self, made="audio", fmt=mic.PCM_FORMAT, error="NoError"):
        self.audios, self.calls, self.made, self.fmt, self.error = [], 0, made, fmt, error

    def factory(self):
        self.calls += 1
        if isinstance(self.made, BaseException):
            raise self.made
        if self.made != "audio":
            return self.made
        self.audios.append(FakeAudio(self.error))
        return self.audios[-1], self.fmt


class QtSourceTests(unittest.TestCase):
    def setUp(self):
        self.threads = threading.active_count()
        self.harness = Harness()
        self.chunks, self.errors = [], []

    def tearDown(self):
        self.assertEqual(threading.active_count(), self.threads)  # no thread left running

    def started(self, harness=None):
        source = QtSource((harness or self.harness).factory)
        self.addCleanup(source.close)
        return source, source.start(self.chunks.append, self.errors.append)

    def test_format_matches_mic_session_and_chunks_pass_unchanged_in_order(self):
        self.assertEqual(mic_qt._PCM, mic.PCM_FORMAT)
        source, result = self.started()
        self.assertIsNone(result)
        self.assertEqual(source.format, mic.PCM_FORMAT)
        chunks = [b"", b"x", b"abc", bytes(1 << 20)]  # the 1 MB chunk lives in memory only
        for chunk in chunks:
            self.harness.audios[0].push(chunk)
        self.assertEqual(self.chunks, chunks)
        self.assertEqual(self.errors, [])

    def test_hostile_bytes_are_forwarded_as_is(self):
        source, _ = self.started()
        values = [text.encode("utf-8", "surrogatepass") for text in HOSTILE_TEXT if isinstance(text, str)]
        each(self, values, self.harness.audios[0].push)
        self.assertEqual(self.chunks, values)

    def test_factory_failures_refuse_through_on_error_and_never_raise(self):
        cases = [(None, "no_device"), (RuntimeError("boom"), "device_error"), (ImportError("qt"), "no_qtmultimedia"),
                 ((None, mic.PCM_FORMAT), "device_error"), (5, "device_error"), (("a", "b", "c"), "device_error"),
                 (KeyError("k"), "device_error")] + [(n, "device_error") for n in HOSTILE_NUMBERS if n is not None]

        def check(case):
            made, reason = case
            self.errors.clear()
            source, result = self.started(Harness(made))
            self.assertEqual(result, Refused(reason))
            self.assertEqual(self.errors, [Refused(reason)])
            self.assertEqual(source.format, mic.PCM_FORMAT)  # MicSession still reaches start
            source.close()
        each(self, cases, check)

    def test_error_at_start_or_mid_stream_refuses_and_releases(self):
        source, result = self.started(Harness(error="OpenError"))
        self.assertEqual(result, Refused("device_error"))
        self.errors.clear()
        source, result = self.started()
        audio = self.harness.audios[0]
        audio.push(b"ab")
        audio.error_name = "IOError"
        audio.stateChanged.emit("StoppedState")
        self.assertEqual(self.errors, [Refused("device_error")])
        self.assertEqual(audio.stopped, 1)
        self.assertEqual((audio.io.readyRead.slots, audio.stateChanged.slots), ([], []))
        audio.push(b"cd")  # a late chunk after release goes nowhere
        self.assertEqual(self.chunks, [b"ab"])

    def test_state_slot_takes_no_argument_and_reads_the_error_itself(self):  # QAUDIOSLOT1 (a)
        def boom():
            raise RuntimeError("backend gone")
        for error, expected in (("NoError", []), ("IOError", [Refused("device_error")]), (boom, [Refused("device_error")])):
            with self.subTest(error=error):
                self.errors.clear()
                harness = Harness()
                self.started(harness)
                audio = harness.audios[0]
                (slot,) = audio.stateChanged.slots
                self.assertEqual(list(inspect.signature(slot).parameters), [])  # PySide never converts QAudio::State
                if callable(error):
                    audio.error = error  # error() raising is unhealthy
                else:
                    audio.error_name = error
                slot()
                self.assertEqual(self.errors, expected)
                self.assertEqual(audio.stopped, len(expected))

    def test_late_state_change_after_stop_changes_nothing(self):  # QAUDIOSLOT1 (c)
        source, _ = self.started()
        audio = self.harness.audios[0]
        (slot,) = audio.stateChanged.slots
        source.stop()
        audio.error_name = "IOError"
        slot()
        audio.push(b"late")
        self.assertEqual((self.chunks, self.errors, audio.stopped), ([], [], 1))

    def test_feed_raising_releases_the_device(self):
        source = QtSource(self.harness.factory)
        source.start(lambda chunk: 1 / 0, self.errors.append)
        self.harness.audios[0].push(b"ab")
        self.assertEqual((self.errors, self.harness.audios[0].stopped), ([Refused("device_error")], 1))

    def test_start_twice_stop_before_start_and_close_twice_use_at_most_one_device(self):
        source = QtSource(self.harness.factory)
        source.stop()
        source.close()
        self.assertEqual(self.harness.calls, 0)
        self.assertIsNone(source.start(self.chunks.append, self.errors.append))
        self.assertIsNone(source.start(self.chunks.append, self.errors.append))
        self.assertEqual((self.harness.calls, self.harness.audios[0].started), (1, 1))
        source.close()
        source.close()
        self.assertEqual(self.harness.audios[0].stopped, 1)

    def test_mic_session_records_from_the_source_and_refuses_a_bad_device(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "talk"
        (root / "mic").mkdir(parents=True)
        self.enterContext(patch.object(mic, "Timer"))

        def session(harness):
            return mic.MicSession(QtSource(harness.factory), lambda: 0, talk_root=root, temp_dir=root / "mic")
        live = session(self.harness)
        self.assertIsNone(live.start())
        self.harness.audios[0].push(b"\x01\x00" * 8000)
        self.assertIsInstance(live.stop(), mic.Wav)
        self.assertEqual(self.harness.audios[0].stopped, 1)
        for harness, reason in ((Harness(None), "source_error"), (Harness(error="OpenError"), "source_error"),
                                (Harness(fmt=(48000, 2, "f32le")), "unsupported_format")):
            with self.subTest(reason=reason):
                self.assertEqual(session(harness).start(), mic.Refusal(reason))
                self.assertTrue(all(a.started == 0 or a.stopped == 1 for a in harness.audios))


class QtIO(QObject):
    readyRead = Signal()

    def __init__(self):
        super().__init__()
        self.pending = b""

    readAll = FakeIO.readAll


class QtAudio(QObject):
    """A real QObject, so QtSource sees thread affinity; stop records the thread it runs on."""

    stateChanged = Signal(object)

    def __init__(self):
        super().__init__()
        self.io, self.stopped_on = QtIO(), []

    def start(self):
        return self.io

    def stop(self):
        self.stopped_on.append(threading.get_ident())
        self.stateChanged.emit("StoppedState")

    def error(self):
        return SimpleNamespace(name="NoError")

    push = FakeAudio.push


class OffThreadStopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtGui import QGuiApplication

        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def setUp(self):
        self.threads = threading.active_count()
        self.audios, self.chunks, self.errors = [], [], []

    def tearDown(self):
        self.assertEqual(threading.active_count(), self.threads)

    def factory(self):
        self.audios.append(QtAudio())
        return self.audios[-1], mic.PCM_FORMAT

    def started(self):
        source = QtSource(self.factory)
        self.assertIsNone(source.start(self.chunks.append, self.errors.append))
        return source, self.audios[-1]

    def pump(self):
        QCoreApplication.sendPostedEvents()
        QCoreApplication.processEvents()

    def connected(self, audio):
        return (audio.io.receivers(SIGNAL("readyRead()")), audio.receivers(SIGNAL("stateChanged(PyObject)")))

    def test_stop_from_another_thread_queues_the_release_onto_the_owner_thread(self):
        for name in ("stop", "close"):  # MicSession's limit Timer calls stop
            with self.subTest(name=name):
                source, audio = self.started()
                audio.push(b"a")
                self.assertEqual(self.connected(audio), (1, 1))
                worker = threading.Thread(target=getattr(source, name))
                worker.start()
                worker.join()
                self.assertEqual(audio.stopped_on, [])  # nothing touched the device off its thread
                audio.push(b"late")  # between stop and the queued release
                audio.stateChanged.emit("StoppedState")
                self.pump()
                self.assertEqual(audio.stopped_on, [threading.get_ident()])
                self.assertEqual(self.connected(audio), (0, 0))
                source.stop()  # a second stop releases nothing more
                self.pump()
                audio.push(b"after")
                self.assertEqual(audio.stopped_on, [threading.get_ident()])
        self.assertEqual(self.chunks, [b"a", b"a"])
        self.assertEqual(self.errors, [])

    def test_stop_on_the_owner_thread_releases_at_once(self):
        source, audio = self.started()
        source.stop()
        self.assertEqual(audio.stopped_on, [threading.get_ident()])
        self.assertEqual(self.connected(audio), (0, 0))
        audio.push(b"x")
        self.assertEqual((self.chunks, self.errors), ([], []))

    def real_audio_rows(self):  # QAUDIOSLOT1FIXCI: returns the classes whose device rows had no real device
        # Constructed only, never started (no audio is recorded or played); a missing device still constructs.
        from PySide6.QtMultimedia import QAudio, QAudioSink, QAudioSource, QMediaDevices

        from jarvis.face import speak_out_qt

        no_device = []
        for cls, device, present in ((QAudioSink, QMediaDevices.defaultAudioOutput(), QMediaDevices.audioOutputs()),
                                     (QAudioSource, QMediaDevices.defaultAudioInput(), QMediaDevices.audioInputs())):
            with self.subTest(cls=cls.__name__):
                audio, calls = cls(device, device.preferredFormat()), []
                try:
                    def slot():
                        calls.append("called")
                    audio.stateChanged.connect(slot)  # no TypeError
                    audio.stateChanged.emit(QAudio.State.IdleState)
                    self.pump()
                    self.assertEqual(calls, ["called"])
                    audio.stateChanged.disconnect(slot)
                    if device.isNull() or device not in present:  # a CI runner has no audio endpoint: its sink errors
                        no_device.append(cls.__name__)
                        continue
                    if cls is QAudioSink:  # state() returns QtAudio enums, the factory passes QAudio: match by name
                        sink, real = speak_out_qt._QtSink(audio, None, QAudio), type(audio.state())
                        self.assertEqual(sink._now(), "active")  # stopped, NoError
                        self.assertEqual(sink._word(real.IdleState), "idle")
                finally:
                    shiboken6.delete(audio)
        return no_device

    def test_real_audio_objects_deliver_state_changed_to_a_zero_parameter_callable(self):  # QAUDIOSLOT1 (b)
        self.real_audio_rows()  # device rows run only where a real default device exists

    def test_device_less_runner_still_checks_the_zero_parameter_callable(self):  # QAUDIOSLOT1FIXCI
        from PySide6.QtMultimedia import QAudioDevice, QMediaDevices

        # each means no endpoint: null default device (listed or not), a default device the lists do not contain
        null = QAudioDevice()
        for case, out, inp, listed in (("null", null, null, []), ("null listed", null, null, [null]),
                                       ("unlisted", QMediaDevices.defaultAudioOutput(),
                                        QMediaDevices.defaultAudioInput(), [])):
            with self.subTest(case=case), \
                    patch.object(QMediaDevices, "defaultAudioOutput", return_value=out), \
                    patch.object(QMediaDevices, "defaultAudioInput", return_value=inp), \
                    patch.object(QMediaDevices, "audioOutputs", return_value=listed), \
                    patch.object(QMediaDevices, "audioInputs", return_value=listed):
                self.assertEqual(self.real_audio_rows(), ["QAudioSink", "QAudioSource"])

    def test_deleted_object_is_not_released_and_stop_does_not_raise(self):
        for on_thread in (True, False):
            with self.subTest(on_thread=on_thread):
                source, audio = self.started()
                shiboken6.delete(audio)
                if on_thread:
                    source.stop()
                else:
                    worker = threading.Thread(target=source.stop)
                    worker.start()
                    worker.join()
                self.pump()
                source.close()
        self.assertEqual((self.chunks, self.errors), ([], []))


class FakeFormat:
    class SampleFormat:
        Int16 = SimpleNamespace(name="Int16")

    def __init__(self, rate=0, channels=0, sample=None):
        self.rate, self.channels, self.sample = rate, channels, sample

    def setSampleRate(self, rate):
        self.rate = rate

    def setChannelCount(self, channels):
        self.channels = channels

    def setSampleFormat(self, sample):
        self.sample = sample

    def sampleRate(self):
        return self.rate

    def channelCount(self):
        return self.channels

    def sampleFormat(self):
        return self.sample


class DefaultFactoryTests(unittest.TestCase):
    def fake_qt(self, device):
        return SimpleNamespace(QAudioFormat=FakeFormat, QAudioSource=lambda dev, fmt: ("source", dev, fmt),
                               QMediaDevices=SimpleNamespace(defaultAudioInput=lambda: device))

    def device(self, null=False, supported=True):
        preferred = FakeFormat(48000, 2, SimpleNamespace(name="Float"))
        return SimpleNamespace(isNull=lambda: null, isFormatSupported=lambda fmt: supported,
                               preferredFormat=lambda: preferred)

    def test_asks_for_16k_mono_int16_and_reports_the_preferred_format_without_resampling(self):
        for supported, expected in ((True, mic.PCM_FORMAT), (False, (48000, 2, "f32le"))):
            with patch.dict(sys.modules, {"PySide6.QtMultimedia": self.fake_qt(self.device(supported=supported))}):
                audio, fmt = mic_qt._qt_factory()
            self.assertEqual(fmt, expected)
            self.assertEqual(audio[2].rate, expected[0])
        with patch.dict(sys.modules, {"PySide6.QtMultimedia": self.fake_qt(self.device(null=True))}):
            self.assertIsNone(mic_qt._qt_factory())

    def test_missing_qtmultimedia_refuses_only_at_start(self):
        with patch.dict(sys.modules, {"PySide6.QtMultimedia": None}):
            source = QtSource()
            errors = []
            self.assertEqual(source.start(errors.append, errors.append), Refused("no_qtmultimedia"))
            self.assertEqual(errors, [Refused("no_qtmultimedia")])


class StaticTests(unittest.TestCase):
    def test_qtmultimedia_is_lazy_and_there_is_no_network_process_env_or_file_write(self):
        text = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(text)
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertEqual([ast.unparse(n) for n in top], ["from dataclasses import dataclass"])
        lazy = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n not in top]
        self.assertEqual([n.module for n in lazy], ["PySide6.QtMultimedia", "PySide6.QtCore"])
        for word in ("socket", "urllib", "http", "subprocess", "environ", "getenv", r"\bopen\(", "write", "unlink",
                     "threading", "keyboard", r"jarvis\.face\.port", "wire", "heartbeat", "project_folders"):
            self.assertNotRegex(text, word)


if __name__ == "__main__":
    unittest.main()
