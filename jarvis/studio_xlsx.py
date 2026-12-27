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
A sheet's relationship is of the worksheet Type (not_xlsx:sheet_type); a number format is at most
MAX_FORMAT_CODE long and, times the cell formats, within MAX_FORMAT_WORK (too_large:format_code,
too_large:formats) (XLSXDERIVE1). A date, time or duration cell reads as its ISO 8601 text.
Reasons: bad_input:data, not_xlsx:<check>, too_large:<cap>, macro, bad_input:<field>, load_failed.

derive_xlsx(data, steps) -> bytes | Refused (XLSXDERIVE1): a changed copy of an untrusted .xlsx, by the
steps of xlsx_edit. After validate_zip, _editable refuses what openpyxl would drop in silence, and the
loaded workbook must hold as many cells, rules, names and tables as the file, and each cell value and
header or footer text as it would be written must be the one of the file (_kept, _header_text), else
not_editable:lost (XLSXDERIVE1FIX): a number that is not finite, serial 60 as a date, an escaped "_x000D_",
an ISO date cell (t="d"), a header text outside a section. The same for formulas (XLSXDERIVE1FIX2): the
text must be equal, a CR refuses, and a shared formula, which openpyxl copies into its other cells,
takes only the tokens of _span: a defined name in one refuses. openpyxl's warnings quote cells: silenced.
openpyxl's tokenizer scans the rest of a shared formula at each "[", so before the load a formula is at
most MAX_FORMULA long (too_large:formula) and all shared ones, each further cell like its master, cost at
most MAX_FORMULA_WORK (too_large:formulas) (XLSXDERIVE1FIX3).
After the save the source and the result are read by the same reader (_facts) and compared
(_untouched): each cell no step names (value with an empty text told apart from none, formula, format;
a text of only spaces loses its xml:space, so it refuses too),
the formats of rows and columns, the merged ranges, and each conditional format and validation with its
ranges in their order; a difference is not_editable:lost (XLSXDERIVE1FIX4), and so are dxfs over
MAX_DXF_ITEMS, all together, or MAX_DXF_DEPTH, and fonts, fills, borders and cell formats over
MAX_STYLE_WORK, before any comparison (XLSXDERIVE1FIX9). Before the load the records of the styles
part are counted, an empty one like a full one: over MAX_CELL_FORMATS, MAX_STYLE_RECORDS or
MAX_STYLE_ELEMENTS it is too_large:part (XLSXDERIVE1FIX10). not_editable:lost too are the format of a written
cell, the links (cell, target, place) and the column widths; each number no step names stays the same
double, also under a date (_same writes the digits openpyxl would cut) (XLSXDERIVE1FIX5).
Every dxf that an attribute of any part refers to (_looks: a table style, a table and its columns, a
color filter) is compared like the one of a rule; openpyxl drops a bold, italic or underline that says off
and an alignment of 0, so a table or table style with one refuses. A cell a step makes gets the whole
style of its row, else of its column (_inherit), and is compared with it (XLSXDERIVE1RL).
The attributes of workbookPr, calcPr and each workbookView (_settings) and the name, type and value of each
custom property are compared too; a property linked to a cell (linkTarget) is not_editable:content
(XLSXDERIVE1RLFIX). Each defined name of the file (_names) is compared by sheet, name and its references in
their order (XLSXDERIVE1RLFIX2): openpyxl sorts the ranges of a print area, writes a repeated one once and
puts the title rows before the columns, so a file that says it another way refuses. It writes the name
_FilterDatabase from the sheet's filter: one with no filter would be lost and refuses, and one it adds for
a filter without a name is accepted, the source loses nothing (XLSXDERIVE1RLFIX3).
Every other attribute of a defined name (a comment, hidden) and the height, hidden, outline level and
collapsed mark of each row and column are compared, a custom property of type r8 as the same double, and a
worksheet that repeats an element the schema allows once is not_editable:content (XLSXDERIVE1RLFIX4).
Dates stay dates. Not kept, and accepted: stored formula results (Excel calculates them on opening),
the application properties, author stamps (fixed as in render_xlsx), what Excel notes about itself in
the extension lists of the workbook and the styles, in a header or footer all but one font, size and
color per section, backupFile, filterPrivacy, updateLinks and defaultThemeVersion of the workbook, the
format of a blank cell hidden in a merged range, the aca and ca marks of an array formula, whether Excel
fitted a column width itself (customWidth); a row height it fitted is said, see Derived.heights. A number
a step writes is stored as the same double. The limits of the dxfs are checked after the load. calcId and
fullCalcOnLoad are for the calculation on opening. The creator of the source stays.
_quiet leaves its warnings filter in place for the process.
Four things of a sheet are dropped knowingly (XLSXREAL2), each only in the form that holds nothing of the
user's: the printer settings of a file that was printed, a drawing part that is a root alone (as Google
Sheets writes one), phoneticPr and ignoredErrors. A second relationship to such a part, one that leads out
of the file or to a name another part would have, a relationship the sheet does not use, a part with
relationships of its own and a drawing with anything in it refuse. A workbook without a calcPr gets one,
so that the calculation on opening can be asked for. derive_report does the same work and says which of
these happened: Derived(data, dropped, added, landed, heights), dropped as (sheet name, kind) in the order of the
sheets, landed as a Landing for each place a step wrote to, in order. read_cells(data) reads the cells of a
file with their kinds, so that a caller can hold the copy against the source and the landings.
More reasons: not_editable:relation, :part, :content, :names, :lost, edit_failed, too_large, and those of
xlsx_edit.apply_steps.
"""

import bisect
import collections
import contextlib
import copy
import datetime
import decimal
import gc
import io
import math
import os
import posixpath
import re
import struct
import threading
import warnings
import zipfile
import zlib
from dataclasses import dataclass
from xml.parsers import expat

from jarvis import studio_deps, xlsx_edit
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
MAX_FORMAT_CODE = 255  # characters of one number format, the longest Excel knows
MAX_FORMAT_WORK = 1_000_000  # longest number format times the xf records of the styles part
MAX_DXF_ITEMS = 20_000  # elements plus attributes of all dxfs of a file derive_xlsx takes; 500 dxfs with font, number format, fill and border have 18,000
MAX_DXF_DEPTH = 32  # their nesting, the dxf not counted
MAX_STYLE_WORK = 500_000  # the same for all fonts, fills, borders and cell formats, each element counted once per level down to it; about 30,000 cell formats as Excel writes them
MAX_CELL_FORMATS = 65_000  # cell formats (cellXfs) of a file derive_xlsx takes, about Excel's own limit
MAX_STYLE_RECORDS = 20_000  # records of each other table in _STYLE_TABLES
MAX_STYLE_ELEMENTS = 400_000  # elements of its whole styles part
MAX_FORMULA = 8192  # characters of one formula derive_xlsx takes, Excel's limit
MAX_FORMULA_WORK = 3_000_000  # sum over the cells with a shared formula of (count of "[" + 1) times length, of the master for the others; openpyxl's tokenizer is quadratic in "[" and slow on the rest
MAX_PRINT_TEXT = 2_000  # characters of one print area or print titles name; openpyxl's pattern is quadratic
MAX_HEADER_TEXT = 255  # characters of one header or footer, Excel's limit; openpyxl's pattern is cubic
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
_SHEET_REL = _REL_NS + "/worksheet"
# derive_xlsx: relationship Type -> the only part name openpyxl reads (or rewrites) that kind under
_ROOT_PARTS = {
    _REL_NS + "/officeDocument": "xl/workbook.xml",
    _PKG_REL_NS + "/metadata/core-properties": "docProps/core.xml",
    _REL_NS + "/extended-properties": "docProps/app.xml",
    _REL_NS + "/custom-properties": "docProps/custom.xml"}
_BOOK_PARTS = {
    _REL_NS + "/styles": "xl/styles.xml",
    _REL_NS + "/theme": "xl/theme/theme1.xml",
    _REL_NS + "/sharedStrings": "xl/sharedStrings.xml",
    _REL_NS + "/calcChain": "xl/calcChain.xml"}  # not rewritten: a cache Excel builds again
# derive_xlsx: the children of a worksheet and of the workbook that openpyxl writes back; the last
# four of the workbook hold only what Excel notes about itself
_KEPT_SHEET = frozenset((_MAIN_NS, name) for name in (
    "sheetPr", "dimension", "sheetViews", "sheetFormatPr", "cols", "sheetData", "sheetProtection",
    "autoFilter", "mergeCells", "conditionalFormatting", "dataValidations", "hyperlinks",
    "printOptions", "pageMargins", "pageSetup", "headerFooter", "rowBreaks", "colBreaks", "tableParts"))
# derive_xlsx: what a sheet loses knowingly. The two children that only say how Excel shows it, and the two
# relationship Types with the element that uses the relationship and the only name of the part
_SPARE = {(_MAIN_NS, "phoneticPr"): "phonetic", (_MAIN_NS, "ignoredErrors"): "ignored_errors"}
_DRAWING = (_MAIN_NS, "drawing")
_SPACE = " \t\r\n"  # what XML calls white space; str.strip() alone takes U+00A0 and U+3000 too
_FLAG = re.compile("[ \t\r\n]*(?:0|1|true|false)[ \t\r\n]*")
# every attribute the schema gives a dropped element, with its form; the first of each (not of drawing) must be there.
# The schema collapses white space in a list, a number and a flag, and keeps it in the two enumerations
_SPARE_ATTRS = {
    "phoneticPr": {"fontId": re.compile("[ \t\r\n]*[0-9]{1,10}[ \t\r\n]*"),
                   "type": re.compile("halfwidthKatakana|fullwidthKatakana|Hiragana|noConversion"),
                   "alignment": re.compile("noControl|left|center|distributed")},
    "ignoredErrors": {},
    "ignoredError": {"sqref": re.compile("[ \t\r\n]*{0}(?:[ \t\r\n]+{0})*[ \t\r\n]*".format(
        "(?:[A-Z]{1,3}[0-9]{1,7}(?::[A-Z]{1,3}[0-9]{1,7})?|[A-Z]{1,3}:[A-Z]{1,3}|[0-9]{1,7}:[0-9]{1,7})")),
                     **dict.fromkeys(("evalError", "twoDigitTextYear", "numberStoredAsText", "formula", "formulaRange",
                                      "unlockedFormula", "emptyCellReference", "listDataValidation",
                                      "calculatedColumn",  # and the one mark newer Excel adds in its own namespace
                                      ("http://schemas.microsoft.com/office/spreadsheetml/2018/08/main",
                                       "misleadingFormat")), _FLAG)},
    "drawing": {_REL_ID: re.compile(".*", re.DOTALL)}}  # compared with the relationship
_SPARE_PARTS = {
    _REL_NS + "/printerSettings": (
        "printer_settings", (_MAIN_NS, "pageSetup"), re.compile(r"xl/printerSettings/printerSettings[0-9]+\.bin")),
    _REL_NS + "/drawing": ("empty_drawing", _DRAWING, re.compile(r"xl/drawings/drawing[0-9]+\.xml"))}
_PRINTER_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.printerSettings"
_DRAWING_ROOT = ("http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing", "wsDr")
_HEADER = (_MAIN_NS, "headerFooter")
_HEADERS = frozenset((_MAIN_NS, when + where) for when in ("odd", "even", "first") for where in ("Header", "Footer"))
# the only elements of a worksheet with text of their own, as the names on the way down to each
_SHEET_TEXTS = frozenset({
    ("sheetData", "row", "c", "f"), ("sheetData", "row", "c", "v"), ("sheetData", "row", "c", "is", "t"),
    ("conditionalFormatting", "cfRule", "formula"), ("dataValidations", "dataValidation", "formula1"),
    ("dataValidations", "dataValidation", "formula2"), *(("headerFooter", name) for _, name in _HEADERS)})
_ESCAPED = re.compile("_x([0-9A-Fa-f]{4})_")  # one character in the text of a file
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
# a header text: group 1 is a font, size or color, group 2 the start of a section, else shown as it is
_HEADER_CODE = re.compile(
    r"""(&"[^"]*"|&[0-9]+\ ?|&K(?:[0-9A-Fa-f]{6}|[0-9]{2}[+-][0-9]{3}))|&([LCR])|&.|.""", re.DOTALL)
