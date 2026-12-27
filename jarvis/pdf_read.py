"""Page count and text of a PDF, from its bytes, in memory only. (PDFREAD1)

read_pdf(data) -> PdfText | Refused. No file, no path, no log, no process, no network, and no Qt
application is needed. Never raises, and no reason carries text of the document.

PdfText.pages has one entry per page, in page order: the text as QtPdf gives it (lines end in CRLF),
or None for a page without text, whose number (from 1) is then also in no_text_pages. A page is
without text when it shows no character that can be read: nothing at all (a scan), only blanks, or
only glyphs that QtPdf cannot map to a character. There is no OCR.

PdfText.left_out says what else a page may show that is not in the text; it is empty for a whole file.
Annotations and form fields are reported there, not read, and the caller has to tell the user:
- annotation: an annotation that can show text (a comment, a stamp, text typed onto the page, a button
  with a caption), or one that cannot be read for sure. Links and popups do not count;
- form_field: a form field with a value.
A file that has text only there is no_text.

Before QtPdf sees the file, _File checks it here, in plain Python: the cross-reference data, the page
tree, and every stream the text depends on (page contents, the forms they draw, fonts). QtPdf repairs
or skips a damaged piece without a word, and it blocks every Python thread while it reads one page, so
both have to be settled before it starts. One doubtful piece refuses the whole file. What cannot be
seen here, so the text may still be wrong or incomplete: damage inside a stream that is not compressed
and keeps its length, and a font that maps its glyphs to wrong characters.

The time is bounded by limits on the work, not by a clock: the limits come from measured files (see
MAX_PAGE_WORK), and only a separate process that can be ended would be a hard limit. The check counts
its own work too (MAX_STEPS, annotations apart), before it does it, and the length of the text QtPdf
would build (MAX_PAGE_CHARS). Whatever a filter puts out counts against MAX_DECODED as it comes out, also
when its stream is then refused, and a used up limit ends the whole read. An accepted limit: a small
crafted file can still cost time and memory. The user attaches the file himself, and the caller has its
own time limit. Refused reasons:
- bad_input:data: not exactly bytes (a path, a bytearray and a file object are refused, not read);
- too_large: over MAX_BYTES; checked before anything looks at the content;
- encrypted: the file has an encryption entry, also when it opens without a password. A plain PDF
  that has the name /Encrypt uncompressed in its bytes is refused as well;
- pdf_view_missing: QtPdf is not installed;
- broken: the check found a missing or damaged piece, the page counts differ, QtPdf cannot open it, or
  QtPdf fails while reading;
- unsupported: a piece uses a form that is not checked here (an LZW or RunLength stream, an inline image
  with a palette, decode parameters or a filter other than Flate, ASCII85 and ASCIIHex, a name over
  MAX_NAME, a tiling pattern that shows text, text after a graphics state that sets a font, for example), or
  page content has a form that QtPdf reads only in part: an array that is not closed or has an array in
  it, a hexadecimal string that is not closed, or one of several content parts that ends inside a comment;
- too_complex: over MAX_PAGE_WORK, MAX_WORK, MAX_PAGE_CHARS, MAX_STEPS, MAX_DECODED, MAX_DEPTH or
  MAX_FORM_DEPTH;
- too_many_pages: over MAX_PAGES; checked before any page is read;
- too_much_text: over MAX_CHARS in total; reading stops at the page that goes over;
- no_text: not one page has text. This is never a PdfText.
"""

import base64
import re
import unicodedata
import zlib
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

# A limit of this reader alone. The attachment caps are higher (20 MiB, talk_attach and the Telegram file module),
# so a caller that reads attachments gets too_large between the two.
MAX_BYTES = 5 * 1024 * 1024
MAX_PAGES = 500
MAX_CHARS = 2_000_000  # all pages together
# Work is counted in content bytes, a form counted each time it is drawn. Pieces of text that run right to
# left cost QtPdf time with the square of their number (25000 pieces take about 2 s), so a page also counts
# shows * shows // SHOWS_SQUARE, where a show is one operator that shows text.
MAX_PAGE_WORK = 4 * 1024 * 1024
MAX_WORK = 16 * 1024 * 1024  # all pages together
SHOWS_SQUARE = 150
DRAW_WORK = 64  # one drawn form, whatever its size
MAX_DECODED = 32 * 1024 * 1024  # all decoded streams together
MAX_DEPTH = 64  # nesting of objects and marked content
MAX_FORM_DEPTH = 40  # QtPdf leaves out what a form deeper than this draws
MAX_STRING = 32767  # QtPdf drops the rest of a longer string
MAX_NAME = 254  # QtPdf cuts a longer name, and then does not find what it names
MAX_OBJECTS = 4 * 1024 * 1024  # object numbers
# What the check itself does: about one step for one token of a page, more for costlier pieces.
MAX_STEPS = 4_000_000
# The text of one page before QtPdf builds it: string bytes, each time they are drawn, times the longest
# text one code of a font stands for. QtPdf also spells out ligatures; a font that maps its codes to them
# with a range is not seen here and can give up to 18 times as much.
MAX_PAGE_CHARS = 200_000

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
    left_out: tuple[str, ...] = ()  # of "annotation" and "form_field", in this order


def read_pdf(data: object) -> PdfText | Refused:
    """The text of every page, or why the file is refused (see the module text)."""
    if type(data) is not bytes:
        return Refused("bad_input:data")
    if len(data) > MAX_BYTES:
        return Refused("too_large")
    start = data.find(b"%PDF-", 0, 1024)
    if start > 0:  # offsets in the file count from its header
        data = data[start:]
    if _ENCRYPT.search(data):
        return Refused("encrypted")
    try:
        from PySide6 import QtCore, QtPdf
    except ImportError:
        return Refused("pdf_view_missing")
    try:
        file = _File(data)
        checked = file.check()
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # a shape the check did not expect is a damaged file
        return Refused("broken")
    try:
        buffer = QtCore.QBuffer()
        buffer.setData(data)
        buffer.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)
        document = QtPdf.QPdfDocument()
        try:
            document.load(buffer)
            if document.status() != QtPdf.QPdfDocument.Status.Ready:
                return Refused("broken")
            return _pages(document, checked, tuple(sorted(file.left_out)))
        finally:
            document.close()  # before the buffer it reads from
            buffer.close()
    except Exception:  # a Qt failure is an answer too; its message may quote the document
        return Refused("broken")


