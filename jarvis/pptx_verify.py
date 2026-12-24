"""Compare an original .pptx, the edit steps and the result (slice PPTXVERIFY1).

``compare_decks(original, steps, result)`` takes the bytes of both files. It replays the steps on its own model of
the original and compares that with the result: slides, text, format, pictures, notes, layouts and every other part.
  MATCH      the result is the original with exactly these steps
  MISMATCH   a step is missing, or something else changed
  Refused    not checked; never to be read as "fine"
It never raises, opens no path, changes nothing and needs no PowerPoint library. Reasons carry no text of the file.

Steps are a list of plain dicts with exactly these keys. Positions start at 1; a slide number is the one at the
moment of the step, so after the steps before it:
  {"op": "title", "slide": 2, "text": "..."}
  {"op": "bullet", "slide": 2, "bullet": 1, "text": "..."}   never an empty text, so the numbers do not shift
  {"op": "cell", "slide": 2, "table": 1, "row": 1, "col": 2, "text": "..."}
  {"op": "add", "after": 2, "title": "...", "bullets": ["..."]}   after 0 is the front
  {"op": "delete", "slide": 2}
  {"op": "move", "slide": 2, "to": 1}   "to" is its number afterwards
A bullet is a paragraph with text in any shape but the title, date, footer, header and slide number, in the order of
the file, groups included, hidden shapes not. A table is counted apart from the bullets. "\\n" is a line break.

New text takes the format of the first run it replaces, or else the end format of the paragraph; in a title or cell
the first paragraph stays and the others go. An added slide uses a layout of the original, fills its title and one
text placeholder, a paragraph per bullet, and holds nothing else. Part names and ids of relationships to slides may
change, since the library that saves the file numbers them anew.
"""
from __future__ import annotations

import io
import posixpath
import zipfile
from dataclasses import dataclass, field
from xml.parsers import expat

from jarvis import office_zip

MATCH = "match"
MISMATCH = "mismatch"

MAX_STEPS = 200
MAX_TEXT = 20_000     # characters of one text
MAX_BULLETS = 200     # of one added slide
MAX_NAMESPACE = 500   # characters of one namespace; it is copied into every name
MAX_MEANING = 1_000_000  # characters of all resolved prefixes of one part

BAD_STEPS = "bad_input:steps"
NO_ORIGINAL = "unverifiable:original"
NO_RESULT = "unverifiable:result"
NO_TARGET = "unverifiable:target"            # the place is not there, or holds more than plain text
SPLIT_TEXT = "unverifiable:split_text"       # a comment or element inside a text: readers disagree on it
BAD_NAMESPACE = "unverifiable:namespace"
SECTIONS = "unverifiable:sections"           # sections or custom shows list the slides a second time

_A = "http://schemas.openxmlformats.org/drawingml/2006/main "
_P = "http://schemas.openxmlformats.org/presentationml/2006/main "
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006 "
_SLIDE_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
_BLANK = " \t\r\n"    # white space of XML; a no-break space is text

_KEYS: dict[str, dict[str, type]] = {
    "title": {"slide": int, "text": str},
    "bullet": {"slide": int, "bullet": int, "text": str},
    "cell": {"slide": int, "table": int, "row": int, "col": int, "text": str},
    "add": {"after": int, "title": str, "bullets": list},
    "delete": {"slide": int},
    "move": {"slide": int, "to": int},
}


@dataclass(frozen=True)
class Refused:
    """Why nothing was checked: a closed code."""

    reason: str


class _Stop(Exception):
    """A refusal on its way out; never leaves this module."""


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
            copy[key] = value
        shown = copy["bullets"] if copy["op"] == "add" else [copy["text"]] if copy["op"] == "bullet" else []
        if not all(one.strip() for one in shown):
            raise _Stop(BAD_STEPS)
        out.append(copy)
    return out


# --- the XML ------------------------------------------------------------------

_KEEP = {"http://www.w3.org/XML/1998/namespace space": "preserve"}  # white space is always compared


