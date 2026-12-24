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

Text is replaced only in a paragraph of plain runs and breaks; what their formats may hold is a closed list (_PLAIN).
A link, a field, a picture or anything unknown in it, at any depth, is refused: its loss would not be seen.
New text takes the format of the first run it replaces, or else the end format of the paragraph. An added slide has
the first layout of type "obj", with an empty copy of its placeholders (date, footer and number left out), and the
title and the bullets, a paragraph each, in them. Text steps on it are followed like on any other.

Everything in a part is compared, known or not. Only this may differ:
  - part names of slides, and the numbers of relationships to slides
  - on an added slide the ids of shapes, the number in a placeholder name of the usual form, the slide id and the
    number of the relationship to the layout
  - how a text is cut into runs of one format; a missing or an empty a:rPr; xml:space on a text
  - the order of attributes, namespace prefixes, white space between elements
  - content type rows: all of the result must be the original's, a usual default, or name a part that is there
"""
from __future__ import annotations

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from xml.parsers import expat

from jarvis import office_zip

MATCH = "match"
MISMATCH = "mismatch"

MAX_STEPS = 200
MAX_TEXT = 20_000     # characters of one text
MAX_BULLETS = 100     # of one added slide
MAX_NAMESPACE = 500   # characters of one namespace; it is copied into every name
MAX_MEANING = 1_000_000  # characters of all resolved prefixes of one part

BAD_STEPS = "bad_input:steps"
NO_ORIGINAL = "unverifiable:original"
NO_RESULT = "unverifiable:result"
NO_TARGET = "unverifiable:target"            # the place is not there, or holds more than plain text
NO_BULLET = "unverifiable:bullet"            # the old text stands nowhere on the slide, or more than once
NO_LAYOUT = "unverifiable:layout"            # no layout from which the added slide can be foretold
SPLIT_TEXT = "unverifiable:split_text"       # a comment or element inside a text: readers disagree on it
BAD_NAMESPACE = "unverifiable:namespace"
SECTIONS = "unverifiable:sections"           # sections or custom shows list the slides a second time

_A = "http://schemas.openxmlformats.org/drawingml/2006/main "
_P = "http://schemas.openxmlformats.org/presentationml/2006/main "
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006 "
_SLIDE_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
_USUAL = {(".rels", "application/vnd.openxmlformats-package.relationships+xml"), (".xml", "application/xml")}
_BLANK = " \t\r\n"    # white space of XML; a no-break space is text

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
            if value in ("", None) and step["op"] != "set_cell" or kind is list and "" in value:
                raise _Stop(BAD_STEPS)
            copy[key] = value
        out.append(copy)
    return out


# --- the XML ------------------------------------------------------------------

_KEEP = {"http://www.w3.org/XML/1998/namespace space": "preserve"}  # white space is always compared


class _Node:
    """One element. The runs of a paragraph become "#run" and "#break" nodes whose only child
    is the "#format". No element of a file can have such a name."""

    __slots__ = ("tag", "attrs", "text", "kids", "first", "said", "plain")

    def __init__(self, tag: str, attrs: dict[str, str], text: str = "", kids: list[_Node] | None = None) -> None:
        self.tag, self.attrs, self.text = tag, attrs, text
        self.kids: list[_Node] = [] if kids is None else kids
        self.first: _Node | None = None  # of a paragraph: the format of its first run, with text or without
        self.said: str | None = None     # of a paragraph on an opened slide: its words
        self.plain = False               # of a paragraph: found to hold nothing but plain text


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

    Only a run or a line break of the plain form is taken; any other stays as it is and is compared whole. A run
    without text is a run: its format is compared like any other."""
    if paragraph.text:
        return  # loose text between the runs
    kids: list[_Node] = []
    texts: list[list[str]] = [[]]  # of the run that is last in kids
    for kid in paragraph.kids:
        names = [one.tag for one in kid.kids]
        if kid.tag == _A + "r" and not kid.attrs and not kid.text and names in ([_A + "t"], [_A + "rPr", _A + "t"]) \
                and kid.kids[-1].attrs in ({}, _KEEP):
            look = _format(_find(kid, _A + "rPr"))
            text = kid.kids[-1].text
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
        parser.ProcessingInstructionHandler = lambda target, data: self.add(
            _Node("#instruction", {}, f"{target} {data}"))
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
        if text.strip(_BLANK + "\0") or tag == _A + "t" or (text and not node.kids):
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
    part: _Part
    added: bool = False
    read: bool = False                    # the rest is filled when a text step comes
    titles: list[_Node] = field(default_factory=list)   # title shapes, at any depth
    texts: list[_Node] = field(default_factory=list)    # paragraphs, at any depth
    tables: list[_Node] = field(default_factory=list)   # tables, at any depth
    places: set[int] = field(default_factory=set)       # id() of those of the three that a step may write


