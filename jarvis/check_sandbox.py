"""A Windows fence for the checks of a program that a model wrote (AC2LIVECHECKS2).

``run(argv, copy, runtime, limits)`` starts one process tree that reaches nobody
and that nobody reaches. The tree reads only a copy of the program and a copy of
the Python runtime, and writes only the program copy and a temp folder. All of
these are made for the call, inside one folder under ``limits.work_root``, and
are gone after it. What the parts do:

* an AppContainer token without a registered profile and without a capability:
  no network in either direction, no file whose rights do not name the container;
* a private desktop, so no window or message of another program is in reach. The
  logon session is switched off in the token: with it a container can open the
  desktop of the operator and read the screen (measured);
* a kill-on-close job with every UI limit: the whole tree ends with the call or
  with the parent, and the clipboard can be neither read nor filled;
* every first process starts suspended and is resumed only when token, job, desktop
  and folder rights were read back and are what was asked for. Otherwise the call
  is refused with ``sandbox_missing`` and nothing has run. When the program has run
  and the end of its tree could not be verified, that is a ``FenceBroken``;
* Windows, not the caller, chooses the desktop of a process, and on GitHub's runner it
  took "Default" although the private one was handed on (why is not known). So a start
  step of our own runs first, started in the same way as the check but in the folder of
  the runtime, and says on which desktop it stands. Without the right answer the call is
  refused with ``desktop_not_taken`` and no line of the program has run. The check cannot
  forge the answer: it starts only after the step has ended, nobody in the container can
  write the runtime or the code of the step, and the step finds no file of the program.
  That the check itself stands there is concluded from the same start, not read back.

The runtime copy carries a ``sitecustomize`` that makes ``os.mkdir`` with mode
0o700 use the normal mode. That mode writes rights that name only the user, and
the container would lock itself out of its own ``tempfile`` folders. A child that
is started with ``-S`` does not get the hook and fails there; that is a failed
test of the written program and no hole. The same holds for a grandchild that is
started without the inherited handles (``close_fds=True``, the default of
``subprocess``) and needs user32, as ``ctypes`` does: it finds no desktop.

OPEN, known and not closed here:

* the tree can read HKEY_CURRENT_USER (it cannot write it);
* it can list the Windows folder and Program Files, and read files there that
  Windows itself opens to every app container;
* it can open the clipboard of the operator, and so empty it; the limits of the job
  only stop reading and filling. A window station of its own would have to be
  switched on for the whole process of the caller;
* it can create sockets and ``\\\\.\\pipe\\LOCAL\\`` pipes and talk to itself;
* there is no cap on memory, on the number of processes or on what it writes into
  its own folders; only the time limit ends it;
* the two Windows services that keep a container off the network are checked, but
  not whether the firewall is switched on for each profile; what a container
  reaches with a firewall that is off was not measured;
* name lookup and addresses outside this PC were not measured.

Nothing calls this module yet. Whether the fence is enough to run checks while
nobody sits at the PC is not decided here.
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from jarvis import owned_process
from jarvis.trusted_exec import NO_CONSOLE_WINDOW, _canonical, _inside

__all__ = ["FenceBroken", "FenceRefused", "FenceResult", "Limits", "run"]

_IS_WINDOWS = sys.platform == "win32"

_PREFIX = "jarvis-fence-"
_MARK_NAME = re.compile(rf"{_PREFIX}([0-9a-f]{{32}})\.mark")
_MARK_TEXT = "jarvis check fence, folder of one call: "

#: The start step: it prints the name of the desktop of its own thread, or nothing.
_STEP = """import ctypes
user32 = ctypes.WinDLL('user32')
user32.GetThreadDesktop.restype = ctypes.c_void_p
desktop = user32.GetThreadDesktop(ctypes.WinDLL('kernel32').GetCurrentThreadId())
name = ctypes.create_unicode_buffer(256)
if user32.GetUserObjectInformationW(ctypes.c_void_p(desktop), 2, name, 512, None):
    print(name.value, end='')
"""
#: The time of the step, on the clock of the call and beside the time of the check.
_STEP_TIMEOUT_S = 120.0

_CHUNK = 1 << 16
_MAX_TIMEOUT_S = 24 * 3600
_MAX_OUTPUT = 1 << 26
_MAX_COPY = 1 << 32
#: What every file and folder costs of the copy budget besides its bytes, so
#: that a million empty files do not pass as nothing.
_ENTRY_COST = 4096
#: Parts of a Python installation that a check does not need.
_RUNTIME_SKIP = frozenset({
    "site-packages", "test", "idlelib", "tkinter", "turtledemo", "ensurepip",
    "__pycache__", "sitecustomize.py", "usercustomize.py",
})
#: A path on a drive letter, without the name of a stream.
_DRIVE_PATH = re.compile(r"[A-Za-z]:\\[^:]*")
_RUNTIME_TOP = re.compile(r"python(3|3\d+)?\.(exe|dll)|vcruntime\d+(_\d+)?\.dll", re.IGNORECASE)

_HOOK = '''"""Put here by the check fence: see jarvis/check_sandbox.py."""
import os

_mkdir = os.mkdir


def mkdir(path, mode=0o777, *, dir_fd=None):
    return _mkdir(path, 0o777 if mode == 0o700 else mode, dir_fd=dir_fd)


os.mkdir = mkdir
'''


class FenceRefused(Exception):
    """The call was refused and nothing of the program ran. ``code`` says why."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class FenceBroken(Exception):
    """The program ran, but it could not be verified that nothing of its tree lives any
    more. ``result`` is what was seen of the run and is never a passed check."""

    def __init__(self, detail: str, result: FenceResult) -> None:
        super().__init__(detail)
        self.detail = detail
        self.result = result


@dataclass(frozen=True, slots=True)
class Limits:
    """``work_root`` is an existing folder in which the call makes its own one."""

    work_root: Any
    timeout_s: float = 900.0
    output_cap: int = 1 << 20
    copy_cap: int = 1 << 28


