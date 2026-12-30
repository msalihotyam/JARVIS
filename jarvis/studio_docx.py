"""Word (.docx) producer from structured content: title, headings, paragraphs, lists, tables.

render_docx(doc) returns the document bytes or studio_deps.Refused(reason); it never raises.
The input is validated first in pure python, then the studio extra is required, and only then
python-docx is imported. Everything is built in memory: no file, temp file, subprocess or network.
Text goes in as plain runs, so input can never become a field code, link, macro or embedded object;
the only field made is the constant page number.

Optional parts, all absent in older documents, which parse and build as before:
  paragraph or list item: "runs": [{"text": str, "marks": ["bold", "italic"]}] in place of "text"
  {"type": "list", "items": [{"text" | "runs", "level": 1..3}], "ordered": bool}
  "page_header", "page_footer" (one line each) and "page_numbers" (bool) beside "title" and "blocks"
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
# DECISION TAKEN: list items and marked runs also cost no characters by themselves; each is charged as one cell
MAX_LIST_ITEMS = 500
MAX_LIST_LEVEL = 3
MAX_RUNS = 200  # marked pieces in one paragraph or list item
MAX_PAGE_TEXT = 150  # page header or footer, one line
MARKS = ("bold", "italic")
# DECISION TAKEN: a page text is measured here, in points at the PDF producer's 9 pt, so one that cannot fit the
# margin is refused by name and for both formats; the widths are upper bounds taken from Segoe UI
PAGE_LINES = 4  # what the PDF margin holds
PAGE_WIDTHS = {"page_header": 461, "page_footer": 405}  # A4 less the margins; a footer leaves room for the number
PAGE_TAB = 60
_SMALL = re.compile("[ -$'-?\\[-ln-vx-~\u00e0-\u00e5\u00e7-\u00f6\u00f8-\u00ff\u011f\u0131\u015f]")
_CAPITAL = re.compile("[A-LN-VX-Z\u00c2\u00c7\u00ce\u00d6\u00db\u00dc\u011e\u0130\u015e]")  # at most 0.76 em
_PAGE_WORD = re.compile("\t| +|[\u2e80-\ud7ff\uf900-\ufaff\uff00-\uffef\U0001f000-\U0010ffff]"
                        "|[^\t \u2e80-\ud7ff\uf900-\ufaff\uff00-\uffef\U0001f000-\U0010ffff]+")

AUTHOR = "JARVIS"
FIXED_TIME = datetime.datetime(2000, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
ZIP_TIME = (1980, 1, 1, 0, 0, 0)

# characters XML 1.0 cannot carry (tab, LF and CR stay allowed)
_XML_INVALID = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\ud800-\\udfff\\ufffe\\uffff]")

_DOC_KEYS = {"title", "blocks", "page_header", "page_footer", "page_numbers"}
_KEYS = {
    "heading": ({"type", "text", "level"}, set()),
    "paragraph": ({"type"}, {"text", "runs"}),  # one of the two, _content checks
    "list": ({"type", "items"}, {"ordered"}),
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


def _charge(budget, count):
    budget.cells += count
    if budget.cells > MAX_TOTAL_CELLS:
        raise _Bad("too_much")


def _run(run, budget):
    """(text, bold, italic) of one marked piece."""
    if type(run) is not dict or not set(run) <= {"text", "marks"}:
        raise _Bad("runs")
    text = budget.text(run.get("text"), "text", 1, MAX_PARAGRAPH)
    marks = _list(run.get("marks", []), "mark", 0, len(MARKS))
    if any(type(mark) is not str or mark not in MARKS for mark in marks):
        raise _Bad("mark")
    return text, "bold" in marks, "italic" in marks


def _content(source, budget, field, low):
    """(whole text, [run] or None) of a paragraph or list item, which carries either text or runs."""
    if "runs" not in source:
        return budget.text(source.get("text"), "text", low, MAX_PARAGRAPH), None
    if "text" in source:
        raise _Bad(field)  # both: which one counts would be a guess
    runs = _list(source["runs"], "runs", 1, MAX_RUNS)
    _charge(budget, len(runs))
    runs = [_run(run, budget) for run in runs]
    text = "".join(run[0] for run in runs)
    if len(text) > MAX_PARAGRAPH:
        raise _Bad("text")
    return text, runs


def _item(item, budget):
    """(level, whole text, [run] or None) of one list item; nesting is a number, so nothing recurses."""
    if type(item) is not dict or not set(item) <= {"text", "runs", "level"}:
        raise _Bad("items")
    level = item.get("level", 1)
    if type(level) is not int or not 1 <= level <= MAX_LIST_LEVEL:
        raise _Bad("level")
    return (level, *_content(item, budget, "items", 1))


def _page_char(char):
    return 5.6 if _SMALL.match(char) else 7.0 if _CAPITAL.match(char) else 9.7 if char < "\U0001f000" else 12.6


def _page_lines(text, room):
    """Upper estimate of the lines a page text takes; a word moves down whole, one wider than a line is cut."""
    lines, used = 1, 0
    for word in _PAGE_WORD.findall(text):
        sizes = [_page_char(char) for char in word]
        if word[0] == " ":
            used += sum(sizes)  # spaces hang over the edge
            continue
        if word == "\t":
            sizes = [PAGE_TAB - used % PAGE_TAB]
        if used and used + sum(sizes) > room:
            lines, used = lines + 1, 0
            if word == "\t":
                sizes = [PAGE_TAB]
        for size in sizes:
            if used + size > room:
                lines, used = lines + 1, 0
            used += size
    return lines


def _page_text(doc, key, budget):
    if key not in doc:
        return None
    raw = budget.text(doc[key], key, 1, MAX_PAGE_TEXT)
    if raw.splitlines() != [raw] or not raw.strip():
        raise _Bad(key)  # more than one line, or blank
    if "\ufdd0" in raw or "\ufdd1" in raw:
        raise _Bad(key)  # Qt breaks the line at these two
    if _page_lines(raw.strip(), PAGE_WIDTHS[key]) > PAGE_LINES:
        raise _Bad(key)  # higher than the page margin
    return raw.strip()


def _page(doc, budget):
    """[] for a document without page parts, else one ("page", header or None, footer or None, numbered)."""
    if not set(doc) & {"page_header", "page_footer", "page_numbers"}:
        return []
    numbered = doc.get("page_numbers", False)
    if type(numbered) is not bool:
        raise _Bad("page_numbers")
    return [("page", _page_text(doc, "page_header", budget), _page_text(doc, "page_footer", budget), numbered)]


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
        text, runs = _content(block, budget, "paragraph", 0)
        return ("paragraph", text) if runs is None else ("runs", text, runs)
    if kind == "list":
        ordered = block.get("ordered", False)
        if type(ordered) is not bool:
            raise _Bad("ordered")
        items = _list(block.get("items"), "items", 1, MAX_LIST_ITEMS)
        _charge(budget, len(items))
        return ("list", [_item(item, budget) for item in items], ordered)
    header = block.get("header", False)
    if type(header) is not bool:
        raise _Bad("header")
    rows = [_list(row, "rows", 1, MAX_CELLS_PER_ROW) for row in _list(block.get("rows"), "rows", 1, MAX_ROWS)]
    _charge(budget, len(rows) * max(len(row) for row in rows))
    for row in rows:
        for cell in row:
            budget.text(cell, "cell", 0, MAX_CELL)
    return ("table", rows, header)


def _validate(doc):
    """(title, [parsed block]) or raises _Bad(field). Pure python, no library.
    Page parts, when given, are one last ("page", header, footer, numbered) entry in the block list."""
    if type(doc) is not dict or not set(doc) <= _DOC_KEYS:
        raise _Bad("doc")
    budget = _Budget()
    title = _title(doc, budget)
    blocks = _list(doc.get("blocks"), "blocks", 0, MAX_BLOCKS)
    return title, [_block(block, budget) for block in blocks] + _page(doc, budget)


def validate(doc):
    """(title, [parsed block]) or Refused("bad_input:<field>" | "render_failed"); never raises.
    The same contract render_docx checks, for other producers of the same structured content."""
    try:
        return _validate(doc)
    except _Bad as bad:
        return Refused("bad_input:" + bad.field)
    except Exception:  # validation is pure python; anything else is still a refusal, never a raise
        return Refused("render_failed")


_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
# constant markup: only integers and the constants below are ever formatted in, never input text
_PAGE_FIELD = f'<w:fldSimple {_W} w:instr=" PAGE "><w:r><w:t>1</w:t></w:r></w:fldSimple>'
_LEVEL = ('<w:lvl w:ilvl="{level}"><w:start w:val="1"/><w:numFmt w:val="{form}"/><w:lvlText w:val="{mark}"/>'
          '<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="{left}" w:hanging="360"/></w:pPr></w:lvl>')
_ORDERED = (("decimal", "%1."), ("lowerLetter", "%2."), ("lowerRoman", "%3."))
_BULLETS = (("bullet", "\u2022"), ("bullet", "\u25e6"), ("bullet", "\u25aa"))


def _numbering_xml(number, ordered):
    levels = "".join(
        _LEVEL.format(level=level, form=form, mark=mark, left=720 * (level + 1))
        for level, (form, mark) in enumerate(_ORDERED if ordered else _BULLETS)
    )
    return (f'<w:abstractNum {_W} w:abstractNumId="{number:d}"><w:multiLevelType w:val="multilevel"/>'
            f'{levels}</w:abstractNum>')


def _one_break(text):
    # python-docx makes a line break of each of the two; a lone CR left before an LF would be one break for Qt
    return text.replace("\r\n", "\n").replace("\r", "\n")


def join_breaks(runs):
    """The runs with every CR LF as one break, also where the CR ends one run and the LF starts the next."""
    joined, after_cr = [], False
    for text, bold, italic in runs:
        joined.append((_one_break(text[1:] if after_cr and text[0] == "\n" else text), bold, italic))
        after_cr = text.endswith("\r")
    return joined


def _bold(run):
    run.bold = True
    run.font.cs_bold = True  # Word reads this one for Arabic and Hebrew letters


def _add_runs(paragraph, runs):
    for text, bold, italic in join_breaks(runs):
        run = paragraph.add_run(text)
        if bold:
            _bold(run)
        if italic:
            run.italic = True
            run.font.cs_italic = True


def _add_list(document, items, ordered):
    """Each list gets a numbering definition of its own, so an ordered list always starts at 1."""
    from docx.oxml import parse_xml

    numbering = document.part.numbering_part.element
    used = [int(value) for value in numbering.xpath("w:abstractNum/@w:abstractNumId")]
    number = max(used, default=-1) + 1
    # the schema wants every w:abstractNum before the first w:num
    numbering.num_lst[0].addprevious(parse_xml(_numbering_xml(number, ordered)))
    num_id = numbering.add_num(number).numId
    for level, text, runs in items:
        paragraph = document.add_paragraph("", "List Paragraph")
        _add_runs(paragraph, runs or [(text, False, False)])
        num_pr = paragraph._p.get_or_add_pPr().get_or_add_numPr()
        num_pr.get_or_add_ilvl().val = level - 1
        num_pr.get_or_add_numId().val = num_id


def _add_page(document, header, footer, numbered):
    section = document.sections[0]
    if header is not None:
        section.header.paragraphs[0].text = header
    if footer is not None:
        section.footer.paragraphs[0].text = footer
    if numbered:
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml import parse_xml

        line = section.footer.paragraphs[0] if footer is None else section.footer.add_paragraph()
        line.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        line._p.append(parse_xml(_PAGE_FIELD))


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
            document.add_heading(_one_break(block[1]), block[2])
        elif block[0] == "paragraph":
            document.add_paragraph(_one_break(block[1]))  # run text turns "\n" into line breaks
        elif block[0] == "runs":
            _add_runs(document.add_paragraph(""), block[2])
        elif block[0] == "list":
            _add_list(document, block[1], block[2])
        elif block[0] == "page":
            _add_page(document, *block[1:])
        else:
            _, rows, header = block
            width = max(len(row) for row in rows)
            table = document.add_table(rows=len(rows), cols=width)
            for index, (row_obj, row) in enumerate(zip(table.rows, rows)):
                for cell, text in zip(row_obj.cells, row + [""] * (width - len(row))):
                    cell.text = _one_break(text)
                    if header and index == 0:
                        for run in cell.paragraphs[0].runs:
                            _bold(run)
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
