"""FACEVIEWDICT1: dictation wired into FaceView; nothing on this path is ever sent."""

import os
import pathlib
import unittest

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtGui import QGuiApplication  # noqa: E402

from jarvis.face import hotkey_bind, mic, port  # noqa: E402
from jarvis.face.view import FaceView  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402

APP = QGuiApplication.instance() or QGuiApplication([])
ROOT = pathlib.Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeService:
    def __init__(self):
        self.transcripts, self.sent, self.submitted, self.uploads = (), [], [], []

    def view(self):
        return port.ViewModel((), "idle", "", "yazili", "normal", link="ok", transcripts=self.transcripts)

    def send(self, d):
        self.sent.append(d)
        return port.validate(d, self.view())

    def upload(self, kind, name, data):
        self.uploads.append((kind, name, data))
        return "b1"

    def submit(self, d):
        self.submitted.append(d)


class FakeMic:
    def __init__(self):
        self.state, self.calls = "idle", []

    def start(self):
        self.state = "recording"

    def levels(self, n):
        return [0.5]

    def stop(self):
        self.calls.append("stop")
        self.state = "done"
        return mic.Wav(b"RIFF-fake", 1.0)

    def cancel(self):
        self.calls.append("cancel")

    def close(self):
        self.calls.append("close")


class Signal:
    def __init__(self):
        self.slots = []

    def connect(self, f):
        self.slots.append(f)

    def disconnect(self, f):
        self.slots.remove(f)


class FakeApp:
    def __init__(self):
        self.filters, self.aboutToQuit = [], Signal()

    def installNativeEventFilter(self, f):  # noqa: N802 - Qt API
        self.filters.append(f)

    def removeNativeEventFilter(self, f):  # noqa: N802 - Qt API
        self.filters.remove(f)


def make(has_service=True, svc=None, clock=None):
    svc, mics = svc or FakeService(), []

    def factory():
        mics.append(FakeMic())
        return mics[-1]
    face = FaceView(svc, clock or Clock())
    face.setDictation(factory, has_service)
    return face, svc, mics


def no_send_text(test, svc):
    test.assertFalse([d for d in svc.sent if d.get("name") == "send_text"])


def done(face, svc, text="merhaba dünya"):
    svc.transcripts = (port.Transcript("b1", "done", text),)
    face.refresh()


