"""FACEVIEWDICT1: dictation wired into FaceView; nothing on this path is ever sent."""

import gc
import os
import pathlib
import sys
import threading
import unittest
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import shiboken6  # noqa: E402
from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from jarvis.face import hotkey_bind, mic, mic_qt, port, speak_player, talk_flow  # noqa: E402
from jarvis.face.view import FaceView  # noqa: E402
from tests import test_app_home_face  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402
from tests.test_face_ui_gc import own_views, qt_messages_of_a_worker  # noqa: E402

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
        self.assertIn('talk = root / "talk"', src)  # root is the home; MicFolderTest reads the folder itself
        self.assertIn("talk_root=talk, temp_dir=spool", src)
        show, attach = src.index("win.show()"), src.index("hotkey_bind.attach(app, _face.talkToggle)")
        run, detach = src.index("app.exec()"), src.index("binding.detach()")
        self.assertLess(show, attach)
        self.assertLess(run, detach)


class MicFolderTest(test_app_home_face.Base):
    def spool(self):
        """(talk folder, recording folder) of the microphone that the window start hands over."""
        class Stop(Exception):
            pass
        face = mock.Mock()
        face.setDictation.side_effect = Stop
        with mock.patch.dict(sys.modules, {"PySide6.QtMultimedia": mock.Mock()}), \
                mock.patch.object(mic_qt, "QtSource"), mock.patch.object(mic, "MicSession") as session:
            self.shell_main(Stop, return_value=(mock.Mock(), face))
            face.setDictation.assert_called_once()
            session.assert_not_called()
            face.setDictation.call_args.args[0]()
        session.assert_called_once()
        return session.call_args.kwargs["talk_root"], session.call_args.kwargs["temp_dir"]

    def test_the_mic_folder_lies_under_the_talk_folder_of_the_home(self):  # A1, E7HOME5
        before = self.files(self.copy)
        for code, home in ((self.copy, self.main), (self.other, self.other)):  # a stored copy; a plain checkout
            with self.subTest(code=code.name):
                self.code(code)
                self.assertEqual(self.spool(), (home / "talk", home / "talk" / "mic"))
                self.assertTrue((home / "talk" / "mic").is_dir())
        self.assertEqual(self.files(self.copy), before)  # a recording never lands in the copy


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
                clock = Clock()
                face, svc, mics = make(clock=clock)
                face.talkToggle(source)
                clock.t += 0.5  # DICTATE3AFIX C4: a second Delete at the same instant is a bounce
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
        clock.t += talk_flow.MIN_DEADLINE + 1.0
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
    clock.t += 0.5  # DICTATE3AFIX C4: start and stop are debounced too
    face.talkToggle("hotkey")
    done(face, svc, text)
    clock.t += 0.5  # past DEBOUNCE without a float edge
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
        clock.t = face._d3._at + 0.25
        face.talkToggle("hotkey")
        self.assertEqual((sends(svc), len(mics), face._d3.ignored), ([], 1, 1))
        clock.t = face._d3._at + 0.35
        face.talkToggle("hotkey")
        self.assertEqual(len(sends(svc)), 1)

    def test_a_press_while_transcribing_is_ignored(self):
        clock = Clock()
        face, svc, mics = make(clock=clock)
        face.talkToggle("hotkey")
        clock.t += 0.5
        face.talkToggle("hotkey")
        flow_ignored = face._dict.ignored
        clock.t += 0.5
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
        clock = Clock()
        face, svc, mics = make(clock=clock)
        face.talkToggle("hotkey")
        clock.t += 0.5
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
                self.assertEqual((face.composer["state"], len(mics), face._d3.state), ("listening", 2, "recording"))  # C5
                face.talkCancel()
                self.assertEqual(face.composer["text"], "merhaba dünya")  # Esc keeps its old meaning
                no_send_text(self, svc)
        face, svc, mics, _ = key_review()
        face.talkToggle("button")  # a review the button interrupts is over: a new shared recording starts
        self.assertEqual((face.composer["state"], face._d3.state), ("listening", "recording"))  # C5

    def test_the_bound_key_and_a_direct_press_share_one_core(self):  # CK10
        clock = Clock()
        face, svc, mics = make(clock=clock)
        app, regs = FakeApp(), []
        b = hotkey_bind.attach(app, face.talkToggle, os=(lambda *a: regs.append(a) or True, lambda i: True))
        try:
            self.assertEqual(b.state, "active")
            b._key.on_message(regs[0][0])
            clock.t += 0.5  # DICTATE3AFIX C4: both routes share one debounce
            face.talkToggle("hotkey")
            done(face, svc)
            clock.t += 0.5
            b._key.on_message(regs[0][0])
            clock.t += 0.5
            face.talkToggle("hotkey")  # a later press after the send starts a fresh recording
            self.assertEqual((len(sends(svc)), len(mics), face.composer["state"]), (1, 2, "listening"))
        finally:
            b.detach()