class _Node:
    """One element. The runs of a paragraph become "#run" and "#break" nodes whose only child
    is the "#format". No element of a file can have such a name."""

    __slots__ = ("tag", "attrs", "text", "kids", "first")

    def __init__(self, tag: str, attrs: dict[str, str], text: str = "", kids: list[_Node] | None = None) -> None:
        self.tag, self.attrs, self.text = tag, attrs, text
        self.kids: list[_Node] = [] if kids is None else kids
        self.first: _Node | None = None  # of a paragraph: the format of its first run with text, else of its first run


def _same(one: _Node, two: _Node) -> bool:
    todo = [(one, two)]
    while todo:
        a, b = todo.pop()
        if a.tag != b.tag or a.attrs != b.attrs or a.text != b.text or len(a.kids) != len(b.kids):
            return False
        todo.extend(zip(a.kids, b.kids))
    return True


def _find(node: _Node | None, *tags: str) -> _Node | None:
    for tag in tags:
        node = None if node is None else next((kid for kid in node.kids if kid.tag == tag), None)
    return node


def _format(node: _Node | None) -> _Node:
    return _Node("#format", {}) if node is None else _Node("#format", node.attrs, node.text, node.kids)


def _join_runs(paragraph: _Node) -> None:
    """How a text is cut into runs of one format says nothing, so such runs become one.

    Only a run or a line break of the plain form is taken; any other stays as it is and is compared whole."""
    spare: _Node | None = None  # the format of the first run, text or none
    kids: list[_Node] = []
    texts: list[list[str]] = [[]]  # of the run that is last in kids
    for kid in paragraph.kids:
        names = [one.tag for one in kid.kids]
        if kid.tag == _A + "r" and not kid.attrs and not kid.text and names in ([_A + "t"], [_A + "rPr", _A + "t"]) \
                and kid.kids[-1].attrs in ({}, _KEEP):
            look = _format(_find(kid, _A + "rPr"))
            spare = spare or look
            text = kid.kids[-1].text
            if not text:
                continue
            paragraph.first = paragraph.first or look
            if kids and kids[-1].tag == "#run" and _same(kids[-1].kids[0], look):
                texts[-1].append(text)
                continue
            texts.append([text])
            kid = _Node("#run", {}, "", [look])
        elif kid.tag == _A + "br" and not kid.attrs and not kid.text and names in ([], [_A + "rPr"]):
            kid = _Node("#break", {}, "", [_format(_find(kid, _A + "rPr"))])
        kids.append(kid)
    for kid, pieces in zip((kid for kid in kids if kid.tag == "#run"), texts[1:]):
        kid.attrs["text"] = "".join(pieces)
    paragraph.kids = kids
    paragraph.first = paragraph.first or spare


class _Reader:
    """One XML part as nodes. Comments and instructions are nodes too, so an added one is a change."""

    def __init__(self, blob: bytes) -> None:
        self.top = _Node("#document", {})
        self.path = [self.top]
        self.chars: list[list[str]] = [[]]
        self.names: dict[str | None, list[str]] = {}
        self.room = MAX_MEANING
        parser = expat.ParserCreate(namespace_separator=" ")
        parser.buffer_text = True
        parser.StartNamespaceDeclHandler = self.scope
        parser.EndNamespaceDeclHandler = lambda prefix: self.names[prefix].pop()
        parser.StartElementHandler = self.start
        parser.EndElementHandler = self.end
        parser.CharacterDataHandler = lambda data: self.chars[-1].append(data)
        parser.CommentHandler = lambda data: self.add(_Node("#comment", {}, data))
        parser.ProcessingInstructionHandler = lambda target, data: self.add(_Node("#instruction", {}, f"{target} {data}"))
        parser.Parse(blob, True)

    def add(self, node: _Node) -> None:
        self.path[-1].kids.append(node)
        self.chars[-1].append("\0")  # where the child stood; XML has no such character

    def scope(self, prefix: str | None, uri: str | None) -> None:
        uri = uri or ""  # xmlns="" takes the default namespace away; no prefix can be taken away
        if len(uri) > MAX_NAMESPACE:
            raise _Stop(BAD_NAMESPACE)
        self.names.setdefault(prefix, []).append(uri)

    def meaning(self, value: str) -> str:
        """Prefixes in a value say nothing without the namespaces they stand for."""
        out = []
        for word in value.split():
            prefix, colon, rest = word.partition(":")
            scope = self.names.get(prefix)
            if not scope:
                raise _Stop(BAD_NAMESPACE)
            out.append(scope[-1] + colon + rest)
            self.room -= len(out[-1])
            if self.room < 0:
                raise _Stop(BAD_NAMESPACE)
        return "\n".join(out)

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        for key in attrs:
            if key.startswith(_MC) or (key == "Requires" and tag == _MC + "Choice"):
                attrs[key] = self.meaning(attrs[key])
            elif key == "http://www.w3.org/2001/XMLSchema-instance type" and ":" in attrs[key]:
                attrs[key] = self.meaning(attrs[key])
        node = _Node(tag, attrs)
        self.add(node)
        self.path.append(node)
        self.chars.append([])

    def end(self, tag: str) -> None:
        node, text = self.path.pop(), "".join(self.chars.pop())
        if tag == _A + "t" and node.kids:
            raise _Stop(SPLIT_TEXT)
        if text.strip(_BLANK + "\0") or tag.endswith((" t", " text")):
            node.text = text
        if tag == _A + "p":
            _join_runs(node)