@dataclass(frozen=True, slots=True)
class FenceResult:
    """``exit_code`` is None when the fence ended the tree and the check did not end by
    itself: that is never a passed check. ``cleaned`` is False when the folder of the
    call or its mark could not be removed; the next call in the same work root tries again.

    ``start_note`` is the one line with which the start code of Python may open stderr when
    it cannot resolve the path of the call's own python.exe; ``start_note + stderr`` is what
    was written. A program can write that line itself, so it says nothing about the check."""

    argv: tuple[str, ...]
    exit_code: int | None
    duration_s: float
    stdout: str
    stderr: str
    start_note: str
    truncated: bool
    timed_out: bool
    cleaned: bool


# --- what the caller gives -------------------------------------------------------


def _checked_argv(argv: Any) -> tuple[str, ...]:
    # One copy, checked and used: the caller may change its list at any time.
    argv = tuple(argv) if isinstance(argv, (list, tuple)) else ()
    if not argv or any(type(a) is not str for a in argv):
        raise FenceRefused("argv", "a check is a list of strings")
    if argv[0] != "python":
        raise FenceRefused("argv", "the fence starts only 'python', the copy of the runtime")
    if any("\0" in a for a in argv):
        raise FenceRefused("argv", "an argument holds a NUL")
    return argv


def _check_limits(limits: Any) -> None:
    if type(limits) is not Limits:
        raise FenceRefused("limits", "not a Limits")
    if type(limits.timeout_s) not in (int, float) or not 0 < limits.timeout_s <= _MAX_TIMEOUT_S:
        raise FenceRefused("limits", "timeout_s")
    if type(limits.output_cap) is not int or not 0 < limits.output_cap <= _MAX_OUTPUT:
        raise FenceRefused("limits", "output_cap")
    if type(limits.copy_cap) is not int or not 0 < limits.copy_cap <= _MAX_COPY:
        raise FenceRefused("limits", "copy_cap")


def _folder(value: Any, code: str) -> Path:
    """An existing local folder by its real path (links, junctions, subst resolved)."""
    if not isinstance(value, (str, Path)) or not Path(value).is_absolute():
        raise FenceRefused(code, "not an absolute path")
    real = _canonical(value)
    if real is None or not real.is_dir():
        raise FenceRefused(code, "not an existing folder")
    if str(real).startswith("\\\\"):
        raise FenceRefused(code, "a network or device path")
    return real


def _work_root(value: Any, sources: Sequence[Path]) -> Path:
    root = _folder(value, "work_root")
    if Path(value).parent == Path(value) or root.parent == root:
        raise FenceRefused("work_root", "the root of a drive")
    if any(_inside(root, source) for source in sources):
        raise FenceRefused("work_root", "inside the program or the runtime")
    return root


# --- copies ----------------------------------------------------------------------


def _long(path: Any) -> str:
    return "\\\\?\\" + str(path)


def _is_link(info: os.stat_result) -> bool:
    return bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _linked_file(source: Path, rel: str) -> Any:
    """The plain file of the tree ``source`` that the link ``rel`` in it points to, open for
    reading. The link is read once; all else is asked of the open file itself, so nothing
    can be exchanged between the check and the copy. A folder on the way may be a link; the
    file it ends at must still lie in the tree."""
    import msvcrt

    try:
        text = os.readlink(_long(source / rel))
    except (OSError, ValueError) as exc:  # ValueError: a reparse point that is no link
        raise FenceRefused("copy_link", rel) from exc
    if _DRIVE_PATH.fullmatch(plain := text.removeprefix("\\\\?\\")):
        text = plain
    path = os.path.normpath(os.path.join(source / rel, "..", text))
    if _DRIVE_PATH.fullmatch(path) is None:  # before the open: no network, no device
        raise FenceRefused("copy_link", rel)
    # Without backup semantics no folder opens; a second link opens as itself.
    handle = _k32.CreateFileW(_long(path), 0x80000000, 7, None, 3, 0x200000, None)
    if handle in (None, _INVALID):
        raise FenceRefused("copy_link", rel)
    number = None
    try:
        number = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        reader = open(number, "rb")
    except BaseException:
        if number is None:
            _k32.CloseHandle(handle)
        else:
            with suppress(OSError):  # open() can have closed it before it failed
                os.close(number)  # it owns the handle
        raise
    try:
        info = os.fstat(reader.fileno())
        if (not stat.S_ISREG(info.st_mode) or _is_link(info)
                or not _inside(_final_path(handle), source)):
            raise FenceRefused("copy_link", rel)
    except BaseException:
        reader.close()
        raise
    return reader


def _copy_bytes(reader: Any, copy: str, size: int) -> None:
    """Exactly ``size`` bytes, the number the cap has counted, in pieces. What the file
    has grown by is left out; a file that ends early is refused, not run cut off."""
    with open(copy, "xb") as writer:
        while size > 0 and (chunk := reader.read(min(_CHUNK, size))):
            writer.write(chunk)
            size -= len(chunk)
    if size > 0:
        raise FenceRefused("copy_failed", "a file became shorter while it was copied")


def _copy_tree(source: Path, target: Path, cap: int, keep: Callable[[str, str], bool],
               *, hard_links: bool) -> None:
    """Copy plain files and folders into the existing ``target``. A link is refused,
    never followed: it could bring a file into the fence that is not the program's.
    Only the runtime (``hard_links``) may hold hard links, and links to a plain file of
    its own tree, as an installation can; such a link becomes that file's bytes."""
    used = 0

    def count(size: int, rel: str) -> int:
        nonlocal used
        used += _ENTRY_COST + size
        if used > cap:
            raise FenceRefused("copy_too_big", rel)
        return size

    todo = [""]
    while todo:
        folder = todo.pop()
        with os.scandir(_long(source / folder)) as entries:  # not one list: the cap comes first
            for name in (entry.name for entry in entries):
                if not keep(folder, name):
                    continue
                rel = os.path.join(folder, name)
                origin, copy = _long(source / rel), _long(target / rel)
                info = os.lstat(origin)
                if (_is_link(info) or info.st_nlink > 1) and not hard_links:
                    raise FenceRefused("copy_link", rel)
                if _is_link(info):
                    with _linked_file(source, rel) as reader:
                        _copy_bytes(reader, copy, count(os.fstat(reader.fileno()).st_size, rel))
                    continue
                size = count(info.st_size, rel)
                if stat.S_ISDIR(info.st_mode):
                    os.mkdir(copy)
                    todo.append(rel)
                    continue
                with open(origin, "rb") as reader:
                    _copy_bytes(reader, copy, size)


