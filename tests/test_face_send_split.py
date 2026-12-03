"""FACESENDSPLIT1B (K21): a draft over 4000 characters goes out in parts, one Gönder per part.

Real FaceView, fake service, Composer.qml offscreen; any QML warning fails.
"""

import re
import unittest

from PySide6.QtCore import QObject

from jarvis.face import draft_split, port
from tests.test_face_composer_qml import QML, _view
from tests.test_face_view_dict import APP, FakeService, composer_view, make, spin

NOTE = "Uzun metin · {} parça · Gönder ilk parçayı yollar"


def draft(n):
    """n characters of sentences: boundaries to cut at, nothing blank."""
    text, i = "", 0
    while len(text) < n:
        text += f"Cümle {i} burada biter. "
        i += 1
    return text[:n - 1] + "x"


def sent_texts(svc):
    return [d["text"] for d in svc.sent if d.get("name") == "send_text"]


class FailOn(FakeService):
    def __init__(self, at):
        super().__init__()
        self.at = at

    def send(self, d):
        if d.get("name") == "send_text" and len(sent_texts(self)) + 1 == self.at:
            self.sent.append(dict(d, refused=True))
            return port.Refusal("busy")
        return super().send(d)


class SplitView(unittest.TestCase):
    def test_up_to_4000_unchanged(self):  # acceptance 1
        face, svc, _ = make()
        text = draft(4000)
        face.textEdited(text)
        m = face.composer
        self.assertEqual((m["canSend"], m["sendReason"], m["splitNote"]), (True, "", ""))
        self.assertIsNone(face.send())
        self.assertEqual(sent_texts(svc), [text])
        self.assertEqual(face.composer["text"], "")
        self.assertNotIn("caret", face.composer)

    def test_over_4000_counter_and_can_send(self):  # acceptance 2
        face, _, _ = make()
        for n in (4001, 9500, 12000):
            text = draft(n)
            face.textEdited(text)
            m = face.composer
            self.assertEqual((m["canSend"], m["sendReason"]), (True, ""), n)
            self.assertEqual(m["splitNote"], NOTE.format(draft_split.split_head(text).parts), n)

    def test_9500_needs_exactly_parts_presses_and_rejoins(self):  # acceptance 3-4, negative 1
        face, svc, _ = make()
        text = draft(9500)
        parts = draft_split.split_head(text).parts
        self.assertGreaterEqual(parts, 3)
        face.textEdited(text)
        changes = []
        face.composerChanged.connect(lambda: changes.append(1))
        for press in range(parts):
            left = face.composer["text"]
            changes.clear()
            self.assertIsNone(face.send())
            self.assertEqual(len(changes), 1, press)  # text=rest and caret in one composerChanged
            self.assertEqual(len(sent_texts(svc)), press + 1)  # one part per press, never the rest
            self.assertEqual(sent_texts(svc)[-1], draft_split.split_head(left).head)
            self.assertEqual(face.composer["text"], draft_split.split_head(left).rest)
            self.assertEqual(face.composer["caret"], 0)
        self.assertEqual(face.composer["text"], "")
        heads, pos = sent_texts(svc), 0
        self.assertTrue(all(len(h) <= 4000 for h in heads))
        for h in heads:
            self.assertEqual(text[pos:pos + len(h)], h)
            pos += len(h)
            while pos < len(text) and text[pos].isspace():
                pos += 1
        self.assertEqual(pos, len(text))
        face.send()  # empty now: nothing more goes out
        self.assertEqual(len(sent_texts(svc)), parts)

    def test_failure_on_second_part_keeps_the_rest(self):  # acceptance 3, negative 2
        svc = FailOn(2)
        face, _, _ = make(svc=svc)
        face.textEdited(draft(9500))
        self.assertIsNone(face.send())
        left = face.composer["text"]
        refused = face.send()
        self.assertEqual(refused, port.Refusal("busy"))
        self.assertEqual(face.last_refusal, port.Refusal("busy"))
        self.assertEqual(face.composer["text"], left)  # parts 2..N stay
        self.assertTrue(face.composer["canSend"])

    def test_whitespace_only_over_4000_is_like_empty(self):  # negative 3
        face, svc, _ = make()
        face.textEdited(" \n\t" * 2000)
        m = face.composer
        self.assertEqual((m["canSend"], m["sendReason"], m["splitNote"]), (False, "nothing_to_send", ""))
        self.assertEqual(face.send(), port.Refusal("nothing_to_send"))
        self.assertEqual(sent_texts(svc), [])

    def test_dictation_busy_still_blocks(self):  # acceptance 2
        face, svc, _ = make()
        face.textEdited(draft(5000))
        face.talkToggle("button")
        self.assertFalse(face.composer["canSend"])
        self.assertIsNotNone(face.send())
        self.assertEqual(sent_texts(svc), [])
        face.talkCancel()


