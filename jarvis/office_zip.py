"""Safety gate for a given .docx or .pptx, run before any library opens it.

``check(raw, name)`` takes the untrusted bytes and the file name and answers
``"docx"``, ``"pptx"`` or a typed ``Refused``; it never raises. It opens no
path, starts nothing and changes nothing: ``name`` is read for its ending only.

The archive is read here, not with ``zipfile``, so that every record is bound to
one meaning: the end record closes the file, the central entries fill their
directory exactly, each local header repeats its central entry and no two
members share bytes. Every member is then inflated once, never past its declared
size, and every part named .xml or .rels, or whose type ends in "xml", is parsed
with expat, which stops at a DOCTYPE.

Refused on purpose, even when the file is harmless: every external target (web
links included), every embedded object (the workbook behind a chart included),
macros, signatures and encryption. Field codes and mail-merge settings inside
the document text are NOT judged here, nor are links inside an SVG part or
the markup of a VML drawing (.vml).

``check_for_reading(raw, name)`` is for a caller that only takes the text out
and never edits, writes or follows anything. It allows two things more: a
hyperlink to a web or mail address, and the .xlsx workbook that hangs on a
chart. It judges a link by its relationship alone: the markup could still use
the id of a link in another place, so its caller must not fetch any target.
The workbook is unpacked from the outer archive to be measured and is never
opened itself, so nothing is said about what is inside.
"""
from __future__ import annotations

import posixpath
import re
import string
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import unquote
from xml.parsers import expat

MAX_INPUT = 32 * 1024 * 1024
MAX_UNZIPPED = 128 * 1024 * 1024
MAX_MEMBERS = 4000
MAX_MANIFEST = 1024 * 1024     # [Content_Types].xml and each .rels part
MAX_ELEMENTS = 2_000_000       # over all XML parts of one file
MAX_RELATIONSHIPS = 20_000     # over all .rels parts of one file; a real one has some hundred
MAX_ATTRIBUTES = 256           # of one element, namespace declarations included
MAX_DEPTH = 200
MAX_TAG = 1024 * 1024          # of one unfinished tag, comment or instruction
_CHUNK = 64 * 1024             # fed to expat at once, so MAX_TAG is overrun by less than this

_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP = b"PK\x03\x04"
_END = struct.Struct("<4s4H2LH")
_CENTRAL = struct.Struct("<4s4x2H4x3L4H6xL")
_LOCAL = struct.Struct("<4s2x2H4x3L2H")
_ENCRYPTED = 0x2041            # traditional, strong, masked headers
_FIELD = struct.Struct("<2H")   # head of one record in an extra field
_FLAGS = 0x080E                # deflate level, data descriptor, UTF-8 name
_DESCRIPTOR = 0x0008
_REAL_NAMES = (0x0001, 0x7075)  # zip64 sizes, a second (Unicode) name

# OPC names are ASCII; an encoded dot, slash or backslash is a hidden path.
_NAME = re.compile(r"(?:(?!%2[ef]|%5c)[a-z0-9 !#$%&'()+,\-./;=@\[\]^_`{}~]){1,255}", re.I)

_TYPES = "[Content_Types].xml"
_ROOT_RELS = "_rels/.rels"
_XMLNS = {
    "Types": "http://schemas.openxmlformats.org/package/2006/content-types",
    "Relationships": "http://schemas.openxmlformats.org/package/2006/relationships",
}
_ROWS = {
    "Types": {"Default": {"Extension", "ContentType"}, "Override": {"PartName", "ContentType"}},
    "Relationships": {"Relationship": {"Id", "Type", "Target", "TargetMode"}},
}
_MAIN_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
_OOXML = "application/vnd.openxmlformats-officedocument."
_MAIN = {
    "docx": _OOXML + "wordprocessingml.document.main+xml",
    "pptx": _OOXML + "presentationml.presentation.main+xml",
}
# Looked for in every member name, content type and relationship type.
_MARKS = {
    "macro": ("macroenabled", "vbaproject", "vbadata", "macrosheet"),
    "signed": ("_xmlsignatures/", "digital-signature"),
    "embedded": ("/embeddings/", "oleobject", "activex", "afchunk"),
}
_EMBEDDED_ENDS = ("/package", "/control")
# A target that leaves the file, or that a lenient URL reader could take for one:
# control characters are dropped by such readers, escapes are decoded.
_AWAY = re.compile(r"//|[^!-~]|.*(?:[\x00-\x1f\x7f:\\]|%(?:2[fF]|3[aA]|5[cC]))", re.S)