def _pages(document, checked: int, left_out: tuple[str, ...] = ()) -> PdfText | Refused:
    count = document.pageCount()
    if count != checked:
        return Refused("broken")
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
    return PdfText(count, tuple(pages), empty, left_out)


def _readable(text: str) -> bool:
    """True when one character is neither a blank, a control or unassigned code, nor U+FFFD."""
    return any(unicodedata.category(char)[0] not in "CZ" and char != "\ufffd" for char in text)


class _Stop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _only_one_object(error: Exception) -> None:
    """Raises a used up limit again: a loop over objects goes on only after damage to one of them."""
    if isinstance(error, _Stop) and error.reason not in ("broken", "unsupported"):
        raise error


class _Name(bytes):
    pass


class _Word(bytes):
    """A keyword: true, null, obj, stream, ..."""


class _Ref(NamedTuple):
    number: int


class _Stream(NamedTuple):
    info: dict
    raw: bytes | memoryview


class _Cost(NamedTuple):
    work: int = 0
    shows: int = 0
    chars: int = 0  # text, before growth
    growth: int = 1  # the longest text for one code, over all fonts
    height: int = 0  # levels of forms below this content
    fonts: frozenset[tuple[int, int]] = frozenset()  # with drawn glyphs; read once for each page
    unpacked: int = 0  # what the inline images were charged against MAX_DECODED


class _Scope(NamedTuple):
    """Where one content finds what it names: its own resources, then those of the page."""
    own: dict
    page: dict


_END = rb"(?![^\x00\t\n\x0c\r ()<>\[\]{}/%])"  # the end of a name, number or keyword
_REGULAR = rb"[^\x00\t\n\x0c\r ()<>\[\]{}/%]"
# Each repeat of _SPACE or of an escape is possessive (++, *+): any other keeps over 100 bytes of state for each.
_SPACE = rb"(?:[\x00\t\n\x0c\r ]++|%[^\r\n]*+(?=[\r\n]|\Z))"
_PLAIN_STRING = rb"\((?P<text>[^()\\]*+(?:\\.[^()\\]*+)*+)\)"
_SKIP = re.compile(_SPACE + rb"*+")
_TOKEN = re.compile(
    rb"(?P<mark><<|>>|\[|\])|<(?P<hex>[0-9A-Fa-f\x00\t\n\x0c\r ]*)>|/(?P<name>" + _REGULAR + rb"*)|"
    + _PLAIN_STRING + rb"|(?P<open>\()|(?P<ref>\d{1,10})" + _SPACE + rb"++\d{1,5}" + _SPACE + rb"++R" + _END
    + rb"|(?P<word>" + _REGULAR + rb"+)", re.DOTALL)
