"""FACESHOTRUN1: dev/face_qa/run_shots.py draws each sample offscreen, compares it with a baseline, never writes one."""

from __future__ import annotations

import ast
import copy
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QImage  # noqa: E402

from dev.face_qa import run_shots  # noqa: E402
from jarvis.face.shot_samples import samples  # noqa: E402
from tests.adversarial import HOSTILE_JSON, HOSTILE_TEXT, each, narrow_stdout  # noqa: E402

RUNNER = Path(run_shots.__file__)
FAKE = RUNNER.with_name("fake_face.py")
DRAWN = [n for n, (f, _w, _h) in run_shots.SURFACES.items() if f]


def _run(*argv):
    """main(argv) under a strict cp1252 stdout -> (exit code, printed text)."""
    with narrow_stdout() as stream:
        code = run_shots.main(list(argv))
        stream.flush()
        text = stream.buffer.getvalue().decode("cp1252")
    return code, text


def _run_raw(argv):
    with narrow_stdout():
        return run_shots.main(argv)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.out = self.tmp / "out"
        self.base = self.tmp / "baseline"
        self.base.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_every_sample_draws_clean_at_its_size(self):
        code, text = _run("--out", str(self.out), "--baseline-dir", str(self.base))
        self.assertEqual(code, 0, text)
        self.assertEqual(set(run_shots.SURFACES), set(samples()))
        # a window-sized (canvas) sample is drawn at both window sizes, the other size under <name>_<w>x<h>
        other = {f"{n}_1920x1200": (1920, 1200) for n in DRAWN if run_shots.SURFACES[n][1:] == run_shots.SIZES[0]}
        drawn = {n: run_shots.SURFACES[n][1:] for n in DRAWN} | other
        self.assertEqual(len(other), 22)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), sorted(f"{n}.png" for n in drawn))
        for name, (width, height) in drawn.items():
            image = QImage(str(self.out / f"{name}.png"))
            self.assertEqual((image.width(), image.height()), (width, height), name)
            grid = {image.pixel(x, y) for x in range(0, width, 10) for y in range(0, height, 10)}
            self.assertGreater(len(grid), 8, f"{name} drew nothing")  # not a blank background
            self.assertRegex(text, rf"{name}\s+0\s+no baseline")
        self.assertRegex(text, r"status_each_tone\s+0\s+no surface")
        self.assertEqual(list(self.base.iterdir()), [])  # never writes a baseline

    def test_sample_with_missing_key_draws_with_no_warning(self):
        def check(name):
            values = copy.deepcopy(samples()[name])
            top = next(v for k, v in values.items() if k != "tokens")
            item = next(iter(top.values()))
            target = item if isinstance(item, dict) else top  # a card / notice, else the surface's own map
            target.pop(next(iter(target)))
            for given in (values, {}):
                shot = run_shots.shoot(name, given, self.tmp)
                self.assertEqual((shot.state, shot.problems), ("drawn", ()), name)
                self.assertTrue((self.tmp / f"{name}.png").is_file())
        each(self, DRAWN, check)

    def test_broken_qml_gives_exit_1_and_is_named(self):
        qml = self.tmp / "qml"
        shutil.copytree(run_shots.QML, qml)
        (qml / "ApprovalCard.qml").write_text("import QtQuick\nItem { width: }\n", encoding="utf-8")
        code, text = _run("--out", str(self.out), "--only", "card_plan_local", "--qml-dir", str(qml),
                          "--baseline-dir", str(self.base))
        self.assertEqual(code, 1, text)
        self.assertRegex(text, r"card_plan_local\s+[1-9]\d*\s+failed")

    def test_same_baseline_is_clean_and_differing_baseline_gives_2(self):
        args = ("--out", str(self.out), "--only", "card_plan_local", "--baseline-dir", str(self.base))
        self.assertEqual(_run(*args)[0], 0)
        shutil.copy(self.out / "card_plan_local.png", self.base / "card_plan_local.png")
        code, text = _run(*args)
        self.assertEqual(code, 0, text)
        self.assertRegex(text, r"card_plan_local\s+0\s+compared\s+0\.000000")
        _run("--out", str(self.tmp / "other"), "--only", "card_decided", "--baseline-dir", str(self.base))
        shutil.copy(self.tmp / "other" / "card_decided.png", self.base / "card_plan_local.png")
        code, text = _run(*args)
        self.assertEqual(code, 2, text)
        self.assertRegex(text, r"card_plan_local\s+0\s+compared\s+0\.\d*[1-9]")

    def test_unreadable_baseline_is_an_error_not_a_diff(self):
        (self.base / "card_decided.png").write_bytes(b"not a png")
        code, text = _run("--out", str(self.out), "--only", "card_decided", "--baseline-dir", str(self.base))
        self.assertEqual(code, 1, text)
        self.assertIn("baseline refused", text)

    def test_bad_out_gives_1_and_writes_nothing(self):
        target = self.tmp / "file.png"
        target.write_bytes(b"keep")
        for argv in (["--out", str(target)], [], ["--out", ""], ["--out", " "], ["--out", "a\x00b"],
                     ["--out", "\\\\server\\share\\x"], ["--out", str(self.base)], ["--out", str(self.base / "in")],
                     ["--out", str(self.out), "--qml-dir", str(target)]):
            with self.subTest(argv=argv):
                self.assertEqual(_run(*argv, "--baseline-dir", str(self.base))[0], 1)
                self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["baseline", "file.png"])
                self.assertEqual(target.read_bytes(), b"keep")
                self.assertEqual(list(self.base.iterdir()), [])

    def test_unknown_only_gives_1_lists_names_and_writes_nothing(self):
        def check(name):
            code, text = _run("--out", str(self.out), "--only", name)
            self.assertEqual(code, 1)
            self.assertIn("names: " + ", ".join(samples()), text)
            self.assertFalse(self.out.exists())
        each(self, ("nope", "", "status_each_tone ", "../card_plan_local", *HOSTILE_TEXT), check)

    def test_public_functions_never_raise(self):
        for argv in ("--out x", [1], [b"--out"], ("--out", None), {"--out": "x"}):
            self.assertEqual(_run_raw(argv), 1)
        each(self, (*HOSTILE_JSON, None, 7, [], {"cards": "x"}, {"cards": {"c": 1}}),
             lambda v: self.assertIn(run_shots.shoot("card_plan_local", v, self.tmp).state, ("drawn", "failed")))
        self.assertEqual(run_shots.shoot("no_such", {}, self.tmp).state, "no surface")
        self.assertEqual(run_shots.shoot("card_plan_local", {}, self.tmp / "missing" / "x").state, "failed")
        self.assertEqual(run_shots.check(self.tmp / "nope.png", self.tmp)[0], "no baseline")


