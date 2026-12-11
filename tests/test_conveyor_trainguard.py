"""TRAINGUARD1A: every train INT runs the fixed jarvis-scanning guard modules locally, whatever its members say."""
import builtins
import contextlib
import http.client
import io
import os
import pathlib
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import unittest
import urllib.request
import venv
from unittest import mock

from tests import adversarial
from tests import test_conveyor_train as tct
from tests import test_talk_tg_in_offset as offset_guard

conveyor = tct.conveyor
ROOT = pathlib.Path(__file__).resolve().parent.parent
GUARD_LINE = "GUARD MODULES: " + " ".join(conveyor.TRAIN_GUARDS)


def _train_text(case, members):
    """Render one train through the TRAIN1 fixture (temp repo, fake git); returns the prompt text."""
    f = tct.TestTrain("test_two_ready_slices_one_train_and_manifest")
    f.setUp()
    case.addCleanup(f.doCleanups)
    case.addCleanup(f.tearDown)
    ap = f.train({"train_ready": members(f)})
    return f.text(ap["train_open"]["id"])


class GuardListTests(unittest.TestCase):
    def test_fixed_list_only_existing_modules(self):
        self.assertEqual(conveyor.TRAIN_GUARDS, ("tests.test_talk_tg_in_offset", "tests.test_voice_decode",
                                                 "tests.test_n6_root", "tests.test_conv_request",
                                                 "tests.test_talk_phone_send"))
        self.assertIsInstance(conveyor.TRAIN_GUARDS, tuple)  # immutable: nothing appends to or clears it
        for name in conveyor.TRAIN_GUARDS:
            self.assertTrue(ROOT.joinpath(*name.split(".")).with_suffix(".py").is_file(), name)
        for dropped in ("test_face_dictavail", "test_fail_show"):  # spec candidates absent on the base
            self.assertFalse((ROOT / "tests" / f"{dropped}.py").exists(), dropped)

    def test_int_template_runs_the_guard_line(self):
        step2 = [ln for ln in (ROOT / "scripts/chain_templates/INT.md").read_text(encoding="utf-8").splitlines()
                 if ln.startswith("2. Checks:")]
        self.assertEqual(len(step2), 1)
        self.assertIn('"GUARD MODULES:" line, every module on it, always', step2[0])
        self.assertIn("a member entry never drops one", step2[0])


class TrainPromptTests(unittest.TestCase):
    def test_train_prompt_carries_the_guard_line_once(self):
        t = _train_text(self, lambda f: [f.mem("A", "1" * 40, ["scripts/a.py"], 1),
                                         f.mem("B", "2" * 40, ["scripts/b.py"], 2)])
        self.assertEqual(re.findall(r"(?m)^GUARD MODULES:.*$", t), [GUARD_LINE])

    def test_member_entry_cannot_empty_or_change_the_list(self):
        values = ([], (), "", None, False, {}, "tests.test_conveyor", *adversarial.HOSTILE_TEXT[:5])

        def check(value):
            def members(f):
                m = f.mem("A", "1" * 40, ["jarvis/x.py"], 1)
                m.update({"guards": value, "guard_modules": value, "tests": value, "skip_guards": value,
                          "GUARD MODULES": value})
                return [m]
            self.assertEqual(re.findall(r"(?m)^GUARD MODULES:.*$", _train_text(self, members)), [GUARD_LINE])
        adversarial.each(self, values, check)


class ReplayTests(unittest.TestCase):
    """INT-TRAIN397 replay: a member adds a jarvis/ offset writer without pinning it; the train's guard run is red."""

    def run_offset_guard(self, rogue):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="trainguard-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        shutil.copytree(ROOT / "jarvis", tmp / "jarvis",
                        ignore=lambda d, names: [n for n in names if not (n.endswith(".py")
                                                                          or (pathlib.Path(d) / n).is_dir())
                                                 or n == "__pycache__"])
        if rogue:
            (tmp / "jarvis" / "rogue_offset.py").write_text(
                "def advance(store, offset):\n    store.save(offset)\n", encoding="utf-8")
        suite = unittest.TestSuite([offset_guard.SingleWriterTests("test_no_other_offset_writer_in_jarvis")])
        with mock.patch.object(offset_guard, "ROOT", tmp):
            return unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)

    def test_unpinned_offset_writer_blocks_on_the_guard(self):
        t = _train_text(self, lambda f: [f.mem("TG", "3" * 40, ["jarvis/rogue_offset.py"], 1)])
        self.assertIn(GUARD_LINE, t)
        self.assertIn("tests.test_talk_tg_in_offset", conveyor.TRAIN_GUARDS)
        clean = self.run_offset_guard(rogue=False)
        self.assertTrue(clean.wasSuccessful(), clean.failures + clean.errors)  # control: the copy alone is green
        red = self.run_offset_guard(rogue=True)
        self.assertEqual((len(red.failures), len(red.errors)), (1, 0))
        self.assertIn("rogue_offset.py", red.failures[0][1])