# What only a reader is allowed. The types are compared whole, the way Office writes them.
_LINK_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
_BOOK_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/package"
_CHART = _OOXML + "drawingml.chart+xml"
_CHARTS = (_CHART, "application/vnd.ms-office.chartex+xml")  # the second: waterfall, funnel and the like
_BOOK = _OOXML + "spreadsheetml.sheet"
_BOOK_NAME = re.compile(r"(?:word|ppt)/embeddings/[^/]+\.xlsx", re.I)
# A path inside the file: from the root or up from the chart, then only plain names,
# so that no "x/.." is folded away and nothing is left that a URL reader would cut off.
_BOOK_TARGET = re.compile(r"(?:/|(?:\.\./)*)(?!\.\.?/)[^/?#;]+(?:/(?!\.\.?(?:/|\Z))[^/?#;]+)*")
# Only a space or a letter beyond ASCII needs an escape; "%31" is a second spelling of "1".
_ODD_ESCAPE = re.compile(r"%(?!20|[89a-f][0-9a-f])", re.I)
# A host or mailbox must follow; no control character or backslash anywhere.
_WEB = re.compile(r"(?:https?://|mailto:)[^\x00-\x20\x7f-\xa0\\/?#][^\x00-\x1f\x7f-\x9f\\]*", re.I | re.A)


@dataclass(frozen=True)
class Refused:
    """Why the file must not be opened: a closed word, then maybe ``:detail``."""

    reason: str


@dataclass(frozen=True)
class Readable:
    """The file may be read; it has ``links`` web or mail targets and ``charts`` chart parts."""

    kind: str
    links: int
    charts: int


@dataclass
class _Let:
    """What a reader is let through, gathered while the parts are judged."""

    links: int = 0
    charts: int = 0
    books: set[str] = field(default_factory=set)  # members, in lower case
    hung: list[tuple[str, str]] = field(default_factory=list)  # (part, target) of each package relationship


class _No(Exception):
    """A refusal on its way out; never leaves this module."""


class _Member(NamedTuple):
    name: str
    flags: int
    method: int
    crc: int
    csize: int
    usize: int
    at: int


def check(raw: object, name: object) -> str | Refused:
    """``"docx"`` or ``"pptx"`` when the bytes may be opened, else ``Refused``."""
    return _answer(raw, name, None)


def check_for_reading(raw: object, name: object) -> Readable | Refused:
    """``check`` for a caller that only reads: web links and chart workbooks pass and are counted.

    The answer holds no target, because a link can carry a token.
    """
    let = _Let()
    kind = _answer(raw, name, let)
    return kind if isinstance(kind, Refused) else Readable(kind, let.links, let.charts)


def _answer(raw: object, name: object, let: _Let | None) -> str | Refused:
    try:
        return _check(raw, name, let)
    except _No as no:
        return Refused(str(no))
    except (struct.error, zlib.error):
        return Refused("not_office:zip")
    except expat.ExpatError:
        return Refused("not_office:xml")
    except Exception:  # an unforeseen failure is a refusal, never a pass
        return Refused("not_office:error")


