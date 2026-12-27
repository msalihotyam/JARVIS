"""PK4ATTACH1: the bounds of the PDF child and the subst rule of its path. Temp folders only."""

import ctypes
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import attached_pdf, cmd_run, owned_process, pdf_read
from tests.test_pdf_read import pdf, show

UNREADABLE = pdf_read.Refused("unreadable")
RAW, REMOVE, EXACT = 1, 2, 4  # DefineDosDeviceW


def limits_of(job):
    """(flags, bytes for one process) as Windows has them for this job."""
    limits = owned_process._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    if not owned_process._kernel32.QueryInformationJobObject(
            job, owned_process._JOB_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits), None):
        return None
    return limits.BasicLimitInformation.LimitFlags, limits.ProcessMemoryLimit


class BoundTests(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.dir = Path(box.name).resolve()
        self.path, data = self.dir / "a.pdf", pdf(show(b"Hello"))
        self.path.write_bytes(data)
        self.sha = hashlib.sha256(data).hexdigest()

    def drive(self):
        """A free drive letter that stands for the temp folder, as subst makes it, until the test ends."""
        define = ctypes.WinDLL("kernel32", use_last_error=True).DefineDosDeviceW
        define.argtypes = (ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p)
        used, target = ctypes.windll.kernel32.GetLogicalDrives(), "\\??\\" + str(self.dir)
        for at in range(25, 3, -1):
            name = chr(65 + at) + ":"
            if not used >> at & 1 and define(RAW, name, target):
                self.addCleanup(define, RAW | REMOVE | EXACT, name, target)
                return name
        self.fail("no free drive letter")

    def answer_of(self, code, **changed):
        """What read() makes of a real child that runs this code in place of the PDF reader."""
        def spawn(argv, cwd, **limits):
            return cmd_run.spawn_owned([sys.executable, "-B", "-c", code], cwd, **{**limits, **changed})
        with mock.patch.object(attached_pdf, "cmd_run", mock.Mock(spawn_owned=spawn)):
            return attached_pdf.read(str(self.path), self.sha)

    def test_subst_drive_path_is_refused(self):
        other = self.drive() + "\\a.pdf"
        self.assertTrue(os.path.samefile(other, self.path))
        self.assertTrue(attached_pdf.plain_file(str(self.path)))
        self.assertTrue(attached_pdf.plain_file(str(self.path)[0].lower() + str(self.path)[1:]))
        self.assertFalse(attached_pdf.plain_file(other))
        self.assertEqual(attached_pdf.read(other, self.sha), pdf_read.Refused("unsafe_path"))

    def test_child_is_limited_before_it_runs(self):
        assign, resume, jobs, seen = owned_process._assign_to_job, cmd_run._resume, [], []

        def assigned(job, process):
            jobs.append(job)
            return assign(job, process)

        def resumed(handle):
            seen.append(limits_of(jobs[-1]))
            return resume(handle)

        with mock.patch.object(owned_process, "_assign_to_job", assigned), mock.patch.object(cmd_run, "_resume", resumed):
            self.assertEqual(attached_pdf.read(str(self.path), self.sha).pages, ("Hello",))
        self.assertEqual(seen, [(owned_process._JOB_KILL_ON_CLOSE | 0x100, attached_pdf.MEMORY)])

    def test_child_with_another_limit_or_without_a_job_is_ended(self):
        argv, cwd = [sys.executable, "-B", "-c", "input()"], str(self.dir)
        for memory in (None, attached_pdf.MEMORY // 2):
            with self.subTest(memory=memory):
                child = cmd_run.spawn_owned(argv, cwd, memory=memory)
                with mock.patch.object(child, "kill_tree", wraps=child.kill_tree) as kill:
                    self.assertFalse(attached_pdf._limited(child))
                kill.assert_called_once_with()
        child = cmd_run.spawn_owned(argv, cwd, memory=attached_pdf.MEMORY)
        self.addCleanup(child.kill_tree)
        self.assertTrue(attached_pdf._limited(child))
        limits = owned_process._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()  # the right cap, but the child would outlive us
        limits.BasicLimitInformation.LimitFlags, limits.ProcessMemoryLimit = 0x100, attached_pdf.MEMORY
        self.assertTrue(owned_process._kernel32.SetInformationJobObject(
            child.job, owned_process._JOB_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits)))
        self.assertFalse(attached_pdf._limited(child))
        with mock.patch.object(owned_process, "_kernel32") as kernel:  # job 0 asks Windows for the caller's own job
            self.assertFalse(attached_pdf._limited(mock.Mock(job=0)))
        kernel.QueryInformationJobObject.assert_not_called()

    def test_answer_of_a_child_without_its_limit_is_refused(self):
        code = "print('[null, 1, [\"x\"], [], []]')"
        self.assertEqual(self.answer_of(code), pdf_read.PdfText(1, ("x",), (), ()))
        for memory in (None, attached_pdf.MEMORY // 2):
            with self.subTest(memory=memory):
                self.assertEqual(self.answer_of(code, memory=memory), UNREADABLE)

    def test_odd_memory_starts_nothing(self):
        with mock.patch.object(cmd_run, "_spawn_owned") as inner:
            for odd in (0, -1, True, 1.5, "1", b"1", [], float("nan"), 1 << 63):
                with self.subTest(odd=odd):
                    self.assertEqual(cmd_run.spawn_owned(["x"], "C:\\x", memory=odd), "bad_memory")
        inner.assert_not_called()

    def test_oversized_answer_is_refused(self):
        code = "print('[null, 1, [\"x\"], [], []]' + ' ' * {})".format  # what is left after a cut still parses
        with mock.patch.object(attached_pdf, "_CAP", 1000):
            self.assertEqual(self.answer_of(code(10)), pdf_read.PdfText(1, ("x",), (), ()))
            self.assertEqual(self.answer_of(code(5000)), UNREADABLE)

    def test_oversized_file_is_refused_before_it_is_read_whole(self):
        with open(self.path, "r+b") as file:
            file.truncate(pdf_read.MAX_BYTES + 100)
        sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        real, sizes = open, []

        def opened(*args, **kwargs):
            file = real(*args, **kwargs)
            spy = mock.MagicMock(wraps=file)
            spy.__enter__.return_value = spy
            spy.__exit__.side_effect = lambda *_: file.close()
            spy.read.side_effect = lambda size=-1: sizes.append(size) or file.read(size)
            return spy

        with mock.patch.object(attached_pdf, "open", opened, create=True), \
                mock.patch.object(attached_pdf.pdf_read, "read_pdf") as reader:
            self.assertEqual(attached_pdf._answer(str(self.path), sha), ["too_large"])
            self.assertEqual(attached_pdf._answer(str(self.path), "0" * 64), ["too_large"])
        reader.assert_not_called()
        self.assertEqual(sizes, [pdf_read.MAX_BYTES + 1] * 2)

    def test_file_of_the_largest_size_is_still_read(self):
        with open(self.path, "r+b") as file:
            file.truncate(pdf_read.MAX_BYTES)
        sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        with mock.patch.object(attached_pdf.pdf_read, "read_pdf", return_value=pdf_read.Refused("no_text")):
            self.assertEqual(attached_pdf._answer(str(self.path), sha), ["no_text"])

    def test_full_text_outside_the_bmp_fits_the_cap(self):
        got = self.answer_of(f"import json; print(json.dumps([None, 1, [chr(0x1F600) * {pdf_read.MAX_CHARS}], [], []]))")
        self.assertIsInstance(got, pdf_read.PdfText)
        self.assertEqual((len(got.pages[0]), set(got.pages[0])), (pdf_read.MAX_CHARS, {"\U0001F600"}))
        frame = json.dumps([None, 500, [""] * 500, list(range(500)), ["form"] * 500])
        self.assertLess(12 * pdf_read.MAX_CHARS + len(frame), attached_pdf._CAP)


if __name__ == "__main__":
    unittest.main()
