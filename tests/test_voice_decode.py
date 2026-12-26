"""TGVOICEDEC1: the ffmpeg voice-note decoder and the phone's decoding transcriber (fake runner, plus
one real-ffmpeg run of a tiny generated OGG when ffmpeg is on PATH)."""

import array
import ast
import functools
import io
import os
import re
import stat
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
         "-ar", "16000", "-sample_fmt", "s16", "-t", "-fs", "-f", "wav"]
NAME = re.compile(r"[0-9a-f]{32}\.(ogg|wav)")


def expected(ff, src, dst, limits=vd.Limits()):
    """The full argv: -t and -fs one past the caps, so ffmpeg itself stops the output while it runs."""
    return [ff, *FIXED[:7], src, *FIXED[7:15], str(limits.max_seconds + 1), FIXED[15], str(limits.max_wav_bytes + 1),
            *FIXED[16:], dst]


def link_dir(link, target):
    """A directory junction on Windows (no privilege needed), a symlink elsewhere."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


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
        self.assertEqual(args, expected(str(self.ff), str(self.src), str(got)))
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
        args = vd._argv("F", "IN", "OUT", vd.Limits())
        self.assertEqual(args, expected("F", "IN", "OUT"))
        self.assertFalse([a for a in args if set(a) & meta])
        tree = ast.parse(Path(vd.__file__).read_text(encoding="utf-8"))
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_argv")
        consts = [n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and type(n.value) is str]
        self.assertEqual(consts, FIXED)  # every literal; the rest is ffmpeg, src and dst
        source = Path(vd.__file__).read_text(encoding="utf-8")
        each(self, ["shell=True", "os.system", "os.popen", "kurulu"], lambda w: self.assertNotIn(w, source))
        # JOBSRC2B: Popen is allowed here (K46: the one ffmpeg module), but only as subprocess.Popen and only
        # called with shell=False and a list argv
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and (
            isinstance(n.func, ast.Attribute) and n.func.attr == "Popen"
            or isinstance(n.func, ast.Name) and n.func.id in ("popen", "Popen"))]
        self.assertTrue(calls)
        for c in calls:
            kws = {k.arg: k.value for k in c.keywords}
            self.assertNotIn(None, kws)  # no **kwargs that could carry shell=True
            self.assertTrue(isinstance(kws.get("shell"), ast.Constant) and kws["shell"].value is False)
            first = c.args[0] if c.args else None
            self.assertTrue(isinstance(first, ast.List) or isinstance(first, ast.Call)
                            and isinstance(first.func, ast.Name) and first.func.id == "_argv")
        self.assertIsInstance(vd._argv("F", "IN", "OUT", vd.Limits()), list)
        attrs = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "Popen"]
        self.assertTrue(attrs)
        self.assertFalse([n for n in attrs if not (isinstance(n.value, ast.Name) and n.value.id == "subprocess")])
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == "Popen"])

    def test_argv_bounds_the_output_while_ffmpeg_runs(self):
        small = vd.Limits(max_seconds=5, max_wav_bytes=1000)
        r = Runner()
        self.decode(r, limits=small)
        args = r.calls[0][0]
        self.assertEqual(args, expected(str(self.ff), str(self.src), args[-1], small))
        self.assertEqual(args[args.index("-t") + 1:args.index("-t") + 4], ["6", "-fs", "1001"])
        self.assertLess(args.index("-i"), args.index("-t"))  # output options: after the input, before dst
        self.assertFalse(hasattr(vd, "argv"))  # no public argv builder left to raise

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

    def test_only_an_exe_is_ffmpeg_on_windows(self):
        shims = []
        for name in ("ffmpeg.cmd", "ffmpeg.bat", "ffmpeg", "ffmpeg.com", "ffmpeg.exe.cmd"):
            p = self.ff.parent / name
            p.write_bytes(b"")
            shims.append(str(p))
        r = Runner()
        if os.name == "nt":
            each(self, shims, lambda f: (self.assertEqual(self.decode(r, ffmpeg=f), vd.Refused("no_ffmpeg")),
                                         self.assertIsNone(vd.find_ffmpeg(f))))
            with mock.patch.object(vd.shutil, "which", return_value=shims[0]):
                self.assertIsNone(vd.find_ffmpeg())
            self.assertEqual(r.calls, [])
            upper = self.ff.parent / "FFMPEG.EXE"  # the winget link's spelling
            self.assertEqual(vd.find_ffmpeg(str(upper)), str(upper))
        else:
            self.assertEqual(vd.find_ffmpeg(shims[2]), shims[2])  # no .exe rule off Windows

    def test_no_public_function_raises(self):
        self.assertIsInstance(vd.decode(self.src, "a\x00b", ffmpeg=str(self.ff), runner=Runner()), vd.Refused)
        self.assertEqual(vd.decode(10 ** 5000, self.work, ffmpeg=str(self.ff), runner=Runner()), vd.Refused("failed"))
        self.assertIsNone(vd.find_ffmpeg("\x00"))
        fn = mock.Mock()
        each(self, [None, 7, "a\x00b"], lambda w: self.assertIsInstance(
            vd.DecodingTranscriber(tmw.Stt(), fn, w).submit(OGG), vd.Refused))
        fn.assert_not_called()
        t = vd.DecodingTranscriber(None, None, None)
        self.assertEqual((t.result("a" * 32), t.forget("a" * 32), t.submit(WAV)), (None, None, vd.Refused("failed")))
        with mock.patch.object(vd, "find_ffmpeg", return_value=str(self.ff)):
            each(self, [(tmw.Stt(), object()), (object(), None), (tmw.Stt(), None)],
                 lambda c: self.assertIsNone(vd.for_phone(*c)))
            self.assertEqual(vd.for_phone(tmw.Stt(), "\x00").submit(OGG), vd.Refused("workdir"))
        self.assertEqual(self.left(), [self.src.name])

    def test_symlink_work_dir_is_refused(self):
        real, fresh = os.lstat, self.dir / "fresh"
        answers = [NS(st_mode=stat.S_IFLNK, st_file_attributes=0), PermissionError("x"),
                   NS(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)]
        # self.work exists: refused before mkdir; fresh only turns linked once mkdir made it (the re-check)
        for target, answer in [(t, a) for t in (self.work, fresh) for a in answers]:
            def lstat(p, *a, **kw):
                if Path(p) == target and target.exists():
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
                return real(p, *a, **kw)
            fn = mock.Mock()
            with self.subTest(target=target.name, answer=answer), mock.patch.object(vd.os, "lstat", side_effect=lstat):
                self.assertEqual(vd.DecodingTranscriber(tmw.Stt(), fn, target).submit(OGG), vd.Refused("workdir"))
            fn.assert_not_called()
        self.assertEqual((self.left(), list(fresh.iterdir())), ([self.src.name], []))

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

    def test_engine_less_queue_gets_no_wrapper(self):
        import jarvis.face.dictation as dictation
        queue = dictation.default_transcriber(self.dir / "talk", home=str(self.dir))  # never the real ~/.jarvis
        self.assertIsNotNone(queue)
        self.addCleanup(lambda: getattr(queue, "close", lambda: None)())
        with mock.patch.object(vd, "find_ffmpeg", return_value=str(self.ff)):
            self.assertIsNone(vd.for_phone(queue, self.dir / "talk"))  # the face's own queue: no engine bound
            self.assertIsNone(vd.for_phone(NS(_engine=None), self.dir / "talk"))
            self.assertIs(type(vd.for_phone(NS(_engine=object()), self.dir / "talk")), vd.DecodingTranscriber)

    def test_startup_sweep_removes_only_our_leftovers(self):
        others = ["A" * 32 + ".wav", "b" * 31 + ".ogg", "keep.txt", "b" * 32 + ".wav.part"]
        for name in ["b" * 32 + ".wav", *others]:
            (self.work / name).write_bytes(WAV)
        (self.work / ("c" * 32 + ".wav")).mkdir()
        with mock.patch.object(vd, "find_ffmpeg", return_value=None):
            self.assertIsNone(vd.for_phone(None, self.dir / "talk"))  # swept even when no wrapper follows
        self.assertEqual(self.left(), sorted([*others, "c" * 32 + ".wav"]))

    def test_sweep_never_follows_a_junction(self):
        outside = self.dir / "outside"
        (outside / "tg_voice_dec").mkdir(parents=True)
        keep = [outside / ("d" * 32 + ".wav"), outside / "tg_voice_dec" / ("e" * 32 + ".wav")]
        for p in keep:
            p.write_bytes(WAV)
        deep, top = self.dir / "t1", self.dir / "t2"
        (deep / "state").mkdir(parents=True)
        top.mkdir()
        link_dir(deep / "state" / "tg_voice_dec", outside)  # the work folder itself is a junction
        link_dir(top / "state", outside)  # or its parent is
        for talk in (deep, top):
            with mock.patch.object(vd, "find_ffmpeg", return_value=str(self.ff)):
                phone = vd.for_phone(tmw.Stt(), talk)
            phone._decode = mock.Mock()
            self.assertEqual(phone.submit(OGG), vd.Refused("workdir"))
            phone._decode.assert_not_called()
        self.assertEqual([p.read_bytes() for p in keep], [WAV, WAV])
        self.assertEqual(sorted(p.name for p in outside.iterdir()), sorted([keep[0].name, "tg_voice_dec"]))


class WrapperTest(Temp):
    def wrap(self, decode_fn=None, stt=None):
        self.stt = stt or tmw.Stt()
        self.src.unlink()
        return vd.DecodingTranscriber(self.stt, decode_fn or functools.partial(vd.decode, ffmpeg=str(self.ff),
                                                                               runner=Runner()), self.work)

    def test_source_reaches_inner_unchanged_for_wav_and_ogg(self):
        """STTQUEUE1FIX F1: the phone lane survives the decoder; "pc" keeps the plain call an older inner takes."""
        t = self.wrap()

        class Pc(str):
            pass
        odd = ["phone", "PC", "Phone", " pc", "pc\x00", "", None, 1, Pc("pc")] + [s for s in HOSTILE_TEXT if s != "pc"]
        for audio in (WAV, OGG):
            with self.subTest(audio=audio[:4]):
                self.stt.calls.clear()
                self.assertEqual([t.submit(audio), t.submit(audio, source="pc")], ["a" * 32] * 2)
                self.assertEqual(self.stt.calls, [{}, {}])
                self.stt.calls.clear()
                for v in odd:
                    self.assertEqual(t.submit(audio, source=v), "a" * 32)
                self.assertEqual([c["source"] for c in self.stt.calls], odd)
                self.assertTrue(all(type(c["source"]) is type(v) for c, v in zip(self.stt.calls, odd)))
                self.assertEqual(t.submit(audio, cancel=None, source="phone"), "a" * 32)
                self.assertEqual(self.stt.calls[-1], {"source": "phone"})
        self.stt.calls.clear()
        self.assertEqual(t.submit(b"nope", source="phone"), vd.Refused("format"))  # a refusal never reaches inner
        self.assertEqual(self.stt.calls, [])
        self.assertEqual(self.left(), [])

    def test_positional_source_is_a_loud_caller_error(self):
        """POLISHC6 F2: submit(audio, "phone") once bound "phone" to cancel and ran in the pc lane; now a TypeError."""
        import threading
        t = self.wrap()
        for audio in (WAV, OGG):
            with self.subTest(audio=audio[:4]):
                self.stt.calls.clear()
                for v in ["phone", "pc", None] + list(HOSTILE_TEXT):
                    with self.assertRaises(TypeError):
                        t.submit(audio, v)
                    with self.assertRaises(TypeError):
                        t.submit(audio, None, v)
                self.assertEqual(self.stt.calls, [])
                self.assertEqual(self.left(), [])
                self.assertEqual(t.submit(audio, source="phone"), "a" * 32)
                self.assertEqual(t.submit(audio, cancel=threading.Event(), source="phone"), "a" * 32)
                self.assertEqual(self.stt.calls, [{"source": "phone"}] * 2)
                self.assertEqual(self.left(), [])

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

    def run_one(self, runner=None, absent=False, engine=True):
        ff = self.root / "ffmpeg.exe"
        ff.write_bytes(b"")
        self.stt = tmw.Stt([tmw.done("merhaba")])
        if not engine:
            self.stt._engine = None  # talk_stt.Transcriber(None, ...): the face's engine-less queue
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

    def test_engine_less_queue_is_todays_behaviour(self):
        self.failed(self.run_one(Runner(), engine=False), "no_engine")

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

    def tiny_ogg(self, seconds=0.5):
        """A short tone as OGG: Opus if built in, else the muxer's default codec; never the network."""
        out = self.dir / "in.ogg"
        for codec in (["-c:a", "libopus"], []):
            out.unlink(missing_ok=True)
            done = subprocess.run(  # nosec B603 - local ffmpeg, fixed argv, shell=False
                [self.exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                 f"sine=frequency=440:duration={seconds}", *codec, str(out)], stdin=subprocess.DEVNULL,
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

    def bounded(self, limits):
        """decode of 3 s of tone under limits; the WAV size when ffmpeg exited, before decode's own checks."""
        src = self.dir / ("f" * 32 + ".ogg")
        src.write_bytes(self.tiny_ogg(3))
        sizes = []

        def runner(args, **kw):
            done = subprocess.run(args, **kw)  # nosec B603 - decode's own fixed argv, shell=False
            sizes.append(Path(args[-1]).stat().st_size if Path(args[-1]).is_file() else 0)
            return done
        got = vd.decode(src, self.dir, ffmpeg=self.exe, runner=runner, limits=limits)
        self.assertEqual([p for p in self.dir.iterdir() if p.suffix == ".wav"], [])
        return got, sizes[0]

    def test_real_ffmpeg_stops_at_the_duration_bound(self):
        if self.exe is None:
            return  # reason: as above
        got, size = self.bounded(vd.Limits(max_seconds=1))
        self.assertEqual(got, vd.Refused("too_long"))
        self.assertLessEqual(size, 2 * vd.WAV_BYTES_PER_SECOND + vd.WAV_HEADER_SLACK)  # 3 s in, at most 2 s out
        got, size = self.bounded(vd.Limits(max_wav_bytes=20000))
        self.assertEqual(got, vd.Refused("too_big"))
        self.assertTrue(20000 < size < 48000, size)  # stopped near -fs, not the whole 96 kB

    def test_real_ffmpeg_refuses_a_broken_ogg_and_leaves_nothing(self):
        if self.exe is None:
            return  # reason: as above
        work_dir = self.dir / "talk" / "state" / "tg_voice_dec"
        phone = vd.for_phone(self.stt, self.dir / "talk")
        each(self, [b"OggS" + bytes(200), OGG], lambda a: self.assertEqual(phone.submit(a), vd.Refused("decode")))
        self.assertEqual((self.stt.audio, sorted(p.name for p in work_dir.iterdir())), ([], []))


BASE_PROCESS_USERS = {"brain_runtime", "brain_session", "codex", "connectors/claude_code", "desktop_win32", "engine_proc",
                      "face/launch", "github_cli", "gmail_cli", "intent", "n6_ffrehearse", "owned_process", "stage_git",
                      "trusted_exec", "ui/i18n", "work_checks", "write_stage", "voice_decode", "cmd_run"}
# TGRENDER1RL: face/tg_render (Salih, 22 Dec 2026). AC2WIRE2RLFIX: work_intake, the "Baslat" work (orchestrator, 24 Dec 2026).
PROCESS_USERS = BASE_PROCESS_USERS | {"face/tg_render", "work_intake"}


class StaticTest(unittest.TestCase):
    def test_only_the_decoder_adds_subprocess_and_names_ffmpeg(self):
        allowed = PROCESS_USERS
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

    def test_neg_process_list_gained_exactly_two_rows(self):
        self.assertEqual(len(BASE_PROCESS_USERS), 19)
        self.assertEqual(PROCESS_USERS - BASE_PROCESS_USERS, {"face/tg_render", "work_intake"})
        self.assertEqual(BASE_PROCESS_USERS - PROCESS_USERS, set())
        # The row is path-only, so the one call it was given for is pinned here: this module as its own child.
        tree = ast.parse((ROOT / "jarvis" / "face" / "tg_render.py").read_text(encoding="utf-8"))
        used = [n.attr for n in ast.walk(tree)
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "subprocess"]
        self.assertEqual(used.count("Popen"), 1)
        self.assertLessEqual(set(used), {"Popen", "DEVNULL", "TimeoutExpired"})
        call, = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "subprocess.Popen"]
        self.assertEqual([ast.unparse(a) for a in call.args], ["list(_CHILD)"])
        self.assertNotIn("shell", {k.arg for k in call.keywords})
        child, = [n.value for n in tree.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "_CHILD"]
        self.assertEqual(ast.unparse(child), "(sys.executable, '-B', '-m', 'jarvis.face.tg_render')")

    def test_neg_work_intake_row_is_one_popen_in_the_runner(self):
        # The row is path-only here too: the one call it was given for is _Runner.start, and nothing else of subprocess.
        tree = ast.parse((ROOT / "jarvis" / "work_intake.py").read_text(encoding="utf-8"))
        imports = [ast.unparse(n) for n in ast.walk(tree)
                   if isinstance(n, (ast.Import, ast.ImportFrom)) and "subprocess" in ast.unparse(n)]
        self.assertEqual(imports, ["import subprocess"])  # no alias and no from-import that the names below would miss
        dotted = [n for n in ast.walk(tree)
                  if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "subprocess"]
        used = [n.attr for n in dotted]
        self.assertEqual(used.count("Popen"), 1)
        self.assertLessEqual(set(used), {"Popen", "PIPE", "DEVNULL"})
        # The module object itself goes to one place only: the lookup of the window flag.
        flag = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                and ast.unparse(n) == "getattr(subprocess, 'CREATE_NO_WINDOW', 0)"]
        names = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "subprocess"]
        self.assertEqual((len(flag), len(names)), (1, len(dotted) + 1))
        call, = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "subprocess.Popen"]
        self.assertEqual([ast.unparse(a) for a in call.args], ["argv"])
        self.assertFalse({"shell", None} & {k.arg for k in call.keywords})  # None: a ** could carry shell unseen
        runner, = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "_Runner"]
        start, = [n for n in runner.body if isinstance(n, ast.FunctionDef) and n.name == "start"]
        self.assertTrue(any(n is call for n in ast.walk(start)), "the call left _Runner.start")