def _keep_runtime(folder: str, name: str) -> bool:
    if not folder:
        return name.casefold() in ("lib", "dlls") or _RUNTIME_TOP.fullmatch(name) is not None
    return name.casefold() not in _RUNTIME_SKIP


def _copy_runtime(source: Path, target: Path, cap: int) -> None:
    for needed in ("python.exe", "Lib/os.py", "Lib/site.py"):
        if not (source / needed).is_file():
            raise FenceRefused("runtime", f"no {needed}: a whole Python installation is needed")
    _copy_tree(source, target, cap, _keep_runtime, hard_links=True)
    (target / "Lib" / "sitecustomize.py").write_text(_HOOK, encoding="utf-8")


# --- Windows ---------------------------------------------------------------------

_JOB_UI_LIMITS_CLASS = 4
#: Handles, reading and writing the clipboard, system parameters, display
#: settings, global atoms, desktop, exit windows: all that Windows offers.
_JOB_UI_ALL = 0xFF
#: What the tree may do with the private desktop: make windows and menus and read and
#: write its own objects, but not switch the screen to it, record input or change its
#: rights.
_DESKTOP_RIGHTS = 0x200C7
_WAIT_TIMEOUT = 0x102
_ACL_INFORMATION = 0x4  # DACL_SECURITY_INFORMATION
_SE_FILE_OBJECT, _SE_WINDOW_OBJECT = 1, 7
_INVALID = ctypes.c_void_p(-1).value

if _IS_WINDOWS:
    from ctypes import wintypes as w

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _kbase = ctypes.WinDLL("kernelbase", use_last_error=True)
    _userenv = ctypes.WinDLL("userenv", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _P, _S, _D, _B = ctypes.c_void_p, w.LPCWSTR, w.DWORD, w.BOOL

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", _D), ("lpSecurityDescriptor", _P), ("bInheritHandle", _B)]

    class _SECURITY_CAPABILITIES(ctypes.Structure):
        _fields_ = [("AppContainerSid", _P), ("Capabilities", _P),
                    ("CapabilityCount", _D), ("Reserved", _D)]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", owned_process._STARTUPINFOW), ("lpAttributeList", _P)]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", _P), ("Attributes", _D)]

    class _ONE_GROUP(ctypes.Structure):
        _fields_ = [("GroupCount", _D), ("Group", _SID_AND_ATTRIBUTES)]

    class _OBJECT_FACTS(ctypes.Structure):
        _fields_ = [("Attributes", _D), ("GrantedAccess", _D), ("Rest", _D * 12)]

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [("Length", ctypes.c_uint16), ("MaximumLength", ctypes.c_uint16), ("Buffer", _P)]

    class _OBJECT_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Length", _D), ("RootDirectory", _P), ("ObjectName", _P), ("Attributes", _D),
                    ("SecurityDescriptor", _P), ("QualityOfService", _P)]

    class _SERVICE_STATUS(ctypes.Structure):
        _fields_ = [(name, _D) for name in (
            "dwServiceType", "dwCurrentState", "dwControlsAccepted", "dwWin32ExitCode",
            "dwServiceSpecificExitCode", "dwCheckPoint", "dwWaitHint")]

    class _BASIC_ACCOUNTING(ctypes.Structure):
        _fields_ = [("Times", ctypes.c_int64 * 4), ("PageFaults", _D), ("TotalProcesses", _D),
                    ("ActiveProcesses", _D), ("TotalTerminated", _D)]

    def _declare(dll: Any, name: str, result: Any, *arguments: Any) -> None:
        function = getattr(dll, name)
        function.restype, function.argtypes = result, arguments

    for _dll, _name, _result, *_arguments in (
        (_k32, "CloseHandle", _B, _P),
        (_k32, "LocalFree", _P, _P),
        (_k32, "GetCurrentProcess", _P),
        (_k32, "DuplicateHandle", _B, _P, _P, _P, _P, _D, _B, _D),
        (_k32, "CreateDirectoryW", _B, _S, _P),
        (_k32, "CreateFileW", _P, _S, _D, _D, _P, _D, _D, _P),
        (_k32, "GetFinalPathNameByHandleW", _D, _P, w.LPWSTR, _D, _D),
        (_k32, "ReadFile", _B, _P, _P, _D, _P, _P),
        (_k32, "WriteFile", _B, _P, _P, _D, _P, _P),
        (_k32, "SetFileInformationByHandle", _B, _P, ctypes.c_int, _P, _D),
        (_k32, "SetFileAttributesW", _B, _S, _D),
        (_k32, "GetSystemDirectoryW", w.UINT, w.LPWSTR, w.UINT),
        (_k32, "CreatePipe", _B, _P, _P, _P, _D),
        (_k32, "SetHandleInformation", _B, _P, _D, _D),
        (_k32, "InitializeProcThreadAttributeList", _B, _P, _D, _D, _P),
        (_k32, "UpdateProcThreadAttribute", _B, _P, _D, ctypes.c_size_t, _P,
         ctypes.c_size_t, _P, _P),
        (_k32, "DeleteProcThreadAttributeList", None, _P),
        (_k32, "CreateJobObjectW", _P, _P, _S),
        (_k32, "SetInformationJobObject", _B, _P, ctypes.c_int, _P, _D),
        (_k32, "QueryInformationJobObject", _B, _P, ctypes.c_int, _P, _D, _P),
        (_k32, "TerminateJobObject", _B, _P, w.UINT),
        (_k32, "TerminateProcess", _B, _P, w.UINT),
        (_k32, "ResumeThread", _D, _P),
        (_k32, "WaitForSingleObject", _D, _P, _D),
        (_k32, "GetExitCodeProcess", _B, _P, _P),
        (_k32, "FlushFileBuffers", _B, _P),
        (_adv, "OpenProcessToken", _B, _P, _D, _P),
        (_adv, "GetTokenInformation", _B, _P, ctypes.c_int, _P, _D, _P),
        (_adv, "CreateRestrictedToken", _B, _P, _D, _D, _P, _D, _P, _D, _P, _P),
        (_adv, "ConvertSidToStringSidW", _B, _P, _P),
        (_adv, "FreeSid", _P, _P),
        (_adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", _B, _S, _D, _P, _P),
        (_adv, "ConvertSecurityDescriptorToStringSecurityDescriptorW", _B, _P, _D, _D, _P, _P),
        (_adv, "GetSecurityInfo", _D, _P, ctypes.c_int, _D, _P, _P, _P, _P, _P),
        (_adv, "SetKernelObjectSecurity", _B, _P, _D, _P),
        (_adv, "CreateProcessAsUserW", _B, _P, _S, w.LPWSTR, _P, _P, _B, _D, _P, _S, _P, _P),
        (_adv, "OpenSCManagerW", _P, _S, _S, _D),
        (_adv, "OpenServiceW", _P, _P, _S, _D),
        (_adv, "QueryServiceStatus", _B, _P, _P),
        (_adv, "CloseServiceHandle", _B, _P),
        (_u32, "CreateDesktopW", _P, _S, _S, _P, _D, _D, _P),
        (_u32, "CloseDesktop", _B, _P),
        (_u32, "GetUserObjectInformationW", _B, _P, ctypes.c_int, _P, _D, _P),
        (_kbase, "CreateAppContainerToken", _B, _P, _P, _P),
        (_ntdll, "NtOpenFile", ctypes.c_long, _P, _D, _P, _P, _D, _D),
        (_ntdll, "NtQueryObject", ctypes.c_long, _P, ctypes.c_int, _P, _D, _P),
        (_userenv, "DeriveAppContainerSidFromAppContainerName", ctypes.c_long, _S, _P),
    ):
        _declare(_dll, _name, _result, *_arguments)


def _missing(step: str) -> FenceRefused:
    error = ctypes.get_last_error() if _IS_WINDOWS else 0
    return FenceRefused("sandbox_missing", f"{step} (error {error})")


def _need(ok: Any, step: str) -> Any:
    """The one door of the fence: what is not there or not verified stops the call."""
    if not ok:
        raise _missing(step)
    return ok


def _text_and_free(pointer: Any) -> str:
    text = ctypes.wstring_at(pointer)
    _k32.LocalFree(pointer)
    return text


def _sid_text(sid: Any) -> str:
    out = _P()
    _need(_adv.ConvertSidToStringSidW(sid, ctypes.byref(out)), "read a SID")
    return _text_and_free(out)


@contextmanager
def _security(sddl: str) -> Iterator[Any]:
    """The security descriptor that ``sddl`` spells, as a pointer."""
    out = _P()
    _need(_adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(out), None), "build rights")
    try:
        yield out
    finally:
        _k32.LocalFree(out)


