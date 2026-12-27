"""List the content of a loaded Word document as numbered text (slice DOCXREAD1).

Pure: no library import, no file, no network, no log. The caller hands in the open document object (the one
python-docx returns); only document.element.body and document.styles.element are read, nothing is changed.

list_docx(document) returns Listing or Refused(reason) and never raises. Listing.text looks like this:
  ! marks in [ ] are the reader's; document text is written with \\\\ for \\, \\[ for [ and \\] for ]
  ! tracked changes: 2 (inserted and deleted text is marked in place)
  ! skipped: picture 1
  [1] title: Rapor
  [2] heading 1: Giris
  [3] paragraph: first line
    | second line of the same paragraph
  [4] list item 1: milk
  [5] empty paragraph
  [6] table, 2 rows
    row 1: ["Ad", "Not"]
    row 2: ["Ali", "90"]
Every paragraph and table of the body gets the next number, in document order, also when it is empty or sits
in a content control. A line that starts with "!" or "[" is always written here: line breaks of the document
are indented and table cells are JSON strings, so document text cannot pass for a line of its own. A square
bracket without a backslash is always written here too (LEGEND, the first line, says so; in a table cell that
holds for the decoded JSON string), so document text cannot pass for a mark either.
What is not listed as text is named: in its place in square brackets and with its count at the top. Between two
rows of a table that is an indented line of its own, between two cells an entry of its own. Of text with a reading
above it (w:ruby) the text is listed and the reading, when there is one, is what is named. A drawing that
stands outside a run, and text outside the elements that hold text, are named too.
A document that takes more than MAX_VISITS looks at its elements is refused, never listed in part.
"""

import json
import re
from dataclasses import dataclass

MAX_CHARS = 500_000  # characters of the whole answer, the lines at the top included
MAX_STYLE_NAME = 256  # characters of a style name that are looked at
MAX_VISITS = 400_000  # elements looked at in one call; one looked at again, for another question, counts again
MAX_NESTING = 1000  # content controls, links and forms open inside each other at one place
MAX_STYLE_STEPS = 20  # styles followed from one style to the one it is based on; also ends a circle

BAD_DOCUMENT = "bad_input:document"
TOO_MUCH_TEXT = "too_much_text"
TOO_COMPLEX = "too_complex"
READ_FAILED = "read_failed"

LEGEND = "! marks in [ ] are the reader's; document text is written with \\\\ for \\, \\[ for [ and \\] for ]"

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_ALTERNATE = _MC + "AlternateContent"
_PICTURE = "{http://schemas.openxmlformats.org/drawingml/2006/picture}pic"
_IMAGE = "{urn:schemas-microsoft-com:vml}imagedata"
_CHARTS = ("{http://schemas.openxmlformats.org/drawingml/2006/chart}chart",
           "{http://schemas.microsoft.com/office/drawing/2014/chartex}chart")
_FORMULAS = ("{http://schemas.openxmlformats.org/officeDocument/2006/math}oMath",
             "{http://schemas.openxmlformats.org/officeDocument/2006/math}oMathPara")


def _w(names):
    return frozenset(_W + name for name in names.split())


_VAL = _W + "val"
_ID = _W + "id"
_WRAPPERS = _w("sdt sdtContent customXml smartTag hyperlink fldSimple bdo dir")
_PICTURES = _w("drawing pict")
_TRACKED = _w("ins del moveFrom moveTo rPrChange pPrChange sectPrChange tblPrChange tblPrExChange tblGridChange "
              "trPrChange tcPrChange numberingChange cellIns cellDel cellMerge "
              "customXmlInsRangeStart customXmlDelRangeStart customXmlMoveFromRangeStart customXmlMoveToRangeStart"
              ) | {_W14 + "conflictIns", _W14 + "conflictDel"}
