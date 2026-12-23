"""PDFREAD1: page count and text from PDF bytes. Every PDF is built here by hand, in memory."""

import builtins
import hashlib
import io
import pathlib
import struct
import sys
import unittest
from unittest import mock

from jarvis import pdf_read
from jarvis.pdf_read import PdfText, Refused, read_pdf

HELVETICA = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>"
PASSWORD_PAD = bytes.fromhex("28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A")


def stream(content):
    return b"<</Length %d>>stream\n" % len(content) + content + b"\nendstream"


def show(text):
    """Page content that shows one line of text."""
    return b"BT /F1 12 Tf 72 700 Td (" + text + b") Tj ET"


def pdf(*contents, count=None, trailer=b"", font=HELVETICA, extra=()):
    """A PDF with one page per content. Page i is object 4+2i, its content object 5+2i."""
    kids = b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(len(contents)))
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Count %d/Kids[%s]>>" % (len(contents) if count is None else count, kids),
        font,
    ]
    for i, content in enumerate(contents):
        objects.append(
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
            b"/Resources<</Font<</F1 3 0 R>>>>/Contents %d 0 R>>" % (5 + 2 * i)
        )
        objects.append(stream(content))
    objects.extend(extra)
    out, offsets = b"%PDF-1.7\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    size = len(objects) + 1
    return (
        out + b"xref\n0 %d\n0000000000 65535 f \n" % size + table
        + b"trailer\n<</Size %d/Root 1 0 R%s>>\nstartxref\n%d\n%%%%EOF\n" % (size, trailer, len(out))
    )


def md5(data):
    return hashlib.md5(data, usedforsecurity=False).digest()


def rc4(key, data):
    box, j = list(range(256)), 0
    for i in range(256):
        j = (j + box[i] + key[i % len(key)]) % 256
        box[i], box[j] = box[j], box[i]
    out, i, j = bytearray(), 0, 0
    for byte in data:
        i = (i + 1) % 256
        j = (j + box[i]) % 256
        box[i], box[j] = box[j], box[i]
        out.append(byte ^ box[(box[i] + box[j]) % 256])
    return bytes(out)


def encrypted_pdf(user_password, name=b"/Encrypt"):
    """A really encrypted one-page PDF (standard handler, revision 2, 40 bit)."""
    user = (user_password + PASSWORD_PAD)[:32]
    owner = rc4(md5((b"owner" + PASSWORD_PAD)[:32])[:5], user)
    file_id = b"0123456789abcdef"
    key = md5(user + owner + struct.pack("<i", -4) + file_id)[:5]
    content = rc4(md5(key + b"\x05\x00\x00\x00\x00")[:10], show(b"Secret"))  # object 5, generation 0
    entry = b"<</Filter/Standard/V 1/R 2/P -4/O<%s>/U<%s>>>" % (
        owner.hex().encode(), rc4(key, PASSWORD_PAD).hex().encode())
    ident = b"<%s>" % file_id.hex().encode()
    return pdf(content, trailer=name + entry + b"/ID[" + ident + ident + b"]")