def _check(raw: object, name: object, let: _Let | None) -> str:
    if type(raw) is not bytes:
        raise _No("bad_input:data")
    if len(raw) > MAX_INPUT:
        raise _No("too_large")
    if type(name) is not str:
        raise _No("bad_input:name")
    kind = name.casefold().rpartition(".")[2]
    if kind not in _MAIN:
        raise _No("bad_input:name")
    if raw.startswith(_OLE):  # Office wraps an encrypted package in an OLE file
        raise _No("encrypted" if "EncryptedPackage".encode("utf-16-le") in raw else "not_office:ole")

    members = _members(raw)
    starts = _starts(raw, members)
    if let is not None:
        let.books = {m.name.casefold() for m in members if _BOOK_NAME.fullmatch(m.name)}
    books = let.books if let is not None else set()
    for member in members:
        book = member.name.casefold() in books
        _screen("/" + (posixpath.basename(member.name) if book else member.name))
    manifest = next((m for m in members if m.name == _TYPES), None)
    if manifest is None:
        raise _No("not_office:types")
    left = [MAX_ELEMENTS, MAX_RELATIONSHIPS]
    types = _content_types(_inflate(raw, manifest, starts), left)

    used: dict[str, str] = {}
    mains: list[str] = []
    for member in members:
        if member is manifest:
            continue
        kind_of = _type_of(member.name, types)
        used[member.name] = kind_of
        data = _inflate(raw, member, starts)
        lower = member.name.casefold()
        if lower in books:  # measured by _inflate; neither opened nor parsed
            if kind_of != _BOOK or not data.startswith(_ZIP):
                raise _No("embedded")
            continue
        if data.startswith((_OLE, _ZIP)):
            raise _No("embedded")
        if lower.endswith(".rels"):
            targets = _relationships(data, left, let, _owner(lower))
            if member.name == _ROOT_RELS:
                mains = targets
        elif lower.endswith(".xml") or kind_of.partition(";")[0].rstrip().endswith("xml"):
            _xml(data, left)

    if len(mains) != 1:
        raise _No("not_office:main")
    main = posixpath.normpath(posixpath.join("/", mains[0]))[1:]
    if main not in used:
        raise _No("not_office:main")
    if used[main] != _MAIN[kind]:
        raise _No("wrong_kind")
    if let is not None:
        _books_hang_on_charts(let, {part.casefold(): kind_of for part, kind_of in used.items()})
    return kind


def _books_hang_on_charts(let: _Let, used: dict[str, str]) -> None:
    """Refuse a package that is not a chart's workbook, and a workbook no chart names."""
    let.charts = sum(kind_of in _CHARTS for kind_of in used.values())
    named: set[str] = set()
    for part, target in let.hung:
        if used.get(part) not in _CHARTS:
            raise _No("embedded")
        named.add(posixpath.normpath(posixpath.join("/", posixpath.dirname(part), target))[1:].casefold())
    if named != let.books:
        raise _No("embedded")


def _owner(rels: str) -> str:
    """The part a ``_rels/<part>.rels`` member speaks for; "" for the root or a stray one."""
    folder, _, base = rels.rpartition("/")
    if folder.rpartition("/")[2] != "_rels":
        return ""
    return folder.removesuffix("_rels") + base.removesuffix(".rels")


def _screen(text: str) -> None:
    """Refuse a name or type that says macro, signature or embedded object."""
    lower = text.casefold()
    for reason, marks in _MARKS.items():
        if any(mark in lower for mark in marks):
            raise _No(reason)
    if _bare(lower).endswith(_EMBEDDED_ENDS):
        raise _No("embedded")


def _bare(kind: str) -> str:
    """A type without the space, slash or hash that some readers ignore."""
    return kind.strip().rstrip("/#" + string.whitespace)


# --- the archive ------------------------------------------------------------

def _members(raw: bytes) -> list[_Member]:
    """The central directory, or a refusal when it can be read two ways."""
    end = len(raw) - _END.size  # negative for a stub, which unpack_from refuses
    sig, disk, first_disk, here, count, size, offset, comment = _END.unpack_from(raw, end)
    if sig != b"PK\x05\x06" or comment:  # a comment could hold a second end record
        raise _No("not_office:zip")
    if disk or first_disk or here != count or offset + size != end:
        raise _No("not_office:zip")
    if raw[max(0, end - 20):end].startswith(b"PK\x06\x07"):  # zip64 locator
        raise _No("not_office:zip")
    if count > MAX_MEMBERS:
        raise _No("too_large:members")
    members: list[_Member] = []
    seen: set[str] = set()
    total, pos = 0, offset
    for _ in range(count):
        sig, flags, method, crc, csize, usize, nlen, xlen, clen, disk, at = _CENTRAL.unpack_from(raw, pos)
        if sig != b"PK\x01\x02" or disk:
            raise _No("not_office:zip")
        if flags & _ENCRYPTED:
            raise _No("encrypted")
        if flags & ~_FLAGS or method not in (0, 8):
            raise _No("not_office:zip")
        pos += _CENTRAL.size
        name = _name(raw[pos:pos + nlen])
        if name.casefold() in seen:
            raise _No("duplicate")
        seen.add(name.casefold())
        _extra(raw, pos + nlen, pos + nlen + xlen)
        pos += nlen + xlen + clen
        total += usize
        if total > MAX_UNZIPPED:
            raise _No("zip_bomb")
        members.append(_Member(name, flags, method, crc, csize, usize, at))
    if pos != end:
        raise _No("not_office:zip")
    return members


