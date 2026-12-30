"""V2OUTPLACE1: where a made file lies ("Klasörde göster", the folder in the summary page), and a short table row.

Every folder is the test's own TEMP; the opener is a list; no window, no process and no link leaves the test."""

import os
import tempfile
import tracemalloc
import types
import unittest
import unittest.mock
from pathlib import Path

from PySide6.QtCore import Slot

from jarvis import work_deliver
from jarvis.face import md_blocks as md
from jarvis.face import shell, tg_render
from tests import test_face_output_chip_qml as chips
from tests import test_face_shell as shells
from tests.test_face_reading_qml import jarvis, para, pump
from tests.test_work_deliver import ASKED, BRIEF, GREEN, RUN

SHORT = "| a | b | c |\n|---|---|---|\n| 1 | 2 |\n| 4 | 5 | 6 |\n"


def cells(row):
    return ["".join(part.text for part in cell) for cell in row]


class ShortRowTests(unittest.TestCase):
    """F9: a row with a cell too few is padded; a row with a cell too many still refuses the table."""

    def test_row_with_a_cell_too_many_is_still_a_paragraph(self):
        for source in ("| a | b | c |\n|---|---|---|\n| 1 | 2 | 3 | 4 |\n",
                       "| a | b | c |\n|---|---|---|\n| 1 | 2 |\n| 1 | 2 | 3 | 4 |\n"):
            with self.subTest(source=source):
                self.assertEqual([b.kind for b in md.parse(source).blocks], ["paragraph"])

    def test_three_columns_with_one_two_cell_row_is_a_table(self):
        doc = md.parse(SHORT)
        self.assertEqual(([b.kind for b in doc.blocks], doc.refused), (["table"], ""))
        table = doc.blocks[0]
        self.assertEqual(cells(table.header), ["a", "b", "c"])
        self.assertEqual([cells(row) for row in table.rows], [["1", "2", ""], ["4", "5", "6"]])

    def test_empty_and_one_cell_rows_are_padded_to_the_header(self):
        doc = md.parse("| a | b | c |\n|---|---|---|\n| 1 |\n")
        self.assertEqual([cells(row) for row in doc.blocks[0].rows], [["1", "", ""]])

    def test_full_table_is_drawn_as_before(self):
        full = md.parse("| a | b |\n|---|---|\n| 1 | 2 |\n").blocks[0]
        self.assertEqual([cells(row) for row in full.rows], [["1", "2"]])
        self.assertEqual(tg_render._table(full),
                         {"kind": "table", "header": ["a", "b"], "align": ["left", "left"], "rows": [["1", "2"]]})
        padded = tg_render._table(md.parse(SHORT).blocks[0])        # the drawer gets whole rows only
        self.assertEqual(padded["rows"], [["1", "2", ""], ["4", "5", "6"]])

    def test_short_rows_past_the_caps_are_never_padded(self):
        """CDX F1: only the rows and columns that are kept are filled, so a wide header costs no memory per row."""
        wide, long = 2_000, 3_000
        source = "a|" * wide + "\n" + "-|" * wide + "\n" + "|\n" * long
        tracemalloc.start()
        try:
            doc = md.parse(source)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(([b.kind for b in doc.blocks], doc.truncated), (["table"], True))
        self.assertLess(peak, wide * long)      # every row at the header's width is 8 bytes a slot: 48 MB

    def test_widest_and_longest_table_of_one_reply_stays_inside_the_caps(self):
        source = "a|" * 25_000 + "\n" + "-|" * 25_000 + "\n" + "|\n" * 49_999
        self.assertEqual(len(source), md.MAX_INPUT_CHARS)
        doc = md.parse(source)
        self.assertEqual(([b.kind for b in doc.blocks], doc.truncated, doc.refused), (["table"], True, ""))
        table = doc.blocks[0]
        self.assertEqual((len(table.header), len(table.align)), (md.MAX_TABLE_COLS, md.MAX_TABLE_COLS))
        self.assertEqual({len(row) for row in table.rows}, {md.MAX_TABLE_COLS})
        self.assertEqual(sum(map(len, table.rows)), md.MAX_TABLE_ROWS * md.MAX_TABLE_COLS)
        self.assertEqual({cell for row in table.rows for cell in row}, {()})

    def test_cut_table_still_pads_and_still_refuses_a_wide_row(self):
        head = "|" + "h|" * 70 + "\n|" + "-|" * 70 + "\n"
        doc = md.parse(head + "| 1 | 2 |\n")
        self.assertEqual((cells(doc.blocks[0].rows[0]), doc.truncated), (["1", "2"] + [""] * 62, True))
        self.assertEqual([b.kind for b in md.parse(head + "|" + "x|" * 71 + "\n").blocks], ["paragraph"])
        late = md.parse("| a |\n|---|\n" + "| 1 |\n" * md.MAX_TABLE_ROWS + "| 1 | 2 |\n")   # past the row cap
        self.assertEqual([b.kind for b in late.blocks], ["paragraph"])


