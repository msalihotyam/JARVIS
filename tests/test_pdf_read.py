"""PDFREAD1: page count and text from PDF bytes. Every PDF is built here by hand, in memory."""

import base64
import builtins
import hashlib
import io
import pathlib
import struct
import sys
import tracemalloc
import types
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


def compressed_pdf(count=1, blanks=0):
    """One page with its objects in an object stream and a cross-reference stream (PDF 1.5 form)."""
    bodies = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Count %d/Kids[4 0 R]>>" % count, HELVETICA,
              b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R>>>>/Contents 5 0 R>>"]
    heads, body = b"", b""
    for number, item in enumerate(bodies, 1):
        heads += b"%d %d " % (number, len(body))
        body += item + b" "
    heads += b" " * blanks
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


def packed_notes(*packs):
    """One page that says Name:, with one annotation in each of these object streams (whole objects)."""
    first = 6 + len(packs)
    notes = b"".join(b"%d 0 R " % (first + i) for i in range(len(packs)))
    page = (b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R>>>>/Contents 5 0 R/Annots["
            + notes + b"]>>")
    bodies = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Count 1/Kids[4 0 R]>>", HELVETICA, page, stream(show(b"Name:"))]
    out, rows = b"%PDF-1.7\n", [(0, 0, 0)]
    for number, body in enumerate([*bodies, *packs], 1):
        rows.append((1, len(out), 0))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    rows += [(2, 6 + i, 0) for i in range(len(packs))]
    rows.append((1, len(out), 0))
    entries = b"/Type/XRef/Size %d/W[1 4 1]/Root 1 0 R" % len(rows)
    table = stream(b"".join(struct.pack(">BIB", *row) for row in rows), entries)
    return out + b"%d 0 obj\n" % (len(rows) - 1) + table + b"\nendobj\nstartxref\n%d\n%%%%EOF\n" % len(out)


class CountedZlib:
    """A decompressobj that adds up what comes out; before an error it may be all that was asked for."""

    real, total = staticmethod(zlib.decompressobj), 0

    def __init__(self):
        self.engine = self.real()

    def __getattr__(self, name):
        return getattr(self.engine, name)

    def decompress(self, data, most=0):
        try:
            out = self.engine.decompress(data, most)
        except zlib.error:
            CountedZlib.total += most
            raise
        CountedZlib.total += len(out)
        return out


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
        with mock.patch("PySide6.QtPdf.QPdfDocument", side_effect=AssertionError("started")) as started:
            self.assertEqual(read_pdf(data), Refused("too_complex"))
        started.assert_not_called()  # read_pdf turns the error itself into a refusal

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


class OwnWorkTests(unittest.TestCase):
    """The check counts its own work and the text QtPdf would build. No test here measures time."""

    def refused_before_qtpdf(self, data, reason="too_complex"):
        with mock.patch("PySide6.QtPdf.QPdfDocument", side_effect=AssertionError("started")) as started:
            self.assertEqual(read_pdf(data), Refused(reason))
        started.assert_not_called()

    def test_refused_before_any_qtpdf_load(self):
        """Nothing of QtPdf is touched for a refused file, whatever class it would be read with."""
        import PySide6

        class Untouched(types.ModuleType):
            used: list[str] = []

            def __getattr__(self, name):
                self.used.append(name)
                raise AssertionError(name)

        view = Untouched("PySide6.QtPdf")
        with mock.patch.dict(sys.modules, {"PySide6.QtPdf": view}), mock.patch.object(PySide6, "QtPdf", view):
            for data, reason in ((nested_forms(8), "too_complex"), (pdf(show(b"One"))[:-30], "broken"),
                                 (pdf(b"BI /W 1 /H 1 /F /LZW ID x EI"), "unsupported")):
                with self.subTest(reason):
                    self.assertEqual(read_pdf(data), Refused(reason))
                    self.assertEqual(view.used, [])
            read_pdf(pdf(show(b"One")))
            self.assertEqual(view.used, ["QPdfDocument"])  # a file that passes the check is seen here

    def test_filtered_image_work_is_counted(self):
        text = b"BI /W 1 /H 1 /F /AHx ID " + b"0" * 160_000 + b"> EI "
        packed = b"BI /W 1 /H 1 /F /Fl ID " + zlib.compress(b"0" * 160_000) + b" EI "
        for image in (text, packed):
            with self.subTest(image[:20]):
                self.assertGreater(self.steps(pdf(image + show(b"One"))), 10_000)

    def test_graphics_state_work_is_counted(self):
        def data(content):
            states = b"".join(b"/G%d<</LW 1>>" % i for i in range(500))
            tile = stream(content, b"/PatternType 1/PaintType 1/TilingType 1/BBox[0 0 9 9]/XStep 9/YStep 9"
                                   b"/Resources<</ExtGState<<" + states + b">>>>")
            return pdf(show(b"One"), resources=b"/Pattern<</P 6 0 R>>", extra=[tile])

        self.assertGreater(self.steps(data(b"/G0 gs")), self.steps(data(b"/G0 xx")) + 900)

    def test_words_of_a_pattern_are_counted(self):
        def data(content):
            tile = stream(content, b"/PatternType 1/PaintType 1/TilingType 1/BBox[0 0 9 9]/XStep 9/YStep 9")
            return pdf(show(b"One"), resources=b"/Pattern<</P 6 0 R>>", extra=[tile])

        self.assertGreater(self.steps(data(b"S " * 5000 + b"Tj")), self.steps(data(b"S " * 5000 + b"xx")) + 4900)

    def test_unpacked_inline_image_is_charged_once(self):
        """The larger of the declared and the real size is charged, not the two together."""
        def packed(size, head, level=-1):
            return pdf(b"BI " + head + b" /F /Fl ID " + zlib.compress(b"0" * size, level) + b" EI " + show(b"One"))

        right, small = b"/W 1000 /H 90 /BPC 8 /CS /G", b"/W 1 /H 1".ljust(27)
        for size, head in ((90_000, small), (1, right), (90_001, right)):
            with self.subTest((size, head)), mock.patch.object(pdf_read, "MAX_DECODED", 89_999):
                self.refused_before_qtpdf(packed(size, head))
        self.assertEqual(self.decoded(packed(90_000, right)), self.decoded(packed(90_000, small)))
        parts = self.decoded(packed(90_000, right, 0)), self.decoded(packed(90_000, small, 0))  # read in many parts
        self.assertEqual(*parts)
        self.assertEqual(self.decoded(packed(90_001, right)), self.decoded(packed(90_000, right)) + 1)
        with mock.patch.object(pdf_read, "MAX_DECODED", 120_000):
            self.assertEqual(read_pdf(packed(90_000, right)).pages, ("One",))

    def test_inline_image_of_a_form_is_charged_for_each_draw(self):
        """QtPdf unpacks it again each time, also when another form draws the form."""
        image = b"BI /W 1000 /H 90 /BPC 8 /CS /G /F /Fl ID " + zlib.compress(b"0" * 90_000) + b" EI "
        outer = form(b"/X Do ", b"/Resources<</XObject<</X 7 0 R>>>>")
        for name, extra in (("form", [form(image)]), ("form in a form", [outer, form(image)])):
            with self.subTest(name):
                once, twice, thrice = (self.decoded(pdf(*contents, resources=b"/XObject<</X 6 0 R>>", extra=extra))
                                      for contents in ((b"/X Do  ",), (b"/X Do /X Do",), (b"/X Do /X Do /X Do",)))
                self.assertEqual((twice - once) // 1000, 90)
                self.assertEqual((thrice - once) // 1000, 180)
                with mock.patch.object(pdf_read, "MAX_DECODED", 150_000):
                    self.refused_before_qtpdf(pdf(b"/X Do /X Do", resources=b"/XObject<</X 6 0 R>>", extra=extra))

    def test_words_after_an_image_of_a_pattern_are_counted(self):
        def data(word):
            tile = stream(b"BI /W 1 /H 1 ID x EI " + word * 5000,
                          b"/PatternType 1/PaintType 1/TilingType 1/BBox[0 0 9 9]/XStep 9/YStep 9")
            return pdf(show(b"One"), resources=b"/Pattern<</P 6 0 R>>", extra=[tile])

        with mock.patch.object(pdf_read, "MAX_STEPS", 4000):
            self.refused_before_qtpdf(data(b"Tj "))
        self.assertGreater(self.steps(data(b"Tj ")), self.steps(data(b"xx ")) + 4900)

    def decoded(self, data):
        file = pdf_read._File(data)
        file.check()
        return file.decoded

    def steps(self, data):
        file = pdf_read._File(data)
        file.check()
        return file.steps

    def limited(self, data, name, limit):
        """Read with this limit, refused before QtPdf with one less."""
        with mock.patch.object(pdf_read, name, limit):
            self.assertIsInstance(read_pdf(data), PdfText)
        with mock.patch.object(pdf_read, name, limit - 1):
            self.refused_before_qtpdf(data)

    def test_steps_are_a_limit(self):
        for name, data in {"plain": pdf(show(b"One")), "packed": compressed_pdf()}.items():
            with self.subTest(name):
                self.limited(data, "MAX_STEPS", self.steps(data))

    def test_each_kind_of_work_is_counted(self):
        """1000 more of one thing cost at least so many more steps; every counter has its own row."""
        glyphs = b"<</Type/Font/Subtype/Type3/FontBBox[0 0 9 9]/FontMatrix[1 0 0 1 0 0]/FirstChar 97/LastChar 97" \
                 b"/Widths[9]/Encoding<</Differences[97/a]>>/CharProcs<<%s>>>>"
        mapped = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 6 0 R>>"
        one = show(b"One")

        def names(count, value):
            return b"".join(b"/G%d " % i + value for i in range(count))

        for name, least, build in (
            ("long string", 62, lambda n: pdf(one, trailer=b"/A(" + b"z" * n + b")")),
            ("long string with parentheses", 62, lambda n: pdf(one, trailer=b"/A(()" + b"z" * n + b")")),
            ("heads of an object stream", 1000, lambda n: compressed_pdf(blanks=n)),
            ("sections", 8000, lambda n: pdf(one).replace(b"\nxref\n", b"\nxref\n" + b"0 0\n" * n)),
            ("rows", 8000, lambda n: pdf(one, extra=[b"null"] * n)),
            ("empty streams", 61_000, lambda n: pdf(one, resources=b"/ColorSpace[" + b"6 0 R " * 9 + b"]", extra=[
                b"[" + b"".join(b"%d 0 R " % (7 + i) for i in range(n)) + b"]"] + [stream(b"")] * n)),
            ("encoded bytes", 125, lambda n: pdf(stream(b"20" * n + b">", b"/Filter/ASCIIHexDecode"))),
            ("predictor", 1500, lambda n: pdf(flate(b"\0 " * n, b"/DecodeParms<</Predictor 12/Columns 1>>"))),
            ("words", 1000, lambda n: pdf(b"q " * n)),
            ("drawn forms", 10_000, lambda n: pdf(b"/X Do " * n, resources=b"/XObject<</X 6 0 R>>", extra=[form(b"")])),
            ("properties", 12_000, lambda n: pdf(b"/P /P BDC", resources=b"/Properties<<" + names(n, b"null") + b">>")),
            ("fonts", 13_000, lambda n: pdf(one, resources=b"/XObject<<>>", swap=(
                b"/F1 3 0 R", b"/F1 3 0 R" + names(n, b"3 0 R")))),
            ("glyphs", 25_000, lambda n: pdf(one, font=glyphs % names(n, b"6 0 R"), extra=[stream(b"")])),
            ("fonts with glyphs", 108_000, lambda n: pdf(one, swap=(b"/F1 3 0 R", b"".join(
                b"/G%d %d 0 R" % (i, 7 + i) for i in range(n // 10))), extra=[stream(b"")] + [glyphs % b"/a 6 0 R"] * (n // 10))),
            ("character map", 250, lambda n: pdf(one, font=mapped, extra=[stream(b" " * n)])),
            ("codes of a character map", 1500, lambda n: pdf(one, font=mapped, extra=[stream(b"<>" * n)])),
            ("fonts of a drawn form", 67_000, lambda n: pdf(b"/X Do " * 100, resources=b"/XObject<</X 6 0 R>>", extra=[
                form(b"", b"/Resources<</Font<<" + b"".join(b"/G%d %d 0 R" % (i, 8 + i) for i in range(n // 10))
                     + b">>>>"), stream(b"")] + [glyphs % b"/a 7 0 R"] * (n // 10))),
            ("annotations", 9000, lambda n: pdf(one, swap=(
                b"/Contents 5 0 R", b"/Contents 5 0 R/Annots[" + b"6 0 R " * n + b"]"), extra=[b"<</Subtype/Link>>"])),
            ("fields above a field", 60_000, lambda n: pdf(one, swap=(
                b"/Contents 5 0 R", b"/Contents 5 0 R/Annots[" + b"6 0 R " * n + b"]"), extra=[
                    b"<</Subtype/Widget/Parent 7 0 R>>"] + [b"<</Parent %d 0 R>>" % (8 + i) for i in range(9)] + [b"<<>>"])),
            ("patterns", 12_000, lambda n: pdf(one, resources=b"/Pattern<<" + names(n, b"null") + b">>")),
            ("values", 6000, lambda n: pdf(one, resources=b"/ColorSpace[" + b"null " * n + b"]")),
        ):
            with self.subTest(name):
                self.assertGreaterEqual(self.steps(build(1010)) - self.steps(build(10)), least)

    def test_pattern_with_many_names_is_checked_once(self):
        def named(count):
            names = b"".join(b"/P%d 6 0 R" % i for i in range(count))
            return pdf(show(b"One"), resources=b"/Pattern<<" + names + b">>",
                       extra=[stream(b"q Q " * 5000 + b"/X Do", b"/PatternType 1/Resources<</XObject<</X 7 0 R>>>>"),
                              form(b"")])
        self.assertLess(self.steps(named(20)) - self.steps(named(1)), 5000)

    def test_refused_before_the_work(self):
        short = pdf(stream(b"z" * 300 + b"~>", b"/Filter/ASCII85Decode"))
        with mock.patch.object(pdf_read, "MAX_DECODED", 1000), \
                mock.patch.object(base64, "a85decode", side_effect=AssertionError("decoded")):
            self.refused_before_qtpdf(short)
        font = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 6 0 R>>"
        with mock.patch.object(pdf_read, "MAX_PAGE_CHARS", 10):  # nothing is shown: the code alone is too long
            self.refused_before_qtpdf(pdf(b"", font=font, extra=[stream(b"<" + b"0" * 41 + b">")]))

    def test_end_of_an_inline_image_is_not_searched_for(self):
        self.refused_before_qtpdf(pdf(b"BI /W 1 /H 1 ID " + b"/%" * 20000), "unsupported")
        few, many = (self.steps(pdf(b"BI /W 24 /H %d ID " % n + b" EI" * n + b" EI " + show(b"One")))
                     for n in (10, 100_000))
        self.assertLess(many - few, 100_000)

    def test_strings_with_parentheses_are_counted(self):
        few, many = (self.steps(pdf(b"BT /F1 9 Tf (" + b"()" * n + b") Tj ET")) for n in (10, 1010))
        self.assertGreaterEqual(many - few, 2000)

    def test_rows_of_a_cross_reference_stream(self):
        for rows, given, reason in ((1_000_000, 1_000_000, "too_complex"), (9_000_000, 9_000_000, "broken"),
                                    (4_000_000, 10, "broken")):
            with self.subTest(rows):
                table = flate(bytes(3 * given if given < rows else 3 * min(rows, 1_000_000)),
                              b"/Type/XRef/Size 3/W[1 1 1]/Root 1 0 R/Index[0 %d]" % rows)
                self.refused_before_qtpdf(b"%PDF-1.7\n7 0 obj\n" + table + b"\nendobj\nstartxref\n9\n%%EOF", reason)

    def test_rows_of_a_cross_reference_table(self):
        for count in (100_000, 9_000_000):
            with self.subTest(count):
                self.refused_before_qtpdf(
                    b"%%PDF-1.7\nxref\n0 %d\ntrailer<</Size 9/Root 1 0 R>>\nstartxref\n9\n%%%%EOF" % count, "broken")

    def test_older_sections_that_share_one_cross_reference_stream(self):
        out = bytearray(b"%PDF-1.7\n7 0 obj\n" + flate(bytes(3000), b"/Type/XRef/Size 3/W[1 1 1]/Index[0 1000]"
                                                       b"/Root 1 0 R") + b"\nendobj\n")
        before = b""
        for _ in range(1000):
            here = len(out)
            out += b"xref\n0 0\ntrailer<</Size 1/Root 1 0 R/XRefStm 9" + before + b">>\n"
            before = b"/Prev %d" % here
        self.refused_before_qtpdf(bytes(out) + b"startxref\n%d\n%%%%EOF" % here)

    def test_fonts_are_not_counted_again_for_each_form(self):
        def steps(count):
            names = b"".join(b"/X%d %d 0 R" % (i, 6 + i) for i in range(count))
            fonts = b"".join(b"/G%d 3 0 R" % i for i in range(count))
            draw = b"".join(b"/X%d Do " % i for i in range(count))
            data = pdf(draw + show(b"One"), resources=b"/XObject<<" + names + b">>",
                       swap=(b"/F1 3 0 R", b"/F1 3 0 R" + fonts), extra=[form(b"")] * count)
            return self.steps(data)

        self.assertLess(steps(200), 3 * steps(100))  # with each font for each form it is four times

    def test_text_that_grows_from_a_character_map(self):
        font = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 6 0 R>>"
        for name, target, growth in (("long", b"0042" * 100, 100), ("ligature", b"FB03", 3), ("array", b"", 50)):
            with self.subTest(name):
                cmap = b"1 beginbfchar <41> <" + target + b"> endbfchar"
                if name == "array":
                    cmap = b"1 beginbfrange <41> <41> [<" + b"0042" * growth + b">] endbfrange"
                data = pdf(show(b"A" * 10), font=font, extra=[stream(cmap)])
                self.assertEqual(len(read_pdf(data).pages[0]), 10 * growth)
                self.limited(data, "MAX_PAGE_CHARS", 12 * growth)

    def test_text_of_a_page_without_growth(self):
        self.limited(pdf(show(b"abcd")), "MAX_PAGE_CHARS", 6)
        self.limited(pdf(b"BT /F1 9 Tf 9 9 Td <61626364> Tj ET"), "MAX_PAGE_CHARS", 6)
        self.limited(pdf(b"BT /F1 9 Tf 9 9 Td <61626> Tj ET"), "MAX_PAGE_CHARS", 5)  # half a pair is a character
        twice = pdf(b"/X Do /X Do", resources=b"/XObject<</X 6 0 R>>", extra=[form(show(b"abcd"))])
        self.limited(twice, "MAX_PAGE_CHARS", 12)

    def test_text_put_in_the_place_of_what_is_shown(self):
        properties = b"/Properties<</P <</ActualText(" + b"z" * 1000 + b")>>>>"
        data = pdf(b"/Span /P BDC " + show(b"a") + b" EMC", resources=properties)
        self.assertIsInstance(read_pdf(data), PdfText)
        with mock.patch.object(pdf_read, "MAX_PAGE_CHARS", 1000):
            self.refused_before_qtpdf(data)

    def test_one_character_map_shared_by_many_fonts_is_counted_for_each(self):
        font = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 6 0 R>>"
        names = b"".join(b"/G%d %d 0 R" % (i, 7 + i) for i in range(400))
        self.refused_before_qtpdf(pdf(show(b"One"), swap=(b"/F1 3 0 R", b"/F1 3 0 R" + names),
                                      extra=[flate(b"<0041> " * 50_000)] + [font] * 400))


class SilentLossTests(unittest.TestCase):
    """QtPdf reads these files only in part, without a word. Each is refused, and its neighbour is read."""

    X = b"/XObject<</X 6 0 R>>"

    def refused(self, data, reason="unsupported"):
        self.assertEqual(read_pdf(data), Refused(reason))

    def with_form(self, content, resources=X):
        return pdf(content, resources=resources, extra=[form(show(b"DEEP"))])

    def test_form_depth(self):
        def chain(levels):
            inner = [form(b"/X Do", b"/Resources<</XObject<</X %d 0 R>>>>" % (7 + i)) for i in range(levels - 1)]
            last = form(show(b"DEEP"), b"/Resources<</Font<</F1 3 0 R>>>>")
            return pdf(b"/X Do", resources=self.X, extra=[*inner, last])

        self.assertEqual(read_pdf(chain(40)).pages, ("DEEP",))
        self.refused(chain(41), "too_complex")

    def test_form_that_was_seen_before_is_drawn_deeper(self):
        """Object 6 is the head of 30 levels: first drawn by the page, then from 10 levels down."""
        def chain(first, levels, after):
            return [form(b"/X Do", b"/Resources<</XObject<</X %d 0 R>>>>" % (
                first + i + 1 if i < levels - 1 else after)) for i in range(levels)]

        text = form(show(b"DEEP"), b"/Resources<</Font<</F1 3 0 R>>>>")
        for more, good in ((10, True), (11, False)):
            with self.subTest(more):
                data = pdf(b"/X Do 1 0 0 1 0 -99 cm /Y Do", resources=b"/XObject<</X 6 0 R/Y 36 0 R>>",
                           extra=[*chain(6, 29, 35), text, *chain(36, more, 6)])
                if good:
                    self.assertEqual(read_pdf(data).pages[0].count("DEEP"), 2)
                else:
                    self.refused(data, "too_complex")

    def test_name_that_qtpdf_cuts(self):
        """What counts is the length as written, on the page and in the resources."""
        for start in (b"n", b"#6e"):
            for size in (254, 255):
                name = start + b"n" * (size - len(start))
                plain = name.replace(b"#6e", b"n")
                for drawn, named in ((name, plain), (plain, name)):
                    with self.subTest((size, drawn[:3], named[:3])):
                        data = self.with_form(b"/" + drawn + b" Do", b"/XObject<</" + named + b" 6 0 R>>")
                        if size == 254:
                            self.assertEqual(read_pdf(data).pages, ("DEEP",))
                        else:
                            self.refused(data)
        self.refused(pdf(b"1" * 255 + b" w " + show(b"One")))

    def test_inline_image_of_another_length(self):
        for head, size in ((b"/W 9 /H 9", 1), (b"/W 60 /H 1", 1), (b"/W 9 /H 1", 9), (b"/W 1 /H 1", 2),
                           (b"/W 1 /H 1 /BPC 8 /CS /RGB", 1), (b"/W 1 /H 1 /BPC 8 /CS /G", 3),
                           (b"/Width 1 /Height 1 /BitsPerComponent 16 /ColorSpace /DeviceCMYK", 4)):
            with self.subTest(head):
                self.refused(self.with_form(b"BI " + head + b" ID " + b"x" * size + b" EI /X Do " + show(b"One")
                                            + b" " * 99))

    def test_inline_image_of_the_right_length(self):
        for head, size in ((b"/W 1 /H 1", 1), (b"/W 9 /H 2 /IM true", 4), (b"/W 9 /H 1 /BPC 8", 2),
                           (b"/W 1 /H 1 /BPC 8 /CS /RGB", 3), (b"/W 3 /H 1 /BPC 4 /CS /G", 2),
                           (b"/Width 1 /Height 1 /BitsPerComponent 8 /ColorSpace /DeviceCMYK", 4)):
            with self.subTest(head):
                data = self.with_form(b"BI " + head + b" ID " + b"x" * size + b" EI /X Do")
                self.assertEqual(read_pdf(data).pages, ("DEEP",))

    def filtered(self, filters, data, head=b"/W 1 /H 1"):
        return self.with_form(show(b"One") + b" BI " + head + b" /F " + filters + b" ID " + data + b"EI /X Do")

    def test_filtered_inline_image_page_read(self):
        packed = zlib.compress(b"x")
        hidden = zlib.compress(b" EI (NO) Tj " * 3, 0)  # stored, so the data has an EI of its own
        self.assertIn(b" EI (NO) Tj ", hidden)
        long = zlib.compress(b"".join(hashlib.sha256(b"%d" % i).digest() for i in range(99)))
        self.assertGreater(len(long), 3 * pdf_read._FEED)
        for name, filters, data in (
            ("flate", b"/Fl", packed + b" "), ("long name", b"/FlateDecode", packed + b"\n"),
            ("no blank", b"/Fl", packed), ("nothing", b"/Fl", zlib.compress(b"") + b" "),
            ("EI in the data", b"/Fl", hidden + b" "), ("many pieces", b"/Fl", long + b" "),
            ("list", b"[/Fl]", packed + b" "), ("two", b"[/A85 /Fl]", base64.a85encode(packed) + b"~> "),
            ("two, flate first", b"[/Fl /AHx]", zlib.compress(b"00>") + b" "),
            ("hex", b"/AHx", b"0 0\r\n> "), ("hex long name", b"/ASCIIHexDecode", b"fF0> "),
            ("hex empty", b"/AHx", b"> "), ("85", b"/A85", b"z(EI~> "), ("85 long name", b"/ASCII85Decode", b"~> "),
        ):
            with self.subTest(name):
                self.assertEqual(read_pdf(self.filtered(filters, data)).pages[0].split(), ["One", "DEEP"])
        data = self.with_form(b"BI /Width 1 /Height 1 /Filter /Fl ID " + packed + b" EI /X Do")
        self.assertEqual(read_pdf(data).pages, ("DEEP",))

    def test_filtered_inline_image_that_is_not_checked(self):
        packed = zlib.compress(b"x")
        for name, filters, data in (
            ("other filter", b"/DCT", packed), ("LZW", b"/LZW", packed), ("no name", b"3", packed),
            ("empty list", b"[]", packed), ("list in a list", b"[[/Fl]]", packed), ("string", b"(Fl)", packed),
            ("not flate", b"/Fl", b"x "), ("no data", b"/Fl", b""),
            ("flate cut", b"/Fl", packed[:-6]), ("bad sum", b"/Fl", packed[:-1] + b"~"),
            ("more after flate", b"/Fl", packed + b" x "), ("hex letter", b"/AHx", b"0g> "),
            ("hex no end", b"/AHx", b"00 "), ("85 letter", b"/A85", b"v~> "), ("85 no end", b"/A85", b"zz> "),
            ("parameters", b"/Fl /DP <</Predictor 1>>", packed),
        ):
            with self.subTest(name):
                self.refused(self.filtered(filters, data))
        self.refused(pdf(b"BI /W 1 /H 1 /F /Fl ID " + packed[:4]))

    def test_filtered_inline_image_of_too_large_a_size(self):
        """QtPdf loses the place in the data of an image whose declared size is over 4 GB."""
        stored = zlib.compress(b" EI (NO) Tj ", 0) + b" "
        self.refused(self.filtered(b"/Fl", stored, b"/W 60000 /H 60000 /BPC 8 /CS /RGB"), "too_complex")

    def test_filtered_inline_image_that_unpacks_to_too_much(self):
        data = self.filtered(b"/Fl", zlib.compress(b"x" * 90_000) + b" ")
        self.assertIsInstance(read_pdf(data), PdfText)
        with mock.patch.object(pdf_read, "MAX_DECODED", 50_000):
            self.refused(data, "too_complex")

    def test_graphics_state_font_text_reported(self):
        """QtPdf does not use the font of a graphics state, so the text can be missing or another one."""
        def page(content, state=b"/Font[3 0 R 12]", extra=(form(show(b"DEEP")),)):
            return pdf(show(b"Name:") + b" " + content, extra=extra,
                       resources=self.X + b"/ExtGState<</G<<" + state + b">>/N<</LW 1>>>>")

        text = b" BT 72 600 Td (Salih) Tj ET"
        own = b"/Resources<</ExtGState<</G<</Font[3 0 R 9]>>/N<</LW 1>>>>>>"
        for name, data in (
            ("page", page(b"/G gs" + text)), ("array", page(b"/G gs BT [(Salih)] TJ ET")),
            ("another state after it", page(b"/G gs /N gs" + text)), ("form after it", page(b"/G gs /X Do")),
            ("in a form", page(b"/X Do", b"/LW 1", (form(b"/G gs" + text, own),))),
            ("state of the page in a form", page(b"/X Do", extra=(form(b"/G gs" + text, b"/Resources<<>>"),))),
            ("in a pattern", self.tiled(b"/G gs" + text, entries=own)),
        ):
            with self.subTest(name):
                self.refused(data)
        for name, data in (
            ("no text after it", page(b"/G gs 0 0 9 9 re f")), ("another state", page(b"/N gs")),
            ("no font in it", page(b"/G gs", b"/Font 3")), ("not there", page(b"/Q gs")),
            ("form without text", page(b"/G gs /X Do", extra=(form(b"0 0 9 9 re f"),))),
            ("pattern without text", self.tiled(b"/G gs 0 0 9 9 re f", entries=own)),
            ("pattern with another state", self.tiled(b"/N gs" + text, entries=b"/Resources<</ExtGState<</N<</LW 1>>>>>>")),
        ):
            with self.subTest(name):
                self.assertEqual(read_pdf(data).pages, ("Name:",))
        self.assertEqual(read_pdf(page(b"/G gs" + text, b"/Font 3")).pages[0].split(), ["Name:", "Salih"])
        self.assertEqual(read_pdf(page(b"/N gs" + show(b"B").replace(b"700", b"600"))).pages[0].split(), ["Name:", "B"])

    def test_draw_word_in_comment_not_counted(self):
        """The image has a filter that is not checked, which is refused as soon as the pattern can show text."""
        image = b"BI /W 1 /H 1 /F /DCT ID x% EI "
        shows = b"BT /F1 9 Tf (Salih) Tj ET "
        for name, content in (
            ("comment", b"% /X Do BT /F1 9 Tf (a) Tj\n" + image), ("comment at the end", b"q % Tf Tj Do\r" + image),
            ("name", b"/Do /Tf /Tj " + image),
        ):
            with self.subTest(name):
                self.assertEqual(read_pdf(self.tiled(content)), PdfText(1, ("Name:",), ()))
        for name, content in (
            ("after a comment", b"% Do\n" + shows + image), ("after a carriage return", b"% Do\r" + shows + image),
            ("after a string with a sign", b"/F1 9 Tf (%) Tj " + image),
            ("after a sign in an image", image + shows), ("form", b"% Tf\n" + image + b"/X Do"),
        ):
            with self.subTest(name):
                self.refused(self.tiled(content))
        self.refused(self.tiled(b"(% " + shows + image), "broken")  # a string that is not closed
        self.refused(self.tiled(b"/X Do " + image), "broken")  # a form that is not there

    def test_inline_image_with_entries_that_are_not_checked(self):
        for head in (b"/F /AHx", b"/Filter /Fl", b"/W 1", b"/Width 1", b"/L 1", b"/CS /I /BPC 8", b"/CS /G",
                     b"/CS /G /BPC 3", b"/CS [/I /RGB 1 (abcdef)] /BPC 8", b"/CS /G /BPC 8 /IM true"):
            with self.subTest(head):
                self.refused(self.with_form(b"BI /W 1 /H 1 " + head + b" ID x EI /X Do"))
        self.refused(self.with_form(b"BI /W 1 /H 1 XX x EI /X Do"))
        self.refused(self.with_form(b"BI /W 9 /H 99 ID x EI /X Do"), "broken")
        for head in (b"/W 1", b"/W 0 /H 1", b"/W 1 /H -1", b"/W (1) /H 1"):
            with self.subTest(head):
                self.refused(self.with_form(b"BI " + head + b" ID x EI /X Do"), "broken")
        named = self.X + b"/ColorSpace<</DeviceGray[/CalGray<<>>]>>"
        self.refused(self.with_form(b"BI /W 1 /H 1 /BPC 8 /CS /G ID x EI /X Do", named))

    def test_bytes_that_end_a_word_only_for_qtpdf(self):
        self.assertEqual(read_pdf(self.with_form(b"/X\x00Do")).pages, ("DEEP",))
        for byte in (b"\x80", b"\xff"):
            for content in (b"/X Do" + byte, b"/X" + byte + b"Do", b"/X" + byte + b" Do", byte + b"/X Do", b"q" + byte + b"/X Do"):
                with self.subTest(content):
                    self.refused(self.with_form(content))

    def test_hexadecimal_string_ends_where_qtpdf_ends_it(self):
        after = b" Tj ET /X Do BT /F1 9 Tf 9 9 Td (B) Tj ET"
        read = read_pdf(self.with_form(b"BT /F1 9 Tf 9 700 Td <4\n1\x00>" + after))
        self.assertEqual(read.pages[0].split(), ["A", "DEEP", "B"])
        self.refused(self.with_form(b"BT /F1 9 Tf 9 700 Td <41<(>" + after))

    def test_form_that_uses_the_resources_of_each_page(self):
        name = b"/XObject<</X 8 0 R>>"
        data = pdf(b"/X Do", b"/X Do", resources=name, extra=[form(show(b"DEEP"))])
        self.assertEqual(read_pdf(data).pages, ("DEEP", "DEEP"))

    def test_same_form_on_pages_with_other_resources(self):
        """What a form finds on one page says nothing about the next, whichever page comes first."""
        font = b"/Resources<</Font<</F1 3 0 R>>>>"
        said = b"BT /F1 9 Tf 72 700 Td (DEEP) Tj ET"
        cmap = stream(b"1 beginbfchar <44> <" + b"0042" * 200 + b"> endbfchar")
        grows = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 9 0 R>>"
        glyphs = b"<</Type/Font/Subtype/Type3/FontBBox[0 0 9 9]/FontMatrix[1 0 0 1 0 0]/FirstChar 97/LastChar 97" \
                 b"/Widths[9]/Encoding<</Differences[97/a]>>/CharProcs<</a 10 0 R>>>>"
        tile = stream(b"/Y Do", b"/PatternType 1/PaintType 1/TilingType 1/BBox[0 0 9 9]/XStep 9/YStep 9")
        # name: the form, what one page has, what the other has, the reason to refuse it, objects from 9 on
        for name, drawn, good, bad, reason, extra in (
            ("Tf", form(said, b"/Resources<<>>"), b"/Font<</F1 3 0 R>>", b"/Font<</F1 10 0 R>>", "too_complex",
             (cmap, grows)),
            ("gs", form(b"/G gs " + said, font), b"/ExtGState<</G<</LW 1>>>>", b"/ExtGState<</G<</Font[3 0 R 9]>>>>",
             "unsupported", ()),
            ("BI", form(b"BI /W 1 /H 1 /BPC 8 /CS /G ID x EI " + said, font), b"",
             b"/ColorSpace<</DeviceGray[/CalGray<<>>]>>", "unsupported", ()),
            ("Do", form(b"/Y Do " + said, font), b"/XObject<</X 8 0 R/Y 9 0 R>>", b"/XObject<</X 8 0 R/Y 10 0 R>>",
             "unsupported", (form(b"q Q"), form(b"[[]]"))),
            ("Do in a form", form(b"/Z Do " + said, b"/Resources<</Font<</F1 3 0 R>>/XObject<</Z 9 0 R>>>>"),
             b"/ExtGState<</G<</LW 1>>>>", b"/ExtGState<</G<</Font[3 0 R 9]>>>>", "unsupported",
             (form(b"/G gs " + said, font),)),
            ("ActualText", form(b"/Span /P BDC " + said + b" EMC", font), b"",
             b"/Properties<</P<</ActualText(" + b"z" * 900 + b")>>>>", "too_complex", ()),
            ("drawn glyph", form(said, b"/Resources<</Font<</F1 3 0 R/F2 9 0 R>>>>"),
             b"/XObject<</X 8 0 R/Y 11 0 R>>", b"/XObject<</X 8 0 R/Y 12 0 R>>", "too_complex",
             (glyphs, stream(b"9 0 d0 /Y Do"), form(b"q Q"), form(b"q " * 5000))),
            ("pattern", form(said, b"/Resources<</Font<</F1 3 0 R>>/Pattern<</Q 9 0 R>>>>"),
             b"/XObject<</X 8 0 R/Y 10 0 R>>", b"/XObject<</X 8 0 R/Y 11 0 R>>", "unsupported",
             (tile, form(b"q Q"), form(said, font))),
        ):
            def pages(*each):
                each = [one if b"/XObject" in one else one + b"/XObject<</X 8 0 R>>" for one in each]
                each = [one if b"/Font<</F1" in one else one + b"/Font<</F1 3 0 R>>" for one in each]
                objects = [b"<<" + one + b">>" for one in each]
                first = 9 + len(extra)
                data = pdf(b"/X Do", b"/X Do", resources=b"/R", extra=[drawn, *extra, *objects])
                for i in range(2):  # the resources of page i are an object of their own; lengths stay as they are
                    old = b"/Resources<</Font<</F1 3 0 R>>/R>>"
                    data = data.replace(old, (b"/Resources %d 0 R" % (first + i)).ljust(len(old)), 1)
                return data

            with mock.patch.object(pdf_read, "MAX_PAGE_CHARS", 800), mock.patch.object(pdf_read, "MAX_PAGE_WORK", 5000):
                with self.subTest(name):
                    self.assertEqual(read_pdf(pages(good, good)).pages, ("DEEP", "DEEP"))
                    for order in ((good, bad), (bad, good), (bad, bad)):
                        self.refused(pages(*order), reason)

    def test_form_with_the_resources_object_of_one_page(self):
        """The page whose resources the form has as its own says nothing about a page with others."""
        said = b"BT /F1 12 Tf 72 600 Td (Total 12) Tj ET"
        state = b"/ExtGState<</G<</Font[3 0 R 0]>>>>"
        for name, content, more, reason in (
            ("gs", b"/G gs " + said, state, "unsupported"), ("gs in a form", b"/Z Do", state, "unsupported"),
            ("BI", b"BI /W 1 /H 1 /BPC 8 /CS /G ID x EI " + said, b"/ColorSpace<</DeviceGray[/CalGray<<>>]>>", "unsupported"),
            ("ActualText", b"/Span /P BDC " + said + b" EMC",
             b"/Properties<</P<</ActualText(" + b"z" * 900 + b")>>>>", "too_complex"),
        ):
            def pages(*numbers):  # 9: the resources of the form too, 10: with more in them
                own = b"/Font<</F1 3 0 R>>/XObject<</X 8 0 R/Z 11 0 R>>"
                data = pdf(b"/X Do", b"/X Do", resources=b"/R", extra=[
                    form(content, b"/Resources 9 0 R"), b"<<" + own + b">>", b"<<" + own + more + b">>",
                    form(b"/G gs " + said, b"/Resources 9 0 R")])
                old = b"/Resources<</Font<</F1 3 0 R>>/R>>"
                for number in numbers:
                    data = data.replace(old, (b"/Resources %d 0 R" % number).ljust(len(old)), 1)
                return data

            with self.subTest(name), mock.patch.object(pdf_read, "MAX_PAGE_CHARS", 800):
                self.assertEqual(read_pdf(pages(9, 9)).pages, ("Total 12", "Total 12"))
                for order in ((9, 10), (10, 9), (10, 10)):
                    self.refused(pages(*order), reason)

    def test_form_without_resources_uses_those_of_the_form_that_draws_it(self):
        """On one page the same form is fine where the page draws it, and not where another form does."""
        def page(content, state):
            return pdf(content, resources=b"/XObject<</X 6 0 R/Z 7 0 R>>", extra=[
                form(b"/G gs BT /F1 12 Tf 72 600 Td (Total 12) Tj ET"),
                form(b"/X Do", b"/Resources<</Font<</F1 3 0 R>>/XObject<</X 6 0 R>>/ExtGState<</G<<" + state + b">>>>>>")])

        for content in (b"/X Do", b"/Z Do", b"/X Do /Z Do", b"/Z Do /X Do"):
            with self.subTest(content):
                self.assertIsInstance(read_pdf(page(content, b"/LW 1")), PdfText)
                if b"Z" in content:
                    self.refused(page(content, b"/Font[3 0 R 0]"), "unsupported")
                else:
                    self.assertEqual(read_pdf(page(content, b"/Font[3 0 R 0]")).pages, ("Total 12",))

    def test_resource_that_is_not_a_dictionary(self):
        """QtPdf takes the dictionary of a stream where the format wants a plain one."""
        font = b"/Font<</F1 3 0 R>>"
        said = b" " + show(b"One")
        glyph = b"/Type/Font/Subtype/Type3/FontBBox[0 0 9 9]/FontMatrix[1 0 0 1 0 0]/FirstChar 97/LastChar 97" \
                b"/Widths[9]/Encoding<</Differences[97/a]>>"
        tile = b"/PatternType 1/PaintType 1/TilingType 1/BBox[0 0 9 9]/XStep 9/YStep 9"
        image = b"BI /W 1 /H 1 /BPC 8 /CS /G ID x EI"
        # name: the content, the resources with object 6 in them, what object 6 holds, object 7
        for name, content, resources, held, *extra in (
            ("graphics states", b"/G gs" + said, font + b"/ExtGState 6 0 R", b"/G<</LW 1>>"),
            ("state", b"/G gs" + said, font + b"/ExtGState<</G 6 0 R>>", b"/LW 1"),
            ("state without a name", b"gs" + said, font + b"/ExtGState<</G 6 0 R>>", b"/LW 1"),
            ("property lists", b"/Span /P BDC" + said + b" EMC", font + b"/Properties 6 0 R", b"/P<</MCID 1>>"),
            ("property list", b"/Span /P BDC" + said + b" EMC", font + b"/Properties<</P 6 0 R>>", b"/MCID 1"),
            ("forms", b"/X Do", font + b"/XObject 6 0 R", b"/X 7 0 R", form(show(b"One"))),
            ("fonts", said, b"/Font 6 0 R", b"/F1 3 0 R"),
            ("font", said, b"/Font<</F1 6 0 R>>", b"/Type/Font/Subtype/Type1/BaseFont/Helvetica"),
            ("colours", image + said, font + b"/ColorSpace 6 0 R", b"/Q[/CalGray<<>>]"),
            ("patterns", said, font + b"/Pattern 6 0 R", b"/P 7 0 R", stream(b"q Q", tile)),
            ("of the page", said, None, font),
            ("of a form", b"/X Do", b"/XObject<</X 7 0 R>>", font, form(show(b"One"), b"/Resources 6 0 R")),
            ("of a pattern", said, font + b"/Pattern<</P 7 0 R>>", font, stream(b"q Q", tile + b"/Resources 6 0 R")),
            ("of a drawn font", said, b"/Font<</F1 3 0 R/F2 7 0 R>>", font,
             b"<<" + glyph + b"/CharProcs<</a 8 0 R>>/Resources 6 0 R>>", stream(b"9 0 d0")),
            ("drawn glyphs", said, b"/Font<</F1 3 0 R/F2 7 0 R>>", b"/a 8 0 R",
             b"<<" + glyph + b"/CharProcs 6 0 R>>", stream(b"9 0 d0")),
        ):
            def page(value):
                new = b"/Resources 6 0 R" if resources is None else b"/Resources<<" + resources + b">>"
                return pdf(content, swap=(b"/Resources<<" + font + b">>", new), extra=[value, *extra])

            with self.subTest(name):
                self.assertEqual(read_pdf(page(b"<<" + held + b">>")).pages, ("One",))
                for value in (stream(b"", held), b"[<<" + held + b">>]", b"3"):
                    self.refused(page(value), "broken")

    def test_font_of_a_state_that_is_a_stream(self):
        for states in (b"/ExtGState 6 0 R", b"/ExtGState<</G 7 0 R>>"):
            with self.subTest(states):
                self.refused(pdf(show(b"Name:") + b" BT /F1 12 Tf /G gs 72 600 Td (Total 12) Tj ET", resources=states, extra=[
                    stream(b"", b"/G<</Font[3 0 R 0]>>"), stream(b"", b"/Font[3 0 R 0]")]), "broken")

    def test_state_without_a_name_after_a_clear_name(self):
        """A name belongs to the next operator only: a later gs without one can mean any state."""
        states = b"/ExtGState<</N<</LW 1>>/G<</Font[3 0 R 12]>>>>"
        self.assertEqual(read_pdf(pdf(b"/N gs " + show(b"One"), resources=states)).pages, ("One",))
        for between in (b"gs ", b"q gs ", b"1 w gs "):
            with self.subTest(between):
                self.refused(pdf(b"/N gs " + between + show(b"One"), resources=states))
        self.refused(pdf(b"/N q gs " + show(b"One"), resources=states))

    def test_comment_between_a_state_and_its_operator(self):
        states = b"/ExtGState<</N<</LW 1>>/G<</Font[3 0 R 12]>>>>"
        for start in (b"/G % c\n gs ", b"/N q % c\n gs ", b"/N % c\n q gs ", b"/N % c\n gs % c\n gs ", b"% /N\n gs "):
            with self.subTest(start):
                self.refused(pdf(start + show(b"One"), resources=states))
        for start in (b"/N % c\n gs ", b"/N% c\r%/G\n gs "):
            with self.subTest(start):
                self.assertEqual(read_pdf(pdf(start + show(b"One"), resources=states)).pages, ("One",))

    def test_state_of_a_form_with_the_name_of_a_state_of_the_page(self):
        """The state of the form is the one that is meant; the page's counts only when the form has none."""
        def data(own, content=b"/G gs "):
            return pdf(b"/X Do", resources=self.X + b"/ExtGState<</G<</Font[3 0 R 12]>>>>", extra=[
                form(content + show(b"DEEP"), b"/Resources<</Font<</F1 3 0 R>>/ExtGState<<" + own + b">>>>"),
                b"null"])

        for own in (b"", b"/N<</LW 1>>", b"/G null", b"/G 7 0 R", b"/G<</Font[3 0 R 9]>>"):
            with self.subTest(own):
                self.refused(data(own))
        self.refused(data(b"/G<</LW 1>>", b"gs "))  # without a name it can be any of them
        self.assertEqual(read_pdf(data(b"/G<</LW 1>>")).pages, ("DEEP",))

    def test_many_fonts_with_drawn_glyphs(self):
        """A glyph is not a form: fonts next to each other do not make the page deep."""
        glyphs = b"<</Type/Font/Subtype/Type3/FontBBox[0 0 9 9]/FontMatrix[1 0 0 1 0 0]/FirstChar 97/LastChar 97" \
                 b"/Widths[9]/Encoding<</Differences[97/a]>>/CharProcs<</a 6 0 R>>>>"
        names = b"".join(b"/G%d %d 0 R" % (i, 7 + i) for i in range(60))
        data = pdf(show(b"One"), swap=(b"/F1 3 0 R", b"/F1 3 0 R" + names),
                   extra=[stream(b"9 0 d0 0 0 9 9 re f")] + [glyphs] * 60)
        self.assertEqual(read_pdf(data), PdfText(1, ("One",), ()))

    def left_out(self, *entries, extra=(), array=b"/Annots[%s]"):
        data = pdf(show(b"Name:"), extra=extra, swap=(b"/Contents 5 0 R", b"/Contents 5 0 R" + array % b"".join(entries)))
        read = read_pdf(data)
        self.assertEqual(read, PdfText(1, ("Name:",), (), getattr(read, "left_out", None)))
        return read.left_out

    def test_annotation_that_can_show_text_is_reported(self):
        shown = form(show(b"Salih"), b"/Resources<</Font<</F1 3 0 R>>>>")
        for name, entry in (
            ("free text", b"<</Subtype/FreeText/Rect[9 9 99 99]/Contents(Salih)/AP<</N 6 0 R>>>>"),
            ("free text without a look", b"<</Subtype/FreeText>>"),
            ("stamp", b"<</Subtype/Stamp/Rect[9 9 99 99]/AP<</N 6 0 R>>>>"),
            ("stamp without a look", b"<</Subtype/Stamp>>"),
            ("comment", b"<</Subtype/Text/Contents(Salih)>>"),
            ("note on marked text", b"<</Subtype/Highlight/Contents<FEFF0053>>>"),
            ("look alone", b"<</Subtype/Square/Contents()/AP<</N 6 0 R>>>>"),
            ("unknown kind", b"<</Subtype/New/Contents(Salih)>>"),
            ("button with a caption", b"<</Subtype/Widget/FT/Btn/AP<</N 6 0 R>>>>"),
            ("caption alone", b"<</Subtype/Widget/FT/Btn/MK<</CA(Submit order)>>>>"),
            ("own object", b"7 0 R"),
        ):
            with self.subTest(name):
                self.assertEqual(self.left_out(entry, extra=[shown, b"<</Subtype/FreeText>>"]), ("annotation",))

    def test_annotation_without_text_is_not_reported(self):
        for name, entry in (
            ("link", b"<</Subtype/Link/Contents(Salih)/A<</S/URI/URI(http://a.example)>>>>"),
            ("popup", b"<</Subtype/Popup/Contents(Salih)/AP<</N 6 0 R>>>>"),
            ("mark without a note", b"<</Subtype/Highlight/Contents()>>"),
            ("empty note with its mark", b"<</Subtype/Highlight/Contents(\xfe\xff)/AP<<>>>>"),
            ("field without a value", b"<</Subtype/Widget/FT/Tx/V()>>"),
            ("button without a caption", b"<</Subtype/Widget/FT/Btn/MK<</BC[0]/CA()>>>>"),
            ("field with null", b"<</Subtype/Widget/FT/Tx/V null>>"),
            ("no entries", b""),
        ):
            with self.subTest(name):
                self.assertEqual(self.left_out(entry, extra=[form(b"")]), ())
        self.assertEqual(self.left_out(b"", array=b"/Annots null%s"), ())

    def test_empty_note_or_field_written_as_a_byte_order_mark_is_not_reported(self):
        places = ((b"<</Subtype/Widget/FT/Tx/V%s>>", "form_field"), (b"<</Subtype/Highlight/Contents%s>>", "annotation"),
                  (b"<</Subtype/Widget/FT/Btn/MK<</CA%s>>>>", "annotation"))
        for entry, kind in places:
            for value in (b"(FEFF)", b"<FEFF0053>", b"<FFFE>", b"<FEFF0>", b"<FE>", rb"(\376\377S)", b"<46454646>"):
                with self.subTest(entry=entry, value=value):
                    self.assertEqual(self.left_out(entry % value), (kind,))
            for value in (b"<EFBBBF53>", b"<EFBB>", b"(EFBBBF)", b"(\xef\xbb\xbfS)", rb"(\357\273\277\0)"):
                with self.subTest(entry=entry, value=value):
                    self.assertEqual(self.left_out(entry % value), (kind,))
            for value in (b"<EFBBBF>", b"<efbbbf>", b"<EF BB\nBF >", rb"(\357\273\277)", b"(\xef\xbb\\277)"):
                with self.subTest(entry=entry, value=value):
                    self.assertEqual(self.left_out(entry % value), ())
            for value in (b"<FEFF>", b"<feff>", b"<FE\nFF >", b"< >", b"<>", rb"(\376\377)"):
                with self.subTest(entry=entry, value=value):
                    self.assertEqual(self.left_out(entry % value), ())

    def test_empty_string_is_told_by_what_its_escapes_stand_for(self):
        for value, empty in (
            (b"(\\376\xff)", True), (b"(\xfe\\377)", True), (b"(\\\xfe\\\xff)", True), (rb"(\776\777)", True),
            (b"(\\\n)", True), (b"(\\\r\n\\376\\\r\xff\\\n)", True), (b"(\\376\xffS)", False), (rb"(\3767)", False),
            (rb"(\0)", False), (rb"(\\)", False), (rb"(\n)", False), (rb"(\377\376S)", False), (rb"(\\376\\377)", False),
        ):
            with self.subTest(value):
                for entry, kind in ((b"/Widget/V", "form_field"), (b"/Highlight/Contents", "annotation")):
                    self.assertEqual(self.left_out(b"<</Subtype" + entry + value + b">>"), () if empty else (kind,))
        for text, most in ((b"\\101" * 9000, 20), (b"\\\n" * 9000, 9020)):  # it stops at the first letter
            file = pdf_read._File(b"")
            file.annotations([({b"Annots": [{b"Subtype": pdf_read._Name(b"Text"), b"Contents": text}]}, {})])
            self.assertTrue(most - 20 < file.steps <= most, file.steps)

    def test_choice_field_without_a_selection_shows_no_label(self):
        for value, kinds in ((b"[]", ()), (b"[ %c\n]", ()), (b"<<>>", ()), (b"6 0 R", ()), (b"[]/I[]", ()),
                             (b"[]/I[0]", ("form_field",)), (b"null/I[0]", ("form_field",)), (b"()", ("form_field",)), (b"7 0 R", ("form_field",)), (b"[()]", ("form_field",))):
            with self.subTest(value):
                entry = b"<</Subtype/Widget/FT/Ch/V " + value + b"/Opt[[()(Name)]]>>"
                self.assertEqual(self.left_out(entry, extra=[b"[]", b"()"]), kinds)

    def test_name_is_not_empty_because_it_is_spelled_like_an_empty_string(self):
        for name, kinds in ((b"/#FE#FF", ("form_field",)), (b"/#5C376#5C377", ("form_field",)),
                            (rb"/\376\377", ("form_field",)), (b"/Off", ("form_field",)), (b"/", ())):
            with self.subTest(name):
                self.assertEqual(self.left_out(b"<</Subtype/Widget/FT/Btn/V" + name + b">>"), kinds)

    def test_choice_field_with_an_empty_value_is_judged_by_its_label(self):
        extra = [b"<</FT/Ch/Opt 7 0 R>>", b"[8 0 R]", b"[<FEFF>(Salih)]", b"<</V()/Parent 6 0 R>>"]
        for value in (b"()", b"<FEFF>", rb"(\376\377)", b"< >"):
            for options, kinds in (
                (b"[[()(Salih)]]", ("form_field",)), (b"[(a)[(b)(B)][<FEFF>(Salih)]]", ("form_field",)),
                (rb"[[(\376\377)<53>]]", ("form_field",)), (b"7 0 R", ("form_field",)),
                (b"[[(a)(Salih)]]", ()), (b"[[()()]]", ()), (b"[[()<FEFF>]]", ()), (b"[()(a)]", ()), (b"[[()]]", ()),
                (b"[]", ()), (b"null", ()),
            ):
                with self.subTest(value=value, options=options):
                    entry = b"<</Subtype/Widget/FT/Ch/V" + value + b"/Opt " + options + b">>"
                    self.assertEqual(self.left_out(entry, extra=extra), kinds)
        self.assertEqual(self.left_out(b"<</Subtype/Widget/Parent 9 0 R>>", extra=extra), ("form_field",))
        self.assertEqual(self.left_out(b"<</Subtype/Widget/FT/Ch/Opt 7 0 R>>", extra=extra), ())
        with mock.patch.object(pdf_read, "MAX_STEPS", 1000):  # the options count as work
            for count in (100, 300):
                file = pdf_read._File(b"")
                field = {b"Subtype": pdf_read._Name(b"Widget"), b"V": b"", b"Opt": [[b"a", b"b"]] * count}
                if count == 100:
                    file.annotations([({b"Annots": [field]}, {})])
                    self.assertEqual(file.left_out, set())
                    continue
                with self.assertRaises(pdf_read._Stop) as caught:
                    file.annotations([({b"Annots": [field]}, {})])
                self.assertEqual(caught.exception.reason, "too_complex")

    def test_value_of_a_form_field_is_reported(self):
        for name, entry in (
            ("text", b"<</Subtype/Widget/FT/Tx/V(Salih)>>"),
            ("text and look", b"<</Subtype/Widget/FT/Tx/V(Salih)/AP<</N 6 0 R>>>>"),
            ("name", b"<</Subtype/Widget/FT/Btn/V/Yes>>"),
            ("list", b"<</Subtype/Widget/FT/Ch/V[(a)(b)]>>"),
            ("stream", b"<</Subtype/Widget/FT/Tx/V 6 0 R>>"),
            ("value of the parent", b"<</Subtype/Widget/Parent 7 0 R>>"),
            ("value two levels up", b"<</Subtype/Widget/Parent 8 0 R>>"),
        ):
            with self.subTest(name):
                extra = [form(b""), b"<</FT/Tx/V(Salih)>>", b"<</Parent 7 0 R>>"]
                self.assertEqual(self.left_out(entry, extra=extra), ("form_field",))

    def test_both_kinds_are_reported_once_and_in_order(self):
        field, note = b"<</Subtype/Widget/V(a)>>", b"<</Subtype/FreeText>>"
        self.assertEqual(self.left_out(field, note, field, note), ("annotation", "form_field"))
        two = pdf(show(b"One"), show(b"Two"), swap=(b"/Contents 7 0 R", b"/Contents 7 0 R/Annots[" + field + b"]"))
        self.assertEqual(read_pdf(two), PdfText(2, ("One", "Two"), (), ("form_field",)))

    def test_annotation_that_cannot_be_read_is_reported(self):
        for name, entry in (
            ("missing object", b"99 0 R"), ("damaged object", b"6 0 R"), ("null", b"null"), ("number", b"9"),
            ("no kind", b"<</Contents(Salih)>>"), ("kind is no name", b"<</Subtype(Link)>>"),
            ("note is missing", b"<</Subtype/Highlight/Contents 99 0 R>>"),
            ("parent is missing", b"<</Subtype/Widget/Parent 99 0 R>>"),
            ("caption is missing", b"<</Subtype/Widget/MK 99 0 R>>"),
            ("parent in a ring", b"<</Subtype/Widget/Parent 7 0 R>>"),
        ):
            with self.subTest(name):
                self.assertEqual(self.left_out(entry, extra=[b"<</Subtype", b"<</Parent 7 0 R>>"]), ("annotation",))
        for array in (b"/Annots 99 0 R%s", b"/Annots 6 0 R%s", b"/Annots<<>>%s", b"/Annots(a)%s"):
            with self.subTest(array):
                self.assertEqual(self.left_out(array=array, extra=[b"<</Subtype"]), ("annotation",))
        self.assertEqual(self.left_out(array=b"/Annots 6 0 R%s", extra=[b"[<</Subtype/Link>>]"]), ())

    def test_annotations_over_a_limit_refuse_the_file(self):
        """A used up limit ends the whole read: a loop that went on would do the same work for each entry."""
        def noted(array, *extra):
            return pdf(show(b"Name:"), extra=extra, swap=(b"/Contents 5 0 R", b"/Contents 5 0 R/Annots" + array))
        deep = b"[" * 70 + b"]" * 70
        self.refused(noted(b" 6 0 R", deep), "too_complex")
        self.refused(noted(b"[6 0 R]", b"<</Subtype/Link/A" + deep + b">>"), "too_complex")
        with mock.patch.object(pdf_read, "MAX_STEPS", 1000):
            for array in (b" 6 0 R", b"[6 0 R]"):  # the array itself, and one entry of it
                with self.subTest(array):
                    self.refused(noted(array, b"[" + b"9 " * 300 + b"]"), "too_complex")
            link = b"<</Subtype/Link>>"
            self.assertEqual(self.left_out(array=b"/Annots 6 0 R%s", extra=[b"[" + b"7 0 R " * 100 + b"]", link]), ())
            self.refused(noted(b" 6 0 R", b"[" + b"7 0 R " * 150 + b"]", link), "too_complex")
            self.refused(pdf(b"q Q " * 600), "too_complex")

    FAULTY = (  # 900,000 bytes come out of each of these, and then it is refused
        ("cut off", zlib.compress(bytes(900_000))[:-4], b""),
        ("wrong checksum", zlib.compress(bytes(900_000))[:-4] + b"abcd", b""),
        ("bytes after the end", zlib.compress(bytes(900_000)) + b"x", b""),
        ("many bytes after the end", zlib.compress(bytes(900_000)) + b" " * 5000 + b"x", b""),
        ("more than there is room for", zlib.compress(bytes(3_000_000)), b""),
        ("row of an unknown kind", zlib.compress(b"\1" * 900_000), b"/DecodeParms<</Predictor 12/Columns 9>>"),
        ("half a row", zlib.compress(bytes(900_000)), b"/DecodeParms<</Predictor 12/Columns 6>>"),
        ("unknown predictor", zlib.compress(bytes(900_000)), b"/DecodeParms<</Predictor 2>>"),
    )

    def test_failed_streams_together_stay_inside_the_decode_limit(self):
        """Counted in bytes that zlib gives out, not in time. Each annotation is in a broken object stream of its own."""
        for name, body, entries in self.FAULTY:
            for twice in (False, True):
                if twice and entries:
                    continue
                packed = zlib.compress(body) if twice else body
                filters = b"/Filter[/FlateDecode/FlateDecode]" if twice else b"/Filter/FlateDecode"
                pack = stream(packed, b"/Type/ObjStm/N 1/First 4" + filters + entries)
                CountedZlib.total = 0
                with self.subTest(name, twice=twice), mock.patch.object(pdf_read, "MAX_DECODED", 2_000_000), \
                        mock.patch.object(zlib, "decompressobj", CountedZlib):
                    self.refused(packed_notes(*[pack] * 20), "too_complex")
                    self.assertGreater(CountedZlib.total, 1_900_000)
                    self.assertLessEqual(CountedZlib.total, 2_000_000 + 16 * 1024)

    def test_what_an_inline_image_puts_out_before_a_fault_is_counted(self):
        whole = zlib.compress(bytes(900_000))
        for name, data in (("bad sum", whole[:-1] + b"~"), ("bad block", whole[:400] + b"\xff" * 99), ("cut", whole[:400])):
            for limit, reason in ((2_000_000, "unsupported"), (100_000, "too_complex")):
                CountedZlib.total = 0
                with self.subTest(name, limit=limit), mock.patch.object(pdf_read, "MAX_DECODED", limit), \
                        mock.patch.object(zlib, "decompressobj", CountedZlib):
                    self.refused(pdf(b"BI /W 1 /H 1 /F /Fl ID " + data), reason)
                    self.assertLessEqual(CountedZlib.total, limit + pdf_read._PIECE)
        file = pdf_read._File(b"")
        self.assertRaises(pdf_read._Stop, file.packed_end, whole[:-1] + b"~", 0, pdf_read._Name(b"Fl"), 1)
        self.assertGreaterEqual(file.decoded, 900_000)

    def test_what_an_inline_image_in_a_text_filter_expands_to_is_counted(self):
        for name, body, size, whole in (
            (b"A85", b"z" * 1000 + b"~>", 1, 4000), (b"A85", b"!!!!!\n" * 800 + b"~>", 1, 3200), (b"A85", b"z~>", 5000, 5000),
            (b"ASCII85Decode", b"z!!!!!" * 100 + b"~>", 1, 800), (b"AHx", b"41 " * 1000 + b">", 1, 1000),
        ):
            with self.subTest(name, body=body[:6], size=size):
                file = pdf_read._File(b"")
                self.assertEqual(file.packed_end(body, 0, pdf_read._Name(name), size), len(body))
                self.assertEqual((file.decoded, file.unpacked), (whole, whole))

    def test_end_mark_is_not_counted(self):
        for body, whole in ((b"!!!!!~>", 4), (b"~>", 0), (b"z~>", 4), (b"!!~>", 1), (b"!!!!! \n~>", 4)):
            with self.subTest(body=body):
                file = pdf_read._File(b"")
                self.assertEqual(file.packed_end(body, 0, pdf_read._Name(b"A85"), 0), len(body))
                self.assertEqual((file.decoded, file.unpacked), (whole, whole))

    def test_inline_image_is_charged_once(self):
        for wide, high in ((2000, 2000), (3000, 2000)):  # 12 and 18 million bytes, twice the second is over the limit
            size = wide * high * 3
            packed = zlib.compress(bytes(size))
            with self.subTest(size=size):
                self.assertLess(size, pdf_read.MAX_DECODED)
                image = b"BI /W %d /H %d /BPC 8 /CS /RGB /F /Fl ID " % (wide, high) + packed + b" EI "
                self.assertEqual(read_pdf(pdf(image + show(b"Name:"))).pages, ("Name:",))
                file = pdf_read._File(b"")
                self.assertEqual(file.packed_end(packed, 0, pdf_read._Name(b"Fl"), size), len(packed))
                self.assertEqual((file.decoded, file.unpacked), (size, size))
        # the larger of the two sizes: what comes out beyond the declared one is charged too
        for declared, out in ((100, 5000), (5000, 100), (0, 70_000)):
            with self.subTest(declared=declared, out=out):
                file = pdf_read._File(b"")
                file.packed_end(zlib.compress(bytes(out)), 0, pdf_read._Name(b"Fl"), declared)
                self.assertEqual((file.decoded, file.unpacked), (max(declared, out),) * 2)

    def test_damaged_inline_image_is_unsupported_also_with_little_left_to_unpack(self):
        with mock.patch.object(pdf_read, "MAX_DECODED", 100):
            self.refused(pdf(b"BI /W 1 /H 1 /F /Fl ID " + b"\xff" * 9), "unsupported")

    def test_failed_streams_within_the_decode_limit_do_not_refuse_the_file(self):
        for name, body, entries in self.FAULTY:
            if len(zlib.decompressobj().decompress(body[:-8])) > 1_000_000:
                continue
            pack = stream(body, b"/Type/ObjStm/N 1/First 4/Filter/FlateDecode" + entries)
            with self.subTest(name), mock.patch.object(pdf_read, "MAX_DECODED", 2_000_000):
                self.assertEqual(read_pdf(packed_notes(pack, pack)), PdfText(1, ("Name:",), (), ("annotation",)))
        good = flate(b"9 0 <</Subtype/Link>>", b"/Type/ObjStm/N 1/First 4")
        self.assertEqual(read_pdf(packed_notes(good.replace(b"9 0", b"7 0"))).left_out, ("annotation",))
        good = flate(b"7 0 <</Subtype/Link>>", b"/Type/ObjStm/N 1/First 4")
        self.assertEqual(read_pdf(packed_notes(good)), PdfText(1, ("Name:",), ()))

    def test_annotations_have_their_own_count(self):
        file = pdf_read._File(pdf(show(b"One") + b" q Q" * 200, swap=(b"/Contents 5 0 R", b"/Contents 5 0 R/Annots 6 0 R"),
                                  extra=[b"[" + b"7 0 R " * 100 + b"]", b"<</Subtype/Link>>"]))
        with mock.patch.object(pdf_read, "MAX_STEPS", 1000):
            self.assertEqual(file.check(), 1)
        self.assertEqual(file.left_out, set())
        self.assertGreater(file.steps, 1000)

    def tiled(self, *extra, entries=b""):
        """Object 6 is the pattern that fills a box on the page, the others follow."""
        tile = stream(extra[0], b"/PatternType 1/PaintType 1/TilingType 1/BBox[0 0 99 99]/XStep 99/YStep 99" + entries)
        return pdf(show(b"Name:") + b" /Pattern cs /P scn 0 0 99 99 re f", resources=b"/Pattern<</P 6 0 R>>",
                   extra=[tile, *extra[1:]])

    def test_pattern_that_shows_text(self):
        font = b"/Resources<</Font<</F1 3 0 R>>>>"
        glyphs = b"<</Type/Font/Subtype/Type3/FontBBox[0 0 9 9]/FontMatrix[1 0 0 1 0 0]/FirstChar 97/LastChar 97" \
                 b"/Widths[9]/Encoding<</Differences[97/a]>>/CharProcs<</a 8 0 R>>>>"
        for name, data in (
            ("text", self.tiled(show(b"Salih"), entries=font)),
            ("fonts of the page", self.tiled(show(b"Salih"))),
            ("array", self.tiled(b"BT /F1 9 Tf [(Salih)]TJ ET", entries=font)),
            ("next line", self.tiled(b"BT /F1 9 Tf (Salih)' ET", entries=font)),
            ("next line with spaces", self.tiled(b'BT /F1 9 Tf 0 0 <53> " ET', entries=font)),
            ("form", self.tiled(b"/X Do", form(show(b"Salih"), font), entries=b"/Resources<</XObject<</X 7 0 R>>>>")),
            ("glyphs", self.tiled(show(b"a"), glyphs, stream(b"9 0 d0 0 0 9 9 re f"),
                                  entries=b"/Resources<</Font<</F1 7 0 R>>>>")),
            ("pattern in a pattern", self.tiled(
                b"/Pattern cs /Q scn 0 0 9 9 re f", stream(show(b"Salih"), b"/PatternType 1" + font),
                entries=b"/Resources<</Pattern<</Q 7 0 R>>>>")),
        ):
            with self.subTest(name):
                self.refused(data)
        self.refused(self.tiled(b"q", entries=b"/Filter/FlateDecode"), "broken")

    def test_pattern_without_text(self):
        filtered = b"BI /W 1 /H 1 /F /AHx ID 00> EI"
        packed = zlib.compress(b"'" + bytes(range(128, 159)))
        self.assertIn(b"'", packed)
        for name, data in (
            ("lines", self.tiled(b"0 0 m 9 9 l S")),
            ("inline image that is not checked", self.tiled(filtered)),
            ("byte of an image that looks like an operator", self.tiled(b"q BI /W 16 /H 16 /IM true /F/Fl ID " + packed + b"\nEI Q")),
            ("operator without a font", self.tiled(filtered + b" T* (a) Tj /ToDo gs")),
            ("font without an operator", self.tiled(filtered + b" BT /F1 9 Tf ET")),
            ("names itself", self.tiled(b"/Pattern cs /P scn 0 0 9 9 re f", entries=b"/Resources<</Pattern<</P 6 0 R>>>>")),
            ("form", self.tiled(b"/X Do", form(b"0 0 9 9 re f"), entries=b"/Resources<</XObject<</X 7 0 R>>>>")),
            ("shading", pdf(show(b"Name:"), resources=b"/Pattern<</P<</PatternType 2/Shading<<>>>>>>")),
        ):
            with self.subTest(name):
                self.assertEqual(read_pdf(data), PdfText(1, ("Name:",), ()))

    def test_array_that_is_not_closed(self):
        for content in (show(b"A") + b" [ " + show(b"B"), b"BT /F1 9 Tf 9 700 Td [(A) TJ T* (B) Tj ET",
                        b"[(A)", show(b"A") + b" ["):
            with self.subTest(content):
                self.refused(pdf(content))
        self.refused(self.with_form(b"/X Do", self.X).replace(b"(DEEP) Tj ET", b"(DEEP)[Tj ET"))

    def test_text_after_a_hexadecimal_string_that_is_not_closed_is_not_lost_without_notice(self):
        for content in (show(b"A") + b" BT /F1 9 Tf 9 9 Td <42 Tj ET " + show(b"LOST"), show(b"A") + b" <42", show(b"A") + b" <"):
            with self.subTest(content):
                self.refused(pdf(content))
        self.refused(self.with_form(b"/X Do", self.X).replace(b"(DEEP) Tj ET", b"(DEEP) Tj <4"))
        good = pdf(b"BT /F1 9 Tf 9 700 Td <41> Tj <4 2> Tj <> Tj ET /A <</B<43>>> BDC EMC")
        self.assertEqual(read_pdf(good).pages[0].replace("\r\n", ""), "AB")

    def test_hexadecimal_string_that_ends_at_the_mark_of_a_later_one_is_refused(self):
        for content in (b"<42 Tj (LOST) Tj <43> Tj", b"<42 (LOST) Tj <43> Tj", b"[<42 (LOST)] TJ <43> Tj",
                        b"<42 Tj /A <</B 1>> BDC EMC", b"<42%c\n> Tj", b"<4G> Tj", b"<LOST> Tj"):
            with self.subTest(content):
                self.refused(pdf(show(b"A") + b" BT /F1 9 Tf 9 9 Td " + content + b" ET"))

    def test_array_in_an_array(self):
        self.refused(pdf(b"BT /F1 9 Tf 9 700 Td (A) Tj [(ab)[(cd)](ef)] TJ ET"))
        good = pdf(b"[3 2] 0 d BT /F1 9 Tf 9 700 Td [(ab) -9 (c[d)] TJ [(ef)] TJ ET [] 0 d")
        self.assertEqual(read_pdf(good).pages[0].replace(" ", ""), "abc[def")

    def test_content_part_that_ends_in_a_comment(self):
        def parts(first, second=show(b"B")):
            return pdf(first, swap=(b"/Contents 5 0 R", b"/Contents[5 0 R 6 0 R]"), extra=[stream(second)])

        for first in (show(b"A") + b" % end", show(b"A") + b"%", show(b"A") + b" /X % end"):
            with self.subTest(first):
                self.refused(parts(first))
        self.refused(parts(b"/X % end", b"\n Do"))
        lost = b"ID \x00 EI Q BT /F1 12 Tf 72 600 Td (LOST) Tj ET\nID \x00 EI Q"
        self.refused(parts(show(b"A") + b" q BI /W 1 /H 1 /IM true % end", lost))
        image = show(b"A") + b" q BI /W 1 /H 1 % a\n/IM true ID % EI Q"
        self.assertEqual(read_pdf(parts(image)).pages[0].replace("\r\n", ""), "AB")
        for first in (show(b"A") + b" % end\n", show(b"A") + b" % end\r", show(b"A % A"), show(b"A") + b" % a\n%\n"):
            with self.subTest(first):
                self.assertTrue(read_pdf(parts(first)).pages[0].endswith("B"))
        self.assertEqual(read_pdf(parts(show(b"A"), show(b"B") + b" % end")).pages[0].replace("\r\n", ""), "AB")
        self.assertEqual(read_pdf(pdf(show(b"A") + b" % end")).pages, ("A",))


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

    def test_file_with_a_comment_inside_a_reference_is_read(self):
        parse = pdf_read._File(b"").parse
        for data in (b"5 %c 0 R", b"5 0 %c R", b"5%c\n0 Rx", b"5 0%c\n%R"):
            with self.subTest(data):
                self.assertEqual(parse(data, 0), (5, 1))
        for ref in (b"5 %c\n0 R", b"5%c\n0 R", b"5 0 %c\r\nR", b"5 0%c\nR", b"5 %a\r%b\n 0 %\nR"):
            with self.subTest(ref):
                self.assertEqual(parse(ref, 0), ((5,), len(ref)))
                data = pdf(show(b"One"), swap=(b"/Contents 5 0 R", b"/Contents " + ref))
                self.assertEqual(read_pdf(data), PdfText(1, ("One",), ()))

    def test_long_run_of_blanks_or_comments_costs_no_memory(self):
        count = 65536  # one kept state for each of them would be 8 MB or more
        for unit in (b" ", b"\x00", b"\n", b"\t\x0c", b"\r\n", b"%\n", b"%c\r", b" %\n"):
            run = unit * count
            for data, expected in (
                (run + b"5", 5), (b"5" + run, 5), (b"5 0" + run, 5), (b"5" + run + b"0 R", (5,)),
                (b"5 0" + run + b"R", (5,)), (b"5" + run + b"0" + run + b"R", (5,)),
            ):
                file = pdf_read._File(b"")
                with self.subTest(unit, data=data[:4], expected=expected):
                    (value, _), peak = self.peak(lambda: file.parse(data, 0))
                    self.assertEqual(value, expected)
                    self.assertLess(peak, 256 * 1024)
            for data, kind in ((b"/F" + run + b"Do", "draw"), (b"/F" + run + b"Tj", "name")):
                with self.subTest(unit, kind=kind):
                    match, peak = self.peak(lambda: pdf_read._CONTENT.search(data))
                    self.assertEqual(match.lastgroup, kind)
                    self.assertLess(peak, 256 * 1024)

    def test_long_run_of_escapes_costs_no_memory(self):
        for unit in (b"\\n", b"\\(", b"\\\\", b"a\\101"):
            text = unit * 65536
            data = b"(" + text + b")"
            file = pdf_read._File(b"")
            with self.subTest(unit):
                (value, _), peak = self.peak(lambda: file.parse(data, 0))
                self.assertTrue(value == text)
                self.assertLess(peak, len(text) + 256 * 1024)
                match, peak = self.peak(lambda: pdf_read._CONTENT.search(data))
                self.assertEqual((match.lastgroup, match.end()), ("text", len(data)))
                self.assertLess(peak, 256 * 1024)

    @staticmethod
    def peak(call):
        """The result of the call, and the most memory in bytes that it held at one time."""
        own = not tracemalloc.is_tracing()  # python -X tracemalloc has started it
        if own:
            tracemalloc.start()
        before, highest = tracemalloc.get_traced_memory()
        try:
            tracemalloc.reset_peak()
            return call(), tracemalloc.get_traced_memory()[1] - before
        finally:
            if own:
                tracemalloc.stop()
            else:  # who started it gets the earlier peak back
                bytes(max(0, highest - tracemalloc.get_traced_memory()[0]))

    def test_peak_leaves_the_tracing_of_others_alone(self):
        own = not tracemalloc.is_tracing()
        if own:
            tracemalloc.start()
        try:
            held = bytes(1024 * 1024)
            del held  # the peak of the process is over 1 MB now
            highest = tracemalloc.get_traced_memory()[1]
            self.assertLess(self.peak(lambda: None)[1], 256 * 1024)
            self.assertGreaterEqual(tracemalloc.get_traced_memory()[1], highest)
            self.assertGreater(self.peak(lambda: bytes(1024 * 1024))[1], 1024 * 1024 - 1)
            self.assertTrue(tracemalloc.is_tracing())
        finally:
            if own:
                tracemalloc.stop()

    def test_object_that_cannot_be_read_is_read_once(self):
        """Counted in calls, not in time: each annotation refers to the same broken object."""
        lines = b"%c\n" * 50
        for name, body in (
            ("comments after two numbers", b"5 0" + lines + b")"), ("comments first", lines + b")"),
            ("no end of the object", b"5 0" + lines + b"0"), ("string", b"(" + lines), ("hexadecimal string", b"<41" + lines),
            ("array", b"[5 0" + lines), ("dictionary", b"<</A 5 0" + lines + b">>"),
        ):
            calls = 0
            for refs in (1, 200):
                file = pdf_read._File(b"6 0 obj " + body)
                file.size, file.places = 9, {6: (1, 0, 0)}
                page = {b"Annots": [pdf_read._Ref(6)] * refs}
                with self.subTest(name, refs=refs), mock.patch.object(file, "parse", wraps=file.parse) as parse:
                    file.annotations([(page, {})])
                    calls = parse.call_count if refs == 1 else calls
                    self.assertEqual((parse.call_count, file.left_out), (calls, {"annotation"}))

    def test_object_stream_that_cannot_be_read_is_unpacked_once(self):
        file = pdf_read._File(b"9 0 obj <</N 1/First 4/Length 4>>stream\n1 0 \nendstream endobj")
        file.size, file.places = 300, {9: (1, 0, 0)} | {number: (2, 9, 0) for number in range(10, 210)}
        with mock.patch.object(file, "decode", side_effect=zlib.error) as decode:
            file.annotations([({b"Annots": [pdf_read._Ref(number) for number in range(10, 210)]}, {})])
        self.assertEqual((decode.call_count, file.left_out), (1, {"annotation"}))

    def test_second_reference_to_what_failed_costs_one_step(self):
        for name, places in (("object", {6: (1, 0, 0)}), ("pack", {6: (2, 9, 0), 9: (1, 0, 0)}),
                             ("other object of the pack", {6: (2, 9, 0), 7: (2, 9, 1), 9: (1, 0, 0)})):
            with self.subTest(name):
                file = pdf_read._File(b"9 0 obj <</N 2/First 4/Length 40>>stream\n1 0 " + b"x " * 18 + b"\nendstream endobj")
                file.size, file.places = 10, places
                self.stops(file.get, pdf_read._Ref(6))
                steps, decoded = file.steps, file.decoded
                self.stops(file.get, pdf_read._Ref(7 if 7 in places else 6))
                self.assertEqual((file.steps, file.decoded), (steps + 1, decoded))

    def test_second_reference_to_a_chain_without_a_value_costs_one_step(self):
        ring = {6: b"6 0 R"}, {6: b"7 0 R", 7: b"6 0 R"}, {6: b"7 0 R", 7: b"8 0 R", 8: b")"}, {n: b"%d 0 R" % (n + 1) for n in range(6, 99)}
        for chain in ring:
            data, places = b"", {}
            for number, body in chain.items():
                places[number] = (1, len(data), 0)
                data += b"%d 0 obj %s endobj " % (number, body)
            packed = {6: (2, 9, 0), 9: (1, 0, 0)}
            for data, places in ((data, places),
                                 (b"9 0 obj <</N 1/First 4/Length 9>>stream\n6 0 6 0 R\nendstream endobj", packed)):
                with self.subTest(data[:40]):
                    file = pdf_read._File(data)
                    file.size, file.places = 100, places
                    self.stops(file.get, pdf_read._Ref(6))
                    steps = file.steps
                    self.stops(file.get, pdf_read._Ref(6))
                    self.assertEqual(file.steps, steps + 1)

    def test_offset_outside_the_file_never_gives_steps_back(self):
        """Counted in steps: what follows the bad object has to meet the limit as it does without it."""
        for far in (2, 10 ** 17, 2 ** 64, -1, -10 ** 17, -2 ** 64):
            file = pdf_read._File(b"")
            self.stops(file.parse, b"1", far)
            self.assertEqual(file.steps, 4)
        self.assertRaises(pdf_read._Stop, file.spend, pdf_read.MAX_STEPS + 1)
        self.assertRaises(pdf_read._Stop, file.spend, -10 ** 9)  # still used up
        page = b"/Contents 5 0 R", b"/Contents 5 0 R/Annots[6 0 R " + b"7 0 R " * 50 + b"]"
        note = b"<</Subtype/Widget/V()/Opt 8 0 R>>"
        for name, bad in (
            ("good", b"null"), ("length", b"<</Length 100000000000000000>>stream\n\nendstream"),
            ("length over 64 bits", b"<</Length %d>>stream\n\nendstream" % 2 ** 64), ("place in the file", b"null"),
        ):
            data = pdf(show(b"One"), swap=page, extra=[bad, note, b"[" + b"0 " * 200 + b"]"])
            if name == "place in the file":
                row = b"%010d 00000 n" % data.index(b"6 0 obj")
                self.assertEqual(data.count(row), 1)
                data = data.replace(row, b"9999999999 00000 n")
            with self.subTest(name), mock.patch.object(pdf_read, "MAX_STEPS", 9000):
                self.assertEqual(read_pdf(data), Refused("too_complex"))
        for head in (b"99999999999999999", b"%d" % 2 ** 64, b"-99999999999999999"):
            data = b"9 0 obj <</N 1/First 24/Length 24>>stream\n" + (b"6 " + head).ljust(24) + b"\nendstream endobj"
            file = pdf_read._File(data)
            file.size, file.places = 10, {6: (2, 9, 0), 9: (1, 0, 0)}
            with self.subTest(head):
                file.annotations([({b"Annots": [pdf_read._Ref(6)]}, {})])
                self.assertTrue(40 < file.steps < 200, file.steps)
                self.assertEqual(file.left_out, {"annotation"})

    def test_object_that_needs_itself_is_broken(self):
        file = pdf_read._File(b"6 0 obj <</Length 6 0 R>>stream\n\nendstream endobj")
        file.size, file.places = 9, {6: (1, 0, 0)}
        self.stops(file.load, 6)
        self.assertLess(file.steps, 100)

    def test_what_is_scanned_without_a_result_counts_as_work(self):
        """Other object numbers may lead to the same bytes, so a list of failed objects is not enough."""
        run = b"%c\n" * 4000
        for name, data, value in (
            ("no reference", b"5 0" + run, 5), ("no second number", b"5" + run + b")", 5),
            ("no R", b"5" + run + b"0" + run + b"S", 5), ("nothing", run + b")", None),
            ("string", b"(" + run, None), ("string in a string", b"((" + run + b")", None),
            ("hexadecimal string", b"<" + b"41 " * 4000, None), ("no hexadecimal string", b"<" + b"41 " * 4000 + b"x>", None),
        ):
            file = pdf_read._File(b"")
            with self.subTest(name):
                if value is None:
                    self.stops(file.parse, data, 0)
                else:
                    self.assertEqual(file.parse(data, 0)[0], value)
                self.assertGreaterEqual(file.steps, (len(data) - 8) // 16)
        file = pdf_read._File(b"")
        file.parse(b"[5 0 3 7]", 0)
        self.assertEqual(file.steps, 4 * 6)  # short blanks cost nothing more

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
        self.check_stops(packed, b"/First %d" % 20, b"/First -9")

    def test_header_and_cross_reference_table(self):
        good = pdf(show(b"One"))
        self.assertEqual(pdf_read._File(good).check(), 1)
        self.check_stops(good, b"%PDF-", b"%XDF-")
        self.check_stops(good, b"trailer", b"trailxx")
        self.check_stops(good, b"65535 f", b"65535 x")
        for data in (b"%PDF-1.7 12 xref\n0 0\ntrailer<</Size 1>>",  # no startxref
                     b"xref\n0 0\ntrailer<</Size 1>>startxref 0", b"startxref null",
                     b" xref\n0 0\ntrailer<</Size 1/Prev 1>>startxref 1"):
            self.stops(pdf_read._File(data + b" " * 8).cross_reference)

    def test_file_cut_after_its_last_startxref_is_refused(self):
        """QtPdf reads the older text of such a file."""
        old = pdf(show(b"Old"))
        new = old + b"5 0 obj\n" + stream(show(b"New")) + b"\nendobj\n"
        new += b"xref\n5 1\n%010d 00000 n \ntrailer<</Size 6/Root 1 0 R/Prev %d>>\nstartxref\n%d" % (
            len(old), old.index(b"\nxref\n") + 1, len(new))
        for end in (b"", b"\n", b"\n%%", b"\n%%E", b"\n%%EOF", b"\r\n%%EOF\r\n"):
            with self.subTest(end=end):
                self.assertEqual(read_pdf(new + end), PdfText(1, ("New",), ()) if len(end) > 3 else Refused("broken"))

    def test_cross_reference_stream(self):
        for old, new in ((b"/XRef", b"/XXXX"), (b"/W[1 2 1]", b"/W[1 0 1]"), (b"/W[1 2 1]", b"/W[1 9 1]"),
                         (b"/Size 8", b"/Size 9")):
            with self.subTest(new):
                data = compressed_pdf()
                self.assertEqual(data.count(old), 1)
                self.stops(pdf_read._File(data.replace(old, new)).cross_reference)

    def test_cross_reference_stream_with_an_empty_index_is_refused(self):
        same = b"/W[1 2 1]/Root 1 0 R"
        self.assertEqual(compressed_pdf().count(same), 1)
        for index in (b"[]", b"[ ]", b"[%c\n]", b"<>", b"< >", b"<FEFF>", b"()", b"(ab)", b"[0 0]", b"[0 0 3 0]", b"<<>>",
                      b"null", b"0", b"/A", b"[0 true]", b"[0 8.0]", b"[0]", b"[0 -8]"):
            with self.subTest(index):
                data = compressed_pdf().replace(same, b"/W[1 2 1]/Index " + index + b"/Root 1 0 R")
                self.stops(pdf_read._File(data).cross_reference)
        for index in (b"[0 8]", b"[0 3 3 5]", b"[0 8 8 0]"):
            with self.subTest(index):
                data = compressed_pdf().replace(same, b"/W[1 2 1]/Index " + index + b"/Root 1 0 R")
                self.assertEqual(pdf_read._File(data).check(), 1)

    def test_decoding(self):
        inflate = pdf_read._File(b"").inflate
        for raw, predictor, reason in ((b"\0ab", 2, "unsupported"), (b"\1ab", 12, "unsupported"), (b"\0abc", 12, "broken")):
            with self.subTest(raw):
                self.stops(inflate, zlib.compress(raw), {b"Predictor": predictor, b"Columns": 2}, reason=reason)
        with mock.patch.object(pdf_read, "MAX_DECODED", 1000):
            self.stops(inflate, zlib.compress(b" " * 5000), {}, reason="too_complex")

    def test_unpacked_bytes_are_whole_and_counted_once(self):
        noise = hashlib.shake_128(b"x").digest(50_000)  # does not pack, so it goes in in many parts
        piece = 16 * 1024
        for size in (0, 1, piece - 1, piece, piece + 1, 3 * piece, 50_000):
            for source in (noise, bytes(50_000)):
                for after in (b"", b"\r\n", b" " * 3000):
                    with self.subTest(size=size, noise=source is noise, after=len(after)):
                        file = pdf_read._File(b"")
                        self.assertTrue(file.inflate(zlib.compress(source[:size]) + after, {}) == source[:size])
                        self.assertEqual(file.decoded, size)

    def test_what_a_text_filter_puts_out_is_counted_once(self):
        for name, body, whole in ((b"A85", base64.a85encode(b"text" * 500) + b"~>", b"text" * 500),
                                  (b"A85", b"z" * 500 + b"~>", bytes(2000)), (b"AHx", b"41 " * 2000 + b">", b"A" * 2000)):
            with self.subTest(name, body=body[:6]):
                file = pdf_read._File(b"")
                packed = pdf_read._Stream({b"Filter": pdf_read._Name(name)}, memoryview(body))
                self.assertEqual((file.decode(packed), file.decoded), (whole, 2000))

    def test_what_a_text_filter_put_out_before_a_fault_is_counted(self):
        for name, body, least in ((b"ASCII85Decode", b"z" * 1000 + b"zz!z~>", 4000), (b"A85", b"!!!!!" * 800 + b"\x7f~>", 3200),
                                  (b"A85", b"!!!!!" * 800 + b"\xff~>", 3200), (b"ASCIIHexDecode", b"41" * 3000 + b"x1>", 3000),
                                  (b"AHx", b"41" * 3000 + b"\xff1>", 3000)):
            with self.subTest(name, body=body[-6:]):
                file = pdf_read._File(b"")
                packed = pdf_read._Stream({b"Filter": pdf_read._Name(name)}, memoryview(body))
                with self.assertRaises((pdf_read._Stop, ValueError)):
                    file.decode(packed)
                self.assertGreaterEqual(file.decoded, least)
                with mock.patch.object(pdf_read, "MAX_DECODED", 12_000):  # so many of them end the read
                    reasons = set()
                    for _ in range(9):
                        try:
                            file.decode(packed)
                        except (pdf_read._Stop, ValueError) as error:
                            reasons.add(error.reason if isinstance(error, pdf_read._Stop) else "broken")
                self.assertEqual(reasons, {"broken", "too_complex"})

    def test_array_behind_many_objects_is_gone_through_once(self):
        for name, shared in (("array", b"[%s]"), ("dictionary", b"<</A[%s]>>"), ("stream", stream(b"", b"/A[%s]"))):
            few, many = (pdf_read._File(pdf(b"", resources=b"/ColorSpace[" + b"".join(b"%d 0 R " % (7 + i) for i in range(n))
                                            + b"]", extra=[shared % (b"0 " * 20_000)] + [b"6 0 R"] * n)) for n in (1, 21))
            with self.subTest(name):
                self.assertEqual((few.check(), many.check()), (1, 1))
                self.assertLess(many.steps - few.steps, 2000)
        file, items = pdf_read._File(b""), [0] * 100_000
        file.steps = pdf_read.MAX_STEPS - 1000
        self.assertLess(self.peak(lambda: self.stops(file.streams, items, reason="too_complex"))[1], 400_000)

    def test_filters_of_a_stream_are_counted_for_each_use(self):
        file = pdf_read._File(b"")
        packed = pdf_read._Stream({b"Filter": [pdf_read._Name(b"X")] * 100_000}, memoryview(b""))
        for uses in (1, 2):
            self.stops(file.decode, packed, reason="unsupported")
            self.assertGreaterEqual(file.steps, uses * 100_000)
        file.steps = pdf_read.MAX_STEPS - 1000
        self.assertLess(self.peak(lambda: self.stops(file.decode, packed, reason="too_complex"))[1], 400_000)

    def test_string_or_name_is_not_a_keyword_or_a_filter(self):
        for word in (b"(endstream)", b"/endstream", b"<656e6473747265616d>", b"/end#73tream", b"(end\\163tream)"):
            with self.subTest(word):
                body = b"<</Length 2>>stream\nq \n" + word + b" " + show(b"Unchecked") + b"\nendstream"
                self.stops(pdf_read._File(pdf(body)).check)
        for text in (b"6 0 /obj 1 endobj", b"6 0(obj)1 endobj", b"6 0 obj 1(endobj)", b"6 0 obj 1/endobj",
                     b"6 0 obj<</Length 0>>(stream)\nendstream", b"6 0 obj<</Length 0>>/stream\nendstream"):
            with self.subTest(text):
                self.stops(pdf_read._File(text).object_at, 0)
        for name in (b"(FlateDecode)", b"[(FlateDecode)]", b"<466c>", b"[null]"):
            with self.subTest(name):
                self.stops(pdf_read._File(pdf(stream(zlib.compress(b"q"), b"/Filter" + name))).check)

    def test_object_number_listed_twice_is_refused(self):
        data = compressed_pdf().replace(b"/W[1 2 1]", b"/W[1 2 1]/Index[0 7 6 1]")
        self.stops(pdf_read._File(data).check)
        data = pdf(show(b"One"))
        for row in (b"%010d 00000 n \n" % data.index(b"5 0 obj"), b"0000000000 00000 f \n"):
            with self.subTest(row):
                self.stops(pdf_read._File(data.replace(b"trailer", b"5 1\n" + row + b"trailer")).check)

    def test_object_that_only_the_stream_beside_its_table_has(self):
        """QtPdf reads the stream beside a table, but not the one beside the oldest table."""
        def hybrid(contents, older=b"", row=b"0000000000 00000 f \n"):
            def build(at, trailer=b""):
                table = stream(struct.pack(">BIB", 1, at, 0), b"/Type/XRef/Size 8/W[1 4 1]/Root 1 0 R/Index[6 1]")
                return pdf(show(b"Kept"), trailer=trailer, extra=[stream(b"BT /F1 12 Tf 72 600 Td (Hidden) Tj ET"), table],
                           swap=(b"/Contents 5 0 R", b"/Contents[" + contents + b"]"))
            hidden, beside = (build(0).index(b"\n%d 0 obj" % n) + 1 for n in (6, 7))
            data = build(hidden, b"" if older else b"/XRefStm %d" % beside).replace(b"%010d 00000 n \n" % hidden, row)
            data = data if row[1:2] != b" " else data.replace(b"xref\n0 8", b"xref\n0 6")
            return data if not older else data + b"xref\n" + older + b"trailer<</Size 8/Root 1 0 R/Prev %d/XRefStm %d>>\nstartxref\n%d\n%%%%EOF" % (
                data.index(b"\nxref\n") + 1, beside, len(data))

        self.assertEqual(read_pdf(hybrid(b"5 0 R 6 0 R")), Refused("broken"))
        self.assertEqual(read_pdf(hybrid(b"5 0 R 6 0 R", row=b"7 1\n")), Refused("broken"))  # no row at all
        self.assertEqual(read_pdf(hybrid(b"5 0 R")), PdfText(1, ("Kept",), ()))
        for older in (b"0 0\n", b"6 1\n0000000000 00000 f \n"):
            self.assertIn("Hidden", read_pdf(hybrid(b"5 0 R 6 0 R", older)).pages[0])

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
        self.assertEqual(pdf_read._File(b"").content_cost(b"", {}, {}, 40).work, 0)
        self.stops(pdf_read._File(b"").content_cost, b"", {}, {}, 41, reason="too_complex")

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
