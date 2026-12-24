"""Is the workbook read back the workbook that was asked for? (XLSXVERIFY1)

compare_books(asked, read) -> MATCH | MISMATCH | Refused. Pure: two books in, one
answer out; no file, no library, no log. Never raises, and no reason carries cell text or a name.
read_date1904(data) -> bool | Refused: the date system that the bytes of an .xlsx name, for the
"date1904" below. It opens no path and never raises either.
A book is {"sheets": [{"name": str, "rows": [[None|bool|int|float|str, ...], ...], "header": bool}]}
(header is optional and is not compared: the read-back book has none).
The caller owns both books and does not change them during the call.

Two things a plain value cannot say, and the reader of the file has to add (XLSXRULE1):
- a cell may be ("text", "=...") or ("formula", "=..."): what the file stores it as. In the asked
  book a plain "=..." is what the editor makes of it, a text; a formula that was there before the
  edit has to be marked there, or a formula that turned into a text goes unseen;
- in the asked book only, ("stored", text): a text that was in the file before the edit and is kept,
  given as the library read it. It is compared without the escape described below;
- "date1904": bool next to "sheets": the date system of the book, needed to check a date.
  A file that names none has the 1900 system, but only read_date1904, which sees the whole workbook
  part, may say so: a book without the key stays "not known" here.
A number in a cell with a date format reads back as datetime.time (0 <= number < 1), as
datetime.timedelta (formats like [h]:mm) or as datetime.datetime (the rest); a cell may be one of these.

MATCH needs the same sheets in the same order and the same value and kind in every cell. Only what
storing a workbook changes by itself is allowed for, always from asked to read:
- a float is stored with 16 significant digits, and an integral one may come back as an int;
- "" comes back as None, and empty cells or rows at the end may be missing or added;
- CRLF and a lone CR are stored as LF. In a formula and in a cell marked "stored" they may also come back
  as they were: the library keeps them when it writes with lxml. Both are the same formula or text here.
  Not so a CRLF saved on Windows without lxml: it comes back as two LF, a real second line break: MISMATCH;
- text shaped like "_xHHHH_" comes back with its "_" escaped as "_x005F_". Unescaped it is a
  MISMATCH: Excel would show another character. A cell marked "formula" or "stored" is stored without
  this, and so is every formula: an asked "=..." without a mark is escaped only where it reads back as a text;
- a date, time or duration equals the number that the library turns into exactly that value. The
  library reads these to the millisecond, so a smaller difference is not visible in the read book.

Refused means "could not be checked", never "fine":
- bad_input:<field>: one of the books has the wrong shape, a wrong cell type or is over a cap;
- unverifiable:formula: everything is equal, but a cell reads back as "=..." without the mark
  "text": it is a formula, or nobody said that it is not, so equality proves nothing there;
- unverifiable:date_system: one date system explains every date of the book, but the read book does
  not say which one it has. The other system would show the same dates for other numbers (45000 and
  43538 are both 15 March 2023), so equality proves nothing. No system for all of them: MISMATCH;
- unverifiable:duration_size: a duration, asked or read, is over 2**53 microseconds (about 104249
  days). The library's float arithmetic is too coarse there: numbers a second apart read back equal,
  and a kept duration may come back as another one;
- unverifiable:date: everything is equal, but a date reads back as 28 February 1900 or as 1 March
  1900 00:00 in the 1900 system. Days 59 and 60 (Excel's 29 February 1900) both read back as
  28 February, and a number just below 60 is rounded up to the same midnight as 61.
"""

import math
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from xml.parsers import expat

from jarvis import office_zip

MATCH = "match"
MISMATCH = "mismatch"

MAX_SHEETS = 20
MAX_ROWS = 10_000
MAX_CELLS_PER_ROW = 200
MAX_TOTAL_CELLS = 200_000
MAX_STR = 32_767
MAX_TOTAL_CHARS = 2_000_000
MAX_INT = 10**16  # above 2**53: a float below 1e16 is stored as plain digits and reads back as int

EPOCH_1900 = datetime(1899, 12, 30)
EPOCH_1904 = datetime(1904, 1, 1)
DAY_59 = datetime(1900, 2, 28)
DAY_61 = datetime(1900, 3, 1)
MAX_SPAN = timedelta(microseconds=2**53)  # above it a float does not hold every microsecond

