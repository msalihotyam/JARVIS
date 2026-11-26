import ast
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from dev.stt_bench import bench, engines, run
from tests.adversarial import HOSTILE_PATH_PARTS, each

ENGINE_LIBRARIES = {"faster_whisper", "ctranslate2", "torch", "whisper", "transformers"}


class FakeEngine:
    def __init__(self, name, log, peak=None):
        self.name, self.log, self.peak, self.warm = name, log, peak, True
        self.references = {f"{phrase.id}.wav": phrase.reference for phrase in bench.load_phrases()}

    def transcribe(self, audio_path, hint):
        self.log.append(f"transcribe:{self.name}:{audio_path.name}")
        if self.warm:
            self.warm = False
            return "warm", 99.0
        if audio_path.name == "02.wav":
            raise RuntimeError("broken file")
        text = self.references[audio_path.name]
        return text.replace("JARVIS", "carvis"), float(int(audio_path.stem)) / 10

    def peak_gpu_mb(self):
        return self.peak

    def close(self):
        self.log.append(f"close:{self.name}")


class Base(unittest.TestCase):
    def setUp(self):
        fixtures = Path(__file__).resolve().parent / "fixtures"
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=fixtures)))
        self.out_dir = self.folder / "build" / "stt_bench"
        self.enterContext(patch.object(run, "OUT_DIR", self.out_dir))
        self.audio = self.folder / "audio"
        self.audio.mkdir()
        self.log = []

    def factory(self, name):
        self.log.append(f"create:{name}")
        if name == "absent":
            raise engines.EngineNotInstalled(name)
        if name == "hub":
            raise engines.EngineRefused(name)
        return FakeEngine(name, self.log, peak=512.0 if name == "a" else None)

    def run_table(self, names, out_name="table.md"):
        with patch("socket.socket", side_effect=AssertionError("network")), patch(
            "subprocess.Popen", side_effect=AssertionError("subprocess")
        ):
            return run.run(self.audio, names, self.out_dir / out_name, factory=self.factory)


class AcceptanceTest(Base):
    def test_table_scores_warm_up_excluded_and_engines_released_in_order(self):
        for phrase in bench.load_phrases()[:-1]:  # 30.wav stays missing
            (self.audio / f"{phrase.id}.wav").touch()
        table = self.run_table(["a", "absent", "hub", "b"])
        lines = table.splitlines()
        self.assertEqual(lines[0], "| " + " | ".join(run.COLUMNS) + " |")
        # 28 ok: 01 says carvis (terms 0, glossary fixes it), 02 fails, 30 missing; warm-up 99 s is not timed.
        self.assertEqual(lines[2], "| a | ok | 0.006 | 0.964 | 1.000 | 1.550 | 2.700 | 28 | 1 | 1 | 512.000 |")
        self.assertEqual(lines[3], "| absent | not installed | - | - | - | - | - | 0 | 0 | 0 | - |")
        self.assertEqual(lines[4], "| hub | refused | - | - | - | - | - | 0 | 0 | 0 | - |")
        self.assertTrue(lines[5].startswith("| b | ok | 0.006 |") and lines[5].endswith("| 28 | 1 | 1 | - |"))
        self.assertEqual(self.log.count("transcribe:a:01.wav"), 2)  # warm-up + timed pass
        self.assertLess(self.log.index("close:a"), self.log.index("create:absent"))
        self.assertLess(self.log.index("create:hub"), self.log.index("create:b"))
        self.assertEqual(self.log[-1], "close:b")
        self.assertEqual((self.out_dir / "table.md").read_text(encoding="utf-8"), table)
        self.assertEqual(sorted(path.name for path in self.out_dir.iterdir()), ["table-1.csv", "table-4.csv", "table.md"])

    def test_same_engine_outputs_give_same_table(self):
        (self.audio / "01.wav").touch()
        first = self.run_table(["a"], "one.md")
        second = self.run_table(["a"], "two.md")
        self.assertEqual(first, second)
        self.assertEqual((self.out_dir / "one.md").read_bytes(), (self.out_dir / "two.md").read_bytes())

    def test_missing_audio_never_loads_and_run_continues(self):
        table = self.run_table(["a", "absent"])
        self.assertIn("| a | missing | - | - | - | - | - | 0 | 30 | 0 | - |", table)
        self.assertIn("| absent | missing |", table)
        self.assertEqual(self.log, [])

    def test_cli_writes_table(self):
        (self.audio / "05.wav").touch()
        with patch.object(engines, "create", self.factory), patch("builtins.print"):
            code = run.main(["--audio", str(self.audio), "--engines", "absent", "--out", str(self.out_dir / "c.md")])
        self.assertEqual(code, 0)
        self.assertIn("| absent | not installed |", (self.out_dir / "c.md").read_text(encoding="utf-8"))


