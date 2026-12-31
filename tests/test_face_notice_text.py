"""V2NOTICETEXT1: the line under the window is a Turkish sentence, never a code; a remote window says why it cannot save.

Fakes and the offscreen window only: no network, no live service, no model; a writer or attacher here is a lambda,
so nothing is written and data/, ~/.jarvis and the real talk/ are never opened."""
import os
import re
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QMetaObject, QObject, QUrl  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from jarvis.face import shell, shot_attach, view  # noqa: E402
from tests import test_face_block_view_qml as block_view  # noqa: E402
from tests import test_face_export as export  # noqa: E402
from tests import test_face_view_attach as attach  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])
FAILED = "İşlem yapılamadı"
CODE = re.compile(r"[a-z0-9_]+")
SAVE_CODES = ("export_local_only", "export_not_local", "export_bad_kind", "export_unavailable", "export_write_failed",
              "export_busy", "export_bad_text", "export_bad_path", "export_protected", "export_not_a_file",
              "bad_entry", "unknown_entry", "not_table", "empty_table", "empty", "internal")
ATTACH_CODES = ("not_available", "unavailable", "busy", "file_not_local", "file_attach_failed", "upload_failed",
                "file_bad_path", "file_protected", "file_kind", "file_not_a_file", "file_linked", "file_too_big",
                "too_big", "file_empty", "file_read_failed", "internal")


def target(name):
    return QUrl.fromLocalFile(os.path.join(tempfile.gettempdir(), name)).toString()


def is_sentence(text):
    return type(text) is str and CODE.fullmatch(text) is None and text[:1].isupper() and len(text) <= 60


class NoticeTextTests(unittest.TestCase):
    def setUp(self):
        self.face = export.face()

    def test_neg_an_unknown_code_gets_the_general_sentence_never_itself(self):
        for code in ("export_new_reason", "file_new_reason", "failed", "encode_failed", "", " ", "KAYDEDILDI",
                     "kaydedildi ", "export_bad_kind\n", "<b>x</b>", "x" * 5000):
            with self.subTest(code=code[:30]):
                self.assertEqual(FAILED, self.face.noticeText(code))

    def test_neg_what_is_not_a_string_gets_the_general_sentence_and_never_raises(self):
        for code in (None, 5, 1.5, True, b"export_busy", [], ["export_busy"], {}, ("kaydedildi",), object()):
            with self.subTest(code=repr(code)[:30]):
                self.assertEqual(FAILED, view.FaceView.noticeText(self.face, code))

    def test_every_save_and_attach_code_has_its_own_sentence(self):
        for code in SAVE_CODES + ATTACH_CODES:
            with self.subTest(code=code):
                text = self.face.noticeText(code)
                self.assertTrue(is_sentence(text), text)
                self.assertNotEqual(FAILED, text)
                self.assertNotIn(code, text)

    def test_every_code_the_two_modules_return_is_in_the_table(self):
        found = set()
        for module in (shell, view):
            source = Path(module.__file__).read_text(encoding="utf-8")
            found.update(re.findall(r'return "((?:export|file)_[a-z_]+)"', source))
        reads = re.findall(r'return _READ_WORDS\.get\(data\.reason, "(file_[a-z_]+)"\)',   # PPSHELL2: the checked read's words
                           Path(shell.__file__).read_text(encoding="utf-8"))
        self.assertEqual(["file_read_failed"], reads)
        found.update(reads, shell._READ_WORDS.values())
        self.assertGreaterEqual(len(found), 11, found)
        for stem in ("bad_path", "protected"):                      # shell builds these two from its path check
            found.update(("export_" + stem, "file_" + stem))
        self.assertEqual(set(), found - set(view.FaceView._NOTICE_TEXTS))
        for text in view.FaceView._NOTICE_TEXTS.values():
            self.assertTrue(is_sentence(text), text)

    def test_what_is_already_a_sentence_is_shown_as_it_is(self):
        for text in ("kaydedildi", "eklendi", view.FaceView._EXCEL_FAILED):
            with self.subTest(text=text):
                self.assertEqual(text, self.face.noticeText(text))


