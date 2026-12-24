"""Apply edit steps to a loaded Word document that the caller hands in (V2 AC5, slice DOCXEDIT1).

Pure: no library import, no file, no network, no log. Of the document only document.element.body is changed,
an lxml or ElementTree element; the styles part is only read, for the styles that hide text. Headers, footers,
footnotes and comments are other parts: they are neither read nor changed here, and tracked changes in them are
not seen.

A step is one plain dict with exactly these keys:
  {"op": "replace_text", "find": text, "text": text}             text may be "" to take the words out
  {"op": "add_paragraph", "after": paragraph, "text": text, "format": "same" or "plain"}
  {"op": "delete_paragraph", "paragraph": paragraph}
  {"op": "set_cell", "table": 1, "row": 1, "column": 1, "text": text}
"find" is a piece of text inside one paragraph; "after" and "paragraph" are the whole text of a paragraph.
Each must occur exactly once in the body, tables, content controls and text boxes included. Tables are
counted from 1 in document order; a table inside a table or a text box is not counted. Later steps see
earlier ones. In all texts "\\n" is a line break inside the paragraph and "\\t" a tab.

A replacement takes the format of the first run it touches; every other run keeps its text and format. A new
paragraph with format "same" copies paragraph and character format of the named one, "plain" has none.
Only plain text is edited. A target is refused when the edit would touch a field result, a content control, a
text box, a picture, a note or comment mark, a bookmark or a section end. A paragraph that holds text of
another kind (an equation, a field code, the position of a picture) or hidden text is no target at all; that
text still counts when a name has to be unique. Nor is one with a field in the code of another field: that is
refused as "nested_field". A paragraph whose end mark does not show (a style separator, a hidden mark, a mark
in a field code) stands on one line with the next one: the text of the line counts too when a name has to be
unique, and when more than one of its paragraphs shows something, none of them is a target. set_cell also
refuses a row with a merged cell; the other steps edit the text of a merged cell like any other. A document that
holds something this editor does not model, see _check(), _hidden_styles(), _Paragraph and _Editor, is refused
as a whole before the first step.

apply_steps() never raises. The steps run on a copy of the body, and the result is put in place in one go at
the end, so a refusal, EDIT_FAILED included, leaves the document as it was. After success the body element is
the same object, but paragraphs and tables the caller took from it before are no longer part of it.
"""

import copy
import re
from dataclasses import dataclass

MAX_STEPS = 200
MAX_TEXT = 20_000  # characters of one text in a step
MAX_TOTAL_CHARS = 500_000  # characters of all texts in one call
MAX_ELEMENTS = 1_000_000  # XML elements in the body
MAX_DEPTH = 200  # nesting of XML elements in the body

BAD_DOCUMENT = "bad_input:document"
BAD_STEPS = "bad_input:steps"
BAD_STEP = "bad_input:step"
BAD_TEXT = "bad_input:text"
BAD_FORMAT = "bad_input:format"
BAD_POSITION = "bad_input:position"
UNKNOWN_STEP = "unknown_step"
TOO_MANY_STEPS = "too_many_steps"
TOO_MANY_CHARS = "too_many_chars"
DOCUMENT_TOO_LARGE = "document_too_large"
TRACKED_CHANGES = "tracked_changes"
TARGET_MISSING = "target_missing"
TARGET_NOT_UNIQUE = "target_not_unique"
TARGET_NOT_PLAIN = "target_not_plain"
NESTED_FIELD = "nested_field"
MERGED_CELL = "merged_cell"
PARAGRAPH_NEEDED = "paragraph_needed"
EDIT_FAILED = "edit_failed"

_TEXT_KEYS = {  # op -> its text keys; True when the text may be empty
    "replace_text": {"find": False, "text": True},
    "add_paragraph": {"after": False, "text": False},
    "delete_paragraph": {"paragraph": False},
    "set_cell": {"text": True},
}
_OTHER_KEYS = {"add_paragraph": {"format"}, "set_cell": {"table", "row", "column"}}
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_BREAKS = re.compile("([\n\t])")
_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_STYLES = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"
_ALTERNATE = _MC + "AlternateContent"
_BLANK = " \t\r\n"  # what XML calls white space; a no-break space is text


