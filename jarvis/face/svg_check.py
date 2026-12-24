"""CHATPIC1: is this .svg only a drawing? Closed lists over the parsed elements, attributes and values.

An .svg that JARVIS made is text of a model, so it is untrusted. Nothing here looks for bad words: this is a grammar,
and what it does not name is refused: which element stands in which, which attributes it has, and one full form with
its range for each value. Qt never reads the model's text: `check` gives back a new text, written from what was
accepted, with the font size and the line width that count for a letter or a shape written on that element. Standard
library only, no Qt. A refusal is a code from CODES, with nothing of the input in it.
The size rules at the end exist because Qt was measured: a letter far larger than the picture crashes its painter, and
very fine dashes, wide dashed lines, long outlines or many letters with a line keep it busy for minutes. That is also
why `transform` has no scale, matrix or skew. Qt draws a tspan where the text before it ends, whatever place it names,
so a tspan with a place is refused rather than shown wrong; on a text it also ignores dy, which is why only a dy of
less than one letter is in the list. A tspan inside a tspan is written as its neighbour, because Qt gives the letters
of an inner one the style of the outer one.
These rules cannot foresee every drawing that Qt dies or hangs on, so they are the first line only: Qt draws the new
text in a child process with a time limit (tg_render.render_svg), never in the process that called `check`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import escape
from xml.parsers import expat

MAX_BYTES = 512 * 1024
MAX_ELEMENTS = 5000
MAX_DEPTH = 32
MAX_DASHED = 50         # elements with their own dash pattern
MAX_DASHED_CHARS = 1000  # path data and points of all dashed elements together
MAX_SHAPE_CHARS = 10000  # path data and points of all elements together
MAX_LINED_LETTERS = 500  # letters drawn with a stroke; plain letters cost Qt next to nothing
DASHES_PER_SIDE = 500   # a dash with its gap is on average at least the picture's longer side divided by this
DASHES_PER_WIDTH = 4    # and at least the width of its line divided by this
MAX_RATIO = 20          # the longer side of the picture is at most this many times the shorter one
FAR = 10                # a place, a length or a font size is at most this many times the longer side
MAX_SIDE = 1600         # pixels of the finished picture, each way
MAX_PNG_BYTES = 16 * 1024 * 1024
DASHED_WIDTH = 0.25     # a dashed line is at most this part of the longer side wide (a ring chart needs about 0.2)
START_FONT = "16"       # what a text has when no font-size is given
START_WIDTH = "1"       # the same for stroke-width

BAD_DATA = "bad_data"        # not bytes
TOO_LARGE = "too_large"
NOT_UTF8 = "not_utf8"        # the bytes, or the encoding that the file claims
DOCTYPE = "doctype"          # a DOCTYPE or an ENTITY anywhere in the bytes
BROKEN = "broken"            # not well-formed XML
INSTRUCTION = "instruction"  # a processing instruction
ELEMENT = "element"          # not in the list, or not in the list of the element around it
ATTRIBUTE = "attribute"      # not in the list of its element
VALUE = "value"              # an attribute value outside its form or range
TEXT = "text"                # text outside text, tspan, title and desc
TOO_MANY = "too_many"
TOO_DEEP = "too_deep"
REFERENCE = "reference"      # url(#id) that names no gradient of this file, or an id that is used twice
SIZE = "size"                # no usable picture size, or a letter, line or dash out of proportion to it
CODES = frozenset({BAD_DATA, TOO_LARGE, NOT_UTF8, DOCTYPE, BROKEN, INSTRUCTION, ELEMENT, ATTRIBUTE, VALUE, TEXT,
                   TOO_MANY, TOO_DEEP, REFERENCE, SIZE})

# At most 6 digits before the point and only a negative exponent: below one million. The last part stops a longer
# number from being read as two short ones.
_NUM = r"[+-]?+(?:[0-9]{1,6}+(?:\.[0-9]{0,20}+)?+|\.[0-9]{1,20}+)(?:[eE]-[0-9]{1,2}+)?+(?![0-9eE])"
_WS = r"[ \t\r\n]*+"
_GAP = rf"(?:[ \t\r\n]++(?:,{_WS})?+|,{_WS})"
_SEP = rf"(?:{_GAP}|(?=[+\-.]))"  # inside path data and points a sign or a point also starts the next number
_PAIR = f"{_NUM}{_SEP}{_NUM}"
_BYTE = "(?:25[0-5]|2[0-4][0-9]|[01]?[0-9]{1,2})"
_COLOUR_NAMES = """aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet brown
burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan darkgoldenrod
darkgray darkgreen darkgrey darkkhaki darkmagenta darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen
darkslateblue darkslategray darkslategrey darkturquoise darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue
firebrick floralwhite forestgreen fuchsia gainsboro ghostwhite gold goldenrod gray green greenyellow grey honeydew
hotpink indianred indigo ivory khaki lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan
lightgoldenrodyellow lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue lightslategray
lightslategrey lightsteelblue lightyellow lime limegreen linen magenta maroon mediumaquamarine mediumblue mediumorchid
mediumpurple mediumseagreen mediumslateblue mediumspringgreen mediumturquoise mediumvioletred midnightblue mintcream
mistyrose moccasin navajowhite navy oldlace olive olivedrab orange orangered orchid palegoldenrod palegreen
paleturquoise palevioletred papayawhip peachpuff peru pink plum powderblue purple red rosybrown royalblue saddlebrown
salmon sandybrown seagreen seashell sienna silver skyblue slateblue slategray slategrey snow springgreen steelblue tan
teal thistle tomato turquoise violet wheat white whitesmoke yellow yellowgreen""".split()
_COLOUR = (rf"#(?:[0-9a-fA-F]{{3}}|[0-9a-fA-F]{{6}})|rgb\( ?{_BYTE}(?: ?, ?{_BYTE}){{2}} ?\)|"
           rf"rgba\( ?{_BYTE}(?: ?, ?{_BYTE}){{2}} ?, ?(?:[01]|0?\.[0-9]{{1,6}}) ?\)|" + "|".join(_COLOUR_NAMES))
_ID = r"[A-Za-z_][A-Za-z0-9_.-]{0,63}"
_FONT = (r"(?:sans-serif|serif|monospace|system-ui|(?P<q>[\"']?)(?:Arial|Helvetica|Helvetica Neue|Segoe UI|Verdana|"
         r"Tahoma|Roboto|Inter|Calibri|Georgia|Times New Roman|Courier New|Consolas)(?P=q))")
_FONT_NEXT = _FONT.replace("<q>", "<r>").replace("=q", "=r")


def _words(*words: str) -> re.Pattern:
    return re.compile("|".join(words))


def _many(form: str) -> str:
    """One or more of `form` with separators."""
    return f"{form}(?:{_SEP}{form})*+"


@dataclass(frozen=True)
class _Number:
    """The form of one number: the units it may have, each with its highest value, and the lowest value."""
    low: float
    high: dict

    def fullmatch(self, value: str) -> bool:
        found = _WITH_UNIT.fullmatch(value)
        return bool(found) and self.low <= float(found[1]) <= self.high.get(found[2], self.low - 1)


_WITH_UNIT = re.compile(f"({_NUM})(px|%|)")
_MOST = 1e6
_NUMBER = re.compile(_NUM)
_PLAIN_LENGTH = re.compile(f"{_NUM}(?:px)?")
_PLACE = _Number(-_MOST, {"": _MOST, "px": _MOST, "%": _MOST})
_LENGTH = _Number(0, {"": _MOST, "px": _MOST, "%": _MOST})
_SHARE = _Number(0, {"": 1})
_SPACES = re.compile(r"[\t\r\n]")
_SHIFT = re.compile(r"-?0?\.[0-9]{1,6}em")
_NAME = re.compile(_ID)
_PAINT = re.compile(rf"none|currentColor|url\(#{_ID}\)|{_COLOUR}")
_COLOUR_ONLY = re.compile(_COLOUR)
_LIST = re.compile(f"{_NUM}(?:{_GAP}{_NUM})*+")
_FOUR = re.compile(f"{_NUM}(?:{_GAP}{_NUM}){{3}}")
_POINTS = re.compile(f"{_WS}(?:{_many(_PAIR)}{_WS})?+")
_ARC = f"{_NUM}{_SEP}{_NUM}{_SEP}{_NUM}{_SEP}[01]{_GAP}?+[01]{_GAP}?+{_PAIR}"
_STEP = "|".join((
    f"[MmLlTt]{_WS}{_many(_PAIR)}", f"[HhVv]{_WS}{_many(_NUM)}", f"[Cc]{_WS}{_many(_SEP.join([_PAIR] * 3))}",
    f"[SsQq]{_WS}{_many(_SEP.join([_PAIR] * 2))}", f"[Aa]{_WS}{_many(_ARC)}", "[Zz]"))
_PATH = re.compile(f"{_WS}(?:(?=[Mm])(?:(?:{_STEP}){_WS})++)?+")
_MOVE = rf"(?:translate\( ?{_NUM}(?:{_GAP}{_NUM})?+ ?\)|rotate\( ?{_NUM}(?:{_GAP}{_NUM}{_GAP}{_NUM})?+ ?\))"
_TRANSFORM = re.compile(rf"{_MOVE}(?:[ ,]{{0,2}}{_MOVE}){{0,7}}")

_PNG_START = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
_PNG_END = b"\0\0\0\0IEND\xaeB`\x82"

# For the distances: a path without the angle and the flags of its arcs, which may stand together ("0 1010 10"), and one
# step of a transform.
_ARCS = re.compile(f"[Aa]{_WS}{_many(_ARC)}")
_ARC_PARTS = re.compile(f"({_NUM}){_SEP}({_NUM}){_SEP}{_NUM}{_SEP}[01]{_GAP}?+[01]{_GAP}?+({_PAIR})")
_MOVES = re.compile(r"(translate|rotate)\(([^)]*)\)")
_MEASURES = frozenset("""x y x1 y1 x2 y2 cx cy fx fy r rx ry width height points viewBox font-size stroke-dasharray
stroke-dashoffset""".split())  # stroke-width has a closer limit of its own

_ANY = {"id": _NAME}
_DRAWN = _ANY | {
    "transform": _TRANSFORM, "fill": _PAINT, "stroke": _PAINT, "color": _COLOUR_ONLY, "opacity": _SHARE,
    "fill-opacity": _SHARE, "stroke-opacity": _SHARE, "stroke-width": _PLAIN_LENGTH,
    "stroke-miterlimit": _Number(1, {"": _MOST}),
    "fill-rule": _words("nonzero", "evenodd"), "stroke-linecap": _words("butt", "round", "square"),
    "stroke-linejoin": _words("miter", "round", "bevel")}
_LETTERS = _DRAWN | {
    "font-size": _PLAIN_LENGTH, "font-family": re.compile(rf"{_FONT}(?: ?, ?{_FONT_NEXT}){{0,7}}", re.IGNORECASE),
    "font-weight": _words("normal", "bold", "bolder", "lighter", "[1-9]00"),
    "font-style": _words("normal", "italic", "oblique"),
    "text-anchor": _words("start", "middle", "end"),
    "dominant-baseline": _words("auto", "middle", "central", "hanging", "alphabetic")}
_SHAPE = _DRAWN | {"stroke-dasharray": re.compile(f"none|{_LIST.pattern}"), "stroke-dashoffset": _NUMBER}
_GRADIENT = _ANY | {"gradientUnits": _words("userSpaceOnUse", "objectBoundingBox"), "gradientTransform": _TRANSFORM,
                    "spreadMethod": _words("pad", "reflect", "repeat")}


def _places(*names: str) -> dict:
    return dict.fromkeys(names, _PLACE)


def _lengths(*names: str) -> dict:
    return dict.fromkeys(names, _LENGTH)


_NAMESPACE = "http://www.w3.org/2000/svg"
_ELEMENTS = {
    "svg": _LETTERS | _lengths("width", "height") | {
        "xmlns": _words(re.escape(_NAMESPACE)), "viewBox": _FOUR, "version": _words(r"1\.1"),
        "preserveAspectRatio": _words("xMidYMid", "xMidYMid meet")},
    "g": _LETTERS, "defs": _ANY, "title": _ANY, "desc": _ANY,
    "tspan": {name: form for name, form in _LETTERS.items() if name != "transform"},  # it has none in SVG
    "text": _LETTERS | _places("x", "y") | {"dy": _SHIFT},
    "path": _SHAPE | {"d": _PATH}, "polyline": _SHAPE | {"points": _POINTS}, "polygon": _SHAPE | {"points": _POINTS},
    "rect": _SHAPE | _places("x", "y") | _lengths("width", "height", "rx", "ry"),
    "circle": _SHAPE | _places("cx", "cy") | _lengths("r"),
    "ellipse": _SHAPE | _places("cx", "cy") | _lengths("rx", "ry"), "line": _SHAPE | _places("x1", "y1", "x2", "y2"),
    "linearGradient": _GRADIENT | _places("x1", "y1", "x2", "y2"),
    "radialGradient": _GRADIENT | _places("cx", "cy", "fx", "fy") | _lengths("r"),
    "stop": _ANY | {"offset": _Number(0, {"": 1, "%": 100}), "stop-color": _COLOUR_ONLY, "stop-opacity": _SHARE}}
_NOTES = frozenset({"title", "desc"})
_LETTER = frozenset({"text", "tspan"})
_SHAPES = frozenset({"path", "polyline", "polygon", "rect", "circle", "ellipse", "line"})
_GRADIENTS = frozenset({"linearGradient", "radialGradient"})
_DRAWING = _NOTES | _SHAPES | _GRADIENTS | {"g", "defs", "text"}
_NOTHING = frozenset()
# What may stand directly in each element; "" is the file itself.
_INSIDE = {"": frozenset({"svg"}), "svg": _DRAWING, "g": _DRAWING, "defs": _DRAWING, "text": _NOTES | {"tspan"},
           "tspan": _NOTES | {"tspan"}, "stop": _NOTHING} | dict.fromkeys(_SHAPES, _NOTES) | dict.fromkeys(
               _GRADIENTS, frozenset({"stop"})) | dict.fromkeys(_NOTES, _NOTHING)


@dataclass(frozen=True)
class Refused:
    code: str


class _Stop(Exception):
    """Ends the parse at the first refusal; never leaves this module."""


def check(data) -> bytes | Refused:
    """The drawing written anew from what the closed lists accepted, else Refused. Never raises."""
    if type(data) is not bytes:
        return Refused(BAD_DATA)
    if len(data) > MAX_BYTES:
        return Refused(TOO_LARGE)
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return Refused(NOT_UTF8)
    if b"\0" in data:  # expat reads "<" and a zero byte as UTF-16, and the DOCTYPE search below would miss that
        return Refused(NOT_UTF8)
    upper = data.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        return Refused(DOCTYPE)
    look = _Look()
    parser = expat.ParserCreate("UTF-8")  # whatever the file claims; _Look.declaration refuses another claim
    parser.StartElementHandler = look.start
    parser.EndElementHandler = look.end
    parser.CharacterDataHandler = look.text
    parser.ProcessingInstructionHandler = look.instruction
    parser.XmlDeclHandler = look.declaration
    try:
        parser.Parse(data, True)
        look.finish()
    except _Stop as stop:
        return Refused(stop.args[0])
    except expat.ExpatError:
        return Refused(BROKEN)
    return "".join(look.written).encode("utf-8")


@dataclass
class _Open:
    """An element that has not ended, with the font size, line width (numbers in text) and line colour that count."""
    name: str
    font: str = START_FONT
    width: str = START_WIDTH
    stroke: str = "none"
    values: dict = field(default_factory=dict)  # as written


class _Look:
    """What one parse has seen, and the new text of it."""

    def __init__(self) -> None:
        self.open = [_Open("")]
        self.written: list[str] = []
        self.elements = 0
        self.dashed = 0
        self.dashed_chars = 0
        self.shape_chars = 0
        self.lined_letters = 0
        self.side = 0.0  # the longer side of the picture
        self.gradients: set[str] = set()
        self.ids: set[str] = set()
        self.used: set[str] = set()

    def declaration(self, _version, encoding, _standalone) -> None:
        if encoding is not None and encoding.lower() != "utf-8":
            raise _Stop(NOT_UTF8)

    def instruction(self, _target, _data) -> None:
        raise _Stop(INSTRUCTION)

    def count(self) -> None:
        self.elements += 1
        if self.elements > MAX_ELEMENTS:
            raise _Stop(TOO_MANY)

    def start(self, name: str, values: dict) -> None:
        self.count()
        if len(self.open) > MAX_DEPTH:
            raise _Stop(TOO_DEEP)
        outer = self.open[-1]
        if name not in _INSIDE[outer.name]:
            raise _Stop(ELEMENT)
        for key, value in values.items():
            form = _ELEMENTS[name].get(key)
            if form is None:
                raise _Stop(ATTRIBUTE)
            if not form.fullmatch(value):
                raise _Stop(VALUE)
            if value.startswith("url("):
                self.used.add(value[5:-1])
        if "id" in values:
            if values["id"] in self.ids:
                raise _Stop(REFERENCE)
            self.ids.add(values["id"])
            if name in _GRADIENTS:
                self.gradients.add(values["id"])
        font = values.get("font-size", outer.font).removesuffix("px")
        width = values.get("stroke-width", outer.width).removesuffix("px")
        kept = {key: value for key, value in values.items() if key not in ("font-size", "stroke-width")}
        if name not in _GRADIENTS:
            kept.pop("id", None)
        if name == "svg":
            box = _box(values)
            self.side = max(float(box[2]), float(box[3]))
            for key in ("width", "height", "version"):
                kept.pop(key, None)
            kept |= {"xmlns": _NAMESPACE, "viewBox": " ".join(box)}
        if name in _LETTER:
            kept |= {"font-size": font, "stroke-width": width}
        elif name in _SHAPES:
            kept["stroke-width"] = width
        if float(font) <= 0 or name in _LETTER and float(font) > self.side:
            raise _Stop(SIZE)
        if not 0 <= float(width) <= max(self.side, float(START_WIDTH)):
            raise _Stop(SIZE)
        self.shape_chars += len(values.get("d", "")) + len(values.get("points", ""))
        if self.shape_chars > MAX_SHAPE_CHARS:
            raise _Stop(TOO_MANY)
        if any(abs(one) > FAR * self.side for one in self.distances(name, values)):
            raise _Stop(SIZE)
        self.dashes(values, float(width))
        if name == outer.name == "tspan":
            kept = outer.values | kept
            self.written.append("</tspan>")
        self.open.append(_Open(name, font, width, values.get("stroke", outer.stroke), kept))
        self.write()

    def distances(self, name: str, values: dict) -> list[float]:
        """Every place, length and font size that this element itself gives, in units of the viewBox."""
        found: list[str] = []
        shares: list[float] = []
        for key, value in values.items():
            if name == "svg" and key in ("width", "height"):
                continue  # not written for Qt; without a viewBox they are the sides themselves
            if value.endswith("%"):
                shares.append(float(value[:-1]) / 100 * self.side)
            elif key in _MEASURES:
                found += _NUMBER.findall(value)
            elif key == "d":
                found += _NUMBER.findall(_ARCS.sub(lambda run: _ARC_PARTS.sub(r" \1 \2 \3 ", run[0]), value))
            elif key in ("transform", "gradientTransform"):
                for move, numbers in _MOVES.findall(value):
                    found += _NUMBER.findall(numbers)[move == "rotate":]  # an angle is no distance
        return [*shares, *map(float, found)]

    def write(self) -> None:
        """The start of the innermost open element."""
        now = self.open[-1]
        if now.name not in _NOTES:
            values = "".join(f' {key}="{escape(_SPACES.sub(" ", value))}"' for key, value in now.values.items())
            self.written.append(f"<{now.name}{values}>")

    def dashes(self, values: dict, width: float) -> None:
        dashes = values.get("stroke-dasharray", "none")
        if dashes != "none":
            self.dashed += 1
            self.dashed_chars += len(values.get("d", "")) + len(values.get("points", ""))
            if self.dashed > MAX_DASHED:
                raise _Stop(TOO_MANY)
            if self.dashed_chars > MAX_DASHED_CHARS:
                raise _Stop(TOO_MANY)
            if width > self.side * DASHED_WIDTH:
                raise _Stop(SIZE)
            parts = [float(one) for one in _NUMBER.findall(dashes)]
            least = max(self.side / DASHES_PER_SIDE, width / DASHES_PER_WIDTH)
            if min(parts) < 0 or sum(parts) < least * max(1, len(parts) / 2):
                raise _Stop(SIZE)

    def end(self, name: str) -> None:
        self.open.pop()
        if name not in _NOTES:
            self.written.append(f"</{name}>")
        if name == self.open[-1].name == "tspan":  # the rest of the outer one
            self.count()
            self.write()

    def text(self, text: str) -> None:
        now = self.open[-1]
        name = now.name
        if name in _LETTER:
            letters = len("".join(text.split()))
            if letters and now.stroke != "none":
                self.lined_letters += letters
                if self.lined_letters > MAX_LINED_LETTERS:
                    raise _Stop(TOO_MANY)
                if float(now.width) > float(now.font):  # a line wider than its letter is only a blot
                    raise _Stop(SIZE)
            self.written.append(escape(text.replace("\r", " "), quote=False))
        elif name not in _NOTES and text.strip(" \t\r\n"):
            raise _Stop(TEXT)

    def finish(self) -> None:
        if not self.used <= self.gradients:
            raise _Stop(REFERENCE)


def whole_png(data) -> bool:
    """One finished picture as the drawing process writes it: a PNG from its signature to its end mark, within the caps."""
    if type(data) is not bytes or len(data) > MAX_PNG_BYTES:
        return False
    if not data.startswith(_PNG_START) or not data.endswith(_PNG_END):
        return False
    sides = (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    return 1 <= min(sides) and max(sides) <= MAX_SIDE


def _box(values: dict) -> list[str]:
    """The four numbers of the viewBox, or 0 0 with a width and a height in plain numbers."""
    if "viewBox" in values:
        box = _NUMBER.findall(values["viewBox"])
    else:
        pair = values.get("width", "%"), values.get("height", "%")
        if any(one.endswith("%") for one in pair):
            raise _Stop(SIZE)
        box = ["0", "0", *(one.removesuffix("px") for one in pair)]
    if min(float(box[2]), float(box[3])) < 1:
        raise _Stop(SIZE)
    if max(float(box[2]), float(box[3])) > MAX_RATIO * min(float(box[2]), float(box[3])):
        raise _Stop(SIZE)
    return box
