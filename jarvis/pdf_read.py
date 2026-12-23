"""Page count and text of a PDF, from its bytes, in memory only. (PDFREAD1)

read_pdf(data) -> PdfText | Refused. No file, no path, no log, no process, no network, and no Qt
application is needed. Never raises, and no reason carries text of the document.

PdfText.pages has one entry per page, in page order: the text as QtPdf gives it (lines end in CRLF),
or None for a page without text, whose number (from 1) is then also in no_text_pages. A page is
without text when it shows no character that can be read: nothing at all (a scan), only blanks, or
only glyphs that QtPdf cannot map to a character. There is no OCR.

Before QtPdf sees the file, _File checks it here, in plain Python: the cross-reference data, the page
tree, and every stream the text depends on (page contents, the forms they draw, fonts). QtPdf repairs
or skips a damaged piece without a word, and it blocks every Python thread while it reads one page, so
both have to be settled before it starts. One doubtful piece refuses the whole file. What cannot be
seen here, so the text may still be wrong or incomplete: damage inside a stream that is not compressed
and keeps its length, and a font that maps its glyphs to wrong characters.

The time is bounded by limits on the work, not by a clock: the limits come from measured files (see
MAX_PAGE_WORK), and only a separate process that can be ended would be a hard limit. Refused reasons:
- bad_input:data: not exactly bytes (a path, a bytearray and a file object are refused, not read);
- too_large: over MAX_BYTES; checked before anything looks at the content;
- encrypted: the file has an encryption entry, also when it opens without a password. A plain PDF
  that has the name /Encrypt uncompressed in its bytes is refused as well;
- pdf_view_missing: QtPdf is not installed;
- broken: the check found a missing or damaged piece, the page counts differ, QtPdf cannot open it, or
  QtPdf fails while reading;
- unsupported: a piece uses a form that is not checked here (an LZW or RunLength stream, for example);
- too_complex: over MAX_PAGE_WORK, MAX_WORK, MAX_DECODED or MAX_DEPTH;
- too_many_pages: over MAX_PAGES; checked before any page is read;
- too_much_text: over MAX_CHARS in total; reading stops at the page that goes over;
- no_text: not one page has text. This is never a PdfText.
"""

import base64
import re
import unicodedata
import zlib
from dataclasses import dataclass
from typing import Any, NamedTuple

# A limit of this reader alone. The attachment caps are higher (20 MiB, talk_attach and telegram_files),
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
MAX_DEPTH = 64  # nesting of objects, forms and marked content
MAX_STRING = 32767  # QtPdf drops the rest of a longer string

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
        checked = _File(data).check()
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
            return _pages(document, checked)
        finally:
            document.close()  # before the buffer it reads from
            buffer.close()
    except Exception:  # a Qt failure is an answer too; its message may quote the document
        return Refused("broken")


def _pages(document, checked: int) -> PdfText | Refused:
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
    return PdfText(count, tuple(pages), empty)


def _readable(text: str) -> bool:
    """True when one character is neither a blank, a control or unassigned code, nor U+FFFD."""
    return any(unicodedata.category(char)[0] not in "CZ" and char != "\ufffd" for char in text)


class _Stop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Name(bytes):
    pass


class _Word(bytes):
    """A keyword: true, null, obj, stream, ..."""


class _Ref(NamedTuple):
    number: int


class _Stream(NamedTuple):
    info: dict
    raw: bytes


class _Cost(NamedTuple):
    work: int = 0
    shows: int = 0
    fonts: frozenset[int] = frozenset()  # with drawn glyphs; read once for each page

    def plus(self, other: "_Cost") -> "_Cost":
        return _Cost(self.work + other.work, self.shows + other.shows, self.fonts | other.fonts)


_END = rb"(?![^\x00\t\n\x0c\r ()<>\[\]{}/%])"  # the end of a name, number or keyword
_REGULAR = rb"[^\x00\t\n\x0c\r ()<>\[\]{}/%]"
_SPACE = rb"(?:[\x00\t\n\x0c\r ]|%[^\r\n]*(?=[\r\n]|\Z))"
_PLAIN_STRING = rb"\((?P<text>[^()\\]*(?:\\.[^()\\]*)*)\)"
_SKIP = re.compile(_SPACE + rb"*")
_TOKEN = re.compile(
    rb"(?P<mark><<|>>|\[|\])|<(?P<hex>[0-9A-Fa-f\x00\t\n\x0c\r ]*)>|/(?P<name>" + _REGULAR + rb"*)|"
    + _PLAIN_STRING + rb"|(?P<open>\()|(?P<ref>\d{1,10})[\x00\t\n\x0c\r ]+\d{1,5}[\x00\t\n\x0c\r ]+R" + _END
    + rb"|(?P<word>" + _REGULAR + rb"+)", re.DOTALL)