def _w(names, spaces=(_W,)):
    return frozenset(space + name for space in spaces for name in names.split())


_TRACKED = _w(
    "ins del moveFrom moveTo moveFromRangeStart moveToRangeStart rPrChange pPrChange sectPrChange "
    "tblPrChange tblPrExChange tblGridChange trPrChange tcPrChange numberingChange cellIns cellDel cellMerge "
    "customXmlInsRangeStart customXmlDelRangeStart customXmlMoveFromRangeStart customXmlMoveToRangeStart "
    "moveFromRangeEnd moveToRangeEnd customXmlInsRangeEnd customXmlDelRangeEnd customXmlMoveFromRangeEnd "
    "customXmlMoveToRangeEnd conflictIns conflictDel customXmlConflictInsRangeStart customXmlConflictInsRangeEnd "
    "customXmlConflictDelRangeStart customXmlConflictDelRangeEnd",
    (_W, _W14),
)
_PLAIN_PLACES = _w("body tbl tr tc")  # a paragraph can be edited when all its ancestors are of these
_BLOCKS = _w("p tbl sdt customXml altChunk")
_NO_CONTENT = _w("pPr rPr proofErr lastRenderedPageBreak")
_CHARS = {_W + "tab": "\t", _W + "ptab": "\t", _W + "br": "\n", _W + "cr": "\n", _W + "noBreakHyphen": "-"}
_CHARS[_W + "sym"] = "\ufffd"  # a picture character: it has a place in the text, but no edit may touch it
# tag -> the values that merge nothing
_MERGED = {_W + "gridSpan": ("1",), _W + "gridBefore": ("0",), _W + "gridAfter": ("0",)}
_MERGED.update(dict.fromkeys(_w("vMerge hMerge"), ()))
_HOLDS_TEXT = _w("t delText instrText delInstrText fldData binData")
_WRONG_PARENTS = {_W + "p": _w("p r hyperlink"), _W + "r": _w("r")}
_FORMATS = _w("pPr rPr tcPr trPr tblPr tblPrEx tblGrid")  # each stands once in its parent
_CLOSED = _NO_CONTENT | _FORMATS | frozenset(_CHARS)  # nothing inside these is read as content
_CONTENT = _w("p r tbl")
_PROPERTIES = _w("pPr trPr tcPr")  # the steps look for section ends and merged cells among their children
_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
# Element -> the only parents it may have. The steps look for these elements there and nowhere else.
_PARENTS = {
    _W + "body": (None,),
    _W + "pPr": _w("p"),
    _W + "rPr": _w("r pPr sdtPr sdtEndPr") | _w("r ctrlPr", (_M,)),
    _W + "tcPr": _w("tc"),
    _W + "sectPr": _w("body pPr"),
    _W + "tr": _w("tbl sdtContent customXml"),
    _W + "tc": _w("tr sdtContent customXml"),
}
_PARENTS.update(dict.fromkeys(_w("trPr tblPrEx"), _w("tr")))
_PARENTS.update(dict.fromkeys(_w("tblPr tblGrid"), _w("tbl")))
_PARENTS.update(dict.fromkeys(_w("gridSpan vMerge hMerge"), _w("tcPr")))
_PARENTS.update(dict.fromkeys(_w("gridBefore gridAfter"), _w("trPr")))
_FORMAT_FIRST = _w("p r tc tr")  # their format stands before everything else
_ROWS = _w("tr sdt customXml") | {_ALTERNATE}  # what holds the rows of a table; its format stands before them
_PICTURES = _w("drawing pict object")
# The text in these elements of a picture is a position, a size or a setting, no word.
_PICTURE_TEXT = (
    _w("posOffset align", ("{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}",))
    | _w(
        "pctWidth pctHeight pctPosHOffset pctPosVOffset",
        ("{http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing}",),
    )
    | _w("FieldCodes LinkType LockedField", ("{urn:schemas-microsoft-com:office:office}",))
)
# Without children these may hold blanks that only lay out the XML.
_HOLDERS = _PICTURES | _w("r hyperlink sdt sdtContent customXml smartTag fldSimple dir bdo")
_RUNS = (_W + "r", _M + "r")
_NOT_HIDDEN = ("0", "false", "off")  # values that switch w:vanish off
_TABLE = ("table",)  # stands for the default table style; no style id is a tuple
_SHOWS_NOTHING = _w("bookmarkStart bookmarkEnd commentRangeStart commentRangeEnd permStart permEnd")
_APART = _w("tbl tc txbxContent")  # no line goes on into one of these or out of it
# The readings of a paragraph: the highest level of text in it (see _visit), and with the code of fields or not.
_WAYS = ((2, True), (0, False), (0, True), (1, False), (1, True))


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
    """The text of the element itself. python-docx gives w:p, w:r and w:hyperlink a .text of their joined
    content, so this asks the class that first defined .text: the one of lxml or ElementTree."""
    own = None
    for kind in type(node).__mro__:
        own = kind.__dict__.get("text", own)
    return (own.__get__(node) if hasattr(own, "__get__") else node.text) or ""


