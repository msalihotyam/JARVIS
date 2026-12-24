"""JARVIS's output folder (BRAINOUT1): the brain's one write, a new text file, never an overwrite.

``OutputFolder(root).write(name, kind, text)`` -> the final file name (str), or ``Refusal(code)``.
One root, created on the first write. Kinds: .csv .md .html .svg, UTF-8 text written as sent;
.docx .xlsx (STUDIOWIRE1), where text is strict JSON in the input shape of
studio_docx.render_docx / studio_xlsx.render_xlsx and only that producer makes the bytes.
The text size cap holds before the parse, the same cap holds again for the produced bytes,
and the write and total caps are shared by all kinds. A producer refusal comes back as its
own reason ("studio_unavailable" when the studio extra is missing), with nothing written.
An .xlsx is read back before it is named (XLSXCHECK1): the produced bytes are loaded and compared with
the book that was asked. Another book -> Refusal("check_mismatch"), nothing written. After the write
``OutputFolder.state`` is "verified" (it matched, and the file holds exactly the checked bytes) or
"unverified" (the check could not run, or the file holds other bytes or cannot be read). It is "" for
every other kind, for a refusal and before the first write: nothing was checked.
Every name and size check runs before any file system access. An existing name gets
" (2)", " (3)" ...: the final name is claimed with an O_EXCL empty placeholder, the bytes go
to ``<final>.<token>.part`` (O_EXCL), then os.replace swaps the part onto our own placeholder.
Before the swap the placeholder must still be ours (same file id, still empty); if it is not,
both are left and the next suffix is tried. Nothing is ever deleted, moved away or executed, and
only an .xlsx just written is opened for reading; a failure or such a race may leave a placeholder
or a .part behind (this module has no way to take a file away).
``root_refusal(root, forbidden, protected)`` is the start check: the root is never equal to, inside
or around a forbidden folder (lexical and resolved forms, so a junction cannot hide it), and no
form of it is a protected name per the caller's ``protected`` policy.
No public function raises.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass

DEFAULT_ROOT = os.path.expanduser("~") + "\\Documents\\JARVIS\\ciktilar"  # BRAINOUTCHIP1 wires it
KINDS = (".csv", ".md", ".html", ".svg", ".docx", ".xlsx")
_STUDIO_KINDS = (".docx", ".xlsx")  # bytes come from a studio producer, imported only on that write
_PRODUCERS = {}  # test seam: kind -> render function used in place of the studio producer
MAX_NAME = 100
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_WRITES = 10  # per turn = per brain_serve process (the CLI spawns one per ask)
MAX_TOTAL_BYTES = 20 * 1024 * 1024  # per turn
MAX_SUFFIX = 99
VERIFIED, UNVERIFIED = "verified", "unverified"  # OutputFolder.state after an .xlsx that landed

_NAME = re.compile("[A-Za-z0-9 ._\\-çğıöşüÇĞİÖŞÜ]{1,%d}" % MAX_NAME)
_RESERVED = frozenset(["CON", "PRN", "AUX", "NUL"]
                      + ["COM%d" % i for i in range(1, 10)] + ["LPT%d" % i for i in range(1, 10)])
_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)  # O_BINARY: CRLF kept as sent


@dataclass(frozen=True)
class Refusal:
    code: str


def name_refusal(name, kind):
    """None when name is a plain allowed file name of that kind, else Refusal. No file system access."""
    if type(kind) is not str or kind not in KINDS:
        return Refusal("bad_kind")
    if type(name) is not str or not _NAME.fullmatch(name):
        return Refusal("bad_name")  # separators, ":", controls and look-alikes are outside the class
    if name[0] in ". " or name[-1] in ". " or ".." in name:
        return Refusal("bad_name")
    if not name.endswith(kind) or len(name) == len(kind):
        return Refusal("kind_mismatch")  # exact, lower case: "x.MD" is not ".md"
    if name.split(".")[0].rstrip(" ").upper() in _RESERVED:
        return Refusal("bad_name")  # CON.md, nul .csv, LPT1.x.md
    return None


class OutputFolder:
    """One output root; the caps count only writes that landed."""

    def __init__(self, root, *, max_bytes=MAX_TEXT_BYTES, max_writes=MAX_WRITES,
                 max_total=MAX_TOTAL_BYTES, token=None):
        self._root = root
        self._max_bytes = max_bytes
        self._max_writes = max_writes
        self._max_total = max_total
        self._token = token if token is not None else (lambda: uuid.uuid4().hex)
        self._writes = 0
        self._total = 0
        self.state = ""  # of the last write

    def write(self, name, kind, text):
        self.state = ""  # never the state of an earlier write
        try:
            return self._write(name, kind, text)
        except Exception:  # fail closed: no exception text, no path echoed
            return Refusal("io_failed")

    def _write(self, name, kind, text):
        refusal = name_refusal(name, kind)
        if refusal is not None:
            return refusal
        if type(text) is not str:
            return Refusal("bad_text")
        try:
            data = text.encode("utf-8")  # strict: a lone surrogate is refused
        except UnicodeEncodeError:
            return Refusal("bad_text")
        if len(data) > self._max_bytes:
            return Refusal("too_large")
        if kind in _STUDIO_KINDS:
            data = _produce(kind, text)
            if isinstance(data, Refusal):
                return data
            if len(data) > self._max_bytes:
                return Refusal("too_large")
        if self._writes >= self._max_writes:
            return Refusal("turn_cap")
        if self._total + len(data) > self._max_total:
            return Refusal("session_cap")
        if type(self._root) is not str or not self._root:
            return Refusal("no_output_root")
        state = _check(text, data) if kind == ".xlsx" else ""
        if isinstance(state, Refusal):
            return state
        os.makedirs(self._root, exist_ok=True)
        stem = name[:-len(kind)]
        for n in range(1, MAX_SUFFIX + 1):
            final = name if n == 1 else "%s (%d)%s" % (stem, n, kind)
            if len(final) > MAX_NAME:
                return Refusal("no_free_name")
            target = os.path.join(self._root, final)
            try:
                fd = os.open(target, _FLAGS)  # claim: the name is ours or it was never free
            except FileExistsError:
                continue
            try:
                mine = os.fstat(fd)
            finally:
                os.close(fd)
            part = "%s.%s.part" % (target, self._token())
            with os.fdopen(os.open(part, _FLAGS), "wb") as out:
                out.write(data)
            try:
                now = os.lstat(target)  # lstat: a link put in its place has its own file id
            except FileNotFoundError:
                continue
            if now.st_size != 0 or (now.st_dev, now.st_ino) != (mine.st_dev, mine.st_ino):
                continue  # the placeholder is no longer ours: leave both files, take the next suffix
            # shortcut: a swap between this stat and the replace is not caught; a handle-based rename closes it.
            os.replace(part, target)  # only ever onto our own empty placeholder
            self._writes += 1
            self._total += len(data)
            if state == VERIFIED and not _holds(target, data):
                state = UNVERIFIED  # the checked bytes are not the ones on disk
            self.state = state
            return final
        return Refusal("no_free_name")


class _BadJson(ValueError):
    pass


def _no_constant(name):
    raise _BadJson(name)  # NaN, Infinity, -Infinity are not JSON


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _BadJson("duplicate key")
    return dict(pairs)


def _produce(kind, text):
    """The producer's bytes for strict-JSON text, else Refusal. No file system access."""
    try:
        value = json.loads(text, parse_constant=_no_constant, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError):  # JSONDecodeError and _BadJson are ValueErrors
        return Refusal("bad_json")
    from jarvis import studio_docx, studio_xlsx  # lazy: only the .docx/.xlsx write path loads them
    render = _PRODUCERS.get(kind) or {".docx": studio_docx.render_docx, ".xlsx": studio_xlsx.render_xlsx}[kind]
    out = render(value)
    if type(out) is bytes:
        return out
    reason = getattr(out, "reason", None)
    if reason == studio_docx.studio_deps.STUDIO_MISSING:
        return Refusal("studio_unavailable")
    return Refusal(reason if type(reason) is str else "render_failed")


