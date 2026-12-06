"""ENGINEWORKER2: TTS worker script (frame protocol, fake + piper skeleton adapters).

The worker runs as a subprocess with a minimal env and a temp cwd/model dir;
pure helpers are tested in-process. No network, no real engine, no live data.
"""

import ast
import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import unicodedata
import unittest
import wave
from pathlib import Path
from unittest import mock

from tests.adversarial import HOSTILE_JSON, HOSTILE_TEXT, deep_json, each

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "dev" / "engines" / "tts_worker.py"
BAD = {"Cc", "Cf", "Cs"}


def _load():
    spec = importlib.util.spec_from_file_location("tts_worker_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ):  # keep the offline flags out of this test process
        spec.loader.exec_module(mod)
    return mod


W = _load()


def frame(body):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode("utf-8")
    return struct.pack(">I", len(body)) + body


def tts(text):
    return frame({"op": "tts", "text": text})


def replies(data):
    out, pos = [], 0
    while pos < len(data):
        (n,) = struct.unpack_from(">I", data, pos)
        out.append(json.loads(data[pos + 4:pos + 4 + n]))
        pos += 4 + n
    return out


def expected(text):
    if len(text) > 300:
        return "too_long"
    if not text or any(unicodedata.category(c) in BAD for c in text):
        return "bad_text"
    return None


class WorkerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.models = self.tmp / "models"
        self.models.mkdir()

    def run_worker(self, data, adapter="fake", extra_env=None):
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}
        env.update(extra_env or {})
        cmd = [sys.executable, str(SCRIPT), "--adapter", adapter, "--model-dir", str(self.models)]
        return subprocess.run(cmd, input=data, capture_output=True, env=env, cwd=self.tmp, timeout=120)

    def fake_piper(self, source):
        pkg = self.tmp / "site" / "piper"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text(source, encoding="utf-8")
        (self.models / "voice.onnx").write_bytes(b"x")
        (self.models / "voice.onnx.json").write_text("{}", encoding="utf-8")
        return {"PYTHONPATH": str(self.tmp / "site")}


class ProtocolTests(WorkerCase):
    def test_fake_round_trip_is_pcm16_mono_wav(self):
        p = self.run_worker(tts("Merhaba efendim"))
        self.assertEqual(p.returncode, 0, p.stderr)
        (reply,) = replies(p.stdout)
        self.assertEqual(set(reply), {"ok", "wav_b64"})
        self.assertIs(reply["ok"], True)
        wav = base64.b64decode(reply["wav_b64"], validate=True)
        self.assertEqual(wav[:4] + wav[8:12], b"RIFFWAVE")
        self.assertEqual(struct.unpack_from("<I", wav, 4)[0], len(wav) - 8)
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getcomptype()), (1, 2, "NONE"))
            self.assertGreater(w.getnframes(), 0)
        self.assertTrue(W.is_pcm16_mono(wav))

    def test_length_and_text_rules_in_one_session(self):
        texts = ["a" * 300, "a" * 301, "", "a\x07b", "a\nb", "ı" * 300]
        p = self.run_worker(b"".join(tts(t) for t in texts))
        self.assertEqual(p.returncode, 0, p.stderr)
        got = [r.get("error") if r["ok"] is False else None for r in replies(p.stdout)]
        self.assertEqual(got, [None, "too_long", "bad_text", "bad_text", "bad_text", None])
        for r in replies(p.stdout):
            self.assertIn(set(r), ({"ok", "wav_b64"}, {"ok", "error"}))

    def test_hostile_text_corpus(self):
        p = self.run_worker(b"".join(tts(t) for t in HOSTILE_TEXT))
        self.assertEqual(p.returncode, 0, p.stderr)
        got = dict(zip(HOSTILE_TEXT, replies(p.stdout)))
        self.assertEqual(len(replies(p.stdout)), len(HOSTILE_TEXT))
        each(self, HOSTILE_TEXT, lambda t: self.assertEqual(
            got[t].get("error") if got[t]["ok"] is False else None, expected(t)))

    def test_broken_frame_exits_with_no_partial_reply(self):
        good = self.run_worker(tts("ok")).stdout
        for tail in (b"\x00\x00", struct.pack(">I", 10) + b"abc", frame(b"{"),
                     frame({"op": "tts", "text": "a", "x": 1})):
            with self.subTest(tail=tail[:20]):
                p = self.run_worker(tts("ok") + tail)
                self.assertEqual(p.returncode, W.EXIT_BAD_FRAME)
                self.assertEqual(p.stdout, good)


