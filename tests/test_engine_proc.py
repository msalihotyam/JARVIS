import ast
import base64
import json
import math
import os
import sys
import tempfile
import threading
import unicodedata
import unittest
import venv
from pathlib import Path
from unittest import mock

import jarvis.engine_proc as ep
from jarvis.engine_proc import Refused, parse_reply
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

FAKE = Path(__file__).with_name("engine_fake.py")
JARVIS = Path(ep.__file__).parent


def wav(channels=1, bits=16, tag=1, riff=b"RIFF"):
    import struct
    data = b"\x00\x00" * 8
    fmt = struct.pack("<HHIIHH", tag, channels, 16000, 32000, channels * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return riff + struct.pack("<I", len(body)) + body


def frame(obj):
    return json.dumps(obj).encode("utf-8")


def b64(data):
    return base64.b64encode(data).decode("ascii")


def gone(pid, seconds=5):
    if sys.platform == "win32":
        import ctypes
        k = ctypes.windll.kernel32
        handle = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return True
        try:
            return k.WaitForSingleObject(handle, seconds * 1000) == 0
        finally:
            k.CloseHandle(handle)
    import time
    for _ in range(seconds * 10):
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        time.sleep(0.1)
    return False


class ParseTests(unittest.TestCase):
    def bad(self, raw, kind="stt"):
        self.assertEqual(parse_reply(raw, kind), Refused("bad_frame"), raw[:80])

    def test_good_replies(self):
        self.assertEqual(parse_reply(frame({"ok": True, "text": "merhaba"}), "stt"), "merhaba")
        self.assertEqual(parse_reply(frame({"ok": True, "wav_b64": b64(wav())}), "tts"), wav())
        self.assertEqual(parse_reply(frame({"ok": False, "error": "no mic"}), "tts"), Refused("engine_error", "no mic"))

    def test_strict_json(self):
        for raw in (b"\xff\xfe", b'{"ok": true, "text": "\xc3"}', b'{"ok": true, "ok": true, "text": "a"}',
                    b'{"ok": true, "text": NaN}', b'{"ok": Infinity}', b"[]", b"null", b'"ok"',
                    b'{"ok": 1, "text": "a"}', b'{"ok": "true", "text": "a"}', b'{"text": "a"}'):
            self.bad(raw)
        self.bad(deep_json().encode("utf-8"))
        for kind in ("stt", "tts"):
            each(self, list(HOSTILE_JSON),
                 lambda v, k=kind: self.assertIs(type(parse_reply(
                     v.encode("utf-8", "surrogatepass") if isinstance(v, str) else repr(v).encode(), k)), Refused))

    def test_exact_key_sets(self):
        self.bad(frame({"ok": True, "text": "hi", "more": 1}))
        self.bad(frame({"ok": True, "wav_b64": b64(wav())}), "stt")
        self.bad(frame({"ok": True, "text": "hi"}), "tts")
        self.bad(frame({"ok": True}))
        self.bad(frame({"ok": False, "error": "x", "text": "y"}))
        self.bad(frame({"ok": False}))
        self.bad(frame({"ok": True, "text": 5}))
        self.bad(frame({"ok": False, "error": None}))
        self.bad(frame({"ok": True, "text": "a"}), "other")
        self.bad("not bytes")

    def test_lone_surrogate_text_refused(self):
        for esc in (b"\\ud800", b"\\udcff", b"\\udc00\\ud800", b"a\\udfffb", b"x\\udbff", b"\\ud800\\ud801"):
            self.bad(b'{"ok": true, "text": "' + esc + b'"}')
        self.bad(b'{"ok": true, "text": "\xed\xa0\x80"}')
        self.assertEqual(parse_reply(b'{"ok": true, "text": "\\ud83d\\ude00 \xc3\xa7"}', "stt"), "\U0001f600 ç")

    def test_error_capped_and_cleaned(self):
        self.assertEqual(parse_reply(frame({"ok": False, "error": "e" * 200}), "stt").detail, "e" * 200)
        self.bad(frame({"ok": False, "error": "e" * 201}))
        self.assertEqual(parse_reply(frame({"ok": False, "error": "a\x00b\x1b[2J\u202ec\u200bd"}), "stt"),
                         Refused("engine_error", "ab[2Jcd"))

        def clean(text):
            got = parse_reply(json.dumps({"ok": False, "error": text}).encode("ascii"), "stt")
            if len(text) > 200:
                self.assertEqual(got, Refused("bad_frame"))
            else:
                self.assertEqual(got.reason, "engine_error")
                self.assertFalse([c for c in got.detail if unicodedata.category(c) in ("Cc", "Cf", "Cs")])
        each(self, [t for t in HOSTILE_TEXT if isinstance(t, str)], clean)

    def test_wav_header_checked(self):
        for data in (wav(channels=2), wav(bits=8), wav(tag=3), wav(riff=b"RIFX"), wav()[:40], b"RIFF" * 20,
                     wav()[:-4], b"ID3" + wav()):
            self.bad(frame({"ok": True, "wav_b64": b64(data)}), "tts")
        for text in ("not base64!", b64(wav()) + "\n", b64(wav())[:-1], "é" + b64(wav()), 5):
            self.bad(frame({"ok": True, "wav_b64": text}), "tts")


class ProcessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.root = Path(cls.tmp.name).resolve()
        cls.venv = cls.root / "venv"
        venv.create(cls.venv, with_pip=False)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def make(self, mode, kind="stt", timeout=10.0, clock=None):
        self.work = Path(tempfile.mkdtemp(dir=self.root))
        self.now = [0.0]
        make = ep.stt if kind == "stt" else ep.tts
        adapter = make(self.venv, FAKE, args=(mode, str(self.work)), timeout=timeout,
                       clock=clock or (lambda: self.now[0]))
        self.assertNotIsInstance(adapter, Refused)
        self.addCleanup(adapter.engine.close)
        return adapter

    def spawns(self):
        path = self.work / "spawns"
        return [int(n) for n in path.read_text("ascii").split()] if path.exists() else []

    def sent_paths(self):  # every request frame the fake read, in order (tests/engine_fake.py "requests")
        path = self.work / "requests"
        return [json.loads(line).get("path") for line in path.read_bytes().splitlines()] if path.exists() else []

    def wait_for(self, check):
        for _ in range(100):
            if check():
                return True
            threading.Event().wait(0.1)
        return False

    def test_garbage_bytes_bad_frame_and_process_dies(self):
        stt = self.make("garbage")
        self.assertEqual(stt("a.wav"), Refused("bad_frame"))
        self.assertTrue(gone(self.spawns()[0]))

    def test_oversize_and_zero_frames_refused(self):
        for mode in ("big", "zero"):
            stt = self.make(mode)
            self.assertEqual(stt("a.wav"), Refused("bad_frame"), mode)
            self.assertTrue(gone(self.spawns()[0]), mode)

    def test_hung_engine_times_out_and_tree_dies(self):
        stt = self.make("hang", timeout=5.0)
        self.assertEqual(stt("a.wav"), Refused("timeout"))
        self.assertTrue(gone(int((self.work / "grandchild").read_text("ascii"))))
        self.assertTrue(gone(self.spawns()[0]))

    def bounded(self, call, arg, seconds):
        out = []
        worker = threading.Thread(target=lambda: out.append(call(arg)), daemon=True)
        worker.start()
        worker.join(seconds)
        if worker.is_alive():  # free the blocked writer so cleanup's close() cannot hang the run
            for pid in self.spawns():
                os.kill(pid, 9)
            self.fail("request still blocked")
        return out[0]

    def test_engine_not_reading_stdin_times_out_and_dies(self):
        for mode, kind, arg in (("deaf", "tts", "a" * 100_000), ("deaf", "stt", "p" * 100_000 + ".wav"),
                                ("half", "tts", "b" * 100_000)):
            adapter = self.make(mode, kind=kind, timeout=3.0)
            call = adapter.speak if kind == "tts" else adapter
            self.assertEqual(self.bounded(call, arg, 30), Refused("timeout"), mode)
            self.assertTrue(gone(self.spawns()[0]), mode)
        # the dead writer's end-of-stream must not leak into the restarted engine: a second timeout, not a crash
        self.assertEqual(self.bounded(call, arg, 30), Refused("engine_down", "timeout"))
        self.assertEqual(len(self.spawns()), 2)
        self.assertTrue(gone(self.spawns()[1]))

    def test_orphan_holding_stdin_cannot_block_teardown(self):
        tts = self.make("orphan", kind="tts", timeout=3.0)
        orphan = self.work / "grandchild"
        self.addCleanup(lambda: orphan.exists() and os.kill(int(orphan.read_text("ascii")), 9))
        self.assertEqual(self.bounded(tts.speak, "d" * 1_000_000, 30), Refused("timeout"))
        self.assertTrue(gone(self.spawns()[0]))
        self.assertEqual(self.bounded(lambda _: tts.engine.close(), None, 10), None)

    def test_reply_before_request_read_is_bad_frame(self):
        tts = self.make("early", kind="tts")
        self.assertEqual(self.bounded(tts.speak, "c" * 100_000, 40), Refused("bad_frame"))
        self.assertTrue(gone(self.spawns()[0]))

    def test_extra_key_refused_and_error_cleaned(self):
        self.assertEqual(self.make("extra-key")("a.wav"), Refused("bad_frame"))
        self.assertEqual(self.make("error")("a.wav"), Refused("engine_error", "bad mic"))

    def test_restart_once_after_crash(self):
        stt = self.make("crash-once")
        self.assertEqual(stt("a.wav"), Refused("crashed"))
        self.assertEqual(stt("b.wav"), "b.wav")
        self.assertEqual(len(self.spawns()), 2)

    def test_two_crashes_engine_down_and_backoff(self):
        stt = self.make("always-crash")
        self.assertEqual(stt("a.wav"), Refused("crashed"))
        self.assertEqual(stt("a.wav"), Refused("engine_down", "crashed"))
        self.now[0] = ep.BACKOFF_SECONDS - 1
        self.assertEqual(stt("a.wav"), Refused("engine_down"))
        self.assertEqual(len(self.spawns()), 2)
        self.now[0] = ep.BACKOFF_SECONDS
        self.assertEqual(stt("a.wav"), Refused("crashed"))
        self.assertEqual(len(self.spawns()), 3)

    def test_unsolicited_frame_restarts(self):
        stt = self.make("twice")
        self.assertEqual(stt("a.wav"), "one")
        self.assertTrue(self.wait_for(lambda: not stt.engine._replies.empty()))
        self.assertEqual(stt("a.wav"), "one")
        self.assertEqual(len(self.spawns()), 2)

    def test_stderr_keeps_last_40_lines(self):
        stt = self.make("stderr-spam")
        self.assertEqual(stt("a.wav"), "a.wav")
        self.assertTrue(self.wait_for(lambda: stt.engine.stderr_tail()[-1:] == ["line 59"]))
        self.assertEqual(stt.engine.stderr_tail(), [f"line {n}" for n in range(20, 60)])

    def test_env_only_path_and_venv(self):
        with mock.patch.dict(os.environ, {"ENGINEPROC_SENTINEL": "x"}):
            got = self.make("env")("a.wav")
        self.assertEqual(set(json.loads(got)), {"PATH", "VIRTUAL_ENV"})
        self.assertEqual(set(ep.child_env(self.venv)), {"PATH", "VIRTUAL_ENV"})

    def test_tts_wav_checked(self):
        self.assertEqual(self.make("tts", kind="tts").speak("merhaba"), wav())
        self.assertEqual(self.make("stereo", kind="tts").speak("merhaba"), Refused("bad_frame"))

    def test_requests_in_order_one_process(self):
        stt, got = self.make("echo"), {}
        threads = [threading.Thread(target=lambda i=i: got.__setitem__(i, stt(f"p{i}.wav"))) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(got, {i: f"p{i}.wav" for i in range(8)})
        self.assertEqual(len(self.spawns()), 1)

    def test_bad_input_and_default_timeouts(self):
        stt, tts = self.make("echo"), ep.tts(self.venv, FAKE, args=("echo", str(self.work)), clock=lambda: 0.0)
        self.addCleanup(tts.engine.close)
        for value in (None, "", 5, b"a.wav"):
            self.assertEqual(stt(value), Refused("bad_input"))
            self.assertEqual(tts.speak(value), Refused("bad_input"))
        self.assertEqual(self.spawns(), [])
        self.assertEqual((ep.stt.__kwdefaults__["timeout"], ep.tts.__kwdefaults__["timeout"]), (120.0, 20.0))

    def test_unserializable_payload_refused_before_send(self):  # CDX-ENGINEPROC1FIX2 F8
        stt = self.make("echo")
        self.assertEqual(stt("a.wav"), "a.wav")
        engine, pid = stt.engine, self.spawns()[0]
        deep = []
        for _ in range(100_000):
            deep = [deep]
        bad = [float("nan"), float("inf"), float("-inf"), {1}, object(), b"x", {float("nan"): 1}]
        bad += [n for n in HOSTILE_NUMBERS if type(n) is float and not math.isfinite(n)]
        each(self, bad, lambda v: self.assertEqual(engine.request("stt", {"op": "stt", "path": v}),
                                                   Refused("bad_request")))
        self.assertEqual(engine.request("stt", {"op": "stt", "path": deep}), Refused("bad_request"))  # repr recurses
        each(self, [None, [], "x", 5], lambda v: self.assertEqual(engine.request("stt", v), Refused("bad_request")))
        self.assertEqual((engine._failures, engine._down_until), (0, None))
        self.assertIsNone(engine._proc.poll())
        self.assertEqual(stt("b.wav"), "b.wav")
        self.assertEqual(self.spawns(), [pid])
        self.assertEqual(self.sent_paths(), ["a.wav", "b.wav"])  # no refused payload reached the engine

    def test_unserializable_payload_leaves_failure_counter(self):  # F8: one crash stays one
        stt = self.make("crash-once")
        self.assertEqual(stt("a.wav"), Refused("crashed"))
        for _ in range(2):
            self.assertEqual(stt.engine.request("stt", {"op": "stt", "path": float("nan")}), Refused("bad_request"))
        self.assertEqual((stt.engine._failures, len(self.spawns())), (1, 1))
        self.assertEqual(stt("b.wav"), "b.wav")
        self.assertEqual(self.sent_paths(), ["a.wav", "b.wav"])

    def test_dotted_absolute_script_runs(self):  # F9: resolved at build, cwd is the real parent
        stt = ep.stt(self.venv, FAKE.parent / ".." / FAKE.parent.name / FAKE.name,
                     args=("echo", str(self.root)), clock=lambda: 0.0)
        self.addCleanup(stt.engine.close)
        self.assertEqual(stt.engine._argv[1], str(FAKE.resolve()))
        self.assertEqual(stt("a.wav"), "a.wav")


class BuildTests(unittest.TestCase):
    def test_no_engine_when_unconfigured_or_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "venv")
            python = ep._bin_dir(fake) / ("python.exe" if sys.platform == "win32" else "python")
            self.assertEqual(ep.build(fake, FAKE, timeout=1), Refused("no_engine"))
            python.parent.mkdir(parents=True)
            self.assertEqual(ep.build(fake, FAKE, timeout=1), Refused("no_engine"))
            python.write_bytes(b"not a program")
            self.assertIsInstance(ep.build(fake, FAKE, timeout=1), ep.Engine)
            for bad in ({"venv": None}, {"venv": ""}, {"script": None}, {"script": Path(tmp, "nope.py")},
                        {"timeout": 0}, {"timeout": True}, {"timeout": "5"}, {"timeout": 3601},
                        {"args": ["x"]}, {"args": (5,)}):
                call = {"venv": fake, "script": FAKE, "timeout": 1, **bad}
                self.assertEqual(ep.build(call.pop("venv"), call.pop("script"), **call), Refused("no_engine"), bad)
            for make in (ep.stt, ep.tts):
                self.assertEqual(make(None, None), Refused("no_engine"))
                self.assertEqual(make(Path(tmp, "missing"), FAKE), Refused("no_engine"))
            each(self, list(HOSTILE_PATH_PARTS), lambda p: (
                self.assertEqual(ep.build(Path(tmp, p) if isinstance(p, str) else p, FAKE, timeout=1),
                                 Refused("no_engine")),
                self.assertEqual(ep.build(fake, Path(tmp, p) if isinstance(p, str) else p, timeout=1),
                                 Refused("no_engine"))))
            with mock.patch.object(ep.Path, "is_dir", side_effect=OSError):
                self.assertEqual(ep.build(fake, FAKE, timeout=1), Refused("no_engine"))
            engine = ep.build(fake, FAKE, timeout=1, clock=lambda: 0.0)  # python is not runnable: no raise
            self.assertEqual(ep.Stt(engine)("a.wav"), Refused("crashed"))
            self.assertEqual(ep.Stt(engine)("a.wav"), Refused("engine_down", "crashed"))

    def fake_venv(self, tmp):
        fake = Path(tmp, "venv")
        python = ep._bin_dir(fake) / ("python.exe" if sys.platform == "win32" else "python")
        python.parent.mkdir(parents=True)
        python.write_bytes(b"not a program")
        return fake

    def test_relative_script_refused_at_build(self):  # CDX-ENGINEPROC1FIX2 F9
        with tempfile.TemporaryDirectory() as tmp:
            fake = self.fake_venv(tmp)
            rel = os.path.relpath(FAKE.resolve())  # an existing file, named relative to this process's cwd
            rels = [rel, Path(rel)]
            if sys.platform == "win32":  # drive-relative and root-relative forms of the same file
                drive = FAKE.resolve().drive
                rels += [drive + rel, str(FAKE.resolve())[len(drive):]]
            each(self, rels, lambda s: (self.assertFalse(Path(s).is_absolute()), self.assertTrue(Path(s).is_file()),
                                        self.assertEqual(ep.build(fake, s, timeout=1), Refused("relative_path"))))
            for make in (ep.stt, ep.tts):
                self.assertEqual(make(fake, rel), Refused("relative_path"))
            self.assertEqual(ep.build(fake, "engines/fake.py", timeout=1), Refused("no_engine"))  # missing: as before
            engine = ep.build(Path(tmp, "x", "..", "venv"), FAKE.parent / ".." / FAKE.parent.name / FAKE.name,
                              timeout=1)
            self.assertIsInstance(engine, ep.Engine)
            self.assertEqual(engine._argv[1], str(FAKE.resolve()))
            self.assertEqual((engine._cwd, engine._venv), (FAKE.resolve().parent, fake.resolve()))
            self.assertTrue(Path(engine._argv[0]).is_absolute() and ".." not in Path(engine._argv[0]).parts)

    def test_clock_checked_at_build_and_request_never_raises(self):  # CDX-ENGINEPROC1FIX2 F10
        with tempfile.TemporaryDirectory() as tmp:
            fake = self.fake_venv(tmp)
            each(self, [None, 5, "x", 0.0], lambda c: self.assertEqual(
                ep.build(fake, FAKE, timeout=1, clock=c), Refused("no_engine")))
            for make in (ep.stt, ep.tts):
                self.assertEqual(make(fake, FAKE, clock=None), Refused("no_engine"))

            def boom():
                raise RuntimeError("clock")

            for clock in (boom, lambda: None):  # callable but broken; python is not runnable: every call crashes
                engine = ep.build(fake, FAKE, timeout=1, clock=clock)
                self.assertIsInstance(engine, ep.Engine)
                for _ in range(4):
                    self.assertIsInstance(engine.request("stt", {"op": "stt", "path": "a.wav"}), Refused)


NETWORK = {"socket", "ssl", "http", "urllib", "urllib3", "requests", "httpx", "aiohttp", "asyncio",
           "socketserver", "ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "xmlrpc", "websockets"}


def top_imports(source):
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[0])
    return names


def importers(paths):
    return [p for p in paths if "engine_proc" in p.read_text(encoding="utf-8", errors="replace")]


class StaticTests(unittest.TestCase):
    def test_no_network_or_engine_imports(self):
        names = top_imports(Path(ep.__file__).read_text(encoding="utf-8"))
        self.assertLessEqual(names, {"__future__", "base64", "collections", "json", "os", "queue", "signal",
                                     "struct", "subprocess", "sys", "threading", "time", "unicodedata",
                                     "dataclasses", "pathlib", "ctypes"})
        self.assertFalse(names & NETWORK)
        self.assertFalse(top_imports(FAKE.read_text(encoding="utf-8")) & NETWORK)

    def test_brain_and_telegram_cannot_import_engine_proc(self):
        brain = sorted(JARVIS.rglob("brain*.py"))
        telegram = sorted(set(JARVIS.rglob("*telegram*.py")) | set(JARVIS.rglob("talk_tg*.py")))
        self.assertTrue(brain and telegram)
        self.assertEqual(importers(brain + telegram), [])
        with tempfile.TemporaryDirectory() as tmp:  # the detector itself sees both import forms
            probe = [Path(tmp, "a.py"), Path(tmp, "b.py")]
            probe[0].write_text("import jarvis.engine_proc\n", encoding="utf-8")
            probe[1].write_text("from jarvis import engine_proc\n", encoding="utf-8")
            self.assertEqual(importers(probe), probe)

    def test_forbidden_tokens_absent(self):
        for path in (Path(ep.__file__), FAKE, Path(__file__)):
            source = path.read_text(encoding="utf-8")
            for token in ("def " + "heartbeat", "project_" + "folders", "data/" + "jarvis.db", "data\\" + "jarvis.db"):
                self.assertNotIn(token, source, f"{path.name}: {token}")


if __name__ == "__main__":
    unittest.main()