# a shared formula: the names of functions, and the operands openpyxl moves right or not at all
_FUNCTION = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*\(")
_REFERENCE = re.compile(
    r"(?:(?:'(?:[^']|'')+'|(?:[^'!,:$\s#]+:)?[^'!,:$\s#]+)!)?({0}{1}(?::{0}{1})?|{0}:{0}|{1}:{1})".format(
        r"\$?[A-Za-z]{1,3}", r"\$?[1-9][0-9]{0,6}"))
_REFERENCE_END = re.compile(r"(\$?)([A-Za-z]+)(?:(\$?)([0-9]+))?|(\$?)([0-9]+)")
_STRUCTURED = re.compile(r"[^\W\d][\w.]*\[(?:[^\[\]:!]|\[[^\[\]:!]*\](?::(?=\[))?)*\]|\[[^\[\]:!]*\]")
_GRID_ROWS, _GRID_COLUMNS = 1048576, 16384
_KEPT_BOOK = frozenset({"workbookPr", "workbookProtection", "bookViews", "sheets", "definedNames", "calcPr",
                        "fileVersion", "revisionPtr", "AlternateContent", "extLst"})
_SHEETS = (_MAIN_NS, "sheets")
_NAME_COMMA = re.compile("('[^']*')|,")  # group 1: a quoted stretch, its commas split nothing
_PRINT_SHEET = r"(?:'(?:[^',]|'')+'|[^'!,:$\s]+)!"
_PRINT_AREA = re.compile(r"{0}{1}(?:,{0}{1})*".format(
    _PRINT_SHEET, r"\$[A-Z]{1,3}\$[0-9]{1,7}(?::\$[A-Z]{1,3}\$[0-9]{1,7})?"))
_PRINT_TITLE = re.compile(r"!\$(?:[0-9]{1,7}:\$[0-9]{1,7}|[A-Z]{1,3}:\$[A-Z]{1,3})(?:,|$)")
_PRINT_TITLES = re.compile(r"{0}{1}|{0}{2}|{0}{1},{0}{2}|{0}{2},{0}{1}".format(
    _PRINT_SHEET, r"\$[0-9]{1,7}:\$[0-9]{1,7}", r"\$[A-Z]{1,3}:\$[A-Z]{1,3}"))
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


def _workbook(snapshot):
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
    return wb


def _build(wb):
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


def _saved(make, failed):
    """The bytes of the workbook make() returns, or Refused(failed / "too_large")."""
    with _LOCK:
        register = _temp_register()
        known = set(register)
        try:
            data = _build(make())
            return data if len(data) <= MAX_OUTPUT else Refused("too_large")
        except Exception:
            pass  # cleaned up below, once the traceback no longer holds the writer
        gc.collect()  # the failed writer holds its temp file open in a reference cycle
        _remove_new_temp_files(register, known)
        return Refused(failed)


def render_xlsx(book):
    """Workbook bytes for book, or Refused(reason). Never raises; writes no file."""
    try:
        snapshot = _validate(book)
        if isinstance(snapshot, Refused):
            return snapshot
        refused = studio_deps.require("xlsx")
        if refused is not None:
            return refused
        return _saved(lambda: _workbook(snapshot), "render_failed")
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


def _relations(body):
    """{Id: attributes} of one .rels part, {} without one."""
    rels = {}

    def visit(path, name, attrs):
        # openpyxl takes every direct child of the root as a Relationship, so nothing else may be there
        if (len(path), name) not in ((0, (_PKG_REL_NS, "Relationships")), (1, (_PKG_REL_NS, "Relationship"))):
            raise _No("not_xlsx:rels")
        if path:
            if not attrs.get("Id") or attrs["Id"] in rels:
                raise _No("not_xlsx:rels")
            rels[attrs["Id"]] = attrs
            if len(rels) > 2 * MAX_MEMBERS:
                raise _No("too_large:records")

    if body is not None:
        _gate(body, visit)
    return rels


def _styles(body):
    """openpyxl matches the number format of every cell format against patterns whose time grows with
    the square of its length, on each load: the length is capped, and so is longest length times xf
    count. Every formatCode and every xf counts, wherever it sits."""
    longest, formats = 0, 0

    def visit(path, name, attrs):
        nonlocal longest, formats
        longest = max(longest, len(attrs.get("formatCode", "")))
        if longest > MAX_FORMAT_CODE:
            raise _No("too_large:format_code")
        formats += name[1] == "xf"

    _gate(body, visit)
    if longest * formats > MAX_FORMAT_WORK:
        raise _No("too_large:formats")


def _sheets(xml, records):
    """Z3: the workbook part's root is the main-namespace workbook with exactly one main-namespace
    sheets element as a direct child (a sheets element of another namespace there refuses, as
    openpyxl reads children by local name; one deeper, as in extLst, is ignored). Every child of
    it is a declaration (openpyxl takes them all), has no child element and is bounded before
    openpyxl sees it; each names by r:id, matched as (namespace, local name), a relationship that is a direct child
    of the rels root, has a non-empty unique Id and points at a part present in the file. Its Type is
    exactly the worksheet one: openpyxl follows the drawings and pictures of a chart sheet even in a
    read-only load, at a cost no other check bounds."""
    pins = [attrs for local, attrs in records
            if local == "Override" and attrs.get("ContentType") in _WORKBOOK_TYPES]
    if len(pins) != 1 or pins[0].get("PartName") != "/xl/workbook.xml" or "xl/workbook.xml" not in xml:
        raise _No("not_xlsx:workbook")
    seen, found = [], []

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

    _gate(xml["xl/workbook.xml"], workbook)
    if len(seen) != 1:
        raise _No("not_xlsx:workbook")
    rels = _relations(xml.get("xl/_rels/workbook.xml.rels"))
    parts = []
    for attrs in found:
        rel = rels.get(attrs.get(_REL_ID)) or {}
        target = rel.get("Target", "")
        part = target[1:] if target.startswith("/") else "xl/" + target
        if not rel or rel.get("TargetMode") == "External" or part not in xml:
            raise _No("not_xlsx:sheet_target")
        if rel.get("Type") != _SHEET_REL:
            raise _No("not_xlsx:sheet_type")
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
        if "xl/styles.xml" in xml:  # the one name openpyxl reads styles from
            _styles(xml["xl/styles.xml"])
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


def _iso(value):
    """ISO 8601 text of a date cell's value (a day without a time is shown as the day alone); any
    other value as it is."""
    if isinstance(value, datetime.datetime):
        return value.date().isoformat() if value.time() == datetime.time() else value.isoformat()
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):  # a [h]:mm cell
        minutes, seconds = divmod(abs(value), datetime.timedelta(minutes=1))
        left = f"{seconds.total_seconds():.6f}".rstrip("0").rstrip(".")
        return f"{'-' if value < datetime.timedelta() else ''}PT{minutes // 60}H{minutes % 60}M{left}S"
    return value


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
            row = [_iso(value) for value in row]
            for value in row:
                if type(value) is str:
                    if len(value) > MAX_STR:
                        return _bad("cell")
                    chars += len(value)
            if chars > MAX_TOTAL_CHARS:
                return _bad("too_much")
            rows.append(row)
        out.append({"name": ws.title, "rows": rows})
    book = {"sheets": out}
    snapshot = _validate(book)  # names, cell types, row widths and totals as render_xlsx takes them
    return snapshot if isinstance(snapshot, Refused) else book


