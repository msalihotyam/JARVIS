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
above it (w:ruby) the text is listed and the reading, when there is one, is what is named.
"""

import json
import re
from dataclasses import dataclass

MAX_CHARS = 500_000  # characters of the whole answer, the lines at the top included
MAX_STYLE_NAME = 256  # characters of a style name that are looked at
MAX_FORM_STEPS = 4  # AlternateContent inside AlternateContent that is opened to choose a form
MAX_STYLE_STEPS = 20  # styles followed from one style to the one it is based on; also ends a circle

BAD_DOCUMENT = "bad_input:document"
TOO_MUCH_TEXT = "too_much_text"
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
_BLOCKS = _w("tbl tr tc").union(_DRAWN)  # shown by a line, an entry or a mark also when empty
_RUBY, _BASE = _W + "ruby", _W + "rubyBase"
_YIELDS = _COMMENTS | _w("commentRangeEnd ruby")  # a form with one of these and nothing to show steps back
_TAB_STOPS = _W + "tabs"  # settings; the w:tab in it is no tab character
_UNSEEN = ("Comment", "ProcessingInstruction")  # the functions both XML libraries give as the tag of such a node
_ESCAPES = str.maketrans({"\\": "\\\\", "[": "\\[", "]": "\\]"})
_DIGITS = {str(number): number for number in range(9)}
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


class _Listed(Exception):
    """The reader that was only asked whether there is something to list has met it."""


def _forms(alternate):
    return [form for tag in ("Choice", "Fallback") for form in alternate if form.tag == _MC + tag]


def _holds(form, content, anywhere):
    """Whether the form has one of `content` as its content (in wrappers too) or one of `anywhere` at any depth.

    This looks at names only; whether there is text to list is what _shows asks the reader.
    An AlternateContent nested too far counts as one unopened, so nesting does not multiply the work.
    """
    waiting = [(form, 0, content)]
    while waiting:
        parent, level, wanted = waiting.pop()
        for child in parent:
            if child.tag in anywhere or child.tag in wanted:
                return True
            if child.tag == _ALTERNATE:
                if level == MAX_FORM_STEPS:
                    return True
                waiting += [(inner, level + 1, wanted) for inner in _forms(child)]
            elif child.tag != _TAB_STOPS:
                waiting.append((child, level, wanted if child.tag in _WRAPPERS else ()))
    return False


def _shows(form):
    """What the reader gives for the form: 2 content, 1 only marks of other content, 0 nothing.

    The reader itself is run, up to the first thing it lists, so the answer cannot differ from the listing.
    A form with AlternateContent nested too far in it is not tried: it counts as content.
    """
    if _holds(form, (), ()):
        return 2
    reader = _Reader(None, asked=True)
    try:
        reader.form(form)
    except _Listed:
        return 2
    return 1 if reader.skipped else 0


def _form(alternate):
    """AlternateContent holds the same content in several forms: the one to read, None when all are unknown.

    What can be listed goes before what is only counted or passed over: a form of bare marks never hides text.
    A form of which the reader names only other content steps back when another form has content, and one that shows
    nothing but holds comment marks or a w:ruby, in runs or not, when another form shows anything.
    """
    forms = _forms(alternate)
    shown = [_shows(form) for form in forms]
    best = max(shown, default=0)
    forms = [form for form, shows in zip(forms, shown)
             if shows == best or shows == 0 and not _holds(form, (), _YIELDS)]
    return next((form for content, anywhere in ((_LISTED, _DRAWN), ((), _LISTED), ((), _KNOWN))
                 for form in forms if _holds(form, content, anywhere)), None)


def _everything(parent, closed=frozenset()):
    """Every element below parent in no special order; of an AlternateContent only the form _children takes.

    An element whose tag is in `closed` is given, what it holds is not.
    """
    waiting = list(parent)
    while waiting:
        element = waiting.pop()
        if element.tag == _ALTERNATE:
            element = _form(element)
            if element is None:
                continue
        else:
            yield element
            if element.tag in closed:
                continue
        waiting.extend(element)


def _children(parent):
    """The child elements in order; wrappers (content controls, links) are replaced by what they hold."""
    for child in parent:
        tag = child.tag
        if type(tag) is not str:  # an XML comment or processing instruction
            continue
        if tag in _WRAPPERS:
            yield from _children(child)
        elif tag == _ALTERNATE and (form := _form(child)) is not None:
            yield from _children(form)
        else:  # also an AlternateContent of unknown forms: the caller names it as other content
            yield child


def _prop(parent, tag):
    """The first child with this tag, also in the form of an AlternateContent that _children takes."""
    for child in () if parent is None else parent:
        if child.tag == tag:
            return child
        if child.tag == _ALTERNATE and (found := _prop(_form(child), tag)) is not None:
            return found
    return None


def _value(parent, tag):
    found = _prop(parent, tag)
    return None if found is None else found.get(_VAL)


class _Styles:
    def __init__(self, root):
        self.by_id = {}
        self.default = None
        self.known = {}
        for style in root.findall(_W + "style"):
            name = style.get(_W + "styleId") or style  # without an id its own key: no other style can name it as parent
            title = (_value(style, _W + "name") or "")[:MAX_STYLE_NAME].lower()
            match = _HEADING.fullmatch(title)
            props = _prop(style, _W + "pPr")
            outline = _value(props, _W + "outlineLvl")
            if outline is None:
                outline = str(int(match[1]) - 1) if match else "title" if title == "title" else None
            self.by_id[name] = outline, _list_level(props), _value(style, _W + "basedOn")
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
            level = own_level if level is None else level
        return -1 if outline == "title" else _DIGITS.get(outline), level


def _list_level(props):
    """0..8, -1 when the list was switched off here, None when nothing is said."""
    numbering = _prop(props, _W + "numPr")
    if numbering is None:
        return None
    if _value(numbering, _W + "numId") == "0":
        return -1
    return _DIGITS.get(_value(numbering, _W + "ilvl"), 0)


class _Reader:
    def __init__(self, styles, asked=False):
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

    def form(self, form):
        """One form of an AlternateContent, for _shows; it can stand in a body, a table, a paragraph or a drawing."""
        for child in _children(form):
            if child.tag == _W + "p":
                self.inline(child)
            elif child.tag in _BLOCKS or child.tag not in _KNOWN and any(
                    part.tag in _DRAWN for part in _everything(child, (_RUBY,))):  # a group in a drawing
                self.listed(child.tag)
            else:
                self.piece(child)

    def body(self, body):
        for child in _children(body):
            if child.tag == _W + "p":
                self.blocks += 1
                self.paragraph(child)
            elif child.tag == _W + "tbl":
                self.blocks += 1
                self.table(child)
            elif child.tag not in _SILENT:
                self.add(self.skip("other content"))

    def paragraph(self, element):
        text = self.inline(element)
        kind = self.kind(_prop(element, _W + "pPr"))
        if not text:
            self.add(f"[{self.blocks}] empty {kind}")
            return
        first, *rest = _BREAKS.split(text)
        self.add(f"[{self.blocks}] {kind}: {first}")
        for line in rest:
            self.add("  | " + line)

    def kind(self, props):
        outline, level = self.styles.look(_value(props, _W + "pStyle"))
        own = _value(props, _W + "outlineLvl")
        if own is not None:
            outline = _DIGITS.get(own)
        if outline is not None:
            return "title" if outline == -1 else f"heading {outline + 1}"
        own = _list_level(props)
        level = level if own is None else own
        return "paragraph" if level is None or level == -1 else f"list item {level + 1}"

    def inline(self, parent):
        return "".join(self.piece(child) for child in _children(parent))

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
        if tag in (_W + "drawing", _W + "pict"):
            return self.drawing(child)
        if tag == _RUBY:
            return self.ruby(child)
        return self.skip(_NOTES.get(tag, "other content"))

    def ruby(self, element):
        """Every base in order, then one mark for the reading above it; without a base the mark is all there is."""
        parts = [part for part in _children(element) if part.tag != _W + "rubyPr" and part.tag not in _SILENT]
        bases = [self.inline(part) for part in parts if part.tag == _BASE]
        return "".join(bases) + ("" if bases and len(bases) == len(parts) else self.skip("other content"))

    def text(self, element):
        parts = [self.listed((element.text or "").translate(_ESCAPES))]
        for child in element:
            if getattr(child.tag, "__name__", None) not in _UNSEEN:  # an element or an entity: not text we can read
                parts.append(self.skip("other content"))
            parts.append(self.listed((child.tail or "").translate(_ESCAPES)))
        return "".join(parts)

    def drawing(self, element):
        self.listed(element.tag)  # there is always a mark for it
        found = [_DRAWN[part.tag] for part in _everything(element) if part.tag in _DRAWN]
        found.sort(key=("picture", "chart", "text box").index)
        return "".join(self.skip(what) for what in found or ["drawing"])

    def table(self, element):
        parts = [child for child in _children(element) if child.tag not in _SILENT]
        self.add(f"[{self.blocks}] table, {sum(part.tag == _W + 'tr' for part in parts)} rows")
        number = 0
        for row in parts:
            if row.tag != _W + "tr":
                self.add("  " + self.skip("other content"))
                continue
            number += 1
            cells = []
            for child in _children(row):
                if child.tag == _W + "tc":
                    cells.append(self.cell(child))
                elif child.tag not in _SILENT:
                    cells.append(self.skip("other content"))
            props = _prop(row, _W + "trPr")
            words = {_MARKED[prop.tag] for prop in _children(() if props is None else props) if prop.tag in _MARKED}
            mark = "".join(f" ({word})" for word in sorted(words, reverse=True))
            self.add(f"  row {number}{mark}: " + json.dumps(cells, ensure_ascii=False))

    def cell(self, element):
        parts = []
        for child in _children(element):
            if child.tag == _W + "p":
                parts.append(self.inline(child))
            elif child.tag == _W + "tbl":
                parts.append(self.skip("table inside a cell"))
            elif child.tag not in _SILENT:
                parts.append(self.skip("other content"))
        return _BREAKS.sub("\n", "\n".join(parts))


def _survey(body):
    """Counts of what can sit anywhere in what is read: (tracked changes, comments, headers and footers, merged cells).

    Comments are counted in every form, also in one that is not read: the reader lists nothing in their place.
    Merge marks are counted as the cells are now, not as they were before a tracked change.
    """
    tracked = margins = 0
    comments = {element.get(_ID) for element in body.iter() if element.tag in _COMMENTS}
    for element in _everything(body):
        tag = element.tag
        if tag in _TRACKED:
            tracked += 1
        elif tag in _MARGINS:
            margins += 1
    merged = sum(element.tag in _MERGED for element in _everything(body, _OLD_CELL))
    return tracked, len(comments), margins, merged


def _list(document):
    body = getattr(getattr(document, "element", None), "body", None)
    if getattr(body, "tag", None) != _W + "body":
        return Refused(BAD_DOCUMENT)
    reader = _Reader(_Styles(document.styles.element))
    reader.body(body)
    tracked, comments, margins, merged = _survey(body)
    notes = []
    head = [LEGEND]
    for what, count, hint in (
        ("tracked changes", tracked, "inserted and deleted text is marked in place"),
        ("comments", comments, "their text is not listed"),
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
    """Listing, or Refused(BAD_DOCUMENT | TOO_MUCH_TEXT | READ_FAILED)."""
    try:
        return _list(document)
    except _TooMuch:
        return Refused(TOO_MUCH_TEXT)
    except Exception:  # a damaged or foreign object; never a raise, never half a listing
        return Refused(READ_FAILED)