class SplitQml(unittest.TestCase):
    def test_zero_warnings_counter_colour_and_send(self):  # acceptance 2, 5; negative 4
        seen = []

        class Watch(FakeService):
            def send(self, d):  # sending: the view repaints mid-send
                APP.processEvents()
                seen.append(counter.property("text"))
                return super().send(d)
        face, svc, _ = make(svc=Watch())
        v, warnings = composer_view(face)
        root = v.rootObject()
        counter = root.findChild(QObject, "splitCounter")
        button = root.findChild(QObject, "sendButton")
        tokens = face.tokens
        for n in (0, 3999, 4000, 4001, 12000):
            face.textEdited(draft(n) if n else "")
            APP.processEvents()
            long = n > 4000
            self.assertEqual(counter.property("visible"), long, n)
            self.assertEqual(counter.property("text"),
                             NOTE.format(draft_split.split_head(draft(n)).parts) if long else "", n)
            self.assertEqual(button.property("live"), n > 0, n)
        colour = counter.property("color").name().lower()
        self.assertEqual(colour, tokens["color_text3"].lower())
        self.assertNotIn(colour, {str(tokens[k]).lower() for k in tokens if "accent" in k or "needs" in k})
        self.assertIsNone(face.send())  # sending
        APP.processEvents()
        self.assertEqual(len(seen), 1)
        face.textEdited(draft(12000))
        svc.send = lambda d: port.Refusal("busy")  # error
        face.send()
        APP.processEvents()
        self.assertEqual(face.composer["text"], draft(12000))
        self.assertEqual(warnings, [])
        v.deleteLater()

    def test_dictation_after_a_split_send_lands_at_0_and_keeps_the_rest(self):  # FIX F1: stale caret/selection
        from PySide6.QtCore import QMetaObject, Qt
        from PySide6.QtTest import QTest
        cases = (("select_all", "", None), ("caret_100", "", 100), ("emoji_select_all", "\U0001F600 ", None))
        for name, lead, at in cases:
            with self.subTest(name):
                face, svc, _ = make()
                v, warnings = composer_view(face)
                try:
                    v.show()
                    edit = v.rootObject().findChild(QObject, "composerText")
                    edit.setProperty("text", lead + draft(9500))
                    APP.processEvents()
                    if at is None:
                        QMetaObject.invokeMethod(edit, "selectAll")
                    else:
                        edit.setProperty("cursorPosition", at)
                    APP.processEvents()
                    self.assertNotEqual(face._cursor, (0, 0))
                    edit.forceActiveFocus()
                    QTest.keyClick(v, Qt.Key.Key_Return)
                    APP.processEvents()
                    rest = face.composer["text"]
                    self.assertEqual(len(sent_texts(svc)), 1)
                    self.assertGreater(len(rest), 4000)
                    self.assertEqual((edit.property("text"), edit.property("cursorPosition")), (rest, 0))
                    self.assertEqual(face._cursor, (0, 0))
                    face.talkToggle("button")
                    face.talkToggle("button")
                    svc.transcripts = (port.Transcript("b1", "done", "DIKTE"),)
                    self.assertTrue(spin(lambda: "DIKTE" in face.composer["text"]), face.composer)
                    APP.processEvents()
                    full = face.composer["text"]
                    self.assertEqual(full.index("DIKTE"), 0)
                    self.assertTrue(full.endswith(rest), full[:80])
                    self.assertLessEqual(len(full) - len(rest), len("DIKTE") + 1)  # at most one joining space
                    self.assertEqual(edit.property("text"), full)
                    self.assertEqual(len(sent_texts(svc)), 1)  # dictation never sends
                    self.assertEqual(warnings, [])
                finally:
                    v.close()
                    v.deleteLater()

    def test_refused_split_send_keeps_the_user_caret(self):  # FIX F1, negative: only success resets
        face, svc, _ = make(svc=FailOn(1))
        text = draft(9500)
        face.textEdited(text)
        face.composerCursor(100, 100)
        self.assertEqual(face.send(), port.Refusal("busy"))
        self.assertEqual((face.composer["text"], face._cursor), (text, (100, 100)))
        face._cursor = None  # model-only: no QML report yet
        svc.send = FakeService.send.__get__(svc)
        self.assertIsNone(face.send())
        self.assertEqual(face._cursor, (0, 0))

    def test_no_timer_no_auto_send(self):  # negative 5
        code = _view("Composer.qml")
        self.assertNotRegex(code, r"\bTimer\b")
        self.assertEqual(len(re.findall(r"face\.send\(", code)), 1)  # only the Enter key handler
        self.assertIn("splitNote", (QML / "Composer.qml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
