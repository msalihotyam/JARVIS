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
import zlib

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
# capitals other than M and W: 0.6875 em is the most one takes in the template's font
_CAPITAL = re.compile("[A-LN-VX-Z\u00c2\u00c7\u00ce\u00d6\u00db\u00dc\u011e\u0130\u015e]")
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
# one column of the template's Two Content layout less its insets, and point size and indent per bullet level
COLUMN_WIDTH = 4038600 - 182880
COLUMN_HEIGHT = 4525963 - 91440
COLUMN_LEVELS = ((28, 342900), (24, 742950), (20, 1143000))
EMU_PER_POINT = EMU_PER_INCH // 72
# DECISION TAKEN: a full column gets smaller text, down to 40 %; only one too long even then is refused
COLUMN_SCALES = range(100, 30, -10)  # per cent
_AUTOFIT = "{http://schemas.openxmlformats.org/drawingml/2006/main}normAutofit"
# png colour type: samples per pixel, allowed bits per sample
_PNG_SAMPLES = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
_PNG_PASSES = ((0, 8, 0, 8), (4, 8, 0, 8), (0, 4, 4, 8), (2, 4, 0, 4), (0, 2, 2, 4), (1, 2, 0, 2), (0, 1, 1, 2))
_SCAN_END = re.compile(b"\xff[^\x00\xd0-\xd7\xff]")  # the first marker after a jpeg scan's data
_RESTART = re.compile(b"\xff[\xd0-\xd7]")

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


def _png_rows(width, height, bits, interlaced):
    """(rows, bytes of a row) of every pass before compression, a filter byte in front of every row."""
    for left, right, top, down in _PNG_PASSES if interlaced else ((0, 1, 0, 1),):
        wide, high = (width - left + right - 1) // right, (height - top + down - 1) // down
        if wide > 0 and high > 0:
            yield high, 1 + (wide * bits + 7) // 8


def _inflated(parts):
    """The decompressed bytes in small steps; zlib.error if damaged, cut off or not matching their checksum."""
    stream = zlib.decompressobj()
    for part in parts:
        while part and not stream.eof:
            yield stream.decompress(part, 65536)
            part = stream.unconsumed_tail
    while not stream.eof:
        more = stream.decompress(b"", 65536)
        if not more and not stream.eof:
            raise zlib.error("cut off")
        yield more


def _png_whole(data, width, height):
    """Every chunk up to the end mark is undamaged and the pixels are all there."""
    pos, kind, palette, parts, closed = 8, b"", False, [], False
    while kind != b"IEND":
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + size]
        crc = data[pos + 8 + size:pos + 12 + size]
        if len(crc) != 4 or zlib.crc32(kind + body) != int.from_bytes(crc, "big"):
            return False
        pos += 12 + size
        if kind == b"PLTE" and not parts:
            palette = True
        if kind == b"IDAT":
            if closed:
                return False  # the pixel chunks must follow each other
            parts.append(body)
        elif parts:
            closed = True
    depth, colour, interlaced = data[24], data[25], data[28]
    if depth not in _PNG_DEPTHS.get(colour, ()) or colour == 3 and not palette:
        return False
    starts, need = [], 0  # where the filter byte of every row is
    for high, size in _png_rows(width, height, depth * _PNG_SAMPLES[colour], interlaced):
        starts += range(need, need + high * size, size)
        need += high * size
    row, got = 0, 0
    try:
        for step in _inflated(parts):  # counted, never kept
            while row < len(starts) and starts[row] < got + len(step):
                if step[starts[row] - got] > 4:
                    return False  # no such filter
                row += 1
            got += len(step)
    except zlib.error:
        return False
    return got >= need


def _huffman_tables(body):
    """{class and number: (codes per length, symbols)} of a table segment, None when it is damaged."""
    tables, pos = {}, 0
    while pos < len(body):
        counts = body[pos + 1:pos + 17]
        end = pos + 17 + sum(counts)
        # more codes than 16 bits can tell apart, or fewer symbols than codes
        if end > len(body) or sum(count << 15 - at for at, count in enumerate(counts)) > 65536:
            return None
        tables[body[pos]] = (counts, body[pos + 17:end])
        pos = end
    return tables


