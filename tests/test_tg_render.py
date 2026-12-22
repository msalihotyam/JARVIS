"""TGRENDER1: a large table or chart Block as one PNG, drawn in a short-lived offscreen Qt child process."""
from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis.face import md_blocks, tg_render
from jarvis.face.md_blocks import Block, Inline
from jarvis.face.tg_render import Refused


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


# Runs _draw in a child with a QPainter that notes each text (box, measured width) and each filled box.
_RECORD = """
import json, sys
from PySide6 import QtGui
from jarvis.face import tg_render
class Painter(QtGui.QPainter):
    def drawText(self, box, flags, text):
        texts.append([text, box.x(), box.y(), box.width(), self.fontMetrics().horizontalAdvance(text)])
        super().drawText(box, flags, text)
    def fillRect(self, box, color):
        fills.append([box.x(), box.y(), box.width(), box.height()])
        super().fillRect(box, color)
QtGui.QPainter = Painter
out = []
for spec in json.load(sys.stdin):
    texts, fills = [], []
    tg_render._draw(spec)
    out.append([texts, fills])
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


def _drawn(*bodies: str) -> list:
    return _child(_RECORD, [tg_render._payload(_chart(body)) for body in bodies])


class TgRenderTextTests(unittest.TestCase):
    """TGRENDER1RLFIX2: the numbers and labels as they reach the painter."""

    def test_neg_headline_and_delta_are_never_shortened(self) -> None:
        cases = [({"headline": 1234567, "unit": "TL"}, "₺1.234.567,00"),
                 ({"headline": 1000001, "unit": "count"}, "1.000.001"),
                 ({"headline": 123456.78, "unit": "USD"}, "$123.456,78"),
                 ({"delta": 34567.89, "unit": "TL"}, "+₺34.567,89"),
                 ({"delta": -1234567.5}, "-1.234.567,5"),
                 ({"headline": 0, "delta": 0, "unit": "%"}, "0,0% 0,0%"),
                 ({"headline": 12.5, "delta": -3, "range_label": "Q1", "unit": "ms"}, "12,5 ms -3 ms Q1")]
        for (extra, want), (texts, _) in zip(cases, _drawn(*(_body([1], **extra) for extra, _ in cases)), strict=True):
            with self.subTest(want=want):
                self.assertEqual(texts[1][0], want)

    def test_neg_every_text_fits_its_box_on_the_image(self) -> None:
        wide = "W" * 40
        bodies = [_body([1234567.0, 2.0], unit="TL"), _body([-9.9e20, 9.9e20], unit="USD"), _body([-1.7e308, 1.7e308]),
                  _body([0.001, 0.0002], kind="line"), _body([1.0] * 50, labels=[wide] * 50, name=wide, range_label=wide,
                                                           headline=-9.9e20, delta=-9.9e20, unit="TL"),
                  _body([5.0] * 11, labels=[wide] * 11)]
        for body, (texts, _) in zip(bodies, _drawn(*bodies), strict=True):
            for text, x, _y, width, advance in texts:
                with self.subTest(body=body[:60], text=text):
                    self.assertLessEqual(advance, width)
                    self.assertGreaterEqual(x, 0)
                    self.assertLessEqual(x + width, tg_render.WIDTH)

    def test_neg_axis_numbers_are_in_full(self) -> None:
        (money, _), (count, _) = _drawn(_body([1234567.0], unit="TL"), _body([1], unit="count"))
        self.assertEqual([t[0] for t in money[2:6]], ["₺0,00", "₺500.000,00", "₺1.000.000,00", "₺1.500.000,00"])
        self.assertEqual([t[0] for t in count[2:6]], ["0", "1", "2", "3"])

    def test_neg_huge_and_tiny_ranges_still_draw_bars_inside_the_plot(self) -> None:
        top = 1.7976931348623157e308
        ranges = ([-1e308, 1e308], [-top, top], [top, 1.0], [-top, -1.0], [1e-300, 2e-300])
        for values, (texts, fills) in zip(ranges, _drawn(*map(_body, ranges)), strict=True):
            with self.subTest(values=values):
                self.assertGreater(max(h for _, _, _, h in fills[:2]), 100)
                self.assertTrue(all(139 <= y and y + h <= 581 for _, y, _, h in fills[:2]))
                self.assertGreaterEqual(len([t for t in texts if t[1] == 0]), 4)
        (_, zero), = _drawn(_body([5e-324, 0]))
        self.assertTrue(all(h < 1 for _, _, _, h in zero[:2]))

    def test_neg_cut_labels_end_in_an_ellipsis(self) -> None:
        label, wide = "Subat ayi toplam ciro", "W" * 40
        few, many, top = (texts for texts, _ in _drawn(
            _body([1, 2], labels=[label, "b"]), _body([1.0] * 20, labels=[label] * 20), _body([1], headline=1, range_label=wide)))
        self.assertIn(label, [t[0] for t in few])  # there is room: nothing is cut
        cut = [t[0] for t in many if t[0].startswith("Su")]
        self.assertEqual(len(cut), 10)
        for text in [*cut, top[1][0]]:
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
        theirs = _child(_WINDOW, [code, [["fmt", c] for c in fmts] + [["ticks", c] for c in ranges]])
        ours = [tg_render._fmt(*c) for c in fmts] + [list(tg_render._grid(*c)) for c in ranges]
        for call, mine, want in zip(fmts + ranges, ours, theirs, strict=True):
            with self.subTest(call=call):
                if isinstance(want, str):
                    self.assertEqual(mine, want)
                else:
                    self.assertEqual(mine[:2], want[:2])
                    self.assertAlmostEqual(mine[2] / want[2], 1.0, places=12)


if __name__ == "__main__":
    unittest.main()
