"""Is the edited Word document the original with the asked steps, and nothing else? (slice DOCXVERIFY1)

compare_docs(original, steps, result) -> MATCH | MISMATCH | Refused. Pure: no library import, no file, no
network, no log. Never raises, and no reason carries document text.

original and result are two open documents (the objects python-docx returns), each loaded on its own from its
bytes: a document that was edited in place is not an original any more. The steps are those of the editor
(DOCXEDIT1), with exactly these keys:
  {"op": "replace_text", "find": text, "text": text}
  {"op": "add_paragraph", "after": paragraph, "text": text, "format": "same" or "plain"}
  {"op": "delete_paragraph", "paragraph": paragraph}
  {"op": "set_cell", "table": 1, "row": 1, "column": 1, "text": text}
The steps are replayed here on a model of the original, not with the editor's code, so that a mistake there
is seen. New text is expected in the format the editor promises: that of the first replaced character, of the
first character in the cell, of the named paragraph ("same") or none ("plain").

MATCH needs, after the steps, the same text with the same format character by character, the same tables,
pictures, marks and settings in the same places, and every other part of the file (styles, numbering, headers,
notes, pictures, link targets) unchanged. Allowed for, because nobody sees it: how text is cut into runs, runs
without content, spelling marks, stored page positions and XML comments between elements. A space at the edge
of a text element without xml:space="preserve" is not shown by Word; when it starts or stops being shown, that
is a MISMATCH.

Refused means "not checked", never "fine":
- bad_input:steps: the steps have a wrong shape or are over a cap;
- unverifiable:original, unverifiable:result: this document cannot be read;
- unverifiable:too_large: a document is over a cap;
- unverifiable:split_text: an element of a document holds text next to a comment, a processing instruction or
  an element, so its text is in pieces (in w:t and w:delText no such node is allowed at all); looked for before
  anything is compared;
- unverifiable:namespace: an attribute names namespaces by their prefix (Requires of mc:Choice, mc:Ignorable and
  the like) and a prefix has no known namespace; with known ones the namespaces are compared too. An xsi:type
  without a prefix is refused as well, also when the document has a default namespace;
- unverifiable:target: it is not clear what a step means: its text is not in the document or is there twice,
  there is no such cell, the cell has not exactly one paragraph, more than text would go with a paragraph or
  with replaced text, or a paragraph would be added at the end of a section.
Not checked here: whether a step is allowed (the editor decides), and parts of the file the library does not
load. Rows and cells are counted as they stand directly in the table; a merged cell counts once.
"""

import re
from dataclasses import dataclass, field

MATCH = "match"
MISMATCH = "mismatch"

MAX_STEPS = 200
MAX_TEXT = 20_000  # characters of one text in a step
MAX_ELEMENTS = 1_000_000  # XML elements below the root of the main part; the editor counts the body only
MAX_DEPTH = 200  # nesting of XML elements in the main part, the body is 1
MAX_CHARS = 2_000_000  # characters of text in the main part; only here, each one costs memory in the model

BAD_STEPS = "bad_input:steps"
NO_ORIGINAL = "unverifiable:original"
NO_RESULT = "unverifiable:result"
TOO_LARGE = "unverifiable:too_large"
SPLIT_TEXT = "unverifiable:split_text"
NO_NAMESPACE = "unverifiable:namespace"
NO_TARGET = "unverifiable:target"

_TEXT_KEYS = {  # op -> its text keys; True when the text may be empty
    "replace_text": {"find": False, "text": True},
    "add_paragraph": {"after": False, "text": False},
    "delete_paragraph": {"paragraph": False},
    "set_cell": {"text": True},
}
_OTHER_KEYS = {"add_paragraph": {"format"}, "set_cell": {"table", "row", "column"}}
_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_P, _R, _T, _TBL = _W + "p", _W + "r", _W + "t", _W + "tbl"
_LINK = _W + "hyperlink"
_UNSEEN = (_W + "proofErr", _W + "lastRenderedPageBreak")
_SYMBOL = _W + "sym"  # a picture character: it has a place in the text, but no step may take it out
_CHARS = {_W + "tab": "\t", _W + "ptab": "\t", _W + "br": "\n", _W + "cr": "\n", _W + "noBreakHyphen": "-"}
_CHARS[_SYMBOL] = "\ufffd"
_NEW = {"\n": (_W + "br", ()), "\t": (_W + "tab", ())}
_NO_FORMAT = ((), None)
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"
_PREFIXED = {  # attributes whose value names namespaces by prefix: "w14 wp14", "w14:*", "q:Name"
    "Requires",
    _TYPE,
    *(_MC + name for name in ("Ignorable", "MustUnderstand", "ProcessContent")),
    *(_MC + name for name in ("PreserveElements", "PreserveAttributes")),
}
_XML_SPACE = " \t\r\n"  # only these are hidden at an edge; a non-breaking or wide space is always shown


