"""Window-only dictation controls, with the composer harness and an in-memory service."""

from unittest import mock

from tests import test_face_composer_qml as bar
from tests import test_face_view_dict as dictation
from tests.adversarial import HOSTILE_TEXT, each
from PySide6.QtCore import QPointF, Qt
from PySide6.QtTest import QTest


class DictationWindow(bar.Rig):
    def press(self, key):
        QTest.keyClick(self.win, key)
        bar._APP.processEvents()

    def review(self, refuse=0):
        svc = dictation.Fresh(refuse)
        face, _, _ = dictation.make(svc=svc)
        with mock.patch.object(bar, "FakeFace", return_value=face):
            self.open_bar()
        face.textEdited("önce")
        steps = []
        face.composerChanged.connect(lambda: steps.append(face.composer["dictStep"]))
        self.assertEqual(face.composer["dictStep"], "idle")
        face.talkToggle("button")
        self.assertEqual(steps[-1], "recording")
        face.talkToggle("button")
        self.assertEqual(steps[-1], "transcribing")
        dictation.land(face, svc)
        self.assertEqual(steps[-1], "review")
        self.assertTrue(self.item("dictKeyHint").isVisible())
        self.assertEqual(dictation.texts(svc), [])
        steps.clear()
        return svc, steps

    def test_closed_steps_and_fallback(self):
        face, _, _ = dictation.make()

        def check(value):
            face._d3.state = value
            self.assertEqual(face.composer["dictStep"], "idle")

        each(self, HOSTILE_TEXT + (None, [], {}, "listening", "Review", "review "), check)
        face._d3.state = "review"
        with mock.patch.object(face, "_clock", side_effect=ValueError):
            self.assertEqual(face.composer["dictStep"], "idle")
            self.assertEqual(face.composer["sendReason"], "internal")

    def test_caret_hides_hint_and_edit_keys_stay_local(self):
        svc, steps = self.review()
        edit = self.item("composerText")
        edit.forceActiveFocus()
        end = edit.property("cursorPosition")
        self.face.composerCursor(end, end)
        self.assertEqual(steps, [])
        edit.setProperty("cursorPosition", 0)
        self.assertEqual(steps, ["edit"])
        self.assertFalse(self.item("dictKeyHint").isVisible())
        self.assertFalse(self.item("cancelTalk").isVisible())
        before = edit.property("text")
        self.press(Qt.Key_Escape)
        self.press(Qt.Key_Delete)
        self.assertEqual(edit.property("text"), before[1:])
        self.assertEqual(self.face.composer["dictStep"], "edit")
        self.assertEqual(dictation.texts(svc), [])
        self.press(Qt.Key_Return)
        self.assertEqual(dictation.texts(svc), [before[1:]])
        self.assertEqual(steps[-1], "idle")

    def test_send_hides_hint_only_on_success(self):
        svc, steps = self.review(refuse=1)
        shown = self.face.composer["text"]
        self.assertIsNotNone(self.face.send())
        self.assertTrue(self.item("dictKeyHint").isVisible())
        self.assertEqual(steps, [])
        self.click("sendButton")
        self.assertEqual(dictation.texts(svc), [shown, shown])  # one refusal, then the retry
        self.assertEqual(steps.count("idle"), 1)
        self.assertEqual(steps[-1], "idle")
        self.assertFalse(self.item("dictKeyHint").isVisible())

    def test_esc_restores_review_and_hides_hint(self):
        svc, steps = self.review()
        self.assertNotEqual(self.item("composerText").property("text"), "önce")
        self.press(Qt.Key_Escape)
        self.assertEqual(steps, ["idle"])
        self.assertFalse(self.item("dictKeyHint").isVisible())
        self.assertEqual(self.item("composerText").property("text"), "önce")
        self.assertEqual(dictation.texts(svc), [])

    def test_unchanged_text_still_publishes_cancel_or_edit_once(self):
        for action in ("cancel", "edit"):
            with self.subTest(action=action):
                face, svc, _ = dictation.make()
                face.textEdited("aynı")
                face.composerCursor(0, 4)
                face.talkToggle("button")
                face.talkToggle("button")
                dictation.done(face, svc, "aynı")
                self.assertEqual(face.composer["text"], "aynı")
                self.assertEqual(face.composer["dictStep"], "review")
                steps = []
                face.composerChanged.connect(lambda: steps.append(face.composer["dictStep"]))
                for _ in range(2):
                    if action == "cancel":
                        face.talkCancel()
                    else:
                        face.textEdited("aynı")
                    face.refresh()
                self.assertEqual(steps, ["idle" if action == "cancel" else "edit"])

    def test_cancel_races_late_transcript(self):
        for mode in ("local", "remote"):
            with self.subTest(mode=mode):
                face, svc, _ = dictation.make()
                face.setConnection(mode, "")
                face.textEdited("önce")
                face.talkToggle("button")
                face.talkToggle("button")
                self.assertEqual(face.composer["dictStep"], "transcribing")
                face.talkCancel()
                dictation.done(face, svc, "geç")
                self.assertEqual((face.composer["dictStep"], face.composer["text"]), ("idle", "önce"))
                self.assertEqual(dictation.texts(svc), [])

    def test_window_esc_and_review_controls(self):
        code = bar._view("Composer.qml")
        self.assertNotRegex(code, r"\bTimer\b")
        self.assertRegex(code, r"\bShortcut\s*\{[^{}]*\bcontext\s*:\s*Qt\.WindowShortcut\b")
        self.assertRegex(code, r"\bShortcut\s*\{[^{}]*\bautoRepeat\s*:\s*false\b")
        for variant in bar.WIDTHS:
            self.open_bar(variant)
            for step, phase in (("idle", "typing"), ("recording", "listening"),
                                ("transcribing", "transcribing"), ("review", "typing"), ("edit", "typing")):
                with self.subTest(variant=variant, step=step):
                    self.set(composer=bar.make_composer(phase, "taslak", phase == "typing", dictStep=step))
                    edit = self.item("composerText")
                    edit.forceActiveFocus()
                    self.assertEqual(edit.hasActiveFocus(), phase == "typing")
                    self.assertEqual(self.item("dictKeyHint").isVisible(), step == "review")
                    active = step in ("recording", "transcribing", "review")
                    self.assertEqual(self.item("cancelTalk").isVisible(), active)
                    self.face.calls.clear()
                    self.press(Qt.Key_Escape)
                    self.assertEqual(self.face.calls, [("talkCancel",)] if active else [])
                    if step == "review":
                        self.assertEqual(self.item("cancelTalk").property("label"), "Vazgeç")
                        self.click("cancelTalk")
                        self.assertEqual(self.face.calls, [("talkCancel",)] * 2)
            self.close_all()

    def geometry(self):
        result = {}
        for name in ("composerText", "sendButton", "talkButton"):
            item = self.item(name)
            self.assertTrue(item.isVisible())
            point = item.mapToScene(QPointF())
            result[name] = (point.x(), point.y(), item.width(), item.height())
        return result

    def test_passive_hint_preserves_geometry(self):
        review = bar.make_composer("typing", "taslak", True, dictStep="review")
        for variant, width in bar.WIDTHS.items():
            with self.subTest(variant=variant):
                self.open_bar(variant, composer=review)
                rows = self.check_frame(width, review)
                hint = self.item("dictKeyHint")
                self.assertTrue(hint.isVisible())
                self.assertEqual(self.texts(rows, "dictKeyHint"), ["Delete: gönder · Esc: vazgeç"])
                self.assertEqual(hint.childItems(), [])
                self.assertFalse(any(row.get("on") == "dictKeyHint" for row in rows))
                self.assertLessEqual(hint.x() + hint.width(), width)
                self.assertLess(hint.mapToScene(QPointF(0, hint.height())).y(),
                                self.item("composerBody").mapToScene(QPointF()).y())
                shown = self.geometry()
                height = self.item("composer").height()
                hint.setVisible(False)
                self.set()  # let the bottom-anchored column lay out again with the same controls
                self.assertLess(self.item("composer").height(), height)
                self.assertEqual(self.geometry(), shown)
                self.close_all()
