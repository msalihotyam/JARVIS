"""STTENGINE1FIX2 (ÖN K63): the ONE engine configuration file <home>\\.jarvis\\engines.json and its ONE loader.

Top-level "stt" and "tts" only; a broken file is no engine for every engine, a broken or missing section only for
its own; "tts" (TTSENGINE1) is the stt path rules plus a voice name. Temp roots and empty fake files only: no
process, network or model, never the real ~/.jarvis, data/ or talk/ folder.
"""
import ast
import builtins
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from jarvis import engine_conf
from jarvis.face import dictation
from jarvis.face import service_config as sc
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests.test_stt_engine import _link, _Root

ROOT = Path(__file__).resolve().parents[1]
OFF = ((), "")


_CONFIG = object()  # None is itself a hostile path


class _Conf(_Root):
    def load(self, path=_CONFIG):
        return engine_conf.load(self.config if path is _CONFIG else path)

    def assert_all(self, reason, path=_CONFIG):
        """Every engine gets the same file-level answer."""
        self.assertEqual(self.load(path), {"stt": ((), reason), "tts": ((), reason)})

    def good(self):
        return (self.venv, self.script, self.model), ""


class EngineConfFileTests(_Conf):
    def test_a_valid_stt_section_gives_the_venv_script_and_model_folder(self):
        self.write({"stt": self.stt()})
        self.assertEqual(self.load(), {"stt": self.good(), "tts": OFF})
        self.write({"stt": self.stt(), "tts": {}})
        self.assertEqual(self.load(), {"stt": self.good(), "tts": ((), "missing_key")})

    def test_a_missing_file_is_silent_for_every_engine(self):
        self.assert_all("")

    def test_v1_another_file_name_is_bad_path_and_never_read(self):
        jarvis = os.path.join(self.home, ".jarvis")
        paths = [os.path.join(jarvis, "stt.json"), os.path.join(jarvis, "service.json"),
                 os.path.join(jarvis, "engines.json.bak"), os.path.join(self.home, "engines.json"),
                 os.path.join(self.home, "jarvis", "engines.json"), os.path.join(".jarvis", "engines.json"),
                 self.home + os.sep + "." + os.sep + os.path.join(".jarvis", "engines.json"),
                 self.config + "\x00", "C:\\" + "a" * 300 + "\\.jarvis\\engines.json", "", 7, None,
                 self.config.encode("utf-8")]
        for path in paths:  # the file really exists under each name inside the temp root, so only the name refuses it
            if isinstance(path, str) and path.startswith(self.root) and "\x00" not in path:
                with self.subTest(write=path):
                    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                    self.write({"stt": self.stt()}, path)
        opened = []
        real_open = builtins.open
        with mock.patch.object(builtins, "open", lambda *a, **k: opened.append(a) or real_open(*a, **k)):
            for path in paths:
                with self.subTest(path=path):
                    self.assert_all("bad_path", path)
        self.assertEqual(opened, [])

    def test_v2_an_unknown_top_level_key_refuses_the_whole_file(self):
        cases = [{"STT": self.stt()}, {"Stt": self.stt()}, {"stt": self.stt(), "extra": {}},
                 {"tts": {}, "asr": self.stt()}, self.stt(), {"token": "x"}, {"": {}}, {"stt ": self.stt()}]
        each(self, cases, lambda data: (self.write(data), self.assert_all("unknown_key")))

    def test_v3_a_duplicate_top_level_key_refuses_the_whole_file(self):
        good = json.dumps(self.stt())
        cases = ['{"stt": %s, "stt": %s}' % (good, good), '{"tts": {}, "stt": %s, "tts": {}}' % good,
                 '{"stt": {}, "stt": %s}' % good]
        each(self, cases, lambda raw: (self.write(raw.encode("utf-8")), self.assert_all("duplicate_key")))

    def test_v4_a_top_level_that_is_not_an_object_is_wrong_type(self):
        cases = [[], [{"stt": self.stt()}], "stt", 1, 1.5, None, True]
        each(self, cases, lambda data: (self.write(data), self.assert_all("wrong_type")))

    def test_v5_a_broken_file_is_the_same_reason_for_every_engine(self):
        good = json.dumps({"stt": self.stt()}).encode("utf-8")
        cases = [(b"", "malformed"), (b"{", "malformed"), (b"\xef\xbb\xbf" + good, "malformed"),
                 (b'{"stt": NaN}', "malformed"), (b'{"tts": -Infinity}', "malformed"),
                 (good[:-1] + b', "tts": 1e999}', "malformed"), (good[:-1] + b', "tts": [-1E400]}', "malformed"),
                 (b"[" * min(engine_conf.MAX_FILE_BYTES, 50_000), "malformed"), (good + b" x", "malformed"),
                 (b"\xff" + good, "not_utf8"), (good[:-1] + b'"\xe9"}', "not_utf8"),
                 (good + b" " * engine_conf.MAX_FILE_BYTES, "too_large")]

        def check(case):
            raw, reason = case
            self.write(raw)
            self.assert_all(reason)

        each(self, cases, check)
        os.remove(self.config)
        os.makedirs(self.config)  # a folder where the file should be
        self.assert_all("unreadable")

    def test_v5_a_linked_jarvis_folder_or_file_is_link_path(self):
        self.write({"stt": self.stt()})
        home = os.path.join(self.root, "home2")
        os.makedirs(home)
        if not _link(os.path.join(self.home, ".jarvis"), os.path.join(home, ".jarvis")):
            self.skipTest("no symlink or junction allowed here")
        self.assert_all("link_path", engine_conf.engines_path(home))
        other = os.path.join(self.root, "other")
        os.makedirs(os.path.join(other, ".jarvis"))
        try:
            os.symlink(self.config, engine_conf.engines_path(other))
        except (OSError, NotImplementedError):
            return  # file symlinks need a privilege; the folder case above is the reachable one
        self.assert_all("link_path", engine_conf.engines_path(other))

    def test_the_file_is_only_read(self):
        self.write({"stt": self.stt(), "tts": {"x": 1}})
        before = (Path(self.config).read_bytes(), os.stat(self.config).st_mtime_ns)
        modes = []
        real_open = builtins.open
        with mock.patch.object(builtins, "open", lambda f, m="r", *a, **k: modes.append(m) or real_open(f, m, *a, **k)):
            self.load()
        self.assertEqual(modes, ["rb"])
        self.assertEqual((Path(self.config).read_bytes(), os.stat(self.config).st_mtime_ns), before)


