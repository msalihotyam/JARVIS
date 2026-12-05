"""FACEBOARDTAB1: canvas frame 6, the Konveyör tab - a read-only summary of face.board.

* Display-ready data only: empty text hides its line, an empty list its section, -1 its tick or fill.
* "unknown" draws one line; "stale" draws everything at 60%.
* Nothing is clickable, nothing scrolls sideways, and the accent colour is the quota fill only.
* It runs against a fake `face` (no backend); one QML warning fails the test.
"""
from __future__ import annotations

import math
import os
import re
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QObject, QPointF, Property, QtMsgType, QUrl, Signal, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlExpression  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis.face.tokens import as_qml_dict  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "jarvis" / "face" / "qml" / "BoardTab.qml"
TOKENS = as_qml_dict()
WIDTH, HEIGHT = 900, 700
MEGA = "x" * (1 << 20)                            # one 1 MB word

FULL = {
    "state": "ok", "updatedLabel": "2 dk önce",
    "lanesRunning": "3", "lanesMax": 4, "readyLabel": "1 hazır", "waiting": "2",   # contract 12: text; numbers also accepted
    "usagePct": 40, "planPct": 55, "limitPct": 95,
    "usageLabel": "%40", "usageDetail": "plan %55", "resetLabel": "Pzt 09:00 sıfırlanır",
    "todayCount": 5, "todayDetail": "son: 14:20",
    "lanes": [{"id": "FACEBOARDTAB1", "doing": "test koşuyor", "age": "4 dk"},
              {"id": "FACEPANE1", "doing": "rapor yazıyor", "age": "12 dk"}],
    "idleLabel": "1 hat boşta",
    "plan": [{"label": "FACEPANE1", "current": False}, {"label": "FACEBOARDTAB1", "current": True},
             {"label": "FACESHELL2", "current": False}],
    "summary": "Bugün beş dilim main'e girdi; kota planın altında.",
}


class Face(QObject):
    """The fake `face`: tokens and a switchable board."""

    boardChanged = Signal()

    def __init__(self, board) -> None:
        super().__init__()
        self._board = board

    def set_board(self, board) -> None:
        self._board = board
        self.boardChanged.emit()

    tokens = Property("QVariantMap", lambda self: TOKENS, constant=True)
    board = Property("QVariantMap", lambda self: self._board, notify=boardChanged)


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


def shown(item):                                  # every item that is drawn
    if not item.isVisible() or item.opacity() == 0:
        return
    yield item
    for child in item.childItems():
        yield from shown(child)


def no_comments(text):
    return re.sub(r"//[^\n]*", "", text)


def code_only(text):                              # comments and string literals removed
    return re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', no_comments(text))


class StaticContractTests(unittest.TestCase):
    """The QML contract read from the source."""

    def setUp(self):
        self.text = FILE.read_text(encoding="utf-8")

    def test_imports_and_no_outside_world(self):
        imports = {line.strip() for line in self.text.splitlines() if line.strip().startswith("import ")}
        self.assertLessEqual(imports, {"import QtQuick", "import QtQuick.Templates as T"})
        banned = re.compile(r"openUrlExternally|XMLHttpRequest|LocalStorage|FileDialog|WebSocket|"
                            r"\bQt\.(?:include|createComponent|createQmlObject|resolvedUrl)\b|\bsource\s*:|\bfetch\s*\(")
        self.assertIsNone(banned.search(code_only(self.text)))

    def test_colours_and_sizes_come_from_tokens(self):
        text = no_comments(self.text)
        self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", text))
        self.assertIsNone(re.search(r"\bQt\.(?:rgba|hsla|hsva|lighter|darker|tint|color)\b", text))
        self.assertIsNone(re.search(r'\bcolor\s*:\s*"(?!transparent")', text))
        for line in code_only(self.text).splitlines():
            bare = re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])", line)
            self.assertLessEqual(set(bare), {"0", "1", "2"}, line)

    def test_every_text_is_plain(self):
        text = code_only(self.text)
        texts = len(re.findall(r"\b(?:Text|TextEdit)\s*\{", text))
        self.assertGreater(texts, 0)
        self.assertEqual(texts, len(re.findall(r"textFormat:\s*(?:Text|TextEdit)\.PlainText\b", text)))
        self.assertIsNone(re.search(r"RichText|StyledText|MarkdownText|AutoText|onLinkActivated", text))

    def test_no_motion_timer_press_or_clickable(self):
        banned = re.compile(r"\b(?:Timer|onPressAndHold|pressAndHold|Behavior|Transition|transitions|states|"
                            r"\w*Animation|MouseArea|TapHandler|\w*Button|onClicked|Accessible\.role)\b")
        self.assertIsNone(banned.search(code_only(self.text)))


