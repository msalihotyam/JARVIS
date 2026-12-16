import ast
import base64
import contextlib
import decimal
import io
import json
import math
import os
import queue
import struct
import sys
import tempfile
import threading
import unicodedata
import unittest
import venv
from pathlib import Path, PureWindowsPath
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
        def kill_orphan():  # ENGINEPROC1HARD: the job object may already have killed it (dead pid -> OSError)
            with contextlib.suppress(OSError):
                os.kill(int(orphan.read_text("ascii")), 9)
        self.addCleanup(lambda: orphan.exists() and kill_orphan())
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
            want = {"PATH", "VIRTUAL_ENV"} | ({"SYSTEMROOT"} if os.name == "nt" and os.environ.get("SYSTEMROOT") else set())
            self.assertEqual(set(ep.child_env(self.venv)), want)
        self.assertEqual(set(json.loads(got)), want)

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


class ChildEnvTests(unittest.TestCase):  # STTENV1: pure child_env checks, no process
    VENV = "venv"

    def env(self, name, parent):
        # A pure path: Path() itself picks its class from os.name and refuses PosixPath on Windows.
        with mock.patch.dict(os.environ, parent, clear=True), mock.patch.object(ep.os, "name", name), \
                mock.patch.object(ep, "Path", PureWindowsPath):
            return ep.child_env(self.VENV)

    def test_windows_passes_the_parents_systemroot(self):
        got = self.env("nt", {"PATH": "p", "SYSTEMROOT": r"C:\Windows", "ENGINEPROC_SENTINEL": "x"})
        self.assertEqual(set(got), {"PATH", "VIRTUAL_ENV", "SYSTEMROOT"})
        self.assertEqual(got["SYSTEMROOT"], r"C:\Windows")

    def test_absent_or_empty_systemroot_is_not_added(self):
        each(self, ({"PATH": "p"}, {"PATH": "p", "SYSTEMROOT": ""}, {"SYSTEMROOT": ""}),
             lambda parent: self.assertEqual(set(self.env("nt", parent)), {"PATH", "VIRTUAL_ENV"}))

    def test_non_windows_never_gets_systemroot(self):
        got = self.env("posix", {"PATH": "p", "SYSTEMROOT": r"C:\Windows", "ENGINEPROC_SENTINEL": "x"})
        self.assertEqual(set(got), {"PATH", "VIRTUAL_ENV"})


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


class FakeKernel32:  # ENGINEPROC1HARD: records the job calls; nothing reaches Windows
    def __init__(self, create=True, set_ok=1, assign_ok=1):
        self.create, self.set_ok, self.assign_ok, self.calls, self.handles = create, set_ok, assign_ok, [], 0

    def names(self):
        return [call[0] for call in self.calls]

    def CreateJobObjectW(self, attrs, name):
        self.calls.append(("create",))
        if isinstance(self.create, Exception):
            raise self.create
        if not self.create:
            return 0
        self.handles += 1
        return 1000 + self.handles

    def SetInformationJobObject(self, job, info_class, info, size):
        self.calls.append(("set", job, info_class, info._obj.BasicLimitInformation.LimitFlags, size))
        return self.set_ok

    def AssignProcessToJobObject(self, job, handle):
        self.calls.append(("assign", job))
        return self.assign_ok

    def CloseHandle(self, handle):
        self.calls.append(("close", handle))
        return 1


def chunk(tag, data, size=None):
    return tag + struct.pack("<I", len(data) if size is None else size) + data + b"\x00" * (len(data) & 1)


def riff(*chunks, size=None, wave=b"WAVE"):
    body = wave + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body) if size is None else size) + body


FMT = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
PCM = b"\x00\x00" * 8