class EngineConfSectionTests(_Conf):
    def test_v1_a_path_object_works_like_its_text(self):
        self.write({"stt": self.stt()})
        self.assertEqual(self.load(Path(self.config)), {"stt": self.good(), "tts": OFF})

    def test_v1_a_path_object_that_fails_or_gives_bytes_is_bad_path(self):
        self.write({"stt": self.stt()})
        config = self.config

        class Boom:
            def __fspath__(self):
                raise RuntimeError("hostile")

        class Raw:
            def __fspath__(self):
                return config.encode("utf-8")

        for path in (Boom(), Raw()):
            with self.subTest(path=type(path).__name__):
                self.assert_all("bad_path", path)

    def test_v6_a_broken_stt_section_is_off_for_stt_only(self):
        long = "C:\\" + "a" * 300 if os.name == "nt" else "/" + "a" * 300
        cases = [([], "wrong_type"), ("x", "wrong_type"), (None, "wrong_type"), (1, "wrong_type"),
                 ({}, "missing_key"), (self.stt(script=None), "missing_key"),
                 ({**self.stt(), "extra": "x"}, "unknown_key"), (self.stt(script=7), "wrong_type"),
                 (self.stt(script=""), "bad_value"), (self.stt(script=self.script + "\x00"), "bad_value"),
                 (self.stt(model_dir=long), "bad_value"), (self.stt(model_dir="model"), "relative_path"),
                 (self.stt(model_dir=os.path.join(self.root, "absent")), "missing_path"),
                 (self.stt(model_dir=self.script), "missing_path"), (self.stt(script=self.model), "missing_path"),
                 (self.stt(python=self.script), "python_not_in_venv")]

        def check(case):
            section, reason = case
            self.write({"stt": section, "tts": {}})
            self.assertEqual(self.load(), {"stt": ((), reason), "tts": ((), "missing_key")})

        each(self, cases, check)
        dup = '{"stt": {"python": %s, "python": %s, "script": %s, "model_dir": %s}, "tts": {}}' % tuple(
            json.dumps(p) for p in (self.python, self.python, self.script, self.model))
        self.write(dup.encode("utf-8"))
        self.assertEqual(self.load(), {"stt": ((), "duplicate_key"), "tts": ((), "missing_key")})

    def test_v6_hostile_path_parts_never_give_an_engine(self):
        def check(part):
            value = self.root + os.sep + part if isinstance(part, str) else part  # join would drop root on "\\"
            self.write({"stt": self.stt(model_dir=value)})  # None drops the key
            stt, reason = self.load()["stt"]
            self.assertEqual(stt, ())
            self.assertNotEqual(reason, "")

        each(self, HOSTILE_PATH_PARTS, check)

    def test_v6_a_linked_model_dir_is_link_path_for_stt_only(self):
        link = os.path.join(self.root, "link")
        if not _link(self.model, link):
            self.skipTest("no symlink or junction allowed here")
        self.write({"stt": self.stt(model_dir=link), "tts": {}})
        self.assertEqual(self.load(), {"stt": ((), "link_path"), "tts": ((), "missing_key")})

    def test_v7_any_tts_section_leaves_a_valid_stt_alone(self):
        cases = [({}, "missing_key"), ([], "wrong_type"), ("x", "wrong_type"), (None, "wrong_type"),
                 (1, "wrong_type"), ({"python": self.python}, "missing_key"), ({"stt": self.stt()}, "unknown_key"),
                 ({"model_dir": ["a"]}, "missing_key")]
        each(self, cases, lambda case: (self.write({"tts": case[0], "stt": self.stt()}),
                                        self.assertEqual(self.load(), {"stt": self.good(), "tts": ((), case[1])})))

    def test_v8_a_missing_section_is_silent(self):
        for data, tts in (({}, OFF), ({"tts": {}}, ((), "missing_key")), ({"tts": "x"}, ((), "wrong_type"))):
            with self.subTest(data=data):
                self.write(data)
                self.assertEqual(self.load(), {"stt": OFF, "tts": tts})
        self.write({"stt": {}})
        self.assertEqual(self.load(), {"stt": ((), "missing_key"), "tts": OFF})


