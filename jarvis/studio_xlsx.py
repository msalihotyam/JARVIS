"""Excel (.xlsx) producer from structured tables (XLSXOUT1).

render_xlsx(book) -> bytes | studio_deps.Refused. Never raises, no formulas: every str cell
is stored as a string cell, whatever its first character. The input is validated in pure
Python first and copied into a snapshot of exact-type values; only that snapshot is rendered,
so a caller changing book afterwards cannot change the output. Then the studio extra is
required, and only then is openpyxl imported. Output bytes are deterministic: fixed workbook
properties, fixed zip entry timestamps and a fixed zip host system.

Our code writes no file. openpyxl 3.1 writes each worksheet through its own temp file in
tempfile.gettempdir() and removes it again on success; when a render fails, render_xlsx
removes every temp file the library registered during that render (one render at a time).

What reads back (accepted limits):
- float: written as "%.16g", so it reads back equal to float("%.16g" % x) (16 significant
  digits; 0.1 + 0.2 reads back 0.3); an integral float such as 1.0 may read back as int 1.
  Finite floats beyond MAX_FLOAT are refused (bad_input:cell): one plain bound, because near
  the top of the range "%.16g" can round to a text that reads back as inf.
  Ints beyond +-2**53 are refused (bad_input:cell).
- "" reads back as None (Excel has no empty string cell).
- "\\r\\n" and a lone "\\r" are stored as "\\n".
- Text shaped like an OOXML escape "_xHHHH_" gets its "_" escaped as "_x005F_". The read-back
  target is Excel, which decodes the escape and shows the text as written. openpyxl 3.1 does
  not decode inline strings, so it reads such a cell back in the stored form ("_x0041_" ->
  "_x005F_x0041_"). Text that grows past MAX_STR by that escape is refused (bad_input:cell).
- A sheet name is never escaped: one containing "_xHHHH_" (x and hex in any case) is refused
  (bad_input:sheet_name).

load_xlsx(data) -> book | Refused (XLSXLOAD2A): data is untrusted .xlsx bytes (bytes only, at most
MAX_INPUT). validate_zip is the only reader of those bytes: one pass over the central directory,
every local header checked against it, member ranges sorted and refused when they overlap, caps on
member count, declared sizes (MAX_UNZIPPED in all) and ratio, all before the first member is
inflated; then each member is inflated once under a hard bound and kept by name (XLSXLOAD2R:
narrowed AC5). Every .xml/.rels part, at most MAX_PART, goes through a stdlib expat parser run
WITHOUT namespace expansion that resolves prefixes itself and refuses any DTD, entity declaration,
external entity reference, unbound or rebound prefix, and anything over the per-element and
per-part budgets (attributes, prefixed attributes, elements, depth, distinct names), so that parse
and openpyxl's later one are linear in the part. The macro decision reads the parsed
[Content_Types].xml (attribute values and element text) and the part names, never raw bytes.
xl/workbook.xml has one main-namespace sheets element under its workbook root, declaring at most
MAX_SHEETS sheets, each with its relationship (unique non-empty Id) and part present. Each sheet
part is then walked once more (XLSXBOUND1): shared formulas stay inside the grid and, per part,
within MAX_TOTAL_CHARS once copied and translated into every cell they cover, a master inside its
own ref (too_large:formula); per physical row, cell columns strictly increase and row numbers
strictly increase from row to row (not_xlsx:cell_order); a shared-string index lies below the count
of the part the shared-strings content-type override names (not_xlsx:sst_index); nothing nests in a
cell's v or f and a cell has at most one f (not_xlsx:cell) (XLSXBOUND1FIX).
openpyxl then reads, read-only and without macros or external links, a stored zip rebuilt from the
validated XML parts only. The book has the shape render_xlsx takes; formula cells keep
their text; a cell type render_xlsx refuses and anything over the caps above is refused, never cut.
Reasons: bad_input:data, not_xlsx:<check>, too_large:<cap>, macro, bad_input:<field>, load_failed.
"""

import contextlib
import datetime
import gc
import io
import math
import os
import re
import struct
import threading
import zipfile
import zlib
from xml.parsers import expat

from jarvis import studio_deps
from jarvis.studio_deps import Refused

MAX_SHEETS = 20
MAX_NAME = 31
MAX_ROWS = 10_000
MAX_CELLS_PER_ROW = 200
MAX_STR = 32_767
MAX_TOTAL_CELLS = 200_000
MAX_TOTAL_CHARS = 2_000_000
MAX_OUTPUT = 2 * 1024 * 1024
MAX_WIDTH = 60  # column width cap, in characters
WIDTH_MARGIN = 2
MAX_INT = 2**53
MAX_FLOAT = 9.99999999999999e307  # "%.16g" of anything larger may round up to inf
MAX_INPUT = 10 * 1024 * 1024  # bytes handed to load_xlsx, checked before any parse
MAX_UNZIPPED = 16 * 1024 * 1024  # declared total of the member sizes and the inflate budget (zip bomb); narrowed AC5
MAX_PART = 16 * 1024 * 1024  # one XML part handed to the gate or to openpyxl
MAX_MEMBERS = 1000  # central directory entries; a workbook has a few dozen parts
MAX_RATIO = 1100  # declared size over compressed size per member; deflate cannot pass about 1032
MAX_MEMBER_NAME = 255
MAX_MANIFEST = 1024 * 1024  # [Content_Types].xml, kept whole for the macro decision
MAX_NAMESPACE = 256  # one namespace name; openpyxl's parser copies it into each expanded name; OOXML names are under 80
MAX_ATTRS_ELEMENT = 64  # attributes on one element, xmlns included; expat holds all of them at once
MAX_PREFIXED_ATTRS_PART = MAX_ROWS + 10_000  # prefixed non-xmlns attributes per part: x14ac:dyDescent on every row fits; xml: (fixed, short) is not counted
MAX_ELEMENTS_PART = 4 * MAX_TOTAL_CELLS + 2 * MAX_ROWS + 100_000  # c + v/f/is/t per cell, row + ext per row, headroom
MAX_DEPTH = 64  # element nesting per part; OOXML parts stay under 20 levels
MAX_NAMES_PART = 2_000  # distinct raw names (xmlns:p included) and, apart, distinct resolved names per part; parsers cache each one
MAX_TAG_BYTES = 256 * 1024  # bytes fed past the latest parser event (a tag still buffered): expat builds every attribute of a tag before the handler runs
PARSE_CHUNK = 64 * 1024  # bytes per expat Parse call, so MAX_TAG_BYTES is checked while a tag is still buffered