_MAIN_TYPE = office_zip._OOXML + "spreadsheetml.sheet.main+xml"
_TEMPLATE_TYPE = office_zip._OOXML + "spreadsheetml.template.main+xml"
_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main "  # as expat puts it before a name
MAX_NAMESPACE = 1000  # characters of one namespace name in the workbook part; a real one has under 100
MAX_EXPANDED = 20_000_000  # names in that part times its longest namespace name, about what expat writes out
_BOOLEANS = {"0": False, "false": False, "1": True, "true": True}  # the four words of xsd:boolean

_ESCAPE = re.compile(r"_(?=x[0-9A-Fa-f]{4}_)")


@dataclass(frozen=True)
class Refused:
    reason: str


class _Bad(Exception):
    """Internal: which field is wrong. Never leaves this module."""


def _lines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _stored(value):
    """An asked value as the file keeps it."""
    if type(value) is str:
        return _ESCAPE.sub("_x005F_", _lines(value))
    if type(value) is float:
        return float("%.16g" % value)
    if type(value) is tuple and value[0] == "text":  # a formula is not escaped
        return (value[0], _stored(value[1]))
    return value


def _cell(value):
    """None, or (kind, value): the kind keeps True apart from 1 and 1 apart from "1". A "=..." that
    nobody marked is of the kind "unmarked"."""
    kind = type(value)
    if value is None:
        return None
    if kind is bool:
        return ("bool", value)
    if kind is int and -MAX_INT <= value <= MAX_INT:
        return ("number", value)
    if kind is float and math.isfinite(value):
        return ("number", value)
    if kind is str and len(value) <= MAX_STR:
        if value.startswith("="):
            return ("unmarked", value)
        return ("text", value) if value else None
    if kind is tuple and len(value) == 2 and all(type(part) is str for part in value):
        mark, text = value
        if mark in ("text", "formula") and text.startswith("=") and len(text) <= MAX_STR:
            return (mark, text)
        if mark == "stored" and 0 < len(text) <= MAX_STR:
            return (mark, text)  # as the file already keeps it: not escaped once more
    if kind is datetime and value.tzinfo is None:
        return ("date", value)
    if kind is time and value.tzinfo is None:
        return ("time", value)
    if kind is timedelta:
        return ("duration", value)
    raise _Bad("cell")


def _trim(items, empty):
    while items and items[-1] == empty:
        items.pop()
    return items


def _fields(value, field):
    """A copy of a dict with str keys only. Items first: no key is compared before its type is known."""
    if type(value) is not dict:
        raise _Bad(field)
    items = list(value.items())
    if any(type(key) is not str for key, _ in items):
        raise _Bad(field)
    return dict(items)


def _items(value, most, field):
    """A copy of a list, at most `most` long: the cap holds for what is walked."""
    if type(value) is not list:
        raise _Bad(field)
    value = tuple(value)
    if len(value) > most:
        raise _Bad(field)
    return value


def _snapshot(book, asked):
    """(date1904 or None, [(name, rows)]) in comparable form, without empty cells and rows at the
    end. Every dict and list is copied once and only the copy is used."""
    book = _fields(book, "sheets")
    if not {"sheets"} <= set(book) <= {"sheets", "date1904"}:
        raise _Bad("sheets")
    if type(book.get("date1904", False)) is not bool:
        raise _Bad("date1904")
    sheets = _items(book["sheets"], MAX_SHEETS, "sheets")
    if not sheets:
        raise _Bad("sheets")
    out, cells, chars = [], 0, 0
    for sheet in sheets:
        sheet = _fields(sheet, "sheet")
        if not {"name", "rows"} <= set(sheet) <= {"name", "rows", "header"}:
            raise _Bad("sheet")
        if type(sheet["name"]) is not str:
            raise _Bad("sheet_name")
        if type(sheet.get("header", False)) is not bool:
            raise _Bad("header")
        kept = []
        for row in _items(sheet["rows"], MAX_ROWS, "rows"):
            row = _items(row, MAX_CELLS_PER_ROW, "rows")
            cells += len(row)
            if cells > MAX_TOTAL_CELLS:
                raise _Bad("too_much")
            line = []
            for value in row:
                cell = _cell(value)
                if not asked and type(value) is tuple and value[0] == "stored":
                    raise _Bad("cell")  # what the file stores needs no such mark
                text = value[1] if type(value) is tuple else value
                if type(text) is str:
                    chars += len(text)
                    if chars > MAX_TOTAL_CHARS:
                        raise _Bad("too_much")
                line.append(_cell(_stored(value)) if asked else cell)
            kept.append(_trim(line, None))
        out.append((sheet["name"], _trim(kept, [])))
    return book.get("date1904"), out


