"""DICTHIDE1: the conversation stays drawn in every dictation state; a missing dictation engine says so without a retry."""
from __future__ import annotations

import os
import re
import sys
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import (Q_ARG, QCoreApplication, QEvent, QMetaObject, QObject, QPointF, QtMsgType,  # noqa: E402
                            qInstallMessageHandler)
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis import job_sources  # noqa: E402
from jarvis.face import connect, dict_bind, dictation, keystore, mic, port, shell, talk_flow  # noqa: E402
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


def drain() -> None:
    """Posted events and deferred deletes (engine.deleteLater), with no wall clock."""
    _APP.processEvents()
    _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    _APP.sendPostedEvents()


def settle(win, face, rounds: int = 50) -> None:
    """Instead of a fixed wait: run posted calls (Qt.callLater follow) and one forced frame (polish, layout) per
    round until WindowCase.dump is a fixed point; bounded by rounds, not time."""
    deadline = time.monotonic() + 5.0               # the old loop's 250 x 20 ms bound
    while win.property("animating") and time.monotonic() < deadline:
        # real wait: shell.build's go(start) runs the window animation (windowMs) before the test sets reducedMotion
        drain()
        time.sleep(0.005)
    before = None
    for _ in range(rounds):
        drain()
        QCoreApplication.sendEvent(win, QEvent(QEvent.Type.UpdateRequest))
        drain()
        now = WindowCase.dump(win, face)
        if now == before:
            return
        before = now                                 # past the bound the test's own asserts decide, as after a fixed wait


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


class WindowCase(unittest.TestCase):
    """Real FaceWindow/ReadingView/Composer QML, real view.py; the window checks shared by the classes below."""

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
            drain()
        self.addCleanup(close)
        face.setDictation(FakeMic, True)
        win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        settle(win, face)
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
            "notice": (notice.property("active"), rect(notice), notice.isVisible()),
            "body": rect(win.findChild(QObject, "composerBody")),
            "rows": [(r.property("entryId"), rect(r), r.isVisible()) for r in walk(lst) if r.objectName() == "readingRow"],
        }

    def problems(self, win, face, label: str, ids=IDS) -> tuple:
        settle(win, face)                            # the view's deferred follow runs
        d = self.dump(win, face)
        out = []
        rx, ry, rw, rh = d["reading"]
        if not d["readingVisible"] or rh <= 0:
            out.append("reading area not drawn")
        if ry + rh > d["footer"][1]:
            out.append("reading area runs under the footer")
        if d["count"] != len(ids):
            out.append("count %r" % d["count"])
        drawn = sorted((r for r in d["rows"] if r[2]), key=lambda r: r[1][1])
        if ids is IDS and [r[0] for r in drawn] != IDS:
            out.append("drawn rows %r" % [r[0] for r in drawn])
        if ids is not IDS and (not drawn or drawn[-1][0] != ids[-1]):
            out.append("latest row not drawn %r" % [r[0] for r in drawn][-3:])
        # a long list keeps off-screen rows created (cacheBuffer): there only the latest row must sit fully inside
        for eid, (_x, y, _w, h), _v in (drawn if ids is IDS else [r for r in drawn if r[0] == ids[-1]]):
            if h <= 0 or y < ry or y + h > ry + rh:
                out.append("row %s outside the reading area" % eid)
        active, (_nx, ny, _nw, nh), shown = d["notice"]
        fy, fh = d["footer"][1], d["footer"][3]
        if active and not (fy <= ny and ny + nh <= fy + fh):
            out.append("banner outside the footer")
        if d["flow"][0] == "failed" and not (active and shown and nh > 0 and ny + nh <= d["body"][1]):
            out.append("failure banner not shown above the composer controls")      # F3
        if d["flow"][0] != "failed" and active:
            out.append("banner without a failure")
        if ids is not IDS:
            out.extend(self.scrolls(win, face))     # F4: the long conversation scrolls in this state
        return (label, out, d)

    @staticmethod
    def scrolls(win, face) -> list:
        reading, lst = win.findChild(QObject, "readingView"), win.findChild(QObject, "readingList")
        out = [] if win.findChild(QObject, "readingScroll").isVisible() else ["no scroll bar"]
        before = lst.property("contentY")
        QMetaObject.invokeMethod(reading, "scrollBy", Q_ARG("QVariant", -300))
        settle(win, face)
        moved = before - lst.property("contentY")
        QMetaObject.invokeMethod(reading, "scrollBy", Q_ARG("QVariant", 300))   # back to the latest row
        settle(win, face)
        if abs(moved - 300) > 3:
            out.append("scrolled %r, not 300" % moved)
        return out

    def walk(self, answer, start: str, state: str, rows=ROWS):
        """idle -> listening -> uploading (seen from inside the call) -> the answer; each state checked."""
        win, face, svc = self.open(answer, start, rows)
        ids = IDS if rows is ROWS else [r.entry_id for r in rows]
        seen = [self.problems(win, face, "idle", ids)]
        face.talkToggle("button")
        seen.append(self.problems(win, face, "listening", ids))

        def during():                                # no assert here: the flow reads a raise as ServiceUnavailable
            face._dict_tick()
            seen.append(self.problems(win, face, "uploading", ids))
        svc.during = during
        face.talkToggle("button")
        seen.append(self.problems(win, face, "answered", ids))
        self.assertEqual((["idle", "listening", "uploading", "answered"], ["idle", "recording", "uploading", state]),
                         ([s[0] for s in seen], [s[2]["flow"][0] for s in seen]))         # F2: every snapshot taken
        return win, face, seen


