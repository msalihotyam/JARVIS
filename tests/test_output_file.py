"""CHATFILEREAD1: jarvis/output_file.py, one output name to bytes and bytes to one free name.

Temp folders only. Races are played by a patched os call, never by timing.
"""

import ast
import builtins
import os
import stat
import tempfile
import types
import unittest
import _winapi
from pathlib import Path
from unittest import mock

from jarvis import output_file as of
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

SOURCE = Path(of.__file__).read_text(encoding="utf-8")
KINDS = (".csv", ".md", ".html", ".svg", ".docx", ".xlsx")
R = of.Refused


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))  # TEMP itself may be a short 8.3 name
        self.root = self.base / "out"
        self.root.mkdir()

    def put(self, name, data=b"a,b\n", folder=None):
        path = (folder or self.root) / name
        path.write_bytes(data)
        return path

    def names(self):
        return sorted(os.listdir(self.root))

    def patched_stat(self, target, **change):
        """os.lstat with some fields of one path changed: the injected stand-in for a link."""
        real = os.lstat

        def lstat(path, *a, **k):
            info = real(path, *a, **k)
            if os.path.normcase(path) != os.path.normcase(str(target)):
                return info
            fields = {n: getattr(info, n) for n in dir(info) if n.startswith("st_")}
            return types.SimpleNamespace(**{**fields, **change})
        return mock.patch.object(of.os, "lstat", lstat)


class NameTests(Case):
    """The file is there where the machine allows it, so only the name rule can refuse."""

    def refused(self, *names):
        def check(name):
            with mock.patch.object(of.os, "lstat", side_effect=AssertionError("touched the disk")):
                self.assertEqual(of.read(str(self.root), name), R(of.BAD_NAME))
                self.assertEqual(of.save(str(self.root), name, b"x"), R(of.BAD_NAME))
        each(self, names, check)
        self.assertEqual(self.names(), [])

    def test_name_with_path_refused(self):
        self.put("a.csv", folder=self.base)
        self.refused("..\\a.csv", "../a.csv", "sub\\a.csv", "sub/a.csv", "C:a.csv", "\\a.csv",
                     str(self.base / "a.csv"), "\\\\host\\share\\a.csv", "\\\\?\\C:\\a.csv")

    def test_dotdot_refused(self):
        self.refused("..", ".", "..csv", "a..csv", "..\\..\\a.csv")

    def test_unknown_ending_refused(self):
        self.refused("a", "", ".csv", "a.exe", "a.csv.lnk", "a.CSV", "a.htm", "a.url")

    def test_reserved_name_refused(self):
        self.refused("CON.csv", "nul.md", "COM1.html", "lpt9.svg", "aux.x.docx", "PRN.xlsx")

    def test_trailing_dot_or_space_refused(self):
        self.refused("a.csv.", "a.csv ", " a.csv", ".a.csv")

    def test_stream_name_refused(self):
        self.refused("a.csv:x", "a.csv::$DATA", "a:x.csv")

    def test_hostile_names_refused(self):
        self.refused(*HOSTILE_PATH_PARTS)
        # The dotless i is a Turkish letter the rule allows; it must stay in the list to be left out.
        self.assertIn("\u0131", HOSTILE_TEXT)
        self.refused(*(text + ".csv" for text in HOSTILE_TEXT if text != "\u0131"))

    def test_only_the_number_of_a_taken_name_is_allowed(self):
        for name in ("r (2).md", "r (99).md", "a" * 93 + " (2).md"):
            with self.subTest(name=name):
                self.put(name, b"numbered")
                self.assertEqual(of.read(self.root, name), b"numbered")
                self.assertEqual(of.save(self.root, name, b"numbered"), str(self.root / name))
                os.unlink(self.root / name)
        self.refused("r (1).md", "r (0).md", "r (02).md", "r (100).md", "r(2).md", "r (2) (2).md",
                     "r (2)x.md", "(2).md", " (2).md", "CON (2).md", "..\\r (2).md", "r. (2)",
                     "r (\u0662).md", "r (2).exe", "r (2).MD", "a" * 94 + " (2).md")

    def test_name_of_another_type_refused(self):
        self.refused(None, b"a.csv", 7, Path("a.csv"), ["a.csv"], True)


