"""SVCAUTOSTART1: start the service watcher at Windows logon, per user.

    python -m jarvis.face.autostart add|remove|status

One value named JARVIS under the current user's Run key, written with the stdlib winreg only
(imported lazily, so importing this module works on any OS). Nothing in the app imports this
module; the operator runs it by hand. Exit codes: 0 ok, 2 usage or refusal, 3 registry error.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import jarvis.app_home as app_home

ROOT = Path(__file__).resolve().parents[2]  # the same rule as launch.ROOT
WATCH = Path(__file__).resolve().with_name("watch.py")  # run as a file: a Run value has no working directory
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "JARVIS"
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


def command(python_exe=None, root=None) -> str | Refused:
    """The Run value data: "<pythonw>" "<watch.py>" --root "<root>", every path quoted; a path with a
    quote, a line break or a NUL is refused. Not -m: a logon start has no cwd to find jarvis in.

    Run from a marked copy (a stored version), it is that version's watch.py with the copy's home as root, and
    no other root; `add` from the version that is active replaces the value of the one before it."""
    try:
        home = app_home.find(ROOT)
        if type(home) is not app_home.Home:
            return Refused("root")
        pythonw = Path(python_exe or sys.executable).with_name("pythonw.exe")
        root = Path(root or home.path)
        if home.marked and root != home.path:
            return Refused("root")
        if any(c in str(p) for p in (pythonw, WATCH, root) for c in '"\r\n\0'):
            return Refused("path")
        if not pythonw.is_file():
            return Refused("pythonw_missing")
    except (OSError, TypeError, ValueError):
        return Refused("path")
    tail = "\\" if str(root).endswith("\\") else ""  # C:\ or \\srv\share\: "C:\" would escape the closing quote
    return f'"{pythonw}" "{WATCH}" --root "{root}{tail}"'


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
