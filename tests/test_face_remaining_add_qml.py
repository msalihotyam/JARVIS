"""REMAININGADD1Q: the Öneriler strip (Kalanlara ekle) and the Çıkar button of the Kalanlar tab.

Offscreen Qt with the real view.FaceView, the real RemainingTab.qml and a fake service: no real
service, network or model, and neither the live database nor the real talk folder is opened.
"""
import ast
import os
import sys
import unittest
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_CONTROLS_STYLE"] = "Basic"

from PySide6.QtCore import QPoint, QPointF, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQuick import QQuickView  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis.face import port, remaining, view  # noqa: E402
from jarvis.face.net_client import ServiceUnavailable  # noqa: E402
from tests.adversarial import HOSTILE_TEXT  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "jarvis" / "face" / "qml" / "RemainingTab.qml"
W, H = 900, 700
NOW = 1796810400.0                                   # 2026-12-09 10:00 UTC
PREFIX = "Sonraya: "
FALLBACK = "İşlem yapılamadı"
IDS = ("0123456789abcdef", "fedcba9876543210", "00112233aabbccdd")
ROWS = (
    {"part": "Ses", "work": "Mikrofon seçimi", "status": "sürüyor", "tone": "normal"},
    {"part": "Kart", "work": "Hava durumu kartı", "status": "bekliyor", "tone": "needs_you"},
    {"part": "Takvim", "work": "Takvim eşitleme", "status": "sonra", "tone": "later"},
)
CODES = ("list_full", "unknown_proposal", "not_deferred", "list_corrupt", "unknown_item", "ambiguous_item")

_SEEN = []
_RECORD = [False]
_WATCH = ("socket.", "urllib.", "subprocess.", "os.system", "os.exec", "os.spawn", "os.startfile", "webbrowser.")


def _audit(event, args):                             # a network, process or live-database touch fails the test
    if not _RECORD[0]:
        return
    if event.startswith(_WATCH):
        _SEEN.append(event)
    elif event == "open" and args and isinstance(args[0], str) and "jarvis.db" in args[0]:
        _SEEN.append(event)


sys.addaudithook(_audit)


def pump(ms=30):
    QTest.qWait(ms)


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


def _convertible(text):                              # PySide cannot hand a lone surrogate to QML
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _stamp():                                        # the first "updated" form remaining.to_view accepts
    for value in (int(NOW) - 600, NOW - 600, "2026-12-09T09:50:00+00:00", "2026-12-09T09:50:00Z",
                  "2026-12-09T09:50:00", "2026-12-09 09:50"):
        doc = {"v": 1, "title": "Kalanlar", "updated": value, "rows": [dict(ROWS[0])]}
        shown = remaining.to_view(doc, NOW)
        if isinstance(shown, dict) and shown.get("rows"):
            return value
    return None


STAMP = _stamp()


def doc(keep):
    return {"v": 1, "title": "Kalanlar", "updated": STAMP, "rows": [dict(ROWS[i]) for i in keep]}


def proposal(n, summary=None):
    return {"id": f"p{n}", "summary": f"Öneri {n}: hava durumu kartı" if summary is None else summary,
            "reason": "GIZLI-NEDEN", "class": "GIZLI-SINIF", "cited_turns": ["GIZLI-TUR"]}


def model(keep=(0,), props=(), **more):
    extra = {"proposals": tuple(props), "remaining_ids": tuple(IDS[i] for i in keep)}
    extra.update(more)
    return port.ViewModel((), "idle", "", "yazili", "normal", link="ok", remaining=doc(keep), **extra)


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


class Service:                                       # answer: None accepts, a str refuses with that code, an exception raises
    def __init__(self, vm):
        self.vm = vm
        self.sent = []
        self.answer = None
        self.hook = None

    def view(self):
        return self.vm

    def send(self, d):
        self.sent.append(dict(d))
        if self.hook is not None:
            self.hook()
        if isinstance(self.answer, BaseException):
            raise self.answer
        if isinstance(self.answer, str):
            return port.Refusal(self.answer)
        return port.validate(d, self.vm)