class BoardTabTests(unittest.TestCase):
    """The tab against the fake face: layout, hiding, states, width and the accent colour."""

    def setUp(self):
        self.warnings, self.view = [], None
        _NOISE.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(_qt_message))

    def tearDown(self):
        _RECORD[0] = False
        if self.view is not None:
            self.view.close()
            self.view.deleteLater()
            self.view = None
            pump(10)
        self.assertEqual(self.warnings + _NOISE, [])
        self.assertEqual(_SEEN, [])

    def load(self, board):
        self.view, self.face = QQuickView(), Face(board)
        self.view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        self.view.rootContext().setContextProperty("face", self.face)
        self.view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.view.resize(WIDTH, HEIGHT)
        self.view.setSource(QUrl.fromLocalFile(str(FILE)))
        self.assertEqual(self.view.status(), QQuickView.Status.Ready, [e.toString() for e in self.view.errors()])
        self.view.show()
        pump(80)
        self.root = self.view.rootObject()

    def items(self, name):
        return [i for i in walk(self.root) if i.objectName() == name]

    def one(self, name):
        found = self.items(name)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def ev(self, item, expr):
        result = QQmlExpression(self.view.rootContext(), item, expr).evaluate()
        return result[0] if isinstance(result, tuple) else result

    def rect(self, item):
        p = item.mapToScene(QPointF(0, 0))
        return p.x(), p.y(), item.width(), item.height()

    def texts(self):                              # the text of every drawn Text
        return [i.property("text") for i in shown(self.root) if i.inherits("QQuickText")]

    def drawn(self, text):
        return [i for i in shown(self.root) if i.inherits("QQuickText") and i.property("text") == text]

    def colour(self, item, expr="color"):
        return QColor(self.ev(item, expr)).name()

    # -- acceptance ---------------------------------------------------------

    def test_warning_free_states(self):           # negative 1: every state loads and switches without a warning
        cases = {"full": FULL, "missing": {}, "empty lists": {**FULL, "lanes": [], "plan": [], "idleLabel": ""},
                 "unknown pct": {**FULL, "usagePct": -1, "planPct": -1, "limitPct": -1},
                 "unknown": {**FULL, "state": "unknown"}, "stale": {**FULL, "state": "stale"}}
        self.load(FULL)
        for name, board in cases.items():
            with self.subTest(name):
                self.face.set_board(board)
                pump(30)
                self.assertEqual(self.warnings + _NOISE, [])

    def test_top_grid_tiles(self):                # acceptance 1
        self.load(FULL)
        content = self.one("boardContent")
        self.assertEqual(self.rect(content)[:2], (TOKENS["space_24"], TOKENS["space_20"]))
        hat, waiting = self.one("tileHat"), self.one("tileWaiting")
        hx, hy, hw, _ = self.rect(hat)
        wx, wy, ww, _ = self.rect(waiting)
        self.assertEqual(hy, wy)
        self.assertEqual(wx - (hx + hw), TOKENS["space_12"])
        self.assertAlmostEqual(hw, ww)
        for name in ("tileHat", "tileWaiting", "tileQuota", "tileToday"):
            tile = self.one(name)
            self.assertEqual(self.colour(tile), TOKENS["color_surface1"].lower())
            self.assertEqual(self.colour(tile, "border.color"), TOKENS["color_line1"].lower())
            self.assertEqual(self.ev(tile, "border.width"), 1)
            self.assertEqual(self.ev(tile, "radius"), TOKENS["radius_panel"])
        for name in ("tileQuota", "tileToday"):   # these two span both columns
            self.assertAlmostEqual(self.rect(self.one(name))[2], hw + ww + TOKENS["space_12"])

    def test_tile_values(self):                   # acceptance 2, 4
        self.load(FULL)
        texts = self.texts()
        for want in ("HAT", "3", " / 4", "1 hazır", "SENDEN BEKLEYEN", "2", "olunca halka kehribara döner",
                     "BUGÜN MAİN'E GİREN", "5", " yeni dilim", "son: 14:20"):
            self.assertIn(want, texts)

    def test_quota_bar_and_ticks(self):           # acceptance 3
        self.load(FULL)
        self.assertIn("%40", self.texts())
        self.assertIn(" · plan %55", self.texts())
        self.assertIn("Pzt 09:00 sıfırlanır", self.texts())
        self.assertIn("Beyaz çizgi: plan · kehribar çizgi: %95 sınırı", self.texts())
        track, fill = self.one("quotaTrack"), self.one("quotaFill")
        self.assertEqual(track.height(), TOKENS["size_bar"])
        self.assertEqual(self.ev(track, "radius"), TOKENS["radius_pill"])
        self.assertEqual(self.colour(track), TOKENS["color_line1"].lower())
        self.assertEqual(self.colour(fill), TOKENS["color_accent"].lower())
        self.assertAlmostEqual(fill.width(), track.width() * 0.4, places=3)
        tx, ty, tw, th = self.rect(track)
        for name, at, colour in (("tickPlan", 0.55, "text1"), ("tickLimit", 0.95, "needs_you")):
            tick = self.one(name)
            self.assertTrue(tick.isVisible(), name)
            x, y, w, h = self.rect(tick)
            self.assertEqual((w, h), (TOKENS["size_tick_w"], TOKENS["size_tick_h"]))
            self.assertAlmostEqual(x + w / 2, tx + tw * at, places=3)
            self.assertAlmostEqual(y + h / 2, ty + th / 2, places=3)
            self.assertEqual(self.colour(tick), TOKENS[f"color_{colour}"].lower())

    def test_lane_rows(self):                     # acceptance 5
        self.load(FULL)
        rows = self.items("laneRow")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertGreaterEqual(row.height(), TOKENS["size_control_min"])
            rule, lane_id, age, doing = row.childItems()
            self.assertEqual((rule.y(), rule.height(), rule.width()), (0, 1, row.width()))
            self.assertEqual(self.colour(rule), TOKENS["color_line1"].lower())
            self.assertEqual(lane_id.width(), 150)
            self.assertEqual(self.ev(lane_id, "elide"), 1)               # Text.ElideRight
            self.assertEqual(self.ev(lane_id, "font.family"), TOKENS["type_family_mono"])
            self.assertEqual(self.ev(lane_id, "font.pixelSize"), round(TOKENS["type_mono_size"]))
            self.assertEqual(self.colour(doing), TOKENS["color_text_soft"].lower())
            self.assertEqual(self.ev(age, "font.family"), TOKENS["type_family_mono"])
            self.assertEqual(self.colour(age), TOKENS["color_text3"].lower())
            self.assertAlmostEqual(self.rect(age)[0] + age.width(), self.rect(row)[0] + row.width())
        idle = self.one("idleRow")
        top, text, bottom = idle.childItems()
        self.assertEqual(self.ev(text, "text"), "1 hat boşta")
        self.assertEqual(self.colour(text), TOKENS["color_text3"].lower())
        self.assertEqual((top.y(), bottom.y() + bottom.height()), (0, idle.height()))

    def test_plan_chips(self):                    # acceptance 6
        self.load(FULL)
        chips = self.items("planChip")
        self.assertEqual(len(chips), 3)
        for chip, current in zip(chips, (False, True, False)):
            fill, line = ("accent_surface", "accent_line") if current else ("surface1", "line2")
            self.assertEqual(self.colour(chip), TOKENS[f"color_{fill}"].lower())
            self.assertEqual(self.colour(chip, "border.color"), TOKENS[f"color_{line}"].lower())
            self.assertEqual(self.ev(chip, "radius"), TOKENS["radius_code"])
            label = chip.childItems()[0]
            self.assertEqual((label.x(), label.y()), (TOKENS["space_10"], TOKENS["space_4"]))
            self.assertEqual(self.ev(label, "font.family"), TOKENS["type_family_mono"])
        arrows = self.drawn("→")
        self.assertEqual(len(arrows), 2)
        self.assertEqual(self.colour(arrows[0]), TOKENS["color_disabled_glyph"].lower())
        gap = self.rect(chips[1])[0] - (self.rect(chips[0])[0] + chips[0].width())
        self.assertEqual(gap, TOKENS["space_8"] * 2 + arrows[0].width())

    def test_summary(self):                       # acceptance 7
        self.load(FULL)
        line = self.drawn(FULL["summary"])
        self.assertEqual(len(line), 1)
        self.assertEqual(self.colour(line[0]), TOKENS["color_text_soft"].lower())
        self.assertEqual(self.ev(line[0], "font.pixelSize"), TOKENS["type_cell_size"])
        self.assertEqual(self.ev(line[0], "wrapMode"), 4)                # Text.Wrap

    def test_hidden_then_filled_shows_values(self):  # FIX F1: a hidden value or summary must not latch hidden
        starts = {"ok empty": {"state": "ok"}, "unknown": {"state": "unknown"}, "missing": {},
                  "unknown full": {**FULL, "state": "unknown"},
                  "empty values": {**FULL, "lanesRunning": None, "waiting": "  ", "todayCount": float("nan"), "summary": ""}}
        for name, start in starts.items():
            with self.subTest(name):
                self.load(start)
                for board in (FULL, {**FULL, "state": "unknown"}, FULL):   # also hide again after showing
                    self.face.set_board(board)
                    pump(30)
                self.assertTrue(self.one("sectionSummary").isVisible())
                texts = self.texts()
                for want in ("3", " / 4", "2", "5", " yeni dilim", FULL["summary"]):
                    self.assertIn(want, texts)
                self.face.set_board({**FULL, "lanesRunning": None, "summary": ""})   # and data going away still hides
                pump(30)
                self.assertFalse(self.one("sectionSummary").isVisible())
                self.assertNotIn(" / 4", self.texts())
                self.view.close()
                self.view.deleteLater()
                self.view = None
                pump(10)

    def test_hiding_rule(self):                   # acceptance 8
        self.load({"state": "ok"})
        for name in ("sectionNow", "sectionPlan", "sectionSummary", "quotaFill", "tickPlan", "tickLimit"):
            self.assertFalse(self.one(name).isVisible(), name)
        self.assertEqual(sorted(t for t in self.texts() if t), sorted(
            ["HAT", "SENDEN BEKLEYEN", "olunca halka kehribara döner", "HAFTALIK KOTA",
             "Beyaz çizgi: plan · kehribar çizgi: %95 sınırı", "BUGÜN MAİN'E GİREN"]))
        self.face.set_board({**FULL, "lanes": [], "idleLabel": ""})
        pump(30)
        self.assertFalse(self.one("sectionNow").isVisible())
        self.face.set_board({**FULL, "lanes": []})
        pump(30)
        self.assertTrue(self.one("sectionNow").isVisible())
        self.assertTrue(self.one("idleRow").isVisible())

    def test_unknown_shows_one_line(self):        # acceptance 8
        self.load({**FULL, "state": "unknown"})
        for board in ({**FULL, "state": "unknown"}, {**FULL, "state": "bozuk"}, {**FULL, "state": None}, {}):
            with self.subTest(board.get("state")):
                self.face.set_board(board)
                pump(20)
                self.assertEqual([t for t in self.texts() if t], ["Konveyör verisi okunamadı"])
                self.assertFalse(self.one("boardContent").isVisible())

    def test_stale_is_dimmed(self):               # acceptance 8
        self.load({**FULL, "state": "stale"})
        content = self.one("boardContent")
        self.assertTrue(content.isVisible())
        self.assertAlmostEqual(content.opacity(), 0.6)
        self.assertFalse(self.one("boardUnknown").isVisible())
        self.face.set_board(FULL)
        pump(30)
        self.assertEqual(content.opacity(), 1)

    def test_vertical_scroll_only(self):          # acceptance 9
        self.load({**FULL, "summary": "uzun özet " * 3000})
        self.assertEqual(self.ev(self.root, "flickableDirection"), 2)    # Flickable.VerticalFlick
        self.assertEqual(self.ev(self.root, "contentWidth"), WIDTH)
        self.assertGreater(self.ev(self.root, "contentHeight"), HEIGHT)

    # -- negative -----------------------------------------------------------

    def test_bad_pct_is_unknown(self):            # negative 2
        self.load(FULL)
        for bad in (101, -5, -1, float("nan"), float("inf"), "50", None, True, [], {}):
            with self.subTest(bad=bad):
                self.face.set_board({**FULL, "usagePct": bad, "planPct": bad, "limitPct": bad})
                pump(20)
                for name in ("quotaFill", "tickPlan", "tickLimit"):
                    self.assertFalse(self.one(name).isVisible(), name)
        track, fill = self.one("quotaTrack"), self.one("quotaFill")
        for edge in (0, 100):
            self.face.set_board({**FULL, "usagePct": edge, "planPct": edge, "limitPct": edge})
            pump(20)
            self.assertTrue(fill.isVisible())
            tx, _, tw, _ = self.rect(track)
            fx, _, fw, _ = self.rect(fill)
            self.assertGreaterEqual(fx, tx)
            self.assertLessEqual(fx + fw, tx + tw)
            for name in ("tickPlan", "tickLimit"):
                self.assertTrue(self.one(name).isVisible(), (name, edge))
                x, _, w, _ = self.rect(self.one(name))
                self.assertGreaterEqual(x, tx)
                self.assertLessEqual(x + w, tx + tw)

    def fresh(self, board):                       # a new view per case, so no destroyed delegate is counted
        if self.view is not None:
            self.view.close()
            self.view.deleteLater()
            self.view = None
            pump(10)
        self.load(board)

    def tile_texts(self, name):
        return sorted(t for t in (i.property("text") for i in shown(self.one(name)) if i.inherits("QQuickText")) if t)

    def test_counts_take_text_or_finite_number(self):   # FIX2 F1: contract 12 sends counts as text
        good = {"7": "7", 7: "7", "7 hat": "7 hat", 0: "0", "0": "0", 2.5: "2.5"}
        bad = ("", "   ", None, True, False, float("nan"), float("inf"), [], {})
        self.load(FULL)
        cases = (("waiting", "tileWaiting", lambda v: [v]),
                 ("lanesRunning", "tileHat", lambda v: [v, " / 4"]),
                 ("lanesMax", "tileHat", lambda v: [" / " + v]),
                 ("todayCount", "tileToday", lambda v: [v, " yeni dilim"]))
        for key, tile, adds in cases:
            self.face.set_board({**FULL, key: ""})
            pump(20)
            base = self.tile_texts(tile)          # the tile with this value empty: labels and the other value only
            self.assertTrue(base, key)
            for value, shown_as in good.items():
                with self.subTest(key=key, value=value):
                    self.face.set_board({**FULL, key: value})
                    pump(20)
                    self.assertEqual(self.tile_texts(tile), sorted(base + adds(shown_as)))
            for value in bad:
                with self.subTest(key=key, value=value):
                    self.face.set_board({**FULL, key: value})
                    pump(20)
                    self.assertEqual(self.tile_texts(tile), sorted(base))

    def test_plan_drops_label_less_entries(self):     # FIX2 F2: no stray arrow, no bare Plan heading
        cases = (([{"label": ""}, {"label": "X"}], ["X"]),
                 ([None, "bad", {}, {"label": "A"}, {"label": "  "}, {"label": 5}, {"label": "B", "current": True}],
                  ["A", "B"]),
                 ([{"label": ""}, {"label": " "}, None, "bad", {}, {"label": None}, {"label": 5}], []))
        for plan, labels in cases:
            with self.subTest(labels=labels):
                self.fresh({**FULL, "plan": plan})
                chips = self.items("planChip")
                self.assertEqual([self.ev(c.childItems()[0], "text") for c in chips], labels)
                self.assertEqual(len(self.drawn("→")), max(0, len(labels) - 1))
                self.assertEqual(self.one("sectionPlan").isVisible(), bool(labels))
                self.assertEqual("PLAN" in self.texts(), bool(labels))

    def test_lanes_drop_text_less_entries(self):      # FIX2 F3: no blank row with a divider
        junk = [None, "bad", 5, {}, {"id": "", "doing": " ", "age": ""}, {"id": None, "doing": 3}]
        cases = ((junk + [{"id": "A"}, {"age": "3 dk"}, {"doing": "koşuyor"}], "1 hat boşta", 3),
                 (junk, "1 hat boşta", 0),
                 (junk, "", 0))
        for lanes, idle, rows in cases:
            with self.subTest(rows=rows, idle=idle):
                self.fresh({**FULL, "lanes": lanes, "idleLabel": idle})
                self.assertEqual(len(self.items("laneRow")), rows)
                self.assertEqual(self.one("sectionNow").isVisible(), bool(rows or idle))

    def test_long_text_never_widens(self):        # negative 3
        lanes = [{"id": MEGA, "doing": MEGA, "age": MEGA} for _ in range(8)]
        plan = [{"label": MEGA, "current": i == 2} for i in range(6)]
        self.load({**FULL, "lanes": lanes, "plan": plan, "idleLabel": MEGA})
        self.assertEqual(len(self.items("laneRow")), 8)
        self.assertEqual(len(self.items("planChip")), 6)
        self.assertEqual(self.view.grabWindow().width(), WIDTH)
        for item in shown(self.root):
            x, _, w, _ = self.rect(item)
            with self.subTest(item=item.objectName() or type(item).__name__):
                self.assertGreaterEqual(x, -0.5)
                self.assertLessEqual(x + w, WIDTH + 0.5)

    def test_accent_only_in_fill(self):           # negative 5
        plain = [{"label": "FACEPANE1", "current": False}, {"label": "FACESHELL2", "current": False}]
        self.load({**FULL, "plan": plain})
        accent = QColor(TOKENS["color_accent"])
        fill = self.one("quotaFill")
        fx, fy, fw, fh = self.rect(fill)

        def accent_pixels():
            image = self.view.grabWindow()
            ratio = image.devicePixelRatio()
            found = []
            for y in range(image.height()):
                for x in range(image.width()):
                    c = image.pixelColor(x, y)
                    if max(abs(c.red() - accent.red()), abs(c.green() - accent.green()),
                           abs(c.blue() - accent.blue())) <= 6:
                        found.append((x / ratio, y / ratio))
            return found

        found = accent_pixels()
        self.assertGreater(len(found), 0)
        for x, y in found:
            self.assertTrue(fx - 1 <= x <= fx + fw + 1 and fy - 1 <= y <= fy + fh + 1, (x, y))
        self.face.set_board({**FULL, "plan": plain, "usagePct": -1})
        pump(30)
        self.assertEqual(accent_pixels(), [])
        self.assertTrue(math.isfinite(fw))


if __name__ == "__main__":
    unittest.main()
