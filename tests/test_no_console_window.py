"""NOWINDOW1 (Salih 18 Dec 14:53): no JARVIS child process may pop up a console window.

NoConsoleWindowTests is static: every subprocess spawn under jarvis/ passes creationflags, as a keyword
or through a **dict built in the same function that holds the "creationflags" key.
CONWIN1: RunnerConsoleTests starts a copy of scripts/test_parallel.py in a temp folder on one tiny test,
without a console and with one, and asks the worker and a program it starts which console they have.
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import test_parallel as tp

REPO = Path(__file__).resolve().parents[1]
SPAWNS = frozenset(("Popen", "run", "call", "check_call", "check_output"))
# jarvis/ui/i18n.py: a developer-only translation tool run by hand from a console, never by the service.
ALLOWED = frozenset(("jarvis/ui/i18n.py",))


def _dict_with_flags(value):
    return isinstance(value, ast.Dict) and any(
        isinstance(k, ast.Constant) and k.value == "creationflags" for k in value.keys)


def _flag_dicts(scope):
    """Names assigned (plain or annotated) a dict literal holding "creationflags" in this scope."""
    names = set()
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign) and _dict_with_flags(node.value):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and _dict_with_flags(node.value) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def missing_flags(source):
    """Line numbers of subprocess spawns in source without creationflags, plus aliasing imports."""
    tree = ast.parse(source)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            bad += [node.lineno for a in node.names if a.name in SPAWNS or a.name == "*"]
        elif isinstance(node, ast.Import):
            bad += [node.lineno for a in node.names if a.name == "subprocess" and a.asname]
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))]
    owner = {}
    for scope in [tree] + scopes:  # the innermost function wins: scopes come after their parents
        for node in ast.walk(scope):
            owner[node] = scope
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in SPAWNS
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"):
            continue
        if any(kw.arg == "creationflags" for kw in node.keywords):
            continue
        dicts = _flag_dicts(owner[node])
        if any(kw.arg is None and isinstance(kw.value, ast.Name) and kw.value.id in dicts for kw in node.keywords):
            continue
        bad.append(node.lineno)
    return bad


class NoConsoleWindowTests(unittest.TestCase):
    def test_every_jarvis_spawn_site_passes_creationflags(self):
        found, scanned = {}, 0
        for path in sorted((REPO / "jarvis").rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if rel in ALLOWED:
                continue
            scanned += 1
            bad = missing_flags(path.read_text(encoding="utf-8"))
            if bad:
                found[rel] = bad
        self.assertGreater(scanned, 50)
        self.assertEqual(found, {})

    def test_the_scan_catches_every_spelling(self):
        cases = {
            "import subprocess\nsubprocess.Popen(['x'])": [2],
            "import subprocess\nsubprocess.run(['x'], shell=False)": [2],
            "import subprocess\nsubprocess.check_output(['x'])": [2],
            "import subprocess\ndef f(o):\n    subprocess.call(['x'], **o)": [3],
            "import subprocess\ndef f():\n    o = {'cwd': '.'}\n    subprocess.check_call(['x'], **o)": [4],
            "import subprocess\nk = {'creationflags': 0}\ndef f():\n    subprocess.run(['x'], **k)": [4],
            "from subprocess import Popen": [1],
            "from subprocess import *": [1],
            "import subprocess as sp": [1],
        }
        for source, lines in cases.items():
            with self.subTest(source=source):
                self.assertEqual(missing_flags(source), lines)

    def test_the_scan_accepts_a_keyword_or_a_local_flags_dict(self):
        for source in (
            "import subprocess\nsubprocess.Popen(['x'], creationflags=8)",
            "import subprocess\ndef f():\n    o = {'creationflags': 8}\n    subprocess.Popen(['x'], **o)",
            "import subprocess\ndef f():\n    o: dict = {'creationflags': 8}\n    subprocess.run(['x'], **o)",
            "import subprocess\nsubprocess.PIPE\nsubprocess.TimeoutExpired",
        ):
            with self.subTest(source=source):
                self.assertEqual(missing_flags(source), [])

    def test_the_allowlist_is_one_dev_tool(self):
        self.assertEqual(ALLOWED, frozenset(("jarvis/ui/i18n.py",)))
        self.assertTrue((REPO / "jarvis" / "ui" / "i18n.py").is_file())

    def test_every_spawn_of_the_test_runner_passes_creationflags(self):
        self.assertEqual(missing_flags((REPO / "scripts" / "test_parallel.py").read_text(encoding="utf-8")), [])

    def test_posix_asks_windows_nothing(self):
        with mock.patch.object(tp, "os", mock.Mock()) as fake, \
                mock.patch.object(tp.ctypes, "WinDLL", create=True, side_effect=AssertionError("windows call")):
            fake.name = "posix"
            self.assertEqual(tp.child_flags(), 0)
            self.assertIsNone(tp.end_children_with_runner())


#: Prints the console of its own process: every pid on it, and its window (0 = hidden, no window).
CONSOLE = """
import ctypes, json, os
k = ctypes.WinDLL("kernel32")
k.GetConsoleWindow.restype = ctypes.c_void_p
pids = (ctypes.c_uint32 * 64)()
count = k.GetConsoleProcessList(pids, 64)
print(json.dumps({"pid": os.getpid(), "pids": list(pids[:count]), "window": k.GetConsoleWindow() or 0}))
"""
TINY = """
import os, subprocess, sys, unittest
from pathlib import Path
HERE = Path(__file__).resolve().parent
class Tiny(unittest.TestCase):
    def test_it(self):
        ask = [sys.executable, "-I", str(HERE / "console.py")]
        (HERE / "child.json").write_bytes(subprocess.run(ask, capture_output=True, check=True).stdout)
        space = {}
        exec((HERE / "console.py").read_text().replace("print(", "text = ("), space)
        (HERE / "worker.json").write_text(space["text"])
