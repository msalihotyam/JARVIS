"""One call from given Word bytes and edit steps to checked new bytes (slice DOCXDERIVE1). Called by nothing yet.

derive_docx(data, steps) -> Derived | Refused. data are untrusted .docx bytes and are never changed; the steps are
those of docx_edit.apply_steps. All or nothing: gate, load, edit, write, gate again, then docx_verify compares the
original and the result, each loaded anew from its bytes. Only a MATCH gives bytes, and they carry the state
"checked"; what differs, or could not be compared, gives no bytes. Never raises; no file, network, clock or log, and
no reason carries document text. The library is imported only after the gate has let the bytes through.

Reasons: those of office_zip.check for data; library_missing; load_failed; those of docx_edit.apply_steps;
result:<reason of office_zip.check> for the bytes just written; not_editable:lost (the library left out a part of the
file); those of docx_verify.compare_docs (not checked); check_failed (the result is not the original with the steps);
edit_failed (anything unexpected).
"""
from __future__ import annotations

import io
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
    if _parts(data) - _parts(out):  # the library never loads a part no link leads to, so compare_docs cannot miss it
        return Refused("not_editable:lost")
    verdict = docx_verify.compare_docs(docx.Document(io.BytesIO(data)), steps, docx.Document(io.BytesIO(out)))
    if isinstance(verdict, docx_verify.Refused):
        return Refused(verdict.reason)
    if verdict != docx_verify.MATCH:
        return Refused("check_failed")
    return Derived(out, CHECKED)


def _parts(raw: bytes) -> set[str]:
    """The names of the parts in the file, without the lists of links, which a writer makes anew."""
    with zipfile.ZipFile(io.BytesIO(raw)) as box:
        names = box.namelist()
    return {name for name in names if not name.endswith(".rels")}
