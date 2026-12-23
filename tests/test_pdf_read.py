"""PDFREAD1: page count and text from PDF bytes. Every PDF is built here by hand, in memory."""

import base64
import builtins
import hashlib
import io
import pathlib
import struct
import sys
import unittest
import zlib
from unittest import mock

from jarvis import pdf_read
from jarvis.pdf_read import PdfText, Refused, read_pdf

HELVETICA = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>"
PASSWORD_PAD = bytes.fromhex("28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A")


def stream(content, entries=b""):
    return b"<</Length %d%s>>stream\n" % (len(content), entries) + content + b"\nendstream"


def flate(content, entries=b""):
    return stream(zlib.compress(content), b"/Filter/FlateDecode" + entries)


def form(content, entries=b""):
    return stream(content, b"/Type/XObject/Subtype/Form/BBox[0 0 612 792]" + entries)


def show(text):
    """Page content that shows one line of text."""
    return b"BT /F1 12 Tf 72 700 Td (" + text + b") Tj ET"


def pdf(*contents, count=None, trailer=b"", font=HELVETICA, extra=(), resources=b"", swap=(b"", b"")):
    """A PDF with one page per content. Page i is object 4+2i, its content object 5+2i, extra ones follow.

    A content that starts with << is the whole object already. swap is (old, new) text in the objects.
    """
    kids = b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(len(contents)))
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Count %d/Kids[%s]>>" % (len(contents) if count is None else count, kids),
        font,
    ]
    for i, content in enumerate(contents):
        objects.append(
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
            b"/Resources<</Font<</F1 3 0 R>>%s>>/Contents %d 0 R>>" % (resources, 5 + 2 * i)
        )
        objects.append(content if content.startswith(b"<<") else stream(content))
    objects.extend(extra)
    out, offsets = b"%PDF-1.7\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        body = body.replace(*swap) if swap[0] else body
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    size = len(objects) + 1
    return (
        out + b"xref\n0 %d\n0000000000 65535 f \n" % size + table
        + b"trailer\n<</Size %d/Root 1 0 R%s>>\nstartxref\n%d\n%%%%EOF\n" % (size, trailer, len(out))
    )


def nested_forms(levels):
    """One small page whose forms each draw the next one 10 times: 10 ** (levels + 1) characters."""
    extra = [form(b"/X Do " * 10, b"/Resources<</XObject<</X %d 0 R>>>>" % (7 + i)) for i in range(levels - 1)]
    return pdf(b"/X Do " * 10, resources=b"/XObject<</X 6 0 R>>", extra=[*extra, form(show(b"abcdefghij"))])


def compressed_pdf(count=1):
    """One page with its objects in an object stream and a cross-reference stream (PDF 1.5 form)."""
    bodies = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Count %d/Kids[4 0 R]>>" % count, HELVETICA,
              b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R>>>>/Contents 5 0 R>>"]
    heads, body = b"", b""
    for number, item in enumerate(bodies, 1):
        heads += b"%d %d " % (number, len(body))
        body += item + b" "
    out = b"%PDF-1.7\n"
    rows = [(0, 0, 0)] + [(2, 6, i) for i in range(4)]
    for number, item in ((5, flate(show(b"Packed"))),
                         (6, flate(heads + body, b"/Type/ObjStm/N 4/First %d" % len(heads)))):
        rows.append((1, len(out), 0))
        out += b"%d 0 obj\n" % number + item + b"\nendobj\n"
    rows.append((1, len(out), 0))
    table, above = b"", bytes(4)
    for row in (struct.pack(">BHB", *row) for row in rows):  # each row as the difference from the one above
        table += b"\x02" + bytes((x - y) & 255 for x, y in zip(row, above))
        above = row
    entries = b"/Type/XRef/Size 8/W[1 2 1]/Root 1 0 R/DecodeParms<</Predictor 12/Columns 4>>"
    return out + b"7 0 obj\n" + flate(table, entries) + b"\nendobj\nstartxref\n%d\n%%%%EOF\n" % len(out)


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


