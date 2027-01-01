"""PPSHELL2: jarvis/face/checked_open.py reads the file it checked and never touches a remote path.

Drive, lstat, readlink and kernel answers are injected where the system would matter; the rest uses TEMP."""
from __future__ import annotations

import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis.face import checked_open as co
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

BAD = co.Refused("bad_path")
WINDOWS = sys.platform == "win32"


class FakeDisk:
    """The answers of the drive and of every probe, in the order they were asked."""

    def __init__(self, case, links=(), drives=None, missing=(), files=()):
        self.links, self.drives, self.missing, self.calls = dict(links), drives or {"C:\\": 3}, missing, []
        self.files = files
        for target, name, fake in ((co, "_drive_type", self.drive), (co.os, "lstat", self.lstat),
                                   (co.os, "readlink", self.readlink)):
            patcher = mock.patch.object(target, name, fake)
            patcher.start()
            case.addCleanup(patcher.stop)

    def drive(self, root):
        self.calls.append(("drive", root))
        return self.drives.get(root, 1)

    def lstat(self, path, **_):
        self.calls.append(("lstat", str(path)))
        if str(path) in self.missing:
            raise FileNotFoundError(path)
        kind = stat.S_IFREG if str(path) in self.files else stat.S_IFDIR
        return SimpleNamespace(st_mode=kind, st_reparse_tag=0xA0000003 if str(path) in self.links else 0)

    def readlink(self, path):
        self.calls.append(("readlink", str(path)))
        return self.links[str(path)]


