"""DICTHIDE1: the conversation stays drawn in every dictation state; a missing dictation engine says so without a retry."""
from __future__ import annotations

import os
import re
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import Q_ARG, QMetaObject, QObject, QPointF, QtMsgType, qInstallMessageHandler  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis.face import dict_bind, mic, port, shell, talk_flow  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402

_APP = QApplication.instance() or QApplication([])
_SEEN: list[str] = []
_RECORD = [False]
WAV = mic.Wav(b"RIFF-audio", 10.0)
BLOB = "a" * 32
IDS = ["s1", "j1", "s2", "j2"]
ROWS = (
    port.Row("s1", "text", "Salih", "", "Bugünkü işleri özetler misin?", "09:24"),
    port.Row("j1", "text", "JARVIS", "", "Üç iş açık: pencere kabuğu, kira çiti ve rapor.", "09:24"),
    port.Row("s2", "text", "Salih", "", "Kira çiti nerede kaldı?", "09:25"),
    port.Row("j2", "text", "JARVIS", "", "Testleri yeşil, entegrasyonu bekliyor.", "09:25"),
)
NEAR_MISSES = ("no_engine ", " no_engine", "No_engine", "NO_ENGINE", "no_engine\x00", "no-engine", "no_engin", "",
               "upload", "busy", "unpaired", None, 0, b"no_engine", ("no_engine",)) + HOSTILE_TEXT


def _audit(event: str, args: tuple) -> None:
    if not _RECORD[0]:
        return
    if event.split(".")[0] in ("socket", "sqlite3", "subprocess", "urllib", "http"):
        _SEEN.append(event)
    elif event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        path = os.fsdecode(args[0])
        parts = re.split(r"[\\/]", path)
        if "jarvis.db" in path or any(p in ("talk", ".jarvis") or p.startswith(".env") for p in parts):
            _SEEN.append("open " + path)       # the live database, the real talk/ folder, ~/.jarvis, .env*


sys.addaudithook(_audit)


class FakeMic:
    def __init__(self, result=WAV, start=None):
        self.state, self.limit_reached, self.closed = "idle", False, False
        self.result, self.start_result, self.calls = result, start, []

    def start(self):
        self.calls.append("start")
        if self.start_result is None:
            self.state = "recording"
        return self.start_result

    def levels(self, n):
        return [0.25, 0.5][:n]

    def stop(self):
        self.calls.append("stop")
        self.state = "done"
        return self.result

    def cancel(self):
        self.calls.append("cancel")
        self.state = "done"

    def close(self):
        self.calls.append("close")
        self.state, self.closed = "done", True


class DictService(port.FakeService):
    """The view model of four rows; upload answers `answer` (a blob id, a Refusal, anything else, or raises it)."""

    def __init__(self, answer, rows=ROWS):
        super().__init__([port.ViewModel(rows, "idle", "Proje · Konu", "yazili", "reader")])
        self.answer, self.during, self.uploads = answer, None, []

    def upload(self, kind, name, data):
        self.uploads.append((kind, name, data))
        if self.during is not None:
            self.during()
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def walk(item):                                 # delegates have a visual parent only, so findChildren misses them
    yield item
    for child in item.childItems():
        yield from walk(child)


def bound(answer):
    svc = DictService(answer)
    return dict_bind.DictBind(lambda on_draft: talk_flow.TalkFlow(FakeMic, svc, lambda: 0.0, on_draft)), svc


def press(b) -> None:
    b.toggle("button")                          # listening
    b.toggle("button")                          # stop, upload


