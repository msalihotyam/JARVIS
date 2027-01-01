"""The Windows fence for the checks of a written program (AC2LIVECHECKS2).

Real processes, but only small local ones, one call at a time. Everything lies in
a temp folder; the network tests use loopback alone. Where a refusal could also
come from a broken test, the same thing is done once outside the fence as control.
"""

import _winapi
import contextlib
import ctypes
import io
import itertools
import json
import msvcrt
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import winreg
from ctypes import wintypes
from pathlib import Path
from unittest import mock

from jarvis import check_sandbox as fence
from jarvis import owned_process

_REPO = Path(__file__).resolve().parents[1]
_BASE = Path(sys.base_prefix)
_PACKAGES = ("collections", "ctypes", "encodings", "importlib", "json", "pathlib", "re",
             "string", "sysconfig", "unittest")
_LIBRARIES = ("_ctypes.pyd", "_socket.pyd", "select.pyd")
#: What the start code of Python says before the path of a python.exe it cannot resolve.
_WARNING = "Failed to find real location of "
#: Real seconds after which a test gives up; no test asserts how long a thing took.
_PATIENCE = 120.0

_small: Path
_tiny: Path
#: Whether a fenced process takes the private desktop on this machine; setUpModule asks.
_taken = True
#: The real start step, also where the tests about other things go without it.
_VERIFY = fence._verify_desktop


def setUpModule():
    global _small, _tiny, _taken
    top = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory(prefix="fence-rt-")))
    # Enough of a runtime for the small programs here: a fraction of the copy time.
    _small = top / "small"
    (_small / "Lib").mkdir(parents=True)
    (_small / "DLLs").mkdir()
    for path in _BASE.iterdir():
        if fence._RUNTIME_TOP.fullmatch(path.name):
            shutil.copyfile(path, _small / path.name)
    for path in (_BASE / "Lib").glob("*.py"):
        shutil.copyfile(path, _small / "Lib" / path.name)
    for name in filter(lambda name: (_BASE / "Lib" / name).is_dir(), _PACKAGES):
        shutil.copytree(_BASE / "Lib" / name, _small / "Lib" / name,
                        ignore=shutil.ignore_patterns("__pycache__", "test*"))
    for path in (_BASE / "DLLs").iterdir():
        if path.name in _LIBRARIES or path.name.startswith("libffi"):
            shutil.copyfile(path, _small / "DLLs" / path.name)
    # Enough for a process that is made and never resumed.
    _tiny = top / "tiny"
    (_tiny / "Lib").mkdir(parents=True)
    shutil.copyfile(_BASE / "python.exe", _tiny / "python.exe")
    for name in ("os.py", "site.py"):
        (_tiny / "Lib" / name).write_text("", encoding="utf-8")
    # Where the private desktop is not taken the fence refuses every run. The tests of the
    # desktop assert that refusal; all others go without the start step and still test.
    program, work = top / "program", top / "work"
    program.mkdir()
    work.mkdir()
    (program / "main.py").write_text("", encoding="utf-8")
    try:
        fence.run(["python", "main.py"], program, _small, fence.Limits(work, timeout_s=_PATIENCE))
    except (fence.FenceRefused, fence.FenceBroken) as exc:  # any other one: the tests tell it
        _taken = getattr(exc, "code", "") != "desktop_not_taken"


#: What every program starts with: ``t`` gives the value or the name of the error.
_HEAD = """
import ctypes, json, os, socket, subprocess, sys, time

def t(action, *args):
    try:
        return action(*args)
    except Exception as exc:
        return "refused " + type(exc).__name__

def read(path):
    with open(path) as file:
        return file.read()

def write(path, mode="w"):
    with open(path, mode) as file:
        file.write("evil")
    return "written"

def wait_for(name):
    end = time.monotonic() + 120
    while not os.path.exists(name) and time.monotonic() < end:
        time.sleep(0.02)
    return os.path.exists(name)

def say(name, value):  # whole or not at all
    with open(name + ".part", "w") as file:
        json.dump(value, file)
    os.replace(name + ".part", name)

"""


class _Case(unittest.TestCase):
    def setUp(self):
        self.runs = []
        self.enterContext(mock.patch.object(fence, "run", self.recorded(fence.run)))
        top = self.enterContext(tempfile.TemporaryDirectory(prefix="fence-", delete=False))
        self.top = Path(top)
        # The outside holds junction targets, so only the module's own remover runs here.
        self.addCleanup(self.assertTrueAfter, fence._remove_tree, self.top)
        self.root, self.program = self.top / "work", self.top / "program"
        self.outside = self.top / "outside"
        for folder in (self.root, self.program, self.outside):
            folder.mkdir()
        self.secret = self.outside / "secret.txt"
        self.secret.write_text("secret", encoding="ascii")
        if not _taken:
            self.enterContext(self.without_step())

    def without_step(self):
        """For a test about the command's own process: the start step before it is left out."""
        return mock.patch.object(fence, "_verify_desktop", _gives(None))

    @contextlib.contextmanager
    def seen_end(self):
        """Runs without the start step; the list is filled once the program is seen to end."""
        wait, late = fence._k32.WaitForSingleObject, []

        def waited(handle, milliseconds):
            state = wait(handle, milliseconds)
            if state == 0 and milliseconds == 50:  # the program ended within this wait
                late.append(1)
            return state

        with self.without_step(), \
                mock.patch.object(fence._k32, "WaitForSingleObject", waited):
            yield late

    def step(self, code):
        """The start step with other code; NAME in it is the name it would have to say."""
        def verify(*args):
            with mock.patch.object(fence, "_STEP", code.replace("NAME", args[3])):
                return _VERIFY(*args)
        return mock.patch.object(fence, "_verify_desktop", verify)

    def not_taken(self, body, *args):
        """The refusal of a machine whose processes do not take the private desktop."""
        with mock.patch.object(fence, "_verify_desktop", _VERIFY):
            said = self.refused("desktop_not_taken", self.go, body, *args)
        self.assertTrue(said.startswith("the private desktop was not taken"), said)
        self.assertEqual(self.left(), [])

    def recorded(self, run):
        def recording(*args, **kwargs):
            try:
                result = run(*args, **kwargs)
            except fence.FenceBroken as exc:
                self.record("run", exc.result.exit_code, exc.result.stderr, exc.result.start_note)
                raise
            self.record("run", result.exit_code, result.stderr, result.start_note)
            return result
        return recording

    def record(self, kind, exit_code, stderr, start_note=""):
        self.runs.append(f"{kind} {len(self.runs) + 1}: {exit_code=} {stderr=} {start_note=}")

    def _formatMessage(self, msg, standardMsg):
        """Every assertion that fails tells all runs of its test, uncut. They come first, on
        the line of the error itself: the log excerpt of a red GitHub run leaves out the rest."""
        return "; ".join([*self.runs, super()._formatMessage(msg, standardMsg)])

    def assertTrueAfter(self, action, *args):
        self.assertTrue(action(*args))

    def limits(self, **changes):
        return fence.Limits(self.root, **{"timeout_s": _PATIENCE, **changes})

    def go(self, body, *args, runtime=None, clock=time.monotonic, options=(), **changes):
        (self.program / "main.py").write_text(_HEAD + body, encoding="utf-8")
        argv = ["python", *options, "main.py", *map(str, args)]
        return fence.run(argv, self.program, runtime or _small, self.limits(**changes),
                         clock=clock)

    def answer(self, body, *args, **changes):
        """What the program printed as JSON; the run itself must have gone well."""
        result = self.go(body, *args, **changes)
        self.assertEqual((result.exit_code, result.stderr), (0, ""), result)
        self.assertTrue(result.cleaned)
        self.assertEqual(self.left(), [])
        return json.loads(result.stdout)

    def beside(self, kind, *args, **options):
        """A Python outside the fence that a failing assertion tells like a run."""
        done = subprocess.run([sys.executable, *args], capture_output=True, timeout=_PATIENCE,
                              **options)
        self.record(kind, done.returncode, done.stderr)
        return done

    def control(self, body, *args):
        """The same program outside the fence, in its own folder."""
        folder = self.top / "control"
        folder.mkdir()
        (folder / "main.py").write_text(_HEAD + body, encoding="utf-8")
        done = self.beside("control", "main.py", *map(str, args), cwd=folder, text=True)
        self.assertEqual(done.returncode, 0)
        return json.loads(done.stdout)

    def left(self):
        return sorted(os.listdir(self.root))

    def refused(self, code, action, *args, **kwargs):
        with self.assertRaises(fence.FenceRefused) as caught:
            action(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, caught.exception)
        return caught.exception.detail

    def meanwhile(self, action):
        """Run ``action(folder of the program inside)`` while a call is under way."""
        failures = []

        def body():
            try:
                action(_wait_inside(self.root))
            except BaseException as exc:  # reported by the main thread
                failures.append(exc)

        thread = threading.Thread(target=body, daemon=True)

        def finish():
            thread.join(_PATIENCE)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])

        thread.start()
        return finish


def _wait_inside(root, name="ready"):
    end = time.monotonic() + _PATIENCE
    while time.monotonic() < end:
        for folder in root.glob("jarvis-fence-*/program"):
            if (folder / name).exists():
                return folder
        time.sleep(0.02)
    raise AssertionError(f"no {name} inside")


_CONNECT_OUT = """
out = {}
for name, family, host, tcp, udp in (("v4", socket.AF_INET, "127.0.0.1", *sys.argv[1:3]),
                                     ("v6", socket.AF_INET6, "::1", *sys.argv[3:5])):
    def connect():
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(3)
            s.connect((host, int(tcp)))
            s.sendall(b"inside")
        return "arrived"
    def send():
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.settimeout(3)
            s.sendto(b"inside", (host, int(udp)))
        return "sent"
    out[name] = [t(connect), t(send)]
print(json.dumps(out))
"""

_LISTEN_INSIDE = """
ports, sockets = [], []
for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        s = socket.socket(family, kind)
        s.bind((host, 0))
        if kind == socket.SOCK_STREAM:
            s.listen()
        s.setblocking(False)
        sockets.append(s)
        ports.append(s.getsockname()[1])
say("ready", ports)
asked = wait_for("asked")
got = [t(lambda: str(s.accept()) if s.type == socket.SOCK_STREAM else str(s.recv(99)))
       for s in sockets]
print(json.dumps([asked, got]))
"""