class DictationKeepsRowsTests(WindowCase):
    """Acceptance 1, 2 and 4: a fake service and mic behind the real window."""

    CASES = (("transcribing", BLOB, "transcribing"), ("failed, audio held", port.Refusal("busy"), "failed"),
             ("failed, audio dropped", port.Refusal("malformed"), "failed"),
             ("no_engine", port.Refusal("no_engine"), "failed"),
             ("service unavailable", ConnectionError("down"), "failed"))

    def test_rows_stay_drawn_in_every_dictation_state(self) -> None:                    # acceptance 1, 2
        for start in ("reader", "full"):
            for label, answer, state in self.CASES:
                with self.subTest(start=start, case=label):
                    win, face, seen = self.walk(answer, start, state)
                    self.assertEqual(state, face._dict._flow.state)
                    face.talkCancel()
                    seen.append(self.problems(win, face, "cancelled"))
                    self.assertEqual([], [s[:2] for s in seen if s[1]], seen)

    def test_no_engine_banner_has_no_retry_and_vazgec_clears_it(self) -> None:          # acceptance 3
        for start in ("reader", "full"):
            with self.subTest(start=start):
                win, face, seen = self.walk(port.Refusal("no_engine"), start, "failed")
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

    def test_a_long_conversation_stays_scrollable_in_every_state(self) -> None:       # acceptance 2, F4
        rows = tuple(port.Row("r%d" % i, "text", "Salih" if i % 2 else "JARVIS", "", "Satır %d" % i, "09:%02d" % i)
                     for i in range(30))
        for start in ("reader", "full"):
            for label, answer, state in self.CASES:
                with self.subTest(start=start, case=label):
                    _win, _face, seen = self.walk(answer, start, state, rows)
                    self.assertEqual([], [s[:2] for s in seen if s[1]], seen)

    def test_window_close_clears_the_no_engine_failure(self) -> None:                  # acceptance 3, F5
        for start in ("reader", "full"):
            with self.subTest(start=start):
                win, face, seen = self.walk(port.Refusal("no_engine"), start, "failed")
                self.assertTrue(win.findChild(QObject, "dictNotice").property("active"))
                win.close()                          # quitting stays False: the user's close, not the teardown
                settle(win, face)
                self.assertEqual(("idle", False, "ring", 0),
                                 (face._dict._flow.state, win.findChild(QObject, "dictNotice").property("active"),
                                  win.property("shellState"), face.notice_action_calls))
                win.close()                          # a second close with no failure sends nothing
                settle(win, face)                    # absence: drains every posted call; reducedMotion starts no timer
                self.assertEqual((0, "idle"), (face.notice_action_calls, face._dict._flow.state))
                self.assertEqual([], [s[:2] for s in seen if s[1]], seen)

    def test_window_close_keeps_a_held_recording_and_its_retry(self) -> None:          # F5 negative (review D1)
        win, face, seen = self.walk(port.Refusal("busy"), "reader", "failed")
        win.close()
        settle(win, face)
        labels = [t.property("text") for t in win.findChildren(QObject, "noticeActionLabel")]
        self.assertEqual(("failed", True, True, 0, "ring"),
                         (face._dict._flow.state, face._dict._flow.has_audio,
                          win.findChild(QObject, "dictNotice").property("active"), face.notice_action_calls,
                          win.property("shellState")))
        self.assertIn("Tekrar dene", labels)
        self.assertEqual([], [s[:2] for s in seen if s[1]], seen)