class NoEngineMappingTests(unittest.TestCase):
    """Acceptance 3 and negatives 1-2: the upload answer -> the failed reason, the held audio and the notice."""

    def setUp(self) -> None:
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(_RECORD.__setitem__, 0, False)

    def tearDown(self) -> None:
        self.assertEqual([], _SEEN)

    def test_no_engine_says_so_drops_the_audio_and_offers_no_retry(self) -> None:
        b, svc = bound(port.Refusal("no_engine"))
        press(b)
        flow = b._flow
        self.assertEqual(("failed", "no_engine", False), (flow.state, flow.reason, flow.has_audio))
        self.assertEqual(talk_flow.MESSAGES["no_engine"], flow.message)
        self.assertEqual("Dikte motoru kurulu değil", flow.message)
        notice = b.notice()
        self.assertEqual((["cancel"], "Vazgeç", "cancel:dict", "error"),
                         (notice["actions"], notice["actionLabel"], notice["actionId"], notice["kind"]))
        b.retry()                                       # nothing held: a retry sends nothing
        self.assertEqual(1, len(svc.uploads))
        b.cancel()                                      # Vazgeç still clears it
        self.assertEqual("idle", flow.state)
        self.assertIsNone(b.notice())

    def test_every_other_refusal_keeps_the_audio_and_the_retry(self) -> None:          # negative 1
        def check(reason):
            b, svc = bound(port.Refusal(reason))
            press(b)
            flow = b._flow
            self.assertEqual(("failed", "upload", True), (flow.state, flow.reason, flow.has_audio))
            self.assertEqual((["retry", "cancel"], "Tekrar dene"), (b.notice()["actions"], b.notice()["actionLabel"]))
            b.retry()
            self.assertEqual(2, len(svc.uploads))
        each(self, NEAR_MISSES, check)

    def test_service_unavailable_keeps_the_audio_and_the_retry(self) -> None:
        def check(answer):
            b, _svc = bound(answer)
            press(b)
            self.assertEqual(("failed", "upload", True), (b._flow.state, b._flow.reason, b._flow.has_audio))
            self.assertEqual("Tekrar dene", b.notice()["actionLabel"])
        each(self, (ConnectionError("down"), RuntimeError("x"), None, "", 5, b"blob", ["no_engine"]), check)

    def test_malformed_still_drops_the_audio_with_its_own_message(self) -> None:
        b, _svc = bound(port.Refusal("malformed"))
        press(b)
        self.assertEqual(("failed", "audio", False), (b._flow.state, b._flow.reason, b._flow.has_audio))

    def test_a_cancel_inside_the_upload_discards_the_no_engine_answer(self) -> None:   # negative 2, CK10 race
        b, svc = bound(port.Refusal("no_engine"))
        svc.during = b.cancel
        press(b)
        self.assertEqual(("idle", 1), (b._flow.state, len(svc.uploads)))
        self.assertIsNone(b.notice())


