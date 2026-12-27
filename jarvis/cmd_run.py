"""Bounded command runner for the job process (CMDRUN1; pure, not wired yet).

Runs ONE already-classified command and returns a typed ``Result``; ``run``
never raises. The caller passes only commands CMDGUARD1 cleared: this module
does not decide forbidden/card, it only keeps the run inside its limits:

  - ``shell=False``, the exe an absolute path under the system folder the OS
    reports (GetSystemDirectoryW; the environment is not trusted, a missing exe
    is refused ``no_system_exe``): PowerShell gets the list
    argv ``[powershell, -NoProfile, -NonInteractive, -Command, text]`` (its
    parser undoes the list quoting); cmd gets ONE raw line
    ``"<cmd.exe>" /d /v:off /s /c "<text>"`` so the text reaches cmd verbatim (/s
    strips only the outer quotes, /d skips the AutoRun registry command, /v:off
    keeps !VAR! literal); cmd text with
    CR or LF, or a cmd line over 8191 UTF-16 units, is refused ``bad_command``;
  - the cwd is ``workdir``, an existing absolute local folder (never UNC or a
    device path, which is refused before the file system is asked);
  - the timeout is clamped to 1..600 s and each output stream to 1 MiB, with
    ``truncated`` set when a stream was cut;
  - the child starts suspended inside a kill-on-close job (``owned_process``)
    and is resumed only once the job holds it; any failure or error before the
    resume kills it unresumed; the tree is killed when the run ends, on a
    timeout and on any error;
  - never elevates: a command naming runas (``runas``, ``-Verb RunAs``) is not
    started, ``refused_reason="needs_admin"`` (the caller still holds the text
    to show Salih); an access-denied / elevation-required exit gets the same
    reason with its output kept;
  - each output stream is decoded on its own and as a whole: strict UTF-8, else
    the OEM code page of this computer (``dir``, ``net`` and ``ipconfig`` write
    in it) if no letter in the stream is valid UTF-8 beyond ASCII and the page
    gives only Turkish letters beyond ASCII (so an ANSI file, box lines or another
    language are not read in it), else UTF-8 with replacement marks;
    ``decoded_as`` says which. ``marked`` keeps the UTF-8
    reading with replacement marks of all the bytes where the text differs from
    it. Nothing here hides a secret. Each reading can miss one the other shows (an
    OEM letter glued to a key, a password word only the OEM page spells), so a
    screen runs its redactor on the text and on ``marked``: a hit in ``marked``
    means the text is not shown, a hit in the text means ``marked`` is not shown.
"""

from __future__ import annotations

import codecs
import contextlib
import ctypes
import os
import re
import subprocess  # nosec B404 - shell=False, absolute System32 exe, inside a kill-on-close job
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any

from jarvis import owned_process

__all__ = ["MAX_COMMAND_BYTES", "MAX_OUT_CAP", "MAX_TIMEOUT_S", "Result", "run", "spawn_owned"]

MAX_COMMAND_BYTES = 8 * 1024
MAX_OUT_CAP = 1 << 20
MAX_TIMEOUT_S = 600
#: After the timeout, how long the pipes may take to reach EOF once the tree is killed.
_GRACE_S = 30.0
_CHUNK = 1 << 16
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SHELLS = ("powershell", "cmd")
#: cmd.exe refuses a longer command line ("The command line is too long."), counted in UTF-16 units.
_CMD_MAX_LINE = 8191
_MAX_PATH = 260
#: ERROR_ACCESS_DENIED and ERROR_ELEVATION_REQUIRED as a process exit code.
_ADMIN_EXITS = (5, 740)
#: PowerShell backtick and cmd caret escapes vanish before the shell reads the word.
_ESCAPES = str.maketrans("", "", "`^")
_RUNAS = re.compile(r"\brunas\b", re.IGNORECASE)
# shortcut: English/Turkish wording plus the .NET name only; another locale still has exit 5/740, extend when seen.
_DENIED = re.compile(r"UnauthorizedAccessException|requires elevation|Access is denied|Erişim engellendi",
                     re.IGNORECASE)
