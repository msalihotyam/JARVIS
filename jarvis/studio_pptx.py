"""PowerPoint (.pptx) producer from structured content: a title slide, then bullet, table,
two column and picture slides, each with optional speaker notes.

render_pptx(deck) returns the presentation bytes or studio_deps.Refused(reason); it never raises.
The input is validated first in pure python, then the studio extra is required, and only then
python-pptx is imported. Everything is built in memory: no file, temp file, subprocess or network.
Text goes in as plain runs, so no links, macros or embedded objects can be made. A picture is taken only as the
bytes of a png or jpeg, never as a path or a link, and is stored as given (its metadata too).
"""

import datetime
import io
import re
import zipfile

from jarvis import image_header, studio_deps
from jarvis.studio_deps import Refused

MAX_BYTES = 2 * 1024 * 1024  # K107 per-file cap
MAX_TITLE = 200
MAX_TITLE_RAW = 1_000  # bound on the unstripped title
MAX_SUBTITLE = 300
MAX_SLIDES = 100
MAX_BULLETS = 12
MAX_BULLET = 500
MAX_LEVEL = 2
MAX_ROWS = 50
MAX_CELLS_PER_ROW = 12
MAX_CELL = 500
MAX_TOTAL_CHARS = 200000
MAX_NOTES = 3000
MAX_PICTURE = 1024 * 1024  # bytes of one picture; all pictures of a deck together: MAX_BYTES
MAX_SIDE = 9000  # pixels; 9000 x 9000 stays below the size the image library warns about
# DECISION TAKEN: no separate cell cap; the shape already bounds it at 100 x 50 x 12 = 60000 cells

AUTHOR = "JARVIS"
FIXED_TIME = datetime.datetime(2000, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
ZIP_TIME = (1980, 1, 1, 0, 0, 0)

# layouts of the python-pptx default template
TITLE_LAYOUT = 0  # Title Slide: title + subtitle
BULLETS_LAYOUT = 1  # Title and Content
COLUMNS_LAYOUT = 3  # Two Content
TABLE_LAYOUT = 5  # Title Only
PICTURE_LAYOUT = 5
EMU_PER_INCH = 914400
EMU_PER_PIXEL = EMU_PER_INCH // 96
TABLE_TOP = EMU_PER_INCH * 3 // 2
ROW_HEIGHT = EMU_PER_INCH * 2 // 5  # one line: LINE_HEIGHT + top and bottom cell margins
LINE_HEIGHT = EMU_PER_INCH * 3 // 10  # 18 pt (the template's table font size) x 1.2
CELL_SIDES = EMU_PER_INCH // 5  # left + right cell margin
CHAR_WIDTH = EMU_PER_INCH * 11 // 80  # 18 pt x 0.55

# characters XML 1.0 cannot carry (tab, LF and CR are not in it)
_XML_INVALID = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\ud800-\\udfff\\ufffe\\uffff]")
# all a table cell may hold, a closed list, because only this text can be measured: tab and line breaks, Latin,
# Greek (assigned letters only), Cyrillic, digits, ordinary punctuation, currency and arithmetic signs, thin and
# other fixed spaces, and the marks of decomposed Turkish letters behind their own letter
_CELL = re.compile(
    "(?:[gG]\u0306|[iI]\u0307|[oOuU]\u0308|[cCsS]\u0327|[aAiIuU]\u0302|["
    "\\t\\n\\x85\\u2028\\u2029 -~\u00a0-\u00ac\u00ae-\u024f\u0259\u1e00-\u1eff"  # Latin, no soft hyphen
    "\u0384-\u038a\u038c\u038e-\u03a1\u03a3-\u03e1\u03f0-\u03ff\u1f00-\u1f15\u1f18-\u1f1d\u1f20-\u1f45"  # Greek
    "\u1f48-\u1f4d\u1f50-\u1f57\u1f59\u1f5b\u1f5d\u1f5f-\u1f7d\u1f80-\u1fb4\u1fb6-\u1fc4\u1fc6-\u1fd3"
    "\u1fd6-\u1fdb\u1fdd-\u1fef\u1ff2-\u1ff4\u1ff6-\u1ffe\u0400-\u0481\u048a-\u052f"  # Greek, Cyrillic
    "\u2000-\u200a\u202f\u205f"  # spaces of a fixed width, no zero width one
    "\u2010-\u2015\u2018-\u2022\u2026\u2030\u2032\u2033\u2039\u203a\u2044"  # punctuation
    "\u2070\u2074-\u2079\u2080-\u2089\u20a0-\u20c0"  # raised and lowered digits, currency
    "\u2211-\u2213\u221a\u221e\u2248\u2260\u2261\u2264\u2265"  # arithmetic
    "])*"
)
_MARK = re.compile("[\u0302\u0306-\u0308\u0327]")  # takes no width of its own
# closed lists of the characters at most one and at most two CHAR_WIDTH wide (Calibri, bold too); any other
# one counts as four
_ONE = re.compile("[ -$'-?\\[-ln-vx-~\u00e2\u00e7\u00ee\u00f6\u00fb\u00fc\u011f\u0131\u015f]")
_TWO = re.compile(
    "[\\x20-\u017f\u0386-\u045f\u2000-\u200a\u202f\u205f\u2010-\u2026\u20ac\u20ba\u2212\u2248\u2260\u2264\u2265]"
)
_TAB = " " * 8
_WORD = re.compile(" |[^ ]+")
# where a word wider than a line may break: after a hyphen; after a slash, a closing sign or any other sign it
# is not certain, and fewer places can mean more lines, so each rule is counted; the same for a thin space, which
# some programs break at and others keep together
_PIECES = [re.compile(rule) for rule in (
    *(rule.replace("~", space) for space in ("", "\u2000-\u200a\u202f\u205f") for rule in (
        "[^\\-~]*[\\-~]|[^\\-~]+", "[^\\-/~]*[\\-/~]|[^\\-/~]+", "[^\\-?!)~]*[\\-?!)~]|[^\\-?!)~]+")),
    "\\w+\\W?|\\W")]