class _Window:
    def setUp(self):
        self.assertIsNotNone(STAMP, "remaining.to_view accepted none of the stamp forms")
        self.warnings = []
        self.clock = Clock()
        _SEEN.clear()
        _RECORD[0] = True

    def tearDown(self):
        _RECORD[0] = False
        self.assertEqual(self.warnings, [])
        self.assertEqual(_SEEN, [])

    def load(self, vm):
        self.service = Service(vm)
        self.face = view.FaceView(self.service, self.clock)
        self.face.refresh()
        self.view = QQuickView()
        self.view.engine().warnings.connect(self._warn)
        self.view.rootContext().setContextProperty("face", self.face)
        self.view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.view.resize(W, H)
        self.view.setSource(QUrl.fromLocalFile(str(QML)))
        self.assertEqual(self.view.status(), QQuickView.Status.Ready, [e.toString() for e in self.view.errors()])
        self.view.show()
        pump(80)
        self.root = self.view.rootObject()
        self.addCleanup(self._close)
        return self.face

    def _warn(self, errors):
        self.warnings.extend(e.toString() for e in errors)

    def _close(self):
        self.view.close()
        self.view.setSource(QUrl())
        self.view.deleteLater()
        self.face.deleteLater()
        pump(10)

    def show(self, vm):
        self.service.vm = vm
        self.clock.t += 5
        self.face.refresh()
        pump(60)

    def items(self, name):
        return [i for i in walk(self.root) if i.objectName() == name]

    def shown(self, name):
        return [i for i in self.items(name) if i.isVisible()]

    def texts(self, name):
        return [i.property("text") for i in self.shown(name)]

    def all_texts(self):
        return [t for t in (i.property("text") for i in walk(self.root) if i.isVisible()) if isinstance(t, str)]

    def notice(self):
        return self.face.property("remainingNotice")

    def click(self, item):
        point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        self.assertTrue(0 <= point.x() < W and 0 <= point.y() < H, (point.x(), point.y()))
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(int(point.x()), int(point.y())))
        pump(40)

    def add_button(self, summary):
        for row in self.shown("proposalRow"):
            inside = list(walk(row))
            if any(i.objectName() == "proposalText" and i.property("text") == PREFIX + summary for i in inside):
                return next(i for i in inside if i.objectName() == "proposalAdd")
        self.fail(summary)


class StripTests(_Window, unittest.TestCase):
    def test_three_proposals_three_lines(self):
        self.load(model(props=[proposal(1), proposal(2), proposal(3)]))
        self.assertEqual(len(self.shown("proposalStrip")), 1)
        self.assertEqual(self.texts("proposalTitle"), ["Öneriler"])
        self.assertEqual(sorted(self.texts("proposalText")), sorted(PREFIX + proposal(n)["summary"] for n in (1, 2, 3)))
        self.assertEqual(len(self.shown("proposalRow")), 3)
        self.assertEqual(len(self.shown("proposalAdd")), 3)
        self.assertEqual(self.texts("proposalAddText"), ["Kalanlara ekle"] * 3)

    def test_no_proposals_no_strip(self):
        self.load(model(keep=(0, 1)))
        for name in ("proposalStrip", "proposalTitle", "proposalRow", "proposalAdd"):
            self.assertEqual(self.items(name), [], name)
        self.show(model(keep=(0, 1), props=[proposal(1)]))
        self.assertEqual(len(self.shown("proposalRow")), 1)
        self.show(model(keep=(0, 1)))
        self.assertEqual(self.items("proposalStrip"), [])

    def test_hostile_summaries_render_safely(self):
        self.load(model())
        texts = [t for t in HOSTILE_TEXT if isinstance(t, str) and _convertible(t)]
        self.assertTrue(texts)
        drawn = 0
        for text in texts:
            with self.subTest(text=text[:40]):
                self.show(model(props=[proposal(1, text)]))
                lines = self.texts("proposalText")
                self.assertLessEqual(len(lines), 1)
                for line in lines:
                    drawn += 1
                    self.assertTrue(line.startswith(PREFIX))
                    self.assertLessEqual(len(line), len(PREFIX) + remaining.SUMMARY_CHARS + 1)
                    self.assertNotIn("\n", line)
                    self.assertNotIn("\x00", line)
        self.assertGreater(drawn, 0)
        self.assertIsNotNone(self.view.rootObject())

    def test_strip_hides_reason_class_and_turns(self):
        self.load(model(props=[proposal(1)]))
        seen = [i.property("text") for i in walk(self.root)]
        self.assertEqual([t for t in seen if isinstance(t, str) and "GIZLI" in t], [])
        self.assertEqual(remaining.proposals_view([proposal(1)]), [{"id": "p1", "summary": proposal(1)["summary"]}])