SHEET_KEYS = frozenset({"name", "rows", "header"})
NAME_FORBIDDEN = frozenset("[]:*?/\\")
RESERVED_NAME = "history"
FIXED_TIME = datetime.datetime(2000, 1, 1, 0, 0, 0)  # naive = UTC for openpyxl
FIXED_STAMP = b"2000-01-01T00:00:00Z"
ZIP_TIME = (2000, 1, 1, 0, 0, 0)

# characters XML 1.0 cannot carry (TAB, LF, CR are allowed)
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_ESCAPE = re.compile(r"_(?=x[0-9A-Fa-f]{4}_)")
_NAME_ESCAPE = re.compile(r"_[xX][0-9A-Fa-f]{4}_")  # Excel would decode it: refused, not escaped
_CORE_STAMP = re.compile(rb"(<dcterms:(created|modified)\b[^>]*>)[^<]*(</dcterms:\2>)")
_CORE_LAST_BY = re.compile(rb"<cp:lastModifiedBy\b[^>]*?(?:/>|>[^<]*</cp:lastModifiedBy>)")
_LOCK = threading.Lock()  # one render at a time, so the temp-file register diff is ours
_EOCD = struct.Struct("<4s4H2LH")  # end of central directory record
_CENTRAL = struct.Struct("<4s4x2H4x3L4H6xL")  # central directory file header
_LOCAL = struct.Struct("<4s2x2H4x3L2H")  # local file header
_DESCRIPTOR = struct.Struct("<3L")  # crc, compressed and uncompressed size after the data
_MACRO_WORDS = ("macroenabled", "vbaproject", "macrosheet")  # casefolded; macrosheet is Excel 4.0 macros
_WORKBOOK_TYPES = frozenset({  # the workbook content types openpyxl looks up; macro ones refuse first
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml"})
_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XML_NS = "http://www.w3.org/XML/1998/namespace"
_XMLNS_NS = "http://www.w3.org/2000/xmlns/"
_REL_ID = (_REL_NS, "id")
_SHEETS = (_MAIN_NS, "sheets")
_ROW, _V, _F = (_MAIN_NS, "row"), (_MAIN_NS, "v"), (_MAIN_NS, "f")
_CELL_REF = re.compile("([A-Z]{1,3})([1-9][0-9]{0,6})")  # A1 reference; the digit limit keeps int() small
_DIGITS = re.compile("0*([0-9]{1,9})")  # a shared-string index or count; group 1 drops leading zeros, longer ones are not trusted
_ROW_NUM = re.compile("[1-9][0-9]{0,6}")  # the r of a row
_SHARED_CELL_CHARS = MAX_TOTAL_CHARS // MAX_TOTAL_CELLS  # per cell a shared formula covers: "=" and the cell itself
_SST_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
# F2: translating a master into a cell of its ref adds at most this many chars to each maximal digit run
# (a row moves by at most MAX_ROWS - 1, "1" -> "10000" or "-9998") and to each maximal letter run (a
# column moves by at most MAX_CELLS_PER_ROW - 1 < 26 * 26, one letter more); nothing else grows
_ROW_RUN, _ROW_GROWTH = re.compile(r"\d+"), len(str(MAX_ROWS - 1))
_COL_RUN, _COL_GROWTH = re.compile(r"[^\W\d_]+"), 1


def _bad(field):
    return Refused("bad_input:" + field)


def _text(value):
    """The text as stored: CR/CRLF -> LF, then "_xHHHH_" protected by escaping its "_"."""
    return _ESCAPE.sub("_x005F_", value.replace("\r\n", "\n").replace("\r", "\n"))


def _name_ok(name, seen):
    if type(name) is not str or not 1 <= len(name) <= MAX_NAME:
        return False
    if NAME_FORBIDDEN.intersection(name) or name[0] == "'" or name[-1] == "'":
        return False
    if _XML_INVALID.search(name) or _NAME_ESCAPE.search(name):
        return False
    if len(name.encode("utf-16-le")) // 2 > MAX_NAME:  # Excel counts UTF-16 units
        return False
    key = name.casefold()
    if key == RESERVED_NAME or key in seen:
        return False
    seen.add(key)
    return True


def _cell_ok(value):
    kind = type(value)
    if value is None or kind is bool:
        return True
    if kind is int:
        return -MAX_INT <= value <= MAX_INT
    if kind is float:
        return math.isfinite(value) and abs(value) <= MAX_FLOAT
    if kind is str:
        return (len(value) <= MAX_STR and not _XML_INVALID.search(value)
                and len(_text(value).encode("utf-16-le")) // 2 <= MAX_STR)  # Excel counts UTF-16 units
    return False


def _str_keys(mapping):
    return all(type(key) is str for key in mapping)


def _validate(book):
    """Refused("bad_input:<field>"), else a snapshot [(name, header, rows)] built from copies:
    rows are tuples of exact-type immutable values, so later changes to book cannot reach it."""
    if type(book) is not dict:
        return _bad("sheets")
    book = dict(book)
    if not _str_keys(book) or set(book) != {"sheets"}:
        return _bad("sheets")
    sheets = book["sheets"]
    if type(sheets) is not list:
        return _bad("sheets")
    sheets = list(sheets)  # copy first, then check: the limits hold for what is rendered
    if not 1 <= len(sheets) <= MAX_SHEETS:
        return _bad("sheets")
    snapshot, seen, cells, chars = [], set(), 0, 0
    for sheet in sheets:
        if type(sheet) is not dict:
            return _bad("sheet")
        sheet = dict(sheet)
        if not _str_keys(sheet) or not {"name", "rows"} <= set(sheet) <= SHEET_KEYS:
            return _bad("sheet")
        name = sheet["name"]
        if not _name_ok(name, seen):
            return _bad("sheet_name")
        header = sheet.get("header", False)
        if type(header) is not bool:
            return _bad("header")
        rows = sheet["rows"]
        if type(rows) is not list:
            return _bad("rows")
        rows = list(rows)
        if len(rows) > MAX_ROWS:
            return _bad("rows")
        copied = []
        for row in rows:
            if type(row) is not list:
                return _bad("rows")
            row = tuple(row)
            if len(row) > MAX_CELLS_PER_ROW:
                return _bad("rows")
            cells += len(row)
            if cells > MAX_TOTAL_CELLS:
                return _bad("too_much")
            for value in row:
                if not _cell_ok(value):
                    return _bad("cell")
                if type(value) is str:
                    chars += len(value)
            if chars > MAX_TOTAL_CHARS:
                return _bad("too_much")
            copied.append(row)
        snapshot.append((name, header, tuple(copied)))
    return snapshot


def _normalise(raw):
    """Re-pack the zip with fixed entry times and fixed core.xml stamps (same order, in memory)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "docProps/core.xml":
                data = _CORE_STAMP.sub(lambda m: m.group(1) + FIXED_STAMP + m.group(3), data)
                data = _CORE_LAST_BY.sub(b"", data)
            entry = zipfile.ZipInfo(info.filename, date_time=ZIP_TIME)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o600 << 16
            entry.create_system = 3  # unix, as external_attr says; not the host OS
            dst.writestr(entry, data)
    return out.getvalue()


def _widths(rows):
    """{column: width} from the longest line of cell text (header included) plus WIDTH_MARGIN,
    at most MAX_WIDTH; a column with no text keeps Excel's default width (not listed).
    shortcut: counts characters, so wide (CJK) text gets a narrower column; weigh east-asian width if asked."""
    longest = {}
    for row in rows:
        for c, value in enumerate(row, start=1):
            if value is not None:
                size = max(map(len, str(value).replace("\r", "\n").split("\n")))
                longest[c] = max(longest.get(c, 0), size)
    return {c: min(size + WIDTH_MARGIN, MAX_WIDTH) for c, size in longest.items() if size}


def _build(snapshot):
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    bold = Font(bold=True)
    for name, header, rows in snapshot:
        ws = wb.create_sheet(title=name)
        for r, row in enumerate(rows, start=1):
            for c, value in enumerate(row, start=1):
                first = header and r == 1
                if value is None and not first:
                    continue
                cell = ws.cell(row=r, column=c)
                if type(value) is str:
                    cell.value = _text(value)
                    cell.data_type = "s"  # never "f": text starting with = + - @ stays text
                elif value is not None:
                    cell.value = value
                if first:
                    cell.font = bold
        for c, width in sorted(_widths(rows).items()):
            ws.column_dimensions[get_column_letter(c)].width = width
    props = wb.properties
    props.creator = "JARVIS"
    props.created = FIXED_TIME
    props.modified = FIXED_TIME
    props.lastModifiedBy = None
    buffer = io.BytesIO()
    wb.save(buffer)
    return _normalise(buffer.getvalue())


def _temp_register():
    """openpyxl's list of worksheet temp files (removed there only on success), else []."""
    try:
        from openpyxl.worksheet import _writer
    except ImportError:
        return []
    register = getattr(_writer, "ALL_TEMP_FILES", None)
    return register if type(register) is list else []


def _remove_new_temp_files(register, known):
    for path in [p for p in register if p not in known]:
        with contextlib.suppress(OSError):
            os.remove(path)
        if not os.path.exists(path):  # a file still held open stays listed for openpyxl's atexit
            register.remove(path)


def render_xlsx(book):
    """Workbook bytes for book, or Refused(reason). Never raises; writes no file."""
    try:
        snapshot = _validate(book)
        if isinstance(snapshot, Refused):
            return snapshot
        refused = studio_deps.require("xlsx")
        if refused is not None:
            return refused
        with _LOCK:
            register = _temp_register()
            known = set(register)
            try:
                data = _build(snapshot)
            except Exception:
                data = None
            if data is None:
                gc.collect()  # the failed writer holds its temp file open in a reference cycle
                _remove_new_temp_files(register, known)
                return Refused("render_failed")
        if len(data) > MAX_OUTPUT:
            return Refused("too_large")
        return data
    except Exception:  # any library or unexpected error: typed refusal, nothing partial
        return Refused("render_failed")


class _No(Exception):
    """One refusal reason inside validate_zip; it never leaves this module."""


def _end_record(raw):
    """(member count, central directory start, its end): exactly one end record whose comment
    ends the file, no zip64, one disk, the central directory right before the end record."""
    floor, end, found = max(0, len(raw) - _EOCD.size - 0xFFFF), len(raw), []
    while (pos := raw.rfind(b"PK\x05\x06", floor, end)) >= 0:
        if pos + _EOCD.size <= len(raw) and pos + _EOCD.size + _EOCD.unpack_from(raw, pos)[7] == len(raw):
            found.append(pos)
        end = pos
    if len(found) != 1:
        raise _No("not_xlsx:eocd")
    pos = found[0]
    _, disk, cd_disk, n_disk, n_total, cd_size, cd_offset, _ = _EOCD.unpack_from(raw, pos)
    if 0xFFFF in (n_disk, n_total) or 0xFFFFFFFF in (cd_size, cd_offset) \
            or (pos >= 20 and raw[pos - 20:pos - 16] == b"PK\x06\x07"):
        raise _No("not_xlsx:zip64")
    if disk or cd_disk or n_disk != n_total or cd_offset + cd_size != pos:
        raise _No("not_xlsx:eocd")
    if n_total > MAX_MEMBERS:
        raise _No("too_large:members")
    return n_total, cd_offset, pos


def _member_name(name_bytes, flags):
    """The name as zipfile decodes it (UTF-8 with flag bit 11, else cp437); only a plain relative
    part name passes: no backslash, NUL or colon, no empty, "." or ".." segment."""
    try:
        name = name_bytes.decode("utf-8" if flags & 0x800 else "cp437")
    except UnicodeDecodeError:
        raise _No("not_xlsx:name") from None
    if len(name) > MAX_MEMBER_NAME or any(c in name for c in "\\\x00:") \
            or any(part in ("", ".", "..") for part in name.split("/")):
        raise _No("not_xlsx:name")
    return name


def _extra(extra):
    """Walk an extra field block: a zip64 record (id 1) or a malformed block refuses."""
    pos = 0
    while pos < len(extra):
        if pos + 4 > len(extra):
            raise _No("not_xlsx:extra")
        tag, size = struct.unpack_from("<2H", extra, pos)
        if tag == 1:
            raise _No("not_xlsx:zip64")
        pos += 4 + size
    if pos != len(extra):
        raise _No("not_xlsx:extra")


def _central(raw, count, pos, end):
    """The central directory read in one pass: (name, name bytes, flags, method, crc, compressed
    size, size, local header offset) per member, with every per-member and total cap checked."""
    entries, seen, packed, unpacked = [], set(), 0, 0
    for _ in range(count):
        if pos + _CENTRAL.size > end:
            raise _No("not_xlsx:central")
        sig, flags, method, crc, csize, usize, nlen, xlen, clen, disk, offset = _CENTRAL.unpack_from(raw, pos)
        start, nxt = pos + _CENTRAL.size, pos + _CENTRAL.size + nlen + xlen + clen
        if sig != b"PK\x01\x02" or disk or nxt > end:
            raise _No("not_xlsx:central")
        name_bytes = raw[start:start + nlen]
        name = _member_name(name_bytes, flags)
        if name.casefold() in seen:  # OOXML part names compare case-insensitively
            raise _No("not_xlsx:duplicate")
        seen.add(name.casefold())
        if flags & 0x2041:  # encrypted, strong encryption, masked central directory
            raise _No("not_xlsx:encrypted")
        if method not in (0, 8):
            raise _No("not_xlsx:method")
        if 0xFFFFFFFF in (csize, usize, offset):
            raise _No("not_xlsx:zip64")
        _extra(raw[start + nlen:start + nlen + xlen])
        if method == 0 and csize != usize:
            raise _No("not_xlsx:stored")
        if usize > csize * MAX_RATIO:
            raise _No("too_large:ratio")
        packed, unpacked = packed + csize, unpacked + usize
        entries.append((name, name_bytes, flags, method, crc, csize, usize, offset))
        pos = nxt
    if pos != end:
        raise _No("not_xlsx:central")
    if packed > len(raw):
        raise _No("too_large:packed")
    if unpacked > MAX_UNZIPPED:
        raise _No("too_large:unzipped")
    return entries


def _ranges(raw, entries, limit):
    """The data start of each member. Each local header must repeat its central record; the
    member ranges [offset, end of data and descriptor) sorted by offset must not overlap."""
    spans, starts = [], []
    for _, name_bytes, flags, method, crc, csize, usize, offset in entries:
        if offset + _LOCAL.size > limit:
            raise _No("not_xlsx:local")
        sig, lflags, lmethod, lcrc, lcsize, lusize, nlen, xlen = _LOCAL.unpack_from(raw, offset)
        start = offset + _LOCAL.size + nlen + xlen
        end = start + csize
        if flags & 0x8:  # data descriptor: sizes after the data must equal the central ones
            if (lcrc, lcsize, lusize) not in ((0, 0, 0), (crc, csize, usize)):
                raise _No("not_xlsx:size")
            # both layouts are tried against the central record (an unsigned descriptor's crc may
            # equal the signature): exactly one must match, neither or both refuses
            bare = end + _DESCRIPTOR.size <= limit and _DESCRIPTOR.unpack_from(raw, end) == (crc, csize, usize)
            signed = raw[end:end + 4] == b"PK\x07\x08" and end + 4 + _DESCRIPTOR.size <= limit \
                and _DESCRIPTOR.unpack_from(raw, end + 4) == (crc, csize, usize)
            if bare == signed:
                raise _No("not_xlsx:size")
            end += _DESCRIPTOR.size + (4 if signed else 0)
        elif (lcrc, lcsize, lusize) != (crc, csize, usize):
            raise _No("not_xlsx:size")
        if end > limit:
            raise _No("not_xlsx:local")
        _extra(raw[offset + _LOCAL.size + nlen:start])
        local_ok = sig == b"PK\x03\x04" and not (lflags ^ flags) & 0x809 and lmethod == method \
            and raw[offset + _LOCAL.size:offset + _LOCAL.size + nlen] == name_bytes
        spans.append((offset, end, local_ok))
        starts.append(start)
    prev = 0
    for offset, end, _ in sorted(spans):
        if offset < prev:
            raise _No("not_xlsx:overlap")
        prev = end
    if not all(ok for _, _, ok in spans):
        raise _No("not_xlsx:local")
    return starts


def _inflate(view, method, crc, usize, budget):
    """The member bytes. Deflate output stops at min(size, budget) + 1 bytes whatever the header
    claims (K167); then the stream must end exactly, with the declared size and crc."""
    if method == 8:
        stream = zlib.decompressobj(-zlib.MAX_WBITS)
        try:
            body = stream.decompress(view, min(usize, budget) + 1)
        except zlib.error:
            raise _No("not_xlsx:stream") from None
        if not stream.eof or stream.unconsumed_tail or stream.unused_data:
            raise _No("not_xlsx:stream")
    else:
        body = bytes(view)
    if len(body) != usize or zlib.crc32(body) != crc:
        raise _No("not_xlsx:size")
    return body


def _refuse_doctype(*_):
    raise _No("not_xlsx:dtd")


def _refuse_entity(*_):
    raise _No("not_xlsx:dtd")


def _refuse_external(*_):
    raise _No("not_xlsx:dtd")


def _gate(body, visit=None, text=None, close=None):
    """Parse one XML part with stdlib expat (K182) WITHOUT namespace expansion: no name is ever
    built from a namespace URI. Tag and attribute names stay the raw prefixed names and the gate
    resolves each prefix itself from the xmlns / xmlns:p attributes of the element and its
    ancestors. A DOCTYPE, an entity declaration or an external entity reference refuses; so do an
    unbound or reserved prefix, an empty xmlns:p, two attributes that resolve to one name and a
    namespace name over MAX_NAMESPACE. The budgets MAX_ATTRS_ELEMENT, MAX_PREFIXED_ATTRS_PART,
    MAX_ELEMENTS_PART, MAX_DEPTH and MAX_NAMES_PART (raw names and resolved names, each) are
    checked in the start handler and stop the parse at once. The part is fed in PARSE_CHUNK
    pieces and a tag still buffered more than MAX_TAG_BYTES past the latest event refuses before
    expat builds its attributes. So the cost of this parse and of openpyxl's later
    namespace-expanded parse of the same bytes is linear in the part. Parser events only, never a
    byte search (K239).
    visit(path, name, attrs) sees each element: path holds the resolved ancestor names, a name is
    (namespace or None, local), attrs maps (namespace, local) for a prefixed attribute and the
    plain name for an unprefixed one. A text list collects every attribute value and all text.
    close(path, name) sees each end tag, path again without the closed element."""
    parser = expat.ParserCreate()
    parser.ordered_attributes = True
    parser.StartDoctypeDeclHandler = _refuse_doctype
    parser.EntityDeclHandler = _refuse_entity
    parser.ExternalEntityRefHandler = _refuse_external
    scope, opened, path, names, raw = {"xml": [_XML_NS]}, [], [], set(), set()
    count = [0, 0]  # elements, prefixed attributes
    last = [0]  # byte index of the latest parser event

    def resolve(raw, element):
        prefix, colon, local = raw.partition(":")
        if not colon:  # the default namespace applies to element names only
            return (scope[""][-1] if element and scope.get("") else None), raw
        if not prefix or not local or ":" in local or not scope.get(prefix):
            raise _No("not_xlsx:namespace")
        return scope[prefix][-1], local

    def start(tag, flat):
        last[0] = parser.CurrentByteIndex
        count[0] += 1
        if count[0] > MAX_ELEMENTS_PART:
            raise _No("too_large:elements")
        if len(path) >= MAX_DEPTH:
            raise _No("too_large:depth")
        if len(flat) > 2 * MAX_ATTRS_ELEMENT:
            raise _No("too_large:attributes")
        raw.add(tag)
        raw.update(flat[::2])
        if len(raw) > MAX_NAMES_PART:
            raise _No("too_large:names")
        declared, plain = [], []
        for key, value in zip(flat[::2], flat[1::2]):
            if key != "xmlns" and not key.startswith("xmlns:"):
                plain.append((key, value))
                continue
            prefix = key[6:]
            if len(value) > MAX_NAMESPACE:
                raise _No("too_large:namespace")
            if key != "xmlns" and (not prefix or ":" in prefix or prefix in ("xml", "xmlns") or not value) \
                    or value in (_XML_NS, _XMLNS_NS):
                raise _No("not_xlsx:namespace")
            scope.setdefault(prefix, []).append(value or None)  # xmlns="" undeclares the default
            declared.append(prefix)
        opened.append(declared)
        attrs = {}
        for key, value in plain:
            uri, local = resolve(key, False)
            name = key if uri is None else (uri, local)
            if name in attrs:
                raise _No("not_xlsx:namespace")
            if uri not in (None, _XML_NS):  # xml: is fixed and short; xml:space sits on many strings
                count[1] += 1
            attrs[name] = value
        if count[1] > MAX_PREFIXED_ATTRS_PART:
            raise _No("too_large:prefixed")
        name = resolve(tag, True)
        names.add(name)
        names.update(attrs)
        if len(names) > MAX_NAMES_PART:
            raise _No("too_large:names")
        if text is not None:
            text.append("\n" + "\n".join(flat[1::2]) + "\n")
        if visit is not None:
            visit(path, name, attrs)
        path.append(name)

    def end(tag):
        last[0] = parser.CurrentByteIndex
        for prefix in opened.pop():
            scope[prefix].pop()
        name = path.pop()
        if close is not None:
            close(path, name)

    def chars(data):
        last[0] = parser.CurrentByteIndex
        if text is not None:
            text.append(data)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    try:
        for at in range(0, len(body), PARSE_CHUNK):
            parser.Parse(body[at:at + PARSE_CHUNK], False)
            if min(len(body), at + PARSE_CHUNK) - last[0] > MAX_TAG_BYTES:
                raise _No("too_large:attributes")
        parser.Parse(body[:0], True)
    except expat.ExpatError:
        raise _No("not_xlsx:xml") from None


def _content_types(xml, names):
    """The [Content_Types].xml records. The macro decision reads only the parsed content types
    (attribute values and element text) and the part names, never raw bytes (K239)."""
    body = xml.get("[Content_Types].xml")
    if body is None:
        raise _No("not_xlsx:content_types")
    if len(body) > MAX_MANIFEST:
        raise _No("too_large:manifest")
    text, records, bad = [], [], []

    def visit(path, name, attrs):
        # openpyxl reads the children of the root by local name, so only the two record kinds in
        # the content-types namespace, directly under a content-types root, may be there
        if not path:
            ok = name == (_CT_NS, "Types")
        else:
            ok = len(path) == 1 and name in ((_CT_NS, "Default"), (_CT_NS, "Override"))
            if ok:
                records.append((name[1], attrs))
                if len(records) > 2 * MAX_MEMBERS:
                    raise _No("too_large:records")
        if not ok:
            bad.append(name)

    _gate(body, visit, text)
    if any(word in "\n".join([*names, "".join(text)]).casefold() for word in _MACRO_WORDS):
        raise _No("macro")
    if bad:
        raise _No("not_xlsx:content_types")  # a child element's text would be read as a value
    return records


def _sheets(xml, records):
    """Z3: the workbook part's root is the main-namespace workbook with exactly one main-namespace
    sheets element as a direct child (a sheets element of another namespace there refuses, as
    openpyxl reads children by local name; one deeper, as in extLst, is ignored). Every child of
    it is a declaration (openpyxl takes them all), has no child element and is bounded before
    openpyxl sees it; each names by r:id, matched as (namespace, local name), a relationship that is a direct child
    of the rels root, has a non-empty unique Id and points at a part present in the file."""
    pins = [attrs for local, attrs in records
            if local == "Override" and attrs.get("ContentType") in _WORKBOOK_TYPES]
    if len(pins) != 1 or pins[0].get("PartName") != "/xl/workbook.xml" or "xl/workbook.xml" not in xml:
        raise _No("not_xlsx:workbook")
    seen, found, rels = [], [], {}

    def workbook(path, name, attrs):
        if not path and name != (_MAIN_NS, "workbook") or len(path) == 1 and name[1] == "sheets" \
                and (name != _SHEETS or seen):
            raise _No("not_xlsx:workbook")
        if len(path) == 1 and name == _SHEETS:
            seen.append(name)
        elif len(path) >= 2 and path[1] == _SHEETS:
            # openpyxl takes every child of sheets, whatever its name, as a declaration and would
            # read a child's own children as its fields: each child counts, none may hold one
            if len(path) > 2 or name[1] == "sheets":
                raise _No("not_xlsx:workbook")
            found.append(attrs)
            if len(found) > MAX_SHEETS:
                raise _No("too_large:sheets")

    def relationship(path, name, attrs):
        # openpyxl takes every direct child of the root as a Relationship, so nothing else may be there
        if (len(path), name) not in ((0, (_PKG_REL_NS, "Relationships")), (1, (_PKG_REL_NS, "Relationship"))):
            raise _No("not_xlsx:rels")
        if path:
            if not attrs.get("Id") or attrs["Id"] in rels:
                raise _No("not_xlsx:rels")
            rels[attrs["Id"]] = attrs
            if len(rels) > 2 * MAX_MEMBERS:
                raise _No("too_large:records")

    _gate(xml["xl/workbook.xml"], workbook)
    if len(seen) != 1:
        raise _No("not_xlsx:workbook")
    if "xl/_rels/workbook.xml.rels" in xml:
        _gate(xml["xl/_rels/workbook.xml.rels"], relationship)
    parts = []
    for attrs in found:
        rel = rels.get(attrs.get(_REL_ID)) or {}
        target = rel.get("Target", "")
        part = target[1:] if target.startswith("/") else "xl/" + target
        if not rel or rel.get("TargetMode") == "External" or part not in xml:
            raise _No("not_xlsx:sheet_target")
        parts.append(part)
    return parts


def _coordinate(ref):
    """(row, column) of an A1 cell reference, or None when ref is not one."""
    match = _CELL_REF.fullmatch(ref)
    if match is None:
        return None
    column = 0
    for letter in match.group(1):
        column = column * 26 + ord(letter) - 64
    return int(match.group(2)), column


def _shared_strings(xml, records):
    """X3: how many shared strings openpyxl may index, None without a shared-strings part: the part
    is the one the first shared-strings Override of [Content_Types].xml names (openpyxl's lookup),
    counted as its main-namespace si elements (openpyxl collects them at any depth), never more than
    a declared uniqueCount or count."""
    names = [attrs.get("PartName", "") for local, attrs in records
             if local == "Override" and attrs.get("ContentType") == _SST_TYPE]
    body = xml.get(names[0][1:]) if names else None
    if body is None:
        return None  # no part, or one openpyxl cannot read as XML here: no index is valid
    found, declared = [0], []

    def visit(path, name, attrs):
        if name == (_MAIN_NS, "si"):
            found[0] += 1
        elif not path:
            for key in ("uniqueCount", "count"):
                digits = _DIGITS.fullmatch(attrs.get(key, ""))
                if digits:
                    declared.append(int(digits.group(1)))

    _gate(body, visit)
    return min([found[0], *declared])


def _cells(body, strings):
    """X1-X3 over one worksheet part, before openpyxl reads it. openpyxl takes every child of a
    main-namespace row as a cell and the v and f children of a cell by name; no element may sit
    inside such a v or f. X2: the r of a cell is an A1 reference and the references strictly
    increase in document order (row, then column), so none repeats or goes back; a cell without
    r is not checked; per physical row the cell r's share one row number (the row's own r when it
    has one), columns strictly increase inside the row and row numbers strictly increase from row
    to row; a row inside a row refuses. X3: the v of a t="s" cell is a decimal index (leading zeros
    allowed) below the shared-string count; with no shared-strings part none is, and a t="s" cell
    with no direct v refuses when it closes. X1: openpyxl copies the master text of a shared
    formula into every cell naming its si, wherever that cell is, and reads only the first direct f
    of a cell (a second one refuses). So a shared f sits in a cell with r and has an si; the first f
    of an si is its master, has non-empty text and a ref inside the grid, and its cell lies in that
    ref; every later one has no ref and no text and its cell lies inside the master's ref. Over the
    masters of the part, cells in ref times _shared_charge(text) stays within MAX_TOTAL_CHARS."""
    buf, cells, masters = [], {}, {}
    state = {"prev": 0, "row": None, "col": 0, "open": None, "total": 0}

    def visit(path, name, attrs):
        if state["open"] is not None:
            raise _No("not_xlsx:cell")  # openpyxl would read only the text before it
        del buf[:]  # only the text of the v or f now open is kept
        if name == _ROW:
            if _ROW in path:
                raise _No("not_xlsx:cell")  # no single physical row to order its cells by
            at = attrs.get("r")
            if at is not None:
                if not _ROW_NUM.fullmatch(at) or int(at) <= state["prev"]:
                    raise _No("not_xlsx:cell_order")
                at = state["prev"] = int(at)
            state["row"], state["col"] = at, 0
        elif path and path[-1] == _ROW:
            at = attrs.get("r")
            if at is not None:
                at = _coordinate(at)
                if at is None or at[1] <= state["col"] or (
                        at[0] != state["row"] if state["row"] is not None else at[0] <= state["prev"]):
                    raise _No("not_xlsx:cell_order")
                state["row"] = state["prev"] = at[0]
                state["col"] = at[1]
            cells[len(path)] = [at, attrs.get("t"), False, False]  # r, t, has a direct v, has a direct f
        elif len(path) >= 2 and path[-2] == _ROW and name in (_V, _F):
            cell = cells[len(path) - 1]
            if name == _F and cell[3]:
                raise _No("not_xlsx:cell")  # openpyxl reads only the first f
            cell[2 if name == _V else 3] = True
            box = _shared(attrs, cell[0], masters) if name == _F and attrs.get("t") == "shared" else None
            state["open"] = name, cell[1], box

    def close(path, name):
        if path and path[-1] == _ROW and state["open"] is None:
            if cells[len(path)][1] == "s" and not cells[len(path)][2]:
                raise _No("not_xlsx:sst_index")
            return
        if state["open"] is None or len(path) < 2 or path[-2] != _ROW:
            return
        _, kind, box = state["open"]
        state["open"], value = None, "".join(buf)
        if name == _V and kind == "s":
            digits = _DIGITS.fullmatch(value)
            if strings is None or not digits or int(digits.group(1)) >= strings:
                raise _No("not_xlsx:sst_index")
        elif box == "use":
            if value:
                raise _No("too_large:formula")  # openpyxl would take it as a new master
        elif box is not None:
            if not value:
                raise _No("too_large:formula")  # openpyxl has no text to share
            state["total"] += (box[2] - box[0] + 1) * (box[3] - box[1] + 1) * _shared_charge(value)
            if state["total"] > MAX_TOTAL_CHARS:
                raise _No("too_large:formula")

    _gate(body, visit, buf, close)


def _shared_charge(text):
    """F2: an upper bound on the chars one cell of a shared master's ref gets from it: the text,
    the growth translation can add to its maximal digit and letter runs (every lengthened row or
    column piece is one of them; quoted text and absolute refs are counted too, which only
    over-charges), and _SHARED_CELL_CHARS."""
    return (len(text) + _ROW_GROWTH * len(_ROW_RUN.findall(text))
            + _COL_GROWTH * len(_COL_RUN.findall(text)) + _SHARED_CELL_CHARS)


def _shared(attrs, at, masters):
    """X1 for one shared f in the cell at: the master's ref box (row, col, row, col), or "use"."""
    si, ref = attrs.get("si"), attrs.get("ref")
    if at is None or si is None:
        raise _No("too_large:formula")  # openpyxl would place it at no known cell
    if ref is None:
        box = masters.get(si)
        if box is None or not (box[0] <= at[0] <= box[2] and box[1] <= at[1] <= box[3]):
            raise _No("too_large:formula")
        return "use"
    first, colon, end = ref.partition(":")
    first, end = _coordinate(first), _coordinate(end if colon else first)
    if si in masters or first is None or end is None or first[0] > end[0] or first[1] > end[1] \
            or end[0] > MAX_ROWS or end[1] > MAX_CELLS_PER_ROW \
            or not (first[0] <= at[0] <= end[0] and first[1] <= at[1] <= end[1]):
        raise _No("too_large:formula")  # a second master, a ref off the grid, or a master outside its ref
    masters[si] = box = (*first, *end)
    return box


def validate_zip(raw):
    """Z1, the only entry from untrusted bytes: {part name: bytes}, each member inflated at most
    once and kept for reuse, or Refused(reason). Any ambiguity refuses the whole file."""
    try:
        if type(raw) is not bytes or len(raw) > MAX_INPUT:
            raise _No("bad_input:data")
        count, cd_start, cd_end = _end_record(raw)
        entries = _central(raw, count, cd_start, cd_end)
        starts = _ranges(raw, entries, cd_start)
        view, manifest, budget = memoryview(raw), {}, MAX_UNZIPPED
        for (name, _, _, method, crc, csize, usize, _), start in zip(entries, starts):
            manifest[name] = body = _inflate(view[start:start + csize], method, crc, usize, budget)
            budget -= len(body)
        xml = {name: body for name, body in manifest.items() if name.casefold().endswith((".xml", ".rels"))}
        for body in xml.values():  # every part openpyxl may read from the rebuilt zip
            if len(body) > MAX_PART:
                raise _No("too_large:part")
            _gate(body)
        records = _content_types(xml, manifest)
        parts = _sheets(xml, records)
        strings = _shared_strings(xml, records)
        for part in parts:
            _cells(xml[part], strings)
        return manifest
    except _No as no:
        return Refused(no.args[0])
    except Exception:  # a malformed structure no named check caught: still a refusal
        return Refused("not_xlsx:error")


def _rebuild(manifest):
    """A stored zip of the validated XML parts only: openpyxl never sees the untrusted archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as out:
        for name, body in manifest.items():
            if name.casefold().endswith((".xml", ".rels")):
                out.writestr(zipfile.ZipInfo(name, date_time=ZIP_TIME), body)
    return buf.getvalue()


def _read(wb):
    """The book of an openpyxl read-only workbook, or Refused. Counts while reading, so a sheet
    with a million rows is refused without being held in memory."""
    sheets = wb.worksheets
    if [ws.title for ws in sheets] != list(wb.sheetnames) or not 1 <= len(sheets) <= MAX_SHEETS:
        return _bad("sheets")  # a chart sheet is not a table: refused, not dropped
    out, cells, chars = [], 0, 0
    for ws in sheets:
        ws.reset_dimensions()  # a stored dimension can be wrong; read every stored cell
        rows = []
        for row in ws.iter_rows(values_only=True):
            if len(rows) == MAX_ROWS:
                return _bad("rows")
            cells += len(row)
            if cells > MAX_TOTAL_CELLS:
                return _bad("too_much")
            for value in row:
                if type(value) is str:
                    if len(value) > MAX_STR:
                        return _bad("cell")
                    chars += len(value)
            if chars > MAX_TOTAL_CHARS:
                return _bad("too_much")
            rows.append(list(row))
        out.append({"name": ws.title, "rows": rows})
    book = {"sheets": out}
    snapshot = _validate(book)  # names, cell types, row widths and totals as render_xlsx takes them
    return snapshot if isinstance(snapshot, Refused) else book


def load_xlsx(data):
    """The book in data (untrusted .xlsx bytes), or Refused(reason). Never raises; reads no file."""
    try:
        manifest = validate_zip(data)
        if isinstance(manifest, Refused):
            return manifest
        refused = studio_deps.require("xlsx")
        if refused is not None:
            return refused
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(_rebuild(manifest)), read_only=True, keep_vba=False,
                                    keep_links=False, data_only=False)
        try:
            return _read(wb)
        finally:
            wb.close()
    except Exception:  # any library or unexpected error
        return Refused("load_failed")
