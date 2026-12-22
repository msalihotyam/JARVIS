"""AC3PREVIEW1: a checkpoint ref to a short, redacted, plain-text preview.

``build_preview(ref, read_diff, redact)`` returns a ``Preview`` (file list, line
counts, excerpt; at most ``PREVIEW_LIMIT`` characters) or a ``Refusal``; it never
raises. Both callables are passed in: ``read_diff(ref)`` returns the bytes of a
``git diff-tree -p --binary --no-renames`` and ``redact(text)`` an object whose
``flagged`` is False when the text may be shown. This module opens no file, runs
no process and makes no network call. Nothing in the running app imports it yet.

  - a protected path is listed by name and counts; its content is never shown;
  - a binary file is listed by name only;
  - a file whose changed or context lines are held shows the fixed line instead of
    its excerpt; a held preview shows the fixed line only.
"""

import re
from dataclasses import dataclass, field

from jarvis.brain_tools import protected_name
from jarvis.job_status import ELLIPSIS, INPUT_LIMIT, SECRET_LINE
from jarvis.work_plan import _protected

PREVIEW_LIMIT = 600
MAX_DIFF_BYTES = 4 * 1024 * 1024
#: A checkpoint ref, or the commit id the production apply returns.
_REF = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}"
                  r"|refs/jarvis/checkpoints/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[0-9]{1,9}")
_HEADER = "diff --git "
_ESCAPE = re.compile(rb"\\([0-7]{3}|.)")
_ESCAPED = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f",
            b"r": b"\r", b'"': b'"', b"\\": b"\\"}


@dataclass(frozen=True)
class Preview:
    text: str


@dataclass(frozen=True)
class Refusal:
    """No preview; reason is a stable machine code, never input text."""
    reason: str


@dataclass
class _File:
    path: str
    added: int = 0
    removed: int = 0
    binary: bool = False
    body: list = field(default_factory=list)  # every hunk line without its marker
    changed: list = field(default_factory=list)  # added and removed lines, marker kept


def _unescape(match):
    code = match.group(1)
    return bytes([int(code, 8)]) if len(code) == 3 else _ESCAPED[code]


def _unquote(name):
    """git writes a name with odd characters as a C string: "a/\\303\\247.txt"."""
    if not (len(name) > 1 and name[0] == name[-1] == '"'):
        return name
    return _ESCAPE.sub(_unescape, name[1:-1].encode("utf-8")).decode("utf-8", "replace")


def _path(line):
    """The one path of a header line, or None. Without renames both sides have the
    same length, so the middle is the separator whatever the name holds."""
    pair = line[len(_HEADER):]
    half = len(pair) // 2
    try:
        old, new = _unquote(pair[:half]), _unquote(pair[half + 1:])
    except (KeyError, ValueError):
        return None
    same = pair[half:half + 1] == " " and old[:2] == "a/" and new == "b/" + old[2:]
    return old[2:] if same else None


def _parse(text):
    """The files of a git diff in order, or None when a header is not understood."""
    files, in_hunk = [], False
    for line in text.split("\n"):
        if line.startswith(_HEADER):
            path = _path(line)
            if not path:
                return None
            files.append(_File(path))
            in_hunk = False
        elif not files:
            continue
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk:
            now, mark = files[-1], line[:1]
            now.added += mark == "+"
            now.removed += mark == "-"
            if mark in ("+", "-"):
                now.changed.append(line)
            now.body.append(line[1:])
        elif line.startswith(("GIT binary patch", "Binary files ")):
            files[-1].binary = True
    return files


def _held(redact, text):
    """True unless the redactor clearly says the text may be shown."""
    try:
        return redact(text).flagged is not False
    except Exception:
        return True


def _clean(text):
    return "".join(c if c.isprintable() else " " for c in text)


def _excerpt(file, redact):
    body = "\n".join(file.body)  # judged raw and whole: a secret may span or sit beside the changed lines
    if len(body) > INPUT_LIMIT or _held(redact, body):
        return [SECRET_LINE]
    return file.changed


def build_preview(ref, read_diff, redact):
    """The preview of one checkpoint, or a Refusal. Never raises."""
    if type(ref) is not str or not _REF.fullmatch(ref):
        return Refusal("no_checkpoint")
    try:
        raw = read_diff(ref)
    except Exception:
        return Refusal("diff_unavailable")
    if type(raw) is not bytes:
        return Refusal("diff_unavailable")
    if len(raw) > MAX_DIFF_BYTES:
        return Refusal("diff_too_big")
    files = _parse(raw.decode("utf-8", "replace"))
    if files is None:
        return Refusal("bad_diff")
    if not files:
        return Refusal("no_files")

    lines = [f"{len(files)} dosya, +{sum(f.added for f in files)} -{sum(f.removed for f in files)}"]
    lines += [_clean(f.path) if f.binary else f"{_clean(f.path)} +{f.added} -{f.removed}" for f in files]
    size = sum(len(line) + 1 for line in lines)
    for f in files:
        if size > PREVIEW_LIMIT:
            break  # nothing further can be shown
        if not f.changed or protected_name(f.path) or _protected(f.path.lower()):
            continue
        part = [_clean(f.path) + ":"] + [_clean(line) for line in _excerpt(f, redact)]
        lines += part
        size += sum(len(line) + 1 for line in part)
    text = "\n".join(lines)
    if _held(redact, text):  # before the cut: half a secret would no longer be recognised
        return Preview(SECRET_LINE)
    if len(text) > PREVIEW_LIMIT:
        text = text[:PREVIEW_LIMIT - len(ELLIPSIS)] + ELLIPSIS
    return Preview(text)