class PathTests(unittest.TestCase):
    def test_remote_drive_refused_before_probe(self):
        disk = FakeDisk(self, drives={"C:\\": 3, "Z:\\": 4})
        self.assertEqual(BAD, co.read_checked("Z:\\docs\\a.txt", 9))
        self.assertEqual([("drive", "Z:\\")], disk.calls)
        self.assertEqual("C:\\docs\\a.txt", co.local_path("C:/docs/x/../a.txt"))
        self.assertEqual([("drive", "C:\\"), ("lstat", "C:\\docs")], disk.calls[1:])

    def test_neg_unknown_drive_kind_refused(self):
        for kind, ok in ((0, False), (1, False), (4, False), (5, False), (7, False), (2, True), (3, True), (6, True)):
            with self.subTest(kind=kind), mock.patch.object(co, "_drive_type", return_value=kind), \
                    mock.patch.object(co.os, "lstat", side_effect=FileNotFoundError) as lstat:
                self.assertEqual("C:\\d\\a.txt" if ok else BAD, co.local_path("C:\\d\\a.txt"))
                self.assertEqual(ok, lstat.called)
        with mock.patch.object(co, "_drive_type", side_effect=OSError), mock.patch.object(co.os, "lstat") as lstat:
            self.assertEqual(BAD, co.local_path("C:\\d\\a.txt"))
        lstat.assert_not_called()

    def test_text_forms_are_refused_without_asking_anything(self):
        disk = FakeDisk(self)
        for bad in ("\\\\srv\\share\\a", "//srv/share/a", "\\/srv\\share\\a", "\\\\?\\C:\\a", "\\\\.\\C:\\a",
                    "\\??\\C:\\a", "\\\\?\\UNC\\srv\\s\\a", "C:a", "C:", "C:\\a:s", "C:\\a\\C:\\b", "C:\\a\x00b", "",
                    "a\\b", "..\\a", "É:\\a", None, 5, b"C:\\a", ["C:\\a"], type("S", (str,), {})("C:\\a")):
            with self.subTest(path=repr(bad)):
                self.assertEqual(BAD, co.local_path(bad))
                self.assertEqual(BAD, co.read_checked(bad, 9))
        self.assertEqual([], disk.calls)

    def test_unc_through_folder_link_refused(self):
        for target in ("\\\\srv\\share", "\\\\?\\UNC\\srv\\share", "\\\\?\\Volume{1}\\", "Z:\\x", "\\\\?\\Z:\\x"):
            with self.subTest(target=target):
                disk = FakeDisk(self, {"C:\\d\\link": target}, {"C:\\": 3, "Z:\\": 4})
                self.assertEqual(BAD, co.read_checked("C:\\d\\link\\sub\\a.txt", 9))
                probes = [call for call in disk.calls if call[0] != "drive"]
                self.assertEqual([("lstat", "C:\\d"), ("lstat", "C:\\d\\link"), ("readlink", "C:\\d\\link")], probes)

    def test_unc_behind_a_second_link_is_refused(self):
        disk = FakeDisk(self, {"C:\\one": "C:\\two\\in", "C:\\two": "\\\\srv\\share"})
        self.assertEqual(BAD, co.local_path("C:\\one\\a.txt"))
        self.assertEqual(("readlink", "C:\\two"), disk.calls[-1])

    def test_local_links_are_walked(self):
        FakeDisk(self, {"C:\\d\\abs": "\\\\?\\D:\\real", "C:\\d\\rel": "..\\e", "C:\\d\\root": "\\f"},
                 {"C:\\": 3, "D:\\": 3})
        self.assertEqual("D:\\real\\a.txt", co.local_path("C:\\d\\abs\\a.txt"))
        self.assertEqual("C:\\e\\a.txt", co.local_path("C:\\d\\rel\\a.txt"))
        self.assertEqual("C:\\f\\a.txt", co.local_path("C:\\d\\root\\a.txt"))

    def test_a_link_to_a_drive_without_a_root_is_refused(self):
        # "C:other" means a folder that depends on the process, not C:\\docs\\other
        for target in ("C:other", "c:other\\x", "C:", "C:..\\other", "D:other", "\\\\?\\C:other"):
            with self.subTest(target=target):
                disk = FakeDisk(self, {"C:\\docs\\link": target}, {"C:\\": 3, "D:\\": 3})
                self.assertEqual(BAD, co.local_path("C:\\docs\\link\\a.txt"))
                self.assertEqual(("readlink", "C:\\docs\\link"), disk.calls[-1])
        FakeDisk(self, {"/a/l": "C:other"})
        with mock.patch.object(co.os, "name", "posix"):
            self.assertEqual("/a/C:other/f", co.local_path("/a/l/f"))      # an ordinary name there

    def test_no_links_refuses_any_link_and_does_not_read_it(self):
        for target in ("C:\\real", "\\\\?\\C:\\real", "..\\d\\real", "\\\\srv\\share", "\\\\?\\Volume{1}\\"):
            for path in ("C:\\d\\link\\a.txt", "C:\\d\\link\\sub\\a.txt"):
                with self.subTest(target=target, path=path):
                    disk = FakeDisk(self, {"C:\\d\\link": target})
                    self.assertEqual(co.Refused("read_failed"), co.read_checked(path, 9, no_links=True))
                    self.assertEqual([("drive", "C:\\"), ("lstat", "C:\\d"), ("lstat", "C:\\d\\link")], disk.calls)
        for kind, tag in ((stat.S_IFLNK, 0), (stat.S_IFLNK, 0xA000000C), (stat.S_IFDIR, 0xA0000003)):
            st = SimpleNamespace(st_mode=kind, st_reparse_tag=tag)
            with self.subTest(kind=kind, tag=tag), mock.patch.object(co.os, "lstat", return_value=st):
                self.assertEqual(co.Refused("read_failed"), co.read_checked("C:\\d\\a.txt", 9, no_links=True))
        self.assertEqual(BAD, co.read_checked("C:a.txt", 9, no_links=True))      # a bad text keeps its own word

    def test_at_most_sixteen_links(self):
        disk = FakeDisk(self, {f"C:\\l{n}": f"C:\\l{n + 1}" for n in range(17)})
        self.assertEqual("C:\\l17\\a", co.local_path("C:\\l1\\a"))      # 16 links
        disk.calls.clear()
        self.assertEqual(BAD, co.local_path("C:\\l0\\a"))               # 17: the last one is not even read
        self.assertEqual(16, sum(call[0] == "readlink" for call in disk.calls))

    def test_missing_parent_is_kept_and_unreadable_parent_refused(self):
        disk = FakeDisk(self, missing=("C:\\no",))
        self.assertEqual("C:\\no\\x\\a", co.local_path("C:\\no\\x\\a"))
        self.assertEqual([("drive", "C:\\"), ("lstat", "C:\\no")], disk.calls)
        with mock.patch.object(co.os, "lstat", side_effect=PermissionError):
            self.assertEqual(BAD, co.local_path("C:\\d\\a"))

    def test_posix_paths_walk_links_and_refuse_a_double_slash(self):
        disk = FakeDisk(self, links={"/a/l": "../b", "/a/net": "//srv/share"})
        with mock.patch.object(co.os, "name", "posix"):
            link, plain, net = (co.local_path(path) for path in ("/a/l/f", "/a/./f", "/a/net/f"))
            before = list(disk.calls)
            double = co.local_path("//srv/share/f")
        self.assertEqual(("/b/f", "/a/f", BAD, BAD), (link, plain, net, double))
        self.assertEqual(before, disk.calls)                    # refused by its text, nothing asked

    def test_a_part_windows_would_rename_is_refused(self):
        # examined as "docs" but opened as "docs ", or the other way round: a link of that name went unseen
        disk = FakeDisk(self, {"C:\\docs ": "\\\\srv\\share"})
        for bad in ("C:\\docs \\a.txt", "C:\\docs .\\a.txt", "C:\\docs \\.\\a.txt", "C:\\docs. \\a.txt",
                    "C:\\docs.\\a.txt", "C:\\x\\...\\a.txt", "C:\\x\\.. \\a.txt", "C:\\ \\a.txt", "C:/docs /a.txt",
                    "C:\\d\\a.txt ", "C:\\d\\a.txt.", "C:\\d\\a.txt. ."):
            with self.subTest(path=bad):
                self.assertEqual(BAD, co.read_checked(bad, 9))
        self.assertEqual([], disk.calls)
        self.assertEqual("C:\\d o\\.c\\ a.b", co.local_path("C:\\d o\\.c\\ a.b"))    # elsewhere: an ordinary name

    def test_a_link_to_a_part_windows_would_rename_is_refused(self):
        for target in ("C:\\docs ", "C:\\docs.\\x", "\\\\?\\C:\\docs ", "docs ", "C:\\a:s"):
            with self.subTest(target=target):
                FakeDisk(self, {"C:\\link": target})
                self.assertEqual(BAD, co.local_path("C:\\link\\a.txt"))

    def test_a_letter_that_names_a_folder_is_not_a_local_drive(self):
        # SUBST: the folder behind the letter may itself lie behind a link nobody walked
        for kind, target, want in ((3, "\\Device\\HarddiskVolume3", 3), (2, "\\Device\\HarddiskVolume9", 2),
                                   (3, "\\??\\C:\\docs", 0), (3, "\\??\\C:\\", 0), (3, "\\??\\UNC\\srv\\share", 0),
                                   (3, "\\Device\\HarddiskVolume3\\docs", 0), (3, "\\Device\\", 0),
                                   (4, "\\Device\\LanmanRedirector\\;S:01\\srv\\share", 0),
                                   (5, "\\Device\\CdRom0", 5)):
            asked = []

            def kernel(name, first, size, *rest, kind=kind, target=target, asked=asked):
                asked.append(name)
                return {"GetDriveTypeW": (kind, ""), "QueryDosDeviceW": (len(target), target)}[name]
            with self.subTest(kind=kind, target=target), mock.patch.object(co.os, "name", "nt"), \
                    mock.patch.object(co, "_kernel", kernel):
                self.assertEqual(want, co._drive_type("S:\\"))
                # GetDriveTypeW opens what the letter stands for, so a folder or a share is never asked about
                self.assertEqual(["QueryDosDeviceW", "GetDriveTypeW"][:2 if want else 1], asked)
        with mock.patch.object(co.os, "name", "nt"), mock.patch.object(co, "_kernel", lambda name, *_: (3, "")), \
                mock.patch.object(co, "_kernel_text", side_effect=OSError):
            self.assertEqual(BAD, co.local_path("S:\\a.txt"))     # no answer: not known to be local

    def test_posix_parent_must_be_a_folder(self):
        FakeDisk(self, links={"/a/l": "plain/../x"}, missing=("/no",), files=("/a/plain",))
        with mock.patch.object(co.os, "name", "posix"):
            got = [co.local_path(path) for path in ("/a/plain/../f", "/no/../a/f", "/a/l/f", "/a/plain/f", "/a/b/../f")]
        self.assertEqual([BAD, BAD, BAD, "/a/plain/f", "/a/f"], got)

    def test_posix_names_take_a_colon_and_an_end_space(self):
        FakeDisk(self, links={"/a/l": "/a/team:red"})
        with mock.patch.object(co.os, "name", "posix"):
            for path in ("/a/team:blue/f", "/a/docs /f", "/a/docs./f", "/a/f:s"):
                self.assertEqual(path, co.local_path(path))
            self.assertEqual("/a/team:red/f", co.local_path("/a/l/f"))
            self.assertEqual(BAD, co.local_path("C:\\team:blue\\f"))   # a drive path keeps the rule

    def test_hostile_corpus_never_raises(self):
        FakeDisk(self, missing=("C:\\no",))

        def check(value):
            for path in (value, f"C:\\no\\{value!s}"):
                self.assertIsInstance(co.local_path(path), (str, co.Refused))
            self.assertIsInstance(co.read_checked(value, 9), co.Refused)
            if type(value) is not int or value < 0:
                self.assertEqual(co.Refused("bad_limit"), co.read_checked("C:\\no\\a", value))
        each(self, HOSTILE_PATH_PARTS + HOSTILE_TEXT + HOSTILE_NUMBERS + HOSTILE_JSON, check)

    @unittest.skipUnless(WINDOWS, "GetDriveTypeW exists on Windows only")
    def test_real_drive_answers_use_an_own_handle(self):
        import ctypes
        shared = ctypes.windll.kernel32.GetDriveTypeW.argtypes
        self.assertIn(co._drive_type(os.path.splitdrive(tempfile.gettempdir())[0] + "\\"), (2, 3, 6))
        self.assertEqual(1, co._drive_type("C:\\ppshell2-no-such-root\\"))
        self.assertEqual(shared, ctypes.windll.kernel32.GetDriveTypeW.argtypes)


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="PPSHELL2-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.file = self.tmp / "a.txt"
        self.file.write_bytes(b"0123456789")

    def before_open(self, act):
        """act() runs between the check and the open."""
        real = co._open

        def late(path):
            act()
            return real(path)
        return mock.patch.object(co, "_open", late)

    def swap_parent(self):
        """The parent goes away and a link to it takes its name: the same file, but no longer where the walk was."""
        (self.tmp / "in").rename(self.tmp / "away")
        if WINDOWS:
            import _winapi
            _winapi.CreateJunction(str(self.tmp / "away"), str(self.tmp / "in"))
        else:
            os.symlink(self.tmp / "away", self.tmp / "in")

    def test_reads_up_to_the_cap(self):
        self.assertEqual(b"0123456789", co.read_checked(self.file, 10))
        self.assertEqual(b"0123456789", co.read_checked(str(self.file), 10))
        with mock.patch.object(co, "_open", side_effect=AssertionError):
            self.assertEqual(co.Refused("too_big"), co.read_checked(self.file, 9))

    def test_missing_and_folder(self):
        self.assertEqual(co.Refused("missing"), co.read_checked(self.tmp / "no.txt", 9))
        with mock.patch.object(co, "_open", side_effect=AssertionError):
            self.assertEqual(co.Refused("not_plain"), co.read_checked(self.tmp, 1 << 20))

    def test_reparse_point_is_not_plain(self):
        st = SimpleNamespace(st_mode=0o100644, st_size=1, st_file_attributes=0x400)
        with mock.patch.object(Path, "lstat", return_value=st), \
                mock.patch.object(co, "_open", side_effect=AssertionError):
            self.assertEqual(co.Refused("not_plain"), co.read_checked(self.file, 10))

    def test_hard_link_only_with_one_name(self):
        os.link(self.file, self.tmp / "b.txt")
        self.assertEqual(co.Refused("linked"), co.read_checked(self.file, 10, one_name=True))
        self.assertEqual(b"0123456789", co.read_checked(self.file, 10))

    def test_another_file_at_the_path_is_refused(self):
        other = self.tmp / "other"
        other.write_bytes(b"9876543210")                # same size: only the file id tells them apart
        with self.before_open(lambda: os.replace(other, self.file)):
            self.assertEqual(co.Refused("changed"), co.read_checked(self.file, 10))

    def test_each_identity_field_is_compared(self):
        real = os.fstat
        for field, value in (("st_ino", 7), ("st_dev", 7), ("st_size", 9)):
            def fake(fd, field=field, value=value):
                st = real(fd)
                now = {name: getattr(st, name) for name in ("st_mode", "st_ino", "st_dev", "st_size")}
                return SimpleNamespace(**{**now, field: value})
            with self.subTest(field=field), mock.patch.object(co.os, "fstat", fake):
                self.assertEqual(co.Refused("changed"), co.read_checked(self.file, 10))

    def test_no_file_id_proves_nothing(self):
        st = SimpleNamespace(st_mode=0o100644, st_ino=0, st_dev=0, st_size=10)
        with mock.patch.object(Path, "lstat", return_value=st), mock.patch.object(co.os, "fstat", return_value=st):
            self.assertEqual(co.Refused("changed"), co.read_checked(self.file, 10))

    def test_open_handle_is_judged_again(self):
        st = SimpleNamespace(st_mode=stat.S_IFIFO, st_ino=1, st_dev=1, st_size=10)
        with mock.patch.object(co.os, "fstat", return_value=st):
            self.assertEqual(co.Refused("not_plain"), co.read_checked(self.file, 10))

    def test_neg_file_grown_past_the_cap_refused(self):
        real = os.fstat

        def grows(fd):
            st = real(fd)
            with open(self.file, "ab") as more:
                more.write(b"x")
            return st
        with mock.patch.object(co.os, "fstat", grows):
            self.assertEqual(co.Refused("too_big"), co.read_checked(self.file, 10))

    def test_open_error_is_read_failed(self):
        with mock.patch.object(co, "_open", side_effect=PermissionError):
            self.assertEqual(co.Refused("read_failed"), co.read_checked(self.file, 10))
            self.file.write_bytes(b"")
            self.assertEqual(co.Refused("empty"), co.read_checked(self.file, 10))

    def test_parent_swapped_for_a_link_before_the_open_is_refused(self):
        (self.tmp / "in").mkdir()
        (self.tmp / "in" / "a.txt").write_bytes(b"in")
        with self.before_open(self.swap_parent):
            self.assertEqual(co.Refused("changed"), co.read_checked(self.tmp / "in" / "a.txt", 10))
        self.assertEqual(b"in", co.read_checked(self.tmp / "in" / "a.txt", 10))      # walked as a link: known

    def test_parent_swapped_for_a_link_after_the_walk_is_refused(self):
        (self.tmp / "in").mkdir()
        (self.tmp / "in" / "a.txt").write_bytes(b"in")
        real = Path.lstat

        def late(path):
            self.swap_parent()
            return real(path)
        with mock.patch.object(Path, "lstat", late):        # lstat and open then agree with each other
            self.assertEqual(co.Refused("changed"), co.read_checked(self.tmp / "in" / "a.txt", 10))

    def test_the_open_file_must_be_where_the_walk_ended(self):
        with mock.patch.object(co, "_opened_path", return_value=str(self.tmp / "b.txt")):
            self.assertEqual(co.Refused("changed"), co.read_checked(self.file, 10))
        with mock.patch.object(co, "_opened_path", side_effect=OSError):
            self.assertEqual(co.Refused("read_failed"), co.read_checked(self.file, 10))

    def test_opened_path_is_compared_by_the_rules_of_the_system(self):
        long, short = "C:\\Users\\Runner Admin\\a.txt", "C:\\Users\\RUNNER~1\\a.txt"
        for system, opened, text, want in (
                ("nt", long, long.upper(), True), ("nt", long, short, True), ("nt", long, long + "x", False),
                ("nt", "\\\\srv\\share\\a.txt", long, False), ("nt", "C:\\other\\a.txt", short, False),
                ("posix", "/a/f", "/a/f", True), ("posix", "/a/F", "/a/f", False),
                ("posix", "/a/f (deleted)", "/a/f", False)):
            with self.subTest(opened=opened, text=text), mock.patch.object(co.os, "name", system), \
                    mock.patch.object(co, "_opened_path", return_value=opened), \
                    mock.patch.object(co, "_kernel_text", return_value=long), \
                    mock.patch.object(co, "_keeps_case", return_value=False):
                self.assertIs(want, co._is_walked(3, text))
        # a real name with "~" in a folder that may not be listed: the long name cannot be asked, nor is it needed
        with mock.patch.object(co.os, "name", "nt"), mock.patch.object(co, "_kernel_text", side_effect=OSError), \
                mock.patch.object(co, "_keeps_case", return_value=False):
            for opened, text in (("C:\\d\\back~.txt", "C:\\d\\back~.txt"), ("C:\\u~1\\A.txt", "c:\\U~1\\a.txt")):
                with self.subTest(text=text), mock.patch.object(co, "_opened_path", return_value=opened):
                    self.assertTrue(co._is_walked(3, text))

    def test_case_counts_only_in_a_folder_that_keeps_case_apart(self):
        asked = []

        def keeps(folder):
            asked.append(folder)
            return folder in ("C:\\keeps", "C:\\keeps\\in")
        with mock.patch.object(co.os, "name", "nt"), mock.patch.object(co, "_keeps_case", keeps):
            for opened, text, want in (
                    ("C:\\keeps\\Docs\\a.txt", "C:\\keeps\\docs\\a.txt", False),
                    ("C:\\keeps\\in\\A.txt", "C:\\keeps\\in\\a.txt", False),
                    ("C:\\keeps\\docs\\a.txt", "C:\\KEEPS\\docs\\a.txt", True),
                    ("C:\\keeps\\docs\\a.txt", "c:\\keeps\\docs\\A.TXT", True)):
                with self.subTest(opened=opened, text=text), mock.patch.object(co, "_opened_path", return_value=opened):
                    self.assertIs(want, co._is_walked(3, text))
            self.assertEqual(["C:\\keeps", "C:\\keeps\\in", "C:\\", "C:\\keeps\\docs"], asked)
            asked.clear()
            for opened, text, want in (("C:\\keeps\\a", "C:\\keeps\\a", True), ("C:\\keeps\\a", "C:\\keeps\\b", False)):
                with mock.patch.object(co, "_opened_path", return_value=opened):
                    self.assertIs(want, co._is_walked(3, text))
            self.assertEqual([], asked)                     # nothing differs by case alone: no folder is opened

    @unittest.skipUnless(WINDOWS, "a case twin needs the folder flag of Windows")
    def test_real_case_twin_behind_a_late_link_is_refused(self):
        import _winapi
        base = self.tmp.resolve() / "Keeps"
        base.mkdir()
        self.assertFalse(co._keeps_case(str(base)))
        self.assertFalse(co._keeps_case(str(base / "missing")))     # cannot be read: the compare stays as it was
        self.assertFalse(co._keeps_case(str(self.file)))
        flag = subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", str(base), "enable"], capture_output=True)
        if flag.returncode:
            return                                          # this volume has no such flag; the test above has the rule
        self.assertTrue(co._keeps_case(str(base)))
        for name in ("docs", "Docs"):
            (base / name).mkdir()
            (base / name / "a.txt").write_bytes(name.encode())
        upper = str(base / "docs" / "a.txt").replace("Keeps", "KEEPS")
        self.assertEqual(b"docs", co.read_checked(upper, 10))       # the folder above does not keep case apart
        real = Path.lstat

        def late(path):
            if (base / "docs").exists() and not (base / "away").exists():
                (base / "docs").rename(base / "away")
                _winapi.CreateJunction(str(base / "Docs"), str(base / "docs"))
            return real(path)
        with mock.patch.object(Path, "lstat", late):
            self.assertEqual(co.Refused("changed"), co.read_checked(base / "docs" / "a.txt", 10))
        self.assertTrue((base / "away").exists())           # the swap did happen

    @unittest.skipUnless(WINDOWS, "a junction exists on Windows only")
    def test_real_case_twin_above_the_bmp_is_refused_in_any_folder(self):
        import _winapi
        base = self.tmp.resolve()
        small, big = base / "x\U00010428", base / "x\U00010400"     # two folders on NTFS, one to ntpath.normcase
        for folder, data in ((small, b"own"), (big, b"twin")):
            folder.mkdir()
            (folder / "a.txt").write_bytes(data)
        self.assertEqual(b"own", co.read_checked(base / f"X{small.name[1:]}"
                                                 / "A.TXT", 10))    # plain letters still fold
        real = Path.lstat

        def late(path):
            if not (base / "away").exists():
                small.rename(base / "away")
                _winapi.CreateJunction(str(big), str(small))
            return real(path)
        with mock.patch.object(Path, "lstat", late):
            self.assertEqual(co.Refused("changed"), co.read_checked(small / "a.txt", 10))
        self.assertTrue((base / "away").exists())           # the swap did happen

    def test_kernel_text_needs_a_whole_answer(self):
        for count, good in ((0, False), (co._LONGEST, False), (co._LONGEST + 9, False), (1, True)):
            with self.subTest(count=count), mock.patch.object(co, "_kernel", return_value=(count, "x")):
                if good:
                    self.assertEqual("x", co._kernel_text("Any", "C:"))
                else:
                    self.assertRaises(OSError, co._kernel_text, "Any", "C:")

    def test_both_names_of_a_hard_link_and_another_case_are_read(self):
        os.link(self.file, self.tmp / "b.txt")
        self.assertEqual(b"0123456789", co.read_checked(self.tmp / "b.txt", 10))
        if WINDOWS:
            self.assertEqual(b"0123456789", co.read_checked(str(self.file).upper(), 10))

    def test_open_never_waits_nor_follows(self):
        real, seen = os.open, []

        def spy(path, flags):
            seen.append(flags)
            return real(path, os.O_RDONLY)
        with mock.patch.object(co.os, "O_NONBLOCK", 1 << 28, create=True), \
                mock.patch.object(co.os, "O_NOFOLLOW", 1 << 29, create=True), mock.patch.object(co.os, "open", spy):
            self.assertEqual(b"0123456789", co.read_checked(self.file, 10))
        self.assertEqual([3 << 28], [flags & (3 << 28) for flags in seen])
        self.assertEqual([0], [flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC) for flags in seen])

    def test_bytes_are_not_translated(self):
        self.file.write_bytes(b"a\r\nb\x1ac")
        self.assertEqual(b"a\r\nb\x1ac", co.read_checked(self.file, 10))

    def test_reads_one_byte_more_than_the_cap_at_most(self):
        asked = []

        class Handle(io.BytesIO):
            def read(self, size=-1):
                asked.append(size)
                return super().read(size)
        with mock.patch.object(co, "open", lambda *_, **__: Handle(b"0" * 99), create=True):
            self.assertEqual(co.Refused("too_big"), co.read_checked(self.file, 10))
        self.assertEqual([11], asked)

    def test_the_descriptor_is_closed_on_every_way_out(self):
        for want, patch in ((b"0123456789", mock.patch.object(co, "MAX_LINKS", 16)),
                            (co.Refused("changed"), mock.patch.object(co, "_is_walked", return_value=False)),
                            (co.Refused("read_failed"), mock.patch.object(co, "_opened_path", side_effect=OSError))):
            opened, real = [], co._open
            with self.subTest(want=want), patch, \
                    mock.patch.object(co, "_open", lambda path: opened.append(real(path)) or opened[0]):
                self.assertEqual(want, co.read_checked(self.file, 10))
                self.assertRaises(OSError, os.fstat, opened[0])

    @unittest.skipUnless(WINDOWS, "a junction exists on Windows only")
    def test_real_junction_parent(self):
        import _winapi
        (self.tmp / "real").mkdir()
        (self.tmp / "real" / "a.txt").write_bytes(b"in")
        _winapi.CreateJunction(str(self.tmp / "real"), str(self.tmp / "way"))
        self.assertEqual(b"in", co.read_checked(self.tmp / "way" / "a.txt", 10))
        self.assertNotIn("way", str(co.local_path(self.tmp / "way" / "a.txt")))
        self.assertEqual(co.Refused("not_plain"), co.read_checked(self.tmp / "way", 10))
        with mock.patch.object(co.os, "readlink", return_value="\\\\srv.invalid\\share"), \
                mock.patch.object(Path, "lstat", side_effect=AssertionError):
            self.assertEqual(BAD, co.read_checked(self.tmp / "way" / "a.txt", 10))


if __name__ == "__main__":
    unittest.main()
