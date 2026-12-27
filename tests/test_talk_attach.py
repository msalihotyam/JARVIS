import io
import stat
import struct
import tempfile
import unittest
import warnings
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZipFile

from jarvis import office_zip as office_zip_gate
from jarvis.talk_attach import AttachmentRefused, intake_attachment


def office_zip(*names):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, b"")
    return buffer.getvalue()


TYPES = "[Content_Types].xml"
XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
OOXML = "application/vnd.openxmlformats-officedocument."
MAIN = {
    "xlsx": ("xl/workbook.xml", OOXML + "spreadsheetml.sheet.main+xml"),
    "docx": ("word/document.xml", OOXML + "wordprocessingml.document.main+xml"),
    "pptx": ("ppt/presentation.xml", OOXML + "presentationml.presentation.main+xml"),
}
PPT_MACRO = "application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml"


def manifest(overrides, defaults=(("rels", "application/vnd.openxmlformats-package.relationships+xml"),
                                  ("xml", "application/xml"))):
    rows = [f'<Default Extension="{ext}" ContentType="{kind}"/>' for ext, kind in defaults]
    rows += [f'<Override PartName="/{part}" ContentType="{kind}"/>' for part, kind in overrides]
    return (XML + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            + "".join(rows) + "</Types>")


def package(parts, method=ZIP_DEFLATED):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", method) as archive:
        for name, text in parts:
            archive.writestr(name, text)
    return buffer.getvalue()


def office(kind, *extra, types=None):
    """A package whose manifest declares ``kind``; ``extra`` adds member names."""
    return package([(TYPES, types or manifest([MAIN[kind]])), (MAIN[kind][0], "<x/>"), *((n, "<x/>") for n in extra)])


VBA = "application/vnd.ms-office.vbaProject"
RELS = "application/vnd.openxmlformats-package.relationships+xml"


def macro_packages():
    """Every macro package that both readers must refuse, whatever the file is called."""
    part = MAIN["pptx"][0]
    main = manifest([(part, PPT_MACRO)])
    return {
        "macro type and part": office("pptx", "ppt/vbaProject.bin", types=main),
        "macro type only": office("pptx", types=main),
        "type in another case": office("pptx", types=manifest([(part, PPT_MACRO.upper())])),
        "type written with a character reference": office("pptx", types=main.replace("macroE", "macro&#69;")),
        "part under a clean type": office("pptx", "ppt/vbaProject.bin"),
        "part in another case and folder": office("pptx", "ppt/x/VBAPROJECT.BIN"),
        "part with a backslash": office("pptx", "ppt!vbaProject.bin").replace(b"ppt!vba", b"ppt\\vba"),
        "part renamed, type declared": office("pptx", "ppt/a.bin", types=manifest([MAIN["pptx"], ("ppt/a.bin", VBA)])),
        "type by ending": office("pptx", "ppt/a.bin", types=manifest([MAIN["pptx"]], [("bin", VBA)])),
        "word": office("docx", types=manifest([("word/document.xml",
                                                "application/vnd.ms-word.document.macroEnabled.main+xml")])),
        "excel": office("xlsx", "xl/vbaProject.bin"),
        "excel 4 macro sheet": office("xlsx", "xl/macrosheets/sheet1.xml"),
        "vba data": office("docx", "word/vbaData.xml"),
        "macro type behind a prefix": office("pptx", types=prefixed(main)),
        "row without its part": office("pptx", types=manifest([MAIN["pptx"], ("ppt/vbaProject.bin", "image/png")])),
        **{f"{name} as a picture": office("docx", name, types=manifest([MAIN["docx"], (name, "image/png")]))
           for name in ("word/vbaProject.bin", "word/media/vbaProject.bin", "word/media/vbaData.xml",
                        "word/vbaProject.png", "word/media/vbaProject.bin/[0].piece")},
        "marked media part of another type": office("docx", "word/media/vbaProject.dat", types=manifest(
            [MAIN["docx"], ("word/media/vbaProject.dat", "application/octet-stream")])),
        "marked media part without a type": office("docx", "word/media/vbaProject.dat"),
    }


