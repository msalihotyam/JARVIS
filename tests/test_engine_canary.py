"""ENGINECANARY1: dry canary of the engine subsystem.

jarvis/engine_proc.py drives the real dev/engines/stt_worker.py and dev/engines/tts_worker.py as real
subprocesses from a throwaway venv. No model, no network: STT runs the real worker with a test adapter
table passed to its serve() (the worker's documented test hook), TTS runs the worker's own "fake" adapter.
Everything the children write goes under a TemporaryDirectory.
"""
import io
import os
import re
import tempfile
import unittest
import venv
import wave
from pathlib import Path

import jarvis.engine_proc as ep
from jarvis.engine_proc import Refused
from tests.adversarial import HOSTILE_PATH_PARTS, each
from tests.test_engine_proc import gone

REPO = Path(__file__).resolve().parents[1]
STT_WORKER = REPO / "dev" / "engines" / "stt_worker.py"
TTS_WORKER = REPO / "dev" / "engines" / "tts_worker.py"

# Runs inside the venv: loads the real STT worker and serves it with a test adapter.
# transcribe: "die*" exits the process, "hang*" starts a grandchild and blocks, else "<name>|<frames>".
WRAPPER = r'''import sys
sys.dont_write_bytecode = True  # loading the worker must not leave a .pyc next to it in the repo
import importlib.util, os, subprocess, time, wave
WORKER, WORK = sys.argv.pop(1), sys.argv.pop(1)


def note(name, text):
    with open(os.path.join(WORK, name), "a", encoding="utf-8") as fh:
        fh.write(text + "\n")


def loader(model_dir):
    def transcribe(path):
        note("calls", str(path))
        if path.name.startswith("die"):
            os._exit(7)
        if path.name.startswith("hang"):
            code = ("import os,sys,time;t=sys.argv[1]+'.tmp';open(t,'w').write(str(os.getpid()));"
                    "os.replace(t,sys.argv[1]);time.sleep(120)")
            child = subprocess.Popen([sys.executable, "-c", code, os.path.join(WORK, "grandchild")],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            note("launched", str(child.pid))
            time.sleep(120)
        with wave.open(str(path), "rb") as w:
            return path.name + "|" + str(w.getnframes())
    return transcribe


note("spawns", str(os.getpid()))
spec = importlib.util.spec_from_file_location("stt_worker", WORKER)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
sys.exit(worker.serve(adapters={"fake": loader}))
'''


def write_wav(path, frames):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * frames)


def wav_shape(data):
    with wave.open(io.BytesIO(data), "rb") as w:
        return w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()


# Another module's transient tmp folder: parallel modules' TemporaryDirectory(dir=tests/fixtures) (as test_n1_guard _TRANSIENT).
_TRANSIENT = re.compile(r"tmp[a-z0-9_]{8}")
_FIXTURES = os.path.join("tests", "fixtures")


