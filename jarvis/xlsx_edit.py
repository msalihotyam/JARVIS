"""Apply edit steps to a workbook object that the caller hands in (V2 AC5, slice XLSXEDIT1).

Pure: no library import, no file, no network, no log. Of the workbook only create_sheet, sheetnames,
worksheets, read_only, write_only, data_only, epoch, _cell_styles and _number_formats are used; of a sheet title,
cell, merged_cells, tables and _cells. _cells is private, but it is the only way to look at the cells of a sheet
without creating new ones; a sheet without it (streaming modes) is refused. _cell_styles and _number_formats are
the only place that tells the format of a cell without a style of its own, and a cell's _style the only one that
tells an East Asian built-in date format.

A step is one plain dict with exactly these keys:
  {"op": "set_cell", "sheet": name, "cell": "B3", "value": value}
  {"op": "append_rows", "sheet": name, "rows": [[value, ...], ...]}
  {"op": "add_sheet", "name": name}
A value is None, bool, int, float or str. Text is always stored as text, also when it starts with "=".
Later steps see earlier ones: a sheet that was just added can be filled in the same call.
A written or cleared cell keeps its format and loses its hyperlink.
Refused because the file would contradict itself: a cell of a merged range other than its top left one, any
cell of an array formula or data table that covers more than one cell, a cell in the header or totals row
of a table; and a number that is no date in a cell with a date format. The top left cell of a merged range
and an array formula or data table of a single cell can be written.

apply_steps() never raises. Every step is checked before the first one is applied, so a refusal leaves
the workbook as it was. The one exception is EDIT_FAILED: the workbook object itself broke while it was
written, it may be half edited and the caller must throw it away.
"""

import re
from dataclasses import dataclass, field

MAX_STEPS = 200
MAX_SHEETS = 20
MAX_NAME = 31
MAX_ROWS = 10_000  # last row that may be written
MAX_COLUMNS = 200  # last column that may be written
MAX_STR = 32_767
MAX_TOTAL_CELLS = 200_000  # new cells in one call
MAX_TOTAL_CHARS = 2_000_000  # new characters in one call
MAX_SCAN = MAX_ROWS * MAX_COLUMNS  # existing cells looked at in one call, all touched sheets together
MAX_INT = 2**53
MAX_FLOAT = 9.99999999999999e307
MIN_DATE = -693_593  # 0001-01-01 as a day number, 1900 date system
MAX_DATE = 2_958_465  # 9999-12-31 as a day number, 1900 date system
DATE_SHIFT = 1_462  # days between the 1900 and the 1904 date system
DAY_END = 1 - 1 / 86_400_000  # part of the last day that is accepted; its last millisecond may round up to year 10000
MAX_FORMAT = 255  # longest number format Excel knows
FIRST_CUSTOM_FORMAT = 164  # number formats below it are built in and have no text in the workbook
# the built-in ones that show a date or time; 27-36 and 50-58 are the East Asian ones
BUILTIN_DATES = frozenset([*range(14, 23), *range(27, 37), 45, 46, 47, *range(50, 59)])

BAD_WORKBOOK = "bad_input:workbook"
BAD_STEPS = "bad_input:steps"
BAD_STEP = "bad_input:step"
BAD_CELL = "bad_input:cell"
BAD_VALUE = "bad_input:value"
BAD_ROWS = "bad_input:rows"
BAD_NAME = "bad_input:name"
UNKNOWN_STEP = "unknown_step"
UNKNOWN_SHEET = "unknown_sheet"
OUTSIDE_LIMITS = "cell_outside_limits"
MERGED_CELL = "merged_cell"
ARRAY_FORMULA = "array_formula_cell"
TABLE_CELL = "table_header_or_total_cell"
OUTSIDE_DATES = "number_outside_dates"
FORMAT_TOO_LONG = "number_format_too_long"
DUPLICATE_SHEET = "duplicate_sheet_name"
TOO_MANY_STEPS = "too_many_steps"
TOO_MANY_SHEETS = "too_many_sheets"
TOO_MANY_CELLS = "too_many_cells"
TOO_MANY_CHARS = "too_many_chars"
SHEET_TOO_LARGE = "sheet_too_large"
EDIT_FAILED = "edit_failed"