def encrypted_packages():
    stream = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(504) + "EncryptedPackage".encode("utf-16-le")
    found = {"OLE container": stream}
    for flag in (0x1, 0x40):
        content = bytearray(office("docx"))
        for magic, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            struct.pack_into("<H", content, content.find(magic) + at, flag)
        found[f"flag {flag:#x}"] = bytes(content)
    return found


def prefixed(text, prefix="ct"):
    """The same manifest with its namespace bound to a prefix."""
    text = text.replace("xmlns=", f"xmlns:{prefix}=")
    for tag in ("Types", "Default", "Override"):
        text = text.replace(f"<{tag} ", f"<{prefix}:{tag} ").replace(f"</{tag}>", f"</{prefix}:{tag}>")
    return text


def deck():
    """A well-formed one-slide .pptx, in the order PowerPoint's own files keep the parts."""
    ns = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
          'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
    tree = ('<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            '<p:grpSpPr/></p:spTree></p:cSld>')
    colours = ('<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
               'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" '
               'folHlink="folHlink"/>')
    slots = ("dk1", "lt1", "dk2", "lt2", *(f"accent{i}" for i in range(1, 7)), "hlink", "folHlink")
    fill, line = '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>', "<a:ln/>"
    font = '<a:latin typeface="Arial"/><a:ea typeface=""/><a:cs typeface=""/>'
    theme = ('<a:themeElements><a:clrScheme name="x">'
             + "".join(f'<a:{slot}><a:srgbClr val="000000"/></a:{slot}>' for slot in slots)
             + f'</a:clrScheme><a:fontScheme name="x"><a:majorFont>{font}</a:majorFont><a:minorFont>{font}</a:minorFont>'
             f'</a:fontScheme><a:fmtScheme name="x"><a:fillStyleLst>{fill * 3}</a:fillStyleLst><a:lnStyleLst>{line * 3}'
             '</a:lnStyleLst><a:effectStyleLst>' + "<a:effectStyle><a:effectLst/></a:effectStyle>" * 3
             + f'</a:effectStyleLst><a:bgFillStyleLst>{fill * 3}</a:bgFillStyleLst></a:fmtScheme></a:themeElements>')

    def rels(*rows):
        base = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
        return ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                + "".join(f'<Relationship Id="rId{i}" Type="{base}{kind}" Target="{target}"/>'
                          for i, (kind, target) in enumerate(rows, 1)) + "</Relationships>")

    layout, master = "ppt/slideLayouts/slideLayout1.xml", "ppt/slideMasters/slideMaster1.xml"
    pml = OOXML + "presentationml."
    declared = [MAIN["pptx"], ("ppt/slides/slide1.xml", pml + "slide+xml"), (layout, pml + "slideLayout+xml"),
                (master, pml + "slideMaster+xml"), ("ppt/theme/theme1.xml", OOXML + "theme+xml")]
    parts = {
        TYPES: manifest(declared),
        "_rels/.rels": rels(("officeDocument", "ppt/presentation.xml")),
        "ppt/presentation.xml": f'<p:presentation {ns}><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/>'
                                '</p:sldMasterIdLst><p:sldIdLst><p:sldId id="256" r:id="rId2"/></p:sldIdLst>'
                                '<p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/>'
                                '</p:presentation>',
        "ppt/_rels/presentation.xml.rels": rels(("slideMaster", "slideMasters/slideMaster1.xml"),
                                                ("slide", "slides/slide1.xml")),
        "ppt/slides/slide1.xml": f"<p:sld {ns}>{tree}</p:sld>",
        "ppt/slides/_rels/slide1.xml.rels": rels(("slideLayout", "../slideLayouts/slideLayout1.xml")),
        layout: f"<p:sldLayout {ns}>{tree}</p:sldLayout>",
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": rels(("slideMaster", "../slideMasters/slideMaster1.xml")),
        master: f'<p:sldMaster {ns}>{tree}{colours}<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/>'
                "</p:sldLayoutIdLst></p:sldMaster>",
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": rels(("slideLayout", "../slideLayouts/slideLayout1.xml"),
                                                             ("theme", "../theme/theme1.xml")),
        "ppt/theme/theme1.xml": f'<a:theme {ns} name="x">{theme}</a:theme>',
    }
    return package((name, text if name == TYPES else XML + text) for name, text in parts.items())


