"""TGRENDER1: a large table or chart Block as one PNG, drawn in a short-lived offscreen Qt child process."""
from __future__ import annotations

import ast
import base64
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import unittest
from collections import UserString
from decimal import Inexact, localcontext
from pathlib import Path
from unittest import mock

from PySide6.QtGui import QColor, QImage

from jarvis.face import md_blocks, svg_check, tg_render
from jarvis.face.md_blocks import Block, Inline
from jarvis.face.tg_render import Refused
from jarvis.face.tokens import TOKENS
from tests.test_face_svg_check import CHART, FAR_AWAY, FLAT, MISPLACED, png, svg


def _cell(text: str) -> tuple:
    return (Inline("text", text),)


def _table(cols: int, rows: int, text: str = "x") -> Block:
    return Block("table", header=tuple(_cell(f"h{c}") for c in range(cols)),
                 rows=tuple(tuple(_cell(text) for _ in range(cols)) for _ in range(rows)))


def _chart(body: str) -> Block:
    return md_blocks.parse(f"```chart\n{body}\n```\n").blocks[0]


BAR = ('{"type":"bar","title":"Gelir","labels":["Oca","Şub","Mar"],"series":[{"name":"A","values":[1,2,3]},'
       '{"name":"B","values":[3,-1,2.5]}],"headline":6,"delta":-1,"range_label":"Q1","unit":"TL"}')
LINE = '{"type":"line","title":"L","labels":["a","b","c"],"series":[{"name":"A","values":[1,4,2]}]}'


def _size(png: bytes) -> tuple[int, int]:
    return struct.unpack(">II", png[16:24])


class _Spawned:
    """Wraps Popen to keep each child process and its keyword arguments for the asserts."""

    def __init__(self) -> None:
        self.calls: list = []
        self.lock = threading.Lock()

    def __call__(self, *args, **kwargs):
        proc = _REAL_POPEN(*args, **kwargs)
        with self.lock:
            self.calls.append((proc, kwargs))
        return proc


_REAL_POPEN = tg_render.subprocess.Popen


