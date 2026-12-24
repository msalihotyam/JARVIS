"""E7PACK1: cleanup of old face_pack zips (dev/face_pack/prune.py).

Every test works in its own TemporaryDirectory and sets file times itself.
"""

import _winapi
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dev.face_pack import build as fp
from dev.face_pack import prune as pr

OUT = "build/face_pack"


def zip_name(number):
    return f"face_pack_{number:012x}.zip"


class PruneCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "repo"
        self.folder = self.root / "build" / "face_pack"
        self.folder.mkdir(parents=True)

    def put(self, name, age, folder=None):
        """A file that is ``age`` seconds older than a fixed moment."""
        path = (folder or self.folder) / name
        path.write_bytes(b"x")
        os.utime(path, (1_700_000_000 - age,) * 2)
        return path

    def junction(self, link, target):
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(lambda: os.path.isjunction(link) and os.rmdir(link))

    def names(self, folder=None):
        return sorted(os.listdir(folder or self.folder))


class PruneTests(PruneCase):
    def test_neg_other_names_and_links_are_never_deleted(self):
        good = zip_name(9)
        others = [good + ".bak", "x" + good, "." + good + ".part", good.replace(".zip", "xzip"), "notes.txt",
                  "face_pack_00000000000.zip", "face_pack_0000000000000.zip", "face_pack_00000000000g.zip",
                  "face_pack_ABCDEF000000.zip", "FACE_PACK_00000000000a.zip", "face_pack_00000000000b.ZIP",
                  "face_pack_٠٠٠٠٠٠٠٠٠٠٠٠.zip"]
        for name in others:
            self.put(name, 900)
        (self.folder / zip_name(100)).mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        self.put(zip_name(1), 900, outside)
        self.junction(self.folder / zip_name(101), outside)
        self.put(zip_name(102), 900)  # reported as a symlink below: creating one needs a right
        sub = self.folder / "sub"
        sub.mkdir()
        self.put(zip_name(103), 900, sub)
        for number in range(5):
            self.put(zip_name(number), number)
        real_lstat = os.lstat

        def lstat(path, **kwargs):
            info = real_lstat(path, **kwargs)
            return os.stat_result((0o120777, *info[1:])) if Path(path).name == zip_name(102) else info

        with mock.patch.object(pr.os, "lstat", lstat):
            result = pr.prune(self.root, OUT)
        self.assertEqual(result, pr.Pruned(tuple(map(zip_name, (0, 1, 2))), (zip_name(3), zip_name(4)), ()))
        stay = [*others, *map(zip_name, (0, 1, 2, 100, 101, 102)), "sub"]
        self.assertEqual(self.names(), sorted(stay))
        self.assertEqual(self.names(outside), [zip_name(1)])
        self.assertEqual(self.names(sub), [zip_name(103)])

    def test_neg_links_do_not_count_as_one_of_the_three(self):
        for number in range(3):
            (self.folder / zip_name(100 + number)).mkdir()
            self.put(zip_name(number), 900 + number)
        self.assertEqual(pr.prune(self.root, OUT), pr.Pruned(tuple(map(zip_name, range(3))), (), ()))

    def test_neg_out_of_base_folder_is_refused(self):
        outside = self.root / "talk"
        beside = self.root / "build" / "face_pack2"
        for folder in (outside, beside, self.root / "build"):
            folder.mkdir(exist_ok=True)
            for number in range(5):
                self.put(zip_name(number), number, folder)
        self.junction(self.folder / "link", outside)
        for out in ("talk", outside, beside, "build", ".", "", f"{OUT}/../../talk", f"{OUT}/link", f"{OUT}:x",
                    r"\\server\share", r"\\?\C:\x", None, 5, b"build/face_pack", "a\0b"):
            with self.subTest(out=out):
                self.assertIsInstance(pr.prune(self.root, out), fp.Refusal)
        for folder in (outside, beside):
            self.assertEqual(len(self.names(folder)), 5)

    def test_neg_base_folder_that_is_a_link_is_refused(self):
        """The builder accepts a link that stays in the repo; the cleanup must not."""
        talk = self.root / "talk"
        talk.mkdir()
        for number in range(5):
            self.put(zip_name(number), number, talk)
        self.folder.rmdir()
        self.junction(self.folder, talk)
        self.assertEqual(pr.prune(self.root, OUT), fp.Refusal("build/face_pack is a link"))
        self.assertEqual(len(self.names(talk)), 5)

    def test_neg_bad_root_is_refused(self):
        wrong = fp.Refusal("the repo root must be an absolute local path")
        for root in ("", ".", "repo", r"C:repo", r"\repo", r"\\server\share\repo", r"\\?\C:\repo"):
            with self.subTest(root=root):
                self.assertEqual(pr.prune(root, OUT), wrong)
        for root in (None, 5, b"C:\\repo", "C:\\a\0b", self.tmp / "missing"):
            with self.subTest(root=root):
                self.assertIsInstance(pr.prune(root, OUT), fp.Refusal)

    def test_neg_missing_folder_is_refused_without_its_path(self):
        self.assertEqual(pr.prune(self.root, f"{OUT}/secret"), fp.Refusal("prune failed: FileNotFoundError"))

    def test_neg_a_zip_that_cannot_be_deleted_is_reported_and_the_rest_goes(self):
        for number in range(6):
            self.put(zip_name(number), number)
        with open(self.folder / zip_name(4), "rb"):  # Windows refuses to delete an open file
            result = pr.prune(self.root, OUT)
        self.assertEqual((result.removed, result.stuck), ((zip_name(3), zip_name(5)), (zip_name(4),)))
        self.assertEqual(self.names(), sorted(map(zip_name, (0, 1, 2, 4))))

    def test_three_newest_stay(self):
        """Zips of the real builder; age decides, not the name."""
        order = (3, 0, 4, 1, 2)  # newest first
        for age, number in enumerate(order):
            built = fp.build(fp.Plan(self.root, f"{number:012x}" + "0" * 28, (("a.py", b"x"),), (), ()), OUT)
            self.assertEqual(built, self.folder / zip_name(number))
            os.utime(built, (1_700_000_000 - age,) * 2)
        names = tuple(map(zip_name, order))
        self.assertEqual(pr.prune(self.root, self.folder), pr.Pruned(names[:3], names[3:], ()))
        self.assertEqual(self.names(), sorted(names[:3]))
        self.assertEqual(pr.prune(str(self.root), OUT), pr.Pruned(names[:3], (), ()))

    def test_same_time_is_ordered_by_name(self):
        for number in range(4):
            self.put(zip_name(number), 0)
        self.assertEqual(pr.prune(self.root, OUT).removed, (zip_name(0),))