def _foreign(node):
    """The characters of an element that is no w:t. Blanks count too, unless they only lay out the XML: in an
    empty container of Word, or before the children of any element."""
    text, tag = _raw(node), node.tag
    if text.strip(_BLANK) or tag == _M + "t" or tag in _HOLDS_TEXT:
        return text
    return "" if tag in _HOLDERS or any(type(child.tag) is str for child in node) else text


def _vanish(holder):
    """What w:vanish says in the w:rPr of this run or style: hidden, not hidden, or None without one."""
    style = holder.find(_W + "rPr")
    marks = [] if style is None else [mark.get(_W + "val") for mark in style.iter(_W + "vanish")]
    return any(mark not in _NOT_HIDDEN for mark in marks) if marks else None


def _hidden_styles(document):
    """Style id -> True when the style hides text, by its own w:vanish or the nearest one along w:basedOn; a table
    style also when it or a base hides the text of some cells. None stands for the default paragraph style, _TABLE
    for the default table style. A chain that is circular or leads nowhere stops the document, and so do document
    defaults and a default character style that hide text."""
    hides = {None: False, _TABLE: False}
    try:
        root = document.part.part_related_by(_STYLES).element  # document.styles would add a missing part
    except KeyError:  # the document has no styles
        return hides
    found = root.findall(_W + "style")
    styles = {style.get(_W + "styleId"): style for style in found}
    if root.tag != _W + "styles" or len(styles) < len(found) or None in styles:
        raise _Stop(BAD_DOCUMENT)
    for name in styles:
        chain = {}
        while name not in hides:
            if name in chain or name not in styles:
                raise _Stop(BAD_DOCUMENT)
            chain[name] = _vanish(styles[name])
            if styles[name].get(_W + "type") == "table":
                parts = [styles[name], *styles[name].findall(_W + "tblStylePr")]
                chain[name] = any(_vanish(part) for part in parts) or None
            base = styles[name].find(_W + "basedOn")
            name = None if base is None else base.get(_W + "val", "")
        hidden = hides[name]
        for link in reversed(chain):
            hides[link] = hidden = hidden if chain[link] is None else chain[link]
    defaults = {
        style.get(_W + "type")
        for name, style in styles.items()
        if hides[name] and style.get(_W + "default", "0") not in _NOT_HIDDEN
    }
    if "character" in defaults or any(_vanish(part) for part in root.iter(_W + "rPrDefault")):
        raise _Stop(TARGET_NOT_PLAIN)
    hides[None], hides[_TABLE] = "paragraph" in defaults, "table" in defaults
    return hides


@dataclass(frozen=True)
class _Piece:
    """Text of one paragraph from one element; node is None when that element is no editable w:t."""

    start: int
    end: int
    node: object
    run: object
    link: int  # 0 outside links, else the number of the link in the paragraph


