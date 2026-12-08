"""FACEEXPORT1: export an answer (.md) or one table (.csv) from the local window through its save dialog.

Temp dirs and fakes only: no network, no live service, no model; data/, ~/.jarvis and the real talk/ are never opened."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QObject, QUrl  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402

from jarvis.face import port, shell, view  # noqa: E402
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each  # noqa: E402
from tests.test_face_view import Clock, row, vm  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])
ANSWER = "Önce.\n\n| ad | not |\n|---|---|\n| a,b | \"x\" |\n| ç | 2 |"
CSV = '\ufeffad,not\r\n"a,b","""x"""\r\n'


def face(answer=ANSWER):
    service = port.FakeService(views=(vm(row(1, text=answer), row(2, "Salih", "merhaba")),))
    return view.FaceView(service, Clock())


def table_index(f):
    return [i for i, b in enumerate(f.rows.rows[0]["blocks"]) if b.get("t") == "table"][0]


class ExportViewTests(unittest.TestCase):
    def setUp(self):
        self.face = face()
        self.writes = []
        self.face.setExporter(lambda path, text: self.writes.append((path, text)) or "kaydedildi")
        self.copied = []
        self.face.copyRequested.connect(self.copied.append)

    def test_text_is_the_shown_answer(self):
        self.assertEqual(ANSWER, self.face.export_text("1"))

    def test_table_is_rfc4180_csv_header_first_with_bom(self):
        out = self.face.export_table("1", table_index(self.face))
        self.assertTrue(out.startswith(CSV), out)
        self.assertTrue(out.endswith("ç,2\r\n"))
        self.assertEqual(3, out.count("\r\n"))

    def test_refusals_never_raise(self):
        idx = table_index(self.face)
        cases = (("9", idx, "unknown_entry"), (view.EARLIER_ID, 0, "not_table"), ("1", 0, "not_table"),
                 ("1", 99, "unknown_entry"), ("1", -1, "unknown_entry"), ("2", 0, "not_table"))
        for entry, block, reason in cases:
            with self.subTest(entry=entry, block=block):
                self.assertEqual(port.Refusal(reason), self.face.export_table(entry, block))
        self.assertIsInstance(self.face.export_text("9"), port.Refusal)
        self.assertIsInstance(self.face.export_text(view.EARLIER_ID), port.Refusal)

    def test_hostile_inputs_refuse(self):
        def check(value):
            self.assertIsInstance(self.face.export_table(value, 0), port.Refusal)
            self.assertIsInstance(self.face.export_table("1", value), (str, port.Refusal))
            self.assertIsInstance(self.face.export_text(value), (str, port.Refusal))
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS, check)
        self.face.setConnection("local", "")
        each(self, HOSTILE_TEXT, lambda value: self.assertIsInstance(self.face.exportSave("1", -1, value), str))
        self.assertEqual([], self.copied)

    def test_empty_table_refused(self):
        cached = self.face._cache["1"][1]
        cached["blocks"] = list(cached["blocks"]) + [{"t": "table", "head": [], "rows": []}]
        self.assertEqual(port.Refusal("empty_table"), self.face.export_table("1", len(cached["blocks"]) - 1))

    def test_local_save_writes_through_the_exporter(self):
        self.face.setConnection("local", "")
        self.assertTrue(self.face.exportAvailable)
        url = QUrl.fromLocalFile("C:/tmp/a.md").toString()
        self.assertEqual("kaydedildi", self.face.exportSave("1", -1, url))
        self.assertEqual("kaydedildi", self.face.exportSave("1", table_index(self.face), url))
        self.assertEqual(ANSWER, self.writes[0][1])
        self.assertTrue(self.writes[1][1].startswith(CSV))
        self.assertEqual(os.path.normcase(QUrl(url).toLocalFile()), os.path.normcase(self.writes[0][0]))
        self.assertEqual([], self.copied)

    def test_loopback_remote_allowed(self):
        for address in ("127.0.0.1", "::1"):
            with self.subTest(address=address):
                self.face.setConnection("remote", address)
                self.assertTrue(self.face.exportAvailable)
                self.assertEqual("kaydedildi", self.face.exportSave("1", -1, QUrl.fromLocalFile("C:/t/a.md").toString()))

    def test_remote_window_never_writes(self):
        for address in ("10.0.0.5", "192.168.1.2", "localhost", ""):
            with self.subTest(address=address):
                self.face.setConnection("remote", address)
                self.assertFalse(self.face.exportAvailable)
                url = QUrl.fromLocalFile("C:/t/a.md").toString()
                self.assertEqual("export_local_only", self.face.exportSave("1", -1, url))
                self.assertEqual(port.Refusal("export_local_only"), self.face.last_refusal)
        self.assertEqual([], self.writes)
        self.assertEqual([], self.copied)

    def test_non_file_urls_and_bad_entries_refused(self):
        self.face.setConnection("local", "")
        for url in ("https://x/a.md", "", "a.md", "ftp://h/a.md"):
            with self.subTest(url=url):
                self.assertEqual("export_not_local", self.face.exportSave("1", -1, url))
        good = QUrl.fromLocalFile("C:/t/a.csv").toString()
        self.assertEqual("not_table", self.face.exportSave("1", 0, good))
        self.assertEqual("unknown_entry", self.face.exportSave("9", 1, good))
        self.assertEqual([], self.writes)

    def test_writer_reason_and_missing_writer(self):
        self.face.setConnection("local", "")
        url = QUrl.fromLocalFile("C:/t/a.md").toString()
        self.face.setExporter(lambda path, text: "export_protected")
        self.assertEqual("export_protected", self.face.exportSave("1", -1, url))
        self.face.setExporter(lambda path, text: 1 / 0)
        self.assertEqual("internal", self.face.exportSave("1", -1, url))
        self.face.setExporter(None)
        self.assertEqual("export_unavailable", self.face.exportSave("1", -1, url))


class ExportFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name).resolve()
        self.root = self.dir / "repo"
        self.home = self.dir / "home"
        (self.root / "data").mkdir(parents=True)
        (self.home / ".jarvis").mkdir(parents=True)
        self.out = self.dir / "out"
        self.out.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def save(self, path, text="x"):
        return shell.export_file(str(path), text, root=self.root, home=self.home)

    def test_writes_and_overwrites_through_replace(self):
        target = self.out / "a.md"
        self.assertEqual("kaydedildi", self.save(target, "bir"))
        self.assertEqual("kaydedildi", self.save(target, "\ufeffiki,ç\r\n"))
        self.assertEqual("\ufeffiki,ç\r\n".encode("utf-8"), target.read_bytes())
        self.assertEqual(["a.md"], sorted(p.name for p in self.out.iterdir()))

    def test_bad_paths_refused(self):
        for path in ("\\\\server\\share\\a.md", "//server/share/a.md", "\\\\?\\C:\\x\\a.md", "a.md",
                     str(self.out / "CON.md"), str(self.out / "a.md") + ":s", str(self.out / "a\x00.md")):
            with self.subTest(path=path):
                self.assertEqual("export_bad_path", self.save(path))

    def test_protected_and_directories_refused(self):
        for path in (self.root / "a.md", self.root / "data" / "a.md", self.home / ".jarvis" / "a.md"):
            with self.subTest(path=path):
                self.assertEqual("export_protected", self.save(path))
                self.assertFalse(path.exists())
        self.assertEqual("export_not_a_file", self.save(self.out))
        self.assertEqual("export_not_a_file", self.save(self.out / "none" / "a.md"))

    def test_hostile_values_never_raise(self):
        def check(value):
            self.assertIsInstance(shell.export_file(value, "x", root=self.root, home=self.home), str)
            self.assertIsInstance(shell.export_file(str(self.out / "h.md"), value, root=self.root, home=self.home), str)
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS, check)

    def test_foreign_tmp_is_left_alone(self):
        target = self.out / "b.md"
        tmp = self.out / "b.md.export-tmp"
        tmp.write_text("başkasının", encoding="utf-8")
        self.assertEqual("export_busy", self.save(target))
        self.assertEqual("başkasının", tmp.read_text(encoding="utf-8"))
        self.assertFalse(target.exists())


class ExportWindowTests(unittest.TestCase):
    def test_dialog_created_not_opened_and_hidden_in_remote(self):
        engine = QQmlApplicationEngine()
        win, f = shell.build(engine, shell.sample_service(), lambda: 0.0, shell.MemoryStore(),
                             [(0, 0, 1920, 1040)], 1.0, sample=True)
        try:
            dialog = win.findChild(QObject, "exportDialog")
            self.assertIsNotNone(dialog)
            self.assertFalse(dialog.property("visible"))
            f.setConnection("remote", "10.0.0.5")
            self.assertFalse(f.exportAvailable)
            _APP.processEvents()
            for button in win.findChildren(QObject, "exportButton"):
                self.assertFalse(button.property("visible"))
            self.assertEqual([], win.findChildren(QObject, "exportTableButton"))
            self.assertFalse(dialog.property("visible"))
        finally:
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()


if __name__ == "__main__":
    unittest.main()