class DictationKeepsRowsTests(unittest.TestCase):
    """Acceptance 1, 2 and 4: real FaceWindow/ReadingView/Composer QML, real view.py, a fake service and mic."""

    def setUp(self) -> None:
        self.warnings: list[str] = []
        previous = qInstallMessageHandler(self._message)
        self.addCleanup(qInstallMessageHandler, previous)
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(_RECORD.__setitem__, 0, False)

    def tearDown(self) -> None:
        self.assertEqual([], self.warnings)
        self.assertEqual([], _SEEN)                  # no network, database, subprocess, talk/, ~/.jarvis or .env*

    def _message(self, kind, _context, text) -> None:
        if kind != QtMsgType.QtDebugMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", text):
            self.warnings.append(text)

    def open(self, answer, start: str, rows=ROWS):
        engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        svc = DictService(answer, rows)
        win, face = shell.build(engine, svc, lambda: 0.0, shell.MemoryStore(), [(0, 0, 1920, 1080)], 1.0,
                                sample=True, start=start)
        win.setProperty("reducedMotion", True)

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            QTest.qWait(10)
        self.addCleanup(close)
        face.setDictation(FakeMic, True)
        win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        for _ in range(250):
            if not win.property("animating"):
                break
            QTest.qWait(20)
        QTest.qWait(50)
        return win, face, svc

    @staticmethod
    def dump(win, face) -> dict:
        def rect(item):
            p = item.mapToScene(QPointF(0, 0))
            return (round(p.x()), round(p.y()), round(item.width()), round(item.height()))
        reading, lst = win.findChild(QObject, "readingView"), win.findChild(QObject, "readingList")
        notice = win.findChild(QObject, "dictNotice")
        flow = face._dict._flow
        return {
            "flow": (flow.state, flow.reason, flow.has_audio),
            "reading": rect(reading), "readingVisible": reading.isVisible(),
            "count": lst.property("count"), "listH": lst.height(), "contentY": lst.property("contentY"),
            "originY": lst.property("originY"), "contentH": lst.property("contentHeight"),
            "footer": rect(win.findChild(QObject, "footer")),
            "notice": (notice.property("active"), rect(notice)),
            "rows": [(r.property("entryId"), rect(r), r.isVisible()) for r in walk(lst) if r.objectName() == "readingRow"],
        }

    def problems(self, win, face, label: str) -> tuple:
        QTest.qWait(40)                              # the view's deferred follow runs
        d = self.dump(win, face)
        out = []
        rx, ry, rw, rh = d["reading"]
        if not d["readingVisible"] or rh <= 0:
            out.append("reading area not drawn")
        if ry + rh > d["footer"][1]:
            out.append("reading area runs under the footer")
        if d["count"] != len(IDS):
            out.append("count %r" % d["count"])
        drawn = sorted((r for r in d["rows"] if r[2]), key=lambda r: r[1][1])
        if [r[0] for r in drawn] != IDS:
            out.append("drawn rows %r" % [r[0] for r in drawn])
        for eid, (_x, y, _w, h), _v in drawn:
            if h <= 0 or y < ry or y + h > ry + rh:
                out.append("row %s outside the reading area" % eid)
        active, (_nx, ny, _nw, nh) = d["notice"]
        fy, fh = d["footer"][1], d["footer"][3]
        if active and not (fy <= ny and ny + nh <= fy + fh):
            out.append("banner outside the footer")
        return (label, out, d)

    def walk(self, answer, start: str):
        """idle -> listening -> uploading (seen from inside the call) -> the answer; each state checked."""
        win, face, svc = self.open(answer, start)
        seen = [self.problems(win, face, "idle")]
        face.talkToggle("button")
        seen.append(self.problems(win, face, "listening"))

        def during():                                # no assert here: the flow reads a raise as ServiceUnavailable
            face._dict_tick()
            seen.append(self.problems(win, face, "uploading"))
        svc.during = during
        face.talkToggle("button")
        seen.append(self.problems(win, face, "answered"))
        return win, face, seen

    def test_rows_stay_drawn_in_every_dictation_state(self) -> None:                    # acceptance 1, 2
        cases = (("transcribing", BLOB, "transcribing"), ("failed, audio held", port.Refusal("busy"), "failed"),
                 ("failed, audio dropped", port.Refusal("malformed"), "failed"),
                 ("no_engine", port.Refusal("no_engine"), "failed"),
                 ("service unavailable", ConnectionError("down"), "failed"))
        for start in ("reader", "full"):
            for label, answer, state in cases:
                with self.subTest(start=start, case=label):
                    win, face, seen = self.walk(answer, start)
                    self.assertEqual(state, face._dict._flow.state)
                    face.talkCancel()
                    seen.append(self.problems(win, face, "cancelled"))
                    self.assertEqual([], [s[:2] for s in seen if s[1]], seen)

    def test_no_engine_banner_has_no_retry_and_vazgec_clears_it(self) -> None:          # acceptance 3
        for start in ("reader", "full"):
            with self.subTest(start=start):
                win, face, seen = self.walk(port.Refusal("no_engine"), start)
                self.assertEqual(("failed", "no_engine", False), self.dump(win, face)["flow"])
                note = win.findChild(QObject, "dictNotice")
                self.assertTrue(note.property("active"))
                texts = [t.property("text") for t in note.findChildren(QObject, "noticeText")]
                labels = [t.property("text") for t in win.findChildren(QObject, "noticeActionLabel")]
                self.assertEqual([talk_flow.MESSAGES["no_engine"]], texts)
                self.assertEqual(["Vazgeç"], labels)
                face.noticeAction("cancel:dict")
                seen.append(self.problems(win, face, "vazgec"))
                self.assertEqual("idle", face._dict._flow.state)
                self.assertFalse(note.property("active"))
                self.assertEqual([], [s[:2] for s in seen if s[1]], seen)

    def test_a_long_conversation_stays_scrollable_while_failed(self) -> None:         # acceptance 2
        rows = tuple(port.Row("r%d" % i, "text", "Salih" if i % 2 else "JARVIS", "", "Satır %d" % i, "09:%02d" % i)
                     for i in range(30))
        win, face, _svc = self.open(port.Refusal("busy"), "reader", rows)
        face.talkToggle("button")
        face.talkToggle("button")
        QTest.qWait(60)
        d = self.dump(win, face)
        self.assertEqual(("failed", 30), (d["flow"][0], d["count"]), d)
        last = [r for r in d["rows"] if r[0] == "r29" and r[2]]
        rx, ry, rw, rh = d["reading"]
        self.assertTrue(last and ry <= last[0][1][1] and last[0][1][1] + last[0][1][3] <= ry + rh, d)
        self.assertTrue(win.findChild(QObject, "readingScroll").isVisible(), d)
        reading = win.findChild(QObject, "readingView")
        QMetaObject.invokeMethod(reading, "scrollBy", Q_ARG("QVariant", -300))
        QTest.qWait(20)
        self.assertAlmostEqual(d["contentY"] - 300, win.findChild(QObject, "readingList").property("contentY"), 3)


if __name__ == "__main__":
    unittest.main()