def _acl_text(descriptor: Any) -> str:
    out = _P()
    _need(_adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor, 1, _ACL_INFORMATION, ctypes.byref(out), None), "read rights")
    # "AI" only says that Windows has done its automatic inheritance.
    return re.sub(r"^D:([A-Z]*?)AI", r"D:\1", _text_and_free(out))


def _rights_of(handle: Any, kind: int) -> str:
    descriptor = _P()
    ctypes.set_last_error(_adv.GetSecurityInfo(
        handle, kind, _ACL_INFORMATION, None, None, None, None, ctypes.byref(descriptor)))
    _need(descriptor, "read the rights of an object")
    try:
        return _acl_text(descriptor)
    finally:
        _k32.LocalFree(descriptor)


def _verify_rights(handle: Any, kind: int, sddl: str, what: str) -> None:
    with _security(sddl) as wanted:
        _need(_rights_of(handle, kind) == _acl_text(wanted), f"verify the rights of {what}")


def _open_folder(path: str, access: int) -> Any:
    # Backup semantics opens a folder, open-reparse-point the link and not its target.
    handle = _k32.CreateFileW(path, access, 7, None, 3, 0x02200000, None)
    return None if handle in (None, _INVALID) else handle


def _final_path(handle: Any) -> Path:
    """The long path without links under which Windows knows an open file or folder."""
    text = ctypes.create_unicode_buffer(1 << 15)
    size = _k32.GetFinalPathNameByHandleW(handle, text, len(text), 0)
    path = text.value.removeprefix("\\\\?\\")
    _need(0 < size < len(text) and _DRIVE_PATH.fullmatch(path), "read the path of an open file")
    return Path(path)


def _make_folder(path: Path, sddl: str) -> Path:
    """Make the folder, verify its rights, and return its final path."""
    with _security(sddl) as descriptor:
        attributes = _SECURITY_ATTRIBUTES(
            ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False)
        _need(_k32.CreateDirectoryW(_long(path), ctypes.byref(attributes)), "make a folder")
    handle = _need(_open_folder(_long(path), 0x20000), "open a folder")  # READ_CONTROL
    try:
        _verify_rights(handle, _SE_FILE_OBJECT, sddl, "a folder")
        return _final_path(handle)
    finally:
        _k32.CloseHandle(handle)


# --- the parts of the fence ------------------------------------------------------


def _token_field(token: Any, field: int) -> Any:
    """The raw bytes of one token field (they hold pointers into themselves)."""
    size = _D()
    _adv.GetTokenInformation(token, field, None, 0, ctypes.byref(size))
    raw = ctypes.create_string_buffer(max(size.value, 8))
    _need(_adv.GetTokenInformation(token, field, raw, len(raw), ctypes.byref(size)),
          "read a token")
    return raw


def _open_token(process: Any, access: int) -> Any:
    token = _P()
    _need(_adv.OpenProcessToken(process, access, ctypes.byref(token)), "open a token")
    return token


def _user_sid() -> str:
    token = _open_token(_k32.GetCurrentProcess(), 0x8)
    try:
        return _sid_text(_P.from_buffer(_token_field(token, 1)))
    finally:
        _k32.CloseHandle(token)


def _session_group(token: Any) -> Any:
    """The group of the logon session in a token (``Group.Sid`` points into the result)."""
    group = _ONE_GROUP.from_buffer(_token_field(token, 28))
    _need(group.GroupCount == 1, "find the logon session")
    return group


