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
"""

import contextlib
import datetime
import gc
import io
import math
import os
import re
import threading
import zipfile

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
MAX_INT = 2**53
MAX_FLOAT = 9.99999999999999e307  # "%.16g" of anything larger may round up to inf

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
                and len(_text(value)) <= MAX_STR)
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


def _build(snapshot):
    import openpyxl
    from openpyxl.styles import Font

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
