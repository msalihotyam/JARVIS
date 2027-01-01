"""TGRENDER1 phone image layer: a large table or chart block drawn as one PNG for the phone.

render(block) checks the Block against the md_blocks caps, then against the phone caps (40 rows x 8 columns),
then draws it in one short-lived child process on the offscreen Qt platform, inside a temporary directory that
is removed afterwards. A refused block, a failed child or a child past the timeout gives a Refused record,
never a partial image. Nothing is sent from here and nothing touches the network.

CHATPIC1: render_svg(data, width) draws the .svg of a chart that a model wrote in the same kind of child. svg_check goes
first and only its own text is drawn, but Qt's SVG code can still end its process or never return on a drawing that no
check foresees. So that code is loaded in the child alone, and such a drawing is one more Refused.
"""
from __future__ import annotations

import json
import os
import subprocess  # nosec B404 - starts only this module as its own child
import sys
from dataclasses import dataclass
from decimal import Context, Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from jarvis.face import md_blocks, svg_check

WIDTH = 1080
MAX_HEIGHT = 2400
CHART_HEIGHT = 720
MAX_ROWS = 40
MAX_COLS = 8
CURVE_STEPS = 24  # straight pieces per curve segment; too short to see
ELIDE = 24
TIMEOUT_S = 10.0
MAX_TIMEOUT_S = 60.0
ROW, HEAD, LINE = 52, 64, 30  # a table row and the header with one line; each more line of text adds LINE
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ROOT = Path(__file__).resolve().parents[2]
_CHILD = (sys.executable, "-B", "-m", "jarvis.face.tg_render")  # -B: the child leaves no __pycache__ behind
NO_CONSOLE_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NUMBERS = Context(prec=40)  # never the caller's context, which may round a number to a few digits
# The window breaks a line at these; Qt's drawText drops all text after \x9c, and a tab is measured wider than drawn.
_BREAKS = str.maketrans({**dict.fromkeys("\r\u2028\u2029\ufdd0\ufdd1", "\n"), "\t": " ", "\x9c": " "})


@dataclass(frozen=True)
class Refused:
    reason: str


def _first(items, cap: int) -> list:
    """The items as a list; one more than the cap is a ValueError, so an endless iterator is never read out."""
    found: list = []
    for item in items:
        if len(found) == cap:
            raise ValueError("over the md cap")
        found.append(item)
    return found


def _plain(cell) -> str:
    if not isinstance(cell, (tuple, list)) or not all(isinstance(inline, md_blocks.Inline) for inline in cell):
        raise TypeError("a cell is a tuple or list of Inline")
    return "".join(inline.text for inline in cell)


def _table(block) -> dict | Refused:
    cols = md_blocks.MAX_TABLE_COLS
    header = [_plain(cell) for cell in _first(block.header, cols)]
    rows = [[_plain(cell) for cell in _first(row, cols)] for row in _first(block.rows, md_blocks.MAX_TABLE_ROWS)]
    align = ["right" if side == "right" else "center" if side == "center" else "left" for side in _first(block.align, cols)]
    align = (align + ["left"] * len(header))[:len(header)]
    cells = header + [text for row in rows for text in row]
    if not header:
        return Refused("bad_block")  # no header
    if any(len(row) != len(header) for row in rows):
        return Refused("bad_block")  # ragged row
    if any(len(text) > md_blocks.MAX_CELL_CHARS for text in cells):
        return Refused("bad_block")  # md cap: cell chars
    if len(header) > MAX_COLS:
        return Refused("oversize")  # phone cap: columns
    if len(rows) > MAX_ROWS:
        return Refused("oversize")  # phone cap: rows
    return {"kind": "table", "header": header, "align": align, "rows": rows}


def _num(value) -> str:
    """The shortest JSON spelling of a finite number; infinity and NaN give text that json.loads refuses."""
    if type(value) not in (int, float):
        raise TypeError("not a number")  # a bool would compare equal to 1.0
    number = Decimal(repr(float(value))).normalize(_NUMBERS)
    sign, digits, exponent = number.as_tuple()
    return min(format(number, "f"), f"{'-' * sign}{''.join(map(str, digits))}e{exponent}", key=len)