#: The only characters beyond ASCII an OEM reading may hold to be shown.
_TURKISH = frozenset("çğıöşüÇĞİÖŞÜ")


@dataclass(frozen=True, slots=True)
class Result:
    #: ``None`` when nothing ran to an exit (refused, or killed on timeout).
    exit_code: int | None
    stdout: str
    stderr: str
    truncated: bool
    timed_out: bool
    #: ``None`` when the command ran; otherwise a stable code (``needs_admin``, ``bad_command``, ...).
    refused_reason: str | None
    #: How stdout and stderr were read: ``utf-8``, ``oem``, or ``replaced`` (UTF-8 with replacement marks).
    decoded_as: tuple[str, str] = ("utf-8", "utf-8")
    #: For stdout and stderr: the UTF-8 reading with replacement marks of every byte kept, a dropped cut tail
    #: included; "" when the text is that reading. Redact both before showing either (module docstring).
    marked: tuple[str, str] = ("", "")


class _Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _refused(code: str) -> Result:
    return Result(None, "", "", False, False, code)


def _os_system_dir() -> tuple[int, str]:
    buf = ctypes.create_unicode_buffer(_MAX_PATH)
    return ctypes.WinDLL("kernel32").GetSystemDirectoryW(buf, _MAX_PATH), buf.value


def _system_exe(*parts: str) -> PureWindowsPath:
    """An exe under the folder the OS reports; the SystemRoot environment variable is not trusted."""
    size, folder = _os_system_dir()
    root = PureWindowsPath(folder)
    if not 0 < size < _MAX_PATH or not root.is_absolute() or root.drive.startswith("\\"):
        raise _Refused("no_system_dir")
    exe = root.joinpath(*parts)
    if not os.path.isfile(exe):
        raise _Refused("no_system_exe")
    return exe


def _argv(shell_kind: str, text: str) -> list[str] | str:
    if shell_kind == "powershell":
        exe = _system_exe("WindowsPowerShell", "v1.0", "powershell.exe")
        return [str(exe), "-NoProfile", "-NonInteractive", "-Command", text]
    if "\r" in text or "\n" in text:
        raise _Refused("bad_command")  # cmd runs only the first line and drops CR: not verbatim
    # Raw line, not a list: cmd does not undo list2cmdline's backslash-quote escapes.
    # /v:off: a DelayedExpansion registry default must not expand !VAR! in the text.
    line = f'"{_system_exe("cmd.exe")}" /d /v:off /s /c "{text}"'
    if len(line.encode("utf-16-le")) // 2 > _CMD_MAX_LINE:
        raise _Refused("bad_command")  # over cmd's 8191-unit command line
    return line


def _input_refusal(command_text: Any, shell_kind: Any, workdir: Any) -> str | None:
    if type(command_text) is not str or "\x00" in command_text:
        return "bad_command"
    try:
        if len(command_text.encode("utf-8")) > MAX_COMMAND_BYTES:
            return "bad_command"
    except UnicodeEncodeError:  # a lone surrogate has no byte length to bound
        return "bad_command"
    if type(shell_kind) is not str or shell_kind not in _SHELLS:
        return "bad_shell"
    if type(workdir) is not str or "\x00" in workdir:
        return "bad_workdir"
    pure = PureWindowsPath(workdir)
    # UNC and \\?\ / \\.\ are refused before isdir, which would otherwise reach the network.
    if pure.drive.startswith("\\") or not pure.is_absolute() or not os.path.isdir(workdir):
        return "bad_workdir"
    return None


def _number(value: Any) -> bool:
    return type(value) in (int, float) and value == value  # bool and NaN are not numbers here


def _limits(timeout_s: Any, max_timeout_s: Any, out_cap: Any) -> tuple[float, int] | None:
    if not (_number(timeout_s) and _number(max_timeout_s) and type(out_cap) is int):
        return None
    ceiling = min(max(max_timeout_s, 1), MAX_TIMEOUT_S)
    return min(max(timeout_s, 1), ceiling), min(max(out_cap, 0), MAX_OUT_CAP)


