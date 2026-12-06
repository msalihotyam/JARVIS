"""STTENGINE1: the dictation STT engine comes from talk\\state\\service.json (read only), run through engine_proc.

Temp roots, an empty fake interpreter and a fake worker script only; no process starts (engine_proc.build is
lazy), no network, no model, never the real ~/.jarvis, data/ or talk/ folder.
"""
import ast
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import engine_proc
from jarvis.face import dictation
from jarvis.face import service_config as sc
from tests.adversarial import HOSTILE_PATH_PARTS, each

BIN, EXE = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")


class _Root(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)  # long names: an 8.3 TEMP would be refused
        self.talk = Path(self.root) / "talk"
        os.makedirs(self.talk / "state")
        self.venv = os.path.join(self.root, "venv")
        os.makedirs(os.path.join(self.venv, BIN))
        self.python = os.path.join(self.venv, BIN, EXE)
        self.script = os.path.join(self.root, "worker.py")
        self.model = os.path.join(self.root, "model")
        os.makedirs(self.model)
        for name in (self.python, self.script):
            Path(name).write_bytes(b"")
        self.config = str(self.talk / "state" / "service.json")

    def stt(self, **changes):
        section = {"python": self.python, "script": self.script, "model_dir": self.model}
        section.update(changes)
        return {k: v for k, v in section.items() if v is not None}

    def write(self, data):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
        Path(self.config).write_bytes(raw)

    def start(self, factory=None):
        """default_transcriber(talk) -> (transcriber, printed lines, factory calls)."""
        calls, real = [], engine_proc.stt

        def fake(*args, **kwargs):
            calls.append((args, kwargs))
            return (factory or real)(*args, **kwargs)

        out = io.StringIO()
        with mock.patch.object(dictation.engine_proc, "stt", fake), contextlib.redirect_stdout(out):
            got = dictation.default_transcriber(self.talk)
        if got is not None:
            self.addCleanup(got.close)
        return got, out.getvalue().splitlines(), calls

    def assert_no_engine(self, transcriber):
        self.assertIsNotNone(transcriber)
        self.assertIsNone(transcriber._engine)
        self.assertEqual(getattr(transcriber.submit(b"RIFF"), "reason", None), "no_engine")


