"""FACERAIL1: offscreen tests for jarvis/face/qml/TopicRail.qml (the Konular rail)."""

import os
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Property, QObject, QPoint, QPointF, Qt, QUrl, Slot, qInstallMessageHandler
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQml import QQmlExpression
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

from tests.adversarial import HOSTILE_TEXT, each
from tests.loose_wrappers import class_name
from tests.test_face_ring_qml import TOKENS as RING_TOKENS, split_code

QML_DIR = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "qml"
RAIL = QML_DIR / "TopicRail.qml"

# Main's token names that the base tokens.py may not carry yet (values from main's tokens.py).
TOKENS = dict(RING_TOKENS)
TOKENS.update({
    "size_rail": 320, "size_pane_header": 56, "size_mark": 28, "size_badge": 8, "size_control_min": 44,
    "type_rail_title_size": 15, "type_rail_title_line": 22,
    "type_rail_title_weight": 500, "type_rail_title_selected_weight": 600,
})

BANNED = (r"Clipboard|clipboard|grabWindow|grabToImage|FileDialog|FolderDialog|XMLHttpRequest|openUrlExternally|"
          r"QtMultimedia|MediaDevices|AudioInput|Camera|LocalStorage|Qt\.labs|QtWebSockets|WebSocket|https?://|"
          r"jarvis\.db|import \"\.\./|bridge\.|\bTimer\b|PressAndHold|TapHandler")

TOKENS.update({"type_pane_small_size": 12.5, "type_pane_small_weight": 400, "type_label_weight": 600, "type_label_spacing_em": 0.04})   # FACECILA9: group label and age type

SAMPLE = {"groupLabel": "Bu proje", "items": [
    {"topicId": "t1", "title": "Konuşma yüzü", "ageLabel": "2 sa", "summary": "Ray ve kart düzeni.", "current": True},
    {"topicId": "t2", "title": "Telefon", "ageLabel": "dün", "summary": "Telegram bağlantısı.", "needsYou": True},
    {"topicId": "t3", "title": "Mikrofon", "ageLabel": "3 gün", "summary": "Ses seviyesi.", "current": False},
    {"topicId": "t4", "title": "Kurulum", "ageLabel": "1 hf", "summary": "Paket.", "needsYou": False},
]}


class FakeFace(QObject):
    def __init__(self, topics=None, recap=False, switch=False, ring="idle"):
        super().__init__()
        self._topics, self._recap, self._switch, self._ring = topics, recap, switch, ring
        self.opened, self.recaps = [], 0

    tokens = Property("QVariantMap", lambda self: TOKENS, constant=True)
    topics = Property("QVariant", lambda self: self._topics, constant=True)
    recapAvailable = Property(bool, lambda self: self._recap, constant=True)
    topicSwitchAvailable = Property(bool, lambda self: self._switch, constant=True)
    ring = Property(str, lambda self: self._ring, constant=True)

    @Slot(str)
    def topicOpen(self, topic_id):
        self.opened.append(topic_id)

    @Slot()
    def recap(self):
        self.recaps += 1


class BareFace(QObject):
    """face.topics, both flags and both slots undefined."""
    tokens = Property("QVariantMap", lambda self: TOKENS, constant=True)


def pump(ms=0):
    QTest.qWait(ms)


class RailCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def setUp(self):
        self.messages, self.warnings, self.view = [], [], None
        self.tmp = tempfile.mkdtemp(prefix="facerail1-")
        wrapper = Path(self.tmp) / "Wrap.qml"
        wrapper.write_text(
            'import QtQuick\nimport "%s"\nItem { width: 600; height: 800; property int conflicts: 0\n'
            '  property var probe: null\n'
            # QQmlExpression's root context has no imports, so attached Accessible is read here.
            '  function acc() { var a = probe.Accessible; return JSON.stringify({ name: a.name, selected: a.selected,\n'
            '    role: a.role === Accessible.Button ? "Button" : a.role === Accessible.List ? "List"\n'
            '        : a.role === Accessible.ListItem ? "ListItem" : String(a.role) }) }\n'
            '  TopicRail { onCurrentConflict: function(n) { parent.conflicts++ } } }\n'
            % QUrl.fromLocalFile(str(QML_DIR)).toString(), encoding="utf-8")
        self.wrapper = wrapper
        rx = re.compile(r"\.qml|QML|Binding loop|Polish loop|Layout")
        qInstallMessageHandler(lambda mode, ctx, msg: self.messages.append(msg) if rx.search(msg) else None)

    def tearDown(self):
        if self.view is not None:
            self.view.close()
            self.view.deleteLater()
            pump(10)
        qInstallMessageHandler(None)
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.assertEqual(self.messages, [])
        self.assertEqual(self.warnings, [])

    def load(self, face):
        self.face = face
        view = QQuickView()
        view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        view.rootContext().setContextProperty("face", face)
        view.setColor(QColor("#000000"))
        view.setSource(QUrl.fromLocalFile(str(self.wrapper)))
        self.assertEqual(view.status(), QQuickView.Status.Ready, [e.toString() for e in view.errors()])
        view.show()
        pump(80)
        self.view = view
        self.rail = self.one("topicRail")
        return view

    def walk(self, item=None):
        item = item or self.view.rootObject()
        yield item
        for child in item.childItems():
            yield from self.walk(child)

    def items(self, name):
        return [i for i in self.walk() if i.objectName() == name]

    def one(self, name):
        found = self.items(name)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def js(self, item, expr):
        out = QQmlExpression(self.view.rootContext(), item, expr).evaluate()
        return out[0] if isinstance(out, tuple) else out

    def acc(self, item):
        root = self.view.rootObject()
        root.setProperty("probe", item)
        return json.loads(self.js(root, "acc()"))

    def at(self, item):
        p = item.mapToScene(QPointF(0, 0))
        return p.x(), p.y()

    def click(self, item, fx=0.5):
        x, y = self.at(item)
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(int(x + item.width() * fx), int(y + item.height() / 2)))
        pump(20)

    def color(self, item, prop="color"):
        return QColor(item.property(prop)).name()

    def texts(self):
        return [i.property("text") for i in self.walk() if class_name(i).startswith("QQuickText")]


class StaticContractTest(unittest.TestCase):
    def test_static_contract(self):
        source = RAIL.read_text(encoding="utf-8")
        code, strings = split_code(source)
        self.assertIsNone(re.search(BANNED, source))
        self.assertEqual(re.findall(r"^import .*$", code, re.M), ["import QtQuick"])
        self.assertNotIn("#", code)
        self.assertIsNone(re.search(r"\bface\.\w+\s*=[^=]", code), "the rail never writes face")
        counts = re.sub(r"// -- counts --.*?// -- end --", "", source, flags=re.S)
        numbers = set(re.findall(r"(?<![\w.])\d+(?:\.\d+)?", split_code(counts)[0]))
        self.assertLessEqual(numbers, {"0", "1", "2"})
        self.assertEqual(len(re.findall(r"\bText\s*\{", code)), code.count("textFormat: Text.PlainText"))
        for name in re.findall(r"\b[tc]\(\"(\w+)\"\)", source):
            self.assertIn(name, TOKENS)