class _Deck:
    """A .pptx as parts, tied by relationships, with the slide list taken out of the presentation part."""

    def __init__(self, raw: object) -> None:
        if type(office_zip.check(raw, "deck.pptx")) is not str:
            raise ValueError  # the caller knows which file it is
        with zipfile.ZipFile(io.BytesIO(raw)) as box:  # type: ignore[arg-type]
            self.blobs = {name.casefold(): box.read(name) for name in box.namelist()}
        self.kinds: dict[str, str] = {}
        for row in self._rows(self.blobs["[content_types].xml"]):
            name = (row.attrs.get("PartName") or "." + row.attrs["Extension"]).casefold()
            if name in self.kinds:
                raise ValueError  # one name, two meanings
            self.kinds[name] = row.attrs["ContentType"]
        self.parts: dict[str, _Part] = {}
        self.root = _Part("", "", b"", self._links(""))
        main = next(target for kind, target in self.root.links.values() if kind == _R + "/officeDocument")
        self.main = self.part(main)
        self.loose = self._loose()
        self._take_slides()

    @staticmethod
    def _rows(blob: bytes) -> list[_Node]:
        """The rows of a manifest. Nothing compares what stands beside them, so there may be nothing."""
        [top] = _Reader(blob).top.kids
        if top.attrs or top.text.strip() or any(row.kids or row.text.strip() for row in top.kids):
            raise ValueError
        return top.kids

    def _links(self, name: str) -> dict[str, tuple[str, str]]:
        folder, base = posixpath.split(name)
        blob = self.blobs.get(posixpath.join(folder, "_rels", base + ".rels"))
        if blob is None:
            return {}
        rows = self._rows(blob)
        links = {}
        for row in rows:  # the check of the zip has refused every link out of the file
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
        self.slides: list[_Slide] = []
        self.at = None if rows is None else show.kids.index(rows)
        before = [_P + name for name in ("sldMasterIdLst", "notesMasterIdLst", "handoutMasterIdLst")]
        # where the list of a deck without one goes
        self.free = max((n + 1 for n, kid in enumerate(show.kids) if kid.tag in before), default=0)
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
        names = {slide.part.name for slide in self.slides}
        if len(ids) != len(self.slides) or len(names) != len(self.slides):
            raise ValueError


# --- texts --------------------------------------------------------------------

def _off(value: str | None) -> bool:
    return value in (None, "0", "false")


def _place(shape: _Node) -> str | None:
    """The type of the placeholder that a shape is, if it is one."""
    node = _find(shape, _P + "nvSpPr", _P + "nvPr", _P + "ph")
    return None if node is None else node.attrs.get("type", "obj")


def _says(paragraph: _Node) -> str:
    """All words in it, whatever holds them, in the order of the file. Comments are no words."""
    out: list[str] = []
    todo: list[_Node | str] = [paragraph]
    while todo:
        node = todo.pop()
        if isinstance(node, str):
            out.append(node)
            continue
        if node.tag in ("#comment", "#instruction"):
            continue
        if node.tag == _A + "p" and node is not paragraph:
            raise _Stop(NO_TARGET)  # a text in a text
        if node.tag == "#run":
            todo += [node.attrs["text"], *node.kids]  # the format comes first
            continue
        if node.tag in ("#break", _A + "br"):
            out.append("\n")
        pieces = node.text.split("\0") if node.text else [""] * (len(node.kids) + 1)
        line: list[_Node | str] = [pieces[0]]
        for kid, piece in zip(node.kids, pieces[1:]):
            line += [kid, piece]
        todo.extend(one for one in reversed(line)
                    if not isinstance(one, str) or one.strip(_BLANK) or node.tag == _A + "t")
    return "".join(out)


