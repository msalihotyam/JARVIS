"""XLSXREAL2: ordinary files of Excel and Google Sheets that the editor used to refuse.

A file that was printed once, one with an empty drawing part, one with phonetic settings and ignored error
marks, and one without a calcPr are edited, and derive_report names what the copy no longer has. The same
parts in a hostile form stay refused. The bytes are written here from what these programs save: no file of
a real Excel or of a real Google Sheets export was tried. Nothing is faked: the library is the real openpyxl.
"""

import io
import unittest
import zipfile
from unittest import mock

from jarvis import studio_xlsx
from jarvis.studio_deps import Refused
from jarvis.studio_xlsx import derive_report, derive_xlsx, load_xlsx
from tests.test_first_use_xlsx import OFFICE, READ, STRINGS, STYLES, TYPES, put, sheet, workbook
from tests.test_studio_xlsx import (MISSING, REL_NS, STEP, editable_bytes, openpyxl_importable,
                                    rels_part, xlsx_bytes)

RELATION, CONTENT, PART = (Refused("not_editable:" + why) for why in ("relation", "content", "part"))
BIN, DRAWING = "xl/printerSettings/printerSettings1.bin", "xl/drawings/drawing1.xml"
PRINTER = ("printerSettings", "../printerSettings/printerSettings1.bin")
PICTURES = ("drawing", "../drawings/drawing1.xml")
BIN_TYPE = '<Default Extension="bin" ContentType="%sprinterSettings"/>' % OFFICE
DRAWING_TYPE = ('<Override PartName="/xl/drawings/drawing1.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>')
DEVMODE = "Yazıcı".encode("utf-16-le") + b"\x00" * 60 + b"\x01\x04\x00\x05\xdc\x00" + b"\x00" * 200
SETUP = '<pageSetup paperSize="9" orientation="portrait" r:id="rId1"/>'
USE = '<drawing r:id="rId1"/>'
ROOT = ('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="%s"%%s' % REL_NS)
EMPTY = ROOT % "/>"
ANCHOR = ('<xdr:absoluteAnchor><xdr:pos x="0" y="0"/><xdr:ext cx="1" cy="1"/><xdr:clientData/></xdr:absoluteAnchor>')
PHONETIC = '<phoneticPr fontId="1" type="noConversion"/>'
IGNORED = '<ignoredErrors><ignoredError sqref="A2:A3" numberStoredAsText="1"/></ignoredErrors>'
EXT = ('<extLst><ext uri="{78C0D931-6437-407d-A8EE-F0AAD7539E65}" '
       'xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main"><x14:conditionalFormattings/></ext></extLst>')
CHANGED = [*READ[:2], ["2026-01-08", "Şubat", 250], READ[3]]


def page(tail="", after=""):
    """A sheet with tail behind its pageMargins, where these elements stand, and after in front of them."""
    return sheet(after=after).replace("</worksheet>", tail + "</worksheet>")


def file_of(*pages, links=(), more=None, types="", calc='<calcPr calcId="191029"/>'):
    """A workbook of these sheets; links are the relationships of each sheet, more its further parts."""
    names = ["Bütçe", *("Sayfa%d" % i for i in range(2, len(pages) + 1))]
    parts = {"_rels/.rels": rels_part(("officeDocument", "xl/workbook.xml")),
             "xl/workbook.xml": workbook("".join('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (name, i, i)
                                                 for i, name in enumerate(names, 1)), calc=calc),
             "xl/styles.xml": STYLES, "xl/sharedStrings.xml": STRINGS}
    rels = []
    for i, body in enumerate(pages, 1):
        parts["xl/worksheets/sheet%d.xml" % i] = body
        rels.append(("worksheet", "worksheets/sheet%d.xml" % i))
        if i > 1:
            types += ('<Override PartName="/xl/worksheets/sheet%d.xml" ContentType="%sworksheet+xml"/>' % (i, OFFICE))
    for i, of in enumerate(links, 1):
        if of:
            parts["xl/worksheets/_rels/sheet%d.xml.rels" % i] = rels_part(*of)
    parts["xl/_rels/workbook.xml.rels"] = rels_part(*rels, ("styles", "styles.xml"), ("sharedStrings", "sharedStrings.xml"))
    parts["[Content_Types].xml"] = TYPES.replace("</Types>", types + "</Types>")
    parts.update(more or {})
    return xlsx_bytes(parts)