@contextmanager
def _container_token(name: str) -> Iterator[tuple[Any, str]]:
    """A token of an app container that has no profile and no capability, and its SID.

    Windows opens the desktop of the operator to every process of the logon session,
    app container or not: the screen could be read. So the SID of the session is
    switched off (it only denies) before the container is put on top.
    """
    sid, own, fewer, token = _P(), None, _P(), _P()
    _need(_userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid)) == 0,
          "derive the container")
    try:
        own = _open_token(_k32.GetCurrentProcess(), 0xB)  # assign primary, duplicate, query
        wanted = _SECURITY_CAPABILITIES(sid, None, 0, 0)
        session = _session_group(own)
        off = _SID_AND_ATTRIBUTES(session.Group.Sid, 0)
        _need(_adv.CreateRestrictedToken(own, 0, 1, ctypes.byref(off), 0, None, 0, None,
                                         ctypes.byref(fewer)), "switch the session off")
        _need(_kbase.CreateAppContainerToken(fewer, ctypes.byref(wanted), ctypes.byref(token)),
              "make the container token")
        yield token, _sid_text(sid)
    finally:
        for handle in (token, fewer, own):
            _k32.CloseHandle(handle)
        _adv.FreeSid(sid)


def _token_facts(process: Any) -> tuple[int, int, str, int]:
    """(is an app container, number of capabilities, container SID, state of the logon
    session: 0x10 only denies, 0x4 enabled) of a process."""
    token = _open_token(process, 0x8)
    try:
        sid = _P.from_buffer(_token_field(token, 31))
        return (_D.from_buffer(_token_field(token, 29)).value,
                _D.from_buffer(_token_field(token, 30)).value, _sid_text(sid),
                _session_group(token).Group.Attributes & 0x14)
    finally:
        _k32.CloseHandle(token)


def _object_name(handle: Any) -> str:
    raw = ctypes.create_unicode_buffer(256)
    _need(_u32.GetUserObjectInformationW(handle, 2, raw, ctypes.sizeof(raw), None),
          "read the name of a desktop")
    return raw.value


@contextmanager
def _private_desktop(name: str, user: str, container: str) -> Iterator[Any]:
    """A desktop that nobody sees."""
    rights = (f"D:P(A;;0xf01ff;;;{user})(A;;0xf01ff;;;SY)"
              f"(A;;{_DESKTOP_RIGHTS:#x};;;{container})")
    with _security(rights + "S:(ML;;NW;;;LW)") as descriptor:
        attributes = _SECURITY_ATTRIBUTES(
            ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False)
        desktop = _need(_u32.CreateDesktopW(name, None, None, 0, 0xF01FF, ctypes.byref(attributes)),
                        "make the desktop")
    try:
        _need(_object_name(desktop) == name, "verify the desktop")
        _verify_rights(desktop, _SE_WINDOW_OBJECT, rights, "the desktop")
        yield desktop
    finally:
        _u32.CloseDesktop(desktop)


def _granted(handle: Any) -> int:
    facts = _OBJECT_FACTS()
    status = _ntdll.NtQueryObject(handle, 0, ctypes.byref(facts), ctypes.sizeof(facts), None)
    _need(status == 0, "read the rights of a handle")
    return facts.GrantedAccess


@contextmanager
def _handed_on(desktop: Any) -> Iterator[Any]:
    """The private desktop as a handle that the first process inherits, with fewer
    rights. Its token cannot open the desktop by name."""
    me, made = _k32.GetCurrentProcess(), _P()
    _need(_k32.DuplicateHandle(me, desktop, me, ctypes.byref(made), _DESKTOP_RIGHTS, True, 0),
          "hand the desktop on")
    try:
        _need(_granted(made) == _DESKTOP_RIGHTS, "verify the rights that are handed on")
        yield made
    finally:
        _k32.CloseHandle(made)


def _make_job() -> Any:
    job = _need(_k32.CreateJobObjectW(None, None), "make the job")
    limits = owned_process._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = owned_process._JOB_KILL_ON_CLOSE
    _k32.SetInformationJobObject(job, owned_process._JOB_EXTENDED_LIMIT,
                                 ctypes.byref(limits), ctypes.sizeof(limits))
    ui = _D(_JOB_UI_ALL)
    _k32.SetInformationJobObject(job, _JOB_UI_LIMITS_CLASS, ctypes.byref(ui), ctypes.sizeof(ui))
    return job


def _job_ui_limits(job: Any) -> int:
    ui = _D()
    _need(_k32.QueryInformationJobObject(job, _JOB_UI_LIMITS_CLASS, ctypes.byref(ui),
                                         ctypes.sizeof(ui), None), "read the job")
    return ui.value


def _job_processes(job: Any) -> int:
    facts = _BASIC_ACCOUNTING()
    _need(_k32.QueryInformationJobObject(job, 1, ctypes.byref(facts), ctypes.sizeof(facts), None),
          "read the job")
    return facts.ActiveProcesses


def _service_runs(name: str) -> bool:
    manager = _adv.OpenSCManagerW(None, None, 0x1)
    service = _adv.OpenServiceW(manager, name, 0x4)
    status = _SERVICE_STATUS()
    try:
        return bool(_adv.QueryServiceStatus(service, ctypes.byref(status))
                    and status.dwCurrentState == 4)
    finally:
        for handle in (service, manager):
            _adv.CloseServiceHandle(handle)


def _verify_network_block() -> None:
    """Windows keeps an app container off the network with these two services: the
    filter engine and the firewall that gives it the rules. Without them the token
    alone stops nothing."""
    for name in ("BFE", "MpsSvc"):
        _need(_service_runs(name), f"the service {name} does not run")


def _environment(tmp: Path) -> dict[str, str]:
    """All of it is written here; nothing comes from the operator's environment."""
    raw = ctypes.create_unicode_buffer(260)
    _need(_k32.GetSystemDirectoryW(raw, len(raw)), "find the system folder")
    system = raw.value
    windows, home = os.path.dirname(system), str(tmp)
    return {
        "SystemRoot": windows, "windir": windows, "SystemDrive": windows[:2],
        "PATH": f"{system};{windows}", "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "COMSPEC": os.path.join(system, "cmd.exe"), "OS": "Windows_NT",
        "TEMP": home, "TMP": home, "HOME": home, "USERPROFILE": home,
        "APPDATA": home, "LOCALAPPDATA": home,
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
    }


