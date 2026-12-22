"""TGRENDER1: a large table or chart Block as one PNG, drawn in a short-lived offscreen Qt child process."""
from __future__ import annotations

import json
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


if __name__ == "__main__":
    unittest.main()