def _as_date(number, date1904):
    """The date or time the library reads for this number: its own steps, so equal means equal."""
    day, part = divmod(number, 1)
    clock = timedelta(milliseconds=round(part * 86400 * 1000))
    if 0 <= number < 1 and not clock.days:
        return (datetime.min + clock).time()
    if not date1904 and 0 < number < 60:
        day += 1  # Excel's 1900 has a 29 February, day 60
    return (EPOCH_1904 if date1904 else EPOCH_1900) + timedelta(days=day) + clock


def _as_duration(number):
    whole = timedelta(days=number)
    if whole.microseconds:
        return timedelta(seconds=whole.total_seconds() // 1, microseconds=round(whole.microseconds, -3))
    return whole


def _is_date(want, date, date1904):
    """Is the asked cell this date or time in this date system?"""
    kind, value = want
    if kind != "number":
        return want == date
    try:
        return _as_date(value, date1904) == date[1]
    except OverflowError:  # no date has this number
        return False


def _compare_duration(want, got):
    """MATCH, MISMATCH or Refused for a cell that reads back as a duration."""
    kind, value = want
    if kind not in ("number", "duration"):
        return MISMATCH
    try:
        shown = _as_duration(value) if kind == "number" else value
    except OverflowError:  # no duration has this number
        return MISMATCH
    if any(not -MAX_SPAN <= span <= MAX_SPAN for span in (shown, got[1])):
        return Refused("unverifiable:duration_size")
    return MATCH if shown == got[1] else MISMATCH


def _same_text(want, got):
    """Is the asked "=..." the one read? Without a mark it is wanted as a text (escaped) or as a formula
    (not escaped); what was read decides, and where that has no mark either both are possible.
    Only two formulas are compared without regard to the kind of line end."""
    (asked, text), (kind, read) = want, got
    if asked == "unmarked" and kind in ("unmarked", "formula"):
        return _stored(read) == text or (kind == "unmarked" and read == text)
    if asked == "formula" and kind in ("unmarked", "formula"):  # a number or bool has no line ends
        return _lines(text) == _lines(read)
    return text == read


def _compare(want, got, date1904):
    """MATCH, MISMATCH or Refused for one cell. date1904 is None when the read book does not say.
    The caller has already checked that a date or time fits a date system."""
    if want is None or got is None:
        return MATCH if want is got else MISMATCH
    if got[0] == "duration":
        return _compare_duration(want, got)
    if got[0] in ("date", "time"):
        if got[0] == "date" and date1904 is None:
            return Refused("unverifiable:date_system")
        if got[0] == "date" and not date1904 and DAY_59 <= got[1] <= DAY_61:
            return Refused("unverifiable:date")
        return MATCH
    if want[0] == "stored":  # a CR in it is kept with lxml and comes back as LF without
        want = ("text", want[1] if got[1] == want[1] else _lines(want[1]))
    if got[0] in ("unmarked", "formula") or want[0] in ("unmarked", "formula"):
        if not _same_text(want, got) or {want[0], got[0]} == {"text", "formula"}:
            return MISMATCH
        return MATCH if got[0] == "text" else Refused("unverifiable:formula")
    return MATCH if want == got else MISMATCH


def _shape(sheets):
    return [(name, [len(row) for row in rows]) for name, rows in sheets]


def compare_books(asked, read):
    """MATCH, MISMATCH, or Refused(reason) when the two books could not be compared."""
    try:
        (asked1904, want), (date1904, got) = _snapshot(asked, True), _snapshot(read, False)
    except _Bad as bad:
        return Refused("bad_input:" + str(bad))
    if _shape(want) != _shape(got) or (None not in (asked1904, date1904) and asked1904 != date1904):
        return MISMATCH
    systems = (False, True) if date1904 is None else (date1904,)  # those that fit every date so far
    answer = MATCH
    for (_, want_rows), (_, got_rows) in zip(want, got):
        for want_row, got_row in zip(want_rows, got_rows):
            for asked_cell, cell in zip(want_row, got_row):
                if asked_cell and cell and cell[0] in ("date", "time"):
                    systems = tuple(system for system in systems if _is_date(asked_cell, cell, system))
                    if not systems:
                        return MISMATCH
                one = _compare(asked_cell, cell, date1904)
                if one == MISMATCH:  # a real difference wins over what cannot be checked
                    return MISMATCH
                if answer == MATCH:
                    answer = one
    return answer


def _types(data, parts, left):
    """The Default rows by extension and the Override rows by part name, each in a table of its own.

    An Override has to name a member exactly as the zip spells it, for the library looks it up so."""
    defaults, overrides = {}, {}
    for tag, row in office_zip._rows(data, "Types", left):
        kind = row["ContentType"].casefold()
        office_zip._screen(kind)
        if tag == "Default":
            table, key = defaults, row["Extension"].casefold()
        else:
            table, key = overrides, row["PartName"]
            if not key.startswith("/") or key[1:] not in parts:
                raise _Bad("part name")
        if key in table or not kind.strip():
            raise _Bad("types")
        table[key] = kind
    return defaults, overrides


def _namespaces():
    """A check for each start tag that keeps the namespace-aware parser small: it writes the whole
    namespace name out before every element name and every prefixed attribute name."""
    names = longest = 0

    def start(_tag, attrs, _depth):
        nonlocal names, longest
        names += 1
        for key, value in attrs.items():
            if key == "xmlns" or key.startswith("xmlns:"):
                longest = max(longest, len(value))
            elif ":" in key:
                names += 1
        if longest > MAX_NAMESPACE or names * longest > MAX_EXPANDED:
            raise _Bad("namespace")

    return start


def _workbook_part(data):
    """The bytes of the one part that the types and the root relationships both call the workbook."""
    members = office_zip._members(data)
    starts = office_zip._starts(data, members)
    parts = {member.name: member for member in members}
    left = [office_zip.MAX_ELEMENTS, office_zip.MAX_RELATIONSHIPS]
    defaults, overrides = _types(office_zip._inflate(data, parts[office_zip._TYPES], starts), parts, left)
    mains = office_zip._relationships(office_zip._inflate(data, parts[office_zip._ROOT_RELS], starts), left)
    (name,) = [target.removeprefix("/") for target in mains]
    # some programs give the type to the extension; the library then takes the part of the usual name
    usual = {"xml"} if name == "xl/workbook.xml" else set()
    books = [{key for key, kind in table.items() if kind in (_MAIN_TYPE, _TEMPLATE_TYPE)}
             for table in (defaults, overrides)]
    kind = overrides.get("/" + name) or (defaults.get("xml") if usual else None)
    if kind != _MAIN_TYPE or not books[0] <= usual or not books[1] <= {"/" + name}:
        raise _Bad("workbook")
    part = office_zip._inflate(data, parts[name], starts)
    office_zip._xml(part, left, _namespaces())  # to its end, inside the caps and without a DTD
    return part


def _date1904(part):
    """The date system of a whole workbook part; no workbookPr or no attribute is the 1900 system."""
    found, path = [], []

    def start(tag, attrs):
        if not path and tag != _MAIN_NS + "workbook":
            raise _Bad("root")
        own = len(path) == 1 and tag == _MAIN_NS + "workbookPr"
        # the library goes by the local name; Excel itself writes one of another namespace deeper down
        named = tag.rpartition(" ")[2] == "workbookPr"
        if named and not own and (len(path) == 1 or tag.startswith(_MAIN_NS)):
            raise _Bad("workbookPr")
        # an element of that name counts too: the library fills the attribute from a child of workbookPr
        words = [key for key in (*attrs, tag) if key.rpartition(" ")[2].casefold() == "date1904"]
        if words and (not own or words != ["date1904"]):
            raise _Bad("date1904")
        if own:
            found.append(_BOOLEANS[attrs["date1904"]] if words else False)
        path.append(tag)

    parser = expat.ParserCreate(namespace_separator=" ", intern=None)  # keeps no table of the names
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda _tag: path.pop()
    parser.Parse(part, True)
    if len(found) > 1:
        raise _Bad("workbookPr")
    return found[0] if found else False


def read_date1904(data):
    """True or False as the file says it; Refused when its workbook part is not there, cannot be read
    to its end, or names the date system twice or with another word.

    Limit: a root relationship to "./xl/workbook.xml" is Refused, though the library opens such a file."""
    if type(data) is not bytes or len(data) > office_zip.MAX_INPUT:
        return Refused("bad_input:file")
    try:
        return _date1904(_workbook_part(data))
    except Exception:  # whatever went wrong, the date system is not known
        return Refused("unverifiable:date_system")
