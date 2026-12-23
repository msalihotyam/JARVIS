"""List the content of a loaded Word document as numbered text (slice DOCXREAD1).

Pure: no library import, no file, no network, no log. The caller hands in the open document object (the one
python-docx returns); only document.element.body and document.styles.element are read, nothing is changed.

list_docx(document) returns Listing or Refused(reason) and never raises. Listing.text looks like this:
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
are indented and table cells are JSON strings, so document text cannot pass for a line of its own.
What is not listed as text is named: in its place in square brackets and with its count at the top.
"""

import json
import re
from dataclasses import dataclass

MAX_CHARS = 500_000  # characters of the whole answer
MAX_STYLE_STEPS = 20  # styles followed from one style to the one it is based on; also ends a circle

BAD_DOCUMENT = "bad_input:document"
TOO_MUCH_TEXT = "too_much_text"
READ_FAILED = "read_failed"

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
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
              "customXmlInsRangeStart customXmlDelRangeStart customXmlMoveFromRangeStart customXmlMoveToRangeStart")
_COMMENTS = _w("commentRangeStart commentReference")
_MARGINS = _w("headerReference footerReference")
# carries no text of its own; what matters in it (tracked changes, comments, headers) is counted by _survey
_SILENT = _w("pPr rPr tblPr tblPrEx tblGrid trPr tcPr sectPr sdtPr sdtEndPr customXmlPr smartTagPr fldData "
             "bookmarkStart bookmarkEnd proofErr permStart permEnd commentRangeStart commentRangeEnd "
             "commentReference annotationRef moveFromRangeStart moveFromRangeEnd moveToRangeStart moveToRangeEnd "
             "customXmlInsRangeStart customXmlInsRangeEnd customXmlDelRangeStart customXmlDelRangeEnd "
             "customXmlMoveFromRangeStart customXmlMoveFromRangeEnd customXmlMoveToRangeStart "
             "customXmlMoveToRangeEnd fldChar instrText delInstrText softHyphen lastRenderedPageBreak")
_CHARS = {_W + "tab": "\t", _W + "ptab": "\t", _W + "br": "\n", _W + "cr": "\n", _W + "noBreakHyphen": "-"}
_MARKED = {_W + "ins": "inserted", _W + "moveTo": "inserted", _W + "del": "deleted", _W + "moveFrom": "deleted"}
_NOTES = {_W + "footnoteReference": "footnote", _W + "endnoteReference": "endnote", _W + "object": "embedded object",
          **dict.fromkeys(_FORMULAS, "formula")}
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


def _children(parent):
    """The child elements in order; wrappers (content controls, links) are replaced by what they hold."""
    for child in parent:
        tag = child.tag
        if type(tag) is not str:  # an XML comment or processing instruction
            continue
        if tag in _WRAPPERS:
            yield from _children(child)
        elif tag == _MC + "AlternateContent":  # the same content twice: the first form is enough
            for form in child:
                if form.tag in (_MC + "Choice", _MC + "Fallback"):
                    yield from _children(form)
                    break
        else:
            yield child


def _value(parent, path):
    found = None if parent is None else parent.find(path)
    return None if found is None else found.get(_VAL)


class _Styles:
    def __init__(self, root):
        self.by_id = {}
        self.default = None
        self.known = {}
        for style in root.findall(_W + "style"):
            name = style.get(_W + "styleId")
            self.by_id[name] = style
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
            style = self.by_id.get(name)
            if style is None:
                break
            props = style.find(_W + "pPr")
            if outline is None:
                outline = _value(props, _W + "outlineLvl")
            if outline is None:
                title = (_value(style, _W + "name") or "").lower()
                match = _HEADING.fullmatch(title)
                outline = str(int(match[1]) - 1) if match else "title" if title == "title" else None
            if level is None:
                level = _list_level(props)
            name = _value(style, _W + "basedOn")
        return -1 if outline == "title" else _DIGITS.get(outline), level


def _list_level(props):
    """0..8, -1 when the list was switched off here, None when nothing is said."""
    numbering = None if props is None else props.find(_W + "numPr")
    if numbering is None:
        return None
    if _value(numbering, _W + "numId") == "0":
        return -1
    return _DIGITS.get(_value(numbering, _W + "ilvl"), 0)


class _Reader:
    def __init__(self, styles):
        self.styles = styles
        self.lines = []
        self.size = 0
        self.blocks = 0
        self.skipped = {}

    def add(self, line):
        self.size += len(line) + 1
        if self.size > MAX_CHARS:
            raise _TooMuch
        self.lines.append(line)

    def skip(self, what):
        self.skipped[what] = self.skipped.get(what, 0) + 1
        return "[" + what + " skipped]"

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
        kind = self.kind(element.find(_W + "pPr"))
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
        if tag in (_W + "t", _W + "delText"):
            return child.text or ""
        if tag in _CHARS:
            return _CHARS[tag]
        if tag in _MARKED:
            inner = self.inline(child)
            return f"[{_MARKED[tag]}: {inner}]" if inner else ""
        if tag in _SILENT:
            return ""
        if tag in (_W + "drawing", _W + "pict"):
            return self.drawing(child)
        return self.skip(_NOTES.get(tag, "other content"))

    def drawing(self, element):
        tags = {part.tag for part in element.iter()}
        found = []
        if _PICTURE in tags or _IMAGE in tags:
            found.append("picture")
        if not tags.isdisjoint(_CHARTS):
            found.append("chart")
        if _W + "txbxContent" in tags:
            found.append("text box")
        return "".join(self.skip(what) for what in found or ["drawing"])

    def table(self, element):
        rows = []
        for child in _children(element):
            if child.tag == _W + "tr":
                rows.append(child)
            elif child.tag not in _SILENT:
                self.skip("other content")
        self.add(f"[{self.blocks}] table, {len(rows)} rows")
        for number, row in enumerate(rows, 1):
            cells = []
            for child in _children(row):
                if child.tag == _W + "tc":
                    cells.append(self.cell(child))
                elif child.tag not in _SILENT:
                    self.skip("other content")
            props = row.find(_W + "trPr")
            mark = "".join(f" ({word})" for name, word in (("ins", "inserted"), ("del", "deleted"))
                           if props is not None and props.find(_W + name) is not None)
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
    """Counts of what can sit anywhere in the body: (tracked changes, comments, headers and footers, merged cells)."""
    tracked = margins = merged = 0
    comments = set()
    for element in body.iter():
        tag = element.tag
        if tag in _TRACKED:
            tracked += 1
        elif tag in _COMMENTS:
            comments.add(element.get(_ID))
        elif tag in _MARGINS:
            margins += 1
        elif tag == _W + "gridSpan" or tag == _W + "vMerge":
            merged += 1
    return tracked, len(comments), margins, merged


def _list(document):
    body = getattr(getattr(document, "element", None), "body", None)
    if getattr(body, "tag", None) != _W + "body":
        return Refused(BAD_DOCUMENT)
    reader = _Reader(_Styles(document.styles.element))
    reader.body(body)
    tracked, comments, margins, merged = _survey(body)
    notes = []
    head = []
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
    return Listing("\n".join(head + reader.lines), reader.blocks, tuple(notes))


def list_docx(document):
    """Listing, or Refused(BAD_DOCUMENT | TOO_MUCH_TEXT | READ_FAILED)."""
    try:
        return _list(document)
    except _TooMuch:
        return Refused(TOO_MUCH_TEXT)
    except Exception:  # a damaged or foreign object; never a raise, never half a listing
        return Refused(READ_FAILED)
