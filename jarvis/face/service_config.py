"""FACECONF1: the service's own settings file, parsed strictly.

* The file is <root>\\talk\\state\\service.json; load(path) opens nothing else and only reads it.
* A missing file gives the defaults; an unreadable, oversized, non-UTF-8 or malformed file is a Refusal.
* Fields: net.port, net.remote_bind (an IPv4 literal in 100.64.0.0/10, or "" = remote off),
  net.blob_cap_bytes, telegram.enabled, brain_live. Loopback is not a field: the service always binds it.
* Refusals name the field, never the value. The file never holds secrets: a key that looks like one is
  refused as "secret_in_config".
* brain_live and telegram_live are lenient: only JSON true turns one on; any other value is read as off, never
  refused, and counted by the host. telegram_chat is lenient too: an int (not a bool) in 1..2**52, anything else
  is read as 0 (Telegram off) and counted. The bot's secret never lives in this file.
* STTENGINE1FIX: the dictation engine (python, script, model_dir) is NOT in this file. It lives in its own protected
  file <home>\\.jarvis\\stt.json (spec A1/A3), read only by load_stt(); a broken one only turns the engine off and
  can never stop the service, because the host's start check reads service.json alone.
"""
from __future__ import annotations

import ipaddress
import json
import os
import unicodedata
from dataclasses import dataclass

RELATIVE = ("talk", "state", "service.json")
MAX_FILE_BYTES = 64 * 1024
MAX_PATH = 260
PORT_MIN, PORT_MAX = 1024, 65535
MB = 1024 * 1024
BLOB_CAP_MAX = 100 * MB
_REMOTE = ipaddress.IPv4Network("100.64.0.0/10")
_SECRET_WORDS = ("token", "key", "secret", "passw", "credential")
_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{p}{n}" for p in ("COM", "LPT") for n in "0123456789"}
_PROTECTED = {".claude", ".github", ".git", ".jarvis", "data"}  # the settings file never lives under these
_BAD_CHARS = set('<>"|?*/:~')
# field -> expected type; nested dicts are sections
_SCHEMA = {"net": {"port": int, "remote_bind": str, "blob_cap_bytes": int}, "telegram": {"enabled": bool},
           "brain_live": bool, "telegram_live": bool, "telegram_chat": int}
_LENIENT = ("brain_live", "telegram_live", "telegram_chat")
CHAT_MAX = 2**52
STT_KEYS = ("python", "script", "model_dir")
STT_RELATIVE = (".jarvis", "stt.json")
# STTENGINE1: the venv's own interpreter, as engine_proc derives it from the venv folder
_VENV_PYTHON = ("scripts", "python.exe") if os.name == "nt" else ("bin", "python")


@dataclass(frozen=True)
class Refusal:
    reason: str
    field: str = ""


@dataclass(frozen=True)
class ServiceConfig:
    port: int = 48117
    remote_bind: str = ""  # "" = remote off
    blob_cap_bytes: int = 25 * MB
    telegram_enabled: bool = False
    brain_live: bool = False  # the real brain; off unless the file says JSON true
    brain_live_ignored: bool = False  # brain_live was present but not a JSON bool: read as off, counted by the host
    telegram_live: bool = False  # K24: the Telegram wiring; off unless the file says JSON true
    telegram_live_ignored: bool = False
    telegram_chat: int = 0  # the one allowed private chat; 0 = none (Telegram off)
    telegram_chat_ignored: bool = False


def _absolute(path: str) -> bool:
    if os.name == "nt":  # a plain drive path only: no UNC, no \\?\, no drive-relative
        return path[:1].isascii() and path[:1].isalpha() and path[1:3] == ":\\"
    return path.startswith("/")


