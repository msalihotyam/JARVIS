"""STTENGINE1FIX2 (ÖN K63): the ONE engine configuration file and its ONE loader.

* The file is <home>\\.jarvis\\engines.json (spec A1/A3, a protected place); load(path) only reads it, never writes.
* Top-level keys: "stt" and "tts" only; anything else refuses the whole file.
* A broken or unreadable file gives ((), reason) for every engine; a broken section only for its own engine.
  A missing file or a missing section is ((), ""): that engine is simply off, silently.
* "stt" -> ((venv, script, model_dir), ""). "tts" -> ((venv, script, model_dir, voice), "") (TTSENGINE1): the
  same path rules as stt plus a voice name matching ^[A-Za-z0-9_.-]{1,64}$.
* No environment override: the location comes from engines_path(home) alone.
"""
from __future__ import annotations

import json
import os

FILE_RELATIVE = (".jarvis", "engines.json")
SECTIONS = ("stt", "tts")
MAX_FILE_BYTES = 64 * 1024
MAX_PATH = 260
STT_KEYS = ("python", "script", "model_dir")
TTS_KEYS = ("python", "script", "model_dir", "voice")
MAX_VOICE = 64
# TTSENGINE1: ^[A-Za-z0-9_.-]{1,64}$ spelled out (ASCII only; str.isalnum would accept other scripts)
_VOICE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
# STTENGINE1: the venv's own interpreter, as engine_proc derives it from the venv folder
_VENV_PYTHON = ("scripts", "python.exe") if os.name == "nt" else ("bin", "python")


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


def _tts(node) -> tuple[tuple, str]:
    """((venv, script, model_dir, voice), "") for a valid tts section, else ((), reason). Never raises.
    The three paths follow the stt rules exactly (_stt itself checks them); voice is ^[A-Za-z0-9_.-]{1,64}$."""
    if type(node) is not tuple:
        return (), "wrong_type"
    got: dict = {}
    for key, value in node:
        if key in got:
            return (), "duplicate_key"
        if key not in TTS_KEYS:
            return (), "unknown_key"
        got[key] = value
    if len(got) != len(TTS_KEYS):
        return (), "missing_key"
    voice = got["voice"]
    if type(voice) is not str:
        return (), "wrong_type"
    if not 0 < len(voice) <= MAX_VOICE or not set(voice) <= _VOICE_CHARS:
        return (), "bad_value"
    paths, reason = _stt(tuple((key, got[key]) for key in STT_KEYS))
    return ((*paths, voice), "") if not reason else ((), reason)


_PARSERS = {"stt": _stt, "tts": _tts}


def _all(reason: str) -> dict[str, tuple[tuple, str]]:
    return {name: ((), reason) for name in SECTIONS}


def _reject_constant(name: str) -> None:
    raise ValueError("non-finite number")


def _finite_float(text: str) -> float:
    value = float(text)
    if abs(value) == float("inf"):  # 1e999 overflows to Infinity without the literal
        raise ValueError("non-finite number")
    return value


def engines_path(home: str | None = None) -> str:
    """<home>\\.jarvis\\engines.json; home defaults to the user's profile folder. No environment override."""
    return os.path.join(os.path.expanduser("~") if home is None else home, *FILE_RELATIVE)


def load(path: object) -> dict[str, tuple[tuple, str]]:
    """{"stt": (value, reason), "tts": (value, reason)} from the engines file. Only reads; never raises."""
    try:
        path = os.fspath(path)
    except Exception:  # None, a number, any other non-path object, or a path object whose __fspath__ fails
        return _all("bad_path")
    try:
        if type(path) is not str or len(path) > MAX_PATH or "\x00" in path or not _absolute(path) \
                or os.path.normpath(path) != path \
                or tuple(os.path.normcase(path).split(os.sep)[-2:]) != FILE_RELATIVE:
            return _all("bad_path")
        if not os.path.lexists(path):
            return _all("")
        # a symlink or junction on the file, .jarvis or any parent resolves elsewhere: refused
        if os.path.islink(path) or os.path.normcase(os.path.realpath(path)) != os.path.normcase(path):
            return _all("link_path")
        with open(path, "rb") as f:
            if os.fstat(f.fileno()).st_size > MAX_FILE_BYTES:
                return _all("too_large")
            raw = f.read(MAX_FILE_BYTES + 1)
    except (OSError, ValueError, TypeError):
        return _all("unreadable")
    if len(raw) > MAX_FILE_BYTES:
        return _all("too_large")
    try:  # objects stay (key, value) tuples so duplicate keys are seen; a BOM is malformed JSON
        tree = json.loads(raw.decode("utf-8"), object_pairs_hook=tuple,
                          parse_constant=_reject_constant, parse_float=_finite_float)
    except UnicodeDecodeError:
        return _all("not_utf8")
    except (ValueError, RecursionError):
        return _all("malformed")
    if type(tree) is not tuple:
        return _all("wrong_type")
    sections: dict = {}
    for key, node in tree:
        if key not in _PARSERS:
            return _all("unknown_key")
        if key in sections:
            return _all("duplicate_key")
        sections[key] = node
    return {name: _PARSERS[name](sections[name]) if name in sections else ((), "") for name in SECTIONS}
