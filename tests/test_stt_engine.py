"""STTENGINE1 + STTENGINE1FIX: the dictation STT engine comes only from the protected <home>\\.jarvis\\stt.json
(read only, spec A1/A3), never from talk\\state\\service.json, and a broken one never stops the service.

Temp roots stand in for the profile folder (home is always injected), an empty fake interpreter and a fake worker
script only; no process starts (engine_proc.build is lazy), no network, no model, never the real ~/.jarvis, data/
or talk/ folder.
"""
import ast
import contextlib
import functools
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import engine_proc
from jarvis.face import dictation, service_host
from jarvis.face import service_config as sc
from tests.adversarial import HOSTILE_PATH_PARTS, each, narrow_stdout
from tests.test_face_service_host import fakes

BIN, EXE = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")


def _link(target, link):
    """A directory symlink, else a junction; False when neither is allowed here."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        try:
            import _winapi
            _winapi.CreateJunction(target, link)
            return True
        except (ImportError, OSError):
            return False


class _Root(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)  # long names: an 8.3 TEMP would be refused; also the fake home
        self.talk = Path(self.root) / "talk"
        os.makedirs(self.talk / "state")
        self.home = os.path.join(self.root, "home")  # the fake profile folder
        os.makedirs(os.path.join(self.home, ".jarvis"))
        self.venv = os.path.join(self.root, "venv")
        os.makedirs(os.path.join(self.venv, BIN))
        self.python = os.path.join(self.venv, BIN, EXE)
        self.script = os.path.join(self.root, "worker.py")
        self.model = os.path.join(self.root, "model")
        os.makedirs(self.model)
        for name in (self.python, self.script):
            Path(name).write_bytes(b"")
        self.config = os.path.join(self.home, ".jarvis", "stt.json")

    def stt(self, **changes):
        section = {"python": self.python, "script": self.script, "model_dir": self.model}
        section.update(changes)
        return {k: v for k, v in section.items() if v is not None}

    def write(self, data, path=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
        Path(path or self.config).write_bytes(raw)

    def start(self, factory=None, home=None):
        """default_transcriber(talk, home) -> (transcriber, printed lines, factory calls)."""
        calls, real = [], engine_proc.stt

        def fake(*args, **kwargs):
            calls.append((args, kwargs))
            return (factory or real)(*args, **kwargs)

        out = io.StringIO()
        with mock.patch.object(dictation.engine_proc, "stt", fake), contextlib.redirect_stdout(out):
            got = dictation.default_transcriber(self.talk, home=self.home if home is None else home)
        if got is not None:
            self.addCleanup(got.close)
        return got, out.getvalue().splitlines(), calls

    def assert_no_engine(self, transcriber):
        self.assertIsNotNone(transcriber)
        self.assertIsNone(transcriber._engine)
        self.assertEqual(getattr(transcriber.submit(b"RIFF"), "reason", None), "no_engine")


class SttConfigTests(_Root):
    def test_no_file_is_todays_engine_less_queue_and_prints_nothing(self):
        self.assertEqual(sc.load_stt(self.config), ((), ""))
        got, lines, calls = self.start()
        self.assert_no_engine(got)
        self.assertEqual((lines, calls), ([], []))
        self.assertFalse(hasattr(sc.ServiceConfig(), "stt"))  # the service's own file has no engine field

    def test_a_valid_file_gives_the_venv_script_and_model_folder(self):
        self.write(self.stt())
        self.assertEqual(sc.load_stt(self.config), ((self.venv, self.script, self.model), ""))

    def test_a_relative_path_is_no_engine_and_one_warning_line_without_path_text(self):
        for key, value in (("python", os.path.join("venv", BIN, EXE)), ("script", "worker.py"),
                           ("model_dir", "model"), ("model_dir", "\\model" if os.name == "nt" else "model/")):
            with self.subTest(key=key, value=value):
                self.write(self.stt(**{key: value}))
                got, lines, calls = self.start()
                self.assert_no_engine(got)
                self.assertEqual(lines, ["stt: no_engine relative_path"])
                self.assertEqual(calls, [])
                for text in (self.root, "venv", "worker", "model_dir", EXE):
                    self.assertNotIn(text, lines[0])
                got.close()

    def test_a_symlinked_or_junctioned_model_dir_or_parent_is_refused(self):
        link = os.path.join(self.root, "link")
        if not _link(self.model, link):
            self.skipTest("no symlink or junction allowed here")
        os.makedirs(os.path.join(self.model, "inner"))
        for model_dir in (link, os.path.join(link, "inner")):
            with self.subTest(model_dir=model_dir):
                self.write(self.stt(model_dir=model_dir))
                self.assertEqual(sc.load_stt(self.config), ((), "link_path"))
                got, lines, calls = self.start()
                self.assert_no_engine(got)
                self.assertEqual((lines, calls), (["stt: no_engine link_path"], []))
                got.close()

    def test_a_broken_section_turns_the_engine_off_with_one_line(self):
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
            self.write(json.dumps(section).encode("utf-8"))
            self.assertEqual(sc.load_stt(self.config), ((), reason))
            got, lines, calls = self.start()
            self.assert_no_engine(got)
            self.assertEqual((lines, calls), ([f"stt: no_engine {reason}"], []))
            got.close()

        each(self, cases, check)

    def test_hostile_path_parts_never_give_an_engine(self):
        def check(part):
            self.write(self.stt(model_dir=self.root + os.sep + part))  # join would drop root on "\\"
            stt, reason = sc.load_stt(self.config)
            self.assertEqual(stt, ())
            self.assertNotEqual(reason, "")

        each(self, HOSTILE_PATH_PARTS, check)

    def test_a_broken_file_is_no_engine_and_one_line(self):
        py = json.dumps(self.python)[1:-1].encode()
        cases = [(b"{", "malformed"), (b"[" * min(sc.MAX_FILE_BYTES, 50_000), "malformed"), (b'{"python": NaN}', "malformed"),
                 (b"\xff", "not_utf8"), (b" " * (sc.MAX_FILE_BYTES + 1), "too_large"),
                 (b'{"token": "x"}', "unknown_key"),
                 (b'{"python": "%s", "python": "%s", "script": "", "model_dir": ""}' % (py, py), "duplicate_key")]

        def check(case):
            raw, reason = case
            self.write(raw)
            self.assertEqual(sc.load_stt(self.config), ((), reason))
            got, lines, calls = self.start()
            self.assert_no_engine(got)
            self.assertEqual((lines, calls), ([f"stt: no_engine {reason}"], []))
            got.close()

        each(self, cases, check)
        os.remove(self.config)
        os.makedirs(self.config)  # a folder where the file should be
        got, lines, _ = self.start()
        self.assert_no_engine(got)
        self.assertEqual(lines, ["stt: no_engine unreadable"])

    def test_a_linked_jarvis_folder_or_file_is_refused(self):
        self.write(self.stt())
        home = os.path.join(self.root, "home2")
        os.makedirs(home)
        if not _link(os.path.join(self.home, ".jarvis"), os.path.join(home, ".jarvis")):
            self.skipTest("no symlink or junction allowed here")
        self.assertEqual(sc.load_stt(sc.stt_path(home)), ((), "link_path"))
        got, lines, calls = self.start(home=home)
        self.assert_no_engine(got)
        self.assertEqual((lines, calls), (["stt: no_engine link_path"], []))
        other = os.path.join(self.root, "other")
        os.makedirs(os.path.join(other, ".jarvis"))
        try:
            os.symlink(self.config, sc.stt_path(other))
        except (OSError, NotImplementedError):
            return  # file symlinks need a privilege; the folder case above is the reachable one
        self.assertEqual(sc.load_stt(sc.stt_path(other)), ((), "link_path"))

    def test_a_bad_home_is_bad_path(self):
        for home in ("~", "relative", "", self.root + os.sep + ".." + os.sep + "x", "C:\\" + "a" * 300):
            with self.subTest(home=home):
                got, lines, calls = self.start(home=home)
                self.assert_no_engine(got)
                self.assertEqual((lines, calls), (["stt: no_engine bad_path"], []))
                got.close()
        for path in (os.path.join(self.root, ".jarvis", "service.json"), os.path.join(self.root, "stt.json"),
                     self.config + "\x00", 7, None):
            with self.subTest(path=path):
                stt, reason = sc.load_stt(path)
                self.assertEqual(stt, ())
                self.assertIn(reason, ("bad_path", "unreadable"))

    def test_the_config_file_is_only_read(self):
        self.write(self.stt())
        before = (Path(self.config).read_bytes(), os.stat(self.config).st_mtime_ns)
        got, _, _ = self.start()
        self.assertIsNotNone(got)
        self.assertEqual((Path(self.config).read_bytes(), os.stat(self.config).st_mtime_ns), before)


class SttLocationTests(_Root):
    def test_the_path_is_home_dot_jarvis_stt_json(self):
        self.write(self.stt())
        with mock.patch.object(sc.os.path, "expanduser", return_value=self.home) as home, \
                mock.patch.dict(os.environ, {"JARVIS_STT": os.path.join(self.root, "nowhere.json")}):
            self.assertEqual(sc.stt_path(), self.config)
            got, lines, calls = self.start()  # injected home; then the default home:
            got.close()
            calls_default = []
            with mock.patch.object(dictation.engine_proc, "stt", lambda *a, **k: calls_default.append(a)):
                default = dictation.default_transcriber(self.talk)
        self.addCleanup(default.close)
        home.assert_called_with("~")
        self.assertEqual((len(calls), len(calls_default)), (1, 1))
        self.assertEqual(calls_default[0], (self.venv, self.script))

    def test_service_json_never_selects_an_engine(self):
        service = str(self.talk / "state" / "service.json")
        self.write({"stt": self.stt()}, service)
        self.assertEqual(sc.load(service), sc.Refusal("unknown_key", "stt"))
        got, lines, calls = self.start()  # no stt.json under home: service.json is never consulted
        self.assert_no_engine(got)
        self.assertEqual((lines, calls), ([], []))

    def test_no_environment_override_exists(self):
        source = Path(sc.__file__).read_text(encoding="utf-8")
        for text in ("os.environ", "getenv", "expandvars"):
            self.assertNotIn(text, source)
        self.assertEqual(source.count("expanduser("), 1)


class SttHostStartTests(_Root):
    def test_a_broken_stt_file_never_stops_the_service(self):
        cases = [(b"{", "malformed"), (b"\xff", "not_utf8"), (b'{"python": 1}', "missing_key"),
                 (b'{"token": "x"}', "unknown_key")]

        def check(case):
            raw, reason = case
            self.write(raw)
            parts, _ = fakes([], dictation=functools.partial(dictation.default_transcriber, home=self.home))
            quit = threading.Event()
            quit.set()
            with narrow_stdout() as out:
                code = service_host.main(["--root", self.root], parts=parts, quit=quit)
                out.flush()
            lines = out.buffer.getvalue().decode("cp1252").splitlines()
            self.assertEqual((code, lines[-1]), (0, "stopped"))
            self.assertIn("running", lines)
            self.assertEqual([line for line in lines if line.startswith("stt:")], [f"stt: no_engine {reason}"])
            self.assertFalse(any(line.startswith("start_failure") for line in lines))

        each(self, cases, check)


class SttEngineWiringTests(_Root):
    def test_the_worker_gets_the_engine_proc_args_and_the_stt_timeout(self):
        self.write(self.stt())
        got, lines, calls = self.start()
        self.assertEqual(lines, [])
        self.assertEqual(calls, [((self.venv, self.script), {
            "args": ("--adapter", "faster_whisper", "--model-dir", self.model,
                     "--spool-root", str(self.talk / "stt")),
            "timeout": engine_proc.TIMEOUTS["stt"]})])
        self.assertEqual(engine_proc.TIMEOUTS["stt"], 120.0)
        self.assertIsInstance(got._engine, engine_proc.Stt)  # built lazily: no process yet

    def test_the_glossary_corrector_stays_as_today(self):
        self.write(self.stt())
        got, _, _ = self.start()
        self.assertIsNone(got._corrector)  # TALKGLOSS1 is wired nowhere on this path today; unchanged

    def test_an_engine_proc_refusal_is_no_engine_and_its_detail_never_printed(self):
        self.write(self.stt())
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
        self.write(self.stt())
        barrier, results = threading.Barrier(2), []

        def run():
            barrier.wait()
            results.append(dictation.default_transcriber(self.talk, home=self.home))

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
        self.assertNotIn("service.json", source.replace("never talk/state/service.json", ""))


if __name__ == "__main__":
    unittest.main()