def _stt(node) -> tuple[tuple, str]:
    """((venv, script, model_dir), "") for a valid stt section, else ((), reason). Never raises."""
    if type(node) is not tuple:
        return (), "wrong_type"
    got: dict = {}
    for key, value in node:
        if key in got:
            return (), "duplicate_key"
        if key not in STT_KEYS:
            return (), "unknown_key"
        got[key] = value
    if len(got) != len(STT_KEYS):
        return (), "missing_key"
    for key in STT_KEYS:
        path = got[key]
        if type(path) is not str:
            return (), "wrong_type"
        if not path or len(path) > MAX_PATH or "\x00" in path:
            return (), "bad_value"
        if not _absolute(path):
            return (), "relative_path"
        if os.path.normpath(path) != path:  # ".", "..", doubled or trailing separators: one plain spelling only
            return (), "bad_value"
        try:
            there = os.path.isdir(path) if key == "model_dir" else os.path.isfile(path)
            # a symlink or junction anywhere in the path resolves elsewhere (an 8.3 short name too: refused)
            linked = os.path.normcase(os.path.realpath(path)) != os.path.normcase(os.path.normpath(path))
        except (OSError, ValueError):
            return (), "unreadable_path"
        if not there:
            return (), "missing_path"
        if linked or os.path.islink(path):
            return (), "link_path"
    python = os.path.normcase(got["python"])
    bin_dir = os.path.dirname(python)
    if (os.path.basename(bin_dir), os.path.basename(python)) != _VENV_PYTHON:
        return (), "python_not_in_venv"
    return (os.path.dirname(os.path.dirname(got["python"])), got["script"], got["model_dir"]), ""


def _valid_part(part: str) -> bool:
    if not part or part in (".", "..") or part[-1] in ". " or not (part.isascii() and part.isprintable()):
        return False
    if any(c in _BAD_CHARS for c in part) or part.casefold() in _PROTECTED:
        return False
    return part.split(".")[0].rstrip(" ").upper() not in _RESERVED


def _check_path(path: object) -> str | None:
    """A plain local drive path X:\\...\\talk\\state\\service.json, else None."""
    try:
        path = os.fspath(path)
    except TypeError:
        return None
    if type(path) is not str or not 3 < len(path) <= MAX_PATH:
        return None
    if not (path[0].isascii() and path[0].isalpha() and path[1:3] == ":\\"):
        return None  # relative, drive-relative, UNC, \\?\ and \\.\ prefixes all fail here
    parts = path[3:].split("\\")
    if tuple(parts[-3:]) != RELATIVE or not all(_valid_part(p) for p in parts):
        return None
    return path


def _name(key: str) -> str:
    """The key as a field name when it is a short plain identifier; otherwise a placeholder."""
    return key if key.isascii() and key.isidentifier() and len(key) <= 32 else "?"


def _secret_like(key: str) -> bool:
    letters = "".join(c for c in unicodedata.normalize("NFKC", key).casefold() if c.isalpha())
    return any(word in letters for word in _SECRET_WORDS)


def _find_secret(tree) -> Refusal | None:
    stack = [(tree, "")]
    while stack:
        node, prefix = stack.pop()
        if type(node) is tuple:  # a JSON object, kept as its (key, value) pairs
            for key, value in node:
                if _secret_like(key):
                    return Refusal("secret_in_config", prefix + _name(key))
                stack.append((value, prefix + _name(key) + "."))
        elif type(node) is list:
            stack.extend((item, prefix) for item in node)
    return None


def _check_value(field: str, kind: type, value):
    if type(value) is not kind:  # bool is not int, float is not int
        return Refusal("wrong_type", field)
    if field == "net.port" and not PORT_MIN <= value <= PORT_MAX:
        return Refusal("bad_value", field)
    if field == "net.blob_cap_bytes" and not 1 <= value <= BLOB_CAP_MAX:
        return Refusal("bad_value", field)
    if field == "net.remote_bind" and value:
        try:
            address = ipaddress.IPv4Address(value)
        except ValueError:
            return Refusal("bad_value", field)
        if str(address) != value or address not in _REMOTE:
            return Refusal("bad_value", field)
    return None


def _fields(node, schema: dict, prefix: str, out: dict) -> Refusal | None:
    if type(node) is not tuple:
        return Refusal("wrong_type", prefix.rstrip(".") or "(root)")
    seen = set()
    for key, value in node:
        field = prefix + _name(key)
        if key in seen:
            return Refusal("duplicate_key", field)
        seen.add(key)
        if key not in schema:
            return Refusal("unknown_key", field)
        if field in _LENIENT:
            if field == "telegram_chat":
                good = type(value) is int and 1 <= value <= CHAT_MAX  # bool is not int here
                out[field], out[field + "_ignored"] = (value if good else 0), not good
                continue
            out[field] = value is True  # lenient: "true", 1, null, a list or an object are all off
            out[field + "_ignored"] = type(value) is not bool  # false is a valid off, not an ignored value
            continue
        if type(schema[key]) is dict:
            refusal = _fields(value, schema[key], field + ".", out)
        else:
            refusal = _check_value(field, schema[key], value)
            out[field] = value
        if refusal:
            return refusal
    return None


