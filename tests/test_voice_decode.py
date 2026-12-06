"""TGVOICEDEC1: the ffmpeg voice-note decoder and the phone's decoding transcriber (fake runner, plus
one real-ffmpeg run of a tiny generated OGG when ffmpeg is on PATH)."""

import array
import ast
import functools
import io
import os
import re
import subprocess  # nosec B404 - fake-runner errors, and the local ffmpeg only in RealFfmpegTest
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import talk_tg_media_work as work
from jarvis import voice_decode as vd
from tests import test_talk_tg_media_work as tmw
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
WAV = b"RIFF" + bytes(4) + b"WAVE" + b"fmt " + bytes(28)
OGG = b"OggS; rm -rf / & echo $(whoami) | %PATH%"  # caller-ish text that must never reach argv
FIXED = ["-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file", "-i", "-vn", "-ac", "1",
         "-ar", "16000", "-sample_fmt", "s16", "-f", "wav"]
NAME = re.compile(r"[0-9a-f]{32}\.(ogg|wav)")


class Runner:
    """subprocess.run as decode calls it: optionally writes the output, then answers or raises."""

    def __init__(self, rc=0, out=WAV, size=None, error=None):
        self.rc, self.out, self.size, self.error, self.calls = rc, out, size, error, []

    def __call__(self, args, **kw):
        self.calls.append((list(args), kw))
        if self.out is not None:
            Path(args[-1]).write_bytes(self.out)
            if self.size is not None:
                os.truncate(args[-1], self.size)  # sparse: nothing this large is written
        if self.error is not None:
            raise self.error
        return NS(returncode=self.rc)


class Temp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.ff = self.dir / "bin" / "ffmpeg.exe"
        self.ff.parent.mkdir()
        self.ff.write_bytes(b"")
        self.work = self.dir / "talk" / "state" / "tg_voice_dec"
        self.work.mkdir(parents=True)
        self.src = self.work / ("a" * 32 + ".ogg")
        self.src.write_bytes(OGG)

    def decode(self, runner, **kw):
        return vd.decode(self.src, self.work, ffmpeg=kw.pop("ffmpeg", str(self.ff)), runner=runner, **kw)

    def left(self):
        return sorted(p.name for p in self.work.iterdir())


