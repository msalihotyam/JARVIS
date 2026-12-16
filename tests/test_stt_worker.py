"""ENGINEWORKER1: STT worker frame protocol, spool-root path rule, offline env and isolation."""

import ast
import importlib.util
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, deep_json, each

REPO = Path(__file__).resolve().parents[1]
ORIG_PATH = os.pathsep.join([os.path.join("C:", os.sep, "orig", "bin"), os.path.join("C:", os.sep, "tools")])
WORKER = REPO / "dev" / "engines" / "stt_worker.py"


def _load():
    with mock.patch.dict(os.environ, {"HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "0", "HF_DATASETS_OFFLINE": "0"}):
        spec = importlib.util.spec_from_file_location("stt_worker_under_test", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        seen = {name: os.environ[name] for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_DATASETS_OFFLINE")}
    return module, seen


W, ENV_AT_IMPORT = _load()


def frame(obj) -> bytes:
    body = obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8")
    return struct.pack(">I", len(body)) + body


def replies(data: bytes) -> list:
    out = []
    while data:
        (size,) = struct.unpack(">I", data[:4])
        out.append(json.loads(data[4:4 + size]))
        data = data[4 + size:]
    return out


def junction(target: str, link: str) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(target, link)
    else:
        os.symlink(target, link)


class NoRead:
    def read(self, _size):
        raise AssertionError("stdin was read")


class CappedRead(io.BytesIO):
    def read(self, size=-1):
        if size > W.FRAME_CAP:
            raise AssertionError("body over cap was read")
        return super().read(size)


class WorkerCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = os.path.realpath(temp.name)
        self.root = os.path.join(base, "spool")
        self.outside = os.path.join(base, "outside")
        os.mkdir(self.root)
        os.mkdir(self.outside)
        self.audio = os.path.join(self.root, "a.wav")
        Path(self.audio).write_bytes(b"RIFF")
        Path(self.outside, "b.wav").write_bytes(b"RIFF")
        self.calls = []
        # STTDLL1-PS: the DLL step never sees the real interpreter's site-packages nor keeps handles across tests.
        # STTDLL2: and never leaves fake folders on the real PATH.
        for patch in (mock.patch.object(W.sys, "prefix", base), mock.patch.dict(W._DLL_DIRS, clear=True),
                      mock.patch.dict(W.os.environ)):
            patch.start()
            self.addCleanup(patch.stop)

    def fake(self, model_dir):
        self.calls.append(("load", model_dir))

        def transcribe(path):
            self.calls.append(("stt", path))
            return "merhaba dünya ı " + path.name

        return transcribe

    def run_worker(self, data: bytes, adapters=None, stdin=None):
        out = io.BytesIO()
        argv = ["--adapter", "fake", "--model-dir", "m", "--spool-root", self.root]
        code = W.main(argv, stdin if stdin is not None else io.BytesIO(data), out, adapters or {"fake": self.fake})
        return code, out.getvalue()

    def ask(self, path, adapters=None):
        code, out = self.run_worker(frame({"op": "stt", "path": path}), adapters)
        self.assertEqual(code, 0)
        (reply,) = replies(out)
        return reply


class ArgumentTests(WorkerCase):
    def test_unknown_adapter_exits_2_before_reading_stdin(self):
        argv = ["--adapter", "nope", "--model-dir", "m", "--spool-root", self.root]
        self.assertEqual(W.main(argv, NoRead(), io.BytesIO(), {"fake": self.fake}), 2)
        self.assertIn("faster_whisper", W.ADAPTERS)

    def test_bad_arguments_exit_2_without_raising(self):
        bad = (
            [],
            ["--help"],
            ["--adapter", "fake", "--model-dir", "m"],
            ["--adapt", "fake", "--model-dir", "m", "--spool-root", self.root],
            ["--adapter", "fake", "--model-dir", "m", "--spool-root", "spool"],
            ["--adapter", "fake", "--model-dir", "m", "--spool-root", os.path.join(self.root, "missing")],
            ["--adapter", "fake", "--model-dir", "m", "--spool-root", self.audio],
        )
        each(self, bad, lambda argv: self.assertEqual(W.main(argv, NoRead(), io.BytesIO(), {"fake": self.fake}), 2))

    def test_spool_root_behind_a_junction_exits_2(self):
        link = os.path.join(os.path.dirname(self.root), "link")
        junction(self.root, link)
        argv = ["--adapter", "fake", "--model-dir", "m", "--spool-root", link]
        self.assertEqual(W.main(argv, NoRead(), io.BytesIO(), {"fake": self.fake}), 2)


class PathTests(WorkerCase):
    def test_ok_reply_is_exact_and_ascii(self):
        code, out = self.run_worker(frame({"op": "stt", "path": self.audio}))
        self.assertEqual(code, 0)
        self.assertTrue(out.isascii())
        self.assertEqual(replies(out), [{"ok": True, "text": "merhaba dünya ı a.wav"}])
        self.assertEqual(self.calls, [("load", Path("m")), ("stt", Path(self.audio))])

    def test_dot_dot_is_path_outside(self):
        cases = (
            self.root + "\\..\\outside\\b.wav",
            self.root + "/../outside/b.wav",
            self.root + "\\sub\\..\\a.wav",
            self.outside + "\\b.wav",
            self.root,
        )
        each(self, cases, lambda p: self.assertEqual(self.ask(p), {"ok": False, "error": "path_outside"}))
        self.assertEqual(self.calls, [])

    def test_relative_path_is_refused_even_from_inside_the_root(self):
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            self.assertEqual(self.ask("a.wav"), {"ok": False, "error": "path_outside"})
        finally:
            os.chdir(cwd)

    def test_junction_below_root_is_refused(self):
        junction(self.outside, os.path.join(self.root, "out"))
        os.mkdir(os.path.join(self.root, "real"))
        Path(self.root, "real", "c.wav").write_bytes(b"RIFF")
        junction(os.path.join(self.root, "real"), os.path.join(self.root, "in"))
        cases = (os.path.join(self.root, "out", "b.wav"), os.path.join(self.root, "in", "c.wav"))
        each(self, cases, lambda p: self.assertEqual(self.ask(p), {"ok": False, "error": "path_outside"}))
        self.assertEqual(self.ask(os.path.join(self.root, "real", "c.wav"))["ok"], True)

    def test_directory_is_not_a_file(self):
        os.mkdir(os.path.join(self.root, "d"))
        self.assertEqual(self.ask(os.path.join(self.root, "d")), {"ok": False, "error": "not_a_file"})

    def test_hostile_path_parts_get_an_error_reply(self):
        values = list(HOSTILE_PATH_PARTS) + [self.root + os.sep + part for part in HOSTILE_PATH_PARTS]
        each(self, values, lambda p: self.assertIs(self.ask(p)["ok"], False))
        self.assertEqual(self.calls, [])


GOOD = {"op": "stt", "path": "relative"}  # answered with path_outside: one complete reply before the bad frame


class FrameTests(WorkerCase):
    def bad_frame_exits_with_only_earlier_replies(self, bad: bytes):
        code, out = self.run_worker(frame(GOOD) + bad)
        self.assertEqual(code, 3)
        self.assertEqual(out, frame(b'{"ok":false,"error":"path_outside"}'))

    def test_broken_frames_exit_without_partial_reply(self):
        body = json.dumps({"op": "stt", "path": "x"}).encode()
        bad = (
            b"\x00\x00",  # partial header
            struct.pack(">I", 100) + b"{}",  # short body
            struct.pack(">I", len(body) - 1) + body,  # wrong length: body cut
            struct.pack(">I", len(body) + 1) + body,  # length past EOF: whole JSON present, still refused
            frame(b"not json"),
            frame(b"\xff\xfe"),  # not UTF-8
            frame(b'{"op": "stt", "path": NaN}'),
            frame(b'{"op": "stt", "path": "a", "path": "b"}'),
            frame({"op": "stt", "path": "a", "extra": 1}),
            frame({"op": "stt"}),
            frame({"path": "a"}),
            frame(["stt", "a"]),
            frame({"op": "STT", "path": "a"}),
            frame({"op": "stt", "path": ["a"]}),
            frame({"op": "stt", "path": None}),
            frame({"op": "stt", "path": "a\x00b"}),
            frame({"op": "stt", "path": "a" * 4097}),
            frame(b'{"op": "stt", "path": "a\\ud800b"}'),  # lone surrogate
            frame(deep_json().encode()),
        ) + tuple(frame(text.encode()) for text in HOSTILE_JSON)
        each(self, bad, self.bad_frame_exits_with_only_earlier_replies)

    def test_path_at_the_cap_is_answered(self):
        self.assertEqual(self.ask("a" * 4096), {"ok": False, "error": "path_outside"})

    def test_frame_over_cap_exits_before_reading_the_body(self):
        data = frame(GOOD) + struct.pack(">I", W.FRAME_CAP + 1) + b"x" * 8
        code, out = self.run_worker(b"", stdin=CappedRead(data))
        self.assertEqual(code, 3)
        self.assertEqual(len(replies(out)), 1)

    def test_pipelined_frames_get_replies_in_order(self):
        data = frame({"op": "stt", "path": self.audio}) + frame(GOOD) + frame({"op": "stt", "path": self.audio})
        code, out = self.run_worker(data)
        self.assertEqual(code, 0)
        self.assertEqual([r["ok"] for r in replies(out)], [True, False, True])
        self.assertEqual([c[0] for c in self.calls], ["load", "stt", "stt"])  # engine loads once

    def test_stdout_write_failure_exits_4(self):
        class Broken:
            def write(self, _data):
                raise BrokenPipeError()

        argv = ["--adapter", "fake", "--model-dir", "m", "--spool-root", self.root]
        self.assertEqual(W.main(argv, io.BytesIO(frame(GOOD)), Broken(), {"fake": self.fake}), 4)


class EngineTests(WorkerCase):
    def test_engine_errors_become_error_replies(self):
        def failing_load(_model_dir):
            raise OSError("offline: cannot download")

        def failing_stt(_model_dir):
            def transcribe(_path):
                raise RuntimeError("decoder")

            return transcribe

        def returns(value):
            return lambda _model_dir: lambda _path: value

        cases = (
            (failing_load, "engine_unavailable"),
            (failing_stt, "engine_failed"),
            (returns(b"bytes"), "bad_engine_output"),
            (returns(None), "bad_engine_output"),
            (returns("a" * W.FRAME_CAP), "reply_too_large"),
        )

        def check(case):
            loader, error = case
            reply = self.ask(self.audio, {"fake": loader})
            self.assertEqual(reply, {"ok": False, "error": error})
            self.assertLessEqual(len(reply["error"]), 200)

        each(self, cases, check)

    def test_missing_package_is_an_error_reply_and_worker_keeps_serving(self):
        with mock.patch.dict(sys.modules, {"faster_whisper": None}):
            code, out = self.run_worker(frame({"op": "stt", "path": self.audio}) * 2, {"fake": W._faster_whisper})
        self.assertEqual(code, 0)
        self.assertEqual(replies(out), [{"ok": False, "error": "engine_unavailable"}] * 2)

    def test_failing_loader_writes_one_stderr_line_per_failure(self):  # STTENV1
        class LoadError(Exception):
            winerror = 10106

        cases = (
            (LoadError(r"C:\secret\models\large-v3 cannot load"), "engine_unavailable LoadError winerror=10106\n"),
            (OSError(2, r"C:\secret\models\large-v3"), "engine_unavailable FileNotFoundError errno=2\n"),
            (RuntimeError(r"C:\secret"), "engine_unavailable RuntimeError\n"),
        )

        def check(case):
            exc, line = case

            def loader(_model_dir):
                raise exc

            err = io.StringIO()
            with mock.patch.object(W.sys, "stderr", err):
                code, out = self.run_worker(frame({"op": "stt", "path": self.audio}) * 2, {"fake": loader})
            self.assertEqual(code, 0)
            self.assertEqual(replies(out), [{"ok": False, "error": "engine_unavailable"}] * 2)
            self.assertEqual(err.getvalue(), line * 2)
            self.assertNotIn("secret", err.getvalue())

        each(self, cases, check)

    def test_failing_transcribe_writes_one_stderr_line(self):  # STTDLL2
        class DllError(RuntimeError):
            winerror = 126

        cases = (
            (RuntimeError(r"Library cublas64_12.dll is not found in C:\secret"), "engine_failed RuntimeError\n"),
            (DllError(r"C:\secret\cudnn"), "engine_failed DllError winerror=126\n"),
            (OSError(2, r"C:\secret\a.wav"), "engine_failed FileNotFoundError errno=2\n"),
        )

        def check(case):
            exc, line = case

            def loader(_model_dir):
                def transcribe(_path):
                    raise exc

                return transcribe

            err = io.StringIO()
            with mock.patch.object(W.sys, "stderr", err):
                reply = self.ask(self.audio, {"fake": loader})
            self.assertEqual(reply, {"ok": False, "error": "engine_failed"})
            self.assertEqual(err.getvalue(), line)
            self.assertNotIn("secret", err.getvalue())

        each(self, cases, check)

    def test_missing_or_closed_stderr_still_gives_the_engine_failed_reply(self):  # STTDLL2
        closed = io.StringIO()
        closed.close()

        def loader(_model_dir):
            def transcribe(_path):
                raise RuntimeError("decoder")

            return transcribe

        def check(stderr):
            with mock.patch.object(W.sys, "stderr", stderr):
                self.assertEqual(self.ask(self.audio, {"fake": loader}), {"ok": False, "error": "engine_failed"})

        each(self, (closed, None), check)


class DllDirTests(unittest.TestCase):
    """STTDLL1: venv nvidia/*/bin folders reach os.add_dll_directory before faster_whisper is imported (fakes only)."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = os.path.realpath(temp.name)
        self.prefix = os.path.join(self.base, "venv")
        self.nvidia = os.path.join(self.prefix, "Lib", "site-packages", "nvidia")
        self.log = []
        self.env_path = ORIG_PATH  # None = PATH absent
        self.paths_at_import = []

    def bins(self, *names):
        for name in names:
            os.makedirs(os.path.join(self.nvidia, name, "bin"))
        return [("dll", os.path.join(self.nvidia, name, "bin")) for name in sorted(names)]

    def build(self, os_name="nt", loads=1):
        package = types.ModuleType("faster_whisper")

        def lookup(name):
            if name != "WhisperModel":
                raise AttributeError(name)
            self.log.append(("import", name))
            self.paths_at_import.append(os.environ.get("PATH"))  # STTDLL2: PATH as the engine import sees it
            return lambda path, **_kw: self.log.append(("model", path))

        package.__getattr__ = lookup
        with mock.patch.dict(sys.modules, {"faster_whisper": package}), \
                mock.patch.dict(W._DLL_DIRS, clear=True), \
                mock.patch.dict(W.os.environ), \
                mock.patch.object(W.sys, "prefix", self.prefix), \
                mock.patch.object(W.os, "add_dll_directory", lambda p: self.log.append(("dll", p)), create=True), \
                mock.patch.object(W.os, "name", os_name):
            os.environ.pop("PATH", None)
            if self.env_path is not None:
                os.environ["PATH"] = self.env_path
            for _ in range(loads):
                transcribe = W._faster_whisper(Path("m"))
        self.assertTrue(callable(transcribe))
        return self.log

    LOADED = [("import", "WhisperModel"), ("model", "m")]

    def test_each_bin_folder_added_once_sorted_before_the_import(self):
        expected = self.bins("cudnn", "cublas")
        os.makedirs(os.path.join(self.nvidia, "stray"))
        Path(self.nvidia, "stray", "bin").write_bytes(b"")  # a file named bin is not a folder
        self.assertEqual(self.build(), expected + self.LOADED)

    def test_no_nvidia_folder_is_a_no_op(self):
        self.assertEqual(self.build(), self.LOADED)

    def test_junction_bin_or_package_folder_is_skipped(self):
        expected = self.bins("cublas")
        os.makedirs(os.path.join(self.base, "elsewhere", "bin"))
        os.makedirs(os.path.join(self.nvidia, "cudnn"))
        junction(os.path.join(self.base, "elsewhere", "bin"), os.path.join(self.nvidia, "cudnn", "bin"))
        junction(os.path.join(self.base, "elsewhere"), os.path.join(self.nvidia, "curand"))
        self.assertEqual(self.build(), expected + self.LOADED)

    def test_junction_above_the_package_folder_adds_nothing(self):
        # STTDLL1-PS: a junction at Lib, site-packages or nvidia leaves the venv as much as one at the package folder.
        for step in (("Lib",), ("Lib", "site-packages"), ("Lib", "site-packages", "nvidia")):
            with self.subTest(step=step):
                self.log = []
                self.prefix = os.path.join(self.base, "venv-" + "-".join(step))
                self.nvidia = os.path.join(self.prefix, "Lib", "site-packages", "nvidia")
                outside = os.path.join(self.base, "outside-" + "-".join(step))
                os.makedirs(os.path.join(outside, *(("Lib", "site-packages", "nvidia")[len(step):]), "cublas", "bin"))
                os.makedirs(os.path.dirname(os.path.join(self.prefix, *step)), exist_ok=True)
                junction(outside, os.path.join(self.prefix, *step))
                self.assertTrue(os.path.isdir(os.path.join(self.nvidia, "cublas", "bin")))
                self.assertEqual(self.build(), self.LOADED)

    def test_glob_characters_in_the_prefix_are_literal(self):
        self.prefix = os.path.join(self.base, "venv[1]")
        self.nvidia = os.path.join(self.prefix, "Lib", "site-packages", "nvidia")
        expected = self.bins("cublas")
        self.assertEqual(self.build(), expected + self.LOADED)

    def test_non_windows_never_adds(self):
        self.bins("cublas", "cudnn")
        self.assertEqual(self.build(os_name="posix"), self.LOADED)

    # STTDLL2: the same accepted folders also lead PATH before the engine import (CTranslate2 ignores add_dll_directory).
    def folders(self, *names):
        return [os.path.join(self.nvidia, name, "bin") for name in names]

    def test_path_gets_the_accepted_folders_sorted_before_the_import(self):
        expected = self.bins("cudnn", "cublas")
        self.assertEqual(self.build(), expected + self.LOADED)
        self.assertEqual(self.paths_at_import, [os.pathsep.join(self.folders("cublas", "cudnn") + [ORIG_PATH])])

    def test_second_load_adds_nothing_to_either_path(self):
        expected = self.bins("cublas", "cudnn")
        self.assertEqual(self.build(loads=2), expected + self.LOADED * 2)
        self.assertEqual(self.paths_at_import, [os.pathsep.join(self.folders("cublas", "cudnn") + [ORIG_PATH])] * 2)

    def test_absent_path_becomes_just_the_folders(self):
        self.env_path = None
        self.bins("cublas", "cudnn")
        self.build()
        self.assertEqual(self.paths_at_import, [os.pathsep.join(self.folders("cublas", "cudnn"))])

    def test_non_windows_leaves_path_alone(self):
        self.bins("cublas", "cudnn")
        self.build(os_name="posix")
        self.assertEqual(self.paths_at_import, [ORIG_PATH])

    def test_junction_folder_reaches_neither_path(self):
        expected = self.bins("cublas")
        os.makedirs(os.path.join(self.base, "elsewhere", "bin"))
        os.makedirs(os.path.join(self.nvidia, "cudnn"))
        junction(os.path.join(self.base, "elsewhere", "bin"), os.path.join(self.nvidia, "cudnn", "bin"))
        junction(os.path.join(self.base, "elsewhere"), os.path.join(self.nvidia, "curand"))
        self.assertEqual(self.build(), expected + self.LOADED)
        self.assertEqual(self.paths_at_import, [os.pathsep.join(self.folders("cublas") + [ORIG_PATH])])

    def test_junction_above_the_package_folder_reaches_neither_path(self):
        for step in (("Lib",), ("Lib", "site-packages"), ("Lib", "site-packages", "nvidia")):
            with self.subTest(step=step):
                self.log, self.paths_at_import = [], []
                self.prefix = os.path.join(self.base, "venvp-" + "-".join(step))
                self.nvidia = os.path.join(self.prefix, "Lib", "site-packages", "nvidia")
                outside = os.path.join(self.base, "outsidep-" + "-".join(step))
                os.makedirs(os.path.join(outside, *(("Lib", "site-packages", "nvidia")[len(step):]), "cublas", "bin"))
                os.makedirs(os.path.dirname(os.path.join(self.prefix, *step)), exist_ok=True)
                junction(outside, os.path.join(self.prefix, *step))
                self.assertEqual(self.build(), self.LOADED)
                self.assertEqual(self.paths_at_import, [ORIG_PATH])


class DllDirWorkerTests(WorkerCase):
    """STTDLL1-PS acceptance (e): the existing faster_whisper worker contract holds with the DLL step active (fakes only)."""

    def serve_twice(self, add_dll, package=None):
        prefix = os.path.join(os.path.dirname(self.root), "venv")
        bins = [os.path.join(prefix, "Lib", "site-packages", "nvidia", name, "bin") for name in ("cublas", "cudnn")]
        for folder in bins:
            os.makedirs(folder)
        with mock.patch.dict(sys.modules, {"faster_whisper": package}), \
                mock.patch.object(W.sys, "prefix", prefix), \
                mock.patch.object(W.os, "add_dll_directory", add_dll, create=True), \
                mock.patch.object(W.os, "name", "nt"):
            code, out = self.run_worker(frame({"op": "stt", "path": self.audio}) * 2, {"fake": W._faster_whisper})
        self.assertEqual(code, 0)
        self.assertEqual(replies(out), [{"ok": False, "error": "engine_unavailable"}] * 2)
        return bins

    def test_missing_package_after_the_dll_step_is_still_an_error_reply_and_keeps_serving(self):
        added = []
        bins = self.serve_twice(added.append)
        self.assertEqual(added, bins)  # the load is retried per request, but each folder is added once

    def test_dll_directory_refusal_is_engine_unavailable_not_a_crash(self):
        refused, imported = [], []

        def refuse(path):
            refused.append(path)
            raise OSError("add_dll_directory refused")

        package = types.ModuleType("faster_whisper")
        package.__getattr__ = lambda name: imported.append(name) or (lambda *_a, **_kw: None)
        bins = self.serve_twice(refuse, package)
        # Fail-closed: the first refusal stops the load before the engine import; the next request retries.
        self.assertEqual((refused, imported), ([bins[0], bins[0]], []))


class OfflineTests(unittest.TestCase):
    def test_offline_env_forced_at_import(self):
        self.assertEqual(ENV_AT_IMPORT, {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1"})

    def test_engine_package_is_not_a_top_level_import(self):
        tree = ast.parse(WORKER.read_text(encoding="utf-8"))
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        names = {a.name for n in top for a in n.names} | {n.module for n in top if isinstance(n, ast.ImportFrom)}
        self.assertNotIn("faster_whisper", names)
        self.assertIn("os", names)


CHILD = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("stt_worker", sys.argv.pop(1))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
def noisy(model_dir):
    def transcribe(path):
        print("stray print")
        os.write(1, b"stray fd write\\n")
        return os.environ["HF_HUB_OFFLINE"] + "|" + "x" * 243  # body 266 = 0x10A: the header holds a 0x0A byte
    return transcribe
worker.ADAPTERS["noisy"] = noisy
sys.exit(worker.serve())
"""


class ProcessTests(WorkerCase):
    def spawn(self, adapter: str, data: bytes):
        env = dict(os.environ, HF_HUB_OFFLINE="0")
        argv = [sys.executable, "-c", CHILD, str(WORKER), "--adapter", adapter, "--model-dir", "m", "--spool-root", self.root]
        return subprocess.run(argv, input=data, capture_output=True, env=env, timeout=60, check=False)

    def test_unknown_adapter_exit_code_2(self):
        self.assertEqual(self.spawn("nope", b"").returncode, 2)

    def test_stdout_carries_only_frames_and_a_broken_frame_exits(self):
        result = self.spawn("noisy", frame({"op": "stt", "path": self.audio}) + b"\x00\x00\x00")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout[:4], b"\x00\x00\x01\x0a")
        self.assertEqual(replies(result.stdout), [{"ok": True, "text": "1|" + "x" * 243}])
        self.assertIn(b"stray print", result.stderr)
        self.assertIn(b"stray fd write", result.stderr)


class StaticTests(unittest.TestCase):
    def test_no_jarvis_module_imports_the_worker_or_the_engine(self):
        banned = ("stt_worker", "faster_whisper")
        hits = []
        for path in sorted((REPO / "jarvis").rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [a.name for a in node.names]
                elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
                    func = node.func
                    called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                    if called in ("import_module", "__import__") and isinstance(node.args[0].value, str):
                        names = [node.args[0].value]
                if any(b in name for name in names for b in banned):
                    hits.append(f"{path.relative_to(REPO)}:{node.lineno}")
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