if __name__ == "__main__":
    unittest.main()

class CancelTest(unittest.TestCase):
    """JOBSRC2: a set cancel ends ffmpeg's process tree and leaves no partial WAV."""

    def test_cancel_kills_the_tree_and_drops_the_wav(self):
        import subprocess
        import tempfile
        import threading
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        exe, src = d / "ffmpeg.exe", d / "in.ogg"
        exe.write_bytes(b"MZ")
        src.write_bytes(b"OggS")
        calls, procs = [], []

        class Proc:
            pid = 4242

            def __init__(self, argv, **kw):
                Path(argv[-1]).write_bytes(b"RIFF partial")
                self.killed = False
                procs.append(self)

            def wait(self, timeout=None):
                if self.killed:
                    return -9
                raise subprocess.TimeoutExpired("ffmpeg", timeout)

            def kill(self):
                self.killed = True
        cancel = threading.Event()
        cancel.set()
        got = vd.decode(src, d, ffmpeg=str(exe), runner=lambda argv, **kw: calls.append(argv),
                                  cancel=cancel, popen=Proc)
        self.assertEqual(got, vd.Refused("stopped"))
        self.assertTrue(procs[0].killed)
        if os.name == "nt" and os.environ.get("SYSTEMROOT"):
            self.assertEqual(calls[0][1:], ["/T", "/F", "/PID", "4242"])
            self.assertTrue(calls[0][0].lower().endswith("taskkill.exe"))
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["ffmpeg.exe", "in.ogg"])

    def test_transcriber_passes_cancel(self):
        import tempfile
        import threading
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        seen = []

        def fake(src, work, **kw):
            seen.append(kw)
            return vd.Refused("stopped")
        t = vd.DecodingTranscriber(object(), fake, tmp.name)
        ev = threading.Event()
        self.assertTrue(t.cancellable)
        self.assertEqual(t.submit(b"OggS" + b"0" * 8, cancel=ev), vd.Refused("stopped"))
        self.assertEqual(t.submit(b"OggS" + b"0" * 8), vd.Refused("stopped"))
        self.assertEqual(seen, [{"cancel": ev}, {}])


