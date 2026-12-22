"""AC3PREVIEW1: a checkpoint ref to a short, redacted, plain-text preview.

``build_preview(ref, git, redact)`` returns a ``Preview`` (file list, line counts,
excerpt; at most ``PREVIEW_LIMIT`` characters) or a ``Refusal``; it never raises.
Both callables are passed in: ``git(*args)`` runs one read-only plumbing command
(``rev-parse``, ``diff-tree``, ``ls-tree``, ``cat-file``) in the repository, returns its stdout
bytes and raises on failure; ``redact(text)`` returns an object with ``flagged``
and ``text``. This module opens no file, runs no process and makes no network
call. Nothing in the running app imports it yet.

The preview compares the commit with its first parent.

  - excerpt: the changed lines are shown only when the WHOLE old and the WHOLE new
    file pass the redaction. A cut-out never shows what makes a value a secret (a
    key name far above it, the other side's lines, bytes already replaced);
  - anything not judged that way (binary, link, submodule, not UTF-8, over the cap,
    unreadable) shows the fixed line instead;
  - a name is judged raw and shown whole or not at all;
  - one protected or hidden name closes the whole commit: no file is read, each keeps
    its name line with the counts and gets the fixed line. The content may have moved
    to a plain name, whole, edited or split. A file with the exact content of a
    protected or hidden-name file of the parent closes the commit too, and so does a
    parent tree that cannot be read. A merge is judged by the names that differ from
    each other parent as well;
  - a preview held as a whole shows the fixed line only.

Accepted limit: text that somebody copied by hand from a protected file the commit does
not touch, and then changed. Only the redaction can judge that.
"""

import re
import unicodedata
from dataclasses import dataclass, field

from jarvis.job_status import ELLIPSIS, SECRET_LINE
from jarvis.work_plan import _protected

PREVIEW_LIMIT = 600
# What the brain's file tools also refuse and work_plan's list does not hold.
# shortcut: a hand copy (a tree guard forbids importing their check), share one list when both may read it.
_ALSO_PROTECTED = re.compile(
    r"(?:^|/)(?:data|\.netrc|\.pypirc|talk/state|build/conveyor/[^/]*\.jsonl?"
    r"|[^/]*\.sqlite[^/]*|[^/]*-(?:wal|shm|journal))(?:/|$)")
MAX_DIFF_BYTES = 4 * 1024 * 1024
MAX_BLOB_BYTES = 256 * 1024
HIDDEN_NAME = "(adı gizli)"
#: A checkpoint ref, or the commit id the production apply returns.
_REF = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}"
                  r"|refs/jarvis/checkpoints/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[0-9]{1,9}")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_ENTRY = re.compile(rb":([0-7]{6}) ([0-7]{6}) ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) [ADMT]")
_TREE_ENTRY = re.compile(rb"[0-7]{6} (?:blob|commit) ([0-9a-f]{40,64})\t(.+)", re.DOTALL)
_ABSENT = b"000000"
_REGULAR = (b"100644", b"100755")
_HEADER = b"diff --git "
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
    sides: list  # (mode, blob id) of the old and the new file, an absent side left out
    added: int = 0
    removed: int = 0
    binary: bool = False
    seen: bool = False  # the patch has a section for it
    changed: list = field(default_factory=list)  # added and removed lines, marker kept


def _entries(raw):
    """{path: _File} of ``diff-tree --raw -z`` in order, one per path, or None."""
    parts = raw.split(b"\0")
    if parts.pop() or len(parts) % 2:
        return None
    files = {}
    for head, path in zip(parts[::2], parts[1::2]):
        entry = _ENTRY.fullmatch(head)
        if not entry or path in files:
            return None
        old_mode, new_mode, old, new = entry.groups()
        files[path] = _File([side for side in ((old_mode, old), (new_mode, new)) if side[0] != _ABSENT])
    return files


def _unescape(match):
    code = match.group(1)
    return bytes([int(code, 8)]) if len(code) == 3 else _ESCAPED[code]


def _unquote(name):
    """git writes a name with odd characters as a C string: "a/\\303\\247.txt"."""
    if not (len(name) > 1 and name[:1] == name[-1:] == b'"'):
        return name
    return _ESCAPE.sub(_unescape, name[1:-1])


def _path(line):
    """The one path of a header line, or None. Without renames both sides have the
    same length, so the middle is the separator whatever the name holds."""
    pair = line[len(_HEADER):]
    half = len(pair) // 2
    try:
        old, new = _unquote(pair[:half]), _unquote(pair[half + 1:])
    except (KeyError, ValueError):
        return None
    same = pair[half:half + 1] == b" " and old[:2] == b"a/" and new == b"b/" + old[2:]
    return old[2:] if same else None


def _add_patch(files, raw):
    """Counts and changed lines into files; False unless the patch names exactly these
    paths. A type change has two sections for its one path."""
    now, in_hunk = None, False
    for line in raw.split(b"\n"):
        if line.startswith(_HEADER):
            now, in_hunk = files.get(_path(line)), False
            if now is None:
                return False
            now.seen = True
        elif now is None:
            continue
        elif line.startswith(b"@@ "):
            in_hunk = True
        elif in_hunk:
            mark = line[:1]
            now.added += mark == b"+"
            now.removed += mark == b"-"
            if mark in (b"+", b"-"):
                now.changed.append(line)
        elif line.startswith((b"GIT binary patch", b"Binary files ")):
            now.binary = True
    return all(f.seen for f in files.values())


