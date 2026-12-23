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
begins. The page number that printing puts on a line of its own at the end of a
page is taken off.

A line that lies on a page boundary is written to both pages. So a page may
start with the last characters of the page before, up to MAX_REPEAT of them and
always up to its very end. This never skips asked text, but such an end written
twice by mistake goes unseen.

A page can also end inside a table row. Then the page holds the first part of
every cell, in column order, and the next page goes on in every cell that is
not finished; each cell may repeat its own end, as above. Only a page end cuts
a row, and a cut row must be finished before the text after it. A row with every
cell finished is not cut: it is plain text from there on. Text lost from
a cut row goes unseen when a cell's repeated end puts the same letters where the
lost ones belong: such pages read the same as sound ones.

These sound PDFs do not match; none is ever called checked by mistake:

* A character the reader cannot name (many emoji) is ``Refused``, or
  ``MISMATCH`` when the reader drops it without a sign.
* Text the reader puts in another order is ``MISMATCH``: right-to-left text
  with left-to-right words or digits in it, and Indic vowel signs.
* A soft hyphen shown at a line end reads back as a hyphen: ``MISMATCH``.
* A C1 control character (U+0080 to U+009F) in the asked text is ``Refused``,
  although a maker may let it through.
* A row whose cells all end at the page end, with the last line of each cell
  written again on the next page, is ``MISMATCH``.
* A page end inside a table row is not looked for when any cell of the document
  starts with a combining mark, or a Hangul part, that joins the text before it.
  The pages then match only where they also read as uncut text.
* Text that repeats endlessly, or a very large cut row, can fit in too many ways
  to try them all: ``Refused``.