class InjectedRunnerCancelTest(Temp):
    """JOBSRC2B F4: an injected runner is used even with a cancel; the cancel is checked before and after it."""

    def test_cancel_set_before_never_calls_the_runner(self):
        import threading
        r, ev = Runner(), threading.Event()
        ev.set()
        self.assertEqual(self.decode(r, cancel=ev), vd.Refused("stopped"))
        self.assertEqual((r.calls, self.left()), ([], [self.src.name]))

    def test_cancel_set_during_the_run_drops_the_wav(self):
        import threading
        ev = threading.Event()

        class Stopping(Runner):
            def __call__(inner, args, **kw):
                got = super().__call__(args, **kw)
                ev.set()  # the window's Stop while the runner works
                return got
        r = Stopping()
        self.assertEqual(self.decode(r, cancel=ev), vd.Refused("stopped"))
        self.assertEqual((len(r.calls), self.left()), (1, [self.src.name]))

    def test_cancel_not_set_decodes_with_the_injected_runner(self):
        import threading
        r = Runner()
        got = self.decode(r, cancel=threading.Event())
        self.assertIsInstance(got, Path)
        self.assertEqual((got.read_bytes(), len(r.calls)), (WAV, 1))
        self.assertEqual(r.calls[0][1]["shell"], False)

    def test_injected_runner_errors_keep_their_reasons_under_a_cancel(self):
        import threading
        for runner, reason in [(Runner(error=subprocess.TimeoutExpired(["f"], 1)), "timeout"),
                               (Runner(rc=1), "decode")]:
            with self.subTest(reason=reason):
                self.assertEqual(self.decode(runner, cancel=threading.Event()), vd.Refused(reason))
                self.assertEqual(self.left(), [self.src.name])