def _quiet():
    """openpyxl's warnings quote cell values and places; none may reach stderr or a log. A filter for
    the process, not catch_warnings, which is not safe with threads."""
    warnings.filterwarnings("ignore", module=r"openpyxl\.")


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

        _quiet()
        wb = openpyxl.load_workbook(io.BytesIO(_rebuild(manifest)), read_only=True, keep_vba=False,
                                    keep_links=False, data_only=False)
        try:
            return _read(wb)
        finally:
            wb.close()
    except Exception:  # any library or unexpected error
        return Refused("load_failed")


_STYLE_TABLES = ("fonts", "fills", "borders", "cellStyleXfs", "cellStyles", "numFmts", "dxfs")


def _style_records(body):
    """derive_xlsx: openpyxl makes objects of up to about 1 KB for each record of a styles table, an empty
    one too, so they are counted before it loads the file; nothing is kept. openpyxl finds a table by its
    local name and takes each direct child, so the count does the same; tables of one name count together."""
    elements, records = 0, dict.fromkeys(_STYLE_TABLES, 0) | {"cellXfs": 0}

    def visit(path, name, attrs):
        nonlocal elements
        elements += 1
        if len(path) == 2 and path[1][1] in records:
            records[path[1][1]] += 1
            cap = MAX_CELL_FORMATS if path[1][1] == "cellXfs" else MAX_STYLE_RECORDS
            if records[path[1][1]] > cap:
                raise _No("too_large:part")
        if elements > MAX_STYLE_ELEMENTS:
            raise _No("too_large:part")

    _gate(body, visit)


def _holds_nothing(manifest, types, kind, part):
    """derive_xlsx: whether a part of a Type in _SPARE_PARTS is what that Type says and holds nothing of the
    user's: a drawing is its root alone, printer settings (binary, not read) have their content type in types."""
    if kind == _REL_NS + "/drawing":
        buf = []

        def visit(path, name, attrs):
            del buf[:]
            if path or name != _DRAWING_ROOT or attrs:
                raise _No("not_editable:relation")

        _gate(manifest[part], visit, buf)
        return not "".join(buf).strip(_SPACE)
    return (types.get(("Override", "/" + part.casefold())) or types.get(("Default", "bin"))) == [_PRINTER_TYPE]


def _editable(manifest):
    """derive_xlsx: refuse (raise _No) every file openpyxl would write back with something missing.
    A closed list, so an unknown thing refuses: each part is reached by a relationship named here,
    each element of a sheet, a table and the shared strings is one openpyxl keeps. Returns
    ({sheet name: counts}, file counts) as scanned, which _counted gives again after the load,
    ({sheet name: (cells, headers)}, shared strings), which _same compares with the load, and what the
    copy will not have, as [(sheet name, kind)]."""
    known, area = {"[Content_Types].xml"}, [0]

    def links(owner):
        folder, name = posixpath.split(owner)
        rels = posixpath.join(folder, "_rels", name + ".rels")
        known.add(rels)
        found = {}
        for rel, attrs in _relations(manifest.get(rels)).items():
            kind, target, part = attrs.get("Type", ""), attrs.get("Target", ""), None
            if attrs.get("TargetMode") != "External":
                if any(word in (kind + target).casefold() for word in _MACRO_WORDS):
                    raise _No("macro")  # a macro part under an innocent name
                part = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
                if part not in manifest:
                    raise _No("not_editable:relation")
                known.add(part)
            found[rel] = kind, part
        return found

    def cover(ref):  # openpyxl makes a cell object for each cell of such a range
        first, colon, end = ref.partition(":")
        first, end = _coordinate(first), _coordinate(end if colon else first)
        if first is None or end is None or first[0] > end[0] or first[1] > end[1]:
            raise _No("not_editable:content")
        area[0] += (end[0] - first[0] + 1) * (end[1] - first[1] + 1)
        if area[0] > MAX_TOTAL_CELLS:
            raise _No("too_large:cells")

    if any(link not in _ROOT_PARTS.items() for link in links("").values()):
        raise _No("not_editable:relation")
    sheets, whole, _ = _book_counts(manifest["xl/workbook.xml"])
    found = links("xl/workbook.xml").values()
    parts = [part for kind, part in found if kind == _SHEET_REL]
    if any(link[0] != _SHEET_REL and link not in _BOOK_PARTS.items() for link in found) \
            or len(parts) != len(sheets) or len(set(parts)) != len(parts):
        raise _No("not_editable:relation")
    rels = _relations(manifest["xl/_rels/workbook.xml.rels"])
    counts, held, strings, work, dropped, gone = {}, {}, [], 0, [], set()
    types = {}  # read once for the file: (record, its name in lower case) -> every content type it is given
    for record, attrs in _content_types(manifest, manifest):
        key = attrs.get("PartName" if record == "Override" else "Extension", "").casefold()
        types.setdefault((record, key), []).append(attrs.get("ContentType"))
    for name, rel in sheets:
        target = rels[rel]["Target"]
        part = target[1:] if target.startswith("/") else posixpath.normpath("xl/" + target)
        found = links(part)
        spare = {rel: link for rel, link in found.items() if link[0] in _SPARE_PARTS}
        tables = [table for kind, table in found.values() if kind == _REL_NS + "/table" and table]
        if len(tables) + len(spare) + sum(
                link == (_REL_NS + "/hyperlink", None) for link in found.values()) != len(found):
            raise _No("not_editable:relation")
        if len({kind for kind, _ in spare.values()}) != len(spare):  # one of a kind, before any part is read
            raise _No("not_editable:relation")
        for kind, target in spare.values():
            if not _SPARE_PARTS[kind][2].fullmatch(target or ""):  # None: outside the file
                raise _No("not_editable:relation")
            if target in gone or not _holds_nothing(manifest, types, kind, target):
                raise _No("not_editable:relation")
            gone.add(target)
        uses = {}
        counts[name], *held[name] = _sheet_counts(manifest[part], cover, uses)
        for kind, (label, element, _) in _SPARE_PARTS.items():
            rels_of = [rel for rel, link in spare.items() if link[0] == kind]
            if rels_of and rels_of != [uses.get(element)]:
                raise _No("not_editable:relation")
            if element == _DRAWING and element in uses and not rels_of:
                raise _No("not_editable:content")
            dropped += [(name, label)] * len(rels_of)
        dropped += [(name, label) for element, label in _SPARE.items() if element in uses]
        masters = {}  # openpyxl translates the whole master once more for each further cell
        for cell in held[name][0]:
            if len(cell) == 3 and cell[0] == "shared":
                cost = (cell[1].count("[") + 1) * len(cell[1])
                work += max(cost, masters.get(cell[2], 0))
                if cost:
                    masters.setdefault(cell[2], cost)
        if work > MAX_FORMULA_WORK:
            raise _No("too_large:formulas")
        if counts[name]["tables"] != len(tables):
            raise _No("not_editable:relation")
        for table in tables:
            if links(table):
                raise _No("not_editable:relation")
            _table(manifest[table], cover)
    if len(counts) != len(sheets):
        raise _No("not_editable:relation")
    if "xl/sharedStrings.xml" in known:
        strings = _strings(manifest["xl/sharedStrings.xml"])
    if "docProps/custom.xml" in known:
        whole["properties"] = len(_properties(manifest["docProps/custom.xml"]))
    if not known.issuperset(manifest):
        raise _No("not_editable:part")  # a picture, a chart, a comment, a pivot ...
    if "xl/styles.xml" in manifest:  # the one name openpyxl reads styles from
        _style_records(manifest["xl/styles.xml"])
    return counts, whole, (held, strings), dropped


def _formula_text(buf):
    """The text of a formula. openpyxl writes a CR in it as it is, and the next reader makes it a LF."""
    text = "".join(buf)
    if len(text) > MAX_FORMULA:
        raise _No("too_large:formula")
    if "\r" in text:
        raise _No("not_editable:lost")
    return text


def _table(body, cover):
    """Refuse a table part that openpyxl would not write back whole."""
    buf = []

    def visit(path, name, attrs):
        del buf[:]
        _plain(name)
        if not path:
            cover(attrs.get("ref", ""))

    def close(path, name):
        _formula_text(buf)
        del buf[:]  # else the parent's close sees the text of its last child again

    _gate(body, visit, buf, close)


def _plain(name):
    if name[0] != _MAIN_NS or name[1] == "extLst":
        raise _No("not_editable:content")


def _strings(body, shown=lambda text, attrs: text):
    """The shared strings. openpyxl flattens rich text and drops phonetic text: a string is si/t alone.
    shown(text, attributes of its element) is the text to give."""
    buf, found, own = [], [], [{}]

    def visit(path, name, attrs):
        del buf[:]
        own[0] = attrs
        if len(path) > 2 or name != (_MAIN_NS, ("sst", "si", "t")[len(path)]):
            raise _No("not_editable:content")
        if len(path) == 1:
            found.append("")

    def close(path, name):
        if len(path) == 2:
            found[-1] += shown("".join(buf), own[0])

    _gate(body, visit, buf, close)
    return found


def _properties(body):
    """[[name, type, value]] of the custom properties. openpyxl drops one of another type and puts its name
    in a warning, and it empties one that is linked to a cell."""
    found, buf, own = [], [], [{}]

    def visit(path, name, attrs):
        del buf[:]
        own[0] = attrs
        if len(path) == 1:
            found.append([attrs.get("name")])
        if "linkTarget" in attrs or len(path) == 2 and name[1] not in ("lpwstr", "i4", "r8", "bool", "filetime"):
            raise _No("not_editable:content")

    def close(path, name):
        if len(path) == 2:
            text = _shown("".join(buf), own[0])
            exact = name[1] == "r8" and _NUMBER.fullmatch(text)  # _spelled has 16 digits
            found[-1] += name[1], text if name[1] == "lpwstr" else \
                repr(float(text)) if exact else _spelled(name[1], text)

    _gate(body, visit, buf, close)
    return found