def printed(tail=SETUP, links=(PRINTER,), more=None, types=BIN_TYPE):
    return file_of(page(tail), links=[links], more={BIN: DEVMODE} if more is None else more, types=types)


def drawn(body=EMPTY, tail=USE, links=(PICTURES,), more=None):
    return file_of(page(tail), links=[links], more={DRAWING: body, **(more or {})}, types=DRAWING_TYPE)


class RealFilesCase(unittest.TestCase):
    def setUp(self):
        self.real = openpyxl_importable()

    def absent(self):
        """Without openpyxl: say so, and check the one typed refusal instead."""
        if not self.real:
            self.assertEqual(derive_xlsx(editable_bytes(), [STEP]), MISSING)
        return not self.real

    def edited(self, data, dropped=(), added=(), others=()):
        """The parts of the changed copy: its cells in our own reader, its facts and the untouched source."""
        kept = bytes(data)
        self.assertEqual(load_xlsx(data)["sheets"][0]["rows"], READ)
        done = derive_report(data, [put("C3", 250)])
        self.assertIsInstance(done, studio_xlsx.Derived, str(done)[:80])
        self.assertEqual((done.dropped, done.added), (dropped, added))
        self.assertEqual(derive_xlsx(data, [put("C3", 250)]).__class__, bytes)
        self.assertEqual(data, kept)
        self.assertEqual([one["rows"] for one in load_xlsx(done.data)["sheets"]], [CHANGED, *others])
        with zipfile.ZipFile(io.BytesIO(done.data)) as z:
            return {name: z.read(name) for name in z.namelist()}

    def gone(self, parts, *words):
        """No part name, relationship, content type or element of the copy still speaks of these."""
        for word in words:
            self.assertEqual([name for name, body in parts.items()
                              if word.casefold() in name.casefold() or word.encode() in body], [], word)

    def refused(self, why, data):
        self.assertEqual(derive_xlsx(data, [put("C3", 250)]), why)
        self.assertEqual(derive_report(data, [put("C3", 250)]), why)


