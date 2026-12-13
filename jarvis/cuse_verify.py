"""CUSEVERIFY1: deterministic post-action verifier for files and processes (AC6).

After a computer-use action JARVIS re-reads the world itself and answers with
the AC5 triple: verified / not_verified / unknown. What the model says it did
is never an input. Read-only and pure: every probe is injected, nothing is
written, no process is started, no network. A probe error is "unknown", never
"verified". A path inside a Dora scope is never resolved or read: every answer
comes from one opened handle whose own final path is checked first, so a link
or junction swapped in after the path checks is refused, never followed.
"""

import ctypes
import hashlib
import os
import stat
import sys
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable

VERIFIED = "verified"
NOT_VERIFIED = "not_verified"
UNKNOWN = "unknown"
TRIPLES = (VERIFIED, NOT_VERIFIED, UNKNOWN)

MAX_DIGEST_BYTES = 64 * 1024 * 1024  # largest file a digest expectation reads
MAX_SCANNED = 4096  # most processes or windows one check pulls from a probe
MAX_PATH_CHARS = 1024
MAX_TEXT_CHARS = 512
MAX_INT = 2**63 - 1
_CHUNK = 1 << 16

_KINDS = {
    # kind: (required keys besides "kind", optional keys); every key is short ascii, so the
    # exact key-set check below is the bounded-ascii-keys contract
    "file_exists": ({"path"}, set()),
    "file_absent": ({"path"}, set()),
    "file_size": ({"path"}, {"size", "min", "max"}),
    "file_digest": ({"path", "sha256"}, set()),
    "process_running": ({"image"}, set()),
    "process_absent": ({"image"}, set()),
    "window_title": ({"title"}, {"match"}),
}
_BAD_IMAGE_CHARS = frozenset('\\/:*?"<>|')
_HEX = frozenset("0123456789abcdef")
_END = object()


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Result:
    triple: str
    reason: str
    refusal: "Refused | None" = None


@dataclass(frozen=True)
class Probes:
    """Read-only world probes; tests pass fakes, real_probes() builds the real ones."""

    dora_scope: Callable[[str], bool]  # True when the path is inside a Dora scope
    resolve: Callable[[str], str]  # final path after links, junctions and short names
    # read-only handle used as a context manager: final_path(), stat() (st_mode, st_size,
    # st_nlink) and read(n) all come from the one opened object, never from the path again
    open_file: Callable[[str], Any]
    processes: Callable[[int], Any]  # at most limit process image names
    windows: Callable[[int], Any]  # one title per top-level window scanned, "" when hidden


class _Unavailable(Exception):
    """The probe does not exist on this platform."""


def _refused(reason):
    return Result(UNKNOWN, reason, Refused(reason))