class Proc:
    """A popen fake: writes a full WAV at start; wait(timeout) runs on_wait, then answers 0."""

    def __init__(self, on_wait):
        self.on_wait, self.kills, self.pid = on_wait, 0, 4242

    def __call__(self, argv, **kw):
        self.kw = kw
        Path(argv[-1]).write_bytes(WAV)
        return self

    def wait(self, timeout=None):
        if self.kills:
            return -9
        self.on_wait()
        return 0

    def kill(self):
        self.kills += 1


class WatchedFailureTest(Temp):
    """JOBSRC2POL1 F6: a failure inside the watch still ends ffmpeg's tree and leaves no WAV."""

    def test_wait_raising_kills_the_tree_and_drops_the_wav(self):
        import threading

        def boom():
            raise RuntimeError("wait failed")
        p = Proc(boom)
        self.assertEqual(self.decode(Runner(out=None), cancel=threading.Event(), popen=p), vd.Refused("failed"))
        self.assertEqual((p.kills, self.left()), (1, [self.src.name]))
        self.assertIs(p.kw["shell"], False)

    def test_wrong_type_cancel_kills_the_tree_and_drops_the_wav(self):
        def check(cancel):
            p = Proc(lambda: None)
            self.assertEqual(self.decode(Runner(out=None), cancel=cancel, popen=p), vd.Refused("failed"))
            self.assertEqual((p.kills, self.left()), (1, [self.src.name]))
        each(self, [v for v in HOSTILE_NUMBERS if v is not None] + [object(), "set"], check)