_KEYS = {
    "set_cell": {"op", "sheet", "cell", "value"},
    "append_rows": {"op", "sheet", "rows"},
    "add_sheet": {"op", "name"},
}
_CELL_REF = re.compile("([A-Z]{1,3})([1-9][0-9]{0,6})")
_RANGE_REF = re.compile("([A-Z]{1,3})([1-9][0-9]{0,6})(?::([A-Z]{1,3})([1-9][0-9]{0,6}))?")
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_ESCAPE = re.compile("_(?=x[0-9A-Fa-f]{4}_)")
_ESCAPED_NAME = re.compile("_[xX][0-9A-Fa-f]{4}_")
_NAME_FORBIDDEN = frozenset("[]:*?/\\\t\n\r")
_FORMAT_QUOTED = re.compile('".*?"')
_FORMAT_LITERAL = re.compile(r'".*?"|\[(?!hh?\]|mm?\]|ss?\])[^\]]*(\]|\Z)')
_DATE_LETTER = re.compile(r"(?<![_\\])[dmhysDMHYS]")


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Edited:
    """landed: one entry for each step, in order: (sheet name, None) for a new sheet, else (sheet name,
    ((row, column, value as written), ...)), an appended row without its empty values."""
    steps: int
    landed: tuple = field(default=(), compare=False)