class RefusedTests(unittest.TestCase):
    def refused(self, data, reason):
        self.assertEqual(read_pdf(data), Refused(reason))

    def test_encrypted_refused(self):
        self.refused(encrypted_pdf(b"pw"), "encrypted")

    def test_encrypted_without_a_password_refused(self):
        """QtPdf opens these without a word, so the answer has to come from the bytes."""
        self.refused(encrypted_pdf(b""), "encrypted")
        for name in (b"/Encr#79pt", b"/E#6Ecrypt", b"/E#6ecrypt"):  # the same name, written with #hh
            self.refused(encrypted_pdf(b"", name=name), "encrypted")

    def test_encrypt_as_part_of_a_longer_name_is_not_encrypted(self):
        read = read_pdf(pdf(show(b"Hello"), trailer=b"/Encrypted false"))
        self.assertEqual(read, PdfText(1, ("Hello",), ()))

    def test_broken_refused(self):
        good = pdf(show(b"One"), show(b"Two"))
        for name, data in {
            "empty": b"", "junk": b"junk" * 50, "header only": b"%PDF-1.7\n",
            "cut at the end": good[:-150], "cut in half": good[:len(good) // 2],
            "no pages": pdf(), "more pages promised than there are": pdf(show(b"One"), count=5),
        }.items():
            with self.subTest(name):
                self.refused(data, "broken")

    def test_damaged_page_refuses_the_whole_file(self):
        good = pdf(show(b"One"), show(b"Two"))
        bad = good.replace(b"6 0 obj\n<</Type/Page/", b"6 0 obj\n<</Type/Xage/")
        self.assertNotEqual(bad, good)
        self.refused(bad, "broken")

    def test_oversize_refused(self):
        data = pdf(show(b"Hello"))
        with mock.patch.object(pdf_read, "MAX_BYTES", len(data)):
            self.assertIsInstance(read_pdf(data), PdfText)
        with mock.patch.object(pdf_read, "MAX_BYTES", len(data) - 1):
            self.refused(data, "too_large")

    def test_too_many_pages_refused(self):
        data = pdf(show(b"1"), show(b"2"), show(b"3"))
        with mock.patch.object(pdf_read, "MAX_PAGES", 3):
            self.assertIsInstance(read_pdf(data), PdfText)
        with mock.patch.object(pdf_read, "MAX_PAGES", 2):
            self.refused(data, "too_many_pages")

    def test_too_much_text_refused(self):
        """The cap is on all pages together: neither page is over it alone."""
        data = pdf(show(b"abcd"), show(b"efgh"))
        with mock.patch.object(pdf_read, "MAX_CHARS", 8):
            self.assertIsInstance(read_pdf(data), PdfText)
        with mock.patch.object(pdf_read, "MAX_CHARS", 7):
            self.refused(data, "too_much_text")

    def test_path_instead_of_bytes_refused(self):
        """Not even opened: a path to a real file is refused like any other wrong type."""
        with mock.patch.object(builtins, "open", side_effect=AssertionError("opened")):
            self.refused(__file__, "bad_input:data")
            self.refused(pathlib.Path(__file__), "bad_input:data")

    def test_other_types_refused(self):
        class Bytes(bytes):
            pass

        good = pdf(show(b"Hello"))
        for data in (None, 5, bytearray(good), memoryview(good), io.BytesIO(good), [good], Bytes(good)):
            with self.subTest(type(data).__name__):
                self.refused(data, "bad_input:data")

    def test_missing_qtpdf_refused(self):
        with mock.patch.dict(sys.modules, {"PySide6": None}):
            self.refused(pdf(show(b"Hello")), "pdf_view_missing")

    def test_qt_failure_refused(self):
        with mock.patch.object(pdf_read, "_pages", side_effect=RuntimeError("Hello")):
            self.refused(pdf(show(b"Hello")), "broken")


class NoTextTests(unittest.TestCase):
    def test_page_without_text_is_no_text(self):
        for content in (b"", b"0 0 100 100 re f", show(b"   ")):
            with self.subTest(content):
                self.assertEqual(read_pdf(pdf(content)), Refused("no_text"))
        self.assertEqual(read_pdf(pdf(b"", b"")), Refused("no_text"))

    def test_glyphs_without_a_character_are_no_text(self):
        """The font maps its glyphs to a lone surrogate and to U+FFFD: text() is not empty."""
        cmap = (b"1 begincodespacerange <00> <FF> endcodespacerange "
                b"2 beginbfchar <41> <D800> <42> <FFFD> endbfchar")
        font = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 6 0 R>>"
        for text in (b"AA", b"BB"):
            with self.subTest(text):
                data = pdf(show(text), font=font, extra=[stream(cmap)])
                self.assertEqual(read_pdf(data), Refused("no_text"))

    def test_one_page_without_text_is_named(self):
        read = read_pdf(pdf(show(b"One"), b"", show(b"Three")))
        self.assertEqual(read, PdfText(3, ("One", None, "Three"), (2,)))


class ReadTests(unittest.TestCase):
    def test_two_page_text_in_order(self):
        read = read_pdf(pdf(show(b"First page"), show(b"Second page")))
        self.assertEqual(read, PdfText(2, ("First page", "Second page"), ()))

    def test_order_is_the_page_order_not_the_order_in_the_file(self):
        data = pdf(show(b"First"), show(b"Second")).replace(b"[4 0 R 6 0 R]", b"[6 0 R 4 0 R]")
        self.assertEqual(read_pdf(data), PdfText(2, ("Second", "First"), ()))

    def test_letters_outside_ascii_and_symbols_are_text(self):
        self.assertEqual(read_pdf(pdf(show(b"\xfc\xf6\xe7"), show(b"-"))), PdfText(2, ("üöç", "-"), ()))


if __name__ == "__main__":
    unittest.main()
