import ast
import struct
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from jarvis import image_header
from tests import adversarial


PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SOI = b"\xff\xd8"
SOF_MARKERS = (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
               0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)


def png_chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + b"\0" * 4


def ihdr(width, height):
    return png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))


def jpeg_frame(marker, width, height):
    return bytes((0xFF, marker)) + struct.pack(">HBHHBBBB", 11, 8, height, width, 1, 1, 0x11, 0)


def webp(kind, payload):
    chunk = kind + struct.pack("<I", len(payload)) + payload
    chunk += b"\0" * (len(payload) % 2)
    return b"RIFF" + struct.pack("<I", len(chunk) + 4) + b"WEBP" + chunk


def vp8(width, height):
    return webp(b"VP8 ", b"\x10\0\0\x9d\x01\x2a" + struct.pack("<HH", width, height))


def vp8l(width, height):
    packed = (width - 1) | ((height - 1) << 14)
    return webp(b"VP8L", b"\x2f" + struct.pack("<I", packed))


def vp8x(width, height, flags=0):
    payload = bytes((flags, 0, 0, 0)) + (width - 1).to_bytes(3, "little")
    return webp(b"VP8X", payload + (height - 1).to_bytes(3, "little"))


class ImageHeaderTests(unittest.TestCase):
    def assert_refused(self, data, reason):
        self.assertEqual(image_header.read_header(data), image_header.Refused(reason))

    def test_png_reads_bytearray_and_leaves_size_policy_to_caller(self):
        data = PNG_MAGIC + ihdr(9001, 16) + png_chunk(b"IDAT", b"x")
        result = image_header.read_header(bytearray(data))
        self.assertEqual(result, image_header.ImageHeader("png", 9001, 16))
        with self.assertRaises(FrozenInstanceError):
            result.width = 1
        with self.assertRaises(FrozenInstanceError):
            image_header.Refused("sample").reason = "changed"

    def test_png_animation_before_idat(self):
        prefix = PNG_MAGIC + ihdr(32, 16) + png_chunk(b"tEXt", b"acTL")
        actl = png_chunk(b"acTL", struct.pack(">II", 2, 0))
        idat = png_chunk(b"IDAT", b"x")
        self.assert_refused(prefix + actl + idat, "animated")
        self.assertEqual(image_header.read_header(prefix + idat + actl),
                         image_header.ImageHeader("png", 32, 16))

    def test_png_requires_first_chunk_to_be_ihdr_of_length_13(self):
        for first in (png_chunk(b"tEXt", bytes(13)), png_chunk(b"IHDR", bytes(12))):
            self.assert_refused(PNG_MAGIC + first, "malformed")

    def test_jpeg_frame_markers_and_fill(self):
        for marker in SOF_MARKERS:
            with self.subTest(marker=marker):
                data = SOI + b"\xff\xe0\x00\x06\xff\xc0xx\xff" + jpeg_frame(marker, 8002, 17)
                self.assertEqual(image_header.read_header(data),
                                 image_header.ImageHeader("jpeg", 8002, 17))

    def test_jpeg_sos_before_sof_has_no_frame(self):
        self.assert_refused(SOI + b"\xff\xda\0\x02" + jpeg_frame(0xC0, 1, 1), "no_frame")

    def test_jpeg_segment_lengths_are_checked(self):
        for size in (b"\0\0", b"\0\1", b"\0\x07"):
            self.assert_refused(SOI + b"\xff\xe0" + size + b"xxxx", "malformed")

    def test_webp_sizes(self):
        for data, dimensions in ((vp8(0xC321, 0x8854), (0x321, 0x854)),
                                 (vp8l(16384, 1), (16384, 1)),
                                 (vp8x(0x123456, 0x654321), (0x123456, 0x654321))):
            self.assertEqual(image_header.read_header(data), image_header.ImageHeader("webp", *dimensions))

    def test_webp_animation_and_malformed_headers(self):
        self.assert_refused(vp8x(32, 16, flags=2), "animated")
        self.assert_refused(webp(b"VP8L", b"\0" * 5), "malformed")
        self.assert_refused(webp(b"VP8 ", b"\0" * 10), "malformed")
        self.assert_refused(vp8l(1, 1)[:4] + b"\x04\0\0\0" + vp8l(1, 1)[8:], "malformed")

    def test_unsupported_and_wrong_types(self):
        unsupported = (b"", b"1234567", b"GIF89a" + bytes(10), b"BM" + bytes(10),
                       b"II*\0" + bytes(10), b"%PDF-1.7", b"PK\x03\x04", b"hello world")
        adversarial.each(self, unsupported, lambda value: self.assert_refused(value, "unsupported"))
        adversarial.each(self, adversarial.HOSTILE_TEXT + adversarial.HOSTILE_NUMBERS + (42,),
                         lambda value: self.assert_refused(value, "type"))

    def test_truncated_headers(self):
        frame = SOI + jpeg_frame(0xC0, 32, 16)
        cases = (PNG_MAGIC + ihdr(32, 16)[:16], frame[:-4], frame[:-1],
                 vp8(32, 16)[:29], vp8l(32, 16)[:24], vp8x(32, 16)[:29])
        adversarial.each(self, cases, lambda value: self.assert_refused(value, "truncated"))

    def test_zero_dimensions(self):
        for width, height in ((0, 16), (32, 0)):
            cases = (PNG_MAGIC + ihdr(width, height) + png_chunk(b"IDAT", b"x"),
                     SOI + jpeg_frame(0xC0, width, height), vp8(width, height))
            adversarial.each(self, cases, lambda value: self.assert_refused(value, "malformed"))

    def test_byte_budget(self):
        self.assert_refused(SOI + b"\xff" * (10 * 1024 * 1024), "limit")
        frame = jpeg_frame(0xC0, 32, 16)
        self.assert_refused(SOI + b"\xff" * (1024 * 1024 - len(SOI)) + frame, "limit")
        pad = png_chunk(b"tEXt", bytes(1024 * 1024))
        self.assert_refused(PNG_MAGIC + ihdr(32, 16) + pad + png_chunk(b"IDAT", b"x"), "limit")

    def test_marker_and_chunk_budgets(self):
        marker = b"\xff\xe0\0\x02"
        frame = jpeg_frame(0xC0, 32, 16)
        self.assertEqual(image_header.read_header(SOI + marker * 4095 + frame),
                         image_header.ImageHeader("jpeg", 32, 16))
        self.assert_refused(SOI + marker * 4096 + frame, "limit")
        prefix, ancillary, idat = PNG_MAGIC + ihdr(32, 16), png_chunk(b"tEXt", b"x"), png_chunk(b"IDAT", b"x")
        self.assertEqual(image_header.read_header(prefix + ancillary * 4094 + idat),
                         image_header.ImageHeader("png", 32, 16))
        self.assert_refused(prefix + ancillary * 4095 + idat, "limit")

    def test_mime_and_import_allowlist(self):
        for kind in ("png", "jpeg", "webp"):
            self.assertEqual(image_header.mime(kind), "image/" + kind)
        for value in ([], None, "gif"):
            self.assertIsInstance(image_header.mime(value), image_header.Refused)
        source = ast.parse(Path(image_header.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(source):
            if isinstance(node, ast.Import):
                self.assertTrue(all(alias.name in {"struct", "dataclasses"} for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module, {"struct", "dataclasses"})