class ReadTests(Case):
    def read(self, name="a.csv", root=None):
        return of.read(str(root or self.root), name)

    def link(self, at, target, folder=False):
        try:
            os.symlink(target, at, target_is_directory=folder)
        except OSError:
            self.skipTest("no symlink right on this machine")

    def test_read_ok_six_kinds(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                data = b"\x00\r\n\x1a" + kind.encode()  # binary: no newline or ctrl-Z handling
                self.put("Rapor 1" + kind, data)
                self.assertEqual(self.read("Rapor 1" + kind), data)
                self.assertEqual(of.read(self.root, "Rapor 1" + kind), data)  # a Path works too

    def test_empty_file_and_full_cap_are_read(self):
        self.put("a.csv", b"")
        self.assertEqual(self.read(), b"")
        os.truncate(self.root / "a.csv", of.MAX_BYTES)
        self.assertEqual(len(self.read()), of.MAX_BYTES)

    def test_no_root_refused(self):
        for root in (None, str(self.base / "nope"), 7, b"x"):
            with self.subTest(root=type(root).__name__):
                self.assertEqual(of.read(root, "a.csv"), R(of.NOT_AVAILABLE))
        with self.assertRaises(TypeError):
            of.read(name="a.csv")  # no default root

    def test_root_that_is_a_file_or_relative_refused(self):
        self.put("a.csv")
        self.assertEqual(self.read(root=self.root / "a.csv"), R(of.NOT_PLAIN))
        for root in (".", "", "tests"):
            self.assertEqual(of.read(root, "a.csv"), R(of.NOT_PLAIN))
        self.assertEqual(of.read("C:\\a\x00b", "a.csv"), R(of.FAILED))

    def test_link_file_refused(self):
        self.link(self.root / "a.csv", self.put("b.csv", folder=self.base))
        self.assertEqual(self.read(), R(of.NOT_PLAIN))
        self.link(self.root / "c.csv", self.base / "nowhere.csv")
        self.assertEqual(self.read("c.csv"), R(of.NOT_PLAIN))  # not "gone"

    def test_link_file_refused_by_injected_stat(self):
        path = self.put("a.csv")
        with self.patched_stat(path, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT):
            self.assertEqual(self.read(), R(of.NOT_PLAIN))

    def test_real_path_that_differs_refused(self):
        path, other = self.put("a.csv"), self.put("b.csv")
        real = os.path.realpath
        with mock.patch.object(of.os.path, "realpath",
                               lambda p, **k: str(other) if p == str(path) else real(p, **k)):
            self.assertEqual(self.read(), R(of.NOT_PLAIN))

    def test_junction_root_refused(self):
        self.put("a.csv")
        (self.root / "sub").mkdir()
        self.put("a.csv", folder=self.root / "sub")
        link = self.base / "j"
        _winapi.CreateJunction(str(self.root), str(link))
        self.addCleanup(os.rmdir, link)
        self.assertEqual(self.read(root=link), R(of.NOT_PLAIN))
        self.assertEqual(self.read(root=link / "sub"), R(of.NOT_PLAIN))  # a junction higher up
        self.assertEqual(of.save(str(link), "n.csv", b"x"), R(of.NOT_PLAIN))
        self.assertEqual(self.names(), ["a.csv", "sub"])

    def test_junction_root_refused_by_injected_stat(self):
        self.put("a.csv")
        with self.patched_stat(self.root, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT):
            self.assertEqual(self.read(), R(of.NOT_PLAIN))

    def test_hard_link_refused(self):
        os.link(self.put("b.csv", folder=self.base), self.root / "a.csv")
        self.assertEqual(self.read(), R(of.NOT_PLAIN))

    def test_directory_refused(self):
        (self.root / "a.csv").mkdir()
        self.assertEqual(self.read(), R(of.NOT_PLAIN))

    def test_too_large_refused_before_read(self):
        os.truncate(self.put("a.csv"), of.MAX_BYTES + 1)
        with mock.patch.object(builtins, "open", side_effect=AssertionError("opened")):
            self.assertEqual(self.read(), R(of.TOO_LARGE))

    def test_grown_file_refused(self):
        path, real, sizes = self.put("a.csv"), os.fstat, []

        def fstat(fd):
            os.truncate(path, of.MAX_BYTES + 50)
            sizes.append(real(fd).st_size)
            return real(fd)
        with mock.patch.object(of.os, "fstat", fstat):
            self.assertEqual(self.read(), R(of.TOO_LARGE))
        self.assertEqual(sizes, [of.MAX_BYTES + 50])  # it really grew after the first check

    def test_read_of_a_grown_file_stops_at_the_cap(self):
        path, real, got = self.put("a.csv"), open, []

        def spy(*a, **k):
            handle = real(*a, **k)
            os.truncate(path, of.MAX_BYTES + 50)
            raw = handle.read

            def read(*size):
                got.append(raw(*size))
                return got[-1]
            handle = mock.MagicMock(wraps=handle)
            handle.__enter__.return_value = handle
            handle.__exit__.side_effect = lambda *e: handle.close() and None
            handle.read = read
            return handle
        with mock.patch.object(builtins, "open", spy):
            self.assertEqual(self.read(), R(of.TOO_LARGE))
        self.assertEqual([len(g) for g in got], [of.MAX_BYTES + 1])

    def test_swapped_file_refused(self):
        path, other, real = self.put("a.csv"), self.put("b.csv", b"evil"), open

        def swap(*a, **k):
            os.replace(other, path)
            return real(*a, **k)
        with mock.patch.object(builtins, "open", swap):
            self.assertEqual(self.read(), R(of.CHANGED))

    def test_only_missing_is_gone(self):
        self.assertEqual(self.read(), R(of.GONE))
        self.put("a.csv")
        with mock.patch.object(builtins, "open", side_effect=FileNotFoundError):  # deleted just now
            self.assertEqual(self.read(), R(of.GONE))
        self.assertNotEqual(self.read(root=self.base / "nope"), R(of.GONE))

    def test_access_error_is_not_gone(self):
        path = self.put("a.csv")
        real = os.lstat
        for error in (PermissionError(13, "x"), OSError(22, "x"), NotADirectoryError(20, "x")):
            def lstat(p, *a, **k):
                if p == str(path):
                    raise error
                return real(p, *a, **k)
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(of.os, "lstat", lstat):
                    self.assertEqual(self.read(), R(of.FAILED))
                with mock.patch.object(builtins, "open", side_effect=error):
                    self.assertEqual(self.read(), R(of.FAILED))


class SaveTests(Case):
    def save(self, name="a.csv", data=b"new"):
        return of.save(str(self.root), name, data)

    def path(self, name):
        return str(self.root / name)

    def test_save_writes_the_bytes_under_the_name(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                self.assertEqual(self.save("Rapor" + kind, b"\r\n\x00"), self.path("Rapor" + kind))
                self.assertEqual((self.root / ("Rapor" + kind)).read_bytes(), b"\r\n\x00")
        self.assertEqual(self.names(), sorted("Rapor" + kind for kind in KINDS))  # no .part left
        self.assertEqual(of.read(self.root, "Rapor.csv"), b"\r\n\x00")

    def test_save_without_a_folder_refused(self):
        self.assertEqual(of.save(None, "a.csv", b"x"), R(of.NOT_AVAILABLE))
        self.assertEqual(of.save(self.base / "nope", "a.csv", b"x"), R(of.NOT_AVAILABLE))
        self.assertFalse((self.base / "nope").exists())  # it creates no folder

    def test_save_of_not_bytes_refused(self):
        each(self, ("x", None, bytearray(b"x"), 3),
             lambda data: self.assertEqual(self.save(data=data), R(of.BAD_DATA)))
        self.assertEqual(self.names(), [])

    def test_save_over_the_cap_refused(self):
        self.assertEqual(self.save(data=b"x" * (of.MAX_BYTES + 1)), R(of.TOO_LARGE))
        self.assertEqual(self.names(), [])
        self.assertEqual(self.save(data=b"x" * of.MAX_BYTES), self.path("a.csv"))

    def test_save_never_overwrites(self):
        self.put("a.csv", b"old")
        (self.root / "a (2).csv").mkdir()  # a folder takes a name too
        os.truncate(self.put("a (3).csv"), of.MAX_BYTES + 1)  # and a file that is not readable here
        self.assertEqual(self.save(), self.path("a (4).csv"))
        self.assertEqual((self.root / "a.csv").read_bytes(), b"old")
        self.assertEqual((self.root / "a (3).csv").stat().st_size, of.MAX_BYTES + 1)

    def test_name_taken_during_the_write_is_not_overwritten(self):
        real, first = os.rename, []

        def rename(src, dst):
            if not first:
                first.append(dst)
                self.put("a.csv", b"other")
            return real(src, dst)
        with mock.patch.object(of.os, "rename", rename):
            self.assertEqual(self.save(), self.path("a (2).csv"))
        self.assertEqual((self.root / "a.csv").read_bytes(), b"other")
        self.assertEqual(self.names(), ["a (2).csv", "a.csv"])

    def test_same_bytes_reused(self):
        self.put("a.csv", b"old")
        self.assertEqual(self.save(), self.path("a (2).csv"))
        with mock.patch.object(of, "_create", side_effect=AssertionError("written again")):
            self.assertEqual(self.save(), self.path("a (2).csv"))
            self.assertEqual(self.save(data=b"old"), self.path("a.csv"))
        self.assertEqual(self.names(), ["a (2).csv", "a.csv"])

    def test_permission_error_is_not_no_free_name(self):
        real, asked = os.lstat, []

        def lstat(path, *a, **k):
            if str(path).endswith(".csv"):
                asked.append(os.path.basename(path))
                raise PermissionError(13, "x")
            return real(path, *a, **k)
        with mock.patch.object(of.os, "lstat", lstat):
            self.assertEqual(self.save(), R(of.FAILED))
        self.assertEqual((asked, self.names()), (["a.csv"], []))  # no second name is tried

    def test_permission_error_after_a_taken_name_is_failed(self):
        self.put("a.csv", b"old")
        real = open

        def deny(path, *a, **k):
            if str(path).endswith("a (2).csv"):
                raise PermissionError(13, "x")
            return real(path, *a, **k)
        self.put("a (2).csv", b"locked")
        with mock.patch.object(builtins, "open", deny):
            self.assertEqual(self.save(), R(of.FAILED))
        self.assertEqual(self.names(), ["a (2).csv", "a.csv"])

    def test_equal_file_during_write_reused(self):
        real = os.rename

        def rename(src, dst):
            self.put("a.csv", b"new")
            return real(src, dst)
        with mock.patch.object(of.os, "rename", rename):
            self.assertEqual(self.save(), self.path("a.csv"))
        self.assertEqual(self.names(), ["a.csv"])  # no "a (2).csv" and no .part

    def test_numbered_name_can_be_read_back(self):
        self.put("r (2).csv", b"old")
        self.assertEqual(self.save("r (2).csv"), self.path("r (3).csv"))
        self.assertEqual(of.read(self.root, "r (3).csv"), b"new")
        self.assertEqual(self.save("r (2).csv"), self.path("r (3).csv"))  # and it is reused
        self.assertEqual(self.names(), ["r (2).csv", "r (3).csv"])

    def test_the_last_number_has_no_next_name(self):
        self.put("r (99).csv", b"old")
        self.assertEqual(self.save("r (99).csv"), R(of.NO_FREE_NAME))
        self.assertEqual(self.names(), ["r (99).csv"])

    def test_save_stops_after_99(self):
        self.put("a.csv", b"old")
        for n in range(2, 99):
            self.put("a (%d).csv" % n, b"old")
        self.assertEqual(self.save(), self.path("a (99).csv"))
        self.assertEqual(self.save(data=b"third"), R(of.NO_FREE_NAME))
        self.assertEqual(len(self.names()), 99)

    def test_suffix_that_makes_the_name_too_long_refused(self):
        name = "a" * 96 + ".csv"
        self.assertEqual(self.save(name), self.path(name))
        self.assertEqual(self.save(name, b"other"), R(of.NO_FREE_NAME))
        self.assertEqual(self.names(), [name])

    def test_half_write_leaves_nothing(self):
        for call in ("fsync", "rename"):
            seen = []

            def fail(*a):
                seen.append(self.names())
                raise OSError(28, "disk full")
            with self.subTest(call=call), mock.patch.object(of.os, call, fail):
                self.assertEqual(self.save(), R(of.FAILED))
                self.assertEqual(self.names(), [])
            self.assertEqual([[n.endswith(".part") for n in names] for names in seen], [[True]])

    def test_half_write_that_cannot_be_removed_does_not_look_complete(self):
        with mock.patch.object(of.os, "fsync", side_effect=OSError(28, "x")), \
                mock.patch.object(of.os, "unlink", side_effect=PermissionError(13, "x")):
            self.assertEqual(self.save(), R(of.FAILED))
        self.assertRegex("|".join(self.names()), r"\A[0-9a-f]{32}\.part\Z")
        self.assertEqual(of.read(self.root, self.names()[0]), R(of.BAD_NAME))

    def test_a_part_file_of_someone_else_is_not_touched(self):
        self.put("0f.part", b"theirs")
        with mock.patch.object(of.uuid, "uuid4", return_value=types.SimpleNamespace(hex="0f")):
            self.assertEqual(self.save(), R(of.FAILED))
        self.assertEqual((self.root / "0f.part").read_bytes(), b"theirs")
        self.assertEqual(self.names(), ["0f.part"])


class ModuleTests(unittest.TestCase):
    def test_codes_are_the_closed_set(self):
        constants = {v for k, v in vars(of).items() if k.isupper() and isinstance(v, str)}
        self.assertEqual(constants, of.CODES)
        self.assertEqual(len(of.CODES), 9)
        args = {ast.unparse(n.args[0]) for n in ast.walk(ast.parse(SOURCE))
                if isinstance(n, ast.Call) and ast.unparse(n.func) == "Refused"}
        self.assertEqual({a for a in args if not a.isupper()}, {"missing"})  # no literal code

    def test_the_cap_is_the_cap_of_brain_out(self):
        self.assertEqual(of.MAX_BYTES, 2 * 1024 * 1024)

    def test_no_name_in_a_repr(self):
        got = of.read(None, "gizli rapor.csv")
        self.assertEqual(repr(got), "Refused(code='not_available')")

    def test_imports_and_no_default_path(self):
        tree = ast.parse(SOURCE)
        plain = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        others = {(n.module, a.name) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        self.assertEqual(plain, {"os", "re", "stat", "uuid"})
        self.assertEqual({p for p in others if p[0].startswith("jarvis")},
                         {("jarvis.brain_out", n) for n in
                          ("MAX_NAME", "MAX_SUFFIX", "MAX_TEXT_BYTES", "name_refusal")})
        for word in ("DEFAULT_ROOT", "environ", "expanduser", "home(", "getcwd", "print(", "logging"):
            self.assertNotIn(word, SOURCE)


if __name__ == "__main__":
    unittest.main()