def _reject_constant(name: str) -> None:
    raise ValueError("non-finite number")


def parse(raw: bytes) -> ServiceConfig | Refusal:
    if len(raw) > MAX_FILE_BYTES:
        return Refusal("too_large")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return Refusal("not_utf8")
    try:  # objects stay (key, value) tuples so duplicates and nesting are checked with their field names
        tree = json.loads(text, object_pairs_hook=tuple, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return Refusal("malformed")
    out: dict = {}
    refusal = _find_secret(tree) or _fields(tree, _SCHEMA, "", out)
    if refusal:
        return refusal
    base = ServiceConfig()
    return ServiceConfig(port=out.get("net.port", base.port),
                         remote_bind=out.get("net.remote_bind", base.remote_bind),
                         blob_cap_bytes=out.get("net.blob_cap_bytes", base.blob_cap_bytes),
                         telegram_enabled=out.get("telegram.enabled", base.telegram_enabled),
                         brain_live=out.get("brain_live", base.brain_live),
                         brain_live_ignored=out.get("brain_live_ignored", base.brain_live_ignored),
                         telegram_live=out.get("telegram_live", base.telegram_live),
                         telegram_live_ignored=out.get("telegram_live_ignored", base.telegram_live_ignored),
                         telegram_chat=out.get("telegram_chat", base.telegram_chat),
                         telegram_chat_ignored=out.get("telegram_chat_ignored", base.telegram_chat_ignored))


def load(path: object) -> ServiceConfig | Refusal:
    """The settings in path (<root>\\talk\\state\\service.json); a missing file gives the defaults."""
    checked = _check_path(path)
    if checked is None:
        return Refusal("bad_path")
    try:
        with open(checked, "rb") as f:
            if os.fstat(f.fileno()).st_size > MAX_FILE_BYTES:
                return Refusal("too_large")
            raw = f.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return ServiceConfig()
    except (OSError, ValueError):
        return Refusal("unreadable")
    return parse(raw)


def stt_path(home: str | None = None) -> str:
    """<home>\\.jarvis\\stt.json; home defaults to the user's profile folder. No environment override."""
    return os.path.join(os.path.expanduser("~") if home is None else home, *STT_RELATIVE)


def load_stt(path: object) -> tuple[tuple, str]:
    """((venv, script, model_dir), "") from the protected stt file, else ((), reason). Only reads; never raises.

    A missing file is ((), "") - today's engine-less queue, silently. The whole file is the section.
    """
    try:
        path = os.fspath(path)
        if type(path) is not str or len(path) > MAX_PATH or "\x00" in path or not _absolute(path) \
                or os.path.normpath(path) != path \
                or tuple(os.path.normcase(path).split(os.sep)[-2:]) != STT_RELATIVE:
            return (), "bad_path"
        if not os.path.lexists(path):
            return (), ""
        # a symlink or junction on the file, .jarvis or any parent resolves elsewhere: refused
        if os.path.islink(path) or os.path.normcase(os.path.realpath(path)) != os.path.normcase(path):
            return (), "link_path"
        with open(path, "rb") as f:
            if os.fstat(f.fileno()).st_size > MAX_FILE_BYTES:
                return (), "too_large"
            raw = f.read(MAX_FILE_BYTES + 1)
    except (OSError, ValueError, TypeError):
        return (), "unreadable"
    if len(raw) > MAX_FILE_BYTES:
        return (), "too_large"
    try:
        tree = json.loads(raw.decode("utf-8"), object_pairs_hook=tuple, parse_constant=_reject_constant)
    except UnicodeDecodeError:
        return (), "not_utf8"
    except (ValueError, RecursionError):
        return (), "malformed"
    return _stt(tree)