class FailedSaveAndAttachTests(unittest.TestCase):
    """F5: the code a failed save or attach returns stays a code; what the window shows for it is in the table."""

    def test_neg_a_writer_that_fails_ends_in_a_sentence_of_the_table(self):
        def raises(path, text):
            raise OSError("disk")
        for name, writer, code in (("reason", lambda path, text: "export_write_failed", "export_write_failed"),
                                   ("busy", lambda path, text: "export_busy", "export_busy"),
                                   ("garbage", lambda path, text: 5, "export_write_failed"),
                                   ("raises", raises, "internal"),
                                   ("none", None, "export_unavailable")):
            with self.subTest(writer=name):
                face = export.face()
                face.setConnection("local", "")
                face.setExporter(writer)
                got = face.exportSave("1", export.table_index(face), target("v2noticetext1.csv"))
                self.assertEqual(code, got)                             # the slot's own return is unchanged
                self.assertIn(face.noticeText(got), view.FaceView._NOTICE_TEXTS.values())
                self.assertNotEqual(got, face.noticeText(got))

    def test_neg_a_save_refused_before_the_writer_ends_in_a_sentence_of_the_table(self):
        writes = []
        face = export.face()
        face.setExporter(lambda path, text: writes.append(path) or "kaydedildi")
        face.setConnection("remote", "10.0.0.5")
        index = export.table_index(face)
        codes = [face.exportSave("1", index, target("v2noticetext1.csv"))]
        face.setConnection("local", "")
        codes += [face.exportSave("1", index, "https://ornek.test/a.csv"), face.exportSave("404", index, target("a.csv")),
                  face.exportSave("1", 99, target("a.csv"))]
        self.assertEqual([], writes)
        for code in codes:
            with self.subTest(code=code):
                self.assertIn(code, view.FaceView._NOTICE_TEXTS)
                self.assertTrue(is_sentence(face.noticeText(code)))

    def test_neg_an_attacher_that_fails_ends_in_a_sentence_of_the_table(self):
        for name, result, code in (("reason", "file_too_big", "file_too_big"),
                                   ("upload", shot_attach.Refused("upload_failed").reason, "upload_failed"),
                                   ("garbage", 5, "file_attach_failed"),
                                   ("raises", OSError("disk"), "internal")):
            with self.subTest(attacher=name):
                face, _, _ = attach.file_face(attacher=attach.Attacher(result))
                got = face.attachFile(attach.URL)
                self.assertEqual(code, got)
                self.assertIn(face.noticeText(got), view.FaceView._NOTICE_TEXTS.values())
        face, _, _ = attach.file_face(mode="remote", address="192.168.1.20")
        self.assertEqual("Dosya ekleme şu an kullanılamıyor", face.noticeText(face.attachFile(attach.URL)))

    def test_a_good_save_and_attach_keep_their_word(self):
        face = export.face()
        face.setConnection("local", "")
        face.setExporter(lambda path, text: "kaydedildi")
        self.assertEqual("kaydedildi", face.noticeText(face.exportSave("1", -1, target("v2noticetext1.md"))))
        face, _, _ = attach.file_face()
        self.assertEqual("eklendi", face.noticeText(face.attachFile(attach.URL)))


