"""FACEEXPORT1: export an answer (.md) or one table (.csv) from the local window through its save dialog.

Temp dirs and fakes only: no network, no live service, no model; data/, ~/.jarvis and the real talk/ are never opened."""
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QObject, QUrl  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication, QImage  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis import table_xlsx  # noqa: E402
from jarvis.face import port, shell, shot_attach, view  # noqa: E402
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each  # noqa: E402
from tests.helpers import wait_until  # noqa: E402
from tests.test_chart_fence import body, fence  # noqa: E402
from tests.test_face_view import Clock, row, vm  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])
ANSWER = "Önce.\n\n| ad | not |\n|---|---|\n| a,b | \"x\" |\n| ç | 2 |"
CSV = '\ufeff"ad","not"\r\n"a,b","""x"""\r\n'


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
        self.assertTrue(out.endswith('"ç","2"\r\n'))
        self.assertEqual(3, out.count("\r\n"))

    def test_formula_cells_are_neutralised_numbers_kept(self):
        # FACEEXPORT1FIX CDX F1: a spreadsheet never runs a cell (or header) as a formula
        answer = ("x\n\n| =h | b |\n|---|---|\n| =1+1 | @SUM(A1) |\n| +cmd | -2+3 |\n|   =x | ＝1 |\n"
                  "| -5 | +3,2 |\n| -1.000,50 | -5% |\n| a=b | 7 |\n| x;=1+1 | 8 |")
        f = face(answer)
        out = f.export_table("1", table_index(f))
        lines = out[1:].split("\r\n")
        self.assertEqual(['"\'=h","b"', '"\'=1+1","\'@SUM(A1)"', '"\'+cmd","\'-2+3"', '"\'=x","\'＝1"',
                          '"-5","+3,2"', '"-1.000,50","-5%"', '"a=b","7"', '"x;\'=1+1","8"', ""], lines)
        for cell, safe in (("\t=1", "\t'=1"), ("\r=1", "\r'=1"), ("  =x", "'  =x"), ("-", "'-"), ("", ""),
                           ("12", "12"), ("+1", "+1"), ("1;-2", "1;'-2"), ("-1,5", "-1,5"), ('y; "=1', 'y;\' "=1')):
            with self.subTest(cell=cell):
                self.assertEqual(safe, view._csv_safe(cell))

    def test_semicolon_reader_never_gets_a_live_formula_in_any_column(self):
        # FACEEXPORT1FIX3 CDX F1: Excel with a ";" list separator splits "," CSV cells, also from the second column on
        import csv
        import io
        payloads = ("y;=1+1;z", "y; =1", 'y;"=1', "y;'=1", "a,=1", "a\t=1", "y;＝1", "y;@x", "y;\n-1+1", "y;-2+3")
        answer = "x\n\n| a | b |\n|---|---|\n" + "".join(f"| k | {p.replace(chr(10), ' ')} |\n" for p in payloads)
        f = face(answer)
        out = f.export_table("1", table_index(f))
        cells = [view._csv_safe(p) for p in payloads]
        for delimiter in (";", ",", "\t"):
            pair = '"' + '","'.join(view._csv_safe(c) for c in ("x;-1,1+SUM(1)&", ";z")) + '"'   # probe H1: two cells
            for text in (out[1:], "\r\n".join('"k","' + c.replace('"', '""') + '"' for c in cells), pair):
                for field in (fl for line in csv.reader(io.StringIO(text), delimiter=delimiter) for fl in line):
                    with self.subTest(delimiter=delimiter, field=field):
                        self.assertNotIn(field.lstrip(" \t\r\n\"")[:1], view._FORMULA)
        self.assertIn('"k","y;\'=1+1;z"', out)
        self.assertIn('"k","y;\'-2+3"', out)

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
        table = QUrl.fromLocalFile("C:/tmp/a.csv").toString()   # TABLEXLSX2FIX: was a.md, a name no table gets now
        self.assertEqual("kaydedildi", self.face.exportSave("1", table_index(self.face), table))
        self.assertEqual(ANSWER, self.writes[0][1])
        self.assertTrue(self.writes[1][1].startswith(CSV))
        self.assertEqual(os.path.normcase(QUrl(url).toLocalFile()), os.path.normcase(self.writes[0][0]))
        self.assertEqual(os.path.normcase(QUrl(table).toLocalFile()), os.path.normcase(self.writes[1][0]))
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
        for block in (-1.0, float(table_index(self.face)), True, None, "-1"):   # CDX F3: only an exact int
            with self.subTest(block=block):
                self.assertEqual("bad_entry", self.face.exportSave("1", block, good))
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

    def test_leftover_tmp_never_blocks_and_is_left_alone(self):
        # FACEEXPORT1FIX CDX F3: a fixed tmp name left by a crash no longer blocks every later save
        target = self.out / "b.md"
        tmp = self.out / "b.md.export-tmp"
        tmp.write_text("başkasının", encoding="utf-8")
        self.assertEqual("kaydedildi", self.save(target, "yeni"))
        self.assertEqual("yeni", target.read_text(encoding="utf-8"))
        self.assertEqual("başkasının", tmp.read_text(encoding="utf-8"))
        self.assertEqual(["b.md", "b.md.export-tmp"], sorted(p.name for p in self.out.iterdir()))

    def test_tmp_removed_on_any_failure(self):
        # FACEEXPORT1FIX CDX F3: a non-OSError after the tmp exists still removes it
        target = self.out / "c.md"
        for error, reason in ((RuntimeError("x"), "internal"), (PermissionError("x"), "export_write_failed")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(Path, "replace", side_effect=error):
                self.assertEqual(reason, self.save(target))
                self.assertEqual([], list(self.out.iterdir()))

    def test_symlink_last_component_refused(self):
        # FACEEXPORT1FIX CDX F2: a link at the final component is never followed
        real = self.out / "real.md"
        real.write_text("eski", encoding="utf-8")
        link = self.out / "link.md"
        try:
            os.symlink(real, link)
        except OSError:                                 # no symlink privilege: the check itself is pinned
            with mock.patch.object(Path, "is_symlink", lambda p: p.name == "link.md"):
                self.assertEqual("export_bad_path", self.save(link))
        else:
            self.assertEqual("export_bad_path", self.save(link))
        self.assertEqual("eski", real.read_text(encoding="utf-8"))

    def test_drive_relative_refused(self):
        # FACEEXPORT1FIX CDX F4: C:answer.md resolves against the drive's current folder
        for path in ("C:answer.md", "c:a.csv", "C:", "C:..\\a.md"):
            with self.subTest(path=path):
                self.assertEqual("export_bad_path", self.save(path))
        self.assertEqual("kaydedildi", self.save(str(self.out / "d.md").replace("\\", "/")))

    def test_long_valid_name_saves(self):
        # FACEEXPORT1FIX F2 review: the temp name must not push a 240-char name past the 255 limit
        target = self.out / ("n" * 237 + ".md")
        self.assertEqual("kaydedildi", self.save(target))
        self.assertEqual([target.name], [p.name for p in self.out.iterdir()])


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


def sheet(data):
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        return book.read("xl/worksheets/sheet1.xml").decode("utf-8")


class ExcelTableTests(unittest.TestCase):
    """TABLEXLSX2: the table button saves Excel, CSV is the second choice, a refused build is said."""

    def setUp(self):
        self.face = face()
        self.index = table_index(self.face)
        self.writes = []
        self.face.setExporter(lambda path, data: self.writes.append((path, data)) or "kaydedildi")
        self.face.setConnection("local", "")
        tmp = tempfile.TemporaryDirectory(prefix="TABLEXLSX2-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.out = self.dir / "out"
        for name in ("out", "root", "home"):
            (self.dir / name).mkdir()

    def url(self, name):
        return QUrl.fromLocalFile(str(self.out / name)).toString()

    def write(self, path, data):
        return shell.export_file(str(path), data, root=self.dir / "root", home=self.dir / "home")

    def test_bytes_refused_for_text_kinds(self):
        for name in ("a.csv", "a.md", "a.txt", "a", "a.xls", "a.xlsx.csv", "xlsx"):
            with self.subTest(name=name):
                self.assertEqual("export_bad_text", self.write(self.out / name, b"PK"))
        self.assertEqual([], list(self.out.iterdir()))

    def test_text_refused_for_xlsx(self):
        for name in ("a.xlsx", "A.XLSX", "a.b.xlsx", ".xlsx"):
            with self.subTest(name=name):
                self.assertEqual("export_bad_text", self.write(self.out / name, "x"))
        for data in (None, 1, bytearray(b"PK"), memoryview(b"PK"), ["x"]):
            for name in ("a.xlsx", "a.csv"):
                with self.subTest(kind=type(data).__name__, name=name):
                    self.assertEqual("export_bad_text", self.write(self.out / name, data))
        self.assertEqual("export_bad_text", self.write("", None))   # the value is refused before the path is looked at
        for name in ("a.xlsx.", "a.xlsx ", "a.xlsx:x"):   # Windows would trim or split these names
            with self.subTest(name=name):
                self.assertEqual("export_bad_path", self.write(f"{self.out}{os.sep}{name}", b"PK"))
        self.assertEqual([], list(self.out.iterdir()))

    def test_remote_window_still_cannot_save(self):
        self.face.setConnection("remote", "10.0.0.5")
        for name in ("a.xlsx", "a.csv", "a.xlsm"):
            with self.subTest(name=name):
                self.assertEqual("export_local_only", self.face.exportSave("1", self.index, self.url(name)))
        self.assertEqual([], self.writes)

    def test_failed_save_leaves_no_half_file(self):
        target = self.out / "a.xlsx"
        target.write_bytes(b"old")
        with mock.patch.object(Path, "replace", side_effect=OSError("disk")):
            self.assertEqual("export_write_failed", self.write(target, b"PK new"))
        self.assertEqual([target], list(self.out.iterdir()))
        self.assertEqual(b"old", target.read_bytes())

    def test_refused_table_says_so(self):
        def refuse(head, rows):
            return table_xlsx.Refused("cell_too_long")
        with mock.patch.object(table_xlsx, "table_bytes", refuse):
            said = self.face.exportSave("1", self.index, self.url("a.xlsx"))
        self.assertEqual("Excel dosyası yapılamadı; CSV seçerek kaydedebilirsin", said)
        self.assertEqual("excel_cell_too_long", self.face.last_refusal.reason)
        self.assertEqual([], self.writes)   # no CSV under the Excel name

    def test_missing_excel_module_says_so(self):
        # the client pack ships without jarvis.table_xlsx
        with mock.patch.dict(sys.modules, {"jarvis.table_xlsx": None}):
            said = self.face.exportSave("1", self.index, self.url("a.xlsx"))
        self.assertEqual("Excel dosyası yapılamadı; CSV seçerek kaydedebilirsin", said)
        self.assertEqual("excel_unavailable", self.face.last_refusal.reason)
        self.assertEqual([], self.writes)

    def test_other_excel_names_refused_for_a_table(self):
        for name in ("a.xls", "a.XLSM", "a.xlsb", "a.xlt", "a.xltx", "a.xltm", "a.xlam"):
            with self.subTest(name=name):
                self.assertEqual("export_bad_kind", self.face.exportSave("1", self.index, self.url(name)))
        self.assertEqual([], self.writes)

    def refused(self, block, names):
        """Every name is refused and a file already under the name it normalizes to keeps its bytes."""
        self.face.setExporter(self.write)
        for name in names:
            with self.subTest(block=block, name=name):
                raw = self.out.as_posix() + "/" + name
                target = Path(raw).resolve()
                if target != self.out:
                    target.write_bytes(b"old")
                url = QUrl.fromLocalFile(raw)
                self.assertEqual("export_bad_kind", self.face.exportSave("1", block, url.toString()))
                if target != self.out:
                    self.assertEqual(b"old", target.read_bytes())

    def test_kind_comes_from_the_name_the_writer_uses(self):
        # TABLEXLSX2FIX CDX F1: a separator after the name hid the ending, and CSV text replaced a workbook
        self.refused(self.index, ("r.xlsm/", "r.xlsm\\", "r.xls//", "r.XLTX/", "r.xlam/.", "r.csv/../r.xlsb", "r.csv/..",
                                  "r.xlsx/", "r.csv\\", "r.csv/.", "r.csv.", "r.xlsx "))
        url = QUrl.fromLocalFile(self.out.as_posix() + "/s.xlsm/../t.csv").toString()
        self.assertEqual("kaydedildi", self.face.exportSave("1", self.index, url))
        self.assertTrue((self.out / "t.csv").read_bytes().startswith(CSV.encode("utf-8")))

    def test_short_name_of_another_kind_is_refused(self):
        # TABLEXLSX2FIX: Windows resolves the short name REPORT~1.CSV to report.csvx; that file must keep its bytes
        self.face.setExporter(self.write)
        for typed, real, block in (("REPORT~1.CSV", "report.csvx", self.index), ("REPORT~1.TXT", "report.txtx", -1)):
            with self.subTest(typed=typed):
                (self.out / real).write_bytes(b"old")
                with mock.patch.object(shell, "_pick", return_value=self.out / real):
                    self.assertEqual("export_bad_kind", self.face.exportSave("1", block, self.url(typed)))
                self.assertEqual(b"old", (self.out / real).read_bytes())
        with mock.patch.object(shell, "_pick", return_value=self.out / "report long.csv"):
            self.assertEqual("kaydedildi", self.face.exportSave("1", self.index, self.url("REPORT~1.CSV")))

    def test_table_takes_only_the_two_offered_endings(self):
        # TABLEXLSX2FIX CDX F1: a closed list; an ending nobody listed is refused, not filled with CSV text
        self.refused(self.index, ("r.xla", "r.xlw", "r.xll", "r.ods", "r.v2", "r.md", "r.txt", "r.csvx", "r.xlsx.bak",
                                  "r", "csv", "xlsx", "r.cſv"))

    def test_answer_never_lands_under_a_table_or_unknown_name(self):
        self.refused(-1, ("r.xlsm", "r.xls/", "r.xla", "r.ods", "r.csv", "r.docx", "r", "md"))
        for name in ("r.md", "R.MD", "r.txt"):
            with self.subTest(name=name):
                self.assertEqual("kaydedildi", self.face.exportSave("1", -1, self.url(name)))
                self.assertEqual(ANSWER.encode("utf-8"), (self.out / name).read_bytes())

    def test_bad_entries_refused_for_xlsx_and_never_raise(self):
        for entry, block, reason in (("9", self.index, "unknown_entry"), ("1", 99, "unknown_entry"),
                                     ("1", -2, "unknown_entry"), ("1", 0, "not_table"),
                                     (view.EARLIER_ID, 0, "not_table"), ("1", True, "bad_entry")):
            with self.subTest(entry=entry, block=block):
                self.assertEqual(reason, self.face.exportSave(entry, block, self.url("a.xlsx")))
        for value in (*HOSTILE_TEXT, *HOSTILE_NUMBERS, None):
            out = self.face.export_xlsx(value, self.index)
            self.assertIs(type(out), bytes if value == "1" else port.Refusal, repr(value)[:80])
        for build in (self.face.export_xlsx, self.face.export_table):
            for entry, block in ((1, self.index), (None, self.index), ("1", True), ("1", float(self.index)), ("1", "1")):
                with self.subTest(build=build.__name__, entry=entry, block=block):
                    self.assertEqual("bad_entry", getattr(build(entry, block), "reason", "accepted"))
        self.assertEqual([], self.writes)

    def test_answer_never_lands_in_an_xlsx(self):
        self.face.setExporter(self.write)
        self.assertEqual("export_bad_kind", self.face.exportSave("1", -1, self.url("a.xlsx")))
        self.assertEqual([], list(self.out.iterdir()))

    def test_table_saves_xlsx_with_widths(self):
        long = "u" * 20
        self.face = face(f"x\n\n| ad | not |\n|---|---|\n| {long} | =1+1 |\n| ç | 2 |")
        self.face.setConnection("local", "")
        self.face.setExporter(self.write)
        self.assertEqual("kaydedildi", self.face.exportSave("1", table_index(self.face), self.url("Tablo.XLSX")))
        xml = sheet((self.out / "Tablo.XLSX").read_bytes())
        self.assertIn('width="22"', xml)
        self.assertIn('width="6"', xml)
        self.assertLess(xml.index(">ad<"), xml.index(f">{long}<"))   # the cells, not "spreadsheetml"
        self.assertIn("=1+1", xml)          # the text as shown, in a text cell
        self.assertNotIn("<f>", xml)

    def test_csv_still_available(self):
        self.face.setExporter(self.write)
        self.assertEqual("kaydedildi", self.face.exportSave("1", self.index, self.url("a.csv")))
        self.assertEqual((CSV + '"ç","2"\r\n').encode("utf-8"), (self.out / "a.csv").read_bytes())


class ExportWindowTests(unittest.TestCase):
    def setUp(self):
        self.engine = QQmlApplicationEngine()
        service = port.FakeService(views=(vm(row(1, text=ANSWER), row(2, "Salih", "merhaba")),))
        self.win, self.face = shell.build(self.engine, service, lambda: 0.0, shell.MemoryStore(),
                                          [(0, 0, 1920, 1040)], 1.0, sample=True)
        self.win.show()
        QTest.qWaitForWindowExposed(self.win)

    def tearDown(self):
        self.win.setProperty("quitting", True)
        self.win.close()
        self.engine.deleteLater()

    def shown(self, name):
        QTest.qWait(50)
        return [i for i in walk(self.win.contentItem()) if i.objectName() == name and i.isVisible()]

    def test_buttons_follow_local_and_remote_on_a_table_row(self):
        # FACEEXPORT1FIX CLREV F1 / CDX F7: a rendered JARVIS turn with a table, walked through the delegates
        dialog = self.win.findChild(QObject, "exportDialog")
        for mode, address, on in (("local", "", True), ("remote", "10.0.0.5", False),
                                  ("remote", "127.0.0.1", True)):
            with self.subTest(mode=mode, address=address):
                self.face.setConnection(mode, address)
                self.assertEqual(on, self.face.exportAvailable)
                self.assertEqual(1 if on else 0, len(self.shown("exportButton")))
                self.assertEqual(1 if on else 0, len(self.shown("exportTableButton")))
                self.assertGreaterEqual(len(self.shown("copyButton")), 1)
                self.assertFalse(dialog.property("visible"))

    def test_buttons_and_dialog_handlers_reach_the_writer(self):
        # FACEEXPORT1FIX3 CDX F5: each button's onActivated and the dialog's onAccepted run, with a fake writer
        from PySide6.QtCore import QMetaObject
        writes = []
        self.face.setExporter(lambda path, text: writes.append((path, text)) or "kaydedildi")
        self.face.setConnection("local", "")
        dialog = self.win.findChild(QObject, "exportDialog")
        for name, block, start, end in (("exportTableButton", table_index(self.face), CSV, ".csv"),
                                        ("exportButton", -1, ANSWER, ".md")):
            with self.subTest(name=name):
                target = QUrl.fromLocalFile(os.path.join(tempfile.gettempdir(), "faceexport1fix3" + end))
                QMetaObject.invokeMethod(self.shown(name)[0], "activated")
                self.assertEqual(("1", block), (dialog.property("entryId"), dialog.property("blockIndex")))
                dialog.setProperty("selectedFile", target)
                QMetaObject.invokeMethod(dialog, "accepted")
                QMetaObject.invokeMethod(dialog, "close")
                path, text = writes.pop()
                self.assertEqual(os.path.normcase(target.toLocalFile()), os.path.normcase(path))
                self.assertTrue(text.startswith(start), text)
                self.assertEqual("kaydedildi", self.win.property("notice"))
        self.assertEqual([], writes)

    def test_neg_the_dialog_closes_with_the_window(self):
        # PK6QML1 row 14: no save dialog stays behind a ring, a hidden or a minimised window
        self.face.setConnection("local", "")
        dialog = self.win.findChild(QObject, "exportDialog")
        ways = {"ring": lambda: self.win.setProperty("shellState", "ring"),
                "hidden": self.win.hide, "minimised": self.win.showMinimized}
        for name, go in ways.items():
            with self.subTest(name):
                self.win.showNormal()
                self.win.setProperty("shellState", "reader")
                QTest.qWait(50)
                self.win.openExport("1", -1)
                self.assertTrue(dialog.property("visible"))
                go()
                QTest.qWait(50)
                self.assertFalse(dialog.property("visible"))

    def test_neg_a_dialog_closed_with_the_window_holds_no_picture(self):
        # PK6QML1 row 14: closed as by "İptal", so the next picture can be made
        self.face.setConnection("local", "")
        table = [b.get("t") for b in self.face.rows.rows[0]["blocks"]].index("table")
        dialog = self.win.findChild(QObject, "exportDialog")
        self.assertTrue(self.face.pictureStart("1", table, "png"))
        self.face.pictureReady.emit("tablo.png", "png")
        self.assertTrue(dialog.property("visible"))
        self.win.showMinimized()
        QTest.qWait(50)
        self.assertFalse(dialog.property("visible"))
        self.assertFalse(self.face.pictureBusy)

    def gone_before_ready(self, go):
        """The window goes while its picture is still being made, the picture comes late, then a new one from the shown window."""
        self.face.setConnection("local", "")
        self.face.setPictureEncoder(shot_attach._encode)
        self.win.showNormal()
        self.win.setProperty("shellState", "reader")
        QTest.qWait(50)
        dialog = self.win.findChild(QObject, "exportDialog")
        self.assertTrue(self.face.pictureStart("1", table_index(self.face), "png"))     # never ends by itself: only a drop ends it
        self.assertTrue(self.face.pictureBusy)
        self.assertFalse(dialog.property("visible"))
        go()
        self.assertTrue(wait_until(lambda: not self.face.pictureBusy, 5_000), "the picture is still pending")
        self.face.pictureReady.emit("tablo.png", "png")     # was already on its way
        self.assertFalse(dialog.property("visible"))
        self.win.showNormal()
        self.win.setProperty("shellState", "reader")
        QTest.qWait(50)
        self.assertFalse(dialog.property("visible"))
        self.win.openPicture("1", table_index(self.face), "png")
        self.assertTrue(wait_until(lambda: dialog.property("visible"), 30_000), "no dialog for the new picture")
        dialog.close()
        self.assertFalse(self.face.pictureBusy)

    def test_neg_minimise_before_the_picture_is_ready_opens_no_dialog(self):
        self.gone_before_ready(self.win.showMinimized)

    def test_neg_hide_before_the_picture_is_ready_opens_no_dialog(self):
        self.gone_before_ready(self.win.hide)

    def test_neg_the_ring_before_the_picture_is_ready_opens_no_dialog(self):
        self.gone_before_ready(lambda: self.win.setProperty("shellState", "ring"))

    def test_neg_a_picture_ready_in_an_unseen_window_is_dropped(self):
        # claimed while nobody sees the window: the late answer opens nothing and does not block the next picture
        self.face.setConnection("local", "")
        dialog = self.win.findChild(QObject, "exportDialog")
        ways = {"ring": lambda: self.win.setProperty("shellState", "ring"),
                "hidden": self.win.hide, "minimised": self.win.showMinimized}
        for name, go in ways.items():
            with self.subTest(name):
                self.win.showNormal()
                self.win.setProperty("shellState", "reader")
                QTest.qWait(50)
                go()
                self.assertTrue(self.face.pictureStart("1", table_index(self.face), "png"))
                self.face.pictureReady.emit("tablo.png", "png")
                self.assertFalse(dialog.property("visible"))
                self.assertFalse(self.face.pictureBusy)
                dialog.close()

    def test_dialog_suffix_follows_the_filter(self):
        # FACEEXPORT1FIX CDX F5: a name typed without an extension still gets .md / .xlsx (TABLEXLSX2: was .csv)
        dialog = self.win.findChild(QObject, "exportDialog")
        self.assertEqual("md", dialog.property("defaultSuffix"))
        qml = (Path(shell.__file__).parent / "qml" / "FaceWindow.qml").read_text(encoding="utf-8")
        self.assertIn('exportDialog.defaultSuffix = blockIndex < 0 ? "md" : "xlsx"', qml)

    def test_dialog_offers_excel_first_and_csv_second(self):
        # TABLEXLSX2: the default ending follows the chosen kind; an earlier CSV choice does not stick
        from PySide6.QtCore import QMetaObject
        from PySide6.QtQml import QQmlProperty
        self.face.setConnection("local", "")
        dialog = self.win.findChild(QObject, "exportDialog")
        chosen = QQmlProperty(dialog, "selectedNameFilter.index")
        for _ in range(2):
            QMetaObject.invokeMethod(self.shown("exportTableButton")[0], "activated")
            self.assertEqual(["Excel (*.xlsx)", "CSV (*.csv)"], list(dialog.property("nameFilters")))
            self.assertEqual((0, "xlsx"), (chosen.read(), dialog.property("defaultSuffix")))
            chosen.write(1)
            self.assertEqual("csv", dialog.property("defaultSuffix"))
            chosen.write(0)
            self.assertEqual("xlsx", dialog.property("defaultSuffix"))
            chosen.write(1)
            QMetaObject.invokeMethod(dialog, "close")
        QMetaObject.invokeMethod(self.shown("exportButton")[0], "activated")
        self.assertEqual("md", dialog.property("defaultSuffix"))
        self.assertEqual(["Markdown (*.md)"], list(dialog.property("nameFilters")))
        QMetaObject.invokeMethod(dialog, "close")

    def test_accepted_name_decides_the_kind(self):
        # TABLEXLSX2FIX CDX F4: the name the dialog hands over, not the filter alone; no ending gets the filter's
        from PySide6.QtCore import QMetaObject
        from PySide6.QtQml import QQmlProperty
        writes = []
        self.face.setExporter(lambda path, data: writes.append((Path(path).name, type(data))) or "kaydedildi")
        self.face.setConnection("local", "")
        dialog = self.win.findChild(QObject, "exportDialog")
        QMetaObject.invokeMethod(self.shown("exportTableButton")[0], "activated")
        for index, typed, saved in ((0, "rapor", ("rapor.xlsx", bytes)), (1, "rapor", ("rapor.csv", str)),
                                    (0, "rapor.csv", ("rapor.csv", str)), (1, "rapor.xlsx", ("rapor.xlsx", bytes)),
                                    (0, "rapor.v2", None), (1, "rapor.xlsm", None), (0, "rapor.", None)):
            with self.subTest(index=index, typed=typed):
                writes.clear()
                QQmlProperty(dialog, "selectedNameFilter.index").write(index)
                dialog.setProperty("selectedFile", QUrl.fromLocalFile(os.path.join(tempfile.gettempdir(), typed)))
                QMetaObject.invokeMethod(dialog, "accepted")
                self.assertEqual([saved] if saved else [], writes)
                self.assertEqual("kaydedildi" if saved else "Bu dosya türüyle kaydedilemez; önerilen uzantıyı kullan",
                                 self.win.property("notice"))   # V2NOTICETEXT1: the sentence, not "export_bad_kind"
        QMetaObject.invokeMethod(dialog, "close")

    def test_refused_table_is_said_in_the_window(self):
        from PySide6.QtCore import QMetaObject
        self.face.setConnection("local", "")
        dialog = self.win.findChild(QObject, "exportDialog")
        QMetaObject.invokeMethod(self.shown("exportTableButton")[0], "activated")
        dialog.setProperty("selectedFile", QUrl.fromLocalFile(os.path.join(tempfile.gettempdir(), "tablexlsx2.xlsx")))
        with mock.patch.object(table_xlsx, "table_bytes", lambda head, rows: table_xlsx.Refused("bad_text")):
            QMetaObject.invokeMethod(dialog, "accepted")
        QMetaObject.invokeMethod(dialog, "close")
        self.assertEqual("Excel dosyası yapılamadı; CSV seçerek kaydedebilirsin", self.win.property("notice"))


PNG, JPG = b"\x89PNG\r\n\x1a\n" + b"rest", b"\xff\xd8\xff\xe0" + b"rest"


class PictureFileTests(unittest.TestCase):
    """BLOCKPNG1: what export_file takes under a picture's ending."""

    setUp, tearDown, save = ExportFileTests.setUp, ExportFileTests.tearDown, ExportFileTests.save

    def test_neg_wrong_bytes_for_the_ending_are_refused(self):
        wrong = (("a.png", JPG), ("a.jpg", PNG), ("a.jpeg", PNG), ("A.PNG", JPG), ("a.png", b""), ("a.jpg", b""),
                 ("a.png", PNG[:7]), ("a.jpg", JPG[:2]), ("a.png", b"PK"), ("a.jpg", b" " + JPG), ("a.png", "metin"),
                 ("a.jpg", "metin"), ("a.xlsx", PNG), ("a.xlsx", JPG), ("a.csv", PNG), ("a.md", JPG), ("a.gif", PNG),
                 ("png", PNG), ("a.png.txt", PNG))
        for name, data in wrong:
            with self.subTest(name=name, data=data):
                self.assertEqual("export_bad_text", self.save(self.out / name, data))
        self.assertEqual([], list(self.out.iterdir()))

    def test_neg_a_protected_folder_is_refused(self):
        for target in (self.root / "data" / "a.png", self.home / ".jarvis" / "a.jpg"):
            with self.subTest(target=target.name):
                data = PNG if target.suffix == ".png" else JPG
                self.assertEqual("export_protected", self.save(target, data))
                self.assertFalse(target.exists())
        for path in (r"\\sunucu\pay\a.png", "a.png"):
            with self.subTest(path=path):
                self.assertEqual("export_bad_path", self.save(path, PNG))

    def test_right_bytes_are_moved_over_the_target(self):
        for name, data in (("a.png", PNG), ("a.jpg", JPG), ("a.jpeg", JPG), ("B.JPG", JPG)):
            with self.subTest(name=name):
                (self.out / name).write_bytes(b"old")
                self.assertEqual("kaydedildi", self.save(self.out / name, data))
                self.assertEqual(data, (self.out / name).read_bytes())
        self.assertEqual(4, len(list(self.out.iterdir())))          # no temporary file is left


class Shot:
    """What grabToImage gives back; `come` is the moment the pixels arrive."""

    def __init__(self, image):
        self._image, self.ready, self._calls = image, self, []

    def connect(self, call):
        self._calls.append(call)

    def image(self):
        if isinstance(self._image, Exception):
            raise self._image
        return self._image

    def come(self):
        for call in self._calls:
            call()


class Drawn(QObject):
    """An item of the window: its sides, and the sizes it was asked to be drawn at."""

    def __init__(self, wide=30, high=20, image=None):
        super().__init__()
        self.sides, self.asked = (wide, high), []
        self.shot = Shot(picture() if image is None else image)

    def width(self):
        return self.sides[0]

    def height(self):
        return self.sides[1]

    def grabToImage(self, size):
        self.asked.append((size.width(), size.height()))
        if isinstance(self.shot, Exception):
            raise self.shot
        return self.shot


def picture(wide=60, high=40):
    image = QImage(wide, high, QImage.Format_ARGB32)
    image.fill(QColor(20, 30, 40))
    return image


class PictureJobTests(unittest.TestCase):
    """BLOCKPNG1: one picture at a time, from the claim to the write."""

    def setUp(self):
        self.face = face(ANSWER + "\n\n" + fence(body()))
        kinds = [b.get("t") for b in self.face.rows.rows[0]["blocks"]]
        self.table, self.chart = kinds.index("table"), kinds.index("chart")
        self.ready, self.failed, self.writes = [], [], []
        self.face.pictureReady.connect(lambda name, kind: self.ready.append((name, kind)))
        self.face.pictureFailed.connect(self.failed.append)
        self.face.setExporter(lambda path, data: self.writes.append((path, data)) or "kaydedildi")
        self.face.setPictureEncoder(shot_attach._encode)        # the one shell.build hands over
        self.face.setConnection("local", "")

    def start(self, kind="png", block=None):
        return self.face.pictureStart("1", self.table if block is None else block, kind)

    def make(self, kind="png", block=None, item=None):
        """Up to the waiting bytes."""
        self.assertTrue(self.start(kind, block))
        item = item or Drawn()
        self.face.pictureGrab(item, 1.0)
        item.shot.come()
        self.wait()

    def wait(self):
        self.assertTrue(wait_until(lambda: self.ready or self.failed, 30000), "no answer about the picture")

    def url(self, name):
        return QUrl.fromLocalFile(os.path.join(tempfile.gettempdir(), name)).toString()

    def free(self):
        self.assertFalse(self.face.pictureBusy)
        self.assertTrue(self.start(), "the next click must work")
        self.face.pictureDrop()

    def test_neg_too_large_a_picture_is_refused(self):
        sentence = "Görsel çok büyük, kaydedilmedi"
        for sides in ((4000.5, 10), (10, 4001)):
            with self.subTest(sides=sides):                         # before it is drawn
                self.start()
                item = Drawn(*sides)
                self.face.pictureGrab(item, 1.0)
                self.assertEqual(([], [sentence]), (item.asked, self.failed))
                self.failed.clear()
                self.free()
        for sides in ((8001, 1), (1, 8001)):
            with self.subTest(real=sides):                          # what came is larger than what was asked
                self.make(item=Drawn(image=picture(*sides)))
                self.assertEqual([sentence], self.failed)
                self.failed.clear()
                self.free()
        with mock.patch.object(view.FaceView, "PICTURE_BYTES", 10):
            self.make()
        self.assertEqual(([], [sentence]), (self.ready, self.failed))
        self.assertEqual("picture_too_large", self.face.last_refusal.reason)
        self.free()
        self.assertEqual([], self.writes)

    def test_the_largest_picture_is_taken(self):
        self.assertEqual((8000, 20 * 1024 * 1024), (view.FaceView.PICTURE_SIDE, view.FaceView.PICTURE_BYTES))
        item = Drawn(4000, 1, picture(8000, 2))
        self.make(item=item)
        self.assertEqual(([(8000, 2)], [("tablo.png", "png")]), (item.asked, self.ready))
        with mock.patch.object(view.FaceView, "PICTURE_BYTES", len(self.face._picture["data"])):
            self.face.pictureDrop()
            self.ready.clear()
            self.make(item=Drawn(4000, 1, picture(8000, 2)))
        self.assertEqual([("tablo.png", "png")], self.ready)

    def test_the_screen_ratio_is_taken_out_of_the_asked_size(self):
        for ratio, asked in ((1.0, (200, 100)), (1.25, (160, 80)), (2.0, (100, 50))):
            with self.subTest(ratio=ratio):
                self.start()
                item = Drawn(100, 50)
                self.face.pictureGrab(item, ratio)
                self.assertEqual([asked], item.asked)
                self.face.pictureDrop()

    def test_neg_no_job_for_a_wrong_kind_block_or_window(self):
        for entry, block, kind in (("1", self.table, "gif"), ("1", self.table, ""), ("1", self.table, "PNG"),
                                   ("1", 0, "png"), ("1", 99, "png"), ("1", -1, "png"), ("9", self.table, "png"),
                                   ("", self.table, "png")):
            with self.subTest(entry=entry, block=block, kind=kind):
                self.assertEqual({}, self.face.pictureStart(entry, block, kind))
                self.assertFalse(self.face.pictureBusy)
                self.assertIsNone(self.face.last_refusal)  # refused on purpose, not by a fault that was caught
        self.face.setConnection("remote", "10.0.0.5")
        self.assertEqual({}, self.start())
        self.assertFalse(self.face.pictureBusy)

    def test_a_second_click_or_drawing_does_nothing(self):
        self.assertTrue(self.start())
        first = Drawn()
        for moment in ("claimed", "drawn", "waiting"):
            with self.subTest(moment=moment):
                self.assertEqual({}, self.start("jpg", self.chart))
                self.assertTrue(self.face.pictureBusy)
                if moment == "claimed":
                    self.face.pictureGrab(first, 1.0)
                elif moment == "drawn":
                    second = Drawn()
                    self.face.pictureGrab(second, 1.0)
                    self.assertEqual([], second.asked)
                    first.shot.come()
                    self.wait()
        self.assertEqual(([("tablo.png", "png")], []), (self.ready, self.failed))

    def test_nothing_is_drawn_without_a_job(self):
        item = Drawn()
        self.face.pictureGrab(item, 1.0)
        self.assertEqual(([], []), (item.asked, self.failed))

    def test_a_dropped_picture_never_comes_back(self):
        """The first job is dropped at each step; its late answer must not reach the second one."""
        self.start()
        late = Drawn()
        self.face.pictureGrab(late, 1.0)
        old = self.face._picture
        self.face.pictureDrop()
        self.start("jpg", self.chart)
        made = mock.Mock(return_value=PNG)
        self.face.setPictureEncoder(made)
        late.shot.come()
        view.QThreadPool.globalInstance().waitForDone(30000)
        made.assert_not_called()
        self.face._picture_made(old, PNG)
        self.assertEqual(([], []), (self.ready, self.failed))
        self.assertTrue(self.face.pictureBusy)
        self.face._picture_made(old, None)
        self.assertTrue(self.face.pictureBusy)

    def test_a_failure_lets_the_next_click_work(self):
        broken = Drawn()
        broken.shot = RuntimeError("gone")
        for name, item in (("no item", None), ("grab raises", broken), ("image raises", Drawn(image=RuntimeError("x"))),
                           ("empty image", Drawn(image=QImage()))):
            with self.subTest(name=name):
                self.start()
                self.face.pictureGrab(item, 1.0)
                if item is not None and item is not broken:
                    item.shot.come()
                self.wait()
                self.assertEqual((["Görsel hazırlanamadı"], []), (self.failed, self.ready))
                self.assertEqual("picture_failed", self.face.last_refusal.reason)
                self.failed.clear()
                self.free()
        with mock.patch.object(view.FaceView, "shownBlock", side_effect=RuntimeError("x")):
            self.assertEqual({}, self.start())
        self.free()

    def test_the_encoder_is_asked_for_the_kind_and_quality(self):
        for kind, asked in (("png", ("PNG", -1)), ("jpg", ("JPG", 92))):
            with self.subTest(kind=kind):
                encode = mock.Mock(return_value=PNG)
                self.face.setPictureEncoder(encode)
                self.make(kind)
                self.assertEqual([asked], [call.args[1:] for call in encode.call_args_list])
                self.assertEqual([("tablo." + kind, kind)], self.ready)
                self.ready.clear()
                self.face.pictureDrop()

    def test_neg_without_a_working_encoder_the_picture_fails(self):
        for name, encode in (("none", None), ("raises", mock.Mock(side_effect=ValueError("x"))),
                             ("nothing", lambda *_: b"")):
            with self.subTest(name=name):
                self.face.setPictureEncoder(encode)
                self.make()
                self.assertEqual((["Görsel hazırlanamadı"], []), (self.failed, self.ready))
                self.failed.clear()
                self.free()

    def test_the_shell_hands_its_encoder_to_the_face(self):
        engine = QQmlApplicationEngine()
        win, built = shell.build(engine, shell.sample_service(), lambda: 0.0, shell.MemoryStore(),
                                 [(0, 0, 1920, 1040)], 1.0, sample=True)
        try:
            self.assertIs(shot_attach._encode, built._encode)
        finally:
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            QTest.qWait(10)

    def test_the_window_turns_remote_while_the_picture_is_made(self):       # CK10: both setups reach one face
        for step in ("pool", "dialog"):
            with self.subTest(step=step):
                self.face.setConnection("local", "")
                self.start()
                item = Drawn()
                self.face.pictureGrab(item, 1.0)
                if step == "pool":
                    self.face.setConnection("remote", "10.0.0.5")
                item.shot.come()
                self.wait()
                if step == "pool":
                    self.assertEqual((["Görsel hazırlanamadı"], []), (self.failed, self.ready))
                else:
                    self.face.setConnection("remote", "10.0.0.5")
                    self.assertEqual("export_local_only", self.face.pictureSave(self.url("a.png")))
                self.assertFalse(self.face.pictureBusy)
                self.assertEqual([], self.writes)
                self.failed.clear()
                self.ready.clear()

    def test_the_accepted_name_must_carry_the_kind(self):
        for kind, good, bad in (("png", ("a.png", "A.PNG"), ("a.jpg", "a", "a.png.xlsx", "a.md")),
                                ("jpg", ("a.jpg", "a.jpeg", "a.JPG"), ("a.png", "a", "a.jpg.csv"))):
            for name in good + bad:
                with self.subTest(kind=kind, name=name):
                    self.make(kind)
                    said = self.face.pictureSave(self.url(name))
                    self.assertEqual("kaydedildi" if name in good else "export_bad_kind", said)
                    self.assertEqual(1 if name in good else 0, len(self.writes))
                    self.writes.clear()
                    self.ready.clear()
        self.make()
        self.assertEqual("export_not_local", self.face.pictureSave("https://ornek.test/a.png"))
        self.assertEqual([], self.writes)

    def test_a_picture_is_written_once(self):
        """The job is taken before the write: a second accept inside it, after it or after a raise finds nothing."""
        inside = []

        def writer(path, data):
            inside.append(self.face.pictureSave(self.url("b.png")))
            self.writes.append(data)
            if len(self.writes) == 2:
                raise OSError("disk")
            return "kaydedildi"
        self.face.setExporter(writer)
        self.assertEqual("bad_entry", self.face.pictureSave(self.url("a.png")))
        self.start()
        self.assertEqual("bad_entry", self.face.pictureSave(self.url("a.png")))     # no bytes yet
        self.assertTrue(self.face.pictureBusy)
        self.face.pictureDrop()
        for said in ("kaydedildi", "internal"):
            with self.subTest(said=said):
                self.make()
                self.assertEqual(said, self.face.pictureSave(self.url("a.png")))
                self.assertEqual("bad_entry", self.face.pictureSave(self.url("a.png")))
                self.ready.clear()
        self.assertEqual((["bad_entry"] * 2, 2), (inside, len(self.writes)))
        self.assertTrue(self.writes[0].startswith(b"\x89PNG"))
        self.free()

    def test_neg_no_writer_no_picture(self):
        self.make()
        self.face.setExporter(None)
        self.assertEqual("export_unavailable", self.face.pictureSave(self.url("a.png")))

    def test_the_offered_name(self):
        for title, name in (("Satış 2026", "Satış 2026"), ("a/b\\c:d*e?", None), ("..", "grafik"), ("CON", "grafik"),
                            ("com1.x", "grafik"), ("Lpt9", "grafik"), ("<>|", "grafik"), ("son. ", "son"),
                            ("CONTA", "CONTA"), ("../../x", None)):
            with self.subTest(title=title):
                f = face(fence(body(title=title)))
                f.setConnection("local", "")
                index = [b.get("t") for b in f.rows.rows[0]["blocks"]].index("chart")
                self.assertTrue(f.pictureStart("1", index, "jpg"))
                got = f._picture["name"]
                self.assertTrue(got.endswith(".jpg") and got[:-4].strip(" ."), got)
                self.assertFalse(set(got) & set('<>:"/\\|?*'), got)
                if name is not None:
                    self.assertEqual(name + ".jpg", got)
        for text in ("a" * 200, "a\x00b\x1f\n", "\u202egpj.exe", "NUL", "nul.txt", "", " . "):
            with self.subTest(text=text):
                got = view._file_name(text)
                self.assertLessEqual(len(got), 80)
                self.assertTrue(all(c.isprintable() for c in got), got)
                self.assertFalse(got.upper().startswith("NUL"), got)
        self.start()
        self.assertEqual("tablo.png", self.face._picture["name"])


if __name__ == "__main__":
    unittest.main()
