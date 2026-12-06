"""TTSENGINE1: make_tts(home) builds the tts engine from the tts section of <home>/.jarvis/engines.json.

Temp homes and fakes only: no worker process starts (speak goes through an in-process worker), no network.
"""
import ast
import importlib.util
import io
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import engine_conf, engine_proc, tts_engine
from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, deep_json, each
from tests.test_engine_proc import NETWORK, top_imports

ROOT = Path(__file__).resolve().parents[1]
BIN, EXE = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")


def _worker():
    spec = importlib.util.spec_from_file_location("ttsengine_worker", ROOT / "dev" / "engines" / "tts_worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


W = _worker()


class _Home(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)  # long names: an 8.3 TEMP would be refused
        self.home = os.path.join(self.root, "home")
        os.makedirs(os.path.join(self.home, ".jarvis"))
        self.venv = os.path.join(self.root, "venv")
        os.makedirs(os.path.join(self.venv, BIN))
        self.python = os.path.join(self.venv, BIN, EXE)
        self.script = os.path.join(self.root, "tts_worker.py")
        self.model = os.path.join(self.root, "model")
        os.makedirs(self.model)
        for name in (self.python, self.script):
            Path(name).write_bytes(b"")
        self.config = os.path.join(self.home, ".jarvis", "engines.json")

    def tts(self, **changes):
        section = {"python": self.python, "script": self.script, "model_dir": self.model, "voice": "nl"}
        section.update(changes)
        return {k: v for k, v in section.items() if v is not None}

    def write(self, data):
        Path(self.config).write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode("utf-8"))

    def make(self, home=None):
        """make_tts with engine_proc.tts recorded (the real one still runs: it builds, it starts nothing)."""
        with mock.patch.object(tts_engine.engine_proc, "tts", wraps=engine_proc.tts) as built:
            got = tts_engine.make_tts(self.home if home is None else home)
        return got, built


class TtsEngineConfigTests(_Home):
    def test_no_file_or_no_tts_section_is_no_engine(self):
        got, built = self.make()
        self.assertEqual(got, (None, "no_engine"))
        self.write({"stt": {"python": self.python, "script": self.script, "model_dir": self.model}})
        got, built = self.make()
        self.assertEqual(got, (None, "no_engine"))
        built.assert_not_called()

    def test_a_relative_path_is_no_engine(self):
        for key in ("python", "script", "model_dir"):
            with self.subTest(key=key):
                self.write({"tts": self.tts(**{key: "relative\\x"})})
                got, built = self.make()
                self.assertEqual(got, (None, "no_engine relative_path"))
                built.assert_not_called()

    def test_a_bad_voice_is_refused(self):
        for voice, reason in (("../x", "bad_value"), ("a/b", "bad_value"), ("", "bad_value"),
                              ("a" * 65, "bad_value"), (1, "wrong_type"), (None, "missing_key")):
            with self.subTest(voice=voice):
                self.write({"tts": self.tts(voice=voice)})
                self.assertEqual(self.make()[0], (None, "no_engine " + reason))

    def test_a_broken_file_is_no_engine_and_never_raises(self):
        for raw, reason in ((b"{", "malformed"), (b"\xef\xbb\xbf{}", "malformed"), (b"\xff", "not_utf8"),
                            (b'{"tts": NaN}', "malformed"), (b"[]", "wrong_type"),
                            (b'{"x": 1}', "unknown_key"), (deep_json(10000).encode(), "malformed"),
                            (b" " * (engine_conf.MAX_FILE_BYTES + 1), "too_large")):
            with self.subTest(raw=raw[:20]):
                self.write(raw)
                self.assertEqual(self.make()[0], (None, "no_engine " + reason))

        def check(text):
            self.write(text.encode("utf-8", "surrogatepass"))
            got, reason = self.make()[0]
            self.assertIsNone(got)
            self.assertTrue(reason == "no_engine" or reason.startswith("no_engine "), reason)

        each(self, HOSTILE_JSON, check)

    def test_hostile_path_parts_give_an_engine_only_for_a_real_folder_and_bad_homes_none(self):
        def check(part):
            model = os.path.join(self.root, part)
            self.write({"tts": self.tts(model_dir=model)})
            got, reason = self.make()[0]
            if got is None:  # refused: a short code, never the path
                self.assertTrue(reason.startswith("no_engine"), reason)
                self.assertNotIn(self.root, reason)
            else:  # e.g. "\\" joins to the drive root: an existing absolute folder is a valid model_dir
                self.assertEqual(reason, "")
                self.assertTrue(os.path.isdir(model) and not os.path.islink(model), model)
                self.assertEqual(got.engine._argv[2:6], ["--adapter", "piper", "--model-dir", model])

        each(self, HOSTILE_PATH_PARTS, check)
        for home, reason in (("relative", "bad_path"), ("", "bad_path"), ("a\x00b", "bad_path"),
                             (7, "error"), (object(), "error")):
            with self.subTest(home=home):
                self.assertEqual(self.make(home)[0], (None, "no_engine " + reason))


