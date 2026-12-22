"""AC3OPEN1: open a job's output, allowlisted types only. The opener is a list's append: no app ever starts."""

import contextlib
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

    def test_folder_named_as_a_shell_object_is_refused(self):
        path = os.path.join(self.root, "x.{645FF040-5081-101B-9F08-00AA002F954E}")
        self.make("job", os.path.basename(path), "a.txt")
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
        with mock.patch.object(oo, "_hold", side_effect=PermissionError(5, "x")):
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

    def test_folder_stays_put_and_filled_until_the_opener_returns(self):
        only = self.make("job", "sub", "a.txt")
        sub = os.path.dirname(only)
        self.make("other", "a.txt")
        self.blocked_while_open({
            "rename the folder": lambda: self.swap(sub),
            "rename the job folder": lambda: self.swap(self.root),
            "empty the folder": lambda: os.remove(only),  # an empty folder can become a link in place
            "move its entry out": lambda: os.rename(only, os.path.join(self.root, "a.txt")),
        }, sub)
        os.remove(only)
        link = os.path.join(sub, "link")
        _link_dir(os.path.join(self.base, "other"), link)
        self.blocked_while_open({"remove the only entry, a link": lambda: os.rmdir(link)}, sub)
        os.rmdir(link)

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

        for target in (path, sub):
            with mock.patch.object(oo, "_hold", side_effect=swapped_first):
                self.refused("not a plain path", target)
            self.swap_back(sub)
        with mock.patch.object(oo, "_hold", side_effect=swapped_and_back):
            self.refused("not a plain path", path)

    def test_target_turned_into_a_link_in_place_before_it_was_pinned_is_refused(self):
        path, real = self.make("job", "a.txt"), os.lstat
        link = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o600)
        with mock.patch.object(oo.os, "lstat", side_effect=lambda p, **kw: link if p == path else real(p, **kw)):
            self.refused("not a plain path", path)
        root = "\\\\?\\" + self.root
        elsewhere = [root, root, "\\\\?\\" + os.path.join(self.base, "other", "a.txt")]
        with mock.patch.object(oo, "_held_path", side_effect=elsewhere):  # the held entry is not in the folder
            self.refused("io", self.root)

    def test_empty_file_or_folder_is_refused(self):
        path = self.make("job", "sub", "a.txt")
        open(path, "wb").close()
        self.refused("empty", path)
        os.remove(path)
        self.refused("empty", os.path.dirname(path))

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
        cased = os.path.join(self.base, "cased")
        os.mkdir(cased)
        if subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", cased, "enable"], capture_output=True).returncode:
            self.skipTest("this Windows has no case-sensitive folders")
        path, root = self.make("cased", "JOB", "a.txt"), os.path.join(cased, "job")
        self.make("cased", "job", "a.txt")
        for target in (path, os.path.dirname(path)):
            self.refused("outside the job folder", target, root)
        self.assertIsNone(open_output(os.path.dirname(path), path, self.opened.append))
        self.opened.clear()
        shutil.rmtree(root)
        _link_dir(os.path.dirname(path), root)
        self.refused("outside the job folder", path, root)  # a root that is a link to it

    def test_other_letter_case_of_the_same_folder_opens(self):
        path = self.make("job", "a.txt").upper()
        self.assertIsNone(open_output(self.root, path, self.opened.append))
        self.assertEqual(self.opened, [path])

    def test_folder_with_only_an_oddly_named_entry_opens(self):
        self.odd_folder("job", "notes.")
        self.assertIsNone(open_output(self.root, self.root, self.opened.append))
        self.assertEqual(self.opened, [self.root + os.sep])

    def test_folder_with_a_locked_entry_opens_by_another_one(self):
        with self.locked(self.make("job", "a.txt")):
            self.refused("io", self.root)
            self.make("job", "b.txt")
            self.assertIsNone(open_output(self.root, self.root, self.opened.append))
        self.assertEqual(self.opened, [self.root + os.sep])

    def test_root_with_a_trailing_separator_keeps_its_children(self):
        path, beside = self.make("job", "a.txt"), self.make("job2", "a.txt")
        drive = path[:3]
        for root in (self.root + "\\", self.root + "/", drive, drive[:2] + "/"):
            self.assertIsNone(open_output(root, path, self.opened.append), root)
            self.assertEqual(self.opened, [path], root)
            self.opened.clear()
        self.refused("outside the job folder", beside, self.root + "\\")
        self.refused("outside the job folder", self.base, self.root + "\\")
        self.assertIsNone(open_output(self.root + "\\", self.root, self.opened.append))
        self.assertIsNone(open_output(drive, drive, self.opened.append))
        self.assertEqual(self.opened, [self.root + "\\", drive])


if __name__ == "__main__":
    unittest.main()