@contextmanager
def _pipes() -> Iterator[tuple[list[Any], list[Any]]]:
    """Three pipes: the ends of the child (stdin, stdout, stderr) and ours. The body
    sets an end that it closed or gave away to None."""
    child: list[Any] = [None] * 3
    ours: list[Any] = [None] * 3
    attributes = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    try:
        for index in range(3):
            read, write = _P(), _P()
            _need(_k32.CreatePipe(ctypes.byref(read), ctypes.byref(write),
                                  ctypes.byref(attributes), 0), "make a pipe")
            child[index], ours[index] = (read, write) if index == 0 else (write, read)
            _need(_k32.SetHandleInformation(ours[index], 1, 0), "keep a pipe end")
        yield child, ours
    finally:
        for handle in (*child, *ours):
            _k32.CloseHandle(handle)


def _start_suspended(token: Any, command: str, env: dict[str, str], cwd: Path, desktop: Any,
                     child: list[Any], job: Any) -> Any:
    """The first process, not yet running, with only four handles of ours: three pipe
    ends and the private desktop. Windows makes it inside the job, so it ends with us
    even when we crash in the next line."""
    size = ctypes.c_size_t()
    _k32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(max(size.value, 1))
    _need(_k32.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)),
          "prepare the start")
    try:
        with _handed_on(desktop) as place:
            handles, jobs = (_P * 4)(*child, place), (_P * 1)(job)
            for kind, value in ((0x20002, handles), (0x2000D, jobs)):
                _need(_k32.UpdateProcThreadAttribute(attributes, 0, kind, value,
                                                     ctypes.sizeof(value), None, None),
                      "set the handles and the job of the start")
            start = _STARTUPINFOEXW()
            start.StartupInfo.cb = ctypes.sizeof(start)
            start.StartupInfo.dwFlags = 0x100  # the three pipe ends are the standard ones
            (start.StartupInfo.hStdInput, start.StartupInfo.hStdOutput,
             start.StartupInfo.hStdError) = child
            start.lpAttributeList = ctypes.cast(attributes, _P)
            block = ctypes.create_unicode_buffer(
                "".join(f"{name}={env[name]}\0" for name in sorted(env, key=str.upper)) + "\0")
            made = owned_process._PROCESS_INFORMATION()
            # Suspended, no console window, unicode environment, extended start info.
            flags = owned_process._CREATE_SUSPENDED | NO_CONSOLE_WINDOW | 0x400 | 0x80000
            _need(_adv.CreateProcessAsUserW(
                token, None, ctypes.create_unicode_buffer(command), None, None, True, flags,
                block, str(cwd), ctypes.byref(start), ctypes.byref(made)), "start the process")
            return made
    finally:
        _k32.DeleteProcThreadAttributeList(attributes)


def _verify_process(made: Any, job: Any, container: str) -> None:
    """Everything that holds the process is in place, read back from Windows."""
    owned = owned_process.OwnedProcess(pid=made.dwProcessId, job=job, process=made.hProcess)
    _need(owned.contained(), "verify that the process is in the job")
    _need(not owned.job_is_inheritable(), "verify that the job is ours alone")
    _need(owned.limit_flags() == owned_process._JOB_KILL_ON_CLOSE, "verify the job")
    _need(_job_ui_limits(job) == _JOB_UI_ALL, "verify the UI limits of the job")
    _need(_token_facts(made.hProcess) == (1, 0, container, 0x10), "verify the container")


# --- the folder of a call and what a crash leaves --------------------------------


def _open_mark(path: Path, *, new: bool) -> Any:
    """The mark of a call, shared with nobody: while a call runs, no other call can
    open it, and Windows lets go of it when the parent dies. None: not to be had."""
    handle = _k32.CreateFileW(_long(path), 0xC0010000, 0, None, 1 if new else 3, 0x200000, None)
    return None if handle in (None, _INVALID) else handle


def _write_mark(mark: Any, call: str) -> None:
    data, done = (_MARK_TEXT + call).encode("ascii"), _D()
    _need(_k32.WriteFile(mark, data, len(data), ctypes.byref(done), None)
          and _k32.FlushFileBuffers(mark), "write the mark")


def _read_mark(mark: Any) -> str | None:
    raw, done = ctypes.create_string_buffer(256), _D()
    if not _k32.ReadFile(mark, raw, len(raw), ctypes.byref(done), None):
        return None
    return raw.raw[:done.value].decode("ascii", "replace")


def _drop_mark(mark: Any) -> bool:
    """Whether the mark goes when its handle is closed. One that stays has no folder any
    more, and the next call in the same work root takes it away."""
    gone = w.BOOL(True)
    return bool(_k32.SetFileInformationByHandle(
        mark, 4, ctypes.byref(gone), ctypes.sizeof(gone)))


def _take_back(path: str) -> None:
    """The tree can write rights on its own files that shut the user out. The user owns
    them and sets them again, on the thing itself and never on the target of a link."""
    # CreateFileW also asks for SYNCHRONIZE, which empty rights refuse even to the owner.
    name = ctypes.create_unicode_buffer("\\??" + path[3:])
    length = 2 * (len(name) - 1)
    text = _UNICODE_STRING(length, length + 2, ctypes.addressof(name))
    what = _OBJECT_ATTRIBUTES(ctypes.sizeof(_OBJECT_ATTRIBUTES), None, ctypes.addressof(text), 0x40)
    handle, status = ctypes.c_void_p(), (ctypes.c_void_p * 2)()
    if _ntdll.NtOpenFile(ctypes.byref(handle), 0x40000, ctypes.byref(what),  # WRITE_DAC
                         status, 7, 0x204000) == 0:  # reparse point itself, backup intent
        try:
            with _security(f"D:P(A;OICI;FA;;;{_user_sid()})") as descriptor:
                _adv.SetKernelObjectSecurity(handle, _ACL_INFORMATION, descriptor)
        finally:
            _k32.CloseHandle(handle)
    _k32.SetFileAttributesW(path, 0x80)  # no longer read-only


def _again(action: Callable[[str], Any], path: str) -> Any:
    try:
        return action(path)
    except PermissionError:
        _take_back(path)
        return action(path)