# --- the package --------------------------------------------------------------

@dataclass
class _Part:
    name: str
    kind: str
    blob: bytes
    links: dict[str, tuple[str, str]]    # relationship id: type (and spot), name of the target
    node: _Node | None = None            # set where the model differs from the blob

    def tree(self) -> _Node:
        return self.node or _Reader(self.blob).top

    def is_xml(self) -> bool:
        return self.name.endswith(".xml") or self.kind.partition(";")[0].rstrip().endswith("xml")


@dataclass
class _Slide:
    entry: _Node                          # its row in the slide list, without the relationship id
    part: _Part | None                    # None for an added slide
    said: tuple[str, list[str]] = ("", [])
    title: _Node | None = None            # the first title with text, else the first
    titled: bool = False                  # whether that title has text
    bullets: list[_Node] = field(default_factory=list)
    tables: list[list[list[_Node]]] = field(default_factory=list)
    read: bool = False


class _Deck:
    """A .pptx as parts, tied by relationships, with the slide list taken out of the presentation part."""

    def __init__(self, raw: object) -> None:
        if type(office_zip.check(raw, "deck.pptx")) is not str:
            raise ValueError  # the caller knows which file it is
        with zipfile.ZipFile(io.BytesIO(raw)) as box:  # type: ignore[arg-type]
            self.blobs = {name.casefold(): box.read(name) for name in box.namelist()}
        types = _Reader(self.blobs["[content_types].xml"]).top.kids[0]
        self.kinds = {(row.attrs.get("PartName") or "." + row.attrs.get("Extension", "")).casefold():
                      row.attrs["ContentType"] for row in types.kids if "ContentType" in row.attrs}
        self.parts: dict[str, _Part] = {}
        self.root = _Part("", "", b"", self._links(""))
        main = next(target for kind, target in self.root.links.values() if kind == _R + "/officeDocument")
        self.main = self.part(main)
        self.loose = self._loose()
        self._take_slides()

    def _links(self, name: str) -> dict[str, tuple[str, str]]:
        folder, base = posixpath.split(name)
        blob = self.blobs.get(posixpath.join(folder, "_rels", base + ".rels"))
        if blob is None:
            return {}
        rows = [row for row in _Reader(blob).top.kids[0].kids if "Id" in row.attrs]
        links = {}
        for row in rows:
            path, _, spot = row.attrs["Target"].partition("#")
            path = posixpath.normpath(posixpath.join("/", folder, path))[1:].casefold()
            links[row.attrs["Id"]] = (row.attrs["Type"] + (spot and "#" + spot), path)
        if len(links) != len(rows):
            raise ValueError  # one id, two meanings
        return links

    def part(self, name: str) -> _Part:
        if name not in self.parts:
            kind = self.kinds.get("/" + name) or self.kinds.get("." + name.rpartition(".")[2], "")
            self.parts[name] = _Part(name, kind, self.blobs[name], self._links(name))
        return self.parts[name]

    def _loose(self) -> dict[str, bytes]:
        """The members that no relationship leads to."""
        seen = {"[content_types].xml", "_rels/.rels"}
        todo = [target for _, target in self.root.links.values()]
        while todo:
            name = todo.pop()
            if name not in seen:
                folder, base = posixpath.split(name)
                seen |= {name, posixpath.join(folder, "_rels", base + ".rels")}
                todo.extend(target for _, target in self.part(name).links.values())
        return {name: blob for name, blob in self.blobs.items() if name not in seen}

    def _take_slides(self) -> None:
        top = self.main.node = self.main.tree()
        show = next(kid for kid in top.kids if kid.tag == _P + "presentation")
        self.listed_twice = False
        todo = list(show.kids)
        while todo:
            node = todo.pop()
            self.listed_twice |= node.tag.endswith((" sectionLst", " custShowLst"))
            todo.extend(node.kids)
        rows = _find(show, _P + "sldIdLst")
        self.at = None if rows is None else show.kids.index(rows)
        self.slides: list[_Slide] = []
        if rows is None:
            return
        if rows.attrs or rows.text:
            raise ValueError  # the list itself is not compared
        del show.kids[show.kids.index(rows)]
        for row in rows.kids:
            if row.tag != _P + "sldId":
                raise ValueError
            kind, name = self.main.links.pop(row.attrs.pop(_R + " id"))  # a slide listed twice fails here
            if kind != _R + "/slide":
                raise ValueError  # the link is taken out here, so nothing later compares its type
            self.slides.append(_Slide(row, self.part(name)))
        ids = {slide.entry.attrs["id"] for slide in self.slides}
        names = {slide.part.name for slide in self.slides if slide.part}
        if len(ids) != len(self.slides) or len(names) != len(self.slides):
            raise ValueError


