"""FACESHOTCAP1: the window takes one screenshot itself and attaches it.

take(): hide -> one settle wait -> grab the window's screen -> show (always),
then shrink, encode in memory, upload as a "file" blob and send attach_blob.
One take at a time; bytes never touch the disk; no public name raises
(helpers are private and run only inside take()'s guard). The
chip comes from the next view; take() only returns Done() or Refused(reason).

DORASHOT2: with an ``ask`` callable take() calls it right after the grab, while our window is
still hidden. None = upload as before; anything else (or a raise) keeps the finished picture in
memory and returns Waiting(reason, title). send_waiting() uploads that picture once,
drop_waiting() forgets it; so do a new take() and ANSWER_SECONDS without an answer
(``now`` = seconds that only grow, needed together with ``ask``).
"""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QBuffer, QEventLoop, QIODevice, Qt, QTimer
from PySide6.QtGui import QImage

MAX_SIDE = 2560
MAX_BYTES = 5 * 1024 * 1024
JPEG_QUALITY = 85
SETTLE_MS = 150
NAME_HEAD = "Ekran görüntüsü "
ANSWER_SECONDS = 60


@dataclass(frozen=True)
class Done:
    pass


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True, repr=False)
class Waiting:
    """The picture waits for an answer. The title belongs to a foreign window: never show or log it."""
    reason: str
    title: str

    def __repr__(self):
        return f"Waiting({self.reason!r})"


def _settle_once(ms=SETTLE_MS):
    """The production wait: one single-shot pause that keeps events flowing so the hide lands."""
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def screen_of(window):
    """The production grab: the screen the window is on, as a QImage."""
    return lambda: window.screen().grabWindow(0).toImage()


def _reason(result):
    reason = getattr(result, "reason", None)
    return reason if isinstance(reason, str) and reason else None


def _shrink(image):
    if max(image.width(), image.height()) <= MAX_SIDE:
        return image
    return image.scaled(MAX_SIDE, MAX_SIDE, Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)


def _encode(image, fmt, quality=-1):
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    ok = image.save(buffer, fmt, quality)
    return bytes(buffer.data()) if ok else b""


def _fit(image):
    """(bytes, ext) under MAX_BYTES, or a Refused."""
    data = _encode(image, "PNG")
    if data and len(data) <= MAX_BYTES:
        return data, ".png"
    data = _encode(image, "JPG", JPEG_QUALITY)
    if not data:
        return Refused("encode_failed")
    if len(data) > MAX_BYTES:
        return Refused("too_big")
    return data, ".jpg"


def _file_name(when, ext):
    return NAME_HEAD + when.strftime("%Y-%m-%d %H.%M") + ext  # strftime sees ASCII only


class ShotAttach:
    def __init__(self, grab, hide, show, wait, client, clock, ask=None, now=None):
        self._grab, self._hide, self._show = grab, hide, show
        self._wait = wait if wait is not None else _settle_once
        self._client, self._clock = client, clock
        self._ask, self._now = ask, now
        self._kept = []  # at most one (name, data, asked at); memory only
        self._busy = False

    @property
    def busy(self):
        return self._busy

    @property
    def waiting(self):
        """True while a picture waits for an answer; one that waited too long is forgotten here."""
        try:
            fresh = self._fresh(self._kept[0][2])
        except Exception:
            fresh = False
        if not fresh:
            self._kept.clear()
        return fresh

    def _fresh(self, asked_at):
        now = self._now()  # a bool counts as 0 or 1 in the sum, so a stuck clock would keep the picture
        return (type(now) in (int, float) and type(asked_at) in (int, float)
                and 0 <= now - asked_at < ANSWER_SECONDS)

    def drop_waiting(self):
        self._kept.clear()

    def send_waiting(self):
        """Upload the kept picture, one attempt: it is taken out first and never put back."""
        if self._busy:
            return Refused("busy")
        self._busy = True
        try:
            name, data, asked_at = self._kept.pop()
            if not self._fresh(asked_at):
                return Refused("not_waiting")
            return send_blob(self._client, name, data)
        except IndexError:
            return Refused("not_waiting")
        except Exception:
            return Refused("failed")
        finally:
            self._busy = False

    def take(self):
        if self._busy:
            return Refused("busy")
        self._busy = True
        self._kept.clear()
        try:
            return self._take()
        except Exception:
            return Refused("failed")
        finally:
            self._busy = False

    def _snap(self):
        image = question = None
        try:
            self._hide()
            self._wait()
            image = self._grab()
            question = self._question()
        except Exception:
            image = None
        finally:
            try:
                self._show()
            except Exception:
                pass
        if image is not None and not isinstance(image, QImage) and hasattr(image, "toImage"):
            image = image.toImage()
        return (image if isinstance(image, QImage) and not image.isNull() else None), question

    def _question(self):
        """None = nothing to ask, else the Waiting that take() returns; doubt asks."""
        if self._ask is None:
            return None
        try:
            answer = self._ask()
            if answer is None:
                return None
            title = answer.title
            return Waiting("dora" if answer.reason == "dora" else "unknown", title if type(title) is str else "")
        except Exception:
            return Waiting("unknown", "")

    def _take(self):
        upload = getattr(self._client, "upload", None)
        if not callable(upload):
            return Refused("not_available")
        image, question = self._snap()
        if image is None:
            return Refused("grab_failed")
        encoded = _fit(_shrink(image))
        if isinstance(encoded, Refused):
            return encoded
        data, ext = encoded
        name = _file_name(self._clock(), ext)
        if question is None:
            return send_blob(self._client, name, data)
        self._kept.append((name, data, self._now()))
        return question


def send_blob(client, name, data):
    """FILEATT1: upload bytes as a "file" blob and send attach_blob; Done() or Refused(reason), never raises."""
    upload = getattr(client, "upload", None)
    if not callable(upload):
        return Refused("not_available")
    try:
        blob_id = upload("file", name, data)
    except Exception:
        return Refused("unavailable")
    if _reason(blob_id):
        return Refused(_reason(blob_id))
    if not isinstance(blob_id, str) or not blob_id:
        return Refused("upload_failed")
    try:
        result = client.send({"name": "attach_blob", "blob_id": blob_id})
    except Exception:
        return Refused("unavailable")
    return Refused(_reason(result)) if _reason(result) else Done()