@dataclass(frozen=True)
class Refused:
    reason: str


class _Stop(Exception):
    """Internal: carries one closed reason code, never input text."""


@dataclass
class _Node:
    """An element outside paragraphs."""

    tag: str
    attrs: tuple
    text: str
    kids: list = field(default_factory=list)


@dataclass
class _Paragraph:
    """items is flat: (character, what it is made of, format), ("", open or close mark of an element, format)
    or the _Paragraph of a text box. A format is (attributes of the run, its properties)."""

    attrs: tuple
    props: tuple | None
    items: list = field(default_factory=list)
    first_run: tuple | None = field(default=None, compare=False)  # its format, also when the run is empty
    mark: tuple = field(default=_NO_FORMAT, compare=False)  # format of the paragraph mark
    text: str = field(default="", compare=False)

    def read(self):
        self.text = "".join(item[0] for item in self.items if type(item) is tuple)

    def chars(self):
        """The places in items that hold a character."""
        return [at for at, item in enumerate(self.items) if type(item) is tuple and item[0]]


def _attrs(element):
    """The attributes; one that names prefixes goes with their namespaces, which decide what it means."""
    found = element.attrib.items()
    return tuple(sorted((name, _bound(element, name, value) if name in _PREFIXED else value) for name, value in found))


def _raw(node, name="text"):
    """The text or tail as it stands in the XML, "" for none. python-docx gives its paragraphs, runs and links a
    text of its own, put together from what is inside them, so the most basic class that has the name is asked."""
    own = None
    for kind in type(node).__mro__:
        own = kind.__dict__.get(name, own)
    return (own.__get__(node) if hasattr(own, "__get__") else getattr(node, name)) or ""


def _bound(element, name, value):
    known = getattr(element, "nsmap", None) or {}
    spaces = tuple(known.get(item.partition(":")[0]) for item in re.findall(f"[^{_XML_SPACE}]+", value))
    if None in spaces or (name == _TYPE and ":" not in value):  # alone, a type is a name and not a prefix
        raise _Stop(NO_NAMESPACE)
    return (value, spaces)


def _pieces(element):
    """The text of an element, cut where a child node stands."""
    return [_raw(element), *(_raw(child, "tail") for child in element)]


def _text(element):
    """Text of an element without child elements; between those there is only layout of the XML (_measure)."""
    return "" if any(type(child.tag) is str for child in element) else "".join(_pieces(element))


def _freeze(element):
    if element is None:
        return None
    kids = tuple(_freeze(child) for child in element if type(child.tag) is str)
    return (element.tag, _attrs(element), _text(element), kids)


def _measure(root):
    """Refuse a tree that is too large, too deep or has text in pieces, before anything recurses."""
    count = -1  # the root is not counted, the body has depth 1
    stack = [(root, 0)]
    while stack:
        element, depth = stack.pop()
        count += 1
        if count > MAX_ELEMENTS or depth > MAX_DEPTH:
            raise _Stop(TOO_LARGE)
        if len(element) and (
            element.tag in (_T, _W + "delText") or any(piece.strip(_XML_SPACE) for piece in _pieces(element))
        ):
            raise _Stop(SPLIT_TEXT)
        stack.extend((child, depth + 1) for child in element)


def _links(holder):
    return sorted((rel.rId, rel.reltype, rel.is_external, rel.target_ref) for rel in holder.rels.values())


def _parts(document):
    """Every part of the file by name; the main part without its content, which the model holds."""
    main = document.part
    parts = {"": _links(main.package)}
    for part in main.package.iter_parts():
        blob = None if part is main else part.blob
        parts[str(part.partname)] = (part.content_type, blob, _links(part))
    return parts