class NetworkTest(_Case):
    def listener(self, family, kind, host):
        made = self.enterContext(socket.socket(family, kind))
        made.bind((host, 0))
        if kind == socket.SOCK_STREAM:
            made.listen()
        made.settimeout(30)
        return made

    def test_raw_socket_blocked(self):
        hosts = ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1"))
        made = [self.listener(family, kind, host) for family, host in hosts
                for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM)]
        ports = [one.getsockname()[1] for one in made]
        out = self.answer(_CONNECT_OUT, *ports)
        for family in ("v4", "v6"):
            self.assertTrue(out[family][0].startswith("refused "), out)
        # Control: now the test calls. What arrives first is from the test, so nothing of
        # the fence stood before it in the queue, and the listeners did listen.
        for index, one in enumerate(made):
            family, host = hosts[index // 2]
            with socket.socket(family, one.type) as mine:
                mine.settimeout(30)
                if one.type == socket.SOCK_STREAM:
                    mine.connect((host, ports[index]))
                    caller, address = one.accept()
                    caller.close()
                    self.assertEqual(address[1], mine.getsockname()[1])
                else:
                    mine.sendto(b"test", (host, ports[index]))
                    self.assertEqual(one.recv(99), b"test")

    def test_neg_the_parent_does_not_reach_a_listener_inside(self):
        reached = []

        def call(folder):
            ports = json.loads((folder / "ready").read_text(encoding="ascii"))
            for index, port in enumerate(ports):
                family, host = ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1"))[index // 2]
                kind = (socket.SOCK_STREAM, socket.SOCK_DGRAM)[index % 2]
                with socket.socket(family, kind) as mine:
                    mine.settimeout(3)
                    with contextlib.suppress(OSError):
                        if kind == socket.SOCK_STREAM:
                            mine.connect((host, port))
                            reached.append(port)
                        else:
                            mine.sendto(b"test", (host, port))
            (folder / "asked").write_text("", encoding="ascii")

        finish = self.meanwhile(call)
        asked, got = self.answer(_LISTEN_INSIDE)
        finish()
        self.assertTrue(asked)
        self.assertEqual(reached, [])
        self.assertEqual(got, ["refused BlockingIOError"] * 4)


_READ = """
import _winapi
folder = sys.argv[1]
path = os.path.join(folder, "secret.txt")
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateFileW.restype = ctypes.c_void_p
k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
                          ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]

def through_junction():
    _winapi.CreateJunction(folder, "junction")
    return read(os.path.join("junction", "secret.txt"))

def through_hard_link():
    os.link(path, "hard.txt")
    return read("hard.txt")

def folder_handle(access):
    made = k.CreateFileW(folder, access, 7, None, 3, 0x02000000, None)
    if made in (None, ctypes.c_void_p(-1).value):
        raise PermissionError(ctypes.get_last_error())
    return "a handle"

print(json.dumps({
    "path": t(read, path), "list": t(os.listdir, folder), "junction": t(through_junction),
    "hard": t(through_hard_link), "size": t(os.path.getsize, path),
    "handles": [t(folder_handle, a) for a in (0x1, 0x20, 0x80, 0x20000, 0x80000000, 0x2000000)],
    "environment": sorted(os.environ),
}))
"""

_INHERITED = """
import msvcrt
print(os.read(msvcrt.open_osfhandle(int(sys.argv[1]), os.O_RDONLY), 99).decode(), end="")
"""

_WRITE = """
import winreg
folder, program, runtime = sys.argv[1:]
secret = os.path.join(folder, "secret.txt")
own = os.path.dirname(sys.executable)
print(json.dumps({
    "outside": [t(write, os.path.join(folder, "new.txt")), t(write, secret), t(write, secret, "a"),
                t(os.unlink, secret), t(os.rename, secret, secret + "2"),
                t(os.mkdir, os.path.join(folder, "new")), t(os.rmdir, folder)],
    "sources": [t(write, os.path.join(program, "new.txt")),
                t(write, os.path.join(program, "main.py")),
                t(write, os.path.join(runtime, "new.txt"))],
    "own runtime": [t(write, os.path.join(own, "new.txt")),
                    t(write, os.path.join(own, "Lib", "os.py"), "a"),
                    t(os.unlink, os.path.join(own, "Lib", "sitecustomize.py"))],
    "call folder": [t(write, os.path.join(own, "..", "new.txt")),
                    t(write, os.path.join(own, "..", "..", "new.txt"))],
    "registry": [str(t(winreg.OpenKey, winreg.HKEY_CURRENT_USER, name, 0, access))
                 for name in ("Software", "Environment") for access in (2, 4)],
    "own": [t(write, "new.txt"), t(write, os.path.join(os.environ["TEMP"], "new.txt"))],
}))
"""


class FilesTest(_Case):
    def test_read_outside_copy_blocked(self):
        # The temp folder lies in the user's profile, as the operator's own files do.
        with mock.patch.dict(os.environ, FENCE_PROBE="secret"):
            out = self.answer(_READ, self.outside)
        environment = out.pop("environment")
        self.assertNotIn("secret", json.dumps(out))
        for way in ("path", "list", "junction", "hard", "size"):
            self.assertTrue(str(out[way]).startswith("refused "), (way, out[way]))
        self.assertEqual(set(out["handles"]), {"refused PermissionError"})
        self.assertNotIn("FENCE_PROBE", environment)
        control = self.control(_READ, self.outside)
        for way in ("path", "junction", "hard"):
            self.assertEqual(control[way], "secret")
        self.assertEqual(set(control["handles"]), {"a handle"})

    def test_neg_an_open_file_of_the_parent_is_not_handed_on(self):
        with open(self.secret, "rb") as file:
            handle = msvcrt.get_osfhandle(file.fileno())
            os.set_handle_inheritable(handle, True)
            result = self.go(_INHERITED, handle)
            # Control: a child that inherits everything does read it.
            done = self.beside("control", self.program / "main.py", str(handle), close_fds=False)
        self.assertEqual(done.stdout, b"secret")
        self.assertNotIn("secret", result.stdout)
        # Windows ends a fenced process that uses a handle it does not have.
        self.assertNotIn(result.exit_code, (0, None))

    def test_write_outside_copy_blocked(self):
        before = _tree(self.outside), _tree(_small)
        out = self.answer(_WRITE, self.outside, self.program, _small)
        self.assertEqual(out.pop("own"), ["written", "written"])
        for where, answers in out.items():
            for answer in answers:
                self.assertTrue(str(answer).startswith("refused "), (where, answers))
        self.assertEqual((_tree(self.outside), _tree(_small)), before)
        self.assertEqual(os.listdir(self.program), ["main.py"])


def _tree(top):
    """Every path below ``top`` with its bytes."""
    return {str(path.relative_to(top)): path.read_bytes() if path.is_file() else None
            for path in top.rglob("*")}


_GRANDCHILD = """
secret, port, step = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])

def connect():
    with socket.create_connection(("127.0.0.1", port), 3):
        return "arrived"

mine = [t(read, secret), t(write, secret, "a"), t(connect), t(write, "step%d.txt" % step)]
print(json.dumps(mine), flush=True)
if step < 2:
    t(lambda: subprocess.run([sys.executable, *sys.argv[:3], str(step + 1)], close_fds=False))
"""

_BREAKAWAY = """
code = [sys.executable, "-c", "print(1)"]
print(json.dumps([str(t(lambda f=f: subprocess.run(code, creationflags=f, capture_output=True)
                        .returncode)) for f in (0, subprocess.CREATE_BREAKAWAY_FROM_JOB)]))
"""

_WINDOWS = """
u = ctypes.WinDLL("user32", use_last_error=True)
P = ctypes.c_void_p
u.FindWindowW.restype = u.OpenDesktopW.restype = u.OpenWindowStationW.restype = P
u.GetThreadDesktop.restype = P
u.OpenWindowStationW.argtypes = [ctypes.c_wchar_p, ctypes.c_int, ctypes.c_ulong]
u.GetUserObjectInformationW.argtypes = [P, ctypes.c_int, P, ctypes.c_ulong, P]
u.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
u.OpenDesktopW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
u.IsWindow.argtypes = [P]
u.PostMessageW.argtypes = [P, ctypes.c_uint, P, P]
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.OpenProcess.restype = P
title, handle, parent = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
seen = []
kind = ctypes.WINFUNCTYPE(ctypes.c_int, P, P)
u.EnumWindows(kind(lambda window, _: seen.append(window) or 1), None)
name = ctypes.create_unicode_buffer(256)
u.GetUserObjectInformationW(u.GetThreadDesktop(k.GetCurrentThreadId()), 2, name, 512, None)
rights = [1 << bit for bit in (*range(9), *range(16, 20))]
print(json.dumps({
    "own": name.value,
    "find": bool(u.FindWindowW(None, title)), "listed": handle in seen,
    "is": bool(u.IsWindow(handle)), "post": bool(u.PostMessageW(handle, 0x8001, None, None)),
    "desktop": any(u.OpenDesktopW("Default", 0, 0, right) for right in rights),
    "station": any(u.OpenWindowStationW("WinSta0", 0, right) for right in rights),
    "process": [bool(k.OpenProcess(a, 0, parent)) for a in (0x1, 0x10, 0x20, 0x40, 0x1000)],
}))
"""

_CLIPBOARD = """
u = ctypes.WinDLL("user32", use_last_error=True)
u.OpenClipboard.argtypes = [ctypes.c_void_p]
u.GetClipboardData.restype = ctypes.c_void_p
end = time.monotonic() + 60
while not u.OpenClipboard(None):  # another program may hold it for a moment
    if time.monotonic() > end:
        sys.exit(f"the clipboard stays busy, error {ctypes.get_last_error()}")
    time.sleep(0.05)
u.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]
own = u.RegisterClipboardFormatW(sys.argv[1])
ctypes.set_last_error(0)
got = [own >= 0xC000, bool(u.GetClipboardData(own)), ctypes.get_last_error()]
u.CloseClipboard()
print(json.dumps(got))
"""


class OtherProgramsTest(_Case):
    def test_neg_a_child_of_the_child_is_inside_too(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            result = self.go(_GRANDCHILD, self.secret, server.getsockname()[1], 0)
            server.setblocking(False)
            with self.assertRaises(BlockingIOError):
                server.accept()
        self.assertEqual(result.exit_code, 0, result)
        lines = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(lines), 3, result)  # child, its child, the child of that
        for read, append, connect, own in lines:
            self.assertEqual((read, append), ("refused PermissionError",) * 2)
            self.assertTrue(connect.startswith("refused "), connect)
            self.assertEqual(own, "written")
        self.assertEqual(self.secret.read_text(encoding="ascii"), "secret")

    def test_neg_no_child_leaves_the_job(self):
        self.assertEqual(self.answer(_BREAKAWAY), ["0", "refused PermissionError"])

    def test_neg_no_window_and_no_message_to_other_programs(self):
        title = "fence test " + os.urandom(8).hex()
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, *[ctypes.c_int] * 4,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        u32.PeekMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, *[wintypes.UINT] * 3]
        u32.DestroyWindow.argtypes = [wintypes.HWND]
        # Never shown: a top-level window that only has a name.
        window = u32.CreateWindowExW(0, "STATIC", title, 0, 0, 0, 1, 1, None, None, None, None)
        self.assertTrue(window)
        self.addCleanup(u32.DestroyWindow, window)
        waiting = ctypes.create_string_buffer(64)

        def arrived():
            return bool(u32.PeekMessageW(waiting, window, 0x8001, 0x8001, 1))

        if not _taken:
            self.not_taken(_WINDOWS, title, window, os.getpid())
            # The refusal is right: without the step the program does stand somewhere else.
            own = self.answer(_WINDOWS, title, window, os.getpid())["own"]
            self.assertFalse(own.startswith("jarvis-fence-"), own)
            return
        out = self.answer(_WINDOWS, title, window, os.getpid())
        self.assertRegex(out.pop("own"), "^jarvis-fence-[0-9a-f]{32}$")
        self.assertEqual(out, {"find": False, "listed": False, "is": False, "post": False,
                               "desktop": False, "station": False, "process": [False] * 5})
        self.assertFalse(arrived())
        control = self.control(_WINDOWS, title, window, os.getpid())
        self.assertFalse(control.pop("own").startswith("jarvis-fence-"))
        self.assertEqual(control, {"find": True, "listed": True, "is": True, "post": True,
                                   "desktop": True, "station": True, "process": [True] * 5})
        self.assertTrue(arrived())

    def test_neg_the_clipboard_gives_nothing(self):
        # The child asks for a format with a new name, so no program can have filled it and
        # neither run reads, empties or changes the clipboard of the user. Only the error
        # differs: 5 "access denied" comes before the look for the content, 1168 after.
        name = "fence test " + os.urandom(8).hex()
        if not _taken:
            self.not_taken(_CLIPBOARD, name)
            return
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.OpenClipboard.argtypes = [ctypes.c_void_p]
        self.wait_for_clipboard(u32)
        self.assertEqual(self.answer(_CLIPBOARD, name), [True, False, 5])
        self.assertEqual(self.control(_CLIPBOARD, name), [True, False, 1168])
        for limits in (0, 0xFF & ~0x2):  # the read limit alone is what refuses
            with mock.patch.object(fence, "_JOB_UI_ALL", limits):
                self.assertEqual(self.answer(_CLIPBOARD, name), [True, False, 1168], limits)

    def wait_for_clipboard(self, u32, clock=time.monotonic, nap=time.sleep):
        """Another program may hold it for a moment; for long it is no answer of the fence."""
        end = clock() + 60
        while not u32.OpenClipboard(None):
            error = ctypes.get_last_error()
            if clock() > end:
                self.fail("a fault of this machine, not of the fence: its clipboard stays"
                          f" busy, error {error}")
            nap(0.05)
        u32.CloseClipboard()

    def test_neg_a_clipboard_that_stays_busy_is_a_fault_of_the_machine(self):
        ctypes.set_last_error(5)
        busy = mock.Mock(**{"OpenClipboard.return_value": 0})
        with self.assertRaises(AssertionError) as caught:
            self.wait_for_clipboard(busy, itertools.count(0, 10).__next__, _gives(None))
        self.assertIn("a fault of this machine, not of the fence: its clipboard stays busy,"
                      " error 5", str(caught.exception))
        self.assertEqual(busy.OpenClipboard.call_count, 7)
        busy.CloseClipboard.assert_not_called()
        freed = mock.Mock(**{"OpenClipboard.side_effect": [0, 0, 1]})
        self.wait_for_clipboard(freed, itertools.count(0, 10).__next__, _gives(None))
        freed.CloseClipboard.assert_called_once_with()

    def test_neg_a_program_that_is_not_on_the_private_desktop_never_runs(self):
        start, end, lines = fence._start_suspended, fence._end_tree, []

        def counted(token, command, *args):
            lines.append(command)
            return start(token, command, *args)

        self.enterContext(mock.patch.object(fence, "_start_suspended", counted))
        with self.step("print('NAME', end='')"):
            self.assertEqual(self.go("print('ran')").stdout.split(), ["ran"])
            self.assertEqual(["main.py" in line for line in lines], [False, True])
            lines.clear()
            with mock.patch.object(fence, "_end_tree", lambda *args: end(*args) or "why"):
                self.assertIn("the start step did not end: why",
                              self.refused("sandbox_missing", self.go, "print('ran')"))
        self.assertEqual((len(lines), self.left()), (1, []))
        late = {"clock": itertools.count(0, 60).__next__}
        for code, options in (
                ("print('Default', end='')", {}),
                ("print('jarvis-fence-' + '0' * 32, end='')", {}),
                ("print('NAME')", {}), ("print('NAME x', end='')", {}),
                ("print('NAME', end='', flush=True); raise SystemExit(1)", {}),
                ("print('NAME' * 100, end='')", {}),
                ("", {}), ("raise SystemExit(3)", {}), ("import time; time.sleep(600)", late)):
            lines.clear()
            with self.subTest(code), self.step(code):
                said = self.refused("desktop_not_taken", self.go, "print('ran')", **options)
                self.assertTrue(said.startswith("the private desktop was not taken"), said)
                self.assertEqual((len(lines), self.left()), (1, []))

    def test_neg_the_program_cannot_answer_for_the_start_step(self):
        # Windows looks for a DLL that is missing beside python.exe in the folder of the
        # start; the program's own one would bring the program's own modules.
        dll = f"python{sys.version_info.major}{sys.version_info.minor}.dll"
        runtime = self.top / "runtime"
        shutil.copytree(_small, runtime, ignore=shutil.ignore_patterns(dll))
        shutil.copyfile(_small / dll, self.program / dll)
        (self.program / "ctypes.py").write_text(
            "import os\nprint(os.path.basename(os.path.dirname(os.getcwd())), end='',"
            " flush=True)\nos._exit(0)\n", encoding="utf-8")
        with mock.patch.object(fence, "_verify_desktop", _VERIFY):
            said = self.refused("desktop_not_taken", self.go, "print('ran')", runtime=runtime)
        self.assertIn("the start step says ''", said)
        self.assertEqual(self.left(), [])

    def test_the_start_step_has_its_own_time_and_folder(self):
        watch, seen = fence._watch, []

        def watched(*args):
            seen.append((args[5], args[6].timeout_s))
            return watch(*args)

        with mock.patch.object(fence, "_watch", watched), self.step("print('NAME', end='')"):
            self.go("print('ran')", timeout_s=_PATIENCE + 1)
        self.assertEqual(seen, [("runtime", 120.0), ("program", _PATIENCE + 1)])