class RecheckTests(PruneCase):
    """PK2PRUNE1: only the file that was looked at is deleted. Zips 3 and 4 are the ones to go."""

    KEPT = tuple(map(zip_name, (0, 1, 2)))

    def setUp(self):
        super().setUp()
        for number in range(5):
            self.put(zip_name(number), number)

    def prune_after(self, step, change):
        """prune() with ``change`` run right after its own ``step`` (a function of the module) is done."""
        real = getattr(pr, step)

        def then_change(*args):
            result = real(*args)
            change()
            return result

        with mock.patch.object(pr, step, then_change):
            return pr.prune(self.root, OUT)

    def test_file_swapped_before_unlink_kept(self):
        """Same name, size and time, but another file."""
        spare = self.put("spare", 4)
        result = self.prune_after("_zips", lambda: os.replace(spare, self.folder / zip_name(4)))
        self.assertEqual(result, pr.Pruned(self.KEPT, (zip_name(3),), (zip_name(4),)))
        self.assertEqual(self.names(), sorted((*self.KEPT, zip_name(4))))

    def test_file_rewritten_before_unlink_kept(self):
        """The same file with a new time: it may be the newest zip now."""
        result = self.prune_after("_zips", lambda: self.put(zip_name(4), -9))
        self.assertEqual(result, pr.Pruned(self.KEPT, (zip_name(3),), (zip_name(4),)))
        self.assertIn(zip_name(4), self.names())

    def test_file_gone_before_unlink_is_stuck_and_the_rest_goes(self):
        result = self.prune_after("_zips", (self.folder / zip_name(3)).unlink)
        self.assertEqual(result, pr.Pruned(self.KEPT, (zip_name(4),), (zip_name(3),)))

    def test_hard_linked_zip_kept(self):
        """It is not ours, so it does not take one of the three places either."""
        for number in (1, 4):
            os.link(self.folder / zip_name(number), self.tmp / f"other{number}")
        self.assertEqual(pr.prune(self.root, OUT), pr.Pruned(tuple(map(zip_name, (0, 2, 3))), (), ()))
        self.assertEqual(self.names(), sorted(map(zip_name, range(5))))

    def test_hard_link_made_before_unlink_kept(self):
        result = self.prune_after("_zips", lambda: os.link(self.folder / zip_name(4), self.tmp / "other"))
        self.assertEqual(result, pr.Pruned(self.KEPT, (zip_name(3),), (zip_name(4),)))
        self.assertIn(zip_name(4), self.names())

    def test_folder_swapped_refused(self):
        """The old folder's own zips are moved into the new one, so only the folder tells them apart."""
        moved = self.tmp / "moved"

        def swap():
            self.folder.rename(moved)
            self.folder.mkdir()
            for path in list(moved.iterdir()):
                path.rename(self.folder / path.name)

        self.assertEqual(self.prune_after("_zips", swap),
                         fp.Refusal("the folder was replaced during the run; zips deleted before that: 0"))
        self.assertEqual(self.names(), sorted(map(zip_name, range(5))))

    def test_folder_moved_away_after_a_delete_refused(self):
        real_unlink = os.unlink

        def unlink(path):
            real_unlink(path)
            self.folder.rename(self.tmp / "moved")

        with mock.patch.object(pr.os, "unlink", unlink):
            result = pr.prune(self.root, OUT)
        self.assertEqual(result, fp.Refusal("the folder was replaced during the run; zips deleted before that: 1"))
        self.assertEqual(self.names(self.tmp / "moved"), sorted((*self.KEPT, zip_name(4))))

    def test_folder_turned_into_a_link_before_the_listing_refused(self):
        """A junction put there after the path check: its target's zips are not ours."""
        talk = self.root / "talk"
        self.folder.rename(talk)
        self.folder.mkdir()

        def link():
            self.folder.rmdir()
            self.junction(self.folder, talk)

        self.assertEqual(self.prune_after("_folder", link),
                         fp.Refusal("the folder was replaced during the run; zips deleted before that: 0"))
        self.assertEqual(self.names(talk), sorted(map(zip_name, range(5))))

    def test_look_alike_folder_refused(self):
        """In a case-sensitive build folder FACE_PACK is another folder, but the two paths compare equal."""
        other = self.root / "build" / "FACE_PACK"
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        real_lstat = os.lstat

        def lstat(path):
            return real_lstat(elsewhere if str(path) == str(other) else path)

        for real in (other, other / "sub"):
            with self.subTest(real=real.name), mock.patch.object(pr, "_out_dir", lambda root, out, real=real: real), \
                    mock.patch.object(pr.os, "lstat", lstat):
                self.assertEqual(pr.prune(self.root, OUT), fp.Refusal("the folder is not build/face_pack"))
        self.assertEqual(self.names(), sorted(map(zip_name, range(5))))