class DictTest(unittest.TestCase):
    def test_toggle_record_toggle_done_lands_in_composer_never_sent(self):  # A1 A2 A5 N1
        face, svc, mics = make()
        self.assertTrue(face.talkAvailable)
        face.talkToggle("button")
        self.assertEqual(face.composer["state"], "listening")  # A4
        self.assertEqual(face.levels, [0.5])  # A3
        self.assertTrue(face._dict_timer.isActive())
        self.assertEqual(face._dict_timer.interval(), 100)
        face.talkToggle("ring")
        self.assertEqual(face.composer["state"], "transcribing")
        self.assertTrue(face._dict_timer.isActive())  # FACEVIEWDICT1FIX3 F1: keeps refreshing until it settles
        self.assertEqual(svc.uploads[0][0], "audio")
        done(face, svc)
        self.assertEqual(face.composer["text"], "merhaba dünya")
        self.assertNotEqual(face.composer["state"], "transcribing")
        self.assertIn({"name": "transcript_clear", "blob_id": "b1"}, svc.submitted)
        no_send_text(self, svc)

    def test_cancel_leaves_composer_and_no_notice(self):  # N2
        for stage in ("recording", "transcribing", "failed"):
            face, svc, mics = make()
            face._step("text_edited", "önce")
            face.talkToggle("button")
            if stage != "recording":
                face.talkToggle("button")
            if stage == "failed":
                svc.transcripts = (port.Transcript("b1", "failed", reason="busy"),)
                face.refresh()
                self.assertEqual(list(face.notices)[0], "dict")  # A6
                self.assertEqual(face.notices["dict"]["actions"], ["retry", "cancel"])
                face.noticeAction("cancel:dict")
            else:
                face.talkCancel()
            done(face, svc)
            self.assertEqual(face.composer["text"], "önce", stage)
            self.assertNotIn("dict", face.notices, stage)
            self.assertEqual(face.notice_action_calls, 0, stage)
            no_send_text(self, svc)

    def test_retry_from_notice_uploads_again(self):  # A6
        face, svc, _ = make()
        face.talkToggle("button")
        face.talkToggle("button")
        svc.transcripts = (port.Transcript("b1", "failed", reason="busy"),)
        face.refresh()
        face.noticeAction("retry:dict")
        self.assertEqual(len(svc.uploads), 2)
        face.noticeAction("retry:other")  # not dictation: the existing route counts it
        self.assertEqual(face.notice_action_calls, 1)

    def test_no_service_unavailable_and_hotkey_ignored(self):  # N3
        face, svc, mics = make(has_service=False)
        self.assertFalse(face.talkAvailable)
        face.talkToggle("hotkey")
        self.assertEqual(mics, [])
        self.assertEqual(face._dict.ignored, 1)

    def test_typed_text_and_selection_follow_draft_insert(self):  # N4 A5
        face, svc, _ = make()
        face._step("text_edited", "selam dünya")
        face.composerCursor(6, 11)  # "dünya" selected
        face.talkToggle("button")
        face.talkToggle("button")
        done(face, svc, "evren")
        self.assertEqual(face.composer["text"], "selam evren")
        face2, svc2, _ = make()
        face2._step("text_edited", "selam")
        face2.talkToggle("button")
        face2.talkToggle("button")
        done(face2, svc2, "dünya")
        self.assertEqual(face2.composer["text"], "selam dünya")  # no cursor known: append
        no_send_text(self, svc)

    def test_hostile_sources_and_actions_never_raise(self):  # COMMON
        face, svc, mics = make()

        def poke(v):
            face.talkToggle(v) if type(v) is str else None
            face.noticeAction(v)
        each(self, HOSTILE_TEXT, poke)
        self.assertEqual(mics, [])

    def test_hotkey_active_toggles_and_taken_is_quiet(self):  # A7 A8
        face, svc, mics = make()
        app, regs = FakeApp(), []
        b = hotkey_bind.attach(app, face.talkToggle, os=(lambda *a: regs.append(a) or True, lambda i: True))
        try:
            if b.state == "active":
                b._key.on_message(regs[0][0])
                self.assertEqual(len(mics), 1)
                self.assertEqual(face.composer["state"], "listening")
        finally:
            b.detach()
        face2, _, mics2 = make()
        app2 = FakeApp()
        b2 = hotkey_bind.attach(app2, face2.talkToggle, os=(lambda *a: False, lambda i: True))
        try:
            self.assertNotEqual(b2.state, "active")
            self.assertEqual(face2.notices, {})  # taken: no notice
            face2.talkToggle("button")
            self.assertEqual(len(mics2), 1)
        finally:
            b2.detach()

    def test_shell_wires_mic_under_talk_and_hotkey_after_show(self):  # A1 A7
        src = (ROOT / "jarvis" / "face" / "shell.py").read_text(encoding="utf-8")
        self.assertIn('talk = ROOT / "talk"', src)
        self.assertIn("talk_root=talk, temp_dir=spool", src)
        show, attach = src.index("win.show()"), src.index("hotkey_bind.attach(app, _face.talkToggle)")
        run, detach = src.index("app.exec()"), src.index("binding.detach()")
        self.assertLess(show, attach)
        self.assertLess(run, detach)



class NoUpload(FakeService):
    upload = None  # LocalService today: no upload at all


class OddUpload(FakeService):
    upload = "b1"  # an attribute, not a call


class FailUpload(FakeService):
    def upload(self, kind, name, data):
        raise OSError("down")


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