class LayoutTest(RailCase):
    def test_frame_header_and_footer(self):
        self.load(FakeFace(SAMPLE))
        self.assertEqual((self.rail.width(), self.rail.height()), (320, 800))
        self.assertEqual(self.color(self.rail), TOKENS["color_surface3"].lower())
        line = self.one("rightLine")
        self.assertEqual((self.at(line)[0], line.width(), line.height()), (319, 1, 800))
        self.assertEqual(self.color(line), TOKENS["color_line1"].lower())
        pad = self.one("railContent")
        self.assertEqual((pad.x(), pad.width(), pad.height()), (12, 296, 784))
        self.assertEqual(self.one("railHeader").height(), 56)
        mark = self.one("railMark")
        self.assertEqual((mark.width(), mark.property("mood")), (28, "idle"))
        title = self.one("railTitle")
        self.assertEqual(title.property("text"), "Konular")
        self.assertEqual(self.at(title)[0] - self.at(mark)[0], 28 + 10)
        self.assertEqual(self.at(mark)[0], 12 + 8)
        self.assertEqual((self.js(title, "font.pixelSize"), self.js(title, "font.weight")), (15, 600))
        footer = self.one("railFooter")
        self.assertEqual(footer.property("text"), "Konu kendiliğinden açılır. Proje, “projeye başlıyoruz” deyince.")
        self.assertEqual(self.at(footer)[0], 24)
        self.assertEqual(self.at(footer)[1] + footer.height(), 800 - 16)
        self.assertEqual(self.color(footer), TOKENS["color_text3"].lower())

    def test_rail_header_is_the_top_row_cell(self):          # FACECILA1 F36: canvas Tam rail header, 56 px, no rule
        self.load(FakeFace(SAMPLE))
        header = self.one("railHeader")
        self.assertEqual((self.at(header)[1], header.height()), (self.at(self.rail)[1], 56))

    def test_recap_button(self):
        self.load(FakeFace(SAMPLE, recap=True))
        button = self.one("recapButton")
        self.assertEqual((button.width(), button.height(), button.property("radius")), (296, 44, 10))
        self.assertEqual(QColor(self.js(button, "border.color")).name(), TOKENS["color_line2"].lower())
        self.assertEqual(self.js(button, "border.width"), 1)
        self.assertEqual(QColor(button.property("color")).alpha(), 0)
        self.assertEqual(self.acc(button)["name"], "Neredeydik?")
        self.assertEqual(self.acc(button)["role"], "Button")
        QTest.mouseMove(self.view, QPoint(int(self.at(button)[0] + 20), int(self.at(button)[1] + 20)))
        pump(20)
        self.assertEqual(self.color(button), TOKENS["color_surface2"].lower())
        self.click(button)
        self.assertEqual(self.face.recaps, 1)
        self.assertEqual(self.face.opened, [])

    def test_group_label_and_rows(self):
        self.load(FakeFace(SAMPLE))
        label = self.one("groupLabel")
        self.assertEqual(label.property("text"), "BU PROJE")
        self.assertEqual(self.at(label)[1], 56 + 20)
        self.assertEqual(self.at(label)[0], 24)
        self.assertEqual(self.one("topicList").y(), 56 + 20 + label.height() + 6)
        self.assertEqual(self.acc(self.one("topicList"))["role"], "List")
        rows = [self.one("topic_%d" % i) for i in range(4)]
        for row in rows:
            self.assertGreaterEqual(row.height(), 44)
            self.assertEqual((row.width(), row.property("radius")), (296, 10))
        self.assertEqual(self.color(rows[0]), TOKENS["color_selected"].lower())
        self.assertEqual([QColor(r.property("color")).alpha() for r in rows[1:]], [0, 0, 0])
        self.assertEqual(self.acc(rows[0])["name"], "Konuşma yüzü, 2 sa. Ray ve kart düzeni.")
        self.assertEqual(self.acc(rows[1])["name"], "Telefon, senden bekliyor. Telegram bağlantısı.")
        self.assertEqual([self.acc(r)["selected"] for r in rows], [True, False, False, False])
        titles = self.items("topicTitle")
        self.assertEqual([self.js(t, "font.weight") for t in titles], [600, 500, 500, 500])
        self.assertEqual(self.js(titles[0], "font.pixelSize"), 15)
        ages = self.items("topicAge")
        self.assertEqual([a.isVisible() for a in ages], [True, False, True, True])
        self.assertEqual([b.isVisible() for b in self.items("needsBadge")], [False, True, False, False])
        badge = self.items("needsBadge")[1]
        self.assertEqual((badge.width(), badge.property("radius")), (8, 2))
        self.assertEqual(self.color(self.items("needsText")[1]), TOKENS["color_needs_you"].lower())
        summary = self.items("topicSummary")[0]
        self.assertEqual((summary.property("maximumLineCount"), self.color(summary)), (2, TOKENS["color_text2"].lower()))
        self.assertEqual(summary.y() - titles[0].height(), 2)
        self.assertEqual(self.at(titles[0])[0] - self.at(rows[0])[0], 12)
        self.assertEqual(self.at(titles[0])[1] - self.at(rows[0])[1], 10)

    def test_empty_group_label_hidden(self):
        self.load(FakeFace({"items": SAMPLE["items"]}))
        box = self.one("groupBox")
        self.assertEqual((box.isVisible(), box.height()), (False, 0))


