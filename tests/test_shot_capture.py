"""SHOTCAP1: one target window's image into job_dir/shots only (offscreen Qt, fakes, injected clock)."""
from __future__ import annotations

import ast
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # before any Qt import

import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from PySide6.QtGui import QColor, QGuiApplication, QImage, QPixmap

from jarvis import shot_capture as sc
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

SOURCE = Path(sc.__file__)
DAY = 86400.0
HWND = 4242
APP = QGuiApplication.instance() or QGuiApplication([])


def image(w=8, h=5):
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(10, 20, 30))
    return img


class Window:
    """Fake window queries; `after` swaps the state once the grab has run."""

    def __init__(self, after=None, img=None, **state):
        self.state = {"is_window": True, "is_minimized": False, "is_visible": True,
                      "is_foreground": True, "is_covered": False, **state}
        self.after, self.img, self.grabbed = after or {}, img if img is not None else image(), []

    def query(self, name):
        return lambda hwnd: self.state[name]

    def grab(self, hwnd):
        self.grabbed.append(hwnd)
        self.state.update(self.after)
        return self.img

    def kwargs(self):
        return {name: self.query(name) for name in sc._QUERIES} | {"grab": self.grab}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()  # TEMP may be an 8.3 alias; the module wants the canonical path
        self.job = self.root / "job"
        self.job.mkdir()

    def shoot(self, window=None, hwnd=HWND, job=..., clock=lambda: 1000.0):
        window = window or Window()
        return sc.capture(hwnd, str(self.job) if job is ... else job, clock, **window.kwargs())

    def files(self):
        return sorted(p.relative_to(self.root).as_posix() for p in self.job.rglob("*") if p.is_file())


class AcceptanceTests(Base):
    def test_a1_target_window_png_lands_in_job_shots_with_size_and_time(self):
        window = Window(img=image(8, 5))
        shot = self.shoot(window)
        self.assertIs(type(shot), sc.Shot)
        self.assertEqual((shot.w, shot.h, shot.at), (8, 5, 1000.0))
        self.assertEqual(window.grabbed, [HWND])
        path = Path(shot.path)
        self.assertEqual(path.parent, self.job / "shots")
        self.assertRegex(path.name, sc._NAME)
        loaded = QImage(str(path))
        self.assertEqual((loaded.width(), loaded.height()), (8, 5))
        self.assertTrue(path.read_bytes().startswith(sc.PNG_MAGIC))

    def test_a2_every_capture_gets_a_unique_name_and_nothing_is_overwritten(self):
        paths = {self.shoot().path for _ in range(5)}
        self.assertEqual(len(paths), 5)
        self.assertEqual(len(self.files()), 5)
        self.assertTrue(all(f.startswith("job/shots/") for f in self.files()))

    def test_a3_prune_removes_only_shots_older_than_7_days_in_that_folder(self):
        old = self.shoot(clock=lambda: 1000.0)
        edge = self.shoot(clock=lambda: 1000.0 + 1)
        shots = self.job / "shots"
        keep = [shots / "notes.txt", shots / "shot-1-x.png", self.job / ("shot-1-" + "a" * 32 + ".png")]
        for path in keep:
            path.write_bytes(b"keep")
        (shots / "sub").mkdir()
        nested = shots / "sub" / ("shot-1-" + "b" * 32 + ".png")
        nested.write_bytes(b"keep")
        self.assertEqual(sc.prune(str(self.job), lambda: 1000.0 + 7 * DAY), 0)  # exactly 7 days: kept
        self.assertEqual(sc.prune(str(self.job), lambda: 1000.0 + 7 * DAY + 0.5), 1)
        self.assertFalse(Path(old.path).exists())
        self.assertTrue(Path(edge.path).exists())
        self.assertTrue(all(p.exists() for p in keep + [nested]))
        self.assertEqual(sc.prune(str(self.job), lambda: 1000.0 + 8 * DAY), 1)
        self.assertFalse(Path(edge.path).exists())

    def test_a4_prune_without_a_shots_folder_is_zero(self):
        self.assertEqual(sc.prune(str(self.job), lambda: 1000.0), 0)
        self.assertFalse((self.job / "shots").exists())

    def test_a5_job_dir_may_be_a_path_object(self):
        self.assertIs(type(self.shoot(job=self.job)), sc.Shot)