def _lookup(table):
    """Per 16 bits the length of the code they start with x 256 + its symbol, 0 where there is no such code."""
    counts, symbols = table
    found, at = [], 0
    for length, count in enumerate(counts, 1):
        for symbol in symbols[at:at + count]:
            found += [length << 8 | symbol] * (1 << 16 - length)
        at += count
    return found + [0] * (65536 - len(found))


def _blocks_whole(data, blocks, turns):
    """The entropy coded data holds this many 8 x 8 blocks, their tables taking turns, and nothing after them."""
    end, pos, data = len(data) * 8, 0, data + b"\xff\xff\xff"
    for index in range(blocks):
        first, others = turns[index % len(turns)]
        code = first[int.from_bytes(data[pos >> 3:(pos >> 3) + 3], "big") >> 8 - (pos & 7) & 0xFFFF]
        if not code:
            return False
        pos += (code >> 8) + (code & 255)
        place = 1
        while place < 64:
            code = others[int.from_bytes(data[pos >> 3:(pos >> 3) + 3], "big") >> 8 - (pos & 7) & 0xFFFF]
            if not code:
                return False
            pos += (code >> 8) + (code & 15)
            if not code & 15 and code & 240 != 240:
                break  # the rest of the block is zero
            place += (code >> 4 & 15) + 1
        if place > 64 or pos > end:
            return False
    return not data[pos + 7 >> 3:].strip(b"\x00\xff")  # only padding may be left


