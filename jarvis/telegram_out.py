"""TGSEND1: network-free builder of Telegram Bot API request bodies.

Turns a mirror action (a plain mapping) into ``(method, body)`` for one of five
allowlisted Bot API methods (K30 added answerCallbackQuery; its text arrives already
filtered by the caller's TALKREDACT2 step). No token, no URL, no socket: the client that sends
the body owns the token and the upload. Every bad input becomes a ``Refusal``
with an ASCII reason code; no exception escapes ``build_request``.
TGFMT1B: a text action may carry ``entities`` (bold, italic, code, pre; UTF-16 offsets
into its text). They are checked against the text that is sent, never repaired.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field

from jarvis.tg_format import validate_entities

ALLOWED_METHODS = frozenset(
    {"sendMessage", "sendVoice", "sendPhoto", "sendDocument", "answerCallbackQuery"}
)
KIND_METHOD = {
    "text": "sendMessage",
    "approval": "sendMessage",
    "voice": "sendVoice",
    "photo": "sendPhoto",
    "document": "sendDocument",
    "answer": "answerCallbackQuery",
}
MEDIA_FIELD = {"sendVoice": "voice", "sendPhoto": "photo", "sendDocument": "document"}
MAX_TEXT = 4096
MAX_ANSWER_TEXT = 200
MAX_CALLBACK_BYTES = 64
MAX_PATH = 240
APPROVAL_BUTTON = "Open card"

_KEEP_CONTROLS = frozenset("\n\t")
_CALLBACK_RE = re.compile(r"[\x21-\x7e]+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_PATH_CHAR_RE = re.compile(r"[\x20-\x7e]+")
_SHORT_NAME_RE = re.compile(r"~[0-9]")
_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(10)}
    | {f"LPT{i}" for i in range(10)}
)
# Bot token shape (<bot id>:<35 char secret>), the Bot API host or any URL: never in output.
_LEAK_RE = re.compile(
    # Lookbehinds start each run once (linear on NFKC-expanded input); the scheme run may
    # begin with a digit: broader than RFC 3986, fail closed.
    r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{30,}|api\.telegram\.org|(?<![a-z0-9+.-])[a-z0-9+.-]+://"
    r"|www\.",
    re.IGNORECASE,
)
# Text and card_id only (a stored file path like "voice.ogg" is not shown): forms Telegram
# clients auto-link or resolve. Scheme runs are checked in code: a letter before the colon.
# mailto:x, http:\\x, host:8080, javascript:*x*. Not a scheme (TGLINKMD1): the colon is
# followed by whitespace/end, or by a markdown emphasis run (* _ ` | ) ]) that itself ends
# at whitespace/end, as in "**Toplam:** 5". Possessive: one linear scan per colon.
_SCHEME_RUN_RE = re.compile(r"(?<![\w+.-])([\w+.-]+):(?![*_`|)\]]*+(?:\s|\Z))")
_BARE_LINK_RE = re.compile(
    r"\w[.\u3002\uff0e\uff61][^\W\d_]{2}"  # t.me/x, evil.com, IDN, ideographic/fullwidth dots
    r"|\d{1,3}(?:\.\d{1,3}){3}"  # bare IPv4
)
# Default_Ignorable_Code_Point (DerivedCoreProperties) outside Cc/Cf/Cs: invisible, stripped.
# U+FE0F (emoji presentation selector) is deliberately kept so emoji render as sent.
_DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0E), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_BAD_PATH_CHARS = frozenset('*?"<>|')  # invalid in Windows file names


@dataclass(frozen=True)
class Refusal:
    reason: str

    def __str__(self) -> str:
        return f"refused: {self.reason}"


@dataclass(frozen=True)
class Request:
    method: str
    body: dict
    stripped: tuple[str, ...] = field(default=())


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def build_request(action: object, configured_chat_id: object) -> Request | Refusal:
    """Build one Bot API request from ``action`` for the configured chat only."""
    try:
        return _build(action, configured_chat_id)
    except _Refused as refused:
        return Refusal(refused.reason)
    except Exception:  # RecursionError and hostile mappings included: fail closed.
        return Refusal("invalid_input")


def _build(action: object, configured: object) -> Request:
    if not _is_int(configured):
        raise _Refused("bad_configured_chat_id")
    if not isinstance(action, Mapping):
        raise _Refused("action_not_mapping")
    chat_id = _required(action, "chat_id")
    if not _is_int(chat_id):
        raise _Refused("bad_chat_id_type")
    if chat_id != configured:
        raise _Refused("chat_id_mismatch")
    kind = _required(action, "kind")
    if not isinstance(kind, str) or kind not in KIND_METHOD:
        raise _Refused("unknown_kind")
    method = KIND_METHOD[kind]
    if "method" in action:
        asked = action["method"]
        if not isinstance(asked, str) or asked not in ALLOWED_METHODS:
            raise _Refused("method_not_allowed")
        if asked != method:
            raise _Refused("method_kind_mismatch")
    silent = action.get("silent", False)
    if not isinstance(silent, bool):
        raise _Refused("bad_silent_type")
    if "entities" in action and kind != "text":
        raise _Refused("entities_not_allowed")

    body: dict = {"chat_id": configured, "disable_notification": silent}
    stripped: tuple[str, ...] = ()
    if method == "answerCallbackQuery":
        body, stripped = _answer(action)
    elif method == "sendMessage":
        text, stripped = _clean_text(_required(action, "text"))
        body["text"] = text
        body["link_preview_options"] = {"is_disabled": True}
        if "entities" in action:
            body["entities"] = _entities(action["entities"], text, stripped)
        if kind == "approval":
            card_id = _card_id(_required(action, "card_id"))
            button = {"text": APPROVAL_BUTTON, "callback_data": card_id}
            body["reply_markup"] = {"inline_keyboard": [[button]]}
    else:
        body[MEDIA_FIELD[method]] = _file_record(_required(action, "file"))

    if method not in ALLOWED_METHODS:  # unreachable by construction; fail closed anyway
        raise _Refused("method_not_allowed")
    if _LEAK_RE.search(json.dumps(body, ensure_ascii=False)):
        raise _Refused("token_or_url_in_output")
    return Request(method, body, stripped)


def _is_int(value: object) -> bool:
    return type(value) is int  # bool and hostile int subclasses refused


def _required(action: Mapping, key: str) -> object:
    if key not in action:
        raise _Refused(f"missing_{key}")
    return action[key]


def _clean_text(value: object) -> tuple[str, tuple[str, ...]]:
    if type(value) is not str:  # hostile str subclasses (overridden __iter__) refused
        raise _Refused("bad_text_type")
    kept: list[str] = []
    removed: set[str] = set()
    for ch in value:
        if ch not in _KEEP_CONTROLS and _invisible(ch):
            removed.add(f"U+{ord(ch):04X}")
        else:
            kept.append(ch)
    text = "".join(kept)
    if not text.strip():
        raise _Refused("empty_text")
    # Telegram counts UTF-16 units; counting them is never below len(), so fail-closed.
    if len(text.encode("utf-16-le")) // 2 > MAX_TEXT:
        raise _Refused("text_too_long")
    _refuse_links(text)  # after the cap: regex input is bounded, all patterns linear
    return text, tuple(sorted(removed))


def _entities(value: object, text: str, stripped: tuple[str, ...]) -> list[dict]:
    """A fresh copy of the entities when every one of them fits the text that is sent."""
    if stripped:  # characters were removed, so the caller's offsets point elsewhere
        raise _Refused("entities_text_changed")
    if type(value) is not list or any(type(entity) is not dict for entity in value):
        raise _Refused("bad_entities_type")
    if validate_entities(text, value) is not None:  # link types end here: not in its allowlist
        raise _Refused("bad_entities")
    edges, at = {0}, 0
    for ch in text:
        at += 2 if ord(ch) > 0xFFFF else 1
        edges.add(at)
    if any(not {e["offset"], e["offset"] + e["length"]} <= edges for e in value):
        raise _Refused("entity_splits_character")
    return [dict(entity) for entity in value]


def _invisible(ch: str) -> bool:
    # Cc = controls (NUL...), Cf = format (bidi overrides, zero-width, BOM), Cs = surrogates.
    if unicodedata.category(ch) in ("Cc", "Cf", "Cs"):
        return True
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _DEFAULT_IGNORABLE)


def _refuse_links(value: str) -> None:
    folded = unicodedata.normalize("NFKC", value)  # NFKC: fullwidth forms
    # Marks (Indic/Thai vowel signs) and the kept U+FE0F are not word chars: dropping
    # them lets the letter-dot-letter check see marked IDN hosts and "evil\ufe0f.com".
    bare = "".join(c for c in folded if c != "\ufe0f" and unicodedata.category(c)[0] != "M")
    for form in (value, folded, bare):
        if _LEAK_RE.search(form) or _BARE_LINK_RE.search(form):
            raise _Refused("token_or_url_in_output")
        for run in _SCHEME_RUN_RE.finditer(form):
            if any(c.isalpha() for c in run.group(1)):  # "15:00" passes, "1mailto:x" not
                raise _Refused("token_or_url_in_output")


def _card_id(value: object) -> str:
    if type(value) is not str:
        raise _Refused("bad_card_id_type")
    if len(value.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise _Refused("card_id_too_long")
    if not _CALLBACK_RE.fullmatch(value):  # ASCII printable, no space, no bidi
        raise _Refused("bad_card_id")
    _refuse_links(value)
    return value


def _answer(action: Mapping) -> tuple[dict, tuple[str, ...]]:
    # No url (game links), no alert pop-up, no client-side cache: only the toast text.
    if "url" in action or "cache_time" in action or action.get("show_alert", False) is not False:
        raise _Refused("answer_field_not_allowed")
    body: dict = {"callback_query_id": _callback_query_id(_required(action, "callback_query_id")),
                  "show_alert": False}
    stripped: tuple[str, ...] = ()
    if "text" in action:
        text, stripped = _clean_text(action["text"])
        if len(text.encode("utf-16-le")) // 2 > MAX_ANSWER_TEXT:
            raise _Refused("answer_text_too_long")
        body["text"] = text
    return body, stripped


def _callback_query_id(value: object) -> str:
    if type(value) is not str:
        raise _Refused("bad_callback_query_id_type")
    if len(value.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise _Refused("callback_query_id_too_long")
    if not _CALLBACK_RE.fullmatch(value):  # ASCII printable: no space, no bidi, not empty
        raise _Refused("bad_callback_query_id")
    _refuse_links(value)
    return value


def _file_record(value: object) -> dict:
    if not isinstance(value, Mapping):
        raise _Refused("bad_file_record")
    sha = _required(value, "sha256")
    path = _required(value, "path")
    if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
        raise _Refused("bad_sha256")
    return {"sha256": sha, "path": _relative_path(path)}


def _relative_path(path: object) -> str:
    if type(path) is not str:  # a subclass could override replace()/split()
        raise _Refused("bad_path_type")
    if len(path) > MAX_PATH or not _PATH_CHAR_RE.fullmatch(path):
        raise _Refused("bad_path_chars")
    if _BAD_PATH_CHARS.intersection(path):
        raise _Refused("bad_path_chars")
    if ":" in path:  # drive letter or NTFS alternate data stream
        raise _Refused("path_colon")
    if path.startswith(("/", "\\")):  # absolute or UNC
        raise _Refused("path_absolute")
    parts = path.replace("\\", "/").split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise _Refused("path_traversal")
        if part != part.rstrip(" ."):  # Windows drops trailing dots/spaces: alias risk
            raise _Refused("path_trailing_dot_space")
        if _SHORT_NAME_RE.search(part):
            raise _Refused("path_short_name")
        if part.split(".")[0].rstrip(" ").upper() in _RESERVED:
            raise _Refused("path_reserved_name")
    return "/".join(parts)