_AFTER_NUMBER = re.compile(_SPACE + rb"*+(?:\d{1,5}+" + _SPACE + rb"*+)?+")  # what _TOKEN tries for a reference
_NO_HEX_END = re.compile(rb"<[0-9A-Fa-f\x00\t\n\x0c\r ]*+")
_PAREN = re.compile(rb"\\.|[()]", re.DOTALL)
_ESCAPE = re.compile(rb"\\(?:[0-7]{1,3}|\r\n|.)", re.DOTALL)
_CHARACTER = re.compile(_ESCAPE.pattern + rb"|.", re.DOTALL)
_HEX_NAME = re.compile(rb"#([0-9A-Fa-f]{2})")
_NUMBER = re.compile(rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_SECTION = re.compile(rb"[\x00\t\n\x0c\r ]*(\d+) +(\d+) *(?:\r\n|\n|\r)")
_ROW = re.compile(rb"(\d{10}) (\d{5}) ([nf])(?: \r| \n|\r\n)")
_DRAW = rb"/(?P<draw>" + _REGULAR + rb"*)" + _SPACE + rb"++Do" + _END
_CONTENT = re.compile(
    rb"(?P<note>%[^\r\n]*)|" + _DRAW + rb"|/(?P<name>" + _REGULAR + rb"*)|" + _PLAIN_STRING
    + rb"|(?P<array>[\[\]])|(?P<open>\()|<<|<(?P<hex>[^>]*)>?|(?P<word>" + _REGULAR + rb"+)", re.DOTALL)
_NOTE = re.compile(rb"%[^\r\n]*")
_SHOWS = (b"Tj", b"TJ", b"'", b'"')
_DRAWS = re.compile(rb"(?<!" + _REGULAR + rb")(?:T[fjJ]|Do|gs|['\"])" + _END)  # sets a font, shows text, draws a form
_BLANKS = b"\x00\t\n\x0c\r "
_LOOSE = re.compile(rb"[\x80\xff]")  # QtPdf ends a name or an operator of a page at these bytes
_CODES = re.compile(rb"<<|<(?P<hex>[^>]*)>?")
_NOT_HEX = re.compile(rb"[^0-9A-Fa-f]+")
_IMAGE_END = re.compile(rb"[\x00\t\n\x0c\r ]*EI" + _END)
_IMAGE_KEYS = {
    b"W": b"W", b"Width": b"W", b"H": b"H", b"Height": b"H", b"BPC": b"BPC", b"BitsPerComponent": b"BPC",
    b"CS": b"CS", b"ColorSpace": b"CS", b"IM": b"IM", b"ImageMask": b"IM", b"D": b"D", b"Decode": b"D",
    b"I": b"I", b"Interpolate": b"I", b"F": b"F", b"Filter": b"F",
}
_PACKED_TEXT = {  # filters of an inline image whose data ends at a mark
    b"AHx": re.compile(rb"[0-9A-Fa-f\t\n\r ]*>"), b"A85": re.compile(rb"[!-uz\t\n\r ]*~>"),
}
_PACKED_TEXT |= {b"ASCIIHexDecode": _PACKED_TEXT[b"AHx"], b"ASCII85Decode": _PACKED_TEXT[b"A85"]}
_MARKS = {b"FEFF": b"\xfe\xff", b"EFBBBF": b"\xef\xbb\xbf"}  # byte order marks, which are no text
_FEED = 1024  # bytes of packed data that are unpacked at a time
_PIECE = 16 * 1024  # bytes that are taken out of a stream before they are counted
_COLOURS = {b"G": 1, b"DeviceGray": 1, b"RGB": 3, b"DeviceRGB": 3, b"CMYK": 4, b"DeviceCMYK": 4}


def _name(raw: bytes) -> _Name:
    if len(raw) > MAX_NAME:  # as written: QtPdf cuts it before it reads the #xx in it
        raise _Stop("unsupported")
    return _Name(_HEX_NAME.sub(lambda match: bytes([int(match[1], 16)]), raw))


def _need(value: Any, kind: type) -> Any:
    if type(value) is not kind:
        raise _Stop("broken")
    return value


class _File:
    """The structure of one PDF, read strictly: nothing is repaired or guessed."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.places: dict[int, tuple[int, int, int] | None] = {}  # (1, offset, 0) or (2, object stream, index)
        self.objects: dict[int, Any] = {}
        self.failed: set[int] = set()  # objects that cannot be read, and those that are being read
        self.packs: dict[int, tuple[bytes, list[int]] | None] = {}  # None: as failed, for an object stream
        self.costs: dict[tuple[int, int, int], _Cost | None] = {}  # of a form, with its resources and the page's
        self.fonts: dict[tuple[int, int], _Cost] = {}
        self.growths: dict[int, int] = {}
        self.given: dict[tuple[int, int], _Cost] = {}  # what the fonts of these resources cost
        self.tiles: set[tuple[int, int]] = set()  # patterns that were checked, with their resources
        self.left_out: set[str] = set()
        self.spoken: dict[int, int] = {}
        self.steps = 0
        self.seen: dict[int, Any] = {}  # what streams() has been through, by its id, so it has to stay alive
        self.decoded = 0
        self.unpacked = 0  # the part of decoded that is inline images
        self.size = 0

    def check(self) -> int:
        """The number of pages. Raises _Stop when the file is not sound or asks for too much work."""
        if not self.data.startswith(b"%PDF-"):
            raise _Stop("broken")
        root = self.dictionary(self.cross_reference().get(b"Root"))
        pages = self.page_tree(root.get(b"Pages"))
        whole = 0
        for page, resources in pages:
            cost = self.page_cost(page, resources)
            work, shows, growth = cost.work, cost.shows, cost.growth
            used, left = set(cost.fonts), list(cost.fonts)
            while left:  # the glyphs of a font may use other fonts
                font = self.fonts[left.pop()]
                self.spend(4 + 4 * len(font.fonts))
                work, shows, growth = work + font.work, shows + font.shows, max(growth, font.growth)
                left.extend(font.fonts - used)
                used |= font.fonts
            work += shows * shows // SHOWS_SQUARE
            whole += work
            if work > MAX_PAGE_WORK or whole > MAX_WORK or cost.chars * growth > MAX_PAGE_CHARS:
                raise _Stop("too_complex")
        self.annotations(pages)
        return len(pages)

    def spend(self, steps: int) -> None:
        """Counts work of the check itself; called before the work, or after one piece of it."""
        self.steps += max(steps, 0)  # work that is done never comes back
        if self.steps > MAX_STEPS:
            raise _Stop("too_complex")

    def string_end(self, data: bytes, at: int) -> int:
        """The position after the string that opens at ``at`` and has parentheses inside."""
        depth = 0
        for match in _PAREN.finditer(data, at):
            self.spend(1)
            depth += {b"(": 1, b")": -1}.get(match[0], 0)
            if depth == 0:
                return match.end()
        self.spend((len(data) - at) // 16)
        raise _Stop("broken")

    # objects

    def parse(self, data: bytes, at: int, depth: int = 0) -> tuple[Any, int]:
        """The object or keyword at ``at``, and the position after it."""
        if depth > MAX_DEPTH:
            raise _Stop("too_complex")
        at = at if 0 <= at < len(data) else len(data)  # the file may write any offset; nothing is out there
        start = _SKIP.match(data, at).end()  # type: ignore[union-attr]
        match = _TOKEN.match(data, start)
        if match is None:
            tried = _NO_HEX_END.match(data, start)
            self.spend(4 + ((tried.end() if tried else start) - at) // 16)
            raise _Stop("broken")
        self.spend(4 + (match.end() - at) // 16)
        kind, at = match.lastgroup, match.end()
        if kind == "name":
            return _name(match["name"]), at
        if kind == "ref":
            return _Ref(int(match["ref"])), at
        if kind == "text":
            return match["text"], at
        if kind == "hex":  # its digits as written, but a string without text is told from the literal (FEFF)
            digits = match["hex"].translate(None, _BLANKS)
            return _MARKS.get(digits.upper(), match["hex"] if digits else b""), at
        if kind == "open":
            end = self.string_end(data, match.start())
            self.spend((end - at) // 16)
            return data[at:end - 1], end
        if kind == "word":
            word = match["word"]
            if word.isdigit():  # not a reference, but the blanks and comments after it were gone through
                self.spend((_AFTER_NUMBER.match(data, at).end() - at) // 16)  # type: ignore[union-attr]
            if not _NUMBER.fullmatch(word):
                return {b"true": True, b"false": False, b"null": None}.get(word, _Word(word)), at
            return (float(word) if b"." in word else int(word)), at
        close = {b"<<": b">>", b"[": b"]"}.get(match["mark"])
        if close is None:
            return _Word(match["mark"]), at
        items = []
        while True:
            item, at = self.parse(data, at, depth + 1)
            if type(item) is _Word:
                if item != close:
                    raise _Stop("broken")
                break
            items.append(item)
        if close == b"]":
            return items, at
        keys = items[::2]
        if len(items) % 2 or any(type(key) is not _Name for key in keys) or len(set(keys)) != len(keys):
            raise _Stop("broken")
        return dict(zip(keys, items[1::2])), at

    def keyword(self, at: int) -> tuple[_Word, int]:
        """The keyword at ``at``: a string or a name with the same letters is none, and QtPdf reads on after it."""
        word, at = self.parse(self.data, at)
        return _need(word, _Word), at

    def object_at(self, at: int, number: int | None = None) -> Any:
        """The body of the ``n g obj`` at this offset; its number has to be the expected one."""
        found, at = self.parse(self.data, at)
        _, at = self.parse(self.data, at)
        word, at = self.keyword(at)
        if type(found) is not int or number not in (None, found) or word != b"obj":
            raise _Stop("broken")
        value, at = self.parse(self.data, at)
        word, at = self.keyword(at)
        if word == b"endobj":
            return value
        if word != b"stream" or type(value) is not dict:
            raise _Stop("broken")
        at += 2 if self.data[at:at + 2] == b"\r\n" else 1
        length = _need(self.get(value.get(b"Length")), int)
        if length < 0 or self.keyword(at + length)[0] != b"endstream":
            raise _Stop("broken")
        return _Stream(value, memoryview(self.data)[at:at + length])  # streams may overlap: no copy yet

    def get(self, value: Any) -> Any:
        """The value itself, or what a reference leads to (None when there is no such object)."""
        first = value
        try:
            for _ in range(MAX_DEPTH):
                if type(value) is not _Ref:
                    return value
                self.spend(1)
                value = self.load(value.number)
            raise _Stop("broken")
        except Exception:  # each reference to the first one would go through all of them again
            self.objects.pop(first.number, None)
            self.failed.add(first.number)
            raise

    def load(self, number: int) -> Any:
        if number in self.objects:
            return self.objects[number]
        place = self.places.get(number)
        if place is None or number >= self.size:
            return None
        if number in self.failed:  # each reference to it would read it again
            raise _Stop("broken")
        self.failed.add(number)
        kind, where, index = place
        if kind == 1:
            value = self.object_at(where, number)
        else:
            if where not in self.packs:
                self.packs[where] = None
                self.packs[where] = self.unpack(where)
            pack = self.packs[where]
            if pack is None:
                raise _Stop("broken")
            body, heads = pack
            if heads[2 * index] != number:
                raise _Stop("broken")
            value, _ = self.parse(body, heads[2 * index + 1])
        self.objects[number] = value
        self.failed.discard(number)
        return value

    def unpack(self, number: int) -> tuple[bytes, list[int]]:
        """An object stream: its bytes, and number and position of each object in turn."""
        place = self.places.get(number)
        if place is None or place[0] != 1:
            raise _Stop("broken")
        pack = _need(self.load(number), _Stream)
        body = self.decode(pack)
        first, count = _need(self.get(pack.info.get(b"First")), int), _need(self.get(pack.info.get(b"N")), int)
        if first < 0:
            raise _Stop("broken")
        self.spend(min(first, len(body)))
        heads = [int(word) for word in body[:first].split()]
        if len(heads) != 2 * count:
            raise _Stop("broken")
        return body, [head + first * (i % 2) for i, head in enumerate(heads)]

    def dictionary(self, value: Any) -> dict:
        return _need(self.get(value), dict)

    def resource(self, holder: dict, key: bytes, instead: dict | None = None) -> dict:
        """A dictionary in the resources, ``instead`` when there is none. QtPdf takes other things for one too,
        such as a stream, so those are refused and never passed over."""
        if self.get(holder.get(key)) is None:
            return {} if instead is None else instead
        return self.dictionary(holder[key])

    # the cross-reference data

    def cross_reference(self) -> dict:
        """Fills self.places, the newest entry first, and gives the newest trailer."""
        start = self.data.rfind(b"startxref")
        if not 0 <= start <= len(self.data) - 17:  # QtPdf misses one so near the end and takes the one before it
            raise _Stop("broken")
        at, newest, seen = self.parse(self.data, start + 9)[0], None, set()
        while at is not None:
            if type(at) is not int or at in seen or not 0 < at < len(self.data):
                raise _Stop("broken")
            seen.add(at)
            if self.data.startswith(b"xref", at):
                trailer = self.table(at + 4)
            else:
                trailer = self.table_stream(at)
            if newest is None:
                newest = trailer
                self.size = _need(trailer.get(b"Size"), int)
            at = trailer.get(b"Prev")
        if newest is None:
            raise _Stop("broken")
        return newest

    def table(self, at: int) -> dict:
        free, listed = [], set()
        while section := _SECTION.match(self.data, at):
            self.spend(8 + (section.end() - at) // 16)
            at = section.end()
            first, count = int(section[1]), int(section[2])
            if first + count > MAX_OBJECTS or 20 * count > len(self.data) - at:
                raise _Stop("broken")
            self.spend(8 * count)
            for number in range(first, first + count):
                row = _ROW.match(self.data, at)
                if row is None:
                    raise _Stop("broken")
                at = row.end()
                if number in listed:  # QtPdf takes the last one
                    raise _Stop("broken")
                listed.add(number)
                if row[3] == b"n":
                    self.places.setdefault(number, (1, int(row[1]), 0))
                else:
                    free.append(number)
        word, at = self.keyword(at)
        trailer = _need(self.parse(self.data, at)[0], dict)
        if word != b"trailer":
            raise _Stop("broken")
        if b"XRefStm" in trailer:  # a file for old and new readers: the stream has what the table calls free
            known = set(self.places) if trailer.get(b"Prev") is None else None
            self.table_stream(_need(trailer[b"XRefStm"], int))
            if known is not None:  # the oldest table: QtPdf leaves its stream out, so that text would be missing
                self.failed.update(n for n, place in self.places.items() if place and n not in known)
        for number in free:
            self.places.setdefault(number, None)
        return trailer

    def table_stream(self, at: int) -> dict:
        info, _ = found = _need(self.object_at(at), _Stream)
        widths = info.get(b"W")
        if info.get(b"Type") != b"XRef" or type(widths) is not list or len(widths) != 3:
            raise _Stop("broken")
        if any(type(width) is not int or not 0 <= width <= 8 for width in widths) or not widths[1]:
            raise _Stop("broken")
        body, at = self.decode(found), 0
        index = info.get(b"Index", [0, info.get(b"Size")])
        if type(index) is not list or any(type(n) is not int for n in index) or not any(index[1::2]):
            raise _Stop("broken")  # QtPdf takes an /Index without any entry for one that is not there
        listed: set[int] = set()
        for first, count in zip(index[::2], index[1::2], strict=True):
            if not 0 <= first <= first + count <= MAX_OBJECTS or at + count * sum(widths) > len(body):
                raise _Stop("broken")
            self.spend(8 + 8 * count)
            for number in range(first, first + count):
                if number in listed:  # QtPdf takes the last one
                    raise _Stop("broken")
                listed.add(number)
                fields = []
                for width in widths:
                    fields.append(int.from_bytes(body[at:at + width], "big"))
                    at += width
                kind = fields[0] if widths[0] else 1
                self.places.setdefault(number, (kind, fields[1], fields[2]) if kind in (1, 2) else None)
        return info

    # streams

    def decode(self, stream: _Stream) -> bytes:
        """The decoded bytes. A stream that does not decode to its own end is broken."""
        filters, options = (self.get(stream.info.get(key)) for key in (b"Filter", b"DecodeParms"))
        filters = [] if filters is None else filters if type(filters) is list else [filters]
        self.spend(8 + len(filters))
        options = options if type(options) is list else [options] * len(filters)
        if not filters:
            self.count(len(stream.raw))
            return bytes(stream.raw)
        body = stream.raw
        for name, option in zip(map(self.get, filters), map(self.get, options), strict=True):
            ascii85 = _need(name, _Name) in (b"ASCII85Decode", b"A85")
            self.spend(8 + len(body) // (4 if ascii85 else 16))
            body = bytes(body)
            if name in (b"FlateDecode", b"Fl"):
                body = self.inflate(body, option or {})
            elif ascii85:
                body = body.strip(_BLANKS)
                if not body.endswith(b"~>"):
                    raise _Stop("broken")
                most = len(body) + 4 * body.count(b"z")  # one z is four bytes
                if most > MAX_DECODED - self.decoded:
                    raise _Stop("too_complex")
                try:
                    body = base64.a85decode(body.removeprefix(b"<~")[:-2], ignorechars=_BLANKS)
                except ValueError:  # what came out before the fault is lost
                    self.count(most)
                    raise _Stop("broken") from None
                self.count(len(body))
            elif name in (b"ASCIIHexDecode", b"AHx"):
                digits, end, _ = body.partition(b">")
                digits = digits.translate(None, _BLANKS)
                if not end:
                    raise _Stop("broken")
                self.count((len(digits) + 1) // 2)  # two digits are one byte, also those before a fault
                body = bytes.fromhex((digits + b"0" * (len(digits) % 2)).decode("ascii"))
            else:
                raise _Stop("unsupported")
        return bytes(body)

    def count(self, size: int) -> None:
        self.decoded += size
        if self.decoded > MAX_DECODED:
            raise _Stop("too_complex")

    def inflate(self, body: bytes, option: dict) -> bytes:
        """The unpacked bytes. Each piece is counted as it comes out, so before anything is checked; a predictor
        only makes them fewer."""
        engine, pieces, at, rest = zlib.decompressobj(), [], 0, b""
        while not engine.eof:
            if not rest:
                rest = body[at:at + _FEED]
                at += len(rest)
            try:
                piece = engine.decompress(rest, _PIECE)
            except zlib.error:  # what came out before the fault is lost, at most one piece
                self.count(_PIECE)
                raise _Stop("broken") from None
            self.count(len(piece))
            if not piece and not rest:  # the data ends before the stream does
                raise _Stop("broken")
            pieces.append(piece)
            rest = engine.unconsumed_tail
        if engine.unused_data.strip(_BLANKS) or body[at:].strip(_BLANKS):
            raise _Stop("broken")
        out = b"".join(pieces)
        predictor = self.get(option.get(b"Predictor", 1))
        if predictor == 1 or not out:
            return out
        colours, bits, columns = (
            self.get(option.get(key, usual)) for key, usual in ((b"Colors", 1), (b"BitsPerComponent", 8), (b"Columns", 1)))
        if predictor not in range(10, 16) or colours != 1 or bits != 8 or _need(columns, int) < 1:
            raise _Stop("unsupported")
        if len(out) % (columns + 1):
            raise _Stop("broken")
        self.spend(len(out) // 4 + len(out) // (columns + 1))
        rows, above = [], bytes(columns)
        for at in range(0, len(out), columns + 1):
            row = out[at + 1:at + 1 + columns]
            if out[at] == 2:
                row = bytes((x + y) & 255 for x, y in zip(row, above))
            elif out[at]:
                raise _Stop("unsupported")
            rows.append(row)
            above = row
        return b"".join(rows)

    # pages and what they draw

    def page_tree(self, top: Any) -> list[tuple[dict, dict]]:
        """Every page in order, with its resources; each node's /Count has to be true."""
        pages: list[tuple[dict, dict]] = []
        seen: set[int] = set()

        def visit(value: Any, resources: Any, depth: int) -> None:
            node = self.dictionary(value)
            if id(node) in seen or depth > MAX_DEPTH:
                raise _Stop("broken")
            seen.add(id(node))
            resources = node.get(b"Resources", resources)
            kind = self.get(node.get(b"Type"))
            if kind == b"Page" and b"Kids" not in node:
                pages.append((node, self.dictionary({} if resources is None else resources)))
                if len(pages) > MAX_PAGES:
                    raise _Stop("too_many_pages")
                return
            if kind != b"Pages":
                raise _Stop("broken")
            before = len(pages)
            for kid in _need(self.get(node.get(b"Kids")), list):
                visit(kid, resources, depth + 1)
            if self.get(node.get(b"Count")) != len(pages) - before:
                raise _Stop("broken")

        visit(top, None, 0)
        if not pages:
            raise _Stop("broken")
        return pages

    def page_cost(self, page: dict, resources: dict) -> _Cost:
        contents = page.get(b"Contents")
        if contents is None:
            return _Cost()
        contents = self.get(contents)
        parts = contents if type(contents) is list else [contents]
        bodies = [self.decode(_need(self.get(part), _Stream)) for part in parts]
        joints, end = [], -1
        for body in bodies[:-1]:
            end += len(body) + 1
            joints.append(end)
        return self.content_cost(b" ".join(bodies), resources, resources, 0, joints)

    def annotations(self, pages: list[tuple[dict, dict]]) -> None:
        """Notes in left_out what the annotations of the pages may show; nothing of it is read.

        They have MAX_STEPS of their own. One that is damaged or not supported does not refuse the file: text
        that QtPdf reads whole stays readable, and it counts as an annotation. A used up limit ends the read."""
        before, self.steps = self.steps, 0
        for page, _ in pages:
            found = page.get(b"Annots")
            try:
                entries = [] if found is None else _need(self.get(found), list)
            except Exception as error:
                _only_one_object(error)
                entries = [None]
            for entry in entries:
                self.spend(4)
                try:
                    kind = self.annotation(_need(self.get(entry), dict))
                except Exception as error:
                    _only_one_object(error)
                    kind = "annotation"
                if kind:
                    self.left_out.add(kind)
        self.steps += before

    def annotation(self, entry: dict) -> str:
        """What this annotation leaves out of the text, or an empty string."""
        def filled(value: Any) -> bool:
            if value is None:
                return False
            value = self.get(value)  # None for a reference to a missing object, which is not empty for sure
            if type(value) is not bytes:
                return value not in (b"", [], {})
            text = b""  # what the escapes stand for, but a letter for itself: no control character is empty
            for match in _CHARACTER.finditer(value):
                self.spend(1)
                one, escaped = match[0], match[0][1:]
                if escaped[:1].isdigit() and escaped[:1] < b"8":
                    one = bytes([int(escaped, 8) & 255])
                elif escaped:  # the end of a line stands for nothing
                    one = escaped.strip(b"\r\n")
                text += one
                if len(text) > 3:
                    return True
            return text != b"" and text not in _MARKS.values()

        def inherited(key: bytes) -> Any:  # a field gets what it does not have from the fields above it
            field = entry
            for _ in range(MAX_DEPTH):
                self.spend(4)
                if field.get(key) is not None:
                    return field[key]
                if field.get(b"Parent") is None:
                    return None
                field = _need(self.get(field[b"Parent"]), dict)
            raise _Stop("broken")

        kind = _need(self.get(entry.get(b"Subtype")), _Name)
        if kind in (b"Link", b"Popup"):
            return ""
        if kind in (b"FreeText", b"Stamp"):
            return "annotation"
        if kind == b"Widget":
            value = inherited(b"V")
            if filled(value):
                return "form_field"
            if isinstance(self.get(value), bytes) or filled(inherited(b"I")):  # an empty choice can have a label
                options = self.get(inherited(b"Opt"))
                for option in options if type(options) is list else []:
                    self.spend(4)
                    option = self.get(option)
                    if type(option) is list and len(option) > 1 and not filled(option[0]) and filled(option[1]):
                        return "form_field"
            if entry.get(b"MK") is not None and filled(_need(self.get(entry[b"MK"]), dict).get(b"CA")):  # a caption
                return "annotation"
        return "annotation" if filled(entry.get(b"AP")) or filled(entry.get(b"Contents")) else ""

    def content_cost(self, body: bytes, resources: dict, page: dict, depth: int, joints: Sequence[int] = ()) -> _Cost:
        """What this content costs, with every form it draws; checks all of it on the way.

        joints are the places in body where one part of the content of a page ends.
        """
        if depth > MAX_FORM_DEPTH:
            raise _Stop("too_complex")
        given = self.resource_cost(resources, page, depth)
        scope = _Scope(resources, page)
        work, growth, fonts = len(body), given.growth, set(given.fonts)
        shows = chars = height = marks = unpacked = at = 0
        array = other = False  # other: a graphics state has set a font, and QtPdf shows text in another one
        name = None
        while match := _CONTENT.search(body, at):
            self.spend(1)
            if work > MAX_PAGE_WORK:
                raise _Stop("too_complex")
            before, name = name, None
            at, kind = match.end(), match.lastgroup
            if kind in ("note", "draw"):
                self.notes(body, match.start(), at, joints)
            if kind == "note":  # it does not come between a name and its operator
                name = before
            if kind == "array":
                if array and match[0] == b"[":
                    raise _Stop("unsupported")
                array = match[0] == b"["
            elif kind == "draw":
                if _LOOSE.search(match["draw"]):
                    raise _Stop("unsupported")
                drawn = self.drawn_cost(_name(match["draw"]), scope, depth)
                self.spend(8 + 4 * len(drawn.fonts))
                fonts |= drawn.fonts
                if other and drawn.shows:
                    raise _Stop("unsupported")
                work, shows, chars = work + drawn.work, shows + drawn.shows, chars + drawn.chars
                growth, height = max(growth, drawn.growth), max(height, drawn.height)
                unpacked += drawn.unpacked
            elif kind == "name":
                if _LOOSE.search(match["name"]):
                    raise _Stop("unsupported")
                name = _name(match["name"])
            elif kind in ("text", "open"):
                if kind == "open":
                    at = self.string_end(body, match.start())
                length = at - match.start() - 2
                if length > MAX_STRING and len(_ESCAPE.sub(b"x", body[match.start() + 1:at - 1])) > MAX_STRING:
                    raise _Stop("unsupported")
                chars += length + 2  # QtPdf may start a new line for each string
            elif kind == "hex":
                if not match[0].endswith(b">"):
                    raise _Stop("unsupported")  # QtPdf takes the rest of the content as its digits
                if _NOT_HEX.search(match["hex"].translate(None, _BLANKS)):
                    raise _Stop("unsupported")  # the > may belong to a later string, and what is between is lost
                digits = len(match["hex"].translate(None, _BLANKS))
                if digits > 2 * MAX_STRING:
                    raise _Stop("unsupported")
                chars += (digits + 1) // 2 + 2
            elif kind == "word":
                word = match["word"]
                if word in _SHOWS:
                    if other:
                        raise _Stop("unsupported")
                    shows += 1
                elif word == b"gs":
                    other = other or self.sets_font(before, scope)
                elif word in (b"BMC", b"BDC"):
                    marks += 1
                    if marks > MAX_DEPTH:
                        raise _Stop("too_complex")
                    if word == b"BDC":  # its /ActualText takes the place of what is shown
                        chars += self.actual_text(scope)
                elif word == b"EMC":
                    marks = max(marks - 1, 0)
                elif word == b"Do":  # without a name before it
                    raise _Stop("broken")
                elif word == b"BI":
                    held = self.unpacked
                    at = self.image_end(body, at, scope, joints)
                    unpacked += self.unpacked - held
                elif len(word) > MAX_NAME or _LOOSE.search(word):
                    raise _Stop("unsupported")
        if array:
            raise _Stop("unsupported")
        return _Cost(work, shows, chars, growth, height, frozenset(fonts), unpacked)

    def look(self, kind: bytes, scope: _Scope) -> Iterator[dict]:
        """The resources of this kind that a content can name, its own first. Stop as soon as the name is found."""
        if found := self.resource(scope.own, kind):
            yield found
        if scope.own is not scope.page and (found := self.resource(scope.page, kind)):
            yield found

    def notes(self, body: bytes, start: int, end: int, joints: Sequence[int]) -> None:
        """Refuses a comment in this piece of body that hides the start of the next part."""
        for note in _NOTE.finditer(body, start, end) if joints else ():
            joint = bisect_left(joints, note.start())
            if joint < len(joints) and joints[joint] < note.end():
                raise _Stop("unsupported")

    def image_end(self, body: bytes, at: int, scope: _Scope, joints: Sequence[int] = ()) -> int:
        """The position after the inline image whose BI ends at ``at``.

        QtPdf takes the length of the data from the entries, or from the data itself when a filter packs it,
        and what follows it is content again. So the entries are a closed list, and EI has to stand exactly
        where the data ends."""
        entries: dict[bytes, Any] = {}
        start = at
        while True:
            key, at = self.parse(body, at)
            if type(key) is _Word:
                break
            value, at = self.parse(body, at)
            name = _IMAGE_KEYS.get(key) if type(key) is _Name else None
            if name is None or name in entries:
                raise _Stop("unsupported")
            entries[name] = value
        self.notes(body, start, at, joints)
        if key != b"ID" or body[at:at + 1] not in (b" ", b"\t", b"\r", b"\n", b"\x0c", b"\x00"):
            raise _Stop("unsupported" if at < len(body) else "broken")
        width, height = _need(entries.get(b"W"), int), _need(entries.get(b"H"), int)
        if width < 1 or height < 1:
            raise _Stop("broken")
        bits = 1
        if b"CS" in entries:
            colour, bits = entries[b"CS"], entries.get(b"BPC")
            if type(colour) is not _Name or colour not in _COLOURS or type(bits) is not int:
                raise _Stop("unsupported")
            if bits not in (1, 2, 4, 8, 16) or entries.get(b"IM") not in (None, False):
                raise _Stop("unsupported")
            for named in self.look(b"ColorSpace", scope):  # the file may give the name another meaning
                if any(same in named for same, parts in _COLOURS.items() if parts == _COLOURS[colour]):
                    raise _Stop("unsupported")
            bits *= _COLOURS[colour]
        size = height * ((width * bits + 7) // 8)
        at = self.packed_end(body, at + 1, entries[b"F"], size) if b"F" in entries else at + 1 + size
        if at >= len(body):
            raise _Stop("broken")
        end = _IMAGE_END.match(body, at)
        if end is None:
            raise _Stop("unsupported")
        return end.end()

    def packed_end(self, body: bytes, at: int, filters: Any, size: int) -> int:
        """Where the data of an inline image with a filter ends. QtPdf undoes the first filter to find it."""
        first = filters[0] if type(filters) is list and filters else filters
        if type(first) is not _Name:
            raise _Stop("unsupported")
        self.count_image(size)  # QtPdf looks for EI in the data itself when this is too large for it
        if first in _PACKED_TEXT:
            end = _PACKED_TEXT[first].match(body, at)
            if end is None:
                raise _Stop("unsupported")
            self.spend((end.end() - at) // 16)
            data = end[0].translate(None, _BLANKS)
            zeros = data.count(b"z")  # one z is four bytes, other characters are four bytes for five, "~>" is none
            out = 4 * zeros + 4 * (len(data) - 2 - zeros) // 5 if data.endswith(b"~>") else len(data) // 2
            self.count_image(max(0, out - size))
            return end.end()
        if first not in (b"Fl", b"FlateDecode"):
            raise _Stop("unsupported")
        engine, rest = zlib.decompressobj(), b""
        while not engine.eof:
            if not rest:
                rest = body[at:at + _FEED]
                at += len(rest)
            try:
                out = len(engine.decompress(rest, _PIECE))
            except zlib.error:  # what came out before the fault, at most one piece
                self.count_image(min(_PIECE, MAX_DECODED - self.decoded))
                raise _Stop("unsupported") from None
            if not out and not rest:
                raise _Stop("unsupported")
            size -= out
            if size < 0:  # more than declared, which is charged already
                self.count_image(-size)
                size = 0
            self.spend(4 + (len(rest) + out) // 16)
            rest = engine.unconsumed_tail
        return at - len(engine.unused_data)

    def count_image(self, size: int) -> None:
        self.count(size)
        self.unpacked += size

    def sets_font(self, name: _Name | None, scope: _Scope) -> bool:
        """Whether this graphics state, or any of them when the name is not clear, has a font of its own."""
        for states in self.look(b"ExtGState", scope):
            for key in states if name is None else (name,):
                self.spend(2)
                if type(self.get(self.resource(states, key).get(b"Font"))) is list:
                    return True
            if name is not None and self.get(states.get(name)) is not None:
                break  # the state that is meant, so one of the page with this name is another one
        return False

    def actual_text(self, scope: _Scope) -> int:
        """The length of the longest /ActualText that this content can name, in its own resources and the page's."""
        total = 0
        for found in self.look(b"Properties", scope):
            if id(found) not in self.spoken:
                longest = 0
                for key in found:
                    self.spend(4)
                    text = self.get(self.resource(found, key).get(b"ActualText"))
                    longest = max(longest, len(text) if type(text) is bytes else 0)
                self.spoken[id(found)] = longest
            total += self.spoken[id(found)]
        return total

    def drawn_cost(self, name: _Name, scope: _Scope, depth: int) -> _Cost:
        for found in self.look(b"XObject", scope):
            if name in found:
                form = _need(self.get(found[name]), _Stream)
                break
        else:
            raise _Stop("broken")
        kind = self.get(form.info.get(b"Subtype"))
        if kind == b"Image":  # no text in it
            return _Cost(DRAW_WORK)
        if kind != b"Form":
            raise _Stop("broken")
        own = self.resource(form.info, b"Resources", scope.own)
        key = (id(form), id(own), id(scope.page))  # an answer is true for a page with the same resources only
        if key not in self.costs:
            self.costs[key] = None
            self.costs[key] = self.content_cost(self.decode(form), own, scope.page, depth + 1)
        elif again := self.costs[key]:
            self.count(again.unpacked)  # QtPdf unpacks the inline images for each draw
        cost = self.costs[key]
        if cost is None:  # being counted: the form draws itself
            raise _Stop("broken")
        if depth + 1 + cost.height > MAX_FORM_DEPTH:  # counted before, where it was drawn less deep
            raise _Stop("too_complex")
        return cost._replace(work=cost.work + DRAW_WORK, height=cost.height + 1)

    def resource_cost(self, resources: dict, page: dict, depth: int) -> _Cost:
        """Checks the fonts and colours this content has, once; ``fonts`` and ``growth`` are the answer."""
        key = (id(resources), id(page))
        if key in self.given:
            return self.given[key]
        for name in (b"ColorSpace", b"Shading"):
            self.streams(resources.get(name))
        drawn: set[tuple[int, int]] = set()
        fresh, growth = [], 1
        for value in self.resource(resources, b"Font").values():
            self.spend(4)
            font = self.dictionary(value)
            growth = max(growth, self.growth(font))
            glyphs = self.resource(font, b"CharProcs")
            if glyphs:
                own = self.resource(font, b"Resources") or page
                name = (id(font), id(own))
                drawn.add(name)
                if name not in self.fonts:
                    self.fonts[name] = _Cost()
                    fresh.append((name, glyphs, own))
        patterns = []
        for value in self.resource(resources, b"Pattern").values():
            self.spend(4)
            pattern = self.get(value)
            if type(pattern) is _Stream:  # not a shading
                patterns.append((pattern, self.resource(pattern.info, b"Resources") or page))
        self.given[key] = given = _Cost(growth=growth, fonts=frozenset(drawn))  # a glyph may ask again
        for name, glyphs, own in fresh:
            total = _Cost()
            fonts: set[tuple[int, int]] = set()
            for glyph in glyphs.values():
                body = self.decode(_need(self.get(glyph), _Stream))
                cost = self.content_cost(body, own, own, depth + 1)
                self.spend(4 + 4 * len(cost.fonts))
                fonts |= cost.fonts
                total = _Cost(total.work + cost.work, total.shows + cost.shows, growth=max(total.growth, cost.growth))
            self.fonts[name] = total._replace(fonts=frozenset(fonts))
        for pattern, own in patterns:
            self.pattern(pattern, own, depth)
        return given

    def pattern(self, pattern: _Stream, own: dict, depth: int) -> None:
        """Refuses a tiling pattern that shows text: QtPdf draws it, but leaves it out of the text."""
        named = self.resource(pattern.info, b"Resources")
        if (id(pattern), id(own)) in self.tiles:
            return
        self.tiles.add((id(pattern), id(own)))
        body = self.decode(pattern)
        words = self.drawing_words(body)  # without these no text, so an image in a filter is no reason to refuse
        fonts = b"Tf" in words or b"gs" in words and self.sets_font(None, _Scope(own, own))
        if b"Do" in words or fonts and words.intersection(_SHOWS) or named.get(b"Pattern"):
            if self.content_cost(body, own, own, depth + 1).shows:
                raise _Stop("unsupported")

    def drawing_words(self, body: bytes) -> set[bytes]:
        """The _DRAWS words of a pattern that are not in a comment, a string or a name."""
        words: set[bytes] = set()
        at = 0 if _DRAWS.search(body) else len(body)
        while match := _CONTENT.search(body, at):
            self.spend(1)
            at, kind = match.end(), match.lastgroup
            if kind == "open" or match["word"] == b"BI":  # a % in an image or a string is no comment
                for found in _DRAWS.finditer(body, at):
                    self.spend(1)
                    words.add(found[0])
                return words
            if kind == "draw":
                words.add(b"Do")
            elif kind == "word":
                words.update(_DRAWS.findall(match["word"]))
        return words

    def growth(self, font: dict) -> int:
        """Checks the streams of a font, and gives the length of the longest text one code stands for."""
        if id(font) not in self.growths:
            self.streams(font)
            longest = 1
            table = self.get(font.get(b"ToUnicode"))
            if type(table) is _Stream:
                body = self.decode(table)
                self.spend(len(body) // 4)
                for code in _CODES.finditer(body):
                    self.spend(1)
                    digits = _NOT_HEX.sub(b"", code["hex"] or b"")
                    if len(digits) > 4 * MAX_PAGE_CHARS:
                        raise _Stop("too_complex")
                    text = bytes.fromhex(digits[:len(digits) // 4 * 4].decode("ascii")).decode("utf-16-be", "replace")
                    longest = max(longest, len(text), len(unicodedata.normalize("NFKC", text)))
            self.growths[id(font)] = longest
        return self.growths[id(font)]

    def streams(self, value: Any) -> None:
        """Decodes every stream this value leads to."""
        stack = [value]
        while stack:
            self.spend(2)
            value = stack.pop()
            if type(value) is _Ref:
                value = self.get(value)
                if value is None:
                    raise _Stop("broken")
            if type(value) not in (_Stream, dict, list) or id(value) in self.seen:
                continue
            self.seen[id(value)] = value  # objects may be references to one array: it is gone through once
            if type(value) is _Stream:
                self.decode(value)
                value = value.info
            self.spend(len(value))
            if type(value) is dict:
                stack.extend(item for key, item in value.items() if key not in (b"CharProcs", b"Resources", b"Parent"))
            elif type(value) is list:
                stack.extend(value)
