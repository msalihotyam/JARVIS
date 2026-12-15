import ast
import builtins
import csv
import importlib.abc
import importlib.util
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from dev.stt_bench import bench, engines, run
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

ENGINE_LIBRARIES = {"faster_whisper", "ctranslate2", "torch", "whisper", "transformers"}


def drop_link(path):
    """Remove a junction or symlink itself, never what it points to."""
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)  # a Windows directory link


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
        if "peak-boom" in self.name:
            raise RuntimeError("no counter")
        return self.peak

    def close(self):
        self.log.append(f"close:{self.name}")
        if "close-boom" in self.name:
            raise OSError("driver gone")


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


class SaysEngine:
    def __init__(self, text):
        self.text = text

    def transcribe(self, audio_path, hint):
        return self.text, 0.1


def fix_carvis(text):
    return text.replace("carvis", "JARVIS")


GOLDEN_TABLE = (  # written by the base commit (before the text columns) for the same inputs
    b"| engine | status | WER | terms | terms+glossary | median s | p90 s | ok | missing | failed | peak GPU MB |\n"
    b"|---|---|---|---|---|---|---|---|---|---|---|\n"
    b"| a | ok | 0.083 | 0.500 | 1.000 | 0.200 | 0.300 | 2 | 27 | 1 | 512.000 |\n"
    b"| b | ok | 0.083 | 0.500 | 1.000 | 0.200 | 0.300 | 2 | 27 | 1 | - |\n"
)


class TextColumnsTest(Base):
    def read_csv(self, name):
        with open(self.out_dir / name, encoding="utf-8", newline="") as file:
            return list(csv.reader(file))

    def test_csv_records_hypothesis_and_corrected_text(self):
        for name in ("01", "02", "03"):
            (self.audio / f"{name}.wav").touch()
        run.run(self.audio, ["a"], self.out_dir / "t.md", factory=self.factory, corrector=fix_carvis)
        rows = self.read_csv("t-1.csv")
        self.assertEqual(rows[0], ["phrase_id", "status", "word_error_rate", "term_hit_rate",
                                   "corrected_term_hit_rate", "seconds", "hypothesis", "corrected"])
        self.assertEqual(len(rows), 31)
        by_id = {row[0]: row for row in rows[1:]}
        references = {phrase.id: phrase.reference for phrase in bench.load_phrases()}
        self.assertIn("JARVIS", references["01"])
        self.assertEqual(by_id["01"][1:2] + by_id["01"][6:],
                         ["ok", references["01"].replace("JARVIS", "carvis"), references["01"]])
        self.assertEqual(by_id["03"][6:], [references["03"], references["03"]])
        self.assertEqual(by_id["02"][1:], ["failed", "", "", "", "", "", ""])  # no text for a failed phrase
        self.assertEqual(by_id["04"][1:], ["missing", "", "", "", "", "", ""])
        self.assertNotIn("warm", (self.out_dir / "t-1.csv").read_text(encoding="utf-8"))  # warm-up text is not kept

    def test_hostile_hypothesis_round_trips_through_csv_reader(self):
        (self.audio / "01.wav").touch()
        texts = ['a, "b"\nc', 'say "hi", then\r\nstop', ",", '"', "\n", "", *HOSTILE_TEXT]

        def check(text):
            table = run.run(self.audio, ["s"], self.out_dir / "h.md", factory=lambda name: SaysEngine(text),
                            corrector=lambda raw: raw + "|fixed")
            self.assertTrue(table.splitlines()[2].startswith("| s | ok |"))
            rows = self.read_csv("h-1.csv")
            self.assertEqual(len(rows), 31)
            written = text.encode("utf-8", "backslashreplace").decode("utf-8")  # only a lone surrogate changes
            self.assertEqual(rows[1][:2] + rows[1][6:], ["01", "ok", written, written + "|fixed"])
            self.assertEqual([row[1] for row in rows[2:]], ["missing"] * 29)

        each(self, texts, check)

    def test_markdown_table_bytes_unchanged(self):
        for name in ("01", "02", "03"):
            (self.audio / f"{name}.wav").touch()
        table = run.run(self.audio, ["a", "b"], self.out_dir / "g.md", factory=self.factory, corrector=fix_carvis)
        self.assertEqual(table.encode("utf-8"), GOLDEN_TABLE)
        self.assertEqual((self.out_dir / "g.md").read_bytes(), GOLDEN_TABLE)


