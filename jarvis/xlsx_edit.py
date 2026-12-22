"""Apply edit steps to a workbook object that the caller hands in (V2 AC5, slice XLSXEDIT1).

Pure: no library import, no file, no network, no log. The workbook is used through the small API
create_sheet / sheetnames / worksheets / cell / max_row / max_column / merged_cells only.

A step is one plain dict with exactly these keys:
  {"op": "set_cell", "sheet": name, "cell": "B3", "value": value}
  {"op": "append_rows", "sheet": name, "rows": [[value, ...], ...]}
  {"op": "add_sheet", "name": name}
A value is None, bool, int, float or str. Text is always stored as text, also when it starts with "=".
Later steps see earlier ones: a sheet that was just added can be filled in the same call.

apply_steps() never raises. Every step is checked before the first one is applied, so a refusal leaves
the content as it was. The one exception is EDIT_FAILED: the workbook object itself broke while it was
written, it may be half edited and the caller must throw it away.
"""

import re
from dataclasses import dataclass

MAX_STEPS = 200
MAX_SHEETS = 20
MAX_NAME = 31
MAX_ROWS = 10_000  # last row that may be written
MAX_COLUMNS = 200  # last column that may be written
MAX_STR = 32_767
MAX_TOTAL_CELLS = 200_000  # new cells in one call
MAX_TOTAL_CHARS = 2_000_000  # new characters in one call
MAX_SCAN = 200_000  # cells looked at to find the last used row of one sheet
MAX_INT = 2**53
MAX_FLOAT = 9.99999999999999e307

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
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_ESCAPE = re.compile("_(?=x[0-9A-Fa-f]{4}_)")
_ESCAPED_NAME = re.compile("_[xX][0-9A-Fa-f]{4}_")
_NAME_FORBIDDEN = frozenset("[]:*?/\\")


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Edited:
    steps: int


class _Stop(Exception):
    """Internal: carries one closed reason code, never input text."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class _Sheet:
    """What the plan knows about one sheet; ws is None while the sheet is only planned."""

    def __init__(self, ws):
        self.ws = ws
        self.merged = [] if ws is None else _merged(ws)
        self.last = 0 if ws is None else None  # last used row, looked up on the first append
        self.written = 0  # last row a planned set_cell fills


def _merged(ws):
    return [(r.min_row, r.min_col, r.max_row, r.max_col) for r in ws.merged_cells.ranges]


def _last_used_row(sheet):
    """Last row that holds a value or belongs to a merged range; formatted empty rows do not count."""
    ws = sheet.ws
    max_row, max_column = ws.max_row, ws.max_column
    looked = 0
    last = 0
    for row in range(max_row, 0, -1):
        looked += max_column
        if looked > MAX_SCAN:
            raise _Stop(SHEET_TOO_LARGE)
        if any(ws.cell(row=row, column=column).value is not None for column in range(1, max_column + 1)):
            last = row
            break
    return max([last] + [bottom for _, _, bottom, _ in sheet.merged])


def _coordinate(ref):
    match = _CELL_REF.fullmatch(ref) if type(ref) is str else None
    if match is None:
        raise _Stop(BAD_CELL)
    column = 0
    for letter in match[1]:
        column = column * 26 + ord(letter) - 64
    return int(match[2]), column


def _check_place(row, column):
    if row > MAX_ROWS or column > MAX_COLUMNS:
        raise _Stop(OUTSIDE_LIMITS)


def _sheet_name(name):
    if type(name) is not str or not name:
        raise _Stop(BAD_NAME)
    name = name[: MAX_NAME + 1]  # one too many is enough for the length check below
    if _XML_INVALID.search(name) or _ESCAPED_NAME.search(name) or not _NAME_FORBIDDEN.isdisjoint(name):
        raise _Stop(BAD_NAME)
    if name[0] == "'" or name[-1] == "'" or name.casefold() == "history":
        raise _Stop(BAD_NAME)
    if len(name.encode("utf-16-le")) > 2 * MAX_NAME:
        raise _Stop(BAD_NAME)
    return name


class _Plan:
    """Checks the steps one by one against the workbook and collects what has to be written."""

    def __init__(self, workbook):
        self.names = {name.casefold() for name in workbook.sheetnames}
        self.sheets = {ws.title: ws for ws in workbook.worksheets}
        self.known = {}
        self.count = len(self.names)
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
            self.known[name] = _Sheet(self.sheets[name])
        return self.known[name]

    def _set_cell(self, name, ref, value):
        sheet = self._sheet(name)
        row, column = _coordinate(ref)
        _check_place(row, column)
        for top, left, bottom, right in sheet.merged:
            if top <= row <= bottom and left <= column <= right and (row, column) != (top, left):
                raise _Stop(MERGED_CELL)
        value = self._value(value)
        if value is not None:
            sheet.written = max(sheet.written, row)
        self.actions.append((name, [(row, column, value)]))

    def _append_rows(self, name, rows):
        sheet = self._sheet(name)
        if type(rows) not in (list, tuple):
            raise _Stop(BAD_ROWS)
        rows = rows[: MAX_ROWS + 1]
        if not rows:
            raise _Stop(BAD_ROWS)
        if sheet.last is None:
            sheet.last = _last_used_row(sheet)
        start = max(sheet.last, sheet.written)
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
                    cells.append((row, column, value))
        sheet.last = start + len(rows)
        self.actions.append((name, cells))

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
        if len(text) > MAX_STR:
            raise _Stop(BAD_VALUE)
        self.chars += len(text)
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
    return Edited(len(steps))