class FixTest(unittest.TestCase):  # FACEVIEWDICT1FIX
    def test_service_without_callable_upload_is_unavailable(self):  # F1 F6
        from jarvis.face import local_service
        self.assertFalse(callable(getattr(local_service.LocalService, "upload", None)))
        for cls in (NoUpload, OddUpload):
            for has in (True, 1, "yes"):
                face, svc, mics = make(has, cls())
                self.assertFalse(face.talkAvailable)
                face.talkToggle("button")
                self.assertEqual(mics, [])
        self.assertTrue(make()[0].talkAvailable)
        src = (ROOT / "jarvis" / "face" / "shell.py").read_text(encoding="utf-8")
        self.assertIn('has_upload = callable(getattr(choice.service, "upload", None))', src)
        self.assertIn('choice.mode in ("local", "remote") and has_upload', src)

    def test_ring_follows_dictation_then_the_view(self):  # F3
        face, svc, mics = make()
        seen = []
        face.ringChanged.connect(lambda: seen.append(face.ring))
        self.assertEqual(face.ring, "idle")
        face.talkToggle("button")
        self.assertEqual(face.ring, "listening")
        face.talkCancel()
        self.assertEqual((face.ring, seen), ("idle", ["listening", "idle"]))

    def test_read_aloud_is_its_own_flag_and_stays_off(self):  # F4
        face = make()[0]
        self.assertEqual((face.talkAvailable, face.readAloudAvailable), (True, False))
        src = (ROOT / "jarvis" / "face" / "qml" / "JarvisTurn.qml").read_text(encoding="utf-8")
        self.assertIn("visible: face.readAloudAvailable === true", src)
        self.assertNotIn("visible: face.talkAvailable", src)

    def test_cursor_in_utf16_units_inserts_at_the_python_index(self):  # F5 F6
        from jarvis.face import dict_bind
        for text, units, py in (
                ("a\U0001F600b", (3, 3), (2, 2)),           # the emoji is two UTF-16 units
                ("a\U0001F600b", (2, 2), (1, 1)),           # a caret inside the pair floors before it
                ("a\U0001F600b", (3, 1), (2, 1)),           # reversed selection
                ("\U0001F600\U0001F600", (4, 0), (2, 0)),  # whole text selected
                ("ab", (-5, -1), (0, 0)),                    # negative
                ("ab", (99, 2 ** 31 - 1), (2, 2)),           # past the end
                ("", (0, 0), (0, 0))):                       # empty
            with self.subTest(text=text, units=units):
                face, svc, mics = make()
                face.textEdited(text)
                face.composerCursor(*units)
                face.talkToggle("button")
                face.talkToggle("button")
                done(face, svc, "söz \U0001F3A4")
                want = dict_bind.draft_insert.insert(text, py[0], py[1], "söz \U0001F3A4")
                self.assertEqual(face.composer["text"], want.text)
                self.assertEqual(face._cursor, (utf16(want.text[:want.cursor]),) * 2)
                no_send_text(self, svc)
        for bad in (("1", 2), (None, 0), (1.5, 2), (True, 1)):
            face = make()[0]
            face.composerCursor(*bad)
            self.assertIsNone(face._cursor)

    def test_composer_renders_the_dict_notice_and_reports_the_caret(self):  # F2 F5 F6
        from PySide6.QtCore import QMetaObject, QObject, QUrl
        from PySide6.QtQuick import QQuickView
        face, svc, mics = make(True, FailUpload())
        face.talkToggle("button")
        face.talkToggle("button")
        face.refresh()
        self.assertEqual(face.notices["dict"]["actions"], ["retry", "cancel"])
        v, warnings = QQuickView(), []
        v.engine().warnings.connect(lambda found: warnings.extend(w.toString() for w in found))
        v.rootContext().setContextProperty("face", face)
        v.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        v.resize(900, 700)
        v.setSource(QUrl.fromLocalFile(str(ROOT / "jarvis" / "face" / "qml" / "Composer.qml")))
        APP.processEvents()
        try:
            self.assertEqual(v.status(), QQuickView.Status.Ready, warnings)
            root = v.rootObject()
            note, cancel = root.findChild(QObject, "dictNotice"), root.findChild(QObject, "cancelTalk")
            self.assertTrue(note.property("active"))
            self.assertIsNotNone(note.property("item"))
            self.assertTrue(cancel.property("visible"))
            QMetaObject.invokeMethod(cancel, "activated")
            APP.processEvents()
            self.assertNotIn("dict", face.notices)
            self.assertFalse(note.property("active"))
            self.assertFalse(cancel.property("visible"))
            edit = root.findChild(QObject, "composerText")
            edit.setProperty("text", "a\U0001F600b")
            edit.setProperty("cursorPosition", 3)
            APP.processEvents()
            self.assertEqual((face.composer["text"], face._cursor), ("a\U0001F600b", (3, 3)))
            self.assertEqual(warnings, [])
        finally:
            v.close()
            v.deleteLater()

    def test_header_names_the_dict_moods(self):  # FACEVIEWDICT1FIX2 F2: fallback word when face.status is absent
        from PySide6.QtCore import Property, QObject, QUrl, Signal as QtSignal
        from PySide6.QtQuick import QQuickView
        toks = make()[0].tokens

        class HeadFace(QObject):
            changed = QtSignal()

            def __init__(self):
                super().__init__()
                self._ring, self._link = "idle", "ok"

            def put(self, ring, link="ok"):
                self._ring, self._link = ring, link
                self.changed.emit()

            tokens = Property("QVariantMap", lambda self: toks, constant=True)
            ring = Property(str, lambda self: self._ring, notify=changed)
            link = Property(str, lambda self: self._link, notify=changed)
            focusLabel = Property(str, lambda self: "", constant=True)

        face, v, warnings = HeadFace(), QQuickView(), []
        v.engine().warnings.connect(lambda found: warnings.extend(w.toString() for w in found))
        v.rootContext().setContextProperty("face", face)
        v.resize(900, 56)
        v.setSource(QUrl.fromLocalFile(str(ROOT / "jarvis" / "face" / "qml" / "Header.qml")))
        APP.processEvents()
        try:
            self.assertEqual(v.status(), QQuickView.Status.Ready, warnings)
            word = v.rootObject().findChild(QObject, "statusWord")
            for ring, link, want in (("listening", "ok", "Dinliyor"), ("transcribing", "ok", "Yazıya çevriliyor"),
                                     ("thinking", "ok", "Düşünüyor"), ("idle", "ok", "Hazır"),
                                     ("Listening", "ok", "Hazır"), ("listening ", "ok", "Hazır"),
                                     ("", "ok", "Hazır"), ("listening", "unreachable", "Predator'a ulaşılamıyor")):
                face.put(ring, link)
                APP.processEvents()
                self.assertEqual(word.property("text"), want, (ring, link))
            self.assertEqual(warnings, [])
        finally:
            v.close()
            v.deleteLater()