_VOICE = re.compile(r"[A-Za-z0-9_.-]{1,64}")  # the spec's ^...$ rule, kept apart from the code under test


class EngineConfTtsTests(_Conf):
    """TTSENGINE1: the tts section is the three stt paths plus a voice name; stt stays as it was."""

    def tts(self, **changes):
        voice = changes.pop("voice", "nl")
        section = self.stt(**changes)
        return section if voice is None else {**section, "voice": voice}

    def tts_of(self, section):
        self.write({"tts": section})
        got = self.load()
        self.assertEqual(got["stt"], OFF)
        return got["tts"]

    def test_a_valid_tts_section_gives_the_venv_script_model_folder_and_voice(self):
        for voice in ("nl", "a_b.c-1", "A" * engine_conf.MAX_VOICE, "0", "en_US-lessac-medium"):
            with self.subTest(voice=voice):
                self.assertEqual(self.tts_of(self.tts(voice=voice)), ((self.venv, self.script, self.model, voice), ""))
        self.write({"stt": self.stt(), "tts": self.tts()})
        self.assertEqual(self.load(), {"stt": self.good(), "tts": ((self.venv, self.script, self.model, "nl"), "")})

    def test_a_bad_voice_is_refused(self):
        cases = [("../x", "bad_value"), ("..\\x", "bad_value"), ("a/b", "bad_value"), ("", "bad_value"),
                 ("a" * (engine_conf.MAX_VOICE + 1), "bad_value"), ("nl ", "bad_value"), ("nl\x00", "bad_value"),
                 ("ı", "bad_value"), ("né", "bad_value"), ("C:x", "bad_value"), ("Ａ", "bad_value"),
                 (7, "wrong_type"), (["nl"], "wrong_type"), ({}, "wrong_type"), (True, "wrong_type")]
        each(self, cases, lambda case: self.assertEqual(self.tts_of(self.tts(voice=case[0])), ((), case[1])))

    def test_hostile_text_as_voice_is_an_engine_only_when_it_matches_the_rule(self):
        def check(text):
            if len(text) > engine_conf.MAX_FILE_BYTES:  # the whole file is refused before any section is read
                self.write({"tts": self.tts(voice=text)})
                self.assertEqual(self.load()["tts"], ((), "too_large"))
                return
            want = ((self.venv, self.script, self.model, text), "") if _VOICE.fullmatch(text) else ((), "bad_value")
            self.assertEqual(self.tts_of(self.tts(voice=text)), want)

        each(self, HOSTILE_TEXT, check)

    def test_the_tts_keys_and_paths_follow_the_stt_rules(self):
        cases = [(self.tts(voice=None), "missing_key"), (self.tts(script=None), "missing_key"),
                 ({**self.tts(), "extra": "x"}, "unknown_key"), ({}, "missing_key"), ([], "wrong_type"),
                 (self.tts(model_dir="model"), "relative_path"), (self.tts(script="worker.py"), "relative_path"),
                 (self.tts(script=7), "wrong_type"), (self.tts(script=""), "bad_value"),
                 (self.tts(model_dir=os.path.join(self.root, "absent")), "missing_path"),
                 (self.tts(python=self.script), "python_not_in_venv"),
                 (self.tts(model_dir=self.model + os.sep + "." + os.sep), "bad_value")]
        each(self, cases, lambda case: self.assertEqual(self.tts_of(case[0]), ((), case[1])))
        dup = '{"tts": {"voice": "nl", "python": %s, "voice": "nl", "script": %s, "model_dir": %s}}' % tuple(
            json.dumps(p) for p in (self.python, self.script, self.model))
        self.write(dup.encode("utf-8"))
        self.assertEqual(self.load(), {"stt": OFF, "tts": ((), "duplicate_key")})

    def test_hostile_path_parts_never_give_a_tts_engine(self):
        def check(part):
            value = self.root + os.sep + part if isinstance(part, str) else part
            tts, reason = self.tts_of(self.tts(model_dir=value))
            self.assertEqual(tts, ())
            self.assertNotEqual(reason, "")

        each(self, HOSTILE_PATH_PARTS, check)

    def test_a_linked_model_dir_is_link_path_for_tts(self):
        link = os.path.join(self.root, "link")
        if not _link(self.model, link):
            self.skipTest("no symlink or junction allowed here")
        self.write({"stt": self.stt(), "tts": self.tts(model_dir=link)})
        self.assertEqual(self.load(), {"stt": self.good(), "tts": ((), "link_path")})


