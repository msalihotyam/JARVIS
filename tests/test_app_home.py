"""E7HOME1: jarvis.app_home finds and writes the home marker of a stored copy (temp folders only)."""
import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import app_home
from jarvis.app_home import Home, Ok, Refused


class _Folders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="e7home1 ş ")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.base = os.path.realpath(tmp)  # %TEMP% may be an 8.3 name
        self.main = self.folder("Main Çıkış")
        self.copy = self.folder("copies", "c1")
        self.marker = os.path.join(self.copy, app_home.MARKER)

    def folder(self, *parts):
        path = os.path.join(self.base, *parts)
        os.makedirs(path)
        return path

    def raw(self, data):
        with open(self.marker, "wb") as out:
            out.write(data)

    def body(self, **change):
        self.raw(json.dumps({"schema": 1, "home": self.main, **change}).encode("utf-8"))

    @contextlib.contextmanager
    def no_file_access(self):
        asked = AssertionError("asked")
        with mock.patch.object(app_home.os, "lstat", side_effect=asked), \
                mock.patch.object(app_home.os, "stat", side_effect=asked), \
                mock.patch.object(app_home.os.path, "realpath", side_effect=asked):
            yield

    def names(self):
        return sorted(os.listdir(self.copy))


class FindTests(_Folders):
    def refused(self, reason, code=None):
        self.assertEqual(app_home.find(self.copy if code is None else code), Refused(reason))

    def test_no_marker_gives_todays_root(self):
        self.assertEqual(app_home.find(Path(self.main)), Home(Path(self.main), False))
        self.assertEqual(app_home.find(self.main), Home(Path(self.main), False))

    def test_marker_gives_the_named_home(self):
        self.body()
        self.assertEqual(app_home.find(self.copy), Home(Path(self.main), True))
        self.assertEqual(app_home.find(Path(self.copy)), Home(Path(self.main), True))

    def test_a_copy_stored_below_its_home_is_fine(self):
        self.body(home=self.base)
        self.assertEqual(app_home.find(self.copy), Home(Path(self.base), True))

    def test_neg_broken_marker_is_refused_never_falls_back_to_the_copy(self):
        good = json.dumps({"schema": 1, "home": self.main}).encode("utf-8")
        home = json.dumps(self.main).encode("utf-8")
        cases = {
            "empty": (b"", "marker bad json"),
            "half": (good[:-5], "marker bad json"),
            "not utf-8": (good[:-2] + b"\xff\"}", "marker bad json"),
            "deep": (b"[" * 4000, "marker bad json"),
            "bom": (b"\xef\xbb\xbf" + good, "marker bom"),
            "list": (b"[]", "marker keys"),
            "null": (b"null", "marker keys"),
            "missing key": (b'{"schema": 1}', "marker keys"),
            "extra key": (good[:-1] + b', "x": 1}', "marker keys"),
            "duplicate key": (good[:-1] + b', "home": ' + home + b"}", "marker duplicate key"),
            "schema 2": (good.replace(b": 1", b": 2"), "marker schema"),
            "schema true": (good.replace(b": 1", b": true"), "marker schema"),
            "schema 1.0": (good.replace(b": 1", b": 1.0"), "marker schema"),
            "too large": (good + b" " * app_home.CAP, "marker too large"),
        }
        for name, (data, reason) in cases.items():
            with self.subTest(name):
                self.raw(data)
                self.refused(reason)

    def test_neg_marker_of_exactly_the_cap_is_read_and_one_byte_more_is_not(self):
        good = json.dumps({"schema": 1, "home": self.main}).encode("utf-8")
        self.raw(good.ljust(app_home.CAP))
        self.assertEqual(app_home.find(self.copy), Home(Path(self.main), True))
        self.raw(good.ljust(app_home.CAP + 1))
        self.refused("marker too large")

    def test_neg_a_huge_marker_is_not_read_whole(self):
        self.raw(b" " * (app_home.CAP * 4))
        with open(self.marker, "rb") as src:
            spy = mock.MagicMock(wraps=src)
            spy.__enter__.return_value = spy
            with mock.patch.object(app_home, "open", return_value=spy, create=True), \
                    mock.patch.object(app_home, "_parse", side_effect=lambda raw, code: str(len(raw))):
                self.assertEqual(app_home._marked_home(self.copy), str(app_home.CAP + 1))
        self.assertEqual(spy.read.call_args_list, [mock.call(app_home.CAP + 1)])

    def test_neg_marker_that_is_a_folder_or_a_link_is_refused(self):
        os.mkdir(self.marker)
        self.refused("marker not a file")
        os.rmdir(self.marker)
        self.body()  # a valid file, but lstat calls it a symlink
        link = os.stat_result((stat.S_IFLNK | 0o777,) + (0,) * 9)
        with mock.patch.object(app_home.os, "lstat", return_value=link):
            got = app_home._marked_home  # the direct step: realpath uses lstat too
            with self.assertRaisesRegex(app_home._Refuse, "marker not a file"):
                got(self.copy)

    def test_marker_symlink_refused(self):
        # the link leads to a marker that is valid in itself, so only the look at the link can refuse it
        self.body()
        real, lstat = os.path.join(self.base, "real.json"), os.lstat
        shutil.copyfile(self.marker, real)

        def looked(path, *args, **kwargs):
            if path == self.marker:
                return os.stat_result((stat.S_IFLNK | 0o777,) + (0,) * 9)
            return lstat(path, *args, **kwargs)

        def check():
            self.refused("marker not a file")
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("marker not a file"))

        with self.subTest("fake"), mock.patch.object(app_home.os, "lstat", looked):
            check()
        self.assertEqual(app_home.find(self.copy), Home(Path(self.main), True))  # the same file without the link
        os.remove(self.marker)
        try:
            os.symlink(real, self.marker)
        except OSError:  # no right to make one: the fake above stands for it
            return
        with self.subTest("symlink"):
            check()

    def test_neg_marker_swapped_between_the_check_and_the_open_is_refused(self):
        self.body()
        other = os.path.join(self.base, "other.json")
        shutil.copyfile(self.marker, other)
        with open(other, "rb") as src:
            with mock.patch.object(app_home, "open", return_value=src, create=True):
                self.refused("marker changed")

    def test_neg_a_code_folder_that_goes_away_is_not_one_without_a_marker(self):
        with mock.patch.object(app_home, "_code", return_value=os.path.join(self.base, "gone")):
            self.refused("folder gone")

    def test_renamed_away_and_back_is_not_unmarked(self):
        self.body()
        real, away = os.lstat, self.copy + " away"

        def blink(path, *args, **kwargs):
            if path != self.marker:
                return real(path, *args, **kwargs)
            os.rename(self.copy, away)
            try:
                return real(path, *args, **kwargs)
            finally:
                os.rename(away, self.copy)

        with mock.patch.object(app_home.os, "lstat", blink):
            self.refused("folder gone")
        self.assertEqual(app_home.find(self.copy), Home(Path(self.main), True))

    def test_neg_unreadable_marker_is_not_a_missing_one(self):
        with mock.patch.object(app_home, "open", side_effect=PermissionError, create=True):
            self.body()
            self.refused("marker unreadable")
        real = os.lstat

        def denied(path, *args, **kwargs):
            if os.path.basename(path) == app_home.MARKER:
                raise PermissionError(13, "denied")
            return real(path, *args, **kwargs)

        with mock.patch.object(app_home.os, "lstat", denied):
            self.refused("marker unreadable")

    def test_neg_relative_unc_or_missing_home_is_refused(self):
        local = "home not a local absolute path"
        cases = [(p, local) for p in (
            "", ".", "main", "..\\main", "C:main", "C:", "\\main", "/main", "C:/main", "\\\\srv\\share\\main",
            "//srv/share", "\\\\?\\" + self.main, "\\\\.\\C:\\", " " + self.main, "~", "%USERPROFILE%",
            "file:///C:/main")]
        cases += [(p, "home missing") for p in (
            os.path.join(self.base, "gone"), self.main + "\0", self.main + "\ud800")]
        cases += [(p, "home type") for p in (None, 1, True, [self.main], {"a": 1})]
        for home, reason in cases:
            with self.subTest(home=ascii(home)[-60:]):
                self.body(home=home)
                self.refused(reason)

    def test_neg_unc_home_is_refused_before_any_file_access(self):
        with self.no_file_access():
            with self.assertRaisesRegex(app_home._Refuse, "not a local absolute path"):
                app_home._home("\\\\srv\\share\\main", self.copy)

    def test_neg_home_with_another_spelling_is_refused(self):
        cases = (self.main + "\\", self.main + ".", self.main + " ", self.main + "\\.",
                 self.main.replace("\\Main", "\\MAIN"), self.main[0].lower() + self.main[1:],
                 self.main + "\\..\\" + os.path.basename(self.main), self.main.replace("\\Main", "\\\\Main"),
                 self.main + "::$INDEX_ALLOCATION")
        for home in cases:
            with self.subTest(home=ascii(home)[-60:]):
                self.body(home=home)
                self.refused("home not canonical")

    def test_neg_home_through_a_junction_is_refused(self):
        import _winapi
        link = os.path.join(self.base, "link")
        _winapi.CreateJunction(self.main, link)
        self.addCleanup(os.rmdir, link)
        below = self.folder("Main Çıkış", "data")
        for home in (link, os.path.join(link, os.path.basename(below))):
            with self.subTest(home=home[-20:]):
                self.body(home=home)
                self.refused("home not canonical")
                with mock.patch.object(app_home.os.path, "realpath", side_effect=AssertionError("followed")):
                    with self.assertRaisesRegex(app_home._Refuse, "home not canonical"):
                        app_home._home(home, self.copy)

    def test_neg_mapped_drive_home_is_refused(self):
        for kind in (0, 1, 4, 5):  # unknown, no such drive, a share, a CD
            with self.subTest(kind=kind), self.no_file_access(), \
                    mock.patch.object(app_home, "_drive_type", return_value=kind) as asked:
                with self.assertRaisesRegex(app_home._Refuse, "home not on a local drive"):
                    app_home._home("Z:\\main", self.copy)
                asked.assert_called_once_with("Z:\\")

    def test_neg_home_whose_real_path_is_a_share_is_refused(self):
        with mock.patch.object(app_home.os.path, "realpath", return_value="\\\\srv\\share\\main"):
            with self.assertRaisesRegex(app_home._Refuse, "home not canonical"):
                app_home._home(self.main, self.copy)

    def test_neg_marked_copy_reached_over_a_share_is_refused(self):
        for code in ("\\\\srv\\share\\c1", "\\\\?\\UNC\\srv\\share\\c1", "\\\\localhost\\C$\\c1",
                     "\\\\?\\Volume{0}\\c1", "\\\\.\\C:\\c1"):
            with self.subTest(code=code), self.no_file_access():
                with self.assertRaisesRegex(app_home._Refuse, "code root not local"):
                    app_home._home(self.main, code)
                with mock.patch.object(app_home, "_code", return_value=code):
                    self.assertEqual(app_home.write(code, home=self.main), Refused("code root not local"))

    def test_neg_home_that_is_a_file_is_refused(self):
        path = os.path.join(self.base, "file")
        with open(path, "wb"):
            pass
        self.body(home=path)
        self.refused("home not a folder")

    def test_neg_home_inside_the_copy_is_refused(self):
        for home in (self.copy, self.folder("copies", "c1", "data"), self.folder("copies", "c1", "a", "b")):
            with self.subTest(home=home[-20:]):
                self.body(home=home)
                self.refused("home inside the copy")
        beside = self.folder("copies", "c10")  # same prefix, another folder
        self.body(home=beside)
        self.assertEqual(app_home.find(self.copy), Home(Path(beside), True))

    def test_neg_home_inside_the_copy_is_refused_through_a_junction_to_the_copy(self):
        import _winapi
        link = os.path.join(self.base, "link")
        _winapi.CreateJunction(self.copy, link)
        self.addCleanup(os.rmdir, link)
        self.body(home=self.folder("copies", "c1", "data"))
        self.refused("home inside the copy", code=link)

    def test_neg_home_inside_the_copy_is_refused_for_every_spelling_of_the_code_root(self):
        import _winapi
        link = os.path.join(self.base, "link")
        _winapi.CreateJunction(self.copy, link)
        self.addCleanup(os.rmdir, link)
        homes = (self.copy, self.folder("copies", "c1", "data"), self.folder("copies", "c1", "a", "b"))
        device = "\\\\?\\"
        for code in (device + self.copy, device + self.copy.upper(), device + link, "\\\\.\\" + self.copy,
                     self.copy.replace("\\", "/"), self.copy.lower(), self.copy + "\\"):
            for home in homes:
                with self.subTest(code=ascii(code)[-40:], home=home[-10:]):
                    self.assertEqual(app_home.write(code, home=home), Refused("home inside the copy"))
                    self.assertFalse(os.path.lexists(self.marker))
                    self.body(home=home)
                    self.refused("home inside the copy", code=code)
                    os.remove(self.marker)

    def test_device_form_of_the_code_root_works_for_a_home_outside(self):
        code = "\\\\?\\" + self.copy
        self.assertEqual(app_home.find(code), Home(Path(code), False))
        self.assertEqual(type(app_home.write(code, home=self.main)), Ok)
        for root in (code, self.copy):
            self.assertEqual(app_home.find(root), Home(Path(self.main), True))

    def test_neg_home_that_is_a_copy_itself_is_refused(self):
        other = self.folder("copies", "c2")
        self.assertEqual(type(app_home.write(other, home=self.main)), Ok)
        self.body(home=other)
        self.refused("home is a copy itself")

    def test_neg_bad_code_root_is_refused(self):
        path = os.path.join(self.base, "file")
        with open(path, "wb"):
            pass
        for code, reason in ((None, "code root type"), (7, "code root type"),
                             (os.fsencode(self.copy), "code root type"), ("", "code root not absolute"),
                             (".", "code root not absolute"), (Path("jarvis"), "code root not absolute"),
                             (os.path.join(self.base, "gone"), "code root missing"),
                             (self.copy + "\0", "code root missing"), (path, "code root not a folder")):
            with self.subTest(code=ascii(code)[-40:]):
                self.assertEqual(app_home.find(code), Refused(reason))
                self.assertEqual(app_home.write(code, home=self.main), Refused(reason))

    def test_neg_environment_does_not_redirect(self):
        names = ("JARVIS_HOME", "JARVIS_ROOT", "APP_HOME", "HOME", "USERPROFILE")
        with mock.patch.dict(os.environ, {name: self.main for name in names}):
            self.assertEqual(app_home.find(self.copy), Home(Path(self.copy), False))

    def test_neg_an_unexpected_error_is_a_refusal_without_its_text(self):
        with mock.patch.object(app_home, "_code", side_effect=RuntimeError(self.main)):
            self.refused("unexpected: RuntimeError")
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("unexpected: RuntimeError"))