class Counting(FakeService):
    def upload(self, kind, name, data):
        self.uploads.append((kind, name, data))
        return "b%d" % len(self.uploads)


def spin(cond, rounds=150):
    """Only the Qt event loop runs (timers included); no refresh() by hand, no clock read here."""
    from PySide6.QtTest import QTest
    for _ in range(rounds):
        if cond():
            return True
        QTest.qWait(20)
    return cond()


def composer_view(face):
    from PySide6.QtCore import QUrl
    from PySide6.QtQuick import QQuickView
    v, warnings = QQuickView(), []
    v.engine().warnings.connect(lambda found: warnings.extend(w.toString() for w in found))
    v.rootContext().setContextProperty("face", face)
    v.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
    v.resize(900, 700)
    v.setSource(QUrl.fromLocalFile(str(ROOT / "jarvis" / "face" / "qml" / "Composer.qml")))
    APP.processEvents()
    return v, warnings


class Fix3Test(unittest.TestCase):  # FACEVIEWDICT1FIX3
    def test_c1v1_done_transcript_lands_by_the_event_loop(self):  # F1
        for source in ("button", "ring", "hotkey"):
            with self.subTest(source=source):
                face, svc, mics = make()
                face.talkToggle(source)
                face.talkToggle(source)
                self.assertEqual(face.composer["state"], "transcribing")
                svc.transcripts = (port.Transcript("b1", "done", "merhaba"),)
                self.assertTrue(spin(lambda: face.composer["text"] == "merhaba"), face.composer)
                self.assertNotEqual(face.composer["state"], "transcribing")
                self.assertFalse(face._dict_timer.isActive())
                no_send_text(self, svc)

    def test_c1v2_failed_transcript_reaches_the_notice_by_the_event_loop(self):  # F1
        face, svc, mics = make()
        face.talkToggle("button")
        face.talkToggle("button")
        svc.transcripts = (port.Transcript("b1", "failed", reason="busy"),)
        self.assertTrue(spin(lambda: "dict" in face.notices))
        self.assertFalse(face._dict_timer.isActive())

    def test_c1v3_deadline_fires_by_the_event_loop(self):  # F1
        clock = Clock()
        face, svc, mics = make(clock=clock)
        face.talkToggle("button")
        face.talkToggle("button")
        clock.t += 91.0
        self.assertTrue(spin(lambda: "dict" in face.notices))
        self.assertIn("retry", face.notices["dict"]["actions"])
        self.assertFalse(face._dict_timer.isActive())

    def test_c1v4_retry_restarts_refreshing(self):  # F1
        face, svc, mics = make(True, Counting())
        face.talkToggle("button")
        face.talkToggle("button")
        svc.transcripts = (port.Transcript("b1", "failed", reason="busy"),)
        self.assertTrue(spin(lambda: "dict" in face.notices))
        face.noticeAction("retry:dict")
        self.assertEqual((len(svc.uploads), face.composer["state"]), (2, "transcribing"))
        self.assertTrue(face._dict_timer.isActive())
        svc.transcripts = (port.Transcript("b2", "done", "yeniden"),)
        self.assertTrue(spin(lambda: face.composer["text"] == "yeniden"), face.composer)
        self.assertFalse(face._dict_timer.isActive())
        no_send_text(self, svc)

    def test_c1v5_mic_halting_itself_is_uploaded_by_the_event_loop(self):  # F1
        face, svc, mics = make()
        face.talkToggle("button")
        mics[0].state = "done"
        self.assertTrue(spin(lambda: len(svc.uploads) == 1))
        self.assertEqual(face.composer["state"], "transcribing")
        self.assertTrue(face._dict_timer.isActive())

    def test_c1v6_cancel_while_transcribing_stops_and_frees_the_toggle(self):  # F1
        face, svc, mics = make()
        face.talkToggle("button")
        face.talkToggle("button")
        face.talkCancel()
        self.assertFalse(face._dict_timer.isActive())
        self.assertNotEqual(face.composer["state"], "transcribing")
        face.talkToggle("button")
        self.assertEqual(face.composer["state"], "listening")
        self.assertTrue(face._dict_timer.isActive())

    def test_c2v1_v2_send_is_blocked_while_dictating(self):  # F2
        face, svc, mics = make()
        face.textEdited("taslak")
        for word in ("listening", "transcribing"):
            face.talkToggle("button")
            self.assertEqual((face.composer["state"], face.composer["canSend"], face.composer["sendReason"]),
                             (word, False, word))
            face.send()
            self.assertEqual(face.last_refusal, port.Refusal(word))
            self.assertEqual(face.composer["text"], "taslak")
            no_send_text(self, svc)

    def test_c2v3_send_works_again_once_settled(self):  # F2
        face, svc, mics = make()
        face.textEdited("taslak")
        face.talkToggle("button")
        face.talkToggle("button")
        svc.transcripts = (port.Transcript("b1", "done", "ek"),)
        self.assertTrue(spin(lambda: not face._dict_timer.isActive()))
        self.assertTrue(face.composer["canSend"])
        face.send()
        self.assertTrue([d for d in svc.sent if d.get("name") == "send_text"])

    def test_c3_visible_caret_follows_the_dictated_insert(self):  # F3
        from PySide6.QtCore import QObject
        for text, at, said in (("selam dunya", 6, "evren"), ("\U0001F600 selam dunya", 9, "evren")):
            with self.subTest(text=text):
                face, svc, mics = make()
                v, warnings = composer_view(face)
                try:
                    edit = v.rootObject().findChild(QObject, "composerText")
                    edit.setProperty("text", text)
                    edit.setProperty("cursorPosition", at)
                    APP.processEvents()
                    self.assertEqual(face._cursor, (at, at))
                    face.talkToggle("button")
                    face.talkToggle("button")
                    svc.transcripts = (port.Transcript("b1", "done", said),)
                    self.assertTrue(spin(lambda: said in face.composer["text"]))
                    APP.processEvents()
                    full = face.composer["text"]
                    want = utf16(full[:full.index(said) + len(said)])
                    self.assertEqual(edit.property("cursorPosition"), want)
                    self.assertEqual(face._cursor, (want, want))
                    self.assertEqual(warnings, [])
                finally:
                    v.close()
                    v.deleteLater()

    def test_c3v3_a_spent_dictation_caret_is_dropped_by_the_next_edit(self):  # F3, probe: stale caret
        face, svc, mics = make()
        face.textEdited("selam")
        face.talkToggle("button")
        face.talkToggle("button")
        svc.transcripts = (port.Transcript("b1", "done", "evren"),)
        self.assertTrue(spin(lambda: "evren" in face.composer["text"]))
        self.assertEqual(face.composer.get("caret"), len("selam evren"))  # no QML: nothing reported it back
        face.textEdited("x")
        self.assertNotIn("caret", face.composer)
        self.assertEqual(face.composer["text"], "x")

    def test_c4_cancel_shows_while_transcribing(self):  # F4
        from PySide6.QtCore import QMetaObject, QObject
        face, svc, mics = make()
        v, warnings = composer_view(face)
        try:
            cancel = v.rootObject().findChild(QObject, "cancelTalk")
            self.assertFalse(cancel.property("visible"))
            face.talkToggle("button")
            face.talkToggle("button")
            APP.processEvents()
            self.assertEqual(face.composer["state"], "transcribing")
            self.assertTrue(cancel.property("visible"))
            QMetaObject.invokeMethod(cancel, "activated")
            APP.processEvents()
            self.assertNotEqual(face.composer["state"], "transcribing")
            self.assertFalse(cancel.property("visible"))
            self.assertEqual(warnings, [])
        finally:
            v.close()
            v.deleteLater()