class NoticeWindowTests(export.ExportWindowTests):
    """The real window: both dialogs put the sentence, not the code, under the window."""

    def accept(self, name, picked):
        dialog = self.win.findChild(QObject, name)
        dialog.setProperty("selectedFile", QUrl(picked))
        QMetaObject.invokeMethod(dialog, "accepted")
        QMetaObject.invokeMethod(dialog, "close")
        return self.win.property("notice")

    def test_neg_a_failed_save_shows_its_sentence(self):
        self.face.setConnection("local", "")
        for code, sentence in (("export_write_failed", "Dosya yazılamadı"),
                               ("export_busy", "Dosya başka bir programda açık; kapatıp yeniden dene"),
                               ("export_from_tomorrow", FAILED)):
            with self.subTest(code=code):
                self.face.setExporter(lambda path, text, code=code: code)
                QMetaObject.invokeMethod(self.shown("exportTableButton")[0], "activated")
                self.assertEqual(sentence, self.accept("exportDialog", target("v2noticetext1.csv")))

    def test_neg_a_failed_attach_shows_its_sentence(self):
        self.face.setConnection("local", "")
        self.face.setFileAttacher(lambda path, service: "file_too_big")
        self.assertEqual("not_available", self.face.attachFile(attach.URL))      # this service takes no upload
        self.assertEqual("Dosya ekleme şu an kullanılamıyor", self.accept("attachFileDialog", attach.URL))

    def test_both_dialogs_ask_the_view_for_the_sentence(self):
        qml = (Path(shell.__file__).parent / "qml" / "FaceWindow.qml").read_text(encoding="utf-8")
        direct = re.findall(r"win\.notice = face\.(?!noticeText\()\w+\(", qml)
        self.assertEqual([], [d for d in direct if re.search(r"exportSave|pictureSave|attachFile", d)])
        self.assertEqual(1, len(re.findall(r"win\.notice = face\.noticeText\(face\.attachFile\(", qml)))
        self.assertEqual(1, len(re.findall(r"win\.notice = face\.noticeText\(picture !== \"\" \? face\.pictureSave\(", qml)))
        self.assertEqual(1, qml.count(": face.exportSave(entryId, blockIndex, selectedFile.toString()))"))

    # the inherited FACEEXPORT1 tests run in their own module; here only the three above
    test_buttons_follow_local_and_remote_on_a_table_row = None
    test_buttons_and_dialog_handlers_reach_the_writer = None
    test_dialog_suffix_follows_the_filter = None


class RemoteMenuTests(block_view.WindowCase):
    """F10: on a window that reaches the service over the network the save entry is there, greyed, with the reason."""

    def entry(self):
        found = self.shown("blockMenuExport")
        self.assertEqual(1, len(found))
        return found[0]

    def test_neg_the_remote_menu_carries_a_disabled_entry_with_the_reason(self):
        self.face.setConnection("remote", "10.0.0.5")
        self.settle()
        self.assertFalse(self.face.exportAvailable)
        self.open_menu()
        entry = self.entry()
        self.assertIs(entry.property("enabled"), False)
        self.assertIn("yalnız ana PC'de", entry.property("text"))
        self.assertEqual([], self.shown("blockMenuPng") + self.shown("blockMenuJpg"))
        dialog = self.win.findChild(QObject, "exportDialog")
        self.click(self.at(entry))
        self.settle()
        self.assertTrue(self.menu.property("visible"))
        self.assertFalse(dialog.property("visible"))
        QMetaObject.invokeMethod(entry, "clicked")                  # even a click that got through opens no dialog
        self.settle()
        self.assertFalse(dialog.property("visible"))

    def test_neg_a_chart_gets_no_greyed_entry(self):
        self.face.setConnection("remote", "10.0.0.5")
        self.settle()
        self.open_menu(1)
        self.assertEqual([], self.shown("blockMenuExport"))

    def test_the_local_menu_entry_is_live_and_unchanged(self):
        self.face.setConnection("local", "")
        self.settle()
        self.open_menu()
        entry = self.entry()
        self.assertIs(entry.property("enabled"), True)
        self.assertEqual("Excel olarak indir", entry.property("text"))

    def test_two_setups_the_entry_follows_the_connection_under_an_open_menu(self):   # CK10
        self.face.setConnection("local", "")
        self.settle()
        self.open_menu()
        for mode, address, live in (("remote", "10.0.0.5", False), ("remote", "127.0.0.1", True),
                                    ("remote", "192.168.1.20", False), ("local", "", True)):
            with self.subTest(mode=mode, address=address):
                self.face.setConnection(mode, address)
                self.until(lambda: self.entry().property("enabled") is live)
                self.assertEqual("yalnız ana PC'de" in self.entry().property("text"), not live)
                self.assertTrue(self.menu.property("visible"))


if __name__ == "__main__":
    unittest.main()
