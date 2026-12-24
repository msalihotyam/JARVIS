"""FACEBOARDTAB1: canvas frame 6, the Konveyör tab - a read-only summary of face.board.

* Display-ready data only: empty text hides its line, an empty list its section, -1 its tick or fill.
* "unknown" draws one line; "stale" draws everything at 60%.
* Only the conveyor controls are clickable, nothing scrolls sideways, and the accent colour is the quota fill only.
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

from PySide6.QtCore import QObject, QPointF, Property, QtMsgType, QUrl, Signal, Slot, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlExpression  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis.face import board_view  # noqa: E402
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402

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
    "lanes": [{"id": "FACEBOARDTAB1", "title": "Konveyör satırları", "model": "opus / high",
               "doing": "test koşuyor", "age": "4 dk"},
              {"id": "FACEPANE1", "title": "Pano", "model": "bilinmiyor", "doing": "rapor yazıyor", "age": "12 dk"}],
    "idleLabel": "1 hat boşta",
    "staleMark": "", "readError": "", "conveyorLabel": "canlı · bant B2",
    "queue": [{"title": "FACESHELL2", "state": "hazır", "wait": ""},
              {"title": "FACEPANE2", "state": "bekliyor", "wait": "bekliyor: FACEPANE1"}],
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
        self.calls = []

    def set_board(self, board) -> None:
        self._board = board
        self.boardChanged.emit()

    @Slot(str, str, int)
    def conveyorControl(self, action, slice_id, n):
        self.calls.append((action, slice_id, n))  # FACECONVCTL1: records the conveyor clicks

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
        self.assertLessEqual(imports, {"import QtQuick", "import QtQuick.Controls as T"})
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
                            r"\w*Animation|MouseArea|TapHandler)\b")
        code = code_only(self.text)
        self.assertIsNone(banned.search(code))
        # FACECONVCTL1: only the conveyor controls are clickable; each is a ctl-named object.
        self.assertEqual(re.findall(r"\bT\.AbstractButton\b", code), ["T.AbstractButton"])
        for found in re.finditer(r"\bonClicked\b|\bAccessible\.role\b", code):
            self.assertRegex(code[:found.start()].rsplit("id:", 1)[-1], r"^\s*ctl")

    def test_k41_waiting_not_read_and_phone_text_untouched(self):   # A1, A5, N4, N5 (FACECONVROWS1B)
        self.assertNotIn("waiting", code_only(self.text))
        self.assertNotIn("Senden bekleyen", self.text)
        self.assertNotIn("SENDEN BEKLEYEN", self.text)   # FACECONVROWS1C: the FACECILA9 caption is gone too
        conveyor = (ROOT / "scripts" / "conveyor.py").read_text(encoding="utf-8")
        self.assertIn("def durum_text", conveyor)
        for name in ("board_view", "staleMark", "readError", "conveyorLabel", "jarvis.face", "BoardTab"):
            self.assertNotIn(name, conveyor)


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
        cases = {"full": FULL, "missing": {},
                 "empty lists": {**FULL, "lanes": [], "plan": [], "queue": [], "idleLabel": ""},
                 "marks": {**FULL, "staleMark": "pano eski", "readError": "pano okunamadı"},
                 "bad lists": {**FULL, "queue": "x", "lanes": 5, "conveyorLabel": None},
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
        self.assertEqual(self.items("tileWaiting"), [])   # K41: no "Senden bekleyen" tile (FACECONVROWS1B)
        hw = self.rect(self.one("tileHat"))[2]
        for name in ("tileHat", "tileQuota", "tileToday"):
            tile = self.one(name)
            self.assertEqual(self.colour(tile), TOKENS["color_surface1"].lower())
            self.assertEqual(self.colour(tile, "border.color"), TOKENS["color_line1"].lower())
            self.assertEqual(self.ev(tile, "border.width"), 1)
            self.assertEqual(self.ev(tile, "radius"), TOKENS["radius_panel"])
        for name in ("tileQuota", "tileToday"):   # every tile spans the full width
            self.assertAlmostEqual(self.rect(self.one(name))[2], hw)
        self.assertAlmostEqual(hw, self.one("boardContent").width())

    def test_tile_values(self):                   # acceptance 2, 4
        self.load(FULL)
        texts = self.texts()
        for want in ("HAT", "3", " / 4", "1 hazır", "BUGÜN MAİN'E GİREN", "5", " yeni dilim", "son: 14:20"):
            self.assertIn(want, texts)
        for gone in ("SENDEN BEKLEYEN", "Senden bekleyen", "2", "olunca halka kehribara döner"):   # K41 (FACECONVROWS1C)
            self.assertNotIn(gone, texts)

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
            rule, lane_id, age, middle = row.childItems()
            title, doing = middle.childItems()
            self.assertEqual(self.colour(title), TOKENS["color_text1"].lower())
            self.assertEqual(self.ev(title, "textFormat"), 0)            # Text.PlainText
            self.assertEqual(self.ev(title, "elide"), 1)
            self.assertGreaterEqual(self.rect(title)[0], self.rect(lane_id)[0] + lane_id.width())
            self.assertLessEqual(self.rect(title)[0] + title.width(), self.rect(age)[0])
            self.assertLess(self.rect(title)[1], self.rect(doing)[1])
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
        self.assertEqual([self.ev(r.childItems()[3].childItems()[0], "text") for r in rows],
                         ["Konveyör satırları · opus / high", "Pano · bilinmiyor"])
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
                for want in ("3", " / 4", "5", " yeni dilim", FULL["summary"]):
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
        for name in ("sectionNow", "sectionQueue", "boardStatus", "sectionPlan", "sectionSummary",
                     "quotaFill", "tickPlan", "tickLimit"):
            self.assertFalse(self.one(name).isVisible(), name)
        self.assertEqual(sorted(t for t in self.texts() if t), sorted(
            ["HAT", "HAFTALIK KOTA", "Beyaz çizgi: plan · kehribar çizgi: %95 sınırı", "BUGÜN MAİN'E GİREN"]))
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
        cases = (("lanesRunning", "tileHat", lambda v: [v, " / 4"]),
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
        lanes = [{"id": MEGA, "title": MEGA, "model": MEGA, "doing": MEGA, "age": MEGA} for _ in range(8)]
        plan = [{"label": MEGA, "current": i == 2} for i in range(6)]
        queue = [{"title": MEGA, "state": MEGA, "wait": MEGA} for _ in range(8)]
        self.load({**FULL, "lanes": lanes, "plan": plan, "idleLabel": MEGA, "queue": queue,
                   "staleMark": MEGA, "readError": MEGA, "conveyorLabel": MEGA})
        self.assertEqual(len(self.items("laneRow")), 8)
        self.assertEqual(len(self.items("queueRow")), 8)
        self.assertEqual(len(self.items("planChip")), 6)
        self.assertEqual(self.view.grabWindow().width(), WIDTH)
        for item in shown(self.root):
            x, _, w, _ = self.rect(item)
            with self.subTest(item=item.objectName() or type(item).__name__):
                self.assertGreaterEqual(x, -0.5)
                self.assertLessEqual(x + w, WIDTH + 0.5)

    # -- FACECONVROWS1B: conveyor rows, state and marks ----------------------

    def test_conveyor_state_line(self):           # objective: alive, paused, band, error
        for label in ("canlı · bant B2", "durmuş · duraklatıldı · bant B2 · hata: kırık"):
            with self.subTest(label=label):
                self.fresh({**FULL, "conveyorLabel": label})
                line = self.drawn(label)
                self.assertEqual(len(line), 1)
                self.assertEqual(line[0].objectName(), "conveyorState")
                self.assertEqual(self.colour(line[0]), TOKENS["color_text2"].lower())
                self.assertEqual(self.ev(line[0], "textFormat"), 0)
        self.face.set_board({**FULL, "conveyorLabel": ""})
        pump(20)
        self.assertFalse(self.one("conveyorState").isVisible())
        self.assertFalse(self.one("boardStatus").isVisible())

    def test_blank_text_draws_no_line(self):      # F2 #07: whitespace is not text
        lane = {**FULL["lanes"][0], "title": "   ", "model": "m"}
        self.load({**FULL, "readError": " ", "staleMark": "\t", "conveyorLabel": "canlı", "lanes": [lane]})
        self.assertFalse(self.one("boardReadError").isVisible())
        self.assertFalse(self.one("boardStaleMark").isVisible())
        self.assertTrue(self.one("conveyorState").isVisible())
        self.assertEqual(len(self.drawn("m")), 1)
        self.assertEqual(self.drawn("    · m"), [])

    def test_queue_rows(self):                    # objective: ready queue title, state, wait_on / why
        self.load(FULL)
        self.assertTrue(self.one("sectionQueue").isVisible())
        self.assertEqual(len(self.drawn("HAZIR KUYRUK")), 1)
        rows = self.items("queueRow")
        self.assertEqual(len(rows), 2)
        for row, want in zip(rows, FULL["queue"]):
            self.assertGreaterEqual(row.height(), TOKENS["size_control_min"])
            rule, state, ctl, wait, title = row.childItems()
            self.assertEqual(ctl.objectName(), "queueControls")  # FACECONVCTL1: the row's control strip
            self.assertEqual((rule.y(), rule.height(), rule.width()), (0, 1, row.width()))
            self.assertEqual(self.colour(rule), TOKENS["color_line1"].lower())
            self.assertEqual([self.ev(i, "text") for i in (title, state, wait)],
                             [want["title"], want["state"], want["wait"]])
            self.assertEqual(state.width(), 150)
            self.assertEqual(self.ev(state, "font.family"), TOKENS["type_family_mono"])
            self.assertEqual(self.colour(state), TOKENS["color_text3"].lower())
            self.assertEqual(self.colour(title), TOKENS["color_text1"].lower())
            self.assertEqual(self.colour(wait), TOKENS["color_text3"].lower())
            self.assertEqual(wait.isVisible(), bool(want["wait"]))
            for item in (state, wait, title):
                self.assertEqual(self.ev(item, "textFormat"), 0)
                self.assertEqual(self.ev(item, "elide"), 1)
            self.assertLessEqual(self.rect(title)[0] + title.width(), self.rect(wait)[0] + 0.5)
            self.assertAlmostEqual(self.rect(wait)[0] + wait.width(), self.rect(row)[0] + row.width())
        self.assertLess(self.rect(self.one("sectionNow"))[1], self.rect(self.one("sectionQueue"))[1])

    def test_long_refusal_keeps_controls_in_the_row(self):  # FACECONVCTL1TFIX3 F3: a 200-char reason stays bounded
        class ConvFace(Face):
            conveyor = Property("QVariantMap", lambda self: {"controls": True, "controlStatus": "",
                                                             "rowStatus": {"S1": "reddedildi: " + "x" * 200}},
                                constant=True)

        board = {**FULL, "queue": [{**FULL["queue"][0], "id": "S1"}]}
        self.view, self.face = QQuickView(), ConvFace(board)
        self.view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        self.view.rootContext().setContextProperty("face", self.face)
        self.view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.view.resize(WIDTH, HEIGHT)
        self.view.setSource(QUrl.fromLocalFile(str(FILE)))
        self.view.show()
        pump(80)
        self.root = self.view.rootObject()
        row, ctl, status = self.one("queueRow"), self.one("queueControls"), self.one("queueControlStatus")
        self.assertTrue(ctl.isVisible())
        self.assertLessEqual(status.width(), TOKENS["size_col_status"])
        self.assertEqual(self.ev(status, "elide"), 1)
        rx, _, rw, _ = self.rect(row)
        for item in ctl.childItems():
            with self.subTest(item=self.ev(item, "text")):
                x, _, w, _ = self.rect(item)
                self.assertGreaterEqual(x, rx - 0.5)
                self.assertLessEqual(x + w, rx + rw + 0.5)

    def test_empty_lists_draw_nothing(self):      # A3: no row, no empty header
        for name, queue in (("empty", []), ("missing", None), ("not a list", "x"),
                            ("junk", [None, 5, "x", {}, {"title": " ", "state": "", "wait": None}])):
            with self.subTest(name):
                board = {**FULL, "queue": queue, "lanes": [], "idleLabel": ""}
                self.fresh({k: v for k, v in board.items() if v is not None})
                self.assertEqual(self.items("queueRow") + self.items("laneRow"), [])
                self.assertFalse(self.one("sectionQueue").isVisible())
                self.assertFalse(self.one("sectionNow").isVisible())
                for header in ("HAZIR KUYRUK", "ŞU AN"):
                    self.assertNotIn(header, self.texts())

    def test_new_rows_are_plain_text(self):       # A4: inert plain text
        mark = "<b>kalın</b> <a href=\"https://x\">bağ</a> <img src=x>"
        self.load({**FULL, "conveyorLabel": mark, "staleMark": mark, "readError": mark,
                   "lanes": [{"id": "A", "title": mark, "model": mark, "doing": mark, "age": "1 dk"}],
                   "queue": [{"title": mark, "state": mark, "wait": mark}]})
        found = [i for i in shown(self.root) if i.inherits("QQuickText") and mark in i.property("text")]
        self.assertEqual(len(found), 8)                   # three marks, lane title and doing, queue row
        for item in found:
            self.assertEqual(self.ev(item, "textFormat"), 0)
            self.assertEqual(self.ev(item, "hoveredLink"), "")

    def test_waiting_never_drawn(self):           # A1, A5, N4: waiting is UNKNOWN, never a count
        for waiting in ("17", 17, "senden 9", ""):
            with self.subTest(waiting=waiting):
                self.fresh({**FULL, "waiting": waiting})
                texts = self.texts()
                self.assertEqual(self.items("tileWaiting"), [])
                for gone in ("SENDEN BEKLEYEN", "Senden bekleyen", "olunca halka kehribara döner", "17", "senden 9"):
                    self.assertNotIn(gone, texts)

    def test_unknown_field_ignored(self):         # N2, A1: a field outside the map is never drawn
        self.load(FULL)
        want = sorted(t for t in self.texts() if t)
        extra = {**FULL, "attention": ["GİZLİ"] * 10, "out_now": "GİZLİ", "waiting_for_salih": 10,
                 "lanes": [{**lane, "secret": "GİZLİ", "branch": "GİZLİ"} for lane in FULL["lanes"]],
                 "queue": [{**row, "why": "GİZLİ", "wait_on": ["GİZLİ"]} for row in FULL["queue"]]}
        self.fresh(extra)
        self.assertEqual(sorted(t for t in self.texts() if t), want)

    def board(self, now, **more):                 # the real board_view output, clock injected
        values = {"updated": 1_000_000, "lanes_running": 1, "lanes_max": 4, "ready_count": 2, "alive": True,
                  "lanes": [{"id": "L1", "title": None, "model": None, "since": 999_400}],
                  "queue_rows": [{"title": None, "state": None}, {"title": "Q2", "state": "ready"}], **more}
        return board_view.to_face(values, now)

    def test_stale_mark_above_rows(self):         # A2: over five minutes, injected clock
        self.load(self.board(1_000_000 + 300))
        self.assertEqual(self.drawn("pano eski"), [])
        self.face.set_board(self.board(1_000_000 + 301))
        pump(30)
        mark = self.drawn("pano eski")
        self.assertEqual(len(mark), 1)
        self.assertEqual(self.colour(mark[0]), TOKENS["color_needs_you"].lower())
        y = self.rect(mark[0])[1]
        for name in ("laneRow", "queueRow", "tileHat"):
            self.assertLess(y, min(self.rect(i)[1] for i in self.items(name)), name)

    def test_unreadable_keeps_view_and_marks(self):   # N1: previous view plus "pano okunamadı"
        self.load(self.board(1_000_000 + 10, unreadable=True))
        mark = self.drawn("pano okunamadı")
        self.assertEqual(len(mark), 1)
        self.assertEqual(self.colour(mark[0]), TOKENS["color_needs_you"].lower())
        self.assertEqual((len(self.items("laneRow")), len(self.items("queueRow"))), (1, 2))
        self.assertLess(self.rect(mark[0])[1], self.rect(self.one("tileHat"))[1])
        self.face.set_board(self.board(1_000_000 + 10))
        pump(30)
        self.assertEqual(self.drawn("pano okunamadı"), [])

    def test_end_to_end_from_board_view(self):    # A6: null fields show "bilinmiyor"
        self.load(self.board(1_000_000 + 10))
        self.assertEqual(len(self.drawn("bilinmiyor · bilinmiyor")), 1)   # lane title · model
        self.assertEqual(len(self.drawn("bilinmiyor")), 3)                # lane doing, queue title and state of row 1
        self.assertEqual(len(self.drawn("Q2")), 1)
        self.assertEqual(len(self.drawn("hazır")), 1)
        self.assertEqual(len(self.drawn("canlı")), 1)

    def test_rows_never_exceed_board(self):       # A6: at most what the board holds
        many = self.board(1_000_000 + 10, lanes=[{"id": f"L{i}"} for i in range(20)],
                          queue_rows=[{"title": f"Q{i}", "state": "ready"} for i in range(20)])
        self.load(many)
        self.assertEqual((len(self.items("laneRow")), len(self.items("queueRow"))), (12, 8))
        for count in (0, 1, 3):
            with self.subTest(count=count):
                self.fresh({**FULL, "queue": FULL["queue"][:1] * count})
                self.assertEqual(len(self.items("queueRow")), count)

    def test_twelve_lanes_fit_the_narrowest_pane(self):    # LANECAP2RL F1: no overlap, the page scrolls down
        lanes = [{"id": f"LANECAPLONGID{i}", "title": f"Uzun bir dilim başlığı {i}", "model": "opus / high",
                  "since": 999_400} for i in range(12)]
        queue = [{"title": f"Q{i}", "state": "ready"} for i in range(8)]
        self.load(self.board(1_000_000 + 10, lanes=lanes, queue_rows=queue))
        width, height = 252, 480                  # FaceWindow.paneWidth of a compact window (960 to 1055 wide)
        self.view.resize(width, height)
        pump(60)
        rows = sorted((self.rect(row) for row in self.items("laneRow") + self.items("queueRow")), key=lambda r: r[1])
        self.assertEqual(len(rows), 20)
        for (_, y, _, h), (_, below, _, _) in zip(rows, rows[1:]):
            self.assertGreater(h, 0)
            self.assertLessEqual(y + h, below + 0.5)
        texts = [self.rect(i) for row in self.items("laneRow") for i in shown(row)
                 if i.inherits("QQuickText") and i.property("text")]
        self.assertGreaterEqual(len(texts), 24)
        for k, (x, y, w, h) in enumerate(texts):
            self.assertGreaterEqual(x, 0)
            self.assertLessEqual(x + w, width + 0.5)
            for x2, y2, w2, h2 in texts[k + 1:]:
                self.assertFalse(x + w > x2 + 0.5 and x2 + w2 > x + 0.5 and y + h > y2 + 0.5 and y2 + h2 > y + 0.5)
        self.assertEqual(self.ev(self.root, "contentWidth"), width)
        bottom = self.ev(self.root, "contentHeight")
        self.assertGreater(bottom, height)
        self.root.setProperty("contentY", bottom - height)
        pump(30)
        _, y, _, h = self.rect(max(self.items("queueRow"), key=lambda row: self.rect(row)[1]))
        self.assertGreaterEqual(y, 0)
        self.assertLessEqual(y + h, height)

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

    # -- ASTRAFIX4: only the tile side text wraps, to two lines -------------

    def side(self, text):                         # the quota tile's side text and its caption
        found = self.drawn(text)
        self.assertEqual(len(found), 1, text[:40])
        side = found[0]
        cap = [c for c in side.parentItem().childItems() if c is not side][0]
        return side, cap

    def assert_side_bounded(self, side, cap):
        header = side.parentItem()
        self.assertLessEqual(side.property("lineCount"), 2)
        self.assertLessEqual(side.width(), header.width() / 2 + 0.5)
        self.assertLessEqual(self.rect(cap)[0] + cap.width() + TOKENS["space_10"], self.rect(side)[0] + 0.5)
        self.assertLessEqual(self.rect(side)[0] + side.width(), self.rect(header)[0] + header.width() + 0.5)
        self.assertGreaterEqual(header.height() + 0.5, side.y() + side.height())

    def test_side_text_wraps_to_two_lines(self):  # V1, V6
        text = "sıfırlanma Pzt 11:00 · 3 gün kaldı"
        self.load({**FULL, "resetLabel": text})
        side, cap = self.side(text)
        self.assertEqual((side.property("lineCount"), side.property("truncated")), (2, False))
        self.assert_side_bounded(side, cap)
        self.assertGreater(side.parentItem().height(), cap.height())
        self.assertEqual(self.ev(cap, "wrapMode"), 0)          # the shared Line stays one line (NoWrap)

    def test_side_text_past_two_lines_elides(self):  # V2
        two = "sıfırlanma Pzt 11:00 · 3 gün kaldı"
        self.load({**FULL, "resetLabel": two})
        height = self.side(two)[0].height()
        long = "kaldı " * 400
        self.face.set_board({**FULL, "resetLabel": long})
        pump(30)
        side, cap = self.side(long)
        self.assertEqual((side.property("lineCount"), side.property("truncated")), (2, True))
        self.assertEqual(side.height(), height)
        self.assert_side_bounded(side, cap)

    def test_side_text_one_word_stays_in_cap(self):  # V3
        self.load({**FULL, "resetLabel": MEGA})
        side, cap = self.side(MEGA)
        self.assertTrue(side.property("truncated"))
        self.assert_side_bounded(side, cap)

    def test_short_side_text_is_one_line(self):   # V4
        self.load(FULL)
        side, cap = self.side(FULL["resetLabel"])
        self.assertEqual((side.property("lineCount"), side.property("truncated")), (1, False))
        self.assert_side_bounded(side, cap)

    def test_hostile_side_text_stays_bounded(self):  # V5
        self.load(FULL)

        def check(value):
            text = value * 40 if len(value) < 1000 else value   # 40 x 100 KB passes QTextLayout's cap on any Text
            self.face.set_board({**FULL, "resetLabel": text})
            pump(20)
            for side in self.drawn(text):
                self.assert_side_bounded(side, [c for c in side.parentItem().childItems() if c is not side][0])
            self.assertEqual(self.warnings + _NOISE, [])
        each(self, HOSTILE_TEXT, check)


if __name__ == "__main__":
    unittest.main()