_LINE_BREAK = re.compile("[\\n\\x85\\u2028\\u2029]")

_KEYS = {
    "bullets": ({"type", "title", "bullets"}, {"speaker_notes"}),
    "table": ({"type", "title", "rows"}, {"header", "speaker_notes"}),
    "columns": ({"type", "title", "left", "right"}, {"speaker_notes"}),
    "picture": ({"type", "title", "picture"}, {"speaker_notes"}),
}


class _Bad(Exception):
    def __init__(self, field):
        super().__init__(field)
        self.field = field


class _Budget:
    def __init__(self):
        self.chars = 0
        self.picture_bytes = 0

    def text(self, value, field, low, high):
        if type(value) is not str:
            raise _Bad(field)
        value = value.replace("\r\n", "\n")
        if not low <= len(value) <= high:
            raise _Bad(field)
        self.chars += len(value)
        if self.chars > MAX_TOTAL_CHARS:
            raise _Bad("too_much")
        # a bare CR reaches the slide XML as a literal _x000D_
        if _XML_INVALID.search(value) or "\r" in value:
            raise _Bad(field)
        return value


def _title(deck, budget):
    if "title" not in deck:
        raise _Bad("title")
    title = deck["title"]
    # control characters are checked before strip(), which would eat \x0b \x0c \x1c-\x1f at the ends
    if type(title) is not str or len(title) > MAX_TITLE_RAW or "\n" in title or "\r" in title or _XML_INVALID.search(title):
        raise _Bad("title")
    return budget.text(title.strip(), "title", 1, MAX_TITLE)


def _bullet(bullet, budget):
    if type(bullet) is not dict or set(bullet) != {"text", "level"}:
        raise _Bad("bullet")
    text = budget.text(bullet["text"], "text", 1, MAX_BULLET)
    level = bullet["level"]
    if type(level) is not int or not 0 <= level <= MAX_LEVEL:
        raise _Bad("level")
    return (text, level)


def _bullets(bullets, field, budget):
    if type(bullets) is not list or len(bullets) > MAX_BULLETS:
        raise _Bad(field)
    return [_bullet(bullet, budget) for bullet in bullets]


def _picture(data, budget):
    """(bytes, width, height) of a png or jpeg; anything but exact bytes (a path, a link, a file) is refused."""
    if type(data) is not bytes:
        raise _Bad("picture")
    if len(data) > MAX_PICTURE:
        raise _Bad("picture_size")
    budget.picture_bytes += len(data)  # the same object on two slides counts twice
    if budget.picture_bytes > MAX_BYTES:
        raise _Bad("too_much")
    header = image_header.read_header(data)
    if type(header) is not image_header.ImageHeader or header.kind not in ("png", "jpeg"):
        raise _Bad("picture")
    if max(header.width, header.height) > MAX_SIDE:
        raise _Bad("picture_size")
    return (data, header.width, header.height)