class ArgsTests(WorkerCase):
    def test_unknown_adapter_exits_2_before_reading_stdin(self):
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}
        cmd = [sys.executable, str(SCRIPT), "--adapter", "nope", "--model-dir", str(self.models)]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env, cwd=self.tmp)
        try:
            code = p.wait(timeout=60)  # stdin stays open: a read would block until timeout
            self.assertEqual(code, 2)
            self.assertEqual(p.stdout.read(), b"")
        finally:
            for s in (p.stdin, p.stdout, p.stderr):
                s.close()
            if p.poll() is None:
                p.kill()

    def test_main_returns_codes_instead_of_raising(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(W.main(["--adapter", "nope", "--model-dir", "x"], io.BytesIO(), io.BytesIO()), 2)
            self.assertEqual(W.main(["--adapter", "fake"], io.BytesIO(), io.BytesIO()), 2)

    def test_output_error_returns_1(self):
        class Broken(io.BytesIO):
            def write(self, _data):
                raise OSError("pipe closed")

        self.assertEqual(W.main(["--adapter", "fake", "--model-dir", "x"], io.BytesIO(tts("a")), Broken()), 1)


class BadFrameCorpusTests(unittest.TestCase):
    """In-process serve(): every contract break ends the loop with no reply bytes."""

    def bodies(self):
        yield from (b"\x00", b"\x00\x00\x00", struct.pack(">I", 0), struct.pack(">I", W.FRAME_CAP + 1))
        yield struct.pack(">I", 10) + b"abc"
        req = json.dumps({"op": "tts", "text": "a"}).encode()
        yield struct.pack(">I", len(req) + 5) + req  # valid body, short of the announced size
        for raw in (b"\xff\xfe", b"{", b"[]", deep_json().encode(), '\ufeff{"op":"tts","text":"a"}'.encode()):
            yield frame(raw)
        for js in HOSTILE_JSON:
            yield frame(js.encode())
        for obj in ({"op": "tts"}, {"text": "a"}, {"op": "tts", "text": "a", "x": 1}, {"op": "stt", "text": "a"},
                    {"op": "tts", "text": 1}, {"op": "tts", "text": ["a"]}, {"op": "tts", "text": None},
                    {"op": "tts", "text": True}, "tts", None):
            yield frame(obj)
        yield frame(b'{"op":"tts","text":"a","text":"b"}')
        yield frame(b'{"op":"tts","text":"a","n":NaN}')

    def test_bad_frames(self):
        def check(data):
            out = io.BytesIO()
            self.assertEqual(W.serve(io.BytesIO(data), out, W.fake_adapter(".")), W.EXIT_BAD_FRAME)
            self.assertEqual(out.getvalue(), b"")
        each(self, list(self.bodies()), check)

    def test_oversize_header_refused_before_reading_body(self):
        class Feed:
            asked = []

            def read(self, n):
                self.asked.append(n)
                return struct.pack(">I", W.FRAME_CAP + 1) if len(self.asked) == 1 else b"x" * n

        out = io.BytesIO()
        self.assertEqual(W.serve(Feed(), out, W.fake_adapter(".")), W.EXIT_BAD_FRAME)
        self.assertEqual((Feed.asked, out.getvalue()), ([4], b""))

    def test_clean_eof_is_0(self):
        out = io.BytesIO()
        self.assertEqual(W.serve(io.BytesIO(tts("a") + tts("b")), out, W.fake_adapter(".")), 0)
        self.assertEqual([r["ok"] for r in replies(out.getvalue())], [True, True])


class AnswerTests(unittest.TestCase):
    def test_engine_failures_are_typed(self):
        def boom(_text):
            raise RuntimeError("engine died " * 50)

        self.assertEqual(W.answer("a", boom), {"ok": False, "error": "engine_error"})
        self.assertEqual(W.answer("a", lambda t: b"RIFF"), {"ok": False, "error": "engine_error"})
        self.assertEqual(W.answer("a", lambda t: "str"), {"ok": False, "error": "engine_error"})
        self.assertEqual(W.answer("a", "x" * 500), {"ok": False, "error": "x" * 200})

    def test_wav_checker_rejects_non_pcm16_mono(self):
        def wav(channels=1, width=2, frames=b"\x00\x00" * 4):
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(channels)
                w.setsampwidth(width)
                w.setframerate(16000)
                w.writeframes(frames)
            return buf.getvalue()

        good = wav()
        self.assertTrue(W.is_pcm16_mono(good))
        fmt_small = good[:16] + struct.pack("<I", 14) + good[20:]
        tag3 = good[:20] + struct.pack("<H", 3) + good[22:]
        def riff(chunks):
            return b"RIFF" + struct.pack("<I", len(chunks) + 4) + b"WAVE" + chunks

        fmt = good[12:36]
        self.assertTrue(W.is_pcm16_mono(riff(fmt + b"data" + struct.pack("<I", 2) + b"\x00\x00")))
        bad = [wav(channels=2, frames=b"\x00" * 16), wav(width=1, frames=b"\x00" * 4),
               good[:-2], good + b"\x00\x00", good[:4] + b"\xff" + good[5:], b"RIFX" + good[4:],
               fmt_small, tag3, good[:36] + b"LIST" + good[40:], good[:40] + struct.pack("<I", 99) + good[44:],
               good[:40] + struct.pack("<I", 100) + good[44:],  # data runs past the end, RIFF size consistent
               riff(fmt + b"data" + struct.pack("<I", 7) + b"\x00" * 8),  # odd data size, in bounds
               riff(b"data" + struct.pack("<I", 2) + b"\x00\x00"),  # data before any fmt
               riff(b"fmt " + struct.pack("<I", 14) + fmt[8:22]),  # 14-byte fmt at the end
               riff(fmt[:10] + struct.pack("<H", 2) + fmt[12:] + fmt + b"data" + struct.pack("<I", 2) + b"\x00\x00")]  # stereo fmt, then mono fmt
        each(self, bad, lambda d: self.assertFalse(W.is_pcm16_mono(d)))


class PiperTests(WorkerCase):
    def test_missing_model_is_not_configured(self):
        p = self.run_worker(tts("a"), adapter="piper")
        self.assertEqual((p.returncode, replies(p.stdout)), (0, [{"ok": False, "error": "not_configured"}]))
        env = self.fake_piper("class PiperVoice:\n    load = staticmethod(lambda path: PiperVoice())\n")
        (self.models / "voice.onnx.json").unlink()  # package present, model sidecar missing
        p = self.run_worker(tts("a"), adapter="piper", extra_env=env)
        self.assertEqual((p.returncode, replies(p.stdout)), (0, [{"ok": False, "error": "not_configured"}]))
        self.assertEqual(W.piper_adapter("a\x00b"), "not_configured")

    def test_missing_package_is_not_configured(self):
        env = self.fake_piper("raise ImportError('not installed')\n")
        p = self.run_worker(tts("a"), adapter="piper", extra_env=env)
        self.assertEqual((p.returncode, replies(p.stdout)), (0, [{"ok": False, "error": "not_configured"}]))

    def test_offline_env_before_import_and_stdout_only_frames(self):
        rec = self.tmp / "env.txt"
        env = self.fake_piper(
            "import os\n"
            "print('import noise')\n"
            "keys = ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY')\n"
            "with open(os.environ['TTSW_REC'], 'w') as f:\n"
            "    f.write(','.join(os.environ.get(k, '') for k in keys))\n"
            "class PiperVoice:\n"
            "    @staticmethod\n"
            "    def load(path):\n"
            "        return PiperVoice()\n"
            "    def synthesize_wav(self, text, w):\n"
            "        print('synth noise', flush=True)\n"
            "        os.write(1, b'native noise')\n"
            "        w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050)\n"
            "        w.writeframes(b'\\x00\\x00' * len(text))\n")
        env["TTSW_REC"] = str(rec)
        p = self.run_worker(tts("abc"), adapter="piper", extra_env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(rec.read_text(encoding="utf-8"), "1,1,1")
        (reply,) = replies(p.stdout)
        self.assertIs(reply["ok"], True)
        self.assertTrue(W.is_pcm16_mono(base64.b64decode(reply["wav_b64"])))
        self.assertIn(b"native noise", p.stderr)


class VoiceTests(WorkerCase):
    """TTSENGINE1: --voice NAME (^[A-Za-z0-9_.-]{1,64}$) picks <model-dir>/NAME.onnx + .json; absent: the first."""
    VOICE = re.compile(r"[A-Za-z0-9_.-]{1,64}")

    def model(self, name, sidecar=True):
        (self.models / f"{name}.onnx").write_bytes(b"x")
        if sidecar:
            (self.models / f"{name}.onnx.json").write_text("{}", encoding="utf-8")

    def code(self, voice, adapter="fake"):
        class NoRead(io.BytesIO):
            def read(self, *_args):
                raise AssertionError("stdin read")

        err = io.StringIO()
        argv = ["--adapter", adapter, "--model-dir", str(self.models), f"--voice={voice}"]
        with contextlib.redirect_stderr(err):
            got = W.main(argv, NoRead() if not self.VOICE.fullmatch(voice) else io.BytesIO(), io.BytesIO())
        return got, err.getvalue()

    def test_a_bad_voice_exits_2_before_reading_stdin_and_never_echoes_it(self):
        for voice in ("../x", "", "a" * 65, "a/b", "a\\b", "x\x00", "ünl", "secret name"):
            with self.subTest(voice=voice):
                got, err = self.code(voice)
                self.assertEqual(got, 2)
                if voice:
                    self.assertNotIn(voice, err)
        for voice in ("nl", "a_b.c-1", "a" * 64, "-", "..", "--"):
            with self.subTest(voice=voice):
                self.assertEqual(self.code(voice)[0], 0)

    def test_hostile_text_as_voice_runs_only_when_it_matches_the_rule(self):
        each(self, HOSTILE_TEXT, lambda t: self.assertEqual(
            self.code(t)[0], 0 if self.VOICE.fullmatch(t) else 2))

    def piper(self):
        fake = mock.Mock()
        fake.PiperVoice.load.side_effect = lambda path: path
        return fake, mock.patch.dict(sys.modules, {"piper": fake})

    def test_the_voice_selects_its_own_model_and_no_voice_keeps_the_first(self):
        self.model("a")
        self.model("nl")
        fake, patch = self.piper()
        with patch:
            self.assertEqual(W.main(["--adapter", "piper", "--model-dir", str(self.models), "--voice", "nl"],
                                    io.BytesIO(), io.BytesIO()), 0)
            self.assertEqual(fake.PiperVoice.load.call_args.args, (str(self.models / "nl.onnx"),))
            self.assertTrue(callable(W.piper_adapter(str(self.models))))
            self.assertEqual(fake.PiperVoice.load.call_args.args, (str(self.models / "a.onnx"),))

    def test_a_missing_voice_model_or_sidecar_is_not_configured(self):
        self.model("a")
        self.model("nl", sidecar=False)
        fake, patch = self.piper()
        with patch:
            self.assertEqual(W.piper_adapter(str(self.models), "nl"), "not_configured")
            self.assertEqual(W.piper_adapter(str(self.models), "de"), "not_configured")
            self.assertEqual(W.piper_adapter("a\x00b", "nl"), "not_configured")
        fake.PiperVoice.load.assert_not_called()


class StaticTests(unittest.TestCase):
    def test_jarvis_never_imports_worker_or_piper(self):
        pattern = re.compile(r"tts_worker|^\s*(import|from)\s+piper\b", re.M)
        hits = [str(p) for p in (ROOT / "jarvis").rglob("*.py")
                if pattern.search(p.read_text(encoding="utf-8", errors="replace"))]
        self.assertEqual(hits, [])

    def test_offline_env_set_at_module_top_and_no_top_level_engine_import(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        top = [ast.unparse(n) for n in tree.body]
        self.assertIn("os.environ.update(OFFLINE_ENV)", top)
        self.assertLess(top.index("os.environ.update(OFFLINE_ENV)"),
                        next(i for i, n in enumerate(tree.body) if isinstance(n, ast.FunctionDef)))
        for n in tree.body:
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in n.names] + [getattr(n, "module", None) or ""]
                self.assertFalse(any(x.split(".")[0] == "piper" for x in names), ast.unparse(n))
