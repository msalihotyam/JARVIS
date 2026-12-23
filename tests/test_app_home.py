"""E7HOME1: jarvis.app_home finds and writes the home marker of a stored copy (temp folders only)."""
import json
import os
import shutil
import stat
import tempfile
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

    def names(self):
        return sorted(os.listdir(self.copy))


class FindTests(_Folders):
    def refused(self, reason, code=None):
        self.assertEqual(app_home.find(self.copy if code is None else code), Refused(reason))

    def test_no_marker_gives_todays_root(self):
        today = Path(app_home.__file__).resolve().parents[1]  # jarvis/settings.py PROJECT_ROOT
        self.assertEqual(app_home.find(today), Home(today, False))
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
            "deep": (b"[" * 4000, None),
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
                got = app_home.find(self.copy)
                self.assertIs(type(got), Refused)
                if reason:
                    self.assertEqual(got.reason, reason)

    def test_neg_marker_of_exactly_the_cap_is_read_and_one_byte_more_is_not(self):
        good = json.dumps({"schema": 1, "home": self.main}).encode("utf-8")
        self.raw(good.ljust(app_home.CAP))
        self.assertEqual(app_home.find(self.copy), Home(Path(self.main), True))
        self.raw(good.ljust(app_home.CAP + 1))
        self.refused("marker too large")

    def test_neg_a_huge_marker_is_not_read_whole(self):
        self.raw(b" " * (app_home.CAP * 4))
        with open(self.marker, "rb") as src:
            with mock.patch.object(app_home, "open", return_value=src, create=True), \
                    mock.patch.object(app_home, "_parse", side_effect=lambda raw, code: str(len(raw))):
                self.assertEqual(app_home._marked_home(self.copy), str(app_home.CAP + 1))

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
        with mock.patch.object(app_home.os.path, "realpath", side_effect=AssertionError("asked")):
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
        self.body(home=link)
        self.refused("home not canonical")

    def test_neg_mapped_drive_home_is_refused(self):
        with mock.patch.object(app_home.os.path, "realpath", return_value="\\\\srv\\share\\main"):
            with self.assertRaisesRegex(app_home._Refuse, "home not canonical"):
                app_home._home("Z:\\main", self.copy)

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
        real = os.rename

        def late(src, dst):
            self.raw(b"theirs")
            real(src, dst)

        with mock.patch.object(app_home.os, "rename", late):
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("write: FileExistsError"))
        with open(self.marker, "rb") as src:
            self.assertEqual(src.read(), b"theirs")
        self.assertEqual(self.names(), [app_home.MARKER])

    def test_neg_failed_write_leaves_no_marker_and_no_rest(self):
        with mock.patch.object(app_home.os, "fsync", side_effect=OSError(28, "full")):
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("write: OSError"))
        self.assertEqual(self.names(), [])
        with mock.patch.object(app_home, "open", side_effect=PermissionError, create=True):
            self.assertEqual(app_home.write(self.copy, home=self.main), Refused("write: PermissionError"))
        self.assertEqual(self.names(), [])


if __name__ == "__main__":
    unittest.main()