_PAREN = re.compile(rb"\\.|[()]", re.DOTALL)
_ESCAPE = re.compile(rb"\\(?:[0-7]{1,3}|\r\n|.)", re.DOTALL)
_HEX_NAME = re.compile(rb"#([0-9A-Fa-f]{2})")
_NUMBER = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")
_SECTION = re.compile(rb"[\x00\t\n\x0c\r ]*(\d+) +(\d+) *(?:\r\n|\n|\r)")
_ROW = re.compile(rb"(\d{10}) (\d{5}) ([nf])(?: \r| \n|\r\n)")
_DRAW = rb"/(?P<draw>" + _REGULAR + rb"*)" + _SPACE + rb"+Do" + _END
_CONTENT = re.compile(
    rb"%[^\r\n]*|" + _DRAW + rb"|/" + _REGULAR + rb"*|" + _PLAIN_STRING
    + rb"|(?P<open>\()|<<|<(?P<hex>[^<>]*)>|(?P<word>" + _REGULAR + rb"+)", re.DOTALL)
_SHOWS = (b"Tj", b"TJ", b"'", b'"')
_HIDDEN = re.compile(_DRAW + rb"|(?:BMC|BDC)" + _END)
_HIDDEN_SHOW = re.compile(rb"(?:T[jJ]|['\"])" + _END)
_IMAGE_END = re.compile(rb"[\x00\t\n\x0c\r ]EI" + _END)


def _name(raw: bytes) -> _Name:
    return _Name(_HEX_NAME.sub(lambda match: bytes([int(match[1], 16)]), raw))