def _book_counts(body):
    """([(sheet name, relationship Id)], counts, the names for _names) of the workbook part. A print
    range openpyxl cannot read is dropped with a warning that quotes it, and its pattern for titles is
    quadratic: only the plain form, bounded, passes."""
    buf, sheets, names = [], [], []

    def visit(path, name, attrs):
        del buf[:]
        if len(path) == 1 and (name[1] not in _KEPT_BOOK or name[0] != _MAIN_NS
                               and name[1] not in ("revisionPtr", "AlternateContent")):  # these have their own
            raise _No("not_editable:content")
        if len(path) == 2 and path[1] == _SHEETS:
            sheets.append((attrs.get("name"), attrs.get(_REL_ID)))
        if len(path) == 2 and path[1] == (_MAIN_NS, "definedNames"):
            more = frozenset((key, {"true": "1", "false": "0"}.get(value, value) if key in _NAME_FLAGS else value)
                             for key, value in attrs.items() if key not in ("name", "localSheetId"))
            names.append([attrs.get("name", ""), attrs.get("localSheetId"), "",
                          more - {(key, "0") for key in _NAME_FLAGS}])

    def close(path, name):
        if len(path) == 2 and path[1] == (_MAIN_NS, "definedNames"):
            names[-1][2] = _formula_text(buf)

    _gate(body, visit, buf, close)
    whole = {"names": 0, "areas": 0, "titles": 0, "properties": 0}
    for name, sheet, text, _ in names:
        if sheet is not None and not (_DIGITS.fullmatch(sheet) and int(sheet[-9:]) < len(sheets)):
            raise _No("not_editable:names")
        if not name.casefold().startswith("_xlnm."):
            whole["names"] += 1
        elif sheet is None or len(text) > MAX_PRINT_TEXT:
            raise _No("not_editable:names")
        elif name == "_xlnm.Print_Area" and _PRINT_AREA.fullmatch(text):
            whole["areas"] += 1
        elif name == "_xlnm.Print_Titles" and _PRINT_TITLES.fullmatch(text):
            whole["titles"] += 1 + (len(_PRINT_TITLE.findall(text)) > 1)
        elif name != "_xlnm._FilterDatabase":  # openpyxl writes that one anew from the sheet's filter
            raise _No("not_editable:names")
    return sheets, whole, names


def _names(names):
    """{(sheet number or None, name): [the references of each entry, in order, more]} of the defined names. In a
    reserved one openpyxl writes quotes around the sheet name and the "$" of a column or row its own way: taken out."""
    found = {}
    for name, sheet, text, *more in names:
        said = [text]
        if name.startswith("_xlnm."):
            said = []
            for reference in _NAME_COMMA.sub(lambda m: m[1] or "\0", text).split("\0"):  # no XML text has a NUL
                title, _, cells = reference.rpartition("!")
                if title[:1] == title[-1:] == "'":
                    title = title[1:-1]
                said.append((title, re.sub(r"\$(?=\w)", "", cells)))
        found.setdefault((sheet and int(sheet), name), []).append(said + more)
    return found


def _sheet_counts(body, cover, uses):
    """What one worksheet part holds that openpyxl could lose in silence: counts, the (t, text) of each
    cell with a value in file order ((t, text, si) of its f for a formula), and {header or footer element: text}.
    uses gets {direct child: its relationship Id or None}."""
    buf, data = [], (_MAIN_NS, "sheetData")
    counts = {"cells": 0, "errors": 0, "rules": 0, "validations": 0, "tables": 0}
    cell, cells, headers, once, ignored = {}, [], {}, set(), []

    def visit(path, name, attrs):
        # the last entry of buf is the attributes of this element; the ones before are the text in front of it
        if "".join(buf[:-1]).strip(_SPACE) or path and path[-1][1] in ("formula", "formula1", "formula2"):
            raise _No("not_editable:content")  # openpyxl drops text beside an element
        del buf[:]
        _plain(name)
        top = [*path, name][1:2]
        forms = _SPARE_ATTRS.get(name[1]) if top and (top[0] in _SPARE or top[0] == _DRAWING) else None
        if forms is not None and (
                any(key not in forms or not forms[key].fullmatch(value) for key, value in attrs.items())
                or name != _DRAWING and not attrs.keys() >= set([*forms][:1])):
            raise _No("not_editable:content")
        if len(path) == 1:
            if name not in _KEPT_SHEET and name not in _SPARE and name != _DRAWING or name in once:
                raise _No("not_editable:content")  # of two openpyxl keeps one
            uses[name] = attrs.get(_REL_ID)
            if name[1] not in ("cols", "conditionalFormatting"):  # the only two the schema lets repeat
                once.add(name)
        if len(path) > 1 and path[1] == data:
            if len(path) > 5 or name[1] not in (("row",), ("c",), ("f", "v", "is"), ("t",))[len(path) - 2] \
                    or len(path) == 5 and path[4][1] != "is":
                raise _No("not_editable:content")
            if len(path) == 3:
                cover("A1")
                cell.update(t=attrs.get("t", "n"), full=False, formula=None, v="", inline="", seen=set())
            elif name == _F:
                cell.update(full=True, formula=(attrs.get("t"), "", attrs.get("si")))
            elif len(path) == 4:
                if name in cell["seen"]:
                    raise _No("not_editable:content")  # openpyxl reads only the first v or is
                cell["seen"].add(name)
                cell["full"] |= name[1] == "is"
        elif len(path) > 1 and path[1] == _HEADER:
            if len(path) > 2 or name not in _HEADERS or name[1] in headers:
                raise _No("not_editable:content")
        elif len(path) > 1 and (path[1] in _SPARE or path[1] == _DRAWING):
            if len(path) > 2 or (path[1][1], name[1]) != ("ignoredErrors", "ignoredError"):
                raise _No("not_editable:content")
            ignored.append(name)
        elif name[1] in ("mergeCell", "hyperlink"):
            cover(attrs.get("ref", ""))
        for key, local in (("rules", "cfRule"), ("validations", "dataValidation"), ("tables", "tablePart")):
            counts[key] += name[1] == local

    def close(path, name):
        if "".join(buf).strip(_SPACE) and tuple(local for _, local in [*path[1:], name]) not in _SHEET_TEXTS:
            raise _No("not_editable:content")
        if len(path) == 4 and path[1] == data:
            text = "".join(buf)
            if name == _F:
                kind, _, index = cell["formula"]
                if not text and kind not in ("shared", "dataTable"):
                    raise _No("not_editable:content")  # openpyxl would write the formula "="
                cell["formula"] = (kind, _formula_text(buf), index)
            if name == _V:
                cell["v"] = text
                cell["full"] |= bool(text)
        elif len(path) == 5 and path[1] == data:
            cell["inline"] += "".join(buf)
        elif len(path) == 2 and path[1] == _HEADER:
            headers[name[1]] = "".join(buf)
            if len(headers[name[1]]) > MAX_HEADER_TEXT:
                raise _No("not_editable:content")
        elif name[1] in ("formula", "formula1", "formula2"):  # of a rule or a validation
            _formula_text(buf)
        elif len(path) == 3 and path[1] == data:
            if cell["inline"] and (cell["t"] != "inlineStr" or cell["formula"]) \
                    or cell["v"] and cell["t"] == "inlineStr" and not cell["formula"]:
                raise _No("not_editable:content")  # a text beside a value or formula: openpyxl drops one of them
            if cell["full"]:
                cells.append(cell["formula"] or (
                    cell["t"], cell["inline" if cell["t"] == "inlineStr" else "v"]))
            counts["cells"] += cell["full"]
            counts["errors"] += cell["full"] and cell["t"] == "e" and not cell["formula"]
        del buf[:]  # what follows is text of the element around this one

    _gate(body, visit, buf, close)
    if (_MAIN_NS, "ignoredErrors") in uses and not ignored:
        raise _No("not_editable:content")  # the schema wants one in it, so not a form Excel writes
    return counts, cells, headers


def _counted(wb):
    """The counts of _editable for the workbook openpyxl has loaded."""
    counts = {}
    for ws in wb.worksheets:
        cells = [cell for cell in ws._cells.values() if cell.value is not None]
        counts[ws.title] = {
            "cells": len(cells), "errors": sum(cell.data_type == "e" for cell in cells),
            "rules": sum(len(ranges.rules) for ranges in ws.conditional_formatting),
            "validations": len(ws.data_validations.dataValidation), "tables": len(ws.tables)}
    return counts, {
        "names": len(wb.defined_names) + sum(len(ws.defined_names) for ws in wb.worksheets),
        "areas": sum(bool(ws.print_area) for ws in wb.worksheets),
        "titles": sum(bool(ws.print_title_rows) + bool(ws.print_title_cols) for ws in wb.worksheets),
        "properties": len(wb.custom_doc_props)}


def _decoded(text):
    """The text a reader shows: each _xHHHH_ is one character, taken once from the left."""
    return _ESCAPED.sub(lambda found: chr(int(found.group(1), 16)), text)


def _header_text(text):
    """[section letter, shown text] of a header or footer; text before any section is in the center."""
    sections = [["C", ""]]
    for code in _HEADER_CODE.finditer(_decoded(text)):
        if code.group(2):
            sections.append([code.group(2), ""])
        elif not code.group(1):
            sections[-1][1] += code.group()
    return [section for section in sections if section[1]]


_WHOLE = re.compile(r"[+-]?[0-9]+(?:\.0*)?")