class _Stop(Exception):
    """Internal: carries one closed reason code, never input text."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class _Sheet:
    """What the plan knows about one sheet; ws is None while the sheet is only planned."""

    def __init__(self, ws):
        self.cells = {} if ws is None else ws._cells  # (row, column) -> cell, read only here
        self.fixed = []  # (reason, top, left, bottom, right): ranges that must not be written into
        self.rows = {}  # row -> number of used cells
        self.planned = {}  # (row, column) -> used after the steps so far
        self.floor = 0  # last row taken by a fixed range or by a row that was appended blank
        if ws is not None:
            self._look(ws)
        self.top = max(self.rows, default=0)  # last row with a used cell

    def _look(self, ws):
        for (row, _), cell in self.cells.items():
            if _used(cell):
                self.rows[row] = self.rows.get(row, 0) + 1
                ref = getattr(cell.value, "ref", None)  # array formula or data table
                if ref is not None:
                    area = _area(ref)
                    if area[:2] != area[2:]:
                        self.fixed.append((ARRAY_FORMULA, *area))
        for table in ws.tables.values():
            top, left, bottom, right = _area(table.ref)
            header = 1 if table.headerRowCount is None else table.headerRowCount
            totals = table.totalsRowCount or 0
            if header:
                self.fixed.append((TABLE_CELL, top, left, top + header - 1, right))
            if totals:
                self.fixed.append((TABLE_CELL, bottom - totals + 1, left, bottom, right))
        self.fixed += [(MERGED_CELL, r.min_row, r.min_col, r.max_row, r.max_col) for r in ws.merged_cells.ranges]
        self.floor = max((bottom for _, _, _, bottom, _ in self.fixed), default=0)

    def check(self, row, column):
        for reason, top, left, bottom, right in self.fixed:
            if top <= row <= bottom and left <= column <= right:
                if reason != MERGED_CELL or (row, column) != (top, left):
                    raise _Stop(reason)

    def mark(self, row, column, used):
        """Remember that a planned step fills or clears this cell."""
        key = (row, column)
        before = self.planned.get(key)
        if before is None:
            before = key in self.cells and _used(self.cells[key])
        self.planned[key] = used
        self.rows[row] = self.rows.get(row, 0) + used - before
        self.top = max(self.top, row)
        while self.top and not self.rows.get(self.top):
            self.top -= 1

    def last(self):
        """Last row that is in use; formatted empty rows do not count."""
        return max(self.top, self.floor)


def _used(cell):
    return cell.value is not None or cell.hyperlink is not None


def _area(ref):
    """(top, left, bottom, right) of "A1" or "A1:B2"; anything else is a workbook we cannot judge."""
    match = _RANGE_REF.fullmatch(ref.replace("$", ""))
    if match is None:
        raise _Stop(BAD_WORKBOOK)
    left, top, right, bottom = match.groups()
    area = int(top), _column(left), int(bottom or top), _column(right or left)
    if area[0] > area[2] or area[1] > area[3]:
        raise _Stop(BAD_WORKBOOK)  # reversed: no cell would ever be inside
    return area


def _column(letters):
    column = 0
    for letter in letters:
        column = column * 26 + ord(letter) - 64
    return column


def _is_date_format(number_format):
    """Same question as the library asks when it loads a number: does the first section show a date or time?"""
    return _DATE_LETTER.search(_FORMAT_LITERAL.sub(_literal, number_format.split(";")[0])) is not None


def _literal(match):
    """Nothing for a literal. A "[" that is never closed is none: no bracket after it closes, only quotes count."""
    return _FORMAT_QUOTED.sub("", match[0]) if match[1] == "" else ""


def _utf16_units(text):
    """Length as the file format counts it: a character outside the BMP is two."""
    return len(text.encode("utf-16-le")) // 2


def _coordinate(ref):
    match = _CELL_REF.fullmatch(ref) if type(ref) is str else None
    if match is None:
        raise _Stop(BAD_CELL)
    return int(match[2]), _column(match[1])


def _check_place(row, column):
    if row > MAX_ROWS or column > MAX_COLUMNS:
        raise _Stop(OUTSIDE_LIMITS)


def _sheet_name(name):
    if type(name) is not str or not name:
        raise _Stop(BAD_NAME)
    name = name[: MAX_NAME + 1]  # one too many is enough for the length check below
    if _XML_INVALID.search(name) or _ESCAPED_NAME.search(name) or not _NAME_FORBIDDEN.isdisjoint(name):
        raise _Stop(BAD_NAME)
    if name[0] == "'" or name[-1] == "'" or name.casefold() == "history" or not name.strip():
        raise _Stop(BAD_NAME)
    if _utf16_units(name) > MAX_NAME:
        raise _Stop(BAD_NAME)
    return name


class _Plan:
    """Checks the steps one by one against the workbook and collects what has to be written."""

    def __init__(self, workbook):
        if getattr(workbook, "read_only", False) or getattr(workbook, "write_only", False):
            raise _Stop(BAD_WORKBOOK)  # streaming modes cannot be edited in place
        if getattr(workbook, "data_only", False):
            raise _Stop(BAD_WORKBOOK)  # loaded without its formulas: saving it would lose them
        self.names = {name.casefold() for name in workbook.sheetnames}
        self.sheets = {ws.title: ws for ws in workbook.worksheets}
        self.known = {}
        self.count = len(workbook.sheetnames)  # two names may be equal when casefolded
        self.workbook = workbook
        self.min_date = MIN_DATE
        self.max_date = MAX_DATE
        if getattr(getattr(workbook, "epoch", None), "year", None) == 1904:
            self.min_date -= DATE_SHIFT
            self.max_date -= DATE_SHIFT
        self.formats = {}  # number format -> shows a date
        self.looked = 0
        self.cells = 0
        self.chars = 0
        self.actions = []

    def add(self, step):
        if type(step) is not dict:
            raise _Stop(BAD_STEP)
        step = dict(step)
        if any(type(key) is not str for key in step):
            raise _Stop(BAD_STEP)
        op = step.get("op")
        if type(op) is not str or op not in _KEYS:
            raise _Stop(UNKNOWN_STEP)
        if set(step) != _KEYS[op]:
            raise _Stop(BAD_STEP)
        if op == "add_sheet":
            self._add_sheet(step["name"])
        elif op == "set_cell":
            self._set_cell(step["sheet"], step["cell"], step["value"])
        else:
            self._append_rows(step["sheet"], step["rows"])

    def _add_sheet(self, name):
        name = _sheet_name(name)
        if name.casefold() in self.names:
            raise _Stop(DUPLICATE_SHEET)
        if self.count >= MAX_SHEETS:
            raise _Stop(TOO_MANY_SHEETS)
        self.count += 1
        self.names.add(name.casefold())
        self.known[name] = _Sheet(None)
        self.actions.append((name, None))

    def _sheet(self, name):
        if type(name) is not str:
            raise _Stop(UNKNOWN_SHEET)
        if name not in self.known:
            if name not in self.sheets:
                raise _Stop(UNKNOWN_SHEET)
            ws = self.sheets[name]
            self.looked += len(ws._cells)
            if self.looked > MAX_SCAN:
                raise _Stop(SHEET_TOO_LARGE)
            self.known[name] = _Sheet(ws)
        return self.known[name]

    def _set_cell(self, name, ref, value):
        sheet = self._sheet(name)
        row, column = _coordinate(ref)
        _check_place(row, column)
        sheet.check(row, column)
        value = self._value(value)
        self._check_date(sheet, row, column, value)
        sheet.mark(row, column, value is not None)
        self.actions.append((name, [(row, column, value)]))

    def _append_rows(self, name, rows):
        sheet = self._sheet(name)
        if type(rows) not in (list, tuple):
            raise _Stop(BAD_ROWS)
        rows = rows[: MAX_ROWS + 1]
        if not rows:
            raise _Stop(BAD_ROWS)
        start = sheet.last()
        cells = []
        for row, values in enumerate(rows, start + 1):
            if type(values) not in (list, tuple):
                raise _Stop(BAD_ROWS)
            values = values[: MAX_COLUMNS + 1]
            if not values:
                raise _Stop(BAD_ROWS)
            _check_place(row, len(values))
            for column, value in enumerate(values, 1):
                value = self._value(value)
                if value is not None:
                    self._check_date(sheet, row, column, value)
                    sheet.mark(row, column, True)
                    cells.append((row, column, value))
            if all(value is None for value in values):
                sheet.floor = row  # a blank row keeps its place, a filled one only while it is filled
        self.actions.append((name, cells))

    def _check_date(self, sheet, row, column, value):
        """A number that is no date would be read back as an error value from a cell with a date format."""
        if type(value) not in (int, float) or self.min_date <= value <= self.max_date + DAY_END:
            return
        cell = sheet.cells.get((row, column))
        if cell is None or not getattr(cell, "has_style", True):
            number_format = self._default_format()  # saved without a style, so read back with the default one
        elif getattr(getattr(cell, "_style", None), "numFmtId", None) in BUILTIN_DATES:
            number_format = "yyyy"  # the library has no text for the East Asian ones and says "General"
        else:
            number_format = cell.number_format or ""
        if len(number_format) > MAX_FORMAT:
            raise _Stop(FORMAT_TOO_LONG)
        if number_format not in self.formats:
            self.formats[number_format] = _is_date_format(number_format)
        if self.formats[number_format]:
            raise _Stop(OUTSIDE_DATES)

    def _default_format(self):
        """Number format of the workbook's first cell style, the one of every cell without a style."""
        styles = getattr(self.workbook, "_cell_styles", None)
        if not styles:
            return ""
        index = styles[0].numFmtId
        if index < FIRST_CUSTOM_FORMAT:
            return "yyyy" if index in BUILTIN_DATES else ""
        return self.workbook._number_formats[index - FIRST_CUSTOM_FORMAT]

    def _value(self, value):
        self.cells += 1
        if self.cells > MAX_TOTAL_CELLS:
            raise _Stop(TOO_MANY_CELLS)
        kind = type(value)
        if value is None or kind is bool:
            return value
        if kind is int and -MAX_INT <= value <= MAX_INT:
            return value
        if kind is float and abs(value) <= MAX_FLOAT:  # false for nan and inf too
            return value
        if kind is not str or len(value) > MAX_STR or _XML_INVALID.search(value):
            raise _Stop(BAD_VALUE)
        # stored form: one line break character, and a literal _xHHHH_ kept literal
        text = _ESCAPE.sub("_x005F_", value.replace("\r\n", "\n").replace("\r", "\n"))
        units = _utf16_units(text)
        if units > MAX_STR:
            raise _Stop(BAD_VALUE)
        self.chars += units
        if self.chars > MAX_TOTAL_CHARS:
            raise _Stop(TOO_MANY_CHARS)
        return text


