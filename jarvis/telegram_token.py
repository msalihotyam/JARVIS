"""Telegram bot token from Windows Credential Manager, read at service start.

The generic credential TARGET holds the token, so no token ever sits in a file. The
reader is injectable; the default one (CredReadW via ctypes) runs only on Windows and
only from this module. Nothing is cached, logged or written; no repr, str, format or
refusal reason ever carries the value.
"""

import ctypes
import dataclasses
import re
import sys

TARGET = "telegram-bot"
MIN_LEN, MAX_LEN = 30, 100
_SHAPE = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
_MASK = "Token(****)"
_ERROR_NOT_FOUND = 1168


@dataclasses.dataclass(frozen=True)
class Refused:
    """Why no token: "not_windows", "missing", "malformed" or "read_error" (never the input)."""

    reason: str


class Token:
    """The bot token; every text form is masked, value() returns it.

    Not a dataclass and no __dict__: asdict/astuple/vars/pickle of the token or of a record
    holding it never reach the text. The value sits in a closure, not an attribute, so an
    attribute walk (dir/getattr, inspect.getmembers) finds only a function. Copies are the
    same object, so dataclasses.asdict of an enclosing record keeps the masked Token.
    """

    __slots__ = ("_read",)

    def __init__(self, value):
        if hasattr(self, "_read"):  # a second t.__init__(x) would swap the value
            raise dataclasses.FrozenInstanceError("Token is immutable")
        object.__setattr__(self, "_read", lambda: value)

    def value(self):
        return self._read()

    def __repr__(self):
        return _MASK

    __str__ = __repr__

    def __format__(self, spec):
        return _MASK  # any spec: the default __format__ raises on a non-empty one

    def __setattr__(self, *args):
        raise dataclasses.FrozenInstanceError("Token is immutable")

    __delattr__ = __setattr__

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce_ex__(self, *args):
        raise TypeError("Token is not picklable")

    __reduce__ = __getstate__ = __reduce_ex__


def well_formed(text):
    """True only for an exact str: ASCII, MIN_LEN..MAX_LEN chars, digits ":" [A-Za-z0-9_-]."""
    return (type(text) is str and MIN_LEN <= len(text) <= MAX_LEN and text.isascii()
            and _SHAPE.fullmatch(text) is not None)


def read_token(reader=None):
    """Token, or Refused(reason). reader(target) -> str | None (None = no credential)."""
    if reader is None:
        if sys.platform != "win32":
            return Refused("not_windows")
        reader = _cred_read
    try:
        raw = reader(TARGET)
    except Exception:  # the exception text may hold the value: drop it, keep only the reason
        return Refused("read_error")
    if raw is None:
        return Refused("missing")
    if not well_formed(raw):
        return Refused("malformed")
    return Token(raw)


def decode_blob(blob):
    """The credential blob as text: cmdkey/CredWrite store UTF-16LE, UTF-8 is accepted too.

    The first well-formed reading wins; otherwise the first decodable one (or "") so the
    caller refuses it as malformed. Never raises.
    """
    if type(blob) is not bytes:
        return ""
    texts = []
    for enc in ("utf-16-le", "utf-8"):
        try:
            texts.append(blob.decode(enc))
        except UnicodeDecodeError:
            continue
    return next((t for t in texts if well_formed(t)), texts[0] if texts else "")


def _cred_read(target):
    """Default reader (Windows only): the generic credential's text, None when not found.

    Any other failure raises; read_token turns it into "read_error".
    """
    from ctypes import wintypes

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                    ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    advapi.CredFree.restype = None
    p = ctypes.POINTER(CREDENTIALW)()
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(p)):  # 1 = CRED_TYPE_GENERIC
        if ctypes.get_last_error() == _ERROR_NOT_FOUND:
            return None
        raise OSError("CredReadW failed")
    try:
        blob = ctypes.string_at(p.contents.CredentialBlob, p.contents.CredentialBlobSize)
    finally:
        advapi.CredFree(p)
    return decode_blob(blob)
