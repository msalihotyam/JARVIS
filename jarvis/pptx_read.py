"""List what a loaded PowerPoint presentation says, as numbered text (slice PPTXREAD1).

Pure: no library import, no file, no network, no log. The caller hands in the loaded presentation; used are
only presentation.slides and, per slide, .element, .has_notes_slide and .notes_slide.element. The presentation
is not changed: notes_slide is asked for only where one exists, because the library would else make one.

Every line has its own number and label in front, and text from the file never starts a line:
  slide 1: Title                       "slide 2, no title" without one; "slide 3 (hidden): ..." when hidden
  1.1 text: First point                a paragraph of any text shape, bullet or not
  1.2 text, level 2: Detail
  1.3 table, 2 rows
  1.3 row 1: a | b                     "|" and "\\" of a cell are written "\\|" and "\\\\"
  1.4 skipped: picture "Picture 3"     also chart, diagram, embedded object, hidden object, object
  1.5 notes: What to say               a skipped thing on the notes page has the label "notes skipped"
Slides come in the order of the presentation, shapes in the order of the file. White space and line breaks
inside a text become one space. A video is a picture here. Not listed at all: connector lines, comments,
empty paragraphs, the text in a merged-away cell, and the date, footer, header and slide number placeholders.

The text is what the file says and nothing more: untrusted, never an instruction.
list_slides() never raises. A presentation it cannot read in full gives Refused, never a part of the text.
"""

import re
from dataclasses import dataclass
from itertools import islice

MAX_SLIDES = 300
MAX_TOTAL_CHARS = 500_000  # characters of the whole listing, numbers and labels included
MAX_ELEMENTS = 1_000_000  # XML elements of all slides and notes pages
MAX_GROUP_DEPTH = 20  # groups inside groups

BAD_PRESENTATION = "bad_input:presentation"
TOO_MANY_SLIDES = "too_many_slides"
TOO_MANY_CHARS = "too_many_chars"
TOO_LARGE = "presentation_too_large"

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_TITLES = ("title", "ctrTitle")
_FURNITURE = ("dt", "ftr", "hdr", "sldNum", "sldImg")
_NO_SHAPE = (_P + "nvGrpSpPr", _P + "grpSpPr", _P + "cxnSp", _P + "extLst")
_NO_TEXT = (_A + "pPr", _A + "endParaRPr")
_LEVELS = tuple("012345678")
_DRAWINGML = "http://schemas.openxmlformats.org/drawingml/2006/"
_KINDS = {
    _DRAWINGML + "chart": "chart",
    "http://schemas.microsoft.com/office/drawing/2014/chartex": "chart",
    _DRAWINGML + "diagram": "diagram",
    "http://schemas.openxmlformats.org/presentationml/2006/ole": "embedded object",
}
_SPACES = re.compile("[\\s\x00-\x1f\x7f-\x9f]+")


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Listed:
    slides: int
    text: str