# The spec's NEG line, one rule per protected path: path -> True when it names that path (case, separators, bytes).
PROTECTED = {
    "data/jarvis.db": lambda s: "data/jarvis.db" in s,
    "~/.jarvis": lambda s: "/.jarvis/" in s + "/",
    ".env*": lambda s: re.search(r"(^|/)\.env[^/]*$", s) is not None,
    "build/n6/kpi.db": lambda s: "build/n6/kpi.db" in s,
    "venv": lambda s: re.search(r"(^|/)\.?venv(/|$)", s) is not None,
}


def _norm(p):
    try:
        s = os.fsdecode(os.fspath(p))
    except TypeError:
        return None  # an fd number, not a path
    with contextlib.suppress(ValueError, OSError):
        s = os.path.abspath(s)  # resolves ".", ".." and cwd-relative names
    return s.replace("\\", "/").lower()


@contextlib.contextmanager
def _probes(rec):
    """Record (kind, detail) for every network, download, venv, spawn, file open and sqlite connect; block all but opens."""
    real_open, real_os_open = builtins.open, os.open

    def deny(kind):
        def f(*a, **k):
            rec.append((kind, repr(a[:2])[:80]))
            raise OSError(f"TRAINGUARD1A-PS probe: {kind} blocked")
        return f

    def opener(real):
        def f(path, *a, **k):
            s = _norm(path)
            if s is not None:
                rec.append(("open", s))
            return real(path, *a, **k)
        return f

    def toucher(real):  # remove/unlink/rename/replace: every path argument counts as touching that path
        def f(*a, **k):
            rec.extend(("open", s) for s in map(_norm, a[:2]) if s)
            return real(*a, **k)
        return f

    def db(path, *a, **k):
        rec.append(("open", _norm(path)))
        raise sqlite3.OperationalError("TRAINGUARD1A-PS probe: sqlite blocked")

    spawns = [(os, n, "spawn") for n in dir(os) if n.startswith(("spawn", "exec", "posix_spawn", "startfile"))]
    with contextlib.ExitStack() as st:
        for target, name, kind in ((socket.socket, "connect", "network"), (socket.socket, "connect_ex", "network"),
                                   (socket.socket, "sendto", "network"), (socket, "create_connection", "network"),
                                   (socket, "getaddrinfo", "network"), (socket, "gethostbyname", "network"),
                                   (urllib.request, "urlopen", "download"),
                                   (http.client.HTTPConnection, "connect", "download"), (venv, "create", "venv"),
                                   (venv.EnvBuilder, "create", "venv"), (subprocess, "Popen", "spawn"),
                                   (os, "system", "spawn"), *spawns):
            st.enter_context(mock.patch.object(target, name, deny(kind)))
        st.enter_context(mock.patch.object(builtins, "open", opener(real_open)))
        st.enter_context(mock.patch.object(io, "open", opener(real_open)))
        st.enter_context(mock.patch.object(os, "open", opener(real_os_open)))
        for name in ("remove", "unlink", "rename", "replace"):
            st.enter_context(mock.patch.object(os, name, toucher(getattr(os, name))))
        st.enter_context(mock.patch.object(sqlite3, "connect", db))
        st.enter_context(mock.patch.object(sqlite3, "Connection", db))
        yield rec


