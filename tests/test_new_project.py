"""New project repositories: every folder lives beneath TEMP."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jarvis import new_project
from jarvis.new_project import Refused, create
from jarvis.trusted_exec import TrustedExecutable, resolve_trusted_executable
from jarvis.write_stage import StageError


class NewProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.parent = self.home / "projects"

    def refused_early(self, parent, name, reason):
        """Refused with this reason before anything could touch the disk."""
        with patch.object(new_project, "StageManager") as manager:
            self.assertEqual(create(parent, name), Refused(reason))
        manager.assert_not_called()
        self.assertEqual(os.listdir(self.home), [])

    def test_name_that_leaves_the_parent_is_refused(self):
        for name in ("..", ".", "../out", "..\\out", "a/b", "a\\b", "\\out", "/out",
                     "C:out", "C:\\out", "\\\\server\\share", "shop:stream"):
            with self.subTest(name):
                self.refused_early(self.parent, name, "name")

    def test_existing_folder_is_refused(self):
        folder = self.parent / "shop"
        folder.mkdir(parents=True)
        (folder / "mine.txt").write_text("keep", encoding="utf-8")
        self.assertEqual(create(self.parent, "shop"), Refused("not_created"))
        self.assertEqual(os.listdir(folder), ["mine.txt"])
        self.assertEqual((folder / "mine.txt").read_text(encoding="utf-8"), "keep")

    def test_reserved_windows_name_is_refused(self):
        for name in ("CON", "nul", "Aux.txt", "prn .x", "COM1", "lpt9.log", "COM\u00b9", "CONIN$"):
            with self.subTest(name):
                self.refused_early(self.parent, name, "name")

    def test_name_that_would_need_a_repair_is_refused(self):
        for name in ("", " ", " shop", "shop ", "shop.", "shop\n", "sh\0op", "sh\u202eop",
                     "shop*", "SHOP~1", ".git", "-shop", "%TEMP%", "\ud800", "x" * 81):
            with self.subTest(name):
                self.refused_early(self.parent, name, "name")

    def test_name_of_another_type_is_refused(self):
        class Text(str):
            pass

        for name in (Text("shop"), None, 7, b"shop", Path("shop")):
            with self.subTest(repr(name)):
                self.refused_early(self.parent, name, "name")

    def test_parent_of_another_type_is_refused(self):
        for parent in (str(self.parent), None, 7, b"C:\\x"):
            with self.subTest(repr(parent)):
                self.refused_early(parent, "shop", "place")

    def test_parent_that_is_not_a_plain_local_folder_path_is_refused(self):
        for parent in (Path("projects"), Path("\\projects"), Path("C:projects"),
                       Path("\\\\server\\share\\x"), Path("\\\\?\\C:\\x")):
            with self.subTest(str(parent)):
                self.refused_early(parent, "shop", "place")

    def test_parent_that_climbs_is_refused(self):
        self.assertEqual(create(self.parent / ".." / "other", "shop"), Refused("not_created"))
        self.assertEqual(os.listdir(self.home), [])

    def test_longest_and_near_miss_names_are_accepted(self):
        for name in ("x" * 80, "Console", "com10", "R&D (v1.2) #3"):
            with self.subTest(name), patch.object(new_project, "StageManager") as manager:
                create(self.parent, name)
                manager.return_value.create_repo.assert_called_once_with(self.parent / name)

    def test_failure_to_create_is_refused_not_raised(self):
        for error in (StageError("no git"), OSError("disk"), ValueError("path")):
            with self.subTest(type(error).__name__), patch.object(
                    new_project, "StageManager", side_effect=error):
                self.assertEqual(create(self.parent, "shop"), Refused("not_created"))
        self.parent.write_text("a file, not a folder", encoding="utf-8")
        self.assertEqual(create(self.parent, "shop"), Refused("not_created"))

    def test_runtime_error_from_path_refused(self):
        with patch.object(Path, "resolve", side_effect=RuntimeError("symlink loop")) as resolve:
            self.assertEqual(create(self.parent, "shop"), Refused("not_created"))
        resolve.assert_called()
        self.assertEqual(os.listdir(self.home), [])

    def test_git_that_changed_after_it_was_found_is_refused_not_raised(self):
        git = resolve_trusted_executable("git", workspace=(self.home,))
        other = TrustedExecutable(git.path, (0, 0, 0, 0))
        with patch("jarvis.write_stage.resolve_trusted_executable", return_value=other):
            self.assertEqual(create(self.parent, "shop"), Refused("not_created"))

    def test_new_repo_has_a_first_commit(self):
        git = resolve_trusted_executable("git", workspace=(self.home,))

        def ask(*args):
            return subprocess.run(
                [git.argv0(workspace=(self.home,)), "-C", str(path), *args],
                env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
                capture_output=True, check=True).stdout.decode("utf-8").strip()

        # The first project also makes the parent folder.
        path = create(self.parent, "M\u00fc\u015fteri Takip")
        self.assertEqual(path, self.parent / "M\u00fc\u015fteri Takip")
        self.assertEqual(Path(ask("rev-parse", "--show-toplevel")), path)
        self.assertEqual(ask("rev-list", "--count", "HEAD"), "1")
        self.assertEqual(ask("ls-tree", "-r", "HEAD"), "")
        self.assertEqual(ask("status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