def _remove_once(top: str) -> None:
    todo, folders = [top], []
    while todo:
        folder = todo.pop()
        folders.append(folder)
        for name in _again(os.listdir, folder):
            path = f"{folder}\\{name}"
            info = os.lstat(path)
            if stat.S_ISDIR(info.st_mode) and not _is_link(info):
                todo.append(path)
            else:
                _again(os.unlink, path)  # takes a link or junction away, not its target
    for folder in reversed(folders):
        _again(os.rmdir, folder)


def _remove_tree(path: Path) -> bool:
    """Whether ``path`` is gone. A scanner can hold a file for a moment: try again."""
    top = _long(path)
    for attempt in range(40):
        if attempt:
            time.sleep(0.05)
        try:
            _remove_once(top)
        # FenceRefused: the rights could not be taken back. ValueError: a path too long for
        # Python, which a program makes by moving a deep folder under a long name.
        except (OSError, FenceRefused, ValueError):
            pass
        try:
            os.lstat(top)
        except FileNotFoundError:
            return True
        except OSError:  # a look that is refused does not say that it is gone
            pass
    return False


def _clean_leftovers(root: Path) -> None:
    """Remove what a crashed call left: only a folder with the name of a call whose mark
    lies beside it, says the same call, and is held by nobody."""
    for name in os.listdir(root):
        match = _MARK_NAME.fullmatch(name)
        if match is None:
            continue
        mark = _open_mark(root / name, new=False)
        if mark is None:
            continue
        try:
            folder = root / name.removesuffix(".mark")
            text = _read_mark(mark)
            try:
                info = os.lstat(folder)
            except FileNotFoundError:
                info = None
            except OSError:  # not known whether it is there: the mark stays for the next call
                continue
            if info is None:
                # The crash came before the folder, perhaps before the text.
                if text in ("", _MARK_TEXT + match[1]):
                    _drop_mark(mark)
            elif text == _MARK_TEXT + match[1] and not _is_link(info):
                if _remove_tree(folder):
                    _drop_mark(mark)
        finally:
            _k32.CloseHandle(mark)


# --- the call --------------------------------------------------------------------


def _drain(stream: Any, cap: int, sink: bytearray, over: list[bool]) -> None:
    # Reads on past the cap, so the child never blocks on a full pipe.
    try:
        while chunk := stream.read(_CHUNK):
            room = cap - len(sink)
            if len(chunk) > room:
                over[0] = True
            sink += chunk[:max(room, 0)]
    except OSError:  # the end of the pipe is no error, so there may have been more
        over[0] = True


def _start_lines(python: str) -> tuple[bytes, bytes]:
    """The line about ``python`` that ``FenceResult.start_note`` takes, by its two ends."""
    line = f"Failed to find real location of {python}".encode("utf-8", "surrogatepass")
    return line + b"\n", line + b"\r\n"


def _close(handles: list[Any], index: int) -> None:
    _k32.CloseHandle(handles[index])
    handles[index] = None


def _end_tree(job: Any, made: Any) -> str:
    """End the tree. "" says that nothing of it lives, so nothing writes any more; any
    other text says why that is not known."""
    if made is not None:
        _k32.TerminateProcess(made.hProcess, 1)  # also when it is not in the job
    _k32.TerminateJobObject(job, 1)
    if made is not None:
        _k32.WaitForSingleObject(made.hProcess, 30_000)
        _k32.CloseHandle(made.hThread)
        _k32.CloseHandle(made.hProcess)
    try:
        for _ in range(1500):
            if _job_processes(job) == 0:
                return ""
            time.sleep(0.02)
        return "the job still holds a process after the wait for its end"
    except FenceRefused as exc:
        return exc.detail
    finally:
        _k32.CloseHandle(job)


def _command_line(command: tuple[str, ...]) -> str:
    """One line for Windows: every argument in quotes, so none can end early or become two."""
    # A match starts only at the start of a row of backslashes, so a long row is read once.
    doubled = (re.sub(r'(?<!\\)(\\*)("|\Z)', lambda m: m[1] * 2 + ('\\"' if m[2] else ""), a)
               for a in command)
    return " ".join(f'"{a}"' for a in doubled)


def _open_pipe(ours: list[Any], index: int) -> Any:
    """Our end ``index`` of a pipe as a stream that owns it; ``ours`` then holds it no more."""
    import msvcrt

    try:
        number = msvcrt.open_osfhandle(ours[index].value, os.O_RDONLY)
        ours[index] = None  # the number owns the handle
        try:
            return open(number, "rb", buffering=0)
        except BaseException:
            with suppress(OSError):  # open() can have closed it before it failed
                os.close(number)
            raise
    except OSError as exc:
        raise FenceRefused("sandbox_missing",
                           f"open an output pipe ({type(exc).__name__})") from exc


def _in_time(passed: float, limits: Limits) -> bool:
    """A reading that is no finite number counts as too late: it would never end the tree."""
    return math.isfinite(passed) and passed < limits.timeout_s


def _reading(clock: Callable[[], float]) -> float:
    """What the clock says; what is no number of a usable size is no finite number."""
    said: Any = clock()
    try:
        return float(said) if isinstance(said, (int, float)) else math.nan
    except OverflowError:
        return math.inf