class WriteTests(_Folders):
    def test_written_marker_is_found_and_a_second_write_changes_nothing(self):
        self.assertEqual(app_home.write(Path(self.copy), home=Path(self.main)), Ok(self.marker))
        self.assertEqual(app_home.find(self.copy), Home(Path(self.main), True))
        with mock.patch.object(app_home, "_create", side_effect=AssertionError("written again")):
            self.assertEqual(app_home.write(self.copy, home=self.main), Ok(self.marker))
        self.assertEqual(self.names(), [app_home.MARKER])

    def test_neg_a_home_that_find_refuses_is_never_written(self):
        for home, reason in ((None, "home type"), (os.fsencode(self.main), "home type"),
                             ("main", "home not a local absolute path"),
                             ("\\\\srv\\share", "home not a local absolute path"),
                             (os.path.join(self.base, "gone"), "home missing"),
                             (self.main + "\\", "home not canonical"), (self.copy, "home inside the copy"),
                             ("C:\\" + "a" * app_home.CAP, "marker too large")):
            with self.subTest(home=ascii(home)[-40:]):
                self.assertEqual(app_home.write(self.copy, home=home), Refused(reason))
                self.assertEqual(self.names(), [])

    def test_neg_existing_marker_is_never_replaced(self):
        other = self.folder("other")
        self.body(home=other)
        self.assertEqual(app_home.write(self.copy, home=self.main), Refused("marker names another home"))
        self.assertEqual(app_home.find(self.copy), Home(Path(other), True))
        self.raw(b"{")
        self.assertEqual(app_home.write(self.copy, home=self.main), Refused("marker bad json"))
        with open(self.marker, "rb") as src:
            self.assertEqual(src.read(), b"{")

    def test_neg_marker_that_appears_during_the_write_is_kept(self):
        real = os.link

        def late(src, dst):
            self.raw(b"theirs")
            real(src, dst)

        with mock.patch.object(app_home.os, "link", late):
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("write: FileExistsError"))
        with open(self.marker, "rb") as src:
            self.assertEqual(src.read(), b"theirs")
        self.assertEqual(self.names(), [app_home.MARKER])

    def test_neg_two_writers_that_name_each_other_never_both_succeed(self):
        other, real = self.folder("copies", "c2"), app_home._create
        inner = []

        def second_writer_first(path, data):
            if not inner:
                inner.append(None)
                inner[0] = app_home.write(other, home=self.copy)
            return real(path, data)

        with mock.patch.object(app_home, "_create", second_writer_first):
            self.assertEqual(app_home.write(self.copy, home=other), Refused("home is a copy itself"))
        self.assertEqual(type(inner[0]), Ok)
        self.assertEqual(self.names(), [])
        self.assertEqual(app_home.find(other), Home(Path(self.copy), True))

    def test_neg_a_failed_second_check_takes_the_new_marker_back(self):
        with mock.patch.object(app_home, "_marked_home", side_effect=(None, PermissionError("x"))):
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("unexpected: PermissionError"))
        self.assertEqual(self.names(), [])

    def second_check(self, act):
        """write() of the copy with act() run just before the second check -> its result."""
        real, calls = app_home._marked_home, []

        def check(code):
            calls.append(code)
            if len(calls) == 2:
                act()
            return real(code)

        with mock.patch.object(app_home, "_marked_home", check):
            got = app_home.write(self.copy, home=self.main)
        self.assertGreaterEqual(len(calls), 2)
        return got

    def test_failed_second_check_keeps_foreign_marker(self):
        other = self.folder("other")
        theirs = json.dumps({"schema": 1, "home": other}).encode("utf-8")
        for data, reason in ((theirs, "marker changed meanwhile"), (b"theirs", "marker bad json")):
            with self.subTest(reason):
                def swap(data=data):
                    os.remove(self.marker)
                    self.raw(data)

                self.assertEqual(self.second_check(swap), Refused(reason))
                with open(self.marker, "rb") as src:
                    self.assertEqual(src.read(), data)
                self.assertEqual(self.names(), [app_home.MARKER])
                os.remove(self.marker)

    def test_removed_marker_is_not_ok(self):
        self.assertEqual(self.second_check(lambda: os.remove(self.marker)), Refused("marker changed meanwhile"))
        self.assertEqual(self.names(), [])

    def test_neg_copy_folder_cannot_be_renamed_during_the_write(self):
        def rename():
            with self.assertRaises(PermissionError):
                os.rename(self.copy, self.copy + " away")

        self.assertEqual(self.second_check(rename), Ok(self.marker))
        self.assertEqual(self.names(), [app_home.MARKER])

    def test_second_writer_keeps_one_marker(self):
        for fails in (True, False):
            with self.subTest(first_writer_fails=fails):
                inner = []

                def second_writer(fails=fails, inner=inner):
                    inner.append(None)  # its own checks do not start a third one
                    inner[0] = app_home.write(self.copy, home=self.main)
                    if fails:
                        raise PermissionError("x")

                first = self.second_check(second_writer)
                self.assertEqual(inner, [Refused("another writer")])
                self.assertEqual(first, Refused("unexpected: PermissionError") if fails else Ok(self.marker))
                self.assertEqual(self.names(), [] if fails else [app_home.MARKER])
                self.assertEqual(app_home.write(self.copy, home=self.main), Ok(self.marker))
                self.assertEqual(app_home.find(self.copy), Home(Path(self.main), True))
                os.remove(self.marker)

    def test_neg_lock_that_cannot_be_opened_is_refused_and_a_leftover_one_is_not(self):
        lock = self.marker + ".lock"
        os.mkdir(lock)
        self.assertEqual(app_home.write(self.copy, home=self.main), Refused("write: PermissionError"))
        self.assertEqual(self.names(), [os.path.basename(lock)])
        os.rmdir(lock)
        with open(lock, "wb"):  # left by a power cut
            pass
        self.assertEqual(app_home.write(self.copy, home=self.main), Ok(self.marker))
        self.assertEqual(self.names(), [app_home.MARKER])

    @contextlib.contextmanager
    def fake_link(self, lock, target):
        """lock is a symlink to target, for a Windows that lets us make none."""
        import _winapi
        create, lstat = _winapi.CreateFile, os.lstat

        def opened(name, access, share, security, how, flags, template):
            follows = name == lock and not flags & 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT
            return create(target if follows else name, access, share, security, how, flags, template)

        def looked(path, *args, **kwargs):
            if path == lock:
                return mock.Mock(st_reparse_tag=stat.IO_REPARSE_TAG_SYMLINK)
            return lstat(path, *args, **kwargs)

        with mock.patch.object(_winapi, "CreateFile", opened), mock.patch.object(app_home.os, "lstat", looked):
            yield

    def test_neg_link_at_the_lock_path_is_refused_and_its_target_survives(self):
        lock, sentinel = self.marker + ".lock", os.path.join(self.base, "sentinel")
        with open(sentinel, "wb") as out:
            out.write(b"keep")

        def check():
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("lock is a link"))
            self.assertTrue(os.path.exists(sentinel), "the target of the link was deleted")
            with open(sentinel, "rb") as src:
                self.assertEqual(src.read(), b"keep")
            self.assertEqual(self.names(), [])

        with self.subTest("fake"), self.fake_link(lock, sentinel):
            check()
        try:
            os.symlink(sentinel, lock)
        except OSError:  # no right to make one: the fake above stands for it
            return
        with self.subTest("symlink"):
            check()

    def test_lock_link_not_followed(self):
        # the lock is deleted on close, so a followed link shows only while the lock is held
        lock, gone = self.marker + ".lock", os.path.join(self.base, "gone")
        seen = []
        with self.fake_link(lock, gone):
            looked = app_home.os.lstat

            def held(path, *args, **kwargs):
                if path == lock:
                    seen.append((os.path.exists(lock), os.path.exists(gone)))
                return looked(path, *args, **kwargs)

            with mock.patch.object(app_home.os, "lstat", held):
                self.assertEqual(app_home.write(self.copy, home=self.main), Refused("lock is a link"))
        self.assertEqual(seen, [(True, False)])
        self.assertEqual(self.names(), [])

    def test_neg_dangling_link_at_the_lock_path_creates_no_target(self):
        lock, gone = self.marker + ".lock", os.path.join(self.base, "gone")

        def check():
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("lock is a link"))
            self.assertFalse(os.path.lexists(gone))
            self.assertEqual(self.names(), [])

        with self.subTest("fake"), self.fake_link(lock, gone):
            check()
        try:
            os.symlink(gone, lock)
        except OSError:  # no right to make one: the fake above stands for it
            return
        with self.subTest("symlink"):
            check()

    def test_neg_junction_at_the_lock_path_is_refused_and_its_target_survives(self):
        import _winapi
        lock, target = self.marker + ".lock", self.folder("target")
        _winapi.CreateJunction(target, lock)
        self.addCleanup(os.rmdir, lock)
        self.assertEqual(app_home.write(self.copy, home=self.main), Refused("write: PermissionError"))
        self.assertTrue(os.path.isdir(target))
        self.assertEqual(self.names(), [os.path.basename(lock)])

    def test_failed_removal_keeps_the_first_reason(self):
        def marked_home():
            with open(os.path.join(self.main, app_home.MARKER), "wb"):
                pass

        def broken():
            raise RuntimeError(self.main)

        for act, reason in ((broken, "unexpected: RuntimeError"), (marked_home, "home is a copy itself")):
            with self.subTest(reason), contextlib.ExitStack() as held:
                def fail(act=act, held=held):
                    held.enter_context(open(self.marker, "rb"))  # a reader: Windows refuses the removal
                    act()

                self.assertEqual(self.second_check(fail),
                                 Refused(f"{reason}; marker not removed: PermissionError"))
                self.assertEqual(self.names(), [app_home.MARKER])
            os.remove(self.marker)

    def test_neg_two_writers_in_step_never_both_succeed(self):
        other, real, got = self.folder("copies", "c2"), app_home._create, {}
        passed = []
        step = threading.Barrier(2, timeout=60)  # a hang guard only

        def in_step(path, data):
            step.wait()  # both passed the first check
            passed.append((path, 1))
            made = real(path, data)
            step.wait()  # both markers are there
            passed.append((path, 2))
            return made

        def run(code, home):
            got[code] = app_home.write(code, home=home)

        with mock.patch.object(app_home, "_create", in_step):
            threads = [threading.Thread(target=run, args=pair)
                       for pair in ((self.copy, other), (other, self.copy))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(passed), sorted(
            (os.path.join(code, app_home.MARKER), n) for code in (self.copy, other) for n in (1, 2)))
        # The slower one may still succeed: by then the faster one has taken its own marker back.
        done = [code for code in (self.copy, other) if type(got[code]) is Ok]
        self.assertLess(len(done), 2, got)
        for code in (self.copy, other):
            with self.subTest(code=code[-2:]):
                if code in done:
                    self.assertEqual(os.listdir(code), [app_home.MARKER])
                else:
                    self.assertEqual(got[code], Refused("home is a copy itself"))
                    self.assertEqual(os.listdir(code), [])

    def test_neg_failed_write_leaves_no_marker_and_no_rest(self):
        with mock.patch.object(app_home.os, "fsync", side_effect=OSError(28, "full")):
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("write: OSError"))
        self.assertEqual(self.names(), [])
        with mock.patch.object(app_home.tempfile, "NamedTemporaryFile", side_effect=PermissionError):
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("write: PermissionError"))
        self.assertEqual(self.names(), [])

    def test_rest_of_a_killed_write_goes_with_the_next_one_and_other_files_stay(self):
        others = [f"x{app_home.MARKER}.12.tmp", f"{app_home.MARKER}.tmp", f"{app_home.MARKER}.123.{'0a' * 16}.tmp"]
        for name in others:
            Path(self.copy, name).write_bytes(b"{")
        killed = ("import os, sys; from jarvis import app_home; os.fsync = lambda fd: os._exit(9); "
                  "app_home.write(sys.argv[1], home=sys.argv[2])")
        run = subprocess.run([sys.executable, "-c", killed, self.copy, self.main], timeout=60,
                             cwd=Path(__file__).resolve().parents[1], capture_output=True)
        self.assertEqual((run.returncode, run.stderr), (9, b""))
        self.assertEqual(sorted(os.listdir(self.copy)), sorted(others))  # its own rest went with it
        self.assertIsInstance(app_home.write(self.copy, home=self.main), Ok)
        self.assertEqual(sorted(os.listdir(self.copy)), sorted([app_home.MARKER, *others]))

    def test_rest_that_cannot_go_does_not_stop_the_marker(self):
        rest = f"{app_home.MARKER}.123.{'0a' * 16}.tmp"
        with open(os.path.join(self.copy, rest), "wb"):  # open: Windows refuses to remove it
            self.assertIsInstance(app_home.write(self.copy, home=self.main), Ok)
        self.assertEqual(sorted(os.listdir(self.copy)), sorted([app_home.MARKER, rest]))


if __name__ == "__main__":
    unittest.main()