_COMMENTS = _w("commentRangeStart commentReference")
_MARGINS = _w("headerReference footerReference")
_MERGED = _w("gridSpan vMerge")
_OLD_CELL = _w("tcPrChange")  # holds the properties a cell had before a tracked change
# carries no text of its own; what matters in it (tracked changes, comments, headers) is counted by _survey
_SILENT = _w("pPr rPr tblPr tblPrEx tblGrid trPr tcPr sectPr sdtPr sdtEndPr customXmlPr smartTagPr fldData "
             "bookmarkStart bookmarkEnd proofErr permStart permEnd commentRangeStart commentRangeEnd "
             "commentReference annotationRef moveFromRangeStart moveFromRangeEnd moveToRangeStart moveToRangeEnd "
             "customXmlInsRangeStart customXmlInsRangeEnd customXmlDelRangeStart customXmlDelRangeEnd "
             "customXmlMoveFromRangeStart customXmlMoveFromRangeEnd customXmlMoveToRangeStart "
             "customXmlMoveToRangeEnd fldChar instrText delInstrText softHyphen lastRenderedPageBreak")
_CHARS = {_W + "tab": "\t", _W + "ptab": "\t", _W + "br": "\n", _W + "cr": "\n", _W + "noBreakHyphen": "-"}
_MARKED = {_W + "ins": "inserted", _W + "moveTo": "inserted", _W + "del": "deleted", _W + "moveFrom": "deleted",
           _W14 + "conflictIns": "inserted", _W14 + "conflictDel": "deleted"}
_NOTES = {_W + "footnoteReference": "footnote", _W + "endnoteReference": "endnote", _W + "object": "embedded object",
          **dict.fromkeys(_FORMULAS, "formula")}
_DRAWN = {_PICTURE: "picture", _IMAGE: "picture", **dict.fromkeys(_CHARTS, "chart"), _W + "txbxContent": "text box"}
# what the reader lists or names by its kind when it meets it, and all it knows: also what it only counts or passes over
_LISTED = _w("p tbl tr tc r t delText drawing pict ruby").union(_CHARS, _MARKED, _NOTES)
_KNOWN = _LISTED.union(_DRAWN, _TRACKED, _COMMENTS, _MARGINS, _MERGED, _SILENT,
                       _w("pStyle outlineLvl numPr ilvl numId"))
_RUBY, _BASE = _W + "ruby", _W + "rubyBase"
_YIELDS = _COMMENTS | _w("commentRangeEnd ruby")  # a form with one of these and nothing to show steps back
_TAB_STOPS = _W + "tabs"  # settings; the w:tab in it is no tab character
# what the reader does with the children of an element; one that is not named here is read as the place it stands in
_PLACES = {**dict.fromkeys(_w("body tc txbxContent"), "block"), **dict.fromkeys(_w("p r rubyBase rt"), "inline"),
           _W + "tbl": "table", _W + "tr": "row", _RUBY: "ruby", **dict.fromkeys(_w("drawing pict object"), "drawing")}