def _slide(slide, budget):
    """(kind, title, speaker notes, content); the content of a table is (rows, header)."""
    if type(slide) is not dict:
        raise _Bad("slide")
    kind = slide.get("type")
    if type(kind) is not str or kind not in _KEYS:
        raise _Bad("slide_type")
    required, optional = _KEYS[kind]
    if not set(slide) <= required | optional:
        raise _Bad("slide")
    title = budget.text(slide.get("title"), "slide_title", 1, MAX_TITLE)
    notes = budget.text(slide.get("speaker_notes", ""), "speaker_notes", 0, MAX_NOTES)
    if kind == "bullets":
        return (kind, title, notes, _bullets(slide.get("bullets"), "bullets", budget))
    if kind == "columns":
        return (kind, title, notes, [_bullets(slide.get(side), side, budget) for side in ("left", "right")])
    if kind == "picture":
        return (kind, title, notes, _picture(slide.get("picture"), budget))
    header = slide.get("header", False)
    if type(header) is not bool:
        raise _Bad("header")
    rows = slide.get("rows")
    if type(rows) is not list or not 1 <= len(rows) <= MAX_ROWS:
        raise _Bad("rows")
    clean = []
    for row in rows:
        if type(row) is not list or not 1 <= len(row) <= MAX_CELLS_PER_ROW:
            raise _Bad("rows")
        clean.append([budget.text(cell, "cell", 0, MAX_CELL) for cell in row])
        if not all(map(_CELL.fullmatch, clean[-1])):
            raise _Bad("cell_script")  # text whose lines cannot be counted
    return (kind, title, notes, (clean, header))


def _validate(deck):
    """(title, subtitle, [parsed slide]) or raises _Bad(field). Pure python, no library."""
    if type(deck) is not dict or not set(deck) <= {"title", "subtitle", "slides"}:
        raise _Bad("deck")
    budget = _Budget()
    title = _title(deck, budget)
    subtitle = budget.text(deck.get("subtitle", ""), "subtitle", 0, MAX_SUBTITLE)
    slides = deck.get("slides")
    if type(slides) is not list or len(slides) > MAX_SLIDES:
        raise _Bad("slides")
    return title, subtitle, [_slide(slide, budget) for slide in slides]


def _width(char):
    """Upper bound of the character's width in CHAR_WIDTH units."""
    return 1 if _ONE.match(char) else 2 if _TWO.match(char) else 4


def _lines(text, fit, pieces):
    """Lines the text takes at fit units a line, with a long word broken by the pieces rule.

    A word that does not fit in the rest of a line moves down whole; only one wider than a line is cut.
    """
    lines, used, before = 1, 0, " "
    for word in _WORD.findall(text.replace("\t", _TAB)):
        if word == " " and before != " ":
            used += 1  # the space after a word hangs over the edge
        else:
            wide = sum(map(_width, word)) > fit
            if wide and used:
                lines, used = lines + 1, 0
            for piece in pieces.findall(word) if wide else [word]:
                sizes = [_width(char) for char in piece]
                if used and used + sum(sizes) > fit:
                    lines, used = lines + 1, 0
                for size in sizes:
                    if used + size > fit:
                        lines, used = lines + 1, 0
                    used += size
        before = word
    return lines


def _row_height(row, column):
    """Height the row grows to: that of its cell with the most lines."""
    fit = (column - CELL_SIDES) // CHAR_WIDTH  # 4 at 12 columns, so every character fits on a line
    most = max(
        sum(max(_lines(line, fit, pieces) for pieces in _PIECES) for line in _LINE_BREAK.split(_MARK.sub("", cell)))
        for cell in row
    )
    return ROW_HEIGHT + (most - 1) * LINE_HEIGHT


def _pages(prs, rows, header, number):
    """Rows cut into one list per slide, the header row repeated on each.

    A row that does not fit on a slide of its own (below the header) is refused by slide and row number.
    """
    space = prs.slide_height - TABLE_TOP - EMU_PER_INCH // 2
    column = (prs.slide_width - EMU_PER_INCH) // max(len(row) for row in rows)
    head = rows[:1] if header else []
    head_height = _row_height(rows[0], column) if header else 0
    if head_height > space:
        raise _Bad(f"slide {number} row 1 too tall")
    pages, used = [list(head)], head_height
    for index, row in enumerate(rows[len(head):], len(head) + 1):
        height = _row_height(row, column)
        if head_height + height > space:
            raise _Bad(f"slide {number} row {index} too tall")
        if used + height > space:
            pages.append(list(head))
            used = head_height
        pages[-1].append(row)
        used += height
    return pages