def _write(workbook, plan):
    sheets = dict(plan.sheets)
    for name, cells in plan.actions:
        if cells is None:
            sheets[name] = workbook.create_sheet(title=name)
            continue
        for row, column, value in cells:
            cell = sheets[name].cell(row=row, column=column)
            cell.value = value
            cell.hyperlink = None  # the old link belongs to the old value
            if type(value) is str:
                cell.data_type = "s"  # text, never a formula or an error code


def apply_steps(workbook, steps):
    """Edited(steps) after all steps were applied to workbook, else Refused(reason). Never raises."""
    if type(steps) not in (list, tuple):
        return Refused(BAD_STEPS)
    steps = steps[: MAX_STEPS + 1]
    if not steps:
        return Refused(BAD_STEPS)
    if len(steps) > MAX_STEPS:
        return Refused(TOO_MANY_STEPS)
    try:
        plan = _Plan(workbook)
        for step in steps:
            plan.add(step)
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # not a workbook, or one that cannot be read: nothing was written yet
        return Refused(BAD_WORKBOOK)
    try:
        _write(workbook, plan)
    except Exception:  # the object broke while written; no detail leaves this module
        return Refused(EDIT_FAILED)
    return Edited(len(steps), tuple((name, None if cells is None else tuple(cells)) for name, cells in plan.actions))
