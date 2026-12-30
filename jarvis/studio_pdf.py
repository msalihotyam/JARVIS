"""PDF producer from structured content: title, headings, paragraphs, lists, tables.

render_pdf(doc) returns the PDF bytes or studio_deps.Refused(reason); it never raises.
The input is checked first by the Word producer's validator (same contract, same bad_input
reasons), then raw text size ceilings, then a layout budget (lines and table cells) is checked, then the Qt PDF writer is required, then a running QGuiApplication; only then is
PySide6 imported. The text document is built with text-cursor inserts of plain text only, so no
markup is ever parsed, and it is written into an in-memory buffer: no file, no network.
A document without page parts goes through Qt's own print, which numbers every page. With a header, a
footer or "page_numbers" the pages are painted here, and only "page_numbers": true puts a number on them.
"""

from jarvis import studio_deps, studio_docx
from jarvis.studio_deps import Refused

MAX_BYTES = 2 * 1024 * 1024  # K107 per-file cap
CREATOR = "JARVIS"
RESOLUTION = 300  # dpi, fixed so equal input lays out the same
POINTS = {0: 20, 1: 16, 2: 14, 3: 12}  # heading level -> font size; level 0 is the document title
BODY_POINTS = 11
PAGE_POINTS = 9  # header, footer and page number
MARGIN_CM = 2  # the page margin Qt's own print uses; header and footer sit inside it
# inside a list item every break becomes a line break, so one item stays one numbered block
ITEM_BREAKS = ("\r\n", "\n", "\r", "\u2029", "\ufdd0", "\ufdd1")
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
# Qt takes the application down when the interpreter exits; a layout still running on a worker thread then
# crashes the process, so the exit waits for the render that is running and no new one starts
EXIT_WAIT = 30  # seconds
# "lock": held by the running render; "running"; "hooked": the exit handler is in place; "closing";
# "status": what the main module ended with, absent when it ran to its end
_EXIT = {}


def _texts(title, blocks):
    """Every raw text the document lays out: the title, each heading, paragraph and list item, each table cell,
    the page header and footer."""
    yield title
    for block in blocks:
        if block[0] == "table":
            for row in block[1]:
                yield from row
        elif block[0] == "list":
            for _, text, _ in block[1]:
                yield text
        elif block[0] == "page":
            yield from filter(None, block[1:3])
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
        elif block[0] == "list":  # the indent narrows the line, so an item counts as half a page wide
            lines += sum(1 + _extra_lines(text, 2) for _, text, _ in block[1])
        elif block[0] == "page":
            lines += sum(1 + _extra_lines(text) for text in filter(None, block[1:3]))
        else:
            lines += 1 + _extra_lines(block[1])
    return lines > MAX_LAYOUT_LINES or cells > MAX_LAYOUT_CELLS


def _gui_app():
    """The running QGuiApplication, or None: text layout without one aborts the process."""
    from PySide6 import QtGui

    app = QtGui.QGuiApplication.instance()
    return app if isinstance(app, QtGui.QGuiApplication) else None


def _render_lock():
    import threading

    return _EXIT.setdefault("lock", threading.Lock())


def _on_exit():
    _EXIT["closing"] = True
    _end_watch()
    if _render_lock().acquire(timeout=EXIT_WAIT):
        _render_lock().release()
    elif "running" in _EXIT:
        _leave()


def _leave():
    """End the process now, with the status it was ending with: a layout cannot be stopped, and Qt's own exit
    would crash it. Exit handlers registered before this one do not run."""
    import os
    import sys

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # a windowed application has no streams (None), a pipe may be closed
            continue
    os._exit(_EXIT.get("status", 0))


def _status(exc):
    """The exit status Python gives a process that ends with this exception; for Ctrl+C a plain 1."""
    code = exc.code if isinstance(exc, SystemExit) else 1
    if code is None:
        return 0
    if not isinstance(code, int):
        return 1  # Python prints it
    return int(code) if -(2**31) <= code < 2**31 else -1


