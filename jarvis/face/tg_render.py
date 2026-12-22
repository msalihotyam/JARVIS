"""TGRENDER1 phone image layer: a large table or chart block drawn as one PNG for the phone.

render(block) checks the Block against the md_blocks caps, then against the phone caps (40 rows x 8 columns),
then draws it in one short-lived child process on the offscreen Qt platform, inside a temporary directory that
is removed afterwards. A refused block, a failed child or a child past the timeout gives a Refused record,
never a partial image. Nothing is sent from here and nothing touches the network.
"""
from __future__ import annotations

import json
import os
import subprocess  # nosec B404 - starts only this module as its own child
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from jarvis.face import md_blocks

WIDTH = 1080
MAX_HEIGHT = 2400
CHART_HEIGHT = 720
MAX_ROWS = 40
MAX_COLS = 8
ELIDE = 24
TIMEOUT_S = 10.0
MAX_TIMEOUT_S = 60.0
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ROOT = Path(__file__).resolve().parents[2]
_CHILD = (sys.executable, "-B", "-m", "jarvis.face.tg_render")  # -B: the child leaves no __pycache__ behind
NO_CONSOLE_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class Refused:
    reason: str


def _plain(cell) -> str:
    return "".join(inline.text for inline in cell)


def _table(block) -> dict | Refused:
    try:
        header = [_plain(cell) for cell in block.header]
        rows = [[_plain(cell) for cell in row] for row in block.rows]
    except (TypeError, AttributeError):
        return Refused("bad_block")  # a cell is not inline text
    cells = header + [text for row in rows for text in row]
    if not header:
        return Refused("bad_block")  # no header
    if len(header) > md_blocks.MAX_TABLE_COLS:
        return Refused("bad_block")  # md cap: columns
    if len(rows) > md_blocks.MAX_TABLE_ROWS:
        return Refused("bad_block")  # md cap: rows
    if any(len(row) != len(header) for row in rows):
        return Refused("bad_block")  # ragged row
    if any(len(text) > md_blocks.MAX_CELL_CHARS for text in cells):
        return Refused("bad_block")  # md cap: cell chars
    if len(header) > MAX_COLS:
        return Refused("oversize")  # phone cap: columns
    if len(rows) > MAX_ROWS:
        return Refused("oversize")  # phone cap: rows
    return {"kind": "table", "header": header, "rows": rows}


def _num(value) -> str:
    """The shortest JSON spelling of a finite number; infinity and NaN give text that json.loads refuses."""
    if type(value) not in (int, float):
        raise TypeError("not a number")  # a bool would compare equal to 1.0
    number = Decimal(repr(float(value))).normalize()
    sign, digits, exponent = number.as_tuple()
    return min(format(number, "f"), f"{'-' * sign}{''.join(map(str, digits))}e{exponent}", key=len)


def _fence(doc: dict) -> str:
    """The shortest chart fence of doc, so a block read from a fence near the byte cap is never over it here."""
    def dumps(value) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    series = ",".join(f'{{"name":{dumps(one["name"])},"values":[{",".join(map(_num, one["values"]))}]}}' for one in doc["series"])
    fields = [f'"{key}":{_num(value) if key in ("headline", "delta") else dumps(value)}'
              for key, value in doc.items() if key != "series"]
    return "{" + ",".join([*fields, f'"series":[{series}]']) + "}"


def _chart(block) -> dict | Refused:
    try:
        doc = {"type": block.chart, "title": block.title, "labels": list(block.labels),
               "series": [{"name": name, "values": list(values)} for name, values in block.series]}
        doc.update({key: getattr(block, key) for key in sorted(md_blocks.CHART_OPTIONAL) if getattr(block, key) not in (None, "")})
        text = _fence(doc)
    except (TypeError, ValueError, AttributeError, OverflowError):
        return Refused("bad_block")  # chart fields are not JSON-clean
    # The fence validator is the one source of the chart caps: the block must be exactly what it would build.
    if md_blocks._chart(text, "chart") != block:
        return Refused("bad_block")  # chart differs from what its fence would build
    return {"kind": "chart", **doc}


def _payload(block) -> dict | Refused:
    if not isinstance(block, md_blocks.Block):
        return Refused("bad_block")  # not a Block
    if block.kind == "table":
        return _table(block)
    if block.kind == "chart":
        return _chart(block)
    return Refused("bad_block")  # neither a table nor a chart


def render(block, timeout_s: float = TIMEOUT_S) -> bytes | Refused:
    """PNG bytes of a table or chart Block, or Refused(reason): bad_block, oversize, bad_timeout, timeout, render_failed."""
    spec = _payload(block)
    if isinstance(spec, Refused):
        return spec
    if type(timeout_s) not in (int, float) or not 0 < timeout_s <= MAX_TIMEOUT_S:
        return Refused("bad_timeout")  # wrong type, NaN, zero, negative or too long: no child is started
    try:
        out = _run_child(spec, timeout_s)
    except (OSError, subprocess.TimeoutExpired):  # temp dir, spec or PNG file, child start, or a child not reaped
        return Refused("render_failed")
    if isinstance(out, bytes) and not out.startswith(PNG_SIGNATURE):
        return Refused("render_failed")  # child wrote no PNG
    return out