_UNSEEN = ("Comment", "ProcessingInstruction")  # the functions both XML libraries give as the tag of such a node
_ESCAPES = str.maketrans({"\\": "\\\\", "[": "\\[", "]": "\\]"})
_DIGITS = {str(number): number for number in range(9)}
_OPEN = -2  # list level: in a list, but the level is not said here
_HEADING = re.compile("heading ([1-9])")
_BREAKS = re.compile("\r\n|[\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Listing:
    text: str
    blocks: int  # the last number given out
    notes: tuple[tuple[str, int], ...]  # (what, how many), the same facts as the lines that start with "!"


class _TooMuch(Exception):
    pass


class _TooComplex(Exception):
    pass


class _Listed(Exception):
    """The reader that was only asked whether there is something to list has met it."""


class _Loose:
    """Stands for text directly in a parent that holds only elements; no part of the reader knows its tag."""
    tag = "text"


class _Walk:
    """Every step through the elements of one list_docx call: each is counted, each AlternateContent is decided once.

    An AlternateContent holds the same content in several forms. decide() must have seen the tree before the rest is
    used; the answers are remembered by the element itself, so nesting does not multiply the work.
    """

    def __init__(self):
        self.visits = 0
        self.chosen = {}  # AlternateContent: the form to read, None when all are unknown
        self.shown = {}  # AlternateContent, a form of it or a w:ruby: what the reader gives for it, see ask
        self.names = {}  # AlternateContent or a form of it: the known tags (of its content, wrappers opened; at any depth)

    def over(self, parent):
        for child in parent:
            self.visits += 1
            if self.visits > MAX_VISITS:
                raise _TooComplex
            yield child

    def decide(self, root):
        """Decide every AlternateContent below root, the inner ones first; returns the ids of all comments met.

        Comments are counted in every form, also in one that is not read: the reader lists nothing in their place.
        """
        found, comments = [], set()
        waiting = [(root, _PLACES.get(root.tag, "inline"))]
        while waiting:
            parent, place = waiting.pop()
            for child in self.over(parent):
                if child.tag in _COMMENTS:
                    comments.add(child.get(_ID))
                elif child.tag == _ALTERNATE:
                    found.append((child, place))
                # in a drawing only pictures, charts and text boxes are looked for, whatever stands around them
                inside = place if place == "drawing" and child.tag not in _DRAWN else _PLACES.get(child.tag, place)
                waiting.append((child, inside))
        for alternate, place in reversed(found):
            self.choose(alternate, place)
        return comments

    def choose(self, alternate, place):
        """What can be listed goes before what is only counted or passed over: a form of bare marks never hides text.

        A form of which the reader names only other content steps back when another form has content, and one that
        shows nothing but holds comment marks or a w:ruby, in runs or not, when another form shows anything.
        """
        children = list(self.over(alternate))
        forms = [form for tag in ("Choice", "Fallback") for form in children if form.tag == _MC + tag]
        best = max([self.ask(form, place) for form in forms], default=0)
        names = [self.name(form) for form in forms]
        self.names[alternate] = tuple(frozenset().union(*sets) for sets in zip(*names)) or (frozenset(), frozenset())
        left = [(form, content, anywhere) for form, (content, anywhere) in zip(forms, names)
                if self.shown[form] == best or self.shown[form] == 0 and not anywhere & _YIELDS]
        self.chosen[alternate] = form = next(
            (form for first, second in ((_LISTED, _DRAWN), ((), _LISTED), ((), _KNOWN))
             for form, content, anywhere in left if content.intersection(first) or anywhere.intersection(second)), None)
        self.shown[alternate] = 1 if form is None else self.shown[form]

    def name(self, form):
        content, anywhere = set(), set()
        waiting = [(form, True)]
        while waiting:
            parent, near = waiting.pop()
            for child in self.over(parent):
                inner, below = self.names[child] if child.tag == _ALTERNATE else ({child.tag} & _KNOWN,) * 2
                anywhere |= below
                if near:
                    content |= inner
                if child.tag not in (_ALTERNATE, _TAB_STOPS):
                    waiting.append((child, near and child.tag in _WRAPPERS))
        return content, anywhere

    def ask(self, element, place):
        """What the reader gives for the element there: 2 content, 1 only marks of other content, 0 nothing.

        The reader itself is run, up to the first thing it lists, so the answer cannot differ from the listing.
        """
        if element not in self.shown:
            reader = _Reader(self, None, asked=True)
            try:
                reader.form(element, place)
                self.shown[element] = 1 if reader.skipped else 0
            except _Listed:
                self.shown[element] = 2
        return self.shown[element]

    def children(self, parent, met=None, loose=False):
        """The child elements in order; wrappers (content controls, links) are replaced by what they hold.

        An AlternateContent is replaced by its form, or, with `met`, not opened: met gets what is shown for it.
        With `loose`, text directly in the parent or in what is replaced is given as a _Loose.
        One stack and no recursion, so a child costs the same at every depth.
        """
        if loose and _raw_text(parent).strip():
            yield _Loose
        opened = [(iter(self.over(parent)), False)]
        while opened:
            children, text_after = opened[-1]
            child = next(children, None)
            if child is None:
                opened.pop()
                if text_after:
                    yield _Loose
                continue
            text_after = loose and bool((child.tail or "").strip())
            tag = child.tag
            inner = None
            if type(tag) is not str:  # an XML comment or processing instruction
                pass
            elif tag in _WRAPPERS:
                inner = child
            elif tag != _ALTERNATE or self.chosen[child] is None:  # the caller names one of unknown forms as other content
                yield child
            elif met is None:
                inner = self.chosen[child]
            else:
                met(self.shown[child])
            if inner is None:
                if text_after:
                    yield _Loose
                continue
            if len(opened) >= MAX_NESTING:
                raise RecursionError
            if loose and _raw_text(inner).strip():
                yield _Loose
            opened.append((iter(self.over(inner)), text_after))

    def everything(self, parent, closed=frozenset(), met=None):
        """Every element below parent in no special order; an AlternateContent as in children.

        An element whose tag is in `closed` is given, what it holds is not.
        """
        waiting = list(self.over(parent))
        while waiting:
            element = waiting.pop()
            if element.tag == _ALTERNATE:
                if met is not None:
                    met(self.shown[element])
                    continue
                element = self.chosen[element]
                if element is None:
                    continue
            else:
                yield element
                if element.tag in closed:
                    continue
            waiting.extend(self.over(element))

    def prop(self, parent, tag):
        """The first child with this tag, also in the form of an AlternateContent that children takes."""
        for child in () if parent is None else self.over(parent):
            if child.tag == tag:
                return child
            if child.tag == _ALTERNATE and (found := self.prop(self.chosen[child], tag)) is not None:
                return found
        return None

    def value(self, parent, tag):
        found = self.prop(parent, tag)
        return None if found is None else found.get(_VAL)

    def list_level(self, props):
        """0..8, _OPEN, -1 when the list was switched off here, None when nothing is said."""
        numbering = self.prop(props, _W + "numPr")
        if numbering is None:
            return None
        if self.value(numbering, _W + "numId") == "0":
            return -1
        level = self.value(numbering, _W + "ilvl")
        return _OPEN if level is None else _DIGITS.get(level, 0)


def _raw_text(element):
    """The text directly in the element, before its first child; python-docx has other uses for .text of some."""
    own = None
    for kind in type(element).__mro__:
        own = kind.__dict__.get("text", own)
    return (own.__get__(element) if hasattr(own, "__get__") else element.text) or ""


def _nearer(own, base):
    """The list level from what is said here and what the style behind it says."""
    if own is None:
        return base
    return own if own != _OPEN or base in (None, _OPEN) else max(base, 0)


class _Styles:
    def __init__(self, walk, root):
        walk.decide(root)
        self.by_id = {}
        self.default = None
        self.known = {}
        for style in root.findall(_W + "style"):
            name = style.get(_W + "styleId") or style  # without an id its own key: no other style can name it as parent
            title = (walk.value(style, _W + "name") or "")[:MAX_STYLE_NAME].lower()
            match = _HEADING.fullmatch(title)
            props = walk.prop(style, _W + "pPr")
            outline = walk.value(props, _W + "outlineLvl")
            if outline is None:
                outline = str(int(match[1]) - 1) if match else "title" if title == "title" else None
            self.by_id[name] = outline, walk.list_level(props), walk.value(style, _W + "basedOn")
            if style.get(_W + "type") == "paragraph" and style.get(_W + "default") in ("1", "true", "on"):
                self.default = name

    def look(self, name):
        """(outline level or None, list level or None) that the style gives; outline -1 is the title."""
        name = self.default if name is None else name
        if name not in self.known:
            self.known[name] = self._follow(name)
        return self.known[name]

    def _follow(self, name):
        outline = level = None
        for _ in range(MAX_STYLE_STEPS):
            if name not in self.by_id:
                break
            own_outline, own_level, name = self.by_id[name]
            outline = own_outline if outline is None else outline
            level = _nearer(level, own_level)
        return -1 if outline == "title" else _DIGITS.get(outline), level


class _Reader:
    def __init__(self, walk, styles, asked=False):
        self.walk = walk
        self.styles = styles
        self.asked = asked  # only whether there is something to list: _Listed is raised at the first of it
        self.lines = []
        self.size = -1  # of the joined lines: a line break less than there are lines
        self.blocks = 0
        self.skipped = {}
        self.deleted = False  # inside a mark that already says so

    def add(self, line):
        self.size += len(line) + 1
        if self.size > MAX_CHARS:
            raise _TooMuch
        self.lines.append(line)

    def listed(self, text):
        """Every text and every mark that names known content passes here."""
        if text and self.asked:
            raise _Listed
        return text

    def skip(self, what):
        if what != "other content":
            self.listed(what)
        self.skipped[what] = self.skipped.get(what, 0) + 1
        return "[" + what + " skipped]"

    def met(self, shows):
        """An AlternateContent or a w:ruby for which the answer is remembered."""
        if shows == 2:
            raise _Listed
        if shows:
            self.skip("other content")
        return ""

    def form(self, form, place):
        """What an asked reader does with a form that stands in this place: what the reader does there with its children.

        A w:ruby is taken as itself, not as a form.
        """
        if form.tag == _RUBY:
            self.ruby(form)
        elif place == "inline":
            self.inline(form)
        elif place == "drawing":
            for part in self.walk.everything(form, met=self.met):
                if part.tag in _DRAWN:
                    self.listed(part.tag)
                elif type(part.tag) is str:  # passed over there, so a form with nothing else steps back for a picture
                    self.skip("other content")
        else:
            for child in self.walk.children(form, self.met, loose=True):
                if child.tag == {"block": _W + "p", "ruby": _BASE}.get(place):
                    self.inline(child)
                elif child.tag == {"block": _W + "tbl", "table": _W + "tr", "row": _W + "tc"}.get(place):
                    self.listed(child.tag)
                elif child.tag in _PICTURES and place != "ruby":
                    self.drawing(child)
                elif child.tag not in _SILENT and (place, child.tag) != ("ruby", _W + "rubyPr"):
                    self.skip("other content")

    def body(self, body):
        for child in self.walk.children(body, loose=True):
            if child.tag == _W + "p":
                self.blocks += 1
                self.paragraph(child)
            elif child.tag == _W + "tbl":
                self.blocks += 1
                self.table(child)
            elif child.tag not in _SILENT:
                self.add(self.outside(child))

    def paragraph(self, element):
        text = self.inline(element)
        kind = self.kind(self.walk.prop(element, _W + "pPr"))
        if not _BREAKS.sub("", text):  # also a paragraph that only holds a page break
            self.add(f"[{self.blocks}] empty {kind}")
            return
        first, *rest = _BREAKS.split(text)
        self.add(f"[{self.blocks}] {kind}: {first}")
        for line in rest:
            self.add("  | " + line)

    def kind(self, props):
        outline, level = self.styles.look(self.walk.value(props, _W + "pStyle"))
        own = self.walk.value(props, _W + "outlineLvl")
        if own is not None:
            outline = _DIGITS.get(own)
        if outline is not None:
            return "title" if outline == -1 else f"heading {outline + 1}"
        level = _nearer(self.walk.list_level(props), level)
        return "paragraph" if level is None or level == -1 else f"list item {max(level, 0) + 1}"

    def inline(self, parent):
        return "".join(self.piece(child) for child in self.walk.children(parent, self.met if self.asked else None, loose=True))

    def piece(self, child):
        tag = child.tag
        if tag == _W + "r":
            return self.inline(child)
        if tag == _W + "t" or tag == _W + "delText" and self.deleted:
            return self.text(child)
        if tag == _W + "delText":  # deleted text without the w:del around it that Word writes
            inner = self.text(child)
            return f"[deleted: {inner}]" if inner else ""
        if tag in _CHARS:
            return self.listed(_CHARS[tag])
        if tag in _MARKED:
            outer, self.deleted = self.deleted, self.deleted or _MARKED[tag] == "deleted"
            inner = self.inline(child)
            self.deleted = outer
            return f"[{_MARKED[tag]}: {inner}]" if inner else ""
        if tag in _SILENT:
            return ""
        if tag in _PICTURES:
            return self.drawing(child)
        if tag == _RUBY:
            return self.met(self.walk.ask(child, "inline")) if self.asked else self.ruby(child)
        return self.skip(_NOTES.get(tag, "other content"))

    def ruby(self, element):
        """Every base in order, then one mark for the reading above it; without a base the mark is all there is."""
        parts = [part for part in self.walk.children(element, loose=True)
                 if part.tag != _W + "rubyPr" and part.tag not in _SILENT]
        bases = [self.inline(part) for part in parts if part.tag == _BASE]
        return "".join(bases) + ("" if bases and len(bases) == len(parts) else self.skip("other content"))

    def text(self, element):
        parts = [self.listed((element.text or "").translate(_ESCAPES))]
        for child in self.walk.over(element):
            if getattr(child.tag, "__name__", None) not in _UNSEEN:  # an element or an entity: not text we can read
                parts.append(self.skip("other content"))
            parts.append(self.listed((child.tail or "").translate(_ESCAPES)))
        return "".join(parts)

    def drawing(self, element):
        self.listed(element.tag)  # there is always a mark for it
        found = [_DRAWN[part.tag] for part in self.walk.everything(element) if part.tag in _DRAWN]
        found.sort(key=("picture", "chart", "text box").index)
        return "".join(self.skip(what) for what in found or ["drawing"])

    def outside(self, element):
        """The mark for what stands where only paragraphs, tables, rows or cells belong."""
        return self.drawing(element) if element.tag in _PICTURES else self.skip("other content")

    def table(self, element):
        parts = [child for child in self.walk.children(element, loose=True) if child.tag not in _SILENT]
        self.add(f"[{self.blocks}] table, {sum(part.tag == _W + 'tr' for part in parts)} rows")
        number = 0
        for row in parts:
            if row.tag != _W + "tr":
                self.add("  " + self.outside(row))
                continue
            number += 1
            cells = []
            for child in self.walk.children(row, loose=True):
                if child.tag == _W + "tc":
                    cells.append(self.cell(child))
                elif child.tag not in _SILENT:
                    cells.append(self.outside(child))
            props = self.walk.prop(row, _W + "trPr")
            words = {_MARKED[prop.tag] for prop in self.walk.children(() if props is None else props) if prop.tag in _MARKED}
            mark = "".join(f" ({word})" for word in sorted(words, reverse=True))
            self.add(f"  row {number}{mark}: " + json.dumps(cells, ensure_ascii=False))

    def cell(self, element):
        parts = []
        for child in self.walk.children(element, loose=True):
            if child.tag == _W + "p":
                parts.append(self.inline(child))
            elif child.tag == _W + "tbl":
                parts.append(self.skip("table inside a cell"))
            elif child.tag not in _SILENT:
                parts.append(self.outside(child))
        return _BREAKS.sub("\n", "\n".join(parts))


def _survey(walk, body):
    """Counts of what can sit anywhere in what is read: (tracked changes, headers and footers, merged cells).

    Merge marks are counted as the cells are now, not as they were before a tracked change.
    """
    tracked = margins = merged = 0
    for element in walk.everything(body, _OLD_CELL):
        merged += element.tag in _MERGED
        for part in (element, *(walk.everything(element) if element.tag in _OLD_CELL else ())):
            tracked += part.tag in _TRACKED
            margins += part.tag in _MARGINS
    return tracked, margins, merged


def _list(document):
    body = getattr(getattr(document, "element", None), "body", None)
    if getattr(body, "tag", None) != _W + "body":
        return Refused(BAD_DOCUMENT)
    walk = _Walk()
    reader = _Reader(walk, _Styles(walk, document.styles.element))
    comments = walk.decide(body)
    reader.body(body)
    tracked, margins, merged = _survey(walk, body)
    notes = []
    head = [LEGEND]
    for what, count, hint in (
        ("tracked changes", tracked, "inserted and deleted text is marked in place"),
        ("comments", len(comments), "their text is not listed"),
        ("headers and footers", margins, "their text is not listed"),
        ("merged cell marks", merged, "a merged cell is listed once, so columns can shift"),
    ):
        if count:
            notes.append((what, count))
            head.append(f"! {what}: {count} ({hint})")
    if reader.skipped:
        notes += reader.skipped.items()
        head.append("! skipped: " + ", ".join(f"{what} {count}" for what, count in reader.skipped.items()))
    text = "\n".join(head + reader.lines)
    if len(text) > MAX_CHARS:
        raise _TooMuch
    return Listing(text, reader.blocks, tuple(notes))


def list_docx(document):
    """Listing, or Refused(BAD_DOCUMENT | TOO_MUCH_TEXT | TOO_COMPLEX | READ_FAILED)."""
    try:
        return _list(document)
    except _TooMuch:
        return Refused(TOO_MUCH_TEXT)
    except _TooComplex:
        return Refused(TOO_COMPLEX)
    except Exception:  # a damaged or foreign object; never a raise, never half a listing
        return Refused(READ_FAILED)