class TtsEngineBuildTests(_Home):
    def test_a_valid_section_builds_the_engine_with_the_worker_args_and_the_tts_timeout(self):
        self.write({"tts": self.tts()})
        (got, reason), built = self.make()
        self.assertEqual(reason, "")
        self.assertIsInstance(got, engine_proc.Tts)  # built lazily: no process yet
        self.assertIsNone(got.engine._proc)
        args = ("--adapter", "piper", "--model-dir", self.model, "--voice", "nl")
        self.assertEqual(built.call_args_list, [mock.call(self.venv, self.script, args=args,
                                                          timeout=engine_proc.TIMEOUTS["tts"])])
        self.assertEqual(engine_proc.TIMEOUTS["tts"], 20.0)
        self.assertEqual(got.engine._argv[2:], list(args))

    def test_the_worker_accepts_the_args_it_is_given(self):
        self.write({"tts": self.tts(voice="a_b.c-1")})
        (got, _), _ = self.make()
        self.assertEqual(W.main(got.engine._argv[2:], io.BytesIO(), io.BytesIO()), 0)

    def test_speak_returns_wav_bytes_through_the_frame_contract(self):
        self.write({"tts": self.tts()})
        (got, _), _ = self.make()

        def call(engine, kind, body):  # the real worker loop, in-process, with its fake adapter
            out = io.BytesIO()
            self.assertEqual(W.serve(io.BytesIO(struct.pack(">I", len(body)) + body), out,
                                     W.fake_adapter(self.model, "nl")), 0)
            out.seek(0)
            state, raw = engine_proc.read_frame(out)
            self.assertEqual(state, "frame")
            return engine_proc.parse_reply(raw, kind)

        with mock.patch.object(engine_proc.Engine, "_call", call):
            wav = got.speak("Merhaba efendim")
            refused = got.speak("")
        self.assertIs(type(wav), bytes)
        self.assertEqual(wav[:4] + wav[8:12], b"RIFFWAVE")
        self.assertTrue(W.is_pcm16_mono(wav))
        self.assertEqual(refused.reason, "bad_input")

    def test_an_engine_proc_refusal_is_a_short_code_without_its_detail(self):
        self.write({"tts": self.tts()})
        for refused, reason in ((engine_proc.Refused("no_engine", detail=self.root), "no_engine no_engine"),
                                (engine_proc.Refused(self.root, detail=self.root), "no_engine refused"),
                                (engine_proc.Refused("x" * 33), "no_engine refused"),
                                (engine_proc.Refused(None), "no_engine refused")):
            with self.subTest(reason=reason), mock.patch.object(tts_engine.engine_proc, "tts",
                                                                 return_value=refused):
                self.assertEqual(tts_engine.make_tts(self.home), (None, reason))
        os.remove(self.script)  # the real build refuses a script gone after the section was read
        with mock.patch.object(engine_conf, "_stt", return_value=((self.venv, self.script, self.model), "")):
            self.assertEqual(tts_engine.make_tts(self.home), (None, "no_engine no_engine"))

    def test_a_raising_dependency_is_no_engine_error(self):
        for target in ("load", "engines_path"):
            with self.subTest(target=target), mock.patch.object(engine_conf, target, side_effect=RuntimeError):
                self.assertEqual(tts_engine.make_tts(self.home), (None, "no_engine error"))
        self.write({"tts": self.tts()})
        with mock.patch.object(tts_engine.engine_proc, "tts", side_effect=MemoryError):
            self.assertEqual(tts_engine.make_tts(self.home), (None, "no_engine error"))


class TtsEngineStaticTests(unittest.TestCase):
    SOURCE = Path(tts_engine.__file__).read_text(encoding="utf-8")

    def test_imports_only_the_conf_and_proc_modules_and_no_network(self):
        names = set()
        for node in ast.walk(ast.parse(self.SOURCE)):
            if isinstance(node, ast.Import):
                names |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
        self.assertEqual(names, {"jarvis.engine_conf", "jarvis.engine_proc"})
        self.assertFalse(top_imports(self.SOURCE) & NETWORK)
        self.assertNotIn("__import__", self.SOURCE)
        self.assertNotIn("importlib", self.SOURCE)

    def test_makes_no_speaker_or_service_host_and_names_no_worker_file(self):
        for token in ("Speaker", "service_host", "jarvis.face", "tts_worker", "subprocess", "open(",
                      "def " + "heartbeat", "project_" + "folders"):
            self.assertNotIn(token, self.SOURCE, token)


if __name__ == "__main__":
    unittest.main()