def _run_child(spec: dict, timeout_s: float) -> bytes | Refused:
    """What one child wrote on stdout, or Refused; file and process errors are raised for render to refuse."""
    with TemporaryDirectory(prefix="tg_render_") as tmp:
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(ROOT), "TEMP": tmp, "TMP": tmp}
        source, target = Path(tmp) / "spec.json", Path(tmp) / "out.png"
        source.write_bytes(json.dumps(spec).encode("utf-8"))
        with source.open("rb") as stdin, target.open("wb") as stdout:  # the child keeps its own handles
            proc = subprocess.Popen(list(_CHILD), stdin=stdin, stdout=stdout, stderr=subprocess.DEVNULL,  # nosec B603
                                    cwd=tmp, env=env, creationflags=NO_CONSOLE_WINDOW)
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return Refused("timeout")
        finally:
            if proc.poll() is None:  # timeout or any other error: never leave the child running
                proc.kill()
                proc.wait(timeout=5)  # reap it, so its files are closed before the directory goes
        if proc.returncode != 0:
            return Refused("render_failed")  # child exited nonzero
        return target.read_bytes()


def _fmt(value: float, unit: str, places: int = 2) -> str:
    """The window's number text (Blocks.qml fmt): "." groups thousands, "," marks decimals, exponent only from 1e21."""
    size = abs(value)
    if size == float("inf"):
        return ""  # the outermost tick of a range near the float limit
    fixed = {"TL": 2, "USD": 2, "%": 1, "x": 1}.get(unit)
    if size < 1e21:
        step = Decimal(1).scaleb(-(places if fixed is None else fixed))
        whole, _, frac = format(Decimal(size).quantize(step, rounding="ROUND_HALF_UP"), "f").partition(".")
        frac = frac.rstrip("0") if fixed is None else frac
        text = f"{int(whole):,}".replace(",", ".") + ("," + frac if frac else "")
    else:
        text = repr(size)
    sign = "-" if value < 0 and text.strip("0.,") else ""
    return sign + {"TL": "₺", "USD": "$"}.get(unit, "") + text + {"%": "%", "x": "x", "s": " s", "ms": " ms"}.get(unit, "")


def _signed(value: float, unit: str) -> str:
    return ("+" if value > 0 else "-" if value < 0 else "") + _fmt(abs(value), unit)


def _grid(low: float, high: float, least: float) -> tuple[float, float, float]:
    """The window's axis (Blocks.qml ticks) for low <= 0 <= high: ticks first..last times a nice 1/2/5 step.

    3 to 5 intervals; everything is counted in steps, so a range as wide as the float limit does not overflow.
    """
    if low == high:
        high = 1.0
    part = high / 5 - low / 5
    mag = 10.0 ** Decimal(repr(part)).adjusted() if part else 0.0
    for power in range(5 if mag else 0):
        for nice in (1, 2, 5):
            step = max(nice * mag * 10.0 ** power, least)
            first, last = low / step // 1, -(-high / step // 1)
            if last - first <= 5:
                return first, max(last, first + 3), step
    return (-1.0 if low < 0 else 0.0), 1.0, max(-low, high, 1.0)  # too small for a step


def _elide(text: str) -> str:
    return text if len(text) <= ELIDE else text[: ELIDE - 1] + "…"


