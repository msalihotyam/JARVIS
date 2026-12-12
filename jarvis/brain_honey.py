"""Bait token in the brain's read root (HONEYTOK1).

prepare(root) runs at each service start: it writes a fresh random token to the one reserved file
build/brain_honey/bait.txt under the brain's read root, replacing the old file atomically, and returns
a Honey that keeps the token in memory. The token is never in the repo, argv, env, a log, a row or a
message: repr, str and logs show only digest(). The brain tool server reads the file itself with
load(); the tool server refuses a tool result or write_output that carries the token, and brain_port stops
a reply that carries it (or the runtime's STOP_MARK) as security_stop. A root under a protected name
(data, .jarvis, .git, .env*) is refused, so the bait never lives there. Threat model: a misbehaving or
prompt-injected brain; a local same-user attacker is out of scope. No public function raises.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

RESERVED = ("build", "brain_honey")
FILE = "bait.txt"
RELATIVE = "/".join(RESERVED + (FILE,))
TOKEN = re.compile(rb"[A-Za-z0-9_-]{32}")  # token_urlsafe(24): raw and JSON-escaped forms are the same text
MAX_BAIT_BYTES = 256
STOP_MARK = "HONEYTOK1_SECURITY_STOP"  # the runtime's reply when a tool call of the turn was a security_stop
_PROTECTED = ("data", ".jarvis", ".git")
_LOCK = threading.Lock()  # one prepare at a time in this process: each one reads back its own token


@dataclass(frozen=True)
class Refused:
    reason: str  # prepare: bait_unavailable; load: missing | bad_bait


class Honey:
    """The in-memory token. Only hit(), trips(), digest() and the stop count are exposed."""

    def __init__(self, token, path, prepared_at):
        self._token = token
        self._raw = token.encode("ascii")
        self.path = path
        self.prepared_at = prepared_at
        self._stops = 0
        self._lock = threading.Lock()

    def __repr__(self):
        return "Honey(" + self.digest() + ")"

    __str__ = __repr__

    def digest(self):
        return hashlib.sha256(self._raw).hexdigest()[:12]

    @property
    def stops(self):
        return self._stops

    def hit(self, value):
        """True when value (exact str, bytes or bytearray) holds the token; a failing check is a hit."""
        try:
            if type(value) is str:
                return self._token in value
            if type(value) in (bytes, bytearray):
                return self._raw in value
            return False
        except Exception:  # noqa: BLE001 - fail closed
            return True

    def trips(self, text, cli=None):
        """brain_port's stop hook: STOP_MARK or the token in the reply or the CLI stdout counts one stop."""
        try:
            hit = (type(text) is str and STOP_MARK in text) or self.hit(text) or (cli is not None and self.hit(cli))
        except Exception:  # noqa: BLE001 - fail closed
            hit = True
        if hit:
            with self._lock:
                self._stops += 1
        return bool(hit)


def prepare(root, *, rand=secrets.token_urlsafe, clock=time.time):
    """A fresh bait under root, the old one replaced atomically: a Honey, else Refused("bait_unavailable")."""
    try:
        with _LOCK:
            return _prepare(root, rand, clock)
    except Exception:  # noqa: BLE001 - no bait, no brain (K130)
        return Refused("bait_unavailable")


def load(root):
    """The bait already under root: a Honey, Refused("missing") or Refused("bad_bait"); never raises."""
    try:
        return _load(root)
    except Exception:  # noqa: BLE001
        return Refused("bad_bait")


def _root(root):
    if type(root) is not str or not root or "\x00" in root:
        return None
    base = Path(root)
    if not base.is_absolute() or ".." in base.parts or not base.is_dir() or _reparse(base):
        return None
    return base


def _reparse(path):
    """A symlink, a junction or any other reparse point counts as linked; a stat failure too (fail closed)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _protected(base):
    return any(p.lower() in _PROTECTED or p.lower().startswith(".env") for p in base.parts)


def _linked(base):
    folder = base.joinpath(*RESERVED)
    return any(_reparse(p) for p in (base, base / RESERVED[0], folder, folder / FILE))


def _prepare(root, rand, clock):
    base = _root(root)
    if base is None or _protected(base):
        return Refused("bait_unavailable")
    token = rand(24)
    if type(token) is not str or TOKEN.fullmatch(token.encode("ascii")) is None:
        return Refused("bait_unavailable")
    folder = base.joinpath(*RESERVED)
    if _linked(base):  # before mkdir too: a linked build/ would put the folder outside the root
        return Refused("bait_unavailable")
    folder.mkdir(parents=True, exist_ok=True)
    if _linked(base) or not folder.is_dir():
        return Refused("bait_unavailable")
    fd, tmp = tempfile.mkstemp(prefix=".bait-", suffix=".tmp", dir=str(folder))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(token.encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, folder / FILE)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    got = _load(str(base))
    if type(got) is not Honey or not secrets.compare_digest(got._raw, token.encode("ascii")):
        return Refused("bait_unavailable")
    return Honey(token, str(folder / FILE), clock())


def _load(root):
    base = _root(root)
    if base is None:
        return Refused("bad_bait")
    path = base.joinpath(*RESERVED, FILE)
    if not os.path.lexists(path):
        return Refused("missing")
    if _linked(base) or not path.is_file():
        return Refused("bad_bait")
    with open(path, "rb") as f:
        raw = f.read(MAX_BAIT_BYTES + 1)
    if len(raw) > MAX_BAIT_BYTES or TOKEN.fullmatch(raw) is None:  # byte-level: exactly the token, nothing else
        return Refused("bad_bait")
    return Honey(raw.decode("ascii"), str(path), None)
