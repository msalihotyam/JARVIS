"""CHATPIC1: the picture side of the chat window: finished PNG bytes become a QImage, and the last few are held by id.

The bytes come from tg_render.render_svg, which draws a checked .svg in a child process; no drawing that a model wrote is
read here. `picture` may run on any thread: the QImage belongs to no thread and goes on to `Pictures`.
"""
from __future__ import annotations

import re
from threading import Lock

from PySide6.QtGui import QImage
from PySide6.QtQuick import QQuickImageProvider

from jarvis.face.svg_check import MAX_SIDE, Refused, whole_png

MAX_PICTURES = 8
PROVIDER = "ciktilar"  # image://ciktilar/<32 hex>

BAD_PNG = "bad_png"
BAD_ID = "bad_id"
BAD_IMAGE = "bad_image"
CODES = frozenset({BAD_PNG, BAD_ID, BAD_IMAGE})

_ID = re.compile("[0-9a-f]{32}")


def picture(png) -> QImage | Refused:
    """The picture in finished PNG bytes. Whatever is given, the answer is a picture or a Refused; only a MemoryError can
    come out of here."""
    if not whole_png(png):
        return Refused(BAD_PNG)
    image = QImage.fromData(png, "PNG")  # the named format: Qt tries no other reader
    if image.isNull():
        return Refused(BAD_PNG)
    return image


class Pictures(QQuickImageProvider):
    """The last MAX_PICTURES pictures by id. Qt asks for them from its own threads, hence the lock."""

    def __init__(self) -> None:
        super().__init__(QQuickImageProvider.ImageType.Image)
        self._lock = Lock()
        self._pictures: dict[str, QImage] = {}

    def add(self, id, image) -> Refused | None:
        """Keep one picture; the oldest leaves when there are too many. None when it is kept. Never raises."""
        if type(id) is not str or not _ID.fullmatch(id):
            return Refused(BAD_ID)
        if type(image) is not QImage or image.isNull() or max(image.width(), image.height()) > MAX_SIDE:
            return Refused(BAD_IMAGE)
        kept = image.copy()
        if kept.isNull():  # no memory: the picture that is there under this id stays
            return Refused(BAD_IMAGE)
        with self._lock:
            self._pictures.pop(id, None)
            self._pictures[id] = kept
            if len(self._pictures) > MAX_PICTURES:
                del self._pictures[next(iter(self._pictures))]
        return None

    def requestImage(self, id, size, requestedSize) -> QImage:
        with self._lock:
            image = self._pictures.get(id) if type(id) is str else None
        if image is None:
            return QImage()
        if size is not None:
            size.setWidth(image.width())
            size.setHeight(image.height())
        # Not QImage(image): when two threads made that call first, the process stood still in PySide's own set-up.
        return image.copy()
