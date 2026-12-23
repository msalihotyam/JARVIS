"""TABLEXLSX1: turn a window table into the bytes of an .xlsx file.

Standard library only, so it works on a PC without any spreadsheet package.
Every cell is an inline string: text that looks like a formula, a number or a
date stays the text the person saw. Nothing is written to disk and nothing is
logged; bad input gives a typed `Refused` that never carries cell text.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from xml.sax.saxutils import escape

# A window table is at most 500 rows of 64 cells. The caps are above that and
# low enough that the worst case (7 bytes per character, about 70 per cell)
# stays under the 16 MiB unpacked size that the file check allows.
MAX_ROWS = 1_000  # the head counts as a row
MAX_COLS = 100
MAX_CELLS = 50_000
MAX_CELL_UNITS = 32_767  # Excel's own limit, in UTF-16 units
MAX_CELL_LINE_FEEDS = 253  # Excel's own limit
MAX_TOTAL_CHARS = 1_000_000

MAX_WIDTH = 60
WIDTH_MARGIN = 2

_ZIP_TIME = (2000, 1, 1, 0, 0, 0)  # fixed, so equal tables give equal bytes
_SURROGATE = re.compile("[\ud800-\udfff]")
# XML cannot hold these characters; the format writes them as _xHHHH_. A plain
# "_" that would start such a code (also one completed by the "_" of the next
# written code) is itself written as _x005F_, so every text reads back the same.
_CONTROL = "\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff"
_CODED = re.compile(f"[{_CONTROL}]|_(?=x[0-9A-Fa-f]{{4}}[_{_CONTROL}])")

_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_PKG = "http://schemas.openxmlformats.org/package/2006"
_DOC = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml"

_FIXED_PARTS = (
    ("[Content_Types].xml",
     f'{_XML}<Types xmlns="{_PKG}/content-types">'
     '<Default Extension="rels" ContentType='
     '"application/vnd.openxmlformats-package.relationships+xml"/>'
     '<Default Extension="xml" ContentType="application/xml"/>'
     f'<Override PartName="/xl/workbook.xml" ContentType="{_TYPE}.sheet.main+xml"/>'
     '<Override PartName="/xl/worksheets/sheet1.xml" '
     f'ContentType="{_TYPE}.worksheet+xml"/></Types>'),
    ("_rels/.rels",
     f'{_XML}<Relationships xmlns="{_PKG}/relationships"><Relationship Id="rId1" '
     f'Type="{_DOC}/officeDocument" Target="xl/workbook.xml"/></Relationships>'),
    ("xl/workbook.xml",
     f'{_XML}<workbook xmlns="{_MAIN}" xmlns:r="{_DOC}"><sheets>'
     '<sheet name="Tablo" sheetId="1" r:id="rId1"/></sheets></workbook>'),
    ("xl/_rels/workbook.xml.rels",
     f'{_XML}<Relationships xmlns="{_PKG}/relationships"><Relationship Id="rId1" '
     f'Type="{_DOC}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'),
)


@dataclass(frozen=True)
class Refused:
    """No file was made; `reason` is a fixed word, never cell text."""

    reason: str


def table_bytes(head: object, rows: object) -> bytes | Refused:
    """The .xlsx bytes of one table: `head` is a list of texts (empty when the
    table has none), `rows` a list of such lists. Never raises on bad input."""
    if type(head) not in (list, tuple) or type(rows) not in (list, tuple):
        return Refused("bad_table")
    table = _copied(head, rows)
    refused = table if type(table) is Refused else _check(table)
    if refused is not None:
        return refused
    lines = [[text.replace("\r\n", "\n").replace("\r", "\n") for text in row]
             for row in table]
    return _pack(_sheet(lines))


def _copied(head: list | tuple, rows: list | tuple) -> list | Refused:
    """The head and the rows as own lists. Each list of the caller is read
    once, one entry past its cap at most, and only the copy is checked: a
    change made meanwhile cannot get past a check."""
    head = head[:MAX_COLS + 1]
    source = [*([head] if head else []), *rows[:MAX_ROWS + 1]]
    if len(source) > MAX_ROWS:
        return Refused("too_many_rows")
    table = []
    cells = 0
    for row in source:
        if type(row) not in (list, tuple):
            return Refused("bad_table")
        copy = row[:MAX_COLS + 1]
        if len(copy) > MAX_COLS:
            return Refused("too_many_columns")
        cells += len(copy)
        if cells > MAX_CELLS:
            return Refused("too_many_cells")
        table.append(copy)
    return table


def _check(table: list) -> Refused | None:
    chars = 0
    for row in table:
        for text in row:
            if type(text) is not str:
                return Refused("bad_cell")
            chars += len(text)
            if chars > MAX_TOTAL_CHARS:
                return Refused("too_much_text")
            if _SURROGATE.search(text):
                return Refused("bad_text")
            if len(text.encode("utf-16-le")) // 2 > MAX_CELL_UNITS:
                return Refused("cell_too_long")
            # CR LF is one line end; each line end becomes one line feed.
            if (text.count("\n") + text.count("\r") - text.count("\r\n")
                    > MAX_CELL_LINE_FEEDS):
                return Refused("too_many_line_feeds")
    return None if chars else Refused("empty_table")


def _sheet(table: list[list[str]]) -> str:
    widths: dict[int, int] = {}
    body: list[str] = []
    for number, row in enumerate(table, 1):
        body.append(f'<row r="{number}">')
        for index, text in enumerate(row):
            if not text:
                continue
            longest = max(len(line) for line in text.split("\n"))
            widths[index] = max(widths.get(index, 0), longest)
            body.append(f'<c r="{_letters(index)}{number}" t="inlineStr"><is>'
                        f'<t xml:space="preserve">{_encoded(text)}</t></is></c>')
        body.append("</row>")
    cols = "".join(
        f'<col min="{index + 1}" max="{index + 1}" '
        f'width="{min(longest + WIDTH_MARGIN, MAX_WIDTH)}" customWidth="1"/>'
        for index, longest in sorted(widths.items()))
    return (f'{_XML}<worksheet xmlns="{_MAIN}"><cols>{cols}</cols>'
            f'<sheetData>{"".join(body)}</sheetData></worksheet>')


def _encoded(text: str) -> str:
    return escape(_CODED.sub(lambda hit: f"_x{ord(hit.group()):04X}_", text))


def _letters(index: int) -> str:
    high, low = divmod(index, 26)
    return (chr(64 + high) if high else "") + chr(65 + low)


def _pack(sheet: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in (*_FIXED_PARTS, ("xl/worksheets/sheet1.xml", sheet)):
            info = zipfile.ZipInfo(name, _ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o600 << 16
            archive.writestr(info, text.encode("utf-8"))
    return out.getvalue()