KEY = "k" * keystore.KEY_MIN
HOST = ("100.100.1.10", keystore.PORT_MIN)


class FakeStore:                                     # a paired keystore with no Credential Manager behind it
    def load(self):
        return keystore.DeviceKey(KEY)

    def load_address(self):
        return HOST


class Inner(port.FakeService):
    """The host's conversation service: four rows; `broken` makes view() raise, as a failing inner would."""

    def __init__(self):
        super().__init__([port.ViewModel(ROWS, "idle", "Proje · Konu", "yazili", "reader")])
        self.broken = False

    def view(self, *args):
        if self.broken:
            raise OSError("inner down")
        return super().view(*args)


class FakeWire(port.FakeService):
    """net_client.RemoteService + net_server in one: view() and upload() reach the host's DictationService."""

    def __init__(self, host):
        super().__init__([])
        self.host, self.pulls, self.during = host, 0, None

    def view(self, device=None):
        self.pulls += 1
        return self.host.view()

    def upload(self, kind, name, data):
        if self.during is not None:
            self.during()
        return self.host.sink(kind, name, data)


class NoEngine:
    def submit(self, body):
        return port.Refusal("no_engine")


class ConnectionTraceTests(WindowCase):
    """F1: the fully empty conversation traced through connect.choose and the host DictationService wrapper."""

    def trace(self, transcriber, start, break_inner=False):
        inner = Inner()
        wire = FakeWire(dictation.DictationService(inner, transcriber))
        choice = connect.choose(FakeStore(), lambda ip, port_, secret: wire, lambda: None)
        self.assertEqual(("remote", HOST[0]), (choice.mode, choice.address))
        engine = QQmlApplicationEngine()
        engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        win, face = shell.build(engine, choice.service, lambda: 0.0, shell.MemoryStore(), [(0, 0, 1920, 1080)], 1.0,
                                sample=choice.mode == "sample", start=start)
        win.setProperty("reducedMotion", True)

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            drain()
        self.addCleanup(close)
        face.setConnection(choice.mode, choice.address)
        gate = choice.mode in ("local", "remote") and callable(getattr(choice.service, "upload", None))
        self.assertTrue(gate)                        # shell.main's dictation gate
        face.setDictation(FakeMic, gate)
        win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        settle(win, face)
        seen, views = [], []

        def snap(label):
            face.refresh()                           # the window's own poll: the view crosses the wire
            views.append(wire.pulls)
            seen.append(self.problems(win, face, label))
        snap("idle")
        face.talkToggle("button")
        snap("listening")

        def during():
            inner.broken = break_inner
            snap("uploading")
        wire.during = during
        face.talkToggle("button")
        snap("answered")
        return seen, views, face

    def test_no_engine_over_the_connection_keeps_every_row(self) -> None:
        for name, transcriber in (("no transcriber", None),
                                  ("queue refuses", job_sources.Dictations(NoEngine(), None, 8))):
            for start in ("reader", "full"):
                with self.subTest(case=name, start=start):
                    seen, views, face = self.trace(transcriber, start)
                    self.assertEqual(("failed", "no_engine"), (face._dict._flow.state, face._dict._flow.reason))
                    self.assertEqual(sorted(set(views)), views)       # every snapshot pulled a fresh view
                    self.assertEqual(["idle", "listening", "uploading", "answered"], [s[0] for s in seen])
                    self.assertEqual([], [s[:2] for s in seen if s[1]], seen)

    def test_a_failing_inner_view_empties_the_window(self) -> None:
        # pins current behaviour, the one hop that empties it: dictation.py:168-169 answers zero rows when
        # inner.view raises and view.py takes a valid zero-row view; no_engine never reaches it (open, pre-slice)
        seen, _views, face = self.trace(None, "reader", break_inner=True)
        self.assertEqual([4, 4, 0, 0], [s[2]["count"] for s in seen])
        self.assertEqual(("failed", "no_engine"), (face._dict._flow.state, face._dict._flow.reason))


if __name__ == "__main__":
    unittest.main()
