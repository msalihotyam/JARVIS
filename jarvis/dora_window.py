"""CUSEDORA1: is this window / process / path Dora? One pure, fail-closed classifier.

``is_dora(title, process_name, path, extra_terms)`` -> bool. True when any field holds
the built-in term "dora" or an extra term, folded like dora_screen's letters skeleton
(case, Turkish ı/İ/ş..., accents, lookalikes, separators). Any doubt is True: a non-str
or over-long field, a malformed term list, the Refused marker, an internal error.
``load_terms(path)`` reads Salih's extra-term list (UTF-8, one term per line, <= 64 KiB)
and returns the terms or Refused. Extra terms only add; "dora" is never removed.
Nothing here raises, logs, prints or touches the network.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from jarvis.dora_screen import _norm, _skeleton

BUILTIN = "dora"
MAX_FIELD = 1024  # chars, per field and per term
MAX_LIST_BYTES = 64 * 1024
# bytes a text list never needs; NUL and other C0 controls mean "not this file"
_BAD_BYTES = frozenset(range(32)) - {9, 10, 13}


@dataclass(frozen=True)
class Refused:
    reason: str


def _fold(text: str) -> str:
    return _skeleton(_norm(text)[0])[0]


def _terms(extra_terms) -> list[str] | None:
    """Folded terms, built-in first; None = malformed (caller folds it to Dora)."""
    if type(extra_terms) not in (tuple, list):
        return None
    out = [BUILTIN]
    for t in extra_terms:
        if type(t) is not str or len(t) > MAX_FIELD:
            return None
        f = _fold(t)
        if not f:  # a term with no letters would be meaningless; doubt
            return None
        out.append(f)
    return out


def is_dora(title: object, process_name: object, path: object,
            extra_terms: object = ()) -> bool:
    """True = Dora (refuse to act or capture). Unknown is Dora."""
    try:
        terms = _terms(extra_terms)
        if terms is None:
            return True
        for field in (title, process_name, path):
            if type(field) is not str or len(field) > MAX_FIELD:
                return True
            folded = _fold(field)
            if any(t in folded for t in terms):
                return True
        return False
    except Exception:  # fail closed
        return True


def load_terms(path: object) -> tuple[str, ...] | Refused:
    """The extra terms of a small UTF-8 list file, or Refused (fail closed)."""
    try:
        if type(path) is not str and not isinstance(path, Path):
            return Refused("path")
        text = str(path)
        if not text or len(text) > MAX_FIELD or text[:2].replace("/", "\\") == "\\\\":
            return Refused("path")  # UNC / device prefixes could reach the network
        if not stat.S_ISREG(os.stat(text).st_mode):
            return Refused("not_file")  # a device (CON, NUL) or folder is never read
        with open(text, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return Refused("not_file")
            data = f.read(MAX_LIST_BYTES + 1)
        if len(data) > MAX_LIST_BYTES:
            return Refused("oversize")
        if any(b in _BAD_BYTES for b in data):
            return Refused("bytes")
        lines = data.decode("utf-8").split("\n")
        terms = tuple(t for t in (ln.strip() for ln in lines) if t)
        if _terms(terms) is None:
            return Refused("term")
        return terms
    except UnicodeDecodeError:
        return Refused("decode")
    except Exception:  # fail closed: unreadable, missing, denied
        return Refused("unreadable")
