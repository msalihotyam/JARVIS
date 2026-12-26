"""PDF producer from structured content: title, headings, paragraphs, tables.

render_pdf(doc) returns the PDF bytes or studio_deps.Refused(reason); it never raises.
The input is checked first by the Word producer's validator (same contract, same bad_input
reasons), then raw text size ceilings, then a layout budget (lines and table cells) is checked, then the Qt PDF writer is required, then a running QGuiApplication; only then is
PySide6 imported. The text document is built with text-cursor inserts of plain text only, so no
markup is ever parsed, and it is written into an in-memory buffer: no file, no network.
"""

from jarvis import studio_deps, studio_docx
from jarvis.studio_deps import Refused

MAX_BYTES = 2 * 1024 * 1024  # K107 per-file cap
CREATOR = "JARVIS"
RESOLUTION = 300  # dpi, fixed so equal input lays out the same
POINTS = {0: 20, 1: 16, 2: 14, 3: 12}  # heading level -> font size; level 0 is the document title
BODY_POINTS = 11
# DECISION TAKEN: Qt copies the title as plain text into the XMP metadata stream, so a title can put
# these bytes in the file; such output is refused (fail closed) rather than the title being altered
FORBIDDEN = (b"/URI", b"/Launch", b"/JavaScript", b"/EmbeddedFile")
# DECISION TAKEN: Qt lays out and buffers the whole file before MAX_BYTES can act, so the layout work is
# budgeted before any Qt object exists (well below the validator's maxima: a full 1000x50 table took 30 s)
MAX_LAYOUT_LINES = 20000  # estimated laid-out lines, every table cell included
MAX_LAYOUT_CELLS = 5000  # table cells as drawn: rows x widest row, short rows padded
WRAP = 60  # characters per full-width line, low for 11 pt on A4 so the estimate errs high
# every character Qt or unicode breaks a line or block on; "\r\n" counts twice, which only errs high
BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029\ufdd0\ufdd1"
# DECISION TAKEN (K167): Qt's bidi shaping cost grows with the runs in a block (60 s+ for 24 paragraphs of
# alternating Latin and Hebrew) and weak numbers next to letters open runs too, so raw text is capped before
# any layout estimate. One right-to-left letter, Arabic number or bidi control anywhere drops the whole
# document to the low ceilings. The numbers may be lowered, never raised.
MAX_PARA_CHARS = 8000  # one paragraph, heading, table cell or the title
MAX_DOC_CHARS = 120000  # title + every block + every cell
BIDI_PARA_CHARS = 2000
BIDI_DOC_CHARS = 30000
BIDI_CLASSES = ("R", "AL", "AN")
BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
TOO_LONG_TEXT = "belge çok uzun, PDF üretilmedi"
CEILING_NAMES = {"paragraph": "paragraf", "document": "belge"}


def _texts(title, blocks):
    """Every raw text the document lays out: the title, each heading and paragraph, each table cell."""
    yield title
    for block in blocks:
        if block[0] == "table":
            for row in block[1]:
                yield from row
        else:
            yield block[1]


def _has_bidi(text):
    if text.isascii():
        return False  # ASCII has no right-to-left letter, Arabic number or bidi control
    import unicodedata  # the module keeps a jarvis-only top level

    # '' = unassigned or newer than this Python's unicode data, which Qt may still shape right-to-left: fail closed
    return any(ch in BIDI_CONTROLS or unicodedata.bidirectional(ch) in (*BIDI_CLASSES, "") for ch in text)


def _too_long(title, blocks):
    """Refused("too_long:<paragraph|document>:<limit>") when raw text passes a ceiling, else None."""
    texts = list(_texts(title, blocks))
    bidi = any(map(_has_bidi, texts))
    para_max, doc_max = (BIDI_PARA_CHARS, BIDI_DOC_CHARS) if bidi else (MAX_PARA_CHARS, MAX_DOC_CHARS)
    if max(map(len, texts)) > para_max:
        return Refused(f"too_long:paragraph:{para_max}")
    if sum(map(len, texts)) > doc_max:
        return Refused(f"too_long:document:{doc_max}")
    return None


def too_long_note(result):
    """Operator text for a too_long refusal, naming the ceiling hit; None for anything else."""
    reason = getattr(result, "reason", None)
    parts = reason.split(":") if isinstance(reason, str) else []
    if len(parts) != 3 or parts[0] != "too_long" or parts[1] not in CEILING_NAMES:
        return None
    return f"{TOO_LONG_TEXT} ({CEILING_NAMES[parts[1]]} sınırı {parts[2]} karakter)"