def _number(text):
    """The number a cell's text says: a float, or an int for a whole number that no float holds. With an exponent
    the shortest digits and the 17 that Excel writes say the float itself (1e+23). ValueError for a number too large
    or too small for a float: it would read as inf or as 0, like others, and for one in the digits of another
    script."""
    number = float(text)
    if not text.isascii() or not math.isfinite(number) or not number and re.search("[1-9]", text.lower().partition("e")[0]):
        raise ValueError
    if abs(number) < MAX_INT:
        return number
    exact = decimal.Decimal(text.strip())
    whole = int(exact)
    if whole != exact or whole == number or not _WHOLE.fullmatch(text.strip()) and exact in (
            decimal.Decimal(repr(number)), decimal.Decimal("%.17g" % number)):
        return number
    return whole


def _written(number):
    """The text of a _number: the shortest one that reads back as the same number. openpyxl alone writes 16 digits,
    which is noise for 65536.01 and another number for 0.30000000000000004."""
    if type(number) is int:
        return str(number)
    short, exact = "%.16g" % number, repr(number)
    return short if repr(float(short)) == exact and len(short) <= len(exact) else exact


def _kept(kind, text, value, epoch):
    """Whether openpyxl, holding value for a cell of type kind with this text, writes the same value.
    A closed list: another type is not kept. May raise ValueError or OverflowError for one it cannot write."""
    from openpyxl.utils.datetime import to_excel

    if kind == "n":
        if not _NUMBER.fullmatch(text.strip()):
            return False
        number = float(text)
        if isinstance(value, (datetime.date, datetime.time, datetime.timedelta)):
            return abs(to_excel(value, epoch) - number) < 1e-8  # openpyxl rounds to the millisecond
        if type(value) not in (int, float):
            return False
        return math.isfinite(number) and float(value) == number
    if kind == "b":
        return text in ("0", "1") and value is (text == "1")
    # openpyxl writes a CR as it is, and the next reader makes it a LF
    return kind in ("s", "str", "inlineStr", "e") and type(value) is str and "\r" not in value \
        and _decoded(value) == _decoded(text)


def _span(text):
    """The (last row, last column) that the relative references of a shared formula reach, 0 without
    one, or None for one that openpyxl might copy wrongly. A closed list of tokens: it moves
    each name shaped like a cell (YTD2020), and drops the sheet of a name and a run of spaces."""
    from openpyxl.formula.tokenizer import Token, Tokenizer

    formula = Tokenizer("=" + text)
    if formula.render() != "=" + text:
        return None
    rows, columns = [0], [0]
    for token in formula.items:
        value = token.value
        if token.type == Token.FUNC:
            if value != ")" and not _FUNCTION.fullmatch(value):
                return None
        elif token.type == Token.OPERAND and token.subtype == Token.RANGE:
            reference = _REFERENCE.fullmatch(value)
            if reference is None:
                if not _STRUCTURED.fullmatch(value):
                    return None
                continue
            for end in reference.group(1).split(":"):
                column_fixed, letters, row_fixed, row, only_fixed, only = _REFERENCE_END.fullmatch(end).groups()
                row, row_fixed = int(row or only or 1), row_fixed or only_fixed or not (row or only)
                column = _coordinate((letters or "A").upper() + "1")[1]
                if row > _GRID_ROWS or column > _GRID_COLUMNS:
                    return None  # a name: no such cell
                if not row_fixed:
                    rows.append(row)
                if letters and not column_fixed:
                    columns.append(column)
        elif token.type == Token.OPERAND:
            if token.subtype == Token.NUMBER and not _NUMBER.fullmatch(value) \
                    or token.subtype == Token.TEXT and "\n" in value:
                return None
    return max(rows), max(columns)


def _same_formula(source, cell, masters):
    """Whether openpyxl writes the formula of the file; masters: {si: (row, column, _span)} so far."""
    kind, text, index = source
    if kind == "dataTable":
        return not text  # openpyxl keeps its attributes only
    if kind == "array":
        return cell.value.text == "=" + text
    if kind != "shared" or index not in masters:
        if kind == "shared":
            masters[index] = cell.row, cell.column, _span(text)
            if masters[index][2] is None:
                return False
        return cell.value == "=" + text
    row, column, (last_row, last_column) = masters[index]  # the gate: a later cell, so never above it
    return (not last_row or last_row + cell.row - row <= _GRID_ROWS) \
        and (not last_column or last_column + cell.column - column <= _GRID_COLUMNS)  # left of A: load_failed


def _same(wb, held, strings):
    """Whether each cell value, formula and header and footer text openpyxl would write is the one in the
    file. The counts of the cells are equal already, and openpyxl holds them in file order. A number gets
    the text to write (_written): openpyxl cuts it to 16 digits, a date to the millisecond and the sign of -0."""
    try:
        for ws in wb.worksheets:
            cells, headers = held[ws.title]
            loaded = [cell for cell in ws._cells.values() if cell.value is not None]
            masters = {}
            for source, cell in zip(cells, loaded, strict=True):
                formula = len(source) == 3
                if formula != (cell.data_type == "f") or formula and not _same_formula(source, cell, masters):
                    return False
                if formula:
                    continue
                kind, text = source
                if not _kept(kind, strings[int(text)] if kind == "s" else text, cell.value, wb.epoch):
                    return False
                if kind == "n":
                    cell._value = _written(_number(text))
                    cell.data_type = "n"  # a date too: its serial
            for name, text in headers.items():
                if _header_text(str(getattr(ws.HeaderFooter, name))) != _header_text(text):
                    return False
    except (ValueError, OverflowError):
        return False
    return True


_STYLE_GROUPS = ("fonts", "fills", "borders", "cellXfs")
_SIDES = frozenset(("top", "bottom", "left", "right"))
_FLAGS = frozenset(("b", "i", "strike", "outline", "shadow", "condense", "extend"))  # font elements: bare means on
_BARE = {**{name: {"val": "1"} for name in _FLAGS}, "u": {"val": "single"}, "gradientFill": {"type": "linear"}}
_DEFAULTS = frozenset((  # an attribute that says what its absence says; openpyxl adds or drops it
    ("horizontal", "general"), ("vertical", "bottom"), ("type", "linear"), ("locked", 1.0), ("outline", 1.0),
    ("aboveAverage", 1.0), ("operator", "between"), ("errorStyle", "stop"), ("imeMode", "noControl")))
_BOOK_DEFAULTS = {  # what the schema says for a missing attribute of _settings; 0 for every other one
    **dict.fromkeys(("showBorderUnselectedTables", "showInkAnnotation", "saveExternalLinkValues", "autoCompressPictures",
                     "dateCompatibility", "showHorizontalScroll", "showVerticalScroll", "showSheetTabs",
                     "autoFilterDateGrouping", "fullPrecision", "calcCompleted", "calcOnSave", "concurrentCalc"), 1.0),
    "showObjects": "all", "visibility": "visible", "tabRatio": 600.0, "calcMode": "auto", "refMode": "A1",
    "iterateCount": 100.0, "iterateDelta": 0.001}
_BOOK_ACCEPTED = frozenset(("backupFile", "filterPrivacy", "updateLinks", "defaultThemeVersion",  # see the docstring
                            "calcId", "fullCalcOnLoad"))
_NAME_FLAGS = ("hidden", "function", "vbProcedure", "xlm", "publishToServer", "workbookParameter")  # of a definedName
_ZERO_COUNTS = frozenset(("locked", "outline", "theme", "indexed", "val"))  # where 0 is not the default


def _shown(text, attrs):
    """The text of a t or v element. XML lets a reader drop text of only spaces that has no xml:space, and
    openpyxl leaves that mark out for such a text (also for one of no-break spaces with a space around)."""
    if attrs.get((_XML_NS, "space")) == "preserve" or text.strip():
        return text
    return text.strip(" \t\r\n")


def _spelled(key, value):
    if key == "rgb":
        return value[-6:].upper()  # the alpha is not used
    if value in ("true", "false"):
        return float(value == "true")
    return float("%.16g" % float(value)) if _NUMBER.fullmatch(value) else value


def _attributes(attrs, *skipped):
    """The unprefixed attributes as a set in one spelling: 1 is true, 11.0 is 11 and a number has the
    16 digits openpyxl writes (the tint of a border Excel wrote has 17); defaults left out."""
    found = set()
    for key, value in attrs.items():
        if type(key) is not str or key in skipped or value == "none":
            continue
        value = _spelled(key, value)
        if (key, value) not in _DEFAULTS and (value != 0.0 or key in _ZERO_COUNTS):
            found.add((key, value))
    return frozenset(found)


