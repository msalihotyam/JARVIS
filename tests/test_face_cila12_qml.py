"""FACECILA12: each canvas sample (f<frame>_) draws with no QML warning at both window sizes; old samples stay."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QImage  # noqa: E402

from dev.face_qa import run_shots  # noqa: E402
from jarvis.face import shot_samples  # noqa: E402
from tests.adversarial import each, narrow_stdout  # noqa: E402

CANVAS = sorted(n for n in shot_samples.samples() if re.fullmatch(r"f[1-7]_[a-z_]+", n))
OLD_SHA = "8b88bea44d4f23bfac209189f304582f1f9f8aeab3b0a1dcd0a9fd2776d8b9ad"  # the 13 samples at base fbad4c4
LEAKS = re.compile(r"[A-Za-z]:[\\/]|[\\/]{2}[\w.?]|100\.|\d{8,}")
K42 = re.compile(r"clipboard|\bTimer\s*\{|onPressAndHold|console\.log")


class CanvasDrawTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_every_frame_has_its_samples_and_a_surface(self):
        self.assertEqual(len(CANVAS), 22)
        self.assertEqual({n[:2] for n in CANVAS}, {f"f{i}" for i in range(1, 8)})
        each(self, CANVAS, lambda n: self.assertIsNotNone(run_shots.SURFACES[n][0], n))

    def test_each_canvas_sample_draws_clean_at_both_sizes(self):
        self.assertEqual(run_shots.SIZES, ((1920, 1080), (1920, 1200)))

        def check(name):
            for size in run_shots.SIZES:
                shot = run_shots.shoot(name, shot_samples.samples()[name], self.tmp, size=size)
                self.assertEqual((shot.state, shot.problems), ("drawn", ()), (name, size))
                image = QImage(str(self.tmp / f"{name}.png"))
                self.assertEqual((image.width(), image.height()), size, name)
        each(self, CANVAS, check)

    def test_size_not_offered_is_refused(self):
        each(self, ((1, 1), (1920, 1081), "x"),
             lambda size: self.assertEqual(run_shots.shoot("f1_header_full", {}, self.tmp, size=size).state, "failed"))
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_unknown_only_keeps_its_refusal(self):
        for name in ("f8_nope", "f1_header_full ", "F1_HEADER_FULL"):
            with self.subTest(name=name), narrow_stdout() as stream:
                code = run_shots.main(["--out", str(self.tmp / "o"), "--only", name])
                stream.flush()
                text = stream.buffer.getvalue().decode("cp1252")
                self.assertEqual(code, 1)
                self.assertIn("names: " + ", ".join(shot_samples.samples()), text)
                self.assertFalse((self.tmp / "o").exists())


class CanvasStaticTest(unittest.TestCase):
    def test_new_samples_hold_no_path_or_id(self):
        s = shot_samples.samples()
        each(self, CANVAS, lambda n: self.assertIsNone(LEAKS.search(json.dumps(s[n], ensure_ascii=False)), n))

    def test_old_samples_are_unchanged(self):
        old = {k: v for k, v in shot_samples.samples().items() if k not in CANVAS}
        digest = hashlib.sha256(json.dumps(old, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertEqual((len(old), digest), (13, OLD_SHA))

    def test_k42_no_clipboard_timer_hold_or_console(self):
        for path in (Path(run_shots.__file__), Path(shot_samples.__file__)):
            self.assertIsNone(K42.search(path.read_text(encoding="utf-8")), path.name)


if __name__ == "__main__":
    unittest.main()
