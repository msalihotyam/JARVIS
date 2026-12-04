"""Inspect PNG, JPEG and WebP headers without decoding their pixels."""

import struct
from dataclasses import dataclass


_MAX_BYTES = 1024 * 1024
_MAX_ENTRIES = 4096
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_SOF = frozenset((0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                       0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF))
_MIME = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}
_WEBP_MIN = {b"VP8 ": 10, b"VP8L": 5, b"VP8X": 10}


@dataclass(frozen=True)
class ImageHeader:
    kind: str
    width: int
    height: int


@dataclass(frozen=True)
class Refused:
    reason: str


def mime(kind: object) -> str | Refused:
    """Return the MIME type for a recognized kind."""
    if type(kind) is not str:
        return Refused("type")
    return _MIME.get(kind, Refused("unsupported"))


def read_header(data: object) -> ImageHeader | Refused:
    """Read dimensions from at most the first MiB of a byte buffer."""
    if type(data) is not bytes and type(data) is not bytearray:
        return Refused("type")
    size = len(data)
    head = bytes(data[:_MAX_BYTES])
    if head.startswith(_PNG_MAGIC):
        return _png(head, size)
    if head.startswith(b"\xff\xd8"):
        return _jpeg(head, size)
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return _webp(head, size)
    return Refused("unsupported")


def _dimensions(kind, width, height):
    if not width or not height:
        return Refused("malformed")
    return ImageHeader(kind, width, height)


def _unavailable(end, size):
    return Refused("truncated" if end > size else "limit")


def _png(head, size):
    if len(head) < 16:
        return Refused("truncated")
    if head[8:16] != b"\0\0\0\x0dIHDR":
        return Refused("malformed")
    if len(head) < 33:
        return Refused("truncated")
    result = _dimensions("png", *struct.unpack_from(">II", head, 16))
    if isinstance(result, Refused):
        return result

    offset = 33
    for _ in range(_MAX_ENTRIES - 1):  # IHDR is the first chunk.
        if offset + 8 > len(head):
            return _unavailable(offset + 8, size)
        length, kind = struct.unpack_from(">I4s", head, offset)
        if kind == b"acTL":
            return Refused("animated")
        end = offset + 12 + length  # Includes the CRC field.
        if end > size:
            return Refused("truncated")
        if length > 0x7FFFFFFF or kind in (b"IHDR", b"IEND"):
            return Refused("malformed")
        if kind == b"IDAT":
            return result
        offset = end
    return Refused("limit")


def _jpeg(head, size):
    offset = 2
    for _ in range(_MAX_ENTRIES):
        if offset >= len(head):
            return _unavailable(offset + 1, size)
        if head[offset] != 0xFF:
            return Refused("malformed")
        while offset < len(head) and head[offset] == 0xFF:
            offset += 1
        if offset == len(head):
            return _unavailable(offset + 1, size)
        marker = head[offset]
        offset += 1
        if marker in (0xDA, 0xD9):  # SOS or EOI
            return Refused("no_frame")
        if marker == 0x01:  # TEM has no length field.
            continue
        if marker in (0x00, 0xD8) or 0xD0 <= marker <= 0xD7:
            return Refused("malformed")
        if offset + 2 > len(head):
            return _unavailable(offset + 2, size)
        length = struct.unpack_from(">H", head, offset)[0]
        end = offset + length
        if length < 2:
            return Refused("malformed")
        if marker in _JPEG_SOF:
            return _jpeg_frame(head, size, offset, length)
        if end > size:
            return Refused("malformed")
        offset = end
    return Refused("limit")


def _jpeg_frame(head, size, offset, length):
    if length < 11:
        return Refused("malformed")
    if offset + 8 > len(head):
        return _unavailable(offset + 8, size)
    height, width, components = struct.unpack_from(">HHB", head, offset + 3)
    if not components or length != 8 + 3 * components:
        return Refused("malformed")
    if offset + length > len(head):
        return _unavailable(offset + length, size)
    return _dimensions("jpeg", width, height)


def _webp(head, size):
    if len(head) < 20:
        return Refused("truncated")
    riff_end = 8 + struct.unpack_from("<I", head, 4)[0]
    kind, length = struct.unpack_from("<4sI", head, 12)
    minimum = _WEBP_MIN.get(kind)
    if minimum is None or length < minimum or 20 + length + (length & 1) > riff_end:
        return Refused("malformed")
    if len(head) < 20 + minimum or riff_end > size:
        return Refused("truncated")

    if kind == b"VP8 ":
        if head[20] & 1 or head[23:26] != b"\x9d\x01\x2a":
            return Refused("malformed")
        width, height = struct.unpack_from("<HH", head, 26)
        return _dimensions("webp", width & 0x3FFF, height & 0x3FFF)

    if kind == b"VP8L":
        packed = struct.unpack_from("<I", head, 21)[0]
        if head[20] != 0x2F or packed >> 29:
            return Refused("malformed")
        return _dimensions("webp", (packed & 0x3FFF) + 1, ((packed >> 14) & 0x3FFF) + 1)

    if head[20] & 2:
        return Refused("animated")
    if length != minimum or head[20] & 0xC1 or head[21:24] != b"\0\0\0":
        return Refused("malformed")
    width = int.from_bytes(head[24:27], "little") + 1
    height = int.from_bytes(head[27:30], "little") + 1
    return _dimensions("webp", width, height)
