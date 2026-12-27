"""Apply edit steps to a loaded PowerPoint deck that the caller hands in (V2 AC5, slice PPTXEDIT1).

Pure: no library import, no file, no network, no log. The caller loads the deck with python-pptx and saves it;
here only the object it handed in is used.

A step is one plain dict with exactly these keys:
  {"op": "set_title", "slide": 1, "text": text}
  {"op": "set_bullet", "slide": 1, "bullet": old text, "text": text}
  {"op": "set_cell", "slide": 1, "table": 1, "row": 1, "column": 1, "text": text}     text may be ""
  {"op": "add_slide", "after": 0, "title": text, "bullets": [text, ...]}              0 puts it first
  {"op": "delete_slide", "slide": 1}
  {"op": "move_slide", "slide": 1, "to": 1}                                    "to" is its new place
Slides are counted from 1 as they stand when the step runs: later steps see earlier ones. Tables are counted
from 1 in the order of the slide's XML, those in a group included. "bullet" is the whole text of a paragraph
and must occur exactly once on the slide, title, tables, text boxes and groups included; the text is what its
runs and fields show, no extension data and no equation. In all texts "\\n" is a line break inside the paragraph
and "\\t" a tab.

Titles, bullets and cells are edited only where they are plain: a title or content placeholder or a table that
stands directly on the slide, a title or cell of one paragraph, a paragraph of runs and line breaks. A slide
number or date field, a link, an equation, a merged cell or one that it covers is refused; so is a title or
content placeholder that is a link itself, but a link on the frame of a table is not looked at. The new text
takes the format of the first run it replaces, or of the paragraph end when there is no run; the bullet level
stays. A format with a bookmark or an extension list is kept, never written again: a text of more than one line,
which needs a run for each, is refused there. So is any text where another run or a break has one, for it would be
lost; what the paragraph end has stays there and is not copied into the new run.
A new slide uses the first "title and content" layout of the deck, all slide masters searched, or, where there is
none, the first with one title and one body; its bullets are of the first level. A layout that can be read in two
ways, with a second slide tree or a second mark on one shape, does not fit, and is refused if it is the one of type
"title and content". pptx_verify follows the same rule.
It may be the first slide: a deck without a slide list is accepted.
Adding, deleting or moving is refused in a deck with sections or custom shows, whose lists name the slides, and
when the file holds a part under /ppt/slides/, in capitals or not, that is not in the slide list, or when a
listed slide does not stand as /ppt/slides/slideN.xml. A slide that would stay in the file, because a kept part
or a second link of the presentation leads to it or to its notes, is not deleted, nor is the last slide.

apply_steps() never raises. The text steps run on copies, and all slides are put in place at the end; a new
slide is made by the library and taken out again when a later step is refused. So a refusal, EDIT_FAILED
included, leaves the slides, their order and their part names as they were; a deck that had no slide list may
hold an empty one. Hand the deck in as loaded: reading presentation.slides before may rename a misplaced slide.
After success the shapes the caller took from an edited slide before are no longer part of it.
"""

import copy
import re
from dataclasses import dataclass

MAX_STEPS = 200
MAX_TEXT = 20_000  # characters of one text in a step
MAX_BULLETS = 100  # bullets of one new slide
MAX_TOTAL_CHARS = 500_000  # characters of all texts in one call
MAX_ELEMENTS = 30_000  # XML elements of one edited slide, before and after
MAX_DEPTH = 200  # nesting of XML elements in one edited slide
MAX_LAYOUTS = 10_000  # layouts looked at in one call
MAX_PLACEHOLDERS = 1_000  # placeholders of the layout of a new slide; the library makes a shape for each
MAX_COPIED = 100  # placeholders of such a layout that is not of type "obj"; as pptx_verify.MAX_PLACES