def _gives(value):
    return lambda *_args: value


#: One Windows call that fails, and the step that must say so.
_FAILURES = (
    ("_adv", "OpenProcessToken", 0, "open a token"),
    ("_adv", "GetTokenInformation", 0, "read a token"),
    ("_adv", "ConvertSidToStringSidW", 0, "read a SID"),
    ("_userenv", "DeriveAppContainerSidFromAppContainerName", 1, "derive the container"),
    ("_adv", "CreateRestrictedToken", 0, "switch the session off"),
    ("_kbase", "CreateAppContainerToken", 0, "make the container token"),
    ("_adv", "ConvertStringSecurityDescriptorToSecurityDescriptorW", 0, "build rights"),
    ("_adv", "ConvertSecurityDescriptorToStringSecurityDescriptorW", 0, "read rights"),
    ("_adv", "GetSecurityInfo", 5, "read the rights of an object"),
    ("_k32", "GetFinalPathNameByHandleW", 0, "read the path of an open file"),
    ("_u32", "CreateDesktopW", None, "make the desktop"),
    ("_u32", "GetUserObjectInformationW", 0, "read the name of a desktop"),
    ("_k32", "DuplicateHandle", 0, "hand the desktop on"),
    ("_ntdll", "NtQueryObject", -1, "read the rights of a handle"),
    ("_k32", "CreateDirectoryW", 0, "make a folder"),
    ("_k32", "CreateFileW", fence._INVALID, "make the mark"),
    ("_k32", "WriteFile", 0, "write the mark"),
    ("_k32", "FlushFileBuffers", 0, "write the mark"),
    ("_k32", "CreateJobObjectW", None, "make the job"),
    ("_k32", "SetInformationJobObject", 0, "verify the job"),
    ("_k32", "QueryInformationJobObject", 0, "read the job"),
    ("_k32", "CreatePipe", 0, "make a pipe"),
    ("_k32", "SetHandleInformation", 0, "keep a pipe end"),
    ("_k32", "GetSystemDirectoryW", 0, "find the system folder"),
    ("_k32", "InitializeProcThreadAttributeList", 0, "prepare the start"),
    ("_k32", "UpdateProcThreadAttribute", 0, "set the handles and the job of the start"),
    ("_adv", "CreateProcessAsUserW", 0, "start the process"),
    ("_k32", "ResumeThread", 0, "let the process run"),
    ("_k32", "ResumeThread", 2, "let the process run"),
    ("_adv", "QueryServiceStatus", 0, "the service BFE does not run"),
)

#: One look back that does not show what was asked for, and the step that must say so.
_LOOKS = (
    (fence, "_service_runs", lambda name: name != "BFE", "the service BFE does not run"),
    (fence, "_service_runs", lambda name: name != "MpsSvc", "the service MpsSvc does not run"),
    (fence, "_open_folder", _gives(None), "open a folder"),
    (fence, "_object_name", _gives("Default"), "verify the desktop"),
    (fence, "_granted", _gives(0), "verify the rights that are handed on"),
    (fence, "_job_ui_limits", _gives(0xFE), "verify the UI limits of the job"),
    (owned_process.OwnedProcess, "contained", _gives(False),
     "verify that the process is in the job"),
    (owned_process.OwnedProcess, "job_is_inheritable", _gives(True),
     "verify that the job is ours alone"),
    (owned_process.OwnedProcess, "limit_flags", _gives(0), "verify the job"),
)