class _Paragraph:
    """One w:p with its text. depth has a letter for each field that is open where it starts: "c" while its code
    is read, "r" in its result. styles comes from _hidden_styles().

    text is everything that was read, bare the same without hidden text, text outside w:t and text in the code of
    a field. Where they differ the paragraph is no target. readings are all texts the user may see: with and
    without the equations, and with and without the text in the code of a field. Alternatives
    that hold text, an equation or a part of a field have no one reading, also when the other one is empty or
    missing: they stop the document.

    line holds the paragraphs that stand on one line with this one, itself included: all but the last of them have
    an end mark that does not show (joins)."""

    def __init__(self, node, parent, plain, depth, styles):
        self.node = node
        self.parent = parent
        self.plain = plain  # stands in the body or a cell, not in a content control or text box
        self.depth = depth
        self.styles = styles
        self.line = [self]
        self.read()

    def read(self):
        self.pieces = []
        self.marks = []  # text positions of things that are no text
        self.open = self.depth
        self.nested = "c" in self.depth[:-1]  # a field in the code of another one
        self.links = 0
        self._parts = []  # text, level (see _visit), stands in the code of a field
        self._length = 0
        self._words = self._field_marks = 0  # how many were read so far
        self._pictures = 0  # how many are open; see _PICTURE_TEXT
        self.shows = False  # something in it may be seen
        for child in self.node:
            self._visit(child, None, 0, self.plain, 0)
        self.ways = [self._reading(*way) for way in _WAYS]
        self.text, self.bare = self.ways[:2]
        self.readings = set(self.ways)
        properties = self.node.find(_W + "pPr")  # its w:rPr is the format of the end mark
        self.joins = "c" in self.open or self._hides(self.node if properties is None else properties) > 0

    def _reading(self, most, code):
        return "".join(text for text, level, in_code in self._parts if level <= most and (code or not in_code))

    def _hides(self, run):
        """The level of the text in this run, or of the end mark for w:pPr. Its own w:vanish wins; two styles that
        hide undo each other."""
        own = _vanish(run)
        if own is not None:
            return 2 if own else 0
        block, style = self.node.find(f"{_W}pPr/{_W}pStyle"), run.find(f"{_W}rPr/{_W}rStyle")
        by_block = self.styles.get(None if block is None else block.get(_W + "val"), self.styles[None])
        return (0, 2, 1)[by_block + (style is not None and self.styles.get(style.get(_W + "val", ""), False))]

    def _add(self, text, node, run, link, level):
        self.pieces.append(_Piece(self._length, self._length + len(text), node, run, link))
        self._parts.append((text, level, "c" in self.open))
        self._length += len(text)
        self.shows |= bool(text) and level < 2

    def _visit(self, node, run, link, plain, level):
        """level: 0 the user sees the text, 1 may see it (an equation), 2 does not (hidden text, a position)."""
        tag = node.tag
        if type(tag) is not str or tag in _NO_CONTENT or tag == _W + "p":  # a text box has its own entries
            return
        if tag == _W + "t":
            text = _raw(node)
            self._words += bool(text)
            self._add(text, node if plain and not self.open else None, run, link, level)
            return
        if tag in _CHARS:
            # a symbol, or a page or column break
            if tag == _W + "sym" or node.get(_W + "type", "textWrapping") != "textWrapping":
                self.marks.append(self._length)
            self._words += 1
            self._add(_CHARS[tag], None, run, link, level)
            return
        other, equation = _foreign(node), tag.startswith(_M)
        self._words += equation or bool(other and not (self._pictures and tag in _PICTURE_TEXT))
        if other:  # an equation, a field code, the position of a picture
            self._add(other, None, run, link, max(level, 1) if tag == _M + "t" else 2)
        if tag in _RUNS:
            level = max(level, self._hides(node))
        if tag == _W + "r":
            run = node
        elif tag == _W + "hyperlink":
            self.links += 1
            link = self.links
        else:
            self.marks.append(self._length)
            self.shows |= level < 2 and tag not in _SHOWS_NOTHING
            plain = False
            if tag == _W + "fldChar":
                self._field_marks += 1
                kind = node.get(_W + "fldCharType")
                if kind == "begin":
                    self.open += "c"
                elif kind in ("separate", "end"):
                    self.open = self.open[:-1] + ("r" if self.open and kind == "separate" else "")
            self.nested |= "c" in (self.open if tag == _W + "fldSimple" else self.open[:-1])
        before = self._words, self._field_marks
        self._pictures += tag in _PICTURES
        for child in node:
            self._visit(child, run, link, plain, level)
        self._pictures -= tag in _PICTURES
        if tag == _ALTERNATE and (self._words, self._field_marks) != before:
            raise _Stop(TARGET_NOT_PLAIN)

    def check(self):
        """Stops when this paragraph is no target at all."""
        if self.nested:
            raise _Stop(NESTED_FIELD)
        if self.text != self.bare or sum(entry.shows for entry in self.line) > 1:
            raise _Stop(TARGET_NOT_PLAIN)

    def only_text(self):
        """True when nothing but text would be lost with the content of this paragraph."""
        return (
            self.plain
            and self.text == self.bare
            and not self.marks
            and not self.depth
            and self.node.find(f"{_W}pPr/{_W}sectPr") is None
            and not any(type(child.tag) is not str for child in self.node.iter())
        )


