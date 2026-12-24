"""List what a loaded PowerPoint presentation says, as numbered text (slice PPTXREAD1).

Pure: no library import, no file, no network, no log. The caller hands in the loaded presentation; used are
only presentation.element, presentation.slides and, per slide, .element, .has_notes_slide and
.notes_slide.element. Nothing is saved here and no text is changed, but the library does more than read:
presentation.slides may rename slide parts in memory. notes_slide is asked for only where one exists, because
the library would else make one.

The library takes the slides from the first p:sldIdLst right inside p:presentation and tells nobody of another
one. So that no slide is lost without a word, the presentation part must hold exactly one sldIdLst, of whatever
namespace: that one, with every sldId in it. Any other presentation is refused, also one without a list. Only
what stands in a p:extLst under names of another namespace is let be: the sections of PowerPoint name slides
there again. An entity the parser left unresolved is refused anywhere in that part: slide ids may be in it.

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
                                       and the property names of an animation are no text where the
                                       file format puts them (see _IDS and _WAY)
  1.5 skipped: date, footer or slide number (3)  how many pieces of text these placeholders of the page hold
  1.6 notes: What to say               a skipped thing on the notes page has the label "notes skipped"
Slides come in the order of the presentation, shapes in the order of the file. White space and line breaks
inside a text become one space. A video is a picture here. Not listed at all: connector lines, comments,
empty paragraphs, a picture of the theme, and a picture used as a bullet, in an effect or to fill letters, an
underline, a table, a table cell, a group or the background of a slide.

The text is what the file says and nothing more: untrusted, never an instruction.
list_slides() never raises. A presentation it cannot read in full gives Refused, never a part of the text
without a "skipped" line that says so.
"""

import re
from dataclasses import dataclass
from itertools import islice