class RealFilesTests(RealFilesCase):
    def test_a_printed_file_is_edited_and_the_printer_part_is_gone(self):
        if self.absent():
            return
        parts = self.edited(printed(), (("Bütçe", "printer_settings"),))
        self.gone(parts, "printerSettings", ".bin", "r:id=\"rId1\"/></worksheet>")
        saved = parts["xl/worksheets/sheet1.xml"]
        self.assertIn(b'<pageSetup orientation="portrait" paperSize="9"', saved)
        self.assertNotIn(b":id=", saved)  # no use of a relationship that is no longer there
        self.assertNotIn("xl/worksheets/_rels/sheet1.xml.rels", parts)

    def test_every_sheet_of_a_printed_file_loses_its_own_part(self):
        if self.absent():
            return
        second = "xl/printerSettings/printerSettings2.bin"
        data = file_of(page(SETUP), page(SETUP), links=[[PRINTER], [("printerSettings", "/" + second)]], types=BIN_TYPE,
                       more={BIN: DEVMODE, second: DEVMODE})
        self.gone(self.edited(data, (("Bütçe", "printer_settings"), ("Sayfa2", "printer_settings")), others=[READ]),
                  "printerSettings")

    def test_a_printer_part_with_a_content_type_of_its_own(self):
        if self.absent():
            return
        own = '<Override PartName="/%s" ContentType="%sprinterSettings"/>' % (BIN, OFFICE)
        self.gone(self.edited(printed(types=own), (("Bütçe", "printer_settings"),)), "printerSettings")

    def test_a_file_with_an_empty_google_drawing_is_edited(self):
        if self.absent():
            return
        for body in (EMPTY, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + ROOT % ">\n</xdr:wsDr>"):
            with self.subTest(size=len(body)):
                parts = self.edited(drawn(body), (("Bütçe", "empty_drawing"),))
                self.gone(parts, "drawing1", "<drawing", "/drawing\"")
                self.assertNotIn("xl/worksheets/_rels/sheet1.xml.rels", parts)

    def test_phonetic_and_ignored_errors_are_dropped_and_named(self):
        if self.absent():
            return
        both = (("Bütçe", "phonetic"), ("Bütçe", "ignored_errors"))
        self.gone(self.edited(file_of(page(IGNORED, PHONETIC)), both), "phoneticPr", "ignoredError")
        self.gone(self.edited(file_of(page(IGNORED)), both[1:]), "ignoredError")
        self.gone(self.edited(file_of(page(after=PHONETIC)), both[:1]), "phoneticPr")

    def test_every_form_the_schema_gives_the_dropped_elements_is_edited(self):
        if self.absent():
            return
        marks = ('<ignoredErrors>\r\n <ignoredError sqref="A1:B4 C:C 2:3 D4" formula="true" formulaRange="0" evalError="1"/>'
                 '\t<ignoredError sqref="A2" twoDigitTextYear="1" unlockedFormula="false" emptyCellReference="1" '
                 'listDataValidation="1" calculatedColumn="1"></ignoredError>\n<ignoredError sqref="A3" xmlns:x16r3='
                 '"http://schemas.microsoft.com/office/spreadsheetml/2018/08/main" x16r3:misleadingFormat="1"/></ignoredErrors>')
        for phonetic in ('<phoneticPr fontId="0"/>', '<phoneticPr fontId="12" type="Hiragana" alignment="center">\n</phoneticPr>'):
            with self.subTest(phonetic=phonetic):
                self.gone(self.edited(file_of(page(marks, phonetic)), (("Bütçe", "phonetic"), ("Bütçe", "ignored_errors"))),
                          "phoneticPr", "ignoredError")

    def test_white_space_the_schema_collapses_is_taken(self):  # CDX-XLSXREAL2FIX F9
        if self.absent():
            return
        for sqref in ("A2  A3", " A2:A3 ", "A2\tA3", "A2&#10;&#13;&#9; C:C   2:3&#10;"):
            with self.subTest(sqref=sqref):
                self.edited(file_of(page(IGNORED.replace("A2:A3", sqref).replace('Text="1"', 'Text=" 1&#10;"'),
                                         PHONETIC.replace('"1"', '" 1&#9;"'))),
                            (("Bütçe", "phonetic"), ("Bütçe", "ignored_errors")))

    def test_white_space_between_the_kept_elements_is_taken(self):
        if self.absent():
            return
        rule = ('<conditionalFormatting sqref="C2">\n<cfRule type="expression" priority="1">\r\n<formula>C2&gt;1</formula>\t'
                '</cfRule>\n</conditionalFormatting>')
        body = page(SETUP.replace("/>", ">\n\t</pageSetup>\n"), rule).replace("<row", "\n<row").replace("</c>", "\n</c>\r\n")
        parts = self.edited(file_of(body, links=[(PRINTER,)], more={BIN: DEVMODE}, types=BIN_TYPE),
                            (("Bütçe", "printer_settings"),))
        self.assertIn(b"<formula>C2&gt;1</formula>", parts["xl/worksheets/sheet1.xml"])

    def test_a_workbook_without_calcpr_gets_one(self):
        if self.absent():
            return
        self.assertIn(b'fullCalcOnLoad="1"', self.edited(file_of(page(), calc=""), added=("calc_pr",))["xl/workbook.xml"])
        self.assertIn(b'fullCalcOnLoad="1"', self.edited(file_of(page()))["xl/workbook.xml"])

    def test_all_of_them_in_one_file(self):
        if self.absent():
            return
        data = file_of(page(SETUP + IGNORED + '<drawing r:id="rId2"/>', PHONETIC), links=[[PRINTER, PICTURES]], calc="",
                       more={BIN: DEVMODE, DRAWING: EMPTY}, types=BIN_TYPE + DRAWING_TYPE)
        kinds = ("printer_settings", "empty_drawing", "phonetic", "ignored_errors")
        self.gone(self.edited(data, tuple(("Bütçe", kind) for kind in kinds), ("calc_pr",)),
                  "printerSettings", "drawing1", "phoneticPr", "ignoredError")

    def test_a_file_with_none_of_them_reports_nothing(self):
        if self.absent():
            return
        self.edited(file_of(page()))

    def test_a_refused_step_gives_no_report(self):
        if self.absent():
            return
        done = derive_report(printed(), [put("C3", 250, name="Yok")])
        self.assertIsInstance(done, Refused)


