"""DORASHOT1: does the window have to ask before it sends a screenshot? One pure rule.

``ask_first(windows, terms)`` -> ``Ask`` or None. Salih decides himself what he sends (22 Dec
2026: "1 B", do not block, ask once), so the only results are "ask" and "nothing to ask":
there is no refusal here, and the answer "Gönder" always sends.
``windows``: a list or tuple of (title, process name, path) of the visible windows, listed by
the caller; None in a field = the caller could not read it, and a list with nothing but None
was not read at all. ``terms``: what ``dora_window.load_terms`` returned. Doubt about the list
or the terms asks ("unknown"); a window that is merely untitled or unfamiliar does not.
DORASHOT2: ``look()`` lists the windows on the screen itself (titles and image paths, nothing is
opened) and answers with ``ask_first``. No public name raises, logs or touches the network.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from typing import Literal

from jarvis.dora_window import is_dora, load_terms

MAX_TITLE = 80
# controls, format (bidi, zero-width), lone surrogates, line / paragraph separators
_UNSHOWN = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))


@dataclass(frozen=True)
class Ask:
    """Ask Salih once. ``title`` is the Dora window's, or "" (untitled, or reason unknown)."""
    reason: Literal["dora", "unknown"]
    title: str = ""


_UNKNOWN = Ask("unknown")


def _clean(title: str) -> str:
    return "".join(islice((c for c in title if unicodedata.category(c) not in _UNSHOWN), MAX_TITLE))


def ask_first(windows: object, terms: object) -> Ask | None:
    """Ask = ask before sending, None = send without a question. Never a refusal."""
    try:
        if not isinstance(windows, (tuple, list)) or not isinstance(terms, (tuple, list)):
            return _UNKNOWN  # missing or failed list, or load_terms' Refused marker
        known = tuple(terms)  # one snapshot each: a later edit by the caller changes nothing
        rows = [tuple(w) if isinstance(w, (tuple, list)) else () for w in tuple(windows)]
        if not rows:  # a desktop always has a visible window: an empty list was not read
            return _UNKNOWN
        if is_dora("", "", "", known):  # a blank window holds no term, so the terms are bad
            return _UNKNOWN
        shown = []
        for row in rows:
            fields = ["" if f is None else f for f in row]
            if len(fields) != 3 or any(type(f) is not str for f in fields):
                return _UNKNOWN
            shown.append(fields)
        if all(f is None for row in rows for f in row):  # no field of any window was read
            return _UNKNOWN
        for title, process_name, path in shown:
            if is_dora(title, process_name, path, known):
                return Ask("dora", _clean(title))
        return None
    except Exception:  # doubt asks, it never blocks and never raises
        return _UNKNOWN


def _visible(windows: object) -> list[tuple[object, object, object]] | None:
    """(title, file name of the image, image) of each window that is not minimized; None = not read."""
    if not isinstance(windows, (tuple, list)):
        return None
    rows: list[tuple[object, object, object]] = []
    for window in tuple(windows):
        if type(window.minimized) is not bool:
            return None
        if not window.minimized:
            image = window.image
            name = image.replace("/", "\\").rpartition("\\")[2] if isinstance(image, str) else image
            rows.append((window.title, name, image))
    return rows


def look(list_windows: Callable[[], object] | None = None, terms_path: object = None) -> Ask | None:
    """The question for the screen as it is now: Ask, or None = send without a question.

    ``list_windows`` returns records with title, image and minimized (default: the desktop's visible
    windows). ``terms_path`` is an extra term list; None = only the built-in term."""
    try:
        if list_windows is None:
            from jarvis.desktop_win32 import Win32Desktop  # only when a screenshot is taken

            list_windows = Win32Desktop().windows
        terms = () if terms_path is None else load_terms(terms_path)
        return ask_first(_visible(list_windows()), terms)
    except Exception:  # a list that cannot be read asks
        return _UNKNOWN