class RefusalTests(Base):
    def assert_refused(self, result, reason):
        self.assertEqual(result, sc.Refused(reason))
        self.assertEqual(self.files(), [])

    def test_n1_each_window_state_is_refused_before_the_grab(self):
        for state, reason in ((dict(is_window=False), "invalid_window"), (dict(is_minimized=True), "minimized"),
                              (dict(is_visible=False), "invisible"), (dict(is_foreground=False), "not_foreground"),
                              (dict(is_covered=True), "covered")):
            with self.subTest(reason=reason):
                window = Window(**state)
                self.assert_refused(self.shoot(window), reason)
                self.assertEqual(window.grabbed, [])

    def test_n2_a_window_that_changes_during_the_grab_is_not_written(self):
        for after, reason in ((dict(is_foreground=False), "not_foreground"), (dict(is_covered=True), "covered"),
                              (dict(is_minimized=True), "minimized"), (dict(is_window=False), "invalid_window")):
            with self.subTest(reason=reason):
                self.assert_refused(self.shoot(Window(after=after)), reason)

    def test_n3_hwnd_must_be_a_positive_int(self):
        bad = tuple(HOSTILE_NUMBERS) + (0, -1, 2**31, 2**32, 2**64, True, False, 1.0, b"1", [1])
        each(self, bad, lambda value: self.assert_refused(self.shoot(hwnd=value), "bad_hwnd"))

    def fake_qt(self, screen=..., app=True, raises=None):
        """A fake PySide6.QtGui for the lazy import in _qt_grab_window; records every grabWindow call."""
        calls = []

        def grab_window(hwnd):
            calls.append(hwnd)
            if raises is not None:
                raise raises
            return image()
        fake_screen = types.SimpleNamespace(grabWindow=grab_window) if screen is ... else screen
        gui = types.ModuleType("PySide6.QtGui")
        gui.QImage, gui.QPixmap = QImage, QPixmap  # the encoder keeps the real image types
        gui.QGuiApplication = types.SimpleNamespace(instance=lambda: object() if app else None,
                                                    primaryScreen=lambda: fake_screen)
        patcher = mock.patch.dict(sys.modules, {"PySide6.QtGui": gui})
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_n8_the_default_grabber_never_grabs_anything_but_one_valid_handle(self):
        self.assertFalse(hasattr(sc, "qt_grab_window"))  # private: no public full-screen path
        calls = self.fake_qt()
        bad = (0, None, True, False, -1, "x", "4242", 4242.0, 2**31, 2**32, 2**32 + 5, 2**63, 2**64, b"1", [4242])
        for value in bad:
            with self.subTest(hwnd=repr(value)[:20]):
                self.assertIsNone(sc._qt_grab_window(value))
                kwargs = Window().kwargs() | {"grab": None}
                result = sc.capture(value, str(self.job), lambda: 1.0, **kwargs)
                self.assert_refused(result, "bad_hwnd")
        self.assertEqual(calls, [])
        self.assertIsNotNone(sc._qt_grab_window(HWND))
        self.assertIsNotNone(sc._qt_grab_window(2**31 - 1))
        self.assertEqual(calls, [HWND, 2**31 - 1])
        shot = sc.capture(HWND, str(self.job), lambda: 1.0, **(Window().kwargs() | {"grab": None}))
        self.assertIsInstance(shot, sc.Shot)  # grab=None uses the default grabber with the target handle
        self.assertEqual(calls[-1], HWND)

    def test_n8_the_default_grabber_returns_none_instead_of_raising(self):
        for case in (dict(raises=OverflowError()), dict(raises=RecursionError()), dict(screen=None), dict(app=False)):
            with self.subTest(case=sorted(case)):
                self.fake_qt(**case)
                self.assertIsNone(sc._qt_grab_window(HWND))
                self.assert_refused(sc.capture(HWND, str(self.job), lambda: 1.0, **(Window().kwargs() | {"grab": None})),
                                    "empty_image")
        with mock.patch.dict(sys.modules, {"PySide6.QtGui": None}):  # Qt missing: the import raises
            self.assertIsNone(sc._qt_grab_window(HWND))

    def test_n9_a_falsy_non_callable_grab_is_refused_not_replaced(self):
        calls = self.fake_qt()
        for value in (0, False, "", [], b""):
            with self.subTest(grab=repr(value)):
                kwargs = Window().kwargs() | {"grab": value}
                self.assert_refused(sc.capture(HWND, str(self.job), lambda: 1.0, **kwargs), "bad_collaborator")
        self.assertEqual(calls, [])

    def test_n4_job_dir_relative_missing_dotdot_or_odd_is_refused(self):
        (self.root / "other").mkdir()
        cases = ["job", "", str(self.root / "missing"), str(self.job / ".." / "other"), str(self.job) + "\\..\\job",
                 "\\job", "C:job", "\\\\localhost\\C$" + str(self.job)[2:], str(self.job) + "\x00",
                 b"C:\\job", None, 1, ["x"]]
        # joined as text, never with "/", so an absolute part cannot replace the temp base
        cases += [str(self.job) + "\\" + part for part in HOSTILE_PATH_PARTS]
        cases += [part for part in HOSTILE_PATH_PARTS if not Path(part).is_absolute()]

        def check(value):
            result = self.shoot(job=value)
            if type(result) is sc.Shot:  # e.g. "job\\." names the job folder itself
                self.assertEqual(Path(result.path).parent, self.job / "shots")
                Path(result.path).unlink()
            else:
                self.assertIs(type(result), sc.Refused)
                self.assertIn(result.reason, ("bad_job_dir", "no_job_dir"))
            self.assertEqual(self.files(), [])
        each(self, cases, check)

    def test_n4_a_file_or_8dot3_alias_is_not_a_job_dir(self):
        (self.root / "f.txt").write_bytes(b"x")
        self.assert_refused(self.shoot(job=self.root / "f.txt"), "bad_job_dir")
        short = os.environ.get("TEMP", "")
        if "~" in short and Path(short).is_absolute():
            self.assertEqual(self.shoot(job=short), sc.Refused("bad_job_dir"))

    def test_n5_a_symlinked_or_junctioned_job_dir_or_shots_dir_is_refused(self):
        link = self.root / "link"
        try:
            os.symlink(self.job, link, target_is_directory=True)
        except OSError:
            link = None
        if link is not None:
            self.assert_refused(self.shoot(job=link), "bad_job_dir")
            self.assertEqual(sc.prune(str(link), lambda: 1e9), sc.Refused("bad_job_dir"))
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        old = elsewhere / ("shot-1-" + "c" * 32 + ".png")
        old.write_bytes(b"x")
        made = self._dir_link(self.job / "shots", elsewhere)
        if made is None and link is None:
            self.skipTest("this account can make neither a symlink nor a junction")
        if made is not None:
            self.assertEqual(self.shoot(), sc.Refused("bad_shots_dir"))
            self.assertEqual(sc.prune(str(self.job), lambda: 1e9), sc.Refused("bad_shots_dir"))
            self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), [old.name])

    def _dir_link(self, at, target):
        try:
            os.symlink(target, at, target_is_directory=True)
            return at
        except OSError:
            pass
        if os.name == "nt":
            import _winapi
            try:
                _winapi.CreateJunction(str(target), str(at))
                return at
            except OSError:
                return None
        return None

    def test_n6_bad_clock_refuses_capture_and_prune(self):
        bad = HOSTILE_NUMBERS[:2] + HOSTILE_NUMBERS[3:] + (-1, 1e12, "x")

        def check(value):
            self.assert_refused(self.shoot(clock=lambda: value), "bad_clock")
            self.assertEqual(sc.prune(str(self.job), lambda: value), sc.Refused("bad_clock"))
        each(self, bad, check)
        self.assert_refused(self.shoot(clock=lambda: 1 / 0), "bad_clock")

    def test_n7_bad_grab_results_and_collaborators_are_refused(self):
        for img, reason in ((QImage(), "empty_image"), (None, "empty_image"), (b"\x89PNG\r\n\x1a\n", "empty_image"),
                            ("x", "empty_image")):
            with self.subTest(img=repr(img)[:20]):
                window = Window()
                window.img = img
                self.assert_refused(self.shoot(window), reason)
        window = Window()
        window.grab = lambda hwnd: (_ for _ in ()).throw(OSError("x"))
        self.assert_refused(self.shoot(window), "grab_failed")
        for value in (None, 1, "x"):
            window = Window()
            window.state["is_covered"] = value
            self.assert_refused(self.shoot(window), "bad_query")
        kwargs = Window().kwargs() | {"is_foreground": lambda hwnd: 1 / 0}
        self.assert_refused(sc.capture(HWND, str(self.job), lambda: 1.0, **kwargs), "query_failed")
        kwargs = Window().kwargs() | {"is_visible": "yes"}
        self.assert_refused(sc.capture(HWND, str(self.job), lambda: 1.0, **kwargs), "bad_collaborator")
        self.assertEqual(sc.prune(str(self.job), None), sc.Refused("bad_collaborator"))