class EngineConfStaticTests(unittest.TestCase):
    def test_v9_the_path_is_home_dot_jarvis_engines_json_without_an_environment_override(self):
        home = "C:\\x\\home" if os.name == "nt" else "/x/home"
        self.assertEqual(engine_conf.engines_path(home), os.path.join(home, ".jarvis", "engines.json"))
        env = {name: os.path.join(home, "elsewhere") for name in ("JARVIS_STT", "JARVIS_ENGINES", "JARVIS_HOME")}
        with mock.patch.object(engine_conf.os.path, "expanduser", return_value=home) as user, \
                mock.patch.dict(os.environ, env):
            self.assertEqual(engine_conf.engines_path(), os.path.join(home, ".jarvis", "engines.json"))
        user.assert_called_once_with("~")
        source = Path(engine_conf.__file__).read_text(encoding="utf-8")
        for text in ("os.environ", "getenv", "expandvars", "putenv"):
            self.assertNotIn(text, source)

    def test_v10_one_loader_in_one_module(self):
        for name in ("load_stt", "stt_path", "STT_KEYS", "STT_RELATIVE", "_stt", "_VENV_PYTHON"):
            self.assertFalse(hasattr(sc, name), name)
        imported = set()
        for node in ast.walk(ast.parse(Path(engine_conf.__file__).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertEqual(imported, {"__future__", "json", "os"})  # no jarvis module: anyone may reuse it
        holders, old = [], []
        for path in sorted((ROOT / "jarvis").rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Constant) and node.value == "engines.json":
                    holders.append(path.name)
                if isinstance(node, ast.Constant) and node.value == "stt.json":
                    old.append(path.name)
        self.assertEqual(holders, ["engine_conf.py"])  # the file name lives in one place only
        self.assertEqual(old, [])

    def test_v10_dictation_reads_the_engine_only_through_engine_conf(self):
        source = Path(dictation.__file__).read_text(encoding="utf-8")
        self.assertIn("engine_conf.load(engine_conf.engines_path(", source)
        self.assertNotIn("service_config", source)
        for text in ("json.load", "open(", "expanduser("):
            self.assertNotIn(text, source)


if __name__ == "__main__":
    unittest.main()