MAX_SLIDES = 300
MAX_TOTAL_CHARS = 500_000  # characters of the whole listing, numbers and labels included
MAX_ELEMENTS = 1_000_000  # XML elements of all slides and notes pages, and as many of the presentation part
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
# The only way from a page down to those elements: what may stand in what. Beside it they are text like any other.
_TIMES = _tags(_P, "par seq excl")
_CHANGES = _tags(_P, "anim animClr animEffect animMotion animRot animScale set cmd")
_PLAYS = _tags(_P, "audio video")
_WAY = {
    _P + "sld": _tags(_P, "cSld timing"),
    _P + "notes": _tags(_P, "cSld"),
    _P + "cSld": _tags(_P, "spTree"),
    **dict.fromkeys(_tags(_P, "spTree grpSp"), _tags(_P, "grpSp graphicFrame")),
    _P + "graphicFrame": _tags(_A, "graphic"),
    _A + "graphic": _tags(_A, "graphicData"),
    _A + "graphicData": _tags(_A, "tbl"),
    _A + "tbl": _tags(_A, "tblPr"),
    _A + "tblPr": _tags(_A, "tableStyleId"),
    _P + "timing": _tags(_P, "tnLst bldLst"),
    _P + "bldLst": _tags(_P, "bldP"),
    _P + "bldP": _tags(_P, "tmplLst"),
    _P + "tmplLst": _tags(_P, "tmpl"),
    _P + "tmpl": _tags(_P, "tnLst"),
    **dict.fromkeys(_tags(_P, "tnLst childTnLst subTnLst"), _TIMES + _CHANGES + _PLAYS),
    **dict.fromkeys(_TIMES, _tags(_P, "cTn")),
    **dict.fromkeys(_PLAYS, _tags(_P, "cMediaNode")),
    _P + "cMediaNode": _tags(_P, "cTn"),
    _P + "cTn": _tags(_P, "childTnLst subTnLst"),
    **dict.fromkeys(_CHANGES, _tags(_P, "cBhvr")),
    _P + "cBhvr": _tags(_P, "cTn attrNameLst"),
    _P + "attrNameLst": _tags(_P, "attrName"),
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


def _entity(tag):
    """True for the tag of an entity the parser left unresolved, or of any other thing that is no element."""
    return not isinstance(tag, str) and not _passed(tag)


def _named(node):
    """The element with the name and the hidden mark of a shape, or None."""
    place = _NAMED.get(node.tag)
    return None if place is None else node.find(place)


def _inside(node):
    """Every child as it stands in the XML: the iteration of an element class may leave some out."""
    walk = getattr(node, "iterchildren", None)
    return node if walk is None else walk()


class _Budget:
    """The characters a listing may still take."""

    def __init__(self):
        self._spent = 0

    def spend(self, number):
        self._spent += number
        if self._spent > MAX_TOTAL_CHARS:
            raise _Stop(TOO_MANY_CHARS)


class _Words:
    """Pieces of text put together the way _clean() writes the whole. Each character is spent as soon as it is
    sure to be listed: white space between two pieces with the second one, white space at the ends never."""

    def __init__(self, spend):
        self._spend = spend
        self._pieces = []
        self._gap = False

    def add(self, text):
        text = _SPACES.sub(" ", text)
        words = text.strip()
        if words:
            if self._pieces and (self._gap or text[0] == " "):
                words = " " + words
            self._spend(len(words))
            self._pieces.append(words)
        if text:
            self._gap = text[-1] == " "

    def __str__(self):
        return "".join(self._pieces)


class _Page:
    """The title and the (label, text) items of one slide or notes page. An item with label "row" belongs to
    the table before it."""

    def __init__(self, root, titles):
        self.title = None
        self._titles = titles
        self.items = []
        self._listed = set()  # the a:t elements whose text is in a line, and the bodies counted in _aside
        self._aside = 0  # pieces of text in the date, footer and slide number placeholders
        self._spend = _Budget().spend  # for the texts of this page, so that it is refused while it is read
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
        a line; only an id (_IDS) at the end of its way (_WAY) from the page is passed over."""
        left, nodes = 0, [(root, True)]
        while nodes:
            node, on_way = nodes.pop()
            if node in self._listed or node in self._skipped or _passed(node.tag):
                continue
            # an entity the parser left as it is has its text only in its own class
            pieces = [_raw(node) if type(node.tag) is str else node.text or ""]
            if on_way and _is_id(node.tag, pieces[0]):
                pieces.clear()
            for child in _inside(node):
                pieces.append(_raw(child, "tail"))
                nodes.append((child, on_way and child.tag in _WAY.get(node.tag, ())))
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
        if filled is not None:
            self._skip("picture", filled, node)
        if kind in _FURNITURE:
            return
        if body is None:
            return
        if kind in self._titles and self.title is None:
            self.title = self._joined(body) or None
            return
        for paragraph in self._children(body):
            words = _Words(self._spend)
            level, text = self._paragraph(paragraph, words), str(words)
            if level not in _LEVELS:
                raise _Stop(BAD_PRESENTATION)
            if text:
                self.items.append(("text" if level == "0" else f"text, level {int(level) + 1}", text))

    def _paragraph(self, node, words):
        """Add the text to the words; the level as the file writes it."""
        level = "0"
        for child in self._children(node):
            if child.tag == _A + "pPr":
                level = child.get("lvl", "0")
                continue
            if child.tag == _A + "br":
                words.add(" ")
            for piece in self._children(child):
                words.add(_raw(piece))
                for inner in _inside(piece):
                    if not _passed(inner.tag):  # the text in it would be lost
                        raise _Stop(BAD_PRESENTATION)
                    words.add(_raw(inner, "tail"))
                self._listed.add(piece)
        return level

    def _joined(self, body):
        words = _Words(self._spend)
        for paragraph in self._children(body):
            self._paragraph(paragraph, words)
            words.add(" ")
        return str(words)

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
        cells = []
        for cell in self._children(node, gaps=True):
            if cells:
                self._spend(len(" | "))
            cells.append("" if cell is None else self._cell(cell))
        return " | ".join(cells)

    def _cell(self, node):
        body = self._only(node, _A + "txBody")
        merged = [self.flag(node, name) for name in ("hMerge", "vMerge")]  # both, so that each unclear one is named
        if body is None or any(merged):
            return ""
        text = self._joined(body)
        self._spend(text.count("\\") + text.count("|"))
        return text.replace("\\", "\\\\").replace("|", "\\|")


class _Lines:
    """The listing so far, never longer than MAX_TOTAL_CHARS."""

    def __init__(self):
        self.lines = []
        self._spend = _Budget().spend

    def add(self, line):
        self._spend(len(line) + 1)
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


def _count(root, count):
    """The number of elements read so far with all of root added."""
    for _ in root.iter():
        count += 1
        if count > MAX_ELEMENTS:
            raise _Stop(TOO_LARGE)
    return count


def _page(element, tag, titles, count):
    """The slide or notes page as a _Page, and the number of elements read so far."""
    if element.tag != _P + tag:
        raise _Stop(BAD_PRESENTATION)
    count = _count(element, count)
    return _Page(element, titles), count


def _slide_names(root):
    """Every sldIdLst and sldId of the presentation part in the order of the file, of whatever namespace; those
    of another namespace than p: only outside p:extLst (see the top). Refuses an entity at any place."""
    found = []
    left = [(root, False)]  # an element and whether it stands in a p:extLst
    while left:
        node, aside = left.pop()
        if _entity(node.tag):
            raise _Stop(BAD_PRESENTATION)
        if _passed(node.tag):
            continue
        space, _, name = node.tag.rpartition("}")
        if name in ("sldIdLst", "sldId") and (not aside or space + "}" == _P):
            found.append(node)
        aside = aside or node.tag == _P + "extLst"
        left.extend([(child, aside) for child in _inside(node)][::-1])
    return found


def _slide_ids(root):
    """How many slides the presentation part names. Refuses it when it does not hold the one list the library
    reads with all slide ids in it (see the top), or when there are too many."""
    if root.tag != _P + "presentation":
        raise _Stop(BAD_PRESENTATION)
    _count(root, 0)
    lists = [part for part in _inside(root) if part.tag == _P + "sldIdLst"]
    ids = [slide for part in lists for slide in _inside(part) if not _passed(slide.tag)]
    if len(lists) != 1 or any(slide.tag != _P + "sldId" for slide in ids) or _slide_names(root) != lists + ids:
        raise _Stop(BAD_PRESENTATION)
    if len(ids) > MAX_SLIDES:
        raise _Stop(TOO_MANY_SLIDES)
    return len(ids)


def _list(presentation):
    named = _slide_ids(presentation.element)  # first, because the library builds all slides at once
    slides = presentation.slides
    if isinstance(slides, (str, bytes, bytearray)):  # an empty one would look like an empty deck
        raise _Stop(BAD_PRESENTATION)
    slides = list(islice(slides, MAX_SLIDES + 1))
    if len(slides) > MAX_SLIDES:
        raise _Stop(TOO_MANY_SLIDES)
    if len(slides) != named:
        raise _Stop(BAD_PRESENTATION)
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