A reason names the field at fault and never holds document text.
"""

import re
import unicodedata
from bisect import bisect_left, bisect_right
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
MAX_TRIES = 3_000_000  # steps for one way to lay out the rows: seconds, about 100 MB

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
        want, rows = _asked_text(_asked_texts(asked))
        if not want:
            raise _Bad("asked")
        pages = _page_texts(pages)
        # Uncut rows first: cheap, and a table that repeats needs no more when uncut.
        same = _Fit(want, []).holds(pages) or _Fit(want, rows).holds(pages)
    except _Bad as bad:
        return Refused("bad_input:" + str(bad))
    return MATCH if same else MISMATCH


class _Fit:
    """Every way the pages, laid end to end, can hold all of want and nothing else.

    After a page the text goes on either at a place in want, or inside a table
    row that the page end cut: then each cell goes on from its own place. Text
    that repeats can fit in more than one way, so every fit is followed.
    """

    def __init__(self, want, rows):
        self.want = want
        self.rows = rows  # (place in want, cells), rising
        self.row_at = [at for at, _ in rows]
        self.tries = 0

    def holds(self, pages):
        starts, cut, ends = {0: 0}, set(), {}  # start: the page end it must reach
        for page in pages:
            ends, still_cut = {}, set()
            for start, before in starts.items():
                again = before - start
                if self._back(page, again, self.want, before, again) == again:
                    self._straight(page, 0, start, before, ends, still_cut)
            for row, cells in cut:
                at, texts = self.rows[row]
                for place in self._row(page, 0, row, cells, still_cut):
                    after = at + sum(map(len, texts))
                    self._straight(page, place, after, after, ends, still_cut)
            starts, cut = {}, still_cut
            for end in sorted(ends):  # the nearest end asks the least of a start
                start = end
                while start >= end - ends[end]:
                    near = starts.setdefault(start, end)
                    start = (start if near == end else near - ends[near]) - 1
        return len(self.want) in ends

    def _back(self, page, new, text, shown, most):
        """How many characters before new repeat the end of text[:shown], up to most."""
        self._work(1)
        if most <= new <= len(page) and page[new - most:new] == text[shown - most:shown]:
            return most
        back, most = 0, min(most, new)
        while back < most and page[new - back - 1:new - back] == text[shown - back - 1]:
            back += 1
        self._work(back)
        return back

    def _straight(self, page, place, start, before, ends, cut):
        """The rest of the page from place is want from start, up to a cut row.

        want up to before was on the page before, so no row starts anew there.
        """
        self._work(3)  # costs about three steps of a cell
        same = _run(page, place, self.want, start)
        self._work(same // 4096)
        end = start + len(page) - place
        if place + same == len(page):
            ends[end] = max(ends.get(end, 0), min(len(page) - place, MAX_REPEAT))
        row = bisect_left(self.row_at, end) - 1  # the only row the page can end in
        if row < 0:
            return
        at, texts = self.rows[row]
        if before <= at <= start + same and end < at + sum(map(len, texts)):
            self._row(page, place + at - start, row, ((0, 0),) * len(texts), cut)

    def _row(self, page, place, row, cells, cut):
        """Lay the cells' next pieces on the page from place, in column order.

        A cell is (characters shown, how many of them the next page may repeat).
        Gives the places where the whole row is done, and adds to cut the ways
        in which the page ends inside the row.
        """
        done, reach, ways = [place], [place], []
        for text, (shown, repeat) in zip(self.rows[row][1], cells):
            done = self._ends(page, done, text, shown, repeat, True)[0]
            reach, links = self._ends(page, reach, text, shown, repeat, False)
            ways.append(links)
            if not reach:
                return done
        if reach[-1] == len(page):
            self._trace(row, ways, cells, len(page), (), cut)
        return done

    def _ends(self, page, places, text, shown, repeat, whole):
        """Where one cell's piece can end when it starts at one of places."""
        ends, links = [], []
        if not places:
            return ends, links
        left = len(text) - shown
        # An unfinished cell shows new text on every page of its row.
        first_new = text[shown] if left else ""
        new, stop = places[0] - 1, min(places[-1] + repeat + bool(left), len(page))
        while (new := page.find(first_new, new + 1, stop)) >= 0:
            back = self._back(page, new, text, shown, repeat)
            near = places[bisect_left(places, new - back):bisect_right(places, new)]
            if not near:
                continue
            most = _run(page, new, text, shown)
            self._work(most // 4096)
            if whole and most < left:
                continue
            self._work(8 + len(near))  # kept until the page is done, so memory too
            links.append((new, near, bool(left), most))
            first = new + (left if whole else bool(left))
            fresh = range(max(first, ends[-1] + 1) if ends else first, new + most + 1)
            self._work(len(fresh) // 32)
            ends.extend(fresh)
        return ends, links

    def _trace(self, row, ways, cells, end, after, cut):
        """Walk back from end over the cells, adding each full set of pieces to cut."""
        at = len(ways) - len(after) - 1
        if at < 0:
            if all(shown == len(text) for (shown, _), text in zip(after, self.rows[row][1])):
                return  # nothing is left to go on with
            self._work(20)  # one more way to keep and to follow on the next page
            cut.add((row, after))
            return
        shown = cells[at][0]
        for new, near, least, most in ways[at]:
            self._work(1)
            if new + least <= end <= new + most:
                for place in near:
                    piece = (shown + end - new, min(end - place, MAX_REPEAT))
                    self._trace(row, ways, cells, place, (piece, *after), cut)

    def _work(self, amount):
        self.tries += amount
        if self.tries > MAX_TRIES:
            raise _Bad("pages")


def _run(one, at, other, start):
    """How many characters are the same in one from at and in other from start."""
    most = min(len(one) - at, len(other) - start)
    if most <= 0 or one[at] != other[start]:
        return 0
    same, step, grow = 0, 16, True
    while same < most and step:
        size = min(step, most - same)
        if one[at + same:at + same + size] == other[start + same:start + same + size]:
            same += size
        else:
            grow = False
        step = step * 2 if grow else step // 2
    return same


def _asked_text(groups):
    """The whole asked text, and (place in it, cells) of each row a page can cut."""
    want = _bare("".join(map("".join, groups)), "asked")
    rows, at, parts = [], 0, []
    for group in groups:
        cells = tuple(filter(None, (_bare(text, "asked") for text in group)))
        if len(cells) > 1:
            rows.append((at, cells))
        at += sum(map(len, cells))
        parts.extend(cells)
    # A cell that starts with a combining mark or a Hangul part can join the text
    # before it, and the places would be wrong: then no row may be cut.
    return want, rows if "".join(parts) == want else []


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
    texts = []
    for number, page in enumerate(pages, 1):
        text = _bare(page.replace(_LINE_END_HYPHEN, "-"), "pages")
        page = page.rstrip()
        last = page[max(map(page.rfind, "\r\n" + _LINE_END_HYPHEN)) + 1:]
        if len("".join(last.split())) <= len(str(number)):  # a line can break in the number
            text = text.removesuffix(str(number))
        texts.append(text)
    return texts


def _asked_texts(asked):
    """Every asked text in page order, within the caps; one tuple for a table row."""
    asked = _fields(asked, "asked")
    if set(asked) != {"title", "blocks"}:
        raise _Bad("asked")
    texts = [(_text(asked["title"], "title"),)]
    cells = 0
    for block in _items(asked["blocks"], MAX_BLOCKS, "blocks"):
        block = _fields(block, "block")
        kind = block.get("type")
        if type(kind) is not str or set(block) not in _KEYS.get(kind, ()):
            raise _Bad("block")
        if kind != "table":
            texts.append((_text(block["text"], "text"),))
            continue
        for row in _items(block["rows"], MAX_ROWS, "rows"):
            row = _items(row, MAX_COLUMNS, "row")
            cells += len(row)
            if cells > MAX_CELLS:
                raise _Bad("cells")
            texts.append(tuple(_text(cell, "cell") for cell in row))
    if sum(len(text) for group in texts for text in group) > MAX_CHARS:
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
