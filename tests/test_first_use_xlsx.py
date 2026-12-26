"""FUXLSX1: the first real use of the Excel editor, as whole journeys.

A workbook with the parts and attributes that Excel, LibreOffice or Google Sheets write goes the way the
later caller sends it: load_xlsx reads it, derive_xlsx makes the changed copy, load_xlsx reads the copy
back. Nothing is faked: the modules are pure and the library is the real openpyxl. The samples are
written by hand from what these programs save; none is a file of the user.
"""

import io
import tempfile
import unittest
from pathlib import Path

from jarvis.studio_deps import Refused
from jarvis.studio_xlsx import derive_xlsx, load_xlsx
from tests.test_studio_xlsx import (CT_NS, MAIN_NS, MISSING, REL_NS, STEP, WB_TYPE, editable_bytes,
                                    openpyxl_importable, rels_part, xlsx_bytes)

OFFICE = "application/vnd.openxmlformats-officedocument.spreadsheetml."
TYPES = ('<Types xmlns="%s"><Default Extension="rels" '
         'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
         '<Default Extension="xml" ContentType="application/xml"/>'
         '<Override PartName="/xl/workbook.xml" ContentType="%s"/>%s</Types>' % (CT_NS, WB_TYPE, "".join(
             '<Override PartName="/xl/%s.xml" ContentType="%s%s+xml"/>' % (part, OFFICE, kind)
             for part, kind in (("worksheets/sheet1", "worksheet"), ("styles", "styles"),
                                ("sharedStrings", "sharedStrings")))))
LIRA = '#,##0.00\\ "₺"'
LONG_DATE = "[$-41F]d\\ mmmm\\ yyyy;@"
TL = '_-* #,##0.00\\ "TL"_-;\\-* #,##0.00\\ "TL"_-;_-* "-"??\\ "TL"_-;_-@_-'
STYLES = ('<styleSheet xmlns="%s"><numFmts count="3">%s</numFmts>'
          '<fonts count="1"><font><sz val="11"/><name val="Calibri"/><family val="2"/><charset val="162"/></font></fonts>'
          '<fills count="2"><fill><patternFill patternType="none"/></fill>'
          '<fill><patternFill patternType="gray125"/></fill></fills>'
          '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
          '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
          '<cellXfs count="5">%s</cellXfs>'
          '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>' % (
              MAIN_NS,
              "".join('<numFmt numFmtId="%d" formatCode="%s"/>' % (164 + i, code.replace('"', "&quot;"))
                      for i, code in enumerate((LIRA, LONG_DATE, TL))),
              "".join('<xf numFmtId="%d" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>' % i
                      for i in (0, 14, 164, 165, 166))))
WORDS = ("Tarih", "Açıklama", "Tutar", "Kira ödemesi", "Şubat", "Toplam")
STRINGS = '<sst xmlns="%s" count="6" uniqueCount="6">%s</sst>' % (
    MAIN_NS, "".join("<si><t>%s</t></si>" % word for word in WORDS))
ROWS = ('<row r="1" spans="1:3"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row>'
        '<row r="2" spans="1:3" x14ac:dyDescent="0.25"><c r="A2" s="1"><v>46000</v></c><c r="B2" t="s"><v>3</v></c>'
        '<c r="C2" s="2"><v>1500.5</v></c></row>'
        '<row r="3" spans="1:3"><c r="A3" s="3"><v>46030</v></c><c r="B3" t="s"><v>4</v></c><c r="C3" s="4"><v>200</v></c></row>'
        '<row r="4" spans="1:3"><c r="B4" t="s"><v>5</v></c><c r="C4" s="2"><f>SUM(C2:C3)</f><v>1700.5</v></c></row>')
READ = [["Tarih", "Açıklama", "Tutar"], ["2025-12-09", "Kira ödemesi", 1500.5],
        ["2026-01-08", "Şubat", 200], [None, "Toplam", "=SUM(C2:C3)"]]
ONE_SHEET = '<sheet name="Bütçe" sheetId="1" r:id="rId1"/>'


