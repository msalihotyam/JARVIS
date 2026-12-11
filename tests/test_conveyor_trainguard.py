"""TRAINGUARD1A: every train INT runs the fixed jarvis-scanning guard modules locally, whatever its members say."""
import io
import pathlib
import re
import shutil
import tempfile
import unittest
from unittest import mock

from tests import adversarial
from tests import test_conveyor_train as tct
from tests import test_talk_tg_in_offset as offset_guard

conveyor = tct.conveyor
ROOT = pathlib.Path(__file__).resolve().parent.parent
GUARD_LINE = "GUARD MODULES: " + " ".join(conveyor.TRAIN_GUARDS)


def _train_text(case, members):
    """Render one train through the TRAIN1 fixture (temp repo, fake git); returns the prompt text."""
    f = tct.TestTrain("test_two_ready_slices_one_train_and_manifest")
    f.setUp()
    case.addCleanup(f.doCleanups)
    case.addCleanup(f.tearDown)
    ap = f.train({"train_ready": members(f)})
    return f.text(ap["train_open"]["id"])


class GuardListTests(unittest.TestCase):
    def test_fixed_list_only_existing_modules(self):
        self.assertEqual(conveyor.TRAIN_GUARDS, ("tests.test_talk_tg_in_offset", "tests.test_voice_decode",
                                                 "tests.test_n6_root", "tests.test_conv_request",
                                                 "tests.test_talk_phone_send"))
        self.assertIsInstance(conveyor.TRAIN_GUARDS, tuple)  # immutable: nothing appends to or clears it
        for name in conveyor.TRAIN_GUARDS:
            self.assertTrue(ROOT.joinpath(*name.split(".")).with_suffix(".py").is_file(), name)
        for dropped in ("test_face_dictavail", "test_fail_show"):  # spec candidates absent on the base
            self.assertFalse((ROOT / "tests" / f"{dropped}.py").exists(), dropped)

    def test_int_template_runs_the_guard_line(self):
        step2 = [ln for ln in (ROOT / "scripts/chain_templates/INT.md").read_text(encoding="utf-8").splitlines()
                 if ln.startswith("2. Checks:")]
        self.assertEqual(len(step2), 1)
        self.assertIn('"GUARD MODULES:" line, every module on it, always', step2[0])
        self.assertIn("a member entry never drops one", step2[0])


class TrainPromptTests(unittest.TestCase):
    def test_train_prompt_carries_the_guard_line_once(self):
        t = _train_text(self, lambda f: [f.mem("A", "1" * 40, ["scripts/a.py"], 1),
                                         f.mem("B", "2" * 40, ["scripts/b.py"], 2)])
        self.assertEqual(re.findall(r"(?m)^GUARD MODULES:.*$", t), [GUARD_LINE])

    def test_member_entry_cannot_empty_or_change_the_list(self):
        values = ([], (), "", None, False, {}, "tests.test_conveyor", *adversarial.HOSTILE_TEXT[:5])

        def check(value):
            def members(f):
                m = f.mem("A", "1" * 40, ["jarvis/x.py"], 1)
                m.update({"guards": value, "guard_modules": value, "tests": value, "skip_guards": value,
                          "GUARD MODULES": value})
                return [m]
            self.assertEqual(re.findall(r"(?m)^GUARD MODULES:.*$", _train_text(self, members)), [GUARD_LINE])
        adversarial.each(self, values, check)


class ReplayTests(unittest.TestCase):
    """INT-TRAIN397 replay: a member adds a jarvis/ offset writer without pinning it; the train's guard run is red."""

    def run_offset_guard(self, rogue):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="trainguard-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        shutil.copytree(ROOT / "jarvis", tmp / "jarvis",
                        ignore=lambda d, names: [n for n in names if not (n.endswith(".py")
                                                                          or (pathlib.Path(d) / n).is_dir())
                                                 or n == "__pycache__"])
        if rogue:
            (tmp / "jarvis" / "rogue_offset.py").write_text(
                "def advance(store, offset):\n    store.save(offset)\n", encoding="utf-8")
        suite = unittest.TestSuite([offset_guard.SingleWriterTests("test_no_other_offset_writer_in_jarvis")])
        with mock.patch.object(offset_guard, "ROOT", tmp):
            return unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)

    def test_unpinned_offset_writer_blocks_on_the_guard(self):
        t = _train_text(self, lambda f: [f.mem("TG", "3" * 40, ["jarvis/rogue_offset.py"], 1)])
        self.assertIn(GUARD_LINE, t)
        self.assertIn("tests.test_talk_tg_in_offset", conveyor.TRAIN_GUARDS)
        clean = self.run_offset_guard(rogue=False)
        self.assertTrue(clean.wasSuccessful(), clean.failures + clean.errors)  # control: the copy alone is green
        red = self.run_offset_guard(rogue=True)
        self.assertEqual((len(red.failures), len(red.errors)), (1, 0))
        self.assertIn("rogue_offset.py", red.failures[0][1])


if __name__ == "__main__":
    unittest.main()