class DamagedTests(unittest.TestCase):
    """QtPdf gives a partial text for these files without a word; the check before it refuses them."""

    def refused(self, data, reason="broken"):
        self.assertEqual(read_pdf(data), Refused(reason))

    def replaced(self, data, old, new):
        self.assertEqual((data.count(old), len(old)), (1, len(new)))
        return data.replace(old, new)

    def test_page_count_that_is_not_the_number_of_pages(self):
        three = [show(b"One"), show(b"Two"), show(b"Three")]
        for count in (1, 2, 4):
            with self.subTest(count):
                self.refused(pdf(*three, count=count))
        self.refused(compressed_pdf(count=2))

    def test_page_count_of_qtpdf_has_to_agree(self):
        document = mock.Mock()
        document.pageCount.return_value = 2
        self.assertEqual(pdf_read._pages(document, 3), Refused("broken"))

    def test_page_listed_twice(self):
        self.refused(self.replaced(pdf(show(b"One"), show(b"Two")), b"[4 0 R 6 0 R]", b"[4 0 R 4 0 R]"))

    def test_page_content_that_is_missing_or_not_a_stream(self):
        three = [show(b"One"), show(b"Two"), show(b"Three")]
        self.assertIsInstance(read_pdf(pdf(*three)), PdfText)
        for name, new in {"missing": b"/Contents 99 0 R", "not a stream": b"/Contents  3 0 R",
                          "one of a list is missing": b"/Contents[99 0 R]"}.items():
            with self.subTest(name):
                self.refused(pdf(*three, swap=(b"/Contents 7 0 R", new)))

    def test_compressed_content_that_is_cut_or_damaged(self):
        lines = b"BT /F1 9 Tf 72 780 Td " + b"".join(b"(line %d) Tj 0 -2 Td " % i for i in range(300)) + b"ET"
        packed = zlib.compress(lines)
        middle = len(packed) // 2
        self.assertIsInstance(read_pdf(pdf(flate(lines))), PdfText)
        for name, bad in {
            "cut in half": packed[:middle], "without its last byte": packed[:-1],
            "two bytes changed": packed[:middle] + bytes(b ^ 255 for b in packed[middle:middle + 2]) + packed[middle + 2:],
            "more data after its end": packed + b"more",
        }.items():
            with self.subTest(name):
                self.refused(pdf(show(b"One"), stream(bad, b"/Filter/FlateDecode")))

    def test_other_encodings_that_are_cut(self):
        for name, content in {
            "ASCII85": stream(base64.a85encode(show(b"One")), b"/Filter/ASCII85Decode"),
            "ASCIIHex": stream(show(b"One").hex().encode(), b"/Filter/ASCIIHexDecode"),
        }.items():
            with self.subTest(name):
                self.refused(pdf(content))

    def test_length_that_does_not_lead_to_the_end_of_the_stream(self):
        good = pdf(show(b"One"))
        length = b"<</Length %d>>" % len(show(b"One"))
        for wrong in (b"<</Length 10>>", b"<</Length 99>>"):
            with self.subTest(wrong):
                self.refused(self.replaced(good, length, wrong))

    def test_encoding_that_is_not_checked_is_unsupported(self):
        for name in (b"LZWDecode", b"RunLengthDecode", b"Unknown"):
            with self.subTest(name):
                self.refused(pdf(stream(show(b"One"), b"/Filter/" + name)), "unsupported")

    def test_string_that_qtpdf_would_cut_is_unsupported(self):
        for text in (b"(" + b"a" * 32768 + b")", b"<" + b"61" * 32768 + b">"):
            with self.subTest(text[:1]):
                self.refused(pdf(b"BT /F1 1 Tf 9 9 Td " + text + b" Tj ET"), "unsupported")
        read = read_pdf(pdf(b"BT /F1 1 Tf 9 9 Td (" + b"a" * 32767 + b") Tj ET"))
        self.assertEqual(read, PdfText(1, ("a" * 32767,), ()))

    def test_damaged_form(self):
        name = b"/XObject<</X 6 0 R>>"
        for case, extra in {
            "missing": [], "not a stream": [b"<<>>"],
            "cut": [form(zlib.compress(show(b"In a form"))[:-9], b"/Filter/FlateDecode")],
            "draws itself": [form(b"/X Do", b"/Resources<</XObject<</X 6 0 R>>>>")],
        }.items():
            with self.subTest(case):
                self.refused(pdf(show(b"One") + b" /X Do", resources=name, extra=extra))
        self.refused(pdf(show(b"One") + b" /Y Do", resources=name, extra=[form(b"")]))

    def test_damaged_character_map(self):
        font = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 6 0 R>>"
        cut = stream(zlib.compress(b"1 beginbfchar <41> <0042> endbfchar")[:-9], b"/Filter/FlateDecode")
        for extra in ([], [cut]):
            with self.subTest(len(extra)):
                self.refused(pdf(show(b"A"), font=font, extra=extra))


