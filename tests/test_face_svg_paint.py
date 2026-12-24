"""CHATPIC1: finished PNG bytes become a bounded picture, and the chat window gets it by id only."""
import os
import threading
import unittest
from functools import partial
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QBuffer, QIODevice, QSize, QUrl, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication, QImage  # noqa: E402
from PySide6.QtQml import QQmlComponent, QQmlEngine  # noqa: E402

from jarvis.face import svg_paint  # noqa: E402
from jarvis.face.svg_check import MAX_PNG_BYTES, Refused  # noqa: E402
from jarvis.face.svg_paint import Pictures, picture  # noqa: E402
from tests.test_face_svg_check import CHART, png  # noqa: E402

APP = QGuiApplication.instance() or QGuiApplication([])
IDS = [f"{number:032x}" for number in range(20)]


def colour(name="red", side=4):
    image = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor(name))
    return image


def asked(pictures, name):
    """What Qt gets for one id: the picture and the size it is told."""
    size = QSize()
    return pictures.requestImage(name, size, QSize()), size


def saved(image, form="PNG"):
    """The bytes of a picture file, as another process would hand them over."""
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, form)
    return bytes(buffer.data())


def together(case, *works):
    """Every work on its own thread; one that raises or does not end fails the test."""
    raised = []

    def run(work):
        try:
            work()
        except BaseException as fault:
            raised.append(repr(fault)[:80])

    workers = [threading.Thread(target=run, args=(work,), daemon=True) for work in works]
    for one in workers:
        one.start()
    for one in workers:
        one.join(60)
    case.assertFalse(any(one.is_alive() for one in workers))
    case.assertEqual(raised, [])


class PictureTests(unittest.TestCase):
    def test_neg_bytes_that_are_no_png_refused(self):
        real = saved(colour())
        self.assertIsInstance(picture(real), QImage)
        other = [saved(colour(), form) for form in ("JPG", "BMP", "PPM")]
        self.assertTrue(all(other))
        for bad in (None, 7, "", b"", real.decode("latin-1"), bytearray(real), memoryview(real), [real], CHART, *other,
                    real[:-1], real[:-12], real[:40], real[1:], real + b"\n", b"\n" + real, real[:8], b"\x89PNG"):
            self.assertEqual(picture(bad), Refused("bad_png"), repr(bad)[:60])

    def test_neg_sides_and_size_are_looked_at_before_qt_reads(self):
        big = saved(colour(side=1601))
        with mock.patch.object(svg_paint, "QImage") as image:
            image.fromData.side_effect = AssertionError("read")
            for bad in (big, png(1601, 1), png(1, 1601), png(0, 1), png(1, 0), png(more=bytes(MAX_PNG_BYTES))):
                self.assertEqual(picture(bad), Refused("bad_png"))

    def test_neg_right_outside_with_nothing_inside_refused(self):
        real = saved(colour(side=40))
        spoilt = real[:33] + bytes(len(real) - 45) + real[-12:]
        for bad in (png(), png(more=b"no picture" * 9), spoilt):
            self.assertEqual(picture(bad), Refused("bad_png"), repr(bad)[:60])

    def test_the_picture_is_the_one_in_the_bytes(self):
        for side in (1, 40, 1600):
            got = picture(saved(colour("#e67e22", side)))
            self.assertEqual((got.width(), got.height()), (side, side))
            self.assertEqual(got.pixelColor(side - 1, 0).name(), "#e67e22")

    def test_only_the_png_reader_of_qt_is_asked(self):
        real, seen = saved(colour()), []
        with mock.patch.object(svg_paint, "QImage") as image:
            image.fromData.side_effect = lambda *given: seen.append(given) or colour()
            picture(real)
        self.assertEqual(seen, [(real, "PNG")])