def _fence(doc: dict) -> str:
    """The shortest chart fence of doc, so a block read from a fence near the byte cap is never over it here."""
    def dumps(value) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def values(one: dict) -> str:
        return ",".join("null" if value is None else _num(value) for value in one["values"])

    series = ",".join(f'{{"name":{dumps(one["name"])},"values":[{values(one)}]}}' for one in doc["series"])
    fields = [f'"{key}":{_num(value) if key in ("headline", "delta") else dumps(value)}'
              for key, value in doc.items() if key != "series"]
    return "{" + ",".join([*fields, f'"series":[{series}]']) + "}"


def _chart(block) -> dict | Refused:
    points = md_blocks.MAX_CHART_LABELS
    doc = {"type": block.chart, "title": block.title, "labels": _first(block.labels, points),
           "series": [{"name": name, "values": _first(values, points)}
                      for name, values in _first(block.series, md_blocks.MAX_CHART_SERIES)]}
    doc.update({key: getattr(block, key) for key in sorted(md_blocks.CHART_OPTIONAL) if getattr(block, key) not in (None, "")})
    text = _fence(doc)
    # The fence validator is the one source of the chart caps: the block must be exactly what it would build.
    if md_blocks._chart(text, "chart") != block:
        return Refused("bad_block")  # chart differs from what its fence would build
    if not doc["labels"]:
        return Refused("bad_block")  # the window draws no chart without labels
    texts = {key: _one_line(doc[key]) for key in ("title", "range_label") if key in doc}
    series = [{**one, "name": _one_line(one["name"])} for one in doc["series"]]
    return {"kind": "chart", **doc, **texts, "labels": [_one_line(label) for label in doc["labels"]], "series": series}