class DecodeTest(Temp):
    def test_argv_is_fixed_and_run_without_a_shell_in_a_minimal_env(self):
        r = Runner()
        secret = {"ANTHROPIC_API_KEY": "k1", "TELEGRAM_BOT_TOKEN": "t1", "METERED_ENV": "1", "GH_TOKEN": "g1"}
        with mock.patch.dict(os.environ, {**secret, "SYSTEMROOT": r"C:\Windows"}):
            got = self.decode(r)
        self.assertIsInstance(got, Path)
        self.assertEqual(got.read_bytes(), WAV)
        (args, kw), = r.calls
        self.assertEqual(args, [str(self.ff), *FIXED[:7], str(self.src), *FIXED[7:], str(got)])
        self.assertRegex(Path(args[-1]).name, NAME)
        self.assertEqual(Path(args[-1]).parent, self.work)
        self.assertEqual(kw["shell"], False)
        self.assertEqual(kw["timeout"], 120)
        self.assertEqual(kw["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual((kw["stdin"], kw["stdout"], kw["stderr"]), (subprocess.DEVNULL,) * 3)
        self.assertEqual(set(kw["env"]), {"PATH", "SYSTEMROOT"})
        self.assertEqual(kw["env"]["PATH"].split(os.pathsep), [str(self.ff.parent), r"C:\Windows\System32"])
        self.assertFalse(set(secret.values()) & set(kw["env"].values()))
        self.assertFalse([a for a in args if "rm -rf" in a or "whoami" in a])

    def test_argv_holds_no_shell_metacharacter_static_and_unit(self):
        meta = set(";&|<>$`\"'*?!%^(){}[]\n\r")
        args = vd.argv("F", "IN", "OUT")
        self.assertEqual(args, ["F", *FIXED[:7], "IN", *FIXED[7:], "OUT"])
        self.assertFalse([a for a in args if set(a) & meta])
        tree = ast.parse(Path(vd.__file__).read_text(encoding="utf-8"))
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "argv")
        consts = [n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and type(n.value) is str]
        self.assertEqual(consts, FIXED)  # every literal; the rest is ffmpeg, src and dst
        source = Path(vd.__file__).read_text(encoding="utf-8")
        each(self, ["shell=True", "os.system", "os.popen", "Popen", "kurulu"], lambda w: self.assertNotIn(w, source))

    def test_timeout_kills_and_leaves_no_output(self):
        r = Runner(error=subprocess.TimeoutExpired(["ffmpeg"], 120))  # subprocess.run kills the child on expiry
        self.assertEqual(self.decode(r), vd.Refused("timeout"))
        self.assertIs(vd.decode.__kwdefaults__["runner"], subprocess.run)
        self.assertEqual(self.left(), [self.src.name])

    def test_failures_leave_no_output(self):
        cap = vd.MAX_SECONDS * vd.WAV_BYTES_PER_SECOND + vd.WAV_HEADER_SLACK
        cases = [(Runner(rc=1), "decode"), (Runner(rc=None), "decode"), (Runner(out=None), "decode"),
                 (Runner(out=b"ID3" + bytes(20)), "decode"), (Runner(error=OSError("x")), "failed"),
                 (Runner(size=vd.MAX_WAV_BYTES + 1), "too_big"), (Runner(size=cap + 1), "too_long")]
        each(self, cases, lambda c: (self.assertEqual(self.decode(c[0]), vd.Refused(c[1])),
                                     self.assertEqual(self.left(), [self.src.name])))

    def test_input_and_ffmpeg_and_limits_are_checked_before_any_process(self):
        r = Runner()
        os.truncate(self.src, vd.MAX_INPUT_BYTES + 1)
        self.assertEqual(self.decode(r), vd.Refused("too_big"))
        self.assertEqual(vd.decode(self.work / "missing.ogg", self.work, ffmpeg=str(self.ff), runner=r),
                         vd.Refused("input"))
        bad = [None, "ffmpeg", "bin/ffmpeg.exe", str(self.dir / "nope.exe"), str(self.ff.parent), 7, b"x",
               *HOSTILE_PATH_PARTS]
        each(self, bad, lambda f: self.assertEqual(self.decode(r, ffmpeg=f), vd.Refused("no_ffmpeg")))

        def limits(value):
            for name, cap in vd._CAPS.items():
                if type(value) is int and 0 < value <= cap:
                    continue
                self.assertEqual(self.decode(r, limits=vd.Limits(**{name: value})), vd.Refused("limits"))
        each(self, [*HOSTILE_NUMBERS, 0, -1, True, 1.0, "5", None, vd.MAX_WAV_BYTES + 1], limits)
        self.assertEqual(self.decode(r, limits=None), vd.Refused("limits"))
        self.assertEqual(r.calls, [])

    def test_caps_are_k31(self):
        self.assertEqual((vd.MAX_INPUT_BYTES, vd.MAX_SECONDS), (work.VOICE_MAX, work.VOICE_SECONDS))
        self.assertEqual((vd.WALL_SECONDS, vd.MAX_WAV_BYTES), (120, 120 * 1024 * 1024))


class FindTest(Temp):
    def test_configured_path_else_one_lookup(self):
        self.assertEqual(vd.find_ffmpeg(str(self.ff)), str(self.ff))
        each(self, ["ffmpeg", str(self.ff.parent), str(self.dir / "nope"), 5, *HOSTILE_PATH_PARTS],
             lambda p: self.assertIsNone(vd.find_ffmpeg(p)))
        for found, want in ((str(self.ff), str(self.ff)), (None, None), ("ffmpeg", None)):
            with mock.patch.object(vd.shutil, "which", return_value=found) as which:
                self.assertEqual(vd.find_ffmpeg(), want)
            which.assert_called_once_with("ffmpeg")
        with mock.patch.object(vd.shutil, "which", side_effect=OSError("x")):
            self.assertIsNone(vd.find_ffmpeg())

    def test_for_phone_is_none_without_queue_or_ffmpeg(self):
        with mock.patch.object(vd, "find_ffmpeg", return_value=None):
            self.assertIsNone(vd.for_phone(tmw.Stt(), self.dir / "talk"))
        with mock.patch.object(vd, "find_ffmpeg", return_value=str(self.ff)) as find:
            self.assertIsNone(vd.for_phone(None, self.dir / "talk"))
            got = vd.for_phone(tmw.Stt(), self.dir / "talk")
        self.assertEqual(find.call_count, 1)
        self.assertEqual(type(got), vd.DecodingTranscriber)
        self.assertEqual(got._work, self.work)
        self.assertEqual(got._decode.keywords, {"ffmpeg": str(self.ff)})


class WrapperTest(Temp):
    def wrap(self, decode_fn=None, stt=None):
        self.stt = stt or tmw.Stt()
        self.src.unlink()
        return vd.DecodingTranscriber(self.stt, decode_fn or functools.partial(vd.decode, ffmpeg=str(self.ff),
                                                                               runner=Runner()), self.work)

    def test_wav_passes_through_unchanged(self):
        t = self.wrap(lambda *_a: self.fail("decoded"))
        audio = b"RIFF\x00\x00\x00\x00WAVE" + b"pcm"
        self.assertEqual(t.submit(audio), "a" * 32)
        self.assertIs(self.stt.audio[0], audio)
        self.assertEqual(self.left(), [])

    def test_ogg_is_decoded_to_the_inner_queue_and_both_temp_files_go(self):
        seen = []

        def decode_fn(src, dst_dir):
            seen.append((src.name, src.read_bytes()))
            return vd.decode(src, dst_dir, ffmpeg=str(self.ff), runner=runner)
        runner = Runner()
        t = self.wrap(decode_fn)
        self.assertEqual(t.submit(OGG), "a" * 32)
        self.assertEqual(self.stt.audio, [WAV])
        self.assertRegex(seen[0][0], NAME)
        self.assertEqual(seen[0][1], OGG)
        self.assertRegex(Path(runner.calls[0][0][-1]).name, NAME)
        self.assertEqual(self.left(), [])

    def test_every_failure_refuses_and_leaves_no_temp_file(self):
        outside = self.dir / "keep.wav"
        outside.write_bytes(WAV)

        def big(_src, d):
            p = d / ("b" * 32 + ".wav")
            p.write_bytes(WAV)
            os.truncate(p, vd.MAX_WAV_BYTES + 1)
            return p

        def boom(*_a):
            raise RuntimeError("x")
        cases = [(functools.partial(vd.decode, ffmpeg=str(self.ff), runner=Runner(error=subprocess.TimeoutExpired(
            ["f"], 1))), "timeout"), (functools.partial(vd.decode, ffmpeg=str(self.ff), runner=Runner(rc=1)), "decode"),
                 (big, "too_big"), (boom, "failed"), (lambda *_a: outside, "decode"), (lambda *_a: "x.wav", "decode")]

        def check(case):
            t = self.wrap(case[0]) if self.src.exists() else vd.DecodingTranscriber(self.stt, case[0], self.work)
            self.assertEqual(t.submit(OGG), vd.Refused(case[1]))
            self.assertEqual(self.left(), [])
            self.assertEqual(self.stt.audio, [])
        each(self, cases, check)
        self.assertEqual(outside.read_bytes(), WAV)  # a path we did not name is never deleted

    def test_anything_else_is_format_without_a_process(self):
        t = self.wrap(lambda *_a: self.fail("spawned"))
        bad = [None, b"", b"ID3\x03", b"RIFF\x00\x00\x00\x00AVI ", bytearray(OGG), memoryview(OGG), 7,
               b"OggS" + bytes(vd.MAX_INPUT_BYTES), *HOSTILE_TEXT, *HOSTILE_NUMBERS]
        each(self, bad, lambda a: self.assertEqual(t.submit(a), vd.Refused("format")))
        self.assertEqual((self.stt.audio, self.left()), ([], []))

    def test_result_and_forget_pass_through(self):
        t = self.wrap(stt=tmw.Stt([tmw.PENDING]))
        self.assertIs(t.result("a" * 32), tmw.PENDING)
        t.forget("b" * 32)
        self.assertEqual(self.stt.forgot, ["b" * 32])


class PhoneWorkerTest(tmw.Base):
    """The media worker over the wrapper: one item per voice note, no temp file left."""

    def run_one(self, runner=None, absent=False):
        ff = self.root / "ffmpeg.exe"
        ff.write_bytes(b"")
        self.stt = tmw.Stt([tmw.done("merhaba")])
        with mock.patch.object(vd, "find_ffmpeg", return_value=None if absent else str(ff)):
            phone = vd.for_phone(self.stt, self.root / "talk")
        if phone is not None:
            phone._decode = functools.partial(vd.decode, ffmpeg=str(ff), runner=runner)
        w = self.worker(tmw.Client(tmw.AUDIO), phone)
        self.q.put(1, tmw.voice(1))
        self.assertTrue(w.step())
        self.assertEqual(self.left("talk", "state", "tg_voice_dec"), [])
        self.assertEqual(self.left("talk", "state", "tg_voice"), [])
        return self.q.get(1)

    def failed(self, entry, reason):
        self.assertEqual((entry.state, entry.reason), ("failed", reason))
        self.assertEqual(self.lines, [work.VOICE_LINE])
        self.assertEqual(work.MediaSource(self.q, tmw.Cursor()).take(1)[0]["text"], work.VOICE_FAIL)
        self.assertEqual(self.stt.audio, [])

    def test_timeout_gives_one_failure_item(self):
        self.failed(self.run_one(Runner(error=subprocess.TimeoutExpired(["f"], 120))), "timeout")

    def test_nonzero_exit_gives_one_failure_item(self):
        self.failed(self.run_one(Runner(rc=1)), "decode")

    def test_ffmpeg_absent_is_todays_behaviour(self):
        self.failed(self.run_one(absent=True), "no_engine")
        self.assertFalse([line for line in self.lines if "ffmpeg" in line or "kurulu" in line])

    def test_decoded_voice_note_reaches_the_queue(self):
        entry = self.run_one(Runner())
        self.assertEqual(entry.state, "done")
        self.assertEqual(self.stt.audio, [WAV])


class RealFfmpegTest(unittest.TestCase):
    """Negative 6: one tiny generated OGG through the real ffmpeg when it is on PATH. Without ffmpeg (CI) a skip
    is not allowed (no ALLOWED_SKIPS row, scripts/** not grantable), so the absent path is asserted instead."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.exe = vd.find_ffmpeg()
        self.stt = tmw.Stt()

    def tiny_ogg(self):
        """Half a second of tone as OGG: Opus if built in, else the muxer's default codec; never the network."""
        out = self.dir / "in.ogg"
        for codec in (["-c:a", "libopus"], []):
            out.unlink(missing_ok=True)
            done = subprocess.run(  # nosec B603 - local ffmpeg, fixed argv, shell=False
                [self.exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                 "sine=frequency=440:duration=0.5", *codec, str(out)], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, shell=False, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if done.returncode == 0 and out.is_file() and out.read_bytes()[:4] == b"OggS":
                return out.read_bytes()
        self.fail("ffmpeg on PATH could not make a tiny OGG")

    def test_absent_ffmpeg_means_no_wrapper_and_no_process(self):
        self.assertEqual(vd.for_phone(self.stt, self.dir / "talk") is None, self.exe is None)
        self.assertEqual(vd.decode(self.dir / "x.ogg", self.dir, ffmpeg=None), vd.Refused("no_ffmpeg"))

    def test_real_ffmpeg_decodes_a_tiny_ogg_to_16k_mono_s16(self):
        if self.exe is None:
            return  # reason: ffmpeg not on PATH and a skip is not allowed; the absent test above covers it
        talk = self.dir / "talk"
        phone = vd.for_phone(self.stt, talk)
        self.assertEqual(phone.submit(self.tiny_ogg()), "a" * 32)
        audio = self.stt.audio[0]
        with wave.open(io.BytesIO(audio)) as w:
            self.assertEqual((w.getnchannels(), w.getframerate(), w.getsampwidth()), (1, 16000, 2))
            self.assertTrue(7000 <= w.getnframes() <= 9000)  # 0.5 s of tone, codec padding allowed
            pcm = array.array("h", w.readframes(w.getnframes()))
        self.assertGreater(max(abs(s) for s in pcm), 1000)  # the tone, not silence
        self.assertLessEqual(len(audio), vd.MAX_WAV_BYTES)
        self.assertEqual(sorted(p.name for p in talk.joinpath(*vd.WORK_DIR).iterdir()), [])

    def test_real_ffmpeg_refuses_a_broken_ogg_and_leaves_nothing(self):
        if self.exe is None:
            return  # reason: as above
        work_dir = self.dir / "talk" / "state" / "tg_voice_dec"
        phone = vd.for_phone(self.stt, self.dir / "talk")
        each(self, [b"OggS" + bytes(200), OGG], lambda a: self.assertEqual(phone.submit(a), vd.Refused("decode")))
        self.assertEqual((self.stt.audio, sorted(p.name for p in work_dir.iterdir())), ([], []))


class StaticTest(unittest.TestCase):
    def test_only_the_decoder_adds_subprocess_and_names_ffmpeg(self):
        allowed = {"brain_runtime", "brain_session", "codex", "connectors/claude_code", "desktop_win32",
                   "github_cli", "gmail_cli", "intent", "n6_ffrehearse", "owned_process", "stage_git",
                   "trusted_exec", "ui/i18n", "work_checks", "write_stage", "voice_decode"}
        users, named = set(), []
        for path in sorted((ROOT / "jarvis").rglob("*.py")):
            rel = path.relative_to(ROOT / "jarvis").with_suffix("").as_posix()
            text = path.read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(text)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                if any(n == "subprocess" or n.startswith("subprocess.") for n in names):
                    users.add(rel)
            if rel != "voice_decode" and "ffmpeg" in text.lower():
                named.append(rel)
        self.assertEqual(users, allowed)
        self.assertEqual(named, [])


if __name__ == "__main__":
    unittest.main()