def _plan(prs, slides):
    """The table pages of each slide ([] for any other slide), or _Bad when the deck gets too long."""
    plan = [_pages(prs, *parsed[3], number) if parsed[0] == "table" else []
            for number, parsed in enumerate(slides, 1)]
    if sum(len(pages) or 1 for pages in plan) > MAX_SLIDES:
        raise _Bad("pages")
    return plan


def _table(prs, slide, rows, width, header):
    margin = EMU_PER_INCH // 2
    frame = slide.shapes.add_table(
        len(rows), width, margin, TABLE_TOP, prs.slide_width - 2 * margin, len(rows) * ROW_HEIGHT
    )
    table = frame.table
    table.first_row = header  # python-pptx turns the header style on by default
    for r, row in enumerate(rows):
        for c, text in enumerate(row + [""] * (width - len(row))):
            table.cell(r, c).text = text


def _fill(frame, bullets):
    frame.text = ""
    for index, (text, level) in enumerate(bullets):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = text
        paragraph.level = level


def _place(prs, slide, data, width, height):
    """The picture centred below the title, its proportions kept, made smaller to fit but never larger."""
    margin = EMU_PER_INCH // 2
    room, space = prs.slide_width - 2 * margin, prs.slide_height - TABLE_TOP - margin
    wide = min(width * EMU_PER_PIXEL, room, space * width // height)
    high = wide * height // width
    left, top = margin + (room - wide) // 2, TABLE_TOP + (space - high) // 2
    slide.shapes.add_picture(io.BytesIO(data), left, top, wide, high)


def _add(prs, layout, title, notes):
    slide = prs.slides.add_slide(prs.slide_layouts[layout])
    slide.shapes.title.text = title
    if notes:  # asking for the notes slide makes one
        slide.notes_slide.notes_text_frame.text = notes
    return slide


def _build(title, subtitle, slides):
    import pptx  # lazy: the studio extra is optional and only needed past validation

    prs = pptx.Presentation()
    plan = _plan(prs, slides)  # refuses before the first slide is made
    props = prs.core_properties
    props.title = title
    props.author = AUTHOR
    props.last_modified_by = AUTHOR
    props.created = FIXED_TIME
    props.modified = FIXED_TIME
    first = prs.slides.add_slide(prs.slide_layouts[TITLE_LAYOUT])
    first.shapes.title.text = title
    first.placeholders[1].text = subtitle
    for (kind, slide_title, notes, content), pages in zip(slides, plan):
        if kind == "bullets":
            _fill(_add(prs, BULLETS_LAYOUT, slide_title, notes).placeholders[1].text_frame, content)
        elif kind == "columns":
            slide = _add(prs, COLUMNS_LAYOUT, slide_title, notes)
            for place, bullets in enumerate(content, 1):
                _fill(slide.placeholders[place].text_frame, bullets)
        elif kind == "picture":
            _place(prs, _add(prs, PICTURE_LAYOUT, slide_title, notes), *content)
        else:
            rows, header = content
            width = max(len(row) for row in rows)
            for index, page in enumerate(pages):  # the notes go on the first page only
                _table(prs, _add(prs, TABLE_LAYOUT, slide_title, "" if index else notes), page, width, header)
    stream = io.BytesIO()
    prs.save(stream)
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


def render_pptx(deck):
    """.pptx bytes, or Refused("bad_input:<field>" | STUDIO_MISSING | "too_large" | "render_failed")."""
    try:
        title, subtitle, slides = _validate(deck)
    except _Bad as bad:
        return Refused("bad_input:" + bad.field)
    except Exception:  # validation is pure python; anything else is still a refusal, never a raise
        return Refused("render_failed")
    missing = studio_deps.require("pptx")
    if missing is not None:
        return missing
    try:
        data = _repack(_build(title, subtitle, slides))
    except _Bad as bad:  # the page plan needs the slide size, so it refuses here
        return Refused("bad_input:" + bad.field)
    except Exception:  # any library error (lxml, zip, memory) is a typed refusal
        return Refused("render_failed")
    if len(data) > MAX_BYTES:
        return Refused("too_large")
    return data
