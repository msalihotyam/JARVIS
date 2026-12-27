"""OFFICESRC1: the text of one attached Word, PDF or PowerPoint file; brain_view.Viewer is the only caller.

The caller has checked the id, the turn, the path, the size and the hash. Word and PowerPoint bytes pass the
reading gate of office_zip and are read here; link targets are never fetched. A PDF is read by attached_pdf in
a child process. The whole text then passes the Dora screen, which refuses when in doubt.
Nothing here writes, and no function raises: a Refused carries the reason of the layer that said no.
"""

import io
from dataclasses import dataclass

from jarvis import attached_pdf, docx_read, dora_screen, office_zip, pptx_read

LEFT_OUT = "Bu PDF'te yorum ya da form alanı var, onları okumadım."
plain_file = attached_pdf.plain_file


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Text:
    text: str
    notes: tuple[str, ...]  # one sentence for each thing of the file that is not in text


def read(data, kind, path, sha256):
    """-> Text or Refused; data are the checked bytes of the file at path, sha256 their hash."""
    try:
        found = _pdf(path, sha256) if kind == "pdf" else _office(data, kind)
        if isinstance(found, Refused):
            return found
        ok, label = dora_screen.screen(found.text)
        return found if ok else Refused("screen:" + label)
    except Exception:
        return Refused("unreadable")


def _office(data, kind):
    gate = office_zip.check_for_reading(data, "x." + str(kind))
    if isinstance(gate, office_zip.Refused):
        return Refused(gate.reason)
    try:
        if kind == "docx":
            from docx import Document as load
        else:
            from pptx import Presentation as load
    except ImportError:
        return Refused("library_missing")
    got = (docx_read.list_docx if kind == "docx" else pptx_read.list_slides)(load(io.BytesIO(data)))
    return Text(got.text, ()) if hasattr(got, "text") else Refused(got.reason)


def _pdf(path, sha256):
    got = attached_pdf.read(path, sha256)
    if not hasattr(got, "pages"):
        return Refused(got.reason)
    notes = [LEFT_OUT] if got.left_out else []
    empty = got.no_text_pages
    if empty:
        first = ", ".join(str(n) for n in empty[:10]) + (" ..." if len(empty) > 10 else "")
        notes.append(f"Bu PDF'in {got.page_count} sayfasının {len(empty)} tanesinde okunur metin yok (sayfa {first}).")
    text = "\n".join(f"[sayfa {n}]\n{page}" for n, page in enumerate(got.pages, 1) if page is not None)
    return Text(text, tuple(notes))