def _watch(token: Any, container: str, desktop: Any, command: tuple[str, ...], folder: Path,
           place: str, limits: Limits, clock: Callable[[], float]) -> tuple[FenceResult, str]:
    """Run ``command`` in the folder ``place`` of the call: the result, and what
    ``_end_tree`` says of the end of the tree."""
    sinks, over = (bytearray(), bytearray()), [False]
    notes = _start_lines(command[0])
    # Room for the note as well: it uses up nothing of what the program may say.
    caps = limits.output_cap, limits.output_cap + max(map(len, notes))
    readers: list[tuple[threading.Thread, Any]] = []
    exit_code, timed_out, made = None, False, None
    job = _make_job()
    try:
        with _pipes() as (child, ours):
            made = _start_suspended(token, _command_line(command),
                                    _environment(folder / "tmp"), folder / place, desktop,
                                    child, job)
            _verify_process(made, job, container)
            for index in range(3):
                _close(child, index)
            _close(ours, 0)  # the child reads an empty standard input
            for index, (sink, cap) in enumerate(zip(sinks, caps, strict=True), start=1):
                stream = _open_pipe(ours, index)
                reader = threading.Thread(target=_drain, daemon=True,
                                          args=(stream, cap, sink, over))
                readers.append((reader, stream))
                reader.start()
        began, started = time.monotonic(), _reading(clock)
        if not math.isfinite(started):
            raise FenceRefused("clock", "the clock gives no finite number")
        _need(_k32.ResumeThread(made.hThread) == 1, "let the process run")
        while (state := _k32.WaitForSingleObject(made.hProcess, 50)) == _WAIT_TIMEOUT:
            # The real time as well: the given clock can stand still or go back.
            if not (_in_time(_reading(clock) - started, limits)
                    and _in_time(time.monotonic() - began, limits)):
                break
        # Once more after the loop: the process can end past its limit within one wait.
        duration, real = _reading(clock) - started, time.monotonic() - began
        timed_out = (state == _WAIT_TIMEOUT or not _in_time(duration, limits)
                     or not _in_time(real, limits))
        code = _D()
        if (state == 0 and not timed_out
                and _k32.GetExitCodeProcess(made.hProcess, ctypes.byref(code))):
            exit_code = code.value
    finally:
        # A refusal on its way out stays the answer: then the process was never resumed.
        try:
            problem = _end_tree(job, made)
        finally:
            for reader, stream in readers:
                if reader.ident is not None:  # one that never started cannot be joined
                    reader.join(timeout=30)
                if reader.is_alive():
                    over[0] = True  # closing now would hang on the lock of the stream
                else:
                    stream.close()
    out, err = map(bytes, sinks)
    note = next((line for line in notes if err.startswith(line)), b"")
    err = err[len(note):]
    truncated = over[0] or len(err) > limits.output_cap
    stdout, stderr, start_note = (
        part.decode("utf-8", "replace") for part in (out, err[:limits.output_cap], note))
    return (FenceResult(command, exit_code, duration, stdout, stderr, start_note, truncated,
                        timed_out, False), problem)


def _verify_desktop(token: Any, container: str, desktop: Any, name: str, folder: Path,
                    limits: Limits, clock: Callable[[], float]) -> None:
    """Run the start step the way the check will be started, and refuse unless it stood on
    the desktop ``name``. It is not told the name, so only the right place gives it. It
    starts in the runtime: Windows looks in the folder of the start for a DLL that is
    missing beside python.exe, and in the program that could be one of the program."""
    step = (str(folder / "runtime" / "python.exe"), "-I", "-S", "-B", "-c", _STEP)
    seen, problem = _watch(token, container, desktop, step, folder, "runtime",
                           replace(limits, timeout_s=_STEP_TIMEOUT_S, output_cap=1024), clock)
    if problem:
        raise FenceRefused("sandbox_missing", f"the start step did not end: {problem}")
    if seen.exit_code != 0 or seen.truncated or seen.stdout != name:
        raise FenceRefused("desktop_not_taken", "the private desktop was not taken (the start step"
                           f" says {seen.stdout!r}, exit code {seen.exit_code}, {seen.stderr!r})")


def _run_in(folder: Path, call: str, argv: tuple[str, ...], program: Path, runtime: Path,
            limits: Limits, clock: Callable[[], float]) -> tuple[FenceResult, str]:
    _verify_network_block()
    user = _user_sid()
    with _container_token(_PREFIX + call) as (token, container), \
            _private_desktop(_PREFIX + call, user, container) as desktop:
        ours = f"D:P(A;OICI;FA;;;{user})(A;OICI;FA;;;SY)"
        folder = _make_folder(folder, ours)  # all below is built on its final path
        _make_folder(folder / "runtime", ours + f"(A;OICI;0x1200a9;;;{container})")
        for name in ("program", "tmp"):  # read, write, run, delete; not: change rights
            _make_folder(folder / name, ours + f"(A;OICI;0x1301ff;;;{container})")
        try:
            _copy_runtime(runtime, folder / "runtime", limits.copy_cap)
            _copy_tree(program, folder / "program", limits.copy_cap, lambda _folder, _name: True,
                       hard_links=False)
        except (OSError, ValueError) as exc:  # ValueError: a path too long for Python
            raise FenceRefused("copy_failed", type(exc).__name__) from exc
        command = (str(folder / "runtime" / "python.exe"), *argv[1:])
        _verify_desktop(token, container, desktop, _PREFIX + call, folder, limits, clock)
        return _watch(token, container, desktop, command, folder, "program", limits, clock)


def run(argv: Sequence[str], copy: Any, runtime: Any, limits: Limits, *,
        clock: Callable[[], float] = time.monotonic) -> FenceResult:
    """Run ``argv`` (``["python", ...]``) in a copy of the folder ``copy``, with a copy of
    the Python installation ``runtime``; refuse with ``FenceRefused``. ``FenceBroken``
    says that the program ran and its end could not be verified. ``limits.timeout_s`` is
    the time of the check; the start step before it has its own.

    Neither ``copy`` nor ``runtime`` is changed: what the program writes is gone with
    the folder of the call, only the output comes back.
    """
    checked = _checked_argv(argv)
    _check_limits(limits)
    if not callable(clock):
        raise FenceRefused("clock", "not callable")
    _need(_IS_WINDOWS, "only Windows has this fence")
    program, source = _folder(copy, "copy"), _folder(runtime, "runtime")
    root = _work_root(limits.work_root, (program, source))
    try:
        _clean_leftovers(root)
    except OSError as exc:
        raise FenceRefused("work_root", type(exc).__name__) from exc
    call = secrets.token_hex(16)
    folder = root / (_PREFIX + call)
    mark = _need(_open_mark(root / f"{_PREFIX}{call}.mark", new=True), "make the mark")
    try:
        _write_mark(mark, call)
        result, problem = _run_in(folder, call, checked, program, source, limits, clock)
    finally:
        cleaned = _remove_tree(folder) and _drop_mark(mark)
        _k32.CloseHandle(mark)
    result = replace(result, cleaned=cleaned)
    if problem:
        raise FenceBroken(problem, result)
    return result