# --- the replay ---------------------------------------------------------------

def _off(value: str | None) -> bool:
    return value in (None, "0", "false")


def _place(shape: _Node) -> tuple[str, str] | None:
    """Type and number of the placeholder that a shape is, if it is one."""
    node = _find(shape, _P + "nvSpPr", _P + "nvPr", _P + "ph")
    return None if node is None else (node.attrs.get("type", "obj"), node.attrs.get("idx", "0"))


def _says(paragraph: _Node) -> str:
    out = []
    for kid in paragraph.kids:
        if kid.tag == "#run":
            out.append(kid.attrs["text"])
        elif kid.tag == "#break":
            out.append("\n")
        elif kid.tag in (_A + "fld", _A + "r"):  # a run that was not joined still has a number as a bullet
            out.extend(one.text for one in kid.kids if one.tag == _A + "t")
    return "".join(out)


def _paragraphs(body: _Node) -> list[_Node]:
    return [kid for kid in body.kids if kid.tag == _A + "p"]


def _write(paragraph: _Node, text: str) -> None:
    before = [kid for kid in paragraph.kids if kid.tag == _A + "pPr"]
    after = [kid for kid in paragraph.kids if kid.tag == _A + "endParaRPr"]
    look = paragraph.first or _format(after[0] if after else None)
    lines = []
    for line in text.split("\n"):
        lines += [_Node("#break", {}, "", [look])] + ([_Node("#run", {"text": line}, "", [look])] if line else [])
    paragraph.kids = before + lines[1:] + after


def _plain(paragraphs: list[_Node]) -> None:
    """Refuse to replace a field, a formula or a comment: what becomes of it is not agreed."""
    for paragraph in paragraphs:
        if any(kid.tag not in ("#run", "#break", _A + "pPr", _A + "endParaRPr") for kid in paragraph.kids):
            raise _Stop(NO_TARGET)


def _write_body(body: _Node, text: str) -> None:
    old = _paragraphs(body)
    if not old:
        raise _Stop(NO_TARGET)
    _plain(old)
    _write(old[0], text)
    body.kids = [kid for kid in body.kids if kid.tag != _A + "p" or kid is old[0]]


def _pick(items: list, number: int):
    if number > len(items):
        raise _Stop(NO_TARGET)
    return items[number - 1]