class BehaviourTest(RailCase):
    def test_warning_free_inputs(self):
        cases = [FakeFace(SAMPLE), FakeFace({"items": []}),
                 FakeFace({"items": [{"title": "Sadece başlık"}, {}, {"current": "yes", "needsYou": 1}, None]}),
                 BareFace(), FakeFace("not a map"), FakeFace(SAMPLE, recap=True, switch=True)]
        for face in cases:
            with self.subTest(face=type(face).__name__):
                self.load(face)
                self.view.close()
                self.view.deleteLater()
                self.view = None
                pump(10)
                self.assertEqual((self.messages, self.warnings), ([], []))

    def test_switch_off_emits_nothing(self):
        self.load(FakeFace(SAMPLE, recap=False, switch=False))
        self.assertEqual(self.items("recapButton"), [])
        self.assertEqual(self.items("topicHit"), [])
        row = self.one("topic_1")
        self.assertEqual(self.acc(row)["role"], "ListItem")
        QTest.mouseMove(self.view, QPoint(int(self.at(row)[0] + 30), int(self.at(row)[1] + 10)))
        self.click(row)
        self.assertEqual(QColor(row.property("color")).alpha(), 0)
        self.assertEqual((self.face.opened, self.face.recaps), ([], 0))

    def test_switch_on_opens_topic(self):
        self.load(FakeFace(SAMPLE, switch=True))
        row = self.one("topic_2")
        self.assertEqual(self.acc(row)["role"], "Button")
        QTest.mouseMove(self.view, QPoint(int(self.at(row)[0] + 30), int(self.at(row)[1] + 10)))
        pump(20)
        self.assertEqual(self.color(row), TOKENS["color_hover"].lower())
        self.click(row)
        self.assertEqual(self.face.opened, ["t3"])

    def test_hostile_topic_ids_pass_through_unshown(self):
        # Lone surrogates cannot cross into a QString at all, so they cannot reach the rail.
        values = [v for v in HOSTILE_TEXT if not re.search("[\ud800-\udfff]", v)][:27]
        ids = ["ZQX" + v for v in values] + ["ZQXdup", "ZQXdup"]
        items = [{"topicId": tid, "title": "T%d" % i, "ageLabel": "", "summary": ""} for i, tid in enumerate(ids)]
        self.load(FakeFace({"items": items}, switch=True))
        self.assertFalse([t for t in self.texts() if "ZQX" in (t or "")])
        lst = self.one("topicList")
        for i, tid in enumerate(ids):
            with self.subTest(i=i):
                self.js(lst, "positionViewAtIndex(%d, 0)" % i)  # 0 = ListView.Beginning; enum names do not resolve here
                pump(10)
                row = self.one("topic_%d" % i)
                top, bottom = self.at(lst)[1], self.at(lst)[1] + lst.height()
                self.assertTrue(top <= self.at(row)[1] and self.at(row)[1] + row.height() <= bottom, (i, self.at(row), top, bottom))
                pump(10)
                # Alternate x so back-to-back clicks on one spot are not read as a double click.
                self.click(self.one("topic_%d" % i), 0.25 + 0.5 * (i % 2))
                self.assertEqual(self.face.opened[-1], tid)
        self.assertEqual(self.face.opened, ids)

    def test_two_current_items(self):
        items = [dict(SAMPLE["items"][0]), dict(SAMPLE["items"][1], current=True)]
        self.load(FakeFace({"items": items}))
        rows = [self.one("topic_0"), self.one("topic_1")]
        self.assertEqual([self.color(r) for r in rows], [TOKENS["color_selected"].lower()] * 2)
        self.assertEqual(self.view.rootObject().property("conflicts"), 1)
        self.assertEqual(self.face.opened, [])