def _payload(block) -> dict | Refused:
    if not isinstance(block, md_blocks.Block):
        return Refused("bad_block")  # not a Block
    try:
        if block.kind == "table":
            return _table(block)
        if block.kind == "chart":
            return _chart(block)
    except (TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return Refused("bad_block")  # over an md cap, a cell that is not inline text, or a field that is not JSON-clean
    return Refused("bad_block")  # neither a table nor a chart


def render(block, timeout_s: float = TIMEOUT_S) -> bytes | Refused:
    """PNG bytes of a table or chart Block, or Refused(reason): bad_block, oversize, bad_timeout, timeout, render_failed."""
    spec = _payload(block)
    if isinstance(spec, Refused):
        return spec
    out = _start(spec, timeout_s)
    if isinstance(out, bytes) and not out.startswith(PNG_SIGNATURE):
        return Refused("render_failed")  # child wrote no PNG
    return out


def render_svg(data, width, timeout_s: float = TIMEOUT_S) -> bytes | Refused:
    """The .svg of a chart as PNG bytes on white, `width` pixels wide where the caps allow, or Refused(reason): a code of
    svg_check, bad_width, bad_timeout, timeout, render_failed. Whatever is given, only a MemoryError can come out."""
    checked = svg_check.check(data)
    if isinstance(checked, svg_check.Refused):
        return Refused(checked.code)
    if type(width) is not int or width < 1:
        return Refused("bad_width")  # no child is started
    out = _start({"kind": "svg", "text": checked.decode("utf-8"), "width": min(width, svg_check.MAX_SIDE)}, timeout_s)
    if isinstance(out, bytes) and not svg_check.whole_png(out):
        return Refused("render_failed")  # child wrote no whole PNG
    return out


def _start(spec: dict, timeout_s: float) -> bytes | Refused:
    if type(timeout_s) not in (int, float) or not 0 < timeout_s <= MAX_TIMEOUT_S:
        return Refused("bad_timeout")  # wrong type, NaN, zero, negative or too long: no child is started
    try:
        return _run_child(spec, timeout_s)
    except (OSError, subprocess.TimeoutExpired):  # temp dir, spec or PNG file, child start, or a child not reaped
        return Refused("render_failed")


def _run_child(spec: dict, timeout_s: float) -> bytes | Refused:
    """What one child wrote on stdout, or Refused; file and process errors are raised for render to refuse."""
    if os.pathsep in str(ROOT):
        return Refused("render_failed")  # PYTHONPATH would be split there and name a folder outside the checkout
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
        if target.stat().st_size > svg_check.MAX_PNG_BYTES:
            return Refused("render_failed")  # more than one picture can be: never read into this process
        return target.read_bytes()


def _fmt(value: float, unit: str, places: int = 2) -> str:
    """The window's number text (Blocks.qml fmt): "." groups thousands, "," marks decimals, exponent only from 1e21."""
    size = abs(value)
    if size == float("inf"):
        return ""  # the outermost tick of a range near the float limit
    fixed = {"TL": 2, "USD": 2, "%": 1, "x": 1}.get(unit)
    if size < 1e21:
        step = Decimal(1).scaleb(-(places if fixed is None else fixed), _NUMBERS)
        whole, _, frac = format(Decimal(size).quantize(step, "ROUND_HALF_UP", _NUMBERS), "f").partition(".")
        frac = frac.rstrip("0") if fixed is None else frac
        text = f"{int(whole):,}".replace(",", ".") + ("," + frac if frac else "")
    else:
        text = repr(size)
    sign = "-" if value < 0 and text.strip("0.,") else ""
    return sign + {"TL": "₺", "USD": "$"}.get(unit, "") + text + {"%": "%", "x": "x", "s": " s", "ms": " ms"}.get(unit, "")


def _signed(value: float, unit: str) -> str:
    return ("+" if value > 0 else "-" if value < 0 else "") + _fmt(abs(value), unit)


def _grid(low: float, high: float, least: float) -> tuple[float, float, float]:
    """The window's axis (Blocks.qml ticks): ticks first..last times a nice 1/2/5 step, 3 to 5 intervals.

    Everything is counted in steps, so a range as wide as the float limit does not overflow.
    """
    if low == high:
        low, high = min(low, 0.0), max(high, 0.0) if low else 1.0
    part = high / 5 - low / 5
    mag = 10.0 ** Decimal(repr(part)).adjusted() if part else 0.0
    for power in range(5 if mag else 0):
        for nice in (1, 2, 5):
            step = max(nice * mag * 10.0 ** power, least)
            first, last = low / step // 1, -(-high / step // 1)
            top = max(last, first + 3)
            if step < float("inf") and last - first <= 5 and abs(first) <= 1e15 and abs(top) <= 1e15:  # ends stay exact
                return first, top, step
    return (-1.0 if low < 0 else 0.0), 1.0, max(abs(low), abs(high), 1.0)  # no nice step


def _controls(pts: list[tuple[float, float]]) -> list[tuple[float, float, float, float]]:
    """The window's curve (Blocks.qml controls): two control points per segment; it never leaves the range of its ends."""
    slopes = [(y2 - y1) / (x2 - x1) for (x1, y1), (x2, y2) in zip(pts, pts[1:])]
    if not slopes:
        return []
    inner = [0.0 if a * b <= 0 else 2 * a * b / (a + b) for a, b in zip(slopes, slopes[1:])]
    m = [slopes[0], *inner, slopes[-1]]
    out = []
    for i, ((x1, y1), (x2, y2)) in enumerate(zip(pts, pts[1:])):
        dx = (x2 - x1) * 0.35
        out.append((x1 + dx, y1 + dx * m[i], x2 - dx, y2 - dx * m[i + 1]))
    return out


def _elide(text: str) -> str:
    return text if len(text) <= ELIDE else text[: ELIDE - 1] + "…"


def _one_line(text: str) -> str:
    """A chart text has one line: line breaks and runs of blanks become one blank."""
    return " ".join(text.translate(_BREAKS).split())


def _lines(text: str) -> list[str]:
    """The lines of a cell as the window breaks them, blank ones too; more than fit on any image are not read."""
    return [_elide(one) for one in text.replace("\r\n", "\n").translate(_BREAKS).split("\n")[:MAX_HEIGHT // LINE]]


def _draw(spec: dict) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QImage, QImageWriter, QPainter, QPen

    from jarvis.face.tokens import TOKENS

    app = QGuiApplication.instance() or QGuiApplication([])
    families = [QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(
        str(Path(__file__).with_name("fonts") / name))) for name in ("Inter-Regular.ttf", "Inter-SemiBold.ttf")]
    family = next((f[0] for f in families if f), "")
    tone = {key: QColor(value) for key, value in TOKENS["color"].items() if isinstance(value, str)}

    left_, right_, mid_ = Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignRight, Qt.AlignmentFlag.AlignHCenter
    middle = Qt.AlignmentFlag.AlignVCenter

    def font(px: int, weight: str = "Normal") -> QFont:
        out = QFont(family) if family else QFont()
        out.setPixelSize(px)
        out.setWeight(getattr(QFont.Weight, weight))
        return out

    def fit(painter: QPainter, text: str, width: float) -> str:
        return painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, int(width))

    def wrap(painter: QPainter, text: str, width: int) -> list[str]:
        """The text in pieces no wider than width: cut at a blank, or anywhere in a longer word, as in the window."""
        wide, out = painter.fontMetrics().horizontalAdvance, []
        while len(text) > 1 and wide(text) > width:
            size = next(n for n in range(1, len(text)) if wide(text[:n + 1]) > width)
            blank = text.rfind(" ", 1, size + 1)
            out.append(text[:size] if blank < 0 else text[:blank])
            text = text[size:] if blank < 0 else text[blank + 1:]
        return [*out, text]

    def cell_font(r: int, c: int) -> QFont:
        return font(24, "DemiBold" if r == 0 else "Medium" if c == 0 and len(spec["header"]) > 1 else "Normal")

    pad = 24

    def table_rows() -> list[list[list[str]]]:
        """The lines of every cell; if the table is too tall, long cells end with an ellipsis after as many as fit."""
        scratch = QImage(1, 1, QImage.Format.Format_RGB32)
        painter = QPainter(scratch)  # measures like the painter that draws, before the height of the image is known
        width, rows = int((WIDTH - pad * 2) / len(spec["header"]) - 24), []
        for r, row in enumerate([spec["header"], *spec["rows"]]):
            rows.append([])
            for c, text in enumerate(row):
                painter.setFont(cell_font(r, c))
                rows[-1].append([piece for one in _lines(text) for piece in wrap(painter, one, width)])
        painter.end()
        cap = max(len(cell) for row in rows for cell in row)
        while cap > 1 and table_height([[cell[:cap] for cell in row] for row in rows]) > MAX_HEIGHT:
            cap -= 1
        return [[cell if len(cell) <= cap else [*cell[:cap - 1], cell[cap - 1].removesuffix("…") + "…"] for cell in row]
                for row in rows]

    def row_height(r: int, row: list[list[str]]) -> int:
        return (HEAD if r == 0 else ROW) + LINE * (max(map(len, row)) - 1)

    def table_height(rows: list[list[list[str]]]) -> int:
        return pad * 2 + sum(row_height(r, row) for r, row in enumerate(rows))

    def table(painter: QPainter, rows: list[list[list[str]]]) -> None:
        cols = len(spec["header"])
        col_w = (WIDTH - pad * 2) / cols
        sides = [{"center": mid_, "right": right_}.get(side, left_) for side in spec["align"]]
        top = pad
        for r, row in enumerate(rows):
            if r > 0:
                painter.setPen(QPen(tone["line1"], 2))
                painter.drawLine(QPointF(pad, top), QPointF(WIDTH - pad, top))  # a rule above every body row
            for c, cell in enumerate(row):
                key = c == 0 and cols > 1  # the first column names the row
                painter.setFont(cell_font(r, c))
                painter.setPen(tone["text3" if r == 0 else "text1" if key else "text_soft"])
                for k, text in enumerate(cell):  # from the top of the row, as in the window
                    box = QRectF(pad + c * col_w + 12, top + LINE * k, col_w - 24, HEAD if r == 0 else ROW)
                    painter.drawText(box, int(middle | sides[c]), fit(painter, text, box.width()))
            top += row_height(r, row)

    def heading(painter: QPainter) -> None:
        """Title and range label on one line; the headline and the delta badge below it, always in full."""
        def wide(text: str) -> int:
            return painter.fontMetrics().horizontalAdvance(text) + 2

        full, unit, period = WIDTH - 80, spec.get("unit", ""), spec.get("range_label", "")
        room = full
        if period:
            painter.setFont(font(22))
            painter.setPen(tone["muted"])
            width = min(wide(period), full // 2)
            painter.drawText(QRectF(WIDTH - 40 - width, 28, width, 40), int(middle | right_), fit(painter, period, width))
            room -= width + 24
        painter.setFont(font(28, "Medium"))
        painter.setPen(tone["secondary"])
        painter.drawText(QRectF(40, 28, room, 40), int(middle | left_), fit(painter, spec["title"], room))
        head = _fmt(spec["headline"], unit) if "headline" in spec else ""
        delta = _signed(spec["delta"], unit) if "delta" in spec else ""
        painter.setFont(font(24))
        delta_w = wide(delta) + 24 if delta else 0
        x = 40.0
        if head:
            px = 44
            painter.setFont(font(px, "DemiBold"))
            while px > 20 and wide(head) + 16 + delta_w > full:  # a long number gets smaller, never cut
                px -= 2
                painter.setFont(font(px, "DemiBold"))
            painter.setPen(tone["text1"])
            painter.drawText(QRectF(x, 74, wide(head), 56), int(middle | left_), head)
            x += wide(head) + 16
        if delta:
            color = tone["ok" if spec["delta"] > 0 else "needs_you" if spec["delta"] < 0 else "text2"]
            painter.setFont(font(24))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.setOpacity(0.1)
            painter.drawRoundedRect(QRectF(x, 84, delta_w, 36), 10, 10)
            painter.setOpacity(1.0)
            painter.setPen(color)
            painter.drawText(QRectF(x + 12, 84, delta_w - 24, 36), int(middle | left_), delta)

    def bar(painter: QPainter, box: QRectF, base: float, color: QColor) -> None:
        """One bar from the baseline; its rounded end faces away from it, and a value near 0 keeps a thin mark."""
        if box.height() < 1:
            painter.fillRect(QRectF(box.x(), box.y(), box.width(), 2), color)
            return
        r = min(8.0, box.width() / 2, box.height())
        up = box.bottom() <= base
        painter.setClipRect(QRectF(0, 0, WIDTH, base) if up else QRectF(0, base, WIDTH, CHART_HEIGHT - base))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(box.adjusted(0, 0, 0, r) if up else box.adjusted(0, -r, 0, 0), r, r)  # cut at the baseline
        painter.setClipping(False)

    def line(painter: QPainter, pts: list[tuple[float, float]], plot: QRectF, color: QColor, area: bool, end: bool) -> None:
        """One unbroken curve with a dot on every point, so one point alone is seen too; the series' end stands in a halo."""
        path = [QPointF(*pts[0])]
        for (x0, y0), (ax, ay, bx, by), (x, y) in zip(pts, _controls(pts), pts[1:]):
            for t in (k / CURVE_STEPS for k in range(1, CURVE_STEPS + 1)):
                a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3
                path.append(QPointF(a * x0 + b * ax + c * bx + d * x, a * y0 + b * ay + c * by + d * y))
        if area and len(pts) > 1:  # fades from the series colour at the top of the plot to the card at its bottom
            under = [*path, QPointF(pts[-1][0], plot.bottom()), QPointF(pts[0][0], plot.bottom())]
            card, bands = tone["surface1"], int(plot.height() / 10)
            painter.setOpacity(0.28)
            painter.setPen(Qt.PenStyle.NoPen)
            for k in range(bands):
                part = (k + 0.5) / bands
                painter.setClipRect(QRectF(0, plot.top() + k * 10, WIDTH, 10))
                painter.setBrush(QColor(*(round(u + (v - u) * part) for u, v in zip(color.getRgb()[:3], card.getRgb()[:3]))))
                painter.drawPolygon(under)
            painter.setClipping(False)
            painter.setOpacity(1.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(color, 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        if len(pts) > 1:
            painter.drawPolyline(path)
        painter.setPen(Qt.PenStyle.NoPen)
        for i, point in enumerate(pts):
            last = end and i == len(pts) - 1
            halo = [(14, color, 0.28), (11, tone["surface1"], 1.0)] if last else []
            for r, fill, alpha in [*halo, (8 if last else 5, color, 1.0)]:
                painter.setOpacity(alpha)
                painter.setBrush(fill)
                painter.drawEllipse(QPointF(*point), r, r)

    def chart(painter: QPainter) -> None:
        labels, series, unit = spec["labels"], spec["series"], spec.get("unit", "")
        tones = [tone["accent"], tone["ok"], tone["needs_you"], tone["link"]]
        painter.setPen(QPen(tone["line1"], 2))
        painter.drawRect(QRectF(1, 1, WIDTH - 2, CHART_HEIGHT - 2))
        heading(painter)
        values = [v for one in series for v in one["values"] if v is not None] + ([0.0] if spec["type"] == "bar" else [])  # bars stand on 0
        first, last, step = _grid(min(values), max(values), 1.0 if unit == "count" else 0.0)
        places = 0 if step >= 1 else min(10, 1 - Decimal(repr(step)).adjusted())
        ticks = [_fmt((first + k) * step, unit, places) for k in range(int(last - first) + 1)]
        painter.setFont(font(20))
        left = max(110, max(painter.fontMetrics().horizontalAdvance(text) for text in ticks) + 24)  # the widest tick fits
        plot = QRectF(left, 140, WIDTH - 40 - left, 440)
        y_of = lambda v: plot.bottom() - (v / step - first) / (last - first) * plot.height()  # noqa: E731
        dashes = QPen(tone["grid"], 2)
        dashes.setDashPattern([3, 4])
        for k, text in enumerate(ticks):
            y = plot.bottom() - k / (last - first) * plot.height()
            painter.setPen(dashes)
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(tone["text3"])
            painter.drawText(QRectF(0, y - 14, plot.left() - 12, 28), int(right_ | middle), text)
        slot = plot.width() / len(labels)
        stride = max(1, -(-len(labels) * 90 // int(plot.width())))
        room = stride * slot - 12  # up to the next drawn label, less a gap
        for i, label in enumerate(labels):
            if i % stride == 0:
                painter.drawText(QRectF(plot.left() + (i + 0.5) * slot - room / 2, plot.bottom() + 12, room, 28),
                                 int(mid_), fit(painter, label, room))
        for s, one in enumerate(series):
            color = tones[s % len(tones)]
            if spec["type"] == "bar":
                bar_w = slot / (len(series) + 1)
                for i, v in enumerate(one["values"]):
                    if v is None:
                        continue  # an empty place
                    x = plot.left() + i * slot + bar_w / 2 + s * bar_w
                    bar(painter, QRectF(x, min(y_of(v), y_of(0)), bar_w, abs(y_of(v) - y_of(0))), y_of(0), color)
            else:
                pieces: list[list[tuple[float, float]]] = [[]]  # a null ends a piece
                for i, v in enumerate(one["values"]):
                    if v is None:
                        pieces.append([])
                    else:
                        pieces[-1].append((plot.left() + (i + 0.5) * slot, y_of(v)))
                pieces = [pts for pts in pieces if pts]
                for k, pts in enumerate(pieces):
                    line(painter, pts, plot, color, s == 0, k == len(pieces) - 1)
            if len(series) > 1:  # one series needs no legend
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(QPointF(50 + s * 250, CHART_HEIGHT - 48), 8, 8)
                painter.setPen(tone["text2"])
                painter.drawText(QRectF(68 + s * 250, CHART_HEIGHT - 64, 210, 32), int(left_ | middle),
                                 fit(painter, one["name"], 210))

    def svg(text: str, width: int) -> QImage:
        """The checked drawing on white; one that Qt does not load has an empty box, and the division by it ends the child."""
        from PySide6.QtSvg import QSvgRenderer, QtSvg

        drawing = QSvgRenderer()
        drawing.setOptions(QtSvg.Option.Tiny12FeaturesOnly)
        drawing.load(text.encode("utf-8"))
        box, side = drawing.viewBoxF(), svg_check.MAX_SIDE
        scale = min(width / box.width(), side / box.height())
        out = QImage(max(1, round(box.width() * scale)), max(1, round(box.height() * scale)), QImage.Format.Format_RGB32)
        out.fill(0xFFFFFFFF)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        drawing.render(painter, QRectF(out.rect()))
        painter.end()
        return out

    if spec["kind"] == "svg":
        image = svg(spec["text"], spec["width"])
    else:
        rows = table_rows() if spec["kind"] == "table" else []
        image = QImage(WIDTH, table_height(rows) if rows else CHART_HEIGHT, QImage.Format.Format_RGB32)
        image.fill(tone["base" if spec["kind"] == "table" else "surface1"])
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        table(painter, rows) if rows else chart(painter)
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
