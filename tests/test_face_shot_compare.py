"""FACESHOT1: dev.face_qa.compare screenshot comparison (no app, no network)."""

import ast
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QColor, QImage

from dev.face_qa import compare as cmp
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, each, narrow_stdout

BASE = (100, 100, 100, 255)
RESERVED = {"CON", "PRN", "AUX", "NUL", "COM1", "LPT9"}
MUST_REFUSE_PARTS = [
    p
    for p in HOSTILE_PATH_PARTS
    if "~" in p or ":" in p or p in ("a.", "a ", "..") or p.split(".")[0].upper() in RESERVED
]


def encode(image, fmt="PNG"):
    array = QByteArray()
    buffer = QBuffer(array)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, fmt)
    buffer.close()
    return bytes(array.data())


def png(width, height, fill=BASE, pixels=()):
    image = QImage(width, height, QImage.Format.Format_RGBA8888)
    image.fill(QColor(*fill))
    for (x, y), colour in pixels:
        image.setPixelColor(x, y, QColor(*colour))
    return encode(image)


def rgba_at(data, x, y):
    colour = QImage.fromData(data, "PNG").pixelColor(x, y)
    return colour.red(), colour.green(), colour.blue(), colour.alpha()


class CompareTests(unittest.TestCase):
    def test_identical_gives_zero_and_no_bbox(self):
        a = png(20, 10)
        r = cmp.compare(a, png(20, 10))
        self.assertEqual(r, cmp.Result(True, 20, 10, 0, 0.0, 0, None))

    def test_one_changed_pixel_exact_bbox(self):
        r = cmp.compare(png(20, 10), png(20, 10, pixels=[((5, 3), (0, 0, 0, 255))]))
        self.assertEqual((r.diff_pixels, r.bbox, r.max_delta), (1, (5, 3, 5, 3), 100))
        self.assertEqual(r.diff_ratio, 1 / 200)

    def test_bbox_spans_all_changed_pixels(self):
        b = png(20, 10, pixels=[((2, 1), (0, 0, 0, 255)), ((17, 8), (0, 0, 0, 255))])
        r = cmp.compare(png(20, 10), b)
        self.assertEqual((r.diff_pixels, r.bbox), (2, (2, 1, 17, 8)))

    def test_tolerance_edge(self):
        a = png(4, 4)
        at = png(4, 4, pixels=[((1, 1), (108, 100, 100, 255))])
        over = png(4, 4, pixels=[((1, 1), (100, 100, 109, 255))])
        self.assertEqual(cmp.compare(a, at).diff_pixels, 0)
        self.assertEqual(cmp.compare(a, at).max_delta, 8)
        self.assertEqual(cmp.compare(a, over).diff_pixels, 1)
        one = png(4, 4, pixels=[((1, 1), (101, 100, 100, 255))])
        self.assertEqual(cmp.compare(a, one, tolerance=0).diff_pixels, 1)
        self.assertEqual(cmp.compare(a, over, tolerance=9).diff_pixels, 0)

    def test_alpha_channel_counts(self):
        b = png(4, 4, pixels=[((3, 0), (100, 100, 100, 200))])
        self.assertEqual(cmp.compare(png(4, 4), b).bbox, (3, 0, 3, 0))

    def test_different_sizes_skip_pixel_loop(self):
        with mock.patch.object(cmp, "_scan_row", side_effect=AssertionError("pixel loop")):
            r = cmp.compare(png(20, 10), png(10, 20))
        self.assertEqual(r, cmp.Result(False, 20, 10, 200, 1.0, 255, (0, 0, 19, 9)))

    def test_identical_rows_are_skipped(self):
        a = png(1920, 1080)
        b = png(1920, 1080, pixels=[((1000, 700), (0, 0, 0, 255))])
        with mock.patch.object(cmp, "_scan_row", wraps=cmp._scan_row) as scan:
            r = cmp.compare(a, b)
        self.assertEqual(scan.call_count, 1)
        self.assertEqual((r.diff_pixels, r.bbox), (1, (1000, 700, 1000, 700)))

    def test_full_hd_pair_bbox(self):
        a = png(1920, 1080)
        image = QImage.fromData(a, "PNG").convertToFormat(QImage.Format.Format_RGBA8888)
        for y in range(300, 700):
            for x in range(0, 1920, 7):
                image.setPixelColor(x, y, QColor(0, 0, 0, 255))
        b = encode(image)
        r = cmp.compare(a, b)
        self.assertEqual(r.bbox, (0, 300, 1918, 699))

    def test_public_functions_never_raise(self):
        with mock.patch.object(cmp, "_decode", side_effect=RuntimeError("boom")):
            self.assertIsInstance(cmp.compare(b"x", b"x"), cmp.Refusal)
            self.assertIsInstance(cmp.diff_image(b"x", b"x"), cmp.Refusal)