def sends(svc):
    return [d for d in svc.sent if d.get("name") == "send_text"]


def key_review(before="", text="merhaba dünya"):
    """DICTATE3A: Delete pressed twice, the draft landed, the debounce window passed."""
    clock = Clock()
    face, svc, mics = make(clock=clock)
    if before:
        face.textEdited(before)
    face.talkToggle("hotkey")
    face.talkToggle("hotkey")
    done(face, svc, text)
    clock.t += 0.3
    return face, svc, mics, clock


class Dictate3Test(unittest.TestCase):  # DICTATE3A
    def test_third_press_sends_once_through_send(self):
        face, svc, mics, _ = key_review("önce")
        self.assertEqual((face._d3.state, face.composer["text"]), ("review", "önce merhaba dünya"))
        no_send_text(self, svc)  # nothing sends by itself
        calls = []
        real = face.send
        face.send = lambda: calls.append(1) or real()  # the instance attribute: talkToggle reaches self.send
        face.talkToggle("hotkey")
        self.assertEqual((len(calls), len(sends(svc)), len(mics)), (1, 1, 1))
        self.assertEqual(sends(svc)[0]["text"], "önce merhaba dünya")
        self.assertEqual(face._d3.state, "idle")

    def test_a_press_inside_the_debounce_is_ignored_and_counted(self):
        face, svc, mics, clock = key_review()
        clock.t -= 0.05
        face.talkToggle("hotkey")
        self.assertEqual((sends(svc), len(mics), face._d3.ignored), ([], 1, 1))
        clock.t += 0.05
        face.talkToggle("hotkey")
        self.assertEqual(len(sends(svc)), 1)

    def test_a_press_while_transcribing_is_ignored(self):
        face, svc, mics = make()
        face.talkToggle("hotkey")
        face.talkToggle("hotkey")
        flow_ignored = face._dict.ignored
        face.talkToggle("hotkey")
        self.assertEqual((face.composer["state"], face._d3.ignored, len(mics)), ("transcribing", 1, 1))
        self.assertEqual(face._dict.ignored, flow_ignored)  # the core held it; the flow never saw it
        done(face, svc)
        self.assertEqual(face._d3.state, "review")
        no_send_text(self, svc)

    def test_empty_draft_shows_the_notice_and_never_sends(self):
        face, svc, mics, _ = key_review(text="   ")
        face.textEdited("")  # emptied by hand: the core leaves review
        self.assertEqual(face._d3.state, "idle")
        face, svc, mics, _ = key_review(text="   ")
        if face._d3.state == "review":  # the insert kept the blanks
            face.talkToggle("hotkey")
            self.assertEqual(face.notices["dict3"]["text"], "Gönderilecek metin yok")
            self.assertEqual(face.notices["dict3"]["kind"], "info")
        face, svc, mics, clock = key_review()
        face._step("text_edited", "  ")  # a model-side blank draft, still in review
        face.talkToggle("hotkey")
        self.assertEqual(face.notices["dict3"]["text"], "Gönderilecek metin yok")
        no_send_text(self, svc)
        self.assertEqual(len(mics), 1)

    def test_edit_mode_delete_never_sends(self):
        for how in ("edit", "caret"):
            with self.subTest(how=how):
                face, svc, mics, _ = key_review("önce")
                at = face._d3._caret
                face.composerCursor(at, at)  # the insert's own caret echo from QML
                self.assertEqual(face._d3.state, "review")
                face.textEdited("önce merhaba") if how == "edit" else face.composerCursor(0, 0)
                self.assertEqual(face._d3.state, "edit")
                face.talkToggle("hotkey")
                face.talkToggle("hotkey")
                self.assertEqual((sends(svc), len(mics), face.composer["state"]), ([], 1, "typing"))
                face.send()  # Enter / Gönder still send as today
                self.assertEqual(len(sends(svc)), 1)
                self.assertEqual(face._d3.state, "idle")

    def test_esc_in_recording_and_review_restores_the_text(self):
        for before in ("", "önce"):
            with self.subTest(before=before):
                face, svc, mics = make()
                if before:
                    face.textEdited(before)
                face.talkToggle("hotkey")
                face.talkCancel()
                self.assertEqual((face.composer["text"], face._d3.state, mics[0].calls[0]), (before, "idle", "cancel"))
                face, svc, mics, _ = key_review(before)
                self.assertNotEqual(face.composer["text"], before)
                face.talkCancel()
                self.assertEqual((face.composer["text"], face._d3.state), (before, "idle"))
                no_send_text(self, svc)

    def test_mic_or_stt_failure_shows_the_dict_notice_and_goes_idle(self):
        face, svc, mics = make()
        face.talkToggle("hotkey")
        face.talkToggle("hotkey")
        svc.transcripts = (port.Transcript("b1", "failed", reason="busy"),)
        face.refresh()
        self.assertIn("dict", face.notices)
        self.assertEqual(face._d3.state, "idle")
        face2 = FaceView(FakeService(), Clock())
        face2.setDictation(lambda: None, True)  # no mic
        face2.talkToggle("hotkey")
        self.assertEqual((list(face2.notices), face2._d3.state), (["dict"], "idle"))

    def test_button_and_ring_after_a_draft_start_a_new_recording(self):
        for source in ("button", "ring"):
            with self.subTest(source=source):
                face, svc, mics = make()
                face.talkToggle(source)
                face.talkToggle(source)
                done(face, svc)
                face.talkToggle(source)
                self.assertEqual((face.composer["state"], len(mics), face._d3.state), ("listening", 2, "idle"))
                face.talkCancel()
                self.assertEqual(face.composer["text"], "merhaba dünya")  # Esc keeps its old meaning
                no_send_text(self, svc)
        face, svc, mics, _ = key_review()
        face.talkToggle("button")  # a review the button interrupts is over
        self.assertEqual((face.composer["state"], face._d3.state), ("listening", "idle"))

    def test_the_bound_key_and_a_direct_press_share_one_core(self):  # CK10
        clock = Clock()
        face, svc, mics = make(clock=clock)
        app, regs = FakeApp(), []
        b = hotkey_bind.attach(app, face.talkToggle, os=(lambda *a: regs.append(a) or True, lambda i: True))
        try:
            self.assertEqual(b.state, "active")
            b._key.on_message(regs[0][0])
            face.talkToggle("hotkey")
            done(face, svc)
            clock.t += 0.3
            b._key.on_message(regs[0][0])
            face.talkToggle("hotkey")  # a second press right after the send starts a fresh recording
            self.assertEqual((len(sends(svc)), len(mics), face.composer["state"]), (1, 2, "listening"))
        finally:
            b.detach()


if __name__ == "__main__":
    unittest.main()