def sheet(rows=ROWS, before="", after="", form='defaultRowHeight="15"'):
    """A worksheet as Excel saves it; before and after stand around the cells."""
    return ('<worksheet xmlns="%s" xmlns:r="%s" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
            'mc:Ignorable="x14ac xr" xmlns:x14ac="http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac" '
            'xmlns:xr="http://schemas.microsoft.com/office/spreadsheetml/2014/revision" '
            'xr:uid="{00000000-0001-0000-0000-000000000000}"><dimension ref="A1:C4"/>'
            '<sheetViews><sheetView tabSelected="1" workbookViewId="0"/></sheetViews>'
            '<sheetFormatPr %s x14ac:dyDescent="0.25"/>%s<sheetData>%s</sheetData>%s'
            '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/></worksheet>'
            % (MAIN_NS, REL_NS, form, before, rows, after))


def workbook(sheets=ONE_SHEET, names="", calc='<calcPr calcId="191029"/>', more="",
             start='<fileVersion appName="xl" lastEdited="7" lowestEdited="7" rupBuild="27328"/>'
                   '<workbookPr defaultThemeVersion="166925"/><bookViews><workbookView windowWidth="28800"/></bookViews>'):
    return ('<workbook xmlns="%s" xmlns:r="%s">%s<sheets>%s</sheets>%s%s%s</workbook>'
            % (MAIN_NS, REL_NS, start, sheets, names, calc, more))


def source(page=None, book=None, second=None):
    parts = {"[Content_Types].xml": TYPES, "_rels/.rels": rels_part(("officeDocument", "xl/workbook.xml")),
             "xl/workbook.xml": book or workbook(), "xl/worksheets/sheet1.xml": page or sheet(),
             "xl/styles.xml": STYLES, "xl/sharedStrings.xml": STRINGS}
    rels = [("worksheet", "worksheets/sheet1.xml"), ("styles", "styles.xml"), ("sharedStrings", "sharedStrings.xml")]
    if second is not None:
        parts["xl/worksheets/sheet2.xml"] = second
        parts["[Content_Types].xml"] = TYPES.replace("</Types>", '<Override PartName="/xl/worksheets/sheet2.xml" '
                                                     'ContentType="%sworksheet+xml"/></Types>' % OFFICE)
        rels.append(("worksheet", "worksheets/sheet2.xml"))
    parts["xl/_rels/workbook.xml.rels"] = rels_part(*rels)
    return xlsx_bytes(parts)


def put(cell, value, name="Bütçe"):
    return {"op": "set_cell", "sheet": name, "cell": cell, "value": value}


def append(rows, name="Bütçe"):
    return {"op": "append_rows", "sheet": name, "rows": rows}


