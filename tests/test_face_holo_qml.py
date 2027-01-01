"""E2QML1: the instant view card (HoloCard.qml), drawn offscreen against a fake `face`.

It only draws `face.holoView` and calls face.holoClose(); one QML warning fails a test.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (QEvent, QObject, QPointF, Property, Qt, QtMsgType, QUrl, Signal, Slot,  # noqa: E402
                            qInstallMessageHandler)
from PySide6.QtGui import QGuiApplication, QKeyEvent  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

import jarvis.face.view  # noqa: E402, F401  registers the Theme singleton
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402
from tests.loose_wrappers import class_name  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

QML = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml" / "HoloCard.qml"
TK = as_qml_dict()
TEXT = {"kind": "text", "title": "Özet", "text": "Bugün üç iş bitti."}
TABLE = {"kind": "table", "title": "Liste", "rows": [["Ad", "Durum"], ["Rapor", "bitti"], ["Test", "sürüyor"]]}
SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="{0}" height="{1}"><rect width="{0}" height="{1}"/></svg>'


class Bare(QObject):
    """A `face` with the tokens only: face.holoView reads as undefined."""

    tokens = Property("QVariantMap", lambda self: TK, constant=True)


class Face(Bare):
    """The fake `face`: the tokens, a settable holoView and the holoClose slot, recorded."""

    holoViewChanged = Signal()

    def __init__(self, view=None) -> None:
        super().__init__()
        self.closes = 0
        self._view = view

    def put(self, view):
        self._view = view
        self.holoViewChanged.emit()

    holoView = Property("QVariant", lambda self: self._view, notify=holoViewChanged)

    @Slot()
    def holoClose(self):
        self.closes += 1


_SEEN: list = []                                  # network, process or live-database events seen while a view is up
_RECORD = [False]
_WATCH = ("socket.", "urllib.", "subprocess.", "os.system", "os.exec", "os.spawn", "os.startfile", "webbrowser.")


def _audit(event, args):
    if _RECORD[0] and (event.startswith(_WATCH) or (event == "open" and "jarvis.db" in str(args[0] if args else ""))):
        _SEEN.append(event)


sys.addaudithook(_audit)
_NOISE: list = []


def _qt_message(mode, context, message):          # a QML message reaching Qt's log fails the running test
    if mode != QtMsgType.QtInfoMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", message):
        _NOISE.append(message)


def pump(ms=30):
    QTest.qWait(ms)


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


class HoloStaticTests(unittest.TestCase):
    """The QML contract read from the source."""

    def setUp(self):
        self.text = QML.read_text(encoding="utf-8")
        self.code = re.sub(r"//[^\n]*", "", re.sub(r"/\^.*?/i", "", self.text))

    def test_shared_contract_checker_is_clean(self):
        self.assertEqual(qml_contract.check(self.text, ("holoClose",)), [])

    def test_one_import_and_no_outside_world_or_motion(self):
        self.assertEqual(re.findall(r"^\s*import .*", self.text, re.M), ["import QtQuick"])
        for banned in (r"openUrlExternally", r"XMLHttpRequest", r"LocalStorage", r"\bTimer\b", r"console\.",
                       r"\bBehavior\b", r"Animation\b", r"Transition\b", r"RichText|MarkdownText|StyledText"):
            self.assertIsNone(re.search(banned, self.code), banned)
        self.assertEqual(re.findall(r"\bsource\s*:\s*(.*)", self.code), ["root.imageUrl"])

    def test_every_text_is_plain(self):
        texts = re.findall(r"\bText \{", self.code)
        self.assertEqual((len(texts), self.code.count("textFormat: Text.PlainText")), (5, 5))

    def test_tokens_exist_and_no_bare_number(self):
        used = set(re.findall(r"\bt\.(\w+)", self.code))
        self.assertEqual(used - set(TK), set())
        numbers = set(re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)", re.sub(r'"[^"\n]*"', '""', self.code)))
        self.assertEqual(numbers - {"0", "1", "2"}, set())
        self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", self.code))


class HoloCardTests(unittest.TestCase):

    def setUp(self):
        self.warnings, self.view = [], None
        _NOISE.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(_qt_message))
        self.load(Face())

    def tearDown(self):
        _RECORD[0] = False
        self._close()
        self.assertEqual(self.warnings + _NOISE, [])
        self.assertEqual(_SEEN, [])

    def _close(self):                             # the view goes first: a face freed under it logs a TypeError
        if self.view is not None:
            self.view.close()
            self.view.deleteLater()
            self.view = None
            pump(10)

    def load(self, face):
        self._close()
        self.face = face
        self.view = QQuickView()
        self.view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        self.view.rootContext().setContextProperty("face", face)
        self.view.setSource(QUrl.fromLocalFile(str(QML)))
        self.assertEqual(self.view.status(), QQuickView.Status.Ready, [e.toString() for e in self.view.errors()])
        self.root = self.view.rootObject()
        self.view.show()
        self.view.requestActivate()
        pump(80)

    def put(self, view):
        self.face.put(view)
        pump()

    def items(self, name):
        return [i for i in walk(self.root) if i.objectName() == name]

    def one(self, name):
        found = self.items(name)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def key(self, key):
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QGuiApplication.sendEvent(self.view, QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier))
        pump()

    def acc(self, item):
        return next((c.property("name") for c in item.children()
                     if class_name(c).startswith("QQuickAccessibleAttached")), None)

    def svg(self, width, height, name="resim.svg", body=None):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / name
        path.write_text(body or SVG.format(width, height), encoding="utf-8")
        return {"kind": "image", "title": "Plan", "imageUrl": QUrl.fromLocalFile(str(path)).toString()}

    def assertNothing(self):
        self.assertEqual((self.root.width(), self.root.height()), (0, 0))
        drawn = [class_name(i) for i in walk(self.root)]
        self.assertEqual([n for n in drawn if n.startswith(("QQuickText", "QQuickImage", "QQuickRectangle"))], [])

    def test_neg_empty_view_draws_nothing(self):
        blank = (None, {}, [], "x", 1, True, {"title": "Özet"},
                 {**TEXT, "text": ""}, {**TEXT, "text": " \n\t"}, {**TEXT, "text": None}, {**TEXT, "text": 7},
                 {**TABLE, "rows": []}, {**TABLE, "rows": [[], ["", " "]]}, {**TABLE, "rows": "abc"},
                 {**TABLE, "rows": [None, 3, "abc", {"a": 1}]}, {**TABLE, "rows": None},
                 {"kind": "image", "title": "Plan"}, {"kind": "image", "imageUrl": ""})
        each(self, blank, lambda view: (self.put(TEXT), self.assertGreater(self.root.width(), 0),
                                        self.put(view), self.assertNothing()))

    def test_neg_undefined_view_loads_quietly(self):
        self.load(Bare())
        self.assertNothing()

    def test_neg_unknown_kind_draws_nothing(self):
        full = {**TEXT, **TABLE, "imageUrl": self.svg(10, 10)["imageUrl"]}
        each(self, ("hologram", "TEXT", "", None, 1, ["text"], "constructor"),
             lambda kind: (self.put({**full, "kind": kind}), self.assertNothing()))

    def test_neg_only_a_local_svg_url_is_loaded(self):
        good = self.svg(10, 10)["imageUrl"]
        bad = ("http://example.invalid/a.svg", "https://example.invalid/C:/a.svg", "file://server/share/a.svg",
               "file:////server/share/a.svg", "//server/share/a.svg", "C:/a.svg", "a.svg", "qrc:/a.svg",
               "data:image/svg+xml,<svg/>", "image://x/a.svg", good + "?x.svg", good + "#x.svg", good + "?x", good[:-4] + ".png",
               "x" + good, good + "\nhttp://example.invalid/a.svg", 7, None)
        each(self, bad, lambda url: (self.put({"kind": "image", "imageUrl": url}), self.assertNothing()))
        self.put({"kind": "image", "imageUrl": good})
        self.assertEqual(len(self.items("holoImage")), 1)

    def test_escape_closes_card(self):
        self.put(TEXT)
        self.key(Qt.Key.Key_Escape)
        self.assertEqual(self.face.closes, 1)
        self.one("holoClose").forceActiveFocus()              # also from the button inside the card
        self.key(Qt.Key.Key_Escape)
        self.assertEqual(self.face.closes, 2)
        self.assertEqual(self.root.width(), TK["size_reading_col_max"])      # the face hides it, not the QML
        self.put(None)
        self.assertNothing()
        self.key(Qt.Key.Key_Escape)
        self.assertEqual(self.face.closes, 2)

    def test_close_button_mouse_and_keys(self):
        self.put(TEXT)
        button = self.one("holoClose")
        self.assertEqual((button.height(), self.acc(button)), (TK["size_control_min"], "Kapat"))
        point = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        pump()
        self.assertEqual(self.face.closes, 1)
        button.forceActiveFocus()
        for count, key in enumerate((Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space), start=2):
            self.key(key)
            self.assertEqual(self.face.closes, count)

    def test_text_view(self):
        self.put(TEXT)
        self.assertEqual(self.one("holoTitle").property("text"), "Özet")
        self.assertEqual(self.one("holoWords").property("text"), TEXT["text"])
        self.assertEqual(self.acc(self.one("holoCard")), "Anlık görünüm, Özet")
        self.put({"kind": "text", "text": "x"})
        self.assertFalse(self.one("holoTitle").isVisible())
        self.assertEqual(self.acc(self.one("holoCard")), "Anlık görünüm")

    def test_title_must_be_text_and_stays_two_lines(self):
        each(self, (7, None, ["a"], {"a": 1}, ""), lambda title: (
            self.put({**TEXT, "title": title}), self.assertFalse(self.one("holoTitle").isVisible())))
        self.put({**TEXT, "title": "uzun başlık " * 200})
        self.assertLessEqual(self.one("holoTitle").height(), 2 * TK["type_pane_title_line"])

    def test_table_view_draws_every_cell(self):
        self.put(TABLE)
        self.assertEqual([i.property("text") for i in self.items("holoCell")], [c for r in TABLE["rows"] for c in r])
        table = self.one("holoTable")
        self.assertAlmostEqual(table.height(), sum(r.height() for r in self.items("holoRow")), delta=0.5)
        self.put({**TABLE, "rows": [["a"], ["b", "c", 5], [], ["d"]]})        # ragged: the widest row counts
        self.assertEqual([i.property("text") for i in self.items("holoCell")], ["a", "b", "c", "", "d"])
        self.assertAlmostEqual(self.items("holoCell")[0].width(), self.one("holoTable").width() / 3, delta=0.5)

    def test_plain_object_is_no_list(self):
        for rows in ({"0": ["a"], "length": 1}, {"length": 4000000}, [{"0": "a", "length": 1}], [{"length": 4000000}]):
            with self.subTest(rows=rows):
                self.put({**TABLE, "rows": rows})
                self.assertNothing()
        self.put({**TABLE, "rows": [["a"], {"0": "b", "length": 1}, ["c"]]})   # only the object is left out
        self.assertEqual([i.property("text") for i in self.items("holoCell")], ["a", "c"])

    def test_too_many_columns_capped(self):
        most = TK["space_48"]
        self.put({**TABLE, "rows": [["x"] * most, ["y"] * (most + 1), [""] * 32000 + ["z"]]})
        cells = [[i.property("text") for i in walk(row) if i.objectName() == "holoCell"] for row in self.items("holoRow")]
        self.assertEqual(cells, [["x"] * most, ["y"] * (most - 1) + ["…"], [""] * (most - 1) + ["…"]])
        self.assertEqual(self.one("holoTable").property("contentWidth"), most * 2 * TK["space_48"])

    def test_wide_and_long_table_scrolls_inside_the_card(self):
        self.put({**TABLE, "rows": [["x"] * 40] * 5000})
        table = self.one("holoTable")
        self.assertEqual((table.height(), table.clip()), (TK["size_mini_box"], True))
        self.assertEqual(table.property("contentWidth"), 40 * 2 * TK["space_48"])
        self.assertLess(len(self.items("holoRow")), 100)                       # only the rows in sight exist
        self.assertEqual(self.root.width(), TK["size_reading_col_max"])

    def test_long_text_scrolls_by_key_and_stops_at_both_ends(self):
        self.put({**TEXT, "text": "satır\n" * 25})
        box, step = self.one("holoText"), TK["size_control_min"]
        self.assertEqual((box.height(), box.clip()), (TK["size_mini_box"], True))
        end = box.property("contentHeight") - box.height()
        self.assertGreater(end, step)
        self.key(Qt.Key.Key_Up)
        self.assertEqual(box.property("contentY"), 0)
        self.key(Qt.Key.Key_Down)
        self.assertEqual(box.property("contentY"), step)
        for _ in range(int(end // step) + 2):
            self.key(Qt.Key.Key_Down)
        self.assertEqual(box.property("contentY"), end)

    def test_image_view_fits_the_card_and_ignores_scroll_keys(self):
        for width, height in ((40, 20), (4000, 100), (100, 4000)):
            with self.subTest(width=width, height=height):
                self.put(self.svg(width, height))
                image = self.one("holoImage")
                drawn = image.property("paintedWidth"), image.property("paintedHeight")
                self.assertGreater(min(drawn), 0)
                self.assertLessEqual(drawn[0], self.one("holoColumn").width())
                self.assertLessEqual(drawn[1], TK["size_mini_box"])
                self.assertAlmostEqual(drawn[0] / drawn[1] / (width / height), 1, delta=0.1)
                top = image.mapToScene(QPointF(image.width() / 2, 3)).toPoint()     # the picture starts at the top of its box
                self.assertEqual(self.view.grabWindow().pixelColor(top).name(), "#000000")
                self.assertAlmostEqual(image.parentItem().height(), drawn[1], delta=0.5)
                self.assertFalse(self.one("holoImageFailed").isVisible())
                self.assertEqual(self.acc(image), "Plan")
        self.key(Qt.Key.Key_Down)

    def test_rewritten_picture_is_read_again(self):
        view = self.svg(40, 20)
        self.put(view)
        self.put(None)
        Path(QUrl(view["imageUrl"]).toLocalFile()).write_text(SVG.format(20, 20), encoding="utf-8")
        self.put(view)
        image = self.one("holoImage")
        self.assertAlmostEqual(image.property("paintedWidth"), image.property("paintedHeight"), delta=1)

    def test_picture_replaced_while_the_card_is_up_is_read_again(self):
        view = self.svg(40, 20)
        path = Path(QUrl(view["imageUrl"]).toLocalFile())
        for title, width, height in (("Yeni", 20, 20), ("Yeni", 40, 20), ("", 20, 20)):      # also under the same title
            with self.subTest(title=title, width=width):
                self.put(view)
                path.write_text(SVG.format(width, height), encoding="utf-8")
                view = {**view, "title": title}
                self.put(view)
                image = self.one("holoImage")
                self.assertAlmostEqual(image.property("paintedWidth") / image.property("paintedHeight"),
                                       width / height, delta=0.05)
                self.assertEqual(self.one("holoTitle").property("text"), title)

    def test_same_view_sent_again_reads_the_picture_again(self):
        view = self.svg(40, 20)
        self.put(view)
        Path(QUrl(view["imageUrl"]).toLocalFile()).write_text(SVG.format(20, 20), encoding="utf-8")
        self.put(dict(view))
        image = self.one("holoImage")
        self.assertAlmostEqual(image.property("paintedWidth"), image.property("paintedHeight"), delta=1)

    def test_new_view_starts_at_the_top_left(self):
        long_text = {**TEXT, "text": "satır\n" * 50}
        wide = {**TABLE, "rows": [["x"] * 40] * 100}
        for name, old, new in (("holoText", long_text, {**long_text, "text": "yeni\n" * 50}),
                               ("holoTable", wide, {**wide, "rows": [["y"] * 40] * 100})):
            with self.subTest(name=name):
                self.put(old)
                box = self.one(name)
                start = box.property("contentX"), box.property("contentY")
                box.setProperty("contentX", 250)
                box.setProperty("contentY", 200)
                pump()
                self.assertEqual((box.property("contentX"), box.property("contentY")), (250, 200))
                self.put(new)
                box = self.one(name)
                self.assertEqual((box.property("contentX"), box.property("contentY")), start)

    def test_new_view_of_the_same_kind_keeps_the_focus_where_it_is(self):
        for view in (TEXT, TABLE, self.svg(10, 10)):
            with self.subTest(kind=view["kind"]):
                self.put(view)
                self.one("holoClose").forceActiveFocus()
                self.put({**view, "title": "Yeni"})
                self.assertTrue(self.one("holoClose").hasActiveFocus())

    def test_neg_markup_in_title_text_and_cell_loads_nothing(self):
        red = SVG.format(40, 40).replace("<rect", '<rect fill="#ff0000"')
        mark = '<img src="{}"> <b>x</b>'.format(self.svg(40, 40, body=red)["imageUrl"])
        for name, view in (("holoTitle", {**TEXT, "title": mark}), ("holoWords", {**TEXT, "text": mark}),
                           ("holoCell", {**TABLE, "rows": [[mark]]})):
            with self.subTest(name=name):
                self.put(view)
                self.assertEqual(self.one(name).property("text"), mark)
                shot = self.view.grabWindow()
                self.assertFalse(any(shot.pixelColor(x, y).name() == "#ff0000"
                                     for x in range(0, shot.width(), 8) for y in range(0, shot.height(), 8)))

    def test_broken_image_says_so(self):
        self.put(self.svg(1, 1, body="not a picture"))
        self.assertTrue(self.one("holoImageFailed").isVisible())
        self.assertGreaterEqual(self.one("holoClose").y(), TK["type_body_line"])
        self.assertTrue(self.warnings or _NOISE)                               # Qt logs the bad file, nothing else
        for line in self.warnings + _NOISE:
            self.assertRegex(line, r"QML \w*Image\w*:|resim\.svg")
        self.warnings.clear()
        _NOISE.clear()

    def test_host_limits_shrink_the_card(self):
        self.root.setProperty("maxWidth", 400)
        self.root.setProperty("maxBodyHeight", 100)
        self.put({**TEXT, "text": "satır\n" * 25})
        self.assertEqual((self.root.width(), self.one("holoText").height()), (400, 100))

    def test_hostile_text_is_drawn_as_is(self):
        texts = [t for t in HOSTILE_TEXT if t.strip() and not re.search("[\ud800-\udfff]", t)]

        def check(value):
            self.put({"kind": "text", "title": value, "text": "a" + value})
            self.assertEqual(self.one("holoWords").property("text"), "a" + value)
            self.assertEqual(self.root.width(), TK["size_reading_col_max"])
        each(self, texts, check)


if __name__ == "__main__":
    unittest.main()