class ClickTests(_Window, unittest.TestCase):
    def test_narrow_proposal_and_remove_stay_clickable_after_resize(self):
        self.load(model(props=[proposal(1)]))
        for width in (284, 598, 384, 284):
            self.view.resize(width, H)
            QGuiApplication.processEvents()
            for name in ("proposalAdd", "remainingRemove"):
                button, = self.shown(name)
                self.assertGreaterEqual(min(button.width(), button.height()), 44)
                self.assertLessEqual(button.x() + button.width(), button.parentItem().width())
            text, = self.shown("proposalText")
            add, = self.shown("proposalAdd")
            self.assertTrue(text.x() + text.width() <= add.x() or text.y() + text.height() <= add.y())
        self.click(self.shown("remainingRemove")[0])
        self.assertEqual([s.get("item_id") for s in self.service.sent], [IDS[0]])
        self.show(model(keep=(), props=[proposal(1)]))
        self.click(self.shown("proposalAdd")[0])
        self.assertEqual([s.get("name") for s in self.service.sent], ["remaining_remove", "remaining_add"])

    def test_click_sends_one_add(self):
        self.load(model(props=[proposal(1), proposal(2)]))
        self.click(self.add_button(proposal(2)["summary"]))
        self.assertEqual([(d.get("name"), d.get("proposal_id")) for d in self.service.sent], [("remaining_add", "p2")])
        self.assertEqual(self.notice(), "")

    def test_second_click_in_flight_sends_nothing(self):
        face = self.load(model(props=[proposal(1)]))
        inner = []

        def again():
            face.addRemaining("p1")
            inner.append(self.notice())
            face.removeRemaining(IDS[0])
            inner.append(self.notice())

        self.service.hook = again
        face.addRemaining("p1")
        self.assertEqual(len(self.service.sent), 1)
        self.assertEqual(len(inner), 2)
        self.assertTrue(inner[0])
        self.assertNotIn("_", inner[0])
        self.assertEqual(inner[1], inner[0])
        self.assertEqual(self.notice(), "")
        self.service.hook = None
        face.addRemaining("p1")                       # the answer came back: the next click is sent again
        self.assertEqual(len(self.service.sent), 2)

    def test_list_follows_backend_after_add(self):
        face = self.load(model(props=[proposal(1), proposal(2)]))
        face.addRemaining("p1")
        pump()
        self.assertEqual(len(self.shown("remainingRemove")), 1)   # nothing local: the list waits for the next view
        self.assertEqual(len(self.shown("proposalRow")), 2)
        self.show(model(keep=(0, 1), props=[proposal(2)]))
        self.assertEqual(len(self.shown("remainingRemove")), 2)
        self.assertTrue(any(ROWS[1]["work"] in t for t in self.all_texts()))
        self.assertEqual(self.texts("proposalText"), [PREFIX + proposal(2)["summary"]])

    def test_remove_sends_one_and_row_goes(self):
        face = self.load(model(keep=(0, 1)))
        buttons = self.shown("remainingRemove")
        self.assertEqual(len(buttons), 2)
        self.assertEqual(self.texts("remainingRemoveText"), ["Çıkar", "Çıkar"])
        self.click(buttons[0])
        self.assertEqual(len(self.service.sent), 1)
        sent = self.service.sent[0]
        self.assertEqual(sent.get("name"), "remaining_remove")
        self.assertIn(sent.get("item_id"), IDS[:2])
        gone = IDS.index(sent["item_id"])
        kept = 1 - gone
        self.show(model(keep=(kept,)))
        self.assertEqual(len(self.shown("remainingRemove")), 1)
        texts = self.all_texts()
        self.assertFalse(any(ROWS[gone]["work"] in t for t in texts))
        self.assertTrue(any(ROWS[kept]["work"] in t for t in texts))
        face.removeRemaining(IDS[kept])
        self.assertEqual((self.service.sent[-1].get("name"), self.service.sent[-1].get("item_id")),
                         ("remaining_remove", IDS[kept]))

    def test_bad_ids_send_nothing(self):
        face = self.load(model(props=[proposal(1)]))
        for bad in (None, 5, "", "x" * 65):
            face.addRemaining(bad)
            self.assertNotIn("_", self.notice())
        for bad in (None, 5, "", "ABCDEF0123456789", "0123", IDS[0] + "0"):
            face.removeRemaining(bad)
            self.assertNotIn("_", self.notice())
        self.assertEqual(self.service.sent, [])


class NoticeTests(_Window, unittest.TestCase):
    def test_each_refusal_code_shows_turkish_notice(self):
        face = self.load(model(props=[proposal(1)]))
        seen = {}
        for count, code in enumerate(CODES, 1):
            with self.subTest(code=code):
                self.service.answer = code
                if code.endswith("_item"):
                    face.removeRemaining(IDS[0])
                else:
                    face.addRemaining("p1")
                pump()
                notice = self.notice()
                self.assertEqual(len(self.service.sent), count)
                self.assertTrue(notice)
                self.assertNotIn(code, notice)
                self.assertNotIn("_", notice)
                self.assertNotEqual(notice, FALLBACK)
                self.assertEqual(self.texts("remainingNotice"), [notice])
                seen[code] = notice
        self.assertEqual(len(set(seen.values())), len(CODES))
        self.service.answer = "brand_new_code"
        face.addRemaining("p1")
        pump()
        self.assertEqual(self.notice(), FALLBACK)
        self.service.answer = None
        face.addRemaining("p1")
        pump()
        self.assertEqual(self.notice(), "")
        self.assertEqual(self.shown("remainingNotice"), [])

    def test_service_unavailable_shows_no_remaining_notice(self):
        face = self.load(model(props=[proposal(1)]))
        self.service.answer = ServiceUnavailable("kapalı")
        face.addRemaining("p1")
        pump()
        self.assertEqual(len(self.service.sent), 1)
        self.assertEqual(self.notice(), "")
        self.assertEqual(self.shown("remainingNotice"), [])
        self.service.answer = None
        face.removeRemaining(IDS[0])                  # the link is down until the next good view: nothing is sent
        self.assertEqual(len(self.service.sent), 1)