def _paragraphs(body: _Node | None) -> list[_Node]:
    return [] if body is None else [kid for kid in body.kids if kid.tag == _A + "p"]


def _write(paragraph: _Node, text: str) -> None:
    """A run per line, an empty one too, and a break between two."""
    before = [kid for kid in paragraph.kids if kid.tag == _A + "pPr"]
    after = [kid for kid in paragraph.kids if kid.tag == _A + "endParaRPr"]
    look = paragraph.first or _format(after[0] if after else None)
    lines = []
    for line in text.split("\n"):
        lines += [_Node("#break", {}, "", [look]), _Node("#run", {"text": line}, "", [look])]
    paragraph.kids = before + lines[1:] + after
    paragraph.first, paragraph.said = look, text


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
# something else (a link, a picture, an extension) is left out on purpose.
_PLAIN: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    name: (frozenset(attrs.split()), frozenset(_A + kid for kid in kids.split())) for names, (attrs, kids) in {
        "#format endParaRPr defRPr": _LETTERS,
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
    }.items() for name in (one if one[0] == "#" else _A + one for one in names.split())}


def _is_plain(paragraph: _Node) -> bool:
    tags = [kid.tag for kid in paragraph.kids]
    if paragraph.attrs or paragraph.text or not set(tags) <= {"#run", "#break", _A + "pPr", _A + "endParaRPr"} \
            or _A + "pPr" in tags[1:] or _A + "endParaRPr" in tags[:-1]:
        return False
    # a "#run" and a "#break" are of the plain form themselves; their one child is the format
    todo = [one for kid in paragraph.kids for one in (kid.kids if kid.tag[0] == "#" else [kid])]
    while todo:
        node = todo.pop()
        attrs, kids = _PLAIN[node.tag]
        if node.text or not attrs.issuperset(node.attrs) or any(kid.tag not in kids for kid in node.kids):
            return False
        todo.extend(node.kids)
    return True


def _rewrite(paragraph: _Node, text: str) -> None:
    """Refuse to replace what is more than plain text: what becomes of the rest is not agreed."""
    if not paragraph.plain and not _is_plain(paragraph):
        raise _Stop(NO_TARGET)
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