def snapshot(root):
    """{relpath: (size, mtime_ns)} of the tree, without .git/, build/, __pycache__ and tests/fixtures/tmp???????? dirs."""
    out = {}
    for top, dirs, files in os.walk(root):
        at_top = os.path.samefile(top, root)
        at_fixtures = os.path.relpath(top, root) == _FIXTURES
        dirs[:] = [d for d in dirs if d != "__pycache__" and not (at_top and d in (".git", "build"))
                   and not (at_fixtures and _TRANSIENT.fullmatch(d))]
        for name in files:
            path = os.path.join(top, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            out[os.path.relpath(path, root)] = (info.st_size, info.st_mtime_ns)
    return out


class CanaryTests(unittest.TestCase):
    """Per class: a real venv, a spool with WAVs, an outside dir and the STT wrapper, all in TEMP."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            cls.base = os.path.realpath(cls.tmp.name)  # the worker refuses a spool root that is not its realpath
            cls.venv = Path(cls.base, "venv")
            venv.create(cls.venv, with_pip=False)
            cls.spool = os.path.join(cls.base, "spool")
            cls.outside = os.path.join(cls.base, "outside")
            os.mkdir(cls.spool)
            os.mkdir(cls.outside)
            write_wav(os.path.join(cls.outside, "b.wav"), 7)
            cls.wrapper = Path(cls.base, "stt_wrapper.py")
            cls.wrapper.write_text(WRAPPER, encoding="utf-8")
        except BaseException:
            cls.tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.now = [0.0]
        self.work = tempfile.mkdtemp(dir=self.base)

    def clock(self):
        return self.now[0]

    def spool_wav(self, name, frames):
        path = os.path.join(self.spool, name)
        write_wav(path, frames)
        return path

    def stt(self, timeout=120.0):
        args = (str(STT_WORKER), self.work, "--adapter", "fake", "--model-dir", "m", "--spool-root", self.spool)
        adapter = ep.stt(self.venv, self.wrapper, args=args, timeout=timeout, clock=self.clock)
        self.assertIsInstance(adapter, ep.Stt)
        self.addCleanup(adapter.engine.close)
        return adapter

    def tts(self):
        adapter = ep.tts(self.venv, TTS_WORKER, args=("--adapter", "fake", "--model-dir", "m"), clock=self.clock)
        self.assertIsInstance(adapter, ep.Tts)
        self.addCleanup(adapter.engine.close)
        return adapter

    def lines(self, name):
        path = os.path.join(self.work, name)
        return Path(path).read_text("utf-8").split("\n")[:-1] if os.path.exists(path) else []

    def spawns(self):
        return [int(n) for n in self.lines("spawns")]

    def junction(self, link, target):
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(target, link)
            self.addCleanup(os.rmdir, link)  # removes the link only, never the target's files
        else:
            os.symlink(target, link)
            self.addCleanup(os.unlink, link)

    # acceptance 1 (real setup: two real worker processes, one engine_proc caller)
    def test_two_engines_alternate_twenty_requests(self):
        stt, tts = self.stt(), self.tts()
        tts_pid = None
        for i in range(10):
            name = f"s{i:02d}.wav"
            self.assertEqual(stt(self.spool_wav(name, i + 1)), f"{name}|{i + 1}")
            text = f"merhaba {i}" + "x" * i
            wav = tts.speak(text)
            self.assertIsInstance(wav, bytes)
            self.assertEqual(wav_shape(wav), (1, 2, 16000, 160 * len(text)))
            tts_pid = tts_pid or tts.engine._proc.pid
            self.assertEqual(tts.engine._proc.pid, tts_pid)  # no silent restart
        self.assertEqual(len(self.spawns()), 1)
        self.assertEqual(len(self.lines("calls")), 10)

    # acceptance 2: one restart after a death, engine_down after the second, back after the backoff
    def test_crash_restarts_once_then_engine_down(self):
        stt = self.stt()
        self.assertEqual(stt(self.spool_wav("die1.wav", 1)), Refused("crashed"))
        self.assertEqual(stt(self.spool_wav("die2.wav", 1)), Refused("engine_down", "crashed"))
        good = self.spool_wav("ok.wav", 3)
        self.assertEqual(stt(good), Refused("engine_down"))
        first, second = self.spawns()
        self.assertNotEqual(first, second)
        self.assertTrue(gone(first))
        self.assertTrue(gone(second))
        self.assertEqual(len(self.lines("calls")), 2)  # engine_down never reached a worker
        self.now[0] = ep.BACKOFF_SECONDS + 1.0
        self.assertEqual(stt(good), "ok.wav|3")
        self.assertEqual(len(self.spawns()), 3)

    # acceptance 3: a hung request times out and no process of the worker tree is left
    def test_hang_times_out_and_tree_is_gone(self):
        stt = self.stt(timeout=20.0)
        self.assertEqual(stt(self.spool_wav("warm.wav", 2)), "warm.wav|2")
        launcher = stt.engine._proc.pid
        self.assertEqual(stt(self.spool_wav("hang.wav", 1)), Refused("timeout"))
        self.assertIsNone(stt.engine._proc)
        pids = [launcher, *self.spawns(), *(int(n) for n in self.lines("launched"))]
        grandchild = os.path.join(self.work, "grandchild")
        if os.path.exists(grandchild):  # the grandchild's own pid, when it got that far before the kill
            pids.append(int(Path(grandchild).read_text("ascii")))
        self.assertGreaterEqual(len(pids), 3)  # launcher, worker, grandchild launch
        for pid in pids:
            with self.subTest(pid=pid):
                self.assertTrue(gone(pid))

    # acceptance 4: the worker itself refuses paths outside its spool; the engine stays up
    def test_path_outside_is_the_workers_refusal(self):
        stt = self.stt()
        link = os.path.join(self.spool, "jn")
        self.junction(link, self.outside)
        outside = [
            os.path.join(self.outside, "b.wav"),
            self.spool + os.sep + ".." + os.sep + "outside" + os.sep + "b.wav",
            link + os.sep + "b.wav",
        ]
        for path in outside:
            with self.subTest(path=path):
                self.assertEqual(stt(path), Refused("engine_error", "path_outside"))

        def hostile(part):
            self.assertIsInstance(stt(self.spool + os.sep + part), Refused)

        each(self, HOSTILE_PATH_PARTS, hostile)
        self.assertEqual(self.lines("calls"), [])
        self.assertEqual(stt(self.spool_wav("after.wav", 4)), "after.wav|4")
        self.assertEqual(len(self.spawns()), 1)

    def test_no_engine(self):
        missing = Path(self.base, "no_venv")
        self.assertEqual(ep.stt(missing, self.wrapper).reason, "no_engine")
        self.assertEqual(ep.tts(self.venv, Path(self.base, "no_worker.py")).reason, "no_engine")

    # acceptance 5: nothing written in the repo outside build/ (.git and __pycache__ excluded too)
    def test_nothing_written_outside_build_or_temp(self):
        before = snapshot(REPO)
        stt, tts = self.stt(), self.tts()
        self.assertEqual(stt(self.spool_wav("r.wav", 5)), "r.wav|5")
        self.assertIsInstance(tts.speak("selam"), bytes)
        self.assertEqual(stt(self.spool_wav("die.wav", 1)), Refused("crashed"))
        self.assertEqual(stt(self.spool_wav("r2.wav", 6)), "r2.wav|6")
        stt.engine.close()
        tts.engine.close()
        self.assertEqual(snapshot(REPO), before)


class SnapshotTests(unittest.TestCase):
    """CANARYTRANS1: the snapshot skips only a direct tests/fixtures/tmp???????? directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def put(self, rel, data=b"x"):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "ab") as fh:
            fh.write(data)
        return os.path.join(*rel.split("/"))

    def test_fixtures_tmp_dir_created_or_grown_is_ignored(self):
        self.put("tests/fixtures/keep.txt")
        before = snapshot(self.root)
        self.put("tests/fixtures/tmpabc12345/x.jsonl")
        self.assertEqual(snapshot(self.root), before)
        self.put("tests/fixtures/tmpabc12345/x.jsonl", b"grown")
        self.put("tests/fixtures/tmpabc12345/build/pano/board.json")
        self.assertEqual(snapshot(self.root), before)

    def test_fixtures_underscore_tmp_dir_created_or_grown_is_ignored(self):
        """CANARYTEST1: tempfile names may carry "_" (_TRANSIENT's [a-z0-9_]); created, grown and nested are all skipped."""
        self.put("tests/fixtures/keep.txt")

        def ignored(name):
            before = snapshot(self.root)
            self.put(f"tests/fixtures/{name}/x.jsonl")
            self.assertEqual(snapshot(self.root), before, "created")
            self.put(f"tests/fixtures/{name}/x.jsonl", b"grown")
            self.assertEqual(snapshot(self.root), before, "grown")
            self.put(f"tests/fixtures/{name}/build/pano/board.json")
            self.assertEqual(snapshot(self.root), before, "nested")

        each(self, ("tmpabc_2345", "tmp_8x9yz12", "tmp________"), ignored)

    def test_fixtures_tmp_name_as_file_is_snapshotted(self):
        rel = self.put("tests/fixtures/tmpabc12345")
        self.assertIn(rel, snapshot(self.root))

    def test_other_tmp_shapes_and_places_are_snapshotted(self):
        cases = ("tests/fixtures/tmpABC12345/x.jsonl", "tests/fixtures/tmpabc1234/x.jsonl",
                 "tests/fixtures/tmpabc123456/x.jsonl", "tests/fixtures/sub/tmpabc12345/x.jsonl",
                 "jarvis/tmpabc12345/x.jsonl", "tests/tmpabc12345/x.jsonl", "tmpabc12345/x.jsonl",
                 "tests/fixtures/tmpabc_234/x.jsonl",  # CANARYTEST1: underscore, 7 chars after "tmp"
                 # CANARYTEST2: (snapshotted 7-char, ignored 8-char) underscore pair; red if the class drops "_" or the length loosens
                 ("tests/fixtures/tmpabc_234/x.jsonl", "tests/fixtures/tmpab_12345/x.jsonl"))

        def check(rel):
            if isinstance(rel, tuple):
                rel, sibling = rel
                self.assertNotIn(self.put(sibling), snapshot(self.root))
            self.assertIn(self.put(rel), snapshot(self.root))

        each(self, cases, check)

    def test_normal_fixture_file_is_snapshotted_and_change_seen(self):
        rel = self.put("tests/fixtures/data.json")
        before = snapshot(self.root)
        self.assertIn(rel, before)
        self.put("tests/fixtures/data.json", b"more")
        self.assertNotEqual(snapshot(self.root), before)

    def test_real_repo_write_outside_build_still_detected(self):
        before = snapshot(self.root)
        self.put("jarvis/stray.txt")
        self.assertNotEqual(snapshot(self.root), before)


if __name__ == "__main__":
    unittest.main()