@dataclass
class _Sink:
    """What one reader took from its pipe, and how the taking ended."""

    data: bytearray = field(default_factory=bytearray)
    cut: bool = False  # output is missing: over the cap, a broken pipe, or a reader that never finished
    ended: bool = False  # the reader saw the end of the stream
    killed: bool = False  # the timeout kill came while the stream was still open


def _drain(stream: Any, cap: int, sink: _Sink) -> None:
    # Keep reading past the cap so the child never blocks on a full pipe.
    try:
        while chunk := stream.read(_CHUNK):
            room = cap - len(sink.data)
            if len(chunk) > room:
                sink.cut = True
            sink.data += chunk[:max(room, 0)]
        sink.ended = True
    except Exception:  # noqa: BLE001 - a broken pipe ends the read; the output is then incomplete
        sink.cut = True


def _oem_code_page() -> int:
    return ctypes.WinDLL("kernel32").GetOEMCP()


def _oem(data: bytes) -> str:
    """``data`` in the OEM code page, a byte the page does not define marked; "" when there is no such page."""
    with contextlib.suppress(Exception):  # page unknown to Python, or no Windows API
        return data.decode(f"cp{_oem_code_page()}", "replace")
    return ""


def _decode(data: bytes, cut: bool) -> tuple[str, str]:
    """The text of one whole stream and the way it was read; never raises.

    ``cut``: the stream may end inside a letter, so a tail (at most 3 bytes) that more bytes could still
    complete is dropped if the rest is UTF-8. Any other broken byte is marked or read in the OEM page.
    """
    # An OEM page gives a letter to nearly every byte: binary or UTF-16 output would pass as text.
    binary = b"\x00" in data or data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    # The incremental decoder also waits after ED A0..BF, half a surrogate that no byte can complete.
    surrogate = data[-2:-1] == b"\xed" and data[-1] >= 0xA0
    with contextlib.suppress(UnicodeDecodeError):
        final = not cut or binary or surrogate
        return codecs.getincrementaldecoder("utf-8")().decode(data, final=final), "utf-8"
    # One valid UTF-8 letter beyond ASCII makes it a UTF-8 stream with a broken byte: the OEM page would
    # misread every such letter, and a word the redactor or _DENIED looks for would no longer match.
    if not binary and data.decode("utf-8", "ignore").isascii():
        # A stream written in another page would show a secret in letters no redactor knows: closed list.
        oem = _oem(data)
        if oem and all(char.isascii() or char in _TURKISH for char in set(oem)):
            return oem, "oem"
    return data.decode("utf-8", "replace"), "replaced"


def _marked(data: bytes, text: str) -> str:
    """The UTF-8 reading with replacement marks of ``data``, or "" when ``text`` already is that reading."""
    reading = data.decode("utf-8", "replace")
    return "" if reading == text else reading


class _OwnedChild:
    """A Popen inside a kill-on-close job; ``kill_tree`` ends the job, grandchildren included."""

    def __init__(self, popen: subprocess.Popen, job: int) -> None:
        self.popen, self.job = popen, job
        self.stdout, self.stderr = popen.stdout, popen.stderr

    def wait(self, timeout: float) -> int:
        return self.popen.wait(timeout=timeout)

    def kill_tree(self) -> None:
        if self.job:
            k32 = owned_process._kernel32
            k32.TerminateJobObject(ctypes.c_void_p(self.job), 1)
            k32.CloseHandle(ctypes.c_void_p(self.job))
            self.job = 0


def _resume(handle: int) -> bool:
    from ctypes import wintypes

    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    ntdll.NtResumeProcess.restype = wintypes.LONG
    return ntdll.NtResumeProcess(wintypes.HANDLE(handle)) == 0