def _on_unwind(code, _offset, exc):
    """An exception leaves a frame. An exit handler is not told the status, so it is noted here, when the
    exception leaves the main module: whatever is caught before that ends nothing."""
    import sys

    if code.co_name != "<module>":
        return
    frame, mains = sys._getframe(1), []
    while frame:
        mains.append(frame.f_globals.get("__name__") == "__main__")
        frame = frame.f_back
    if mains[0] and not any(mains[1:]):  # code the main module runs with exec has such a frame too
        _EXIT["status"] = _status(exc)


def _watch_status():
    """Python 3.12 or newer; on 3.11, or with both free tool numbers taken, a forced exit still ends with 0."""
    import sys

    monitoring = getattr(sys, "monitoring", None)
    for number in (3, 4) if monitoring else ():  # the numbers Python leaves to anyone
        tool = monitoring.get_tool(number)
        if tool is None:
            monitoring.use_tool_id(number, __name__)
        if tool in (None, __name__):
            monitoring.register_callback(number, monitoring.events.PY_UNWIND, _on_unwind)
            monitoring.set_events(number, monitoring.events.PY_UNWIND)
            return


def _end_watch():
    """The main module is over when exit handlers run, and a callback would fail while Python takes itself down."""
    import sys

    monitoring = getattr(sys, "monitoring", None)
    for number in (3, 4) if monitoring else ():
        if monitoring.get_tool(number) == __name__:
            monitoring.set_events(number, 0)
            monitoring.free_tool_id(number)


def _hook_exit():
    """Once, after PySide6 is imported: exit handlers run last in first out, so this one goes before Qt's."""
    if "hooked" not in _EXIT:
        import atexit

        atexit.register(_on_exit)
        _watch_status()
        _EXIT["hooked"] = True


def _formats(QtGui):
    def make(points, bold):
        fmt = QtGui.QTextCharFormat()
        fmt.setFontPointSize(points)
        fmt.setFontWeight(QtGui.QFont.Weight.Bold if bold else QtGui.QFont.Weight.Normal)
        return fmt

    return make(BODY_POINTS, False), make(BODY_POINTS, True), {level: make(size, True) for level, size in POINTS.items()}


def _insert_runs(cursor, runs, body):
    from PySide6 import QtGui

    for text, bold, italic in runs:
        fmt = QtGui.QTextCharFormat(body)
        if bold:
            fmt.setFontWeight(QtGui.QFont.Weight.Bold)
        if italic:
            fmt.setFontItalic(True)
        cursor.insertText(text, fmt)


def _one_block(text):
    for mark in ITEM_BREAKS:
        text = text.replace(mark, "\u2028")
    return text


def _insert_list(cursor, items, ordered, body):
    """Items go into one QTextList per open level; going back up closes the deeper ones, so they restart."""
    from PySide6 import QtGui

    style = QtGui.QTextListFormat.Style
    styles = ((style.ListDecimal, style.ListLowerAlpha, style.ListLowerRoman) if ordered
              else (style.ListDisc, style.ListCircle, style.ListSquare))
    lists = {}
    for index, (level, text, runs) in enumerate(items):
        if index:
            cursor.insertBlock(QtGui.QTextBlockFormat())
        cursor.setBlockCharFormat(body)  # the marker's look, else that of the text before the list
        lists = {depth: kept for depth, kept in lists.items() if depth <= level}
        if level in lists:
            lists[level].add(cursor.block())
        else:
            fmt = QtGui.QTextListFormat()
            fmt.setStyle(styles[level - 1])
            fmt.setIndent(level)
            lists[level] = cursor.createList(fmt)
        pieces = studio_docx.join_breaks(runs or [(text, False, False)])
        _insert_runs(cursor, [(_one_block(piece), *marks) for piece, *marks in pieces], body)