BAD_DOCUMENT = "bad_input:document"
BAD_STEPS = "bad_input:steps"
BAD_STEP = "bad_input:step"
BAD_TEXT = "bad_input:text"
BAD_BULLETS = "bad_input:bullets"
BAD_POSITION = "bad_input:position"
UNKNOWN_STEP = "unknown_step"
TOO_MANY_STEPS = "too_many_steps"
TOO_MANY_CHARS = "too_many_chars"
SLIDE_TOO_LARGE = "slide_too_large"
SLIDE_MISSING = "slide_missing"
SLIDE_NEEDED = "slide_needed"
SLIDE_IN_USE = "slide_in_use"
SLIDES_GROUPED = "slides_grouped"
SLIDE_NOT_LISTED = "slide_not_listed"
SLIDE_MISPLACED = "slide_misplaced"
LAYOUT_MISSING = "layout_missing"
TARGET_MISSING = "target_missing"
TARGET_NOT_UNIQUE = "target_not_unique"
TARGET_NOT_PLAIN = "target_not_plain"
MERGED_CELL = "merged_cell"
EDIT_FAILED = "edit_failed"

_TEXT_KEYS = {  # op -> its text keys; True when the text may be empty
    "set_title": {"text": False},
    "set_bullet": {"bullet": False, "text": False},
    "set_cell": {"text": True},
    "add_slide": {"title": False},
    "delete_slide": {},
    "move_slide": {},
}
_PLACE_KEYS = {  # op -> its positions and the lowest value of each
    "set_title": {"slide": 1},
    "set_bullet": {"slide": 1},
    "set_cell": {"slide": 1, "table": 1, "row": 1, "column": 1},
    "add_slide": {"after": 0},
    "delete_slide": {"slide": 1},
    "move_slide": {"slide": 1, "to": 1},
}
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_SLIDE_NAME = re.compile("/ppt/slides/slide[0-9]+[.]xml")
_BLANK = " \t\r\n"  # what XML calls white space; a no-break space is text
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_TITLES = ("title", "ctrTitle")
_BODIES = ("obj", "body")  # "obj" is what a placeholder without a type is
_OTHERS = ("subTitle", "hdr", "chart", "tbl", "clipArt", "dgm", "media", "pic")  # may stand beside the two
_PARTS = {  # what an editable paragraph may be made of
    _A + "p": (_A + "pPr", _A + "r", _A + "br", _A + "endParaRPr"),
    _A + "r": (_A + "rPr", _A + "t"),
    _A + "br": (_A + "rPr",),
    _A + "t": (),
}
_LINKS = (_A + "hlinkClick", _A + "hlinkMouseOver", _A + "hlinkHover")  # the last one is of shapes
_GROUPS = ("}custShow", "}section")


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Edited:
    steps: int


