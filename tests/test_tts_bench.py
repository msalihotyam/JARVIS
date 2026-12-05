import ast
import io
import re
import tempfile
import unittest
import wave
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