class NoCublasEngine(FakeEngine):
    """Every call fails like faster-whisper without cuBLAS; the real one then blocks in encode, so only one may run."""

    def transcribe(self, audio_path, hint):
        self.log.append(f"transcribe:{self.name}:{audio_path.name}")
        raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")


class HangTest(Base):
    def test_failed_warm_up_ends_that_engine_and_the_next_engine_writes_text_columns(self):
        references = {phrase.id: phrase.reference for phrase in bench.load_phrases()}
        for phrase_id in references:
            (self.audio / f"{phrase_id}.wav").touch()

        def factory(name):
            return NoCublasEngine(name, self.log) if name == "nocublas" else self.factory(name)

        table = run.run(self.audio, ["nocublas", "a"], self.out_dir / "w.md", factory=factory, corrector=str.upper)
        self.assertEqual([entry for entry in self.log if entry.startswith("transcribe:nocublas")],
                         ["transcribe:nocublas:01.wav"])  # the warm-up only; no timed call on the broken engine
        self.assertLess(self.log.index("close:nocublas"), self.log.index("create:a"))
        self.assertIn("| nocublas | warm-up failed | - |", table)
        self.assertFalse((self.out_dir / "w-1.csv").exists())
        with open(self.out_dir / "w-2.csv", encoding="utf-8", newline="") as written:
            rows = list(csv.reader(written))
        self.assertEqual(rows[0][-2:], ["hypothesis", "corrected"])
        hypothesis = references["01"].replace("JARVIS", "carvis")
        self.assertEqual(rows[1][:2] + rows[1][-2:], ["01", "ok", hypothesis, hypothesis.upper()])
        self.assertEqual(len(rows), 1 + len(references))

    def test_default_factory_adds_the_venv_nvidia_dll_folders_before_the_engine_loads(self):
        (self.audio / "01.wav").touch()
        calls, folder = [], str(self.folder / "nvidia" / "cublas" / "bin")

        def create(name):
            calls.append(("create", os.environ["PATH"].split(os.pathsep)[0]))
            return FakeEngine(name, self.log)

        with patch.dict(os.environ):  # importing the worker sets the offline variables; the run sets PATH
            from dev.engines import stt_worker

            with patch.dict(stt_worker._DLL_DIRS, clear=True), \
                    patch.object(stt_worker, "_add_nvidia_dll_dirs",
                                 lambda: (calls.append("dll"), stt_worker._DLL_DIRS.update({folder: None}))), \
                    patch.object(engines, "create", create):
                table = run.run(self.audio, ["a"], self.out_dir / "d.md", corrector=str.upper)
        self.assertEqual(calls, ["dll", ("create", folder)])  # cuBLAS is found by a PATH search, not add_dll_directory
        self.assertIn("| a | ok |", table)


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

    def plants(self, at, outside_file, outside_dir):
        """Ways to make `at` reach outside build/stt_bench; a symlink only where this account may create one."""
        found = [("hard link", lambda: os.link(outside_file, at))]
        if sys.platform == "win32":
            import _winapi
            found.append(("junction", lambda: _winapi.CreateJunction(str(outside_dir), str(at))))
        try:
            probe = self.folder / "probe"
            os.symlink(outside_file, probe)
            probe.unlink()
        except (OSError, NotImplementedError):
            return found
        return found + [("symlink", lambda: os.symlink(outside_file, at)),
                        ("dangling symlink", lambda: os.symlink(self.folder / "gone.csv", at))]

    def assert_link_refused(self, csv_name, names, plant_during=None):
        (self.audio / "01.wav").touch()
        outside_dir = self.folder / "outside"
        outside_dir.mkdir(exist_ok=True)
        outside = self.folder / "victim.csv"
        for label, plant in self.plants(self.out_dir / csv_name, outside, outside_dir):
            with self.subTest(csv_name, plant=label, during=plant_during is not None):
                self.out_dir.mkdir(parents=True, exist_ok=True)
                outside.write_text("keep\n", encoding="utf-8")
                self.log.clear()
                if plant_during is None:
                    plant()
                else:
                    plant_during.append(plant)
                self.assertRaises(run.OutRefused, self.run_table, names)
                self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")
                self.assertEqual(list(outside_dir.iterdir()), [])
                self.assertFalse((self.folder / "gone.csv").exists())
                if plant_during is None:
                    self.assertEqual(self.log, [])  # refused before any engine loads
                else:
                    self.assertEqual(self.log[-1], "close:a")  # the loaded engine is still released
                for path in self.out_dir.iterdir():  # unlink only the planted name, never its target
                    os.rmdir(path) if path.is_junction() else path.unlink()

    def test_linked_csv_side_file_is_refused(self):
        self.assert_link_refused("table-1.csv", ["a"])
        self.assert_link_refused("table-2.csv", ["a", "b"])

    def test_folder_at_an_output_name_is_refused_before_any_engine_loads(self):
        (self.audio / "01.wav").touch()
        for name in ("table.md", "table-1.csv"):
            with self.subTest(name):
                (self.out_dir / name).mkdir(parents=True)
                self.assertRaises(run.OutRefused, self.run_table, ["a"])
                self.assertEqual(self.log, [])
                (self.out_dir / name).rmdir()

    def test_csv_or_table_linked_mid_run_is_refused_before_the_write(self):
        pending, original = [], self.factory

        def factory(name):  # plants after run()'s start check, before the engine's writes
            while pending:
                pending.pop()()
            return original(name)

        self.factory = factory
        self.assert_link_refused("table-1.csv", ["a"], plant_during=pending)
        self.assert_link_refused("table.md", ["a"], plant_during=pending)

    def test_csv_linked_during_timed_transcription_is_never_written_through(self):
        pending, original = [], self.factory

        def factory(name):  # plants on the first timed call, after the warm-up and after run_benchmark starts
            engine = original(name)
            inner, calls = engine.transcribe, []

            def transcribe(path, hint):
                calls.append(path)
                while len(calls) > 1 and pending:
                    pending.pop()()
                return inner(path, hint)

            engine.transcribe = transcribe
            return engine

        self.factory = factory
        self.assert_link_refused("table-1.csv", ["a"], plant_during=pending)
        self.assertEqual(self.log.count("transcribe:a:01.wav"), 2)  # the plant ran inside the timed pass

    def test_link_at_the_private_scratch_during_transcription_is_never_written_through(self):
        (self.audio / "01.wav").touch()
        outside = self.folder / "victim.csv"
        outside.write_text("keep\n", encoding="utf-8")
        original, tried = self.factory, []

        def factory(name):  # swaps the private out.csv for a hard link to outside on the first timed call
            engine = original(name)
            inner = engine.transcribe

            def transcribe(path, hint):
                if self.log.count(f"transcribe:{name}:01.wav") == 1:
                    for scratch in self.out_dir.glob("*/out.csv"):
                        try:
                            scratch.unlink()
                            os.link(outside, scratch)
                            tried.append("planted")
                        except OSError:
                            tried.append("refused")
                return inner(path, hint)

            engine.transcribe = transcribe
            return engine

        self.factory = factory
        table = self.run_table(["a"])
        self.assertEqual(tried, ["refused"])
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")
        self.assertTrue(table.splitlines()[2].startswith("| a | ok |"))
        self.assertIn("01,ok", (self.out_dir / "table-1.csv").read_text(encoding="utf-8"))
        self.assertEqual(sorted(path.name for path in self.out_dir.iterdir()), ["table-1.csv", "table.md"])

    def folder_links(self):
        """Ways to point a folder outside; a directory symlink only where this account may create one."""
        found = []
        if sys.platform == "win32":
            import _winapi
            found.append(("junction", lambda target, at: _winapi.CreateJunction(str(target), str(at))))
        try:
            probe = self.folder / "probe"
            os.symlink(self.folder, probe, target_is_directory=True)
            drop_link(probe)
        except (OSError, NotImplementedError):
            return found
        return found + [("dir symlink", lambda target, at: os.symlink(target, at, target_is_directory=True))]

    def assert_folder_swap_refused(self, swap_at, residue=()):
        """swap_at(link) installs a link to an outside folder at some point of the run; nothing but residue
        (empty files the run created before it could notice) may land there."""
        (self.audio / "01.wav").touch()
        outside = self.folder / "outside"
        outside.mkdir(exist_ok=True)
        links = self.folder_links()
        for label, link in links:
            with self.subTest(plant=label):
                self.log.clear()
                undo = []
                swap_at(lambda at: (at.rename(at.with_name(at.name + "-real")), link(outside, at),
                                    undo.append(at)))
                try:
                    self.assertRaises(run.OutRefused, self.run_table, ["a"])
                    self.assertEqual(sorted(path.name for path in outside.iterdir()), list(residue))
                    self.assertEqual([path.stat().st_size for path in outside.iterdir()], [0] * len(residue))  # no rows
                    self.assertEqual(self.log.count("transcribe:a:01.wav"), 1)  # only the warm-up ran
                    self.assertEqual(self.log[-1], "close:a")
                finally:
                    for path in outside.iterdir():
                        path.unlink()
                    for at in undo:
                        drop_link(at)
                        at.with_name(at.name + "-real").rename(at)
                    for leftover in self.out_dir.iterdir():  # a private folder swapped for a link stays behind
                        if leftover.is_symlink() or leftover.is_junction():
                            drop_link(leftover)
                        else:  # a file only when the guard under test is broken; keep that failure readable
                            leftover.rmdir() if leftover.is_dir() else leftover.unlink()
        self.assertTrue(links or sys.platform != "win32")

    def test_output_folder_swapped_for_a_link_during_model_load_gets_nothing(self):
        for folder in (self.out_dir, self.out_dir.parent):
            with self.subTest(folder.name):
                pending, original = [], self.factory

                def factory(name, pending=pending, original=original):  # swaps while the model "loads"
                    engine = original(name)
                    while pending:
                        pending.pop()()
                    return engine

                self.factory = factory
                self.assert_folder_swap_refused(lambda swap, at=folder: pending.append(lambda: swap(at)))
                self.factory = original

    def test_private_folder_moved_after_the_check_gets_nothing(self):
        real = tempfile.mkdtemp

        def swap_folder(swap):  # build/stt_bench swapped just before the private folder is made
            def mkdtemp(*args, **kwargs):
                swap(self.out_dir)
                return real(*args, **kwargs)
            return mkdtemp

        def swap_private(swap):  # the fresh private folder itself replaced by a link
            def mkdtemp(*args, **kwargs):
                made = real(*args, **kwargs)
                swap(Path(made))
                return made
            return mkdtemp

        for make in (swap_folder, swap_private):
            with self.subTest(make.__name__):
                hook = {}
                with patch.object(tempfile, "mkdtemp", side_effect=lambda *a, **k: hook["now"](*a, **k)):
                    self.assert_folder_swap_refused(lambda swap: hook.update(now=make(swap)))

    def test_folder_swapped_at_the_exclusive_open_gets_no_rows(self):
        def swap_private(swap, private):  # the private folder becomes a link just before out.csv is made
            swap(private)

        def swap_folder(swap, private):  # build/stt_bench becomes a link whose target has the private folder's name
            swap(self.out_dir)
            (self.out_dir / private.name).mkdir()

        # the open itself lands an empty out.csv in the link target; no stdlib handle-relative create on Windows.
        # Under a swapped build/stt_bench the private folder's cleanup removes it again through the link.
        for make, residue in ((swap_private, ["out.csv"]), (swap_folder, [])):
            with self.subTest(make.__name__):
                hook = {}

                def opener(file, mode="r", *args, make=make, hook=hook, **kwargs):
                    if mode == "x":
                        make(hook.pop("swap"), Path(file).parent)
                    return builtins.open(file, mode, *args, **kwargs)

                with patch.object(run, "open", create=True, side_effect=opener):
                    self.assert_folder_swap_refused(lambda swap, hook=hook: hook.update(swap=swap), residue=residue)
                self.assertEqual(hook, {})  # the swap ran in every plant

    def make_read_only(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.chmod(path, stat.S_IREAD)
        self.addCleanup(os.chmod, path, stat.S_IREAD | stat.S_IWRITE)

    def test_read_only_csv_costs_only_its_file_and_the_run_goes_on(self):
        (self.audio / "01.wav").touch()
        self.make_read_only(self.out_dir / "table-1.csv", "old\n")
        table = self.run_table(["a", "b"])
        lines = table.splitlines()
        self.assertTrue(lines[2].startswith("| a | csv failed | 0.") and lines[2].endswith("| 1 | 29 | 0 | 512.000 |"))
        self.assertTrue(lines[3].startswith("| b | ok |"))
        self.assertEqual(self.log[-1], "close:b")
        self.assertEqual((self.out_dir / "table-1.csv").read_text(encoding="utf-8"), "old\n")
        self.assertEqual((self.out_dir / "table.md").read_text(encoding="utf-8"), table)
        self.assertEqual(sorted(path.name for path in self.out_dir.iterdir()), ["table-1.csv", "table-2.csv", "table.md"])

    def test_read_only_table_is_a_typed_failure_not_a_traceback(self):
        (self.audio / "01.wav").touch()
        self.make_read_only(self.out_dir / "t.md", "old\n")
        with patch.object(engines, "create", self.factory), patch("builtins.print") as printed:
            code = run.main(["--audio", str(self.audio), "--engines", "a", "--out", str(self.out_dir / "t.md")])
        self.assertEqual(code, 2)
        self.assertTrue(printed.call_args.args[0].startswith("failed: "))
        self.assertEqual(self.log[-1], "close:a")
        self.assertEqual((self.out_dir / "t.md").read_text(encoding="utf-8"), "old\n")
        self.assertIn(b"01,ok", (self.out_dir / "t-1.csv").read_bytes())

    def test_peak_or_close_error_keeps_the_run_going(self):
        (self.audio / "01.wav").touch()
        table = self.run_table(["peak-boom", "close-boom", "peak-boom-close-boom", "b"])
        lines = table.splitlines()
        self.assertEqual(len(lines), 6)
        self.assertTrue(lines[2].startswith("| peak-boom | ok |") and lines[2].endswith("| 1 | 29 | 0 | - |"))
        self.assertTrue(lines[3].startswith("| close-boom | ok |"))
        self.assertTrue(lines[4].startswith("| peak-boom-close-boom | ok |") and lines[4].endswith("| - |"))
        self.assertTrue(lines[5].startswith("| b | ok |"))
        self.assertEqual([entry for entry in self.log if entry.startswith("c")],
                         ["create:peak-boom", "close:peak-boom", "create:close-boom", "close:close-boom",
                          "create:peak-boom-close-boom", "close:peak-boom-close-boom", "create:b", "close:b"])
        self.assertEqual((self.out_dir / "table.md").read_text(encoding="utf-8"), table)

    def test_offline_env_is_set_when_the_library_is_imported(self):
        seen = []

        class Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
            def find_spec(self, name, path=None, target=None):
                if name != "faster_whisper":
                    return None
                seen.append({key: os.environ.get(key) for key in engines.OFFLINE_ENV})
                return importlib.util.spec_from_loader(name, self)

            def create_module(self, spec):
                return None

            def exec_module(self, module):
                module.WhisperModel = FakeWhisperModel

        model = self.folder / "model"
        model.mkdir()
        (model / "model.bin").touch()
        FakeWhisperModel.seen = []
        with patch.dict(sys.modules), patch.dict(os.environ, {key: "" for key in engines.OFFLINE_ENV}), \
                patch.object(sys, "meta_path", [Finder(), *sys.meta_path]):
            sys.modules.pop("faster_whisper", None)
            engines.create(f"faster-whisper:{model}")
        self.assertEqual(seen, [engines.OFFLINE_ENV])  # set before the import, not only before the model
        self.assertEqual(len(FakeWhisperModel.seen), 1)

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