class SttConfigTests(_Root):
    def test_no_stt_section_is_todays_engine_less_queue_and_prints_nothing(self):
        for data in (None, {}, {"net": {"port": 50000}}):
            with self.subTest(data=data):
                if data is not None:
                    self.write(data)
                got, lines, calls = self.start()
                self.assert_no_engine(got)
                self.assertEqual((lines, calls), ([], []))
                got.close()
        self.assertEqual((sc.ServiceConfig().stt, sc.ServiceConfig().stt_refused), ((), ""))  # no default
        self.assertEqual(sc.load(self.config), sc.ServiceConfig(port=50000))

    def test_a_valid_section_gives_the_venv_script_and_model_folder(self):
        self.write({"stt": self.stt()})
        self.assertEqual(sc.load(self.config).stt, (self.venv, self.script, self.model))

    def test_a_relative_path_is_no_engine_and_one_warning_line_without_path_text(self):
        for key, value in (("python", os.path.join("venv", BIN, EXE)), ("script", "worker.py"),
                           ("model_dir", "model"), ("model_dir", "\\model" if os.name == "nt" else "model/")):
            with self.subTest(key=key, value=value):
                self.write({"stt": self.stt(**{key: value})})
                got, lines, calls = self.start()
                self.assert_no_engine(got)
                self.assertEqual(lines, ["stt: no_engine relative_path"])
                self.assertEqual(calls, [])
                for text in (self.root, "venv", "worker", "model_dir", EXE):
                    self.assertNotIn(text, lines[0])
                got.close()

    def test_a_symlinked_or_junctioned_model_dir_or_parent_is_refused(self):
        link = os.path.join(self.root, "link")
        try:
            os.symlink(self.model, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            try:
                import _winapi
                _winapi.CreateJunction(self.model, link)
            except (ImportError, OSError):
                self.skipTest("no symlink or junction allowed here")
        os.makedirs(os.path.join(self.model, "inner"))
        for model_dir in (link, os.path.join(link, "inner")):
            with self.subTest(model_dir=model_dir):
                self.write({"stt": self.stt(model_dir=model_dir)})
                self.assertEqual(sc.load(self.config).stt_refused, "link_path")
                got, lines, calls = self.start()
                self.assert_no_engine(got)
                self.assertEqual((lines, calls), (["stt: no_engine link_path"], []))
                got.close()

    def test_a_broken_section_turns_the_engine_off_but_the_service_still_starts(self):
        long = "C:\\" + "a" * 300 if os.name == "nt" else "/" + "a" * 300
        cases = [([], "wrong_type"), ("x", "wrong_type"), (None, "wrong_type"), (1, "wrong_type"),
                 ({}, "missing_key"), (self.stt(script=None), "missing_key"),
                 ({**self.stt(), "extra": "x"}, "unknown_key"), (self.stt(script=7), "wrong_type"),
                 (self.stt(script=""), "bad_value"), (self.stt(script=self.script + "\x00"), "bad_value"),
                 (self.stt(model_dir=long), "bad_value"),
                 (self.stt(model_dir=os.path.join(self.root, "absent")), "missing_path"),
                 (self.stt(model_dir=self.script), "missing_path"), (self.stt(script=self.model), "missing_path"),
                 (self.stt(python=self.script), "python_not_in_venv")]

        def check(case):
            section, reason = case
            self.write({"net": {"port": 50000}, "stt": section})
            config = sc.load(self.config)
            self.assertIsInstance(config, sc.ServiceConfig)  # the host's start check passes
            self.assertEqual((config.port, config.stt, config.stt_refused), (50000, (), reason))
            got, lines, calls = self.start()
            self.assert_no_engine(got)
            self.assertEqual((lines, calls), ([f"stt: no_engine {reason}"], []))
            got.close()

        each(self, cases, check)
        raw = b'{"stt": {"python": "%s", "python": "%s", "script": "", "model_dir": ""}}' % (
            (json.dumps(self.python)[1:-1].encode(),) * 2)
        self.write(raw)
        self.assertEqual(sc.load(self.config).stt_refused, "duplicate_key")

    def test_hostile_path_parts_never_give_an_engine(self):
        def check(part):
            self.write({"stt": self.stt(model_dir=self.root + os.sep + part)})  # join would drop root on "\\"
            config = sc.load(self.config)
            if isinstance(config, sc.ServiceConfig):
                self.assertEqual(config.stt, ())
                self.assertNotEqual(config.stt_refused, "")

        each(self, HOSTILE_PATH_PARTS, check)

    def test_a_broken_file_gives_the_engine_less_queue_and_no_extra_line(self):
        for raw in (b"{", b'{"stt": {"token": "x"}}', b"\xff"):
            with self.subTest(raw=raw):
                self.write(raw)
                self.assertIsInstance(sc.load(self.config), sc.Refusal)
                got, lines, calls = self.start()
                self.assert_no_engine(got)
                self.assertEqual((lines, calls), ([], []))
                got.close()

    def test_the_config_file_is_only_read(self):
        self.write({"stt": self.stt()})
        before = (Path(self.config).read_bytes(), os.stat(self.config).st_mtime_ns)
        got, _, _ = self.start()
        self.assertIsNotNone(got)
        self.assertEqual((Path(self.config).read_bytes(), os.stat(self.config).st_mtime_ns), before)


class SttEngineWiringTests(_Root):
    def test_the_worker_gets_the_engine_proc_args_and_the_stt_timeout(self):
        self.write({"stt": self.stt()})
        got, lines, calls = self.start()
        self.assertEqual(lines, [])
        self.assertEqual(calls, [((self.venv, self.script), {
            "args": ("--adapter", "faster_whisper", "--model-dir", self.model,
                     "--spool-root", str(self.talk / "stt")),
            "timeout": engine_proc.TIMEOUTS["stt"]})])
        self.assertEqual(engine_proc.TIMEOUTS["stt"], 120.0)
        self.assertIsInstance(got._engine, engine_proc.Stt)  # built lazily: no process yet

    def test_the_glossary_corrector_stays_as_today(self):
        self.write({"stt": self.stt()})
        got, _, _ = self.start()
        self.assertIsNone(got._corrector)  # TALKGLOSS1 is wired nowhere on this path today; unchanged

    def test_an_engine_proc_refusal_is_no_engine_and_its_detail_never_printed(self):
        self.write({"stt": self.stt()})
        refused = engine_proc.Refused("no_engine", detail=self.root)
        got, lines, calls = self.start(factory=lambda *a, **k: refused)
        self.assert_no_engine(got)
        self.assertEqual(len(calls), 1)
        self.assertEqual(lines, ["stt: no_engine no_engine"])
        odd = engine_proc.Refused(self.root, detail=self.root)
        got.close()
        got, lines, _ = self.start(factory=lambda *a, **k: odd)
        self.assertEqual(lines, ["stt: no_engine refused"])

    def test_two_setups_on_one_talk_folder_get_one_queue(self):
        # CK10: the host and a second start race for the same spool; exactly one wins, neither raises
        self.write({"stt": self.stt()})
        barrier, results = threading.Barrier(2), []

        def run():
            barrier.wait()
            results.append(dictation.default_transcriber(self.talk))

        with contextlib.redirect_stdout(io.StringIO()):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        won = [r for r in results if r is not None]
        for r in won:
            self.addCleanup(r.close)
        self.assertEqual((len(results), len(won)), (2, 1))


class SttStaticTests(unittest.TestCase):
    def test_dictation_imports_no_process_or_os_module(self):
        source = Path(dictation.__file__).read_text(encoding="utf-8")
        used = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                used |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                used.add(node.module or "")
        for module in ("subprocess", "os", "socket", "multiprocessing", "jarvis.talk_glossary"):
            self.assertNotIn(module, used)
        self.assertNotIn("subprocess", source)


if __name__ == "__main__":
    unittest.main()