class InputRefusalTests(unittest.TestCase):
    def assertRefused(self, a, b=None, **kw):
        good = png(4, 4)
        self.assertIsInstance(cmp.compare(a, good if b is None else b, **kw), cmp.Refusal)
        self.assertIsInstance(cmp.compare(good, a, **kw), cmp.Refusal)

    def test_truncated_png(self):
        data = png(64, 64, pixels=[((1, 1), (1, 2, 3, 255))])
        self.assertRefused(data[: len(data) // 2])
        self.assertRefused(data[:30])

    def test_jpeg_renamed_png(self):
        self.assertRefused(encode(QImage(8, 8, QImage.Format.Format_RGB32), "BMP"))
        self.assertRefused(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 64)

    def test_empty_and_non_bytes(self):
        for value in (b"", "", None, memoryview(png(4, 4)), 7, [1, 2]):
            with self.subTest(value=type(value).__name__):
                self.assertRefused(value)

    def test_one_by_one_is_compared(self):
        r = cmp.compare(png(1, 1), png(1, 1, fill=(0, 0, 0, 255)))
        self.assertEqual(r, cmp.Result(True, 1, 1, 1, 1.0, 100, (0, 0, 0, 0)))

    def test_side_limit(self):
        self.assertRefused(png(4097, 1))
        self.assertRefused(png(1, 4097))
        r = cmp.compare(png(4096, 1), png(4096, 1))
        self.assertEqual((r.width, r.diff_pixels), (4096, 0))

    def test_header_claiming_huge_canvas_is_not_decoded(self):
        data = bytearray(png(4, 4))
        data[16:24] = (100_000).to_bytes(4, "big") * 2
        with mock.patch.object(cmp, "QImage") as qimage:
            self.assertIsInstance(cmp.compare(bytes(data), bytes(data)), cmp.Refusal)
        qimage.fromData.assert_not_called()

    def test_over_twenty_megabytes(self):
        data = png(4, 4)
        self.assertRefused(data + b"\x00" * (cmp.MAX_BYTES + 1 - len(data)))

    def test_tolerance_out_of_range_or_not_int(self):
        a = png(4, 4)
        values = HOSTILE_NUMBERS + (-1, 256, 8.0, "8")
        each(self, values, lambda v: self.assertIsInstance(cmp.compare(a, a, tolerance=v), cmp.Refusal))
        each(self, values, lambda v: self.assertIsInstance(cmp.diff_image(a, a, tolerance=v), cmp.Refusal))
        self.assertIsInstance(cmp.compare(a, a, tolerance=0), cmp.Result)
        self.assertIsInstance(cmp.compare(a, a, tolerance=255), cmp.Result)


class DiffImageTests(unittest.TestCase):
    def test_dimmed_with_solid_marks(self):
        a = png(6, 4, fill=(200, 100, 50, 255))
        b = png(6, 4, fill=(200, 100, 50, 255), pixels=[((4, 2), (0, 0, 0, 255))])
        out = cmp.diff_image(a, b)
        self.assertIsInstance(out, bytes)
        self.assertEqual(out[:8], cmp._SIGNATURE)
        self.assertEqual(rgba_at(out, 4, 2), (255, 0, 255, 255))
        self.assertEqual(rgba_at(out, 0, 0), (100, 50, 25, 255))
        self.assertEqual(QImage.fromData(out, "PNG").size().toTuple(), (6, 4))

    def test_size_mismatch_and_bad_input_refused(self):
        self.assertIsInstance(cmp.diff_image(png(4, 4), png(5, 4)), cmp.Refusal)
        self.assertIsInstance(cmp.diff_image(b"", png(4, 4)), cmp.Refusal)


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "build" / "face_qa"
        patcher = mock.patch.object(cmp, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.a = self.write("a.png", png(10, 10))
        self.b = self.write("b.png", png(10, 10, pixels=[((3, 4), (0, 0, 0, 255))]))

    def write(self, name, data):
        path = self.tmp / name
        path.write_bytes(data)
        return str(path)

    def run_cli(self, *argv):
        err = io.StringIO()
        with narrow_stdout() as out, contextlib.redirect_stderr(err):
            code = cmp.main(list(argv))
            out.flush()
            text = out.buffer.getvalue().decode("cp1252")
        return code, text, err.getvalue()

    def test_identical_exit_zero_one_line(self):
        code, out, _ = self.run_cli(self.a, self.a)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["same_size=1 width=10 height=10 diff_pixels=0 diff_ratio=0.0 max_delta=0 bbox=-1,-1,-1,-1"])

    def test_ratio_threshold(self):
        code, out, _ = self.run_cli(self.a, self.b)
        self.assertEqual(code, 1)
        self.assertIn("diff_pixels=1 diff_ratio=0.01 max_delta=100 bbox=3,4,3,4", out)
        self.assertEqual(self.run_cli(self.a, self.b, "--max-ratio", "0.01")[0], 0)
        self.assertEqual(self.run_cli(self.a, self.b, "--tolerance", "100")[0], 0)

    def test_refusals_exit_two(self):
        bad = self.write("bad.png", b"\xff\xd8\xff\xe0 not a png")
        for argv in (
            (self.a, bad),
            (self.a, str(self.tmp / "missing.png")),
            (self.a, self.b, "--tolerance", "256"),
            (self.a, self.b, "--tolerance", "x"),
            (self.a, self.b, "--max-ratio", "nan"),
            (self.a, self.b, "--max-ratio", "inf"),
            (self.a, self.b, "--max-ratio", "-0.1"),
            (self.a, self.b, "--max-ratio", "1.5"),
            (self.a,),
        ):
            with self.subTest(argv=argv[1:]):
                code, out, err = self.run_cli(*argv)
                self.assertEqual((code, out), (2, ""))

    def test_oversized_file_refused_before_read(self):
        path = self.tmp / "big.png"
        path.write_bytes(png(4, 4))
        os.truncate(path, cmp.MAX_BYTES + 1)
        real = Path.read_bytes
        for argv in ((str(path), self.a), (self.a, str(path))):
            with self.subTest(argv=argv), mock.patch.object(Path, "read_bytes", autospec=True, side_effect=real) as read:
                code, out, err = self.run_cli(*argv)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("refused: over 20 MB", err)
            self.assertNotIn(path, [c.args[0] for c in read.call_args_list])

    def test_non_str_argv_exit_two(self):
        self.assertEqual(self.run_cli(42)[0], 2)
        self.assertEqual(self.run_cli(self.a, None)[0], 2)
        self.assertEqual(self.run_cli(self.a, self.b, "--diff", None)[:2], (2, ""))
        self.assertEqual(cmp.main("ab"), 2)
        self.assertFalse(self.root.exists())

    def test_diff_written_inside_root(self):
        target = self.root / "sub" / "d.png"
        code, _, _ = self.run_cli(self.a, self.b, "--diff", str(target))
        self.assertEqual(code, 1)
        self.assertEqual(rgba_at(target.read_bytes(), 3, 4), (255, 0, 255, 255))

    def test_hostile_diff_paths_exit_two_nothing_written(self):
        self.assertTrue(MUST_REFUSE_PARTS)
        root = str(self.root)
        cases = [root + "\\" + part + "\\d.png" for part in MUST_REFUSE_PARTS]
        cases += [root + "\\" + part for part in MUST_REFUSE_PARTS if part != ".."]
        cases += [
            str(self.tmp / "outside.png"),
            root,
            root + "\\..\\..\\d.png",
            r"\\host\share\d.png",
            r"\\?\C:\x\d.png",
            r"\\.\C:\x\d.png",
            "//host/share/d.png",
            r"/\host\share\d.png",
            r"\/host/share/d.png",
            r"/\?\C:\x\d.png",
            r"/\.\C:\x\d.png",
            "//?/UNC/host/share/d.png",
            "//./pipe/x",
            "//",
            r"\??\UNC\host\share\d.png",
            r"Z:\x\d.png",
            r"D:\x\d.png",
            "Z:d.png",
            root + "\\a*b\\d.png",
            root + '\\a"b.png',
            root + "\\a<b>.png",
            root + "\\a|b.png",
            root + "\\a\tb.png",
            root + "\\a\x01b.png",
            root + "\\d.png:stream",
            root + "\\d.png::$DATA",
            "",
        ]

        def check(raw):
            with mock.patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve:
                code, out, _ = self.run_cli(self.a, self.b, "--diff", raw)
                self.assertEqual((code, out), (2, ""))
                self.assertFalse(self.root.exists())
            # every hostile form is refused lexically: only the root itself is ever resolved
            self.assertEqual([c.args[0] for c in resolve.call_args_list], [self.root])

        each(self, cases, check)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["a.png", "b.png"])


class StaticTests(unittest.TestCase):
    SOURCE = Path(cmp.__file__).read_text(encoding="utf-8")

    def test_imports_only_allowed_modules(self):
        names = set()
        for node in ast.walk(ast.parse(self.SOURCE)):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module)
        self.assertEqual({n for n in names if n.startswith("PySide6")}, {"PySide6.QtGui", "PySide6.QtCore"})
        banned = {"socket", "http", "urllib", "requests", "subprocess", "asyncio", "ssl", "ftplib", "jarvis"}
        self.assertFalse({n.split(".")[0] for n in names} & banned)

    def test_no_env_reads_heartbeat_or_project_folders(self):
        for word in ("environ", "getenv", "def heartbeat", "project_folders", "subprocess", "socket"):
            self.assertNotIn(word, self.SOURCE)