def _formats(body, known, dxfs=None):
    """What each style number of a cell means, as (number format, font, fill, border, the alignment and
    protection, the xf's flags), equal for two parts that number their fonts and fills differently.
    A font, fill or border is the set of its elements, each with its ancestors, or None when the part has none.
    known: {part: the same part}, shared by the two workbooks, so equal parts are one object and a large
    fill is neither built nor compared again for each style or cell that uses it.
    dxfs, a dict, gets {number: every element of that dxf as (the entry of its parent or None, name,
    attributes)}, so descendants share their ancestors and no dxf costs depth times attributes. A dxf changes only what it
    names, so here each attribute counts, one that says off or none too; only the spelling does not.
    ValueError for dxfs over MAX_DXF_ITEMS, all together, or MAX_DXF_DEPTH. The saved copy has the same limit,
    and openpyxl writes defaults out, so a source a little under it can refuse too.
    ValueError also for the other four sections over MAX_STYLE_WORK: there each element keeps its ancestors."""
    from openpyxl.styles.colors import COLOR_INDEX
    from openpyxl.styles.numbers import BUILTIN_FORMATS

    codes, palette, stack = {}, [], []
    groups = {name: [] for name in _STYLE_GROUPS}
    looks, held = [], [0, 0]  # held: elements plus attributes of all dxfs so far, levels plus attributes of the groups

    def visit(path, name, attrs):
        if len(path) > 1 and path[1] == (_MAIN_NS, "dxfs"):
            if len(path) == 2:
                looks.append(set())
            held[0] += 1 + len(attrs)
            if held[0] > MAX_DXF_ITEMS or len(path) - 2 > MAX_DXF_DEPTH:
                raise ValueError("dxf")
            attrs = {**_BARE.get(name[1], {}), **attrs}
            stack[len(path) - 2:] = [(stack[len(path) - 3] if len(path) > 2 else None, name, frozenset(
                (key, value if key == "formatCode" else _spelled(key, value)) for key, value in attrs.items()))]
            looks[-1].add(stack[-1])
            return
        if len(path) < 2 or name[0] != _MAIN_NS or any(above[1] == "extLst" for above in (*path, name)):
            return
        section = path[1][1]
        if section == "numFmts":
            codes[int(attrs["numFmtId"])] = attrs["formatCode"]
        elif section == "colors" and name[1] == "rgbColor":
            palette.append(attrs["rgb"][-6:].upper())
        elif section in groups:
            held[1] += len(path) - 1 + len(attrs)
            if held[1] > MAX_STYLE_WORK:
                raise ValueError("styles")
            if len(path) == 2:
                groups[section].append((attrs, set()))
            else:
                attrs = {**_BARE.get(name[1], {}), **attrs}
            own = _attributes(attrs)
            if name[1] in _FLAGS:
                own -= {("val", 0.0)}
            stack[len(path) - 2:] = [(name[1], own)]
            if own and len(path) > 2 or len(path) == 2 and section == "borders":
                groups[section][-1][1].add(tuple(stack))

    if body is not None:
        _gate(body, visit)
    colors = [palette[at] if at < len(palette) else color[-6:] for at, color in enumerate(COLOR_INDEX)]

    def color(pair):  # a file may have its own palette
        if pair[0] == "indexed" and pair[1] < len(colors):
            return "rgb", colors[int(pair[1])]
        return pair

    def one(part):
        return known.setdefault(part, part)

    parts = {section: [one(frozenset(tuple((name, frozenset(map(color, own))) for name, own in chain[1:])
                                     or (("whole", chain[0][1]),) for chain in chains))
                       for _, chains in groups[section]] for section in _STYLE_GROUPS[:3]}

    if dxfs is not None:
        colored = {None: None}  # of one dxf: each element once, for all its descendants

        def shared(entry):
            if entry not in colored:
                colored[entry] = shared(entry[0]), entry[1], frozenset(map(color, entry[2]))
            return colored[entry]

        looks.reverse()
        while looks:  # each read form goes as soon as its dxf is converted
            dxfs[len(dxfs)] = one(frozenset(map(shared, looks.pop())))
            colored = {None: None}

    def entry(section, index):
        return parts[section][index] if parts[section] else None

    found = []
    for attrs, chains in groups["cellXfs"] or [({}, set())]:
        number, font, fill, border = (int(attrs.get(key, "0")) for key in ("numFmtId", "fontId", "fillId", "borderId"))
        code = codes.get(number, BUILTIN_FORMATS.get(number, str(number)))
        found.append((
            (code, number if number in (14, 22) and number not in codes else None),  # these two follow the locale
            entry("fonts", font), entry("fills", fill), entry("borders", border),
            one(frozenset(chain[1:] for chain in chains)),
            one(_attributes({key: attrs[key] for key in ("quotePrefix", "pivotButton") if key in attrs}))))
    return found


def _areas(text):
    return tuple(_range(part) for part in text.split())


def _range(text):
    """(first row, first column, last row, last column) of a range of cells, ValueError when it runs backwards."""
    first, colon, end = text.partition(":")
    first, end = _coordinate(first), _coordinate(end if colon else first)
    if first is None or end is None or end[0] < first[0] or end[1] < first[1]:
        raise ValueError
    return first + end


def _line(attrs):
    """What a row or col says besides style and width. Beside an ht openpyxl always writes customHeight, which
    Excel leaves out for a height it fitted itself, so there it does not count; nor in a hidden row, where
    the ht of 0 does not count either: openpyxl drops it and the row stays hidden."""
    said = {key: _spelled(key, attrs[key]) for key in ("ht", "hidden", "outlineLevel", "collapsed", "customHeight")
            if key in attrs}
    if "ht" in said or said.get("hidden"):
        said.pop("customHeight", None)
    return frozenset(pair for pair in said.items() if pair[1] or pair[0] == "ht" and not said.get("hidden"))


def _spend(room, kind, count):
    """Takes count cells or characters off the room of a kind, None for no limit."""
    if room is not None:
        room[kind] -= count
        if room[kind] < 0:
            raise _No("too_large:chars" if kind == "chars" else "too_large:cells")


def _sheet_facts(body, strings, rels=None, dxfs=None, room=None):
    """What one worksheet part says, without the spelling: {(row, column): (value, style number)} with
    value None for no value and ("text", "") for an empty text, the style numbers of whole rows and
    columns, {column: width}, {cell of a merged range: its outer sides}, {ranges: rules}, the validations
    and {cell: [(target, place)] of its links}; rels: _relations of the part. A link whose range starts
    in a merged range but not at its first cell raises ValueError: openpyxl drops it. "lines" is
    {("row" or "col", number): _line}, "fitted" how many rows have a height without the mark that it was set by
    hand. strings: the shared strings, decoded. room: {"cells": , "ranges": , "chars": } the cells, the cells of
    merged ranges and links and the characters of texts that may still come, counted down here, _No when there
    are more."""
    buf, cell, rule, data = [], {}, {}, (_MAIN_NS, "sheetData")
    cells, rows, columns, merged, rules, validations, widths, links, lines = {}, {}, {}, {}, {}, [], {}, {}, {}
    starts, at, own = set(), [0, 0, 0], [{}]  # of the links; the row, the cell's column, the last column of a col
    fitted = [0]

    def visit(path, name, attrs):
        if path[1:2] == [data] and "".join(buf[:-1]).strip(" \t\r\n"):  # its last item: the attributes of this one
            raise ValueError  # a text beside the cells or their values: it would be left out
        del buf[:]
        own[0] = attrs
        if len(path) == 2 and path[1] == data:
            at[:2] = int(attrs.get("r", at[0] + 1)), 0
            if attrs.get("customFormat") in ("1", "true"):
                rows[at[0]] = int(attrs.get("s", "0"))
            if said := _line(attrs):
                lines["row", at[0]] = said
            fitted[0] += bool(_spelled("ht", attrs.get("ht", "0"))
                              and not _spelled("customHeight", attrs.get("customHeight", "0")))
        elif len(path) == 3 and path[1] == data:
            row, column = _coordinate(attrs["r"]) if "r" in attrs else (at[0], at[1] + 1)
            if row != at[0] or (row, column) in cells:
                raise ValueError
            _spend(room, "cells", 1)
            at[1] = column
            cell.clear()
            cell.update(t=attrs.get("t", "n"), s=int(attrs.get("s", "0")))
        elif len(path) == 4 and path[1] == data:
            if name not in (_F, _V, (_MAIN_NS, "is")) or name[1] in cell:
                raise ValueError  # it would be left out, or a second value would hide the first one
            cell[name[1]] = [] if name[1] == "is" else ""
            if name == _F:
                cell["f"] = attrs
        elif len(path) > 4 and path[1] == data:
            if (*path[4:], name) != ((_MAIN_NS, "is"), (_MAIN_NS, "t")):
                raise ValueError  # the runs of a rich text: what they say would be left out
        elif name[1] == "col":
            first, last = int(attrs["min"]), min(int(attrs["max"]), _GRID_COLUMNS)
            if first <= at[2] or int(attrs["max"]) < first:
                raise ValueError  # in order, apart and forwards, so the work is one step for each column
            at[2] = last
            if said := _line(attrs):
                lines.update(dict.fromkeys((("col", column) for column in range(first, last + 1)), said))
            style, width = int(attrs.get("style", "0")), float("%.16g" % float(attrs.get("width", "0")))
            if style:  # 0 says what no style says
                columns.update(dict.fromkeys(range(first, last + 1), style))
            if width or "width" in attrs and attrs.get("hidden") not in ("1", "true"):
                widths.update(dict.fromkeys(range(first, last + 1), width))  # openpyxl drops the 0 of a hidden one
        elif name[1] == "mergeCell":
            top, left, bottom, right = _range(attrs["ref"])
            _spend(room, "ranges", (bottom - top + 1) * (right - left + 1))
            for row in range(top, bottom + 1):
                for column in range(left, right + 1):
                    merged[row, column] = (row, column) == (top, left), frozenset(
                        side for side, outer in (("top", row == top), ("bottom", row == bottom),
                                                 ("left", column == left), ("right", column == right)) if outer)
        elif name[1] == "hyperlink":
            top, left, bottom, right = _range(attrs["ref"])
            _spend(room, "ranges", (bottom - top + 1) * (right - left + 1))
            starts.add((top, left))
            target = (rels or {})[attrs[_REL_ID]]["Target"] if _REL_ID in attrs else None
            for row in range(top, bottom + 1):
                for column in range(left, right + 1):
                    links.setdefault((row, column), []).append((target, attrs.get("location")))
        elif name[1] == "conditionalFormatting":
            rule["of"] = rules.setdefault(_areas(attrs["sqref"]), [])
        elif name[1] == "cfRule":
            look = (dxfs or {})[int(attrs["dxfId"])] if "dxfId" in attrs else None
            rule["of"].append([_attributes(attrs, "dxfId"), look])
        elif name[1] == "dataValidation":
            validations.append([_areas(attrs["sqref"]), _attributes(attrs, "sqref")])

    def close(path, name):
        text = "".join(buf)
        if data in (name, *path[1:2]):
            del buf[:]
            if len(path) < 5 and name not in (_F, _V) and text.strip(" \t\r\n"):
                raise ValueError  # as in visit
        if len(path) >= 4 and path[1] == data:
            if name == _F:
                cell["f"] = cell["f"], text
            elif name == _V:
                cell["v"] = _shown(text, own[0])
            elif len(path) == 5:
                cell["is"].append(_shown(text, own[0]))
            else:
                cell["is"] = "".join(cell["is"])
        elif len(path) == 3 and path[1] == data:
            fact = _fact(cell, strings)
            if fact is not None and fact[0] == "text" and cell["t"] != "s":  # a shared one is counted in _facts
                _spend(room, "chars", len(fact[1]))
            cells[at[0], at[1]] = fact, cell["s"]
        elif name[1] == "formula":
            rule["of"][-1].append(text)
        elif name[1] in ("formula1", "formula2") and text:
            validations[-1].append((name[1], text))

    _gate(body, visit, buf, close)
    if any(start in merged and not merged[start][0] for start in starts):
        raise ValueError
    return {"cells": cells, "rows": rows, "columns": columns, "merged": merged, "rules": rules,
            "validations": validations, "widths": widths, "links": links, "lines": lines, "fitted": fitted[0]}


