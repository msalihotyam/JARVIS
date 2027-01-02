"""SVCAUTOSTART1: start the service watcher at Windows logon, per user.

    python -m jarvis.face.autostart add|remove|status

One value named JARVIS under the current user's Run key, written with the stdlib winreg only
(imported lazily, so importing this module works on any OS). Nothing in the app imports this
module; the operator runs it by hand, and whoever switches the active version calls `renew` (the
`logon` step of app_release). Exit codes: 0 ok, 2 usage or refusal, 3 registry error.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

if not __package__:  # run as a file: sys.path[0] is jarvis/face
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import jarvis.app_home as app_home  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]  # the same rule as launch.ROOT
WATCH = Path(__file__).resolve().with_name("watch.py")  # run as a file: a Run value has no working directory
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "JARVIS"
RUN_MAX = 260  # characters Windows takes in a Run value; a longer one is never started, and nobody is told
NO_BYTECODE = " -B "  # between the two paths of a stored copy's entry; launch.run hands it on to the service
WORDS = ("add", "remove", "status")
USAGE = "kullanım: python -m jarvis.face.autostart add|remove|status"


@dataclass(frozen=True)
class Refused:
    reason: str


def _say(line) -> None:
    try:
        print(line, flush=True)
    except Exception:  # a console that cannot encode "ı" still gets the line
        try:
            print(line.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


def _one_line(data) -> str:
    return str(data).replace("\r", "\\r").replace("\n", "\\n")


def command(python_exe=None, root=None, code=None, check=True) -> str | Refused:
    """The Run value data: "<pythonw>" "<watch.py>" --root "<root>", every path quoted; a path with a
    quote, a line break or a NUL is refused. Not -m: a logon start has no cwd to find jarvis in.

    `code` is the code folder whose watch.py is named, None = the one this file runs from. For a marked copy (a
    stored version) the root is the copy's home and no other; `renew` moves the value when the version changes.
    A copy is started with -B: bytecode written into it is an extra file, and the next switch would refuse it.
    `check=False` only forms the line, for a comparison: it looks at no file the line names."""
    try:
        home = app_home.find(ROOT if code is None else code)
        if type(home) is not app_home.Home:
            return Refused("root")
        pythonw = Path(python_exe or sys.executable).with_name("pythonw.exe")
        watch = WATCH if code is None else Path(code).resolve() / "jarvis" / "face" / "watch.py"
        root = home.path if root is None else Path(root)
        if home.marked and root != home.path:
            return Refused("root")
        root = home.path if home.marked else root  # the marker's spelling
        if any(c in str(p) for p in (pythonw, watch, root) for c in '"\r\n\0'):
            return Refused("path")
        if check and not pythonw.is_file():
            return Refused("pythonw_missing")
        if check and code is not None and not watch.is_file():
            return Refused("watch_missing")
    except (OSError, TypeError, ValueError):
        return Refused("path")
    tail = "\\" if str(root).endswith("\\") else ""  # C:\ or \\srv\share\: "C:\" would escape the closing quote
    data = f'"{pythonw}"{NO_BYTECODE if home.marked else " "}"{watch}" --root "{root}{tail}"'
    if check and len(data.encode("utf-16-le", "surrogatepass")) // 2 > RUN_MAX:  # counted as Windows does
        return Refused("too_long")
    return data


def _get(reg, key):
    try:
        return reg.QueryValueEx(key, VALUE_NAME)[0]
    except FileNotFoundError:
        return None


def _add(reg, data) -> int:
    with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_QUERY_VALUE | reg.KEY_SET_VALUE) as key:
        old = _get(reg, key)
        if old == data:
            _say("zaten kayıtlı")
            return 0
        if old is not None:
            _say(f"eski kayıt: {_one_line(old)}")
        reg.SetValueEx(key, VALUE_NAME, 0, reg.REG_SZ, data)
        if _get(reg, key) != data:  # another writer changed it between our write and the read-back
            _say("kayıt doğrulanamadı: değer başka biri tarafından değişti")
            return 3
    _say("kaydedildi" if old is None else "kaydedildi (eski kayıt değiştirildi)")
    return 0


def _ours(old, new) -> bool:
    """Both have the form `command` gives and differ in the code folder only (and so maybe in -B). Compares
    text only. The Python must be on a drive of this PC ("C:..."): a look at a network share, in any spelling,
    would already reach that server."""
    a, b = ([] if type(v) is not str else v.replace("/", "\\").lower().split('"') for v in (old, new))
    return (len(a) == len(b) == 7 and a[3].endswith("\\jarvis\\face\\watch.py")
            and a[1][1:2] == ":" and a[2] in (" ", NO_BYTECODE.lower()) and a[:2] + a[4:] == b[:2] + b[4:])


def renew(folder, reg=None) -> None | Refused:
    """Point an existing logon entry at `folder`, the stored version that is active now; never raises.

    None: the entry names it, or there is no entry (adding one stays the operator's choice). Refused: the
    entry was left as it is, because `folder` is no marked copy, the entry is not one of ours for the same
    home and Python ("other"), or the registry failed. Call it again at the next start then."""
    try:
        home = app_home.find(folder)
        if type(home) is not app_home.Home or not home.marked:
            return Refused("root")
        if reg is None:
            import winreg as reg
        try:
            key = reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_QUERY_VALUE | reg.KEY_SET_VALUE)
        except FileNotFoundError:
            return None
        with key:
            old = _get(reg, key)
            if old is None:
                return None
            if type(old) is not str or old.count('"') != 6:
                return Refused("other")
            python = old.split('"')[1]
            if not _ours(old, command(python, code=folder, check=False)):  # first whose it is, then the disk
                return Refused("other")
            data = command(python, code=folder)
            if isinstance(data, Refused):
                return data
            if old != data:
                reg.SetValueEx(key, VALUE_NAME, 0, reg.REG_SZ, data)
                if _get(reg, key) != data:
                    return Refused("changed_meanwhile")
        return None
    except ImportError:
        return Refused("windows_only")
    except Exception as exc:
        return Refused(f"registry_{type(exc).__name__}")


def _remove_or_status(reg, word) -> int:
    access = reg.KEY_QUERY_VALUE | (reg.KEY_SET_VALUE if word == "remove" else 0)
    try:
        key = reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, access)
    except FileNotFoundError:
        _say("kayıt yok")
        return 0
    with key:
        old = _get(reg, key)
        if old is None:
            _say("kayıt yok")
            return 0
        if word == "status":
            _say(f"kayıtlı: {_one_line(old)}")
            return 0
        try:
            reg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:  # removed concurrently: the outcome is the same
            _say("kayıt yok")
            return 0
    _say("kayıt silindi")
    return 0


def main(argv=None, reg=None, python_exe=None, root=None) -> int:
    try:
        args = sys.argv[1:] if argv is None else list(argv)
    except TypeError:
        args = []
    if len(args) != 1 or args[0] not in WORDS:
        _say(USAGE)
        return 2
    word = args[0]
    if reg is None:
        try:
            import winreg
        except ImportError:
            _say("yalnız Windows")
            return 2
        reg = winreg
    data = command(python_exe, root) if word == "add" else None
    if isinstance(data, Refused):
        _say(f"reddedildi: {data.reason}")
        return 2
    try:
        return _add(reg, data) if word == "add" else _remove_or_status(reg, word)
    except Exception as exc:  # class name and number only: the message may carry a path
        _say(f"kayıt hatası: {type(exc).__name__} {getattr(exc, 'winerror', None)}")
        return 3


if __name__ == "__main__":
    sys.exit(main())
