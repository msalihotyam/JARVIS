"""Compare two PNG screenshots pixel by pixel (FACESHOT1).

Decoding uses PySide6.QtGui.QImage without a QGuiApplication. A pixel
differs when any RGBA channel differs by more than ``tolerance``. Public
functions never raise: bad input gives a ``Refusal``.

    python -m dev.face_qa.compare A.png B.png [--tolerance N] [--max-ratio R] [--diff OUT.png]

Exit 0 when diff_ratio <= R (default 0), 1 when above, 2 on a refusal.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
from pathlib import Path
from typing import NamedTuple

from PySide6.QtCore import QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QImage

MAX_BYTES = 20 * 1024 * 1024
MAX_SIDE = 4096
ROOT = Path(__file__).resolve().parents[2] / "build" / "face_qa"

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MARK = b"\xff\x00\xff\xff"  # solid magenta for differing pixels
_DIM = bytes(v // 2 for v in range(256))
_RGBA = QImage.Format.Format_RGBA8888
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)$", re.IGNORECASE)


class Refusal(NamedTuple):
    """Local frozen refusal; jarvis.face.port is not imported because it loads the app core."""

    reason: str


class Result(NamedTuple):
    same_size: bool
    width: int
    height: int
    diff_pixels: int
    diff_ratio: float
    max_delta: int
    bbox: tuple[int, int, int, int] | None  # inclusive (left, top, right, bottom)


def _decode(data):
    """PNG bytes -> (width, height, tight RGBA8888 bytes) or Refusal."""
    if type(data) not in (bytes, bytearray):
        return Refusal("input must be PNG bytes")
    if not data:
        return Refusal("input is empty")
    if len(data) > MAX_BYTES:
        return Refusal("input is over 20 MB")
    if len(data) < 24 or data[:8] != _SIGNATURE or data[12:16] != b"IHDR":
        return Refusal("input is not a PNG")
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    # Checked before decoding so a small file cannot claim a huge canvas.
    if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
        return Refusal("image size must be 1-4096 px per side")
    image = QImage.fromData(bytes(data), "PNG")
    if image.isNull():
        return Refusal("PNG could not be decoded")
    if image.width() != width or image.height() != height:
        return Refusal("decoded size does not match the PNG header")
    image = image.convertToFormat(_RGBA)
    stride, row = image.bytesPerLine(), width * 4
    raw = bytes(image.constBits())
    if stride == row:
        return width, height, raw[: row * height]
    return width, height, b"".join(raw[y * stride : y * stride + row] for y in range(height))


def _scan_row(row_a, row_b, table):
    """One differing row -> (pixel mask bytes of 0/1, max channel delta)."""
    delta = bytes(abs(x - y) for x, y in zip(row_a, row_b))
    over = delta.translate(table)
    mask = bytes(r | g | b | a for r, g, b, a in zip(over[0::4], over[1::4], over[2::4], over[3::4]))
    return mask, max(delta)


def _run(a, b, tolerance):
    """-> (Result, (pixels of a, {row: mask})) or (Refusal, None)."""
    if type(tolerance) is not int or not 0 <= tolerance <= 255:
        return Refusal("tolerance must be an int 0-255"), None
    first = _decode(a)
    if isinstance(first, Refusal):
        return first, None
    second = _decode(b)
    if isinstance(second, Refusal):
        return second, None
    width, height, pixels_a = first
    if (width, height) != second[:2]:
        # No pixel loop: every pixel of a counts as different.
        return Result(False, width, height, width * height, 1.0, 255, (0, 0, width - 1, height - 1)), None
    pixels_b = second[2]
    table = bytes(1 if v > tolerance else 0 for v in range(256))
    row = width * 4
    count = max_delta = 0
    left, top, right, bottom = width, height, -1, -1
    marks = {}
    for y in range(height):
        start = y * row
        row_a, row_b = pixels_a[start : start + row], pixels_b[start : start + row]
        if row_a == row_b:
            continue
        mask, delta = _scan_row(row_a, row_b, table)
        max_delta = max(max_delta, delta)
        hits = mask.count(1)
        if hits:
            count += hits
            marks[y] = mask
            top, bottom = min(top, y), y
            left, right = min(left, mask.find(1)), max(right, mask.rfind(1))
    bbox = (left, top, right, bottom) if count else None
    return Result(True, width, height, count, count / (width * height), max_delta, bbox), (pixels_a, marks)


def compare(a, b, tolerance=8):
    """Compare two PNG byte strings -> Result or Refusal."""
    try:
        return _run(a, b, tolerance)[0]
    except Exception as exc:  # noqa: BLE001 - public function never raises
        return Refusal(f"compare failed: {type(exc).__name__}")


def diff_image(a, b, tolerance=8):
    """PNG bytes of image a dimmed, differing pixels solid magenta -> bytes or Refusal."""
    try:
        result, extra = _run(a, b, tolerance)
        if isinstance(result, Refusal):
            return result
        if not result.same_size:
            return Refusal("images differ in size; no diff image")
        pixels, marks = extra
        row = result.width * 4
        out = bytearray(pixels.translate(_DIM))
        out[3::4] = pixels[3::4]  # keep alpha
        for y, mask in marks.items():
            x = mask.find(1)
            while x != -1:
                at = y * row + x * 4
                out[at : at + 4] = _MARK
                x = mask.find(1, x + 1)
        data = bytes(out)
        image = QImage(data, result.width, result.height, row, _RGBA).copy()
        array = QByteArray()
        buffer = QBuffer(array)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        saved = image.save(buffer, "PNG")
        buffer.close()
        return bytes(array.data()) if saved else Refusal("diff PNG could not be encoded")
    except Exception as exc:  # noqa: BLE001 - public function never raises
        return Refusal(f"diff failed: {type(exc).__name__}")


def out_path(raw, root=None):
    """--diff target -> resolved Path inside root (build/face_qa), or None."""
    given = Path(ROOT if root is None else root)
    base = given.resolve()
    if not isinstance(raw, str) or not raw or any(c < " " for c in raw):
        return None
    path = Path(raw)
    if path.drive.startswith(("\\", "/")):
        return None  # UNC/device anchor in any separator mix, refused before any resolve()
    for part in path.parts[1 if path.anchor else 0 :]:
        if any(c in part for c in ':*?"<>|~') or (part != part.rstrip(". ") and part not in (".", "..")):
            return None
        if _RESERVED.match(part.split(".")[0].rstrip(" ")):
            return None
    # Lexical containment (abspath is string-only): another or mapped drive (Z:\) never reaches resolve().
    lexical = os.path.normcase(os.path.abspath(raw))
    if not any(lexical.startswith(os.path.normcase(str(b)).rstrip("\\/") + os.sep) for b in (os.path.abspath(given), base)):
        return None
    resolved = path.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        return None
    return resolved


def _line(result):
    bbox = result.bbox or (-1, -1, -1, -1)
    return (
        f"same_size={int(result.same_size)} width={result.width} height={result.height} "
        f"diff_pixels={result.diff_pixels} diff_ratio={result.diff_ratio!r} "
        f"max_delta={result.max_delta} bbox={','.join(map(str, bbox))}"
    )


def _refuse(reason):
    print(f"refused: {reason}", file=sys.stderr)
    return 2


def _read(name):
    path = Path(name)
    try:
        if not path.is_file():
            return Refusal(f"not a file: {name}")
        if path.stat().st_size > MAX_BYTES:
            return Refusal(f"over 20 MB: {name}")
        return path.read_bytes()
    except OSError as exc:
        return Refusal(f"cannot read {name}: {type(exc).__name__}")


def _main(args):
    if not (math.isfinite(args.max_ratio) and 0.0 <= args.max_ratio <= 1.0):
        return _refuse("--max-ratio must be 0-1")
    target = None
    if args.diff is not None:
        target = out_path(args.diff)
        if target is None:
            return _refuse("--diff must resolve inside build/face_qa")
    a, b = _read(args.a), _read(args.b)
    for data in (a, b):
        if isinstance(data, Refusal):
            return _refuse(data.reason)
    result = compare(a, b, args.tolerance)
    if isinstance(result, Refusal):
        return _refuse(result.reason)
    if target is not None:
        png = diff_image(a, b, args.tolerance)
        if isinstance(png, Refusal):
            return _refuse(png.reason)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(png)
    print(_line(result))
    return 0 if result.diff_ratio <= args.max_ratio else 1


def main(argv=None):
    """CLI entry -> exit code 0, 1 or 2; never raises."""
    if argv is not None and not (isinstance(argv, (list, tuple)) and all(isinstance(x, str) for x in argv)):
        return _refuse("bad arguments")  # argparse would split a str and take None as a --diff value
    parser = argparse.ArgumentParser(prog="python -m dev.face_qa.compare")
    parser.add_argument("a")
    parser.add_argument("b")
    parser.add_argument("--tolerance", type=int, default=8)
    parser.add_argument("--max-ratio", type=float, default=0.0)
    parser.add_argument("--diff")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        return _main(args)
    except Exception as exc:  # noqa: BLE001 - CLI never raises
        return _refuse(f"internal error: {type(exc).__name__}")


if __name__ == "__main__":
    sys.exit(main())