def _name(raw: bytes) -> str:
    name = raw.decode("latin-1")
    if not _NAME.fullmatch(name):
        raise _No("unsafe_name")
    # "", ".", ".." and Windows' silently dropped trailing dot or space
    if any(not part or part.endswith((".", " ")) for part in name.split("/")):
        raise _No("unsafe_name")
    return name


def _extra(raw: bytes, at: int, stop: int) -> None:
    """Refuse an extra field that is broken or gives the entry other values."""
    while at < stop:
        ident, size = _FIELD.unpack_from(raw, at)
        at += _FIELD.size + size
        if ident in _REAL_NAMES or at > stop:
            raise _No("not_office:zip")


def _starts(raw: bytes, members: list[_Member]) -> dict[str, int]:
    """Where each member's data begins; headers must agree, bytes not be shared or unclaimed."""
    starts: dict[str, int] = {}
    spans: list[tuple[int, int]] = []
    extras: list[tuple[int, int]] = []
    for m in members:
        sig, flags, method, crc, csize, usize, nlen, xlen = _LOCAL.unpack_from(raw, m.at)
        body = m.at + _LOCAL.size
        if (sig, flags, method, raw[body:body + nlen]) != (_ZIP, m.flags, m.method, m.name.encode("ascii")):
            raise _No("not_office:zip")
        sizes = (m.crc, m.csize, m.usize)
        late = bool(flags & _DESCRIPTOR)
        if (crc, csize, usize) != sizes and not (late and (crc, csize, usize) == (0, 0, 0)):
            raise _No("not_office:zip")
        starts[m.name] = body + nlen + xlen
        extras.append((body + nlen, starts[m.name]))
        stop = starts[m.name] + m.csize
        if late:
            bare = struct.pack("<3L", *sizes)
            if raw.startswith(b"PK\x07\x08" + bare, stop):
                stop += 16
            elif raw.startswith(bare, stop):
                stop += 12
            else:
                raise _No("not_office:zip")
        spans.append((m.at, stop))
    spans.sort()
    directory = _END.unpack_from(raw, len(raw) - _END.size)[6]
    # The members fill the file from its first byte to the directory: none shares a byte, none is left over.
    for (_, stop), (after, _) in zip([(0, 0), *spans], [*spans, (directory, directory)]):
        if stop != after:
            raise _No("not_office:zip")
    for at, stop in extras:  # only now: no two share bytes, so the walk is bounded by the file
        _extra(raw, at, stop)
    return starts


def _inflate(raw: bytes, m: _Member, starts: dict[str, int]) -> bytes:
    """One member's bytes, never more than one past its declared size."""
    if m.usize > MAX_MANIFEST and (m.name == _TYPES or m.name.casefold().endswith(".rels")):
        raise _No("too_large:manifest")
    data = raw[starts[m.name]:starts[m.name] + m.csize]
    if m.method == 8:
        stream = zlib.decompressobj(-15)
        data = stream.decompress(data, m.usize + 1)
        if not stream.eof or stream.unused_data:
            raise _No("not_office:zip")
    if len(data) != m.usize or zlib.crc32(data) != m.crc:
        raise _No("not_office:zip")
    return data


# --- the XML ----------------------------------------------------------------

_Start = Callable[[str, "dict[str, str]", int], None]


def _xml(data: bytes, left: list[int], on_start: _Start | None = None, spaces: bool = False) -> None:
    """Parse one part whole; ``left[0]`` counts the elements the file may still have.

    With ``spaces`` a tag arrives as "namespace name", whatever prefix the file uses.
    """
    parser = expat.ParserCreate(namespace_separator=" ") if spaces else expat.ParserCreate()
    depth = 0

    def declared(_version: str, encoding: str | None, _standalone: int) -> None:
        if encoding is not None and encoding.casefold() not in ("utf-8", "utf-16", "us-ascii"):
            raise _No("not_office:xml")

    def doctype(*_args: object) -> None:  # no DTD, so no entity can be defined
        raise _No("dtd")

    def start(tag: str, attrs: dict[str, str]) -> None:
        nonlocal depth
        left[0] -= 1
        if left[0] < 0 or depth >= MAX_DEPTH or len(attrs) > MAX_ATTRIBUTES:
            raise _No("too_large:xml")
        if on_start is not None:
            on_start(tag, attrs, depth)
        depth += 1

    def stop(_tag: str) -> None:
        nonlocal depth
        depth -= 1

    parser.XmlDeclHandler = declared
    parser.StartDoctypeDeclHandler = doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = stop
    if hasattr(parser, "SetReparseDeferralEnabled"):  # an older expat never defers
        parser.SetReparseDeferralEnabled(False)  # else CurrentByteIndex lags; MAX_TAG bounds the rescans
    for at in range(0, len(data), _CHUNK):
        parser.Parse(data[at:at + _CHUNK], False)
        if min(at + _CHUNK, len(data)) - parser.CurrentByteIndex > MAX_TAG:
            raise _No("too_large:xml")
    parser.Parse(b"", True)


