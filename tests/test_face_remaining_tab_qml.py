"""FACEKALAN1B: canvas frame 4, the Kalanlar tab - a read-only three-column list drawn from face.remaining.

* Title, "JARVIS günceller" meta line, then a Parça / Kalan iş / Durum table, one row per entry, at most 20.
* FACEJOBS1: Sürüyor and Bitti job sections from face.jobs; the one clickable thing is Durdur -> face.stopJob(id).
* It runs against a fake `face` (no backend). Bad input draws as normal or is skipped.
* One QML warning fails a test; huge values elide or wrap and never widen the tab.
"""
from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QObject, QPointF, Property, QtMsgType, QUrl, Qt, Signal, Slot, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QFont, QFontMetricsF, QGuiApplication, QImage  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis.face import port, service_host, view, wire  # noqa: E402
from jarvis.face.tokens import as_qml_dict  # noqa: E402
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml" / "RemainingTab.qml"
TK = as_qml_dict()
W, H = 900, 700
PART, STATUS = TK["size_col_part"], TK["size_col_status"]
CELL = TK["space_8"] + 1                          # cell padding top and bottom
SAMPLE = {"title": "Kalanlar", "updatedLabel": "bugün 09:40", "rows": [
    {"part": "Yeni yüz", "work": "Kalanlar sekmesi ve sağ bölme", "status": "sürüyor", "tone": "normal"},
    {"part": "Mikrofon", "work": "Cihaz seçimini onayla", "status": "senden bekliyor", "tone": "needs_you"},
    {"part": "Telegram", "work": "Sesli mesaj akışı", "status": "sonra", "tone": "later"},
    {"part": "needs_you", "work": "needs_you yazısı renk değildir", "status": "sürüyor", "tone": "normal"},
    {"part": "Bellek", "work": "Eski notları taşı; uzun bir açıklama satırı " * 3, "status": "onay", "tone": "needs_you"},
    {"part": "Rapor", "work": "Haftalık özet", "status": "bitti", "tone": "normal"},
]}
SOFT = {"normal": TK["color_text_soft"], "needs_you": TK["color_needs_you"], "later": TK["color_text3"]}


class Face(QObject):
    """The fake `face`: the locked tokens and one face.remaining value."""

    def __init__(self, remaining, jobs=None) -> None:
        super().__init__()
        self._remaining, self._jobs, self.stopped = remaining, jobs, []

    tokens = Property("QVariantMap", lambda self: TK, constant=True)
    remaining = Property("QVariant", lambda self: self._remaining, constant=True)
    jobs = Property("QVariant", lambda self: self._jobs, constant=True)

    @Slot(str)
    def stopJob(self, job_id):                    # FACEJOBS1: records each Durdur; the real one is view.FaceModel.stopJob
        self.stopped.append(job_id)


class StartFace(Face):
    """AC2VIEW1: the fake `face` that can start a Kalanlar row; plain Face has no such property at all."""

    def __init__(self, remaining, can) -> None:
        super().__init__(remaining)
        self._can, self.started = can, []

    startAvailable = Property("QVariant", lambda self: self._can, constant=True)

    @Slot(str)
    def startRemaining(self, item_id):
        self.started.append(item_id)


class DetailFace(Face):
    """AC3UI1: the fake `face` with a jobDetail that can change; plain Face has no such property at all."""

    jobDetailChanged = Signal()

    def __init__(self, jobs, detail) -> None:
        super().__init__({"rows": []}, jobs)
        self._detail = detail

    def change(self, detail):
        self._detail = detail
        self.jobDetailChanged.emit()

    jobDetail = Property("QVariant", lambda self: self._detail, notify=jobDetailChanged)


class Bare(QObject):
    """A `face` with no remaining property at all: face.remaining is undefined."""

    tokens = Property("QVariantMap", lambda self: TK, constant=True)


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


def num(value):
    return getattr(value, "value", value)


def no_comments(text):
    return re.sub(r"//[^\n]*", "", text)


def code_only(text):                              # comments and string literals removed
    return re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', no_comments(text))


def convertible(value):                           # PySide cannot hand lone surrogates or a 400-digit int to QML
    if isinstance(value, str):
        try:
            value.encode("utf-16")
        except UnicodeEncodeError:
            return False
    return not (isinstance(value, int) and not isinstance(value, bool) and abs(value) > 2**53)