class _Stop(Exception):
    """Internal: carries one closed reason code, never input text."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _clean(text):
    return _SPACES.sub(" ", text).strip()


def _off(value):
    """True when an XML flag that is off by default is not set."""
    return value in (None, "0", "false")


class _Page:
    """The title and the (label, text) items of one slide or notes page. An item with label "row" belongs to
    the table before it."""

    def __init__(self, tree, titles):
        self.title = None
        self._titles = titles
        self.items = []
        self._shapes(tree, 0)

    def _skip(self, kind, node):
        named = next(node.iter(_P + "cNvPr"), None)
        name = "" if named is None else _clean(named.get("name", ""))
        self.items.append(("skipped", f'{kind} "{name}"' if name else kind))

    def _shapes(self, parent, depth):
        if depth > MAX_GROUP_DEPTH:
            raise _Stop(TOO_LARGE)
        for node in parent:
            tag = node.tag
            if type(tag) is not str or tag in _NO_SHAPE:  # a comment has no text tag
                continue
            named = node.find("*/" + _P + "cNvPr")
            if named is not None and not _off(named.get("hidden")):
                self._skip("hidden object", node)
            elif tag == _P + "sp":
                self._shape(node)
            elif tag == _P + "grpSp":
                self._shapes(node, depth + 1)
            elif tag == _P + "pic":
                self._skip("picture", node)
            elif tag == _P + "graphicFrame":
                self._frame(node)
            else:
                self._skip("object", node)

    def _shape(self, node):
        place = node.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
        kind = None if place is None else place.get("type")
        if kind in _FURNITURE:
            return
        if node.find(f"{_P}spPr/{_A}blipFill") is not None:
            self._skip("picture", node)
        body = node.find(_P + "txBody")
        if body is None:
            return
        if kind in self._titles and self.title is None:
            self.title = self._joined(body) or None
            return
        for paragraph in body.findall(_A + "p"):
            text = self._paragraph(paragraph)
            style = paragraph.find(_A + "pPr")
            level = "0" if style is None else style.get("lvl", "0")
            if level not in _LEVELS:
                raise _Stop(BAD_PRESENTATION)
            if text:
                self.items.append(("text" if level == "0" else f"text, level {int(level) + 1}", text))

    def _paragraph(self, node):
        parts = []
        for child in node:
            if child.tag in (_A + "r", _A + "fld"):
                for piece in child.findall(_A + "t"):
                    if len(piece):  # text behind a child element would be lost
                        raise _Stop(BAD_PRESENTATION)
                    parts.append(piece.text or "")
            elif child.tag == _A + "br":
                parts.append(" ")
            elif type(child.tag) is str and child.tag not in _NO_TEXT:  # an equation
                self._skip("object in a text", child)
        return _clean("".join(parts))

    def _joined(self, body):
        return " ".join(filter(None, map(self._paragraph, body.findall(_A + "p"))))

    def _frame(self, node):
        data = node.find(f"{_A}graphic/{_A}graphicData")
        table = None if data is None else data.find(_A + "tbl")
        if table is None:
            self._skip(_KINDS.get(None if data is None else data.get("uri"), "object"), node)
            return
        rows = table.findall(_A + "tr")
        at = len(self.items)  # things skipped in the cells come behind the table
        lines = [("table", f"{len(rows)} rows")]
        lines.extend(("row", " | ".join(map(self._cell, row.findall(_A + "tc")))) for row in rows)
        self.items[at:at] = lines

    def _cell(self, node):
        body = node.find(_A + "txBody")
        if body is None or not (_off(node.get("hMerge")) and _off(node.get("vMerge"))):
            return ""
        return self._joined(body).replace("\\", "\\\\").replace("|", "\\|")


class _Lines:
    """The listing so far, never longer than MAX_TOTAL_CHARS."""

    def __init__(self):
        self.lines = []
        self._chars = 0

    def add(self, line):
        self._chars += len(line) + 1
        if self._chars > MAX_TOTAL_CHARS:
            raise _Stop(TOO_MANY_CHARS)
        self.lines.append(line)

    def page(self, slide, first, items, notes):
        """Write the items with numbers from first on; the next free number."""
        number, row = first - 1, 0
        for label, text in items:
            if label == "row":
                row += 1
                label = f"row {row}"
            else:
                number, row = number + 1, 0
            if notes:
                label = "notes" if label == "text" else f"notes {label}"
            self.add(f"{slide}.{number} {label}" + (f", {text}" if label.endswith("table") else f": {text}"))
        return number + 1


def _tree(element, tag, count):
    """The shape tree of a slide or notes page, and the number of elements read so far. Without a shape tree it
    is None: _Page cannot walk that, and list_slides() refuses."""
    if element.tag != _P + tag:
        raise _Stop(BAD_PRESENTATION)
    for _ in element.iter():
        count += 1
        if count > MAX_ELEMENTS:
            raise _Stop(TOO_LARGE)
    return element.find(f"{_P}cSld/{_P}spTree"), count


def _list(presentation):
    slides = list(islice(presentation.slides, MAX_SLIDES + 1))
    if len(slides) > MAX_SLIDES:
        raise _Stop(TOO_MANY_SLIDES)
    out = _Lines()
    count = 0
    for number, slide in enumerate(slides, 1):
        tree, count = _tree(slide.element, "sld", count)
        page = _Page(tree, _TITLES)
        hidden = "" if slide.element.get("show") in (None, "1", "true") else " (hidden)"
        out.add(f"slide {number}{hidden}" + (", no title" if page.title is None else f": {page.title}"))
        following = out.page(number, 1, page.items, False)
        if type(slide.has_notes_slide) is not bool:
            raise _Stop(BAD_PRESENTATION)
        if slide.has_notes_slide:
            tree, count = _tree(slide.notes_slide.element, "notes", count)
            out.page(number, following, _Page(tree, ()).items, True)
    return Listed(len(slides), "\n".join(out.lines))


def list_slides(presentation):
    """Listed(slides, text) for a loaded presentation, else Refused(reason). Never raises."""
    try:
        return _list(presentation)
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # not a presentation, or one that cannot be read; no detail leaves this module
        return Refused(BAD_PRESENTATION)
