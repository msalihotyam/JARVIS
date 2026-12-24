import io
import stat
import struct
import tempfile
import unittest
import warnings
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from jarvis.talk_attach import AttachmentRefused, intake_attachment


def office_zip(*names):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, b"")
    return buffer.getvalue()


def deck():
    """The parts of a one-slide .pptx, in the order PowerPoint's own files keep them."""
    main = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
    parts = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                               f'<Override PartName="/ppt/presentation.xml" ContentType="{main}"/></Types>',
        "_rels/.rels": "<Relationships/>",
        "ppt/presentation.xml": "<p:presentation/>",
        "ppt/_rels/presentation.xml.rels": "<Relationships/>",
        "ppt/slides/slide1.xml": "<p:sld/>",
        "ppt/slideLayouts/slideLayout1.xml": "<p:sldLayout/>",
        "ppt/slideMasters/slideMaster1.xml": "<p:sldMaster/>",
        "ppt/theme/theme1.xml": "<a:theme/>",
        "docProps/app.xml": "<Properties/>",
    }
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return buffer.getvalue()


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
            "xlsx": office_zip("[Content_Types].xml", "xl/workbook.xml"),
            "docx": office_zip("[Content_Types].xml", "word/document.xml"),
            "pptx": deck(),
        }
        for kind, content in formats.items():
            with self.subTest(kind=kind), patch.object(ZipFile, "open", side_effect=AssertionError):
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
                              ("wrong.xlsx", office_zip("[Content_Types].xml", "word/document.xml"))):
            with self.subTest(name=name):
                self.assert_refused("kind_mismatch", name, content)

    def test_denied_extensions_and_invalid_office_archives(self):
        plain_zip = office_zip("readme.txt")
        for ext in ("exe", "ps1", "bat", "cmd", "lnk", "js", "zip"):
            with self.subTest(ext=ext):
                self.assert_refused("unsupported_extension", f"file.{ext}", plain_zip)
        nul_part = office_zip("[Content_Types].xml", "word/document.xml!suffix").replace(
            b"word/document.xml!suffix", b"word/document.xml\x00suffix",
        )
        backslash_part = office_zip("[Content_Types].xml", "word/document.xml").replace(
            b"word/document.xml", br"word\document.xml",
        )
        for content in (plain_zip, b"PK\x03\x04truncated", office_zip("word/document.xml"),
                        nul_part, backslash_part,
                        office_zip("[Content_Types].xml", "word/document.xml", "xl/workbook.xml")):
            self.assert_refused("invalid_content", "file.docx", content)

    def test_pptm_refused(self):
        for name in ("deck.pptm", "deck.PPTM", "deck.pptx.pptm", "deck.potx", "deck.ppsx", "deck.ppt"):
            with self.subTest(name=name):
                self.assert_refused("unsupported_extension", name, deck())

    def test_plain_zip_renamed_pptx_refused(self):
        types, part = "[Content_Types].xml", "ppt/presentation.xml"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)  # zipfile warns about the double part written on purpose
            twice = office_zip(types, part, part)
        for label, content in (("plain", office_zip("readme.txt")), ("no types", office_zip(part)),
                               ("no part", office_zip(types, "ppt/slides/slide1.xml")), ("twice", twice),
                               ("case", office_zip(types, "PPT/presentation.xml")),
                               ("two kinds", office_zip(types, part, "word/document.xml")),
                               ("cut", deck()[:-30]), ("not a zip", b"PK\x03\x04truncated")):
            with self.subTest(label):
                self.assert_refused("invalid_content", "deck.pptx", content)

    def test_docx_named_pptx_refused(self):
        self.assert_refused("kind_mismatch", "deck.pptx", office_zip("[Content_Types].xml", "word/document.xml"))
        self.assert_refused("kind_mismatch", "deck.pptx", office_zip("[Content_Types].xml", "xl/workbook.xml"))
        self.assert_refused("kind_mismatch", "text.docx", deck())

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
        content = bytearray(office_zip("[Content_Types].xml", "word/document.xml"))
        content[content.find(b"PK\x01\x02") + 6] = 0x76
        self.assert_refused("invalid_content", "file.docx", bytes(content))

    def test_any_central_directory_read_failure_is_refused(self):
        content = office_zip("[Content_Types].xml", "word/document.xml")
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