class PicturesTests(unittest.TestCase):
    def setUp(self):
        self.pictures = Pictures()

    def test_unknown_provider_id_gives_empty_image(self):
        self.pictures.add(IDS[0], colour())
        for name in ("", IDS[1], IDS[0] + "?x", IDS[0].upper() + "/", "../" + IDS[0], "file:///C:/a.png"):
            image, size = asked(self.pictures, name)
            self.assertTrue(image.isNull())
            self.assertFalse(size.isValid())

    def test_provider_id_that_is_no_text_gives_empty_image(self):
        self.pictures.add(IDS[0], colour())
        for name in (None, 1, [], {}, IDS[0].encode()):
            self.assertTrue(asked(self.pictures, name)[0].isNull())

    def test_known_picture_is_given_without_the_one_argument_constructor(self):
        """QImage(image), first called by two image threads at once, stopped the process in most runs of this file."""
        self.pictures.add(IDS[0], colour())
        with mock.patch.object(svg_paint, "QImage", side_effect=AssertionError("constructor")):
            image, _size = asked(self.pictures, IDS[0])
        self.assertEqual(image.pixelColor(0, 0), QColor("red"))

    def test_ninth_picture_drops_oldest(self):
        self.assertEqual(svg_paint.MAX_PICTURES, 8)
        for name in IDS[:8]:
            self.assertIsNone(self.pictures.add(name, colour()))
        self.assertFalse(any(asked(self.pictures, name)[0].isNull() for name in IDS[:8]))
        self.pictures.add(IDS[8], colour())
        self.assertEqual([asked(self.pictures, name)[0].isNull() for name in IDS[:9]], [True] + [False] * 8)

    def test_picture_added_again_is_the_newest(self):
        for name in IDS[:8]:
            self.pictures.add(name, colour("red"))
        self.pictures.add(IDS[0], colour("blue"))
        self.pictures.add(IDS[8], colour("red"))
        self.assertEqual([asked(self.pictures, name)[0].isNull() for name in IDS[:3]], [False, True, False])
        self.assertEqual(asked(self.pictures, IDS[0])[0].pixelColor(0, 0), QColor("blue"))

    def test_id_outside_its_form_refused(self):
        self.assertIn("bad_id", svg_paint.CODES)

        class Name(str):
            pass
        for name in (None, 1, b"0" * 32, "", "0" * 31, "0" * 33, "A" * 32, "g" * 32, "0" * 32 + "\n", "٠" * 32,
                     [], Name("0" * 32)):
            self.assertEqual(self.pictures.add(name, colour()), Refused("bad_id"))

    def test_picture_outside_its_form_refused(self):
        self.assertIn("bad_image", svg_paint.CODES)
        wide, high = QImage(1601, 1, QImage.Format.Format_RGB32), QImage(1, 1601, QImage.Format.Format_RGB32)
        for image in (None, b"", b"<svg/>", "x", QImage(), wide, high, Refused("size")):
            self.assertEqual(self.pictures.add(IDS[0], image), Refused("bad_image"))
        self.assertTrue(asked(self.pictures, IDS[0])[0].isNull())
        self.assertIsNone(self.pictures.add(IDS[0], QImage(1600, 1600, QImage.Format.Format_RGB32)))

    def test_kept_picture_does_not_change_with_the_callers(self):
        image = colour("red")
        self.pictures.add(IDS[0], image)
        image.fill(QColor("blue"))
        given, size = asked(self.pictures, IDS[0])
        given.fill(QColor("green"))
        self.assertEqual(asked(self.pictures, IDS[0])[0].pixelColor(0, 0), QColor("red"))
        self.assertEqual((size.width(), size.height()), (4, 4))

    def test_adding_and_asking_at_once(self):
        """The window thread adds while Qt's image threads ask: always a whole picture or none, never more than 8."""
        start, wrong = threading.Barrier(6), []

        def add(offset):
            start.wait(30)
            for turn in range(400):
                number = (turn + offset) % 20
                if self.pictures.add(IDS[number], colour("red", number + 1)) is not None:
                    wrong.append("refused")

        def ask():
            start.wait(30)
            for turn in range(400):
                image, size = asked(self.pictures, IDS[turn % 20])
                if not image.isNull() and (image.width(), size.width()) != (turn % 20 + 1,) * 2:
                    wrong.append("mixed")

        together(self, partial(add, 0), partial(add, 7), partial(add, 13), ask, ask, ask)
        self.assertEqual(wrong, [])
        self.assertEqual(sum(not asked(self.pictures, name)[0].isNull() for name in IDS), 8)

    def test_every_reader_and_writer_holds_the_lock(self):
        class Watched(dict):
            def __getattribute__(watched, name):
                self.assertTrue(self.pictures._lock.locked(), name)
                return dict.__getattribute__(watched, name)

        def guarded(name):
            def call(watched, *args):
                self.assertTrue(self.pictures._lock.locked(), name)
                return getattr(dict, name)(watched, *args)
            return call

        # Python calls these on the class, past __getattribute__.
        for name in ("__setitem__", "__getitem__", "__delitem__", "__iter__", "__len__", "__contains__"):
            setattr(Watched, name, guarded(name))
        self.pictures._pictures = Watched()
        for name in IDS[:9]:  # the ninth one puts the oldest out
            self.assertIsNone(self.pictures.add(name, colour()))
        self.assertEqual([asked(self.pictures, name)[0].isNull() for name in IDS[:9]], [True] + [False] * 8)

    def test_asking_without_a_size_gives_the_picture(self):
        self.pictures.add(IDS[0], colour())
        self.assertEqual(self.pictures.requestImage(IDS[0], None, None).pixelColor(0, 0), QColor("red"))
        self.assertTrue(self.pictures.requestImage(IDS[1], None, None).isNull())

    def test_copy_without_memory_keeps_the_old_picture(self):
        self.pictures.add(IDS[0], colour("red"))
        with mock.patch.object(QImage, "copy", lambda _image: QImage()):
            self.assertEqual(self.pictures.add(IDS[0], colour("blue")), Refused("bad_image"))
        self.assertEqual(asked(self.pictures, IDS[0])[0].pixelColor(0, 0), QColor("red"))

    def test_qml_shows_a_kept_picture_and_nothing_for_an_unknown_one(self):
        chart = QImage(900, 450, QImage.Format.Format_RGB32)
        chart.fill(QColor("white"))
        self.pictures.add(IDS[0], picture(saved(chart)))
        engine = QQmlEngine()
        engine.addImageProvider(svg_paint.PROVIDER, self.pictures)
        self.addCleanup(engine.deleteLater)
        old = qInstallMessageHandler(lambda *_said: None)   # Qt reports the unknown id
        self.addCleanup(qInstallMessageHandler, old)
        for name, status, width in ((IDS[0], 1, 900), (IDS[1], 3, 0)):   # Image.Ready, Image.Error
            part = QQmlComponent(engine)
            part.setData(b'import QtQuick\nImage { property int seen: status; source: "image://ciktilar/%s" }'
                         % name.encode(), QUrl())
            shown = part.create()
            self.assertEqual((shown.property("seen"), shown.property("implicitWidth")), (status, width))
            shown.deleteLater()


if __name__ == "__main__":
    unittest.main()