def _fact(cell, strings):
    """(kind, value) of one cell, or None; the stored result of a formula is not compared. A cell with an inline
    text beside a value or a formula raises ValueError: only one of the two could be named. So does a type with no
    name here (t="d") and a bool that is none."""
    if cell.get("is") and (cell["t"] != "inlineStr" or "f" in cell) \
            or cell.get("v") and cell["t"] == "inlineStr" and "f" not in cell:
        raise ValueError
    if "f" in cell:
        attrs, text = cell["f"]
        kind = attrs.get("t", "normal")
        if kind == "array":
            return "array", _range(attrs["ref"]), text
        if kind == "dataTable":
            return kind, _attributes(attrs, "ca", "t")
        return "formula", text
    kind, text = cell["t"], cell.get("is" if cell["t"] == "inlineStr" else "v")
    if text is None or not text and kind not in ("str", "inlineStr"):
        return None
    if kind in ("s", "str", "inlineStr"):
        return "text", strings[int(text)] if kind == "s" else _decoded(text)
    if kind not in ("n", "b", "e") or kind == "b" and text not in ("0", "1", "true", "false"):
        raise ValueError
    return kind, repr(_number(text)) if kind == "n" else text  # repr: the same double, and -0 is not 0


def _looks(body, dxfs):
    """How often each reference of one part to a dxf occurs, as (where it stands, the type and name of its
    element, what the dxf says or None for a missing one): any attribute whose name ends in dxfId, so
    no list of places. One in an extension list counts the dxfs of that extension, so it is left out."""
    found = {}

    def visit(path, name, attrs):
        for key, value in attrs.items():
            local = key if type(key) is str else key[1]
            if local.lower().endswith("dxfid") and not any(above[1] == "extLst" for above in path):
                look = (*path, name), local, attrs.get("type"), attrs.get("name"), dxfs.get(int(value))
                found[look] = found.get(look, 0) + 1

    _gate(body, visit)
    return frozenset(found.items())


def _settings(body):
    """[(element, its attributes that do not say what their absence says)] of workbookPr, calcPr and each
    workbookView of the workbook part, in order; an element that says nothing is left out."""
    found = []

    def visit(path, name, attrs):
        if len(path) == 1 and name[1] in ("workbookPr", "calcPr") or len(path) == 2 and name[1] == "workbookView":
            said = {(key, _spelled(key, value)) for key, value in attrs.items()
                    if type(key) is str and key not in _BOOK_ACCEPTED}
            said = {(key, value) for key, value in said if value != _BOOK_DEFAULTS.get(key, 0.0)}
            if said:
                found.append((name[1], said))

    _gate(body, visit)
    return found


def _facts(manifest, known, room=None):
    """({sheet name: _sheet_facts}, _formats, [the _looks of every part that has some, _settings,
    _properties], _names) of a workbook; room: see _sheet_facts, for all sheets together. A part that is
    the target of two sheets raises ValueError."""
    rels = _relations(manifest["xl/_rels/workbook.xml.rels"])
    strings = _strings(manifest["xl/sharedStrings.xml"], _shown) if "xl/sharedStrings.xml" in manifest else []
    strings = list(map(_decoded, strings))  # once here, not for each cell that shows it
    _spend(room, "chars", sum(map(len, strings)))
    sheets, dxfs, parts = {}, {}, set()
    formats = _formats(manifest.get("xl/styles.xml"), known, dxfs)
    listed, _, names = _book_counts(manifest["xl/workbook.xml"])
    for name, rel in listed:
        target = rels[rel]["Target"]
        part = target[1:] if target.startswith("/") else posixpath.normpath("xl/" + target)
        if part in parts:
            raise ValueError
        parts.add(part)
        own = "%s/_rels/%s.rels" % posixpath.split(part)
        sheets[name] = _sheet_facts(manifest[part], strings, _relations(manifest.get(own)), dxfs, room)
    looks = [_looks(body, dxfs) for part, body in manifest.items() if part.casefold().endswith((".xml", ".rels"))]
    custom = manifest.get("docProps/custom.xml")
    return sheets, formats, [collections.Counter(filter(None, looks)),  # openpyxl gives the parts new names
                             _settings(manifest["xl/workbook.xml"]), _properties(custom) if custom else []], \
        _names(names)


def _same_format(one, other, seen, place=None):
    """Whether two entries of _formats look the same; None is a part the source does not have. In a merged
    range openpyxl moves borders between the cells, so there only the outer sides count, and a cell
    under the first one (place: is it the first, its outer sides) shows nothing else. seen: the borders
    compared so far."""
    first, outer = place = place or (True, _SIDES)
    if one[3] is not None and one[3] is not other[3]:
        pair = one[3], other[3], place
        if pair not in seen:
            left, right = ({chain for chain in border if chain[0][0] in outer or first and chain[0][0] not in _SIDES}
                           for border in (one[3], other[3]))
            seen[pair] = left == right
        if not seen[pair]:
            return False
    return not first or one[0] == other[0] and all(  # _formats has made equal parts one object
        a is None or a is b for a, b in zip(one[1:3] + one[4:], other[1:3] + other[4:]))


_UNREAD = (_No, ValueError, OverflowError, LookupError, TypeError)  # _facts of something it does not know
_EAST_DATES = frozenset(map(str, (*range(27, 37), *range(50, 59))))  # built-in dates _formats has no text for
_SHARED = "formula", ""  # what _facts gives for a cell that shares the formula of another


def _untouched(before, after, asked, shared, known):
    """Whether the saved workbook says of everything no step asked for what the source says: each cell's
    value and format, the _line and format of rows and columns, the column widths, the merged ranges, the links, the
    rules, every dxf that anything refers to, the validations, the settings, the
    properties and the defined names. A cell a step has written keeps the format
    it had in the source; one that was not there has the whole format of its row, else of its column.
    before: the _facts of the source, made with known; after: the parts of the result; asked and shared:
    {sheet name: addresses of the steps} and {sheet name: {address: formula}}."""
    seen = {}
    try:
        (sheets, formats, rest, names), (saved, saved_formats, saved_rest, saved_names) = before, _facts(after, known)
        if rest != saved_rest:
            return False
        for key in names.keys() | saved_names.keys():  # openpyxl adds the name of a filter that had none
            if names.get(key) != saved_names.get(key) and (
                    key[1] != "_xlnm._FilterDatabase" or key in names):
                return False
        for name, source in sheets.items():
            result = saved[name]
            if any(source[key] != result[key] for key in ("merged", "rules", "validations", "widths", "lines")):
                return False
            for address in source["links"].keys() | result["links"].keys():
                if address not in asked[name] and source["merged"].get(address, (True,))[0] \
                        and source["links"].get(address) != result["links"].get(address):
                    return False  # under the first cell of a merged range openpyxl writes none
            for lines in ("rows", "columns"):
                one, other = source[lines], result[lines]
                for line in one.keys() | other.keys():
                    if not _same_format(formats[one.get(line, 0)], saved_formats[other.get(line, 0)], seen) or (
                            lines == "rows" and source["columns"] and (line in one) != (line in other)):
                        return False  # a row's format hides the one of a column
            for address in source["cells"].keys() | result["cells"].keys():
                written = address in asked[name]
                (value, style), (other, other_style) = (
                    facts["cells"].get(address) or (None, facts["rows"].get(
                        address[0], facts["columns"].get(address[1], 0))) for facts in (source, result))
                if value == ("formula", "") and not written:  # a cell of a shared formula, checked by _same
                    value = "formula", shared[name][address]
                place = None if written and address not in source["cells"] else source["merged"].get(address)
                if not written and value != other \
                        or not _same_format(formats[style], saved_formats[other_style], seen, place):
                    return False
    except _UNREAD:
        return False
    return True


def _asked(wb, before, steps):
    """{sheet name: the addresses the steps have written}; before: the addresses with a value until then."""
    asked = {ws.title: {address for address, cell in ws._cells.items() if cell.value is not None}
             - before.get(ws.title, set()) for ws in wb.worksheets}
    for step in steps:
        if step["op"] == "set_cell":
            asked[step["sheet"]].add(_coordinate(step["cell"]))
    return asked