def _spawn_owned(argv: list[str] | str, cwd: str, env: dict[str, str] | None = None,
                 memory: int | None = None) -> _OwnedChild:
    """Start ``argv`` suspended, put it in a kill-on-close job, verify, resume (``env`` None inherits).

    ``memory`` caps the bytes of each process of the job, from before the first one runs.

    ``owned_process.launch_owned`` cannot set cwd or pipes, so its ordering is
    mirrored with its own primitives, as ``work_checks`` and ``brain_runtime`` do.
    """
    if not owned_process.ownership_is_available():
        raise _Refused("ownership_unavailable")
    from ctypes import wintypes

    k32 = owned_process._kernel32
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise _Refused("ownership_failed")
    limits = owned_process._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = owned_process._JOB_KILL_ON_CLOSE
    if memory is not None:
        limits.BasicLimitInformation.LimitFlags |= 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
        limits.ProcessMemoryLimit = memory
    if not k32.SetInformationJobObject(wintypes.HANDLE(job), owned_process._JOB_EXTENDED_LIMIT,
                                       ctypes.byref(limits), ctypes.sizeof(limits)):
        k32.CloseHandle(wintypes.HANDLE(job))
        raise _Refused("ownership_failed")
    try:
        popen = subprocess.Popen(  # nosec B603 - absolute System32 exe (list, or cmd's raw line), no shell
            argv, shell=False, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=owned_process._CREATE_SUSPENDED | _NO_WINDOW,
        )
    except Exception as exc:
        k32.CloseHandle(wintypes.HANDLE(job))
        raise _Refused("spawn_failed") from exc
    try:
        handle = int(popen._handle)  # type: ignore[attr-defined]
        # Containment view only; never .close()d, Popen owns the process handle.
        owned = owned_process.OwnedProcess(pid=popen.pid, job=int(job), process=handle)
        ok = (owned_process._assign_to_job(int(job), handle) and owned.contained()
              and not owned.job_is_inheritable() and _resume(handle))
    except Exception:  # noqa: BLE001 - any fault before the resume leaves an unverified child
        ok = False
    except BaseException:  # KeyboardInterrupt and kin: kill the unverified child, then re-raise
        _discard(popen, k32, job)
        raise
    if not ok:
        _discard(popen, k32, job)
        raise _Refused("ownership_failed")  # unverified child: killed, never resumed
    return _OwnedChild(popen, int(job))


def spawn_owned(argv: list[str], cwd: str, *, memory: int | None = None) -> Any:
    """Typed-argv entry to the job-object spawn: the owned child, or a refusal code str when nothing ran.

    Any other exception means the outcome is unknown; the caller must not retry it (K95).
    """
    if type(argv) is not list or not argv or not all(type(a) is str for a in argv):
        return "bad_argv"  # a str would take the raw cmd-line path; only a list reaches here
    if memory is not None and (type(memory) is not int or not 0 < memory < 1 << 63):
        return "bad_memory"  # ctypes would cut an odd number to another cap
    try:
        return _spawn_owned(argv, cwd) if memory is None else _spawn_owned(argv, cwd, memory=memory)
    except _Refused as exc:
        return exc.code


def _discard(popen: subprocess.Popen, k32: Any, job: int) -> None:
    from ctypes import wintypes

    # Each step on its own: a failing kill must not keep the job open or the pipes unread.
    with contextlib.suppress(Exception):
        popen.kill()
    with contextlib.suppress(Exception):
        k32.CloseHandle(wintypes.HANDLE(job))
    with contextlib.suppress(Exception):
        popen.communicate(timeout=_GRACE_S)