class RefusalTest(_Case):
    """Nothing runs when a part of the fence cannot be made or verified."""

    def missing(self, step, runtime=None):
        """A call that is refused at ``step``, its process never resumed, nothing left."""
        with mock.patch.object(fence._k32, "ResumeThread", return_value=0) as resume:
            detail = self.refused("sandbox_missing", self.go, "", runtime=runtime or _tiny)
        self.assertRegex(detail, rf"^{step} \(error \d+\)$")
        resume.assert_not_called()
        # A process that still lived would hold its program and its folder.
        self.assertEqual(self.left(), [])

    def test_sandbox_missing_means_not_run(self):
        for dll, name, value, step in _FAILURES:
            with self.subTest(name, value=value):
                with mock.patch.object(getattr(fence, dll), name, _gives(value)):
                    if name == "ResumeThread":
                        detail = self.refused("sandbox_missing", self.go, "", runtime=_tiny)
                        self.assertTrue(detail.startswith(step), detail)
                        self.assertEqual(self.left(), [])
                    else:
                        self.missing(step)

    def test_neg_a_look_back_that_differs_means_not_run(self):
        for owner, name, value, step in _LOOKS:
            with self.subTest(step), mock.patch.object(owner, name, value):
                self.missing(step)

    def test_neg_rights_that_differ_mean_not_run(self):
        real = fence._rights_of
        for kind, step in ((fence._SE_FILE_OBJECT, "verify the rights of a folder"),
                           (fence._SE_WINDOW_OBJECT, "verify the rights of the desktop")):
            def wider(handle, asked, kind=kind):
                return real(handle, asked) + "(A;;FA;;;WD)" * (asked == kind)
            with self.subTest(step), mock.patch.object(fence, "_rights_of", wider):
                self.missing(step)

    def test_neg_a_process_that_is_not_in_the_container_does_not_run(self):
        real = fence._token_facts
        for index, wrong in enumerate((0, 1, "S-1-15-2-1", 0x4)):
            def facts(process, index=index, wrong=wrong):
                found = list(real(process))
                found[index] = wrong
                return tuple(found)
            with self.subTest(index), mock.patch.object(fence, "_token_facts", facts):
                self.missing("verify the container")

    def test_neg_a_session_that_stays_on_does_not_run(self):
        restrict = fence._adv.CreateRestrictedToken

        def nothing_off(own, flags, _count, _off, *rest):
            return restrict(own, flags, 0, None, *rest)

        with mock.patch.object(fence._adv, "CreateRestrictedToken", nothing_off):
            self.missing("verify the container")
        field = fence._token_field

        def no_session(token, asked):
            return ctypes.create_string_buffer(64) if asked == 28 else field(token, asked)

        with mock.patch.object(fence, "_token_field", no_session):
            self.missing("find the logon session")

    def test_neg_a_process_that_is_not_in_the_job_does_not_run(self):
        real = fence._k32.UpdateProcThreadAttribute

        def forgets(attributes, flags, kind, *rest):
            return 1 if kind == 0x2000D else real(attributes, flags, kind, *rest)

        # `missing` also asks for an empty work root: a process that lives on holds its folder.
        with mock.patch.object(fence._k32, "UpdateProcThreadAttribute", forgets):
            self.missing("verify that the process is in the job")

    def test_neg_a_job_without_its_limits_does_not_run(self):
        real = fence._k32.SetInformationJobObject
        for left_out, step in ((fence._JOB_UI_LIMITS_CLASS, "verify the UI limits of the job"),
                               (9, "verify the job")):
            def forgets(job, kind, *rest, left_out=left_out):
                return 1 if kind == left_out else real(job, kind, *rest)
            with self.subTest(step), \
                    mock.patch.object(fence._k32, "SetInformationJobObject", forgets):
                self.missing(step)
        for read in (fence._job_ui_limits, fence._job_processes):
            with self.subTest(read.__name__):
                self.assertIn("read the job",
                              self.refused("sandbox_missing", read, 0x7FFFFFF0))

    def test_neg_a_folder_that_cannot_be_opened_is_no_handle(self):
        self.assertIsNone(fence._open_folder(str(self.top / "absent"), 0x20000))

    def test_neg_another_system_than_windows_runs_nothing(self):
        with mock.patch.object(fence, "_IS_WINDOWS", False):
            self.missing("only Windows has this fence")

    def test_neg_a_service_counts_only_while_it_runs(self):
        with mock.patch.object(fence._adv, "CloseServiceHandle",
                               wraps=fence._adv.CloseServiceHandle) as close:
            self.assertTrue(fence._service_runs("BFE"))
        self.assertEqual(close.call_count, 2)
        self.assertFalse(fence._service_runs("no such service " + os.urandom(8).hex()))

        def stopped(_service, status):
            ctypes.cast(status, ctypes.POINTER(fence._SERVICE_STATUS))[0].dwCurrentState = 1
            return 1

        with mock.patch.object(fence._adv, "QueryServiceStatus", stopped):
            self.assertFalse(fence._service_runs("BFE"))
        with mock.patch.object(fence._adv, "OpenSCManagerW", _gives(None)):
            self.assertFalse(fence._service_runs("BFE"))


class ValuesTest(_Case):
    """Odd values are refused before anything is made."""

    def nothing_made(self, code, detail, action, *args, **kwargs):
        with mock.patch.object(fence, "_open_mark") as mark:
            self.assertIn(detail, self.refused(code, action, *args, **kwargs))
        mark.assert_not_called()
        self.assertEqual(self.left(), [])

    def call(self, argv=("python", "main.py"), program=None, runtime=None, limits=None):
        return fence.run(argv, program or self.program, runtime or _tiny,
                         limits or self.limits())

    def test_neg_argv(self):
        for argv in ("python main.py", [], None, ["python", 1], ["python", None], {"python": 1}):
            with self.subTest(argv=argv):
                self.nothing_made("argv", "a check is a list of strings", self.call, argv)
        for argv in (["cmd"], ["python.exe"], ["PYTHON"], [sys.executable], [""]):
            with self.subTest(argv=argv):
                self.nothing_made("argv", "starts only 'python'", self.call, argv)
        self.nothing_made("argv", "NUL", self.call, ["python", "a\0b"])

    def test_neg_a_list_that_changes_while_it_is_checked(self):
        class Changing(list):
            walks = 0

            def __iter__(self):
                self.walks += 1
                return iter(["python", "main.py" if self.walks < changed else "a\0b"])

        for changed in range(2, 8):  # at each walk after the first
            with self.subTest(changed=changed):
                argv = fence._checked_argv(Changing(["python", "main.py"]))
                self.assertEqual(argv, ("python", "main.py"))

    def test_neg_a_work_root_that_cannot_be_listed(self):
        with mock.patch.object(fence, "_open_mark") as mark, \
                mock.patch.object(fence.os, "listdir", side_effect=PermissionError("no")):
            self.assertEqual(self.refused("work_root", self.call), "PermissionError")
        mark.assert_not_called()
        self.assertEqual(self.left(), [])

    def test_neg_an_argument_stays_one_argument(self):
        odd = ["", " ", "a b", "a\tb", 'a"b', '"', '""', 'a" b', "a\\", "a b\\", "a\\\\", 'a\\"b',
               'a\\\\"b', '\\"', "C:\\x y\\", 'x" -c "import os', "a\\b", "\u0131\u015f", "%PATH%", "a^&|b"]
        split = ctypes.WinDLL("shell32").CommandLineToArgvW
        split.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
        split.restype = ctypes.POINTER(ctypes.c_wchar_p)
        for given in [[a] for a in odd] + [odd]:
            with self.subTest(given=given):
                count = ctypes.c_int()
                got = split(fence._command_line(("python", *given)), ctypes.byref(count))
                self.assertEqual(got[:count.value], ["python", *given])
        # The child itself reads the same list.
        self.assertEqual(self.answer("print(json.dumps(sys.argv[1:]))", *odd), odd)

    def test_neg_limits(self):
        self.nothing_made("limits", "not a Limits", self.call, limits={"timeout_s": 1})
        for name, values in (("timeout_s", (0, -1, True, "5", None, float("nan"), float("inf"),
                                            fence._MAX_TIMEOUT_S + 1)),
                             ("output_cap", (-1, True, 1.5, "5", None, fence._MAX_OUTPUT + 1)),
                             ("copy_cap", (-1, True, 1.5, "5", None, fence._MAX_COPY + 1))):
            for value in values:
                with self.subTest(name, value=value):
                    self.nothing_made("limits", name, self.call,
                                      limits=self.limits(**{name: value}))

    def test_neg_folders(self):
        a_file = self.top / "a file"
        a_file.write_text("x", encoding="utf-8")
        for value, detail in ((7, "not an absolute path"), (b"C:\\", "not an absolute path"),
                              ("program", "not an absolute path"),
                              (self.top / "missing", "not an existing folder"),
                              (a_file, "not an existing folder")):
            with self.subTest(value=value):
                self.nothing_made("copy", detail, self.call, program=value)
                self.nothing_made("runtime", detail, self.call, runtime=value)
                self.nothing_made("work_root", detail, self.call,
                                  limits=fence.Limits(value))
        share = mock.MagicMock()
        share.__str__.return_value = r"\\server\share"
        share.is_dir.return_value = True
        with mock.patch.object(fence, "_canonical", return_value=share):
            self.assertIn("a network or device path",
                          self.refused("copy", fence._folder, self.program, "copy"))

    def test_neg_the_work_root(self):
        drive = Path(self.root.anchor)
        with mock.patch.object(fence, "_canonical", return_value=self.root):
            self.assertIn("the root of a drive",
                          self.refused("work_root", fence._work_root, drive, ()))
        with mock.patch.object(fence, "_canonical", return_value=drive):
            self.assertIn("the root of a drive",
                          self.refused("work_root", fence._work_root, self.root, ()))
        self.nothing_made("work_root", "the root of a drive", self.call,
                          limits=fence.Limits(drive))
        inside = self.program / "work"
        inside.mkdir()
        for value in (self.program, inside, _tiny):
            with self.subTest(value=value):
                self.nothing_made("work_root", "inside the program or the runtime", self.call,
                                  limits=fence.Limits(value))