def _modelled(node, parent, alternate, closed, properties):
    """False when the steps would not see this element, or not see all of it."""
    tag, text = node.tag, _raw(node)
    if parent is not None and (node.tail or "").strip(_BLANK):
        return False
    if type(tag) is not str:  # a comment or processing instruction
        return True
    if tag in (_W + "t", _W + "delText") and len(node):
        return False
    if tag == _W + "t" and (parent != _W + "r" or (text != text.strip(_BLANK) and node.get(_SPACE) != "preserve")):
        return False  # Word drops outer spaces that are not marked
    if (closed or tag.startswith(_W) and tag not in _HOLDS_TEXT) and text.strip(_BLANK):
        return False
    if closed and (tag == _M + "t" or tag in _HOLDS_TEXT):  # blanks too: no reading has them
        return False
    if parent in _WRONG_PARENTS.get(tag, ()) or (closed and tag in _CONTENT):
        return False
    if tag in _PARENTS and parent not in _PARENTS[tag]:  # where no step looks
        return False
    seen = set()
    for child in node:
        if child.tag in _FORMATS and (
            child.tag in seen or seen & _ROWS or (tag in _FORMAT_FIRST and seen - {_W + "tblPrEx"})
        ):  # the steps read the first one
            return False
        if type(child.tag) is str:
            seen.add(child.tag)
    return not (alternate and tag == _W + "tbl" or properties and tag == _ALTERNATE)


def _check(body):
    """The number of elements. Refuses a body that is too large or too deep, has tracked changes or holds
    something that is not modelled. No recursion here."""
    count = 0
    stack = [(body, None, 1, False, False, False)]
    tracked = strange = False
    while stack:
        node, parent, depth, alternate, closed, properties = stack.pop()
        count += 1
        if count > MAX_ELEMENTS or depth > MAX_DEPTH:
            raise _Stop(DOCUMENT_TOO_LARGE)
        tag = node.tag
        tracked = tracked or tag in _TRACKED
        strange = strange or not _modelled(node, parent, alternate, closed, properties)
        alternate, closed = alternate or tag == _ALTERNATE, closed or tag in _CLOSED
        properties = properties or tag in _PROPERTIES
        stack.extend((child, tag, depth + 1, alternate, closed, properties) for child in node)
    if tracked or strange:
        raise _Stop(TRACKED_CHANGES if tracked else TARGET_NOT_PLAIN)
    return count


