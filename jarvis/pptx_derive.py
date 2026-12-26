"""One call from given PowerPoint bytes and edit steps to checked new bytes (slice PPTXDERIVE1). Called by nothing yet.

derive_pptx(data, steps) -> Derived | Refused. data are untrusted .pptx bytes and are never changed; the steps are
those of pptx_edit.apply_steps. All or nothing: gate, load, edit, write, gate again, then pptx_verify compares the
original and the result from their bytes, without the library. Only a MATCH gives bytes, and they carry the state
"checked"; what differs, or could not be compared, gives no bytes. Never raises; no file, network, clock or log, and
no reason carries document text. The library is imported only after the gate has let the bytes through.

Reasons: those of office_zip.check for data; duplicate (one list of links gives two links the same Id, and the library
would keep one of them without a word); library_missing; load_failed; those of pptx_edit.apply_steps; result:<one of
the reasons for data> for the bytes just written; those of pptx_verify.compare_decks (not checked); check_failed (the
result is not the original with the steps); not_editable:lost (the library left out a part that no link leads to);
edit_failed (anything unexpected).
"""
from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field

from jarvis import office_zip, pptx_edit, pptx_verify

CHECKED = "checked"
_NAME = "a.pptx"  # the gate wants a name; the caller's own name plays no part here


@dataclass(frozen=True)
class Derived:
    data: bytes = field(repr=False)
    state: str  # always CHECKED


@dataclass(frozen=True)
class Refused:
    reason: str


def derive_pptx(data: object, steps: object) -> Derived | Refused:
    """The checked bytes of a changed copy of data, or Refused(reason)."""
    try:
        return _derive(data, steps)
    except Exception:  # any library or unexpected error: typed refusal, nothing partial
        return Refused("edit_failed")


def _derive(data: object, steps: object) -> Derived | Refused:
    gate = office_zip.check(data, _NAME)
    if isinstance(gate, office_zip.Refused):
        return Refused(gate.reason)
    if _repeats_an_id(data):
        return Refused("duplicate")
    try:
        import pptx
    except ImportError:
        return Refused("library_missing")
    try:
        presentation = pptx.Presentation(io.BytesIO(data))
    except Exception:
        return Refused("load_failed")
    done = pptx_edit.apply_steps(presentation, steps)
    if not isinstance(done, pptx_edit.Edited):
        return Refused(done.reason)
    written = io.BytesIO()
    presentation.save(written)
    out = written.getvalue()
    gate = office_zip.check(out, _NAME)
    if isinstance(gate, office_zip.Refused):
        return Refused(f"result:{gate.reason}")
    verdict = pptx_verify.compare_decks(data, steps, out)
    if isinstance(verdict, pptx_verify.Refused):
        return Refused(verdict.reason)
    if verdict != pptx_verify.MATCH:
        return Refused("check_failed")
    # The library never loads a part no link leads to, and compare_decks lets such a part go. The parts of a deleted
    # slide are none of these: links led to them in the original
    if pptx_verify._Deck(data).loose != pptx_verify._Deck(out).loose:
        return Refused("not_editable:lost")
    return Derived(out, CHECKED)


def _repeats_an_id(raw: bytes) -> bool:
    """Whether a list of links in a file the gate let through gives one Id twice, whoever the list belongs to."""
    with zipfile.ZipFile(io.BytesIO(raw)) as box:
        for name in box.namelist():
            if name.casefold().endswith(".rels"):
                left = [office_zip.MAX_ELEMENTS, office_zip.MAX_RELATIONSHIPS]
                ids = [row["Id"] for _, row in office_zip._rows(box.read(name), "Relationships", left)]
                if len(set(ids)) != len(ids):
                    return True
    return False
