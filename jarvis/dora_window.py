"""CUSEDORA1: is this window / process / path Dora? One pure, fail-closed classifier.

``is_dora(title, process_name, path, extra_terms)`` -> bool. True when any field holds
the built-in term "dora" or an extra term, folded like dora_screen's letters skeleton
(case, Turkish ı/İ/ş..., accents, lookalikes, separators). Any doubt is True: a non-str
or over-long field, a malformed term list, the Refused marker, an internal error.
``load_terms(path)`` reads Salih's extra-term list (a drive-absolute local path; UTF-8,
one term per line split at LF, CR, CRLF, NEL, U+2028 or U+2029, a leading BOM
dropped, <= 64 KiB; any other C0 control byte, VT, FF and 0x1c-0x1e too, refuses it)
and returns the terms or Refused. Extra terms only add; "dora" is never removed.
Nothing here raises, logs, prints or touches the network.
"""
from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from jarvis.dora_screen import _LEET, _norm, _skeleton

BUILTIN = "dora"
_DRIVE_ABS = re.compile(r"[A-Za-z]:[\\/](?![\\/])")
# reparse point (link), offline, recall-on-open, recall-on-data-access (cloud placeholder)
_REMOTE_ATTRS = 0x400 | 0x1000 | 0x40000 | 0x400000
# Hangul fillers are letters to isalnum but print blank ('doㅤra'); one-char maps
# only, so a term found in a field is still found after folding both
_BLANK = dict.fromkeys((0x115F, 0x1160, 0x3164, 0xFFA0))
_FOLD = {**_LEET, 0x0251: "a", ord("l"): "i"}  # ɑ, and l / capital I
MAX_FIELD = 1024  # chars, per field and per term
MAX_LIST_BYTES = 64 * 1024
# bytes a text list never needs; NUL and other C0 controls mean "not this file"
_BAD_BYTES = frozenset(range(32)) - {9, 10, 13}


@dataclass(frozen=True)
class Refused:
    reason: str


def _drive_type(letter: str) -> int:
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(letter + ":\\")


def _fold(text: str) -> str:
    # leet again: _skeleton's hex-run exemption depends on context, so a term and the
    # field holding it could fold the same digits differently ('10050123' vs 'x10050123')
    return _skeleton(_norm(text)[0].translate(_BLANK))[0].translate(_FOLD)


def _terms(extra_terms) -> list[str] | None:
    """Folded terms, built-in first; None = malformed (caller folds it to Dora)."""
    if type(extra_terms) not in (tuple, list):
        return None
    out = [BUILTIN]
    for t in tuple(extra_terms):  # one snapshot: another thread's edit cannot skip a term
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
        # 'rn' reads as 'm' ('rnurat'): each m of the term (its rn written as m) matches
        # m or rn in the field, which is never contracted, so neither a plain hit
        # ('kadir' in 'kadirnet') nor an rn at a term boundary ('rnimarnot') is lost
        pats = [re.compile("(?:m|rn)".join(map(re.escape, t.replace("rn", "m").split("m"))))
                for t in terms]
        for field in (title, process_name, path):
            if type(field) is not str or len(field) > MAX_FIELD:
                return True
            folded = _fold(field)
            if any(p.search(folded) for p in pats):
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
        # only a drive-absolute path: \\host, \??\UNC\, \\?\, root- or drive-relative
        # forms could reach the network or resolve somewhere unexpected
        if len(text) > MAX_FIELD or not _DRIVE_ABS.match(text) or _drive_type(text[0]) != 3:
            return Refused("path")  # 3 = DRIVE_FIXED; a mapped/subst network drive is not
        # root first: lstat follows links in parent folders, so each folder is checked before
        # anything below it is touched (a link or cloud placeholder could reach the network)
        for part in reversed((Path(text), *Path(text).parents)):
            st = os.lstat(part)
            if st.st_file_attributes & _REMOTE_ATTRS:
                return Refused("not_file")  # stop: nothing below a link is looked up
        if not stat.S_ISREG(st.st_mode):
            return Refused("not_file")  # a device (CON, NUL), folder or link is never read
        with open(text, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return Refused("not_file")
            data = f.read(MAX_LIST_BYTES + 1)
        if len(data) > MAX_LIST_BYTES:
            return Refused("oversize")
        if any(b in _BAD_BYTES for b in data):
            return Refused("bytes")
        lines = data.decode("utf-8-sig").splitlines()  # CR, NEL, U+2028/9 too, never glued
        terms = tuple(t for t in (ln.strip() for ln in lines) if t)
        if _terms(terms) is None:
            return Refused("term")
        return terms
    except UnicodeDecodeError:
        return Refused("decode")
    except Exception:  # fail closed: unreadable, missing, denied
        return Refused("unreadable")