class _Editor:
    """The steps, applied to a private copy of the body."""

    def __init__(self, body, count, styles):
        self.body = body
        self.count = count  # elements of the body, grown by every copy
        self.paragraphs = []
        self.tables = []
        self.styles = styles
        self._fields = ""
        self._last = None  # the paragraph before this place, when a line may go on from it
        self._collect(body, True, False, False)

    def _collect(self, node, plain, in_table, in_paragraph):
        plain = plain and node.tag in _PLAIN_PLACES
        alternate, fields = node.tag == _ALTERNATE, self._fields
        # open fields behind each alternative; without a Fallback there may be nothing in this place
        ends = {fields} if alternate and node.find(_MC + "Fallback") is None else set()
        for child in node:
            if alternate:  # only one of them is shown, so each starts from the same fields
                self._fields = fields
                self._no_line_goes_on()
            if child.tag == _W + "p":
                paragraph = _Paragraph(child, node, plain, self._fields, self.styles)
                self.paragraphs.append(paragraph)
                if self._last is not None and self._last.joins:
                    paragraph.line = self._last.line
                    paragraph.line.append(paragraph)
                self._fields, self._last = "", None  # a text box in it has fields and lines of its own
                self._collect(child, False, in_table, True)
                self._fields, self._last = paragraph.open, paragraph
            else:
                table = child.tag == _W + "tbl"
                if table:
                    self._check_table_style(child)
                if table and not in_table and not in_paragraph:
                    self.tables.append(child)
                self._set_apart(child)
                self._collect(child, plain, in_table or table, in_paragraph)
                self._set_apart(child)
            ends.add(self._fields)
        if alternate:
            self._no_line_goes_on()
            if len(ends) > 1:
                raise _Stop(TARGET_NOT_PLAIN)

    def _check_table_style(self, table):
        """The style may hide the text of some cells only, so a table with such a style stops the document."""
        style = table.find(f"{_W}tblPr/{_W}tblStyle")
        if self.styles.get(_TABLE if style is None else style.get(_W + "val", ""), self.styles[_TABLE]):
            raise _Stop(TARGET_NOT_PLAIN)

    def _set_apart(self, node):
        """Ends the line where a table, cell or text box starts or ends; only the code of a field goes on."""
        if node.tag in _APART and self._last is not None and "c" not in self._last.open:
            self._last = None

    def _no_line_goes_on(self):
        """Stops the document when a line goes on into one of several alternatives or out of it."""
        if self._last is not None and self._last.joins:
            raise _Stop(TARGET_NOT_PLAIN)

    def _copy(self, node):
        self.count += sum(1 for _ in node.iter())
        if self.count > MAX_ELEMENTS:
            raise _Stop(DOCUMENT_TOO_LARGE)
        twin = copy.deepcopy(node)
        twin.tail = None
        return twin

    def _over_marks(self, holds):
        """In how many lines only the joined text of several paragraphs holds what is looked for. holds() answers
        for some readings."""
        lines = [entry.line for entry in self.paragraphs if len(entry.line) > 1 and entry.line[0] is entry]
        return sum(
            holds(["".join(texts) for texts in zip(*(entry.ways for entry in line), strict=True)])
            and not any(holds(entry.readings) for entry in line)
            for line in lines
        )

    def _named(self, text):
        found = [index for index, entry in enumerate(self.paragraphs) if text in entry.readings]
        joined = self._over_marks(lambda readings: text in readings)
        if not found and not joined:
            raise _Stop(TARGET_MISSING)
        if len(found) + joined > 1:
            raise _Stop(TARGET_NOT_UNIQUE)
        if joined:
            raise _Stop(TARGET_NOT_PLAIN)
        self.paragraphs[found[0]].check()
        return found[0]

    def replace_text(self, step):
        find = step["find"]
        found = None
        for paragraph in self.paragraphs:
            at = paragraph.text.find(find)
            if at < 0:  # any place is good enough to count it: with more than one reading it is refused below
                at = max(reading.find(find) for reading in paragraph.readings)
            while at >= 0:
                if found:
                    raise _Stop(TARGET_NOT_UNIQUE)
                found = (paragraph, at)
                at = paragraph.text.find(find, at + 1)  # overlapping places count too
        joined = self._over_marks(lambda readings: any(find in reading for reading in readings))
        if not found and not joined:
            raise _Stop(TARGET_MISSING)
        if joined:
            raise _Stop(TARGET_NOT_UNIQUE if found or joined > 1 else TARGET_NOT_PLAIN)
        paragraph, start = found
        paragraph.check()
        end = start + len(find)
        touched = [piece for piece in paragraph.pieces if piece.start < end and piece.end > start]
        if any(piece.node is None for piece in touched):
            raise _Stop(TARGET_NOT_PLAIN)
        if len({piece.link for piece in touched}) > 1:  # half inside a link
            raise _Stop(TARGET_NOT_PLAIN)
        if any(start < mark < end for mark in paragraph.marks):
            raise _Stop(TARGET_NOT_PLAIN)
        first = touched[0]
        old = _raw(first.node)
        for piece in touched[1:]:
            _set_text(piece.node, _raw(piece.node)[end - piece.start :])  # an empty w:t has None
        _fill(first.run, first.node, old[: start - first.start], step["text"], old[end - first.start :])
        paragraph.read()

    def add_paragraph(self, step):
        index = self._named(step["after"])
        named = self.paragraphs[index]
        properties = named.node.find(_W + "pPr")
        if not named.plain or named.open or named.joins:  # behind such a mark the new text would join its line
            raise _Stop(TARGET_NOT_PLAIN)
        if properties is not None and properties.find(_W + "sectPr") is not None:  # would open the next section
            raise _Stop(TARGET_NOT_PLAIN)
        node = self.body.makeelement(_W + "p", {})
        run = self.body.makeelement(_W + "r", {})
        if step["format"] == "same":
            if properties is not None:
                node.append(self._copy(properties))
            source = next((piece.run for piece in named.pieces if piece.end > piece.start), None)
            style = None if source is None else source.find(_W + "rPr")
            if style is not None:
                run.append(self._copy(style))
        node.append(run)
        _write_run(run, step["text"])
        new = _Paragraph(node, named.parent, True, "", self.styles)
        if new.joins or new.text != new.bare:  # a style hides the new text or its end mark
            raise _Stop(TARGET_NOT_PLAIN)
        named.parent.insert(list(named.parent).index(named.node) + 1, node)
        self.paragraphs.insert(index + 1, new)

    def delete_paragraph(self, step):
        index = self._named(step["paragraph"])
        named = self.paragraphs[index]
        if not named.only_text():
            raise _Stop(TARGET_NOT_PLAIN)
        blocks = [child for child in named.parent if child.tag in _BLOCKS]
        tags = [None, *(child.tag for child in blocks), None]
        at = blocks.index(named.node) + 1
        # A cell and the body need a paragraph, also behind their last table; two tables that touch become one.
        if tags.count(_W + "p") == 1 or (tags[at - 1] not in (None, _W + "p") and tags[at + 1] != _W + "p"):
            raise _Stop(PARAGRAPH_NEEDED)
        named.parent.remove(named.node)
        del self.paragraphs[index]
        named.line.remove(named)  # by identity: _Paragraph has no __eq__

    def set_cell(self, step):
        if step["table"] > len(self.tables):
            raise _Stop(TARGET_MISSING)
        row = _nth(self.tables[step["table"] - 1], "tr", _w("tblPr tblGrid"), step["row"])
        cell = _nth(row, "tc", _w("tblPrEx trPr"), step["column"])
        for part in [row.find(_W + "trPr"), *(other.find(_W + "tcPr") for other in row)]:
            if part is not None and any(
                child.tag in _MERGED and child.get(_W + "val") not in _MERGED[child.tag] for child in part
            ):
                raise _Stop(MERGED_CELL)
        node = _nth(cell, "p", _w("tcPr"), 1)
        paragraph = next(entry for entry in self.paragraphs if entry.node is node)
        paragraph.check()
        if len(cell.findall(_W + "p")) > 1 or paragraph.links or not paragraph.only_text():
            raise _Stop(TARGET_NOT_PLAIN)
        runs = node.findall(_W + "r")
        run = next((piece.run for piece in paragraph.pieces if piece.end > piece.start), runs[0] if runs else None)
        for other in runs:
            if other is not run:
                node.remove(other)
        if run is None:
            run = self.body.makeelement(_W + "r", {})
            style = node.find(f"{_W}pPr/{_W}rPr")  # an empty cell keeps its character format here
            if style is not None:
                run.append(self._copy(style))
            node.append(run)
        if paragraph._hides(run):  # and so would be the new text
            raise _Stop(TARGET_NOT_PLAIN)
        for child in list(run):
            if child.tag != _W + "rPr":
                run.remove(child)
        _write_run(run, step["text"])
        paragraph.read()