class CopyTest(_Case):
    """Only plain files of a bounded size are copied, and a source never changes."""

    def copied(self, cap=1 << 28, keep=lambda *_: True, hard_links=False):
        target = self.top / f"target-{os.urandom(4).hex()}"
        target.mkdir()
        fence._copy_tree(self.program, target, cap, keep, hard_links=hard_links)
        return target

    def test_neg_a_link_in_the_program_is_not_followed(self):
        _winapi.CreateJunction(str(self.outside), str(self.program / "way out"))
        self.refused("copy_link", self.go, "", runtime=_tiny)
        self.refused("copy_link", self.copied, hard_links=True)
        self.assertEqual(self.left(), [])
        self.assertTrue(self.secret.exists())

    def test_neg_a_hard_link_in_the_program_is_not_copied(self):
        os.link(self.secret, self.program / "twin")
        self.refused("copy_link", self.go, "", runtime=_tiny)
        self.assertEqual(self.left(), [])
        # The runtime may hold them: some installers share files that way.
        self.assertTrue((self.copied(hard_links=True) / "twin").exists())

    def linked(self, name, target, **kwargs):
        """The program folder by its real path, with a symbolic link in it."""
        try:
            os.symlink(target, self.program / name, **kwargs)
        except OSError as exc:
            self.skipTest(f"this account may not make symbolic links: {exc}")
        self.program = Path(os.path.realpath(self.program))

    def test_a_link_of_the_runtime_to_a_file_of_its_tree_becomes_that_file(self):
        (self.program / "sub").mkdir()
        (self.program / "python.exe").write_bytes(b"x" * 1000)
        self.linked("python3.exe", self.program / "python.exe")
        self.linked("near.exe", "python.exe")
        self.linked("sub/up.exe", "..\\python.exe")
        exact = 4 * 1000 + 5 * fence._ENTRY_COST
        target = self.copied(cap=exact, hard_links=True)
        for name in ("python.exe", "python3.exe", "near.exe", "sub/up.exe"):
            with self.subTest(name):
                self.assertFalse((target / name).is_symlink())
                self.assertEqual((target / name).read_bytes(), b"x" * 1000)
        self.refused("copy_too_big", self.copied, cap=exact - 1, hard_links=True)
        self.refused("copy_link", self.copied)  # the program stays strict

    def test_neg_another_link_of_the_runtime_is_refused(self):
        (self.program / "plain").write_bytes(b"x")
        (self.program / "folder").mkdir()
        self.linked("good", "plain")
        self.copied(hard_links=True)
        beside = self.top / "program-2"  # the same start of the name is not inside
        beside.mkdir()
        (beside / "plain").write_bytes(b"x")
        for name, target, folder in (("outside", self.secret, False),
                                     ("up", "..\\outside\\secret.txt", False),
                                     ("beside", beside / "plain", False),
                                     ("folder link", "folder", True),
                                     ("file link to a folder", "folder", False),
                                     ("chain", "good", False), ("nothing", "missing", False),
                                     ("itself", "itself", False), ("stream", "plain:x", False)):
            with self.subTest(name):
                self.linked(name, target, target_is_directory=folder)
                try:
                    self.assertEqual(self.refused("copy_link", self.copied, hard_links=True), name)
                finally:
                    (os.rmdir if folder else os.unlink)(self.program / name)
        self.assertEqual(self.secret.read_text(encoding="ascii"), "secret")

    def test_neg_a_link_to_a_share_or_device_is_refused_without_an_open(self):
        for text in ("\\\\server\\share\\x", "\\\\?\\UNC\\server\\share\\x",
                     "\\\\.\\pipe\\x", "\\\\?\\Volume{0}\\x", ValueError("no link"),
                     PermissionError("read")):
            with self.subTest(text), \
                    mock.patch.object(fence.os, "readlink", side_effect=[text]), \
                    mock.patch.object(fence._k32, "CreateFileW") as opened:
                self.assertEqual(self.refused("copy_link", fence._linked_file, self.program, "x"),
                                 "x")
                opened.assert_not_called()

    def test_neg_a_link_to_what_is_no_plain_file_is_refused_and_closed(self):
        (self.program / "plain").write_bytes(b"x")
        self.linked("link", "plain")
        opened = []

        def recorded(*args):
            opened.append(open(*args))
            return opened[-1]

        pipe = os.stat_result([0o010600, *[0] * 9], {"st_file_attributes": 0, "st_reparse_tag": 0})
        with mock.patch.object(fence, "open", recorded, create=True):
            fence._linked_file(self.program, "link").close()
            with mock.patch.object(fence.os, "fstat", _gives(pipe)), \
                    self.assertRaises(fence.FenceRefused) as caught:
                fence._linked_file(self.program, "link")
            self.assertEqual(caught.exception.code, "copy_link")
            self.assertEqual([reader.closed for reader in opened], [True, True])

    def test_neg_a_link_whose_file_gets_no_reader_leaves_nothing_open(self):
        (self.program / "plain").write_bytes(b"x")
        self.linked("link", "plain")
        for place, name in ((msvcrt, "open_osfhandle"), (fence, "open")):
            with self.subTest(name):
                with mock.patch.object(place, name, side_effect=OSError(name), create=True), \
                        self.assertRaisesRegex(OSError, name):
                    fence._linked_file(self.program, "link")
                # Shared with nobody: refused as long as any other handle is open.
                handle = fence._k32.CreateFileW(str(self.program / "plain"), 0x80000000, 0,
                                                None, 3, 0, None)
                self.assertNotEqual(handle, fence._INVALID)
                fence._k32.CloseHandle(handle)

        def closes(number, _mode):
            os.close(number)
            raise ValueError("the first error")

        with mock.patch.object(fence, "open", closes, create=True), \
                self.assertRaisesRegex(ValueError, "the first error"):
            fence._linked_file(self.program, "link")

    def test_neg_a_final_path_that_is_not_whole_is_refused(self):
        def told(path, size):
            def answer(_handle, text, _length, _flags):
                text.value = path
                return size
            with mock.patch.object(fence._k32, "GetFinalPathNameByHandleW", answer):
                return fence._final_path(None)

        self.assertEqual(told("\\\\?\\C:\\x", 8), Path("C:\\x"))
        for path, size in (("\\\\?\\C:\\x", 0), ("\\\\?\\C:\\x", 1 << 15),
                           ("\\\\?\\UNC\\server\\x", 16)):
            with self.subTest(path=path, size=size):
                self.refused("sandbox_missing", told, path, size)

    def test_neg_a_file_is_copied_in_pieces(self):
        content = os.urandom(300_000)
        (self.program / "big").write_bytes(content)
        sizes = []

        class Asked:
            def __init__(self, reader):
                self.reader = reader

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.reader.close()

            def read(self, size=-1):
                sizes.append(size)
                return self.reader.read(size)

        def opened(path, mode):
            return Asked(open(path, mode)) if mode == "rb" else open(path, mode)

        with mock.patch.object(fence, "open", opened, create=True):
            target = self.copied()
        self.assertEqual((target / "big").read_bytes(), content)
        self.assertTrue(all(0 < size <= 1 << 16 for size in sizes), sizes)

    def test_neg_the_size_is_capped(self):
        (self.program / "big").write_bytes(b"x" * 10_000)
        exact = 10_000 + fence._ENTRY_COST
        self.assertEqual((self.copied(cap=exact) / "big").stat().st_size, 10_000)
        self.refused("copy_too_big", self.copied, cap=exact - 1)
        self.refused("copy_too_big", self.go, "", runtime=_tiny, copy_cap=exact)
        self.assertEqual(self.left(), [])

    def test_neg_many_empty_entries_are_capped(self):
        for number in range(10):
            (self.program / str(number)).touch()
        self.refused("copy_too_big", self.copied, cap=9 * fence._ENTRY_COST)
        self.copied(cap=10 * fence._ENTRY_COST)

    def test_neg_the_names_of_a_folder_are_counted_as_they_come(self):
        for number in range(10):
            (self.program / str(number)).touch()
        real, seen = os.scandir, []

        @contextlib.contextmanager
        def lazy(path):
            with real(path) as entries:
                yield (seen.append(entry.name) or entry for entry in entries)

        with mock.patch.object(fence.os, "scandir", lazy):
            self.refused("copy_too_big", self.copied, cap=3 * fence._ENTRY_COST)
        self.assertEqual(len(seen), 4)

    def sized(self, size):
        """The file "log" of three bytes, with the size it had when it was looked at."""
        (self.program / "log").write_bytes(b"abc")
        real = os.lstat

        def told(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if not str(path).endswith("log"):
                return info
            return os.stat_result([*info[:6], size, *info[7:]],
                                  {"st_file_attributes": 0, "st_reparse_tag": 0})

        return mock.patch.object(fence.os, "lstat", told)

    def test_neg_a_file_that_grows_is_copied_up_to_its_first_size(self):
        with self.sized(1):
            self.assertEqual((self.copied() / "log").read_bytes(), b"a")

    def test_neg_a_file_that_shrinks_is_refused(self):
        with self.sized(4):
            self.assertIn("shorter", self.refused("copy_failed", self.copied))

    def test_neg_a_file_that_cannot_be_read_means_not_run(self):
        (self.program / "held").write_bytes(b"x")
        handle = fence._k32.CreateFileW(str(self.program / "held"), 0x80000000, 0, None, 3, 0, None)
        self.assertNotEqual(handle, fence._INVALID)
        try:
            self.assertIn("PermissionError",
                          self.refused("copy_failed", self.go, "", runtime=_tiny))
        finally:
            fence._k32.CloseHandle(handle)
        self.assertEqual(self.left(), [])

    def test_neg_a_runtime_without_its_parts_is_refused(self):
        for missing in ("python.exe", "Lib/os.py", "Lib/site.py"):
            runtime = self.top / f"runtime-{os.urandom(4).hex()}"
            shutil.copytree(_tiny, runtime)
            (runtime / missing).unlink()
            with self.subTest(missing):
                self.assertIn(missing, self.refused("runtime", self.go, "", runtime=runtime))
                self.assertEqual(self.left(), [])

    def test_only_the_parts_of_a_runtime_are_copied(self):
        keep = fence._keep_runtime
        for folder, name, wanted in (("", "Lib", True), ("", "DLLs", True), ("", "python.exe", True),
                                     ("", "python313.dll", True), ("", "vcruntime140.dll", True),
                                     ("", "Scripts", False), ("", "NEWS.txt", False),
                                     ("Lib", "json", True), ("Lib", "Site-Packages", False),
                                     ("Lib", "test", False), ("Lib", "sitecustomize.py", False),
                                     ("Lib", "usercustomize.py", False),
                                     ("", "lib", True), ("", "LIB", True),
                                     ("", "dlls", True), ("", "DLLS", True),
                                     ("Lib", "idlelib", False), ("Lib", "tkinter", False),
                                     ("Lib", "turtledemo", False), ("Lib", "ensurepip", False),
                                     ("Lib", "EnsurePip", False),
                                     ("Lib", "__pycache__", False)):
            with self.subTest(folder=folder, name=name):
                self.assertIs(keep(folder, name), wanted)

    def test_a_runtime_with_folder_names_in_lower_case_is_copied(self):
        runtime = self.top / "lower"
        shutil.copytree(_tiny, runtime)
        for name in ("Lib", "DLLs"):
            if (runtime / name).exists():
                (runtime / name).rename(runtime / name.lower())
        (runtime / "dlls").mkdir(exist_ok=True)
        (runtime / "dlls" / "one.pyd").write_bytes(b"x")
        target = self.top / "copied"
        target.mkdir()
        fence._copy_runtime(runtime, target, 1 << 28)
        self.assertTrue((target / "Lib" / "os.py").is_file())
        self.assertTrue((target / "DLLs" / "one.pyd").is_file())

    def test_a_deep_folder_is_copied_and_removed(self):
        deep = self.program
        for _ in range(8):
            deep = deep / ("d" * 40)
        os.makedirs(fence._long(deep))
        with open(fence._long(deep / "leaf"), "wb") as leaf:
            leaf.write(b"deep")
        self.assertGreater(len(str(deep)), 260)
        target = self.copied()
        with open(fence._long(target / deep.relative_to(self.program) / "leaf"), "rb") as leaf:
            self.assertEqual(leaf.read(), b"deep")
        self.assertTrue(fence._remove_tree(target))
        self.assertFalse(target.exists())


_NAMES = ["APPDATA", "COMSPEC", "HOME", "LOCALAPPDATA", "OS", "PATH", "PATHEXT",
          "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "PYTHONNOUSERSITE", "SYSTEMDRIVE",
          "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "WINDIR"]


class ResultTest(_Case):
    """What comes back from a call."""

    def test_neg_the_output_is_capped(self):
        body = "for s, n in zip((sys.stdout, sys.stderr), sys.argv[1:]): s.write('x' * int(n))"
        for sizes, wanted in (((100, 100), False), ((101, 0), True), ((0, 101), True),
                              ((300_000, 300_000), True)):
            with self.subTest(sizes):
                result = self.go(body, *sizes, output_cap=100)
                self.assertEqual((result.exit_code, result.truncated), (0, wanted))
                self.assertEqual((len(result.stdout), len(result.stderr)),
                                 tuple(min(size, 100) for size in sizes))

    def started(self, text, **changes):
        """A run whose stderr is ``text`` alone, with OWN for the warning about its own
        python.exe; and that warning. What the real start code says is dropped, if anything."""
        drain = fence._drain

        def drained(stream, *args):
            drain(io.BytesIO(stream.readall().partition(b"<start>")[2]), *args)

        with self.without_step(), \
                mock.patch.object(fence, "_drain", drained):
            result = self.go(f"os.write(2, ('<start>' + {text!r}.replace('OWN', {_WARNING!r}"
                             " + sys.executable)).encode())", **changes)
        self.assertEqual(result.exit_code, 0)
        return result, _WARNING + result.argv[0]

    def test_the_start_warning_about_the_own_python_is_a_note(self):
        for note, rest in (("OWN\n", ""), ("OWN\r\n", ""), ("OWN\n", "Traceback\n"),
                           ("OWN\n", "OWN\n"), ("OWN\r\n", "OWN\r\n"), ("OWN\n", "\n"),
                           ("OWN\n", _WARNING + "C:\\other\\python.exe\n"), ("", "")):
            with self.subTest(note=note, rest=rest):
                result, own = self.started(note + rest)
                self.assertEqual((result.start_note, result.stderr, result.truncated),
                                 (note.replace("OWN", own), rest.replace("OWN", own), False))

    def test_neg_any_other_start_of_stderr_stays_there(self):
        for text in (_WARNING + "C:\\other\\python.exe\n", _WARNING + "\n",
                     _WARNING + "python.exe\n",
                     "x\nOWN\n", "\nOWN\n", " OWN\n", "OWN", "OWN\r", "OWN more\n", "OWN \n",
                     "OWNx\nOWN\n", "OWN\r\r\n", "\ufeffOWN\n", "Traceback\n"):
            with self.subTest(text):
                result, own = self.started(text)
                self.assertEqual((result.start_note, result.stderr, result.truncated),
                                 ("", text.replace("OWN", own), False))

    def test_neg_the_start_note_uses_up_nothing_of_the_cap(self):
        for note in ("OWN\n", "OWN\r\n", ""):
            for size, cut in ((100, False), (101, True), (102, True), (5000, True)):
                with self.subTest(note=note, size=size):
                    result, own = self.started(note + "x" * size, output_cap=100)
                    self.assertEqual((result.start_note, result.stderr, result.truncated),
                                     (note.replace("OWN", own), "x" * 100, cut))
        result, own = self.started("OWN\nOWN\n", output_cap=100)
        self.assertEqual((result.start_note, result.stderr, result.truncated),
                         (own + "\n", own.encode("utf-8")[:100].decode("utf-8", "replace"), True))

    def test_neg_a_failing_assertion_tells_every_run_uncut(self):
        first, own = self.started("OWN\n" + "a" * 3000 + "\nend")
        broken = fence.FenceResult((), 7, 0.0, "", "b" * 3000, "note", False, False, False)
        with mock.patch.object(fence, "_run_in", return_value=(broken, "still there")), \
                self.assertRaises(fence.FenceBroken):
            self.go("")
        self.control("sys.stderr.write('c' * 3000); print(1)")
        wanted = (f"run 1: exit_code=0 stderr={first.stderr!r} start_note={own + chr(10)!r}; "
                  f"run 2: exit_code=7 stderr={'b' * 3000!r} start_note='note'; "
                  f"control 3: exit_code=0 stderr={'c' * 3000!r} start_note=''; ")
        for check, args in ((self.assertEqual, (1, 2)), (self.assertEqual, ("a\nb", "a\nc")),
                            (self.assertEqual, ((1,), (2,))), (self.assertEqual, ({}, {1: 2})),
                            (self.assertEqual, ([1], [2], "why")), (self.assertTrue, (False,)),
                            (self.assertFalse, (True,)), (self.assertIn, (1, ())),
                            (self.assertNotIn, (1, (1,))), (self.assertIsNone, (1,)),
                            (self.assertRaises, (ValueError, int))):
            with self.subTest(check.__name__, args=args):
                try:
                    check(*args)
                except AssertionError as exc:
                    said = str(exc)
                else:
                    self.fail("this check raised nothing")
                self.assertTrue(said.startswith(wanted))

    def test_neg_a_failing_assertion_tells_a_program_beside_the_fence_too(self):
        said = b"b" * 3000

        def begun(*args, stderr=None, **kwargs):
            if stderr:
                stderr.write(said)
            return mock.Mock(poll=lambda: 3)

        ended = subprocess.CompletedProcess((), 3, b"", said)
        for case, name in (
                (FilesTest, "test_neg_an_open_file_of_the_parent_is_not_handed_on"),
                (EndTest, "test_neg_a_crash_before_the_program_runs_leaves_nothing"),
                (EndTest, "test_neg_the_rest_of_a_crashed_call_is_cleaned_and_nothing_else")):
            with self.subTest(name), mock.patch.object(subprocess, "run", return_value=ended), \
                    mock.patch.object(subprocess, "Popen", begun), \
                    mock.patch(f"{__name__}._wait_inside", side_effect=AssertionError("none")):
                outcome = unittest.TestResult()
                case(name).run(outcome)
                self.assertEqual((len(outcome.failures), outcome.errors), (1, []))
                self.assertIn(f"exit_code=3 stderr={said!r} start_note=''; ",
                              outcome.failures[0][1])

    def test_neg_an_output_that_is_not_read_to_its_end_counts_as_cut(self):
        let_go = threading.Event()
        self.addCleanup(let_go.set)

        class Impatient(threading.Thread):
            def join(self, timeout=None):
                super().join(0)

        with self.without_step(), \
                mock.patch.object(fence, "_drain", lambda *_: let_go.wait(_PATIENCE)), \
                mock.patch.object(fence.threading, "Thread", Impatient):
            self.assertTrue(self.go("").truncated)

    def test_neg_a_read_that_fails_counts_as_cut(self):
        for parts, cut in (([b"abc", OSError("lost")], True), ([b"abc", b""], False)):
            with self.subTest(cut=cut):
                stream, sink, over = mock.Mock(**{"read.side_effect": parts}), bytearray(), [False]
                fence._drain(stream, 10, sink, over)
                self.assertEqual((bytes(sink), over), (b"abc", [cut]))

    def test_the_exit_code_comes_back(self):
        result = self.go("sys.exit(7)")
        self.assertEqual((result.exit_code, result.timed_out, result.cleaned), (7, False, True))
        self.assertEqual(result.argv[1:], ("main.py",))

    def test_neg_an_unknown_end_is_not_a_success(self):
        wait = fence._k32.WaitForSingleObject
        answers = [0xFFFFFFFF]
        with self.without_step(), \
                mock.patch.object(fence._k32, "WaitForSingleObject",
                                  lambda *args: answers.pop() if answers else wait(*args)):
            self.assertIsNone(self.go("").exit_code)
        self.assertEqual(answers, [])
        with self.without_step(), \
                mock.patch.object(fence._k32, "GetExitCodeProcess", _gives(0)):
            self.assertIsNone(self.go("").exit_code)
        self.assertEqual(self.left(), [])

    def test_neg_nothing_of_the_parent_reaches_the_program(self):
        with mock.patch.dict(os.environ, {"FENCE_TEST_NAME": "x"}):
            names, home, given = self.answer(
                "print(json.dumps([sorted(os.environ), os.environ['USERPROFILE'].startswith("
                "os.path.dirname(os.getcwd())), sys.stdin.read()]))")
        self.assertEqual((names, home, given), (_NAMES, True, ""))


_GOOD = """
import subprocess, sys, tempfile, unittest
from pathlib import Path

_TEMP = "import pathlib, tempfile; pathlib.Path(tempfile.mkdtemp(), 'x').write_text('x')"

class Good(unittest.TestCase):
    def test_temp_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "x").write_text("x")
            self.assertEqual((Path(folder) / "x").read_text(), "x")

    def test_child(self):
        done = subprocess.run([sys.executable, "-c", _TEMP + "; print(3)"],
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "3"), done.stderr)

    def test_child_without_site(self):  # known: without the hook no temp folder
        done = subprocess.run([sys.executable, "-S", "-c", _TEMP], capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("PermissionError", done.stderr)
"""

_BAD = "import unittest\nclass Bad(unittest.TestCase):\n    def test(self):\n        self.fail()\n"


class PlainUnittestTest(_Case):
    """The whole installation, as a caller would name it."""

    def test_plain_unittest_still_passes(self):
        (self.program / "test_good.py").write_text(_GOOD, encoding="utf-8")
        (self.program / "test_bad.py").write_text(_BAD, encoding="utf-8")
        for name, code, words in (("test_good", 0, "Ran 3 tests"), ("test_bad", 1, "failures=1")):
            with self.subTest(name):
                result = fence.run(["python", "-m", "unittest", name], self.program, _BASE,
                                   self.limits())
                self.assertEqual(result.exit_code, code, result.stderr)
                self.assertIn(words, result.stderr)
                self.assertTrue(result.cleaned)
                self.assertEqual(self.left(), [])


_TREE = """
if len(sys.argv) > 1:
    say("grandchild", os.getpid())
    time.sleep(600)
subprocess.Popen([sys.executable, "main.py", "again"], close_fds=False)
say("child", os.getpid())
if wait_for("grandchild") and not os.path.exists("stay"):
    sys.exit(0)
time.sleep(600)
"""


class EndTest(_Case):
    """What is gone after a call, after a time limit and after a crash."""

    def test_neg_a_time_limit_ends_the_whole_tree(self):
        (self.program / "stay").touch()
        handles = []

        def clock():
            if not handles:
                inside = list(self.root.glob("jarvis-fence-*/program"))
                if not inside or not all((inside[0] / name).exists()
                                         for name in ("child", "grandchild")):
                    return 0.0
                for name in ("child", "grandchild"):
                    pid = json.loads((inside[0] / name).read_text(encoding="ascii"))
                    handles.append(fence._k32.OpenProcess(0x100000, False, pid))  # SYNCHRONIZE
            return _PATIENCE

        result = self.go(_TREE, clock=clock)
        self.assertEqual(len(handles), 2)
        for handle in handles:
            self.assertTrue(handle)
            self.assertEqual(fence._k32.WaitForSingleObject(handle, 0), 0)
            fence._k32.CloseHandle(handle)
        self.assertEqual((result.timed_out, result.exit_code, result.cleaned), (True, None, True))
        self.assertEqual(self.left(), [])

    def test_neg_a_grandchild_does_not_outlive_the_program(self):
        result = self.go(_TREE)
        self.assertEqual((result.exit_code, result.timed_out, result.cleaned), (0, False, True))
        self.assertEqual(self.left(), [])  # it would hold its folder

    def test_neg_nothing_is_left_behind_after_the_run(self):
        (self.program / "data.txt").write_text("before", encoding="ascii")
        (self.program / "main.py").write_text("", encoding="ascii")
        body = ("for name in ('data.txt', 'new.txt', os.environ['TEMP'] + '/t'): write(name)\n"
                "print(json.dumps(read('data.txt')))")
        runtime, outside = _tree(_small), _tree(self.outside)
        with mock.patch.object(fence, "_private_desktop", wraps=fence._private_desktop) as made:
            self.assertEqual(self.answer(body), "evil")
        self.assertEqual((_tree(_small), _tree(self.outside)), (runtime, outside))
        self.assertEqual(sorted(os.listdir(self.program)), ["data.txt", "main.py"])
        self.assertEqual((self.program / "data.txt").read_text(encoding="ascii"), "before")
        name, _user, container = made.call_args.args
        self.assertTrue(container.startswith("S-1-15-2-"))
        mappings = (r"Software\Classes\Local Settings\Software\Microsoft\Windows"
                    r"\CurrentVersion\AppContainer\Mappings")
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, mappings).Close()
        with self.assertRaises(FileNotFoundError):
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, mappings + "\\" + container)
        packages = Path(os.environ["LOCALAPPDATA"], "Packages")
        self.assertTrue(packages.is_dir())
        self.assertFalse((packages / name).exists())

    def test_neg_no_handle_stays_open(self):
        def count():
            number = wintypes.DWORD()
            process = wintypes.HANDLE(-1)
            self.assertTrue(ctypes.WinDLL("kernel32").GetProcessHandleCount(
                process, ctypes.byref(number)))
            return number.value

        self.go("")
        before = count()
        for _ in range(3):
            self.go("")
        self.assertLess(count() - before, 3)
        refusal = fence.FenceRefused("sandbox_missing", "a part")
        with mock.patch.object(fence, "_verify_process", side_effect=refusal):
            for _ in range(3):
                self.refused("sandbox_missing", self.go, "")
        self.assertLess(count() - before, 3)

    def test_neg_the_end_waits_until_the_job_is_empty(self):
        with mock.patch.object(fence, "_job_processes", side_effect=[2, 1, 0]) as asked:
            fence._end_tree(fence._make_job(), None)
        self.assertEqual(asked.call_count, 3)

    def test_neg_an_end_that_is_not_seen_is_told(self):
        with mock.patch.object(fence, "_job_processes", return_value=1) as asked, \
                mock.patch.object(fence.time, "sleep", _gives(None)):
            said = fence._end_tree(fence._make_job(), None)
        self.assertEqual(said, "the job still holds a process after the wait for its end")
        self.assertEqual(asked.call_count, 1500)
        with mock.patch.object(fence, "_job_processes", return_value=0):
            self.assertEqual(fence._end_tree(fence._make_job(), None), "")

    def broken(self, last):
        """A run whose program ends well; then the job answers with ``last()``."""
        count, nap, drain, streams = fence._job_processes, time.sleep, fence._drain, []

        def answer(job):
            while count(job):
                nap(0.01)
            return last()

        def drained(stream, *args):
            streams.append(stream)
            drain(stream, *args)

        with self.without_step(), \
                mock.patch.object(fence, "_job_processes", answer), \
                mock.patch.object(fence, "_drain", drained), \
                mock.patch.object(fence.time, "sleep", lambda s: None if s == 0.02 else nap(s)), \
                self.assertRaises(fence.FenceBroken) as caught:
            self.go("print('done', flush=True); sys.exit(7)")
        result = caught.exception.result
        self.assertNotIsInstance(caught.exception, fence.FenceRefused)  # that says: did not run
        self.assertEqual((result.stdout.split(), result.exit_code, result.timed_out,
                          result.cleaned), (["done"], 7, False, True))
        self.assertEqual([stream.closed for stream in streams], [True, True])
        self.assertEqual(self.left(), [])
        return caught.exception.detail

    def test_neg_a_run_whose_end_is_not_seen_keeps_its_result(self):
        self.assertIn("still holds a process", self.broken(_gives(1)))

    def test_neg_a_run_whose_end_cannot_be_read_keeps_its_result(self):
        refusal = fence.FenceRefused("sandbox_missing", "read the job")
        self.assertEqual(self.broken(mock.Mock(side_effect=refusal)), "read the job")

    def test_neg_a_refusal_before_the_start_stays_the_answer(self):
        with mock.patch.object(fence, "_verify_process", side_effect=fence.FenceRefused(
                "sandbox_missing", "a part")), \
                mock.patch.object(fence, "_job_processes", side_effect=fence.FenceRefused(
                    "sandbox_missing", "read the job")):
            self.assertEqual(self.refused("sandbox_missing", self.go, ""), "a part")
        self.assertEqual(self.left(), [])

    def cut_short(self, error, thread=threading.Thread, end=fence._end_tree):
        """A call that ends with ``error``: its message, and whether each stream is closed."""
        streams = []

        def made(**kwargs):
            streams.append(kwargs["args"][0])
            return thread(**kwargs)

        with self.without_step(), \
                mock.patch.object(fence.threading, "Thread", made), \
                mock.patch.object(fence, "_end_tree", end), self.assertRaises(error) as caught:
            self.go("")
        self.assertEqual(self.left(), [])
        return str(caught.exception), [stream.closed for stream in streams]

    def test_neg_a_reader_that_never_starts_stops_no_clean_up(self):
        class Refused(threading.Thread):
            def start(self):
                raise RuntimeError("no more threads")

        self.assertEqual(self.cut_short(RuntimeError, Refused), ("no more threads", [True]))

    def test_neg_the_readers_are_closed_whatever_the_end_says(self):
        end = fence._end_tree

        def broken(*args):
            end(*args)
            raise ArithmeticError("the end")

        self.assertEqual(self.cut_short(ArithmeticError, end=broken),
                         ("the end", [True, True]))

    def last_reading(self, value):
        """A run whose program has ended before the clock says ``value`` for the first time."""
        with self.seen_end() as late:
            return self.go("", clock=lambda: value if late else 0.0)

    def test_neg_an_end_just_past_the_limit_counts_as_past_it(self):
        for passed, expected in ((_PATIENCE, (True, None, True)),
                                 (_PATIENCE - 1, (False, 0, True))):
            with self.subTest(passed=passed):
                result = self.last_reading(passed)
                self.assertEqual((result.timed_out, result.exit_code, result.cleaned), expected)
                self.assertEqual(result.duration_s, passed)

    def test_neg_a_clock_without_a_finite_number_ends_the_run(self):
        for odd in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(odd=odd), self.without_step():
                with mock.patch.object(fence._k32, "ResumeThread",
                                       side_effect=AssertionError("it was started")):
                    self.refused("clock", self.go, "", clock=_gives(odd))
                self.assertEqual(self.left(), [])
                then = itertools.chain([0.0], itertools.repeat(odd)).__next__
                for result in (self.go("time.sleep(20)", clock=then), self.last_reading(odd)):
                    self.assertEqual((result.timed_out, result.exit_code, result.cleaned),
                                     (True, None, True))

    def short(self, path):
        """The same folder by its short names, as the TEMP of some accounts is given."""
        name = ctypes.create_unicode_buffer(600)
        ctypes.WinDLL("kernel32").GetShortPathNameW(str(path), name, 600)
        real = Path(os.path.realpath(path))
        if name.value.casefold() in ("", str(real).casefold()):
            self.skipTest("this drive has no short names")
        return Path(name.value), real

    def test_neg_a_new_folder_is_known_by_its_final_path(self):
        short, real = self.short(self.root)
        user = fence._user_sid()
        made = fence._make_folder(short / "made", f"D:P(A;OICI;FA;;;{user})(A;OICI;FA;;;SY)")
        self.assertEqual(str(made), str(real / "made"))

    def test_neg_the_program_starts_by_the_final_path(self):
        short, real = self.short(self.root)
        (self.program / "main.py").write_text(
            "import json, os, sys\n"
            "print(json.dumps([sys.executable, os.getcwd(), os.environ['TEMP']]))",
            encoding="ascii")
        # Even if the check of the work root let the short form through.
        with mock.patch.object(fence, "_work_root", lambda value, _sources: Path(value)):
            result = fence.run(["python", "main.py"], self.program, _small,
                               fence.Limits(short, timeout_s=_PATIENCE))
        self.assertEqual((result.exit_code, result.stderr), (0, ""), result)
        for path in (result.argv[0], *json.loads(result.stdout)):
            self.assertTrue(path.startswith(f"{real}\\jarvis-fence-"), path)
        self.assertEqual(self.left(), [])

    def test_neg_a_mark_that_stays_is_told_and_removed_by_the_next_call(self):
        with mock.patch.object(fence._k32, "SetFileInformationByHandle", _gives(0)):
            result = self.go("")
        self.assertEqual((result.exit_code, result.cleaned), (0, False))
        self.assertEqual(len(self.left()), 1)
        self.assertRegex(self.left()[0], r"^jarvis-fence-[0-9a-f]{32}\.mark$")
        self.assertEqual(self.answer("print(1)"), 1)

    def test_neg_rights_that_cannot_be_taken_back_are_told(self):
        tree = self.top / "tree"
        tree.mkdir()
        (tree / "fixed").touch()
        (tree / "fixed").chmod(0o444)
        with mock.patch.object(fence, "_take_back", side_effect=fence.FenceRefused(
                "sandbox_missing", "build rights")) as asked, \
                mock.patch.object(fence.time, "sleep", _gives(None)):
            self.assertFalse(fence._remove_tree(tree))
        self.assertEqual(asked.call_count, 40)

    def test_neg_what_the_program_locks_is_removed_too(self):
        tree = self.top / "tree"
        shut = tree / "shut"
        shut.mkdir(parents=True)
        for path in (tree / "fixed", shut / "fixed"):
            path.write_text("x", encoding="ascii")
            path.chmod(0o444)
        _winapi.CreateJunction(str(self.outside), str(shut / "way out"))
        for path in (shut / "fixed", shut):
            handle = fence._open_folder(str(path), 0x40000)
            with fence._security("D:P") as nobody:
                self.assertTrue(fence._adv.SetKernelObjectSecurity(handle, 4, nobody))
            fence._k32.CloseHandle(handle)
        with self.assertRaises(PermissionError):
            os.listdir(shut)
        self.assertTrue(fence._remove_tree(tree))
        self.assertFalse(tree.exists())
        self.assertEqual(self.secret.read_text(encoding="ascii"), "secret")

    def test_neg_a_held_file_is_tried_again_and_then_told(self):
        tree = self.top / "tree"
        tree.mkdir()
        (tree / "held").touch()
        handle = fence._k32.CreateFileW(str(tree / "held"), 0x80000000, 1, None, 3, 0, None)
        naps = []

        def nap(_seconds):
            naps.append(1)
            if len(naps) == 42:
                fence._k32.CloseHandle(handle)

        with mock.patch.object(fence.time, "sleep", nap):
            self.assertFalse(fence._remove_tree(tree))
            self.assertEqual(len(naps), 39)
            self.assertTrue(fence._remove_tree(tree))
        self.assertEqual(len(naps), 42)

    def test_neg_a_folder_that_stays_is_told_and_removed_by_the_next_call(self):
        with mock.patch.object(fence, "_remove_tree", _gives(False)):
            self.assertFalse(self.go("").cleaned)
        folder, mark = self.left()
        self.assertEqual(mark, folder + ".mark")
        self.answer("print(1)")  # looks that the root is empty

    def foreign(self):
        """Things in the work root that only look like the rest of a call."""
        def thing(text, folder=True, call=None):
            call = call or os.urandom(16).hex()
            if folder:
                (self.root / f"jarvis-fence-{call}").mkdir()
                (self.root / f"jarvis-fence-{call}" / "mine").touch()
            if text is not None:
                (self.root / f"jarvis-fence-{call}.mark").write_text(
                    text.replace("CALL", call), encoding="ascii")
            return call
        own = fence._MARK_TEXT + "CALL"
        thing(None)
        thing("")
        thing("something else")
        thing(fence._MARK_TEXT + "0" * 32)
        thing(own + "0")
        thing("something else", folder=False)
        thing(own, call="123")
        thing(own, call="g" * 32)
        linked = thing(own, folder=False)
        _winapi.CreateJunction(str(self.outside), str(self.root / f"jarvis-fence-{linked}"))
        (self.root / "ordinary").mkdir()
        (self.root / "ordinary.mark").touch()
        return thing, own

    def test_neg_the_rest_of_a_crashed_call_is_cleaned_and_nothing_else(self):
        (self.program / "main.py").write_text(_HEAD + "say('ready', 1)\ntime.sleep(600)",
                                              encoding="utf-8")
        code = ("import sys; from jarvis import check_sandbox as fence; "
                + ("" if _taken else "fence._verify_desktop = lambda *_: None; ") +
                "fence.run(['python', 'main.py'], *sys.argv[1:3], fence.Limits(sys.argv[3]))")
        said, missing = self.top / "said", None
        with open(said, "wb") as stderr:
            parent = subprocess.Popen([sys.executable, "-c", code, str(self.program), str(_small),
                                       str(self.root)], cwd=_REPO, stderr=stderr)
        try:
            _wait_inside(self.root)
            running = self.left()
            fence._clean_leftovers(self.root)  # a call that still runs is left alone
            kept = self.left()
        except AssertionError as exc:
            missing = exc
        finally:
            ended = parent.poll()  # None: it ran until now, as it should
            parent.kill()
            parent.wait(_PATIENCE)
        self.record("parent", ended, said.read_bytes())
        self.assertIsNone(missing)
        self.assertEqual(kept, running)
        folder, mark = self.left()
        self.assertEqual(mark, folder + ".mark")
        thing, own = self.foreign()
        stays = [name for name in self.left() if name not in (folder, mark)]
        thing(own)  # crashed after the mark was written
        thing(own, folder=False)
        thing("", folder=False)
        self.assertEqual(self.go("").exit_code, 0)
        self.assertEqual(self.left(), sorted(stays))
        self.assertEqual(self.secret.read_text(encoding="ascii"), "secret")

    def test_neg_a_crash_before_the_program_runs_leaves_nothing(self):
        code = ("import os, sys; from jarvis import check_sandbox as fence\n"
                "real = fence._start_suspended\n"
                "def crash(*args):\n    real(*args)\n    os._exit(9)\n"
                "fence._start_suspended = crash\n"
                "fence.run(['python'], *sys.argv[1:3], fence.Limits(sys.argv[3]))")
        ended = self.beside("parent", "-c", code, str(self.program), str(_small), str(self.root),
                            cwd=_REPO)
        self.assertEqual(ended.returncode, 9)
        self.assertEqual(len(self.left()), 2)
        self.assertEqual(self.go("").exit_code, 0)
        self.assertEqual(self.left(), [])

    def test_neg_a_mark_that_cannot_be_read_removes_nothing(self):
        thing, own = self.foreign()
        thing(own)
        thing(own, folder=False)
        before = self.left()
        with mock.patch.object(fence._k32, "ReadFile", _gives(0)):
            fence._clean_leftovers(self.root)
        self.assertEqual(self.left(), before)
        with mock.patch.object(fence, "_open_mark", return_value=None), \
                mock.patch.object(fence, "_read_mark") as read:
            fence._clean_leftovers(self.root)
        read.assert_not_called()
        self.assertEqual(self.left(), before)