class _Stop(Exception):
    """Internal: carries one closed reason code, never input text."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _raw(node):
    """The text of the element itself. python-pptx gives some elements a .text of their joined content, so
    this asks the class that first defined .text: the one of lxml or ElementTree. A comment has its own."""
    if type(node.tag) is not str:
        return node.text or ""
    own = None
    for kind in type(node).__mro__:
        own = kind.__dict__.get("text", own)
    return (own.__get__(node) if hasattr(own, "__get__") else node.text) or ""


def _words(paragraph):
    """The visible text: the a:t of the runs and fields that stand directly in the paragraph, a:br as a break."""
    parts = []
    for child in paragraph:
        if child.tag == _A + "br":
            parts.append("\n")
        elif child.tag in (_A + "r", _A + "fld"):
            for words in child.findall(_A + "t"):
                parts += [_raw(words), *(node.tail or "" for node in words)]  # a comment may split it
    return "".join(parts)


def _measure(tree):
    """The size of the tree in elements, when it is within the limits. As one element count 100 characters of texts,
    values and namespaces declared, 100 namespaces in force, the first ten at each element free, and 100 characters
    of the namespaces in force, the first 3000 at each element free: the library lists them anew for each element.
    Depth first, so that only the lists of one branch are held."""
    count = chars = 0
    branch = [(iter([tree]), {})]
    while branch:
        nodes, known = branch[-1]
        node = next(nodes, None)
        if node is None:
            branch.pop()
            continue
        count += 1
        names = _names(node)
        held = {prefix: len(prefix or "") + len(uri or "") for prefix, uri in names.items()}
        chars += max(0, len(names) - 10) + max(0, sum(held.values()) - 3000)
        chars += sum(size for prefix, size in held.items() if known.get(prefix) != names[prefix])
        chars += len(_raw(node)) + len(node.tail or "") + sum(map(len, node.attrib.values()))
        if len(branch) > MAX_DEPTH or count + chars // 100 > MAX_ELEMENTS:
            raise _Stop(SLIDE_TOO_LARGE)
        branch.append((iter(node), names))
    return count + chars // 100


def _weight(style, place):
    """What a copy of this element in that place costs, in elements; 100 characters of its names, values, text
    and namespaces count as one."""
    cost = 0
    todo = [] if style is None else [(style, _names(place))]
    while todo:
        node, known = todo.pop()
        names = _names(node)
        cost += 1 + (_chars(node) + _spaces(names, known)) // 100
        if cost > MAX_ELEMENTS:
            raise _Stop(SLIDE_TOO_LARGE)
        todo += [(child, names) for child in node]
    return cost


def _chars(node):
    name = len(node.tag if type(node.tag) is str else getattr(node, "target", None) or "")
    values = sum(len(key) + len(value) for key, value in node.attrib.items())
    return name + values + len(_raw(node)) + len(node.tail or "")


def _names(node):
    """The namespaces in force at the element: prefix -> URI."""
    return getattr(node, "nsmap", None) or {}


def _spaces(names, known):
    """The characters of these namespaces; of one that is known above only the prefix, _chars has the URI in use."""
    new = sum(len(uri or "") for prefix, uri in names.items() if known.get(prefix) != uri)
    return new + sum(len(prefix or "") for prefix in names)


class _Slide:
    """One slide of the deck: its entry in the slide list, its part, and the copy the text steps work on."""

    def __init__(self, entry, part, kind):
        self.entry = entry
        self.rid = entry.get(_RID)
        self.part = part
        self.kind = kind  # the type of the relationship that leads to it
        self.name = part.partname
        root = part.slide.element
        self.live = _only(_only(root, _P + "cSld"), _P + "spTree")
        if root.tag != _P + "sld":
            raise _Stop(BAD_DOCUMENT)
        self.before = list(self.live)
        self.tree = None
        self.count = 0

    def open(self):
        if self.tree is None:
            self.count = _measure(self.live)
            self.tree = copy.deepcopy(self.live)
        return self.tree

    def write(self, paragraph, text):
        """Replace the content of this paragraph, one of the copy, by text."""
        tags = [child.tag for child in paragraph]
        if _A + "pPr" in tags[1:] or _A + "endParaRPr" in tags[:-1]:
            raise _Stop(TARGET_NOT_PLAIN)
        for node in paragraph.iter():
            if any(child.tag not in _PARTS.get(node.tag, (child.tag,)) for child in node) or node.tag in _LINKS:
                raise _Stop(TARGET_NOT_PLAIN)
            if (node.tail or "").strip(_BLANK) or (node.tag != _A + "t" and _raw(node).strip(_BLANK)):
                raise _Stop(TARGET_NOT_PLAIN)
        end = paragraph.find(_A + "endParaRPr")
        run = paragraph.find(_A + "r")
        style = end if run is None else run.find(_A + "rPr")
        pieces = text.split("\n")
        if len(pieces) > 1 and style is not None and _is_marked(style):
            raise _Stop(TARGET_NOT_PLAIN)
        if any(other is not style and _is_marked(other) for other in paragraph.iter(_A + "rPr")):
            raise _Stop(TARGET_NOT_PLAIN)  # it goes with its run or break
        self.count += 2 * len(pieces) * (2 + _weight(style, paragraph))  # a run and a break for each
        if self.count > MAX_ELEMENTS:
            raise _Stop(SLIDE_TOO_LARGE)
        content = [child for child in paragraph if child.tag == _A + "pPr"]
        for number, piece in enumerate(pieces):
            if number:
                content.append(self._styled("br", style))
            content.append(self._styled("r", style))
            words = self.tree.makeelement(_A + "t", {})
            words.text = piece
            content[-1].append(words)
        paragraph[:] = content + ([] if end is None else [end])

    def _styled(self, name, style):
        new = self.tree.makeelement(_A + name, {})
        if style is not None:
            props = copy.deepcopy(style)  # whole: a value may use a prefix that only this element declares
            if style.tag == _A + "endParaRPr":  # it stays where it is, with its bookmark and its extension lists
                props.attrib.pop("bmk", None)
                for node in list(props.iter()):
                    for own in node.findall(_A + "extLst"):
                        node.remove(own)
            props.tag = _A + "rPr"
            props.tail = None
            new.append(props)
        return new

    def title(self):
        """The one paragraph of the title."""
        titles = [shape for shape in self.open().iter(_P + "sp") if _placeholder(shape) in _TITLES]
        if not titles:
            raise _Stop(TARGET_MISSING)
        if len(titles) > 1:
            raise _Stop(TARGET_NOT_UNIQUE)
        if not any(shape is titles[0] for shape in self.tree) or _linked(titles[0]):
            raise _Stop(TARGET_NOT_PLAIN)
        return _one_paragraph(titles[0].find(_P + "txBody"))

    def bodies(self):
        """The text bodies of the content placeholders without a link that stand directly on the slide."""
        shapes = [shape for shape in self.open().findall(_P + "sp") if _placeholder(shape) in _BODIES]
        shapes = [shape for shape in shapes if not _linked(shape)]
        return [body for shape in shapes for body in shape.findall(_P + "txBody")]


def _only(parent, tag):
    found = parent.findall(tag)
    if len(found) != 1:
        raise _Stop(BAD_DOCUMENT)
    return found[0]


def _placeholder(shape):
    mark = shape.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
    return None if mark is None else mark.get("type", "obj")


def _is_marked(style):
    """Whether a format holds what must be in the file only once: a bookmark or an extension list."""
    return style.get("bmk") is not None or next(style.iter(_A + "extLst"), None) is not None


def _is_clear(layout):
    """Whether a layout can be read in one way only: one slide tree, and on each shape one mark at most."""
    slides = layout.findall(_P + "cSld")
    frames = [frame for slide in slides for frame in slide.findall(_P + "spTree")]
    if len(slides) != 1 or len(frames) != 1:
        return False
    for shape in frames[0].findall("*"):
        marks = [mark for own in shape.findall("*") for mark in own.findall(_P + "nvPr")]
        if len(marks) > 1 or sum(len(mark.findall(_P + "ph")) for mark in marks) > 1:
            return False
    return True


def _fits(layout):
    """Whether a slide can be added with this layout, which is not of type "obj": one title, one body."""
    if layout.tag != _P + "sldLayout" or not _is_clear(layout):
        return False
    kinds = []
    for shape in layout.findall(f"{_P}cSld/{_P}spTree/*"):
        mark = next((mark for own in shape if (mark := own.find(f"{_P}nvPr/{_P}ph")) is not None), None)
        kind = None if mark is None else mark.get("type", "obj")
        if kind in (None, "dt", "ftr", "sldNum"):  # the library copies no placeholder of these three
            continue
        if shape.tag != _P + "sp" or kind not in _TITLES + _BODIES + _OTHERS \
                or not re.fullmatch("0|[1-9][0-9]{0,9}", mark.get("idx", "0")):
            return False
        kinds.append(kind)
    return len(kinds) <= MAX_COPIED and [sum(kind in some for kind in kinds) for some in (_TITLES, _BODIES)] == [1, 1]


def _linked(shape):
    """Whether the shape itself, not its text, is a link, however wrapped; one in an extension list opens nothing."""
    todo = shape.findall(_P + "nvSpPr")
    while todo:
        node = todo.pop()
        if node.tag in _LINKS:
            return True
        if node.tag not in (_P + "extLst", _A + "extLst"):
            todo.extend(node)
    return False


def _one_paragraph(body):
    found = [] if body is None else body.findall(_A + "p")
    if len(found) != 1:
        raise _Stop(TARGET_NOT_PLAIN)
    return found[0]


def _nth(items, number, reason=TARGET_MISSING):
    if number > len(items):
        raise _Stop(reason)
    return items[number - 1]


def _spans(cell, name, steps):
    """Whether the cell reaches so many rows or columns on; a span that cannot be read reaches to the end."""
    try:
        return steps < max(1, int(cell.get(name, "1")))
    except ValueError:
        return True


class _Editor:
    """The deck during one call. Until commit() only a step that adds a slide changes the deck itself."""

    def __init__(self, presentation):
        self.presentation = presentation
        self.root = presentation.element
        self.part = presentation.part
        if self.root.tag != _P + "presentation":
            raise _Stop(BAD_DOCUMENT)
        lists = self.root.findall(_P + "sldIdLst")
        self.children = [node for found in lists for node in found]  # comments included
        entries = [node for node in self.children if type(node.tag) is str]
        if len(lists) > 1 or any(entry.tag != _P + "sldId" for entry in entries):
            raise _Stop(BAD_DOCUMENT)
        self.list = lists[0] if lists else None  # a deck without slides may have none; the library adds it
        self.layout = None
        self.slides = [self._slide(entry) for entry in entries]  # as they were, then the added ones
        if len({id(slide.part) for slide in self.slides}) != len(self.slides):
            raise _Stop(BAD_DOCUMENT)
        self.original = list(self.slides)
        self.order = list(self.slides)  # as the steps leave them
        self.rids = set(self.part.rels)

    def _slide(self, entry):
        rid = entry.get(_RID)
        return _Slide(entry, self.part.related_part(rid), self.part.rels[rid].reltype)

    def _at(self, number):
        return _nth(self.order, number, SLIDE_MISSING)

    def set_title(self, step):
        slide = self._at(step["slide"])
        slide.write(slide.title(), step["text"])

    def set_bullet(self, step):
        slide = self._at(step["slide"])
        hits = [node for node in slide.open().iter(_A + "p") if _words(node) == step["bullet"]]
        if not hits:
            raise _Stop(TARGET_MISSING)
        if len(hits) > 1:
            raise _Stop(TARGET_NOT_UNIQUE)
        if not any(node is hits[0] for body in slide.bodies() for node in body):
            raise _Stop(TARGET_NOT_PLAIN)
        slide.write(hits[0], step["text"])

    def set_cell(self, step):
        slide = self._at(step["slide"])
        table = _nth(list(slide.open().iter(_A + "tbl")), step["table"])
        plain = slide.tree.findall(f"{_P}graphicFrame/{_A}graphic/{_A}graphicData/{_A}tbl")
        if not any(node is table for node in plain):
            raise _Stop(TARGET_NOT_PLAIN)
        rows = table.findall(_A + "tr")
        cell = _nth(_nth(rows, step["row"]).findall(_A + "tc"), step["column"])
        if any(cell.get(name, "1") != "1" for name in ("gridSpan", "rowSpan")) or any(
            cell.get(name, "0") not in ("0", "false") for name in ("hMerge", "vMerge")
        ):
            raise _Stop(MERGED_CELL)
        for down, row in enumerate(rows[: step["row"]], 1 - step["row"]):  # one above or to the left may cover it
            for right, other in enumerate(row.findall(_A + "tc")[: step["column"]], 1 - step["column"]):
                if other is not cell and _spans(other, "rowSpan", -down) and _spans(other, "gridSpan", -right):
                    raise _Stop(MERGED_CELL)
        slide.write(_one_paragraph(cell.find(_A + "txBody")), step["text"])

    def add_slide(self, step):
        if step["after"] > len(self.order):
            raise _Stop(SLIDE_MISSING)
        layout = self._layout()
        for found in self.root.findall(_P + "sldIdLst"):  # the library takes a comment for an entry
            found[:] = [node for node in found if type(node.tag) is str]
        self.presentation.slides.add_slide(layout)
        self.list = _only(self.root, _P + "sldIdLst")
        slide = self._slide(self.list[-1])
        self.slides.append(slide)
        self.order.insert(step["after"], slide)
        bodies = slide.bodies()
        if len(bodies) != 1 or not any(_placeholder(shape) in _TITLES for shape in slide.tree.findall(_P + "sp")):
            raise _Stop(LAYOUT_MISSING)
        slide.write(slide.title(), step["title"])
        paragraph = _one_paragraph(bodies[0])
        for bullet in step["bullets"][1:]:
            slide.count += _weight(paragraph, bodies[0])
            if slide.count > MAX_ELEMENTS:
                raise _Stop(SLIDE_TOO_LARGE)
            another = copy.deepcopy(paragraph)
            slide.write(another, bullet)
            bodies[0].append(another)
        for bullet in step["bullets"][:1]:
            slide.write(paragraph, bullet)

    def _layout(self):
        if self.layout is None:
            layouts = (layout for master in self.presentation.slide_masters for layout in master.slide_layouts)
            spare, number = None, 0
            seen = {}  # by id, each kept so that its id stays its own; a layout named twice is read once
            for number, layout in zip(range(1, MAX_LAYOUTS + 1), layouts):
                element = layout.element
                if id(element) in seen:
                    continue
                seen[id(element)] = element
                if element.tag == _P + "sldLayout" and element.get("type") == "obj":
                    self.layout = layout if _is_clear(element) else None
                    break
                if spare is None and _fits(element):
                    spare = layout
            else:
                self.layout = spare if number < MAX_LAYOUTS else None  # one of type "obj" may stand further on
            if self.layout is None:
                raise _Stop(LAYOUT_MISSING)
            if sum(1 for _ in self.layout.element.iter(_P + "ph")) > MAX_PLACEHOLDERS:
                raise _Stop(SLIDE_TOO_LARGE)
        return self.layout

    def delete_slide(self, step):
        slide = self._at(step["slide"])
        if len(self.order) == 1:
            raise _Stop(SLIDE_NEEDED)
        self.order.remove(slide)

    def move_slide(self, step):
        slide = self._at(step["slide"])
        self._at(step["to"])
        self.order.remove(slide)
        self.order.insert(step["to"] - 1, slide)

    def check(self):
        """Refuse a result over the limits, or a new slide order that something outside the slide list would not
        follow."""
        for slide in self.slides:
            if slide.tree is not None:
                _measure(slide.tree)
        if not self._reordered():
            return
        if any(type(node.tag) is str and node.tag.endswith(_GROUPS) for node in self.root.iter()):
            raise _Stop(SLIDES_GROUPED)
        if not all(_SLIDE_NAME.fullmatch(slide.name) for slide in self.slides):
            raise _Stop(SLIDE_MISPLACED)  # links are written from the old folder after a new name
        parts = list(self.part.package.iter_parts())
        listed = {id(slide.part) for slide in self.slides}
        if any(part.partname.casefold().startswith("/ppt/slides/") and id(part) not in listed for part in parts):
            raise _Stop(SLIDE_NOT_LISTED)  # its name would clash with the new names
        if self._gone():
            self._check_gone(self._gone())

    def _check_gone(self, slides):
        """Refuse when one of these slides, or its notes, would still be reached after its entry is taken out."""
        rids = {slide.rid for slide in slides}
        entries = {id(slide.entry) for slide in slides}
        for node in self.root.iter():
            used = {value for name, value in node.attrib.items() if name.startswith(_RID[:-2])}
            if used & rids and id(node) not in entries:
                raise _Stop(SLIDE_IN_USE)
        gone = {id(slide.part) for slide in slides}
        leaving = [slide.part for slide in slides]
        for slide in slides:
            notes = [link.target_part for link in _links(slide.part) if link.reltype.endswith("/notesSlide")]
            leaving += [part for part in notes if any(id(link.target_part) in gone for link in _links(part))]
        going = {id(self.part.rels[rid]) for rid in rids}  # the links that go away with the slides
        going |= {id(link) for part in leaving for link in _links(part)}
        targets = {id(part) for part in leaving}
        for link in self.part.package.iter_rels():
            if not link.is_external and id(link.target_part) in targets and id(link) not in going:
                raise _Stop(SLIDE_IN_USE)

    def _reordered(self):
        """Whether the slide list has to change; also when an added slide was deleted again."""
        return self.order != self.original or self.slides != self.original

    def _gone(self):
        kept = {id(slide) for slide in self.order}
        return [slide for slide in self.slides if id(slide) not in kept]

    def commit(self):
        for slide in self.slides:
            if slide.tree is not None:
                slide.live[:] = list(slide.tree)
        if self._reordered():
            comments = [node for node in self.children if type(node.tag) is not str]
            self.list[:] = [slide.entry for slide in self.order] + comments
            self.part.rename_slide_parts([slide.rid for slide in self.order])
            for slide in self._gone():
                self.part.drop_rel(slide.rid)

    def undo(self):
        """Put everything back that commit() or a step that added a slide changed."""
        for found in self.root.findall(_P + "sldIdLst"):  # a new one stays, the library holds on to it
            found[:] = self.children
        for slide in self.original:
            slide.live[:] = slide.before
            link = self.part.rels.get(slide.rid)
            if link is None or link.is_external or link.target_part is not slide.part:
                slide.entry.set(_RID, self.part.relate_to(slide.part, slide.kind))
        kept = self.rids | {slide.entry.get(_RID) for slide in self.original}
        for rid in set(self.part.rels) - kept:
            self.part.rels.pop(rid)  # drop_rel keeps one that the deck names twice
        for slide in self.original:
            slide.part.partname = slide.name


def _links(part):
    """Every link from this part to another part of the file."""
    return [link for link in part.rels.values() if not link.is_external]


def _text(text, may_be_empty=False):
    if type(text) is not str or len(text) > MAX_TEXT or _XML_INVALID.search(text):
        raise _Stop(BAD_TEXT)
    if not text and not may_be_empty:
        raise _Stop(BAD_TEXT)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _plan(steps):
    """A checked private copy of every step."""
    planned = []
    chars = 0
    for step in steps:
        if type(step) is not dict:
            raise _Stop(BAD_STEP)
        step = dict(step)
        if any(type(key) is not str for key in step):
            raise _Stop(BAD_STEP)
        op = step.get("op")
        if type(op) is not str or op not in _TEXT_KEYS:
            raise _Stop(UNKNOWN_STEP)
        bullets = {"bullets"} if op == "add_slide" else set()
        if set(step) != {"op"} | set(_TEXT_KEYS[op]) | set(_PLACE_KEYS[op]) | bullets:
            raise _Stop(BAD_STEP)
        for key, may_be_empty in _TEXT_KEYS[op].items():
            step[key] = _text(step[key], may_be_empty)
            chars += len(step[key])
        if bullets:
            if type(step["bullets"]) is not list or len(step["bullets"]) > MAX_BULLETS:
                raise _Stop(BAD_BULLETS)
            step["bullets"] = [_text(bullet) for bullet in step["bullets"]]
            chars += sum(map(len, step["bullets"]))
        if chars > MAX_TOTAL_CHARS:
            raise _Stop(TOO_MANY_CHARS)
        if any(type(step[key]) is not int or step[key] < lowest for key, lowest in _PLACE_KEYS[op].items()):
            raise _Stop(BAD_POSITION)
        planned.append(step)
    return planned


def apply_steps(presentation, steps):
    """Edited(steps) after all steps were applied to presentation, else Refused(reason). Never raises."""
    if type(steps) not in (list, tuple):
        return Refused(BAD_STEPS)
    if not steps:
        return Refused(BAD_STEPS)
    if len(steps) > MAX_STEPS:
        return Refused(TOO_MANY_STEPS)
    try:
        steps = _plan(steps)
        editor = _Editor(presentation)
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # not a deck, or one that cannot be read
        return Refused(BAD_DOCUMENT)
    try:
        for step in steps:
            getattr(editor, step["op"])(step)  # op is one of _TEXT_KEYS
        editor.check()
        editor.commit()
        return Edited(len(steps))
    except _Stop as stop:
        reason = stop.reason
    except Exception:  # no detail leaves this module
        reason = EDIT_FAILED
    try:
        editor.undo()
    except Exception:  # the deck object itself is broken, there is nothing left to try
        pass
    return Refused(reason)