"""
#: The worker and its child each hold a connection open; it breaks only when that process ends.
HANG = """
import os, socket, subprocess, sys, unittest
HOLD = ("import socket, sys; s = socket.create_connection(('127.0.0.1', int(sys.argv[1]))); "
        "s.sendall(sys.argv[2].encode()); s.recv(1)")
class Hang(unittest.TestCase):
    def test_it(self):
        port = os.environ["CONWIN1_PORT"]
        child = subprocess.Popen([sys.executable, "-I", "-c", HOLD, port, "C"])
        with socket.create_connection(("127.0.0.1", int(port))) as s:
            s.sendall(b"W")
            s.recv(1)
        child.wait()
"""
WAIT = 120  # only how long a broken run may hang; no assert depends on the time taken


@unittest.skipUnless(os.name == "nt", "console windows and job objects are Windows only")
class RunnerConsoleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="CONWIN1-", ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "scripts").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "tests" / "console.py").write_text(CONSOLE)
        shutil.copy(REPO / "scripts" / "test_parallel.py", self.root / "scripts")

    def start(self, source, flags, **env):
        (self.root / "tests" / "test_tiny.py").write_text(source)
        base = {k: v for k, v in os.environ.items() if k not in ("CI", "JARVIS_DB_TRIPWIRE")}
        with open(self.root / "out.txt", "wb") as out:
            proc = subprocess.Popen(
                [sys.executable, str(self.root / "scripts" / "test_parallel.py"), "tests.test_tiny"], cwd=self.root,
                env={**base, **env}, stdin=subprocess.DEVNULL, stdout=out, stderr=out, creationflags=flags)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def consoles(self, flags):
        proc = self.start(TINY, flags)
        code = proc.wait(WAIT)
        self.assertEqual(code, 0, (self.root / "out.txt").read_text(encoding="utf-8", errors="replace"))
        worker, child = (json.loads((self.root / "tests" / f"{name}.json").read_text()) for name in ("worker", "child"))
        return proc.pid, worker, child

    def test_runner_without_a_console_opens_no_window(self):
        runner, worker, _ = self.consoles(subprocess.DETACHED_PROCESS)
        self.assertIn(worker["pid"], worker["pids"])  # it has a console, a hidden one
        self.assertNotIn(runner, worker["pids"])
        self.assertEqual(worker["window"], 0)

    def test_child_of_a_worker_opens_no_window(self):
        _, worker, child = self.consoles(subprocess.DETACHED_PROCESS)
        self.assertIn(worker["pid"], child["pids"])  # the worker's console, inherited
        self.assertEqual(child["window"], 0)

    def test_neg_runner_with_a_console_keeps_it(self):
        runner, worker, child = self.consoles(subprocess.CREATE_NO_WINDOW)  # a console, without a window
        self.assertIn(runner, worker["pids"])
        self.assertIn(runner, child["pids"])

    def test_killed_runner_leaves_no_worker(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(WAIT)
            proc = self.start(HANG, subprocess.CREATE_NO_WINDOW, CONWIN1_PORT=str(server.getsockname()[1]))
            held = {}
            for _ in range(2):  # closing these connections also ends both processes, whatever happens below
                conn = server.accept()[0]
                self.addCleanup(conn.close)
                conn.settimeout(WAIT)
                held[conn.recv(1)] = conn
            self.assertEqual(set(held), {b"W", b"C"})
            self.assertIsNone(proc.poll())
            proc.kill()
            for name, conn in held.items():
                with self.subTest(process=name):
                    try:
                        left = conn.recv(1)
                    except ConnectionResetError:
                        left = b""
                    except TimeoutError:
                        left = b"still running"
                    self.assertEqual(left, b"")

    def test_a_refused_job_is_said_and_the_run_goes_on(self):
        for refused in ("CreateJobObjectW", "SetInformationJobObject", "AssignProcessToJobObject"):
            kernel32, err = mock.MagicMock(), io.StringIO()
            getattr(kernel32, refused).return_value = 0
            with self.subTest(refused=refused), contextlib.redirect_stderr(err):
                self.assertIsNone(tp.end_children_with_runner(kernel32))
                self.assertIn("no job object", err.getvalue())


if __name__ == "__main__":
    unittest.main()