class HardenProcessTests(unittest.TestCase):  # ENGINEPROC1HARD
    setUpClass = ProcessTests.__dict__["setUpClass"]
    tearDownClass = ProcessTests.__dict__["tearDownClass"]
    make, spawns, sent_paths, wait_for = ProcessTests.make, ProcessTests.spawns, ProcessTests.sent_paths, \
        ProcessTests.wait_for

    def test_job_create_fails_engine_runs_and_taskkill_ends_it(self):
        for create in (0, OSError("no job")):
            fake = FakeKernel32(create=create)
            with mock.patch.object(ep, "_kernel32", return_value=fake), \
                    mock.patch.object(ep, "_end_tree", wraps=ep._end_tree) as end:
                stt = self.make("echo")
                self.assertEqual(stt("a.wav"), "a.wav")
                self.assertIsNone(stt.engine._job)
                stt.engine.close()
                self.assertEqual(fake.names(), ["create"])
                self.assertEqual(end.call_count, 1)
            self.assertTrue(gone(self.spawns()[0]))

    def test_job_assigned_at_start_and_closed_once_at_stop(self):
        fake = FakeKernel32()
        with mock.patch.object(ep, "_kernel32", return_value=fake), \
                mock.patch.object(ep, "_end_tree", wraps=ep._end_tree) as end:
            stt = self.make("crash-once")
            self.assertEqual(stt("a.wav"), Refused("crashed"))  # the crash stops the first job
            self.assertEqual(stt("b.wav"), "b.wav")
            self.assertEqual(stt.engine._job, (fake, 1002))
            stt.engine.close()
            stt.engine.close()
        flags = (ep._JOB_EXTENDED_LIMITS, ep._JOB_KILL_ON_CLOSE, ep.ctypes.sizeof(ep._JobInfo))
        self.assertEqual(fake.calls, [("create",), ("set", 1001, *flags), ("assign", 1001), ("close", 1001),
                                      ("create",), ("set", 1002, *flags), ("assign", 1002), ("close", 1002)])
        self.assertEqual(end.call_count, 2)

    def test_job_set_or_assign_fails_closes_handle_and_runs(self):
        for fake, names in ((FakeKernel32(assign_ok=0), ["create", "set", "assign", "close"]),
                            (FakeKernel32(set_ok=0), ["create", "set", "close"])):
            with mock.patch.object(ep, "_kernel32", return_value=fake):
                stt = self.make("echo")
                self.assertEqual(stt("a.wav"), "a.wav")
                self.assertIsNone(stt.engine._job)
                stt.engine.close()
            self.assertEqual(fake.names(), names)

    @unittest.skipUnless(sys.platform == "win32", "job objects are Windows only")
    def test_detached_grandchild_dies_with_job(self):
        stt = self.make("detached")
        self.assertEqual(stt("a.wav"), "a.wav")
        self.assertIsNotNone(stt.engine._job)
        pid = int((self.work / "grandchild").read_text("ascii"))

        def kill():
            with contextlib.suppress(OSError):
                os.kill(pid, 9)

        self.addCleanup(kill)
        self.assertFalse(gone(pid, 0))  # outside the taskkill /T tree: its parent already exited
        stt.engine.close()
        self.assertTrue(gone(pid, int(ep.KILL_SECONDS)))

    def test_idle_flood_keeps_one_item_then_restarts(self):
        for failures, want, pids in ((0, "b.wav", 2), (1, Refused("engine_down", "crashed"), 1)):
            stt = self.make("flood")
            self.assertEqual(stt("a.wav"), "a.wav")
            engine = stt.engine
            self.assertTrue(self.wait_for(lambda: not engine._replies.empty()))
            self.assertEqual(engine._replies.maxsize, 1)
            self.assertLessEqual(engine._replies.qsize(), 1)
            engine._failures = failures
            old = engine._proc
            self.assertEqual(stt("b.wav"), want)
            self.assertTrue(self.wait_for(lambda: old.stdout.closed))  # the pump holding a frame was released
            self.assertTrue(gone(self.spawns()[0]))
            self.assertEqual(len(self.spawns()), pids)
            self.assertEqual(engine._failures, 0 if failures == 0 else 2)

    def test_oversize_payload_refused_before_pipe(self):
        stt = self.make("echo")
        self.assertEqual(stt("a.wav"), "a.wav")
        engine, pid = stt.engine, self.spawns()[0]
        with mock.patch.object(ep.json, "dumps", wraps=json.dumps) as dumps:
            self.assertEqual(engine.request("stt", {"op": "stt", "path": "x" * (17 * 1024 * 1024)}),
                             Refused("bad_input"))
        self.assertEqual(dumps.call_count, 1)
        self.assertEqual((engine._failures, engine._down_until), (0, None))
        self.assertIsNone(engine._proc.poll())
        self.assertEqual(stt("y" * (17 * 1024 * 1024)), Refused("bad_input"))
        self.assertEqual(stt("b.wav"), "b.wav")
        self.assertEqual((self.spawns(), self.sent_paths()), ([pid], ["a.wav", "b.wav"]))

    def test_broken_clock_at_backoff_counts_once(self):
        for value in (RuntimeError("clock"), float("nan"), decimal.Decimal(5)):  # Decimal: finite but not a float
            calls, healed = [], []

            def clock(v=value):
                calls.append(1)
                if healed:
                    return 100.0
                if isinstance(v, Exception):
                    raise v
                return v

            stt = self.make("always-crash", clock=clock)
            self.assertEqual(stt("a.wav"), Refused("crashed"))
            self.assertEqual(stt("a.wav"), Refused("engine_down", "crashed"))
            self.assertEqual((stt.engine._failures, len(calls)), (2, 1))
            self.assertEqual(stt("a.wav"), Refused("engine_down"))
            healed.append(1)  # a clock that recovers later does not end the down state (inf, not 0)
            self.assertEqual(stt("a.wav"), Refused("engine_down"))
            self.assertEqual(len(self.spawns()), 2)