class ImageTest(RailCase):
    def test_huge_titles_elide_and_cap(self):
        big = ("Çok uzun başlık " * 70000)[:1 << 20]
        items = [{"topicId": "t%d" % i, "title": big, "ageLabel": "1 sa", "summary": big} for i in range(31)]
        self.load(FakeFace({"groupLabel": big, "items": items}))
        self.assertEqual(self.one("topicList").property("count"), 30)
        self.assertEqual(self.rail.width(), 320)
        for title in self.items("topicTitle"):
            self.assertTrue(title.property("truncated"))
            self.assertLessEqual(title.width(), 296 - 24)
        image = self.view.grabWindow()
        self.assertEqual(image.width(), 600)
        black = QColor("#000000").rgb()
        stray = [(x, y) for x in range(320, 600, 7) for y in range(0, 800, 7) if image.pixel(x, y) != black]
        self.assertEqual(stray, [])

    def test_needs_you_colour_only_in_needs_you_rows(self):
        self.load(FakeFace(SAMPLE))
        image = self.view.grabWindow()
        target = QColor(TOKENS["color_needs_you"]).rgb()
        for i, item in enumerate(SAMPLE["items"]):
            row = self.one("topic_%d" % i)
            x0, y0 = (int(v) for v in self.at(row))
            hits = sum(1 for x in range(x0, x0 + int(row.width())) for y in range(y0, y0 + int(row.height()))
                       if image.pixel(x, y) == target)
            with self.subTest(i=i):
                self.assertEqual(hits > 0, item.get("needsYou") is True)


class TitleWrapTest(RailCase):
    """ASTRAFIX4: a topic title wraps to at most two lines at the 320 rail; rows stay >= 44."""

    def rows_for(self, titles, needs=False):      # each row with the title drawn inside it, in model order
        items = [{"topicId": "t%d" % i, "title": t, "ageLabel": "1 sa", "summary": "Kısa özet.", "needsYou": needs}
                 for i, t in enumerate(titles)]
        self.load(FakeFace({"items": items}))
        rows = [self.one("topic_%d" % i) for i in range(len(titles))]
        return rows, [[c for c in self.walk(r) if c.objectName() == "topicTitle"][0] for r in rows]

    def test_medium_title_takes_two_lines(self):  # V7
        rows, titles = self.rows_for(["Kısa", "Konuşma yüzü ray düzeni"])
        self.assertEqual((titles[0].property("lineCount"), titles[0].property("truncated")), (1, False))
        self.assertEqual((titles[1].property("lineCount"), titles[1].property("truncated")), (2, False))
        self.assertEqual(titles[1].property("maximumLineCount"), 2)
        self.assertGreater(rows[1].height(), rows[0].height())
        self.assertGreaterEqual(rows[0].height(), 44)
        self.assertEqual(self.items("topicSummary")[1].y() - titles[1].height(), 2)

    def test_long_and_one_word_titles_elide_at_two_lines(self):  # V8, V9
        for needs in (False, True):
            with self.subTest(needs=needs):
                rows, titles = self.rows_for(["Çok uzun başlık " * 40, "x" * 600], needs)
                for row, title in zip(rows, titles):
                    self.assertEqual((title.property("lineCount"), title.property("truncated")), (2, True))
                    self.assertLessEqual(title.width(), 296 - 24)
                    self.assertGreaterEqual(row.height(), 44)
                    self.assertLessEqual(self.at(title)[1] + title.height(), self.at(row)[1] + row.height())

    def test_huge_title_drawn_capped_name_kept(self):  # V10
        big = "Çok uzun başlık " * 5000
        rows, titles = self.rows_for([big])
        self.assertEqual(len(titles[0].property("text")), self.rail.property("maxTitleChars"))
        self.assertEqual(self.rail.property("maxTitleChars"), 240)
        self.assertTrue(self.acc(rows[0])["name"].startswith(big))
        self.assertEqual(titles[0].property("lineCount"), 2)

    def test_hostile_titles_stay_bounded(self):  # V11
        def check(value):
            self.tearDown()
            self.setUp()
            rows, titles = self.rows_for([value * 30, value])
            for row, title in zip(rows, titles):
                self.assertLessEqual(title.property("lineCount"), 2)
                self.assertLessEqual(title.width(), 296 - 24)
                self.assertGreaterEqual(row.height(), 44)
        each(self, HOSTILE_TEXT, check)


if __name__ == "__main__":
    unittest.main()
