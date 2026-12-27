"""OFFICESRC1: the text of one attached Word, PDF or PowerPoint file; brain_view.Viewer is the only caller.

The caller has checked the id, the turn, the path, the size and the hash. Word and PowerPoint bytes pass the
reading gate of office_zip and are read here; link targets are never fetched. A PDF is read by attached_pdf in
a child process. The whole text then passes the Dora screen, which refuses when in doubt.
Nothing here writes, and no function raises: a Refused carries the reason of the layer that said no.
"""

import io
import re
from dataclasses import dataclass

from jarvis import attached_pdf, docx_read, dora_screen, office_zip, pptx_read

LEFT_OUT = "Bu PDF'te yorum ya da form alanı var, onları okumadım."
plain_file = attached_pdf.plain_file
_NAMES = {  # what the Word and PowerPoint readers call a thing they leave out -> what the user is told
    "comments": "yorum",
    "headers and footers": "üst/alt bilgi",
    "picture": "resim",
    "chart": "grafik",
    "diagram": "şema",
    "text box": "metin kutusu",
    "drawing": "çizim",
    "footnote": "dipnot",
    "endnote": "sonnot",
    "embedded object": "gömülü nesne",
    "hidden object": "gizli nesne",
    "object": "nesne",
    "formula": "formül",
    "table inside a cell": "hücre içinde tablo",
    "text in an unexpected place": "yeri belirsiz metin",
    "date, footer or slide number": "tarih/alt bilgi/sayfa numarası",
}
_MARKS = ("tracked changes", "merged cell marks")  # notes about text that is there
# A line of pptx_read about a thing it left out; what follows the kind is the file's own name for it or a count.
_SKIPPED = re.compile(r"^[0-9]+\.[0-9]+ (?:notes )?skipped: (?!unclear )([a-z, ]+)(?: \(([0-9]+)\)$| \"|$)", re.M)


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Text:
    text: str
    notes: tuple[str, ...]  # one sentence for each kind of loss: what of the file is not in text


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
    if not hasattr(got, "text"):
        return Refused(got.reason)
    if kind == "docx":
        return Text(got.text, _left_out("Bu Word dosyasında", [n for n in got.notes if n[0] not in _MARKS]))
    return Text(got.text, _left_out("Bu sunumda", [(m[1], int(m[2] or 1)) for m in _SKIPPED.finditer(got.text)]))


def _left_out(where, parts):
    """One sentence with the count of each kind, in our own words only: nothing here passes the Dora screen."""
    counts = {}
    for what, count in parts:
        name = _NAMES.get("object" if what.startswith("object ") else what, "diğer içerik")
        counts[name] = counts.get(name, 0) + count
    said = ", ".join(f"{count} {name}" for name, count in counts.items())
    return (f"{where} okumadıklarım: {said}.",) if said else ()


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
