"""Compare the document that was asked for with the text read back from its PDF.

Pure: no file, no Qt, no process. The caller reads the PDF and hands over the
page texts in page order; this module only says what they prove.

``compare_document(asked, pages)`` answers

* ``MATCH``    - the pages hold the whole asked text, in order, and no more,
* ``MISMATCH`` - they do not (an empty text layer is this, not "unknown"),
* ``Refused``  - it could not be checked; never read this as a pass.

Asked is the shape the Word and PDF makers take: ``{"title", "blocks"}`` with
heading, paragraph and table blocks. Only what puts text on the page is looked
at; a heading level or a table's header flag is the maker's to judge.

White space is left out on both sides, because a PDF does not store it: the
reader makes it up from glyph positions, drops blank lines, joins short
paragraphs with a space and can break a line inside a word. So these are NOT
proved: a lost space or empty paragraph, and where one cell ends and the next
begins. The page number that printing puts at the end of a page is taken off.

A line that lies on a page boundary is written to both pages. So a page may
start by repeating up to MAX_REPEAT characters of the end of the page before.
This never skips asked text, but text repeated there by mistake goes unseen.

Two sound PDFs do not match. A character the reader cannot name (many emoji)
is ``Refused``. A table row split over two pages reads back interleaved, and a
soft hyphen shown at a line end reads back as a hyphen: both are ``MISMATCH``.

A reason names the field at fault and never holds document text.
"""

import re
import unicodedata
from dataclasses import dataclass

MATCH = "match"
MISMATCH = "mismatch"

MAX_BLOCKS = 500
MAX_ROWS = 1000
MAX_COLUMNS = 50
MAX_CELLS = 50_000
MAX_CHARS = 500_000
MAX_PAGES = 2_000
MAX_READ_CHARS = 2_000_000
MAX_REPEAT = 300  # characters in one printed line, white space left out
MAX_TRIES = 1_000_000  # places tried for a page; only endlessly repeating text needs more

_KEYS = {
    "heading": ({"type", "text", "level"},),
    "paragraph": ({"type", "text"},),
    "table": ({"type", "rows"}, {"type", "rows", "header"}),
}

# Control characters stand for glyphs the reader could not name; split() would
# also take some of them for white space. U+FFFD is the same admission.
_UNREADABLE = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x9f\ufffd]")

# Characters with no glyph of their own, which the reader drops, and ligatures,
# which are drawn and read back as separate letters.
_NOT_KEPT = dict.fromkeys(
    [0x00AD, 0xFEFF, *range(0x200B, 0x2010), *range(0x202A, 0x202F),
     *range(0x2060, 0x206A), *range(0xFE00, 0xFE10)], ""
) | {0xFB00: "ff", 0xFB01: "fi", 0xFB02: "fl", 0xFB03: "ffi", 0xFB04: "ffl",
     0xFB05: "\u017ft", 0xFB06: "st"}

# QtPdf gives this noncharacter for a hyphen at a line end.
_LINE_END_HYPHEN = "\ufffe"


@dataclass(frozen=True)
class Refused:
    """The document could not be checked."""

    reason: str


class _Bad(Exception):
    pass


def compare_document(asked, pages):
    """MATCH, MISMATCH, or Refused when either side cannot be judged."""
    try:
        want = _bare("".join(_asked_texts(asked)), "asked")
        if not want:
            raise _Bad("asked")
        same = _covers(_page_texts(pages), want)
    except _Bad as bad:
        return Refused("bad_input:" + str(bad))
    return MATCH if same else MISMATCH


def _covers(pages, want):
    """True when the pages, laid end to end, hold all of want and nothing else.

    Repeating text can fit in more than one place, so every fit is followed.
    """
    starts, ends, tries = [0], [], 0
    for page in pages:
        tries += len(starts)
        if tries > MAX_TRIES:
            raise _Bad("pages")
        ends = [start + len(page) for start in starts if want.startswith(page, start)]
        starts = []  # rising, each place once
        for end in ends:
            first = end - min(len(page), MAX_REPEAT)
            starts.extend(range(max(first, starts[-1] + 1) if starts else first, end + 1))
    return len(want) in ends


def _bare(text, field):
    """The text without white space and glyphless characters, composed."""
    if _UNREADABLE.search(text):
        raise _Bad(field)
    return unicodedata.normalize("NFC", "".join(text.split()).translate(_NOT_KEPT))


def _page_texts(pages):
    pages = _items(pages, MAX_PAGES, "pages")
    room = MAX_READ_CHARS
    for page in pages:
        room -= len(_text(page, "pages"))
    if room < 0:
        raise _Bad("pages")
    return [
        _bare(page.rstrip().removesuffix(str(number)).replace(_LINE_END_HYPHEN, "-"), "pages")
        for number, page in enumerate(pages, 1)
    ]


def _asked_texts(asked):
    """Every asked text in page order, within the caps."""
    asked = _fields(asked, "asked")
    if set(asked) != {"title", "blocks"}:
        raise _Bad("asked")
    texts = [_text(asked["title"], "title")]
    cells = 0
    for block in _items(asked["blocks"], MAX_BLOCKS, "blocks"):
        block = _fields(block, "block")
        kind = block.get("type")
        if type(kind) is not str or set(block) not in _KEYS.get(kind, ()):
            raise _Bad("block")
        if kind != "table":
            texts.append(_text(block["text"], "text"))
            continue
        for row in _items(block["rows"], MAX_ROWS, "rows"):
            row = _items(row, MAX_COLUMNS, "row")
            cells += len(row)
            if cells > MAX_CELLS:
                raise _Bad("cells")
            texts.extend(_text(cell, "cell") for cell in row)
    if sum(map(len, texts)) > MAX_CHARS:
        raise _Bad("asked")
    return texts


def _text(value, field):
    if type(value) is not str:
        raise _Bad(field)
    return value


def _fields(value, field):
    """One copy of a dict whose keys are all plain strings."""
    if type(value) is not dict:
        raise _Bad(field)
    items = list(value.items())
    if any(type(key) is not str for key, _ in items):
        raise _Bad(field)
    return dict(items)


def _items(value, most, field):
    """One copy of a list that is not longer than the cap."""
    if type(value) is not list:
        raise _Bad(field)
    value = tuple(value)
    if len(value) > most:
        raise _Bad(field)
    return value
