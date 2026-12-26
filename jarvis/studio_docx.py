"""Word (.docx) producer from structured content: title, headings, paragraphs, tables.

render_docx(doc) returns the document bytes or studio_deps.Refused(reason); it never raises.
The input is validated first in pure python, then the studio extra is required, and only then
python-docx is imported. Everything is built in memory: no file, temp file, subprocess or network.
Text goes in as plain runs, so no field codes, links, macros or embedded objects can be made.
"""

import datetime
import io
import re
import zipfile

from jarvis import studio_deps
from jarvis.studio_deps import Refused

MAX_BYTES = 2 * 1024 * 1024  # K107 per-file cap
MAX_TITLE = 200
# DECISION TAKEN: the raw title (before strip) is bounded so padding cannot make the scan unbounded
MAX_TITLE_RAW = 1000
MAX_BLOCKS = 500
MAX_HEADING = 500
MAX_PARAGRAPH = 20000
MAX_ROWS = 1000
MAX_CELLS_PER_ROW = 50
MAX_CELL = 4000
MAX_TOTAL_CHARS = 500000
# DECISION TAKEN: empty cells cost no characters, so the cell count gets its own cap (one full table);
# a table renders rows x widest row cells (short rows are padded), so that product is what is charged
MAX_TOTAL_CELLS = MAX_ROWS * MAX_CELLS_PER_ROW

AUTHOR = "JARVIS"
FIXED_TIME = datetime.datetime(2000, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
ZIP_TIME = (1980, 1, 1, 0, 0, 0)

# characters XML 1.0 cannot carry (tab, LF and CR stay allowed)
_XML_INVALID = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\ud800-\\udfff\\ufffe\\uffff]")

_KEYS = {
    "heading": ({"type", "text", "level"}, set()),
    "paragraph": ({"type", "text"}, set()),
    "table": ({"type", "rows"}, {"header"}),
}


class _Bad(Exception):
    def __init__(self, field):
        super().__init__(field)
        self.field = field


class _Budget:
    def __init__(self):
        self.chars = 0
        self.cells = 0

    def text(self, value, field, low, high):
        if type(value) is not str or not low <= len(value) <= high:
            raise _Bad(field)
        self.chars += len(value)
        if self.chars > MAX_TOTAL_CHARS:
            raise _Bad("too_much")
        if _XML_INVALID.search(value):
            raise _Bad(field)
        return value


def _list(value, field, low, high):
    """A snapshot of an exact list of low..high items: a second thread cannot change what was checked."""
    if type(value) is not list:
        raise _Bad(field)  # not an exact list
    value = value[:high + 1]  # one past the limit is enough to refuse
    if not low <= len(value) <= high:
        raise _Bad(field)  # too few or too many items
    return value


def _title(doc, budget):
    if "title" not in doc:
        raise _Bad("title")
    # the raw value is bounded, charged and scanned before strip(), which would eat \x0b \x0c \x1c-\x1f at the ends
    raw = budget.text(doc["title"], "title", 1, MAX_TITLE_RAW)
    title = raw.strip()
    if "\n" in raw or "\r" in raw or not 1 <= len(title) <= MAX_TITLE:
        raise _Bad("title")
    return title


def _block(block, budget):
    if type(block) is not dict:
        raise _Bad("blocks")
    kind = block.get("type")
    if type(kind) is not str or kind not in _KEYS:
        raise _Bad("block_type")
    required, optional = _KEYS[kind]
    if not set(block) <= required | optional:
        raise _Bad(kind)
    if kind == "heading":
        text = budget.text(block.get("text"), "text", 1, MAX_HEADING)
        level = block.get("level")
        if type(level) is not int or not 1 <= level <= 3:
            raise _Bad("level")
        return ("heading", text, level)
    if kind == "paragraph":
        return ("paragraph", budget.text(block.get("text"), "text", 0, MAX_PARAGRAPH))
    header = block.get("header", False)
    if type(header) is not bool:
        raise _Bad("header")
    rows = [_list(row, "rows", 1, MAX_CELLS_PER_ROW) for row in _list(block.get("rows"), "rows", 1, MAX_ROWS)]
    budget.cells += len(rows) * max(len(row) for row in rows)
    if budget.cells > MAX_TOTAL_CELLS:
        raise _Bad("too_much")
    for row in rows:
        for cell in row:
            budget.text(cell, "cell", 0, MAX_CELL)
    return ("table", rows, header)


def _validate(doc):
    """(title, [parsed block]) or raises _Bad(field). Pure python, no library."""
    if type(doc) is not dict or not set(doc) <= {"title", "blocks"}:
        raise _Bad("doc")
    budget = _Budget()
    title = _title(doc, budget)
    blocks = _list(doc.get("blocks"), "blocks", 0, MAX_BLOCKS)
    return title, [_block(block, budget) for block in blocks]


def validate(doc):
    """(title, [parsed block]) or Refused("bad_input:<field>" | "render_failed"); never raises.
    The same contract render_docx checks, for other producers of the same structured content."""
    try:
        return _validate(doc)
    except _Bad as bad:
        return Refused("bad_input:" + bad.field)
    except Exception:  # validation is pure python; anything else is still a refusal, never a raise
        return Refused("render_failed")


def _build(title, blocks):
    import docx  # lazy: the studio extra is optional and only needed past validation

    document = docx.Document()
    props = document.core_properties
    props.title = title
    props.author = AUTHOR
    props.last_modified_by = AUTHOR
    props.created = FIXED_TIME
    props.modified = FIXED_TIME
    document.add_heading(title, 0)
    for block in blocks:
        if block[0] == "heading":
            document.add_heading(block[1], block[2])
        elif block[0] == "paragraph":
            document.add_paragraph(block[1])  # run text turns "\n" into line breaks
        else:
            _, rows, header = block
            width = max(len(row) for row in rows)
            table = document.add_table(rows=len(rows), cols=width)
            for index, (row_obj, row) in enumerate(zip(table.rows, rows)):
                for cell, text in zip(row_obj.cells, row + [""] * (width - len(row))):
                    cell.text = text
                    if header and index == 0:
                        for run in cell.paragraphs[0].runs:
                            run.bold = True
    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


def _repack(raw):
    """Same parts in the same order, with a fixed entry time so equal input gives equal bytes."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            entry = zipfile.ZipInfo(info.filename, date_time=ZIP_TIME)
            entry.compress_type = zipfile.ZIP_DEFLATED
            dst.writestr(entry, src.read(info.filename))
    return out.getvalue()


def render_docx(doc):
    """.docx bytes, or Refused("bad_input:<field>" | STUDIO_MISSING | "too_large" | "render_failed")."""
    try:
        title, blocks = _validate(doc)
    except _Bad as bad:
        return Refused("bad_input:" + bad.field)
    except Exception:  # validation is pure python; anything else is still a refusal, never a raise
        return Refused("render_failed")
    missing = studio_deps.require("docx")
    if missing is not None:
        return missing
    try:
        data = _repack(_build(title, blocks))
    except Exception:  # any library error (lxml, zip, memory) is a typed refusal
        return Refused("render_failed")
    if len(data) > MAX_BYTES:
        return Refused("too_large")
    return data
