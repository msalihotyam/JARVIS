"""FUPREV1: the first real use of jarvis/output_file.py, open_output.py and work_preview.py together.

Whole journeys in the order and with the values of the window ("Aç", "İndir") and of the job child
(the row of a running job at a checkpoint). Only the outer edge is a stand-in: the opener that would
start a program, and the user, who edits, moves and deletes files. All folders are temporary.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import open_output, output_file, work_proc
from jarvis.memory import SQLiteMemoryStore
from jarvis.talk_redact import redact
from jarvis.work_ledger import EventKind, RunState, StepState, WorkEvent, WorkRun, WorkStep, step_key
from tests import test_work_preview

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
KINDS = (".csv", ".md", ".html", ".svg", ".docx", ".xlsx")  # what a chat reply can write
NO_OPEN = (".csv", ".html", ".svg")  # these have "İndir" and no "Aç"
TURKISH = "Şubat satış özeti (2).docx"  # as the writer names a second "Şubat satış özeti.docx"


class OutputJourney(unittest.TestCase):
    """The steps of the window: fetch the bytes, keep them in <Downloads>\\JARVIS, show the kept file."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="first-use-prev-")
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.out = home / "Documents" / "JARVIS" / "ciktilar"
        self.downloads = home / "Downloads"
        self.out.mkdir(parents=True)
        self.downloads.mkdir()
        self.kept = self.downloads / "JARVIS"
        self.started = []

    def write(self, name, data=b"icerik"):
        (self.out / name).write_bytes(data)
        return data

    def opener(self, path):
        self.started.append(path)
        return True

    def keep(self, name, data):
        try:
            self.kept.mkdir(exist_ok=True)
        except OSError:
            return None
        folder = str(self.kept.resolve())
        path = output_file.save(folder, name, data)
        if not isinstance(path, str):
            return None
        kept = Path(path).name
        return (folder, kept) if output_file.read(folder, kept) == data else None

    def show(self, folder, name):
        refused = open_output.open_output(folder, str(Path(folder) / name), self.opener)
        if refused is None:
            return "opened"
        return "gone" if refused.reason == "missing" else "failed"

    def fetched(self, name, then):
        data = output_file.read(str(self.out), name)
        if isinstance(data, output_file.Refused):
            return "gone" if data.code == output_file.GONE else "failed"
        kept = self.keep(name, data)
        return "failed" if kept is None else then(kept)

    def download(self, name):
        return self.fetched(name, lambda kept: "saved")

    def open_here(self, name):
        return self.show(str(self.out), name)

    def open_remote(self, name):
        return self.fetched(name, lambda kept: self.show(*kept))

    def in_downloads(self):
        return {path.name: path.read_bytes() for path in self.kept.iterdir()}

    def test_each_file_type_is_saved_and_the_openable_ones_open(self):
        for kind in KINDS:
            with self.subTest(kind):
                name, self.started = "rapor" + kind, []
                data = self.write(name, kind.encode() + b"\r\n\0\xff")
                self.assertEqual(self.download(name), "saved")
                self.assertEqual(self.in_downloads()[name], data)
                shown = "failed" if kind in NO_OPEN else "opened"
                self.assertEqual((self.open_here(name), self.open_remote(name)), (shown, shown))
                paths = [str(self.out / name), str(self.kept / name)]
                self.assertEqual(self.started, [] if kind in NO_OPEN else paths)
        self.assertEqual(sorted(self.in_downloads()), sorted("rapor" + kind for kind in KINDS))

    def test_name_with_turkish_letters_and_spaces_is_kept_letter_for_letter(self):
        data = self.write(TURKISH)
        self.assertEqual((self.download(TURKISH), self.open_here(TURKISH), self.open_remote(TURKISH)),
                         ("saved", "opened", "opened"))
        self.assertEqual(self.in_downloads(), {TURKISH: data})
        self.assertEqual(self.started, [str(self.out / TURKISH), str(self.kept / TURKISH)])

    def test_second_click_makes_no_second_copy_even_while_the_program_has_the_file_open(self):
        name = "özet.xlsx"
        data = self.write(name)
        self.assertEqual((self.download(name), self.open_remote(name)), ("saved", "opened"))
        # Office reads and writes its open file and lets others only read it.
        held = open_output._K32.CreateFileW(str(self.kept / name), 0xC0000000, 1, None, 3, 0, None)
        self.assertNotEqual(held, open_output.ctypes.c_void_p(-1).value)
        try:
            self.assertEqual((self.download(name), self.open_remote(name)), ("saved", "opened"))
        finally:
            open_output._K32.CloseHandle(held)
        self.assertEqual(self.in_downloads(), {name: data})
        self.assertEqual(self.started, [str(self.kept / name)] * 2)

    def test_copy_the_user_edited_is_kept_and_the_next_click_saves_beside_it(self):
        name = "satış özeti.docx"
        data = self.write(name)
        self.download(name)
        (self.kept / name).write_bytes(b"my notes")
        for _ in range(2):
            self.assertEqual(self.open_remote(name), "opened")
        beside = "satış özeti (2).docx"
        self.assertEqual(self.in_downloads(), {name: b"my notes", beside: data})
        self.assertEqual(self.started, [str(self.kept / beside)] * 2)

    def test_file_that_changes_after_it_was_read_is_saved_as_it_was_read(self):
        old = self.write("not.md", b"old")
        real = output_file.save

        def save(*args):
            self.write("not.md", b"new and longer")
            return real(*args)
        with mock.patch.object(output_file, "save", save):
            self.assertEqual(self.download("not.md"), "saved")
        self.assertEqual(self.in_downloads(), {"not.md": old})
        self.assertEqual(self.download("not.md"), "saved")
        self.assertEqual(self.in_downloads(), {"not.md": old, "not (2).md": b"new and longer"})

    def test_file_deleted_meanwhile_is_told_as_gone_on_every_button(self):
        self.write("not.md")
        (self.out / "not.md").unlink()
        self.assertEqual([do("not.md") for do in (self.download, self.open_here, self.open_remote)], ["gone"] * 3)
        self.assertEqual((self.started, self.kept.exists()), ([], False))

    def test_missing_downloads_folder_fails_and_works_once_it_is_back(self):
        self.write("not.md")
        self.downloads.rmdir()
        self.assertEqual((self.download("not.md"), self.open_remote("not.md")), ("failed", "failed"))
        self.assertFalse(self.downloads.exists())
        self.assertEqual(self.open_here("not.md"), "opened")  # the output itself needs no Downloads
        # Gone only after the window made it: a refusal, and no folder comes back by itself.
        self.assertEqual(output_file.save(str(self.kept), "not.md", b"x"),
                         output_file.Refused(output_file.NOT_AVAILABLE))
        self.assertFalse(self.downloads.exists())
        self.downloads.mkdir()
        self.assertEqual((self.download("not.md"), self.open_remote("not.md")), ("saved", "opened"))

    def test_downloads_folder_with_the_marks_windows_gives_it_still_opens(self):
        (self.downloads / "desktop.ini").write_bytes(b"[.ShellClassInfo]\r\n")
        subprocess.run(["attrib", "+r", str(self.downloads)], check=True, capture_output=True)
        self.addCleanup(subprocess.run, ["attrib", "-r", str(self.downloads)], check=True, capture_output=True)
        self.write("not.md")
        self.assertEqual(self.open_remote("not.md"), "opened")

    def test_restart_in_the_middle_of_a_save_leaves_no_half_file_under_the_name(self):
        data = self.write(TURKISH)
        self.kept.mkdir()
        dies = ("import os, sys\nfrom jarvis import output_file as f\nf.os.fsync = lambda _fd: os._exit(7)\n"
                "f.save(sys.argv[1], sys.argv[2], b'half')\n")
        done = subprocess.run([sys.executable, "-c", dies, str(self.kept), TURKISH], capture_output=True,
                              cwd=Path(output_file.__file__).parents[1])
        self.assertEqual(done.returncode, 7, done.stderr)
        (left,) = self.in_downloads()
        self.assertRegex(left, r"\A[0-9a-f]{32}\.part\Z")
        self.assertEqual((self.download(TURKISH), self.open_remote(TURKISH)), ("saved", "opened"))
        self.assertEqual(self.in_downloads(), {left: b"half", TURKISH: data})