def _rows(data: bytes, root: str, left: list[int], prefixed: bool = False) -> list[tuple[str, dict[str, str]]]:
    """The rows of a manifest in the one plain form Office writes; ``prefixed`` also takes a namespace prefix.

    ``left[1]`` counts the relationships the file may still have.
    """
    rows: list[tuple[str, dict[str, str]]] = []

    def start(tag: str, attrs: dict[str, str], depth: int) -> None:
        space = None
        if prefixed:
            space, _, tag = tag.rpartition(" ")
            if space != _XMLNS[root]:
                raise _No("not_office:manifest")
        if depth == 0:
            if tag != root or (space or attrs.pop("xmlns", None)) != _XMLNS[root]:
                raise _No("not_office:manifest")
            if not all(key.startswith("xmlns:") for key in attrs):
                raise _No("not_office:manifest")
            return
        if tag == "Relationship":
            left[1] -= 1
            if left[1] < 0:  # before the row is judged or kept
                raise _No("too_large:xml")
            attrs.setdefault("TargetMode", "Internal")
        if depth != 1 or set(attrs) != _ROWS[root].get(tag):
            raise _No("not_office:manifest")
        rows.append((tag, attrs))

    _xml(data, left, start, prefixed)
    return rows


def _content_types(data: bytes, left: list[int]) -> dict[str, str]:
    """``.ext`` and ``/part`` to content type, all in lower case."""
    types: dict[str, str] = {}
    for tag, row in _rows(data, "Types", left):
        kind = row["ContentType"].casefold()
        if not kind.strip():  # would fall back to the Default, or name no type at all
            raise _No("not_office:types")
        _screen(kind)
        key = "." + row["Extension"] if tag == "Default" else row["PartName"]
        if key.casefold() in types:
            raise _No("duplicate")
        types[key.casefold()] = kind
    return types


def _type_of(name: str, types: dict[str, str]) -> str:
    part = "/" + name.casefold()
    found = types.get(part) or types.get("." + part.rpartition(".")[2])
    if not found:
        raise _No("not_office:types")
    return found


def _is_plain(target: str, owner: str) -> bool:
    """Whether every reader takes the target of a relationship of ``owner`` for the same member."""
    if not (target.isascii() and _BOOK_TARGET.fullmatch(target)) or _ODD_ESCAPE.search(target):
        return False
    return target.count("../") <= owner.count("/")  # above the root readers disagree


def _relationships(data: bytes, left: list[int], let: _Let | None = None, owner: str = "") -> list[str]:
    """Screen one .rels part; answer the targets that claim to be the main part."""
    mains: list[str] = []
    for _, row in _rows(data, "Relationships", left):
        target = row["Target"].strip(" ")
        if let is not None:
            if (row["Type"], row["TargetMode"]) == (_LINK_REL, "External") and _WEB.fullmatch(row["Target"]):
                let.links += 1
                continue
            if (row["Type"], row["TargetMode"]) == (_BOOK_REL, "Internal"):
                if _AWAY.match(target):
                    raise _No("external")
                if not _is_plain(target, owner):
                    raise _No("embedded")
                let.hung.append((owner, target))  # judged when every part is known
                continue
        _screen(row["Type"])
        if row["TargetMode"] != "Internal" or _AWAY.match(target):
            raise _No("external")
        if let is not None and let.books and ".xlsx" in (path := unquote(target).casefold()):
            # a workbook used as something else; "report.xlsx.png" is none, when all readers take it for one name
            if path.endswith(".xlsx") or not _is_plain(target, owner):
                raise _No("embedded")
        if _bare(row["Type"]) == _MAIN_REL:
            mains.append(target)
    return mains