def _string_end(data: bytes, at: int) -> int:
    """The position after the string that opens at ``at`` and has parentheses inside."""
    depth = 0
    for match in _PAREN.finditer(data, at):
        depth += {b"(": 1, b")": -1}.get(match[0], 0)
        if depth == 0:
            return match.end()
    raise _Stop("broken")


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
        self.packs: dict[int, tuple[bytes, list[int]]] = {}
        self.costs: dict[tuple[int, int], _Cost | None] = {}
        self.fonts: dict[int, _Cost] = {}
        self.seen: set[int] = set()  # what streams() has been through
        self.decoded = 0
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
            for font in cost.fonts:
                cost = cost.plus(self.fonts[font])
            work = cost.work + cost.shows * cost.shows // SHOWS_SQUARE
            whole += work
            if work > MAX_PAGE_WORK or whole > MAX_WORK:
                raise _Stop("too_complex")
        return len(pages)

    # objects

    def parse(self, data: bytes, at: int, depth: int = 0) -> tuple[Any, int]:
        """The object or keyword at ``at``, and the position after it."""
        if depth > MAX_DEPTH:
            raise _Stop("too_complex")
        match = _TOKEN.match(data, _SKIP.match(data, at).end())  # type: ignore[union-attr]
        if match is None:
            raise _Stop("broken")
        kind, at = match.lastgroup, match.end()
        if kind == "name":
            return _name(match["name"]), at
        if kind == "ref":
            return _Ref(int(match["ref"])), at
        if kind in ("text", "hex"):
            return match[kind], at
        if kind == "open":
            end = _string_end(data, match.start())
            return data[at:end - 1], end
        if kind == "word":
            word = match["word"]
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

    def object_at(self, at: int, number: int | None = None) -> Any:
        """The body of the ``n g obj`` at this offset; its number has to be the expected one."""
        found, at = self.parse(self.data, at)
        _, at = self.parse(self.data, at)
        word, at = self.parse(self.data, at)
        if type(found) is not int or number not in (None, found) or word != b"obj":
            raise _Stop("broken")
        value, at = self.parse(self.data, at)
        word, at = self.parse(self.data, at)
        if word == b"endobj":
            return value
        if word != b"stream" or type(value) is not dict:
            raise _Stop("broken")
        at += 2 if self.data[at:at + 2] == b"\r\n" else 1
        length = _need(self.get(value.get(b"Length")), int)
        if length < 0 or self.parse(self.data, at + length)[0] != b"endstream":
            raise _Stop("broken")
        return _Stream(value, self.data[at:at + length])

    def get(self, value: Any) -> Any:
        """The value itself, or what a reference leads to (None when there is no such object)."""
        for _ in range(MAX_DEPTH):
            if type(value) is not _Ref:
                return value
            value = self.load(value.number)
        raise _Stop("broken")

    def load(self, number: int) -> Any:
        if number in self.objects:
            return self.objects[number]
        place = self.places.get(number)
        if place is None or number >= self.size:
            return None
        kind, where, index = place
        if kind == 1:
            value = self.object_at(where, number)
        else:
            if where not in self.packs:
                self.packs[where] = self.unpack(where)
            body, heads = self.packs[where]
            if heads[2 * index] != number:
                raise _Stop("broken")
            value, _ = self.parse(body, heads[2 * index + 1])
        self.objects[number] = value
        return value

    def unpack(self, number: int) -> tuple[bytes, list[int]]:
        """An object stream: its bytes, and number and position of each object in turn."""
        place = self.places.get(number)
        if place is None or place[0] != 1:
            raise _Stop("broken")
        pack = _need(self.load(number), _Stream)
        body = self.decode(pack)
        first, count = _need(self.get(pack.info.get(b"First")), int), _need(self.get(pack.info.get(b"N")), int)
        heads = [int(word) for word in body[:first].split()]
        if len(heads) != 2 * count:
            raise _Stop("broken")
        return body, [head + first * (i % 2) for i, head in enumerate(heads)]

    def dictionary(self, value: Any) -> dict:
        return _need(self.get(value), dict)

    # the cross-reference data

    def cross_reference(self) -> dict:
        """Fills self.places, the newest entry first, and gives the newest trailer."""
        start = self.data.rfind(b"startxref")
        if start < 0:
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
        free = []
        while section := _SECTION.match(self.data, at):
            at = section.end()
            first = int(section[1])
            for number in range(first, first + int(section[2])):
                row = _ROW.match(self.data, at)
                if row is None:
                    raise _Stop("broken")
                at = row.end()
                if row[3] == b"n":
                    self.places.setdefault(number, (1, int(row[1]), 0))
                else:
                    free.append(number)
        word, at = self.parse(self.data, at)
        trailer = _need(self.parse(self.data, at)[0], dict)
        if word != b"trailer":
            raise _Stop("broken")
        if b"XRefStm" in trailer:  # a file for old and new readers: the stream has what the table calls free
            self.table_stream(_need(trailer[b"XRefStm"], int))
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
        for first, count in zip(index[::2], index[1::2], strict=True):
            if count < 0 or at + count * sum(widths) > len(body):
                raise _Stop("broken")
            for number in range(first, first + count):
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
        options = options if type(options) is list else [options] * len(filters)
        body = stream.raw
        for name, option in zip(map(self.get, filters), map(self.get, options), strict=True):
            if name in (b"FlateDecode", b"Fl"):
                body = self.inflate(body, option or {})
            elif name in (b"ASCII85Decode", b"A85"):
                body = body.strip(b"\x00\t\n\x0c\r ")
                if not body.endswith(b"~>"):
                    raise _Stop("broken")
                body = base64.a85decode(body.removeprefix(b"<~")[:-2], ignorechars=b"\x00\t\n\x0c\r ")
            elif name in (b"ASCIIHexDecode", b"AHx"):
                digits, end, _ = body.partition(b">")
                digits = b"".join(digits.split())
                if not end:
                    raise _Stop("broken")
                body = bytes.fromhex((digits + b"0" * (len(digits) % 2)).decode("ascii"))
            else:
                raise _Stop("unsupported")
        self.decoded += len(body)
        if self.decoded > MAX_DECODED:
            raise _Stop("too_complex")
        return body

    def inflate(self, body: bytes, option: dict) -> bytes:
        room = MAX_DECODED - self.decoded
        engine = zlib.decompressobj()
        out = engine.decompress(body, room + 1)
        if len(out) > room:
            raise _Stop("too_complex")
        if not engine.eof or engine.unused_data.strip(b"\x00\t\n\x0c\r "):
            raise _Stop("broken")
        predictor = self.get(option.get(b"Predictor", 1))
        if predictor == 1:
            return out
        colours, bits, columns = (
            self.get(option.get(key, usual)) for key, usual in ((b"Colors", 1), (b"BitsPerComponent", 8), (b"Columns", 1)))
        if predictor not in range(10, 16) or colours != 1 or bits != 8 or _need(columns, int) < 1:
            raise _Stop("unsupported")
        if len(out) % (columns + 1):
            raise _Stop("broken")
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
        body = b" ".join(self.decode(_need(self.get(part), _Stream)) for part in parts)
        return self.content_cost(body, resources, resources, 0)

    def content_cost(self, body: bytes, resources: dict, page: dict, depth: int) -> _Cost:
        """What this content costs, with every form it draws; checks all of it on the way."""
        if depth > MAX_DEPTH:
            raise _Stop("too_complex")
        cost = _Cost(len(body)).plus(self.resource_cost(resources, page, depth))
        shows = marks = at = 0
        while match := _CONTENT.search(body, at):
            if cost.work > MAX_PAGE_WORK:
                raise _Stop("too_complex")
            at, kind = match.end(), match.lastgroup
            if kind == "draw":
                cost = cost.plus(self.drawn_cost(_name(match["draw"]), resources, page, depth))
            elif kind in ("text", "open"):
                if kind == "open":
                    at = _string_end(body, match.start())
                length = at - match.start() - 2
                if length > MAX_STRING and len(_ESCAPE.sub(b"x", body[match.start() + 1:at - 1])) > MAX_STRING:
                    raise _Stop("unsupported")
            elif kind == "hex":
                if len(b"".join(match["hex"].split())) > 2 * MAX_STRING:
                    raise _Stop("unsupported")
            elif kind == "word":
                word = match["word"]
                if word in _SHOWS:
                    shows += 1
                elif word in (b"BMC", b"BDC"):
                    marks += 1
                    if marks > MAX_DEPTH:
                        raise _Stop("too_complex")
                elif word == b"EMC":
                    marks = max(marks - 1, 0)
                elif word == b"Do":  # without a name before it
                    raise _Stop("broken")
                elif word == b"ID":  # the bytes of an inline image
                    end = _IMAGE_END.search(body, at)
                    if end is None:
                        raise _Stop("broken")
                    if _HIDDEN.search(body, at, end.start()):  # QtPdf may see the end of the image earlier
                        raise _Stop("unsupported")
                    shows += len(_HIDDEN_SHOW.findall(body, at, end.start()))
                    at = end.end()
        return cost.plus(_Cost(0, shows))

    def drawn_cost(self, name: _Name, resources: dict, page: dict, depth: int) -> _Cost:
        for place in (resources, page):
            if name in (found := self.get(place.get(b"XObject")) or {}):
                form = _need(self.get(found[name]), _Stream)
                break
        else:
            raise _Stop("broken")
        kind = self.get(form.info.get(b"Subtype"))
        if kind == b"Image":  # no text in it
            return _Cost(DRAW_WORK)
        if kind != b"Form":
            raise _Stop("broken")
        own = self.get(form.info.get(b"Resources"))
        own = resources if own is None else _need(own, dict)
        key = (id(form), id(own))
        if key not in self.costs:
            self.costs[key] = None  # being counted: a form that draws itself comes back to this
            self.costs[key] = self.content_cost(self.decode(form), own, page, depth + 1)
        cost = self.costs[key]
        if cost is None:
            raise _Stop("broken")
        return cost.plus(_Cost(DRAW_WORK))

    def resource_cost(self, resources: dict, page: dict, depth: int) -> _Cost:
        """Checks the fonts and colours this content has; their glyphs are the only cost."""
        for key in (b"ColorSpace", b"Shading"):
            self.streams(resources.get(key))
        drawn: set[int] = set()
        for value in (self.get(resources.get(b"Font")) or {}).values():
            font = self.dictionary(value)
            glyphs = self.get(font.get(b"CharProcs")) or {}
            if glyphs:
                drawn.add(id(font))
            if id(font) in self.fonts:
                continue
            self.fonts[id(font)] = total = _Cost()  # a glyph may name its own font
            self.streams(font)
            own = self.get(font.get(b"Resources")) or page
            for glyph in glyphs.values():
                body = self.decode(_need(self.get(glyph), _Stream))
                total = total.plus(self.content_cost(body, own, page, depth + 1))
            self.fonts[id(font)] = total
            drawn |= total.fonts
        return _Cost(fonts=frozenset(drawn))

    def streams(self, value: Any) -> None:
        """Decodes every stream this value leads to."""
        stack = [value]
        while stack:
            value = stack.pop()
            if type(value) is _Ref:
                if value.number in self.seen:
                    continue
                self.seen.add(value.number)
                value = self.get(value)
                if value is None:
                    raise _Stop("broken")
            if type(value) is _Stream:
                self.decode(value)
                value = value.info
            if type(value) is dict:
                stack.extend(item for key, item in value.items() if key not in (b"CharProcs", b"Resources", b"Parent"))
            elif type(value) is list:
                stack.extend(value)
