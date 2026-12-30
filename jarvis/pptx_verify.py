"""Compare an original .pptx, the edit steps and the result (slice PPTXVERIFY1).

``compare_decks(original, steps, result)`` takes the bytes of both files. It replays the steps on its own model of
the original and compares that with the result: slides, text, format, pictures, notes, layouts and every other part.
  MATCH      the result is the original with exactly these steps
  MISMATCH   a step is missing, or something else changed
  Refused    not checked; never to be read as "fine"
It never raises, opens no path, changes nothing and needs no PowerPoint library. Reasons carry no text of the file.

Steps are the ones of the slide editor: a list of plain dicts with exactly these keys. Positions start at 1; a slide
number is the one at the moment of the step, so after the steps before it:
  {"op": "set_title", "slide": 2, "text": "..."}
  {"op": "set_bullet", "slide": 2, "bullet": "the whole old text", "text": "..."}
  {"op": "set_cell", "slide": 2, "table": 1, "row": 1, "column": 2, "text": "..."}   the text may be ""
  {"op": "add_slide", "after": 2, "title": "...", "bullets": ["..."]}   after 0 is the front
  {"op": "delete_slide", "slide": 2}
  {"op": "move_slide", "slide": 2, "to": 1}   "to" is its number afterwards
A bullet is the one paragraph of the slide that says just the old text at that moment. No such paragraph, or more than
one, is refused; so is one outside a text placeholder that stands directly on the slide. "\\n" is a line break.
Text counts in runs, fields and line breaks directly in a paragraph. Where a paragraph has text anywhere else, in an
equation or in extension data, what the slide shows of it is not known. No bullet is looked up that such a paragraph
of the slide might say: one with all letters and digits of its runs, in their order, and no others than it has.
Accents do not count, and a letter in an attribute, like the bracket of an equation, may stand anywhere in it.

Text is replaced only in a paragraph of plain runs and breaks; what their formats may hold is a closed list (_PLAIN).
A link, a field, a picture or anything unknown in it, at any depth, is refused: its loss would not be seen.
What the edit leaves where it is may be there and stays as it was: a picture as bullet and an extension list in the
format of the paragraph, an extension list and a bookmark (bmk) in that of the first run, but no link in them: of the
elements of DrawingML only those of a closed list (_KEPT), and nothing else that names a link or refers to a part, but
for a picture. A text of more than one line would copy the format of the run, so there the last two are refused.
New text takes the format of the first run it replaces, or else the end format of the paragraph. An added slide has
the first layout of type "obj" or, where no layout is of that type, the first with one title and one body, with an
empty copy of its placeholders (date, footer and number left out), and the title and the bullets, a paragraph each, in
them. Text steps on it are followed like on any other. A layout that can be read in two ways, with a second slide tree
or a second mark on one shape, does not fit, and is refused if it is the one of type "obj".

Everything is equal, byte for byte, but for what the library really changes. Only this may differ:
  - part names of slides, when the new name is of the usual form; saving a deck gives them anew
  - content type rows: all of the result must be the original's, a usual default, or name a part that is there
  - the relationships file and the content types file themselves: their rows are compared, all of them
  - parts that nothing leads to any more may be gone
  - on an added slide its relationship id, one that the original does not have, and its slide id, a free one
  - in the parts the library writes as XML (_XML_KINDS) quotes, the order of attributes, blank text between
    elements, and a namespace declaration that repeats what is in force there anyway; not blank text in a text or
    under xml:space="preserve", no other declaration, no prefix
A relationship keeps its id, its type and its target; for a slide the target is the slide it means. A target that ends
like the name of a folder is refused.
A part that the original does not have and no step explains is a change, an empty relationships file too.

A slide id and the number (idx) of a placeholder that an added slide copies are plain digits: no sign, no blank, no
leading zero. Another spelling is refused in the original and a change in the result. The idx of any other placeholder
is not read as a number; it has to stay as it is. A DOCTYPE is refused in every part that is read here, and so is a deck
of which more than MAX_NODES things would be kept, or that goes deeper than MAX_DEPTH. So is, before it is parsed, a
part above MAX_PART and one with a namespace that is not plain ASCII within MAX_NAMESPACE; text that looks like one is
text. A deck whose bullets take more than MAX_COMPARED to tell from what its equations may say is refused as well.
"""
from __future__ import annotations

import io
import posixpath
import re
import string
import unicodedata
import zipfile
from collections.abc import Collection
from dataclasses import dataclass, field
from xml.parsers import expat

from jarvis import office_zip

MATCH = "match"
MISMATCH = "mismatch"

MAX_STEPS = 200
MAX_TEXT = 20_000     # characters of one text
MAX_BULLETS = 100     # of one added slide
MAX_NAMESPACE = 256   # characters of one namespace as written, all of them ASCII; it is copied into every name
MAX_PART = 8 * 1024 * 1024  # bytes of one part that is parsed
MAX_TOTAL = 500_000   # characters of all new texts
MAX_LINES = 7_500     # of the texts of one step; the editor writes no slide with that many
MAX_PLACES = 100      # placeholders of a layout from which a slide is added
MAX_LAYOUTS = 10_000  # layouts looked at for one deck, each time that a master names it; as the editor
MAX_PLACEHOLDERS = 1_000  # of the layout of an added slide, those not copied included; as the editor
MAX_NODES = 500_000   # elements, attributes, comments, instructions and namespace declarations kept of one deck
MAX_DEPTH = 200       # open elements
MAX_COMPARED = 20_000_000  # letters looked at, all steps together, to tell bullets from texts that are not known

BAD_STEPS = "bad_input:steps"
NO_ORIGINAL = "unverifiable:original"
NO_RESULT = "unverifiable:result"
NO_TARGET = "unverifiable:target"            # the place is not there, or holds more than plain text
NO_BULLET = "unverifiable:bullet"            # the old text stands nowhere on the slide, or more than once
NO_LAYOUT = "unverifiable:layout"            # no layout from which the added slide can be foretold
BAD_XML = "unverifiable:xml"                 # a DOCTYPE, or more, longer or deeper XML than is read here
SECTIONS = "unverifiable:sections"           # sections or custom shows list the slides a second time