def _run(command_text: Any, shell_kind: Any, workdir: Any, timeout_s: Any, max_timeout_s: Any,
         out_cap: Any, spawn: Callable[..., Any], clock: Callable[[], float], env: Any = None) -> Result:
    if isinstance(workdir, os.PathLike):
        workdir = os.fspath(workdir)
    refusal = _input_refusal(command_text, shell_kind, workdir)
    if refusal is not None:
        return _refused(refusal)
    if env is not None:
        if type(env) is not dict:
            return _refused("bad_env")
        env = dict(env)  # one snapshot: a caller mutating its dict later cannot change what was validated
        if not all(type(k) is str and type(v) is str and k and "=" not in k and "\x00" not in k + v
                   for k, v in env.items()):
            return _refused("bad_env")  # CreateProcess would reject these names/values
    limits = _limits(timeout_s, max_timeout_s, out_cap)
    if limits is None:
        return _refused("bad_limit")
    timeout, cap = limits
    if _RUNAS.search(command_text.translate(_ESCAPES)):
        return _refused("needs_admin")
    argv = _argv(shell_kind, command_text)  # may refuse bad_command; nothing is spawned then
    deadline = clock() + timeout + _GRACE_S
    child = spawn(argv, workdir) if env is None else spawn(argv, workdir, env=env)
    out, err = _Sink(), _Sink()
    readers = [threading.Thread(target=_drain, args=(stream, cap, sink), daemon=True)
               for stream, sink in ((child.stdout, out), (child.stderr, err))]
    exit_code, timed_out = None, False
    try:
        for reader in readers:
            reader.start()
        exit_code = child.wait(timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        for sink in (out, err):  # before the kill, which ends every stream still open
            sink.killed = not sink.ended
    finally:
        child.kill_tree()  # always: a grandchild still holding a pipe goes with the tree
    for reader, sink in zip(readers, (out, err), strict=True):
        if reader.ident is not None:
            reader.join(max(0.0, deadline - clock()))
        if reader.is_alive():
            sink.cut = True
    # A timeout kill can also end the output inside a letter, but only of a stream that was still open.
    out_data, err_data = bytes(out.data), bytes(err.data)  # one copy for both readings: a live reader may still add
    stdout, out_way = _decode(out_data, out.cut or out.killed)
    stderr, err_way = _decode(err_data, err.cut or err.killed)
    # Whatever is shown, look for the phrase in both readings: a double-byte OEM page can take its first letter into
    # a broken byte, and the Turkish wording beside a box line is spelled only in the OEM reading.
    marked = _marked(out_data, stdout), _marked(err_data, stderr)
    said = "\n".join((stderr, marked[1], "" if err_way == "utf-8" else _oem(err_data)))
    denied = not timed_out and exit_code != 0 and (exit_code in _ADMIN_EXITS or bool(_DENIED.search(said)))
    return Result(exit_code, stdout, stderr, out.cut or err.cut, timed_out,
                  "needs_admin" if denied else None, (out_way, err_way), marked)


def run(command_text: Any, shell_kind: Any, workdir: Any, timeout_s: Any = 120, max_timeout_s: Any = MAX_TIMEOUT_S,
        out_cap: Any = MAX_OUT_CAP, *, spawn: Callable[..., Any] = _spawn_owned,
        clock: Callable[[], float] = time.monotonic, env: Any = None) -> Result:
    """Run one command; every failure is a ``Result`` with ``refused_reason``, never an exception.

    ``env``: None inherits the parent environment (``spawn(argv, cwd)``); a dict of str to str is the
    child's whole environment (``spawn(argv, cwd, env=env)``); anything else is refused ``bad_env``.

    The caller passes only commands CMDGUARD1 cleared; CMDRUN1 does not decide forbidden/card.
    ``command_text``: a str of at most 8 KiB (UTF-8) with no NUL; ``shell_kind``: "powershell" or
    "cmd"; ``workdir``: an existing absolute local folder. Anything else is refused and never spawned.
    ``spawn(argv, cwd)`` and ``clock`` are injected by tests only; ``argv`` is a list for PowerShell
    and one raw command line str for cmd.
    """
    try:
        return _run(command_text, shell_kind, workdir, timeout_s, max_timeout_s, out_cap, spawn, clock, env)
    except _Refused as exc:
        return _refused(exc.code)
    except Exception:  # noqa: BLE001 - never raises: any fault is a typed refusal
        return _refused("failed")