class FakeWhisperModel:
    seen = []

    def __init__(self, path, **options):
        self.seen.append((path, options, {key: os.environ.get(key) for key in engines.OFFLINE_ENV}))

    def transcribe(self, path, **options):
        self.seen.append((path, options))
        return iter([types.SimpleNamespace(text=" Merhaba "), types.SimpleNamespace(text="JARVIS. ")]), None


class NegativeTest(Base):
    def fake_library(self):
        FakeWhisperModel.seen = []
        module = types.ModuleType("faster_whisper")
        module.WhisperModel = FakeWhisperModel
        self.enterContext(patch.dict(sys.modules, {"faster_whisper": module}))
        cleared = {key: "" for key in engines.OFFLINE_ENV}
        self.enterContext(patch.dict(os.environ, cleared))

    def test_hub_id_or_non_model_dir_is_refused_and_local_dir_loads_offline(self):
        self.fake_library()
        each(self, ["faster-whisper:large-v3", "faster-whisper:Systran/faster-whisper-large-v3",
                    f"faster-whisper:{self.audio}", "faster-whisper:", f"faster-whisper: {self.folder}",
                    "whisper:large-v3", "large-v3"],
             lambda name: self.assertRaises(engines.EngineRefused, engines.create, name))
        self.assertEqual(FakeWhisperModel.seen, [])  # refused before any library import
        model = self.folder / "model"
        model.mkdir()
        (model / "model.bin").touch()
        engine = engines.create(f"faster-whisper:{model}")
        path, options, environment = FakeWhisperModel.seen[0]
        self.assertEqual(path, str(model.resolve()))
        self.assertIs(options["local_files_only"], True)
        self.assertEqual(environment, engines.OFFLINE_ENV)  # set before the model is built
        with patch.object(engines.time, "perf_counter", side_effect=[1.0, 1.5]):
            self.assertEqual(engine.transcribe(Path("01.wav"), ("JARVIS", "QML")), ("Merhaba JARVIS.", 0.5))
        self.assertEqual(FakeWhisperModel.seen[1], ("01.wav", {"language": "tr", "initial_prompt": "JARVIS, QML"}))
        self.assertIsNone(engine.peak_gpu_mb())
        engine.close()

    def test_missing_library_is_not_installed(self):
        model = self.folder / "model"
        model.mkdir()
        (model / "model.bin").touch()
        with patch.dict(sys.modules, {"faster_whisper": None}), patch.dict(os.environ):
            self.assertRaises(engines.EngineNotInstalled, engines.create, f"faster-whisper:{model}")

    def test_failing_sentence_is_marked_failed_and_run_continues(self):
        for name in ("01", "02", "03"):
            (self.audio / f"{name}.wav").touch()
        table = self.run_table(["a"])
        self.assertIn("| a | ok |", table)
        self.assertTrue(table.splitlines()[2].endswith("| 2 | 27 | 1 | 512.000 |"))
        self.assertIn("transcribe:a:03.wav", self.log)
        self.assertIn(b"02,failed", (self.out_dir / "table-1.csv").read_bytes())

    def test_out_outside_build_stt_bench_or_hostile_is_refused(self):
        (self.audio / "01.wav").touch()
        outside = [self.folder / "x.md", self.out_dir / "sub" / "x.md", self.out_dir / "x.txt", self.out_dir / "CON.md",
                   self.out_dir / ".." / "x.md", "x.md", "build/stt_bench/x.md"]
        hostile = [str(self.out_dir) + os.sep + part + suffix for part in HOSTILE_PATH_PARTS for suffix in ("", ".md")]

        def refused(out):
            self.assertRaises(run.OutRefused, run.run, self.audio, ["a"], out, factory=self.factory)

        def never_escapes(out):  # "DATA.md" or "\\/x.md" are plain names directly inside: allowed
            try:
                target = run.check_out(out)
            except run.OutRefused:
                return
            self.assertEqual(target.parent, self.out_dir.resolve())
            self.assertTrue(run._OUT_NAME.fullmatch(target.name))

        each(self, outside, refused)
        each(self, hostile, never_escapes)
        self.assertEqual(self.log, [])
        self.assertFalse(self.out_dir.exists())
        with patch("sys.stderr"):
            self.assertEqual(run.main(["--audio", str(self.audio), "--engines", "a", "--out", "../x.md"]), 2)

    def test_tests_and_engine_module_import_no_engine_library(self):
        def imports(tree, top_only):
            nodes = tree.body if top_only else ast.walk(tree)
            for node in nodes:
                if isinstance(node, ast.Import):
                    yield from (alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    yield node.module.split(".")[0]

        own = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        self.assertFalse(set(imports(own, False)) & ENGINE_LIBRARIES)
        for module in (engines, run):
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            self.assertFalse(set(imports(tree, True)) & ENGINE_LIBRARIES, module.__name__)