class _Replay:
    """The steps, done on the model of the original."""

    def __init__(self, deck: _Deck) -> None:
        self.deck = deck
        self.gone: set[str] = set()

    def _open(self, number: int) -> _Slide:
        """A slide of the original with its places found, once."""
        slide = _pick(self.deck.slides, number)
        if slide.part is None:
            raise _Stop(NO_TARGET)  # the add step itself says what stands there
        if not slide.read:
            slide.read = True
            slide.part.node = slide.part.tree()
            shapes = _find(slide.part.node, _P + "sld", _P + "cSld", _P + "spTree")
            todo = [] if shapes is None else shapes.kids[::-1]
            while todo:
                shape = todo.pop()
                if any(not _off(kid.attrs.get("hidden")) for one in shape.kids[:1] for kid in one.kids
                       if kid.tag == _P + "cNvPr"):
                    continue
                if shape.tag == _P + "grpSp":
                    todo.extend(shape.kids[::-1])
                elif shape.tag == _P + "graphicFrame":
                    table = _find(shape, _A + "graphic", _A + "graphicData", _A + "tbl")
                    if table is not None:
                        slide.tables.append([[cell for cell in row.kids if cell.tag == _A + "tc"]
                                             for row in table.kids if row.tag == _A + "tr"])
                elif shape.tag == _P + "sp":
                    self._shape(slide, shape)
        return slide

    @staticmethod
    def _shape(slide: _Slide, shape: _Node) -> None:
        kind = (_place(shape) or ("", ""))[0]
        body = _find(shape, _P + "txBody")
        if body is None or kind in ("dt", "ftr", "hdr", "sldNum"):
            return
        said = [one for one in _paragraphs(body) if _says(one).strip()]
        if kind in ("title", "ctrTitle") and not slide.titled:
            if said or slide.title is None:
                slide.title, slide.titled = body, bool(said)
        else:
            slide.bullets.extend(said)

    def title(self, step: dict) -> None:
        body = self._open(step["slide"]).title
        if body is None:
            raise _Stop(NO_TARGET)
        _write_body(body, step["text"])

    def bullet(self, step: dict) -> None:
        paragraph = _pick(self._open(step["slide"]).bullets, step["bullet"])
        _plain([paragraph])
        _write(paragraph, step["text"])

    def cell(self, step: dict) -> None:
        cell = _pick(_pick(_pick(self._open(step["slide"]).tables, step["table"]), step["row"]), step["col"])
        body = _find(cell, _A + "txBody")
        if body is None or not (_off(cell.attrs.get("hMerge")) and _off(cell.attrs.get("vMerge"))):
            raise _Stop(NO_TARGET)
        _write_body(body, step["text"])

    def _order(self) -> list[_Slide]:
        if self.deck.listed_twice:
            raise _Stop(SECTIONS)
        return self.deck.slides

    def add(self, step: dict) -> None:
        slides = self._order()
        if step["after"] > len(slides):
            raise _Stop(NO_TARGET)
        slides.insert(step["after"], _Slide(_Node(_P + "sldId", {}), None, (step["title"], step["bullets"])))

    def delete(self, step: dict) -> None:
        slide = _pick(self._order(), step["slide"])
        self.deck.slides.remove(slide)
        if slide.part is not None:
            self.gone.add(slide.part.name)

    def move(self, step: dict) -> None:
        slides = self._order()
        slide = _pick(slides, step["slide"])
        _pick(slides, step["to"])
        slides.remove(slide)
        slides.insert(step["to"] - 1, slide)


# --- the comparison -----------------------------------------------------------

def _tags(space: str, names: str) -> frozenset[str]:
    return frozenset(space + name for name in names.split())