_A = "http://schemas.openxmlformats.org/drawingml/2006/main "
_P = "http://schemas.openxmlformats.org/presentationml/2006/main "
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_SLIDE_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
_USUAL = {(".rels", "application/vnd.openxmlformats-package.relationships+xml"), (".xml", "application/xml")}
_BLANK = " \t\r\n"    # white space of XML; a no-break space is text
_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)  # part names: only these are alike
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006 "
_MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math "
_WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main "  # an equation may bring its formats along
_XML_SPACE = "http://www.w3.org/XML/1998/namespace space"
_XML_KINDS = {
    *("application/vnd.openxmlformats-officedocument.presentationml." + kind + "+xml" for kind in (
        "presentation.main", "slide", "slideLayout", "slideMaster", "notesSlide", "notesMaster")),
    "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
    "application/vnd.openxmlformats-package.core-properties+xml"}

_KEYS: dict[str, dict[str, type]] = {
    "set_title": {"slide": int, "text": str},
    "set_bullet": {"slide": int, "bullet": str, "text": str},
    "set_cell": {"slide": int, "table": int, "row": int, "column": int, "text": str},
    "add_slide": {"after": int, "title": str, "bullets": list},
    "delete_slide": {"slide": int},
    "move_slide": {"slide": int, "to": int},
}


@dataclass(frozen=True)
class Refused:
    """Why nothing was checked: a closed code."""

    reason: str


class _Stop(Exception):
    """A refusal on its way out; never leaves this module."""


class _Odd(Exception):
    """A number that names something, not in its one usual spelling. Never leaves this module."""


def _number(text: str) -> int:
    """A slide id or the idx of a placeholder. Nothing is put right: readers do not agree on other spellings."""
    if not re.fullmatch("0|[1-9][0-9]{0,9}", text):
        raise _Odd
    return int(text)


# --- the steps ----------------------------------------------------------------

def _text(value: object) -> str:
    if type(value) is not str or len(value) > MAX_TEXT:
        raise _Stop(BAD_STEPS)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if any((c < " " and c not in "\t\n") or "\ud800" <= c <= "\udfff" or c in "\ufffe\uffff" for c in value):
        raise _Stop(BAD_STEPS)  # not allowed in XML
    return value


def _plan(steps: object) -> list[dict]:
    """A checked private copy of the steps."""
    if type(steps) not in (list, tuple) or len(steps) > MAX_STEPS:  # type: ignore[arg-type]
        raise _Stop(BAD_STEPS)
    out = []
    total = 0
    for step in list(steps):  # type: ignore[call-overload]
        if type(step) is not dict or type(step.get("op")) is not str or step["op"] not in _KEYS:
            raise _Stop(BAD_STEPS)
        keys = _KEYS[step["op"]]
        if step.keys() != {"op", *keys}:
            raise _Stop(BAD_STEPS)
        copy = {"op": step["op"]}
        for key, kind in keys.items():
            value = step[key]
            if type(value) is not kind:
                raise _Stop(BAD_STEPS)
            if kind is int and value < (0 if key == "after" else 1):
                raise _Stop(BAD_STEPS)
            if kind is str:
                value = _text(value)
            if kind is list:
                if len(value) > MAX_BULLETS:
                    raise _Stop(BAD_STEPS)
                value = [_text(one) for one in value]
            if value in ("", None) and step["op"] != "set_cell" or kind is list and "" in value:
                raise _Stop(BAD_STEPS)
            copy[key] = value
        texts = [value for key, value in copy.items() if type(value) is str and key != "op"] + copy.get("bullets", [])
        total += sum(map(len, texts))
        if total > MAX_TOTAL or sum(text.count("\n") + 1 for text in texts) > MAX_LINES:
            raise _Stop(BAD_STEPS)
        out.append(copy)
    return out


# --- the XML ------------------------------------------------------------------

class _Node:
    """One element, a comment or an instruction."""

    __slots__ = ("tag", "attrs", "text", "kids", "ns", "said", "plain")

    def __init__(self, tag: str, attrs: dict[str, str], text: str = "", kids: list[_Node] | None = None,
                 ns: tuple = ()) -> None:
        self.tag, self.attrs, self.text, self.ns = tag, attrs, text, ns
        self.kids: list[_Node] = [] if kids is None else kids
        self.said: str | None = None     # of a paragraph on an opened slide: its words, if they are known
        self.plain = False               # of a paragraph: found to hold nothing but plain text


def _same(one: _Node, two: _Node) -> bool:
    todo = [(one, two)]
    while todo:
        a, b = todo.pop()
        if (a.tag, a.attrs, a.text, a.ns, len(a.kids)) != (b.tag, b.attrs, b.text, b.ns, len(b.kids)):
            return False
        todo.extend(zip(a.kids, b.kids))
    return True


def _find(node: _Node | None, *tags: str) -> _Node | None:
    for tag in tags:
        node = None if node is None else next((kid for kid in node.kids if kid.tag == tag), None)
    return node


def _all(nodes: list[_Node], *tags: str) -> list[_Node]:
    """As _find, but all of them, below each of some elements."""
    for tag in tags:
        nodes = [kid for node in nodes for kid in node.kids if kid.tag == tag]
    return nodes


_MARKS = ((b"<!--", b"-->"), (b"<?", b"?>"), (b"<![CDATA[", b"]]>"))  # nothing between the two is a tag
_TAG = re.compile(rb"""<(?:[^<>"']++|"[^"]*"|'[^']*')*+""")
_VALUES = re.compile(rb"""([^"']*+)("[^"]*"|'[^']*'|\Z)""")  # each value of a tag, with what stands before it