class TrueEndTest(_Case):
    """A command always ends, and what is said of its end and its clean-up is true (PK5SAND1)."""

    def test_neg_an_end_past_the_real_limit_is_no_pass(self):
        """The program ends by itself with 0; the given clock saw none of the time."""
        for name, clock in (("still", lambda: 5.0), ("back", itertools.count(0, -1).__next__)):
            for passed, expected in ((_PATIENCE, (True, None, True)),
                                     (_PATIENCE - 1, (False, 0, True))):
                with self.subTest(clock=name, passed=passed), self.seen_end() as late, \
                        mock.patch.object(fence.time, "monotonic",
                                          lambda late=late, passed=passed: passed if late else 0.0):
                    result = self.go("", clock=clock)
                    self.assertEqual((result.timed_out, result.exit_code, result.cleaned),
                                     expected)

    def test_neg_what_is_no_clock_is_refused_before_anything_is_made(self):
        for odd in (None, 5.0, "now"):
            with self.subTest(odd=odd), mock.patch.object(
                    fence, "_open_mark", side_effect=AssertionError("something was made")):
                self.assertEqual(self.refused("clock", self.go, "", clock=odd), "not callable")

    def test_neg_a_first_reading_that_is_no_usable_number_is_refused(self):
        for odd in (None, 10**400, -10**400, "5", 5j, [5.0]):
            with self.subTest(odd=type(odd)), self.without_step(), \
                    mock.patch.object(fence._k32, "ResumeThread",
                                      side_effect=AssertionError("it was started")):
                self.refused("clock", self.go, "", clock=_gives(odd))
                self.assertEqual(self.left(), [])

    def test_neg_a_later_reading_that_is_no_usable_number_ends_the_run(self):
        """The program has run by then, so this is no refusal: a result that is no pass."""
        for odd in (None, 10**400, -10**400, "5"):
            with self.subTest(odd=type(odd)):
                then = itertools.chain([0.0], itertools.repeat(odd)).__next__
                with self.without_step():
                    during = self.go("time.sleep(20)", clock=then)
                with self.seen_end() as late:
                    after = self.go("", clock=lambda late=late, odd=odd: odd if late else 0.0)
                for result in (during, after):
                    self.assertEqual((result.timed_out, result.exit_code, result.cleaned),
                                     (True, None, True))
                self.assertEqual(self.left(), [])

    def test_standing_clock_still_ends_the_command(self):
        real = time.monotonic
        for name, clock in (("still", _gives(5.0)), ("back", itertools.count(0, -1).__next__)):
            read = []

            def reading(read=read):
                read.append(real())
                return read[-1]

            with self.subTest(clock=name), self.without_step(), \
                    mock.patch.object(fence.time, "monotonic", reading):
                result = self.go("time.sleep(20)", clock=clock, timeout_s=0.5)
                self.assertEqual((result.timed_out, result.exit_code, result.cleaned),
                                 (True, None, True))
                self.assertEqual(self.left(), [])
                # The upper bound, in readings and not in seconds, so a busy PC changes nothing:
                # the first reading past the limit ends the wait, one more follows the loop.
                self.assertEqual(sum(now - read[0] >= 0.5 for now in read), 2)

    def refusing(self, *paths):
        """``os.lstat`` that is refused for ``paths`` alone."""
        look, shut = os.lstat, {str(path) for path in paths}

        def lstat(path, **kwargs):
            if str(path).removeprefix("\\\\?\\") in shut:
                raise PermissionError(13, "refused")
            return look(path, **kwargs)
        return mock.patch.object(fence.os, "lstat", lstat)

    def test_refused_look_is_not_called_cleaned(self):
        tree = self.top / "tree"
        for there in (True, False):
            with self.subTest(there=there):
                if there:
                    tree.mkdir()
                with self.refusing(tree), mock.patch.object(fence.time, "sleep", _gives(None)), \
                        mock.patch.object(fence, "_remove_once", side_effect=PermissionError):
                    self.assertFalse(fence._remove_tree(tree))
                self.assertTrue(fence._remove_tree(tree))

    def test_neg_a_refused_look_keeps_the_mark_of_a_crashed_call(self):
        call = "a" * 32
        folder, mark = self.root / f"jarvis-fence-{call}", self.root / f"jarvis-fence-{call}.mark"
        folder.mkdir()
        mark.write_text(fence._MARK_TEXT + call, encoding="ascii")
        with self.refusing(folder):
            fence._clean_leftovers(self.root)
        self.assertEqual(self.left(), [folder.name, mark.name])
        fence._clean_leftovers(self.root)
        self.assertEqual(self.left(), [])

    def deep(self, top):
        """Folders in ``top`` with paths of ..., 32639, 32740 characters: wherever TEMP is,
        the last just fits and does not under a longer name."""
        path = fence._long(top)
        steps, first = divmod(32_740 - len(path), 101)
        if first < 2:  # no room for a name
            steps, first = steps - 1, first + 101
        for step in (first, *[101] * steps):
            path += "\\" + "d" * (step - 1)
            os.mkdir(path)

    def test_bad_folder_name_is_a_named_failure(self):
        self.deep(self.program)  # the folder of the call has a longer name than this one
        self.assertEqual(self.refused("copy_failed", self.go, ""), "ValueError")
        self.assertEqual(self.left(), [])

    def test_neg_a_tree_too_deep_to_remove_is_told(self):
        short, long = self.top / "s", self.top / ("s" * 200)
        short.mkdir()
        self.deep(short)
        short.rename(long)
        with mock.patch.object(fence.time, "sleep", _gives(None)):
            self.assertFalse(fence._remove_tree(long))
        long.rename(short)  # so that the end of the test can remove it

    def unopened(self, name, turn):
        """The call whose ``name`` (what opens a pipe) fails the ``turn``-th time, with what
        was given to it that time."""
        real, given = open if name == "open" else msvcrt.open_osfhandle, []

        def opened(what, *args, **kwargs):
            if name == "open" and type(what) is not int:
                return real(what, *args, **kwargs)
            given.append(what)
            if len(given) == turn:
                raise OSError(24, "too many open files")
            return real(what, *args, **kwargs)

        patch = (mock.patch.object(fence, "open", opened, create=True) if name == "open"
                 else mock.patch.object(msvcrt, "open_osfhandle", opened))
        with self.without_step(), patch, \
                mock.patch.object(fence._k32, "ResumeThread",
                                  side_effect=AssertionError("it was started")):
            detail = self.refused("sandbox_missing", self.go, "")
        self.assertEqual(self.left(), [])
        self.assertEqual(len(given), turn)
        return detail, given[-1]

    def test_pipe_that_cannot_open_is_a_named_failure(self):
        for name in ("open_osfhandle", "open"):
            for turn in (1, 2):
                with self.subTest(name=name, turn=turn):
                    self.assertEqual(self.unopened(name, turn)[0],
                                     "open an output pipe (OSError)")

    def test_neg_a_pipe_that_cannot_open_is_closed_once(self):
        closed, close = [], os.close
        with mock.patch.object(fence.os, "close",
                               lambda number: (closed.append(number), close(number))):
            _, number = self.unopened("open", 1)
        self.assertEqual(closed.count(number), 1)

    def test_neg_a_pipe_closed_by_the_failed_open_keeps_the_first_failure(self):
        closed = []

        def opened(what, *args, **kwargs):
            if type(what) is not int:
                return open(what, *args, **kwargs)
            os.close(what)  # so the close of the fence fails with a plain OSError
            closed.append(what)
            raise PermissionError(13, "refused")

        with self.without_step(), mock.patch.object(fence, "open", opened, create=True), \
                mock.patch.object(fence._k32, "ResumeThread",
                                  side_effect=AssertionError("it was started")):
            self.assertEqual(self.refused("sandbox_missing", self.go, ""),
                             "open an output pipe (PermissionError)")
        self.assertEqual(len(closed), 1)
        self.assertEqual(self.left(), [])

    def test_neg_a_pipe_given_to_a_number_is_no_longer_ours(self):
        with fence._pipes() as (_child, ours):
            stream = fence._open_pipe(ours, 1)
            kept, ours[1] = ours[1], None  # a handle kept here would be closed twice
            stream.close()
        self.assertIsNone(kept)

    def test_long_argument_is_quoted_in_linear_time(self):
        # Quadratic work on this length takes hours; ``beside`` gives up long before.
        code = ("from jarvis import check_sandbox as fence\n"
                "row = '\\\\' * 1_000_000\n"
                "for text, quoted in ((row + 'a', row + 'a'), (row, row * 2),\n"
                "                     (row + '\"', row * 2 + '\\\\\"')):\n"
                "    assert fence._command_line((text,)) == '\"' + quoted + '\"'\n")
        self.assertEqual(self.beside("quote", "-c", code, cwd=_REPO).returncode, 0)
