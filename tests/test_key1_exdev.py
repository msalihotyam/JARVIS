"""KEY1EXDEV1: write_key1 falls back to an O_EXCL create of the target when os.link is refused."""
import errno
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import adversarial

_SPEC = importlib.util.spec_from_file_location(
    "conveyor", Path(__file__).resolve().parents[1] / "scripts" / "conveyor.py")
conveyor = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(conveyor)

SHA = "a" * 40
ARGS = (SHA, "ci/x", "L1", "conveyor", ("approval-for",))
NOW = 0
EXPECTED = (conveyor.key1_header(*ARGS, now=NOW) + "\n").encode("ascii")
NAME = f"push-{SHA}-x"


def refused(code):
    return mock.patch.object(conveyor.os, "link", side_effect=OSError(code, os.strerror(code)))


class Key1ExdevTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name) / "approvals"
        self.target = self.d / NAME

    def write(self):
        return conveyor.write_key1(self.d, *ARGS, now=NOW)

    def pushes(self):
        return sorted(p.name for p in self.d.iterdir() if p.name.startswith("push-"))

    def test_a1_a9_exdev_falls_back_to_target_create(self):
        with refused(errno.EXDEV) as link:
            p = self.write()
        link.assert_called_once()
        self.assertEqual(p, self.target)
        self.assertEqual(p.read_bytes(), EXPECTED)
        self.assertIsNone(conveyor.key1_refusal(p))
        self.assertEqual(self.pushes(), [NAME])  # A9

    def test_a2_every_link_refusal_errno_falls_back(self):
        names = ("EPERM", "EACCES", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EMLINK")
        codes = [getattr(errno, n) for n in names if hasattr(errno, n)]
        self.assertIn(errno.EPERM, codes)

        def check(code):
            if self.target.exists():
                self.target.unlink()
            with refused(code):
                p = self.write()
            self.assertEqual(p.read_bytes(), EXPECTED)
            self.assertIsNone(conveyor.key1_refusal(p))
        adversarial.each(self, codes, check)

    def test_a3_real_link_still_works_and_matches_fallback(self):
        if not hasattr(os, "link"):
            self.skipTest("os.link unavailable on this platform")
        p = self.write()
        self.assertEqual(p.read_bytes(), EXPECTED)
        self.assertIsNone(conveyor.key1_refusal(p))
        self.assertEqual(self.pushes(), [NAME])

    def test_a4_other_link_error_propagates_without_target(self):
        err = OSError(errno.EIO, "I/O error")
        with mock.patch.object(conveyor.os, "link", side_effect=err):
            with self.assertRaises(OSError) as cm:
                self.write()
        self.assertIs(cm.exception, err)
        self.assertEqual(self.pushes(), [])

    def test_a5_existing_target_refused_real_and_fallback(self):
        self.d.mkdir(parents=True)
        self.target.write_bytes(b"other")
        with self.assertRaises(FileExistsError):
            self.write()
        with refused(errno.EXDEV), self.assertRaises(FileExistsError):
            self.write()
        self.assertEqual(self.target.read_bytes(), b"other")

    def test_a5_target_appearing_before_fallback_is_refused_by_o_excl(self):
        def race(src, dst):
            Path(dst).write_bytes(b"other")
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        with mock.patch.object(conveyor.os, "link", side_effect=race) as link:
            with self.assertRaises(FileExistsError):
                self.write()
        link.assert_called_once()
        self.assertEqual(self.target.read_bytes(), b"other")

    def symlink(self, dst):
        self.d.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(dst, self.target)
        except (OSError, NotImplementedError, AttributeError) as e:
            self.skipTest(f"os.symlink not permitted here: {type(e).__name__}")

    def test_a6_dangling_symlink_at_target_refused_and_not_followed(self):
        dst = self.d.parent / "dst"
        self.symlink(dst)
        with refused(errno.EXDEV) as link, self.assertRaises(OSError) as cm:
            self.write()
        link.assert_called_once()
        self.assertTrue(isinstance(cm.exception, FileExistsError) or cm.exception.errno == errno.ELOOP)
        self.assertFalse(dst.exists())
        self.assertTrue(self.target.is_symlink())

    def test_a6_symlink_to_existing_file_appearing_before_fallback(self):
        dst = self.d.parent / "dst"
        dst.write_bytes(b"keep")

        def race(src, at):
            os.symlink(dst, at)
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        self.symlink(self.d.parent / "probe")  # skip guard only
        self.target.unlink()
        with mock.patch.object(conveyor.os, "link", side_effect=race), self.assertRaises(OSError) as cm:
            self.write()
        self.assertTrue(isinstance(cm.exception, FileExistsError) or cm.exception.errno == errno.ELOOP)
        self.assertEqual(dst.read_bytes(), b"keep")

    def test_a7_temp_unlink_refused_still_returns_valid_key(self):
        real = Path.unlink

        def unlink(path, *a, **kw):
            if path.name.startswith(".key1-"):
                raise PermissionError(errno.EPERM, "deletion not permitted")
            return real(path, *a, **kw)
        with refused(errno.EXDEV), mock.patch.object(Path, "unlink", unlink):
            p = self.write()
        self.assertEqual(p, self.target)
        self.assertIsNone(conveyor.key1_refusal(p))
        self.assertEqual(self.pushes(), [NAME])

    def test_a8_fallback_fsync_error_propagates_and_target_never_validates(self):
        real, calls = os.fsync, []

        def fsync(fd):
            calls.append(fd)
            if len(calls) == 2:
                raise OSError(errno.EIO, "I/O error")
            return real(fd)
        with refused(errno.EXDEV), mock.patch.object(conveyor.os, "fsync", fsync):
            with self.assertRaises(OSError) as cm:
                self.write()
        self.assertEqual(cm.exception.errno, errno.EIO)
        self.assertEqual(len(calls), 2)
        if self.target.exists():
            self.assertIsNotNone(conveyor.key1_refusal(self.target))

    def test_a8_fallback_write_error_target_never_validates(self):
        with refused(errno.EXDEV), mock.patch.object(conveyor.os, "write",
                                                     side_effect=OSError(errno.ENOSPC, "no space")):
            with self.assertRaises(OSError) as cm:
                self.write()
        self.assertEqual(cm.exception.errno, errno.ENOSPC)
        self.assertTrue(self.target.exists())  # left in place for the operator, never unlinked
        self.assertIsNotNone(conveyor.key1_refusal(self.target))


if __name__ == "__main__":
    unittest.main()