def _has_bad_namespace(blob: bytes) -> bool:
    """Told from the bytes: the parser copies it into every name of a tag, and one wide character makes them all wide.

    Only a start tag declares one. What looks like it in a text, a comment or another value is passed over."""
    wide = "utf-16-be" if blob[:1] in (b"\0", b"\xfe") else "utf-16-le" if blob[1:2] in (b"\0", b"\xfe") else ""
    if wide:  # the parser tells it by the same two bytes; in all else that it reads, ASCII is itself
        blob = blob.decode(wide, "replace").encode()
    if re.search(rb"""(?<=[ \t\r\n])xmlns[^ \t\r\n=]*[ \t\r\n]*=[ \t\r\n]*"""
                 rb"""(["'])(?!(?:(?!\1|&\#)[\0-\x7f]){0,%d}\1)""" % MAX_NAMESPACE, blob) is None:
        return False  # not even something that looks like one
    at = blob.find(b"<")
    while at >= 0:
        close = next((end for start, end in _MARKS if blob.startswith(start, at)), None)
        if close is not None:
            at = blob.find(close, at + (9 if close == b"]]>" else 4 if close == b"-->" else 2))
            if at < 0:
                return False  # never closed: the parser finds no tag behind it either
        elif blob.startswith(b"<!", at):
            return True  # a DOCTYPE, which is refused anyway, or no XML
        else:
            tag = _TAG.match(blob, at)
            end = tag.end() if tag else at + 1
            for found in _VALUES.finditer(blob, at, end):  # one at a time: a list of them all takes many times the part
                before, value = found.groups()
                name = before.partition(b"=")[0].rsplit(None, 1)[-1:]
                if name and (name[0] == b"xmlns" or name[0].startswith(b"xmlns:")) and (
                        len(value) > MAX_NAMESPACE + 2 or not value.isascii() or b"&#" in value):
                    return True
            at = end
        at = blob.find(b"<", at)
    return False


class _Reader:
    """One XML part as nodes. Comments and instructions are nodes too, so an added one is a change."""

    def __init__(self, blob: bytes, left: list[int]) -> None:
        self.left = left                             # how much may still be kept: one number for all parts of a deck
        self.top = _Node("#document", {})
        self.path = [self.top]
        self.chars: list[list[str]] = [[]]
        self.names: dict[str | None, list[str]] = {}
        self.new: list[tuple[str | None, str]] = []  # declared by the element that comes next
        self.bound: dict[str, int] = {}              # how many prefixes a namespace has just now
        self.short: dict[str, tuple[str, str]] = {}  # name as the parser gives it: name without prefix, prefix
        self.keep = [False]                          # whether blank text counts, for every open element
        if len(blob) > MAX_PART or _has_bad_namespace(blob):
            raise _Stop(BAD_XML)
        parser = expat.ParserCreate(namespace_separator=" ")
        parser.buffer_text = True
        parser.namespace_prefixes = True
        parser.StartDoctypeDeclHandler = self.doctype
        parser.StartNamespaceDeclHandler = self.scope
        parser.EndNamespaceDeclHandler = self.unscope
        parser.StartElementHandler = self.start
        parser.EndElementHandler = self.end
        parser.CharacterDataHandler = lambda data: self.chars[-1].append(data)
        parser.CommentHandler = lambda data: self.add(_Node("#comment", {}, data))
        parser.ProcessingInstructionHandler = lambda target, data: self.add(
            _Node("#instruction", {}, f"{target} {data}"))
        parser.Parse(blob, True)

    def doctype(self, *_: object) -> None:
        raise _Stop(BAD_XML)

    def count(self, more: int) -> None:
        self.left[0] -= more
        if self.left[0] < 0:
            raise _Stop(BAD_XML)

    def add(self, node: _Node) -> None:
        self.count(1 + len(node.attrs))
        self.path[-1].kids.append(node)
        self.chars[-1].append("\0")  # where the child stood; XML has no such character

    def scope(self, prefix: str | None, uri: str | None) -> None:
        self.count(1)
        uri = uri or ""  # xmlns="" takes the default namespace away; no prefix can be taken away
        known = self.names.setdefault(prefix, [""])
        if uri != known[-1]:
            self.new.append((prefix, uri))
        self.bound[known[-1]] = self.bound.get(known[-1], 0) - 1
        self.bound[uri] = self.bound.get(uri, 0) + 1
        known.append(uri)

    def unscope(self, prefix: str | None) -> None:
        known = self.names[prefix]
        self.bound[known.pop()] -= 1
        self.bound[known[-1]] += 1

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        # the document itself is one of the open; a tag that the count will refuse gets no second copy of its names
        if len(self.path) > MAX_DEPTH or len(attrs) > self.left[0]:
            raise _Stop(BAD_XML)
        for name in (tag, *attrs):
            if name not in self.short:
                uri, _, rest = name.partition(" ")
                local, _, prefix = rest.partition(" ")
                self.short[name] = (f"{uri} {local}" if local else uri, prefix)
        # a prefix is told by the declarations, unless its namespace has two of them
        unsure = [self.short[name] for name in (tag, *sorted(attrs)) if self.bound.get(name.partition(" ")[0], 0) > 1]
        tag, attrs = self.short[tag][0], {self.short[name][0]: value for name, value in attrs.items()}
        node = _Node(tag, attrs, ns=(*self.new, *unsure))
        self.new.clear()
        self.add(node)
        self.path.append(node)
        self.chars.append([])
        self.keep.append({"preserve": True, "default": False}.get(attrs.get(_XML_SPACE, ""), self.keep[-1]))

    def end(self, tag: str) -> None:
        node, text, keep = self.path.pop(), "".join(self.chars.pop()), self.keep.pop()
        between = any(kid.tag[0] != "#" for kid in node.kids)  # beside a comment alone it is the text of the element
        if text.strip("\0") and (keep or not between or node.tag == _A + "t" or text.strip(_BLANK + "\0")):
            node.text = text


# --- the package --------------------------------------------------------------

@dataclass
class _Part:
    name: str
    kind: str
    blob: bytes
    links: dict[str, tuple[str, str]]    # relationship id: type (and spot), name of the target
    left: list[int]                      # of its deck, for the reader
    node: _Node | None = None            # set where a tree is compared, whatever the bytes are

    def tree(self) -> _Node:
        return self.node or _Reader(self.blob, self.left).top


def _rels(name: str) -> str:
    """The name of the relationships file of a part."""
    folder, base = posixpath.split(name)
    return posixpath.join(folder, "_rels", base + ".rels")


@dataclass
class _Slide:
    entry: _Node                          # its row in the slide list
    part: _Part
    added: bool = False
    read: bool = False                    # the rest is filled when a text step comes
    titles: list[_Node] = field(default_factory=list)   # title shapes, at any depth
    texts: list[_Node] = field(default_factory=list)    # paragraphs, at any depth
    unsure: dict[tuple[str, str, frozenset[str]], None] = field(default_factory=dict)  # _hints, each that differs once
    tables: list[_Node] = field(default_factory=list)   # tables, at any depth
    places: set[int] = field(default_factory=set)       # id() of those of the three that a step may write


