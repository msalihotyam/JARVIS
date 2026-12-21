"""BRAINPICK1: the persisted brain pick (brain_choice) and the pick's own allowlist (brain_override.choose)."""
import json
import os
import subprocess  # nosec B404 - a second python process reads the saved pick: no shell, fixed argv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_choice, brain_override
from jarvis.brain_override import Refused
from tests.adversarial import each

REPO = Path(__file__).resolve().parents[1]


class ChooseTest(unittest.TestCase):
    def test_every_family_takes_every_ladder_effort(self):
        for family in brain_override.FAMILIES:
            for effort in brain_override.EFFORT_LADDER + (None,):
                self.assertEqual(brain_override.choose(family, effort), (family, effort))

    def test_neg_outside_the_allowlist_is_refused(self):
        def model(value):
            self.assertEqual(brain_override.choose(value, "high"), Refused("unknown_model"))
        each(self, ["gpt", "gpt-5", "o3", "chatgpt", "claude-opus-4", "claude-fable-5-2", "default", "", "Opus",
                    "opus ", "op/us", "sonnet[1m]", "x" * 65, None, 5, b"opus", ("opus",)], model)

        def effort(value):
            self.assertEqual(brain_override.choose("opus", value), Refused("bad_effort"))
        each(self, ["ultra", "", "HIGH", " high", 3, True, ["high"]], effort)

    def test_catalog_rows_admit_their_own_efforts_only(self):
        catalog = [{"id": "opus-next", "efforts": ["low", "high", "bogus"]}, {"id": "haiku", "efforts": []},
                   {"id": "claude-opus-4", "efforts": ["high"]}, "junk", {"id": 5}]
        self.assertEqual(brain_override.choose("opus-next", "high", catalog), ("opus-next", "high"))
        self.assertEqual(brain_override.choose("opus-next", "max", catalog), Refused("bad_effort"))
        self.assertEqual(brain_override.choose("opus-next", "bogus", catalog), Refused("bad_effort"))
        self.assertEqual(brain_override.choose("haiku", "high", catalog), Refused("bad_effort"))  # the row wins
        self.assertEqual(brain_override.choose("haiku", None, catalog), ("haiku", None))
        self.assertEqual(brain_override.choose("claude-opus-4", "high", catalog), Refused("unknown_model"))
        self.assertEqual(brain_override.choose("opus-next", "high"), Refused("unknown_model"))  # no catalog


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.file = brain_choice.path(self.root)

    def write(self, raw):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_bytes(raw)

    def test_path_and_missing_file(self):
        self.assertEqual(self.file, self.root / "talk" / "state" / "brain_choice.json")
        self.assertIsNone(brain_choice.load(self.root))
        self.assertEqual(brain_choice.DEFAULT, ("fable", "high"))

    def test_neg_unknown_family_refused_default_kept(self):
        refused = [("gpt", "high"), ("gpt-5", None), ("claude-opus-4", "high"), ("default", "high"),
                   ("opus", "ultra"), (None, "high"), ("Opus", "high")]
        for family, effort in refused:
            self.assertIsInstance(brain_choice.save(self.root, family, effort), Refused)
        self.assertFalse(self.file.parent.exists())  # nothing written, not even the folder
        self.assertIsNone(brain_choice.load(self.root))
        self.assertEqual(brain_choice.save(self.root, "opus", "max"), ("opus", "max"))
        before = self.file.read_bytes()
        for family, effort in refused:
            self.assertIsInstance(brain_choice.save(self.root, family, effort), Refused)
        self.assertEqual(self.file.read_bytes(), before)  # the kept pick stays as it was
        self.assertEqual(brain_choice.load(self.root), ("opus", "max"))
        self.assertEqual(os.listdir(self.file.parent), ["brain_choice.json"])  # no temp file left

    def test_neg_bad_choice_file_falls_back(self):
        good = b'{"family": "opus", "effort": "max"}'
        bad = [b"", b"{", b"\xff\xfe{}", b"[]", b'"opus"', b"null", b"5", b'{"family": "opus"}',
               b'{"family": "opus", "effort": "max", "extra": 1}', b'{"family": "gpt", "effort": "high"}',
               b'{"family": "opus", "effort": "ultra"}', b'{"family": "claude-opus-4", "effort": null}',
               b'{"family": ["opus"], "effort": "max"}', b"[" * 3000, good + b" " * brain_choice.MAX_BYTES]

        def check(raw):
            self.write(raw)
            self.assertIsNone(brain_choice.load(self.root))
        each(self, bad, check)
        self.write(good)
        self.assertEqual(brain_choice.load(self.root), ("opus", "max"))
        self.file.unlink()
        self.file.mkdir()  # a folder where the file should be
        self.assertIsNone(brain_choice.load(self.root))

    def test_a_failed_write_keeps_the_old_pick_and_no_temp(self):
        brain_choice.save(self.root, "sonnet", "low")
        with mock.patch.object(brain_choice.os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                brain_choice.save(self.root, "haiku", None)
        self.assertEqual(brain_choice.load(self.root), ("sonnet", "low"))
        self.assertEqual(os.listdir(self.file.parent), ["brain_choice.json"])

    def test_choice_persists_across_restart(self):
        self.assertEqual(brain_choice.save(self.root, "haiku", None), ("haiku", None))
        self.assertEqual(json.loads(self.file.read_text("utf-8")), {"family": "haiku", "effort": None})
        code = "import sys; from jarvis import brain_choice; print(repr(brain_choice.load(sys.argv[1])))"
        out = subprocess.run([sys.executable, "-c", code, str(self.root)], cwd=REPO, capture_output=True,  # nosec B603
                             text=True, timeout=120, check=True)
        self.assertEqual(out.stdout.strip(), repr(("haiku", None)))

if __name__ == "__main__":
    unittest.main()