class CliTests(PruneCase):
    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = pr.main(list(argv))
        return code, out.getvalue()

    def test_cli_lists_names_and_exit_codes(self):
        for number in range(5):
            self.put(zip_name(number), number)
        args = ("--root", str(self.root), "--out", OUT)
        with open(self.folder / zip_name(4), "rb"):
            code, out = self.run_main(*args)
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), [*(f"kept: {zip_name(n)}" for n in range(3)),
                                            f"removed: {zip_name(3)}", f"stuck: {zip_name(4)}"])
        self.assertEqual(self.run_main(*args)[0], 0)

    def test_neg_cli_has_no_default_path(self):
        for argv in ((), ("--root", str(self.root)), ("--out", OUT)):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_main(*argv), (2, ""))
        code, out = self.run_main("--root", str(self.root), "--out", "talk")
        self.assertEqual((code, out), (2, "refused: --out must be inside build/face_pack\n"))

    def test_odd_argument_refused(self):
        for number in range(5):
            self.put(zip_name(number), number)
        root = str(self.root)
        for argv in (5, [5], ["--root", 5, "--out", OUT], [b"--root", root, "--out", OUT], [Path("--root"), root]):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(pr.main(argv), 2)
                self.assertRegex(out.getvalue(), r"\Arefused: bad arguments: \w+\n\Z")
        self.assertEqual(self.run_main("--root", root, "--out", None)[0], 2)
        self.assertEqual(len(self.names()), 5)


if __name__ == "__main__":
    unittest.main()