class _Deck:
    """A .pptx as parts, tied by relationships."""

    def __init__(self, raw: object) -> None:
        if type(office_zip.check(raw, "deck.pptx")) is not str:
            raise ValueError  # the caller knows which file it is
        with zipfile.ZipFile(io.BytesIO(raw)) as box:  # type: ignore[arg-type]
            self.blobs = {name.translate(_LOWER): box.read(name) for name in box.namelist()}
        self.left = [MAX_NODES]
        self.kinds: dict[str, str] = {}
        for row in self._rows(self.blobs["[content_types].xml"]):
            name = (row.attrs.get("PartName") or "." + row.attrs["Extension"]).translate(_LOWER)
            if name in self.kinds:
                raise ValueError  # one name, two meanings
            self.kinds[name] = row.attrs["ContentType"]
        self.parts: dict[str, _Part] = {}
        self.root = _Part("", "", b"", self._links(""), self.left)
        main = next(target for kind, target in self.root.links.values() if kind == _R + "/officeDocument")
        self.main = self.part(main)
        self.loose = self._loose()
        self._take_slides()

    def _rows(self, blob: bytes) -> list[_Node]:
        """The rows of a manifest. Nothing compares what stands beside them, so there may be nothing."""
        [top] = _Reader(blob, self.left).top.kids
        if top.attrs or top.text.strip() or any(row.kids or row.text.strip() for row in top.kids):
            raise ValueError
        return top.kids

    def _links(self, name: str) -> dict[str, tuple[str, str]]:
        folder = posixpath.dirname(name)
        blob = self.blobs.get(_rels(name))
        if blob is None:
            return {}
        rows = self._rows(blob)
        links = {}
        for row in rows:  # the check of the zip has refused every link out of the file
            path, *spot = row.attrs["Target"].split("#", 1)
            if path.endswith(("/", "/.", "/..")):
                raise ValueError  # a folder; normpath would make the name of a part of it
            path = posixpath.normpath(posixpath.join("/", folder, path))[1:].translate(_LOWER)
            links[row.attrs["Id"]] = ("\0".join([row.attrs["Type"], *spot]), path)
        if len(links) != len(rows):
            raise ValueError  # one id, two meanings
        return links

    def part(self, name: str) -> _Part:
        if name not in self.parts:
            kind = self.kinds.get("/" + name) or self.kinds.get("." + name.rpartition(".")[2], "")
            self.parts[name] = _Part(name, kind, self.blobs[name], self._links(name), self.left)
        return self.parts[name]

    def _loose(self) -> dict[str, bytes]:
        """The members that no relationship leads to."""
        seen = {"[content_types].xml", "_rels/.rels"}
        todo = [target for _, target in self.root.links.values()]
        while todo:
            name = todo.pop()
            if name not in seen:
                seen |= {name, _rels(name)}
                todo.extend(target for _, target in self.part(name).links.values())
        return {name: blob for name, blob in self.blobs.items() if name not in seen}

    def _take_slides(self) -> None:
        top = self.main.node = self.main.tree()
        self.show = next(kid for kid in top.kids if kid.tag == _P + "presentation")
        self.listed_twice = False
        todo = list(self.show.kids)
        while todo:
            node = todo.pop()
            self.listed_twice |= node.tag.endswith((" sectionLst", " custShowLst"))
            todo.extend(node.kids)
        self.ids = set(self.main.links)  # as the file has them, whatever the steps do
        self.list = _find(self.show, _P + "sldIdLst")
        self.slides: list[_Slide] = []
        for row in [] if self.list is None else self.list.kids:
            kind, name = self.main.links[row.attrs[_R + " id"]]
            if row.tag != _P + "sldId" or kind != _R + "/slide":
                raise ValueError
            self.slides.append(_Slide(row, self.part(name)))
        ids = {_number(slide.entry.attrs["id"]) for slide in self.slides}
        names = {slide.part.name for slide in self.slides}
        if len(ids) != len(self.slides) or len(names) != len(self.slides):
            raise ValueError

    def add_list(self) -> None:
        """An empty slide list, where the library puts it into a deck without one."""
        before = [_P + name for name in ("sldMasterIdLst", "notesMasterIdLst", "handoutMasterIdLst")]
        spot = max((n + 1 for n, kid in enumerate(self.show.kids) if kid.tag in before), default=0)
        self.list = _Node(_P + "sldIdLst", {})
        self.show.kids.insert(spot, self.list)


# --- texts --------------------------------------------------------------------

def _off(value: str | None) -> bool:
    return value in (None, "0", "false")


def _place(shape: _Node) -> str | None:
    """The type of the placeholder that a shape is, if it is one."""
    node = _find(shape, _P + "nvSpPr", _P + "nvPr", _P + "ph")
    return None if node is None else node.attrs.get("type", "obj")


def _says(paragraph: _Node) -> str | None:
    """Its words: the texts of the runs and fields, and the line breaks, that stand directly in it. None if there is
    text anywhere else in it, or a sign in an attribute: what a slide shows of that is not known. Comments are no words."""
    shown: list[_Node] = []
    for kid in paragraph.kids:
        shown += [kid] if kid.tag == _A + "br" else [one for one in kid.kids if one.tag == _A + "t"] \
            if kid.tag in (_A + "r", _A + "fld") else []
    known, clear, todo = {id(one) for one in shown}, not _signs(paragraph), [paragraph]
    while todo:
        node = todo.pop()
        if node.tag in ("#comment", "#instruction"):
            continue
        if node.tag == _A + "p" and node is not paragraph or node.tag == _A + "t" and node.kids:
            raise _Stop(NO_TARGET)  # a text in a text, or a text that readers do not agree on
        if node.tag == _A + "t" or node.tag == _A + "br" and id(node) not in known:
            clear &= id(node) in known or node.tag == _A + "t" and not node.text
        elif node.text.strip(_BLANK + "\0"):
            clear = False
        todo.extend(node.kids)
    return "".join("\n" if one.tag == _A + "br" else one.text for one in shown) if clear else None


def _letters(text: str) -> str:
    """What is left of a text when the way it is set does not matter: an italic x of an equation is an x.

    Taken apart, not put together: so the letters of two texts are those of the texts joined, and an accent, which may
    stand at the start of the second one, is gone."""
    apart = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", text).casefold())
    return "".join(filter(str.isalnum, apart))