class StaticTest(unittest.TestCase):
    def test_no_network_import_and_writes_only_under_out(self):
        banned = {"socket", "ssl", "http", "urllib", "requests", "subprocess", "shutil", "asyncio", "ftplib"}
        for path in (RUNNER, FAKE):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
            self.assertFalse(names & banned, path.name)
            calls = [n.func for n in ast.walk(tree) if isinstance(n, ast.Call)]
            plain = {f.id for f in calls if isinstance(f, ast.Name)}
            attrs = [f.attr for f in calls if isinstance(f, ast.Attribute)]
            self.assertFalse(plain & {"open", "exec", "eval", "getenv"}, path.name)
            self.assertFalse(set(attrs) & {"write_bytes", "write_text", "open", "unlink", "rename", "replace",
                                          "rmdir", "getenv", "putenv"}, path.name)
            self.assertLessEqual(attrs.count("save") + attrs.count("mkdir"), 2, path.name)
            environ = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "environ"]
            self.assertEqual(len(environ), path is RUNNER, path.name)  # only QT_QPA_PLATFORM, set
            if environ:
                self.assertIn("os.environ['QT_QPA_PLATFORM'] = 'offscreen'", ast.unparse(tree))
            defaults = [k for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") ==
                        "add_argument" for k in n.keywords if k.arg == "default"]
            self.assertEqual(defaults, [], "no default --out under the repo")
        self.assertEqual(run_shots.BASELINE, run_shots.REPO / "dev" / "face_qa" / "baseline")


class ChildProcessTest(unittest.TestCase):
    def test_script_runs_as_a_child_and_touches_nothing_in_dev(self):
        before = sorted(p.name for p in RUNNER.parent.iterdir())
        with tempfile.TemporaryDirectory() as tmp:
            out, base = Path(tmp) / "o", Path(tmp) / "b"
            base.mkdir()
            proc = subprocess.run(  # noqa: S603 - fixed argv, our own script
                [sys.executable, str(RUNNER), "--out", str(out), "--only", "pair_code", "--baseline-dir", str(base)],
                capture_output=True, text=True, timeout=120, cwd=tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual([p.name for p in out.iterdir()], ["pair_code.png"])
        after = sorted(p.name for p in RUNNER.parent.iterdir() if p.name != "__pycache__")
        self.assertEqual(after, [n for n in before if n != "__pycache__"])


if __name__ == "__main__":
    unittest.main()
