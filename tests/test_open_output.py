"""AC3OPEN1: open a job's output, allowlisted types only. The opener is a list's append: no app ever starts."""

import os
import stat
import tempfile
import types
import unittest
from unittest import mock

from jarvis import open_output as oo
from jarvis.open_output import Refused, open_output


def _link_dir(target, link):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(target, link)
    else:
        os.symlink(target, link, target_is_directory=True)


class OpenOutputTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = os.path.realpath(tmp.name)  # a CI temp path may hold a short 8.3 name
        self.root = os.path.join(self.base, "job")
        os.mkdir(self.root)
        self.opened = []

    def make(self, *parts):
        path = os.path.join(self.base, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x")
        return path

    def refused(self, reason, path, root=None):
        got = open_output(self.root if root is None else root, path, self.opened.append)
        self.assertEqual(got, Refused(reason), str(path)[-80:])
        self.assertEqual(self.opened, [], str(path)[-80:])

    def test_executable_script_and_lnk_are_refused(self):
        for ext in ("exe", "com", "scr", "pif", "msi", "bat", "cmd", "ps1", "vbs", "js", "wsf", "hta", "reg", "py",
                    "pyw", "jar", "lnk", "url", "EXE", "Lnk", "pdf.exe", "txt.lnk"):
            self.refused("type not allowed", self.make("job", "report." + ext))

    def test_extension_not_on_the_list_is_refused(self):
        for name in ("a.html", "a.svg", "a.docm", "a.xlsm", "a.doc", "a.csv", "a.rtf", "a.zip", "a.pdfx", "a", ".txt"):
            self.refused("type not allowed", self.make("job", name))

    def test_list_is_exact(self):
        self.assertEqual(sorted(oo.OPENABLE), [".bmp", ".docx", ".gif", ".jpeg", ".jpg", ".log", ".md", ".pdf",
                                               ".png", ".pptx", ".txt", ".webp", ".xlsx"])

    def test_path_outside_the_job_root_is_refused(self):
        beside = self.make("job2", "a.txt")  # shares the text prefix of the root
        for path in (beside, self.make("a.txt"), self.base, "a.txt", ""):
            self.refused("outside the job folder", path)

    def test_unc_and_device_paths_are_refused(self):
        inside = self.make("job", "a.txt")
        share = "\\\\localhost\\" + inside[0] + "$" + inside[2:]
        with mock.patch.object(oo.os, "lstat", side_effect=AssertionError("touched the disk")), \
                mock.patch.object(oo.os.path, "realpath", side_effect=AssertionError("touched the disk")):
            for path in (share, "\\\\?\\" + inside, "\\\\.\\" + inside, "//localhost/x/a.txt", "\\\\.\\NUL", "NUL"):
                self.refused("outside the job folder", path)
        for name in ("NUL", "CON"):
            got = open_output(self.root, os.path.join(self.root, name), self.opened.append)
            self.assertIs(type(got), Refused, name)
        self.assertEqual(self.opened, [])

    def test_unc_device_or_relative_root_is_refused(self):
        inside = self.make("job", "a.txt")
        for prefix in ("\\\\?\\", "\\\\.\\"):
            self.refused("bad root", prefix + inside, prefix + self.root)
        share = "\\\\localhost\\" + self.root[0] + "$" + self.root[2:]
        self.refused("bad root", share + "\\a.txt", share)
        self.refused("bad root", "job\\a.txt", "job")
        self.refused("bad root", "", "")

    def test_junction_or_traversal_out_of_root_is_refused(self):
        self.make("other", "a.txt")
        self.make("job", "a.txt")
        self.make("job", "sub", "b.txt")
        _link_dir(os.path.join(self.base, "other"), os.path.join(self.root, "link"))
        for tail in ("link\\a.txt", "link", "..\\other\\a.txt", "..", "sub\\..\\a.txt", "sub\\..\\..\\other\\a.txt",
                     "a.txt.", "a.txt ", "sub.\\b.txt", "sub\\\\b.txt"):
            self.refused("not a plain path", self.root + "\\" + tail)

    def test_root_that_is_a_junction_is_refused(self):
        self.make("other", "a.txt")
        link = os.path.join(self.base, "link")
        _link_dir(os.path.join(self.base, "other"), link)
        self.refused("not a plain path", os.path.join(link, "a.txt"), link)

    def test_root_that_is_a_file_is_refused(self):
        path = self.make("job", "a.txt")
        self.refused("bad root", path, path)

    def test_mapped_drive_is_refused(self):
        path = self.make("job", "a.txt")
        with mock.patch.object(oo.os.path, "realpath", return_value="\\\\server\\share\\job\\a.txt"):
            self.refused("not a plain path", path)

    def test_hidden_stream_is_refused(self):
        path = self.make("job", "a.txt") + ":b.txt"
        with open(path, "wb") as f:
            f.write(b"x")
        self.refused("bad path", path)

    def test_hard_link_is_refused(self):
        link = os.path.join(self.root, "b.txt")
        os.link(self.make("outside.txt"), link)
        self.refused("not a plain path", link)

    def test_pipe_or_device_with_an_allowed_name_is_refused(self):
        path, real = self.make("job", "a.txt"), os.lstat
        pipe = types.SimpleNamespace(st_mode=stat.S_IFIFO | 0o600, st_nlink=1)
        with mock.patch.object(oo.os, "lstat", side_effect=lambda p, **kw: pipe if p == path else real(p, **kw)):
            self.refused("type not allowed", path)

    def test_folder_named_as_a_shell_object_is_refused(self):
        path = os.path.join(self.root, "x.{645FF040-5081-101B-9F08-00AA002F954E}")
        os.mkdir(path)
        self.refused("type not allowed", path)

    def test_missing_file_says_so_and_opens_nothing(self):
        self.refused("missing", os.path.join(self.root, "a.txt"))
        self.refused("missing", os.path.join(self.root, "no", "a.txt"))
        gone = os.path.join(self.base, "gone")
        self.refused("missing", os.path.join(gone, "a.txt"), gone)

    def test_unreadable_disk_is_refused(self):
        path = self.make("job", "a.txt")
        with mock.patch.object(oo.os, "lstat", side_effect=PermissionError(5, "x")):
            self.refused("io", path)

    def test_wrong_types_are_refused(self):
        path = self.make("job", "a.txt")
        for bad in (None, 1, path.encode(), type("S", (str,), {})(path)):
            self.refused("bad path", bad)
            self.refused("bad path", path, bad if bad is not None else 0)
        self.assertEqual(open_output(self.root, path, None), Refused("bad opener"))

    def test_failing_opener_is_reported(self):
        path = self.make("job", "a.txt")
        self.assertEqual(open_output(self.root, path, mock.Mock(side_effect=OSError("x"))), Refused("not opened"))
        self.assertEqual(open_output(self.root, path, lambda _: False), Refused("not opened"))

    def test_allowed_document_and_folder_open_once(self):
        for name in ("a.pdf", "b.DOCX", "c.png", "sub\\ç ş.txt"):
            path = self.make("job", *name.split("\\"))
            self.assertIsNone(open_output(self.root, path, self.opened.append), name)
            self.assertEqual(self.opened, [path])
            self.opened.clear()
        self.make("job", "sub.exe")  # must not be what the folder "sub" opens
        for path in (os.path.join(self.root, "sub"), self.root):
            self.assertIsNone(open_output(self.root, path, self.opened.append))
            self.assertEqual(self.opened, [path + os.sep])
            self.opened.clear()


if __name__ == "__main__":
    unittest.main()