# The elements of an equation whose value says how it is set; that of any other may be shown, as that of a bracket is.
_SETTINGS = frozenset(_MATH + name for name in (
    "aln argSz baseJc brk cGp cGpRule cSp count degHide diff grow hideBot hideLeft hideRight hideTop jc limLoc lit "
    "maxDist mcJc noBreak nor objDist opEmu plcHide pos rSp rSpRule scr shp show strikeBLTR strikeH strikeTLBR strikeV "
    "sty subHide supHide transp type vertJc zeroAsc zeroDesc zeroWid").split())


def _signs(paragraph: _Node) -> set[str]:
    """The letters in attributes that it may show, in any place: the closing bracket of an equation stands before its
    content. Formats are left out: what they hold is not shown."""
    found: set[str] = set()
    todo = [paragraph]
    while todo:
        node = todo.pop()
        if node.tag not in (_A + "pPr", _A + "rPr", _A + "endParaRPr", _WORD + "rPr"):
            if not node.tag.startswith((_A, _MC)) and node.tag not in _SETTINGS:
                found.update(*(_letters(value) for name, value in node.attrs.items() if name != _XML_SPACE))
            todo += node.kids
    return found


def _hints(paragraph: _Node) -> tuple[str, str, frozenset[str]]:
    """Of a paragraph whose words are not known: the letters that it shows for certain, all that are in its texts, and
    those in attributes."""
    sure = [one.text for run in paragraph.kids if run.tag == _A + "r" for one in run.kids if one.tag == _A + "t"]
    every: list[str] = []
    todo: list[_Node | str] = [paragraph]
    while todo:
        node = todo.pop()
        if isinstance(node, str):
            every.append(node)
        elif node.tag not in ("#comment", "#instruction"):
            first, *rest = node.text.split("\0") if node.text else [""] * (len(node.kids) + 1)
            every.append(first)
            for kid, text in zip(node.kids[::-1], rest[::-1], strict=True):
                todo += [text, kid]
    return _letters("".join(sure)), _letters("".join(every)), frozenset(_signs(paragraph))


def _within(few: str, many: str, loose: Collection[str] = ()) -> bool:
    """Whether all of the first but the loose ones is in the second, in that order; there may be more between."""
    at = 0
    for one in few:
        if one in loose:
            continue
        at = many.find(one, at) + 1
        if not at:
            return False
    return True


def _paragraphs(body: _Node | None) -> list[_Node]:
    return [] if body is None else [kid for kid in body.kids if kid.tag == _A + "p"]


def _write(paragraph: _Node, text: str) -> None:
    """A run per line, an empty one too, and a break between two."""
    before = [kid for kid in paragraph.kids if kid.tag == _A + "pPr"]
    after = [kid for kid in paragraph.kids if kid.tag == _A + "endParaRPr"]
    run = _find(paragraph, _A + "r")
    look = _find(run, _A + "rPr") if run else after[0] if after else None
    style = [_Node(_A + "rPr", look.attrs, "", look.kids)] if look else []
    lines = []
    for line in text.split("\n"):
        lines += [_Node(_A + "br", {}, "", style), _Node(_A + "r", {}, "", [*style, _Node(_A + "t", {}, line)])]
    paragraph.kids = before + lines[1:] + after
    paragraph.said = text


_COLOUR = "srgbClr schemeClr prstClr sysClr scrgbClr hslClr"
_FILL = "noFill solidFill gradFill pattFill"
_LETTERS = ("kumimoji lang altLang sz b i u strike kern cap spc normalizeH baseline noProof dirty err smtClean smtId",
            f"ln {_FILL} effectLst highlight uLnTx uLn uFillTx uFill latin ea cs sym rtl")
_LINE = ("w cap cmpd algn", f"{_FILL} prstDash custDash round bevel miter headEnd tailEnd")
_FONT = ("typeface panose pitchFamily charset", "")
_SPACE = ("", "spcPct spcPts")
_VALUE = ("val", "")
_SHIFTS = " ".join(["tint shade", *(one + end for one in ("alpha", "hue", "sat", "lum", "red", "green", "blue")
                                    for end in ("", "Off", "Mod"))])
_TONES = f"{_SHIFTS} comp inv gray gamma invGamma"
_SHADOW = "blurRad dist dir sx sy kx ky algn rotWithShape"

# All that may stand in a paragraph whose text is replaced: element: (its attributes, its children). What refers to
# something else (a link, a picture, an extension) is left out on purpose; _is_plain tells where one may be kept.
_PLAIN: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    name: (frozenset(attrs.split()), frozenset(_A + kid for kid in kids.split())) for names, (attrs, kids) in {
        "p": ("", "pPr r br endParaRPr"),
        "r": ("", "rPr t"),
        "br": ("", "rPr"),
        "rPr endParaRPr defRPr": _LETTERS,
        "pPr": ("marL marR lvl indent algn defTabSz rtl eaLnBrk fontAlgn latinLnBrk hangingPunct",
                "lnSpc spcBef spcAft buClrTx buClr buSzTx buSzPct buSzPts buFontTx buFont buNone buAutoNum buChar "
                "tabLst defRPr"),
        "lnSpc spcBef spcAft": _SPACE,
        "spcPct spcPts buSzPct buSzPts rtl prstDash": _VALUE,
        "buClrTx buSzTx buFontTx buNone uLnTx uFillTx noFill round bevel comp inv gray gamma invGamma": ("", ""),
        "buAutoNum": ("type startAt", ""),
        "buChar": ("char", ""),
        "tabLst": ("", "tab"),
        "tab": ("pos algn", ""),
        "latin ea cs sym buFont": _FONT,
        "ln uLn": _LINE,
        "uFill": ("", _FILL),
        "custDash": ("", "ds"),
        "ds": ("d sp", ""),
        "miter": ("lim", ""),
        "headEnd tailEnd": ("type w len", ""),
        "solidFill highlight buClr fgClr bgClr": ("", _COLOUR),
        "gradFill": ("flip rotWithShape", "gsLst lin path tileRect"),
        "gsLst": ("", "gs"),
        "gs": ("pos", _COLOUR),
        "lin": ("ang scaled", ""),
        "path": ("path", "fillToRect"),
        "fillToRect tileRect": ("l t r b", ""),
        "pattFill": ("prst", "fgClr bgClr"),
        "srgbClr schemeClr prstClr": ("val", _TONES),
        "sysClr": ("val lastClr", _TONES),
        "scrgbClr": ("r g b", _TONES),
        "hslClr": ("hue sat lum", _TONES),
        _SHIFTS: _VALUE,
        "effectLst": ("", "blur glow innerShdw outerShdw prstShdw reflection softEdge"),
        "blur": ("rad grow", ""),
        "glow": ("rad", _COLOUR),
        "innerShdw": ("blurRad dist dir", _COLOUR),
        "outerShdw": (_SHADOW, _COLOUR),
        "prstShdw": ("prst dist dir", _COLOUR),
        "reflection": (f"{_SHADOW} stA stPos endA endPos fadeDir", ""),
        "softEdge": ("rad", ""),
    }.items() for name in (_A + one for one in names.split())}