class _Model:
    """One document as plain data, and the steps on it."""

    def __init__(self, document, formats):
        self.formats = formats  # shared by both models: equal formats are one object, so comparing is fast
        self.paragraphs = []  # (paragraph, the list it stands in)
        self.tables = []  # those in no other table and no text box
        self.count = 0
        root = document.element
        if root.tag != _W + "document" or root.find(_W + "body") is None:
            raise ValueError
        _measure(root)
        self.root = self._node(root, False)
        self.parts = _parts(document)

    def _format(self, attrs, props):
        found = (attrs, _freeze(props))
        return self.formats.setdefault(found, found)

    def _node(self, element, in_table):
        node = _Node(element.tag, _attrs(element), _text(element))
        if element.tag == _TBL:
            if not in_table:
                self.tables.append(node)
            in_table = True
        for child in element:
            if child.tag == _P:
                self._paragraph(child, node.kids)
            elif type(child.tag) is str and child.tag not in _UNSEEN:
                node.kids.append(self._node(child, in_table))
        return node

    def _paragraph(self, element, holder):
        props = element.find(_W + "pPr")
        paragraph = _Paragraph(_attrs(element), _freeze(props))
        if props is not None:
            paragraph.mark = self._format((), props.find(_W + "rPr"))
        holder.append(paragraph)
        self.paragraphs.append((paragraph, holder))
        self._walk(element, props, _NO_FORMAT, paragraph)
        paragraph.read()

    def _walk(self, element, props, style, paragraph):
        items = paragraph.items
        for child in element:
            tag = child.tag
            if type(tag) is not str or tag in _UNSEEN or child is props:
                continue
            if tag == _P:
                self._paragraph(child, items)
            elif tag == _R:
                own = child.find(_W + "rPr")
                run = self._format(_attrs(child), own)
                paragraph.first_run = paragraph.first_run or run
                self._walk(child, own, run, paragraph)
            elif tag == _T:
                self._letters(child, style, items)
            elif tag in _CHARS:
                items.append((_CHARS[tag], (tag, _attrs(child)), style))
            else:
                items.append(("", (tag, _attrs(child), _text(child)), style))
                self._walk(child, None, style, paragraph)
                items.append(("", (tag,), style))

    def _letters(self, element, style, items):
        text = _raw(element)
        self.count += len(text)
        if self.count > MAX_CHARS:
            raise _Stop(TOO_LARGE)
        start, end = 0, len(text)
        if element.get(_SPACE) != "preserve":
            start, end = len(text) - len(text.lstrip(_XML_SPACE)), len(text.rstrip(_XML_SPACE))
        items.extend((char, None if start <= at < end else "hidden", style) for at, char in enumerate(text))

    def _named(self, text):
        found = [entry for entry in self.paragraphs if entry[0].text == text]
        if len(found) != 1:
            raise _Stop(NO_TARGET)
        return found[0]

    def replace_text(self, step):
        find = step["find"]
        found = []
        for paragraph, _ in self.paragraphs:
            at = paragraph.text.find(find)
            while at >= 0:
                found.append((paragraph, at))
                if len(found) > 1:
                    raise _Stop(NO_TARGET)
                at = paragraph.text.find(find, at + 1)  # overlapping places count too
        if not found:
            raise _Stop(NO_TARGET)
        paragraph, start = found[0]
        old = paragraph.chars()[start : start + len(find)]
        style = paragraph.items[old[0]][2]
        _write(paragraph, old, old[0], step["text"], style, paragraph.first_run)  # emptied runs stay in place

    def add_paragraph(self, step):
        named, holder = self._named(step["after"])
        if _has_section(named.props):  # a copy would add a section, and the text would open the next one
            raise _Stop(NO_TARGET)
        new = _Paragraph((), None)
        style = _NO_FORMAT
        if step["format"] == "same":
            new.props = named.props
            style = ((), named.items[named.chars()[0]][2][1])
        _write(new, [], 0, step["text"], style, style)
        holder.insert(_place(named, holder) + 1, new)
        self.paragraphs.append((new, holder))

    def delete_paragraph(self, step):
        entry = self._named(step["paragraph"])
        named, holder = entry
        if not all(map(_is_text, named.items)) or _has_section(named.props):
            raise _Stop(NO_TARGET)
        del holder[_place(named, holder)]
        self.paragraphs = [other for other in self.paragraphs if other[0] is not named]

    def set_cell(self, step):
        cell = _nth(self.tables, step["table"])
        for name, key in (("tr", "row"), ("tc", "column")):
            cell = _nth([kid for kid in cell.kids if type(kid) is _Node and kid.tag == _W + name], step[key])
        inside = [kid for kid in cell.kids if type(kid) is _Paragraph]
        if len(inside) != 1:
            raise _Stop(NO_TARGET)
        paragraph = inside[0]
        old = paragraph.chars()
        style = paragraph.items[old[0]][2] if old else paragraph.first_run or paragraph.mark
        at = old[0] if old else len(paragraph.items)
        _write(paragraph, old, at, step["text"], style, style)  # only the run with the new text is left


