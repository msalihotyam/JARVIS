"""AC3OPEN1: open a job's output, allowlisted types only. The opener is a list's append: no app ever starts."""

import contextlib
import ctypes
import os
import shutil
import stat
import subprocess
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


CLASS_ID = "{645FF040-5081-101B-9F08-00AA002F954E}"
READ_ONLY, SYSTEM, NORMAL = 1, 4, 128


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

    def blocked_while_open(self, blocked, path):
        """Open `path`; every action in `blocked` must fail while the opener runs."""
        seen = []

        def opener(given):
            for name, action in blocked.items():
                with self.assertRaises(OSError, msg=name):
                    action()
                seen.append(name)
            self.opened.append(given)

        self.assertIsNone(open_output(self.root, path, opener), path)
        self.assertEqual(seen, list(blocked))
        self.assertEqual(len(self.opened), 1)
        self.opened.clear()

    @contextlib.contextmanager
    def locked(self, path):
        """`path` open elsewhere with no sharing at all."""
        import _winapi
        handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            yield
        finally:
            _winapi.CloseHandle(handle)

    def mark(self, path, marks):
        """Give `path` these Windows attributes; NORMAL takes them away."""
        self.assertTrue(ctypes.windll.kernel32.SetFileAttributesW(path, marks), path)

    def opens(self, path):
        self.assertIsNone(open_output(self.root, path, self.opened.append), path)
        self.assertEqual(self.opened, [path])
        self.opened.clear()

    def swap(self, folder):
        """Turn `folder` into a link to a folder outside the job that has the same file names."""
        os.rename(folder, folder + ".old")
        _link_dir(os.path.join(self.base, "other"), folder)

    def swap_back(self, folder):
        os.rmdir(folder)
        os.rename(folder + ".old", folder)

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
                mock.patch.object(oo, "_hold", side_effect=AssertionError("touched the disk")):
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

    def test_path_that_resolves_to_a_share_is_refused(self):
        # a mapped drive, by a mock of the answer only: how Windows resolves a real mapped drive is not shown here
        path = self.make("job", "a.txt")
        with mock.patch.object(oo, "_held_path", return_value="\\\\?\\UNC\\server\\share\\job\\a.txt"):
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
        path = self.make("job", "a.txt")
        pipe = types.SimpleNamespace(st_mode=stat.S_IFIFO | 0o600, st_nlink=1, st_size=1)
        with mock.patch.object(oo.os, "fstat", return_value=pipe):
            self.refused("type not allowed", path)

    def test_folder_is_never_opened(self):
        for name in ("sub", "sub.pdf", "x." + CLASS_ID, "notes.{draft}"):
            self.make("job", name, "a.txt")
            self.refused("type not allowed", os.path.join(self.root, name))
        self.refused("type not allowed", self.root)
        self.refused("type not allowed", self.root, self.root + "\\")
        self.refused("not a plain path", os.path.join(self.root, "sub") + "\\")

    def test_folder_set_up_as_a_shortcut_is_refused(self):
        path = self.make("job", "sub", "deep", "a.txt")
        deep = os.path.dirname(path)
        for folder in (deep, os.path.dirname(deep), self.root):  # the job folder, one on the way and the file's own
            ini, target = os.path.join(folder, "desktop.ini"), os.path.join(folder, "target.lnk")
            with open(ini, "w", encoding="ascii") as f:
                f.write("[.ShellClassInfo]\nCLSID2={0AFACED1-E828-11D1-9187-B532F1E9575D}\nFlags=2\n")
            open(target, "wb").close()
            self.mark(folder, READ_ONLY)
            self.refused("not a plain path", path)
            self.mark(folder, NORMAL)
            os.remove(ini)
            os.remove(target)
            self.opens(path)

    def test_folder_with_a_read_only_or_system_mark_is_refused(self):
        path = self.make("job", "sub", "deep", "a.txt")
        deep = os.path.dirname(path)
        for folder in (deep, os.path.dirname(deep), self.root):
            for marks in (READ_ONLY, SYSTEM, READ_ONLY | SYSTEM):
                self.mark(folder, marks)
                self.refused("not a plain path", path)
                self.mark(folder, NORMAL)
        self.opens(path)
        self.mark(path, READ_ONLY)  # the rule is for folders: a read-only file opens
        self.opens(path)
        self.mark(path, NORMAL)

    def test_folder_with_a_desktop_ini_is_refused(self):
        path = self.make("job", "sub", "a.txt")
        for folder in (os.path.dirname(path), self.root):
            for name in ("desktop.ini", "DESKTOP.INI", "Desktop.Ini"):
                ini = os.path.join(folder, name)
                open(ini, "wb").close()
                self.mark(ini, 2 | SYSTEM)  # hidden, as Windows itself writes it
                self.refused("not a plain path", path)
                self.mark(ini, NORMAL)
                os.remove(ini)
        self.make("job", "sub", "desktop.ini.txt")
        self.make("job", "sub", "my desktop.ini")
        self.opens(path)
        self.make("job", "sub", "desktop.ini")  # by a mock: a listing does not show that "b.txt" has this short name
        with mock.patch.object(oo.os, "listdir", return_value=["a.txt", "b.txt"]):
            self.refused("not a plain path", path)

    def cased_folder(self, *parts):
        """An empty folder in which "a" and "A" are two names."""
        path = os.path.join(self.base, *parts)
        os.mkdir(path)
        if subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", path, "enable"], capture_output=True).returncode:
            self.skipTest("this Windows has no case-sensitive folders")
        return path

    def test_desktop_ini_in_any_letter_case_is_refused_in_a_case_sensitive_folder(self):
        self.cased_folder("job", "sub")
        path = self.make("job", "sub", "a.txt")
        self.opens(path)
        self.make("job", "sub", "Desktop.INI")  # only the listing shows it, "desktop.ini" is another name here
        self.refused("not a plain path", path)

    def test_folder_that_is_a_reparse_point_of_another_kind_is_refused(self):
        # by a mock of the answer: Windows opens such a folder only when a driver for it is installed
        path, real = self.make("job", "sub", "a.txt"), os.lstat
        for folder in (os.path.dirname(path), self.root):
            odd = types.SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_file_attributes=0x410)
            with mock.patch.object(oo.os, "lstat", side_effect=lambda p, **kw: (
                    odd if p == "\\\\?\\" + folder else real(p, **kw))):
                self.refused("not a plain path", path)

    def test_folder_name_ending_in_a_class_id_is_refused(self):
        for name in ("x." + CLASS_ID, "x." + CLASS_ID.lower(), "." + CLASS_ID, "x.y." + CLASS_ID):
            self.refused("not a plain path", self.make("job", name, "a.txt"))
            self.refused("not a plain path", self.make("job", name, "deep", "a.txt"))
            path = self.make(name, "a.txt")
            self.refused("not a plain path", path, os.path.dirname(path))
        for name in ("notes.{draft}", CLASS_ID, "x " + CLASS_ID, "x." + CLASS_ID + ".old", "x." + CLASS_ID[:-1]):
            self.opens(self.make("job", name, "a.txt"))

    def test_folder_name_ending_in_a_blank_or_dot_is_refused(self):
        self.make("other", "a.txt")
        _link_dir(os.path.join(self.base, "other"), os.path.join(self.root, "sub"))
        for name in ("sub ", "sub  ", "sub..", "sub...", "sub. ", "sub ..", "x." + CLASS_ID + " "):
            self.odd_folder("job", name)  # the shell reads "sub \\a.txt" as the file behind the link "sub"
            self.refused("not a plain path", os.path.join(self.root, name, "a.txt"))
            self.odd_folder("job", name, "deep")
            self.refused("not a plain path", os.path.join(self.root, name, "deep", "a.txt"))
        for name in ("sub x", " sub", ".sub", "v1.2"):
            self.opens(self.make("job", name, "a.txt"))

    def test_missing_file_says_so_and_opens_nothing(self):
        self.refused("missing", os.path.join(self.root, "a.txt"))
        self.refused("missing", os.path.join(self.root, "no", "a.txt"))
        gone = os.path.join(self.base, "gone")
        self.refused("missing", os.path.join(gone, "a.txt"), gone)

    def test_unreadable_disk_is_refused(self):
        path = self.make("job", "a.txt")
        with mock.patch.object(oo.os, "lstat", side_effect=PermissionError(5, "x")):
            self.refused("io", path)
        with mock.patch.object(oo, "_hold", side_effect=PermissionError(5, "x")):
            self.refused("io", path)
        with mock.patch.object(oo.os, "listdir", side_effect=PermissionError(5, "x")):
            self.refused("io", path)
        with self.locked(path):
            self.refused("io", path)
        with mock.patch.object(oo._K32, "GetFinalPathNameByHandleW", return_value=0):
            self.refused("io", path)
        with mock.patch.object(oo.msvcrt, "open_osfhandle", side_effect=OSError(24, "x")):
            self.refused("io", path)
        os.rename(path, path + ".2")  # and nothing stayed held

    def test_wrong_types_are_refused(self):
        path = self.make("job", "a.txt")
        for bad in (None, 1, path.encode(), type("S", (str,), {})(path)):
            self.refused("bad path", bad)
            self.assertEqual(open_output(bad, path, self.opened.append), Refused("bad path"))
        self.assertEqual(self.opened, [])
        self.assertEqual(open_output(self.root, path, None), Refused("bad opener"))

    def test_failing_opener_is_reported(self):
        path = self.make("job", "a.txt")
        self.assertEqual(open_output(self.root, path, mock.Mock(side_effect=OSError("x"))), Refused("not opened"))
        self.assertEqual(open_output(self.root, path, lambda _: False), Refused("not opened"))

    def test_error_while_closing_changes_nothing(self):
        path, close = self.make("job", "a.txt"), os.close

        def closed_badly(fd):
            close(fd)
            raise OSError(9, "x")

        mapped = types.SimpleNamespace(close=mock.Mock(side_effect=BufferError("x")))
        stopped = mock.Mock(side_effect=KeyboardInterrupt)
        for held, name, bad in ((oo.os, "close", {"side_effect": closed_badly}),
                                (oo.mmap, "mmap", {"return_value": mapped})):
            with mock.patch.object(held, name, **bad) as broken:
                self.opens(path)
                self.assertEqual(open_output(self.root, path, lambda _: False), Refused("not opened"))
                self.assertEqual(open_output(self.root, path, mock.Mock(side_effect=OSError("x"))),
                                 Refused("not opened"))
                self.assertRaises(KeyboardInterrupt, open_output, self.root, path, stopped)
            self.assertTrue(broken.called)
            os.rename(self.root, self.root + ".2")  # and the other holds were released
            os.rename(self.root + ".2", self.root)
        with mock.patch.object(oo.os, "close", side_effect=closed_badly):
            self.refused("type not allowed", self.make("job", "a.exe"))

    def test_allowed_document_opens_once(self):
        for name in ("a.pdf", "b.DOCX", "c.png", "sub\\ç ş.txt"):
            self.opens(self.make("job", *name.split("\\")))

    def test_file_and_folders_above_it_stay_put_until_the_opener_returns(self):
        path, other = self.make("job", "sub", "a.txt"), self.make("other", "a.txt")
        sub = os.path.dirname(path)

        def cut():
            os.truncate(path, 0)  # says nothing when Windows refuses
            if os.path.getsize(path):
                raise OSError("still filled")

        self.blocked_while_open({
            "rename the file": lambda: os.rename(path, path + ".2"),
            "delete the file": lambda: os.remove(path),
            "replace the file": lambda: os.replace(other, path),
            "empty the file": lambda: open(path, "wb").close(),  # an empty file can become a link in place
            "cut the file": cut,
            "rename its folder": lambda: self.swap(sub),
            "rename the job folder": lambda: self.swap(self.root),
            "rename the folder above": lambda: os.rename(self.base, self.base + ".2"),
        }, path)
        self.swap(sub)  # released: the same swap works once the opener returned
        self.refused("not a plain path", path)

    def test_nothing_stays_held_after_a_refusal_or_a_failing_opener(self):
        path = self.make("job", "sub", "a.txt")
        self.assertEqual(open_output(self.root, path, mock.Mock(side_effect=OSError("x"))), Refused("not opened"))
        self.refused("type not allowed", self.make("job", "sub", "a.exe"))
        os.rename(self.root, self.root + ".2")

    def test_swap_just_before_the_hold_is_refused(self):
        path = self.make("job", "sub", "a.txt")
        sub, real = os.path.dirname(path), oo._hold
        self.make("other", "a.txt")

        def swapped_first(held, target, *flags):
            self.swap(sub)
            return real(held, target, *flags)

        def swapped_and_back(held, target, *flags):
            self.swap(sub)
            fd = real(held, target, *flags)  # holds the outside file, and the name is right again
            self.swap_back(sub)
            return fd

        with mock.patch.object(oo, "_hold", side_effect=swapped_first):
            self.refused("not a plain path", path)
        self.swap_back(sub)
        with mock.patch.object(oo, "_hold", side_effect=swapped_and_back):
            self.refused("not a plain path", path)

    def test_target_turned_into_a_link_in_place_before_it_was_pinned_is_refused(self):
        path, real = self.make("job", "a.txt"), os.lstat
        link = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o600)
        with mock.patch.object(oo.os, "lstat", side_effect=lambda p, **kw: link if p == path else real(p, **kw)):
            self.refused("not a plain path", path)

    def test_empty_file_is_refused(self):
        path = self.make("job", "a.txt")
        open(path, "wb").close()
        self.refused("empty", path)

    def odd_folder(self, *parts):
        """A folder whose name only the long path form can spell, with a file in it."""
        path = "\\\\?\\" + os.path.join(self.base, *parts)
        os.mkdir(path)
        self.addCleanup(shutil.rmtree, path)
        with open(path + "\\a.txt", "wb") as f:
            f.write(b"x")

    def test_root_that_names_another_folder_by_a_trailing_space_is_refused(self):
        self.make("job", "a.txt")
        self.odd_folder("job ")  # Windows reads the root "job " as "job", but "job \\a.txt" as this one
        self.refused("outside the job folder", self.root + " \\a.txt", self.root + " ")

    def test_folder_that_differs_from_the_root_by_letter_case_only_is_refused(self):
        cased = self.cased_folder("cased")
        path, root = self.make("cased", "JOB", "a.txt"), os.path.join(cased, "job")
        self.make("cased", "job", "a.txt")
        self.refused("outside the job folder", path, root)
        self.assertIsNone(open_output(os.path.dirname(path), path, self.opened.append))
        self.opened.clear()
        shutil.rmtree(root)
        _link_dir(os.path.dirname(path), root)
        self.refused("outside the job folder", path, root)  # a root that is a link to it

    def test_other_letter_case_of_the_same_folder_opens(self):
        path = self.make("job", "a.txt").upper()
        self.assertIsNone(open_output(self.root, path, self.opened.append))
        self.assertEqual(self.opened, [path])

    def test_root_with_a_trailing_separator_keeps_its_children(self):
        path, beside = self.make("job", "a.txt"), self.make("job2", "a.txt")
        for root in (self.root + "\\", self.root + "/"):
            self.assertIsNone(open_output(root, path, self.opened.append), root)
            self.assertEqual(self.opened, [path], root)
            self.opened.clear()
        self.refused("outside the job folder", beside, self.root + "\\")
        self.refused("outside the job folder", self.base, self.root + "\\")


if __name__ == "__main__":
    unittest.main()