class StaticContractTests(unittest.TestCase):
    """The QML contract read from the source."""

    def setUp(self):
        self.text = QML.read_text(encoding="utf-8")

    def test_imports_and_no_outside_world(self):
        imports = {line.strip() for line in self.text.splitlines() if line.strip().startswith("import ")}
        self.assertEqual(imports, {"import QtQuick"})
        banned = re.compile(r"openUrlExternally|XMLHttpRequest|LocalStorage|FileDialog|WebSocket|"
                            r"\bQt\.(?:include|createComponent|createQmlObject|resolvedUrl)\b|\bsource\s*:|\bfetch\s*\(")
        self.assertIsNone(banned.search(code_only(self.text)))
        contexts = set(re.findall(r"\b([a-z]\w*)\.(?:tokens|remaining)\b", code_only(self.text)))
        self.assertEqual(contexts, {"face"})

    def test_the_question_goes_when_its_job_leaves_the_list(self):
        """CLREV F5: the same job, back in the list later, must not open with the old question."""
        self.assertIn('onQueuedChanged: if (!tab.queued.some(job => job.id === tab.asking)) tab.asking = ""',
                      no_comments(self.text))

    def test_the_button_of_a_cut_run_says_continue(self):
        """VZPACK1: one button, two labels; the question's own last words choose, and only the cut run ends with them."""
        text = no_comments(self.text)
        self.assertIn('readonly property string goLabel: modelData.go.endsWith("Devam etsin mi?") ? qsTr("Devam et") '
                      ': qsTr("Gerçekten çalıştır")', text)
        self.assertIn("text: jobRow.goLabel\n", text)
        self.assertIn('Accessible.name: jobRow.goLabel + " " + jobRow.modelData.title', text)
        self.assertTrue(service_host._CUT_ASK.endswith("Devam etsin mi?"))
        real = service_host._go_question({"folder": "x", "sessions": "10", "corrections": "2", "size": "large"})
        self.assertFalse(real.endswith("Devam etsin mi?"))

    def test_nothing_clickable_or_hoverable(self):  # CHANGED ASSERT (FACEJOBS1C, REMAININGADD1Q): the three buttons
        text = no_comments(self.text)
        self.assertEqual(len(re.findall(r"\bMouseArea\s*\{", text)), 7)  # CHANGED ASSERT (VXMARK1): was 4
        areas = [re.findall(r'objectName:\s*"(\w+)"', part)[:1] for part in text.split("MouseArea {")[1:]]
        self.assertEqual(areas, [["proposalAdd"], ["remainingStart"], ["remainingRemove"], ["jobStop"],
                                 ["jobGo"], ["jobGoStart"], ["jobGoCancel"]])  # CHANGED ASSERT (VXMARK1): the click, its question
        self.assertEqual(re.findall(r"\bonClicked:\s*(.+)", text), [  # CHANGED ASSERT (REMAININGADD1Q)
            "face.addRemaining(proposal.modelData.id)", "face.startRemaining(row.modelData.itemId)",
                          "face.removeRemaining(row.modelData.itemId)",
            "face.stopJob(jobRow.modelData.id)",
            "tab.asking = jobRow.modelData.id", "jobRow.startReal()", 'tab.asking = ""'])  # CHANGED ASSERT (VXMARK1)
        self.assertEqual(re.findall(r"\bface\.goJob\(([^)]*)\)", text), ["modelData.id"])  # VXMARK1: one call, in startReal
        self.assertEqual(set(re.findall(r"\bface\.stopJob\(([^)]*)\)", text)), {"jobRow.modelData.id"})
        self.assertEqual(set(re.findall(r"\bface\.(\w+)\s*\(", text)),  # CHANGED ASSERT (REMAININGADD1Q): no other call
                         {"stopJob", "addRemaining", "removeRemaining", "startRemaining", "goJob"})  # CHANGED ASSERT (VXMARK1)
        self.assertIsNone(re.search(r"TapHandler|\bButton\s*\{|HoverHandler|hoverEnabled|containsMouse|DragHandler|"
                                    r"\bon(?:Pressed|Released|DoubleClicked|Wheel|PositionChanged)\b", text))

    def test_colours_and_sizes_come_from_tokens(self):
        text = no_comments(self.text)
        self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", text))
        self.assertIsNone(re.search(r"\bQt\.(?:rgba|hsla|hsva|lighter|darker|tint|color)\b", text))
        self.assertIsNone(re.search(r'\bcolor\s*:\s*"(?!transparent")', text))
        named = {"readonly property int maxRows: 20", "readonly property int longRun: 64"}
        for line in code_only(self.text).splitlines():
            if line.strip() in named:
                continue
            self.assertLessEqual(set(re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])", line)), {"0", "1", "2"}, line)

    def test_every_text_is_plain(self):
        text = code_only(self.text)
        self.assertEqual(len(re.findall(r"\bText\s*\{", text)), len(re.findall(r"textFormat:\s*Text\.PlainText\b", text)))
        self.assertIsNone(re.search(r"RichText|StyledText|MarkdownText|AutoText|onLinkActivated", text))

    def test_no_timer_motion_or_press_and_hold(self):
        banned = re.compile(r"\b(?:Timer|onPressAndHold|pressAndHold|Behavior|Transition|transitions|states|\w*Animation)\b")
        self.assertIsNone(banned.search(code_only(self.text)))

    def test_row_is_one_accessible_item(self):
        text = no_comments(self.text)
        self.assertEqual(len(re.findall(r"Accessible\.name:\s*accessibleName\b", text)), 1)
        self.assertEqual(len(re.findall(r"Accessible\.ignored:\s*true\b", text)), 3)   # the three cells

    def test_left_aligned_and_vertical_only(self):   # PySide has no converter for these enums
        text = no_comments(self.text)
        self.assertIn("horizontalAlignment: Text.AlignLeft", text)
        self.assertEqual(re.findall(r"flickableDirection:\s*([\w.]+)", text), ["Flickable.VerticalFlick"])
        self.assertIn("contentWidth: width", text)


