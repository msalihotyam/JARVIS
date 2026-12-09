"""CIBRANCHRE1: a ci/ path segment in a lane report is not a CI branch (strings only, no state)."""
import importlib.util
import unittest
from pathlib import Path

from tests import adversarial

_SPEC = importlib.util.spec_from_file_location(
    "conveyor_ci_branch", Path(__file__).resolve().parents[1] / "scripts" / "conveyor.py")
conveyor = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(conveyor)

SHA = "9c24694a2015c117974456dca90a7e7b31e11bcf"
BASE = "b8768323a7d336aff89cd95b7f46ffb1a72b5592"
TRAIN388 = (  # the shape of the real INT-TRAIN388 report that was parked BLOCKED
    "STATUS: CI_PENDING\n"
    f"CANDIDATE SHA: {SHA}\n"
    "CI BRANCH: ci/int-train388\n"
    f"BASE: {BASE} (local main == origin/main, preflight OK)\n"
    "FILES: dev/ci/os_independent.txt, jarvis/conversation.py, jarvis/settings.py\n"
    "RUNS: 4685 tests, 0 failures\n"
    f"PUSHED: HEAD:refs/heads/ci/int-train388 (no force, not main); origin/main still {BASE}\n"
    "OPEN ISSUES: none\n")


def main_and_ci(text):
    return conveyor.Conveyor.main_and_ci(None, text)  # uses no instance state


class CiBranchReTest(unittest.TestCase):
    def test_train388_report_names_one_branch(self):
        self.assertEqual(set(conveyor.CI_BRANCH_RE.findall(TRAIN388)), {"int-train388"})
        self.assertEqual(main_and_ci(TRAIN388), (None, SHA, "int-train388"))

    def test_branch_forms_still_match_as_on_base(self):
        # base results (b8768323): each of these gave ["x"]
        for text in ("refs/heads/ci/x", "origin/ci/x", "ci/x", "`ci/x`", "(ci/x)",
                     "HEAD:refs/heads/ci/x", "refs/remotes/origin/ci/x", "CI BRANCH: ci/x."):
            with self.subTest(text=text):
                self.assertEqual(conveyor.CI_BRANCH_RE.findall(text), ["x"])

    def test_path_segments_never_match(self):
        # base: dev/ci/a.txt -> ["a.txt"], a/ci/b -> ["b"] (the bug); x-ci/y, x.ci/y -> [] already
        for text in ("dev/ci/a.txt", "a/ci/b", "x-ci/y", "x.ci/y", "dev/ci/os_independent.txt",
                     "upstream/ci/b", "ci/a/b", "dev/origin/ci/x.txt", "src/refs/heads/ci/x.py",
                     "C:\\dev\\ci/foo.txt", "dev\\ci\\x.txt"):
            with self.subTest(text=text):
                self.assertEqual(conveyor.CI_BRANCH_RE.findall(text), [])

    def test_second_branch_is_still_refused(self):
        for extra in ("PUSHED: HEAD:refs/heads/ci/b", "remote: origin/ci/b", "also ci/b"):
            with self.subTest(extra=extra):
                why, sha, name = main_and_ci(f"CANDIDATE SHA: {SHA}\nCI BRANCH: ci/a\n{extra}\n")
                self.assertEqual((why, sha, name), ("the report names 2 ci/* branches, not one", None, None))

    def test_path_only_report_names_no_branch(self):
        why, sha, _ = main_and_ci(f"CANDIDATE SHA: {SHA}\nFILES: dev/ci/a.txt\n")
        self.assertEqual((why, sha), ("the report names 0 ci/* branches, not one", None))

    def test_hostile_text_never_raises_and_adds_no_branch(self):
        def check(value):
            self.assertEqual(main_and_ci(f"CANDIDATE SHA: {SHA}\nCI BRANCH: ci/a\n{value}\n")[2], "a")
        adversarial.each(self, adversarial.HOSTILE_TEXT, check)


class CiTargetReUnchangedTest(unittest.TestCase):
    """The prompt check (Conveyor slice check) uses CI_TARGET_RE, not CI_BRANCH_RE: unchanged."""

    def test_pattern_and_current_inputs(self):
        self.assertEqual(conveyor.CI_TARGET_RE.pattern, r"CI BRANCH:?[ \t]*`?ci/(\S*?)`?[.,;:)]?(?=\s|$)")
        for text, want in (("CI BRANCH: ci/int-train388\n", ["int-train388"]),
                           ("CI BRANCH `ci/int1`.", ["int1"]),
                           ("CI BRANCH: ci/a\nCI BRANCH: ci/b", ["a", "b"]),
                           ("FILES: dev/ci/os_independent.txt\nHEAD:refs/heads/ci/x", [])):
            with self.subTest(text=text):
                self.assertEqual(conveyor.CI_TARGET_RE.findall(text), want)


if __name__ == "__main__":
    unittest.main()