def _draw(spec: dict) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QImage, QImageWriter, QPainter, QPen

    from jarvis.face.tokens import TOKENS

    app = QGuiApplication.instance() or QGuiApplication([])
    families = [QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(
        str(Path(__file__).with_name("fonts") / name))) for name in ("Inter-Regular.ttf", "Inter-SemiBold.ttf")]
    family = next((f[0] for f in families if f), "")
    tone = {key: QColor(value) for key, value in TOKENS["color"].items() if isinstance(value, str)}

    def font(px: int, bold: bool = False) -> QFont:
        out = QFont(family) if family else QFont()
        out.setPixelSize(px)
        out.setBold(bold)
        return out

    def fit(painter: QPainter, text: str, width: float) -> str:
        return painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, int(width))

    def table(painter: QPainter | None) -> int:
        pad, head_h, row_h = 24, 64, 52
        height = min(MAX_HEIGHT, pad * 2 + head_h + row_h * len(spec["rows"]))
        if painter is None:
            return height
        col_w = (WIDTH - pad * 2) / len(spec["header"])
        for r, row in enumerate([spec["header"], *spec["rows"]]):
            top = pad if r == 0 else pad + head_h + row_h * (r - 1)
            h = head_h if r == 0 else row_h
            back = tone["surface3"] if r == 0 else tone["surface2"] if r % 2 == 0 else tone["surface1"]
            painter.fillRect(QRectF(pad, top, WIDTH - pad * 2, h), back)  # zebra rows under a bold header
            painter.setFont(font(24, bold=r == 0))
            painter.setPen(tone["text1"])
            for c, text in enumerate(row):
                box = QRectF(pad + c * col_w + 12, top, col_w - 24, h)
                shown = fit(painter, _elide(text), box.width())
                painter.drawText(box, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), shown)
        painter.setPen(QPen(tone["line1"], 2))
        painter.drawLine(QPointF(pad, pad + head_h), QPointF(WIDTH - pad, pad + head_h))
        return height

    def chart(painter: QPainter) -> None:
        labels, series = spec["labels"], spec["series"]
        tones = [tone["accent"], tone["ok"], tone["needs_you"], tone["text2"]]
        painter.setPen(tone["text1"])
        painter.setFont(font(34, bold=True))
        painter.drawText(QRectF(40, 28, WIDTH - 80, 48), int(Qt.AlignmentFlag.AlignLeft),
                         fit(painter, _elide(spec["title"]), WIDTH - 80))
        unit = spec.get("unit", "")
        top_line = " ".join(text for text in (
            _fmt(spec["headline"], unit) if "headline" in spec else "",
            _signed(spec["delta"], unit) if "delta" in spec else "", spec.get("range_label", "")) if text)
        painter.setFont(font(24))
        painter.setPen(tone["text2"])
        painter.drawText(QRectF(40, 80, WIDTH - 80, 36), int(Qt.AlignmentFlag.AlignLeft), fit(painter, top_line, WIDTH - 80))
        values = [v for one in series for v in one["values"]]
        first, last, step = _grid(min([0.0, *values]), max([0.0, *values]), 1.0 if unit == "count" else 0.0)
        places = 0 if step >= 1 else min(10, 1 - Decimal(repr(step)).adjusted())
        ticks = [_fmt((first + k) * step, unit, places) for k in range(int(last - first) + 1)]
        painter.setFont(font(20))
        left = max(110, max(painter.fontMetrics().horizontalAdvance(text) for text in ticks) + 24)  # the widest tick fits
        plot = QRectF(left, 140, WIDTH - 40 - left, 440)
        y_of = lambda v: plot.bottom() - (v / step - first) / (last - first) * plot.height()  # noqa: E731
        for k, text in enumerate(ticks):
            y = plot.bottom() - k / (last - first) * plot.height()
            painter.setPen(QPen(tone["line1"], 1))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(tone["text2"])
            painter.drawText(QRectF(0, y - 14, plot.left() - 12, 28),
                             int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), text)
        slot = plot.width() / max(1, len(labels))
        stride = max(1, -(-len(labels) * 90 // int(plot.width())))
        room = stride * slot - 12  # up to the next drawn label, less a gap
        for i, label in enumerate(labels):
            if i % stride == 0:
                painter.drawText(QRectF(plot.left() + (i + 0.5) * slot - room / 2, plot.bottom() + 8, room, 28),
                                 int(Qt.AlignmentFlag.AlignHCenter), fit(painter, label, room))
        for s, one in enumerate(series):
            color = tones[s % len(tones)]
            if spec["type"] == "bar":
                bar_w = slot * 0.8 / len(series)
                for i, v in enumerate(one["values"]):
                    x = plot.left() + i * slot + slot * 0.1 + s * bar_w
                    painter.fillRect(QRectF(x, min(y_of(v), y_of(0)), bar_w, abs(y_of(v) - y_of(0))), color)
            else:
                painter.setPen(QPen(color, 4))
                points = [QPointF(plot.left() + (i + 0.5) * slot, y_of(v)) for i, v in enumerate(one["values"])]
                for a, b in zip(points, points[1:]):
                    painter.drawLine(a, b)
            painter.fillRect(QRectF(40 + s * 250, CHART_HEIGHT - 60, 24, 24), color)
            painter.setPen(tone["text1"])
            painter.drawText(QRectF(74 + s * 250, CHART_HEIGHT - 64, 210, 32),
                             int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), fit(painter, _elide(one["name"]), 210))

    height = table(None) if spec["kind"] == "table" else CHART_HEIGHT
    image = QImage(WIDTH, height, QImage.Format.Format_RGB32)
    image.fill(tone["base"])
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    table(painter) if spec["kind"] == "table" else chart(painter)
    painter.end()
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    QImageWriter(buffer, b"PNG").write(image)  # a failed encode leaves no PNG signature, which the parent refuses
    data = bytes(buffer.data())
    del app
    return data


def main() -> int:
    """Child entry: one JSON spec on stdin, one PNG on stdout; any error exits nonzero with nothing written."""
    data = _draw(json.loads(sys.stdin.buffer.read().decode("utf-8")))
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