PNG = b"\x89PNG\r\n\x1a\ncontent"
PDF = b"%PDF-1.7\n"


class AttachmentIntakeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def assert_refused(self, reason, name, content, **kwargs):
        with self.assertRaises(AttachmentRefused) as caught:
            intake_attachment(kwargs.pop("root", self.root), name, content, **kwargs)
        self.assertEqual(caught.exception.code, reason)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_allowlisted_content_and_record(self):
        formats = {
            "png": PNG,
            "jpg": b"\xff\xd8\xff\xe0",
            "webp": b"RIFF\x04\x00\x00\x00WEBP",
            "pdf": PDF,
            "txt": b"\xef\xbb\xbfhello",
            "md": b"# Heading",
            "csv": b"a,b\n1,2\n",
            "json": b'{"x": 1}',
            "xlsx": office("xlsx"),
            "docx": office("docx"),
            "pptx": deck(),
        }
        real_open = ZipFile.open

        def manifest_only(archive, member, *args, **kwargs):
            self.assertEqual(member.filename, TYPES)
            return real_open(archive, member, *args, **kwargs)

        for kind, content in formats.items():
            with self.subTest(kind=kind), patch.object(ZipFile, "open", manifest_only):
                name = f"attached.{kind}"
                record = intake_attachment(self.root, name, content)
                digest = sha256(content).hexdigest()
                self.assertEqual(record.sha256, digest)
                self.assertEqual(record.bytes, len(content))
                self.assertEqual(record.kind, kind)
                self.assertEqual(record.display_name, name)
                self.assertEqual(record.relative_path, f"{digest}.{kind}")
                self.assertEqual((self.root / record.relative_path).read_bytes(), content)

    def test_same_attachment_deduplicates(self):
        first = intake_attachment(self.root, "attached.PNG", PNG)
        with patch("jarvis.talk_attach.os.replace", side_effect=AssertionError):
            second = intake_attachment(self.root, "attached.PNG", PNG)
        self.assertEqual(first, second)
        self.assertEqual(list(self.root.iterdir()), [self.root / first.relative_path])

    def test_display_name_and_path(self):
        for name in (r"..\..\x.png", r"C:\Windows\x.png", "/tmp/x.png",
                     "folder/" + "a" * 140 + "\u202e\x01.png"):
            with self.subTest(name=name):
                record = intake_attachment(self.root, name, PNG)
                self.assertEqual((self.root / record.relative_path).resolve().parent, self.root.resolve())
                self.assertFalse(set(record.display_name) & set("/\\\u202e\x01"))
                self.assertLessEqual(len(record.display_name), 120)
                self.assertTrue(record.display_name.endswith(".png"))

    def test_signature_mismatches(self):
        for name, content in (("wrong.png", PDF), ("wrong.txt", PDF),
                              ("wrong.xlsx", office("docx"))):
            with self.subTest(name=name):
                self.assert_refused("kind_mismatch", name, content)

    def test_denied_extensions_and_invalid_office_archives(self):
        plain_zip = office_zip("readme.txt")
        for ext in ("exe", "ps1", "bat", "cmd", "lnk", "js", "zip"):
            with self.subTest(ext=ext):
                self.assert_refused("unsupported_extension", f"file.{ext}", plain_zip)
        nul_part = package([(TYPES, manifest([MAIN["docx"]])), ("word/document.xml!suffix", "<x/>")]).replace(
            b"word/document.xml!suffix", b"word/document.xml\x00suffix",
        )
        backslash_part = package([(TYPES, manifest([MAIN["docx"]])), ("word!document.xml", "<x/>")]).replace(
            b"word!document.xml", br"word\document.xml",
        )
        both = manifest([MAIN["docx"], MAIN["xlsx"]])
        for content in (plain_zip, b"PK\x03\x04truncated", office_zip("word/document.xml"),
                        nul_part, backslash_part, office("docx", "xl/workbook.xml", types=both)):
            self.assert_refused("invalid_content", "file.docx", content)

    def test_pptm_refused(self):
        for name in ("deck.pptm", "deck.PPTM", "deck.pptx.pptm", "deck.potx", "deck.ppsx", "deck.ppt"):
            with self.subTest(name=name):
                self.assert_refused("unsupported_extension", name, deck())

    def test_plain_zip_renamed_pptx_refused(self):
        part = "ppt/presentation.xml"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)  # zipfile warns about the double part written on purpose
            twice = office("pptx", part)
        main = manifest([MAIN["pptx"]])
        both = manifest([MAIN["pptx"], MAIN["docx"]])
        for label, content in (("plain", office_zip("readme.txt")), ("no types", office_zip(part)),
                               ("no part", package([(TYPES, main), ("ppt/slides/slide1.xml", "<x/>")])),
                               ("twice", twice),
                               ("case", package([(TYPES, main), ("PPT/presentation.xml", "<x/>")])),
                               ("two kinds", office("pptx", "word/document.xml", types=both)),
                               ("cut", deck()[:-30]), ("not a zip", b"PK\x03\x04truncated")):
            with self.subTest(label):
                self.assert_refused("invalid_content", "deck.pptx", content)

    def test_docx_named_pptx_refused(self):
        self.assert_refused("kind_mismatch", "deck.pptx", office("docx"))
        self.assert_refused("kind_mismatch", "deck.pptx", office("xlsx"))
        self.assert_refused("kind_mismatch", "text.docx", deck())

    def test_the_deck_fixture_is_a_package_the_strict_gate_takes(self):
        self.assertEqual(office_zip_gate.check(deck(), "deck.pptx"), "pptx")

    def test_macro_package_refused_under_any_name(self):
        for label, content in macro_packages().items():
            for name in ("a.pptx", "a.docx", "a.xlsx", "a.txt"):
                with self.subTest(label, name=name):
                    self.assert_refused("invalid_content", name, content)

    def test_package_without_a_declared_main_part_refused(self):
        main = manifest([MAIN["pptx"]])
        bad = {
            "hollow": office_zip(TYPES, "ppt/presentation.xml"),
            "no main row": office("pptx", types=manifest([])),
            "slide show type": office("pptx", types=main.replace("presentation.main", "slideshow.main")),
            "word type on the slide part": office("pptx", types=manifest([(MAIN["pptx"][0], MAIN["docx"][1])])),
            "declared twice": office("pptx", types=manifest([MAIN["pptx"]] * 2)),
            "blank type": office("pptx", types=manifest([(MAIN["pptx"][0], " ")], [("xml", MAIN["pptx"][1])])),
            "DTD": office("pptx", types=main.replace("<Types", "<!DOCTYPE Types><Types", 1)),
            "not XML": office("pptx", types=main[:-3]),
            "other namespace": office("pptx", types=main.replace("2006/content-types", "2007/content-types")),
            "second manifest in another case": office("pptx", "[content_types].xml"),
            "second main part in another case": office("pptx", "PPT/Presentation.xml"),
            "declared part missing": package([(TYPES, main), ("ppt/x.xml", "<x/>")]),
            "manifest packed with bzip2": package([(TYPES, main), (MAIN["pptx"][0], "<x/>")], ZIP_BZIP2),
        }
        for label, content in bad.items():
            with self.subTest(label):
                self.assert_refused("invalid_content", "a.pptx", content)

    def test_manifest_and_member_caps(self):
        main = manifest([MAIN["pptx"]])
        cap = office_zip_gate.MAX_MANIFEST
        full = office("pptx", types=main + " " * (cap - len(main)))
        self.assertEqual(intake_attachment(self.root, "a.pptx", full).kind, "pptx")
        (self.root / f"{sha256(full).hexdigest()}.pptx").unlink()
        self.assert_refused("invalid_content", "a.pptx", office("pptx", types=main + " " * (cap + 1 - len(main))))
        two = office("pptx")
        with patch.object(office_zip_gate, "MAX_MEMBERS", 1):
            self.assert_refused("invalid_content", "a.pptx", two)
        with patch.object(office_zip_gate, "MAX_MEMBERS", 2):
            self.assertEqual(intake_attachment(self.root, "a.pptx", two).kind, "pptx")

    def test_kind_is_the_declared_main_part_not_a_stray_name(self):
        for kind, stray in (("docx", "ppt/presentation.xml"), ("xlsx", "ppt/presentation.xml"),
                            ("pptx", "word/document.xml"), ("docx", "xl/workbook.xml")):
            with self.subTest(kind=kind, stray=stray):
                self.assertEqual(intake_attachment(self.root, f"a.{kind}", office(kind, stray)).kind, kind)
        by_ending = office("docx", types=manifest([], [("xml", MAIN["docx"][1])]))  # the form the Open XML SDK writes
        self.assertEqual(intake_attachment(self.root, "a.docx", by_ending).kind, "docx")

    def test_link_chart_and_embedded_workbook_are_not_judged_here(self):
        """F4: the package holds one real external link relationship."""
        base = "http://schemas.openxmlformats.org/"
        link = (XML + f'<Relationships xmlns="{base}package/2006/relationships"><Relationship Id="rId1" '
                f'Type="{base}officeDocument/2006/relationships/hyperlink" Target="https://example.org/" '
                'TargetMode="External"/></Relationships>')
        extra = ("ppt/charts/chart1.xml", "ppt/embeddings/Microsoft_Excel_Sheet1.xlsx", "_xmlsignatures/sig1.xml")
        content = package([(TYPES, manifest([MAIN["pptx"]])), (MAIN["pptx"][0], "<x/>"),
                           ("ppt/_rels/presentation.xml.rels", link), *((name, "<x/>") for name in extra)])
        self.assertIsInstance(office_zip_gate.check(content, "a.pptx"), office_zip_gate.Refused)
        self.assertEqual(intake_attachment(self.root, "a.pptx", content).kind, "pptx")
        with self.assertRaisesRegex(office_zip_gate._No, "external"):
            office_zip_gate._relationships(link.encode(), [10, 10])

    def test_macro_word_in_a_picture_name_accepted(self):
        for name in ("word/media/MacroEnabledHelp.png", "word/media/vbaProject.png", "word/media/macroSheet help.png"):
            for types in (manifest([MAIN["docx"]], [("png", "image/png")]),
                          manifest([MAIN["docx"], (name, "image/png")])):
                with self.subTest(name=name, types=types[-90:]):
                    content = office("docx", name, types=types)
                    self.assertEqual(intake_attachment(self.root, "a.docx", content).kind, "docx")

    def test_neg_macro_part_behind_a_picture_type_refused(self):
        for name in ("vbaProject.bin", "vbaData.xml", "vbaProject.png.bin", "vbaProject.xml.bin", "vbaProject.bin/[0].piece",
                     "vbaProject.bin/x.png", "vbaProject.bin:x.png", "vbaProject.bin%00.png", "vbaProject.bin.", "vbaProject.xml_"):
            with self.subTest(name=name):
                name = "word/media/" + name
                types = manifest([MAIN["docx"], (name, "image/png")])
                self.assert_refused("invalid_content", "a.docx", office("docx", name, types=types))

    def test_media_name_with_xml_inside_is_accepted(self):
        for name in ("vbaProject.xml.png", "vbaProject.bin.png", "vbaProject.binary.png", "macrosheet.xml (2).png"):
            name = "word/media/" + name
            for types in (manifest([MAIN["docx"]], [("png", "image/png")]),
                          manifest([MAIN["docx"], (name, "image/png")])):
                with self.subTest(name=name, types=types[-90:]):
                    content = office("docx", name, types=types)
                    self.assertEqual(intake_attachment(self.root, "a.docx", content).kind, "docx")

    def test_media_name_with_ordinary_punctuation_is_accepted(self):
        for name in ("vbaProject.xml+copy.png", "vbaProject.xml[1].png", "vbaProject.bin, 2.png", "vbaData.xml~1.png",
                     "macrosheet.xml @ofis {v2}!.png", "vbaProject.bin_a=b's.png"):
            name = "word/media/" + name
            for types in (manifest([MAIN["docx"]], [("png", "image/png")]),
                          manifest([MAIN["docx"], (name, "image/png")])):
                with self.subTest(name=name, types=types[-90:]):
                    content = office("docx", name, types=types)
                    self.assertEqual(intake_attachment(self.root, "a.docx", content).kind, "docx")

    def test_neg_punctuation_does_not_hide_the_real_ending(self):
        for name in ("vbaProject.xml+copy", "vbaProject.xml[1]", "vbaProject.png+a.bin", "vbaProject.xml.png.xml",
                     "vbaProject.xml[1].xmlx", "vbaProject.bin#a.png", "vbaProject.bin?a.png", "vbaProject.bin;a.png",
                     "vbaProject.bin+a.png/b", "vbaProject.bin+a.png."):
            with self.subTest(name=name):
                name = "word/media/" + name
                types = manifest([MAIN["docx"], (name, "image/png")])
                self.assert_refused("invalid_content", "a.docx", office("docx", name, types=types))

    def test_neg_long_part_name_refused(self):
        """Such a name (a small file, as it repeats) held the process for a time that grew with the square of its length."""
        start, end = "word/media/vbaProject", ".png"
        for name in (start + ".xml" * 25_000 + end, start + ".xml" + "a" * 100_000 + end, "word/media/" + "a" * 100_000 + end):
            with self.subTest(name=name[:30], place="manifest"):
                types = manifest([MAIN["docx"], (name, "image/png")])
                self.assert_refused("invalid_content", "a.docx", office("docx", types=types))
        with self.subTest(place="member"):
            name = start + ".xml" * 15_000 + end
            self.assert_refused("invalid_content", "a.docx", office("docx", name, types=manifest(
                [MAIN["docx"]], [("png", "image/png")])))

    def test_part_name_of_the_largest_length_is_still_read(self):
        name = ("word/media/vbaProject" + ".xml" * 300)[:1020] + ".png"
        for name, kind in ((name, "docx"), (name[:-4] + "a.png", None)):
            types = manifest([MAIN["docx"]], [("png", "image/png")])
            with self.subTest(length=len(name)):
                content = office("docx", name, types=types)
                if kind:
                    self.assertEqual((len(name), intake_attachment(self.root, "a.docx", content).kind), (1024, kind))
                    (self.root / f"{sha256(content).hexdigest()}.docx").unlink()
                else:
                    self.assert_refused("invalid_content", "a.docx", content)

    def test_part_name_length_is_counted_as_written(self):
        """Neither the "/" of a manifest row nor the longer case folded form of a letter counts."""
        longest = "word/media/" + "a" * 1009 + ".png"
        folds = "word/media/" + "\u0130" * 600 + ".png"
        self.assertEqual((len(longest), len(folds.casefold()) > 1024), (1024, True))
        for name in (longest, folds):
            for types in (manifest([MAIN["docx"]], [("png", "image/png")]),
                          manifest([MAIN["docx"], (name, "image/png")])):
                with self.subTest(name=ascii(name[:14]), types=len(types)):
                    content = office("docx", name, types=types)
                    self.assertEqual(intake_attachment(self.root, "a.docx", content).kind, "docx")

    def test_untyped_stray_part_accepted(self):
        types = manifest([MAIN["docx"]], [("rels", RELS)])
        content = office("docx", "ppt/presentation.xml", types=types)
        self.assertEqual(intake_attachment(self.root, "a.docx", content).kind, "docx")

    def test_neg_untyped_main_part_refused(self):
        self.assert_refused("invalid_content", "a.docx", office("docx", types=manifest([], [("rels", RELS)])))

    def test_manifest_with_a_namespace_prefix_accepted(self):
        for kind in MAIN:
            for prefix in ("ct", "x"):
                with self.subTest(kind=kind, prefix=prefix):
                    content = office(kind, types=prefixed(manifest([MAIN[kind]]), prefix))
                    self.assertEqual(intake_attachment(self.root, f"a.{kind}", content).kind, kind)

    def test_neg_manifest_prefix_of_another_namespace_refused(self):
        good = prefixed(manifest([MAIN["docx"]]))
        bad = {
            "other namespace": good.replace("2006/content-types", "2007/content-types"),
            "prefix not declared": good.replace("xmlns:ct=", "xmlns:other="),
            "row outside the namespace": good.replace("<ct:Override ", "<Override "),
            "row in another namespace": good.replace("<ct:Override ", '<o:Override xmlns:o="urn:x" '),
            "prefixed attribute": good.replace("PartName=", "ct:PartName="),
            "attribute on the root": good.replace("<ct:Types ", '<ct:Types a="b" '),
            "other root": good.replace("ct:Types", "ct:Type"),
        }
        for label, types in bad.items():
            with self.subTest(label):
                self.assertNotEqual(types, good)
                self.assert_refused("invalid_content", "a.docx", office("docx", types=types))

    def test_neg_refused_forms_stay_refused_by_both_readers(self):
        for label, content in {**macro_packages(), **encrypted_packages()}.items():
            for name in ("a.docx", "a.pptx", "a.xlsx"):
                with self.subTest(label, name=name):
                    with self.assertRaises(AttachmentRefused):
                        intake_attachment(self.root, name, content)
                    self.assertIsInstance(office_zip_gate.check(content, name), office_zip_gate.Refused)
        for ending in ("docm", "pptm", "xlsm", "dotm", "potm", "exe", "js", "ps1", "vbs", "bat", "cmd"):
            with self.subTest(ending=ending):
                self.assert_refused("unsupported_extension", f"a.{ending}", deck())
                self.assertIsInstance(office_zip_gate.check(deck(), f"a.{ending}"), office_zip_gate.Refused)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_pptx_over_the_size_cap_refused(self):
        content = deck()
        self.assert_refused("too_large", "deck.pptx", content, max_bytes=len(content) - 1)
        self.assertEqual(intake_attachment(self.root, "deck.pptx", content, max_bytes=len(content)).kind, "pptx")

    def test_real_pptx_accepted(self):
        content = deck()
        record = intake_attachment(self.root, "Sunum Ocak.PPTX", content)
        self.assertEqual((record.kind, record.bytes), ("pptx", len(content)))
        self.assertEqual(record.relative_path, f"{sha256(content).hexdigest()}.pptx")
        self.assertEqual((self.root / record.relative_path).read_bytes(), content)

    def test_unsupported_zip_version_is_refused(self):
        content = bytearray(office("docx"))
        content[content.find(b"PK\x01\x02") + 6] = 0x76
        self.assert_refused("invalid_content", "file.docx", bytes(content))

    def test_any_central_directory_read_failure_is_refused(self):
        content = office("docx")
        for error in (NotImplementedError, ValueError, EOFError, struct.error, OSError, RuntimeError):
            with self.subTest(error=error), patch("jarvis.talk_attach.zipfile.ZipFile", side_effect=error):
                self.assert_refused("invalid_content", "file.docx", content)

    def display_name(self, name):
        return intake_attachment(self.root, name, PNG).display_name

    def test_display_name_drops_alternate_data_stream(self):
        self.assertEqual(self.display_name("report:hidden.png"), "report.png")
        self.assertEqual(self.display_name("report:$DATA:x.png"), "report.png")

    def test_display_name_breaks_short_name_alias(self):
        self.assertEqual(self.display_name("PROGRA~1.png"), "PROGRA_1.png")
        self.assertEqual(self.display_name("notes~draft.png"), "notes~draft.png")

    def test_display_name_escapes_reserved_device_names(self):
        for stem in ("CON", "prn", "Aux", "nul", "COM1", "com9", "LPT1", "lpt9", "COM¹",
                     "CON.tar", "nul .x", "CON."):
            with self.subTest(stem=stem):
                self.assertTrue(self.display_name(stem + ".png").startswith("_"))
        self.assertEqual(self.display_name("CONSOLE.png"), "CONSOLE.png")

    def test_display_name_reserved_escape_retrims_after_truncation(self):
        self.assertEqual(self.display_name("CON." + "a" * 110 + ".x.png"), "_CON." + "a" * 110 + ".png")
        self.assertEqual(self.display_name("CON." + "a" * 110 + " x.png"), "_CON." + "a" * 110 + ".png")

    def test_display_name_strips_default_ignorables_before_reserved_check(self):
        # CGJ, variation selectors, Mongolian FVS, Hangul fillers, VS17: Mn/Lo, not Cc/Cf.
        for char in ("͏", "︀", "️", "᠋", "᠍", "ᅟ", "ᅠ", "ㅤ", "ﾠ",
                     "឴", "\U000e0100"):
            with self.subTest(char=hex(ord(char))):
                self.assertEqual(self.display_name("CON" + char + ".png"), "_CON.png")
                self.assertEqual(self.display_name("re" + char + "port.png"), "report.png")

    def test_display_name_trims_trailing_dots_and_spaces(self):
        self.assertEqual(self.display_name("report. . .png"), "report.png")
        long_name = "a" * 114 + ". .png"
        self.assertFalse(self.display_name(long_name)[:-4].endswith((".", " ")))

    def test_display_name_strips_bidi_and_zero_width(self):
        hidden = "​‌‍⁠﻿‪‮⁦⁩‎‏؜"
        self.assertEqual(self.display_name("re" + hidden + "port.png"), "report.png")
        self.assertEqual(self.display_name(hidden + ".png"), "attachment.png")

    def test_invalid_text(self):
        for content in (b"hi\x00", b"hi\xff"):
            self.assert_refused("invalid_content", "file.txt", content)

    def test_empty_and_size_cap(self):
        self.assert_refused("empty", "file.png", b"")
        self.assert_refused("too_large", "file.png", PNG, max_bytes=len(PNG) - 1)
        intake_attachment(self.root, "file.png", PNG, max_bytes=len(PNG))

    def test_invalid_roots(self):
        missing = self.root / "missing"
        self.assert_refused("invalid_root", "file.png", PNG, root=missing)
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "not-a-directory"
            file.touch()
            self.assert_refused("invalid_root", "file.png", PNG, root=file)
        # Simulate lstat so this case also runs where symlink creation is denied.
        with patch.object(Path, "lstat") as lstat:
            lstat.return_value.st_mode = stat.S_IFLNK
            lstat.return_value.st_file_attributes = 0
            self.assert_refused("invalid_root", "file.png", PNG)

    def test_failed_publication_cleans_up(self):
        with patch("jarvis.talk_attach.os.replace", side_effect=OSError):
            self.assert_refused("storage_error", "file.png", PNG)

    def test_existing_hash_path_must_contain_matching_bytes(self):
        destination = self.root / f"{sha256(PNG).hexdigest()}.png"
        destination.write_bytes(b"corrupt")
        with self.assertRaises(AttachmentRefused) as caught:
            intake_attachment(self.root, "attached.png", PNG)
        self.assertEqual(caught.exception.code, "storage_conflict")
        self.assertEqual(destination.read_bytes(), b"corrupt")