class RemainingTabTests(unittest.TestCase):
    """The tab against the fake face: layout, type, colour, accessibility, refusal and huge values."""

    def setUp(self):
        self.warnings, self.view, self.face = [], None, None
        _NOISE.clear()
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(qInstallMessageHandler, qInstallMessageHandler(_qt_message))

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

    def load(self, remaining=None, bare=False, width=W, jobs=None, face=None):
        self._close()
        self.face = face if face is not None else Bare() if bare else Face(remaining, jobs)
        self.view = QQuickView()
        self.view.engine().warnings.connect(lambda found: self.warnings.extend(w.toString() for w in found))
        self.view.rootContext().setContextProperty("face", self.face)
        self.view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.view.resize(width, H)
        self.view.setSource(QUrl.fromLocalFile(str(QML)))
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

    def rows(self):
        return [r for r in self.items("remainingRow") if r.isVisible()]

    def cells(self, row):
        return {c.objectName(): c for c in row.childItems()}

    def at(self, item):
        p = item.mapToScene(QPointF(0, 0))
        return p.x(), p.y(), item.width(), item.height()

    def color(self, item):
        return item.property("color").name().upper()

    def font(self, item):
        return item.property("font")

    def assertNear(self, a, b):
        self.assertAlmostEqual(a, b, delta=0.5)

    def assertTypeOf(self, item, kind, colour):
        f = self.font(item)
        self.assertEqual(f.pixelSize(), TK[f"type_{kind}_size"] if float(TK[f"type_{kind}_size"]).is_integer() else -1)
        self.assertNear(item.property("lineHeight"), TK[f"type_{kind}_line"])
        self.assertEqual(self.color(item), colour)

    def test_header_title_and_meta(self):                         # acceptance 1
        self.load(SAMPLE)
        body, title, updated = self.one("remainingBody"), self.one("remainingTitle"), self.one("remainingUpdated")
        x, y, w, _ = self.at(body)
        self.assertEqual((x, y, w), (TK["space_24"], TK["space_20"], W - 2 * TK["space_24"]))
        self.assertEqual(title.property("text"), "Kalanlar")
        self.assertTypeOf(title, "pane_title", TK["color_text1"])
        self.assertEqual(num(self.font(title).weight()), TK["type_pane_title_weight"])
        self.assertNear(self.at(updated)[1], y + title.height())
        self.assertEqual(updated.property("topPadding"), 2)
        self.assertEqual(updated.property("text"), "JARVIS günceller · bugün 09:40")
        self.assertTypeOf(updated, "meta", TK["color_text3"])
        self.load({**SAMPLE, "updatedLabel": ""})
        self.assertEqual(self.one("remainingUpdated").property("text"), "JARVIS günceller")

    def test_table_columns_and_header_cells(self):                # acceptance 2 and 7
        for width in (W, 1300):
            with self.subTest(width=width):
                self.load(SAMPLE, width=width)
                table, updated = self.one("remainingTable"), self.one("remainingUpdated")
                self.assertTrue(table.isVisible())
                self.assertFalse(self.one("remainingEmpty").isVisible())
                self.assertEqual(table.property("topPadding"), TK["space_12"])
                _, uy, _, uh = self.at(updated)
                heads = self.items("remainingHead")
                self.assertEqual([h.property("text") for h in heads], ["PARÇA", "KALAN İŞ", "DURUM"])
                body = width - 2 * TK["space_24"]
                self.assertEqual([h.width() for h in heads], [PART, body - PART - STATUS, STATUS])
                self.assertNear(self.at(heads[0])[1], uy + uh + TK["space_12"])
                for h in heads:
                    self.assertEqual((h.property("topPadding"), h.property("bottomPadding"), h.property("rightPadding")),
                                     (TK["space_8"], TK["space_8"], TK["space_12"]))
                    self.assertEqual(self.color(h), TK["color_text3"])
                    self.assertEqual(num(self.font(h).weight()), TK["type_label_weight"])
                    self.assertEqual(self.font(h).capitalization(), QFont.Capitalization.MixedCase)
                    self.assertNear(h.property("lineHeight"), TK["type_label_line"])
                flick = self.one("remainingScroll")
                self.assertEqual(flick.property("contentWidth"), flick.width())

    def test_work_wraps_in_remaining_width_with_and_without_remove(self):
        for width in (252, 284, 384, 598):
            with self.subTest(width=width):
                work = "İş" * 80 + HOSTILE_TEXT[0]
                rows = [{**SAMPLE["rows"][1], "work": work, "itemId": key} for key in ("r1", "")]
                self.load({"rows": rows}, width=width)
                body = width - 2 * TK["space_24"]
                stacked = width < 598
                self.assertEqual(self.one("remainingScroll").property("contentWidth"), width)
                self.assertEqual(self.root.property("stacked"), stacked)
                self.assertEqual(len(self.rows()), 2)
                for row, data in zip(self.rows(), rows):
                    cells = self.cells(row)
                    text, remove = cells["remainingWork"], cells["remainingRemove"]
                    part, status = cells["remainingPart"], cells["remainingStatus"]
                    self.assertEqual(remove.isVisible(), bool(data["itemId"]))
                    room = body if stacked else body - PART - STATUS
                    self.assertEqual(text.width(), room - (remove.width() if remove.isVisible() else 0))
                    self.assertEqual(text.x(), 0 if stacked else PART)
                    self.assertEqual(text.property("text"), work)
                    self.assertGreater(text.property("lineCount"), 1)
                    self.assertFalse(text.property("truncated"))
                    self.assertLessEqual(text.property("paintedWidth"), text.width())
                    if remove.isVisible():
                        self.assertGreaterEqual(min(remove.width(), remove.height()), 44)
                        self.assertEqual(text.x() + text.width(), remove.x())
                        self.assertLessEqual(remove.x() + remove.width(), body)
                    for cell in (part, status):
                        self.assertLessEqual(cell.x() + cell.width(), body)
                        self.assertLessEqual(cell.y() + cell.height(), row.height())
                        if stacked:
                            self.assertGreaterEqual(cell.y(), text.y() + text.height())
                        else:
                            self.assertEqual(cell.y(), text.y())
                    self.assertLessEqual(part.x() + part.width(), status.x())

    def test_rows_cells_and_tone_colours(self):                   # acceptance 3, 4, 5
        self.load(SAMPLE)
        rows, body_x = self.rows(), TK["space_24"]
        self.assertEqual(len(rows), 6)
        work_w = W - 2 * TK["space_24"] - PART - STATUS
        below = self.at(self.items("remainingHead")[0])
        y = below[1] + below[3]
        for row, entry in zip(rows, SAMPLE["rows"]):
            with self.subTest(part=entry["part"]):
                c = self.cells(row)
                rule, part, work, status = c["remainingRule"], c["remainingPart"], c["remainingWork"], c["remainingStatus"]
                self.assertNear(self.at(row)[1], y)
                self.assertEqual((rule.height(), rule.width(), self.color(rule)), (1, row.width(), TK["color_line1"]))
                for cell, x, w in ((part, body_x, PART), (work, body_x + PART, work_w), (status, body_x + PART + work_w, STATUS)):
                    cx, cy, cw, _ = self.at(cell)
                    self.assertEqual((cx, cy, cw), (x, y + 1, w))
                    self.assertEqual((cell.property("topPadding"), cell.property("bottomPadding"),
                                      cell.property("rightPadding")), (CELL, CELL, TK["space_12"]))
                    self.assertEqual(self.font(cell).pixelSize(), TK["type_table_size"])
                    self.assertNear(cell.property("lineHeight"), TK["type_table_line"])
                self.assertEqual(num(self.font(part).weight()), 500)
                self.assertEqual(self.color(part), TK["color_text1"])
                self.assertEqual(self.color(work), TK["color_text_soft"])
                self.assertEqual(num(self.font(work).weight()), TK["type_table_weight"])
                self.assertEqual(self.color(status), SOFT[entry["tone"]])
                self.assertEqual((part.property("text"), work.property("text"), status.property("text")),
                                 (entry["part"], entry["work"], entry["status"]))
                name = f"{entry['part']}: {entry['work']}, {entry['status']}"
                self.assertEqual(row.property("accessibleName"), name + (", senden bekliyor" if entry["tone"] == "needs_you" else ""))
                y += row.height()
        long_work = self.cells(rows[4])["remainingWork"]
        self.assertGreater(long_work.property("lineCount"), 1)                          # work wraps
        self.assertNear(rows[4].height(), 1 + long_work.height())

    def test_no_rows_missing_keys_and_undefined(self):            # acceptance 6, negative 1
        cases = {"no rows": dict(remaining={"title": "Liste", "updatedLabel": "dün", "rows": []}),
                 "missing keys": dict(remaining={}), "not a map": dict(remaining="metin"),
                 "null": dict(remaining=None), "undefined": dict(bare=True),
                 "empty title": dict(remaining={"title": "", "rows": [None, 5, "x"]})}
        for label, kw in cases.items():
            with self.subTest(label):
                self.load(**kw)
                empty, updated = self.one("remainingEmpty"), self.one("remainingUpdated")
                self.assertFalse(self.one("remainingTable").isVisible())
                self.assertTrue(empty.isVisible())
                self.assertEqual(empty.property("text"), "Henüz liste yok")
                self.assertTypeOf(empty, "meta", TK["color_text3"])
                self.assertNear(self.at(empty)[1], sum(self.at(updated)[1::2]))
                title = kw.get("remaining", {}).get("title") if isinstance(kw.get("remaining"), dict) else None
                self.assertEqual(self.one("remainingTitle").property("text"), title or "Kalanlar")
                self.assertEqual(self.warnings + _NOISE, [])

    def test_twenty_first_row_not_drawn(self):                    # negative 3
        self.load({"rows": [{"part": f"p{i}", "work": "w", "status": "s", "tone": "normal"} for i in range(21)]})
        parts = [self.cells(r)["remainingPart"].property("text") for r in self.rows()]
        self.assertEqual(parts, [f"p{i}" for i in range(20)])

    def test_hostile_values_draw_as_normal_or_are_skipped(self):  # negative 4
        bad = [v for v in (*HOSTILE_NUMBERS, [], {}, ["x"]) if convertible(v)]
        texts = [v for v in HOSTILE_TEXT if convertible(v)]
        chunks = [[{"part": v, "work": v, "status": v, "tone": v} for v in bad]]
        chunks += [[{"part": t, "work": t, "status": t, "tone": t} for t in texts[i:i + 18]] for i in range(0, len(texts), 18)]
        chunks += [[None, 7, "satır", [], {"part": "a", "work": "b", "status": "c", "tone": "NEEDS_YOU"}, {}]]

        def check(rows):
            self.load({"title": 5, "updatedLabel": [], "rows": rows})
            kept = [r for r in rows if isinstance(r, dict)]
            drawn = self.rows()
            self.assertEqual(len(drawn), len(kept))
            for row, entry in zip(drawn, kept):
                c = self.cells(row)
                for key in ("part", "work", "status"):
                    want = entry.get(key) if isinstance(entry.get(key), str) else ""
                    got = c[f"remaining{key.title()}"].property("text")
                    self.assertEqual(got.lstrip("﻿"), want.lstrip("﻿"))   # Qt drops a leading BOM
                self.assertEqual(self.color(c["remainingStatus"]), TK["color_text_soft"])
                self.assertFalse(row.property("accessibleName").endswith(", senden bekliyor"))
            self.assertEqual(self.one("remainingTitle").property("text"), "Kalanlar")
            self.assertEqual(self.one("remainingUpdated").property("text"), "JARVIS günceller")
            self.assertEqual(self.warnings + _NOISE, [])

        each(self, chunks, check)

    def grab(self):
        image = self.view.grabWindow().convertToFormat(QImage.Format.Format_RGB888)
        return image, image.width() / self.view.width(), bytes(image.constBits())

    def test_needs_you_colour_only_in_needs_you_status(self):     # negative 6
        self.load(SAMPLE)
        image, scale, data = self.grab()
        stride = image.bytesPerLine()
        boxes = []
        for row in self.rows():
            if row.property("needsYou"):
                x, y, w, h = self.at(self.cells(row)["remainingStatus"])
                boxes.append([(x - 1) * scale, (y - 1) * scale, (x + w + 1) * scale, (y + h + 1) * scale, 0])
        self.assertEqual(len(boxes), 2)
        stray = 0
        for py in range(image.height()):
            line = data[py * stride:py * stride + 3 * image.width()]
            for px in range(image.width()):
                if line[3 * px] - line[3 * px + 2] > 40:          # warm: only needs_you has red well above blue
                    box = next((b for b in boxes if b[0] <= px <= b[2] and b[1] <= py <= b[3]), None)
                    if box is None:
                        stray += 1
                    else:
                        box[4] += 1
        self.assertEqual(stray, 0)
        self.assertTrue(all(b[4] > 0 for b in boxes), boxes)

    def test_huge_values_elide_wrap_and_stay_inside(self):        # negative 2 and acceptance 7
        huge = "x" * 2**20
        self.load({"title": "Kalanlar", "rows": [{"part": huge, "work": huge, "status": huge, "tone": "normal"}] * 20})
        rows = self.rows()
        self.assertEqual(len(rows), 20)
        right = W - TK["space_24"]
        for row in rows[:3]:
            c = self.cells(row)
            for key in ("remainingPart", "remainingStatus"):
                self.assertEqual(c[key].property("lineCount"), 1)
                self.assertTrue(c[key].property("truncated"))
                self.assertEqual(c[key].height(), 2 * CELL + TK["type_table_line"])
            self.assertGreater(c["remainingWork"].property("lineCount"), 1)
            for cell in c.values():
                x, _, w, _ = self.at(cell)
                self.assertLessEqual(x + w, right)
        flick = self.one("remainingScroll")
        self.assertEqual(flick.property("contentWidth"), flick.width())
        self.assertGreater(flick.property("contentHeight"), flick.height())             # it scrolls, vertically only
        image, scale, data = self.grab()
        stride, bg = image.bytesPerLine(), bytes.fromhex(TK["color_surface3"][1:])
        first = int(right * scale) + 1
        for py in range(image.height()):
            strip = data[py * stride + 3 * first:py * stride + 3 * image.width()]
            self.assertEqual(strip, bg * (len(strip) // 3), py)


from jarvis.face.jobs_view import _STATE_TEXT  # noqa: E402

LIVE = {_STATE_TEXT["running"], _STATE_TEXT["stop_failed"], _STATE_TEXT["queued"]}


def job(n, state=_STATE_TEXT["running"], stoppable=True, **more):
    return {"id": "j%d" % n, "kind": "speak", "title": "iş %d" % n, "state": state, "stoppable": stoppable,
            "parent": None, **more}


class JobSectionTests(unittest.TestCase):
    """FACEJOBS1C: Sürüyor / Bitti from face.jobs; one Durdur per live stoppable row calls face.stopJob(id)."""

    T = RemainingTabTests  # borrowed helpers only, so the tab's own tests do not run twice
    setUp, tearDown, _close, load, items, at, color, font, assertNear = (
        T.setUp, T.tearDown, T._close, T.load, T.items, T.at, T.color, T.font, T.assertNear)

    def show(self, running=(), done=(), **kw):
        self.load({"rows": []}, jobs={"skipped": 0, "running": list(running), "done": list(done)}, **kw)

    def live(self, name):
        return [i for i in self.items(name) if i.isVisible()]

    def kids(self, row):
        return {c.objectName(): c for c in row.childItems()}

    def row(self, title):
        found = [self.kids(r) for r in self.live("jobRow") if self.kids(r)["jobTitle"].property("text") == title]
        self.assertEqual(len(found), 1, title)
        return found[0]

    def click(self, item):
        p = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p)
        pump(20)

    def test_narrow_job_keeps_title_and_stop_inside(self):
        self.show([job(1)], width=284)
        cells = self.row("iş 1")
        title, state, stop = cells["jobTitle"], cells["jobState"], cells["jobStop"]
        self.assertGreater(title.width(), 0)
        self.assertLessEqual(title.x() + title.width(), stop.x())
        self.assertLessEqual(stop.x() + stop.width(), stop.parentItem().width())
        self.assertGreaterEqual(state.y(), title.y() + title.height())
        self.click(stop)
        self.assertEqual(self.face.stopped, ["j1"])

    def test_two_titled_sections_and_no_scheduled(self):
        self.show([job(1)], [job(2, _STATE_TEXT["done"], False)])
        self.assertEqual([i.property("text") for i in self.live("jobRunningTitle") + self.live("jobDoneTitle")],
                         ["Sürüyor", "Bitti"])
        self.assertLess(self.at(self.live("jobRunning")[0])[1], self.at(self.live("jobDone")[0])[1])
        self.assertEqual(len(self.live("jobRow")), 2)
        self.assertNotIn("Zamanlanmış", [i.property("text") for i in walk(self.root)])

    def test_empty_or_hostile_jobs_draw_no_section(self):
        for jobs in (None, {}, {"running": [], "done": []}, "x", 5, [], {"running": "x", "done": 7},
                     {"running": [None, 3, "x", [1]], "done": None}):
            with self.subTest(jobs=jobs):
                self.load({"rows": []}, jobs=jobs)
                self.assertEqual(self.live("jobRunning") + self.live("jobDone") + self.live("jobRow"), [])
        self.load({"rows": []}, bare=True)
        self.assertEqual(self.live("jobRow") + self.live("jobStop"), [])

    def test_durdur_only_on_a_running_or_stop_failed_stoppable_job(self):
        for stoppable in (True, False, "true", 1, None, "yes"):
            with self.subTest(stoppable=stoppable):
                self.show([job(n, state, stoppable) for n, state in enumerate(_STATE_TEXT.values())])
                rows = [self.kids(r) for r in self.live("jobRow")]
                self.assertEqual(len(rows), len(_STATE_TEXT))
                for kids in rows:
                    state = kids["jobState"].property("text")
                    self.assertEqual(kids["jobStop"].isVisible(), stoppable is True and state in LIVE, state)

    def test_click_calls_stop_job_with_the_id_and_a_hidden_durdur_does_nothing(self):
        self.show([job(1), job(2, _STATE_TEXT["stop_failed"], reason="r")], [job(3, _STATE_TEXT["done"])])
        self.assertEqual(len(self.live("jobStop")), 2)
        self.click(self.row("iş 3")["jobStop"])
        self.assertEqual(self.face.stopped, [])
        self.click(self.row("iş 2")["jobStop"])
        self.click(self.row("iş 1")["jobStop"])
        self.assertEqual(self.face.stopped, ["j2", "j1"])

    def test_state_text_is_honest_and_the_reason_shows_only_when_stop_failed(self):
        failed, stopping, stopped = _STATE_TEXT["stop_failed"], _STATE_TEXT["stopping"], _STATE_TEXT["stopped"]
        self.show([job(1, stopping, reason="x"), job(2, failed, reason="erişim yok")], [job(3, stopped, reason="y")])
        soft, bad, ended = (self.row(t)["jobState"] for t in ("iş 1", "iş 2", "iş 3"))
        self.assertEqual([i.property("text") for i in (soft, bad, ended)],
                         [stopping, failed + " · erişim yok", stopped])
        self.assertEqual(self.color(bad), TK["color_error"].upper())
        self.assertEqual(self.color(soft), self.color(ended))
        self.assertNotEqual(self.color(soft), self.color(bad))

    def test_hostile_values_never_show_a_stop_widen_or_warn(self):
        huge = "ş" * 4000
        self.show([{"id": 5, "title": None, "state": [1], "stoppable": "yes"},
                   {"id": "", "title": "boş", "state": _STATE_TEXT["running"], "stoppable": True},
                   {"title": "kimliksiz", "state": _STATE_TEXT["running"], "stoppable": True},
                   None, [], "x", 7, job(9, _STATE_TEXT["stop_failed"], title=huge, reason=huge)])
        self.assertEqual(len(self.live("jobRow")), 4)
        stops = self.live("jobStop")
        self.assertEqual(len(stops), 1)
        x, _, w, _ = self.at(stops[0])
        self.assertLessEqual(x + w, self.root.width() + 0.5)

    def test_at_most_twenty_rows_per_section(self):
        self.show([job(n) for n in range(25)], [job(n, _STATE_TEXT["done"], False) for n in range(25, 50)])
        self.assertEqual(len(self.live("jobRow")), 40)
        self.assertEqual(len(self.live("jobStop")), 20)

    def test_durdur_size_and_type_come_from_tokens(self):
        self.show([job(1)])
        stop = self.row("iş 1")["jobStop"]
        self.assertNear(stop.height(), TK["size_control_min"])
        self.assertNear(stop.width(), 2 * TK["size_control_min"])
        label = [c for c in walk(stop) if c.objectName() == "jobStopText"][0]
        self.assertEqual(label.property("text"), "Durdur")
        self.assertEqual(self.font(label).pixelSize(), TK["type_control_size"])


DETAIL = {"step": "Kaynakları okuyor", "next": "Taslağı yazacak", "blocked": "Onay bekliyor", "preview": "İlk paragraf"}
LINES = {"jobStep": "Adım: Kaynakları okuyor", "jobNext": "Sonraki adım: Taslağı yazacak",
         "jobBlocked": "Engel: Onay bekliyor", "jobPreview": "Önizleme: İlk paragraf"}


class JobDetailRowTests(unittest.TestCase):
    """AC3UI1: step, next step, blocker and preview under a job's row, from face.jobDetail by job id."""

    J = JobSectionTests  # borrowed helpers only
    setUp, tearDown, _close, load, items, at, live, kids, row, click = (
        J.setUp, J.tearDown, J._close, J.load, J.items, J.at, J.live, J.kids, J.row, J.click)

    def show(self, detail, running=None, done=(), **kw):
        jobs = {"skipped": 0, "running": [job(1)] if running is None else running, "done": list(done)}
        self.load(face=Face({"rows": []}, jobs) if detail is None else DetailFace(jobs, detail), **kw)

    def lines(self):
        return {name: [i.property("text") for i in self.live(name)] for name in LINES}

    def geometry(self):
        return [(row.height(), *(self.at(self.kids(row)[name]) for name in ("jobTitle", "jobState", "jobStop")))
                for row in self.live("jobRow")]

    def test_preview_markup_is_shown_as_plain_text(self):
        markup = '<b>kalın</b> <img src="x.png"> &amp; **a**'
        self.show({"j1": {**DETAIL, "preview": markup, "step": markup}})
        for name in ("jobPreview", "jobStep"):
            shown = self.live(name)[0]
            self.assertTrue(shown.property("text").endswith(": " + markup))
            self.assertEqual(shown.property("lineCount"), 1)
            literal = QFontMetricsF(shown.property("font")).horizontalAdvance(shown.property("text"))
            self.assertAlmostEqual(shown.property("contentWidth"), literal, delta=2)     # every tag character is drawn

    def test_row_without_detail_looks_as_before(self):
        rows = [job(1), job(2, _STATE_TEXT["stop_failed"], reason="erişim yok")]
        blank = dict.fromkeys(DETAIL, "")
        for width in (W, 284):
            self.show(None, rows, width=width)               # a face without the property: the look before this slice
            before = self.geometry()
            for height, title, state, _stop in before:
                top = max(title[3], TK["size_control_min"])
                self.assertAlmostEqual(height, 1 + (top + state[3] if width == 284 else max(top, state[3])), delta=0.5)
            self.show({}, rows, width=width)
            for detail in ({}, {"j9": DETAIL}, {"j1": blank}, "x", [], {"j1": None, "j2": [1]},
                           {"j1": {"step": 5, "next": None, "blocked": [], "preview": {}}}):
                with self.subTest(width=width, detail=detail):
                    self.face.change(detail)
                    pump(20)
                    self.assertEqual(self.lines(), dict.fromkeys(LINES, []))
                    self.assertEqual(self.geometry(), before)

    def test_long_preview_does_not_push_the_stop_button_out(self):
        for width in (W, 284):
            self.show({}, width=width)
            before = self.geometry()[0]
            for preview in ("uzun metin " * 54, "ş" * 600):
                with self.subTest(width=width, preview=preview[:3]):
                    self.face.change({"j1": {**DETAIL, "preview": preview}})
                    pump(20)
                    self.face.stopped.clear()
                    self.assertEqual(self.geometry()[0][1:], before[1:])        # title, state and Durdur did not move
                    row, kids = self.live("jobRow")[0], self.row("iş 1")
                    block, shown = kids["jobDetail"], self.live("jobPreview")[0]
                    self.assertGreaterEqual(block.y(), kids["jobStop"].y() + kids["jobStop"].height())
                    self.assertGreaterEqual(block.y(), kids["jobState"].y() + kids["jobState"].height())
                    self.assertAlmostEqual(block.y() + block.height(), row.height(), delta=0.5)
                    self.assertGreater(shown.property("lineCount"), 1)
                    self.assertLessEqual(shown.property("contentWidth"), row.width() - TK["space_12"] + 0.5)
                    self.click(kids["jobStop"])
                    self.assertEqual(self.face.stopped, ["j1"])

    def test_detail_updates_when_the_view_changes(self):
        self.show({"j1": DETAIL})
        row, stop = self.live("jobRow")[0], self.row("iş 1")["jobStop"]
        stop.forceActiveFocus()
        self.assertTrue(stop.hasActiveFocus())
        self.face.change({"j1": {**DETAIL, "preview": "İkinci paragraf", "blocked": ""}})
        pump(20)
        self.assertEqual(self.lines(), {**{k: [v] for k, v in LINES.items()},
                                        "jobPreview": ["Önizleme: İkinci paragraf"], "jobBlocked": []})
        self.assertIs(self.live("jobRow")[0], row)               # the row was not rebuilt, so Durdur keeps the focus
        self.assertTrue(stop.hasActiveFocus())
        self.face.change({})
        pump(20)
        self.assertEqual(self.lines(), dict.fromkeys(LINES, []))

    def test_each_detail_is_under_its_own_job(self):
        self.show({"j2": DETAIL}, [job(1), job(2)])
        self.assertEqual(self.lines(), {k: [v] for k, v in LINES.items()})
        first, second = self.live("jobRow")
        self.assertEqual(self.kids(first)["jobDetail"].height(), 0)
        self.assertGreater(self.kids(second)["jobDetail"].height(), 0)
        tops = [self.at(self.live(name)[0])[1] for name in LINES]
        self.assertEqual(tops, sorted(set(tops)))                # step, next step, blocker, preview, top to bottom

    def test_the_real_view_object_draws_the_same_on_both_machines(self):
        jobs = {"skipped": 0, "running": [job(1)], "done": []}
        local = port.present([], {"ring": "idle"}, "Proje", "yazili", "small", "ok", jobs=jobs, job_detail=(
            {"id": "j1", **DETAIL, "done": 2, "total": 5, "at": "2026-12-22T09:30:00+00:00", "openable": True},))
        remote = wire.decode_view(wire.encode_view("b", 1, local))[2]
        for setup, shown in (("predator-local", local), ("nitro-remote", remote)):
            with self.subTest(setup=setup):
                face = view.FaceView(port.FakeService(views=(shown,)), lambda: 1000.0)
                face.refresh()
                self.load(face=face)
                self.assertEqual(self.lines(), {k: [v] for k, v in LINES.items()})


ITEM = "0123456789abcdef"


class CanStart(port.FakeService):
    """FakeService whose can_start is what the test gives; the real service has no such value yet."""

    def __init__(self, views, can) -> None:
        super().__init__(views=views)
        self.can_start = can


class QueuedAndStartTests(unittest.TestCase):
    """AC2VIEW1: the Sırada section with its Durdur, and Başlat on a Kalanlar row, only where it can work."""

    J = JobSectionTests  # borrowed helpers only
    setUp, tearDown, _close, load, items, at, live, kids, row, click = (
        J.setUp, J.tearDown, J._close, J.load, J.items, J.at, J.live, J.kids, J.row, J.click)

    def shown(self, jobs=None):
        return port.present([], {"ring": "idle"}, "Odak", "sesli", "large", "ok", jobs=jobs)

    def real(self, can=True, mode="local", jobs=None):
        service = CanStart((self.shown(jobs),), can)
        face = view.FaceView(service, lambda: 1000.0)
        if mode:
            face.setConnection(mode, "" if mode == "local" else "nitro")
        face.refresh()
        return face, service

    def test_no_start_unless_the_face_says_exactly_true(self):
        data = {"rows": [{**SAMPLE["rows"][0], "itemId": ITEM}]}
        self.load(data)
        self.assertEqual(self.live("remainingStart"), [])
        self.assertEqual(len(self.live("remainingRemove")), 1)
        for can in (False, None, 1, "true"):
            with self.subTest(can=can):
                self.load(face=StartFace(data, can))
                self.assertEqual(self.live("remainingStart"), [])

    def test_no_start_on_a_row_without_an_item_id(self):
        face = StartFace({"rows": [{**SAMPLE["rows"][n], "itemId": key} for n, key in enumerate(("", ITEM))]}, True)
        self.load(face=face)
        self.assertEqual(len(self.live("remainingStart")), 1)
        self.assertEqual([i.property("text") for i in self.live("remainingStartText")], ["Başlat"])
        self.click(self.live("remainingStart")[0])
        self.assertEqual(face.started, [ITEM])

    def test_start_stays_inside_and_beside_remove(self):
        for width in (284, 384, W):
            with self.subTest(width=width):
                rows = [{**SAMPLE["rows"][4], "itemId": ITEM}]
                self.load(face=StartFace({"rows": rows}, True), width=width)
                start, remove, work = (self.at(self.live(n)[0]) for n in
                                       ("remainingStart", "remainingRemove", "remainingWork"))
                self.assertGreater(work[2], 0)
                self.assertLessEqual(work[0] + work[2], start[0] + 1)
                self.assertLessEqual(start[0] + start[2], remove[0] + 1)
                self.assertLessEqual(remove[0] + remove[2], width)

    def test_start_is_available_only_on_the_local_pc_with_a_service_that_can(self):
        self.assertIs(self.real()[0].startAvailable, True)
        for can, mode in ((False, "local"), (None, "local"), (1, "local"), ("yes", "local"), (True, "remote"),
                          (True, "")):
            with self.subTest(can=can, mode=mode):
                self.assertIs(self.real(can, mode)[0].startAvailable, False)
        plain = view.FaceView(port.FakeService(views=(self.shown(),)), lambda: 1000.0)
        plain.setConnection("local", "")
        plain.refresh()
        self.assertIs(plain.startAvailable, False)

    def test_start_goes_away_with_the_view_and_tells_the_tab(self):
        face, service = self.real()
        told = []
        face.startAvailableChanged.connect(lambda: told.append(face.startAvailable))
        face.refresh()
        self.assertEqual(told, [])
        service.can_start = False
        face.refresh()
        self.assertEqual(told, [])  # read once per connection, not on a refresh
        face.setConnection("local", "")
        self.assertEqual((told, face.startAvailable), ([False], False))
        service.can_start = True
        face.setConnection("local", "")
        service.views = [None]
        face.refresh()
        self.assertEqual((told, face.startAvailable), ([False, True, False], False))

    def test_start_sends_the_item_id_once_and_refuses_a_bad_one(self):
        face, service = self.real()
        for bad in ("", "x", ITEM.upper(), None, 5):
            with self.subTest(bad=bad):
                face.startRemaining(bad)
                self.assertEqual(face.last_refusal.reason, "unknown_item")
        self.assertEqual(service.commands, [])
        face.startRemaining(ITEM)
        self.assertEqual([(c.name, c.item_id) for c in service.commands], [("remaining_start", ITEM)])

    def test_stop_on_a_waiting_job_is_sent(self):
        jobs = {"skipped": 0, "running": [], "done": [],
                "queued": [job(1, _STATE_TEXT["queued"]), job(2, _STATE_TEXT["queued"], False)]}
        face, service = self.real(jobs=jobs)
        face.stopJob("j2")
        self.assertEqual(service.commands, [])
        face.stopJob("j1")
        self.assertEqual([(c.name, c.job_id) for c in service.commands], [("stop_job", "j1")])

    def test_waiting_section_sits_between_running_and_done_with_durdur(self):
        self.load({"rows": []}, jobs={"skipped": 0, "running": [job(1)], "queued": [job(2, _STATE_TEXT["queued"])],
                                      "done": [job(3, _STATE_TEXT["done"], False)]})
        self.assertEqual([i.property("text") for i in self.live("jobQueuedTitle")], ["Sırada"])
        tops = [self.at(self.live(n)[0])[1] for n in ("jobRunning", "jobQueued", "jobDone")]
        self.assertEqual(tops, sorted(set(tops)))
        self.assertEqual(self.row("iş 2")["jobState"].property("text"), "sırada")
        self.click(self.row("iş 2")["jobStop"])
        self.assertEqual(self.face.stopped, ["j2"])

    def test_empty_or_hostile_queued_draws_no_section(self):
        for queued in (None, [], "x", 5, {}, [None, 3, "x"]):
            with self.subTest(queued=queued):
                self.load({"rows": []}, jobs={"skipped": 0, "running": [job(1)], "done": [], "queued": queued})
                self.assertEqual(self.live("jobQueued") + self.live("jobQueuedTitle"), [])
                self.assertEqual(len(self.live("jobRow")), 1)

    def test_both_setups_draw_the_waiting_row(self):
        local = self.shown({"skipped": 0, "running": [], "done": [], "queued": [job(1, _STATE_TEXT["queued"])]})
        remote = wire.decode_view(wire.encode_view("b", 1, local))[2]
        for setup, mode, vm in (("predator-local", "local", local), ("nitro-remote", "remote", remote)):
            with self.subTest(setup=setup):
                face = view.FaceView(CanStart((vm,), True), lambda: 1000.0)
                face.setConnection(mode, "" if mode == "local" else "nitro")
                face.refresh()
                self.load(face=face)
                self.assertEqual(self.row("iş 1")["jobState"].property("text"), "sırada")
                self.assertIs(face.startAvailable, mode == "local")


if __name__ == "__main__":
    unittest.main()