class WorkTests(unittest.TestCase):
    """Refused for the work they ask for, before QtPdf is started: nothing here measures time."""

    def refused_before_qtpdf(self, data):
        with mock.patch("PySide6.QtPdf.QPdfDocument", side_effect=AssertionError("started")):
            self.assertEqual(read_pdf(data), Refused("too_complex"))

    def test_small_file_with_nested_forms(self):
        self.assertEqual(read_pdf(nested_forms(1)).pages[0].count("abcdefghij"), 10)
        for levels in (6, 7, 8, 30):
            with self.subTest(levels):
                data = nested_forms(levels)
                self.assertLess(len(data), 8000)
                self.refused_before_qtpdf(data)

    def test_forms_nested_too_deep(self):
        chain = [form(b"/X Do", b"/Resources<</XObject<</X %d 0 R>>>>" % (7 + i)) for i in range(70)]
        self.refused_before_qtpdf(pdf(b"/X Do", resources=b"/XObject<</X 6 0 R>>", extra=[*chain, form(b"")]))

    def test_marked_content_nested_too_deep(self):
        text = show(b"One")
        self.assertIsInstance(read_pdf(pdf(b"/A BMC " * 64 + text)), PdfText)
        self.assertIsInstance(read_pdf(pdf(b"/A BMC EMC " * 500 + text)), PdfText)
        self.refused_before_qtpdf(pdf(b"/A BMC " * 65 + text))
        self.refused_before_qtpdf(pdf(b"/A <</B 1>> BDC " * 65 + text))

    def test_too_many_pieces_of_text_on_a_page(self):
        self.refused_before_qtpdf(pdf(b"BT /F1 9 Tf " + b"(a)Tj -9 0 Td " * 26000 + b"ET"))

    def test_limits_of_a_page_and_of_the_file(self):
        data = pdf(b" " * 1000 + show(b"One"), b" " * 1000 + show(b"Two"))
        page = 1000 + len(show(b"One"))
        for name, limit in (("MAX_PAGE_WORK", page), ("MAX_WORK", 2 * page), ("MAX_DECODED", 2 * page)):
            with self.subTest(name):
                with mock.patch.object(pdf_read, name, limit):
                    self.assertIsInstance(read_pdf(data), PdfText)
                with mock.patch.object(pdf_read, name, limit - 1):
                    self.refused_before_qtpdf(data)

    def test_small_file_that_decodes_to_a_large_one(self):
        with mock.patch.object(pdf_read, "MAX_DECODED", 100_000):
            self.refused_before_qtpdf(pdf(flate(b" " * 100_001)))

    def test_objects_nested_too_deep(self):
        self.refused_before_qtpdf(pdf(show(b"One"), trailer=b"/A" + b"[" * 5000 + b"]" * 5000))

    def test_form_drawn_from_inside_an_inline_image_is_not_missed(self):
        image = b"BI /W 1 /H 1 /BPC 8 /CS /G ID x /X Do EI "
        data = pdf(image + show(b"One"), resources=b"/XObject<</X 6 0 R>>", extra=[form(b"")])
        self.assertEqual(read_pdf(data), Refused("unsupported"))