def _nth(found, number):
    if number > len(found):
        raise _Stop(NO_TARGET)
    return found[number - 1]


def _place(paragraph, holder):
    return next(at for at, item in enumerate(holder) if item is paragraph)  # an equal one is another one


def _is_text(item):
    """Is this only text, or the edge of a link? A symbol, a page or a column break is more than text."""
    if type(item) is not tuple:
        return False
    char, made_of, _ = item
    if not char:
        return made_of[0] == _LINK
    if type(made_of) is not tuple:
        return True
    return made_of[0] != _SYMBOL and dict(made_of[1]).get(_W + "type", "textWrapping") == "textWrapping"


def _has_section(props):
    return props is not None and any(kid[0] == _W + "sectPr" for kid in props[3])


def _write(paragraph, old, at, text, style, first_run):
    """Take the characters at the places `old` out and put text in at place `at`; marks between them stay.

    first_run is the format of the first run after this step: a later step may write into an emptied paragraph.
    """
    if not all(_is_text(paragraph.items[place]) for place in old):  # the editor takes out only text
        raise _Stop(NO_TARGET)
    gone = set(old)
    new = [(char, _NEW.get(char), style) for char in text]
    kept = [item for place, item in enumerate(paragraph.items) if place >= at and place not in gone]
    paragraph.items[at:] = new + kept
    paragraph.first_run = first_run
    paragraph.read()


def _plan(steps):
    """A checked private copy of every step."""
    if type(steps) not in (list, tuple) or not 0 < len(steps) <= MAX_STEPS:
        raise _Stop(BAD_STEPS)
    planned = []
    for step in tuple(steps):
        if type(step) is not dict:
            raise _Stop(BAD_STEPS)
        step = dict(step)
        op = step.get("op")
        if type(op) is not str:  # an unknown op is a KeyError below, which is the same refusal
            raise _Stop(BAD_STEPS)
        if set(step) != {"op"} | set(_TEXT_KEYS[op]) | _OTHER_KEYS.get(op, set()):
            raise _Stop(BAD_STEPS)
        for key, may_be_empty in _TEXT_KEYS[op].items():
            text = step[key]
            if type(text) is not str or len(text) > MAX_TEXT or not (text or may_be_empty):
                raise _Stop(BAD_STEPS)
            step[key] = text.replace("\r\n", "\n").replace("\r", "\n")
        if op == "add_paragraph" and (type(step["format"]) is not str or step["format"] not in ("same", "plain")):
            raise _Stop(BAD_STEPS)
        if op == "set_cell" and any(type(step[key]) is not int or step[key] < 1 for key in ("table", "row", "column")):
            raise _Stop(BAD_STEPS)
        planned.append(step)
    return planned


def compare_docs(original, steps, result):
    """MATCH, MISMATCH, or Refused(reason) when it could not be checked. Never raises."""
    reason = BAD_STEPS  # what an unexpected error means at this point
    try:
        steps = _plan(steps)
        formats = {}
        reason = NO_ORIGINAL
        want = _Model(original, formats)
        reason = NO_RESULT
        got = _Model(result, formats)
        if want.parts != got.parts:  # a real difference wins over a step that is not clear
            return MISMATCH
        for step in steps:
            getattr(want, step["op"])(step)  # op is one of _TEXT_KEYS
        return MATCH if want.root == got.root else MISMATCH
    except _Stop as stop:
        return Refused(str(stop))
    except Exception:  # a damaged or foreign object; no detail leaves this module
        return Refused(reason)
