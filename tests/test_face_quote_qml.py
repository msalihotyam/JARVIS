"""QUOTESEL2: quote selected message text into the window's draft."""

import re
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPointF, Property, Qt, QUrl
from PySide6.QtQml import QQmlComponent
from PySide6.QtTest import QTest

from jarvis.face import composer, view
from tests import test_face_reading_qml as reading
from tests import test_face_view as faces
from tests.adversarial import HOSTILE_TEXT, each
from tests.test_face_reading_qml import COMPOSER, Face, jarvis, para, pump, salih


def texts(blocks):
    return [(b["t"], "".join(s["s"] for s in b["spans"])) for b in blocks]


class QuoteBlocksTests(unittest.TestCase):
    def test_leading_quote_becomes_a_note_then_the_draft(self):
        got = view.blocks_of("salih", "> bir\n> iki\n\nsoru?")
        self.assertEqual(texts(got), [("note", "bir\niki"), ("p", "soru?")])
        self.assertEqual(got[0]["text"], "")

    def test_quote_only_and_label_text_stay_as_written(self):
        self.assertEqual(texts(view.blocks_of("salih", "> [!WARNING] x")), [("note", "[!WARNING] x")])

    def test_no_leading_quote_is_unchanged(self):
        for text in ("merhaba", "a\n> b", ">b", " > b", ""):
            with self.subTest(text=text):
                self.assertEqual(texts(view.blocks_of("salih", text)), [("p", text)])

    def test_hostile_text_never_raises(self):
        each(self, HOSTILE_TEXT, lambda value: self.assertIsInstance(view.blocks_of("salih", value), list))
        each(self, HOSTILE_TEXT, lambda value: self.assertIsInstance(view.blocks_of("salih", "> " + str(value)), list))


class QuoteButtonSourceTests(unittest.TestCase):
    def test_quote_max_matches_composer(self):
        source = reading.source("ReadingView.qml")
        self.assertEqual(int(re.search(r"quoteMax: (\d+)", source).group(1)), composer.MAX_SEND_CHARS)

    def test_only_reading_view_owns_the_button(self):
        self.assertEqual(reading.source("ReadingView.qml").count('objectName: "quoteButton"'), 1)
        self.assertNotIn("quoteButton", reading.source("Blocks.qml"))


class DraftFace(Face):
    def __init__(self, rows, talk, **fields):
        super().__init__(rows, talk)
        self.fields = dict(COMPOSER, **fields)

    composer = Property("QVariantMap", lambda self: self.fields, constant=True)


def window_face(mode, service, draft):
    face = view.FaceView(service, faces.Clock())
    face.setConnection(mode, "10.0.0.2" if mode == "remote" else "")
    face.textEdited(draft)
    return face