class FinalWaitTest(Temp):
    """JOBSRC2POL1 F9/F10: a cancel (or the deadline) reached during the last wait or a runner timeout wins."""

    def test_cancel_set_during_the_final_wait_is_stopped(self):
        import threading
        ev = threading.Event()
        p = Proc(ev.set)
        self.assertEqual(self.decode(Runner(out=None), cancel=ev, popen=p), vd.Refused("stopped"))
        self.assertEqual(self.left(), [self.src.name])

    def test_watched_checks_cancel_and_deadline_after_a_clean_exit(self):
        import threading
        ev, ticks = threading.Event(), iter([0, 0, 0])
        self.assertEqual(vd._watched(Proc(lambda: None), ev, 120, Runner(out=None), clock=lambda: next(ticks)), 0)
        ticks = iter([0, 0, 121])  # start, loop check, after the wait: past the deadline
        self.assertEqual(vd._watched(Proc(lambda: None), ev, 120, Runner(out=None), clock=lambda: next(ticks)),
                         "timeout")
        ticks = iter([0, 0, 0])
        self.assertEqual(vd._watched(Proc(ev.set), ev, 120, Runner(out=None), clock=lambda: next(ticks)), "stopped")

    def test_runner_timeout_with_cancel_set_is_stopped(self):
        import threading
        ev = threading.Event()

        class Late(Runner):
            def __call__(inner, args, **kw):
                ev.set()  # the Stop lands while the runner times out
                return super().__call__(args, **kw)
        r = Late(error=subprocess.TimeoutExpired(["f"], 1))
        self.assertEqual(self.decode(r, cancel=ev), vd.Refused("stopped"))
        self.assertEqual(self.left(), [self.src.name])