_PLAIN[_A + "t"] = (frozenset({_XML_SPACE}), frozenset())

# The elements of DrawingML that may stand in what is kept: those above, and what a picture and an extension list are of.
_KEPT = _PLAIN.keys() | {_A + name for name in (
    "extLst ext buBlip blip alphaBiLevel alphaCeiling alphaFloor alphaInv alphaMod alphaModFix alphaRepl biLevel "
    "clrChange clrFrom clrTo clrRepl duotone fillOverlay grayscl hsl lum tint").split()}


def _is_kept(node: _Node) -> bool:
    """Whether an element may stay in a format that the edit leaves where it is: it is no link and refers to none."""
    space, _, name = node.tag.rpartition(" ")
    if node.tag not in _KEPT if space + " " == _A else "link" in name.lower():
        return False
    # of a picture, or of the drawing that a newer program shows in its place
    fine = (_R + " embed", _R + " link") if node.tag == _A + "blip" else (_R + " embed",) if name == "svgBlip" else ()
    return not any("link" in key.lower() or "href" in key.lower() or key.rpartition(" ")[0].endswith("/relationships")
                   for key in node.attrs if key not in fine)


def _is_plain(paragraph: _Node) -> bool:
    tags = [kid.tag for kid in paragraph.kids]
    if _A + "pPr" in tags[1:] or _A + "endParaRPr" in tags[:-1]:
        return False
    look = _find(paragraph, _A + "r", _A + "rPr")  # with pPr the only format that the edit leaves where it is
    left = [kid for kid in look.kids if kid.tag == _A + "extLst"] if look else []
    if paragraph.kids and paragraph.kids[0].tag == _A + "pPr":
        left += [kid for kid in paragraph.kids[0].kids if kid.tag in (_A + "buBlip", _A + "extLst")]
    kept = {id(one) for one in left}
    while left:
        node = left.pop()
        if not _is_kept(node):
            return False
        left.extend(node.kids)
    todo = [paragraph]
    while todo:
        node = todo.pop()
        attrs, kids = _PLAIN[node.tag]
        if node is look:
            attrs |= {"bmk"}
        tags = [kid.tag for kid in node.kids if id(kid) not in kept]
        if node.ns or node.text and node.tag != _A + "t" or not attrs.issuperset(node.attrs) \
                or not kids.issuperset(tags) or node.tag == _A + "br" and len(tags) > 1 \
                or node.tag == _A + "r" and tags not in ([_A + "t"], [_A + "rPr", _A + "t"]):
            return False
        todo.extend(kid for kid in node.kids if id(kid) not in kept)
    return True


def _rewrite(paragraph: _Node, text: str) -> None:
    """Refuse to replace what is more than plain text: what becomes of the rest is not agreed."""
    if not paragraph.plain and not _is_plain(paragraph):
        raise _Stop(NO_TARGET)
    look = _find(paragraph, _A + "r", _A + "rPr")
    if paragraph.said is None or "\n" in text and look and ("bmk" in look.attrs or _find(look, _A + "extLst")):
        raise _Stop(NO_TARGET)  # words that are kept but not known, or a format that would be written again
    paragraph.plain = True  # and stays so, whatever is written
    _write(paragraph, text)


def _rewrite_body(body: _Node | None, text: str) -> None:
    lines = _paragraphs(body)
    if len(lines) != 1:
        raise _Stop(NO_TARGET)
    _rewrite(lines[0], text)


def _pick(items: list, number: int):
    if number > len(items):
        raise _Stop(NO_TARGET)
    return items[number - 1]


# --- the replay ---------------------------------------------------------------

_STEMS = {"title": "Title", "ctrTitle": "Title", "subTitle": "Subtitle", "hdr": "Header Placeholder", **{
    kind: stem + " Placeholder" for kind, stem in {
        "body": "Text", "obj": "Content", "chart": "Chart", "tbl": "Table", "pic": "Picture", "media": "Media",
        "dgm": "SmartArt", "clipArt": "ClipArt"}.items()}}


def _copied(layout: _Node | None) -> list[_Node]:
    """The placeholders of a layout that an added slide copies, if they are one title, one body and others."""
    slides = _all([layout] if layout else [], _P + "cSld")
    frames = _all(slides, _P + "spTree")
    if len(slides) != 1 or len(frames) != 1:
        raise _Stop(NO_LAYOUT)
    places = []
    for shape in frames[0].kids:
        marks = _all(shape.kids, _P + "nvPr")
        found = _all(marks, _P + "ph")
        if len(marks) > 1 or len(found) > 1:
            raise _Stop(NO_LAYOUT)  # which one counts is not agreed
        place = found[0] if found else None
        if place is None or place.attrs.get("type") in ("dt", "ftr", "sldNum"):
            continue
        if shape.tag != _P + "sp" or place.attrs.get("type", "obj") not in _STEMS:
            raise _Stop(NO_LAYOUT)
        _number(place.attrs.get("idx", "0"))  # the library writes the number that it reads
        places.append(place)
    kinds = [place.attrs.get("type", "obj") for place in places]
    if [sum(kind in some for kind in kinds) for some in (("title", "ctrTitle"), ("obj", "body"))] != [1, 1] \
            or len(places) > MAX_PLACES:
        raise _Stop(NO_LAYOUT)
    return places