class FirstUseTests(unittest.TestCase):
    def setUp(self):
        self.real = openpyxl_importable()

    def absent(self):
        """Without openpyxl: say so, and check the one typed refusal instead."""
        if not self.real:
            self.assertEqual(derive_xlsx(editable_bytes(), [STEP]), MISSING)
        return not self.real

    def rows(self, data, index=0):
        book = load_xlsx(data)
        self.assertNotIsInstance(book, Refused)
        return book["sheets"][index]["rows"]

    def edited(self, data, *steps):
        """The changed copy, both as bytes and as the library opens it."""
        import openpyxl
        kept = bytes(data)
        out = derive_xlsx(data, list(steps))
        self.assertIsInstance(out, bytes, str(out)[:80])
        self.assertEqual(data, kept)
        return out, openpyxl.load_workbook(io.BytesIO(out))

    def test_excel_file_comes_back_with_one_cell_changed(self):
        if self.absent():
            return
        data = source()
        self.assertEqual(self.rows(data), READ)
        out, _ = self.edited(data, put("B2", "Kira (Ocak)"))
        self.assertEqual(self.rows(out), [READ[0], [READ[1][0], "Kira (Ocak)", 1500.5], *READ[2:]])

    def test_libreoffice_file_can_be_edited(self):
        if self.absent():
            return
        rows = ROWS.replace("<f>", '<f aca="false">').replace(
            '<row r="2" ', '<row r="2" customFormat="false" ht="12.8" hidden="false" customHeight="false" '
                           'outlineLevel="0" collapsed="false" ')
        data = source(sheet(rows), workbook(
            start='<fileVersion appName="Calc"/><workbookPr backupFile="false" showObjects="all" date1904="false"/>'
                  '<workbookProtection/>',
            calc='<calcPr iterateCount="100" refMode="A1" iterate="false" iterateDelta="0.001"/>',
            more='<extLst><ext xmlns:loext="http://schemas.libreoffice.org/" '
                 'uri="{7626C862-2A13-11E5-B345-FEFF819CDC9F}"><loext:extCalcPr stringRefSyntax="CalcA1"/></ext></extLst>'))
        out, _ = self.edited(data, put("C3", 250))
        self.assertEqual(self.rows(out), [*READ[:2], ["2026-01-08", "Şubat", 250], READ[3]])

    def test_google_sheets_file_without_a_drawing_part_can_be_edited(self):
        if self.absent():
            return
        data = source(book=workbook(start="<workbookPr/>", names="<definedNames/>", calc="<calcPr/>"))
        out, _ = self.edited(data, put("C3", 250))
        self.assertEqual(self.rows(out), [*READ[:2], ["2026-01-08", "Şubat", 250], READ[3]])

    def test_formulas_stay_and_are_calculated_on_opening(self):
        if self.absent():
            return
        rows = ROWS.replace("</row><row r=\"3\"", '<c r="D2"><f t="shared" ref="D2:D3" si="0">C2*2</f><v>3001</v></c>'
                            '</row><row r="3"').replace("</row><row r=\"4\"", '<c r="D3"><f t="shared" si="0"/>'
                                                        "<v>400</v></c></row><row r=\"4\"")
        out, book = self.edited(source(sheet(rows)), put("C3", 300), put("B4", "=C4"))
        page = book["Bütçe"]
        self.assertEqual([page[at].value for at in ("C3", "C4", "D2", "D3")], [300, "=SUM(C2:C3)", "=C2*2", "=C3*2"])
        self.assertEqual((page["B4"].value, page["B4"].data_type), ("=C4", "s"))  # a given text never calculates
        self.assertTrue(book.calculation.fullCalcOnLoad)

    def test_merged_cells_stay_merged_and_a_covered_cell_says_why(self):
        if self.absent():
            return
        rows = ROWS + '<row r="5"><c r="A5" t="s"><v>5</v></c><c r="B5"/></row>'
        data = source(sheet(rows, after='<mergeCells count="1"><mergeCell ref="A5:B5"/></mergeCells>'))
        self.assertEqual(derive_xlsx(data, [put("B5", "x")]), Refused("merged_cell"))
        out, book = self.edited(data, put("A5", "Genel toplam"), append([["not"]]))
        self.assertEqual([str(ref) for ref in book["Bütçe"].merged_cells.ranges], ["A5:B5"])
        self.assertEqual((book["Bütçe"]["A5"].value, book["Bütçe"]["A6"].value), ("Genel toplam", "not"))

    def test_filter_and_the_rows_it_hides_stay(self):
        if self.absent():
            return
        names = ('<definedNames><definedName name="_xlnm._FilterDatabase" localSheetId="0" hidden="1">'
                 "Bütçe!$A$1:$C$3</definedName></definedNames>")
        page = sheet(ROWS.replace('<row r="3" ', '<row r="3" hidden="1" '),
                     after='<autoFilter ref="A1:C3"><filterColumn colId="1"><filters><filter val="Kira ödemesi"/>'
                           "</filters></filterColumn></autoFilter>")
        out, book = self.edited(source(page, workbook(names=names)), put("C2", 1600), append([[None, "Not", 1]]))
        page = book["Bütçe"]
        self.assertEqual(page.auto_filter.ref, "A1:C3")
        self.assertEqual(page.auto_filter.filterColumn[0].filters.filter, ["Kira ödemesi"])
        self.assertTrue(page.row_dimensions[3].hidden)
        self.assertEqual(self.rows(out)[4], [None, "Not", 1])

    def test_hidden_sheet_is_read_and_stays_hidden(self):
        if self.absent():
            return
        two = ONE_SHEET + '<sheet name="Gizli" sheetId="2" state="hidden" r:id="rId4"/>'
        data = source(book=workbook(two), second=sheet())
        self.assertEqual(self.rows(data, 1), READ)
        out, book = self.edited(data, put("C2", 3), put("C2", 4, "Gizli"))
        self.assertEqual([(page.title, page.sheet_state) for page in book], [("Bütçe", "visible"), ("Gizli", "hidden")])
        self.assertEqual((self.rows(out)[1][2], self.rows(out, 1)[1][2]), (3, 4))

    def test_dates_stay_dates_and_a_day_number_becomes_a_date(self):
        if self.absent():
            return
        out, book = self.edited(source(), put("A2", 46001))
        self.assertEqual([row[0] for row in self.rows(out)], ["Tarih", "2025-12-10", "2026-01-08", None])
        self.assertTrue(book["Bütçe"]["A2"].is_date)
        self.assertEqual(book["Bütçe"]["A3"].number_format, LONG_DATE)

    def test_turkish_number_formats_and_letters_stay(self):
        if self.absent():
            return
        out, book = self.edited(source(), put("C2", 1234.56), put("C3", -7), put("B3", "ığüşöç İĞÜŞÖÇ ₺"))
        page = book["Bütçe"]
        self.assertEqual([(page[at].value, page[at].number_format) for at in ("C2", "C3")], [(1234.56, LIRA), (-7, TL)])
        self.assertEqual(self.rows(out)[2][1], "ığüşöç İĞÜŞÖÇ ₺")

    def test_several_edits_in_one_request_all_arrive_or_none(self):
        if self.absent():
            return
        steps = [put("C2", 1600), append([["Mart", None, True], ["Nisan", "a\r\nb"]]), {"op": "add_sheet", "name": "Özet"},
                 append([["Kalem", "Tutar"], ["Kira", 2.5]], "Özet"), put("A1", "Başlık", "Özet"), put("B3", None)]
        out, book = self.edited(source(), *steps)
        self.assertEqual(book.sheetnames, ["Bütçe", "Özet"])
        self.assertEqual(self.rows(out), [READ[0], ["2025-12-09", "Kira ödemesi", 1600], ["2026-01-08", None, 200], READ[3],
                                          ["Mart", None, True], ["Nisan", "a\nb"]])
        self.assertEqual(self.rows(out, 1), [["Başlık", "Tutar"], ["Kira", 2.5]])
        self.assertEqual(derive_xlsx(source(), [*steps, put("A1", 1, "Yok")]), Refused("unknown_sheet"))

    def test_grouped_columns_keep_their_group_bar(self):
        """The level count of the groups makes the room for the bar; the copy lost it without a word."""
        if self.absent():
            return
        page = sheet(before='<cols><col min="2" max="3" width="9" outlineLevel="1" customWidth="1"/></cols>',
                     form='defaultRowHeight="15" outlineLevelCol="1"')
        out, book = self.edited(source(page), put("C2", 1600), {"op": "add_sheet", "name": "Özet"})
        for _ in range(2):  # the copy of the copy too
            self.assertEqual(book["Bütçe"].sheet_format.outlineLevelCol, 1)
            self.assertEqual(book["Bütçe"].column_dimensions["B"].outlineLevel, 1)
            self.assertFalse(book["Özet"].sheet_format.outlineLevelCol)
            out, book = self.edited(out, put("C2", 1700))

    def test_saved_copy_is_edited_again_after_a_restart(self):
        """The modules hold no state: what the next run needs is the copy on disk alone."""
        if self.absent():
            return
        with tempfile.TemporaryDirectory(prefix="FUXLSX1-") as folder:
            first, second = Path(folder, "bütçe.xlsx"), Path(folder, "bütçe-2.xlsx")
            first.write_bytes(source())
            second.write_bytes(self.edited(first.read_bytes(), put("A2", 46001), append([["Mart", "Su", 90]]))[0])
            out, book = self.edited(second.read_bytes(), put("C5", 95), append([["Nisan", "Su", 80]]))
            self.assertEqual(self.rows(out), [READ[0], ["2025-12-10", *READ[1][1:]], *READ[2:],
                                              ["Mart", "Su", 95], ["Nisan", "Su", 80]])
            self.assertEqual(book["Bütçe"]["C2"].number_format, LIRA)
            self.assertEqual(self.rows(second.read_bytes())[4], ["Mart", "Su", 90])
            self.assertEqual(first.read_bytes(), source())


if __name__ == "__main__":
    unittest.main()