class CheckpointJourney(test_work_preview._RepoTest):
    """The row the job child makes at a checkpoint: ledger on disk, real commit, preview, card text."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="first-use-prev-")
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "ledger.db"
        store = SQLiteMemoryStore(self.db)
        store.append_work_run(WorkRun("r", RunState.BUILDING, NOW, NOW))
        store.append_work_step(WorkStep("r", step_key("r", 1, "s1"), 1, "s1", StepState.RUNNING, NOW))

    def passed_gate(self):
        """The apply gate of the commit that REF names, as the driver writes it."""
        ref = self.git("rev-parse", test_work_preview.REF).decode().strip()
        store = SQLiteMemoryStore(self.db)
        payload = json.dumps({"gate": "apply", "passed": True, "ref": ref}, sort_keys=True, separators=(",", ":"))
        store.append_work_event(WorkEvent("r", 1, EventKind.PROGRESS, NOW, step_key=step_key("r", 1, "s1"),
                                          payload_json=payload))

    def preview_in_row(self, git=None):
        """From a newly opened ledger each time, as after a restart."""
        row = work_proc._row(SQLiteMemoryStore(self.db), "r", "work_run-1", redact, git or self.git)
        self.assertIs(type(row), dict, row)
        return row["preview"]

    def test_running_job_shows_its_checkpoint_and_the_same_after_a_restart(self):
        self.assertEqual(self.preview_in_row(), "")  # no checkpoint yet
        name = "satış özeti.md"
        self.commit({name: "eski satır\r\n"}, {name: "İyi günler\r\n\tçok güzel\r\n"})
        self.passed_gate()
        first = self.preview_in_row()
        for part in ("1 dosya, +2 -1", name + " +2 -1", "-eski satır", "+İyi günler", "çok güzel"):
            self.assertIn(part, first)
        self.assertEqual(self.preview_in_row(), first)

    def test_checkpoint_that_moves_while_the_row_is_made_shows_the_commit_of_the_gate(self):
        self.commit({"a.md": "bir\n"}, {"a.md": "iki\n"})
        self.passed_gate()
        moved = []

        def git(*args):
            if not moved:
                moved.append(1)
                self.commit({"a.md": "bir\n"}, {"a.md": "iki\n"}, {"a.md": "uç\n"})
            return self.git(*args)
        shown = self.preview_in_row(git)
        self.assertIn("+iki", shown)
        self.assertNotIn("uç", shown)

    def test_long_checkpoint_is_cut_with_a_mark_and_not_hidden(self):
        lines = "".join(f"satır {n} çok güzel oldu\n" for n in range(60))
        self.commit({"a.md": "x\n"}, {"a.md": lines, "ek/bir iki.md": lines})
        self.passed_gate()
        shown = self.preview_in_row()
        self.assertIn("2 dosya, +120 -1", shown)
        self.assertIn("+satır 0 çok güzel oldu", shown)
        self.assertTrue(shown.endswith("…"), shown)  # the row may cut shorter than the preview, never without the mark


if __name__ == "__main__":
    unittest.main()