def _new_shape(place: _Node, number: int, title: str, bullets: list[str]) -> _Node:
    """An empty copy of a placeholder of the layout, as the library makes and names it, with its text."""
    usual = {"type": "obj", "idx": "0", "orient": "horz", "sz": "full"}  # a usual value is not written
    attrs = {key: place.attrs[key] for key in usual if place.attrs.get(key, usual[key]) != usual[key]}
    kind = attrs.get("type", "obj")
    name = f"{'Vertical ' if attrs.get('orient') == 'vert' else ''}{_STEMS[kind]} {number}"
    shape = _Node(_P + "sp", {}, "", [
        _Node(_P + "nvSpPr", {}, "", [
            _Node(_P + "cNvPr", {"id": str(number + 1), "name": name}),
            _Node(_P + "cNvSpPr", {}, "", [_Node(_A + "spLocks", {"noGrp": "1"})]),
            _Node(_P + "nvPr", {}, "", [_Node(_P + "ph", attrs)])]),
        _Node(_P + "spPr", {})])
    if kind in ("title", "ctrTitle", "subTitle", "body", "obj"):
        lines = {"title": [title], "ctrTitle": [title], "subTitle": []}.get(kind, bullets)
        body = _Node(_P + "txBody", {}, "", [_Node(_A + "bodyPr", {}), _Node(_A + "lstStyle", {})])
        for line in lines:
            body.kids.append(_Node(_A + "p", {}))
            _write(body.kids[-1], line)
        if not lines:
            body.kids.append(_Node(_A + "p", {}))
        shape.kids.append(body)
    return shape


class _Replay:
    """The steps, done on the model of the original."""

    def __init__(self, deck: _Deck) -> None:
        self.deck = deck
        self.gone: set[str] = set()
        self.layout: tuple[str, list[_Node]] | None = None
        self.count = 0  # of added slides
        self.compared = 0  # letters, against MAX_COMPARED

    def _open(self, number: int) -> _Slide:
        """A slide with its places found, once."""
        slide = _pick(self.deck.slides, number)
        if slide.read:
            return slide
        slide.read = True
        slide.part.node = slide.part.tree()
        frame = _find(slide.part.node, _P + "sld", _P + "cSld", _P + "spTree")
        if frame is None:
            raise _Stop(NO_TARGET)
        for shape in frame.kids:
            if shape.tag == _P + "sp":
                if _place(shape) in ("title", "ctrTitle"):
                    slide.places.add(id(shape))
                elif _place(shape) in ("obj", "body"):
                    slide.places.update(id(one) for one in _paragraphs(_find(shape, _P + "txBody")))
            elif shape.tag == _P + "graphicFrame":
                table = _find(shape, _A + "graphic", _A + "graphicData", _A + "tbl")
                if table is not None:
                    slide.places.add(id(table))
        todo = frame.kids[::-1]
        while todo:
            node = todo.pop()
            if node.tag == _A + "p":
                node.said = _says(node)
                slide.texts.append(node)
                if node.said is None:
                    slide.unsure[_hints(node)] = None
                continue
            if node.tag == _P + "sp" and _place(node) in ("title", "ctrTitle"):
                slide.titles.append(node)
            elif node.tag == _A + "tbl":
                slide.tables.append(node)
            todo.extend(node.kids[::-1])
        return slide

    def set_title(self, step: dict) -> None:
        slide = self._open(step["slide"])
        if len(slide.titles) != 1 or id(slide.titles[0]) not in slide.places:
            raise _Stop(NO_TARGET)
        _rewrite_body(_find(slide.titles[0], _P + "txBody"), step["text"])

    def set_bullet(self, step: dict) -> None:
        slide = self._open(step["slide"])
        asked = _letters(step["bullet"])
        for sure, every, loose in slide.unsure:
            self.compared += len(sure) + len(asked) + len(every) + 1
            if self.compared > MAX_COMPARED:
                raise _Stop(NO_TARGET)
            if _within(sure, asked) and _within(asked, every, loose):
                raise _Stop(NO_TARGET)
        found = [one for one in slide.texts if one.said == step["bullet"]]
        if len(found) != 1:
            raise _Stop(NO_BULLET)
        if id(found[0]) not in slide.places:
            raise _Stop(NO_TARGET)
        _rewrite(found[0], step["text"])

    def set_cell(self, step: dict) -> None:
        slide = self._open(step["slide"])
        table = _pick(slide.tables, step["table"])
        if id(table) not in slide.places:
            raise _Stop(NO_TARGET)
        row = _pick([kid for kid in table.kids if kid.tag == _A + "tr"], step["row"])
        cell = _pick([kid for kid in row.kids if kid.tag == _A + "tc"], step["column"])
        if not (_off(cell.attrs.get("hMerge")) and _off(cell.attrs.get("vMerge"))) \
                or any(cell.attrs.get(key, "1") != "1" for key in ("gridSpan", "rowSpan")):
            raise _Stop(NO_TARGET)
        _rewrite_body(_find(cell, _A + "txBody"), step["text"])

    def _order(self) -> list[_Slide]:
        if self.deck.listed_twice:
            raise _Stop(SECTIONS)
        return self.deck.slides

    def delete_slide(self, step: dict) -> None:
        slides = self._order()
        slide = _pick(slides, step["slide"])
        if len(slides) == 1:
            raise _Stop(NO_TARGET)  # the editor leaves no deck empty
        slides.remove(slide)
        if not slide.added:
            self.gone.add(slide.part.name)
            del self.deck.main.links[slide.entry.attrs[_R + " id"]]

    def move_slide(self, step: dict) -> None:
        slides = self._order()
        _pick(slides, step["slide"])
        _pick(slides, step["to"])
        slides.insert(step["to"] - 1, slides.pop(step["slide"] - 1))

    def _listed(self, part: _Part, top: str, rows: str, row: str) -> list[_Part]:
        """The parts that a list of relationship ids in a part names, in its order, one as often as it is named."""
        found = _find(part.tree(), _P + top, _P + rows)
        ids = [one.attrs[_R + " id"] for one in (found.kids if found else ()) if one.tag == _P + row]
        return [self.deck.part(name) for name in (part.links[one][1] for one in ids)]

    def _content(self) -> tuple[str, list[_Node]]:
        """The layout of an added slide: its name and the placeholders to copy. It is the first of type "obj" or, if
        there is none, the first that will do."""
        spare = None
        number = 0
        rows: dict[str, list[_Part]] = {}  # of each master; one may be named twice, and is read once
        seen = set()  # masters may share a layout; it is read once
        for master in self._listed(self.deck.main, "presentation", "sldMasterIdLst", "sldMasterId"):
            if master.name not in rows:
                rows[master.name] = self._listed(master, "sldMaster", "sldLayoutIdLst", "sldLayoutId")
            for layout in rows[master.name]:
                number += 1
                if layout.name not in seen:
                    seen.add(layout.name)
                    root = layout.tree()
                    top = _find(root, _P + "sldLayout")
                    if top is not None and top.attrs.get("type") == "obj":
                        return self._chosen(layout.name, root, _copied(top))
                    if spare is None:
                        try:
                            spare = layout.name, root, _copied(top)
                        except (_Stop, _Odd):
                            pass  # it does not fit; the next one may
                if number == MAX_LAYOUTS:
                    raise _Stop(NO_LAYOUT)  # one of type "obj" may stand further on
        if spare is None:
            raise _Stop(NO_LAYOUT)
        return self._chosen(*spare)

    @staticmethod
    def _chosen(name: str, root: _Node, places: list[_Node]) -> tuple[str, list[_Node]]:
        """The name and the placeholders of the layout, if it has not too many, which no slide gets copies of."""
        number, todo = 0, [root]
        while todo:
            node = todo.pop()
            number += node.tag == _P + "ph"
            todo.extend(node.kids)
        if number > MAX_PLACEHOLDERS:
            raise _Stop(NO_LAYOUT)
        return name, places

    def add_slide(self, step: dict) -> None:
        slides = self._order()
        if step["after"] > len(slides):
            raise _Stop(NO_TARGET)
        self.layout = self.layout or self._content()
        layout, places = self.layout
        shapes = [_new_shape(place, n, step["title"], step["bullets"]) for n, place in enumerate(places, 1)]
        group = _Node(_P + "nvGrpSpPr", {}, "", [
            _Node(_P + "cNvPr", {"id": "1", "name": ""}), _Node(_P + "cNvGrpSpPr", {}), _Node(_P + "nvPr", {})])
        tree = _Node("#document", {}, "", [_Node(_P + "sld", {}, "", [
            _Node(_P + "cSld", {}, "", [_Node(_P + "spTree", {}, "", [group, _Node(_P + "grpSpPr", {}), *shapes])]),
            _Node(_P + "clrMapOvr", {}, "", [_Node(_A + "masterClrMapping", {})])])])
        self.count += 1
        part = _Part(f"#{self.count}", _SLIDE_TYPE, b"", {"rId1": (_R + "/slideLayout", layout)}, self.deck.left, tree)
        self.deck.parts[part.name] = part
        slides.insert(step["after"], _Slide(_Node(_P + "sldId", {}), part, added=True))


