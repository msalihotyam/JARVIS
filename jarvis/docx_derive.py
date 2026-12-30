"""One call from given Word bytes and edit steps to checked new bytes (slice DOCXDERIVE1). Called by nothing yet.

derive_docx(data, steps) -> Derived | Refused. data are untrusted .docx bytes and are never changed; the steps are
those of docx_edit.apply_steps. All or nothing: gate, load, edit, write, gate again, then docx_verify compares the
original and the result, each loaded anew from its bytes. Only a MATCH gives bytes, and they carry the state
"checked"; what differs, or could not be compared, gives no bytes. Never raises; no file, network, clock or log, and
no reason carries document text. The library is imported only after the gate has let the bytes through.

Reasons: those of office_zip.check for data; duplicate (one list of links gives two links the same Id, and the library
would keep one of them without a word); library_missing; load_failed; those of docx_edit.apply_steps; result:<one of
the reasons for data> for the bytes just written; not_editable:lost (the library left out a part or a link of the
file, or a link now leads elsewhere or is of another type); those of docx_verify.compare_docs (not checked); check_failed (the result is not the original with the steps);
edit_failed (anything unexpected).
"""
from __future__ import annotations

import io
import posixpath
import zipfile
from dataclasses import dataclass, field

from jarvis import docx_edit, docx_verify, office_zip

CHECKED = "checked"
_NAME = "a.docx"  # the gate wants a name; the caller's own name plays no part here


@dataclass(frozen=True)
class Derived:
    data: bytes = field(repr=False)
    state: str  # always CHECKED


@dataclass(frozen=True)
class Refused:
    reason: str


def derive_docx(data: object, steps: object) -> Derived | Refused:
    """The checked bytes of a changed copy of data, or Refused(reason)."""
    try:
        return _derive(data, steps)
    except Exception:  # any library or unexpected error: typed refusal, nothing partial
        return Refused("edit_failed")


def _derive(data: object, steps: object) -> Derived | Refused:
    gate = office_zip.check(data, _NAME)
    if isinstance(gate, office_zip.Refused):
        return Refused(gate.reason)
    parts, links = _contents(data)
    if len({link[:2] for link in links}) != len(links):
        return Refused("duplicate")
    try:
        import docx
    except ImportError:
        return Refused("library_missing")
    try:
        document = docx.Document(io.BytesIO(data))
    except Exception:
        return Refused("load_failed")
    done = docx_edit.apply_steps(document, steps)
    if not isinstance(done, docx_edit.Edited):
        return Refused(done.reason)
    written = io.BytesIO()
    document.save(written)
    out = written.getvalue()
    gate = office_zip.check(out, _NAME)
    if isinstance(gate, office_zip.Refused):
        return Refused(f"result:{gate.reason}")
    out_parts, out_links = _contents(out)
    if len({link[:2] for link in out_links}) != len(out_links):
        return Refused("result:duplicate")
    # The library never loads a part no link leads to, nor the links of a part that is not there: compare_docs sees neither
    if parts - out_parts or set(links) - set(out_links):
        return Refused("not_editable:lost")
    verdict = docx_verify.compare_docs(docx.Document(io.BytesIO(data)), steps, docx.Document(io.BytesIO(out)))
    if isinstance(verdict, docx_verify.Refused):
        return Refused(verdict.reason)
    if verdict != docx_verify.MATCH:
        return Refused("check_failed")
    return Derived(out, CHECKED)


def _contents(raw: bytes) -> tuple[set[str], list[tuple[str, str, str, str]]]:
    """The names of the parts in a file the gate let through, and each link as (its list, its Id, type, target).

    A target is given as the part it leads to, however it is written; the gate lets no link lead out of the file. One
    that names a folder or has an empty step stays as written: folded, it would pass for a part it does not lead to.
    A list of links in a _rels folder is no part here: a writer makes them anew and leaves out an empty one. One that
    stands elsewhere is a part as well, for no reader takes it for a list of links.
    """
    parts: set[str] = set()
    links: list[tuple[str, str, str, str]] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as box:
        for name in box.namelist():
            listed = name.casefold().endswith(".rels")
            folder = posixpath.dirname(name)
            if listed:
                base = "/" + posixpath.dirname(folder)
                left = [office_zip.MAX_ELEMENTS, office_zip.MAX_RELATIONSHIPS]
                for _, row in office_zip._rows(box.read(name), "Relationships", left):
                    target = posixpath.join(base, row["Target"])
                    if "//" not in target and not target.endswith(("/", "/.", "/..")):
                        target = posixpath.normpath(target)
                    links.append((name, row["Id"], row["Type"], target))
            if not listed or posixpath.basename(folder).casefold() != "_rels":
                parts.add(name)
    return parts, links
