"""Gate 6G C-5: every ALLOWED_SKIPS entry in scripts/test_parallel.py is derived from the code.

Each allowed id names a real test method whose module skips with exactly that reason, and
no schema-10 rollback proof may ever be allowed to skip. Source is read as text; no test
module is imported here. Only MissingOpenpyxlTests runs any: two modules, in a child process
that cannot see openpyxl.
"""

import ast
import contextlib
import importlib.util
import io
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("test_parallel", ROOT / "scripts" / "test_parallel.py")
tp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tp)

ROLLBACK = "the rollback release's commit is not in this clone"


def _methods(tree: ast.Module) -> set[str]:
    return {f"{cls.name}.{fn.name}" for cls in tree.body if isinstance(cls, ast.ClassDef)
            for fn in cls.body if isinstance(fn, ast.FunctionDef)}


def _string_literals(tree: ast.Module) -> set[str]:
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


class AllowListTests(unittest.TestCase):
    def test_every_allowed_skip_is_a_real_test_that_skips_with_that_reason(self) -> None:
        self.assertTrue(tp.ALLOWED_SKIPS)
        for test_id, reason in tp.ALLOWED_SKIPS.items():
            with self.subTest(test_id):
                package, module, rest = test_id.split(".", 2)
                self.assertEqual("tests", package)
                tree = ast.parse((ROOT / "tests" / f"{module}.py").read_text(encoding="utf-8"))
                self.assertIn(rest, _methods(tree))
                self.assertIn(reason, _string_literals(tree))

    def test_a_rollback_proof_is_never_allowed_to_skip(self) -> None:
        self.assertNotIn(ROLLBACK, tp.ALLOWED_SKIPS.values())
        self.assertFalse([t for t in tp.ALLOWED_SKIPS if "rollback" in t.lower()])


NOT_PROVEN = "NOT PROVEN: openpyxl is not installed in this Python; the real-library checks did not run"
XLSX_MODULES = ("tests.test_xlsx_edit", "tests.test_xlsx_real")
#: argv: "absent" (no openpyxl at all) or "folder" (an empty folder of that name), then the test modules.
CHILD = """
import importlib.machinery, sys, unittest

class Finder:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name != "openpyxl":
            return None
        if sys.argv[1] == "absent":
            raise ModuleNotFoundError("No module named 'openpyxl'", name=name)
        spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
        spec.submodule_search_locations = []
        return spec

sys.meta_path.insert(0, Finder)
unittest.main(module=None, argv=["child", "-v", *sys.argv[2:]])
"""


class MissingOpenpyxlTests(unittest.TestCase):
    def listed(self) -> list[str]:
        return sorted(test for test, reason in tp.ALLOWED_SKIPS.items() if reason == NOT_PROVEN)

    def gate(self, *skips) -> list[str]:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            problems = tp._gate_skips("ci", {"skipped": len(skips), "skips": [list(s) for s in skips]})
        self.assertEqual(out.getvalue().count("  skipped"), len(skips))  # every skip is printed, allowed or not
        return problems

    def test_neg_missing_library_is_skipped_as_not_proven(self) -> None:
        self.assertEqual(len(self.listed()), 16)
        for state in ("absent", "folder"):
            with self.subTest(state):
                child = subprocess.run([sys.executable, "-c", CHILD, state, *XLSX_MODULES], cwd=ROOT, text=True,
                                       capture_output=True, encoding="utf-8", errors="replace", timeout=300)
                self.assertEqual(child.returncode, 0, child.stderr[-2000:])
                skips = tp._skips(child.stderr)
                self.assertEqual(sorted(test for test, _ in skips), self.listed())
                self.assertEqual({reason for _, reason in skips}, {NOT_PROVEN})
                self.assertIn("(skipped=16)", child.stderr)
                self.assertEqual(self.gate(*skips), [])

    def test_neg_any_other_skip_is_still_refused(self) -> None:
        test = self.listed()[0]
        self.assertEqual(self.gate((test, NOT_PROVEN)), [])
        for other, reason in ((test, "openpyxl is not installed"), (test, NOT_PROVEN + " "), (test, ""),
                              (test + "_too", NOT_PROVEN), (test.rpartition(".")[0], NOT_PROVEN),
                              ("tests.test_xlsx_edit.EditTests.test_input_steps_are_not_changed", NOT_PROVEN),
                              ("tests.test_xlsx_real.RealLibraryTests.test_new", NOT_PROVEN),
                              ("tests.test_studio_xlsx.RoundTripTests.test_new", NOT_PROVEN), ("?", NOT_PROVEN)):
            with self.subTest(other, reason=reason):
                self.assertEqual(len(self.gate((test, NOT_PROVEN), (other, reason))), 1)


if __name__ == "__main__":
    unittest.main()