def _nth(parent, name, others, number):
    """The child number `number` with this tag. Refused when a child of another kind makes the count unsure."""
    children = [child for child in parent if child.tag not in others]
    if any(child.tag != _W + name for child in children):
        raise _Stop(TARGET_NOT_PLAIN)
    if number > len(children):
        raise _Stop(TARGET_MISSING)
    return children[number - 1]


def _set_text(node, text):
    node.text = text
    node.set(_SPACE, "preserve")


def _fill(run, node, before, text, after):
    """Put before + text + after in place of the text element node; breaks become elements of their own."""
    parts = _BREAKS.split(text)  # text, break, text, break, ... text
    parts[0] = before + parts[0]
    parts[-1] += after
    _set_text(node, parts[0])
    at = list(run).index(node) + 1
    for number, part in enumerate(parts[1:], 1):
        if number % 2:
            new = run.makeelement(_W + ("br" if part == "\n" else "tab"), {})
        elif part:
            new = run.makeelement(_W + "t", {})
            _set_text(new, part)
        else:
            continue
        run.insert(at, new)
        at += 1


def _write_run(run, text):
    node = run.makeelement(_W + "t", {})
    run.append(node)
    _fill(run, node, "", text, "")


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
        texts = _TEXT_KEYS[op]
        if set(step) != {"op"} | set(texts) | _OTHER_KEYS.get(op, set()):
            raise _Stop(BAD_STEP)
        for key, may_be_empty in texts.items():
            text = step[key]
            if type(text) is not str or len(text) > MAX_TEXT or _XML_INVALID.search(text):
                raise _Stop(BAD_TEXT)
            if not text and not may_be_empty:
                raise _Stop(BAD_TEXT)
            chars += len(text)
            step[key] = text.replace("\r\n", "\n").replace("\r", "\n")
        if chars > MAX_TOTAL_CHARS:
            raise _Stop(TOO_MANY_CHARS)
        if op == "add_paragraph" and (type(step["format"]) is not str or step["format"] not in ("same", "plain")):
            raise _Stop(BAD_FORMAT)
        if op == "set_cell" and any(type(step[key]) is not int or step[key] < 1 for key in ("table", "row", "column")):
            raise _Stop(BAD_POSITION)
        planned.append(step)
    return planned


def apply_steps(document, steps):
    """Edited(steps) after all steps were applied to document, else Refused(reason). Never raises."""
    if type(steps) not in (list, tuple):
        return Refused(BAD_STEPS)
    steps = steps[: MAX_STEPS + 1]
    if not steps:
        return Refused(BAD_STEPS)
    if len(steps) > MAX_STEPS:
        return Refused(TOO_MANY_STEPS)
    try:
        steps = _plan(steps)
        body = document.element.body
        if body.tag != _W + "body":
            return Refused(BAD_DOCUMENT)
        count = _check(body)
        editor = _Editor(copy.deepcopy(body), count, _hidden_styles(document))
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # not a document, or one that cannot be read
        return Refused(BAD_DOCUMENT)
    try:
        for step in steps:
            getattr(editor, step["op"])(step)  # op is one of _TEXT_KEYS
        result = list(editor.body)
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # only the copy was touched; no detail leaves this module
        return Refused(EDIT_FAILED)
    original = list(body)
    try:
        body[:] = result
    except Exception:
        try:
            body[:] = original
        except Exception:  # the element itself is broken, there is nothing left to try
            pass
        return Refused(EDIT_FAILED)
    return Edited(len(steps))