class Fresh(FakeService):
    """DICTATE3AFIX: a new upload id per dictation; the first `refuse` sends are refused by the port."""

    def __init__(self, refuse=0):
        super().__init__()
        self.refuse = refuse

    def upload(self, kind, name, data):
        self.uploads.append((kind, name, data))
        return "b%d" % len(self.uploads)

    def send(self, d):
        if d.get("name") == "send_text" and self.refuse:
            self.refuse -= 1
            self.sent.append(d)
            return port.validate(d, port.ViewModel((), "idle", "", "yazili", "normal", link="unknown"))
        return super().send(d)


def land(face, svc, text="merhaba dünya"):
    svc.transcripts = (port.Transcript("b%d" % len(svc.uploads), "done", text),)
    face.refresh()


def texts(svc):
    return [d["text"] for d in sends(svc)]


class Dictate3FixTest(unittest.TestCase):  # DICTATE3AFIX
    def fresh(self, refuse=0, before=""):
        clock, svc = Clock(), Fresh(refuse)
        face, _, mics = make(svc=svc, clock=clock)
        if before:
            face.textEdited(before)
        return face, svc, mics, clock

    def dictate(self, face, svc, clock, text="merhaba dünya", start="hotkey"):
        face.talkToggle(start)
        clock.t += 0.5
        face.talkToggle("hotkey")
        land(face, svc, text)
        clock.t += 0.5

    def test_c1_the_sent_bytes_are_the_shown_text(self):
        face, svc, _, clock = self.fresh(before="önce")
        self.dictate(face, svc, clock)
        shown = face._c.text
        face.talkToggle("hotkey")  # review
        self.assertEqual(texts(svc), [shown])
        face, svc, _, clock = self.fresh(before="önce")
        self.dictate(face, svc, clock)
        face.textEdited("önce düzeltildi")  # edit, then Enter
        face.send()
        self.assertEqual(texts(svc), ["önce düzeltildi"])
        face, svc, _, clock = self.fresh(before="önce")
        self.dictate(face, svc, clock, "eski")
        face.talkCancel()  # Esc in review, then a new dictation
        self.assertEqual(face._c.text, "önce")
        clock.t += 0.5
        self.dictate(face, svc, clock, "yeni")
        shown = face._c.text
        self.assertNotIn("eski", shown)
        face.talkToggle("hotkey")
        self.assertEqual(texts(svc), [shown])

    def test_c1_c6_a_refused_insert_never_arms_review_or_sends(self):
        face, svc, _, clock = self.fresh(before="önce")
        real = face._step

        def refuse(name, *a, **k):
            return "refused" if name == "text_edited" else real(name, *a, **k)
        face._step = refuse
        self.dictate(face, svc, clock)
        face._step = real
        self.assertNotEqual(face._d3.state, "review")
        shown = face._c.text
        face.talkToggle("hotkey")
        self.assertEqual((texts(svc), face._c.text), ([], shown))

    def test_c2_esc_while_transcribing_cancels_and_a_late_draft_never_lands(self):
        face, svc, _, clock = self.fresh(before="önce")
        face.talkToggle("hotkey")
        clock.t += 0.5
        face.talkToggle("hotkey")
        self.assertEqual(face._dict.composer_state(), "transcribing")
        at_esc = face._c.text
        face.talkCancel()
        land(face, svc, "geç")  # the late draft
        face.refresh()
        self.assertEqual((face._c.text, texts(svc), face._d3.state), (at_esc, [], "idle"))
        clock.t += 0.5
        face.talkToggle("hotkey")  # a new start, never a send
        self.assertEqual((texts(svc), face._d3.state), ([], "recording"))

    def test_c3_a_refused_send_stays_in_review_and_the_next_delete_retries(self):
        face, svc, _, clock = self.fresh(refuse=1, before="önce")
        self.dictate(face, svc, clock)
        shown = face._c.text
        self.assertIsNotNone(face.talkToggle("hotkey"))
        self.assertEqual((face._d3.state, face._c.text), ("review", shown))
        clock.t += 0.5
        self.assertIsNone(face.talkToggle("hotkey"))
        self.assertEqual((texts(svc), face._d3.state), ([shown, shown], "idle"))

    def test_c5_button_and_delete_share_the_states(self):
        face, svc, _, clock = self.fresh()
        self.dictate(face, svc, clock, start="button")  # button start, Delete stop
        self.assertEqual(face._d3.state, "review")

        def no_mic():
            raise OSError("no mic")
        face.setDictation(no_mic, True)
        face.talkToggle("button")  # a start that fails at once
        face.refresh()
        self.assertNotIn(face._d3.state, ("review", "edit"))
        clock.t += 0.5
        face.talkToggle("hotkey")
        self.assertEqual(texts(svc), [])

    def test_c7_send_only_on_an_explicit_delete_in_review(self):
        face, svc, _, clock = self.fresh(refuse=1, before="önce")
        calls, real = [], face.send

        def spy():
            calls.append(face._d3.state)
            return real()
        face.send = spy

        def step(fn, *a):
            clock.t += 0.5
            fn(*a)
            face.refresh()
        step(face.talkToggle, "hotkey")                       # start
        step(face.refresh)                                    # ticks while recording
        step(face.talkToggle, "hotkey")                       # stop
        step(land, face, svc, "bir")                          # insert -> review
        step(face.composerCursor, face._d3._caret, face._d3._caret)  # the insert's caret echo
        step(face.talkCancel)                                 # Esc in review
        self.dictate(face, svc, clock, "iki")
        step(face.textEdited, face._c.text + " x")            # review -> edit
        step(face.talkToggle, "hotkey")                       # Delete in edit
        step(face.composerCursor, 0, 0)
        step(face.talkCancel)
        self.dictate(face, svc, clock, "üç", start="ring")    # ring start, Delete stop
        step(face.talkToggle, "button")                       # the button leaves review
        step(face.talkToggle, "button")
        land(face, svc, "dört")
        for _ in range(3):
            step(face.refresh)
        self.assertEqual(calls, [])                           # nothing sent by itself
        self.assertEqual(face._d3.state, "review")
        step(face.talkToggle, "hotkey")                       # explicit Delete in review, refused
        self.assertEqual(calls, ["review"])
        step(face.refresh)
        step(face.talkToggle, "hotkey")                       # the retry is accepted
        for _ in range(3):
            step(face.refresh)
        self.assertEqual((calls, len(sends(svc))), (["review", "review"], 2))