class HardenUnitTests(unittest.TestCase):  # ENGINEPROC1HARD
    def engine(self, clock=lambda: 0.0):
        return ep.Engine(Path("python"), Path("engine.py"), Path("venv"), (), 1.0, clock)

    def test_pump_keeps_one_pending_item(self):
        bodies = [frame({"n": n}) for n in range(50)]
        stream, replies, stopped = io.BytesIO(b"".join(struct.pack(">I", len(f)) + f for f in bodies)), \
            queue.Queue(maxsize=1), threading.Event()
        pump = threading.Thread(target=ep._pump_frames, args=(stream, replies, stopped), daemon=True)
        pump.start()
        self.assertEqual(replies.get(timeout=10), ("frame", bodies[0]))
        self.assertEqual(replies.get(timeout=10), ("frame", bodies[1]))  # the held frame is delivered, in order
        self.assertLessEqual(replies.qsize(), 1)
        stopped.set()
        pump.join(10)
        self.assertFalse(pump.is_alive())  # a stop frees the pump that holds a frame
        self.assertTrue(stream.closed)
        self.assertEqual(self.engine()._replies.maxsize, 1)

    def test_pump_reads_at_most_two_frames_ahead(self):
        bodies = [frame({"n": n}) for n in range(50)]
        frames = [struct.pack(">I", len(f)) + f for f in bodies]

        class Counted(io.BytesIO):
            def read(self, size=-1):
                data = super().read(size)
                reads.append(self.tell())
                return data

        reads = []
        stream, replies, stopped = Counted(b"".join(frames)), queue.Queue(maxsize=1), threading.Event()
        pump = threading.Thread(target=ep._pump_frames, args=(stream, replies, stopped), daemon=True)
        pump.start()
        self.assertEqual(replies.get(timeout=10), ("frame", bodies[0]))
        self.assertEqual(replies.get(timeout=10), ("frame", bodies[1]))
        stopped.set()
        pump.join(10)
        self.assertFalse(pump.is_alive())
        # two taken, at most one queued and one held: memory is bounded however much the engine wrote
        self.assertLessEqual(max(reads), sum(len(f) for f in frames[:4]))

    def test_write_failure_with_full_queue_returns(self):
        class Broken:
            def write(self, data):
                raise BrokenPipeError

        replies = queue.Queue(maxsize=1)
        replies.put(("frame", b"x"))
        writer = threading.Thread(target=ep._write, args=(Broken(), b"data", replies), daemon=True)
        writer.start()
        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertEqual(replies.get_nowait(), ("frame", b"x"))
        empty = queue.Queue(maxsize=1)
        ep._write(Broken(), b"data", empty)
        self.assertEqual(empty.get_nowait(), ("eof", None))

    def test_size_check_on_encoded_bytes_at_cap(self):
        engine = self.engine()
        with mock.patch.object(engine, "_call", return_value="ok") as call:
            # ENGINEREQID1: ', "rid": 1' / ', "rid": 2' add 10 bytes each to the encoded frame
            self.assertEqual(engine.request("stt", {"p": "x" * (ep.FRAME_CAP - 19)}), "ok")
            self.assertEqual(len(call.call_args[0][1]), ep.FRAME_CAP)
            self.assertEqual(engine.request("stt", {"p": "x" * (ep.FRAME_CAP - 18)}), Refused("bad_input"))
            self.assertEqual(engine.request("stt", {"p": "ç" * (ep.FRAME_CAP // 6 + 1)}), Refused("bad_input"))
        self.assertEqual(call.call_count, 1)

    def test_oversize_payload_leaves_down_state(self):
        calls = []
        engine = self.engine(clock=lambda: calls.append(1) or 0.0)
        engine._failures, engine._down_until = 2, 100.0
        self.assertEqual(engine.request("stt", {"p": "x" * ep.FRAME_CAP}), Refused("bad_input"))
        self.assertEqual((engine._failures, engine._down_until, engine._proc, calls), (2, 100.0, None, []))

    def test_frame_contract(self):
        def read(raw):
            return ep.read_frame(io.BytesIO(raw))

        self.assertEqual(read(struct.pack(">I", 0)), ("bad", None))
        self.assertEqual(read(struct.pack(">I", ep.FRAME_CAP + 1)), ("bad", None))
        self.assertEqual(read(struct.pack(">I", ep.FRAME_CAP) + b"x"), ("eof", None))  # at the cap: read, not refused
        self.assertEqual(read(struct.pack(">I", 1) + b"1"), ("frame", b"1"))
        self.assertEqual(read(struct.pack("<I", 2) + b"{}"), ("bad", None))  # little-endian 2 reads as over the cap
        self.assertEqual(read(b"\x00\x00"), ("eof", None))
        for raw in (b"{'ok': true}", b'{"ok": true, "text": "a",}', b'{"ok": true, "text": "a"} x'):
            self.assertEqual(parse_reply(raw, "stt"), Refused("bad_frame"))
        self.assertEqual(parse_reply(frame({"ok": True, "text": "a"}), "stt"), "a")
        self.assertEqual(parse_reply(frame({"ok": False, "error": "e"}), "tts"), Refused("engine_error", "e"))
        self.assertEqual(parse_reply(frame({"ok": False, "error": "e", "text": "a"}), "stt"), Refused("bad_frame"))

    def test_strict_wav_forms(self):
        good = riff(chunk(b"fmt ", FMT), chunk(b"data", PCM))
        self.assertEqual(good, wav())
        bad = {
            "odd data": riff(chunk(b"fmt ", FMT), chunk(b"data", b"\x00" * 15)),
            "data past end": riff(chunk(b"fmt ", FMT), chunk(b"data", PCM, size=32)),
            "short fmt": riff(chunk(b"fmt ", FMT[:14]), chunk(b"data", PCM)),
            "short fmt, bits from next chunk": riff(chunk(b"fmt ", FMT[:14]), chunk(b"\x10\x00ab", b""), chunk(b"data", PCM)),
            "WAVX": riff(chunk(b"fmt ", FMT), chunk(b"data", PCM), wave=b"WAVX"),
            "data before fmt": riff(chunk(b"data", PCM), chunk(b"fmt ", FMT)),
            "no data": riff(chunk(b"fmt ", FMT), chunk(b"LIST", PCM * 2)),
        }
        for size in (len(good) - 9, len(good) - 7, 0, 0xFFFFFFFF):
            bad[f"riff size {size}"] = riff(chunk(b"fmt ", FMT), chunk(b"data", PCM), size=size)
        for name, data in bad.items():
            self.assertEqual(parse_reply(frame({"ok": True, "wav_b64": b64(data)}), "tts"), Refused("bad_frame"), name)
            self.assertFalse(ep._pcm16_mono(data), name)
        for data in (good, riff(chunk(b"fmt ", FMT), chunk(b"LIST", b"abc"), chunk(b"data", PCM)),
                     riff(chunk(b"fmt ", FMT + b"\x00\x00"), chunk(b"data", PCM))):
            self.assertEqual(parse_reply(frame({"ok": True, "wav_b64": b64(data)}), "tts"), data)

    def test_broken_clock_sweep_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = BuildTests().fake_venv(tmp)  # python is not runnable: every request crashes

            def case(value):
                calls = []

                def clock():
                    calls.append(1)
                    if isinstance(value, BaseException):
                        raise value
                    return value

                engine = ep.build(fake, FAKE, timeout=1, clock=clock)
                self.assertEqual(engine.request("stt", {"op": "stt", "path": "a.wav"}), Refused("crashed"))
                self.assertEqual(engine.request("stt", {"op": "stt", "path": "a.wav"}),
                                 Refused("engine_down", "crashed"))
                self.assertEqual((engine._failures, len(calls)), (2, 1))
                self.assertIsInstance(engine.request("stt", {"op": "stt", "path": "a.wav"}), Refused)
                self.assertLessEqual(len(calls), 2)

            each(self, [RuntimeError("x"), ValueError("x"), float("nan"), float("inf"), float("-inf"), "5",
                        True, None, 10 ** 400, b"1", [1]] + list(HOSTILE_NUMBERS), case)

    def test_numeric_text_clock_stays_down(self):  # ENGINECLOCK1: float("5") would pass without the type(now) check
        with tempfile.TemporaryDirectory() as tmp:
            fake = BuildTests().fake_venv(tmp)  # python is not runnable: every request crashes

            def case(value):
                reading = [value]
                engine = ep.build(fake, FAKE, timeout=1, clock=lambda: reading[0])
                self.assertEqual(engine.request("stt", {"op": "stt", "path": "a.wav"}), Refused("crashed"))
                self.assertEqual(engine.request("stt", {"op": "stt", "path": "a.wav"}),
                                 Refused("engine_down", "crashed"))
                self.assertEqual((engine._failures, engine._down_until), (2, float("inf")))
                reading[0] = "1e12"  # past any finite backoff from 5: only an unparsed clock keeps it down
                self.assertEqual(engine.request("stt", {"op": "stt", "path": "a.wav"}), Refused("engine_down"))
                self.assertEqual((engine._failures, engine._down_until, engine._proc), (2, float("inf"), None))

            each(self, ["5", "5.0", " 5 ", "1e0", b"5", bytearray(b"5")], case)

    def test_broken_clock_at_down_check_stays_down(self):
        for value in (float("nan"), "x", None, OverflowError("x")):
            def clock(v=value):
                if isinstance(v, Exception):
                    raise v
                return v

            engine = self.engine(clock)
            engine._failures, engine._down_until = 2, 100.0
            self.assertEqual(engine.request("stt", {"op": "stt"}), Refused("engine_down"))
            self.assertEqual((engine._failures, engine._down_until, engine._proc), (2, 100.0, None))

    def test_kernel32_seam(self):
        if sys.platform != "win32":
            self.assertIsNone(ep._kernel32())
            return
        self.assertTrue(callable(ep._kernel32().CreateJobObjectW))
        with mock.patch.object(ep.ctypes, "WinDLL", side_effect=OSError("no kernel32")):
            self.assertIsNone(ep._kernel32())
        with mock.patch.object(ep, "_kernel32", side_effect=RuntimeError("seam")):
            self.assertIsNone(ep._new_job(object()))
        ep._close_job(None)
        ep._close_job((object(), 1))  # no CloseHandle: swallowed


class CloseTerminalTests(unittest.TestCase):  # SPEAKPOL1 F3
    def engine(self):
        return ep.Engine(Path("python"), Path("engine.py"), Path("venv"), (), 1.0, lambda: 0.0)

    def test_request_after_close_is_refused_and_starts_no_process(self):
        engine = self.engine()
        with mock.patch.object(ep.subprocess, "Popen", side_effect=OSError("no engine")) as popen:
            self.assertEqual(engine.request("stt", {"op": "stt"}), Refused("crashed"))
            self.assertEqual(popen.call_count, 1)
            self.assertIsNone(engine.close())
            self.assertIsNone(engine.close())  # idempotent
            for payload in ({"op": "stt"}, {"op": "tts", "text": "a"}):
                self.assertEqual(engine.request("stt", payload), Refused("engine_down"))
            engine._down_until = None  # an ended backoff does not reopen a closed engine
            self.assertEqual(engine.request("stt", {"op": "stt"}), Refused("engine_down"))
            self.assertEqual(popen.call_count, 1)

    def test_close_before_any_request_and_a_raising_stop_never_raise(self):
        engine = self.engine()
        with mock.patch.object(ep.subprocess, "Popen") as popen, \
                mock.patch.object(engine, "_stop", side_effect=RuntimeError("kill")):
            self.assertIsNone(engine.close())
            self.assertEqual(engine.request("stt", {"op": "stt"}), Refused("engine_down"))
        popen.assert_not_called()

    def test_close_racing_a_request_leaves_the_engine_closed(self):
        engine, entered, gate = self.engine(), threading.Event(), threading.Event()

        def slow_call(kind, body):
            entered.set()
            gate.wait(30)  # bounded: a broken test fails, never hangs
            return "ok"

        got = []
        with mock.patch.object(ep.subprocess, "Popen") as popen:
            with mock.patch.object(engine, "_call", side_effect=slow_call):
                first = threading.Thread(target=lambda: got.append(engine.request("stt", {"op": "stt"})))
                first.start()
                self.assertTrue(entered.wait(30))
                closer = threading.Thread(target=engine.close)
                closer.start()
                gate.set()
                first.join(30)
                closer.join(30)
            self.assertFalse(first.is_alive() or closer.is_alive())
            self.assertEqual(got, ["ok"])  # the request in flight finished; close waited for it
            self.assertEqual(engine.request("stt", {"op": "stt"}), Refused("engine_down"))
        popen.assert_not_called()


class FakePipe:  # ENGINEPOL1R: in memory; read blocks until bytes arrive or the pipe closes
    def __init__(self):
        self._buf, self._cond, self.closed = bytearray(), threading.Condition(), False

    def write(self, data):
        with self._cond:
            if self.closed:
                raise BrokenPipeError
            self._buf += data
            self._cond.notify_all()

    def flush(self):
        pass

    def read(self, size):
        with self._cond:
            self._cond.wait_for(lambda: self._buf or self.closed, timeout=30)  # bounded: a broken test fails
            data = bytes(self._buf[:size])
            del self._buf[:size]
            return data

    def wait_closed(self):
        with self._cond:
            self._cond.wait_for(lambda: self.closed, timeout=30)

    def close(self):
        with self._cond:
            self.closed = True
            self._cond.notify_all()


class FakeStdin(FakePipe):
    def __init__(self, proc):
        super().__init__()
        self.proc = proc

    def write(self, data):
        super().write(data)
        self.proc.answer(data[4:])


class FakeProc:
    """One fake engine process; script holds one mode per request, then it echoes the path."""

    def __init__(self, pid, script):
        self.pid, self.script, self.returncode, self.late, self.seen = pid, list(script), None, b"", []
        self.stdin, self.stdout, self.stderr = FakeStdin(self), FakePipe(), io.BytesIO(b"")

    def send(self, raw):
        self.stdout.write(struct.pack(">I", len(raw)) + raw)

    def answer(self, body):
        req = json.loads(body)
        self.seen.append(req.get("path"))
        mode = self.script.pop(0) if self.script else "echo"
        if mode == "zero":
            self.stdout.write(struct.pack(">I", 0))
        elif mode == "over_cap":
            self.stdout.write(struct.pack(">I", ep.FRAME_CAP + 1))
        elif mode == "bad_json":  # then a good frame the pump holds for the abandoned queue
            self.send(b'{"ok": true, "text": ')
            self.send(frame({"ok": True, "text": "held", "rid": req["rid"]}))
        elif mode.startswith("eof"):  # "eof" exits 1, "eof:N" exits N, "eof:none" leaves no exit code
            code = mode.partition(":")[2] or "1"
            self.returncode = None if code == "none" else int(code)
            self.stdout.close()
        elif mode == "early":  # replies before reading the whole request: the writer stays blocked
            self.send(frame({"ok": True, "text": "early", "rid": req["rid"]}))
            self.send(frame({"ok": True, "text": "held", "rid": req["rid"]}))
            self.stdin.wait_closed()
            raise BrokenPipeError
        elif mode == "late":  # silent now; the reply lands in the pipe as the process is killed
            raw = frame({"ok": True, "text": "late", "rid": req["rid"]})
            self.late = struct.pack(">I", len(raw)) + raw
        elif mode == "echo":
            self.send(frame({"ok": True, "text": req.get("path"), "rid": req["rid"]}))
        # "silent": no reply, the request times out

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        if self.returncode is None:
            self.returncode = -9
        if self.late and not self.stdout.closed:
            self.stdout.write(self.late)
        self.late = b""
        self.stdout.close()
        self.stdin.close()


class FailedRequestResetTests(unittest.TestCase):  # ENGINEPOL1R K68b
    FAILING = {"silent": "timeout", "zero": "bad_frame", "over_cap": "bad_frame", "bad_json": "bad_frame",
               "eof": "crashed", "early": "bad_frame"}

    def engine(self, script):
        procs = []

        def popen(argv, **kw):
            self.assertIs(kw["shell"], False)
            proc = FakeProc(4_000_001 + len(procs), script if not procs else ())
            procs.append(proc)
            self.addCleanup(proc.kill)
            return proc

        for patch in (mock.patch.object(ep.subprocess, "Popen", side_effect=popen),
                      mock.patch.object(ep, "_new_job", return_value=None),  # fake pids never reach the OS
                      mock.patch.object(ep, "_end_tree", side_effect=lambda proc: proc.kill())):
            self.end_tree = patch.start()
            self.addCleanup(patch.stop)
        return ep.Engine(Path("python"), Path("engine.py"), Path("venv"), (), 10.0, lambda: 0.0), procs

    def refuse(self, engine, expected, timeout=10.0):
        """One failing request on a live engine: Refused, the process gone, the buffer replaced and empty."""
        held = engine._replies
        engine._timeout = timeout
        with mock.patch.object(ep, "KILL_SECONDS", 0.05):  # the writer-alive check gives up fast
            self.assertEqual(engine.request("stt", {"path": "b"}), expected)
        engine._timeout = 10.0
        self.assertIsNone(engine._proc)
        self.assertIsNot(engine._replies, held)
        self.assertTrue(engine._replies.empty())

    def test_each_failing_path_kills_and_the_next_request_starts_fresh(self):
        for mode, reason in self.FAILING.items():
            with self.subTest(mode=mode):
                engine, procs = self.engine(["echo", mode])
                self.assertEqual(engine.request("stt", {"path": "a"}), "a")
                self.refuse(engine, Refused(reason), 0.1 if mode == "silent" else 10.0)
                self.assertIsNotNone(procs[0].returncode)
                self.assertEqual(engine.request("stt", {"path": "c"}), "c")
                self.assertEqual([p.pid for p in procs], [4_000_001, 4_000_002])
                self.assertIs(engine._proc, procs[1])
                self.assertEqual((procs[0].seen, procs[1].seen), (["a", "b"], ["c"]))
                self.assertEqual(engine._failures, 0)

    def test_eof_then_exit_3_is_bad_frame_and_counts_one_stale_rid(self):  # POLISHC8 A1 at the unit level
        engine, procs = self.engine(["echo", "eof:3"])
        self.assertEqual(engine.request("stt", {"path": "a"}), "a")
        procs[0].wait = mock.Mock(wraps=procs[0].wait)
        self.refuse(engine, Refused("bad_frame"))
        timeout = procs[0].wait.call_args_list[0].kwargs["timeout"]
        self.assertTrue(0 < timeout <= 0.05, timeout)  # a real wait for the exit, never a poll; capped by KILL_SECONDS
        self.assertEqual((procs[0].returncode, engine.stale_replies()), (3, 1))
        self.assertEqual(engine.request("stt", {"path": "c"}), "c")
        self.assertEqual(([p.pid for p in procs], procs[1].seen), ([4_000_001, 4_000_002], ["c"]))
        self.assertEqual((engine.stale_replies(), engine._failures), (1, 0))

    def test_eof_with_any_other_exit_code_stays_crashed_and_counts_nothing(self):  # POLISHC8 A2
        for code in ("0", "1", "2", "4", "13", "255", "-3", "-9", "3221225477", "none"):
            with self.subTest(code=code):
                engine, procs = self.engine(["eof:" + code])
                self.refuse(engine, Refused("crashed"))
                self.assertEqual(engine.stale_replies(), 0)
                self.assertEqual(engine.request("stt", {"path": "c"}), "c")
                self.assertEqual((len(procs), engine.stale_replies()), (2, 0))

    def test_eof_when_the_exit_code_never_comes_is_crashed(self):  # POLISHC8 A2: a hung or failing wait
        for error in (ep.subprocess.TimeoutExpired("engine", 0.05), OSError("gone"), ValueError("x")):
            with self.subTest(error=type(error).__name__):
                engine, procs = self.engine(["echo", "eof:none"])
                self.assertEqual(engine.request("stt", {"path": "a"}), "a")
                procs[0].wait = mock.Mock(side_effect=error)
                self.refuse(engine, Refused("crashed"))
                self.assertLessEqual(procs[0].wait.call_args_list[0].kwargs["timeout"], 0.05)  # patched KILL_SECONDS
                self.assertEqual(engine.stale_replies(), 0)
                self.assertEqual(engine.request("stt", {"path": "c"}), "c")

    def test_late_reply_after_timeout_never_reaches_the_next_request(self):
        engine, procs = self.engine(["late"])
        self.refuse(engine, Refused("timeout"), 0.1)
        self.assertEqual((procs[0].late, procs[0].returncode), (b"", -9))  # the kill wrote the late reply
        self.assertEqual(engine.request("stt", {"path": "c"}), "c")
        self.assertEqual(engine.request("stt", {"path": "d"}), "d")
        self.assertEqual([p.pid for p in procs], [4_000_001, 4_000_002])
        self.assertEqual(procs[1].seen, ["c", "d"])

    def test_pre_send_refusal_keeps_the_process_and_the_buffer(self):
        engine, procs = self.engine([])
        self.assertEqual(engine.request("stt", {"path": "a"}), "a")
        proc, replies, sentinel = engine._proc, engine._replies, ("frame", b"sentinel")
        replies.put_nowait(sentinel)
        nested = []
        for _ in range(5000):
            nested = [nested]

        def untouched():
            self.assertIs(engine._proc, proc)
            self.assertIs(engine._replies, replies)
            self.assertEqual(list(replies.queue), [sentinel])
            self.assertIsNone(proc.returncode)

        def case(payload):
            self.assertEqual(engine.request("stt", payload), Refused("bad_request"))
            untouched()

        each(self, list(HOSTILE_NUMBERS) + list(HOSTILE_JSON) + list(HOSTILE_TEXT) + [
            None, [1], {"n": float("nan")}, {"n": math.inf}, {"n": {1}}, {"n": b"x"}], case)
        case({"n": nested})  # too deep to serialize; outside each(), whose subTest repr would overflow
        self.assertEqual(engine.request("stt", {"p": "x" * ep.FRAME_CAP}), Refused("bad_input"))
        untouched()
        engine._failures, engine._down_until = 2, 100.0  # backoff: refused before anything is written
        self.assertEqual(engine.request("stt", {"path": "b"}), Refused("engine_down"))
        untouched()
        engine._failures, engine._down_until = 0, None
        self.assertEqual(replies.get_nowait(), sentinel)
        self.assertEqual(engine.request("stt", {"path": "c"}), "c")
        self.assertEqual((len(procs), engine._proc, proc.seen), (1, proc, ["a", "c"]))
        self.end_tree.assert_not_called()

    def test_kill_that_raises_still_refuses_and_never_reuses(self):
        engine, procs = self.engine(["echo", "silent"])
        self.assertEqual(engine.request("stt", {"path": "a"}), "a")
        self.end_tree.side_effect = RuntimeError("kill")
        self.refuse(engine, Refused("crashed"), 0.1)
        self.assertEqual(self.end_tree.call_count, 1)
        self.assertIsNone(procs[0].returncode)  # the kill never happened; the process is still not reused
        self.end_tree.side_effect = lambda proc: proc.kill()
        self.assertEqual(engine.request("stt", {"path": "c"}), "c")
        self.assertEqual([p.pid for p in procs], [4_000_001, 4_000_002])
        self.assertEqual((procs[0].seen, procs[1].seen), (["a", "b"], ["c"]))

    def test_idle_crash_check_stays(self):
        engine, procs = self.engine([])
        self.assertEqual(engine.request("stt", {"path": "a"}), "a")
        engine._replies.put_nowait(("frame", frame({"ok": True, "text": "stray"})))  # spoke while idle
        self.assertEqual(engine.request("stt", {"path": "b"}), "b")
        procs[1].returncode = 1  # died while idle
        self.assertEqual(engine.request("stt", {"path": "c"}), "c")
        self.assertEqual([p.pid for p in procs], [4_000_001, 4_000_002, 4_000_003])
        self.assertEqual([p.seen for p in procs], [["a"], ["b"], ["c"]])
        self.assertEqual(self.end_tree.call_count, 2)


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
    """Files naming engine_proc or (TTSENGINE1) tts_engine, the module that builds on it."""
    return [p for p in paths if any(name in p.read_text(encoding="utf-8", errors="replace")
                                    for name in ("engine_proc", "tts_engine"))]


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
            probe = [Path(tmp, "a.py"), Path(tmp, "b.py"), Path(tmp, "c.py"), Path(tmp, "d.py")]
            probe[0].write_text("import jarvis.engine_proc\n", encoding="utf-8")
            probe[1].write_text("from jarvis import engine_proc\n", encoding="utf-8")
            probe[2].write_text("import jarvis.tts_engine\n", encoding="utf-8")
            probe[3].write_text("from jarvis import tts_engine\n", encoding="utf-8")
            self.assertEqual(importers(probe), probe)

    def test_forbidden_tokens_absent(self):
        for path in (Path(ep.__file__), FAKE, Path(__file__)):
            source = path.read_text(encoding="utf-8")
            for token in ("def " + "heartbeat", "project_" + "folders", "data/" + "jarvis.db", "data\\" + "jarvis.db"):
                self.assertNotIn(token, source, f"{path.name}: {token}")


if __name__ == "__main__":
    unittest.main()