class StructureTests(unittest.TestCase):
    """Each check of _File by itself: read_pdf would often refuse the same file later for another reason."""

    def stops(self, call, *args, reason="broken"):
        with self.assertRaises(pdf_read._Stop) as caught:
            call(*args)
        self.assertEqual(caught.exception.reason, reason)

    def check_stops(self, data, old=b"", new=b""):
        if old:
            self.assertEqual((data.count(old), len(old)), (1, len(new)))
            data = data.replace(old, new)
        self.stops(pdf_read._File(data).check)

    def test_objects(self):
        parse = pdf_read._File(b"").parse
        for data, value in {b"(a(b)c)": b"a(b)c", b"(ab)": b"ab", b"<6162>": b"6162", b"<</A[1 2 0 R]>>": {b"A": [1, (2,)]},
                            }.items():
            self.assertEqual(parse(data, 0), (value, len(data)))
        for data in (b"", b"(a(b)", b"[1 >>", b"<</A>>", b"<</A 1/A 2>>", b"<<1 2>>"):
            with self.subTest(data):
                self.stops(parse, data, 0)
        self.stops(pdf_read._need, 1, bytes)

    def test_object_that_is_not_the_expected_one(self):
        for data in (b"5 0 obj 1 endobj", b"4 0 xxx 1 endobj", b"4 0 obj 1 stream", b"4 0 obj <<>> xxx"):
            with self.subTest(data):
                self.stops(pdf_read._File(data).object_at, 0, 4)

    def test_object_number_without_a_place(self):
        file = pdf_read._File(b"1 0 obj 5 endobj")
        file.places = {1: (1, 0, 0)}
        self.assertIsNone(file.load(1))  # over /Size
        file.size = 9
        self.assertEqual((file.load(1), file.load(2)), (5, None))

    def test_object_stream(self):
        file = pdf_read._File(b"")
        file.size, file.places, file.packs = 10, {1: (2, 9, 0), 8: (2, 8, 0)}, {9: (b"5 ", [7, 0])}
        self.stops(file.load, 1)  # object 7 is where object 1 should be
        self.stops(file.unpack, 8)  # an object stream inside itself
        packed = compressed_pdf()
        self.assertEqual(pdf_read._File(packed).check(), 1)
        self.check_stops(packed, b"/N 4", b"/N 3")

    def test_header_and_cross_reference_table(self):
        good = pdf(show(b"One"))
        self.assertEqual(pdf_read._File(good).check(), 1)
        self.check_stops(good, b"%PDF-", b"%XDF-")
        self.check_stops(good, b"trailer", b"trailxx")
        self.check_stops(good, b"65535 f", b"65535 x")
        for data in (b"%PDF-1.7 12 xref\n0 0\ntrailer<</Size 1>>",  # no startxref
                     b"xref\n0 0\ntrailer<</Size 1>>startxref 0", b"startxref null",
                     b" xref\n0 0\ntrailer<</Size 1/Prev 1>>startxref 1"):
            self.stops(pdf_read._File(data).cross_reference)

    def test_cross_reference_stream(self):
        for old, new in ((b"/XRef", b"/XXXX"), (b"/W[1 2 1]", b"/W[1 0 1]"), (b"/W[1 2 1]", b"/W[1 9 1]"),
                         (b"/Size 8", b"/Size 9")):
            with self.subTest(new):
                data = compressed_pdf()
                self.assertEqual(data.count(old), 1)
                self.stops(pdf_read._File(data.replace(old, new)).cross_reference)

    def test_decoding(self):
        inflate = pdf_read._File(b"").inflate
        for raw, predictor, reason in ((b"\0ab", 2, "unsupported"), (b"\1ab", 12, "unsupported"), (b"\0abc", 12, "broken")):
            with self.subTest(raw):
                self.stops(inflate, zlib.compress(raw), {b"Predictor": predictor, b"Columns": 2}, reason=reason)
        with mock.patch.object(pdf_read, "MAX_DECODED", 1000):
            self.stops(inflate, zlib.compress(b" " * 5000), {}, reason="too_complex")

    def test_page_tree(self):
        self.check_stops(pdf())
        self.check_stops(pdf(show(b"One"), show(b"Two"), count=1))
        self.check_stops(pdf(show(b"One")), b"/Type/Pages/Count", b"/Type/Xages/Count")

    def test_content(self):
        self.check_stops(pdf(b"Do"))
        self.check_stops(pdf(b"BI /W 1 ID x"))
        name = b"/XObject<</X 6 0 R>>"
        self.check_stops(pdf(b"/X Do", resources=name, extra=[form(b"/X Do", b"/Resources<</XObject<</X 6 0 R>>>>")]))
        self.check_stops(pdf(b"/X Do", resources=name, extra=[stream(b"", b"/Subtype/PS")]))
        with mock.patch.object(pdf_read, "MAX_PAGE_WORK", 2):
            self.stops(pdf_read._File(b"").content_cost, b"q Q", {}, {}, 0, reason="too_complex")

    def test_what_qtpdf_says_is_checked_too(self):
        with mock.patch.object(pdf_read._File, "check", return_value=0):
            self.assertEqual(read_pdf(b"%PDF-1.7 junk"), Refused("broken"))
        document = mock.Mock()
        document.pageCount.return_value = 1
        document.getAllText.return_value.text.return_value = "One"
        self.assertEqual(pdf_read._pages(document, 1), PdfText(1, ("One",), ()))
        document.pagePointSize.return_value.isValid.return_value = False
        self.assertEqual(pdf_read._pages(document, 1), Refused("broken"))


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

    def test_encoded_content(self):
        packed = base64.a85encode(zlib.compress(show(b"Hello"))) + b"~>"
        for name, content in {
            "Flate": flate(show(b"Hello")),
            "ASCII85 and Flate": stream(packed, b"/Filter[/ASCII85Decode/FlateDecode]"),
            "ASCIIHex": stream(show(b"Hello").hex().encode() + b">", b"/Filter/ASCIIHexDecode"),
        }.items():
            with self.subTest(name):
                self.assertEqual(read_pdf(pdf(content)), PdfText(1, ("Hello",), ()))

    def test_object_stream_and_cross_reference_stream(self):
        self.assertEqual(read_pdf(compressed_pdf()), PdfText(1, ("Packed",), ()))

    def test_text_in_a_form(self):
        for entries in (b"", b"/Resources<</Font<</F1 3 0 R>>>>"):  # without its own, a form uses the page's
            with self.subTest(entries):
                data = pdf(b"/X Do", resources=b"/XObject<</X 6 0 R>>", extra=[form(show(b"In a form"), entries)])
                self.assertEqual(read_pdf(data), PdfText(1, ("In a form",), ()))

    def test_image_on_a_page_with_text(self):
        """An image has no text, so its encoding does not matter."""
        image = stream(b"\xff\xd8", b"/Type/XObject/Subtype/Image/Width 1/Height 1/Filter/DCTDecode")
        data = pdf(show(b"One") + b" /X Do", resources=b"/XObject<</X 6 0 R>>", extra=[image])
        self.assertEqual(read_pdf(data), PdfText(1, ("One",), ()))

    def test_file_changed_by_adding_to_its_end(self):
        """The newest version of an object counts, and the page tree may leave an old page behind."""
        old = pdf(show(b"Old"), show(b"Gone"))
        offsets, out = [], old
        for number, body in ((2, b"<</Type/Pages/Count 1/Kids[4 0 R]>>"), (5, stream(show(b"New")))):
            offsets.append((number, len(out)))
            out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
        sections = b"".join(b"%d 1\n%010d 00000 n \n" % entry for entry in offsets)
        before = int(old.split()[-2])
        out += b"xref\n%strailer\n<</Size 8/Root 1 0 R/Prev %d>>\nstartxref\n%d\n%%%%EOF\n" % (
            sections, before, len(out))
        self.assertEqual(read_pdf(out), PdfText(1, ("New",), ()))

    def test_bytes_before_the_header(self):
        self.assertEqual(read_pdf(b"\r\n\r\n" + pdf(show(b"Hello"))), PdfText(1, ("Hello",), ()))

    def test_blank_page_without_content(self):
        read = read_pdf(pdf(show(b"One"), b"", swap=(b"/Contents 7 0 R", b"")))
        self.assertEqual(read, PdfText(2, ("One", None), (2,)))


if __name__ == "__main__":
    unittest.main()