def _plain_text(value, limit):
    """A non-empty bounded str without control, format or surrogate characters."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value)
    )


def _path_ok(path):
    """Absolute local path only: no UNC (network), no device namespace, no stream, no dot parts."""
    if not _plain_text(path, MAX_PATH_CHARS):
        return False
    if os.name == "nt":
        head, rest = path[:3], path[3:]
        if not (head[0].isascii() and head[0].isalpha() and head[1:] in (":\\", ":/")):
            return False
        if ":" in rest:
            return False
        parts = rest.replace("/", "\\").split("\\")
        # Windows drops trailing dots and spaces, so "dora. " is one more name for "dora"
        if any(part.endswith((".", " ")) for part in parts):
            return False
    else:
        if not path.startswith("/"):
            return False
        parts = path[1:].split("/")
    return not any(part in (".", "..") for part in parts)


def _int_ok(value):
    return type(value) is int and 0 <= value <= MAX_INT


def _image_ok(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 260
        and all(32 <= ord(c) < 127 and c not in _BAD_IMAGE_CHARS for c in value)
        and value not in (".", "..")
    )


def _field_ok(key, value):
    if key == "path":
        return _path_ok(value)
    if key == "sha256":
        return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX
    if key in ("size", "min", "max"):
        return _int_ok(value)
    if key == "image":
        return _image_ok(value)
    if key == "title":
        return _plain_text(value, MAX_TEXT_CHARS)
    return key == "match" and value in ("exact", "prefix")


def _check(expectation):
    """The expectation when it meets the input contract, else None."""
    if not isinstance(expectation, dict):
        return None
    kind = expectation.get("kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        return None
    required, optional = _KINDS[kind]
    keys = set(expectation) - {"kind"}
    if not (required <= keys <= required | optional):
        return None
    if not all(_field_ok(key, expectation[key]) for key in keys):
        return None
    if kind == "file_size":
        bounds = keys & {"min", "max"}
        if ("size" in keys) == bool(bounds):
            return None
        if expectation.get("min", 0) > expectation.get("max", MAX_INT):
            return None
    return dict(expectation)


def verify(expectation, probes):
    """Re-read the world for one expectation; never raises, never trusts a claim."""
    try:
        if not isinstance(probes, Probes):
            return _refused("bad_probes")
        fields = _check(expectation)
        if fields is None:
            return _refused("bad_expectation")
        kind = fields["kind"]
        if kind.startswith("file_"):
            return _verify_file(kind, fields, probes)
        return _verify_scan(kind, fields, probes)
    except Exception:  # a defect is unknown, never verified
        return Result(UNKNOWN, "internal_error")


def _outside_dora(probes, path):
    """Only an explicit False lets a path through; any doubt keeps it out."""
    try:
        return probes.dora_scope(path) is False
    except Exception:
        return False


def _verify_file(kind, fields, probes):
    path = fields["path"]
    if not _outside_dora(probes, path):
        return _refused("dora_scope")
    try:
        target = probes.resolve(path)
    except Exception:
        return Result(UNKNOWN, "probe_error")
    # links, junctions and short names may land elsewhere: check the landing spot too,
    # Dora first, so a Dora answer never depends on whether the file is there
    if isinstance(target, str) and not _outside_dora(probes, target):
        return _refused("dora_scope")
    if not _path_ok(target):
        return Result(UNKNOWN, "probe_error")
    try:
        handle = probes.open_file(target)
    except (FileNotFoundError, NotADirectoryError):
        return Result(VERIFIED if kind == "file_absent" else NOT_VERIFIED, "missing")
    except _Unavailable:
        return Result(UNKNOWN, "unavailable")
    except Exception:
        return Result(UNKNOWN, "probe_error")
    try:
        with handle:
            return _answer(kind, fields, probes, target, handle)
    except Exception:
        return Result(UNKNOWN, "probe_error")


def _answer(kind, fields, probes, target, handle):
    """Everything comes from the one opened handle, and only after its final path passes."""
    # the path may have been swapped for a link or junction since the checks above
    final = handle.final_path()
    if isinstance(final, str) and not _outside_dora(probes, final):
        return _refused("dora_scope")
    if not _path_ok(final):
        return Result(UNKNOWN, "probe_error")
    if os.path.normcase(final) != os.path.normcase(target):
        return Result(UNKNOWN, "probe_error")
    st = handle.stat()
    mode, size, links = st.st_mode, st.st_size, st.st_nlink
    if not (_int_ok(mode) and _int_ok(size) and _int_ok(links)):
        raise ValueError("stat gave no usable mode, size or link count")
    if kind == "file_absent":
        return Result(NOT_VERIFIED, "present")
    if not stat.S_ISREG(mode):
        return Result(NOT_VERIFIED, "not_a_file")
    if kind == "file_exists":
        return Result(VERIFIED, "present")
    if links != 1:  # these bytes may have another name inside a Dora scope
        return Result(UNKNOWN, "linked")
    if kind == "file_size":
        return _size_result(fields, size)
    return _digest_result(fields, handle, size)


def _match(ok):
    return Result(VERIFIED, "match") if ok else Result(NOT_VERIFIED, "mismatch")


def _size_result(fields, size):
    if "size" in fields:
        return _match(size == fields["size"])
    return _match(fields.get("min", 0) <= size <= fields.get("max", MAX_INT))


def _digest_result(fields, handle, size):
    cap = MAX_DIGEST_BYTES
    if size > cap:
        return Result(UNKNOWN, "too_big")
    digest = hashlib.sha256()
    total = 0
    while total <= cap:  # the file may grow after fstat: read at most cap + 1
        want = min(_CHUNK, cap + 1 - total)
        chunk = handle.read(want)
        if not isinstance(chunk, bytes) or len(chunk) > want:
            raise ValueError("reader gave no bounded bytes")
        if not chunk:
            break
        total += len(chunk)
        digest.update(chunk)
    if total > cap:
        return Result(UNKNOWN, "too_big")
    return _match(digest.hexdigest() == fields["sha256"])


def _scan(probe, hit):
    """found / absent / truncated; never pulls more than MAX_SCANNED items."""
    limit = MAX_SCANNED
    items = iter(probe(limit))
    for _ in range(limit):
        item = next(items, _END)
        if item is _END:
            return "absent"
        if not isinstance(item, str):
            raise TypeError("probe items must be str")
        if hit(item):
            return "found"
    return "truncated"


def _verify_scan(kind, fields, probes):
    if kind == "window_title":
        title, prefix = fields["title"], fields.get("match") == "prefix"
        probe = probes.windows

        def hit(item):
            return item.startswith(title) if prefix else item == title

    else:
        image = fields["image"].lower()
        probe = probes.processes

        def hit(item):  # ascii only: no case folding can turn a look-alike into a match
            name = item.replace("/", "\\").rsplit("\\", 1)[-1]
            return item.isascii() and name.lower() == image

    try:
        seen = _scan(probe, hit)
    except _Unavailable:
        return Result(UNKNOWN, "unavailable")
    except Exception:
        return Result(UNKNOWN, "probe_error")
    if seen == "truncated":
        return Result(UNKNOWN, "scan_limit")
    found = seen == "found"
    if kind == "process_absent":
        return Result(NOT_VERIFIED, "present") if found else Result(VERIFIED, "missing")
    return Result(VERIFIED, "present") if found else Result(NOT_VERIFIED, "missing")


def _unavailable(limit):
    raise _Unavailable("this probe needs Windows")


def real_probes(dora_scope):
    """The stdlib and ctypes probes; the Dora predicate has no default."""
    win = sys.platform == "win32"
    return Probes(
        dora_scope=dora_scope,
        resolve=os.path.realpath,
        open_file=_win_open_file if win else _unavailable,
        processes=_win_processes if win else _unavailable,
        windows=_win_windows if win else _unavailable,
    )


if sys.platform == "win32":
    import msvcrt
    from ctypes import wintypes as _wt

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _WNDENUMPROC = ctypes.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM)
    _TH32CS_SNAPPROCESS = 0x2
    _ERROR_NO_MORE_FILES = 18
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", _wt.DWORD),
            ("cntUsage", _wt.DWORD),
            ("th32ProcessID", _wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", _wt.DWORD),
            ("cntThreads", _wt.DWORD),
            ("th32ParentProcessID", _wt.DWORD),
            ("pcPriClassBase", _wt.LONG),
            ("dwFlags", _wt.DWORD),
            ("szExeFile", _wt.WCHAR * 260),
        ]

    def _sig(fn, argtypes, restype):
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    _EnumWindows = _sig(_user32.EnumWindows, [_WNDENUMPROC, _wt.LPARAM], _wt.BOOL)
    _IsWindowVisible = _sig(_user32.IsWindowVisible, [_wt.HWND], _wt.BOOL)
    _GetWindowTextW = _sig(_user32.GetWindowTextW, [_wt.HWND, _wt.LPWSTR, ctypes.c_int], ctypes.c_int)
    _Snapshot = _sig(_kernel32.CreateToolhelp32Snapshot, [_wt.DWORD, _wt.DWORD], _wt.HANDLE)
    _ENTRY_P = ctypes.POINTER(_ProcessEntry)
    _First = _sig(_kernel32.Process32FirstW, [_wt.HANDLE, _ENTRY_P], _wt.BOOL)
    _Next = _sig(_kernel32.Process32NextW, [_wt.HANDLE, _ENTRY_P], _wt.BOOL)
    _CloseHandle = _sig(_kernel32.CloseHandle, [_wt.HANDLE], _wt.BOOL)

    _GENERIC_READ = 0x80000000  # the only access right ever asked for
    _SHARE = 0x3  # others may read and write, never delete or rename what is held
    _OPEN_EXISTING = 3
    _BACKUP = 0x02000000  # FILE_FLAG_BACKUP_SEMANTICS: folders open too
    _NO_FOLLOW = 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT: a link at the end is opened, not followed
    _CreateFileW = _sig(
        _kernel32.CreateFileW,
        [_wt.LPCWSTR, _wt.DWORD, _wt.DWORD, ctypes.c_void_p, _wt.DWORD, _wt.DWORD, _wt.HANDLE],
        _wt.HANDLE,
    )
    _GetFinalPath = _sig(_kernel32.GetFinalPathNameByHandleW, [_wt.HANDLE, _wt.LPWSTR, _wt.DWORD, _wt.DWORD], _wt.DWORD)

    class _Name(ctypes.Structure):  # UNICODE_STRING
        _fields_ = [("Length", _wt.USHORT), ("MaximumLength", _wt.USHORT), ("Buffer", _wt.LPWSTR)]

    class _Where(ctypes.Structure):  # OBJECT_ATTRIBUTES
        _fields_ = [
            ("Length", _wt.ULONG),
            ("RootDirectory", _wt.HANDLE),
            ("ObjectName", ctypes.POINTER(_Name)),
            ("Attributes", _wt.ULONG),
            ("SecurityDescriptor", ctypes.c_void_p),
            ("SecurityQualityOfService", ctypes.c_void_p),
        ]

    class _IoStatus(ctypes.Structure):  # IO_STATUS_BLOCK
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_void_p)]

    _ntdll = ctypes.WinDLL("ntdll")
    _NtCreateFile = _sig(
        _ntdll.NtCreateFile,
        [
            ctypes.POINTER(_wt.HANDLE),
            _wt.ULONG,
            ctypes.POINTER(_Where),
            ctypes.POINTER(_IoStatus),
            ctypes.c_void_p,
            _wt.ULONG,
            _wt.ULONG,
            _wt.ULONG,
            _wt.ULONG,
            ctypes.c_void_p,
            _wt.ULONG,
        ],
        ctypes.c_long,
    )
    _StatusToError = _sig(_ntdll.RtlNtStatusToDosError, [ctypes.c_long], _wt.ULONG)
    _SYNCHRONIZE = 0x00100000
    _FILE_OPEN = 1  # open only, never create
    _IN_OPTIONS = 0x00200000 | 0x4000 | 0x20  # OPEN_REPARSE_POINT, FOR_BACKUP_INTENT, SYNCHRONOUS_IO_NONALERT
    _OBJ_CASE_INSENSITIVE = 0x40

    def _open_in(folder, name):
        """Open name inside the held folder handle itself, never through a path that could now
        lead elsewhere; a link named name is opened, not followed."""
        text = ctypes.create_unicode_buffer(name)
        size = len(name.encode("utf-16-le"))  # bytes of UTF-16 units: one path part, never near 65534
        where = _Where(
            ctypes.sizeof(_Where),
            msvcrt.get_osfhandle(folder.fd),
            ctypes.pointer(_Name(size, size, ctypes.cast(text, _wt.LPWSTR))),
            _OBJ_CASE_INSENSITIVE,
            None,
            None,
        )
        handle, status = _wt.HANDLE(), _IoStatus()
        access = _GENERIC_READ | _SYNCHRONIZE
        code = _NtCreateFile(
            ctypes.byref(handle), access, ctypes.byref(where), ctypes.byref(status), None, 0, _SHARE, _FILE_OPEN,
            _IN_OPTIONS, None, 0,
        )  # fmt: skip
        if code < 0:
            raise ctypes.WinError(_StatusToError(code))
        return handle.value

    class _Opened:
        """One read-only handle wrapped as an fd: fstat, reads and the final path all come from it.
        With holds, path is one name looked up inside that held folder."""

        def __init__(self, path, flags, holds=None):
            if holds is not None:
                handle = _open_in(holds, path)
            else:
                handle = _CreateFileW(path, _GENERIC_READ, _SHARE, None, _OPEN_EXISTING, flags, None)
                if handle is None or handle == _INVALID_HANDLE:
                    raise ctypes.WinError(ctypes.get_last_error())
            try:
                self.fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
            except BaseException:
                _CloseHandle(handle)
                raise
            self.holds = holds  # the folder handle that pins the path, closed with this one

        def final_path(self):
            buffer = ctypes.create_unicode_buffer(32768)
            length = _GetFinalPath(msvcrt.get_osfhandle(self.fd), buffer, len(buffer), 0)
            if not length or length >= len(buffer):
                raise ctypes.WinError(ctypes.get_last_error())
            path = buffer.value
            # "\\?\C:\..." becomes "C:\..."; "\\?\UNC\..." keeps a form the path check refuses
            return path[4:] if path.startswith("\\\\?\\") else path

        def stat(self):
            return os.fstat(self.fd)

        def read(self, n):
            return os.read(self.fd, n)

        def close(self):
            fd, holds, self.fd, self.holds = self.fd, self.holds, -1, None
            try:
                if fd >= 0:
                    os.close(fd)
            finally:
                if holds is not None:
                    holds.close()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def _win_open_file(target):
        """Open target read-only without following a link at its end, while holding the nearest
        existing folder above it after checking that folder's final path is the one target names.
        A held folder and its parents can be neither renamed nor swapped for a junction, so what
        opens, or a gap found, is really at target."""
        child = target
        while True:
            folder = os.path.dirname(child)
            if folder == child:
                raise OSError("no existing folder above the path")
            try:
                held = _Opened(folder, _BACKUP)
                break
            except (FileNotFoundError, NotADirectoryError):
                child = folder
        try:
            if os.path.normcase(held.final_path()) != os.path.normcase(folder):
                raise OSError("the folder is not where the path says")
            name = child[len(folder) :].lstrip("\\/")
            if not name or "\\" in name or "/" in name:
                raise OSError("no single name below the held folder")
            try:
                leaf = _Opened(name, _BACKUP | _NO_FOLLOW, held)  # a gap here is a real absence
            except FileNotFoundError:
                _no_device(child)
                _still_a_folder(held)
                raise
        except BaseException:
            held.close()
            raise
        try:
            _still_a_folder(held)
            if child != target:
                raise OSError("a missing folder appeared")
            if leaf.stat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("the path ends in a link or a cloud placeholder")
        except BaseException:
            leaf.close()
            raise
        return leaf

    def _still_a_folder(held):
        # an empty held folder can still be turned into a junction in place; then no answer counts
        if held.stat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("the held folder became a link")

    def _no_device(path):
        # Win32 can name a device ("NUL", "COM1") where the folder lookup saw no file; that gap is no answer
        try:
            _Opened(path, _BACKUP | _NO_FOLLOW).close()
        except FileNotFoundError:
            return
        raise OSError("the path names something the folder lookup does not")

    def _win_processes(limit):
        """Image names from one Toolhelp snapshot, at most limit of them."""
        handle = _Snapshot(_TH32CS_SNAPPROCESS, 0)
        if handle is None or handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        names = []
        try:
            entry = _ProcessEntry()
            entry.dwSize = ctypes.sizeof(_ProcessEntry)
            ok = _First(handle, ctypes.byref(entry))
            while ok and len(names) < limit:
                names.append(entry.szExeFile)
                ok = _Next(handle, ctypes.byref(entry))
            if not ok:
                err = ctypes.get_last_error()
                if err != _ERROR_NO_MORE_FILES:
                    raise ctypes.WinError(err)
        finally:
            _CloseHandle(handle)
        return names

    def _win_windows(limit):
        """One title per top-level window, "" for a hidden one, at most limit windows."""
        hwnds = []

        @_WNDENUMPROC
        def _collect(hwnd, _lparam):
            hwnds.append(hwnd)
            return len(hwnds) < limit

        if not _EnumWindows(_collect, 0) and len(hwnds) < limit:
            raise ctypes.WinError(ctypes.get_last_error())
        # UTF-16 units: one past the longest expected title (MAX_TEXT_CHARS chars, each up to 2 units),
        # so a cut-off long title can never equal an expected one
        buffer = ctypes.create_unicode_buffer(2 * MAX_TEXT_CHARS + 2)
        for hwnd in hwnds:
            if not _IsWindowVisible(hwnd):
                yield ""
                continue
            copied = _GetWindowTextW(hwnd, buffer, len(buffer))
            yield buffer[: max(0, copied)]  # the count, not the buffer: no stale title