def _held(redact, text):
    """True unless the redactor clearly says the text may be shown as it is."""
    try:
        result = redact(text)
        return result.flagged is not False or result.text != text
    except Exception:
        return True


def _clean(text):
    return "".join(c if c.isprintable() else " " for c in text)


def _name(path, redact):
    """The name as it is, or HIDDEN_NAME: a cleaned name could hide a secret from the redactor."""
    try:
        name = path.decode("utf-8")
    except UnicodeDecodeError:
        return HIDDEN_NAME
    # "bin/token" passes alone, but "bin/token:" would hold the whole preview.
    forms = (name, name + " +0 -0", name + ":")
    return HIDDEN_NAME if _clean(name) != name or any(_held(redact, form) for form in forms) else name


def _is_protected(name):
    """Judged as written and as the name Windows would open (no stream, no trailing dot or space)."""
    text = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", name).upper().casefold())
    segs = re.split(r"[\\/]", text)
    opened = [seg.split(":")[0].rstrip(". ") for seg in segs]
    return any(_protected(path) or _ALSO_PROTECTED.search(path) for path in ("/".join(segs), "/".join(opened)))


def _closes(name):
    """A hidden name cannot be told protected or not here, so it counts as protected."""
    return name == HIDDEN_NAME or _is_protected(name)


def _parents_close(git, old, new, files, redact):
    """True when a file may have the content of a protected or hidden-name file of a parent,
    or git cannot tell."""
    try:
        # The preview's diff does not name a file that only another parent of a merge has.
        for other in git("rev-parse", new + "^@").decode("ascii").split()[1:]:
            raw = git("diff-tree", "--raw", "-z", "--no-abbrev", "-r", "--no-renames", other, new)
            if len(raw) > MAX_DIFF_BYTES or any(_closes(_name(path, redact)) for path in _entries(raw)):
                return True
        raw = git("ls-tree", "-r", "-z", "--full-tree", old)
        if len(raw) > MAX_DIFF_BYTES:
            return True
        *entries, rest = raw.split(b"\0")
        ids = {oid for f in files.values() for _, oid in f.sides}
        for entry in entries:
            oid, path = _TREE_ENTRY.fullmatch(entry).groups()
            if oid in ids and _closes(_name(path, redact)):
                return True
        return rest != b""
    except Exception:
        return True


def _commit(git, spec):
    oid = git("rev-parse", "--verify", spec).strip().decode("ascii")
    if not _OID.fullmatch(oid):
        raise ValueError("not a commit id")
    return oid


def _blob(git, oid):
    """The whole text of one blob, or None. The size is asked first: a huge blob is never read."""
    try:
        oid = oid.decode("ascii")
        if int(git("cat-file", "-s", oid)) > MAX_BLOB_BYTES:
            return None
        return git("cat-file", "blob", oid).decode("utf-8")
    except Exception:
        return None


def _excerpt(file, git, redact):
    if file.binary or any(mode not in _REGULAR for mode, _ in file.sides):
        return [SECRET_LINE]
    for _, oid in file.sides:
        text = _blob(git, oid)
        if text is None or _held(redact, text):
            return [SECRET_LINE]
    return [_clean(line.decode("utf-8", "replace")) for line in file.changed]


def build_preview(ref, git, redact):
    """The preview of one checkpoint, or a Refusal. Never raises."""
    if type(ref) is not str or not _REF.fullmatch(ref):
        return Refusal("no_checkpoint")
    try:
        # The ref is resolved once: it may move meanwhile. A first commit has no parent and is refused.
        new = _commit(git, ref + "^{commit}")
        old = _commit(git, new + "^1")
        pair = ("-r", "--no-renames", old, new)
        # --raw is --name-status plus the modes and blob ids.
        raw = git("diff-tree", "--raw", "-z", "--no-abbrev", *pair)
        patch = git("diff-tree", "-p", *pair)
    except Exception:
        return Refusal("diff_unavailable")
    if type(raw) is not bytes or type(patch) is not bytes:
        return Refusal("diff_unavailable")
    if len(raw) > MAX_DIFF_BYTES or len(patch) > MAX_DIFF_BYTES:
        return Refusal("diff_too_big")
    files = _entries(raw)
    if files is None or not _add_patch(files, patch):
        return Refusal("bad_diff")
    if not files:
        return Refusal("no_files")

    lines = [f"{len(files)} dosya, +{sum(f.added for f in files.values())} -{sum(f.removed for f in files.values())}"]
    size, shown = len(lines[0]) + 1, []
    for path, f in files.items():
        if size > PREVIEW_LIMIT:
            break  # nothing further can be shown
        name = _name(path, redact)
        shown.append((name, f))
        lines.append(name if f.binary else f"{name} +{f.added} -{f.removed}")
        size += len(lines[-1]) + 1
    # With room for an excerpt the loop above ran to its end, so every name is in shown.
    closed = size <= PREVIEW_LIMIT and (any(_closes(name) for name, _ in shown) or _parents_close(git, old, new, files, redact))
    for name, f in shown:
        if size > PREVIEW_LIMIT:
            break
        if not (closed or f.changed or f.binary):
            continue
        part = [name + ":"] + ([SECRET_LINE] if closed else _excerpt(f, git, redact))
        lines += part
        size += sum(len(line) + 1 for line in part)
    text = "\n".join(lines)
    if _held(redact, text):  # before the cut: half a secret would no longer be recognised
        return Preview(SECRET_LINE)
    if len(text) > PREVIEW_LIMIT:
        text = text[:PREVIEW_LIMIT - len(ELLIPSIS)] + ELLIPSIS
    return Preview(text)