def _scan_whole(data, header, frame, tables, restart):
    """A sequential huffman scan can be decoded to its end; also True when its tables are not in the file."""
    size, parts = frame
    wide, high = int.from_bytes(size[3:5], "big"), int.from_bytes(size[1:3], "big")
    used = [(parts.get(header[at]), header[at + 1]) for at in range(1, len(header) - 3, 2)]
    if not used or len(header) != 4 + 2 * header[0] or None in [part for part, _ in used]:
        return False
    pairs = [(tables.get(number >> 4), tables.get(16 | number & 15)) for _, number in used]
    if None in [table for pair in pairs for table in pair]:
        return True
    ready = [(_lookup(first), _lookup(others)) for first, others in pairs]
    most = [max(part[side] for part in parts.values()) for side in (0, 1)]
    if len(used) == 1:  # a component alone: only the blocks its own pixels need, one at a time
        across, down = [-(-(-(-full * own // top)) // 8) for full, own, top in zip((wide, high), used[0][0], most)]
        turns = ready
    else:
        across, down = -(-wide // (8 * most[0])), -(-high // (8 * most[1]))
        turns = [pair for (part, _), pair in zip(used, ready) for _ in range(part[0] * part[1])]
    units, pieces = across * down, _RESTART.split(data)
    for index, start in enumerate(range(0, units, restart or units)):
        piece = pieces[index].replace(b"\xff\x00", b"\xff") if index < len(pieces) else b""
        if not _blocks_whole(piece, min(restart or units, units - start) * len(turns), turns):
            return False
    return True


def _frame(body):
    """(size bytes, {component: (blocks across, blocks down)}) of a frame header, None when it is damaged."""
    if len(body) < 6 or not any(body[1:3]) or not any(body[3:5]):
        return None
    parts = {body[at]: (body[at + 1] >> 4, body[at + 1] & 15) for at in range(6, len(body) - 2, 3)}
    if len(body) != 6 + 3 * body[5] or not all(1 <= side <= 4 for part in parts.values() for side in part):
        return None
    return body[:5], parts


def _jpeg_whole(data):
    """The segments, read_header saw a frame first, go on through a scan with data to the end mark.

    The scans of a baseline or extended huffman picture are decoded; those of any other kind (progressive,
    arithmetic) are only looked at from outside.
    """
    pos, scan, frame, tables, restart, seen = 2, False, None, {}, 0, set()
    while data[pos:pos + 1] == b"\xff":
        while data[pos:pos + 1] == b"\xff":
            pos += 1
        marker = data[pos] if pos < len(data) else 0
        if marker == 0xD9:
            return scan
        size = int.from_bytes(data[pos + 1:pos + 3], "big")
        body = data[pos + 3:pos + 1 + size]
        pos += 1 + size
        if size < 2:
            return False
        if marker in (0xC0, 0xC1):
            frame = _frame(body)
            if frame is None:
                return False
        elif marker == 0xC4:
            more = _huffman_tables(body)
            if more is None:
                return False
            tables.update(more)
        elif marker == 0xDD:
            restart = int.from_bytes(body[:2], "big")
        elif marker == 0xDA:
            end = _SCAN_END.search(data, pos)
            if end is None or end.start() == pos:
                return False
            chosen = set(body[1:-3:2])
            # each component is decoded once, so the work is bounded however many scans follow
            if frame is not None and not chosen & seen:
                if not _scan_whole(data[pos:end.start()], body, frame, tables, restart):
                    return False
                seen |= chosen
            pos, scan = end.start(), True
    return False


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
    if not (_png_whole(data, header.width, header.height) if header.kind == "png" else _jpeg_whole(data)):
        raise _Bad("picture")  # cut off or damaged: PowerPoint would show a broken picture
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


def _lines(text, fit, pieces, width=_width):
    """Lines the text takes at fit units (those of width) a line, with a long word broken by the pieces rule.

    A word that does not fit in the rest of a line moves down whole; only one wider than a line is cut.
    """
    lines, used, before = 1, 0, " "
    for word in _WORD.findall(text.replace("\t", _TAB)):
        if word == " " and before != " ":
            used += width(" ")  # the space after a word hangs over the edge
        else:
            wide = sum(map(width, word)) > fit
            if wide and used:
                lines, used = lines + 1, 0
            for piece in pieces.findall(word) if wide else [word]:
                sizes = [width(char) for char in piece]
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


def _measured(char):
    """The character for _lines, its unmeasured width of 4 made the most a letter (or an emoji) really takes."""
    return char if _width(char) < 4 else "W" if char < "\U0001f000" else "WW"


def _fine(char):
    """The width of a character _measured gave, in twentieths of a CHAR_WIDTH unit, a capital closer to its own."""
    return 25 if _CAPITAL.match(char) else 20 * _width(char)


def _column_height(bullets, scale):
    """Upper estimate of the height the bullets take at scale per cent of the template's text size."""
    height = 0
    for text, level in bullets:
        points, indent = COLUMN_LEVELS[level]
        size = points * EMU_PER_POINT * scale // 100
        unit = size * 11 // 20
        fit = (COLUMN_WIDTH - indent) // unit
        tab = " " * max(8, EMU_PER_INCH // unit + 1)
        lines = _LINE_BREAK.split(_MARK.sub("", text).replace("\t", tab))
        count = sum(_lines("".join(map(_measured, line)), fit * 20, _PIECES[0], _fine) for line in lines)
        height += count * size * 6 // 5 + size // 5  # line spacing, and the space before a paragraph
    return height


def _column_scale(bullets, number):
    """The largest text size in per cent at which the column stays on the slide."""
    for scale in COLUMN_SCALES:
        if _column_height(bullets, scale) <= COLUMN_HEIGHT:
            return scale
    raise _Bad(f"slide {number} column too tall")


def _plan(prs, slides):
    """Per slide the pages of a table, the text sizes of two columns, or []; _Bad when something does not fit."""
    plan = [_pages(prs, *parsed[3], number) if parsed[0] == "table"
            else [_column_scale(bullets, number) for bullets in parsed[3]] if parsed[0] == "columns" else []
            for number, parsed in enumerate(slides, 1)]
    if sum(len(pages) if parsed[0] == "table" else 1 for parsed, pages in zip(slides, plan)) > MAX_SLIDES:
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


def _shrink(frame, scale):
    if scale < 100:
        body = frame._txBody.bodyPr
        body.append(body.makeelement(_AUTOFIT, {"fontScale": str(scale * 1000)}))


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
            for place, (bullets, scale) in enumerate(zip(content, pages), 1):
                frame = slide.placeholders[place].text_frame
                _fill(frame, bullets)
                _shrink(frame, scale)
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
