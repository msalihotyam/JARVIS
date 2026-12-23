"""Is the workbook read back the workbook that was asked for? (XLSXVERIFY1)

compare_books(asked, read) -> MATCH | MISMATCH | Refused. Pure: two books in, one
answer out; no file, no library, no log. Never raises, and no reason carries cell text or a name.
A book is {"sheets": [{"name": str, "rows": [[None|bool|int|float|str, ...], ...], "header": bool}]}
(header is optional and is not compared: the read-back book has none).

MATCH needs the same sheets in the same order and the same value and kind in every cell. Only what
storing a workbook changes by itself is allowed for, always from asked to read:
- a float is stored with 16 significant digits, and an integral one may come back as an int;
- "" comes back as None, and empty cells or rows at the end may be missing or added;
- CRLF and a lone CR are stored as LF;
- text shaped like "_xHHHH_" comes back with its "_" escaped as "_x005F_". Unescaped it is a
  MISMATCH: Excel would show another character.

Refused means "could not be checked", never "fine":
- bad_input:<field>: one of the books has the wrong shape, a wrong cell type or is over a cap;
- unverifiable:formula: everything is equal, but a cell reads back as "=...". The read-back book
  shows a formula and a text starting with "=" the same way, so equality proves nothing there;
- unverifiable:changed: a book was changed while it was read (each is read twice, both must agree).
"""

import math
import re
from dataclasses import dataclass

MATCH = "match"
MISMATCH = "mismatch"

MAX_SHEETS = 20
MAX_ROWS = 10_000
MAX_CELLS_PER_ROW = 200
MAX_TOTAL_CELLS = 200_000
MAX_STR = 32_767
MAX_TOTAL_CHARS = 2_000_000
MAX_INT = 10**16  # above 2**53: a float below 1e16 is stored as plain digits and reads back as int

_ESCAPE = re.compile(r"_(?=x[0-9A-Fa-f]{4}_)")


@dataclass(frozen=True)
class Refused:
    reason: str


class _Bad(Exception):
    """Internal: which field is wrong. Never leaves this module."""


def _stored(value):
    """An asked value as the file keeps it."""
    if type(value) is str:
        return _ESCAPE.sub("_x005F_", value.replace("\r\n", "\n").replace("\r", "\n"))
    if type(value) is float:
        return float("%.16g" % value)
    return value


def _cell(value):
    """None, or (kind, value): the kind keeps True apart from 1 and 1 apart from "1"."""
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
        return ("text", value) if value else None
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
    """[(name, rows)] in comparable form, without empty cells and rows at the end. Every dict and
    list is copied once and only the copy is used."""
    book = _fields(book, "sheets")
    if set(book) != {"sheets"}:
        raise _Bad("sheets")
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
                if type(value) is str:
                    chars += len(value)
                    if chars > MAX_TOTAL_CHARS:
                        raise _Bad("too_much")
                line.append(_cell(_stored(value)) if asked else cell)
            kept.append(_trim(line, None))
        out.append((sheet["name"], _trim(kept, [])))
    return out


def compare_books(asked, read):
    """MATCH, MISMATCH, or Refused(reason) when the two books could not be compared."""
    try:
        want, got = _snapshot(asked, True), _snapshot(read, False)
        # Rows are copied one by one, so one pass can mix two states of a book; a second pass shows it.
        steady = want == _snapshot(asked, True) and got == _snapshot(read, False)
    except _Bad as bad:
        return Refused("bad_input:" + str(bad))
    if not steady:
        return Refused("unverifiable:changed")
    if want != got:
        return MISMATCH
    for _name, rows in got:
        for row in rows:
            for cell in row:
                if cell is not None and cell[0] == "text" and cell[1].startswith("="):
                    return Refused("unverifiable:formula")
    return MATCH