def _inherit(wb, old, asked):
    """Gives each new cell with a value the whole style of its row, else of its column, as a spreadsheet
    program does when one types there. False when that style shows a date and the number is none.
    old: {sheet name: the addresses with a cell in the source}; asked: see _untouched."""
    last = xlsx_edit.MAX_DATE + xlsx_edit.DAY_END - (xlsx_edit.DATE_SHIFT if wb.epoch.year == 1904 else 0)
    for ws in wb.worksheets:
        columns = sorted(ws.column_dimensions.values(), key=lambda line: line.min)
        for address in asked[ws.title] - old.get(ws.title, set()):
            cell, row = ws._cells[address], ws.row_dimensions.get(address[0])
            at = bisect.bisect(columns, address[1], key=lambda line: line.min)
            line = row if row is not None and row.has_style else columns[at - 1] if at else None
            if cell.value is None or line is None or line is not row and line.max < address[1]:
                continue  # an empty cell is not written, so its line shows
            if type(cell.value) in (int, float) and not xlsx_edit.MIN_DATE <= cell.value <= last \
                    and xlsx_edit._is_date_format(line.number_format):
                return False
            cell._style = copy.copy(line._style)
    return True


def _shows_date(code):
    """Whether a number format shows a date; code: as _formats gives it, an unknown built-in one as its number."""
    return code in _EAST_DATES or xlsx_edit._is_date_format(code)


@dataclass(frozen=True, slots=True)
class Landing:
    """One place a step wrote to. cell: (row, column), None for a new sheet. kind and value, as read_cells gives
    them: "text" a str, "number" and "date" a float, or an int for a whole number no float holds (a date is a
    number in a date format), "bool" a bool; and
    "empty" (a cleared cell) and "sheet" (a new one) with None. A text is the one that was asked for: a file may
    hold one of only white space shortened, see text_landed. The user's text, not for a log."""
    sheet: str
    cell: tuple[int, int] | None
    kind: str
    value: str | float | int | bool | None = None


def text_landed(text, cell):
    """Whether a cell of the finished file (as read_cells gives it, None for a cell it does not name) holds the text
    of a Landing. openpyxl marks a text of only white space to be kept when it writes with lxml and not without, so
    there are two forms: the text itself, and what _shown leaves of it without the mark."""
    return (cell or ("text", "")) in (("text", text), ("text", _shown(text, {})))


def _landings(wb, landed):
    """A Landing for each place in landed (xlsx_edit.Edited), in the order of the steps. wb: as it is saved, so
    a cell has the format that says whether its number is a date."""
    found = []
    for name, cells in landed:
        if cells is None:
            found.append(Landing(name, None, "sheet"))
            continue
        for row, column, value in cells:
            if value is None:
                found.append(Landing(name, (row, column), "empty"))
            elif type(value) is bool:
                found.append(Landing(name, (row, column), "bool", value))
            elif type(value) is str:
                found.append(Landing(name, (row, column), "text", _decoded(value)))
            else:
                cell = wb[name]._cells[row, column]
                shown = cell.number_format  # asked first: a new cell has no _style before it
                date = _shows_date(shown) or cell._style.numFmtId in xlsx_edit.BUILTIN_DATES
                found.append(Landing(name, (row, column), "date" if date else "number",
                                     float(value)))
    return tuple(found)


def read_cells(data):
    """{sheet name: {(row, column): (kind, value)}} of every cell with a value in untrusted .xlsx bytes, the
    sheets in their order, or Refused(reason). An empty text is no value: the library stores none for it. It
    reads the parts of the file itself, not through the library that writes them, and says what is stored:
    "text", "number", "date", "bool" as in Landing, "error" with its text and "formula" with its text (of an
    array or a data table: with its range), never a formula's stored result. A formula in a number format other
    than General has the code of that format as a third item, and the number of the built-in one that follows the
    locale (14 and 22) as a fourth. More than MAX_TOTAL_CELLS cells, empty ones too, or as many in merged ranges
    and links, are Refused("too_large:cells"), more than MAX_TOTAL_CHARS characters of text (a shared string
    counts once) Refused("too_large:chars"). A cell that shares the formula of
    another gives its own text; only that text is asked of the library. Never raises."""
    try:
        manifest = validate_zip(data)
        if isinstance(manifest, Refused):
            return manifest
        refused = studio_deps.require("xlsx")  # _facts takes the default colours from it
        if refused is not None:
            return refused
        sheets, formats, *_ = _facts(manifest, {}, {
            "cells": MAX_TOTAL_CELLS, "ranges": MAX_TOTAL_CELLS, "chars": MAX_TOTAL_CHARS})
        dates = [_shows_date(entry[0][0]) for entry in formats]
        book = None
        if any(value == _SHARED for facts in sheets.values() for value, _ in facts["cells"].values()):
            import openpyxl

            _quiet()
            book = openpyxl.load_workbook(io.BytesIO(_rebuild(manifest)), read_only=False, keep_vba=False,
                                          keep_links=False, data_only=False)
        found = {}
        for name, facts in sheets.items():
            cells = found[name] = {}
            for address, (value, style) in facts["cells"].items():
                if value is None or value == ("text", ""):
                    continue
                kind = value[0]
                if kind == "n":
                    cells[address] = "date" if dates[style] else "number", _number(value[1])
                elif kind == "b":
                    cells[address] = "bool", value[1] in ("1", "true")
                elif kind in ("text", "e"):
                    cells[address] = "text" if kind == "text" else "error", value[1]
                else:
                    code, builtin = formats[style][0]
                    if value == _SHARED:
                        value = book[name]._cells[address].value[1:]
                    elif kind == "formula":
                        value = value[1]
                    cells[address] = ("formula", value) + (
                        () if code.casefold() == "general" else (code,) if builtin is None else (code, builtin))
        return found
    except _No as no:
        return Refused(no.args[0] if no.args[0].startswith("too_large:") else "cells_unread")
    except Exception:  # a form it does not know: typed refusal, nothing partial
        return Refused("cells_unread")


@dataclass(frozen=True, slots=True)
class Derived:
    """The changed copy and what else is different in it. dropped: (sheet name, kind) of what the source had
    and the copy has not, the kinds printer_settings, empty_drawing, phonetic and ignored_errors; added:
    "calc_pr" when the source had none; landed: where the steps wrote; heights: (sheet name,
    number of rows) where the program had fitted the height of a row itself and the copy has it as set by hand
    (openpyxl writes customHeight beside every height), so it no longer follows the text. Sheet names are the
    user's text, not for a log."""
    data: bytes
    dropped: tuple[tuple[str, str], ...] = ()
    added: tuple[str, ...] = ()
    landed: tuple[Landing, ...] = ()
    heights: tuple[tuple[str, int], ...] = ()


def derive_xlsx(data, steps):
    """The bytes of a changed copy of data (untrusted .xlsx bytes) after the steps of
    xlsx_edit.apply_steps, or Refused(reason). All or nothing: a refused step gives no bytes. Never
    raises; data itself stays as it is; writes no file."""
    done = derive_report(data, steps)
    return done.data if isinstance(done, Derived) else done


def derive_report(data, steps):
    """derive_xlsx with its facts: Derived or Refused(reason)."""
    try:
        manifest = validate_zip(data)
        if isinstance(manifest, Refused):
            return manifest
        try:
            *expected, held, dropped = _editable(manifest)
        except _No as no:
            return Refused(no.args[0])
        refused = studio_deps.require("xlsx")
        if refused is not None:
            return refused
        import openpyxl

        _quiet()
        try:
            wb = openpyxl.load_workbook(io.BytesIO(_rebuild(manifest)), read_only=False, keep_vba=False,
                                        keep_links=False, data_only=False)
        except Exception:
            return Refused("load_failed")
        if _counted(wb) != tuple(expected) or not _same(wb, *held):
            return Refused("not_editable:lost")
        filled = {ws.title: {address for address, cell in ws._cells.items() if cell.value is not None}
                  for ws in wb.worksheets}
        shared = {ws.title: {address: cell.value[1:] for address, cell in ws._cells.items()
                             if cell.data_type == "f" and type(cell.value) is str} for ws in wb.worksheets}
        done = xlsx_edit.apply_steps(wb, steps)
        if not isinstance(done, xlsx_edit.Edited):
            return Refused(done.reason)
        added = ()
        if wb.calculation is None:  # nowhere to ask for the calculation below
            wb.calculation, added = openpyxl.workbook.properties.CalcProperties(), ("calc_pr",)
        asked, known = _asked(wb, filled, steps), {}
        try:
            before = _facts(manifest, known)
        except _UNREAD:
            return Refused("not_editable:lost")
        old = {name: facts["cells"].keys() for name, facts in before[0].items()}  # wb has more: merged ranges
        if not _inherit(wb, old, asked):
            return Refused(xlsx_edit.OUTSIDE_DATES)
        wb.template = False  # the copy of a template is a workbook
        wb.calculation.fullCalcOnLoad = True  # openpyxl stores no formula results
        for ws in wb.worksheets:  # openpyxl counts the column groups only after it wrote this attribute
            ws.column_dimensions.max_outline = ws.sheet_format.outlineLevelCol
            for address in asked[ws.title]:  # what a step wrote gets its text to write, as in _same
                cell = ws._cells.get(address)
                if cell is not None and type(cell.value) is float:
                    cell._value = _written(cell.value)
                    cell.data_type = "n"
        out = _saved(lambda: wb, "edit_failed")
        if isinstance(out, Refused):
            return out
        saved = validate_zip(out)
        if isinstance(saved, Refused):
            return saved
        if not _untouched(before, saved, asked, shared, known):
            return Refused("not_editable:lost")
        return Derived(out, tuple(dropped), added, _landings(wb, done.landed), tuple(
            (name, facts["fitted"]) for name, facts in before[0].items() if facts["fitted"]))
    except Exception:  # any library or unexpected error: typed refusal, nothing partial
        return Refused("edit_failed")