def _new_shape(place: _Node, title: str, bullets: list[str]) -> _Node:
    """An empty copy of a placeholder of the layout, as the library makes it, with its text."""
    usual = {"type": "obj", "idx": "0", "orient": "horz", "sz": "full"}  # a usual value is not written
    attrs = {key: place.attrs[key] for key in usual if place.attrs.get(key, usual[key]) != usual[key]}
    kind = attrs.get("type", "obj")
    shape = _Node(_P + "sp", {}, "", [
        _Node(_P + "nvSpPr", {}, "", [
            _Node(_P + "cNvPr", {"#numbered": ""}),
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
        self.layout: _Part | None = None
        self.count = 0  # of added slides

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
        del slides[step["slide"] - 1]
        if not slide.added:
            self.gone.add(slide.part.name)

    def move_slide(self, step: dict) -> None:
        slides = self._order()
        _pick(slides, step["slide"])
        _pick(slides, step["to"])
        slides.insert(step["to"] - 1, slides.pop(step["slide"] - 1))

    def _listed(self, part: _Part, top: str, rows: str, row: str) -> list[_Part]:
        """The parts that a list of relationship ids in a part names, in its order, each once."""
        part.node = part.tree()
        found = _find(part.node, _P + top, _P + rows)
        ids = [one.attrs[_R + " id"] for one in (found.kids if found else ()) if one.tag == _P + row]
        return [self.deck.part(name) for name in dict.fromkeys(part.links[one][1] for one in ids)]

    def _content(self) -> _Part:
        """The layout of an added slide: the first of type "obj"."""
        if self.layout is not None:
            return self.layout
        for master in self._listed(self.deck.main, "presentation", "sldMasterIdLst", "sldMasterId"):
            for layout in self._listed(master, "sldMaster", "sldLayoutIdLst", "sldLayoutId"):
                layout.node = layout.tree()
                top = _find(layout.node, _P + "sldLayout")
                if top is not None and top.attrs.get("type") == "obj":
                    self.layout = layout
                    return layout
        raise _Stop(NO_LAYOUT)

    def add_slide(self, step: dict) -> None:
        slides = self._order()
        if step["after"] > len(slides):
            raise _Stop(NO_TARGET)
        layout = self._content()
        frame = _find(layout.node, _P + "sldLayout", _P + "cSld", _P + "spTree")
        shapes, kinds = [], []
        for shape in frame.kids if frame else ():
            place = next((ph for kid in shape.kids if (ph := _find(kid, _P + "nvPr", _P + "ph"))), None)
            if place is None or place.attrs.get("type") in ("dt", "ftr", "sldNum"):
                continue
            if shape.tag != _P + "sp":
                raise _Stop(NO_LAYOUT)
            shapes.append(_new_shape(place, step["title"], step["bullets"]))
            kinds.append(place.attrs.get("type", "obj"))
        if [sum(kind in some for kind in kinds) for some in (("title", "ctrTitle"), ("obj", "body"))] != [1, 1]:
            raise _Stop(NO_LAYOUT)
        group = _Node(_P + "nvGrpSpPr", {}, "", [
            _Node(_P + "cNvPr", {"name": ""}), _Node(_P + "cNvGrpSpPr", {}), _Node(_P + "nvPr", {})])
        tree = _Node("#document", {}, "", [_Node(_P + "sld", {}, "", [
            _Node(_P + "cSld", {}, "", [_Node(_P + "spTree", {}, "", [group, _Node(_P + "grpSpPr", {}), *shapes])]),
            _Node(_P + "clrMapOvr", {}, "", [_Node(_A + "masterClrMapping", {})])])])
        self.count += 1
        part = _Part(f"#{self.count}", _SLIDE_TYPE, b"", {"": (_R + "/slideLayout", layout.name)}, tree)
        slides.insert(step["after"], _Slide(_Node(_P + "sldId", {}), part, added=True))


# --- the comparison -----------------------------------------------------------

_NUMBERED = re.compile(r"(?:Vertical )?(?:Title|Subtitle|(?:Text|Content|Picture|Chart|Table|Media|ClipArt|SmartArt"
                       r"|Header) Placeholder) [0-9]{1,9}")


def _number(text: str) -> int:
    """An id as the library writes it, or -1."""
    return int(text) if text.isascii() and text.isdecimal() and len(text) < 11 else -1


def _unnumber(top: _Node) -> bool:
    """Take the shape ids and the numbers in names out of an added slide; False when they are not in order."""
    seen = {-1}
    todo = [top]
    while todo:
        node = todo.pop()
        todo.extend(node.kids)
        if node.tag == _P + "cNvPr":
            number = _number(node.attrs.pop("id", ""))
            if number in seen:
                return False
            seen.add(number)
            if _NUMBERED.fullmatch(node.attrs.get("name", "")):
                del node.attrs["name"]
                node.attrs["#numbered"] = ""
    return True


def _fit(mine: _Slide, its: _Slide) -> bool:
    """Give an added slide of the model the numbers that the result chose, where they are free to choose."""
    if not 256 <= _number(its.entry.attrs.pop("id")) < 2 ** 31 or len(its.part.links) != 1:
        return False
    mine.part.links = dict(zip(its.part.links, mine.part.links.values()))
    its.part.node = its.part.tree()
    return _unnumber(its.part.node)


def _agree(want: _Deck, got: _Deck, gone: set[str]) -> bool:
    """Walk both files along their relationships; each part must have one partner that says the same."""
    if len(want.slides) != len(got.slides):
        return False
    if got.at != (want.free if want.at is None else want.at) and (want.at, got.at) != (None, None):
        return False  # without a list on both sides there are no slides on both sides
    todo = [(want.root, got.root)]
    for mine, its in zip(want.slides, got.slides):
        if mine.added and not _fit(mine, its) or not _same(mine.entry, its.entry):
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
        if a.kind != b.kind or a.links.keys() != b.links.keys() or (a.name != b.name and a.kind != _SLIDE_TYPE):
            return False
        if a.node is not None or a.blob != b.blob:
            if not (a.is_xml() and b.is_xml()) or not _same(a.tree(), b.tree()):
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
    except Exception:  # what cannot be read is not checked, never fine
        return Refused(reason)
