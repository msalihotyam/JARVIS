"""E2CORE1: the instant view decision. Temp folders only."""

import os
import tempfile
import unittest
from unittest import mock

from jarvis.face.holo_view import Refused, View, open_view


class _Str(str):
    pass


class HoloViewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.root = os.path.join(self.tmp, "out")
        os.mkdir(self.root)
        for folder, name in ((self.root, "a.md"), (self.root, "a.csv"), (self.root, "a.svg"),
                             (self.root, "a.html"), (self.tmp, "secret.md")):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                f.write("x")

    def _refused(self, reason, kind="text", name="a.md", root=None, current=None):
        got = open_view(current, kind, name, self.root if root is None else root)
        self.assertEqual(got, Refused(reason))

    def test_each_kind_shows_its_file(self):
        for kind, name in (("text", "a.md"), ("table", "a.csv"), ("image", "a.svg")):
            with self.subTest(kind=kind):
                path = os.path.realpath(os.path.join(self.root, name))
                self.assertEqual(open_view(None, kind, name, self.root), View(kind, path))

    def test_neg_unknown_kind_refused(self):
        for kind in ("hologram", "", "TEXT", _Str("text"), ["text"], None):
            with self.subTest(kind=kind):
                self._refused("unknown_kind", kind=kind)

    def test_neg_path_outside_outputs_refused(self):
        outside = os.path.join(self.tmp, "secret.md")
        for name in (outside, "..\\secret.md", "../secret.md", "sub\\..\\a.md", "a.md:x.md", _Str("a.md"), None):
            with self.subTest(name=name):
                self._refused("bad_name", name=name)

    def test_neg_link_leading_outside_refused(self):
        other = os.path.join(self.tmp, "other")
        os.mkdir(other)
        link = os.path.join(self.root, "link.md")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(other, link)
            self.addCleanup(os.rmdir, link)
        else:
            os.symlink(other, link)
        self._refused("outside_outputs", name="link.md")

    def test_neg_wrong_suffix_refused(self):
        self._refused("kind_mismatch", name="a.html")
        self._refused("kind_mismatch", kind="table", name="a.md")
        self._refused("kind_mismatch", name="a.MD")

    def test_neg_resolved_file_of_another_kind_refused(self):
        real = os.path.realpath

        def to_html(path, **kw):  # a.md is a link to a.html
            return real(path[:-3] + ".html" if path.endswith("a.md") else path, **kw)

        with mock.patch("os.path.realpath", side_effect=to_html):
            self._refused("kind_mismatch")

    def test_neg_bad_root_refused_before_any_file_access(self):
        with mock.patch("os.path.realpath", side_effect=AssertionError("file system touched")):
            for root in ("", "out", "\\\\server\\share", "//server/share", "/\\server\\share", "\\/server/share", _Str(self.root), 7):
                with self.subTest(root=root):
                    self._refused("bad_root", root=root)

    @unittest.skipUnless(os.name == "nt", "only Windows paths have a drive")
    def test_driveless_root_refused(self):
        # Python 3.12 and older call these absolute; the newer answer would hide a missing drive check.
        with mock.patch("os.path.isabs", return_value=True), \
                mock.patch("os.path.realpath", side_effect=AssertionError("file system touched")):
            for root in ("\\out", "/out", "\\", "/"):
                with self.subTest(root=root):
                    self._refused("bad_root", root=root)

    def test_neg_missing_file_refused(self):
        self._refused("not_found", name="gone.md")
        self._refused("not_found", root=os.path.join(self.tmp, "no-root"))

    def test_neg_unreadable_refused(self):
        for error in (PermissionError("denied"), ValueError("bad")):
            with self.subTest(error=error), mock.patch("os.path.realpath", side_effect=error):
                self._refused("unreadable")

    def test_neg_folder_refused(self):
        os.mkdir(os.path.join(self.root, "dir.md"))
        self._refused("not_a_file", name="dir.md")

    def test_one_view_at_a_time(self):
        first = open_view(None, "text", "a.md", self.root)
        self.assertIs(type(first), View)
        self._refused("already_open", current=first)
        self._refused("already_open", kind="table", name="a.csv", current=first)
        self.assertIs(type(open_view(None, "table", "a.csv", self.root)), View)  # closed again


if __name__ == "__main__":
    unittest.main()