# --- the comparison -----------------------------------------------------------

_USUAL_NS = {("a", _A.strip()), ("p", _P.strip()), ("r", _R)}


def _fit(want: _Deck, mine: _Slide, its: _Slide) -> bool:
    """Give an added slide the two ids that the result chose, where they are free to choose."""
    number, link = its.entry.attrs["id"], its.entry.attrs[_R + " id"]
    if not 256 <= _number(number) < 2 ** 31 or link in want.ids:
        return False
    mine.entry.attrs = {"id": number, _R + " id": link}
    want.main.links[link] = (_R + "/slide", mine.part.name)
    its.part.node = its.part.tree()
    for top in its.part.node.kids:
        top.ns = tuple(one for one in top.ns if one not in _USUAL_NS)
    return True


def _agree(want: _Deck, got: _Deck, gone: set[str]) -> bool:
    """Walk both files along their relationships; each part must have one partner that is the same."""
    if len(want.slides) != len(got.slides):
        return False
    if want.list is None and got.list is not None:
        want.add_list()
    if want.list is not None:
        want.list.kids = [slide.entry for slide in want.slides]
    todo = [(want.root, got.root)]
    for mine, its in zip(want.slides, got.slides):
        if mine.added and not _fit(want, mine, its):
            return False
        todo.append((mine.part, its.part))
    pairs: dict[str, str] = {}
    back: dict[str, str] = {}
    while todo:
        a, b = todo.pop()
        if a.name in pairs or b.name in back:
            if pairs.get(a.name) != b.name:
                return False
            continue  # compared once, however many links lead to it
        pairs[a.name], back[b.name] = b.name, a.name
        if a.name in gone:
            raise _Stop(NO_TARGET)  # a slide that others still link to cannot be deleted cleanly
        if a.kind != b.kind or a.links.keys() != b.links.keys():
            return False
        if not a.links and _rels(b.name) in got.blobs and _rels(a.name) not in want.blobs:
            return False  # an empty one shows in no link
        if a.name != b.name and not (a.kind == _SLIDE_TYPE and re.fullmatch(r"ppt/slides/slide[0-9]+\.xml", b.name)):
            return False
        if a.node is not None or a.blob != b.blob:
            if a.node is None and a.kind not in _XML_KINDS or not _same(a.tree(), b.tree()):
                return False
        for key, (kind, target) in a.links.items():
            if kind != b.links[key][0]:
                return False
            todo.append((want.part(target), got.part(b.links[key][1])))
    parts = got.parts.values()
    known = _USUAL | want.kinds.items() | {("/" + part.name, part.kind) for part in parts} \
        | {("." + part.name.rpartition(".")[2], part.kind) for part in parts}
    return got.kinds.items() <= known and got.loose.items() <= want.loose.items()


def compare_decks(original: object, steps: object, result: object) -> str | Refused:
    """MATCH, MISMATCH, or Refused when it could not be checked. Never raises."""
    reason = BAD_STEPS
    try:
        plan = _plan(steps)
        reason = NO_ORIGINAL
        want = _Deck(original)
        replay = _Replay(want)
        for step in plan:
            getattr(replay, step["op"])(step)
        reason = NO_RESULT
        return MATCH if _agree(want, _Deck(result), replay.gone) else MISMATCH
    except _Stop as stop:
        return Refused(str(stop))
    except _Odd:
        return MISMATCH if reason == NO_RESULT else Refused(reason)
    except Exception:  # what cannot be read is not checked, never fine
        return Refused(reason)