class HushTest(unittest.TestCase):  # KEYHUSH1: a talk press and Esc silence JARVIS before any dictation check
    MODES = (("local", "predator"), ("remote", "nitro"))  # Predator's own window and Nitro's

    def setUp(self):
        self.made = own_views(self)  # UIGC1: no collection on a pool thread, and the views die on this thread

    def test_neg_hush_views_are_gone_before_a_worker_collects(self):
        gc.collect()  # what the earlier classes dropped is not this test's
        case = HushTest("test_neg_hush_views_are_gone_before_a_worker_collects")  # a test inside this one
        case.setUp()
        for mode, device in self.MODES:
            case.window(mode, device).talkToggle("button")
            self.assertFalse(gc.isenabled())  # nothing can collect on a pool thread while settle waits
            case.settle()
        made = case.made
        self.assertEqual(len(made), 2)
        case.doCleanups()
        self.assertFalse([face for face in made if shiboken6.isValid(face)])
        made.clear()
        self.made.clear()  # this test's own setUp tracked them too: now they are garbage
        self.assertEqual(qt_messages_of_a_worker(gc.collect), [])

    def window(self, mode="remote", device="nitro", shared=None, dictation=True, speaking=True):
        from tests import test_face_speak_bind as sb  # module alias: no TestCase rerun
        clock, opened = Clock(), []

        class Talking(sb.Device):
            transcripts, dictation_ok = (), True
            stop_s, stop_answer = 0.0, None  # KEYHUSH1FIX: how long a speak_stop takes, and an answer or an error for it

            def send(self, d):
                got = super().send(d)
                if d.get("name") == "speak_stop":
                    clock.t += self.stop_s
                    self.stop_thread = threading.current_thread()
                    if isinstance(self.stop_answer, Exception):
                        raise self.stop_answer
                    return got if self.stop_answer is None else self.stop_answer
                return got

            def view(self):
                got = super().view()
                object.__setattr__(got, "transcripts", self.transcripts)
                object.__setattr__(got, "dictation_available", self.dictation_ok)
                return got

            def upload(self, kind, name, data):
                return "b1"

        self.sb, self.shared = sb, shared or sb.Shared([sb.row("e1", "Salih"), sb.row("e2")])
        self.svc, self.clock, self.posted, self.mics = Talking(self.shared, device), clock, [], []
        self.opened = opened  # (time, commands sent so far) of every opened microphone
        factory, mics, shared = sb.FakeFactory(), self.mics, self.shared

        def microphone():
            opened.append((clock.t, [d["name"] for _, d in shared.sent]))
            mics.append(FakeMic())
            return mics[-1]
        face = FaceView(self.svc, self.clock, speech_out=(factory, self.posted.append))
        face.factory = factory
        if dictation:
            face.setDictation(microphone, True)
        face._mode = mode
        if speaking:
            self.speak(face)
        return face

    def speak(self, face, job="a" * 32, ready=1):
        self.shared.speech[self.svc.name] = self.sb.speech(job=job, ready=ready)
        self.pull(face)
        self.assertEqual(face._player.state, speak_player.PLAYING)

    def pull(self, face):
        face.refresh()
        self.sb.drain(self.posted)

    def sent(self):
        """The commands that have left by now; an owed stop has not."""
        return [d["name"] for _, d in self.shared.sent]

    def settle(self):
        """Back to the event loop: owed stops go out and are answered."""
        APP.processEvents()
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        APP.processEvents()

    def names(self):
        self.settle()
        return self.sent()

    def review(self, mode="remote", device="nitro"):
        """A dictated draft that has just arrived, while JARVIS reads aloud."""
        face = self.window(mode, device, speaking=False)
        face.talkToggle("hotkey")
        self.clock.t += 0.5
        face.talkToggle("hotkey")
        self.svc.transcripts = (port.Transcript("b1", "done", "merhaba dünya"),)
        self.pull(face)
        self.assertEqual(face._d3.state, "review")
        self.speak(face)
        return face

    def silenced(self, face, stops=1):
        self.assertEqual(face._player.state, speak_player.STOPPED)
        self.assertFalse(face.speaking)
        self.assertEqual(self.names().count("speak_stop"), stops)

    def test_press_with_nothing_playing_sends_no_speak_stop(self):
        for state in (speak_player.IDLE, speak_player.STOPPED):
            for act in ("button", "ring", "hotkey", "esc"):
                with self.subTest(state=state, act=act):
                    face = self.window(speaking=False)
                    self.assertTrue(face.speechAvailable)  # the stop command itself would be allowed
                    face._player.state = state
                    face.talkCancel() if act == "esc" else face.talkToggle(act)
                    self.assertEqual(self.names(), [])

    def test_unknown_source_is_no_talk_press_and_silences_nothing(self):
        class Str(str):
            pass
        for source in ("nope", "", None, 7, ["button"], Str("button")):
            with self.subTest(source=source):
                face = self.window()
                face.talkToggle(source)
                self.assertEqual((face._player.state, self.names()), (speak_player.PLAYING, []))

    def test_debounced_second_press_does_not_restart_speech(self):
        for mode, device in self.MODES:
            with self.subTest(mode=mode):
                face = self.window(mode, device)
                face.talkToggle("hotkey")
                self.silenced(face)
                self.clock.t += 0.1
                face.talkToggle("hotkey")  # a bounce
                self.assertEqual(face._d3.ignored, 1)
                played = len(face.factory.calls)
                self.shared.speech[device] = self.sb.speech(ready=2)  # the service has not ended the job yet
                self.pull(face)
                self.silenced(face)
                self.assertEqual(len(face.factory.calls), played)
                self.assertEqual(face.composer["state"], "listening")

    def test_debounced_press_silences(self):
        face = self.window(speaking=False)
        face.talkToggle("hotkey")
        self.speak(face)
        self.clock.t += 0.1
        face.talkToggle("hotkey")
        self.assertEqual(face._d3.ignored, 1)
        self.silenced(face)

    def test_press_and_esc_between_chunks_silence(self):  # an active job with no chunk to play yet
        for act in ("button", "esc"):
            with self.subTest(act=act):
                face = self.window(speaking=False)
                self.shared.speech["nitro"] = self.sb.speech(ready=0)
                self.pull(face)
                self.assertEqual(face._player.state, speak_player.BUFFERING)
                face.talkCancel() if act == "esc" else face.talkToggle(act)
                self.silenced(face)
                self.shared.speech["nitro"] = self.sb.speech(ready=1)  # the chunk lands late
                self.pull(face)
                self.silenced(face)
                self.assertEqual(face.factory.calls, [])

    def test_press_when_dictation_unavailable_silences(self):
        for mode, device in self.MODES:
            for source in ("button", "ring", "hotkey"):
                with self.subTest(mode=mode, source=source):
                    face = self.window(mode, device)
                    self.svc.dictation_ok = False
                    self.pull(face)
                    self.assertFalse(face.talkReady)
                    self.assertTrue(face.speaking)
                    face.talkToggle(source)
                    self.silenced(face)
                    self.assertEqual((self.mics, face._dict.ignored), ([], 1))  # still no dictation

    def test_press_when_available_false_silences(self):
        for mode, device in self.MODES:
            with self.subTest(mode=mode):
                face = self.window(mode, device)
                face._dict_service = False  # DictBind.available answers False
                face.talkToggle("button")
                self.silenced(face)
                self.assertEqual((self.mics, face._dict.ignored), ([], 1))

    def test_press_and_esc_without_a_dictation_binding_silence(self):
        for act in ("button", "esc"):
            with self.subTest(act=act):
                face = self.window(dictation=False)
                face.talkCancel() if act == "esc" else face.talkToggle(act)
                self.assertNotIn("speak_stop", self.sent())  # owed, not in front of the press
                self.silenced(face)

    def test_send_press_silences(self):
        for mode, device in self.MODES:
            with self.subTest(mode=mode):
                face = self.review(mode, device)
                self.clock.t += 0.5
                order, stop, send = [], face._player.stop, face.send
                face._player.stop = lambda: order.append("player") or stop()
                face.send = lambda: order.append("send") or send()
                face.talkToggle("hotkey")
                self.assertEqual(order, ["player", "send"])  # the local player is stopped first
                self.silenced(face)
                got = [n for n in self.names() if n in ("speak_stop", "send_text")]
                self.assertEqual(got, ["send_text", "speak_stop"])  # the service hears of it after the press

    def test_start_press_silences_before_the_mic_opens(self):
        face = self.window()
        seen = []
        real = face._dict.toggle
        face._dict.toggle = lambda source: seen.append((face._player.state, self.sent())) or real(source)
        face.talkToggle("button")
        self.assertEqual(seen, [(speak_player.STOPPED, [])])  # the local player is stopped first
        self.silenced(face)
        self.assertEqual(face.composer["state"], "listening")

    def test_esc_silences(self):
        for mode, device in self.MODES:
            for dictating in (True, False):
                with self.subTest(mode=mode, dictating=dictating):
                    face = self.window(mode, device, speaking=False)
                    if dictating:
                        face.talkToggle("button")
                    self.speak(face)
                    face.talkCancel()
                    self.silenced(face)
                    self.assertIsNone(face._dict.composer_state())  # and dictation is off

    def test_race_press_on_one_device_leaves_the_other_reading(self):  # CK10
        predator = self.window("local", "predator")
        nitro = self.window("remote", "nitro", shared=self.shared)
        nitro.talkToggle("hotkey")
        self.silenced(nitro)
        self.assertEqual([d for d, c in self.shared.sent if c["name"] == "speak_stop"], ["nitro"])
        self.assertEqual(predator._player.state, speak_player.PLAYING)
        predator.talkCancel()
        self.assertEqual(predator._player.state, speak_player.STOPPED)
        self.settle()
        self.assertEqual([d for d, _ in self.shared.sent], ["nitro", "predator"])

    def test_race_new_speech_on_one_device_keeps_the_stop_the_other_owes(self):  # CK10
        predator = self.window("local", "predator")
        nitro = self.window("remote", "nitro", shared=self.shared)
        predator.talkToggle("hotkey")
        nitro.talkToggle("hotkey")
        nitro.speakEntry("e2")
        self.settle()
        self.assertEqual([(d, c["name"]) for d, c in self.shared.sent],
                         [("nitro", "speak_request"), ("predator", "speak_stop")])

    def test_slow_stop_does_not_delay_the_mic(self):  # KEYHUSH1FIX F1
        for mode, device in self.MODES:
            for seconds in (2.0, 6.0):
                for source in ("button", "ring", "hotkey"):
                    with self.subTest(mode=mode, seconds=seconds, source=source):
                        face = self.window(mode, device)
                        self.svc.stop_s = seconds
                        self.clock.t = pressed = 50.0
                        face.talkToggle(source)
                        self.assertEqual(self.opened, [(pressed, [])])  # at once, no command in front of it
                        self.assertEqual(face._player.state, speak_player.STOPPED)
                        self.assertEqual(self.sent(), [])  # still owed when the press returns
                        self.silenced(face)
                        self.assertIsNot(self.svc.stop_thread, threading.main_thread())
                        self.assertEqual((face.composer["state"], face.link), ("listening", "ok"))

    def test_slow_stop_does_not_defeat_the_debounce(self):  # KEYHUSH1FIX F2
        for mode, device in self.MODES:
            for seconds in (0.4, 2.0, 6.0):
                for slow in ("service", "player"):
                    with self.subTest(mode=mode, seconds=seconds, slow=slow):
                        face = self.review(mode, device)
                        if slow == "service":
                            self.svc.stop_s = seconds
                        else:  # even a slow local stop: the press is decided on its own time
                            stop = face._player.stop
                            face._player.stop = lambda: setattr(self.clock, "t", self.clock.t + seconds) or stop()
                        self.clock.t += 0.1
                        face.talkToggle("hotkey")
                        self.silenced(face)
                        self.assertNotIn("send_text", self.names())
                        self.assertEqual((face._d3.state, face._d3.ignored), ("review", 1))
                        self.assertEqual(face.composer["text"], "merhaba dünya")

    def test_slow_stop_does_not_lose_the_send(self):  # KEYHUSH1FIX F3
        for mode, device in self.MODES:
            for seconds in (2.0, 6.0):
                with self.subTest(mode=mode, seconds=seconds):
                    face = self.review(mode, device)
                    self.svc.stop_s = seconds
                    self.clock.t += 0.5
                    face.talkToggle("hotkey")
                    self.assertEqual(self.sent()[-1], "send_text")
                    self.silenced(face)
                    self.assertEqual((face.link, face.composer["text"]), ("ok", ""))

    def test_answer_to_the_owed_stop_changes_nothing(self):  # KEYHUSH1FIX F3: slow, refused, broken or raising
        for answer in (None, port.Refusal("busy"), "nonsense", OSError("down"), RuntimeError("down")):
            for act in ("button", "esc"):
                with self.subTest(answer=answer, act=act):
                    face = self.window()
                    self.svc.stop_s, self.svc.stop_answer = 6.0, answer
                    before = face.link, list(face.notices)
                    face.talkCancel() if act == "esc" else face.talkToggle(act)
                    self.assertEqual((face.link, list(face.notices)), before)
                    bar = face.composer
                    self.silenced(face)
                    self.assertEqual((face.link, list(face.notices), face.composer), (*before, bar))
                    self.pull(face)
                    self.silenced(face)  # and it is not repeated

    def test_new_speech_drops_the_owed_stop(self):  # KEYHUSH1FIX
        for act in ("button", "hotkey", "esc"):
            for queued in (False, True):  # True: the stop already waits for a busy worker
                with self.subTest(act=act, queued=queued):
                    pool, gate = QThreadPool.globalInstance(), threading.Event()
                    self.addCleanup(gate.set)
                    self.addCleanup(pool.setMaxThreadCount, pool.maxThreadCount())
                    face = self.window()
                    if queued:
                        pool.setMaxThreadCount(1)
                        pool.start(lambda: gate.wait(5))
                    face.talkCancel() if act == "esc" else face.talkToggle(act)
                    if queued:
                        APP.processEvents()
                    face.speakEntry("e2")
                    gate.set()
                    self.assertEqual(self.names(), ["speak_request"])

    def test_refused_new_speech_keeps_the_owed_stop(self):  # KEYHUSH1FIX: no speak_request went out
        face = self.window()
        face.talkCancel()
        face.speakEntry("nope")
        self.assertEqual(self.names(), ["speak_stop"])

    def test_owed_stop_goes_to_the_service_that_was_reading(self):  # KEYHUSH1FIX
        face = self.window()
        face.talkCancel()
        face._service = self.sb.Device(self.shared, "predator")
        self.settle()
        self.assertEqual([(d, c["name"]) for d, c in self.shared.sent], [("nitro", "speak_stop")])

    def test_press_without_a_link_stops_the_player_only(self):  # KEYHUSH1FIX: Sustur's own gates
        for link in ("connecting", "unreachable"):
            with self.subTest(link=link):
                face = self.window()
                face._link = link
                face.talkCancel()
                self.silenced(face, stops=0)

    def test_pieces_that_arrive_before_the_stop_left_stay_unplayed(self):  # KEYHUSH1FIX
        face = self.window()
        face.talkToggle("button")
        played = len(face.factory.calls)
        self.shared.speech["nitro"] = self.sb.speech(ready=3)
        self.pull(face)
        self.assertEqual((self.sent(), len(face.factory.calls)), ([], played))
        self.assertEqual(face._player.state, speak_player.STOPPED)

    def test_esc_while_reading_keeps_an_edited_draft_in_edit(self):  # KEYHUSH1FIX F4: Esc now reaches this state
        face = self.review()
        face.textEdited("merhaba dünyam")
        self.assertEqual(face._d3.state, "edit")
        face.talkCancel()
        self.silenced(face)
        self.assertEqual((face._d3.state, face.composer["text"]), ("edit", "merhaba dünyam"))


if __name__ == "__main__":
    unittest.main()
