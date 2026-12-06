"""FACECILA12: each canvas sample (f<frame>_) draws with no QML warning at both window sizes; old samples stay."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402

from dev.face_qa import run_shots  # noqa: E402
from jarvis.face import shot_samples  # noqa: E402
from tests.adversarial import each, narrow_stdout  # noqa: E402

CANVAS = sorted(n for n in shot_samples.samples() if re.fullmatch(r"f[1-7]_[a-z_]+", n))
OLD_SHA = "aa18e1888b6c90bb4ee45bb5dc9974c92fa287487228458870e16b01ac126d28"  # the 13 samples; FACECONVROWS1BFIX: pane_konveyor board follows board_view shape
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
                stem = name if size == run_shots.SIZES[0] else f"{name}_1920x1200"
                self.assertEqual(shot.path, self.tmp / f"{stem}.png")
                image = QImage(str(shot.path))
                self.assertEqual((image.width(), image.height()), size, name)
        each(self, CANVAS, check)

    def test_cli_draws_a_canvas_sample_at_both_sizes(self):
        out, base = self.tmp / "out", self.tmp / "base"
        base.mkdir()
        with narrow_stdout() as stream:
            code = run_shots.main(["--out", str(out), "--only", "f7_dock_open", "--baseline-dir", str(base)])
            stream.flush()
            text = stream.buffer.getvalue().decode("cp1252")
        self.assertEqual(code, 0, text)
        sizes = {p.name: (QImage(str(p)).width(), QImage(str(p)).height()) for p in out.iterdir()}
        self.assertEqual(sizes, {"f7_dock_open.png": (1920, 1080), "f7_dock_open_1920x1200.png": (1920, 1200)})
        self.assertRegex(text, r"f7_dock_open\s+0\s+no baseline")
        self.assertRegex(text, r"f7_dock_open_1920x1200\s+0\s+no baseline")

    def names_at_grab(self, name, values):
        """Draw one sample -> (Shot, objectNames alive in its window when it was grabbed)."""
        made, found = [], []

        class Recording(run_shots.QQmlComponent):
            def create(self, *args):
                window = super().create(*args)
                made.append(window)
                return window
        flush = run_shots._flush

        def peek():
            if made and made[0] is not None and not found:
                found.append({o.objectName() for o in made[0].findChildren(QObject)}
                             | {o.objectName() for o in made[0].contentItem().findChildren(QObject)})
            flush()
        with mock.patch.object(run_shots, "QQmlComponent", Recording), mock.patch.object(run_shots, "_flush", peek):
            shot = run_shots.shoot(name, values, self.tmp)
        return shot, (found or [set()])[0]

    def test_both_dock_samples_draw_the_ring_mic(self):
        s = shot_samples.samples()
        for name in ("f7_dock_open", "f7_dock_closed"):
            shot, names = self.names_at_grab(name, s[name])
            self.assertEqual(shot.state, "drawn", name)
            self.assertIn("ringMic", names, name)
        _shot, names = self.names_at_grab("f7_dock_closed", dict(s["f7_dock_closed"], talkAvailable=False))
        self.assertNotIn("ringMic", names)   # the check sees the flag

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


_OPEN = {"listening", "transcribing", "understood", "typing"}   # composer states that open the dock box
QML_OF = {"f1_header": "Header.qml", "f1_": "ReadingView.qml", "f2_card": "ApprovalCard.qml",
          "f2_notice": "NoticeBar.qml", "f3_": "StatusRing.qml", "f4_": "TopicRail.qml", "f5_": "Composer.qml",
          "f6_": "RightPane.qml", "f7_": "RingDock.qml"}   # first matching prefix wins


def _blocks(value):
    return {b["t"] for row in value["rows"].values() for b in row["blocks"]}


# FACECILA12 acceptance 1, item by item -> (sample, what it must show).
ACCEPTANCE_1 = {
    "full header": ("f1_header_full", lambda v: v["status"]["word"] and v["ring"] == "idle"),
    "reader header": ("f1_header_reader", lambda v: v["status"]["word"]
                      and "full: false" in run_shots._HOSTS["f1_header_reader"]),
    "code block": ("f1_turn_blocks", lambda v: "code" in _blocks(v)),
    "table": ("f1_turn_read_minutes", lambda v: "table" in _blocks(v)),
    "note box": ("f1_turn_blocks", lambda v: "note" in _blocks(v)),
    "Salih turn long": ("f1_salih_long", lambda v: v["rows"]["s1"]["who"] == "salih"),
    "Salih turn short": ("f1_salih_short", lambda v: v["rows"]["s2"]["who"] == "salih"),
    "reply with actions": ("f1_reply_actions", lambda v: (v["rows"]["j1"]["who"], v["rows"]["j1"]["kind"])
                           == ("jarvis", "text")),
    "Önceki turlar collapsed": ("f1_turns_collapsed", lambda v: v["rows"]["e1"]["kind"] == "earlier"),
    "composer idle": ("f5_composer_idle", lambda v: v["composer"]["state"] == "empty"),
    "composer typing": ("f5_composer_typing", lambda v: v["composer"]["state"] == "typing"),
    "composer listening": ("f5_composer_listening", lambda v: v["composer"]["state"] == "listening"),
    "ring idle": ("f3_ring_idle", lambda v: v["ring"] == "idle"),
    "ring listening": ("f3_ring_listening", lambda v: v["ring"] == "listening"),
    "ring needs_you": ("f3_ring_needs_you", lambda v: v["ring"] == "needs_you"),
    "dock box open": ("f7_dock_open", lambda v: v["composer"]["text"] and v["composer"]["state"] in _OPEN),
    "dock box closed": ("f7_dock_closed", lambda v: not v["composer"]["text"] and v["composer"]["state"] not in _OPEN),
    "Konveyör tab with quota": ("f6_konveyor_quota", lambda v: v["pane"]["tab"] == "konveyor" and v["board"]["plan"]
                                and v["board"]["summary"] and v["board"]["usageLabel"]),
    "card basis available": ("f2_card_basis", lambda v: v["cards"]["c4"]["basisAvailable"] is True),
    "rail with recap": ("f4_rail_recap", lambda v: v["recapAvailable"] is True and v["topics"]["items"]),
    "info notice": ("f2_notice_info", lambda v: v["notices"]["n3"]["kind"] == "info"),
    "turn with readMinutes": ("f1_turn_read_minutes", lambda v: v["rows"]["j1"]["readMinutes"] > 0),
    "talk available": ("f5_talk_available", lambda v: v["talkAvailable"] is True),
}


class AcceptanceMapTest(unittest.TestCase):
    def test_acceptance_1_each_listed_surface_has_its_sample(self):
        s = shot_samples.samples()
        each(self, sorted(ACCEPTANCE_1), lambda item: self.assertTrue(
            ACCEPTANCE_1[item][0] in CANVAS and ACCEPTANCE_1[item][1](s[ACCEPTANCE_1[item][0]]), item))
        self.assertEqual({n for n, _ in ACCEPTANCE_1.values()} | {"f5_composer_understood"}, set(CANVAS))
        self.assertGreater(len(json.dumps(s["f1_salih_long"])), len(json.dumps(s["f1_salih_short"])) + 100)
        # K41: no data source today -> not sampled (no strip sample, no count field), listed in the report.
        self.assertFalse([n for n in s if re.search(r"cevap|_strip", n, re.I)])
        self.assertEqual(set(s["f3_ring_needs_you"]), {"composer", "ring"})
        self.assertEqual(set(s["f3_ring_needs_you"]["composer"]), set(shot_samples._composer()))

    def test_acceptance_3_run_shots_maps_each_sample_to_a_qml_file_and_size(self):
        def check(name):
            qml, w, h = run_shots.SURFACES[name]
            self.assertEqual(qml, next(f for p, f in QML_OF.items() if name.startswith(p)), name)
            self.assertTrue((run_shots.QML / qml).is_file(), name)
            self.assertEqual((w, h), run_shots.SIZES[0], name)
        each(self, CANVAS, check)
        self.assertEqual(run_shots.SIZES, ((1920, 1080), (1920, 1200)))


if __name__ == "__main__":
    unittest.main()
