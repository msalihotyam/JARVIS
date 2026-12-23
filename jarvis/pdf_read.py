"""Page count and text of a PDF, from its bytes, in memory only. (PDFREAD1)

read_pdf(data) -> PdfText | Refused. No file, no path, no log, no process, no network, and no Qt
application is needed. Never raises, and no reason carries text of the document.

PdfText.pages has one entry per page, in page order: the text as QtPdf gives it (lines end in CRLF),
or None for a page without text, whose number (from 1) is then also in no_text_pages. A page is
without text when it shows no character that can be read: nothing at all (a scan), only blanks, or
only glyphs that QtPdf cannot map to a character. There is no OCR.

One doubtful piece refuses the whole file; no partial answer is given. Refused reasons:
- bad_input:data: not exactly bytes (a path, a bytearray and a file object are refused, not read);
- too_large: over MAX_BYTES; checked before anything looks at the content;
- encrypted: the file has an encryption entry, also when it opens without a password. A plain PDF
  that has the name /Encrypt uncompressed in its bytes is refused as well;
- pdf_view_missing: QtPdf is not installed;
- broken: QtPdf cannot open it, a page of it is missing or damaged, or QtPdf fails while reading;
- too_many_pages: over MAX_PAGES; checked before any page is read;
- too_much_text: over MAX_CHARS in total; reading stops at the page that goes over;
- no_text: not one page has text. This is never a PdfText.
"""

import re
import unicodedata
from dataclasses import dataclass

MAX_BYTES = 5 * 1024 * 1024
MAX_PAGES = 500
MAX_CHARS = 2_000_000  # all pages together

# The name /Encrypt. Any letter of a PDF name may be written as #hh.
_ENCRYPT = re.compile(
    b"/" + b"".join(b"(?:%c|(?i:#%02x))" % (c, c) for c in b"Encrypt") + rb"(?![^\s\x00()<>\[\]{}/%])",
)


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class PdfText:
    page_count: int
    pages: tuple[str | None, ...]
    no_text_pages: tuple[int, ...]


def read_pdf(data: object) -> PdfText | Refused:
    """The text of every page, or why the file is refused (see the module text)."""
    if type(data) is not bytes:
        return Refused("bad_input:data")
    if len(data) > MAX_BYTES:
        return Refused("too_large")
    if _ENCRYPT.search(data):
        return Refused("encrypted")
    try:
        from PySide6 import QtCore, QtPdf
    except ImportError:
        return Refused("pdf_view_missing")
    try:
        buffer = QtCore.QBuffer()
        buffer.setData(data)
        buffer.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)
        document = QtPdf.QPdfDocument()
        try:
            document.load(buffer)
            if document.status() != QtPdf.QPdfDocument.Status.Ready:
                return Refused("broken")
            return _pages(document)
        finally:
            document.close()  # before the buffer it reads from
            buffer.close()
    except Exception:  # a Qt failure is an answer too; its message may quote the document
        return Refused("broken")


def _pages(document) -> PdfText | Refused:
    count = document.pageCount()
    if count > MAX_PAGES:
        return Refused("too_many_pages")
    pages: list[str | None] = []
    total = 0
    for index in range(count):
        if not document.pagePointSize(index).isValid():  # the page object is missing or not a page
            return Refused("broken")
        text = document.getAllText(index).text()
        total += len(text)
        if total > MAX_CHARS:
            return Refused("too_much_text")
        pages.append(text if _readable(text) else None)
    empty = tuple(number for number, text in enumerate(pages, 1) if text is None)
    if len(empty) == count:
        return Refused("no_text")
    return PdfText(count, tuple(pages), empty)


def _readable(text: str) -> bool:
    """True when one character is neither a blank, a control or unassigned code, nor U+FFFD."""
    return any(unicodedata.category(char)[0] not in "CZ" and char != "\ufffd" for char in text)