class NeverRaisesTests(Base):
    def test_hostile_values_everywhere_return_a_result(self):
        boom = lambda *a: (_ for _ in ()).throw(RecursionError())  # noqa: E731
        values = list(HOSTILE_NUMBERS) + list(HOSTILE_TEXT[:5]) + [boom, object()]

        def check(value):
            kwargs = {name: value for name in sc._QUERIES} | {"grab": value}
            for result in (sc.capture(value, value, value, **kwargs), sc.capture(HWND, str(self.job), value, **kwargs),
                           sc.capture(HWND, str(self.job), lambda: 1.0, **kwargs), sc.prune(value, value),
                           sc.prune(str(self.job), value)):
                self.assertIn(type(result), (sc.Shot, sc.Refused, int))
                if type(result) is sc.Refused:
                    self.assertTrue(result.reason.isascii())
        each(self, values, check)
        self.assertEqual(self.files(), [])

    def test_internal_errors_are_caught_and_results_are_frozen(self):
        class Evil:
            def __fspath__(self):
                raise RecursionError()
        os.PathLike.register(Evil)
        self.assertEqual(self.shoot(job=Evil()), sc.Refused("internal_error"))
        self.assertEqual(sc.prune(Evil(), lambda: 1.0), sc.Refused("internal_error"))
        shot = self.shoot()
        for obj, name in ((shot, "path"), (sc.Refused("x"), "reason")):
            with self.assertRaises(AttributeError):
                setattr(obj, name, "y")


class StaticTests(unittest.TestCase):
    TEXT = SOURCE.read_text(encoding="utf-8")

    def test_only_the_target_window_handle_is_ever_grabbed(self):
        self.assertNotRegex(self.TEXT, r"grabWindow\(\s*0|primaryScreen\(\)\s*\.\s*grab\(|\.grab\(")
        calls = [n for n in ast.walk(ast.parse(self.TEXT)) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr.startswith("grab")]
        self.assertEqual(len(calls), 1)
        self.assertEqual([ast.unparse(a) for a in calls[0].args], ["hwnd"])
        self.assertEqual(calls[0].keywords, [])

    def test_no_network_no_capture_module_and_qt_only_lazily(self):
        tree = ast.parse(self.TEXT)
        names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        for name in names:
            self.assertNotRegex(name, r"^(socket|urllib|http|requests|ssl|asyncio|subprocess|jarvis)")
        self.assertNotIn("face.capture", self.TEXT)
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertFalse([n for n in top if "PySide6" in ast.unparse(n)])
        self.assertTrue(re.search(r"from PySide6", self.TEXT))


if __name__ == "__main__":
    unittest.main()
