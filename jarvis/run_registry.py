"""SVCCTL3: the identity registry of JARVIS processes - <realpath(root)>/build/run/<kind>.json.

service_host, watch, launch and shell (WINCLOSE2: the shown window) each register once at start: their
pid and process creation time (a Windows FILETIME), so scripts/jarvis_ctl.py ends a process only while
both still match through one handle. Closed schema 1, exactly {"schema": 1, "kind": <kind>, "pid": <int>, "create_time": <int>,
"root": <realpath(root)>}; anything else is INVALID and read_all refuses the whole directory. A record
is never deleted: the next register of its kind overwrites it (tmp in build/run, then os.replace).
Stdlib only (ctypes), no network; no public function raises (a typed Refused instead).
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass

SCHEMA = 1
KINDS = ("watch", "service_host", "launch", "shell")
KEYS = frozenset(("schema", "kind", "pid", "create_time", "root"))
CAP = 4096  # bytes of one record file read at most
PID_MIN = 8  # 0 Idle, 4 System: never a JARVIS process
PID_MAX = 0xFFFFFFFF  # a pid is a DWORD
FILETIME_MAX = 0xFFFFFFFFFFFFFFFF
BOM = b"\xef\xbb\xbf"


def random_id() -> str:
    """32 hex characters, new at every call.

    Its one purpose is a name nobody can guess (the face window's pipe, WINTRAY2); it is no way round an import guard.
    """
    return uuid.uuid4().hex


@dataclass(frozen=True)
class Refused:
    reason: str
    file: str = ""


@dataclass(frozen=True)
class Ok:
    path: str = ""


@dataclass(frozen=True)
class Record:
    kind: str
    pid: int
    create_time: int
    root: str


@dataclass(frozen=True)
class Records:
    records: tuple = ()


def _real(root):
    try:
        return os.path.realpath(os.fspath(root))
    except (TypeError, ValueError, OSError):  # not a path, or a NUL in it
        return None


class _Duplicate(ValueError):
    pass


def _pairs(pairs):
    body = dict(pairs)
    if len(body) != len(pairs):
        raise _Duplicate
    return body


def _check(body, stem, real):
    """The reason body is not a valid record of file <stem>.json under real; None when it is."""
    if type(body) is not dict:
        return "not an object"
    if set(body) != KEYS:
        return "keys"
    if type(body["schema"]) is not int or body["schema"] != SCHEMA:
        return "schema"
    if type(body["kind"]) is not str or body["kind"] not in KINDS:
        return "kind"
    if body["kind"] != stem:
        return "kind/stem"
    if type(body["pid"]) is not int or not PID_MIN <= body["pid"] <= PID_MAX:
        return "pid"
    if type(body["create_time"]) is not int or not 0 < body["create_time"] <= FILETIME_MAX:
        return "create_time"
    if type(body["root"]) is not str or body["root"] != real:
        return "root"
    return None


def parse(name, raw, root):
    """One record file (its name and raw bytes) of root -> Record | Refused(reason, name)."""
    if type(name) is not str or not name.endswith(".json") or type(raw) is not bytes:
        return Refused("type", str(name))
    real = _real(root)
    if real is None:
        return Refused("root", name)
    if len(raw) > CAP:
        return Refused("too large", name)
    if raw.startswith(BOM):
        return Refused("bom", name)
    try:
        text = raw.decode("utf-8")  # strict: a lone surrogate or a stray byte is refused
    except UnicodeDecodeError:
        return Refused("not utf-8", name)
    try:
        body = json.loads(text, object_pairs_hook=_pairs)
    except _Duplicate:
        return Refused("duplicate key", name)
    except (ValueError, RecursionError):
        return Refused("bad json", name)
    why = _check(body, name[:-len(".json")], real)
    if why:
        return Refused(why, name)
    return Record(body["kind"], body["pid"], body["create_time"], body["root"])


def _own_create_time():
    """This process's creation time as a FILETIME int (GetProcessTimes); None when unavailable."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # private: argtypes never leak to others
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k32.GetProcessTimes.restype = wintypes.BOOL
        ft = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(k32.GetCurrentProcess(), *(ctypes.byref(f) for f in ft)):
            return None
        return (ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime
    except Exception:  # not Windows, or no kernel32
        return None


def has_console_window():
    """NOWINDOW1: True when this process has a console window (GetConsoleWindow != 0); False when it has
    none (pythonw) or the probe fails, so a child of it then runs hidden. Never raises."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # private: argtypes never leak to others
        k32.GetConsoleWindow.argtypes = []
        k32.GetConsoleWindow.restype = wintypes.HWND
        return bool(k32.GetConsoleWindow())
    except Exception:  # not Windows, or no kernel32
        return False


def register(root, kind, *, pid=None, create_time=None, fs=None):
    """Write this process's <kind>.json under root -> Ok(path) | Refused; never raises, never deletes."""
    try:
        return _register(root, kind, os.getpid() if pid is None else pid,
                         _own_create_time() if create_time is None else create_time, fs or os)
    except Exception as exc:
        return Refused(f"unexpected: {type(exc).__name__}")


def _register(root, kind, pid, create_time, fs):
    real = _real(root)
    if real is None:
        return Refused("root")
    if type(kind) is not str or kind not in KINDS:
        return Refused("kind")
    name = kind + ".json"
    body = {"schema": SCHEMA, "kind": kind, "pid": pid, "create_time": create_time, "root": real}
    why = _check(body, kind, real)
    if why:
        return Refused(why, name)
    data = json.dumps(body).encode("utf-8")
    if len(data) > CAP:
        return Refused("too large", name)
    folder = os.path.join(real, "build", "run")
    path = os.path.join(folder, name)
    tmp = os.path.join(folder, f"{name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")  # never *.json
    try:
        fs.makedirs(folder, exist_ok=True)
        with open(tmp, "wb") as out:
            out.write(data)
        fs.replace(tmp, path)
    except Exception as exc:
        try:
            fs.remove(tmp)
        except Exception:  # nosec B110 - the tmp file was never created
            pass
        return Refused(f"write: {type(exc).__name__}", name)
    return Ok(path)


def read_all(root):
    """Every *.json record in <realpath(root)>/build/run (not recursive) -> Records | Refused(reason, file).

    One invalid record refuses them all; a missing build/run is an empty Records. Never raises."""
    try:
        return _read_all(root)
    except Exception as exc:
        return Refused(f"unexpected: {type(exc).__name__}")


def _read_all(root):
    real = _real(root)
    if real is None:
        return Refused("root")
    folder = os.path.join(real, "build", "run")
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return Records(())
    except OSError as exc:
        return Refused(f"list: {type(exc).__name__}")
    out = []
    for name in names:
        path = os.path.join(folder, name)
        if not name.endswith(".json") or not os.path.isfile(path):
            continue
        try:
            with open(path, "rb") as src:
                raw = src.read(CAP + 1)
        except OSError as exc:
            return Refused(f"read: {type(exc).__name__}", name)
        got = parse(name, raw, real)
        if type(got) is Refused:
            return got
        out.append(got)
    return Records(tuple(out))
