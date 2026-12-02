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


def make(has_service=True):
    svc, mics = FakeService(), []

    def factory():
        mics.append(FakeMic())
        return mics[-1]
    face = FaceView(svc, Clock())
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
        self.assertFalse(face._dict_timer.isActive())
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


if __name__ == "__main__":
    unittest.main()
