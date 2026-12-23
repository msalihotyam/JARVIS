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
#: The tests that need the real library. XLSXCI1: CI installs it, so none of them may skip there.
REAL_LIBRARY = tuple(sorted(
    [f"tests.test_xlsx_edit.ReloadTests.{name}" for name in (
        "test_table_header_and_totals_row_refused",
        "test_table_without_header_row_can_be_edited",
        "test_append_goes_below_a_blank_table_header",
        "test_array_formula_range_refused",
        "test_array_formula_of_one_cell_can_be_replaced",
        "test_unreadable_array_range_refused",
        "test_reversed_range_refused",
        "test_workbook_loaded_with_values_only_refused",
        "test_date_format_answer_equals_the_library",
        "test_hyperlink_goes_with_the_old_value",
        "test_append_does_not_land_on_a_cell_with_only_a_link",
        "test_number_outside_the_dates_refused_in_a_date_cell",
        "test_streaming_workbooks_refused",
    )] + [f"tests.test_xlsx_real.RealLibraryTests.{name}" for name in (
        "test_formula_text_opens_as_text",
        "test_created_file_loads_back_equal",
        "test_created_file_has_wide_columns",
    )]))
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
    def gate(self, *skips) -> list[str]:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            problems = tp._gate_skips("ci", {"skipped": len(skips), "skips": [list(s) for s in skips]})
        self.assertEqual(out.getvalue().count("  skipped"), len(skips))  # every skip is printed, allowed or not
        return problems

    def test_neg_missing_library_is_skipped_as_not_proven(self) -> None:
        self.assertEqual(len(set(REAL_LIBRARY)), 16)
        for state in ("absent", "folder"):
            with self.subTest(state):
                child = subprocess.run([sys.executable, "-c", CHILD, state, *XLSX_MODULES], cwd=ROOT, text=True,
                                       capture_output=True, encoding="utf-8", errors="replace", timeout=300)
                self.assertEqual(child.returncode, 0, child.stderr[-2000:])
                skips = tp._skips(child.stderr)
                self.assertEqual(sorted(test for test, _ in skips), list(REAL_LIBRARY))
                self.assertEqual({reason for _, reason in skips}, {NOT_PROVEN})
                self.assertIn("(skipped=16)", child.stderr)
                self.assertEqual(len(self.gate(*skips)), 16)  # XLSXCI1: named, and each one refused

    def test_neg_openpyxl_skip_is_no_longer_allowed(self) -> None:
        for test in REAL_LIBRARY:
            with self.subTest(test):
                self.assertNotIn(test, tp.ALLOWED_SKIPS)
                self.assertEqual(self.gate((test, NOT_PROVEN)),
                                 [f"ci: {test} skipped ({NOT_PROVEN}) and is not on the allowed-skip list"])
        self.assertEqual([r for r in tp.ALLOWED_SKIPS.values() if "openpyxl" in r.lower()], [])

    def test_neg_any_other_skip_is_still_refused(self) -> None:
        allowed = next(iter(tp.ALLOWED_SKIPS.items()))
        self.assertEqual(self.gate(allowed), [])
        test = REAL_LIBRARY[0]
        for other, reason in ((allowed[0], NOT_PROVEN), (test, allowed[1]), (test, NOT_PROVEN),
                              (test, "openpyxl is not installed"), (test, NOT_PROVEN + " "), (test, ""),
                              (test + "_too", NOT_PROVEN), (test.rpartition(".")[0], NOT_PROVEN),
                              ("tests.test_xlsx_edit.EditTests.test_input_steps_are_not_changed", NOT_PROVEN),
                              ("tests.test_xlsx_real.RealLibraryTests.test_new", NOT_PROVEN),
                              ("tests.test_studio_xlsx.RoundTripTests.test_new", NOT_PROVEN), ("?", NOT_PROVEN)):
            with self.subTest(other, reason=reason):
                self.assertEqual(len(self.gate(allowed, (other, reason))), 1)

    def test_neg_near_miss_of_an_allowed_skip_is_refused(self) -> None:
        """XLSXCI1FIX: one half stays exactly as allowed, so only an exact match of the other half refuses."""
        for test, reason in tp.ALLOWED_SKIPS.items():
            self.assertEqual(self.gate((test, reason)), [])
            for other in (test + " ", " " + test, test + "_too", test + ".test_new", test[:-1], test.upper(),
                          test.removeprefix("tests."), test.rpartition(".")[0], ""):
                with self.subTest(id=other):
                    self.assertEqual(self.gate((test, reason), (other, reason)),
                                     [f"ci: {other} skipped ({reason}) and is not on the allowed-skip list"])
            for other in (reason + " ", " " + reason, reason + " too", reason + ".", reason[:-1], reason.upper(), ""):
                with self.subTest(test, reason=other):
                    self.assertEqual(self.gate((test, reason), (test, other)),
                                     [f"ci: {test} skipped ({other}) and is not on the allowed-skip list"])

    def test_neg_allowed_id_with_the_reason_of_another_entry_is_refused(self) -> None:
        """XLSXCI1FIX2: both halves are on the list, but not as one entry."""
        pairs = [(test, other) for test, reason in tp.ALLOWED_SKIPS.items()
                 for other in sorted(set(tp.ALLOWED_SKIPS.values()) - {reason})]
        self.assertEqual({test for test, _ in pairs}, set(tp.ALLOWED_SKIPS))  # no entry is left out
        for test, other in pairs:
            with self.subTest(test, reason=other):
                self.assertEqual(self.gate((test, other)),
                                 [f"ci: {test} skipped ({other}) and is not on the allowed-skip list"])

    def test_neg_null_reason_is_refused(self) -> None:
        """XLSXCI1FIX2: a shard report is JSON, so a reason can be null; no listed reason is not a match."""
        for test in (*REAL_LIBRARY, *tp.ALLOWED_SKIPS, "tests.test_new.NewTests.test_new", "", "?", None):
            with self.subTest(test):
                self.assertEqual(self.gate((test, None)),
                                 [f"ci: {test} skipped (None) and is not on the allowed-skip list"])

    def test_neg_id_or_reason_that_is_no_text_is_refused(self) -> None:
        allowed, text = next(iter(tp.ALLOWED_SKIPS.items()))
        for odd in (False, True, 0, 1.5, [], {}, [text], {allowed: text}):
            for test, reason in ((allowed, odd), (REAL_LIBRARY[0], odd), (odd, text), (odd, None), (odd, odd)):
                with self.subTest(test=test, reason=reason):
                    self.assertEqual(self.gate((test, reason)),
                                     [f"ci: {test} skipped ({reason}) and is not on the allowed-skip list"])


if __name__ == "__main__":
    unittest.main()