class PageFolderTests(unittest.TestCase):
    """F11: the summary page names the folder the result lies in."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name).resolve() / "teslim"

    def test_bad_folder_is_a_typed_refusal_and_writes_no_page(self):
        for dest in ("teslim", None, 7, str(self.dest) + "\x00"):
            with self.subTest(dest=dest):
                got = work_deliver.deliver(self.dest.parent / "repo", "a" * 40, dest, brief=BRIEF,
                                           checks=((ASKED, GREEN),), how_to_run=RUN)
                self.assertEqual((type(got), got.code), (work_deliver.DeliverRefused, "bad_path"))
        self.assertFalse(self.dest.exists())

    def test_bad_brief_is_still_said_before_a_bad_folder(self):
        got = work_deliver.deliver(self.dest.parent / "repo", "a" * 40, "teslim", brief="x",
                                   checks=((ASKED, GREEN),), how_to_run=RUN)
        self.assertEqual(got.code, "bad_brief")

    def test_page_holds_the_folder_of_the_result(self):
        page = work_deliver._page("a" * 40, BRIEF, ((ASKED, GREEN),), RUN, self.dest)
        lines = page.splitlines()
        self.assertEqual(lines.count(f"Klasör: {self.dest / work_deliver.RESULT}"), 1)
        self.assertLess(lines.index(f"Klasör: {self.dest / work_deliver.RESULT}"),
                        next(i for i, line in enumerate(lines) if line.startswith("Nasıl çalıştırılır")))
        self.assertEqual(work_deliver._page("a" * 40, BRIEF, ((ASKED, GREEN),), RUN, str(self.dest)), page)


class PlaceTests(unittest.TestCase):
    """F4, shell side: the yes or no for QML and "Klasörde göster" over the real view, service and door."""

    host = shells.OutputsTests.host
    window = shells.OutputsTests.window
    until = shells.OutputsTests.until
    said = shells.OutputsTests.said
    FILES = shells.OutputsTests.FILES

    def show(self, win, row, index=0):
        self.assertIsNone(win.face.outputPlace(row, index))
        return self.said(win)

    def told(self, win):
        """What the shell last told QML: every call names the one word and a bool."""
        calls = win.engine.rootContext.return_value.setContextProperty.call_args_list
        self.assertEqual({(c.args[0], type(c.args[1])) for c in calls}, {("outputPlaceHere", bool)})
        return calls[-1].args[1]

    def test_another_machine_has_no_folder_and_opens_nothing(self):
        run = self.host()
        win = self.window(run, "nitro")                 # even when the folder is known to the shell
        self.assertEqual((self.told(win), win.outputs._place_folder(False)), (False, ""))
        self.assertEqual(self.show(win, run.row), "İşlem yapılamadı")
        self.assertEqual(win.outputs._work("place", run.row, 0, "a.md", win.service, False), ("failed", None))
        self.assertEqual((win.opened, win.service.sent), ([], []))

    def test_folder_that_is_not_text_is_no_folder(self):
        run = self.host()
        for root in (None, Path(run.out), 7, b"C:\\x"):
            with self.subTest(root=root):
                outputs = shell.Outputs(output_root=root, receive="C:\\x", opener=lambda _p: True)
                self.assertEqual(outputs._place_folder(True), "")
                self.assertEqual(outputs._show_folder("a.md", True), "failed")

    def test_name_with_a_folder_part_is_refused(self):
        run = self.host()
        win = self.window(run, "predator")
        Path(run.out, "alt").mkdir()
        Path(run.out, "alt", "x.md").write_bytes(b"x")
        Path(run.out).parent.joinpath("y.md").write_bytes(b"y")
        for name in ("alt\\x.md", "alt/x.md", "..\\y.md", str(Path(run.out, "a.md"))):
            with self.subTest(name=name):
                self.assertEqual(win.outputs._show_folder(name, True), "failed")
        self.assertEqual(win.opened, [])

    def test_removed_folder_says_gone(self):
        run = self.host()
        win = self.window(run, "predator")
        os.rename(run.out, run.out + "-taşındı")
        self.assertEqual((self.show(win, run.row), win.opened), ("Dosya artık yok", []))

    def test_opener_that_finds_no_program_is_not_a_removed_folder(self):
        run = self.host()

        def opener(_path):
            raise FileNotFoundError
        win = self.window(run, "predator", opener=opener)
        self.assertEqual(self.show(win, run.row), "İşlem yapılamadı")

    def test_folder_that_cannot_be_looked_at_is_not_a_removed_one(self):
        run = self.host()
        win = self.window(run, "predator")
        with unittest.mock.patch.object(Path, "lstat", side_effect=PermissionError):
            self.assertEqual(win.outputs._show_folder("a.md", True), "failed")
        self.assertEqual(win.opened, [])

    def test_file_that_left_the_folder_is_said(self):
        run = self.host()
        win = self.window(run, "predator")
        Path(run.out, "a.md").unlink()
        self.assertEqual((self.show(win, run.row), win.opened), ("Dosya artık yok", []))

    def test_neg_file_that_cannot_be_looked_at_is_not_a_removed_one(self):
        run = self.host()
        win = self.window(run, "predator")
        real = Path.lstat

        def lstat(path):
            if path.name == "a.md":
                raise PermissionError
            return real(path)
        with unittest.mock.patch.object(Path, "lstat", lstat), \
                unittest.mock.patch.object(Path, "is_file", return_value=False):    # Python 3.14 hides the error
            self.assertEqual(win.outputs._show_folder("a.md", True), "failed")
        self.assertEqual(win.opened, [])

    def test_neg_folder_with_the_name_of_the_file_is_not_the_file(self):
        run = self.host()
        win = self.window(run, "predator")
        Path(run.out, "a.md").unlink()
        Path(run.out, "a.md").mkdir()
        self.assertEqual((win.outputs._show_folder("a.md", True), win.opened), ("gone", []))

    def test_opener_that_fails_or_breaks_is_said(self):
        run = self.host()
        win = self.window(run, "predator", opener=lambda _path: False)
        self.assertEqual(self.show(win, run.row), "İşlem yapılamadı")

        def broken(_path):
            raise OSError("no shell")
        self.assertEqual(self.window(run, "loopback", opener=broken).outputs._show_folder("a.md", True), "failed")

    def test_output_folder_that_is_a_link_is_never_handed_to_the_opener(self):
        """CDX F2: a link, a junction or another reparse point in place of the folder leads somewhere else."""
        run = self.host()
        win = self.window(run, "predator")
        asked, real = [], Path.lstat

        def stand_in(mode, marks):
            def lstat(path):
                if str(path) != run.out:
                    return real(path)
                asked.append(str(path))
                return types.SimpleNamespace(st_mode=mode, st_file_attributes=marks)
            return unittest.mock.patch.object(shell.Path, "lstat", lstat)
        for mode, marks in ((0o120777, 0x400), (0o120777, 0), (0o040777, 0x410), (0o040777, 0x400)):
            with self.subTest(mode=oct(mode), marks=marks), stand_in(mode, marks):
                self.assertEqual(win.outputs._show_folder("a.md", True), "failed")
        self.assertEqual((win.opened, asked), ([], [run.out] * 4))
        with unittest.mock.patch.object(shell.Path, "lstat", side_effect=OSError("gone")):
            self.assertEqual(win.outputs._show_folder("a.md", True), "failed")
        self.assertEqual(win.opened, [])
        with stand_in(0o040777, 0x10):                          # a plain folder: the stand-in is what was read
            self.assertEqual(win.outputs._show_folder("a.md", True), "opened")
        self.assertEqual(win.opened, [run.out])

    def test_local_question_that_breaks_is_a_no(self):
        """CDX F4: when the view cannot say where it runs, QML is told no and draws no entry."""
        run = self.host()
        win = self.window(run, "predator")
        self.assertIs(self.told(win), True)
        win.face._export_local = unittest.mock.Mock(side_effect=RuntimeError("no service"))
        win.outputs._place_tell()
        self.assertEqual((self.told(win), win.face._export_local.call_count), (False, 1))

    def test_unknown_row_and_bad_arguments_are_typed_refusals(self):
        run = self.host()
        win = self.window(run, "predator")
        asked = []
        win.face.outputPlaceRequested.connect(lambda *a: asked.append(a))
        for row, index in (("reply:yok", 0), (run.row, 99), (run.row, -1), ("", 0)):
            with self.subTest(row=row, index=index):
                self.assertIn(win.face.outputPlace(row, index).reason, ("bad_entry", "unknown_entry"))
        self.assertEqual((asked, win.opened), ([], []))
        self.assertEqual(self.show(win, run.row), "Açıldı")    # the click after them still works
        self.assertEqual(asked, [(run.row, 0)])

    def test_failed_attach_tells_nothing(self):
        outputs = shell.Outputs(output_root="C:\\x", receive=None, opener=lambda _p: True)
        face, engine = unittest.mock.Mock(), unittest.mock.Mock()
        self.assertIs(outputs.attach(face, engine), False)
        self.assertEqual((face.method_calls, engine.method_calls, outputs._place), ([], [], None))

    def test_this_machine_shows_the_folder_and_asks_no_service(self):
        run = self.host()
        for setup in ("predator", "loopback"):
            with self.subTest(setup=setup):
                win = self.window(run, setup)
                self.assertIs(self.told(win), True)
                self.assertEqual(self.show(win, run.row), "Açıldı")
                self.assertEqual(win.opened, [run.out])         # the folder itself, not the file
                self.assertFalse(win.folder.exists())           # no copy
                if setup == "loopback":
                    self.assertEqual(win.service.sent, [])      # the door is never asked, so no path leaves

    def test_the_word_follows_the_connection(self):
        run = self.host()
        win = self.window(run, "predator")
        self.assertIs(self.told(win), True)
        win.face.setConnection("remote", "10.0.0.2")
        pump(10)
        self.assertIs(self.told(win), False)

    def test_two_setups_at_once_each_get_their_own_answer(self):
        """CK10: the Predator shows its folder while the Nitro saves its copy of the same file."""
        run = self.host()
        predator, nitro = self.window(run, "predator"), self.window(run, "nitro", output_root=None)
        for turn in range(3):
            with self.subTest(turn=turn):
                predator.face.outputPlace(run.row, 0)
                nitro.face.outputSave(run.row, 0)
                nitro.face.outputPlace(run.row, 0)              # dropped: the save is this window's one click
                self.assertEqual(self.said(predator), "Açıldı")
                self.until(lambda: nitro.face.outputNotice and nitro.outputs._click is None)
                self.assertEqual(len(predator.opened), turn + 1)
                self.assertEqual((set(predator.opened), nitro.opened), ({run.out}, []))
                self.assertEqual([p.read_bytes() for p in nitro.folder.iterdir()], [b"# bir"])
                self.assertEqual(len(nitro.service.sent), turn + 1)     # one fetch per save, none for a place


class PlaceFace(chips.OutputFace):
    @Slot(str, int)
    def outputPlace(self, entry_id, index):
        self.calls.append(("place", entry_id, index))


class PlaceQmlTests(unittest.TestCase):
    """F4, QML side: the entry is there only on the shell's yes, and the click names the row and the chip."""

    setUp = chips.OutputChipQmlTests.setUp
    tearDown = chips.OutputChipQmlTests.tearDown
    load = chips.OutputChipQmlTests.load
    _close = chips.OutputChipQmlTests._close
    at = chips.OutputChipQmlTests.at
    items = chips.OutputChipQmlTests.items
    one = chips.OutputChipQmlTests.one
    js = chips.OutputChipQmlTests.js
    click = chips.OutputChipQmlTests.click

    def show(self, *made, here=None, **state):
        def face(*args):
            if here is not None:
                self.view.rootContext().setContextProperty("outputPlaceHere", here)
            return PlaceFace(*args, **state)
        self.load([jarvis("reply:1", [para("Hazır.")], chips=list(made))], face=face)

    def test_no_word_or_a_no_from_the_shell_draws_no_entry(self):
        self.show(chips.chip("a.md"))
        self.assertEqual((self.items("outputPlace"), len(self.items("outputSave"))), ([], 1))
        for here in (False, "C:\\cikti", 1):               # only the bool yes counts
            with self.subTest(here=here):
                self._close()
                self.show(chips.chip("a.md"), here=here)
                self.assertEqual((self.items("outputPlace"), len(self.items("outputSave"))), ([], 1))
        self.view.rootContext().setContextProperty("outputPlaceHere", True)     # as the shell does on a new link
        pump()
        self.assertEqual(len(self.items("outputPlace")), 1)
        self.view.rootContext().setContextProperty("outputPlaceHere", False)
        pump()
        self.assertEqual(self.items("outputPlace"), [])

    def test_attachment_and_switched_off_chips_have_no_entry(self):
        self.show(chips.chip("a.md", origin="pc"), chips.chip("b.md", attachmentId="a1"), here=True)
        self.assertEqual(self.items("outputPlace"), [])
        self._close()
        self.show(chips.chip("a.md"), here=True, ready=False)
        self.assertEqual(self.items("outputPlace"), [])

    def test_click_names_the_row_and_the_chip(self):
        self.show(chips.chip("a.csv"), chips.chip("b.md"), here=True)
        found = self.items("outputPlace")
        self.assertEqual([i.property("label") for i in found], ["Klasörde göster"] * 2)
        self.click(found[1])
        self.assertEqual(self.face.calls, [("place", "reply:1", 1)])


if __name__ == "__main__":
    unittest.main()