def _document(title, blocks):
    """A QTextDocument made of plain-text inserts only."""
    from PySide6 import QtGui

    body, bold, headings = _formats(QtGui)
    document = QtGui.QTextDocument()
    document.setMetaInformation(QtGui.QTextDocument.MetaInformation.DocumentTitle, title)
    cursor = QtGui.QTextCursor(document)
    cursor.insertText(title, headings[0])
    after_list = False
    for block in blocks:
        if block[0] == "page":
            continue  # painted in the margins by _paint
        if after_list:
            cursor.insertBlock(QtGui.QTextBlockFormat())  # a plain one would join the list above
        else:
            cursor.insertBlock()
        after_list = block[0] == "list"
        if block[0] == "heading":
            cursor.insertText(block[1], headings[block[2]])
        elif block[0] == "paragraph":
            cursor.insertText(block[1], body)  # "\n" becomes a new block
        elif block[0] == "runs":
            _insert_runs(cursor, studio_docx.join_breaks(block[2]), body)
        elif block[0] == "list":
            _insert_list(cursor, block[1], block[2], body)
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


def _strip(writer, text, width, right=False):
    """A small plain-text document for one header, footer or page number."""
    from PySide6 import QtCore, QtGui

    strip = QtGui.QTextDocument()
    strip.documentLayout().setPaintDevice(writer)
    strip.setDocumentMargin(0)
    option = strip.defaultTextOption()
    option.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight if right else QtCore.Qt.AlignmentFlag.AlignLeft)
    strip.setDefaultTextOption(option)
    fmt = QtGui.QTextCharFormat()
    fmt.setFontPointSize(PAGE_POINTS)
    QtGui.QTextCursor(strip).insertText(text, fmt)
    strip.setTextWidth(width)
    return strip


class _PageText(Exception):
    """The header or footer (args[0] names the field) that the fonts here cannot draw in the margin."""


def _glyphs(text):
    """The glyph indexes the fonts here give text, 0 for a character none of them has."""
    from PySide6 import QtGui

    if not QtGui.QFontDatabase.families():
        return []  # no font at all: nothing to tell, and Qt's stand-in engine crashes on the question
    font = QtGui.QFont()
    font.setPointSizeF(PAGE_POINTS)
    layout = QtGui.QTextLayout(_one_block(text), font)
    layout.setCacheEnabled(True)  # else the runs are empty
    layout.beginLayout()
    while layout.createLine().isValid():
        pass
    layout.endLayout()
    return [index for run in layout.glyphRuns() for index in run.glyphIndexes()]


def _page_strip(writer, field, text, width):
    """The strip of a header or footer, or None without one; raises for a text that cannot be drawn."""
    import math

    from PySide6 import QtGui

    if text is None:
        return None
    if 0 in _glyphs(text):
        raise _PageText(field)
    strip = _strip(writer, text, width)
    room = MARGIN_CM / 2.54 * RESOLUTION * 0.9  # room for the lines the validator lets through
    if strip.size().height() > room:
        font = QtGui.QFont()
        font.setPointSizeF(PAGE_POINTS)
        if strip.lineCount() * math.ceil(QtGui.QFontMetricsF(font, writer).lineSpacing()) <= room:
            raise _PageText(field)  # only the font that stands in for this script is too high
        raise ValueError("page text does not fit the margin")
    return strip


