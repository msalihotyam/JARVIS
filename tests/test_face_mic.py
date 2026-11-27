"""Microphone session tests with fake audio, a controllable deadline and a private talk tree."""
import io
from pathlib import Path
import stat
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from jarvis.face import mic
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, each


class FakeSource:
    format = (16000, 1, "s16le")

    def start(self, feed, on_error):
        self.feed = feed
        self.on_error = on_error
        self.running = True
        return True

    def stop(self):
        self.running = False


class MicSessionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "talk"
        self.spool = self.root / "mic"
        self.spool.mkdir(parents=True)
        self.source = FakeSource()
        self.now = 0
        self.timer = self.enterContext(patch.object(mic, "Timer")).return_value
        self.session = self.make_session()

    def make_session(self, **kwargs):
        options = {"talk_root": self.root, "temp_dir": self.spool, **kwargs}
        session = mic.MicSession(self.source, lambda: self.now, **options)
        self.addCleanup(session.close)
        return session

    def assert_wav(self, result, pcm):
        self.assertIsInstance(result, mic.Wav)
        self.assertEqual(result.seconds, len(pcm) / 32000)
        with wave.open(io.BytesIO(result.bytes)) as audio:
            self.assertEqual((audio.getframerate(), audio.getnchannels(), audio.getsampwidth()),
                             (16000, 1, 2))
            self.assertEqual(audio.getnframes(), len(pcm) // 2)
            self.assertEqual(audio.readframes(audio.getnframes()), pcm)

    def test_toggle_hands_over_one_wav_and_deletes_spool(self):
        self.assertEqual(self.session.state, "idle")
        self.assertEqual(self.session.levels(4), [])
        self.assertIsNone(self.session.start())
        self.assertEqual(self.session.state, "recording")
        self.assertEqual(len(list(self.spool.glob("mic-*/capture.wav"))), 1)
        pcm = b"\x01\x00" * 4800
        self.source.feed(pcm)
        self.assert_wav(self.session.stop(), pcm)
        self.assertEqual(self.session.state, "done")
        self.assertFalse(self.source.running)
        self.timer.cancel.assert_called_once()
        self.assertEqual(list(self.spool.iterdir()), [])
        self.assertEqual(self.session.levels(4), [])
        self.assertIsInstance(self.session.stop(), mic.Refusal)

    def test_levels_use_frame_windows_decay_and_ignore_non_pcm(self):
        self.session.start()
        self.source.feed(bytes(1600))
        self.source.feed(b"\x00\x80" * 799)
        self.assertEqual(self.session.levels(4), [0.0])
        self.source.feed(b"\x00\x80" * 801)
        self.source.feed(float("nan"))
        self.source.feed([float("nan")] * 800)
        self.source.feed(bytes(1600))
        levels = self.session.levels(4)
        self.assertEqual(levels[0], 0)
        self.assertTrue(0 < levels[1] < levels[2] <= 1)
        self.assertTrue(0 <= levels[3] < levels[2])
        self.assertEqual(self.session.levels(2), levels[-2:])
        for n in HOSTILE_NUMBERS:
            with self.subTest(n=n):
                expected = levels if type(n) is int and n > 0 else []
                self.assertEqual(self.session.levels(n), expected)
        self.assertEqual(self.session.state, "recording")

    def test_bad_chunks_and_callbacks_outside_recording_add_no_audio(self):
        pcm = b"\x20\x00" * 4800
        self.session.feed(pcm)
        self.session.start()
        for bad in (b"\x01", "pcm", None, bytes(mic.MAX_CHUNK_BYTES + 2), float("nan")):
            with self.subTest(kind=type(bad)):
                self.session.feed(bad)
        self.source.feed(pcm)
        self.assert_wav(self.session.stop(), pcm)
        self.source.feed(pcm)
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_deadline_stops_without_callbacks_and_preserves_audio(self):
        with patch.object(mic, "Timer") as timer:
            self.session.start()
            delay, expire = timer.call_args.args
            self.assertEqual(delay, 1800)
            self.assertEqual(expire, self.session._expire)
            timer.return_value.start.assert_called_once_with()
            self.assertIs(timer.return_value.daemon, True)
            pcm = bytes(9600) + b"\x20\x00" * 800 + bytes(9600)
            self.source.feed(pcm)
            self.now = 1799
            self.source.feed(bytes(1600))
            self.assertEqual(self.session.state, "recording")
            self.now = 1800
            expire()
            self.assertEqual(self.session.state, "done")
            self.assertTrue(self.session.limit_reached)
            self.assertFalse(self.source.running)
            self.source.feed(bytes(1600))
            self.assert_wav(self.session.stop(), pcm + bytes(1600))
            self.assertEqual(list(self.spool.iterdir()), [])

    def test_pcm_cap_trims_chunk_without_large_fixture(self):
        with patch.object(mic, "_MAX_FRAMES", 4801):
            self.session.start()
            pcm = b"\x00\x80" * 6000
            self.source.feed(pcm)
            self.assertTrue(self.session.limit_reached)
            self.assertFalse(self.source.running)
            self.assert_wav(self.session.stop(), pcm[:9602])

    def test_late_callback_cannot_add_audio_before_timer_thread_runs(self):
        self.session.start()
        pcm = b"\x01\x00" * 4800
        self.source.feed(pcm)
        self.now = 1800
        self.source.feed(pcm)
        self.assertTrue(self.session.limit_reached)
        self.assert_wav(self.session.stop(), pcm)

    def test_cancel_close_and_source_error_delete_spool(self):
        for finish in ("cancel", "close", "source_error"):
            with self.subTest(finish=finish):
                session = self.make_session()
                session.start()
                self.source.feed(b"\x01\x00" * 4800)
                if finish == "source_error":
                    try:
                        raise OSError("capture interrupted")
                    except OSError as error:
                        self.source.on_error(error)
                else:
                    getattr(session, finish)()
                self.assertEqual(session.state, "done")
                self.assertFalse(self.source.running)
                self.assertEqual(list(self.spool.iterdir()), [])
                result = session.stop()
                self.assertIsInstance(result, mic.Refusal)
                if finish == "source_error":
                    self.assertEqual(result.reason, "source_error")

    def test_device_and_empty_audio_refusals(self):
        for pcm, reason in ((b"", "empty"), (b"\x01\x00" * 4799, "empty"), (bytes(9600), "all_zero")):
            with self.subTest(reason=reason, size=len(pcm)):
                session = self.make_session()
                session.start()
                self.source.feed(pcm)
                self.assertEqual(session.stop(), mic.Refusal(reason))
                self.assertEqual(list(self.spool.iterdir()), [])
        with patch.object(self.source, "start", return_value=False):
            self.assertEqual(self.make_session().start(), mic.Refusal("no_device"))
        with patch.object(self.source, "start", side_effect=OSError("source failed")):
            self.assertEqual(self.make_session().start(), mic.Refusal("source_error"))
        with patch.object(self.source, "stop", side_effect=OSError("source interrupted")):
            session = self.make_session()
            session.start()
            self.source.feed(b"\x01\x00" * 4800)
            self.assertEqual(session.stop(), mic.Refusal("source_error"))
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_non_pcm_formats_are_refused_before_starting_source(self):
        for fmt in ((48000, 1, "s16le"), (16000, 2, "s16le"), (16000, 1, "s24le"), (16000, 1, "f32le")):
            with self.subTest(format=fmt), patch.object(self.source, "start") as start:
                self.source.format = fmt
                self.assertEqual(self.make_session().start(), mic.Refusal("unsupported_format"))
                start.assert_not_called()
                self.assertEqual(list(self.spool.iterdir()), [])

    def test_startup_failure_after_synchronous_pcm_discards_spool(self):
        stop = self.enterContext(patch.object(self.source, "stop"))

        def start(feed, on_error):
            feed(b"\x01\x00" * 4800)
            on_error()
            stop.assert_not_called()

        with patch.object(self.source, "start", side_effect=start):
            self.assertEqual(self.session.start(), mic.Refusal("source_error"))
        stop.assert_called_once()
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_external_and_special_paths_are_refused_before_spooling(self):
        outside = self.root.with_name("talk-other")
        outside.mkdir()
        parts = ("PROGRA~1", "x:stream", "NUL.png", "LPT9", "DATA", ".Jarvis", "..", "a.")
        self.assertTrue(set(parts) <= set(HOSTILE_PATH_PARTS))
        parts += ("CLAUDE~1", "x::$DATA", "con", "Aux.txt", "COM¹", "a ", "data", "a<b", "a|b", "a?b", "a*b", 'a"b',
                  "DATA/mic", ".jarvis/mic")
        paths = [str(self.root) + "/" + p for p in parts]
        paths += [outside, self.root, r"\\host\share\talk\mic", r"\\?\C:\talk\mic"]
        # Every ancestor looks like a plain directory, so only the syntactic guard can refuse.
        plain = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0)
        with patch.object(mic, "TemporaryDirectory") as spool, patch.object(mic.os, "lstat", return_value=plain):
            each(self, paths, lambda p: self.assertEqual(self.make_session(temp_dir=p).start(),
                                                        mic.Refusal("bad_temp_dir")))
            spool.assert_not_called()

    def test_link_or_reparse_ancestor_is_refused(self):
        real_lstat = mic.os.lstat
        for info in (SimpleNamespace(st_mode=stat.S_IFLNK),
                     SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            def lstat(path):
                return info if Path(path) == self.root else real_lstat(path)

            with patch.object(mic.os, "lstat", side_effect=lstat):
                self.assertEqual(self.make_session().start(), mic.Refusal("bad_temp_dir"))
            self.assertEqual(list(self.spool.iterdir()), [])

    def test_later_stop_retries_failed_spool_cleanup(self):
        self.session.start()
        self.source.feed(b"\x01\x00" * 4800)
        with patch.object(self.session._scratch, "cleanup", side_effect=OSError("locked")):
            self.assertEqual(self.session.cancel(), mic.Refusal("spool_error"))
        self.assertNotEqual(list(self.spool.iterdir()), [])
        self.assertEqual(self.session.stop(), mic.Refusal("spool_error"))
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_failed_source_stop_is_retried_on_close(self):
        with patch.object(self.source, "stop", side_effect=[OSError("busy"), OSError("busy"), None]) as stop:
            self.session.start()
            self.source.feed(b"\x01\x00" * 4800)
            self.assertEqual(self.session.stop(), mic.Refusal("source_error"))
            self.assertEqual(stop.call_count, 1)
            self.assertEqual(self.session.stop(), mic.Refusal("source_error"))
            self.assertEqual(stop.call_count, 2)
            self.assertEqual(self.session.close(), mic.Refusal("source_error"))
            self.assertEqual(stop.call_count, 3)
            self.session.close()
            self.assertEqual(stop.call_count, 3)
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_float_nan_payload_is_rejected_by_format(self):
        self.source.format = (16000, 1, "f32le")
        self.assertEqual(self.session.start(), mic.Refusal("unsupported_format"))
        self.session.feed(struct.pack("<f", float("nan")))
        self.assertEqual(self.session.levels(5), [])
