import ast
import importlib.util
import io
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import wave
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from dev.tts_bench import bench
from tests.adversarial import HOSTILE_TEXT, each

SOURCE = Path(bench.__file__).with_name("piper_run.py")
RATE = 22050
_ids = itertools.count()


class FakeVoice:
    """Stands in for piper.PiperVoice; records what the wrapper asked for."""

    loads = []
    texts = []
    channels, width = 1, 2
    fail = False

    @classmethod
    def load(cls, model_path, config_path=None):
        if cls.fail:
            raise RuntimeError("bad model")
        cls.loads.append((model_path, config_path))
        return cls()

    def synthesize_wav(self, text, wav_file):
        type(self).texts.append(text)
        wav_file.setnchannels(self.channels)
        wav_file.setsampwidth(self.width)
        wav_file.setframerate(RATE)
        wav_file.writeframes(b"\x01" * (self.channels * self.width * 10 * len(text)))


def fake_piper(**overrides):
    voice = type("PiperVoice", (FakeVoice,), {"loads": [], "texts": [], **overrides})
    module = types.ModuleType("piper")
    module.PiperVoice = voice
    return module


class WrapperCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name) / "voice"
        self.folder.mkdir()
        shutil.copyfile(SOURCE, self.folder / "run.py")  # copied unchanged, as Salih's block does
        self.add_voice("tr_TR-test")

    def add_voice(self, name, sidecar=True):
        (self.folder / f"{name}.onnx").write_bytes(b"onnx")
        if sidecar:
            (self.folder / f"{name}.onnx.json").write_text("{}", encoding="utf-8")

    def run_wrapper(self, data, piper=None):
        """Load the copied run.py fresh and call main with in-memory stdin/stdout; (code, stdout bytes)."""
        spec = importlib.util.spec_from_file_location(f"tts_wrap_run_{next(_ids)}", self.folder / "run.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        out = io.BytesIO()
        stdin = data if hasattr(data, "read") else io.BytesIO(data)
        with patch.dict(sys.modules, {"piper": piper}), redirect_stderr(io.StringIO()):  # refusal reasons go to stderr
            code = module.main(stdin=stdin, stdout=out)
        return code, out.getvalue()


class SynthesisTests(WrapperCase):
    def test_text_becomes_a_pcm16_mono_wav_the_bench_accepts(self):
        piper = fake_piper()
        code, data = self.run_wrapper("Merhaba, bugün hava güzel.".encode("utf-8"), piper)
        self.assertEqual(code, 0)
        self.assertIsNone(bench.check_wav(data))
        with wave.open(io.BytesIO(data), "rb") as stream:
            self.assertEqual((stream.getnchannels(), stream.getsampwidth(), stream.getframerate()), (1, 2, RATE))
        self.assertEqual(piper.PiperVoice.texts, ["Merhaba, bugün hava güzel."])
        model = self.folder / "tr_TR-test.onnx"
        self.assertEqual(piper.PiperVoice.loads, [(str(model), str(model) + ".json")])

    def test_every_bench_sentence_is_spoken(self):
        sentences = bench.load_sentences()
        self.assertIsInstance(sentences, list)
        for text in sentences:
            with self.subTest(text=text[:40]):
                code, data = self.run_wrapper(text.encode("utf-8"), fake_piper())
                self.assertEqual(code, 0)
                self.assertIsNone(bench.check_wav(data))

    def test_exactly_4000_characters_is_accepted(self):
        code, data = self.run_wrapper(("ğ" * 4000).encode("utf-8"), fake_piper())
        self.assertEqual(code, 0)
        self.assertIsNone(bench.check_wav(data))

    def test_hostile_text_never_raises(self):
        def check(text):
            raw = text.encode("utf-8", "surrogatepass")
            bad = len(text) > 4000 or any("\ud800" <= ch <= "\udfff" for ch in text)
            code, data = self.run_wrapper(raw, fake_piper())
            self.assertEqual(code, 2 if bad else 0)
            self.assertEqual(data == b"", bad)

        each(self, HOSTILE_TEXT, check)


class InputRefusalTests(WrapperCase):
    def assert_refused(self, raw):
        piper = fake_piper()
        code, data = self.run_wrapper(raw, piper)
        self.assertEqual(code, 2)
        self.assertEqual(data, b"")
        self.assertEqual(piper.PiperVoice.loads, [])  # refused before the model is touched

    def test_empty_and_blank_stdin(self):
        each(self, (b"", b"   ", b"\n\t\r\n"), self.assert_refused)

    def test_more_than_4000_characters(self):
        each(self, ("a" * 4001, "ğ" * 4001, "a" * 100_000), lambda text: self.assert_refused(text.encode("utf-8")))

    def test_invalid_utf8(self):
        each(self, (b"\xff", b"ab\xc3", b"\xc0\xaf", b"a\xed\xa0\x80b", "ş".encode("cp1254")), self.assert_refused)

    def test_an_unreadable_stdin(self):
        class Broken:
            def read(self, size=-1):
                raise OSError("closed")

        class Text:
            def read(self, size=-1):
                return "text, not bytes"

        each(self, (Broken(), Text()), self.assert_refused)

    def test_the_read_is_bounded(self):
        class Endless:
            asked = []

            def read(self, size=-1):
                self.asked.append(size)
                return b"a" * (16_001 if size < 0 else size)

        stdin = Endless()
        self.assert_refused(stdin)
        self.assertEqual(stdin.asked, [16_001])


class ModelRefusalTests(WrapperCase):
    def assert_missing(self, piper):
        code, data = self.run_wrapper("Merhaba".encode("utf-8"), piper)
        self.assertEqual(code, 3)
        self.assertEqual(data, b"")

    def test_no_model(self):
        (self.folder / "tr_TR-test.onnx").unlink()
        (self.folder / "tr_TR-test.onnx.json").unlink()
        self.assert_missing(fake_piper())

    def test_two_models(self):
        self.add_voice("tr_TR-other")
        self.assert_missing(fake_piper())

    def test_missing_sidecar(self):
        (self.folder / "tr_TR-test.onnx.json").unlink()
        self.assert_missing(fake_piper())

    def test_a_folder_named_like_a_model_is_not_one(self):
        (self.folder / "tr_TR-test.onnx").unlink()
        (self.folder / "tr_TR-test.onnx").mkdir()
        self.assert_missing(fake_piper())

    def test_piper_missing(self):
        self.assert_missing(None)  # None in sys.modules: import piper raises ImportError

    def test_the_voice_does_not_load(self):
        self.assert_missing(fake_piper(fail=True))

    def test_a_result_that_is_not_pcm16_mono(self):
        each(self, ({"channels": 2}, {"width": 1}), lambda bad: self.assert_missing(fake_piper(**bad)))


class UnchangedNeighbourTests(WrapperCase):
    """A4: the wrapper plugs into the bench as it is; bench.py, tts_worker.py and jarvis/* need no change."""

    def bench_speaker(self, piper, runs):
        """The unchanged bench.process_engine, its child process replaced by the copied run.py in-process."""

        def fake_run(argv, *, input, capture_output, timeout, check):
            runs.append(argv)
            code, out = self.run_wrapper(input, piper)
            return subprocess.CompletedProcess(argv, code, out, b"")

        venv = Path(self._tmp.name) / "venv"
        speak = bench.process_engine(self.folder.name, venv=venv, models=self.folder.parent)
        self.assertTrue(callable(speak), speak)
        return lambda text: self._speak(speak, fake_run, text)

    @staticmethod
    def _speak(speak, fake_run, text):
        with patch.object(bench.subprocess, "run", fake_run):
            return speak(text)

    def test_the_unchanged_bench_drives_the_copied_wrapper(self):
        runs = []
        speak = self.bench_speaker(fake_piper(), runs)
        for text in bench.load_sentences():
            with self.subTest(text=text[:40]):
                self.assertIsNone(bench.check_wav(speak(text)))
        folder = str(self.folder.parent.resolve() / self.folder.name)
        self.assertEqual({tuple(argv[1:]) for argv in runs}, {("-I", str(Path(folder) / "run.py"), folder)})

    def test_a_wrapper_refusal_becomes_an_empty_bench_result(self):
        each(self, ((fake_piper(), " "), (fake_piper(), "a" * 4001), (None, "Merhaba"), (fake_piper(fail=True), "Merhaba")),
             lambda case: self.assertEqual(self.bench_speaker(case[0], [])(case[1]), b""))

    def test_the_wrapper_reaches_no_repo_code(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        roots = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        roots |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
        self.assertFalse(roots & {"jarvis", "dev", "tests", "tts_worker", "engines", "bench"})
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        used |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == "sys"
                 for alias in node.names}  # from sys import path
        self.assertFalse(used & {"path", "meta_path", "path_hooks", "modules"})  # -I gives it no repo; it must not add one


class StaticTests(unittest.TestCase):
    ALLOWED = {"io", "sys", "wave", "pathlib", "piper"}
    WRITES = {"write_text", "write_bytes", "mkdir", "touch", "unlink", "rename", "replace", "rmdir"}

    def setUp(self):
        self.tree = ast.parse(SOURCE.read_text(encoding="utf-8"))

    def calls(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                func = node.func
                yield node, func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""

    def test_imports_only_stdlib_audio_and_piper(self):
        found = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                found.add(node.module.split(".")[0])
        self.assertLessEqual(found, self.ALLOWED)  # no socket, urllib, http, requests, subprocess or os
        self.assertFalse(found & {"socket", "urllib", "http", "requests", "subprocess", "os"})

    def test_never_writes_a_file_or_starts_a_process(self):
        for node, name in self.calls():
            self.assertNotIn(name, self.WRITES | {"__import__", "exec", "eval", "Popen", "system"})
        names = {node.id for node in ast.walk(self.tree) if isinstance(node, ast.Name)}
        self.assertFalse(names & {"environ", "getenv"})

    def test_open_is_only_wave_on_memory(self):
        def is_bytes_io(node):
            return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "BytesIO" and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "io")

        memory = {target.id for node in ast.walk(self.tree) if isinstance(node, ast.Assign) and is_bytes_io(node.value)
                  for target in node.targets if isinstance(target, ast.Name)}
        opens = [node for node, name in self.calls() if name == "open"]
        self.assertEqual(len(opens), 2)  # one read of the result, one in-memory write for piper
        for node in opens:
            func, first = node.func, node.args[0]
            self.assertIsInstance(func, ast.Attribute)  # no builtin open()
            self.assertEqual((func.value.id, func.attr), ("wave", "open"))
            self.assertTrue(is_bytes_io(first) or (isinstance(first, ast.Name) and first.id in memory))


FAKE_PIPER = f'''
import wave


import sys


def _say(text):  # UTF-8 bytes, not the ANSI code page: the parent decodes UTF-8 and -I ignores PYTHONIOENCODING
    sys.stderr.flush()
    sys.stderr.buffer.write(text.encode("utf-8", "backslashreplace"))
    sys.stderr.buffer.flush()


class PiperVoice:
    @classmethod
    def load(cls, model_path, config_path=None):
        _say(f"PIPER {{__file__}}\\nLOAD {{model_path}}\\nLOAD {{config_path}}\\n")
        return cls()

    def synthesize_wav(self, text, wav_file):
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate({RATE})
        wav_file.writeframes(b"\\x01\\x00" * 100)
'''

# Loaded from PYTHONPATH without -I: logs every socket event (and refuses it) and every path the child opens or lists.
AUDIT = '''
import os
import sys


def _say(text):  # UTF-8 bytes, not the ANSI code page: the parent decodes UTF-8 and -I ignores PYTHONIOENCODING
    sys.stderr.flush()
    sys.stderr.buffer.write(text.encode("utf-8", "backslashreplace"))
    sys.stderr.buffer.flush()


def _hook(event, args):
    if event.startswith("socket."):
        _say("NET " + event + "\\n")
        raise RuntimeError("network blocked in test")
    if event in ("open", "os.scandir", "os.listdir", "glob.glob") and args and isinstance(args[0], (str, bytes, os.PathLike)):
        _say(("LIST " if event != "open" else "OPEN ") + os.fsdecode(args[0]) + "\\n")


sys.addaudithook(_hook)
_say("AUDIT-ON\\n")
'''

EARLIER_TESTS = {  # every test of 08ccf25, before TTSWRAPTEST1
    "SynthesisTests": {"test_every_bench_sentence_is_spoken", "test_exactly_4000_characters_is_accepted",
                       "test_hostile_text_never_raises", "test_text_becomes_a_pcm16_mono_wav_the_bench_accepts"},
    "InputRefusalTests": {"test_an_unreadable_stdin", "test_empty_and_blank_stdin", "test_invalid_utf8",
                          "test_more_than_4000_characters", "test_the_read_is_bounded"},
    "ModelRefusalTests": {"test_a_folder_named_like_a_model_is_not_one", "test_a_result_that_is_not_pcm16_mono",
                          "test_missing_sidecar", "test_no_model", "test_piper_missing", "test_the_voice_does_not_load",
                          "test_two_models"},
    "UnchangedNeighbourTests": {"test_a_wrapper_refusal_becomes_an_empty_bench_result",
                                "test_the_unchanged_bench_drives_the_copied_wrapper",
                                "test_the_wrapper_reaches_no_repo_code"},
    "StaticTests": {"test_imports_only_stdlib_audio_and_piper", "test_never_writes_a_file_or_starts_a_process",
                    "test_open_is_only_wave_on_memory"},
}


def lines(stderr, tag):
    return [line[len(tag) + 1:] for line in stderr.decode("utf-8", "replace").splitlines() if line.startswith(tag + " ")]


class EntryPointTests(WrapperCase):
    """TTSWRAPTEST1: the __main__ guard and the default sys.stdin.buffer / sys.stdout.buffer, in a real child process."""

    def setUp(self):
        super().setUp()
        self.site = Path(self._tmp.name) / "site"  # the fake piper lives only in this temp dir
        (self.site / "piper").mkdir(parents=True)
        (self.site / "piper" / "__init__.py").write_text(FAKE_PIPER, encoding="utf-8")

    def child(self, data, isolated, script=None, extra_env=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
        env.update(extra_env or {})
        env["PYTHONPATH"] = str(self.site)  # -I must ignore it; without -I it is the only piper
        # -s: without -I the machine's user site (APPDATA / ~/.local) would still load; PYTHONPATH is the only extra path
        argv = [sys.executable, "-I" if isolated else "-s", *(script or [str(self.folder / "run.py")])]
        return subprocess.run(argv, input=data, capture_output=True, cwd=self._tmp.name, env=env, timeout=120, check=False)

    def run_child(self, data, isolated):
        done = self.child(data, isolated)
        return done.returncode, done.stdout

    def audited_run(self):
        (self.site / "sitecustomize.py").write_text(AUDIT, encoding="utf-8")
        probe = self.child(b"", isolated=False, script=["-c", "import socket; socket.socket()"])
        self.assertIn("NET socket.__new__", probe.stderr.decode("utf-8", "replace"))  # the hook is armed and refuses
        done = self.child("Merhaba".encode("utf-8"), isolated=False)
        self.assertEqual(done.returncode, 0)
        self.assertIsNone(bench.check_wav(done.stdout))
        self.assertIn("AUDIT-ON", done.stderr.decode("utf-8", "replace").splitlines())
        return done.stderr

    def test_earlier_tests_are_all_still_here(self):
        for name, tests in EARLIER_TESTS.items():
            with self.subTest(name):
                case = globals()[name]
                self.assertLessEqual(tests, {t for t in dir(case) if t.startswith("test_")})
                for test in tests:  # still a real, runnable test, not None or skipped
                    self.assertTrue(callable(getattr(case, test)), test)
                    self.assertFalse(getattr(getattr(case, test), "__unittest_skip__", False), test)

    def test_the_child_opens_no_socket(self):
        self.assertEqual(lines(self.audited_run(), "NET"), [])

    def test_the_child_lists_and_loads_only_temp_paths(self):
        stderr = self.audited_run()
        temp = Path(self._tmp.name).resolve()
        piper, loads, listed = lines(stderr, "PIPER"), lines(stderr, "LOAD"), lines(stderr, "LIST")
        self.assertEqual(len(piper), 1)
        self.assertTrue(Path(piper[0]).resolve().is_relative_to((temp / "site").resolve()), piper[0][:80])
        self.assertEqual([Path(p).resolve() for p in loads],
                         [(self.folder / "tr_TR-test.onnx").resolve(), (self.folder / "tr_TR-test.onnx.json").resolve()])
        self.assertIn(self.folder.resolve(), [Path(p).resolve() for p in listed])
        stdlib = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}  # the import system lists its own install
        for path in listed + lines(stderr, "OPEN"):
            where = Path(path).resolve()
            self.assertTrue(where.is_relative_to(temp) or any(where.is_relative_to(root) for root in stdlib), path[:80])

    def test_a_non_ascii_temp_path_decodes_exactly(self):
        """TTSWRAPTEST2: the child's audit lines are UTF-8 bytes, so a "jarvis_ş" path survives the parent's decode."""
        root = Path(self._tmp.name) / "jarvis_ş"
        root.mkdir()
        self.folder = Path(shutil.move(self.folder, root / "voice"))
        self.site = Path(shutil.move(self.site, root / "site"))
        stderr = self.audited_run()
        self.assertEqual(stderr.decode("utf-8"), stderr.decode("utf-8", "replace"))  # strict decode: no byte was lost
        model = str(self.folder / "tr_TR-test.onnx")
        self.assertEqual(lines(stderr, "LOAD"), [model, model + ".json"])
        self.assertEqual(lines(stderr, "PIPER"), [str(self.site / "piper" / "__init__.py")])
        self.assertIn(str(self.folder), lines(stderr, "LIST"))
        self.assertIn(str(self.folder / "run.py"), lines(stderr, "OPEN"))
        self.assertEqual(lines(stderr, "NET"), [])

    def test_the_child_never_touches_the_real_voice_or_venv(self):
        self.assertNotIn("tts_venv", sys.executable)
        stderr = self.audited_run()
        self.assertTrue(lines(stderr, "OPEN"))
        for path in lines(stderr, "OPEN") + lines(stderr, "LIST"):
            for name in ("tts_models", "tts_venv"):
                self.assertNotIn(name, str(Path(path).resolve()).lower(), path[:80])

    def test_the_child_ignores_the_user_site(self):
        home = str(Path(self._tmp.name) / "home")  # a user site of the machine (APPDATA / ~/.local) must not leak in
        extra = {"APPDATA": home, "HOME": home, "USERPROFILE": home}
        probe = self.child(b"", isolated=False, extra_env=extra,
                           script=["-c", "import site; print(site.getusersitepackages())"])
        user_site = Path(probe.stdout.decode("utf-8").strip())
        self.assertTrue(user_site.is_relative_to(Path(home)), str(user_site)[:80])
        user_site.mkdir(parents=True)
        (user_site / "usercustomize.py").write_text('import sys\nsys.stderr.write("USER-SITE\\n")\n', encoding="utf-8")
        (user_site / "leak.pth").write_text('import sys; sys.stderr.write("USER-PTH\\n")\n', encoding="utf-8")
        done = self.child("Merhaba".encode("utf-8"), isolated=False, extra_env=extra)
        self.assertEqual(done.returncode, 0)
        self.assertIsNone(bench.check_wav(done.stdout))
        for marker in ("USER-SITE", "USER-PTH"):
            self.assertNotIn(marker, done.stderr.decode("utf-8", "replace").splitlines())

    def test_isolated_empty_stdin_is_refused(self):
        def check(raw):
            self.assertEqual(self.run_child(raw, isolated=True), (2, b""))

        each(self, (b"", b"   ", b"\n\t\r\n"), check)

    def test_isolated_without_piper_is_missing(self):
        self.assertEqual(self.run_child("Merhaba".encode("utf-8"), isolated=True), (3, b""))

    def test_fake_piper_on_pythonpath_writes_a_wav_the_bench_accepts(self):
        code, data = self.run_child("Merhaba, bugün hava güzel.".encode("utf-8"), isolated=False)
        self.assertEqual(code, 0)
        self.assertIsNone(bench.check_wav(data))
        with wave.open(io.BytesIO(data), "rb") as stream:
            self.assertEqual((stream.getnchannels(), stream.getsampwidth(), stream.getframerate()), (1, 2, RATE))


if __name__ == "__main__":
    unittest.main()
