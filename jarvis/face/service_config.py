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
* VXMARK1: live_stage_root, live_work_root, live_delivery_root are the three folders of a real run. Lenient as
  well: a bad value is read as "" and counted. live_roots() is the one place that reads them, all or none.
* VYSIZE1: trial_passed, written by hand after a good trial, is lenient like brain_live: only JSON true lets the
  button of a real run stand on a medium or large plan too. It is read once, at the start of the service.
* VXALERT1: attention_live is lenient too: only JSON true lets the alert ladder send and show. pushover_live and
  telegram_live do nothing for an alert while it is off. Nothing writes it; Salih does, by hand.
* STTENGINE1FIX2: the dictation engine (python, script, model_dir) is NOT in this file. It lives in the protected
  engines file <home>\\.jarvis\\engines.json (spec A1/A3), read only by jarvis.engine_conf; a broken one only turns
  the engine off and can never stop the service, because the host's start check reads service.json alone.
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
           "brain_live": bool, "telegram_live": bool, "telegram_chat": int, "pushover_live": bool,
           "attention_live": bool,
           "trial_passed": bool, "live_stage_root": str, "live_work_root": str, "live_delivery_root": str}
_LIVE_ROOTS = ("live_stage_root", "live_work_root", "live_delivery_root")
_LENIENT = ("brain_live", "telegram_live", "telegram_chat", "pushover_live", "attention_live", "trial_passed",
            *_LIVE_ROOTS)
CHAT_MAX = 2**52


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
    pushover_live: bool = False  # PUSHRING2: the ring for a tier A alert; off unless the file says JSON true
    pushover_live_ignored: bool = False
    attention_live: bool = False  # VXALERT1: the alert ladder sends; off (silent) unless the file says JSON true
    attention_live_ignored: bool = False
    trial_passed: bool = False  # VYSIZE1: a real run may be medium or large too; off unless the file says JSON true
    trial_passed_ignored: bool = False
    telegram_chat: int = 0  # the one allowed private chat; 0 = none (Telegram off)
    telegram_chat_ignored: bool = False
    live_stage_root: str = ""  # VXMARK1: where a real run writes; all three "" = no real run at all
    live_stage_root_ignored: bool = False
    live_work_root: str = ""  # its records
    live_work_root_ignored: bool = False
    live_delivery_root: str = ""  # where the finished project folder goes
    live_delivery_root_ignored: bool = False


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


def _plain_folder(path: str) -> bool:
    """A plain absolute folder X:\\... on a drive of this computer, asked without any file access."""
    if not 3 < len(path) <= MAX_PATH or not (path[0].isascii() and path[0].isalpha() and path[1:3] == ":\\"):
        return False
    return all(_valid_part(part) for part in path[3:].split("\\"))


def live_roots(config: object, *, apart: tuple[object, ...] = (), code: object = None) -> tuple[str, str, str] | str | None:
    """The three folders of a real run (stage, work, delivery), read from the service config here and nowhere else.

    None when the config names none of them: no real run, everything as before. A word when one of them is
    missing or cannot be used (stage_root, work_root, delivery_root, folders_overlap): no real run either, and
    the row can say which. Each one must be there, must be no link, and must lie apart from the other two; the
    stage must lie apart from ``apart`` as well, the other two from ``code``, the folder of this program
    (work_root_in_code, delivery_root_in_code): the run itself would refuse them only after the click."""
    names = [(field.removeprefix("live_"), getattr(config, field, ""), getattr(config, field + "_ignored", False))
             for field in _LIVE_ROOTS]
    if all(value == "" and ignored is False for _, value, ignored in names):
        return None
    for word, value, _ in names:
        if type(value) is not str or not _plain_folder(value) or not os.path.isdir(value) \
                or os.path.normcase(os.path.realpath(value)) != os.path.normcase(value):
            return word
    stage, work, delivery = (value for _, value, _ in names)
    if any(_overlap(stage, os.path.realpath(str(place))) for place in apart):
        return "stage_root"
    for word, value in (("work_root_in_code", work), ("delivery_root_in_code", delivery)):
        if code is not None and _overlap(value, os.path.realpath(str(code))):
            return word
    if _overlap(stage, work) or _overlap(stage, delivery) or _overlap(work, delivery):
        return "folders_overlap"
    return stage, work, delivery


def _overlap(one: str, other: str) -> bool:
    """One is the other, or lies in it."""
    left, right = (os.path.normcase(path).rstrip("\\") + "\\" for path in (one, other))
    return left.startswith(right) or right.startswith(left)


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
            if field in _LIVE_ROOTS:
                good = type(value) is str and (value == "" or _plain_folder(value))
                out[field], out[field + "_ignored"] = (value if good else ""), not good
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
                         pushover_live=out.get("pushover_live", base.pushover_live),
                         pushover_live_ignored=out.get("pushover_live_ignored", base.pushover_live_ignored),
                         attention_live=out.get("attention_live", base.attention_live),
                         attention_live_ignored=out.get("attention_live_ignored", base.attention_live_ignored),
                         trial_passed=out.get("trial_passed", base.trial_passed),
                         trial_passed_ignored=out.get("trial_passed_ignored", base.trial_passed_ignored),
                         telegram_chat=out.get("telegram_chat", base.telegram_chat),
                         telegram_chat_ignored=out.get("telegram_chat_ignored", base.telegram_chat_ignored),
                         **{name: out[name] for field in _LIVE_ROOTS for name in (field, field + "_ignored")
                            if name in out})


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
