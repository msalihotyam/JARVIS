import ast
import io
import os
import re
import tempfile
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dev.tts_bench import bench
from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

NETWORK = {"socket", "urllib", "requests", "http"}


def make_wav(frames=b"\x01\x00" * 160, channels=1, width=2, rate=16000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(width)
        out.setframerate(rate)
        out.writeframes(frames)
    return buffer.getvalue()


GOOD = make_wav()


def network_imports(source):
    """Root modules of every network import anywhere in source, nested ones included."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module.split(".")[0])
    return found & NETWORK


def ticks(*values):
    return iter(values).__next__


class TtsBenchTests(unittest.TestCase):
    def setUp(self):
        fixtures = Path(__file__).resolve().parent / "fixtures"
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=fixtures)))
        self.root = self.folder / "build"
        self.out = self.root / "tts_bench"

    def run_one(self, result):
        def engine(text):
            if isinstance(result, Exception):
                raise result
            return result
        return bench.run_bench({"fake": engine}, ["Merhaba."], self.out, root=self.root, clock=ticks(0.0, 0.5))

    def test_corpus_covers_numbers_date_abbreviation_question_and_long(self):
        sentences = bench.load_sentences()
        self.assertEqual(len(sentences), 10)
        self.assertEqual(len(set(sentences)), 10)
        self.assertRegex(sentences[1], r"\d")
        self.assertRegex(sentences[2], r"\b\d{2}\.\d{2}\.\d{4}\b")
        self.assertRegex(sentences[3], r"\b[A-ZÇĞİÖŞÜ]{3,}\b")
        self.assertTrue(sentences[4].endswith("?") and sentences[7].endswith("?"))
        self.assertRegex(sentences[5], r"\d")
        self.assertGreaterEqual(len(sentences[8].split()), 20)

    def test_load_sentences_refuses_broken_phrase_files(self):
        path = self.folder / "phrases.json"

        def check(text):
            path.write_bytes(text.encode("utf-8", "surrogatepass"))
            self.assertIsInstance(bench.load_sentences(path), bench.Refused)

        each(self, HOSTILE_JSON + (deep_json(), "[]", '[{"id": "01", "text": "a"}]',
                                   '[' + ",".join(['{"id": "01", "text": "a"}'] * 10) + ']',
                                   '[' + ",".join(f'{{"id": "{n:02d}", "text": " "}}' for n in range(1, 11)) + ']'),
             check)
        self.assertIsInstance(bench.load_sentences(self.folder / "missing.json"), bench.Refused)

    def test_fake_engine_writes_wavs_and_table_without_network(self):
        calls = []

        def engine(text):
            calls.append(text)
            return GOOD

        with patch("socket.socket", side_effect=AssertionError("network")), patch(
            "subprocess.Popen", side_effect=AssertionError("subprocess")
        ):
            rows = bench.run_bench({"fake": engine}, ["Bir.", "İki?"], self.out, root=self.root,
                                   clock=ticks(0.0, 0.25, 1.0, 1.5))
        self.assertEqual(calls, ["Bir.", "İki?"])
        self.assertEqual([(row.first_audio_seconds, row.total_seconds) for row in rows], [(0.25, 0.25), (0.5, 0.5)])
        self.assertEqual((self.out / "fake" / "01.wav").read_bytes(), GOOD)
        self.assertEqual((self.out / "fake" / "02.wav").read_bytes(), GOOD)
        self.assertEqual((self.out / "results.csv").read_text(encoding="utf-8").splitlines(), [
            "candidate,sentence,first_audio_seconds,total_seconds,wav_path,status,detail,note",
            "fake,01,0.25,0.25,fake/01.wav,ok,,measured while lanes run",
            "fake,02,0.5,0.5,fake/02.wav,ok,,measured while lanes run",
        ])

    def test_broken_wav_is_hata_and_table_is_still_written(self):
        placeholder = GOOD[:40] + b"\xff\xff\xff\xff" + GOOD[44:]  # streamed WAV with unknown data size

        def check(data):
            rows = self.run_one(data)
            self.assertEqual([(row.status, row.wav_path, row.total_seconds) for row in rows], [("hata", "", None)])
            self.assertIn("fake,01,,,,hata,", (self.out / "results.csv").read_text(encoding="utf-8"))
            self.assertFalse((self.out / "fake" / "01.wav").exists())

        each(self, (b"", "RIFF", None, b"garbage" * 10, GOOD[:8] + b"AVI " + GOOD[12:], b"RIFX" + GOOD[4:],
                    make_wav(channels=2), make_wav(width=1, frames=b"\x80" * 160), make_wav(frames=b""),
                    make_wav(channels=2, width=1, frames=b"\x80" * 320),  # frame length fits: only the format check refuses
                    GOOD[:-10], placeholder, bytearray(GOOD[:44])), check)
        self.assertIsNone(bench.check_wav(bytearray(GOOD)))

    def test_raising_engine_is_hata_and_stale_wav_is_removed(self):
        stale = self.out / "fake" / "01.wav"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(GOOD)
        rows = self.run_one(RuntimeError("model crashed"))
        self.assertEqual((rows[0].status, rows[0].detail), ("hata", "engine failed: RuntimeError"))
        self.assertFalse(stale.exists())
        self.assertTrue((self.out / "results.csv").is_file())

    def test_writing_outside_build_is_refused(self):
        self.root.mkdir()
        before = sorted(self.folder.iterdir())

        def check(out):
            self.assertIsInstance(bench.run_bench({"fake": lambda text: GOOD}, ["a"], out, root=self.root,
                                                  clock=ticks(0.0, 1.0)), bench.Refused)
            self.assertEqual(sorted(self.folder.iterdir()), before)
            self.assertEqual(list(self.root.iterdir()), [])

        each(self, (self.folder / "outside", self.root / ".." / "x", self.folder.parent / "elsewhere",
                    "\\\\host\\share\\x", self.root / "a:stream", self.root / "con"), check)

    def test_hostile_candidate_names_are_refused_before_any_write(self):
        def check(name):
            self.assertIsInstance(bench.run_bench({name: lambda text: GOOD}, ["a"], self.out, root=self.root),
                                  bench.Refused)
            self.assertIsInstance(bench.process_engine(name), bench.Refused)
            self.assertFalse(self.out.exists())

        with patch("subprocess.Popen", side_effect=AssertionError("subprocess")):
            each(self, HOSTILE_PATH_PARTS + ("con", "nul", "com1", "lpt9", "", "A", "x" * 41, None, 1), check)

    def test_hostile_text_reaches_the_engine_unchanged(self):
        texts = [text for text in HOSTILE_TEXT if isinstance(text, str)]
        calls = []
        rows = bench.run_bench({"fake": lambda text: calls.append(text) or GOOD}, texts, self.out,
                               root=self.root, clock=lambda: 0.0)
        self.assertEqual(calls, texts)
        self.assertEqual({row.status for row in rows}, {"ok"})

    def test_wrong_type_phrase_paths_are_refused(self):
        each(self, (None, 5, 1.5, b"phrases.json", ["phrases.json"], object(), "", "a\0b", self.folder),
             lambda path: self.assertIsInstance(bench.load_sentences(path), bench.Refused))

    def test_wrong_type_engine_settings_are_refused(self):
        with patch("subprocess.Popen", side_effect=AssertionError("subprocess")):
            each(self, ({"models": None}, {"models": 5}, {"models": [self.folder]}, {"models": object()},
                        {"venv": None}, {"venv": 5}, {"venv": [self.folder]}, {"venv": object()},
                        {"timeout": None}, {"timeout": "600"}, {"timeout": True}, {"timeout": 0},
                        {"timeout": -1.0}, {"timeout": float("nan")}, {"timeout": float("inf")},
                        {"timeout": 10**400}, {"timeout": 10**4000}, {"timeout": bench.MAX_TIMEOUT + 1}),
                 lambda settings: self.assertIsInstance(bench.process_engine("fake", **settings), bench.Refused))
        self.assertTrue(callable(bench.process_engine("fake", venv=self.folder, models=self.folder, timeout=1)))
        self.assertTrue(callable(bench.process_engine("fake", venv=self.folder, models=self.folder,
                                                      timeout=bench.MAX_TIMEOUT)))

    def test_bad_or_failing_clock_is_refused_and_leaves_no_table(self):
        def boom():
            raise RuntimeError("clock")

        def check(clock):
            self.out.mkdir(parents=True, exist_ok=True)
            (self.out / "results.csv").write_text("old run", encoding="utf-8")
            rows = bench.run_bench({"fake": lambda text: GOOD}, ["a", "b"], self.out, root=self.root, clock=clock)
            self.assertIsInstance(rows, bench.Refused)
            self.assertFalse((self.out / "results.csv").exists())

        class Tick(float):
            pass

        each(self, (boom, ticks(0.0, 1.0), lambda: "now", lambda: None, lambda: float("nan"), lambda: float("inf"),
                    lambda: -float("inf"), lambda: True, lambda: 10**400, lambda: Tick(1.0),
                    ticks(1.0, 0.0, 2.0, 1.0), ticks(-1e308, 1e308, 0.0, 1.0)), check)  # backwards; overflows to inf
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "results.csv").write_text("old run", encoding="utf-8")
        each(self, (None, 5, "clock"), lambda clock: self.assertIsInstance(
            bench.run_bench({"fake": lambda text: GOOD}, ["a"], self.out, root=self.root, clock=clock), bench.Refused))
        self.assertEqual((self.out / "results.csv").read_text(encoding="utf-8"), "old run")  # refused before any write

    def test_main_refuses_wrong_argv_with_exit_2_and_never_starts_a_process(self):
        def check(argv):
            raw = io.BytesIO()
            console = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")  # a Windows console
            with redirect_stdout(console):
                self.assertEqual(bench.main(argv), 2)
            console.flush()
            self.assertTrue(raw.getvalue().strip())

        with patch("subprocess.Popen", side_effect=AssertionError("subprocess")), patch.object(
            bench, "run_bench", side_effect=AssertionError("run_bench")
        ):
            each(self, (5, "fake", b"fake", {"fake": 1}, {"fake"}, iter(["fake"]), [None], [5], ["şarkı"],
                        ("Ünlü",), ["fake", "../x"], ["‮"]), check)

    def test_hostile_objects_are_refused_never_raised(self):
        class Path_(object):
            def __fspath__(self):
                raise RuntimeError("fspath")

        class Int(int):
            def __gt__(self, other):
                raise RuntimeError("compare")
            __lt__ = __gt__

        class Rows(list):
            def __iter__(self):
                raise RuntimeError("iter")

        class Table(dict):
            def items(self):
                raise RuntimeError("items")

        class Name(str):
            def __hash__(self):
                raise RuntimeError("hash")

        class Wav(bytes):
            def __getitem__(self, key):
                raise RuntimeError("getitem")

            def __len__(self):
                raise RuntimeError("len")

        fake = {"fake": lambda text: GOOD}
        with patch("subprocess.Popen", side_effect=AssertionError("subprocess")):
            calls = (lambda: bench.load_sentences(Path_()),
                     lambda: bench.process_engine("fake", timeout=Int(5)),
                     lambda: bench.process_engine("fake", models=Path_()),
                     lambda: bench.process_engine("fake", venv=Path_()),
                     lambda: bench.run_bench(fake, ["a"], Path_(), root=self.root),
                     lambda: bench.run_bench(fake, ["a"], self.out, root=Path_()),
                     lambda: bench.run_bench(fake, Rows(["a"]), self.out, root=self.root),
                     lambda: bench.run_bench(Table(fake), ["a"], self.out, root=self.root))
            each(self, calls, lambda call: self.assertIsInstance(call(), bench.Refused))
            with redirect_stdout(io.StringIO()):
                each(self, (Rows(["fake"]), [Name("fake")]), lambda argv: self.assertEqual(bench.main(argv), 2))
        self.assertIsNone(bench.check_wav(Wav(GOOD)))  # checks the real bytes, never the raising __len__/__getitem__
        self.assertIsInstance(bench.check_wav(Wav(b"x")), bench.Refused)

    def test_engine_output_is_checked_and_written_once(self):
        class Flip(bytes):  # valid on the first read, garbage after
            reads = 0

            def __bytes__(self):
                Flip.reads += 1
                return GOOD if Flip.reads == 1 else b"garbage"

        class Wav(bytes):
            def __getitem__(self, key):
                raise RuntimeError("getitem")

        rows = bench.run_bench({"a": lambda text: Flip(), "b": lambda text: Wav(b"x")}, ["s"], self.out,
                               root=self.root, clock=lambda: 0.0)
        self.assertEqual([(row.candidate, row.status) for row in rows], [("a", "ok"), ("b", "hata")])
        self.assertEqual((self.out / "a" / "01.wav").read_bytes(), GOOD)

    def test_unprintable_timing_refuses_and_leaves_no_half_table(self):
        class Loud(float):
            def __repr__(self):
                raise RuntimeError("repr")
            __str__ = __repr__

        class Clock(float):
            def __sub__(self, other):
                return Loud(1.0)

        result = bench.run_bench({"fake": lambda text: GOOD}, ["a"], self.out, root=self.root, clock=lambda: Clock(0.0))
        self.assertIsInstance(result, bench.Refused)
        self.assertFalse((self.out / "results.csv").exists())

    def test_link_at_an_output_path_is_replaced_never_followed(self):
        secret = self.folder / "secret.txt"

        def plant(case):
            kind, at = case
            at.parent.mkdir(parents=True, exist_ok=True)
            at.unlink(missing_ok=True)
            secret.write_bytes(b"outside")
            if kind == "hard":
                at.hardlink_to(secret)  # needs no rights on NTFS: this variant always runs
            else:
                try:
                    at.symlink_to(secret)
                except OSError:  # symlinks need developer mode on Windows; the run below is still checked
                    pass
            rows = self.run_one(GOOD)
            self.assertEqual([row.status for row in rows], ["ok"])
            self.assertEqual(secret.read_bytes(), b"outside")
            self.assertFalse(at.is_symlink())
            self.assertEqual((self.out / "fake" / "01.wav").read_bytes(), GOOD)
            self.assertTrue((self.out / "results.csv").read_text(encoding="utf-8").startswith("candidate,"))

        wav, table = self.out / "fake" / "01.wav", self.out / "results.csv"
        each(self, (("hard", wav), ("symbolic", wav), ("hard", table), ("symbolic", table)), plant)

    def test_link_planted_after_the_unlink_is_never_followed(self):
        secret = self.folder / "secret.txt"
        secret.write_bytes(b"outside")
        wav = self.out / "fake" / "01.wav"
        wav.parent.mkdir(parents=True)
        wav.hardlink_to(secret)
        with patch.object(bench.Path, "unlink", lambda path, missing_ok=False: None):  # the link survives the unlink
            rows = self.run_one(GOOD)
        self.assertEqual([(row.status, row.detail) for row in rows], [("hata", "WAV not written: FileExistsError")])
        self.assertEqual(secret.read_bytes(), b"outside")

    def test_candidate_folder_swapped_during_the_engine_call_is_refused(self):
        outside = self.folder / "outside"
        outside.mkdir()
        (outside / "01.wav").write_bytes(b"keep")

        def swap(result):
            def engine(text):
                self.out.mkdir(parents=True, exist_ok=True)
                link = self.out / ("a" if result else "b")
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(outside), str(link))
                else:
                    link.symlink_to(outside, target_is_directory=True)
                if not result:
                    raise RuntimeError("crash")
                return result
            return engine

        rows = bench.run_bench({"a": swap(GOOD), "b": swap(None)}, ["s"], self.out, root=self.root, clock=lambda: 0.0)
        self.assertEqual([(row.status, row.detail) for row in rows], [
            ("hata", "WAV not written: OSError (old WAV left)"), ("hata", "engine failed: RuntimeError (old WAV left)")])
        self.assertEqual(sorted(path.name for path in outside.iterdir()), ["01.wav"])
        self.assertEqual((outside / "01.wav").read_bytes(), b"keep")

    def test_review_probes_link_to_a_sibling_parent_swap_and_engine_exit(self):
        def link_dir(link, target):
            link.parent.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(target), str(link))
            else:
                link.symlink_to(target, target_is_directory=True)

        sibling, outside = self.root / "sibling", self.folder / "outside"
        sibling.mkdir(parents=True)
        outside.mkdir()
        link_dir(self.out / "a", sibling)  # P5: inside build/ but outside out/
        refused = bench.run_bench({"a": lambda text: GOOD}, ["s"], self.out, root=self.root, clock=lambda: 0.0)
        self.assertTrue(refused.reason.startswith("refused path"), refused)
        self.assertEqual(list(sibling.iterdir()), [])

        out = self.root / "x" / "out"  # P7: the parent of out swapped during the engine call

        def swap(text):
            link_dir(self.root / "x", outside)
            return GOOD

        refused = bench.run_bench({"a": swap}, ["s"], out, root=self.root, clock=lambda: 0.0)
        self.assertEqual(refused, bench.Refused("table not written: OSError"))
        self.assertEqual(list(outside.iterdir()), [])

        def leave(text):  # P8: a candidate calling sys.exit is one "hata" row
            raise SystemExit(3)

        rows = bench.run_bench({"b": leave}, ["s"], self.root / "y", root=self.root, clock=lambda: 0.0)
        self.assertEqual([(row.status, row.detail) for row in rows], [("hata", "engine failed: SystemExit")])

    def test_huge_or_unprintable_names_are_refused_never_raised(self):
        deep = []
        for _ in range(100_000):
            deep = [deep]

        class Loud:
            def __repr__(self):
                raise RuntimeError("repr")

        class LoudName(str):
            __repr__ = Loud.__repr__

            def __hash__(self):
                raise RuntimeError("hash")

        def check(name):
            self.assertIsInstance(bench.process_engine(name), bench.Refused)
            try:
                hash(name)
            except Exception:
                return
            self.assertIsInstance(bench.run_bench({name: lambda text: GOOD}, ["a"], self.out, root=self.root),
                                  bench.Refused)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(bench.main([name]), 2)
            self.assertFalse(self.out.exists())

        with patch("subprocess.Popen", side_effect=AssertionError("subprocess")):
            for index, name in enumerate((10**5000, -10**5000, deep, Loud(), LoudName("fake"), 2.5, b"fake")):
                with self.subTest(index=index):  # not each(): it reprs the case, which is what these names break
                    check(name)

    def test_empty_run_is_refused_and_keeps_the_previous_table(self):
        self.out.mkdir(parents=True)
        table = self.out / "results.csv"
        table.write_text("old run", encoding="utf-8")

        def check_main(argv):
            with redirect_stdout(io.StringIO()) as shown:
                self.assertEqual(bench.main(argv), 2)
            self.assertIn("usage", shown.getvalue())

        with patch.object(bench, "run_bench", side_effect=AssertionError("run_bench")), patch.object(
            bench, "load_sentences", side_effect=AssertionError("load_sentences")
        ):
            each(self, ([], ()), check_main)
        fake = {"fake": lambda text: GOOD}
        each(self, (({}, ["a"]), (fake, []), (fake, ())), lambda case: self.assertEqual(
            bench.run_bench(*case, self.out, root=self.root, clock=lambda: 0.0),
            bench.Refused("name at least one candidate and one sentence")))
        self.assertEqual(table.read_text(encoding="utf-8"), "old run")
        refused = bench.run_bench({}, ["a"], self.folder / "outside", root=self.root)  # path is checked first
        self.assertTrue(refused.reason.startswith("refused path"), refused)
        self.assertEqual(table.read_text(encoding="utf-8"), "old run")

    def test_bench_module_has_no_network_import(self):
        def check(source):
            self.assertTrue(network_imports(source), source)

        each(self, ("import socket", "import urllib.request", "from http import client", "import requests as r",
                    "def f():\n    from socket import create_connection"), check)
        self.assertEqual(network_imports("from .socket import x\nimport sockets"), set())
        source = Path(bench.__file__).read_text(encoding="utf-8")
        self.assertEqual(network_imports(source), set())
        self.assertIsNone(re.search(r"__import__|importlib", source))


if __name__ == "__main__":
    unittest.main()