def _paint(document, writer, top, bottom, numbered):
    """Every page of document, with the page parts drawn inside the margins."""
    from PySide6 import QtCore, QtGui

    layout = document.documentLayout()
    layout.setPaintDevice(writer)
    margin = MARGIN_CM / 2.54 * RESOLUTION
    width, height = writer.width(), writer.height()
    frame = document.rootFrame().frameFormat()
    screen = QtGui.QGuiApplication.primaryScreen()
    frame.setMargin(MARGIN_CM / 2.54 * (screen.logicalDotsPerInch() if screen else 96))  # the layout scales it to the writer
    document.rootFrame().setFrameFormat(frame)
    document.setPageSize(QtCore.QSizeF(width, height))
    context = QtGui.QAbstractTextDocumentLayout.PaintContext()
    palette = QtGui.QPalette()
    palette.setColor(QtGui.QPalette.ColorRole.Text, QtGui.QColor("black"))  # never the app's theme colour
    context.palette = palette
    painter = QtGui.QPainter()
    if not painter.begin(writer):
        raise RuntimeError("no painter")
    try:
        def draw(layout, x, y, clip):
            painter.resetTransform()
            painter.translate(x, y)
            painter.setClipRect(clip)  # takes the place of the last clip
            context.clip = clip
            layout.draw(painter, context)

        for page in range(document.pageCount()):
            if page and not writer.newPage():
                raise RuntimeError("no new page")
            draw(layout, 0, -page * height, QtCore.QRectF(0, page * height, width, height))
            strips = [(top, margin), (bottom, margin)]
            if numbered:
                strips.append((_strip(writer, str(page + 1), margin, True), width - 2 * margin))
            for strip, x in strips:
                if strip is None:
                    continue
                size = strip.size()
                # a header grows upwards from just above the text, a footer downwards from just below it;
                # the gap to the text shrinks only for a strip that needs the height
                gap = min(margin * 0.2, margin - size.height())
                y = margin - gap - size.height() if strip is top else height - margin + gap
                draw(strip.documentLayout(), x, y, QtCore.QRectF(QtCore.QPointF(0, 0), size))
    finally:
        painter.end()  # finishes the file; a painter left open on a dying device aborts the process


def _write(title, blocks):
    from PySide6 import QtCore, QtGui

    buffer = QtCore.QBuffer()
    buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)  # the writer needs an open device
    writer = QtGui.QPdfWriter(buffer)
    writer.setPageSize(QtGui.QPageSize(QtGui.QPageSize.PageSizeId.A4))
    writer.setResolution(RESOLUTION)
    writer.setTitle(title)
    writer.setCreator(CREATOR)
    writer.setDocumentId(QtCore.QUuid())  # a null id, else /ID is random per render
    page = next((block for block in blocks if block[0] == "page"), None)
    if page is None:
        _document(title, blocks).print_(writer)  # ends the painter, which finishes the file
    else:
        _, header, footer, numbered = page
        margin = MARGIN_CM / 2.54 * RESOLUTION
        inner = writer.width() - 2 * margin
        # before the document is laid out; the last margin of the footer is the page number's
        top = _page_strip(writer, "page_header", header, inner)
        bottom = _page_strip(writer, "page_footer", footer, inner - margin)
        _paint(_document(title, blocks), writer, top, bottom, numbered)
    data = bytes(buffer.data())
    buffer.close()
    return data


def render_pdf(doc):
    """PDF bytes, or Refused("bad_input:<field>" | "too_long:<paragraph|document>:<limit>" | PDF_WRITE_MISSING |
    "pdf_needs_gui" | "too_large" | "render_failed"); too_long_note gives the operator text. bad_input:page_header and bad_input:page_footer also name a text the fonts here cannot draw in the margin. render_failed also covers output that would carry a link, launch, script or embedded-file token."""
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
    with _render_lock():  # every Qt object is gone before it is released
        try:
            if _gui_app() is None:
                return Refused("pdf_needs_gui")
            _hook_exit()
            if "closing" in _EXIT:
                return Refused("pdf_needs_gui")  # the application is going away
            _EXIT["running"] = True
            data = _write(title, blocks)
        except _PageText as error:
            return Refused("bad_input:" + error.args[0])
        except Exception:  # any Qt or memory error is a typed refusal
            return Refused("render_failed")
        finally:
            _EXIT.pop("running", None)
    if len(data) > MAX_BYTES:
        return Refused("too_large")
    if any(token in data for token in FORBIDDEN):
        return Refused("render_failed")
    return data