class OldServiceTests(_Window, unittest.TestCase):
    def test_old_service_shows_no_strip_and_no_remove(self):
        self.load(port.ViewModel((), "idle", "", "yazili", "normal", link="ok", remaining=doc((0, 1))))
        self.assertEqual(self.items("proposalStrip"), [])
        self.assertEqual(self.shown("remainingRemove"), [])
        texts = self.all_texts()
        for row in ROWS[:2]:
            self.assertTrue(any(row["work"] in t for t in texts), row["work"])

    def test_ids_that_do_not_match_the_rows_show_no_remove(self):
        self.load(model(keep=(0, 1), remaining_ids=IDS[:1]))
        self.assertEqual(self.shown("remainingRemove"), [])
        texts = self.all_texts()
        for row in ROWS[:2]:
            self.assertTrue(any(row["work"] in t for t in texts), row["work"])


class ContractTests(unittest.TestCase):
    def test_to_view_carries_item_ids_only_when_they_match(self):
        self.assertIsNotNone(STAMP)
        for ids in (IDS[:2], list(IDS[:2])):
            shown = remaining.to_view(doc((0, 1)), NOW, ids=ids)
            self.assertEqual([r.get("itemId") for r in shown["rows"]], list(IDS[:2]))
        for bad in ((), IDS[:1], IDS, (IDS[0], 7), (IDS[0], ""), None, IDS[0], 5):
            with self.subTest(bad=bad):
                shown = remaining.to_view(doc((0, 1)), NOW, ids=bad)
                self.assertEqual([r.get("itemId") or "" for r in shown["rows"]], ["", ""])

    def test_a_skipped_blank_row_keeps_ids_aligned(self):
        d = doc((0, 1, 2))
        d["rows"][1]["part"] = "   "
        shown = remaining.to_view(d, NOW, ids=IDS)
        self.assertEqual([r.get("itemId") for r in shown["rows"]], [IDS[0], IDS[2]])

    def test_proposals_view_keeps_id_and_summary_only(self):
        props = [proposal(n) for n in range(1, 8)]
        shown = remaining.proposals_view(props)
        self.assertEqual(len(shown), 5)
        self.assertEqual(shown[0], {"id": "p1", "summary": props[0]["summary"]})
        bad = [proposal(2), None, "metin", {"id": "", "summary": "x"}, {"id": 5, "summary": "x"},
               {"id": "p9", "summary": 7}, {"summary": "x"}]
        self.assertEqual(remaining.proposals_view(bad), [{"id": "p2", "summary": proposal(2)["summary"]}])
        for value in (None, "abc", 5, {"id": "p1"}, ()):
            self.assertEqual(remaining.proposals_view(value), [])
        long = remaining.proposals_view([proposal(1, "ç" * 5000 + "\n\x00")])
        self.assertLessEqual(len(long[0]["summary"]), remaining.SUMMARY_CHARS + 1)
        self.assertNotIn("\n", long[0]["summary"])

    def test_one_qml_serves_local_and_remote(self):
        self.assertEqual(sorted((ROOT / "jarvis").rglob("RemainingTab.qml")), [QML])

    def test_no_shortcut_no_id_math_and_no_other_caller(self):
        code = "\n".join(line.split("//", 1)[0] for line in QML.read_text(encoding="utf-8").splitlines())
        self.assertNotIn("Shortcut", code)
        for name in ("view.py", "remaining.py"):
            imported = set()
            for node in ast.walk(ast.parse((ROOT / "jarvis" / "face" / name).read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    imported.update(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imported.add(node.module or "")
                    imported.update(a.name for a in node.names)
            with self.subTest(name=name):
                self.assertNotIn("hashlib", imported)
                self.assertFalse([n for n in imported if n == "proposals" or n.endswith(".proposals")])
                self.assertNotIn("QShortcut", imported)
        users = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "jarvis").rglob("*")
                       if p.is_file() and p.suffix in (".py", ".qml")
                       and any(n in p.read_text(encoding="utf-8", errors="replace") for n in ("addRemaining", "removeRemaining")))
        self.assertEqual(users, ["jarvis/face/qml/RemainingTab.qml", "jarvis/face/view.py"])


if __name__ == "__main__":
    unittest.main()