class QuoteButtonQmlTests(unittest.TestCase):
    # Borrow the offscreen harness without collecting its entire TestCase twice.
    setUp = reading.ReadingViewTests.setUp
    tearDown = reading.ReadingViewTests.tearDown
    load = reading.ReadingViewTests.load
    _close = reading.ReadingViewTests._close
    at = reading.ReadingViewTests.at
    items = reading.ReadingViewTests.items
    one = reading.ReadingViewTests.one
    js = reading.ReadingViewTests.js
    click = reading.ReadingViewTests.click

    def select(self, edit, end=7):
        self.js(edit, f"forceActiveFocus(), select(0, {end})")
        self.assertTrue(edit.property("selectedText"))

    def message(self, text="Merhaba dünya", draft="taslak", **fields):
        self.load([jarvis("j", [para(text)])], face=lambda *args: DraftFace(*args, text=draft, **fields))
        edit = self.one("runText")
        self.select(edit, edit.property("length"))
        return edit

    def test_press_on_quote_button_reaches_overlay(self):
        edit = self.message("Merhaba dünya\nikinci satır\nüçüncü satır da burada")
        self.select(edit)
        button = self.one("quoteButton")
        self.assertEqual(button.property("accessibleName"), "Alıntıla")
        self.assertGreaterEqual(min(button.width(), button.height()), reading.HIT)
        self.assertEqual(button.parentItem().parentItem(), self.root)

        # Put a competing hit target inside the message at precisely the same scene point.
        component = QQmlComponent(self.view.engine())
        component.setData(b"import QtQuick\nMouseArea { z: 100; property int hits: 0; onPressed: hits++ }", QUrl())
        control = component.create()
        self.assertIsNotNone(control, component.errorString())
        blocks = self.one("answerBlocks")
        control.setParentItem(blocks)
        control.setSize(button.size())
        control.setPosition(button.mapToItem(blocks, QPointF()))
        self.assertEqual(self.at(control), self.at(button))
        self.assertEqual(edit.property("selectedText"), "Merhaba")
        self.click(button)
        self.assertEqual(control.property("hits"), 0)
        self.assertEqual(self.face.calls, [("textEdited", "> Merhaba\n\ntaslak")])

    def test_selection_kept_until_press_then_hidden_after_deselect(self):
        edit = self.message("Merhaba")
        button = self.one("quoteButton")
        point = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()
        QTest.mousePress(self.view, Qt.LeftButton, Qt.NoModifier, point)
        self.assertEqual(edit.property("selectedText"), "Merhaba")
        self.assertEqual(self.face.calls, [])
        QTest.mouseRelease(self.view, Qt.LeftButton, Qt.NoModifier, point)
        self.assertEqual(edit.property("selectedText"), "")
        self.assertEqual(self.items("quoteButton"), [])

    def test_no_button_without_selection(self):
        self.load([salih("s", "Merhaba")])
        edit = self.one("runText")
        edit.forceActiveFocus()
        self.assertEqual(self.items("quoteButton"), [])
        self.select(edit)
        self.one("quoteButton")
        self.js(edit, "deselect()")
        self.assertEqual(self.items("quoteButton"), [])

    def test_over_limit_keeps_whole_lines_only(self):
        draft = "x" * 3990
        self.message("a\nbb\nüçüncü", draft)
        self.click(self.one("quoteButton"))
        self.assertEqual(self.face.calls, [("textEdited", "> a\n> bb\n\n" + draft)])
        self.assertEqual(len(self.face.calls[0][1]), composer.MAX_SEND_CHARS)
        self._close()
        full = "x" * composer.MAX_SEND_CHARS
        self.message("a\nb", full)
        self.click(self.one("quoteButton"))
        self.assertEqual(self.face.calls, [])
        self.assertEqual(self.face.composer["text"], full)

    def test_first_line_longer_than_room_is_dropped(self):
        draft = "x" * 3990
        edit = self.message("Merhaba", draft)
        self.click(self.one("quoteButton"))
        self.assertEqual(self.face.calls, [])
        self.assertEqual(edit.property("selectedText"), "Merhaba")
        self._close()
        self.message("Merhaba\niki", draft)
        self.click(self.one("quoteButton"))
        self.assertEqual(self.face.calls, [("textEdited", "> iki\n\n" + draft)])

    def test_line_that_does_not_fit_ends_the_quote(self):
        draft = "x" * 3990                      # room 8: "> a" fits, then 4 left
        cases = [
            ("a\nimportant qualification\nb", "> a"),
            ("a\nccc\nb\nc\nd", "> a"),
            ("a\r\nlong line\r\nb", "> a"),
            ("a\u2028long line\u2028b", "> a"),
            ("a\n😀😀😀\nb", "> a"),
            ("a\nlong line\n\nb", "> a"),
            ("long line\nlong line\na\nlong line\nb", "> a"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.message(text, draft)
                self.click(self.one("quoteButton"))
                self.assertEqual(self.face.calls, [("textEdited", expected + "\n\n" + draft)])
                self._close()

    def test_blank_lines_never_start_or_end_the_quote(self):
        for text, draft, expected in [
            ("\nb", "x" * 3996, None),                       # room 2: only the blank line fits
            ("\nlong line\nb", "x" * 3990, "> b"),           # D1: leading blank and over-long lines dropped
            ("   ", "taslak", None),
            ("\n \na\n\nb\n\n", "taslak", "> a\n> \n> b"),   # inner blank line kept
            ("a\n\nlong line", "x" * 3990, "> a"),
        ]:
            with self.subTest(text=text):
                edit = self.message(text, draft)
                self.click(self.one("quoteButton"))
                if expected is None:
                    self.assertEqual(self.face.calls, [])
                    self.assertEqual(edit.property("selectedText"), text)
                else:
                    self.assertEqual(self.face.calls, [("textEdited", expected + "\n\n" + draft)])
                self._close()

    def test_surrogate_pair_on_boundary_never_split(self):
        for remaining, expected in [(9, "> a"), (10, "> a\n> 😀")]:
            with self.subTest(remaining=remaining):
                draft = "x" * (composer.MAX_SEND_CHARS - remaining)
                self.message("a\n😀", draft)
                self.click(self.one("quoteButton"))
                self.assertEqual(self.face.calls, [("textEdited", expected + "\n\n" + draft)])
                self.face.calls[0][1].encode("utf-8")
                self._close()

    def test_button_follows_scroll_and_hides_off_list(self):
        self.load([jarvis("j", [para("Merhaba\n" * 80)])])
        edit = self.one("runText")
        self.flick.setProperty("contentY", 0)
        self.select(edit, 8 * 12 + 7)
        button = self.one("quoteButton")
        before = button.y()
        self.flick.setProperty("contentY", 60)
        self.assertAlmostEqual(button.y(), before - 60)
        self.view.resize(800, 700)
        pump()
        end = self.js(edit, "positionToRectangle(selectionEnd)")
        self.assertAlmostEqual(button.x(), edit.mapToScene(end.topLeft()).x())
        self.flick.setProperty("contentY", 500)
        self.assertEqual(self.items("quoteButton"), [])
        self.flick.setProperty("contentY", 0)
        self.assertAlmostEqual(self.one("quoteButton").y(), before)

    def test_selecting_another_message_deselects_previous(self):
        self.load([jarvis("j", [para("Merhaba")]), salih("s", "Selam")])
        first, second = self.items("runText")
        self.select(first)
        self.select(second, 5)
        self.assertEqual(first.property("selectedText"), "")
        self.click(self.one("quoteButton"))
        self.assertEqual(self.face.calls, [("textEdited", "> Selam\n\n")])

    def test_focus_to_composer_hides_button(self):
        self.load_window("local")
        edit = self.one("runText")
        component = QQmlComponent(self.view.engine(), QUrl.fromLocalFile(str(reading.QML / "Composer.qml")))
        bar = component.create(self.view.rootContext())
        self.assertIsNotNone(bar, component.errorString())
        bar.setWidth(self.root.width())
        bar.setParentItem(self.view.contentItem())
        self.one("quoteButton")
        self.one("composerText", under=bar).forceActiveFocus()
        self.assertEqual(self.items("quoteButton"), [])
        self.assertEqual(edit.property("selectedText"), "")

    def test_dictation_in_flight_hides_button(self):
        for fields in ({"state": "listening"}, {"state": "transcribing"},
                       {"dictStep": "recording"}, {"dictStep": "transcribing"}):
            with self.subTest(fields=fields):
                self.message("Merhaba", **fields)
                self.assertEqual(self.items("quoteButton"), [])
                self.js(self.root, "quote()")   # the guard inside quote(), not only the hidden button
                self.assertEqual(self.face.calls, [])
                self._close()

    def load_window(self, mode):
        service = faces.Script(lambda: faces.vm(faces.row(1, text="Merhaba dünya")))
        self.load(face=lambda *_: window_face(mode, service, "taslak"))
        self.select(self.one("runText"))
        return service

    def test_remote_mode_quote_sends_no_command(self):
        service = self.load_window("remote")
        with patch.object(composer, "step", wraps=composer.step) as step:
            self.click(self.one("quoteButton"))
        self.assertEqual([call.args[1].name for call in step.call_args_list], ["text_edited"])
        self.assertEqual(self.face.composer["text"], "> Merhaba\n\ntaslak")
        self.assertEqual(service.sent, [])

    def test_local_press_racing_remote_edit_keeps_drafts_separate(self):
        service = self.load_window("local")
        remote = window_face("remote", service, "ilk")
        button = self.one("quoteButton")
        point = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()
        QTest.mousePress(self.view, Qt.LeftButton, Qt.NoModifier, point)
        remote.textEdited("ikinci")
        QTest.mouseRelease(self.view, Qt.LeftButton, Qt.NoModifier, point)
        self.assertEqual(self.face.composer["text"], "> Merhaba\n\ntaslak")
        self.assertEqual(remote.composer["text"], "ikinci")
        self.assertEqual(service.sent, [])