class HostileFormsTests(RealFilesCase):
    """What stays refused; the refusals come before the library, so they need no openpyxl."""

    def test_neg_a_drawing_with_content_is_still_refused(self):
        for body in (ROOT % (">" + ANCHOR + "</xdr:wsDr>"), ROOT % ">metin</xdr:wsDr>", "<wsDr/>",
                     EMPTY.replace("spreadsheetDrawing", "chartDrawing"), ROOT % "><xdr:extLst/></xdr:wsDr>",
                     ROOT % "><xdr:wsDr/></xdr:wsDr>", ROOT % ' note="metin"/>', ROOT % ' xml:space="preserve"/>',
                     ROOT % ' r:id="rId1"/>', ROOT % ' name=""/>', ROOT % ">\u00a0</xdr:wsDr>", ROOT % ">\u3000</xdr:wsDr>",
                     ROOT % ">\n&#x2003;\n</xdr:wsDr>", ROOT % "><!-- a -->\u0085</xdr:wsDr>"):
            with self.subTest(body=body[-40:]):
                self.refused(RELATION, drawn(body))

    def test_neg_an_empty_drawing_with_a_relation_file_is_refused(self):
        rels = "xl/drawings/_rels/drawing1.xml.rels"
        for links in ((), (("image", "../media/image1.png"),), (("image", "https://example.invalid/a.png", "External"),)):
            with self.subTest(links=len(links)):
                self.refused(PART, drawn(more={rels: rels_part(*links)}))

    def test_neg_a_printer_part_with_a_relation_file_is_refused(self):
        self.refused(PART, printed(more={BIN: DEVMODE, "xl/printerSettings/_rels/printerSettings1.bin.rels": rels_part()}))

    def test_neg_a_printer_part_with_an_external_target_is_refused(self):
        for target in ("https://example.invalid/p.bin", "file:///C:/p.bin", PRINTER[1]):
            for more in ({}, {BIN: DEVMODE}):
                with self.subTest(target=target, parts=len(more)):
                    self.refused(RELATION, printed(links=[("printerSettings", target, "External")], more=more))

    def test_neg_a_drawing_with_an_external_target_is_refused(self):
        for target in ("https://example.invalid/d.xml", PICTURES[1]):
            with self.subTest(target=target):
                self.refused(RELATION, drawn(links=[("drawing", target, "External")]))

    def test_neg_extlst_is_still_refused(self):
        inside = IGNORED.replace("</ignoredErrors>", EXT + "</ignoredErrors>")
        for tail in (EXT, IGNORED + EXT, "<extLst/>", inside, USE + EXT):
            with self.subTest(tail=tail[:40]):
                links = [[PICTURES]] if USE in tail else []
                self.refused(CONTENT, file_of(page(tail), links=links, types=DRAWING_TYPE if links else "",
                                              more={DRAWING: EMPTY} if links else None))

    def test_neg_a_second_relation_to_the_same_part_is_refused(self):
        self.refused(RELATION, printed(links=[PRINTER, PRINTER]))
        self.refused(RELATION, drawn(links=[PICTURES, PICTURES]))
        self.refused(RELATION, printed(links=[PRINTER, ("printerSettings", "/" + BIN)]))

    def test_neg_two_sheets_with_the_same_part_are_refused(self):
        for tail, link, more, types in ((SETUP, PRINTER, {BIN: DEVMODE}, BIN_TYPE),
                                        (USE, PICTURES, {DRAWING: EMPTY}, DRAWING_TYPE)):
            with self.subTest(kind=link[0]):
                self.refused(RELATION, file_of(page(tail), page(tail), links=[[link], [link]], more=more, types=types))

    def test_neg_two_printer_parts_of_one_sheet_are_refused(self):
        more = {BIN: DEVMODE, BIN.replace("1.bin", "2.bin"): DEVMODE}
        self.refused(RELATION, printed(links=[PRINTER, (PRINTER[0], PRINTER[1].replace("1.bin", "2.bin"))], more=more))

    def test_neg_the_parts_of_a_sheet_are_counted_before_one_is_read(self):  # CDX-XLSXREAL2 F1
        names = [["xl/%ss/%s%d.%s" % (kind, kind, i, end) for i in range(1, 41)]
                 for kind, end in (("printerSetting", "bin"), ("drawing", "xml"))]
        names[0] = [name.replace("printerSettings/printerSetting", "printerSettings/printerSettings") for name in names[0]]
        for kind, tail, own in (("printerSettings", SETUP, names[0]), ("drawing", USE, names[1])):
            with self.subTest(kind=kind), mock.patch.object(studio_xlsx, "_holds_nothing") as reads:
                self.refused(RELATION, printed(tail, [(kind, "/" + name) for name in own], dict.fromkeys(own, EMPTY)))
                reads.assert_not_called()

    def test_the_content_types_are_read_as_often_for_many_sheets_as_for_one(self):
        reads = []
        for count in (1, 12):
            own = ["xl/printerSettings/printerSettings%d.bin" % i for i in range(1, count + 1)]
            data = file_of(*[page(SETUP)] * count, links=[[("printerSettings", "/" + name)] for name in own],
                           more=dict.fromkeys(own, DEVMODE), types=BIN_TYPE)
            with mock.patch.object(studio_xlsx, "_content_types", wraps=studio_xlsx._content_types) as read:
                self.assertEqual(len(studio_xlsx._editable(studio_xlsx.validate_zip(data))[-1]), count)
            reads.append(read.call_count)
        self.assertEqual(reads[0], reads[1])

    def test_neg_another_part_name_is_refused(self):
        for name in ("xl/printerSettings/p1.bin", "xl/media/image1.bin", "xl/printerSettings/printerSettings1.bin.exe",
                     "xl/printerSettings/printerSettings.bin", "xl/x/printerSettings/printerSettings1.bin"):
            with self.subTest(name=name):
                self.refused(RELATION, printed(links=[("printerSettings", "/" + name)], more={name: DEVMODE}))
        for name in ("xl/drawings/d.xml", "xl/drawings/drawing1.xml.xml", "xl/charts/drawing1.xml"):
            with self.subTest(name=name):
                self.refused(RELATION, file_of(page(USE), links=[[("drawing", "/" + name)]], more={name: EMPTY}))

    def test_neg_a_part_name_with_dots_is_refused(self):
        for name in ("xl/printerSettings/../printerSettings1.bin", "../printerSettings1.bin"):
            with self.subTest(name=name):
                done = derive_xlsx(printed(links=[("printerSettings", "/" + name)], more={name: DEVMODE}), [put("C3", 1)])
                self.assertIsInstance(done, Refused)
        for target in ("../../../printerSettings1.bin", "../printerSettings/../../../a.bin", "..", ""):
            with self.subTest(target=target):
                self.refused(RELATION, printed(links=[("printerSettings", target)]))

    def test_neg_a_printer_part_of_another_content_type_is_refused(self):
        other = '<Override PartName="/%s" ContentType="application/octet-stream"/>' % BIN
        own = other.replace("application/octet-stream", OFFICE + "printerSettings")
        plain = BIN_TYPE.replace(OFFICE + "printerSettings", "application/octet-stream")
        for types in ("", other, BIN_TYPE + other, BIN_TYPE.replace("printerSettings", "worksheet"),
                      own + other, other + own, own + own, BIN_TYPE + plain, plain + BIN_TYPE, BIN_TYPE + BIN_TYPE,
                      own + other.replace("printerSettings1", "PRINTERSETTINGS1"), BIN_TYPE + plain.replace('"bin"', '"BIN"'),
                      BIN_TYPE.replace('"bin"', '"/%s"' % BIN), own.replace("/" + BIN, "bin"),
                      BIN_TYPE.replace("Extension=", "PartName="), own.replace("PartName=", "Extension=")):
            with self.subTest(types=types[:60]):
                self.refused(RELATION, printed(types=types))

    def test_neg_a_part_that_is_not_there_is_refused(self):
        self.refused(RELATION, printed(more={}))
        self.refused(RELATION, file_of(page(USE), links=[[PICTURES]]))

    def test_neg_a_relation_the_sheet_does_not_use_is_refused(self):
        for tail in ("", '<pageSetup paperSize="9"/>', SETUP.replace("rId1", "rId7")):
            with self.subTest(tail=tail):
                self.refused(RELATION, printed(tail))
        for tail in ("", "<drawing/>", '<drawing r:id="rId7"/>'):
            with self.subTest(tail=tail):
                self.refused(RELATION, drawn(tail=tail))

    def test_neg_a_drawing_element_without_a_relation_is_refused(self):
        for tail in (USE, "<drawing/>"):
            with self.subTest(tail=tail):
                self.refused(CONTENT, file_of(page(tail)))

    def test_neg_the_dropped_elements_in_another_form_are_refused(self):
        deep = IGNORED.replace("/></ignoredErrors>", "><ignoredError/></ignoredError></ignoredErrors>")
        for tail, after in (("<ignoredErrors/>", ""), (deep, ""), (IGNORED.replace("ignoredError ", "sheetPr "), ""),
                            (IGNORED + IGNORED, ""), ("", PHONETIC + PHONETIC),
                            ("", "<phoneticPr><ignoredError/></phoneticPr>")):
            with self.subTest(tail=tail[:60], after=after[:60]):
                self.refused(CONTENT, file_of(page(tail, after)))
        self.refused(CONTENT, drawn(tail='<drawing r:id="rId1"><ignoredError/></drawing>'))

    def test_neg_a_dropped_element_with_an_unknown_attribute_or_text_is_refused(self):  # CDX-XLSXREAL2 F2
        one = '<ignoredErrors><ignoredError %s/></ignoredErrors>'
        for tail in (one % 'sqref="A2" note="metin"', one % 'numberStoredAsText="1"', one % "", one % 'sqref=""',
                     one % 'sqref="metin"', one % 'sqref="A2" formula="metin"', one % 'sqref="A2" xml:space="preserve"',
                     one % 'sqref="A2" r:id="rId1"', one % 'sqref="A2" misleadingFormat="1"', one % 'sqref="A2 metin"',
                     one % 'sqref="A2" formula="1 metin"', IGNORED.replace("<ignoredErrors>", '<ignoredErrors note="metin">'),
                     IGNORED.replace("<ignoredErrors>", "<ignoredErrors>metin"),
                     IGNORED.replace("</ignoredErrors>", "metin</ignoredErrors>"),
                     IGNORED.replace("</ignoredErrors>", "\u00a0</ignoredErrors>"),
                     IGNORED.replace("/></", ">metin</ignoredError></"),
                     IGNORED.replace("/></", '/>metin<ignoredError sqref="A4"/></')):
            with self.subTest(tail=tail):
                self.refused(CONTENT, file_of(page(tail)))
        for after in ("<phoneticPr/>", '<phoneticPr type="noConversion"/>', PHONETIC.replace("/>", ' note="metin"/>'),
                      PHONETIC.replace("noConversion", "metin"), PHONETIC.replace('"1"', '"metin"'),
                      PHONETIC.replace('"1"', '"1 metin"'),
                      PHONETIC.replace("/>", ' alignment="metin"/>'), PHONETIC.replace("/>", ">metin</phoneticPr>"),
                      PHONETIC.replace("/>", ">\u3000</phoneticPr>")):
            with self.subTest(after=after):
                self.refused(CONTENT, file_of(page(after=after)))
        for tail in (USE.replace("/>", ' note="metin"/>'), USE.replace("/>", ' id="rId1"/>'),
                     USE.replace("/>", ">metin</drawing>"), USE.replace("/>", ">\u00a0</drawing>")):
            with self.subTest(tail=tail):
                self.refused(CONTENT, drawn(tail=tail))

    def test_neg_text_the_library_would_drop_from_a_kept_element_is_refused(self):  # CDX-XLSXREAL2FIX F2
        rule = ('<conditionalFormatting sqref="C2">%s<cfRule type="expression" priority="1">%s<formula>%s</formula>'
                '</cfRule></conditionalFormatting>')
        valid = ('<dataValidations count="1"><dataValidation type="whole" sqref="C2"><formula1>1</formula1>%s'
                 '</dataValidation></dataValidations>')
        for text in ("metin", "<![CDATA[metin]]>", "\u00a0", "&#48;"):
            with self.subTest(text=text):
                self.refused(CONTENT, printed(SETUP.replace("/>", ">%s</pageSetup>" % text)))
        plain = page()
        for body in (page(SETUP.replace(' r:id="rId1"/>', ">metin</pageSetup>")), page("metin"),
                     page('<headerFooter>metin<oddHeader>a</oddHeader></headerFooter>'),
                     page('<headerFooter><oddHeader>a</oddHeader>metin</headerFooter>'),
                     page("<pageSetup><c><v>metin</v></c></pageSetup>"),
                     page(after=rule % ("metin", "", "C2")), page(after=rule % ("", "metin", "C2")),
                     page(after=rule % ("", "", "<formula/>C2")), page(after=valid % "metin"),
                     plain.replace("<sheetData>", "<sheetData>metin"), plain.replace("</row>", "metin</row>", 1),
                     plain.replace("</c>", "metin</c>", 1), plain.replace("</sheetData>", "</sheetData>metin")):
            with self.subTest(body=body[-200:]):
                self.assertNotEqual(body, plain)
                self.refused(CONTENT, file_of(body))
        for good in (rule % ("", "", "C2"), valid % ""):  # the same forms without the text
            if self.real:
                self.edited(file_of(page(after=good)))

    def test_neg_a_picture_relation_beside_an_empty_drawing_is_refused(self):
        self.refused(RELATION, drawn(links=[PICTURES, ("image", "../media/image1.png")],
                                     more={"xl/media/image1.png": b"\x89PNG"}))


if __name__ == "__main__":
    unittest.main()
