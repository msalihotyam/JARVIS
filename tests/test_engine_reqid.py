"""ENGINEREQID1: every engine request frame carries an internal "rid"; a reply is taken only when it echoes it."""
import importlib.util
import io
import json
import os
import struct
import tempfile
import unittest
import venv
from pathlib import Path

import jarvis.engine_proc as ep
from jarvis.engine_proc import Refused, parse_reply
from tests.adversarial import HOSTILE_NUMBERS, each
from tests.test_engine_proc import FAKE

ROOT = Path(__file__).resolve().parents[1]
LOADED_TIMEOUT = 10.0  # the process tests' top budget: well past engine_fake.LOADED_START plus a cold start on a loaded machine (ENGINEREQID1FIX)


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "dev" / "engines" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _framed(obj):
    body = json.dumps(obj).encode("utf-8")
    return struct.pack(">I", len(body)) + body


def _replies(raw):
    out, pos = [], 0
    while pos < len(raw):
        (size,) = struct.unpack_from(">I", raw, pos)
        out.append(json.loads(raw[pos + 4:pos + 4 + size]))
        pos += 4 + size
    return out


class ReqIdProcessTests(unittest.TestCase):
    """Real fake-engine processes (tests/engine_fake.py) under an isolated TEMP venv; the clock is injected."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.root = Path(cls.tmp.name).resolve()
        cls.venv = cls.root / "venv"
        venv.create(cls.venv, with_pip=False)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def make(self, mode, timeout=10.0):
        self.work = Path(tempfile.mkdtemp(dir=self.root))
        self.now = [0.0]
        adapter = ep.stt(self.venv, FAKE, args=(mode, str(self.work)), timeout=timeout, clock=lambda: self.now[0])
        self.assertNotIsInstance(adapter, Refused)
        self.addCleanup(adapter.engine.close)
        return adapter.engine

    def sent(self):
        path = self.work / "requests"
        return [json.loads(line) for line in path.read_bytes().splitlines()] if path.exists() else []

    def ask(self, engine, path):
        return engine.request("stt", {"op": "stt", "path": path})

    def test_rid_increases_per_request_and_payload_is_unchanged(self):
        engine = self.make("echo")
        self.assertEqual([self.ask(engine, p) for p in ("a", "b", "c")], ["a", "b", "c"])
        self.assertEqual(self.sent(), [{"op": "stt", "path": p, "rid": n} for n, p in ((1, "a"), (2, "b"), (3, "c"))])
        self.assertEqual(engine.stale_replies(), 0)

    def test_caller_rid_is_bad_request_and_nothing_is_sent(self):
        engine = self.make("echo")
        each(self, [*HOSTILE_NUMBERS, 1, 0, None, "1", True],
             lambda v: self.assertEqual(engine.request("stt", {"op": "stt", "path": "a", "rid": v}),
                                        Refused("bad_request")))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.ask(engine, "a"), "a")
        self.assertEqual([r["rid"] for r in self.sent()], [1])  # refused requests never used a rid

    def test_stale_reply_is_dropped_counted_and_own_reply_waited_for(self):
        engine = self.make("stale-first")
        self.assertEqual(self.ask(engine, "mine"), "mine")
        self.assertEqual(engine.stale_replies(), 1)
        self.assertEqual(self.ask(engine, "next"), "next")
        self.assertEqual(engine.stale_replies(), 2)

    def test_old_worker_without_rid_fails_closed(self):
        engine = self.make("legacy")
        self.assertEqual(self.ask(engine, "a"), Refused("bad_frame"))
        self.assertEqual(engine.stale_replies(), 1)

    def test_rollback_to_old_worker_exit_is_bad_frame(self):  # POLISHC8: it dies on the rid instead of answering
        engine = self.make("old-worker", timeout=LOADED_TIMEOUT)
        self.assertEqual(self.ask(engine, "a"), Refused("bad_frame"))
        self.assertEqual(engine.stale_replies(), 1)
        self.assertEqual(self.ask(engine, "b"), Refused("engine_down", "bad_frame"))
        self.assertEqual(engine.stale_replies(), 2)
        self.assertEqual(ep.EXIT_BAD_FRAME, _load("polishc8_tts_worker", "tts_worker.py").EXIT_BAD_FRAME)

    def test_crash_mid_reply_without_rid_trigger_stays_crashed(self):
        for mode in ("mid-reply", "always-crash"):
            with self.subTest(mode):
                engine = self.make(mode, timeout=LOADED_TIMEOUT)
                self.assertEqual(self.ask(engine, "a"), Refused("crashed"))
                self.assertEqual(engine.stale_replies(), 0)

    def test_previous_rid_after_timeout_never_leaks(self):  # the race: a slow reply for request 1 lands in request 2
        engine = self.make("slow-stale", timeout=LOADED_TIMEOUT)
        self.assertEqual(self.ask(engine, "first"), Refused("timeout"))
        got = self.ask(engine, "second")
        self.assertEqual(got, "second")
        self.assertNotEqual(got, "LEAK")
        self.assertEqual(engine.stale_replies(), 1)
        self.assertEqual([r["rid"] for r in self.sent()], [1, 2])

    def test_only_foreign_rid_times_out(self):
        engine = self.make("wrong-only", timeout=LOADED_TIMEOUT)
        self.assertEqual(self.ask(engine, "a"), Refused("timeout"))
        self.assertGreaterEqual(engine.stale_replies(), 1)


class ReqIdParseTests(unittest.TestCase):
    OK = b'{"ok": true, "text": "hi", "rid": 7}'

    def test_matching_rid_is_accepted(self):
        self.assertEqual(parse_reply(self.OK, "stt", 7), "hi")
        self.assertEqual(parse_reply(b'{"ok": false, "error": "x", "rid": 7}', "stt", 7), Refused("engine_error", "x"))

    def test_mismatched_int_rid_is_stale(self):
        each(self, [6, 8, 0, -7, 2 ** 64], lambda v: self.assertEqual(
            parse_reply(json.dumps({"ok": True, "text": "hi", "rid": v}).encode(), "stt", 7), Refused("stale_reply")))

    def test_bad_or_missing_rid_is_bad_frame(self):
        bad = [b'{"ok": true, "text": "hi"}',
               b'{"ok": true, "text": "hi", "rid": 7, "rid": 7}',
               b'{"ok": true, "text": "hi", "rid": 7, "more": 1}',
               b'{"ok": true, "rid": 8}',
               b'{"ok": true, "text": "hi", "rid": NaN}']
        bad += [json.dumps({"ok": True, "text": "hi", "rid": v}).encode() for v in (True, 7.0, "7", None, [7], {"r": 7})]
        each(self, bad, lambda raw: self.assertEqual(parse_reply(raw, "stt", 7).reason, "bad_frame"))

    def test_without_expected_rid_echo_is_optional_but_typed(self):
        self.assertEqual(parse_reply(b'{"ok": true, "text": "hi"}', "stt"), "hi")
        self.assertEqual(parse_reply(self.OK, "stt"), "hi")
        self.assertEqual(parse_reply(b'{"ok": true, "text": "hi", "rid": true}', "stt").reason, "bad_frame")


class ReqIdWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tts = _load("reqid_tts_worker", "tts_worker.py")
        cls.stt = _load("reqid_stt_worker", "stt_worker.py")

    def tts_serve(self, *requests):
        out = io.BytesIO()
        code = self.tts.serve(io.BytesIO(b"".join(map(_framed, requests))), out, self.tts.fake_adapter(None))
        return code, _replies(out.getvalue())

    def test_tts_echoes_rid_unchanged(self):
        code, replies = self.tts_serve({"op": "tts", "text": "hi", "rid": 41}, {"op": "tts", "text": "", "rid": 42},
                                       {"op": "tts", "text": "hi"})
        self.assertEqual(code, 0)
        self.assertEqual([r.get("rid") for r in replies], [41, 42, None])
        self.assertNotIn("rid", replies[2])
        self.assertEqual(replies[1], {"ok": False, "error": "bad_text", "rid": 42})

    def test_tts_bad_rid_is_bad_frame(self):
        for rid in (True, 1.0, "1", None):
            self.assertEqual(self.tts_serve({"op": "tts", "text": "hi", "rid": rid}),
                             (self.tts.EXIT_BAD_FRAME, []))

    def stt_main(self, *requests):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(tmp)
            audio = os.path.join(root, "a.wav")
            Path(audio).write_bytes(b"x")
            out = io.BytesIO()
            body = b"".join(_framed({**r, "path": audio} if r.get("path") == "AUDIO" else r) for r in requests)
            code = self.stt.main(["--adapter", "fake", "--model-dir", root, "--spool-root", root],
                                 stdin=io.BytesIO(body), stdout=out, adapters={"fake": lambda md: (lambda p: "hi")})
            return code, _replies(out.getvalue())

    def test_stt_echoes_rid_unchanged(self):
        code, replies = self.stt_main({"op": "stt", "path": "AUDIO", "rid": 9}, {"op": "stt", "path": "rel", "rid": 10},
                                      {"op": "stt", "path": "AUDIO"})
        self.assertEqual(code, 0)
        self.assertEqual(replies, [{"ok": True, "text": "hi", "rid": 9},
                                   {"ok": False, "error": "path_outside", "rid": 10},
                                   {"ok": True, "text": "hi"}])

    def test_stt_bad_rid_is_bad_frame(self):
        for rid in (True, 1.0, "1", None):
            self.assertEqual(self.stt_main({"op": "stt", "path": "AUDIO", "rid": rid}), (3, []))


if __name__ == "__main__":
    unittest.main()