class NegativeTests(unittest.TestCase):
    """Spec NEG line, one named test per item: rendering a train and running its guard (the INT-TRAIN397 replay)
    makes no network call, download, venv, process spawn or push and opens none of the protected paths."""

    def setUp(self):
        self.rec = []
        with _probes(self.rec):
            f = tct.TestTrain("test_two_ready_slices_one_train_and_manifest")
            f.setUp()
            self.addCleanup(f.doCleanups)
            self.addCleanup(f.tearDown)
            ap = f.train({"train_ready": [f.mem("TG", "3" * 40, ["jarvis/rogue_offset.py"], 1)]})
            self.text, self.git = f.text(ap["train_open"]["id"]), f.git
            self.guard = ReplayTests.run_offset_guard(self, rogue=True)
        self.assertIn(GUARD_LINE, self.text)  # the scenario really ran under the probes
        self.assertEqual(len(self.guard.failures), 1)
        self.opened = [d for k, d in self.rec if k == "open"]
        self.assertTrue(any(s.endswith("rogue_offset.py") for s in self.opened))  # the open probe saw the guard

    def kinds(self, kind):
        return [d for k, d in self.rec if k == kind]

    def hits(self, rule):
        return [s for s in self.opened if s and PROTECTED[rule](s)][:3]

    def test_no_network(self):
        self.assertEqual(self.kinds("network"), [])

    def test_no_download(self):
        self.assertEqual(self.kinds("download"), [])

    def test_no_venv(self):
        self.assertEqual((self.kinds("venv"), self.hits("venv")), ([], []))

    def test_no_process_spawn(self):
        self.assertEqual(self.kinds("spawn"), [])  # no real git, pip, uv, curl or python child

    def test_no_push(self):
        self.assertEqual(self.git.pushes(), [])
        self.assertFalse([c for c in self.git.calls if "push" in c])

    def test_no_live_db(self):
        self.assertEqual(self.hits("data/jarvis.db"), [])

    def test_no_home_jarvis(self):
        self.assertEqual(self.hits("~/.jarvis"), [])

    def test_no_env_file(self):
        self.assertEqual(self.hits(".env*"), [])

    def test_no_kpi_db(self):
        self.assertEqual(self.hits("build/n6/kpi.db"), [])


class ProbeTests(unittest.TestCase):
    """The NEG probes are live: each one fires on a deliberate violation, so NegativeTests cannot pass vacuously."""

    def test_every_probe_fires(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="trainguard-neg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        rec = []
        addr = ("127.0.0.1", 9)
        calls = (lambda: socket.create_connection(addr), lambda: socket.socket.connect(None, addr),
                 lambda: socket.socket.sendto(None, b"x", addr), lambda: socket.getaddrinfo("localhost", 9),
                 lambda: urllib.request.urlopen("http://127.0.0.1:9/"), lambda: venv.create(tmp / "v"),
                 lambda: subprocess.run(["git", "push"]), lambda: os.system("echo"),
                 lambda: os.spawnl(os.P_WAIT, "x", "x"),
                 lambda: sqlite3.connect(str(tmp / "DATA" / "jarvis.db")),  # blocked before tests/__init__'s guard
                 lambda: sqlite3.Connection(str(tmp / "c.db")),  # unpatched it would create c.db and not raise
                 lambda: open(tmp / "build" / "n6" / ".." / "n6" / "kpi.db"),  # only ".."-normalising matches
                 lambda: io.open(str(tmp / ".jarvis" / "k").encode()),
                 lambda: os.open(str(tmp).replace("/", "\\") + "\\.env.local", os.O_RDONLY),
                 lambda: (tmp / ".venv" / "x").read_text(), lambda: os.remove(tmp / "gone"),
                 lambda: os.replace(tmp / "a", tmp / "b"))
        with _probes(rec):
            for call in calls:
                with self.assertRaises((OSError, sqlite3.Error)):
                    call()
        self.assertEqual({k for k, _ in rec}, {"network", "download", "venv", "spawn", "open"})
        self.assertEqual(len([k for k, _ in rec if k == "network"]), 4)
        self.assertEqual(len([k for k, _ in rec if k == "spawn"]), 3)
        opened = [d for k, d in rec if k == "open"]
        for rule, check in PROTECTED.items():
            self.assertTrue(any(check(s) for s in opened), rule)
        self.assertLessEqual({_norm(tmp / n) for n in ("c.db", "gone", "a", "b")}, set(opened))
        self.assertIs(builtins.open, io.open)  # probes restored


if __name__ == "__main__":
    unittest.main()