def _extra_lines(text, columns=1):
    """Lines past the first: one per break, plus wraps in a column 1/columns of the page wide."""
    return sum(map(text.count, BREAKS)) + len(text) * columns // WRAP


def _over_budget(title, blocks):
    """True when the laid-out document would exceed the line or table-cell budget."""
    lines, cells = 1 + _extra_lines(title), 0
    for block in blocks:
        if block[0] == "table":
            rows, width = block[1], max(len(row) for row in block[1])
            cells += len(rows) * width
            lines += len(rows) * width + sum(_extra_lines(text, width) for row in rows for text in row)
        else:
            lines += 1 + _extra_lines(block[1])
    return lines > MAX_LAYOUT_LINES or cells > MAX_LAYOUT_CELLS


def _gui_app():
    """The running QGuiApplication, or None: text layout without one aborts the process."""
    from PySide6 import QtGui

    app = QtGui.QGuiApplication.instance()
    return app if isinstance(app, QtGui.QGuiApplication) else None


def _formats(QtGui):
    def make(points, bold):
        fmt = QtGui.QTextCharFormat()
        fmt.setFontPointSize(points)
        fmt.setFontWeight(QtGui.QFont.Weight.Bold if bold else QtGui.QFont.Weight.Normal)
        return fmt

    return make(BODY_POINTS, False), make(BODY_POINTS, True), {level: make(size, True) for level, size in POINTS.items()}


def _document(title, blocks):
    """A QTextDocument made of plain-text inserts only."""
    from PySide6 import QtGui

    body, bold, headings = _formats(QtGui)
    document = QtGui.QTextDocument()
    document.setMetaInformation(QtGui.QTextDocument.MetaInformation.DocumentTitle, title)
    cursor = QtGui.QTextCursor(document)
    cursor.insertText(title, headings[0])
    for block in blocks:
        cursor.insertBlock()
        if block[0] == "heading":
            cursor.insertText(block[1], headings[block[2]])
        elif block[0] == "paragraph":
            cursor.insertText(block[1], body)  # "\n" becomes a new block
        else:
            _, rows, header = block
            width = max(len(row) for row in rows)
            fmt = QtGui.QTextTableFormat()
            fmt.setBorder(1)
            fmt.setCellPadding(4)
            fmt.setCellSpacing(0)
            grid = cursor.insertTable(len(rows), width, fmt)
            for r, row in enumerate(rows):
                for c, text in enumerate(row):  # short rows stay padded with empty cells
                    grid.cellAt(r, c).firstCursorPosition().insertText(text, bold if header and r == 0 else body)
            cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
    return document


def _write(title, blocks):
    from PySide6 import QtCore, QtGui

    document = _document(title, blocks)
    buffer = QtCore.QBuffer()
    buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)  # the writer needs an open device
    writer = QtGui.QPdfWriter(buffer)
    writer.setPageSize(QtGui.QPageSize(QtGui.QPageSize.PageSizeId.A4))
    writer.setResolution(RESOLUTION)
    writer.setTitle(title)
    writer.setCreator(CREATOR)
    writer.setDocumentId(QtCore.QUuid())  # a null id, else /ID is random per render
    document.print_(writer)  # ends the painter, which finishes the file
    data = bytes(buffer.data())
    buffer.close()
    return data


def render_pdf(doc):
    """PDF bytes, or Refused("bad_input:<field>" | "too_long:<paragraph|document>:<limit>" | PDF_WRITE_MISSING |
    "pdf_needs_gui" | "too_large" | "render_failed"); too_long_note gives the operator text. render_failed also covers output that would carry a link, launch, script or embedded-file token."""
    checked = studio_docx.validate(doc)
    if isinstance(checked, Refused):
        return checked
    title, blocks = checked
    too_long = _too_long(title, blocks)  # before the layout estimate and any Qt work
    if too_long is not None:
        return too_long
    if _over_budget(title, blocks):
        return Refused("too_large")  # before any Qt work
    missing = studio_deps.require("pdf_write")
    if missing is not None:
        return missing
    try:
        if _gui_app() is None:
            return Refused("pdf_needs_gui")
        data = _write(title, blocks)
    except Exception:  # any Qt or memory error is a typed refusal
        return Refused("render_failed")
    if len(data) > MAX_BYTES:
        return Refused("too_large")
    if any(token in data for token in FORBIDDEN):
        return Refused("render_failed")
    return data