class TgRenderTests(unittest.TestCase):
    def test_neg_bad_block_refused(self) -> None:
        bad = Refused("bad_block")
        cases = {
            "not a Block": {"kind": "table"},
            "None": None,
            "paragraph kind": Block("paragraph", inlines=_cell("hi")),
            "cell not inlines": Block("table", header=(("a",),), rows=()),
            "empty header": Block("table", header=(), rows=()),
            "over md cap columns": _table(md_blocks.MAX_TABLE_COLS + 1, 1),
            "over md cap rows": _table(2, md_blocks.MAX_TABLE_ROWS + 1),
            "ragged row": Block("table", header=(_cell("a"), _cell("b")), rows=((_cell("1"),),)),
            "over md cap cell": _table(2, 2, "y" * (md_blocks.MAX_CELL_CHARS + 1)),
            "chart labels not a list": Block("chart", chart="bar", title="t", labels=None, series=()),
            "chart five series": Block("chart", chart="bar", title="t", labels=("a",),
                                       series=tuple((f"s{i}", (1.0,)) for i in range(5))),
            "chart bad unit": Block("chart", chart="bar", title="t", labels=("a",), series=(("s", (1.0,)),), unit="kg"),
            "chart bad type": Block("chart", chart="pie", title="t", labels=("a",), series=(("s", (1.0,)),)),
        }
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            for name, block in cases.items():
                with self.subTest(case=name):
                    self.assertEqual(tg_render.render(block), bad)
            popen.assert_not_called()  # refused before any process starts

    def test_neg_cell_that_is_not_a_tuple_or_list_of_inlines_is_refused(self) -> None:
        look_alike = mock.Mock(kind="text", text="a", href="")
        cases = {"empty text": "", "empty dict": {}, "empty set": set(), "empty bytes": b"", "empty range": range(0),
                 "iterator of inlines": iter(_cell("a")), "none": None, "text in a list": ["a"],
                 "look-alike inline": (look_alike,), "inline text not text": (Inline("text", 5),)}
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            for name, cell in cases.items():
                for where, block in (("header", Block("table", header=[cell], rows=())),
                                     ("row", Block("table", header=(_cell("h"),), rows=[[cell]]))):
                    with self.subTest(case=name, where=where):
                        self.assertEqual(tg_render.render(block), Refused("bad_block"))
            popen.assert_not_called()
        real = Block("table", header=((), [], [Inline("text", "a")]), rows=(((), [], _cell("b")),))
        spec = tg_render._payload(real)  # an empty cell of the parser is no error
        self.assertEqual((spec["header"], spec["rows"]), (["", "", "a"], [["", "", "b"]]))

    def test_neg_endless_iterator_is_refused_after_the_cap(self) -> None:
        read = []

        def endless(item):
            read.clear()
            while len(read) < 5000:  # stands for "never ends", without the memory
                read.append(1)
                yield item
            raise AssertionError("read far past every cap")

        def chart(**odd) -> Block:
            return Block("chart", **{"chart": "bar", "title": "t", "labels": ("a",), "series": (("s", (1.0,)),), **odd})

        head = (_cell("h"),)
        cases = {"header": (Block("table", header=endless(_cell("h")), rows=()), md_blocks.MAX_TABLE_COLS),
                 "rows": (Block("table", header=head, rows=endless(head)), md_blocks.MAX_TABLE_ROWS),
                 "one row": (Block("table", header=head, rows=(endless(_cell("x")),)), md_blocks.MAX_TABLE_COLS),
                 "align": (Block("table", header=head, rows=(), align=endless("left")), md_blocks.MAX_TABLE_COLS),
                 "labels": (chart(labels=endless("a")), md_blocks.MAX_CHART_LABELS),
                 "series": (chart(series=endless(("s", (1.0,)))), md_blocks.MAX_CHART_SERIES),
                 "values": (chart(series=(("s", endless(1.0)),)), md_blocks.MAX_CHART_LABELS)}
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            for name, (block, cap) in cases.items():
                with self.subTest(case=name):
                    self.assertEqual(tg_render.render(block), Refused("bad_block"))
                    self.assertEqual(len(read), cap + 1)
            popen.assert_not_called()

    def test_neg_deeply_nested_chart_field_is_refused(self) -> None:
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            for depth in (2000, 100000):
                deep: list = []
                for _ in range(depth):
                    deep = [deep]
                good = {"chart": "bar", "title": "t", "labels": ("a",), "series": (("s", (1.0,)),)}
                for name, odd in {"title": {"title": deep}, "label": {"labels": (deep,)}, "unit": {"unit": deep},
                                  "series name": {"series": ((deep, (1.0,)),)}, "type": {"chart": deep},
                                  "headline": {"headline": deep}, "value": {"series": (("s", (deep,)),)}}.items():
                    with self.subTest(case=name, depth=depth):
                        self.assertTrue(tg_render.render(Block("chart", **{**good, **odd})) == Refused("bad_block"))
            popen.assert_not_called()

    def test_align_reaches_the_child_as_plain_text(self) -> None:
        class Text(str):
            pass

        head = (_cell("a"), _cell("b"), _cell("c"), _cell("d"))
        sides = (UserString("right"), UserString("center"), Text("right"), ["right"])
        spec = tg_render._payload(Block("table", header=head, rows=(), align=sides))
        self.assertEqual(json.loads(json.dumps(spec))["align"], ["right", "center", "right", "left"])
        self.assertEqual({type(side) for side in spec["align"]}, {str})

    def test_neg_install_path_with_a_path_separator_starts_nothing(self) -> None:
        for name in (f"a{os.pathsep}b", f"{os.pathsep}a", f"a{os.pathsep}"):
            with self.subTest(root=name), mock.patch.object(tg_render, "ROOT", tg_render.ROOT / name / "repo"), \
                    mock.patch.object(tg_render.subprocess, "Popen") as popen:
                for block in (_table(2, 2), _chart(BAR)):
                    self.assertEqual(tg_render.render(block), Refused("render_failed"))
                popen.assert_not_called()  # its PYTHONPATH would name a folder outside the checkout

    def test_neg_oversize_refused(self) -> None:
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            self.assertEqual(tg_render.render(_table(tg_render.MAX_COLS + 1, 1)), Refused("oversize"))
            self.assertEqual(tg_render.render(_table(2, tg_render.MAX_ROWS + 1)), Refused("oversize"))
            popen.assert_not_called()

    def test_neg_timeout_kills_process(self) -> None:
        spawned = _Spawned()
        child = (sys.executable, "-c", "import time; time.sleep(600)")
        with mock.patch.object(tg_render, "_CHILD", child), mock.patch.object(tg_render.subprocess, "Popen", spawned):
            out = tg_render.render(_table(2, 2), timeout_s=0.5)
        self.assertEqual(out, Refused("timeout"))
        proc, kwargs = spawned.calls[0]
        self.assertIsNotNone(proc.poll())  # killed and reaped, not left running
        self.assertFalse(Path(kwargs["cwd"]).exists())

    def test_neg_child_failure_is_refused_never_partial(self) -> None:
        sig = "sys.stdout.buffer.write(b'\\x89PNG\\r\\n\\x1a\\npartial')"
        for name, code in (("nonzero exit after a partial PNG", f"import sys; {sig}; sys.exit(3)"),
                           ("exit 0 without a PNG", "import sys; sys.stdout.write('hello')")):
            with self.subTest(case=name), mock.patch.object(tg_render, "_CHILD", (sys.executable, "-c", code)):
                self.assertEqual(tg_render.render(_table(2, 2)), Refused("render_failed"))

    def test_table_png_size_and_nonempty(self) -> None:
        spawned = _Spawned()
        with mock.patch.object(tg_render.subprocess, "Popen", spawned):
            png = tg_render.render(_table(tg_render.MAX_COLS, tg_render.MAX_ROWS, "a long cell text past the elide cap"))
        self.assertIsInstance(png, bytes)
        self.assertTrue(png.startswith(tg_render.PNG_SIGNATURE))
        width, height = _size(png)
        self.assertEqual(width, tg_render.WIDTH)
        self.assertLessEqual(height, tg_render.MAX_HEIGHT)
        self.assertGreater(height, 0)
        self.assertGreater(len(png), 1000)
        (proc, kwargs), = spawned.calls
        self.assertEqual(kwargs["env"]["QT_QPA_PLATFORM"], "offscreen")
        self.assertFalse(Path(kwargs["cwd"]).exists())  # the temp dir is removed after the call

    def test_chart_png_nonempty(self) -> None:
        for body in (BAR, LINE):
            with self.subTest(body=body[:20]):
                png = tg_render.render(_chart(body))
                self.assertIsInstance(png, bytes)
                self.assertTrue(png.startswith(tg_render.PNG_SIGNATURE))
                self.assertEqual(_size(png), (tg_render.WIDTH, tg_render.CHART_HEIGHT))
                self.assertGreater(len(png), 1000)

    def test_cell_text_is_elided_at_24_chars(self) -> None:
        self.assertEqual(tg_render._elide("x" * 24), "x" * 24)
        self.assertEqual(tg_render._elide("x" * 25), "x" * 23 + "…")
        self.assertEqual(len(tg_render._elide("y" * 200)), tg_render.ELIDE)

    def test_two_renders_at_once_each_get_their_own_process_and_dir(self) -> None:
        spawned, results = _Spawned(), {}

        def one(key: str, block: Block) -> None:
            results[key] = tg_render.render(block)

        with mock.patch.object(tg_render.subprocess, "Popen", spawned):
            threads = [threading.Thread(target=one, args=("table", _table(3, 5))),
                       threading.Thread(target=one, args=("chart", _chart(LINE)))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(_size(results["table"])[0], tg_render.WIDTH)
        self.assertEqual(_size(results["chart"]), (tg_render.WIDTH, tg_render.CHART_HEIGHT))
        dirs = {kwargs["cwd"] for _, kwargs in spawned.calls}
        self.assertEqual(len(dirs), 2)
        self.assertFalse(any(Path(d).exists() for d in dirs))

    def test_neg_bad_timeout_starts_nothing(self) -> None:
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            for value in ("10", None, True, [1], float("nan"), float("inf"), 0, -1, tg_render.MAX_TIMEOUT_S + 1):
                with self.subTest(value=value):
                    self.assertEqual(tg_render.render(_table(2, 2), timeout_s=value), Refused("bad_timeout"))
            popen.assert_not_called()

    def test_neg_popen_error_is_refused(self) -> None:
        seen: list = []

        def fail(*args, **kwargs):
            seen.append(kwargs["cwd"])
            raise PermissionError("no process")

        with mock.patch.object(tg_render.subprocess, "Popen", fail):
            self.assertEqual(tg_render.render(_table(2, 2)), Refused("render_failed"))
        self.assertFalse(Path(seen[0]).exists())

    def test_neg_any_other_error_still_ends_the_child(self) -> None:
        proc = mock.Mock()
        proc.wait.side_effect = [RuntimeError("wait"), 0]
        proc.poll.return_value = None
        with mock.patch.object(tg_render.subprocess, "Popen", return_value=proc), self.assertRaises(RuntimeError):
            tg_render.render(_table(2, 2))
        proc.kill.assert_called_once_with()
        self.assertEqual(proc.wait.call_count, 2)  # reaped after the kill

    def test_child_runs_without_bytecode_and_without_a_console(self) -> None:
        proc = mock.Mock(returncode=0)

        def start(*args, **kwargs):
            kwargs["stdout"].write(tg_render.PNG_SIGNATURE)
            return proc

        with mock.patch.object(tg_render.subprocess, "Popen", side_effect=start) as popen:
            self.assertEqual(tg_render.render(_table(2, 2)), tg_render.PNG_SIGNATURE)
        (argv,), kwargs = popen.call_args
        self.assertEqual(argv, [sys.executable, "-B", "-m", "jarvis.face.tg_render"])
        for stream in ("stdin", "stdout"):  # both files stand in the temp dir that is removed
            self.assertEqual(str(Path(kwargs[stream].name).parent), kwargs["cwd"])
        self.assertFalse(Path(kwargs["cwd"]).exists())
        self.assertEqual(kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if sys.platform == "win32":
            self.assertNotEqual(kwargs["creationflags"], 0)

    def test_chart_near_the_cap_is_drawn(self) -> None:
        for name, number, icons in (("zeros", "0", 39), ("exponents", "1e99", 38), ("small", "1e-9", 38)):
            labels = ",".join(f'"{chr(0x1F600) * icons}"' for _ in range(50))
            body = (f'{{"type":"bar","title":"","labels":[{labels}],"series":[{{"name":"",'
                    f'"values":[{",".join([number] * 50)}]}}]}}')
            with self.subTest(case=name):
                self.assertLessEqual(len(body.encode("utf-8")), md_blocks.MAX_CHART_BYTES)
                self.assertGreater(len(body.encode("utf-8")), md_blocks.MAX_CHART_BYTES - 250)
                block = _chart(body)
                self.assertEqual(block.kind, "chart")
                png = tg_render.render(block)
                self.assertIsInstance(png, bytes)
                self.assertEqual(_size(png), (tg_render.WIDTH, tg_render.CHART_HEIGHT))

    def test_neg_chart_over_the_cap_or_with_odd_numbers_is_refused(self) -> None:
        def chart(value, label="a", **more) -> Block:
            return Block("chart", chart="bar", title="t", labels=(label,), series=(("s", (value,)),), **more)

        big = Block("chart", chart="bar", title="", labels=(chr(0x1F600) * 40,) * 50, series=(("", (0.123456,) * 50),))
        cases = {"over the byte cap": big, "true": chart(True), "text": chart("1"), "nan": chart(float("nan")),
                 "infinity": chart(float("inf")), "huge int": chart(10 ** 400), "none": chart(None),
                 "true headline": chart(1.0, headline=True), "lone surrogate": chart(1.0, label=chr(0xD800))}
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            for name, block in cases.items():
                with self.subTest(case=name):
                    self.assertEqual(tg_render.render(block), Refused("bad_block"))
            popen.assert_not_called()

    def test_number_spelling_is_short_and_keeps_the_value(self) -> None:
        for value in (0, 0.0, -0.0, 1.0, -2.5, 1e15, 1e22, 1e-7, 123456.789, 5e-324, 1.7976931348623157e308):
            with self.subTest(value=value):
                self.assertEqual(json.loads(tg_render._num(value)), value)
                self.assertLessEqual(len(tg_render._num(value)), len(repr(value)))

    def test_neg_file_errors_are_refused_not_raised(self) -> None:
        real = tg_render.TemporaryDirectory
        proc = mock.Mock(returncode=0)

        class NotRemoved(real):
            def __exit__(self, *exc):
                super().__exit__(*exc)
                raise PermissionError("in use")

        cases = {"make the temp dir": mock.patch.object(tg_render, "TemporaryDirectory", side_effect=PermissionError("no")),
                 "remove the temp dir": mock.patch.object(tg_render, "TemporaryDirectory", NotRemoved),
                 "write the spec": mock.patch.object(tg_render.Path, "write_bytes", side_effect=OSError("full")),
                 "read the PNG": mock.patch.object(tg_render.Path, "read_bytes", side_effect=PermissionError("locked"))}
        for name, patch in cases.items():
            with self.subTest(case=name), patch, mock.patch.object(tg_render.subprocess, "Popen", return_value=proc):
                self.assertEqual(tg_render.render(_table(2, 2)), Refused("render_failed"))

    def test_neg_child_that_cannot_be_reaped_is_refused(self) -> None:
        proc = mock.Mock()
        proc.wait.side_effect = subprocess.TimeoutExpired("child", 1)
        proc.poll.return_value = None
        with mock.patch.object(tg_render.subprocess, "Popen", return_value=proc):
            self.assertEqual(tg_render.render(_table(2, 2)), Refused("render_failed"))
        proc.kill.assert_called_once_with()


# Runs _draw in a child with a QPainter that notes each text (box, measured width, look), filled shape, dot and line.
_RECORD = """
import json, sys
from PySide6 import QtGui
from jarvis.face import tg_render
class Painter(QtGui.QPainter):
    def drawText(self, box, flags, text):
        side = {1: "left", 2: "right", 4: "center"}[flags & 7]
        font = self.font()
        look = [self.pen().color().name(), side, font.pixelSize(), font.weight().name, font.capitalization().name]
        texts.append([text, box.x(), box.y(), box.width(), self.fontMetrics().horizontalAdvance(text), *look])
        super().drawText(box, flags, text)
    def note(self, box, paint):
        box = box.intersected(self.clipBoundingRect()) if self.hasClipping() else box
        fills.append([box.x(), box.y(), box.width(), box.height(), paint.name()])
    def fillRect(self, box, color):
        self.note(box, color)
        super().fillRect(box, color)
    def drawRoundedRect(self, box, rx, ry):
        if self.hasClipping():  # a bar; the delta badge is not clipped
            self.note(box, self.brush().color())
        super().drawRoundedRect(box, rx, ry)
    def drawPolygon(self, points):
        self.note(QtGui.QPolygonF(points).boundingRect(), self.brush().color())
        super().drawPolygon(points)
    def drawEllipse(self, at, rx, ry):
        dots.append([at.x(), at.y(), rx, self.brush().color().name()])
        super().drawEllipse(at, rx, ry)
    def drawLine(self, a, b):
        lines.append([a.x(), a.y(), b.x(), b.y(), self.pen().color().name(), self.pen().style().name])
        super().drawLine(a, b)
QtGui.QPainter = Painter
out = []
for spec in json.load(sys.stdin):
    texts, fills, dots, lines = [], [], [], []
    tg_render._draw(spec)
    out.append([texts, fills, dots, lines])
print(json.dumps(out))
"""
# Reads a PNG back: for each colour the number of its pixels and their bounds [count, x0, y0, x1, y1].
_PIXELS = """
import base64, json, sys
from PySide6.QtGui import QColor, QImage
out = []
for png, box, names in json.load(sys.stdin):
    image = QImage.fromData(base64.b64decode(png)).convertToFormat(QImage.Format.Format_RGB32)
    row, found = [], {QColor(name).rgb(): [] for name in names}
    data, wide = memoryview(bytes(image.constBits())).cast("I"), image.bytesPerLine() // 4
    for y in range(box[1], box[3]):
        for x in range(box[0], box[2]):
            hit = found.get(data[y * wide + x])
            if hit is not None:
                hit.append((x, y))
    for hits in found.values():
        xs, ys = [x for x, _ in hits] or [0], [y for _, y in hits] or [0]
        row.append([len(hits), min(xs), min(ys), max(xs), max(ys)])
    out.append(row)
print(json.dumps(out))
"""
# The window's own fmt and ticks, cut from Blocks.qml and run in a JS engine.
_WINDOW = """
import json, sys
from PySide6.QtCore import QCoreApplication
from PySide6.QtQml import QJSEngine
app = QCoreApplication([])
code, calls = json.load(sys.stdin)
engine = QJSEngine()  # kept: a value dies with its engine
out = engine.evaluate(code + ";JSON.stringify(" + json.dumps(calls) + ".map(function (c) { return this[c[0]].apply(null, c[1]) }, this))")
assert not out.isError(), out.toString()
print(json.dumps(json.loads(out.toString())))
"""


def _child(code: str, data) -> list:
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(tg_render.ROOT)}
    done = subprocess.run([sys.executable, "-B", "-c", code], input=json.dumps(data), capture_output=True, text=True,
                          env=env, timeout=120, check=True, creationflags=tg_render.NO_CONSOLE_WINDOW)
    return json.loads(done.stdout)


def _body(values, labels=None, kind="bar", name="A", **more) -> str:
    labels = [f"l{i}" for i in range(len(values))] if labels is None else labels
    return json.dumps({"type": kind, "title": "T", "labels": labels, "series": [{"name": name, "values": values}], **more})


def _csv(body: str) -> Block:
    return md_blocks.parse(f"```csv\n{body}\n```").blocks[0]


def _drawn(*bodies: str) -> list:
    return _child(_RECORD, [tg_render._payload(_chart(body)) for body in bodies])


COLOR = {key: value.lower() for key, value in TOKENS["color"].items() if isinstance(value, str)}
PLOT = (115, 100, tg_render.WIDTH, 600)  # around the plot: no title and no legend


def _ticks(texts: list) -> list[str]:
    return [t[0] for t in texts if t[1] == 0]


class TgRenderTextTests(unittest.TestCase):
    """TGRENDER1RLFIX2: the numbers and labels as they reach the painter."""

    def test_neg_headline_and_delta_are_never_shortened(self) -> None:
        cases = [({"headline": 1234567, "unit": "TL"}, "₺1.234.567,00"),
                 ({"headline": 1000001, "unit": "count"}, "1.000.001"),
                 ({"headline": 123456.78, "unit": "USD"}, "$123.456,78"),
                 ({"delta": 34567.89, "unit": "TL"}, "+₺34.567,89"),
                 ({"delta": -1234567.5}, "-1.234.567,5"),
                 ({"headline": 0, "delta": 0, "unit": "%"}, "0,0%", "0,0%"),
                 ({"headline": 12.5, "delta": -3, "range_label": "Q1", "unit": "ms"}, "Q1", "12,5 ms", "-3 ms")]
        for (extra, *want), (texts, *_) in zip(cases, _drawn(*(_body([1], **extra) for extra, *_ in cases)), strict=True):
            with self.subTest(want=want):
                got = [t[0] for t in texts[:len(want) + 1]]
                self.assertEqual(sorted(got), sorted(["T", *want]))

    def test_neg_every_text_fits_its_box_on_the_image(self) -> None:
        wide = "W" * 40
        bodies = [_body([1234567.0, 2.0], unit="TL"), _body([-9.9e20, 9.9e20], unit="USD"), _body([-1.7e308, 1.7e308]),
                  _body([0.001, 0.0002], kind="line"), _body([1.0] * 50, labels=[wide] * 50, name=wide, range_label=wide,
                                                           headline=-9.9e20, delta=-9.9e20, unit="TL"),
                  _body([5.0] * 11, labels=[wide] * 11)]
        for body, (texts, *_) in zip(bodies, _drawn(*bodies), strict=True):
            for text, x, _y, width, advance, *_look in texts:
                with self.subTest(body=body[:60], text=text):
                    self.assertLessEqual(advance, width)
                    self.assertGreaterEqual(x, 0)
                    self.assertLessEqual(x + width, tg_render.WIDTH)

    def test_neg_axis_numbers_are_in_full(self) -> None:
        (money, *_), (count, *_) = _drawn(_body([1234567.0], unit="TL"), _body([1], unit="count"))
        self.assertEqual(_ticks(money), ["₺0,00", "₺500.000,00", "₺1.000.000,00", "₺1.500.000,00"])
        self.assertEqual(_ticks(count), ["0", "1", "2", "3"])

    def test_neg_huge_and_tiny_ranges_still_draw_bars_inside_the_plot(self) -> None:
        top = 1.7976931348623157e308
        ranges = ([-1e308, 1e308], [-top, top], [top, 1.0], [-top, -1.0], [1e-300, 2e-300])
        for values, (texts, fills, *_) in zip(ranges, _drawn(*map(_body, ranges)), strict=True):
            with self.subTest(values=values):
                self.assertGreater(max(f[3] for f in fills), 100)
                self.assertTrue(all(139 <= y and y + h <= 582 for _, y, _, h, _ in fills))
                self.assertGreaterEqual(len(_ticks(texts)), 4)
        (_, zero, *_), = _drawn(_body([5e-324, 0]))
        self.assertEqual([f[3] for f in zero], [2, 2])  # a thin mark, as in the window

    def test_neg_cut_labels_end_in_an_ellipsis(self) -> None:
        label, wide = "Subat ayi toplam ciro", "W" * 40
        few, many, top = (texts for texts, *_ in _drawn(
            _body([1, 2], labels=[label, "b"]), _body([1.0] * 20, labels=[label] * 20), _body([1], headline=1, range_label=wide)))
        self.assertIn(label, [t[0] for t in few])  # there is room: nothing is cut
        cut = [t[0] for t in many if t[0].startswith("Su")]
        self.assertEqual(len(cut), 10)
        for text in [*cut, next(t[0] for t in top if t[0].startswith("W"))]:
            self.assertTrue(text.endswith("…"), text)

    def test_numbers_and_ticks_match_the_window(self) -> None:
        qml = (Path(tg_render.__file__).parent / "qml" / "Blocks.qml").read_text(encoding="utf-8")
        code = qml[qml.index("function fmt(v"):qml.index("function steps(g)")]
        for name in ("niceSteps", "decade", "maxIntervals", "minIntervals", "safeUnits", "groupDigits"):
            value = re.search(rf"readonly property \w+ {name}: (.*?)(?: +//.*)?$", qml, re.M).group(1)
            code = f"var {name} = {value};\n" + code
        numbers = [0.0, -0.0, 0.004, -0.004, 0.125, 2.5, 999.995, 1234567.0, -123456.78, 1e15, 9.9e20, 1e21, -1.5e300]
        fmts = [(v, unit, places) for v in numbers for unit in ("", *md_blocks.CHART_UNITS) for places in (0, 2, 5)]
        ranges = [(lo, hi, least) for lo in (0.0, -0.3, -7.0, -1e6, -1e308) for hi in (0.0, 1e-9, 0.6, 1.0, 1000.0, 1234567.0, 1e308)
                  for least in (0.0, 1.0)]
        ranges += [(lo, hi, least) for lo, hi in ((3.0, 4.0), (0.0002, 0.001), (-9.0, -2.0), (5.0, 5.0), (-5.0, -5.0), (1e15, 1e15 + 1),
                                                  (1e300, 1.0000000000000002e300)) for least in (0.0, 1.0)]
        theirs = _child(_WINDOW, [code, [["fmt", c] for c in fmts] + [["ticks", c] for c in ranges]])
        ours = [tg_render._fmt(*c) for c in fmts] + [list(tg_render._grid(*c)) for c in ranges]
        for call, mine, want in zip(fmts + ranges, ours, theirs, strict=True):
            with self.subTest(call=call):
                if isinstance(want, str):
                    self.assertEqual(mine, want)
                else:
                    self.assertEqual(mine[:2], want[:2])
                    self.assertAlmostEqual(mine[2] / want[2], 1.0, places=12)

    def test_curve_matches_the_window(self) -> None:
        qml = (Path(tg_render.__file__).parent / "qml" / "Blocks.qml").read_text(encoding="utf-8")
        code = "var tension = 0.35;\n" + qml[qml.index("function controls(pts)"):qml.index("function dotRadius")]
        self.assertRegex(qml, r"tension: 0\.35\b")
        lines = [[[0, 5]], [[0, 5], [10, 9]], [[0, 5], [10, 9], [20, 1], [30, 1], [40, 0]], [[0, 1], [10, 2], [20, 8]]]
        theirs = _child(_WINDOW, [code, [["controls", [pts]] for pts in lines]])
        for pts, want in zip(lines, theirs, strict=True):
            with self.subTest(pts=pts):
                self.assertEqual([list(c) for c in tg_render._controls(pts)], [[c[k] for k in ("ax", "ay", "bx", "by")] for c in want])

    def test_neg_a_line_with_one_point_shows_its_dot(self) -> None:
        for value in (5, -5, 0):
            with self.subTest(value=value):
                png = tg_render.render(_chart(_body([value], ["a"], "line")))
                self.assertIsInstance(png, bytes)
                ((count, x0, y0, x1, y1),), = _child(_PIXELS, [[base64.b64encode(png).decode(), PLOT, [COLOR["accent"]]]])
                self.assertGreater(count, 100)
                self.assertLessEqual(max(x1 - x0, y1 - y0), 18)  # a dot, not a line

    def test_neg_a_chart_without_labels_is_refused(self) -> None:
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            for kind in ("line", "bar"):
                block = _chart(_body([], [], kind))
                self.assertEqual((block.kind, block.labels), ("chart", ()))
                self.assertEqual(tg_render.render(block), Refused("bad_block"))
        popen.assert_not_called()

    def test_neg_a_chart_without_series_is_refused(self) -> None:
        with mock.patch.object(tg_render.subprocess, "Popen") as popen:
            for kind in ("line", "bar"):
                with self.subTest(kind=kind):
                    block = Block("chart", chart=kind, title="T", labels=("a",), series=())
                    self.assertEqual(tg_render.render(block), Refused("bad_block"))
                    fence = _chart(json.dumps({"type": kind, "title": "T", "labels": ["a"], "series": []}))
                    self.assertNotEqual(fence.kind, "chart")  # the window gets no such chart either
        popen.assert_not_called()

    def test_card_background_and_border_are_on_the_image(self) -> None:
        wide, high = tg_render.WIDTH, tg_render.CHART_HEIGHT
        # Border strips leave the corners out, where two edges meet; the card strips hold no text and no mark.
        border = [(4, 0, wide - 4, 2), (4, high - 2, wide - 4, high), (0, 4, 2, high - 4), (wide - 2, 4, wide, high - 4)]
        card = [(2, 2, wide - 2, 20), (2, high - 20, wide - 2, high - 2), (wide - 20, 2, wide - 2, high - 2)]
        for kind in ("line", "bar"):
            png = base64.b64encode(tg_render.render(_chart(_body([1, 2], kind=kind)))).decode()
            boxes = [(box, "line1") for box in border] + [(box, "surface1") for box in card]
            seen = _child(_PIXELS, [[png, box, [COLOR[key]]] for box, key in boxes])
            for (box, key), ((count, *_),) in zip(boxes, seen):
                with self.subTest(kind=kind, box=box, colour=key):
                    self.assertEqual(count, (box[2] - box[0]) * (box[3] - box[1]))  # every pixel

    def test_bar_is_rounded_at_its_far_end_and_square_at_the_zero_line(self) -> None:
        body = _body([3, -2])
        (_, fills, *_), = _drawn(body)
        png = base64.b64encode(tg_render.render(_chart(body))).decode()
        self.assertEqual(len(fills), 2)
        for name, (x, y, w, h, colour) in zip(("up", "down"), fills):
            left, right = math.ceil(x), math.floor(x + w) - 1
            top, bottom = math.ceil(y), math.floor(y + h) - 1
            far, base = (top, bottom) if name == "up" else (bottom, top)
            spots = [(px, py) for py in (far, base) for px in (left, (left + right) // 2, right)]
            seen = _child(_PIXELS, [[png, (px, py, px + 1, py + 1), [colour]] for px, py in spots])
            with self.subTest(bar=name):
                self.assertEqual([count for (count, *_), in seen], [0, 1, 0, 1, 1, 1])  # far: only its middle; zero line: all

    def test_table_with_a_header_only_is_drawn(self) -> None:
        block = md_blocks.parse("| ad | b |\n|---|---|\n").blocks[0]
        self.assertEqual((block.kind, len(block.header), block.rows), ("table", 2, ()))
        (texts, _, _, lines), = _child(_RECORD, [tg_render._payload(block)])
        self.assertEqual([(t[0], t[5]) for t in texts], [("ad", COLOR["text3"]), ("b", COLOR["text3"])])
        self.assertEqual(lines, [])  # a rule stands above a body row only
        png = tg_render.render(block)
        self.assertEqual(_size(png), (tg_render.WIDTH, 112))  # the header row and its padding
        ((count, *_),), = _child(_PIXELS, [[base64.b64encode(png).decode(), (0, 0, tg_render.WIDTH, 112), [COLOR["text3"]]]])
        self.assertGreater(count, 20)

    def test_small_axis_steps_keep_their_decimals(self) -> None:
        (bars, *_), (line, *_) = _drawn(_body([0.003]), _body([0.0002, 0.001], kind="line"))
        self.assertEqual(_ticks(bars), ["0", "0,001", "0,002", "0,003"])
        self.assertEqual(_ticks(line), ["0,0002", "0,0004", "0,0006", "0,0008", "0,001"])

    def test_axis_of_a_line_is_tight_and_of_bars_starts_at_zero(self) -> None:
        (line, *_), (bars, *_), (below, *_) = _drawn(_body([100, 103], kind="line"), _body([100, 103]), _body([-100, -103]))
        self.assertEqual(_ticks(line), ["100", "101", "102", "103"])
        self.assertEqual(_ticks(bars)[0], "0")
        self.assertEqual(_ticks(below)[-1], "0")

    def test_line_marks(self) -> None:
        two = json.dumps({"type": "line", "title": "T", "labels": ["a", "b", "c"],
                          "series": [{"name": "A", "values": [1, 4, 2]}, {"name": "B", "values": [2, 2, 3]}]})
        (_, fills, dots, _), = _drawn(two)
        area = [f for f in fills if f[3] > 0]  # bands of one area: under the first series only, down to the plot's bottom
        first = [d for d in dots if d[3] == COLOR["accent"] and d[1] < 600]
        self.assertAlmostEqual(area[0][1], min(d[1] for d in first), places=3)
        self.assertAlmostEqual(area[-1][1] + area[-1][3], 580, places=3)
        self.assertEqual({(f[0], f[0] + f[2]) for f in area}, {(min(d[0] for d in first), max(d[0] for d in first))})
        self.assertEqual(sorted({f[1] for f in area}), [f[1] for f in area])  # each band once
        for tone, look in ((COLOR["accent"], area[0][4]), (COLOR["surface1"], area[-1][4])):
            self.assertLess(max(abs(int(tone[k:k + 2], 16) - int(look[k:k + 2], 16)) for k in (1, 3, 5)), 6)  # it fades
        for color in (COLOR["accent"], COLOR["ok"]):
            mine = [d for d in dots if d[3] == color and d[1] < 600]
            self.assertEqual([d[2] for d in mine], [5, 5, 14, 8])  # each point; the last one in a halo
            self.assertEqual(len({d[0] for d in mine}), 3)
        self.assertEqual(len([d for d in dots if d[2] == 11 and d[3] == COLOR["surface1"]]), 2)

    def test_neg_a_null_never_writes_a_number_or_a_word(self) -> None:
        for kind in ("line", "bar"):
            (texts, fills, dots, _), (plain, *_) = _drawn(_body([-4, None, 2], kind=kind), _body([-4, 2, 2], ["l0", "l1", "l2"], kind))
            with self.subTest(kind=kind):
                self.assertEqual([t[0] for t in texts], [t[0] for t in plain])  # the axis of the numbers that are there
                self.assertIsInstance(tg_render.render(_chart(_body([-4, None, 2], kind=kind))), bytes)
            if kind == "bar":  # two bars in their own places, none in the middle
                (_, full, *_), = _drawn(_body([-4, 2, 2]))
                self.assertEqual(fills, [full[0], full[2]])
            else:
                self.assertEqual([d[2] for d in dots if d[3] == COLOR["accent"]], [5, 14, 8])  # one halo, at the end

    def test_a_null_is_a_gap_in_a_line_on_the_phone(self) -> None:
        def ink(values: list) -> list[int]:
            (_, _, dots, _), = _drawn(_body([2] * len(values), kind="line"))
            at = sorted({round(d[0]) for d in dots})
            half = (at[1] - at[0]) // 2 - 20
            png = base64.b64encode(tg_render.render(_chart(_body(values, kind="line")))).decode()
            seen = _child(_PIXELS, [[png, (x - half, 100, x + half, 600), [COLOR["accent"]]] for x in at])
            return [count for (count, *_), in seen]
        self.assertTrue(all(ink([1, 2, 2, 2, 1])))
        self.assertEqual([n > 0 for n in ink([1, 2, None, 2, 1])], [True, True, False, True, True])
        self.assertEqual([n > 0 for n in ink([None, 3, None, None, 2, None])], [False, True, False, False, True, False])

    def test_line_curve_is_on_the_image(self) -> None:
        png = tg_render.render(_chart(LINE))
        ((count, x0, y0, x1, y1),), = _child(_PIXELS, [[base64.b64encode(png).decode(), PLOT, [COLOR["accent"]]]])
        self.assertGreater(count, 2000)
        self.assertGreater(x1 - x0, 600)
        self.assertGreater(y1 - y0, 400)

    def test_line_is_a_curve_and_not_straight_pieces(self) -> None:
        (_, _, dots, _), = _drawn(LINE)
        (x0, y0), (x1, y1) = [d[:2] for d in dots if d[3] == COLOR["accent"]][:2]
        # Two thirds along the first piece: the window's curve is 0.663 across and 0.819 up, a straight line 0.663 up.
        x, curve, straight = (round(v) for v in (x0 + 0.663 * (x1 - x0), y0 + 0.8185 * (y1 - y0), y0 + 0.663 * (y1 - y0)))
        self.assertGreater(straight - curve, 20)
        png = base64.b64encode(tg_render.render(_chart(LINE))).decode()
        on, off = _child(_PIXELS, [[png, (x - 1, y - 1, x + 2, y + 2), [COLOR["accent"]]] for y in (curve, straight)])
        self.assertGreater(on[0][0], 0)
        self.assertEqual(off[0][0], 0)

    def test_bars_stand_side_by_side_in_series_colours(self) -> None:
        body = json.dumps({"type": "bar", "title": "T", "labels": ["a", "b"],
                           "series": [{"name": n, "values": [2, -1]} for n in "ABCD"]})
        (_, fills, *_), = _drawn(body)
        self.assertEqual([f[4] for f in fills[::2]], [COLOR[k] for k in ("accent", "ok", "needs_you", "link")])
        up, down = fills[::2], fills[1::2]
        for a, b in zip(up, up[1:]):
            self.assertAlmostEqual(a[0] + a[2], b[0], places=3)
        self.assertAlmostEqual(down[0][0] - (up[-1][0] + up[-1][2]), up[0][2], places=3)  # one bar width between groups
        self.assertAlmostEqual(up[0][1] + up[0][3], down[0][1], places=3)  # both start at the zero line
        png = tg_render.render(_chart(body))
        seen, = _child(_PIXELS, [[base64.b64encode(png).decode(), PLOT, [f[4] for f in up]]])
        self.assertTrue(all(count > 1000 for count, *_ in seen), seen)

    def test_legend_only_for_more_than_one_series(self) -> None:
        name = "il il il il il il il il il"  # 26 characters, and there is room
        two = json.dumps({"type": "bar", "title": "T", "labels": ["a"],
                          "series": [{"name": name, "values": [1]}, {"name": "W" * 40, "values": [2]}]})
        (alone, _, no_dots, _), (both, _, dots, _) = _drawn(_body([1], name=name), two)
        self.assertNotIn(name, [t[0] for t in alone])
        self.assertEqual(no_dots, [])
        self.assertEqual([t[5] for t in both if t[0] == name], [COLOR["text2"]])
        self.assertTrue([t for t in both if t[0].startswith("W") and t[0].endswith("…")])
        self.assertEqual([d[3] for d in dots], [COLOR["accent"], COLOR["ok"]])

    def test_heading_texts_and_their_colours(self) -> None:
        title = "Ocak ile Mart arasi toplam gelir"
        bodies = [json.dumps({**json.loads(_body([1], headline=6, delta=d, range_label="Q1")), "title": title}) for d in (2, -2, 0)]
        for (texts, *_), tone in zip(_drawn(*bodies), ("ok", "needs_you", "text2"), strict=True):
            look = {t[0]: t for t in texts}
            self.assertEqual(look[title][5], COLOR["secondary"])  # whole: it fits
            self.assertEqual(look["Q1"][5:7], [COLOR["muted"], "right"])
            self.assertEqual([look["6"][5], look["6"][8]], [COLOR["text1"], "DemiBold"])
            delta = next(t for t in texts if t[0] in ("+2", "-2") or t[0] == "0" and t[1] > 0)
            self.assertEqual(delta[5], COLOR[tone])
            self.assertGreater(delta[1], look["6"][1] + look["6"][3])
        (plain, *_), = _drawn(_body([1]))
        self.assertEqual([t[0] for t in plain if t[2] < 120], ["T"])  # nothing is made up when the block has none

    def test_grid_is_dashed_and_axis_texts_are_quiet(self) -> None:
        (texts, _, _, lines), = _drawn(_body([3], ["ay"]))
        self.assertEqual({tuple(line[4:]) for line in lines}, {(COLOR["grid"], "CustomDashLine")})
        self.assertEqual(len(lines), len(_ticks(texts)))
        self.assertEqual({t[5] for t in texts if t[1] == 0 or t[0] == "ay"}, {COLOR["text3"]})

    def test_table_columns_follow_the_window(self) -> None:
        parsed = md_blocks.parse("| ad | b | c | d |\n|:--|:-:|--:|---|\n| x | y | z | w |\n| x | y | z | w |\n").blocks[0]
        (texts, _, _, lines), (single, *_) = _child(_RECORD, [tg_render._payload(b) for b in (parsed, _table(1, 1))])
        self.assertEqual([t[6] for t in texts], ["left", "center", "right", "left"] * 3)
        self.assertEqual({tuple(t[i] for i in (5, 8, 9)) for t in texts[:4]}, {(COLOR["text3"], "DemiBold", "MixedCase")})
        self.assertEqual([(t[5], t[8]) for t in texts[4:8]], [(COLOR["text1"], "Medium")] + [(COLOR["text_soft"], "Normal")] * 3)
        self.assertEqual(single[1][5], COLOR["text_soft"])  # one column alone is no row name
        self.assertEqual([line[4] for line in lines], [COLOR["line1"]] * 2)  # above each body row

    def test_a_table_header_is_drawn_as_written(self) -> None:
        for head in (["mW", "MW"], ["Ay", "Satış"], ["ı", "I", "i", "İ"], ["ß", "SS"]):
            with self.subTest(head=head):
                source = f"| {' | '.join(head)} |\n{'| --- ' * len(head)}|\n{'| x ' * len(head)}|"
                (texts, *_), = _child(_RECORD, [tg_render._payload(md_blocks.parse(source).blocks[0])])
                self.assertEqual([(t[0], t[9]) for t in texts[:len(head)]], [(text, "MixedCase") for text in head])

    def test_table_draws_a_text_over_24_characters_shortened(self) -> None:
        head, cell = "i" * 25, "l" * 60  # narrow: the column has room for all of it
        table = Block("table", header=(_cell(head), _cell("i" * 24)), rows=((_cell(cell), _cell("l" * 24)),))
        (texts, *_), = _child(_RECORD, [tg_render._payload(table)])
        self.assertEqual([t[0] for t in texts], ["i" * 23 + "…", "i" * 24, "l" * 23 + "…", "l" * 24])

    def test_table_odd_alignment_is_left_and_the_most_rows_are_all_drawn(self) -> None:
        cells = _table(2, 40)
        for align in ((), ("right",), ("odd", "left", "right")):
            with self.subTest(align=align):
                spec = tg_render._payload(Block("table", header=cells.header, rows=cells.rows, align=align))
                self.assertEqual(spec["align"], ["right" if align == ("right",) else "left", "left"])
        (texts, *_), = _child(_RECORD, [tg_render._payload(cells)])
        self.assertEqual(len(texts), 82)
        self.assertLess(max(t[2] for t in texts) + 52, _size(tg_render.render(cells))[1])

    def test_table_row_grows_with_the_lines_of_its_cells(self) -> None:
        one, more = (_csv(f'h,k\n"{cell}",x\nlast,y') for cell in ("one", "one\ntwo\nthree\nfour"))
        (_, _, _, short), (texts, _, _, lines) = _child(_RECORD, [tg_render._payload(b) for b in (one, more)])
        at = {t[0]: t for t in texts}
        self.assertEqual([t[0] for t in texts], ["h", "k", "one", "two", "three", "four", "x", "last", "y"])
        self.assertEqual([at[t][2] - at["one"][2] for t in ("two", "three", "four", "x")], [30, 60, 90, 0])  # x is at the top
        self.assertEqual([b[1] - a[1] for a, b in zip(short, lines, strict=True)], [0, 90])  # the next row starts lower
        self.assertEqual(at["last"][2], lines[1][1])
        self.assertEqual([_size(tg_render.render(b))[1] for b in (one, more)], [216, 306])

    def test_table_lines_are_all_in_the_picture(self) -> None:
        """Pixels: each line of the cell has ink of its own, also after blank lines."""
        for cell, rows in (("H\nH\nH\nH", (0, 1, 2, 3)), ("H\n\n\n\nH", (0, 4)), ("H\u2029\u2029H", (0, 2))):
            with self.subTest(cell=cell):
                png = base64.b64encode(tg_render.render(_csv(f'k\n"{cell}"'))).decode()
                areas = [(30, 100 + 30 * n, 540, 128 + 30 * n) for n in range(max(rows) + 1)]
                found = _child(_PIXELS, [[png, area, [COLOR["text_soft"]]] for area in areas])
                self.assertEqual(tuple(n for n, (hit,) in enumerate(found) if hit and hit[0] > 10), rows)

    def test_table_breaks_lines_where_the_window_does(self) -> None:
        cases = {"a\r\nb": ["a", "b"], "a\rb": ["a", "b"], "a\u2028b\u2029c": ["a", "b", "c"], "a\n\rb": ["a", "", "b"],
                 "a\tb": ["a b"], "a\x9cb": ["a b"], "a\x0bb": ["a\x0bb"], "a\n": ["a", ""], "": [""],
                 "a\ufdd0b\ufdd1c": ["a", "b", "c"]}
        tables = [Block("table", header=(_cell(text),), rows=((_cell(text),),)) for text in cases]
        for want, (texts, *_) in zip(cases.values(), _child(_RECORD, [tg_render._payload(b) for b in tables]), strict=True):
            with self.subTest(want=want):
                self.assertEqual([t[0] for t in texts], want * 2)  # the header row too

    def test_table_wraps_a_line_wider_than_its_column(self) -> None:
        cells = [["WWW WWW WWW WWW"] + ["x"] * 7, ["W" * 20] + ["x"] * 7, ["WW " + "W" * 9] + ["x"] * 7]
        blocks = [Block("table", header=tuple(_cell(f"h{c}") for c in range(8)), rows=(tuple(map(_cell, row)),)) for row in cells]
        (words, *_), (solid, *_), (mixed, *_) = _child(_RECORD, [tg_render._payload(b) for b in blocks])
        first = [[t for t in texts if t[1] < 100][1:] for texts in (words, solid, mixed)]
        self.assertEqual([t[0] for t in first[0]], ["WWW"] * 4)  # at the blanks
        self.assertGreater(len(first[1]), 3)
        self.assertEqual("".join(t[0] for t in first[1]), "W" * 20)  # anywhere in a long word, nothing lost
        self.assertEqual([first[2][0][0], "".join(t[0] for t in first[2][1:])], ["WW", "W" * 9])
        for texts in first:
            self.assertEqual([t[2] - texts[0][2] for t in texts], [30 * n for n in range(len(texts))])
            self.assertTrue(all(t[4] <= t[3] for t in texts), texts)

    def test_table_too_tall_ends_its_long_cells_with_an_ellipsis(self) -> None:
        lines = [f"n{n}" for n in range(200)]
        tall = Block("table", header=(_cell("h"), _cell("k")), rows=((_cell("\n".join(lines)), _cell("a\nb")),))
        many = _table(2, 40, "p\nq\nr")
        (one, *_), (forty, *_) = _child(_RECORD, [tg_render._payload(b) for b in (tall, many)])
        shown = [t[0] for t in one if t[0].startswith("n")]
        self.assertEqual(shown[:-1], lines[:len(shown) - 1])
        self.assertEqual(shown[-1], lines[len(shown) - 1] + "…")
        self.assertEqual([t[0] for t in one if t[0] in ("a", "b")], ["a", "b"])  # a short cell stays whole
        self.assertEqual([t[0] for t in forty], ["h0", "h1"] + ["p…"] * 80)
        for block, texts in ((tall, one), (many, forty)):
            height = _size(tg_render.render(block))[1]
            self.assertLessEqual(height, tg_render.MAX_HEIGHT)
            self.assertLessEqual(max(t[2] for t in texts) + 52, height)
        self.assertGreater(_size(tg_render.render(tall))[1], tg_render.MAX_HEIGHT - 30)  # no line that fits is cut

    def test_chart_texts_are_one_line(self) -> None:
        for gap in ("\n\n\n\n", "\r\n", " \t ", "\u2028", "\u2029\n", "\x9c"):
            with self.subTest(gap=gap):
                body = json.loads(_body([1, 2], [f"C{gap}D", "x"], name=f"E{gap}F", headline=6, range_label=f"G{gap}H"))
                body["title"] = f"A{gap}B"
                body["series"].append({"name": "s2", "values": [3, 4]})  # two series: a legend
                (texts, *_), = _drawn(json.dumps(body))
                names = [t[0] for t in texts]
                for want in ("A B", "C D", "E F", "G H"):
                    self.assertIn(want, names)
                self.assertFalse([n for n in names if "\n" in n or "  " in n])

    def test_chart_axis_texts_are_one_line(self) -> None:
        (texts, *_), = _drawn(_body([1.5, -2e6], ["a", "b"]))
        self.assertGreater(len(_ticks(texts)), 2)
        self.assertEqual([t for t in _ticks(texts) if t != " ".join(t.split()) or not t], [])

    def test_chart_title_with_line_breaks_has_ink(self) -> None:
        body = json.dumps({**json.loads(_body([1])), "title": "A\n\n\n\nB"})
        png = base64.b64encode(tg_render.render(_chart(body))).decode()
        ((hit,),) = _child(_PIXELS, [[png, (30, 20, 500, 75), [COLOR["secondary"]]]])
        self.assertGreater(hit[0], 20)

    def test_numbers_do_not_use_the_decimal_context_of_the_caller(self) -> None:
        block = _chart(_body([12345, 0.123456789], headline=1234567, delta=-98765))
        want = tg_render._payload(block)
        with localcontext() as context:
            context.prec, context.Emax, context.traps[Inexact] = 3, 3, True
            self.assertEqual(tg_render._payload(block), want)
            self.assertIsInstance(tg_render.render(block), bytes)
        self.assertEqual(want["series"][0]["values"], [12345, 0.123456789])


RED = svg('<rect width="100%" height="100%" fill="red"/>', 'viewBox="0 0 20 10"')
_SAYS = "import os,sys;out=sys.stdout.buffer;out.write(bytes.fromhex(sys.argv[1]));out.flush();os._exit(int(sys.argv[2]))"


class TgRenderSvgTests(unittest.TestCase):
    """CHATPIC1: the .svg of a chart is checked here and drawn in the child; whatever the child does, the caller goes on."""

    def drawn(self, data: bytes, width: int):
        """One picture of the real child, with the longest time there is, for a busy computer."""
        out = tg_render.render_svg(data, width, timeout_s=tg_render.MAX_TIMEOUT_S)
        self.assertIsInstance(out, bytes, str(out)[:80])
        self.assertTrue(svg_check.whole_png(out))
        image = QImage.fromData(out, "PNG")
        self.assertEqual((image.width(), image.height()), _size(out))
        return image

    def child_says(self, png_bytes: bytes, code: int = 0):
        """The answer when the child writes these bytes and ends with this code."""
        with mock.patch.object(tg_render, "_CHILD", (sys.executable, "-c", _SAYS, png_bytes.hex(), str(code))):
            return tg_render.render_svg(RED, 9, timeout_s=tg_render.MAX_TIMEOUT_S)

    def gone(self, spawned: _Spawned, count: int) -> None:
        """Every child has ended and its folder is removed."""
        self.assertEqual(len(spawned.calls), count)
        for proc, kwargs in spawned.calls:
            self.assertIsNotNone(proc.poll())
            self.assertFalse(Path(kwargs["cwd"]).exists())

    def test_a_plain_chart_is_drawn(self) -> None:
        spawned = _Spawned()
        with mock.patch.object(tg_render.subprocess, "Popen", spawned):
            image = self.drawn(CHART, 900)
        self.assertEqual((image.width(), image.height()), (900, 450))
        self.assertEqual(image.pixelColor(2, 2), QColor("white"))
        bar, ring, path = (image.pixelColor(*at) for at in ((120, 300), (540, 225), (802, 80)))
        self.assertGreater(bar.blue(), bar.red() + 60)
        self.assertEqual(ring, QColor("#e67e22"))
        self.assertGreater(path.blue(), path.red())
        self.gone(spawned, 1)
        self.assertEqual(spawned.calls[0][1]["creationflags"], tg_render.NO_CONSOLE_WINDOW)
        self.assertEqual(spawned.calls[0][1]["stderr"], subprocess.DEVNULL)  # nothing of the file is said here

    def test_neg_unchecked_drawing_starts_no_child(self) -> None:
        cases = [("element", svg("<script/>")), ("bad_data", RED.decode()), ("doctype", b"<!DOCTYPE svg>" + RED),
                 ("size", FLAT), ("size", FAR_AWAY), *((None, data) for data in MISPLACED)]
        with mock.patch.object(tg_render.subprocess, "Popen", side_effect=AssertionError("started")):
            for code, data in cases:
                out = tg_render.render_svg(data, 900)
                self.assertIsInstance(out, Refused)
                self.assertIn(out.reason, svg_check.CODES)
                self.assertIn(code, (None, out.reason))

    def test_neg_bad_width_and_bad_time_start_no_child(self) -> None:
        with mock.patch.object(tg_render.subprocess, "Popen", side_effect=AssertionError("started")):
            for width in (0, -1, True, 100.0, "100", None, [], math.nan):
                self.assertEqual(tg_render.render_svg(RED, width), Refused("bad_width"), repr(width))
            for limit in (0, -1, True, math.nan, math.inf, "1", None, tg_render.MAX_TIMEOUT_S + 1):
                self.assertEqual(tg_render.render_svg(RED, 9, timeout_s=limit), Refused("bad_timeout"), repr(limit))

    def test_neg_child_that_dies_is_refused(self) -> None:
        self.assertEqual(self.child_says(png()), png())  # the stand-in works when it ends well
        for code in (1, -1073741819, -1073740791):  # an error, an access violation, a broken stack
            for left in (b"", png()[:20], png()):
                self.assertEqual(self.child_says(left, code), Refused("render_failed"), code)

    def test_neg_child_that_hangs_is_ended_in_time(self) -> None:
        spawned = _Spawned()
        with mock.patch.object(tg_render, "_CHILD", (sys.executable, "-c", "import time; time.sleep(600)")), \
                mock.patch.object(tg_render.subprocess, "Popen", spawned):
            self.assertEqual(tg_render.render_svg(RED, 9, timeout_s=0.5), Refused("timeout"))
        self.gone(spawned, 1)

    def test_neg_child_that_writes_no_whole_png_is_refused(self) -> None:
        for left in (b"", b"GIF89a", png()[:-1], png()[1:], png() + b"\0", png(1601, 9), png(9, 1601), png(0, 9)):
            self.assertEqual(self.child_says(left), Refused("render_failed"), left[:30])

    def test_neg_file_over_the_cap_is_never_read(self) -> None:
        with mock.patch.object(svg_check, "MAX_PNG_BYTES", 100), \
                mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read")):
            self.assertEqual(self.child_says(png(more=bytes(100))), Refused("render_failed"))

    def test_neg_no_folder_or_no_process_is_refused(self) -> None:
        for where, name in ((tg_render, "TemporaryDirectory"), (tg_render.subprocess, "Popen")):
            with mock.patch.object(where, name, side_effect=OSError("SECRETWORD")):
                self.assertEqual(tg_render.render_svg(RED, 9), Refused("render_failed"))

    def test_the_two_drawings_of_the_review_leave_the_caller_alive(self) -> None:
        """With no gate at all Qt gets them in the real child, which may draw, die or hang; here it is an answer in time."""
        spawned = _Spawned()
        with mock.patch.object(svg_check, "check", lambda data: data), \
                mock.patch.object(tg_render.subprocess, "Popen", spawned):
            for data in (FLAT, FAR_AWAY):
                out = tg_render.render_svg(data, 300, timeout_s=3)
                self.assertTrue(out in (Refused("timeout"), Refused("render_failed")) or svg_check.whole_png(out))
        self.gone(spawned, 2)
        self.assertEqual(self.drawn(RED, 20).pixelColor(9, 5), QColor("red"))

    def test_neg_drawing_that_qt_cannot_load_is_refused(self) -> None:
        with mock.patch.object(svg_check, "check", lambda data: data):
            out = tg_render.render_svg(b"no svg", 9, timeout_s=tg_render.MAX_TIMEOUT_S)
        self.assertEqual(out, Refused("render_failed"))

    def test_the_child_gets_only_what_the_check_wrote(self) -> None:
        with mock.patch.object(svg_check, "check", return_value=RED) as looked, \
                mock.patch.object(tg_render, "_run_child", return_value=png()) as child:
            self.assertEqual(tg_render.render_svg(b"<svg/>", 10**9), png())
        looked.assert_called_once_with(b"<svg/>")
        child.assert_called_once_with({"kind": "svg", "text": RED.decode(), "width": 1600}, tg_render.TIMEOUT_S)

    def test_picture_stays_in_the_pixel_cap(self) -> None:
        for box, width, size in (("0 0 999999 999999", 10**9, (1600, 1600)), ("0 0 10 40", 1600, (400, 1600)),
                                 ("0 0 40 10", 5000, (1600, 400)), ("0 0 200 10", 1600, (1600, 80)),
                                 ("0 0 10 200", 1600, (80, 1600)), ("0 0 200 10", 1, (1, 1))):
            image = self.drawn(svg("<rect/>", f'viewBox="{box}"'), width)
            self.assertEqual((image.width(), image.height()), size, box)

    def test_the_new_text_draws_the_same_picture(self) -> None:
        body = ('<g font-size="20" stroke-width="3" stroke="black"><text x="5" y="30">a<tspan fill="red" font-size="9">b'
                '</tspan>c</text><path d="M0 40L90,50"/></g><circle cx="50%" cy="70" r="9px" stroke="blue"/>')
        for data in (CHART, svg(body)):
            with mock.patch.object(svg_check, "check", lambda same: same):
                wanted = self.drawn(data, 400)
            self.assertEqual(self.drawn(data, 400), wanted)

    def test_page_is_white_and_edges_are_smooth(self) -> None:
        page = self.drawn(svg("", 'viewBox="0 0 9 9"'), 9)
        self.assertEqual({page.pixelColor(x, y).name() for x in range(9) for y in range(9)}, {"#ffffff"})
        ring = self.drawn(svg('<circle cx="50" cy="50" r="40"/>'), 100)
        self.assertGreater(len({ring.pixel(x, y) for x in range(100) for y in range(100)}), 2)

    def test_only_the_small_svg_profile_is_switched_on(self) -> None:
        """An empty mask hides what it is put on, in the full profile alone."""
        with mock.patch.object(svg_check, "check", lambda data: data):
            image = self.drawn(svg('<mask id="m"/><rect width="100" height="100" fill="red" mask="url(#m)"/>'), 20)
        self.assertEqual(image.pixelColor(9, 9), QColor("red"))

    def test_callers_side_by_side_get_their_own_picture(self) -> None:
        got, start = {}, threading.Barrier(4)
        names = ("red", "blue", "lime", "black")

        def work(name: str) -> None:
            start.wait(30)
            got[name] = tg_render.render_svg(RED.replace(b"red", name.encode()), 20, timeout_s=tg_render.MAX_TIMEOUT_S)

        workers = [threading.Thread(target=work, args=(name,), daemon=True) for name in names]
        for one in workers:
            one.start()
        for one in workers:
            one.join(120)
        self.assertEqual(sorted(got), sorted(names))
        for name, out in got.items():
            self.assertIsInstance(out, bytes)
            self.assertEqual(QImage.fromData(out, "PNG").pixelColor(9, 5), QColor(name))

    def test_qtsvg_is_imported_in_the_child_only(self) -> None:
        code = ("import sys; from jarvis.face import svg_paint, tg_render; from jarvis.face.svg_check import check; "
                "tg_render.render_svg(b'', 9); print([name for name in sys.modules if 'QtSvg' in name])")
        run = subprocess.run([sys.executable, "-c", code], cwd=tg_render.ROOT, capture_output=True, text=True,
                             timeout=120, check=True, creationflags=tg_render.NO_CONSOLE_WINDOW)
        self.assertEqual(run.stdout.strip(), "[]")
        found = []
        for path in sorted((tg_render.ROOT / "jarvis").rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "QtSvg" not in source and "QSvg" not in source:
                continue
            tree = ast.parse(source)
            inside = {id(node) for work in ast.walk(tree) if isinstance(work, ast.FunctionDef) and work.name == "_draw"
                      for node in ast.walk(work)}
            found += [(path.name, id(node) in inside) for node in ast.walk(tree)
                      if isinstance(node, (ast.Import, ast.ImportFrom)) and "QtSvg" in ast.unparse(node)]
        self.assertEqual(found, [("tg_render.py", True)])


if __name__ == "__main__":
    unittest.main()
