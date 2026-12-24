"""List what a loaded PowerPoint presentation says, as numbered text (slice PPTXREAD1).

Pure: no library import, no file, no network, no log. The caller hands in the loaded presentation; used are
only presentation.slides and, per slide, .element, .has_notes_slide and .notes_slide.element. Nothing is saved
here and no text is changed, but the library does more than read: presentation.slides may rename slide parts or
add an empty slide id list in memory. notes_slide is asked for only where one exists, because the library would
else make one.

Every line has its own number and label in front, and text from the file never starts a line:
  slide 1: Title                       "slide 2, no title" without one; "slide 3 (hidden): ..." when hidden
  1.1 text: First point                a paragraph of any text shape, bullet or not
  1.2 text, level 2: Detail
  1.3 table, 2 rows
  1.3 row 1: a | b                     "|" and "\\" of a cell are written "\\|" and "\\\\"
  1.4 skipped: picture "Picture 3"     also chart, diagram, embedded object, hidden object, object
  1.4 skipped: object in a table       a part this module does not know, or a second copy of a part that may
                                       stand once; one line for each. In a table it takes the place of a row
                                       or cell, which is counted and stays empty
  1.4 skipped: unclear hMerge value "x"  an on/off mark (hidden, show, hMerge, vMerge) that is neither on nor
                                       off; the text it stands on is listed as if the mark were not there
  1.5 skipped: text in an unexpected place (2)  how many pieces of text on the page no other line shows or
                                       names. Loose text between the parts counts, and so does the text of a
                                       merged-away cell and of a header placeholder. The id of a table style
                                       and the property names of an animation are no text (see _IDS)
  1.5 skipped: date, footer or slide number (3)  how many pieces of text these placeholders of the page hold
  1.6 notes: What to say               a skipped thing on the notes page has the label "notes skipped"
Slides come in the order of the presentation, shapes in the order of the file. White space and line breaks
inside a text become one space. A video is a picture here. Not listed at all: connector lines, comments and
empty paragraphs.

The text is what the file says and nothing more: untrusted, never an instruction.
list_slides() never raises. A presentation it cannot read in full gives Refused, never a part of the text
without a "skipped" line that says so.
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
_ASIDE = ("dt", "ftr", "sldNum")  # placeholders left out on purpose, with a line of their own
_FURNITURE = (*_ASIDE, "hdr", "sldImg")
_LEVELS = tuple("012345678")
_FLAGS = {"1": True, "true": True, "0": False, "false": False}  # every way the file format writes on and off
_PASSED = ("Comment", "ProcessingInstruction")  # the only nodes without a text tag that hold no content
_DRAWINGML = "http://schemas.openxmlformats.org/drawingml/2006/"
_KINDS = {
    _DRAWINGML + "chart": "chart",
    "http://schemas.microsoft.com/office/drawing/2014/chartex": "chart",
    _DRAWINGML + "diagram": "diagram",
    "http://schemas.openxmlformats.org/presentationml/2006/ole": "embedded object",
}


@dataclass(frozen=True)
class _Part:
    """The closed list of children of one container. Anything else in it is named as skipped, as `other`."""

    other: str
    many: tuple = ()  # read, any number of them
    once: tuple = ()  # read, a second one is skipped
    harmless: tuple = ()  # known to hold no slide text, or not listed on purpose (see the top)


def _tags(space, names):
    return tuple(space + name for name in names.split())


_TREE = _Part(
    "object",
    many=_tags(_P, "sp grpSp pic graphicFrame"),
    harmless=_tags(_P, "nvGrpSpPr grpSpPr cxnSp extLst"),
)
_TEXT = _Part("object in a text", many=_tags(_A, "p"), harmless=_tags(_A, "bodyPr lstStyle"))
_FILLS = "noFill solidFill gradFill pattFill grpFill"
_SHAPE_LOOK = f"xfrm custGeom prstGeom {_FILLS} ln effectLst effectDag scene3d sp3d extLst"
_MEDIA = "audioCd wavAudioFile audioFile videoFile quickTimeFile custDataLst extLst"
# Every container whose children are read; _Page._children() is the only reader and knows no other container.
_PARTS = {
    _P + "sld": _Part(
        "object in the page", once=_tags(_P, "cSld"), harmless=_tags(_P, "clrMapOvr transition timing extLst")
    ),
    _P + "notes": _Part("object in the page", once=_tags(_P, "cSld"), harmless=_tags(_P, "clrMapOvr extLst")),
    _P + "cSld": _Part("object in the page", once=_tags(_P, "spTree"), harmless=_tags(_P, "bg custDataLst extLst")),
    _P + "spTree": _TREE,
    _P + "grpSp": _TREE,
    _P + "sp": _Part(
        "object in a shape", once=_tags(_P, "nvSpPr spPr txBody"), harmless=_tags(_P, "style extLst")
    ),
    _P + "nvSpPr": _Part("object in a shape", once=_tags(_P, "nvPr"), harmless=_tags(_P, "cNvPr cNvSpPr")),
    _P + "nvPr": _Part(
        "object in a shape", once=_tags(_P, "ph"), harmless=_tags(_A, _MEDIA) + _tags(_P, _MEDIA)
    ),
    _P + "spPr": _Part("object in a shape", once=_tags(_A, "blipFill"), harmless=_tags(_A, _SHAPE_LOOK)),
    _P + "txBody": _TEXT,
    _A + "txBody": _TEXT,
    _A + "p": _Part(
        "object in a text", many=_tags(_A, "r fld br"), once=_tags(_A, "pPr"), harmless=_tags(_A, "endParaRPr")
    ),
    _A + "r": _Part("object in a text", once=_tags(_A, "t"), harmless=_tags(_A, "rPr")),
    _A + "fld": _Part("object in a text", once=_tags(_A, "t"), harmless=_tags(_A, "rPr pPr")),
    _A + "br": _Part("object in a text", harmless=_tags(_A, "rPr")),
    _P + "graphicFrame": _Part(
        "object beside a table", once=_tags(_A, "graphic"), harmless=_tags(_P, "nvGraphicFramePr xfrm extLst")
    ),
    _A + "graphic": _Part("object beside a table", once=_tags(_A, "graphicData")),
    _A + "graphicData": _Part("object beside a table", once=_tags(_A, "tbl")),
    _A + "tbl": _Part("object in a table", many=_tags(_A, "tr"), harmless=_tags(_A, "tblPr tblGrid")),
    _A + "tr": _Part("object in a table row", many=_tags(_A, "tc"), harmless=_tags(_A, "extLst")),
    _A + "tc": _Part("object in a table cell", once=_tags(_A, "txBody"), harmless=_tags(_A, "tcPr extLst")),
}
# Where each kind of shape keeps its name and its hidden mark.
_NAMED = {
    _P + shape: f"{_P}{place}/{_P}cNvPr"
    for shape, place in (
        ("sp", "nvSpPr"),
        ("grpSp", "nvGrpSpPr"),
        ("pic", "nvPicPr"),
        ("graphicFrame", "nvGraphicFramePr"),
        ("cxnSp", "nvCxnSpPr"),
        ("contentPart", "nvContentPartPr"),
    )
}
# The only elements of a slide whose own text is an id or a name of the file format and not what the slide says.
# The whole text must have the form given here; anything more or else in it, below it or after it is counted.
_IDS = {
    _A + "tableStyleId": re.compile(r"\{[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}\}"),
    # ppt_x, style.visibility, 3d.view.rotation.x: a name outside these families is counted, so no sentence gets by
    _P + "attrName": re.compile(
        r"ppt_[a-z]|r|image|fillcolor|[xy]shear|Scale[XY]"
        r"|(style|fill|stroke|shadow|skew|extrusion|imageData|3d)(\.[A-Za-z][A-Za-z0-9]{0,29}){1,3}"
    ),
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


def _is_id(tag, text):
    """True for the text of an element that holds an id or a property name, when it is one and nothing else."""
    form = _IDS.get(tag)
    return form is not None and form.fullmatch(_clean(text)) is not None


def _raw(node, name="text"):
    """The text or tail as it stands in the XML, "" for none. python-pptx gives its paragraphs, runs and fields a
    text of its own, put together from what is inside them, so the most basic class that has the name is asked."""
    own = None
    for kind in type(node).__mro__:
        own = kind.__dict__.get(name, own)
    return (own.__get__(node) if hasattr(own, "__get__") else getattr(node, name)) or ""


def _passed(tag):
    """True for the tag of a comment or processing instruction: the function of the XML library that makes
    one. Known by its name, because this module imports no XML library."""
    return getattr(tag, "__name__", None) in _PASSED


def _named(node):
    """The element with the name and the hidden mark of a shape, or None."""
    place = _NAMED.get(node.tag)
    return None if place is None else node.find(place)


def _inside(node):
    """Every child as it stands in the XML: the iteration of an element class may leave some out."""
    walk = getattr(node, "iterchildren", None)
    return node if walk is None else walk()


class _Page:
    """The title and the (label, text) items of one slide or notes page. An item with label "row" belongs to
    the table before it."""

    def __init__(self, root, titles):
        self.title = None
        self._titles = titles
        self.items = []
        self._listed = set()  # the a:t elements whose text is in a line, and the bodies counted in _aside
        self._aside = 0  # pieces of text in the date, footer and slide number placeholders
        self._chars = 0  # of the texts taken so far
        self._skipped = set()  # the nodes named in a "skipped" line, each with all that is in it
        tree = self._only(root, _P + "cSld", _P + "spTree")
        if tree is None:
            raise _Stop(BAD_PRESENTATION)
        self._shapes(tree, 0)
        if self._aside:
            self.items.append(("skipped", f"date, footer or slide number ({self._aside})"))
        left = self._left_over(root) + bool(_clean(_raw(root, "tail")))
        if left:
            self.items.append(("skipped", f"text in an unexpected place ({left})"))

    def _left_over(self, root):
        """How many pieces of text (text or tail of any node, not only white space) in root no line shows or
        names. It looks at every node and asks no list of known parts, so no text can be lost without
        a line; only an id (_IDS) is passed over."""
        left, nodes = 0, [root]
        while nodes:
            node = nodes.pop()
            if node in self._listed or node in self._skipped or _passed(node.tag):
                continue
            # an entity the parser left as it is has its text only in its own class
            pieces = [_raw(node) if type(node.tag) is str else node.text or ""]
            if _is_id(node.tag, pieces[0]):
                pieces.clear()
            for child in _inside(node):
                pieces.append(_raw(child, "tail"))
                nodes.append(child)
            left += sum(1 for piece in pieces if _clean(piece))
        return left

    def flag(self, node, name, absent=False):
        """The only reader of an on/off attribute. An unclear value is named and counts as absent; absent must
        be the value with which the text is listed."""
        value = node.get(name)
        if value is None:
            return absent
        on = _FLAGS.get(value.strip(" \t\r\n"))
        if on is None:
            self.items.append(("skipped", f'unclear {name} value "{_clean(value)}"'))
            return absent
        return on

    def _hidden(self, node):
        named = _named(node)
        return named is not None and self.flag(named, "hidden")

    def _skip(self, kind, node, shape=None):
        """Name the node, and all that is in it, as skipped; with the name of the shape, else of the first
        shape in the node."""
        self._skipped.add(node)
        if shape is None:
            shape = next((inner for inner in node.iter() if inner.tag in _NAMED), None)
        named = None if shape is None else _named(shape)
        name = "" if named is None else _clean(named.get("name", ""))
        self.items.append(("skipped", f'{kind} "{name}"' if name else kind))

    def _children(self, node, gaps=False):
        """The children to read, in order. Every child outside the closed list of the container is named as
        skipped when the walk comes to it; with gaps it also gives a None in its place."""
        part = _PARTS[node.tag]
        seen = set()
        for child in _inside(node):
            tag = child.tag
            if tag in part.harmless or _passed(tag):
                continue
            if tag in part.many or (tag in part.once and tag not in seen):
                seen.add(tag)
                yield child
                continue
            if type(tag) is not str:  # for example an entity the parser left as it is
                self._skipped.add(child)
                self.items.append(("skipped", part.other))
            else:
                self._skip("hidden object" if self._hidden(child) else part.other, child)
            if gaps:
                yield None

    def _once(self, node):
        """The children to read by tag, for a container whose parts stand once."""
        return {child.tag: child for child in self._children(node)}

    def _only(self, node, *path):
        """The one element at the end of the path, or None."""
        for tag in path:
            if node is None:
                break
            node = self._once(node).get(tag)
        return node

    def _shapes(self, parent, depth):
        if depth > MAX_GROUP_DEPTH:
            raise _Stop(TOO_LARGE)
        for node in self._children(parent):
            if self._hidden(node):
                self._skip("hidden object", node)
            elif node.tag == _P + "sp":
                self._shape(node)
            elif node.tag == _P + "grpSp":
                self._shapes(node, depth + 1)
            elif node.tag == _P + "pic":
                self._skip("picture", node)
            else:
                self._frame(node)

    def _shape(self, node):
        parts = self._once(node)
        place = self._only(parts.get(_P + "nvSpPr"), _P + "nvPr", _P + "ph")
        filled = self._only(parts.get(_P + "spPr"), _A + "blipFill")
        body = parts.get(_P + "txBody")
        kind = None if place is None else place.get("type")
        if kind in _ASIDE and body is not None:
            self._aside += self._left_over(body)
            self._listed.add(body)
        if kind in _FURNITURE:
            return
        if filled is not None:
            self._skip("picture", filled, node)
        if body is None:
            return
        if kind in self._titles and self.title is None:
            self.title = self._joined(body) or None
            return
        for paragraph in self._children(body):
            level, text = self._paragraph(paragraph)
            if level not in _LEVELS:
                raise _Stop(BAD_PRESENTATION)
            if text:
                self.items.append(("text" if level == "0" else f"text, level {int(level) + 1}", text))

    def _paragraph(self, node):
        """The level as the file writes it, and the text."""
        level, parts = "0", []
        for child in self._children(node):
            if child.tag == _A + "pPr":
                level = child.get("lvl", "0")
                continue
            if child.tag == _A + "br":
                parts.append(" ")
            for piece in self._children(child):
                parts.append(self._take(_raw(piece)))
                for inner in _inside(piece):
                    if not _passed(inner.tag):  # the text in it would be lost
                        raise _Stop(BAD_PRESENTATION)
                    parts.append(self._take(_raw(inner, "tail")))
                self._listed.add(piece)
        return level, _clean("".join(parts))

    def _take(self, text):
        """The text of one piece. Refuses a page as soon as its pieces alone are too long for the listing; white
        space at their ends may fall away later, so it does not count."""
        text = _SPACES.sub(" ", text)
        self._chars += len(text.strip())
        if self._chars > MAX_TOTAL_CHARS:
            raise _Stop(TOO_MANY_CHARS)
        return text

    def _joined(self, body):
        return " ".join(filter(None, (self._paragraph(paragraph)[1] for paragraph in self._children(body))))

    def _frame(self, node):
        at = len(self.items)  # things skipped in or beside the table come behind it
        data = self._only(node, _A + "graphic", _A + "graphicData")
        table = None if data is None else self._only(data, _A + "tbl")
        if table is None:
            del self.items[at:]  # the one line for the whole frame stands for all of it
            self._skip(_KINDS.get(None if data is None else data.get("uri"), "object"), node)
            return
        rows = [("row", "" if row is None else self._row(row)) for row in self._children(table, gaps=True)]
        self.items[at:at] = [("table", f"{len(rows)} rows"), *rows]

    def _row(self, node):
        return " | ".join("" if cell is None else self._cell(cell) for cell in self._children(node, gaps=True))

    def _cell(self, node):
        body = self._only(node, _A + "txBody")
        merged = [self.flag(node, name) for name in ("hMerge", "vMerge")]  # both, so that each unclear one is named
        if body is None or any(merged):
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


def _page(element, tag, titles, count):
    """The slide or notes page as a _Page, and the number of elements read so far."""
    if element.tag != _P + tag:
        raise _Stop(BAD_PRESENTATION)
    for _ in element.iter():
        count += 1
        if count > MAX_ELEMENTS:
            raise _Stop(TOO_LARGE)
    return _Page(element, titles), count


def _list(presentation):
    slides = presentation.slides
    if isinstance(slides, (str, bytes, bytearray)):  # an empty one would look like an empty deck
        raise _Stop(BAD_PRESENTATION)
    slides = list(islice(slides, MAX_SLIDES + 1))
    if len(slides) > MAX_SLIDES:
        raise _Stop(TOO_MANY_SLIDES)
    out = _Lines()
    count = 0
    for number, slide in enumerate(slides, 1):
        page, count = _page(slide.element, "sld", _TITLES, count)
        hidden = "" if page.flag(slide.element, "show", absent=True) else " (hidden)"
        out.add(f"slide {number}{hidden}" + (", no title" if page.title is None else f": {page.title}"))
        following = out.page(number, 1, page.items, False)
        if type(slide.has_notes_slide) is not bool:
            raise _Stop(BAD_PRESENTATION)
        if slide.has_notes_slide:
            notes, count = _page(slide.notes_slide.element, "notes", (), count)
            out.page(number, following, notes.items, True)
    return Listed(len(slides), "\n".join(out.lines))


def list_slides(presentation):
    """Listed(slides, text) for a loaded presentation, else Refused(reason). Never raises."""
    try:
        return _list(presentation)
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # not a presentation, or one that cannot be read; no detail leaves this module
        return Refused(BAD_PRESENTATION)