# All that an added slide may hold: element, its children, its attributes. What is not here could show something.
_LOOK = (frozenset[str](), frozenset({"lang", "altLang", "dirty"}))
_NEW: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "#document": (_tags(_P, "sld"), frozenset()),
    _P + "sld": (_tags(_P, "cSld clrMapOvr"), frozenset()),
    _P + "cSld": (_tags(_P, "spTree"), frozenset()),
    _P + "spTree": (_tags(_P, "nvGrpSpPr grpSpPr sp"), frozenset()),
    _P + "nvGrpSpPr": (_tags(_P, "cNvPr cNvGrpSpPr nvPr"), frozenset()),
    _P + "nvSpPr": (_tags(_P, "cNvPr cNvSpPr nvPr"), frozenset()),
    _P + "cNvPr": (frozenset(), frozenset({"id", "name"})),
    _P + "cNvGrpSpPr": (frozenset(), frozenset()),
    _P + "cNvSpPr": (_tags(_A, "spLocks"), frozenset()),
    _A + "spLocks": (frozenset(), frozenset({"noGrp"})),
    _P + "nvPr": (_tags(_P, "ph"), frozenset()),
    _P + "ph": (frozenset(), frozenset({"type", "idx", "sz", "orient"})),
    _P + "grpSpPr": (frozenset(), frozenset()),
    _P + "spPr": (frozenset(), frozenset()),
    _P + "sp": (_tags(_P, "nvSpPr spPr txBody"), frozenset()),
    _P + "txBody": (_tags(_A, "bodyPr lstStyle p"), frozenset()),
    _A + "bodyPr": (frozenset(), frozenset()),
    _A + "lstStyle": (frozenset(), frozenset()),
    _A + "p": (_tags(_A, "pPr endParaRPr") | {"#run", "#break"}, frozenset()),
    _A + "pPr": (frozenset(), frozenset()),
    _A + "endParaRPr": _LOOK,
    "#format": _LOOK,
    "#run": (frozenset({"#format"}), frozenset({"text"})),
    "#break": (frozenset({"#format"}), frozenset()),
    _P + "clrMapOvr": (_tags(_A, "masterClrMapping"), frozenset()),
    _A + "masterClrMapping": (frozenset(), frozenset()),
}


def _is_new(said: tuple[str, list[str]], part: _Part, layout: _Part) -> bool:
    """Whether the part is a slide on this layout that says just this."""
    top = part.tree()
    todo = [top]
    while todo:
        node = todo.pop()
        kids, attrs = _NEW[node.tag]
        if node.text or not node.attrs.keys() <= attrs or not all(kid.tag in kids for kid in node.kids):
            return False
        todo.extend(node.kids)
    layout.node = layout.tree()  # kept: many added slides can share one layout
    frame = _find(layout.node, _P + "sldLayout", _P + "cSld", _P + "spTree")
    places = {_place(shape) for shape in (frame.kids if frame else ()) if shape.tag == _P + "sp"}
    titles, bodies = [], []
    tree = _find(top, _P + "sld", _P + "cSld", _P + "spTree")
    for shape in tree.kids if tree else ():
        if shape.tag != _P + "sp":
            continue
        place = _place(shape)
        if place is None or place not in places:
            return False  # without a place in the layout it has no size
        body = _find(shape, _P + "txBody")
        lines = [] if body is None else [_says(one) for one in _paragraphs(body)]
        if not any(lines):
            continue
        if place[0] in ("title", "ctrTitle"):
            titles.append(lines)
        elif place[0] in ("obj", "body", "subTitle"):
            bodies.append(lines)
        else:
            return False
    title, bullets = said
    return titles == ([[title]] if title else []) and bodies == ([bullets] if bullets else [])


def _agree(want: _Deck, got: _Deck, gone: set[str]) -> bool:
    """Walk both files along their relationships; each part must have one partner that says the same."""
    if len(want.slides) != len(got.slides) or (want.at is not None and want.at != got.at):
        return False
    todo = [(want.root, got.root)]
    added: list[tuple[tuple[str, list[str]], _Part]] = []
    for mine, its in zip(want.slides, got.slides):
        assert its.part is not None  # a deck that was read has no added slide
        if mine.part is None:
            number = its.entry.attrs.pop("id")
            if not number.isdecimal() or not 256 <= int(number) < 2 ** 31:
                return False
            added.append((mine.said, its.part))
        else:
            todo.append((mine.part, its.part))
        if not _same(mine.entry, its.entry):
            return False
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
        if a.node is not None or a.blob != b.blob:
            if not (a.is_xml() and b.is_xml()) or not _same(a.tree(), b.tree()):
                return False
        for key, (kind, target) in a.links.items():
            if kind != b.links[key][0]:
                return False
            todo.append((want.part(target), got.part(b.links[key][1])))
    for said, part in added:
        links = list(part.links.values())
        if part.name in back or part.kind != _SLIDE_TYPE or len(links) != 1 or links[0][0] != _R + "/slideLayout":
            return False
        if links[0][1] not in back or not _is_new(said, part, want.part(back[links[0][1]])):
            return False
    return got.loose.items() <= want.loose.items()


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
    except Exception:  # what cannot be read is not checked, never fine
        return Refused(reason)
