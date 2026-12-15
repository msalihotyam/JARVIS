"""STTCHECK1: dev/engines/stt_check.py checks the app's dictation engine once, by hand.

Fakes only: engine_proc.stt is patched (no process starts), every home and audio folder is a temp dir.
"""

import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import jarvis.engine_proc as engine_proc
from dev.engines import stt_check

TEXT = "merhaba gizli metin"


class FakeEngine:
    def __init__(self, tail=()):
        self.tail = list(tail)
        self.closed = 0

    def stderr_tail(self):
        return self.tail

    def close(self):
        self.closed += 1


class FakeStt:
    def __init__(self, result, tail=()):
        self.result, self.engine, self.paths, self.wav = result, FakeEngine(tail), [], None

    def __call__(self, path):
        self.paths.append(Path(path))
        with wave.open(str(path), "rb") as w:
            self.wav = (w.getnchannels(), w.getframerate(), w.getsampwidth(), w.getnframes())
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def write_wav(path, frames=10):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * frames)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.audio = self.root / "audio"
        self.home.mkdir()
        self.audio.mkdir()
        self.lines = []

    def run_check(self, fake=None, extra=()):
        argv = ["--home", str(self.home), *extra]
        if fake is None:
            return stt_check.main(argv, audio_dir=self.audio, out=self.lines.append)
        conf = {"stt": (("venv", "script.py", "model"), ""), "tts": ((), "")}
        self.stt_calls = []

        def build(*args, **kw):
            self.stt_calls.append((args, kw))
            return fake

        with mock.patch.object(stt_check.engine_conf, "load", return_value=conf) as load, \
                mock.patch.object(stt_check.engine_proc, "stt", side_effect=build):
            code = stt_check.main(argv, audio_dir=self.audio, out=self.lines.append)
        self.load_path = load.call_args.args[0]
        return code


class NoEngineTests(Base):
    def test_no_file(self):
        self.assertEqual(self.run_check(), 2)
        self.assertEqual(self.lines, ["STT CHECK: no_engine not_configured"])

    def test_malformed_file_reason_code(self):
        (self.home / ".jarvis").mkdir()
        (self.home / ".jarvis" / "engines.json").write_text("{nope", encoding="utf-8")
        self.assertEqual(self.run_check(), 2)
        self.assertEqual(self.lines, ["STT CHECK: no_engine malformed"])

    def test_refused_build(self):
        self.assertEqual(self.run_check(engine_proc.Refused("relative_path", r"C:\Users\Salih\x")), 2)
        self.assertEqual(self.lines, ["STT CHECK: no_engine relative_path"])


class ResultTests(Base):
    def test_ok_prints_count_not_text(self):
        src = self.root / "mine.wav"
        write_wav(src, 7)
        fake = FakeStt(TEXT, ["loaded"])
        self.assertEqual(self.run_check(fake, ["--wav", str(src)]), 0)
        self.assertEqual(self.lines, [f"STT CHECK: ok {len(TEXT)} chars", "loaded"])
        self.assertFalse(any("gizli" in line for line in self.lines))
        self.assertEqual(fake.wav, (1, 8000, 2, 7))
        self.assertEqual(fake.engine.closed, 1)
        self.assertEqual(Path(self.load_path), self.home / ".jarvis" / "engines.json")

    def test_same_engine_args_as_the_app(self):
        fake = FakeStt(TEXT)
        self.run_check(fake)
        (venv, script), kw = self.stt_calls[0]
        self.assertEqual((venv, script, kw["timeout"]), ("venv", "script.py", engine_proc.TIMEOUTS["stt"]))
        args = kw["args"]
        self.assertEqual(args[:4], ("--adapter", "faster_whisper", "--model-dir", "model"))
        spool = Path(args[5])
        self.assertEqual((args[4], spool.name, spool.parent.name), ("--spool-root", "stt", "talk"))
        self.assertEqual(fake.paths[0].parent, spool)  # the worker reads only under its spool root
        self.assertFalse(spool.exists())  # temp dir gone after the run

    def test_raising_engine(self):
        fake = FakeStt(RuntimeError(r"boom C:\Users\Salih"))
        self.assertEqual(self.run_check(fake), 1)
        self.assertEqual(self.lines, ["STT CHECK: failed RuntimeError"])
        self.assertEqual(fake.engine.closed, 1)

    def test_refused_reply(self):
        self.assertEqual(self.run_check(FakeStt(engine_proc.Refused("crashed", "timeout"))), 1)
        self.assertEqual(self.run_check(FakeStt(engine_proc.Refused("engine_down", r"C:\x y"))), 1)
        self.assertEqual(self.lines, ["STT CHECK: failed crashed/timeout", "STT CHECK: failed engine_down"])

    def test_top_level_error_is_one_line(self):
        with mock.patch.object(stt_check.engine_conf, "load", side_effect=ValueError("C:\\secret")):
            code = stt_check.main(["--home", str(self.home)], audio_dir=self.audio, out=self.lines.append)
        self.assertEqual((code, self.lines), (1, ["STT CHECK: failed ValueError"]))


class WavTests(Base):
    def test_tone_when_no_wav(self):
        fake = FakeStt("")
        self.assertEqual(self.run_check(fake), 0)
        self.assertEqual(fake.wav, (1, 16000, 2, 16000))

    def test_first_bench_wav(self):
        write_wav(self.audio / "b.wav", 5)
        write_wav(self.audio / "a.wav", 3)
        fake = FakeStt("x")
        self.run_check(fake)
        self.assertEqual(fake.wav, (1, 8000, 2, 3))


class RedactTests(Base):
    def test_paths_and_user_redacted_and_capped(self):
        home = str(self.home)
        tail = [r"File C:\Users\Salih\venv\lib\x.py, line 3", r"open \\server\share\models\m.bin failed",
                f"cache at {home}\\m", f"cache at {home.replace(os.sep, '/')}/m", "user salih denied",
                "d:/models/x ok", "plain"] + ["z" * 300] * 50
        with mock.patch.dict(os.environ, {"USERNAME": "Salih"}):
            self.assertEqual(self.run_check(FakeStt("x", tail)), 0)
            shown = self.lines[1:]
            self.assertEqual(len(shown), 40)
            self.assertTrue(all(len(line) <= 200 for line in shown))
            self.run_check(FakeStt("x", tail[:7]))
        shown = self.lines[42:]
        self.assertEqual(shown[:2], ["File <path> line 3", "open <path> failed"])
        self.assertEqual(shown[2:], ["cache at <path>\\m", "cache at <path>/m", "user <path> denied",
                                     "<path> ok", "plain"])

    def test_user_name_redacted(self):
        with mock.patch.dict(os.environ, {"USERNAME": "Salih"}):
            self.assertEqual(stt_check.redact("user salih denied", r"C:\Users\Salih"), "user <path> denied")
            self.assertEqual(stt_check.redact(r"C:\Users\Salih\a b", r"C:\Users\Salih"), "<path>\\a b")


if __name__ == "__main__":
    unittest.main()