def _check(text, data):
    """VERIFIED when the .xlsx bytes hold the asked book, Refusal when they hold another one, UNVERIFIED
    when that could not be told. text has passed _produce; it is parsed again, so the producer cannot
    have changed what is compared. No file system access."""
    try:
        from jarvis import studio_xlsx, xlsx_verify  # lazy, as in _produce
        read = studio_xlsx.load_xlsx(data)  # a Refused is no book: compare_books refuses it in turn
        date1904 = xlsx_verify.read_date1904(data)
        if type(date1904) is bool:  # without it only a date cannot be compared
            read = {**read, "date1904": date1904}
        found = xlsx_verify.compare_books(json.loads(text), read)
        if found == xlsx_verify.MISMATCH:
            return Refusal("check_mismatch")
        return VERIFIED if found == xlsx_verify.MATCH else UNVERIFIED
    except Exception:  # a check that breaks says nothing about the file
        return UNVERIFIED


def _holds(path, data):
    """Does the file hold exactly these bytes? False when it cannot be read: the write has landed."""
    try:
        with open(path, "rb") as file:
            return file.read(len(data) + 1) == data
    except Exception:
        return False


def root_refusal(root, forbidden, protected=None):
    """None when root may be the output root, else Refusal. Reads no file contents.
    protected(path) -> bool is the caller's shared protected-name policy, asked of every form."""
    try:
        if (type(root) is not str or not root or "\x00" in root or root[:2] in ("\\\\", "//", "\\/", "/\\")
                or not os.path.isabs(root) or ".." in re.split(r"[\\/]", root)):
            return Refusal("bad_root")
        mine = _forms(root)
        if protected is not None and any(protected(form) for form in mine | {root}):
            return Refusal("root_forbidden")
        for other in forbidden:
            for a in mine:
                for b in _forms(other):
                    if _within(a, b) or _within(b, a):
                        return Refusal("root_forbidden")
        return None
    except Exception:
        return Refusal("bad_root")


def _forms(path):
    return {os.path.normcase(os.path.normpath(path)), os.path.normcase(os.path.realpath(path))}


def _within(inner, outer):
    try:
        return os.path.commonpath([inner, outer]) == outer
    except ValueError:  # different drives
        return False
