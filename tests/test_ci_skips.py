"""Gate 6G C-5: every ALLOWED_SKIPS entry in scripts/test_parallel.py is derived from the code.

Each allowed id names a real test method whose module skips with exactly that reason, and
no schema-10 rollback proof may ever be allowed to skip. Source is read as text; no test
module is imported here. LocalOnlySkipTests does the same for LOCAL_ALLOWED_SKIPS, which CI never
accepts. MissingOpenpyxlTests runs two modules, in a child process that cannot
see openpyxl; ExpectedFailureTests runs a small module of its own in a temporary folder.
"""

import argparse
import ast
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


class LocalOnlySkipTests(unittest.TestCase):
    """CIOFFICE1: without python-docx and python-pptx the real-library tests skip here; in CI that skip is red."""

    OFFICE = {
        "tests.test_office_real.WordTests.test_word_round_trip_with_the_real_library":
            "NOT PROVEN: python-docx is not installed in this Python; the real-library checks did not run",
        "tests.test_office_real.PowerPointTests.test_powerpoint_round_trip_with_the_real_library":
            "NOT PROVEN: python-pptx is not installed in this Python; the real-library checks did not run",
    }

    def gate(self, label, ci, *skips) -> list[str]:
        with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.dict(os.environ, {"CI": ci}):
            problems = tp._gate_skips(label, {"skipped": len(skips), "skips": [list(s) for s in skips]})
        self.assertEqual(out.getvalue().count("  skipped"), len(skips))
        return problems

    def test_every_local_skip_is_a_real_test_that_skips_with_that_reason(self) -> None:
        self.assertEqual(tp.LOCAL_ALLOWED_SKIPS, self.OFFICE)  # nothing else gets this easier list
        tree = ast.parse((ROOT / "tests" / "test_office_real.py").read_text(encoding="utf-8"))
        for test, reason in self.OFFICE.items():
            with self.subTest(test):
                self.assertIn(test.split(".", 2)[2], _methods(tree))
                self.assertIn(reason, _string_literals(tree))

    def test_neg_office_skip_is_red_in_ci(self) -> None:
        for test, reason in self.OFFICE.items():
            self.assertNotIn(test, tp.ALLOWED_SKIPS)
            # the aggregate, read anywhere, and CI's os-shadow job, a run without a shard
            for label, ci in (("ci", "true"), ("shard 1/16", "true"), ("shard 1/16", ""), ("local", "true")):
                with self.subTest(test, label=label, ci=ci):
                    self.assertEqual(self.gate(label, ci, (test, reason)),
                                     [f"{label}: {test} skipped ({reason}) and is not on the allowed-skip list"])

    def test_local_run_accepts_exactly_these_skips(self) -> None:
        self.assertEqual(self.gate("local", "", *self.OFFICE.items(), *tp.ALLOWED_SKIPS.items()), [])
        (word, word_reason), (slides, slides_reason) = self.OFFICE.items()
        for test, reason in ((word, slides_reason), (slides, word_reason), (word, word_reason + " "), (word, ""),
                             (word + "_too", word_reason), (word.rpartition(".")[0], word_reason)):
            with self.subTest(test, reason=reason):
                self.assertEqual(len(self.gate("local", "", (test, reason))), 1)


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

    def malformed(self, entry) -> None:
        """One bad entry between two allowed ones: one named problem, and the entry after it is still read."""
        allowed = list(next(iter(tp.ALLOWED_SKIPS.items())))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            problems = tp._gate_skips("ci", {"skipped": 3, "skips": [allowed, entry, allowed]})
        self.assertEqual(problems, [f"ci: malformed skip entry {ascii(entry)[:200]}, not [id, reason]"])
        self.assertEqual(out.getvalue().count("  skipped"), 3)
        self.assertEqual(out.getvalue().count(f"  skipped (NOT ALLOWED): malformed entry {ascii(entry)[:200]}\n"), 1)

    def test_two_key_object_skip_refused(self) -> None:
        """PK3CI1: a two-key object unpacks into its keys, so an allowed id and reason as keys passed."""
        for test, reason in tp.ALLOWED_SKIPS.items():
            for entry in ({test: 1, reason: 2}, {"test": test, "reason": reason}):
                with self.subTest(entry):
                    self.malformed(entry)

    def test_malformed_skip_named_not_raised(self) -> None:
        test, reason = next(iter(tp.ALLOWED_SKIPS.items()))
        for entry in (None, 1, 1.5, True, "", "ab", test, [], [test], [test, reason, ""], [[test, reason]], {},
                      {test: reason}, {test: 1, reason: 2, "x": 3}, "\ud800", "x" * 5000):
            with self.subTest(ascii(entry)[:60]):
                self.malformed(entry)

    def test_class_and_module_skip_not_credited(self) -> None:
        """PK3CI1: output without a record; the skip after a passed test is never that test's."""
        before = "test_a (tests.test_m.Other.test_a) ... ok\n"
        after = "test_b (tests.test_m.Other.test_b) ... skipped 'own'\n"
        loader = "unittest.loader.ModuleSkipped.tests.test_m"
        for line, name in (("setUpClass (tests.test_m.Gated)", "tests.test_m.Gated"),
                           ("tearDownClass (tests.test_m.Gated)", "tests.test_m.Gated"),
                           ("setUpClass (tests.test_m.make.<locals>.Gated)", "tests.test_m.make.<locals>.Gated"),
                           ("setUpModule (tests.test_m)", "tests.test_m"),
                           ("tearDownModule (tests.test_m)", "tests.test_m"),
                           (f"tests.test_m ({loader})", loader)):
            with self.subTest(line):
                self.assertEqual(tp._skips(f"{before}{line} ... skipped 'no'\n{after}"),
                                 [[name, "no"], ["tests.test_m.Other.test_b", "own"]])
        for doc in ("Uses setUpClass (tests.test_m.Gated) first", "setUpModule (tests.test_m)."):  # words, no hook
            with self.subTest(doc):
                self.assertEqual(tp._skips(f"test_a (tests.test_m.Other.test_a)\n{doc} ... skipped 'no'\n"),
                                 [["tests.test_m.Other.test_a", "no"]])


#: The tests of a child module: the outcome is what ``{mark}`` and ``{body}`` make of each.
XF_MODULE = """
import sys
import unittest

class T(unittest.TestCase):
    {mark}
    def test_plain(self):
        {body}

    {mark}
    def test_with_docstring(self):
        \"\"\"A first line that unittest prints.\"\"\"
        {body}

    {mark}
    def test_noisy(self):
        print("noise", file=sys.stderr)
        {body}

    def test_z_passes(self):
        pass
"""
XF_IDS = [f"tests.test_xf.T.{name}" for name in ("test_noisy", "test_plain", "test_with_docstring", "test_z_passes")]

#: test_a writes ``{noise}`` and then passes or ends as ``{mark}`` and ``{body}`` say; ``{mark_b}`` is test_b's.
MARKER_MODULE = """
import sys
import unittest

class T(unittest.TestCase):
    {mark}
    def test_a(self):
        {noise}
        {body}

    {mark_b}
    def test_b(self):
        pass
"""
MARKER_IDS = ["tests.test_xf.T.test_a", "tests.test_xf.T.test_b"]
XFAIL = "@unittest.expectedFailure"


class ExpectedFailureTests(unittest.TestCase):
    """XFAIL1: a real child run, then the two gates that read it: CI's aggregate and the local run."""

    def run_module(self, mark: str, body: str) -> tuple:
        return self.run_source(XF_MODULE.format(mark=mark, body=body), XF_IDS)

    def run_source(self, source: str, ids: list) -> tuple:
        """(the unit's Result, aggregate's exit code, its output lines)"""
        discovery = {"modules": {"test_xf": {"split": False, "classes": {"T": ids}}}, "errors": [], "serial": ids}
        with tempfile.TemporaryDirectory() as tmp:
            root, reports = Path(tmp), Path(tmp, "reports")
            (root / "tests").mkdir()
            reports.mkdir()
            (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (root / "tests" / "test_xf.py").write_text(source, encoding="utf-8")
            units = tp.build_units(discovery, set(), {})
            with mock.patch.object(tp, "ROOT", root), contextlib.redirect_stdout(io.StringIO()) as out, \
                    mock.patch.object(tp, "discover", lambda _: ["tests.test_xf"]), \
                    mock.patch.object(tp, "discover_tests", lambda *a, **k: discovery), \
                    mock.patch.object(tp, "ui_modules", lambda _: set()), \
                    mock.patch.object(tp, "load_durations", lambda *a, **k: {}):
                results = [tp.run_unit(sys.executable, unit, dict(os.environ), None) for unit in units]
                tp._write_report(reports / "r.json", (1, 1), units, results, 1.0, all(r.ok for r in results), [], discovery)
                code = tp.aggregate(argparse.Namespace(aggregate=str(reports), shards=1, python=sys.executable,
                                                       durations=5, write_durations=""))
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].accounted, results[0].output[-400:])
        return results[0], code, out.getvalue().splitlines()

    def check_refused(self, result, code: int, lines: list, reason: str, *other: str) -> None:
        self.assertEqual((code, lines[-1]), (1, "FAILED"))
        self.assertEqual([ln for ln in lines if ln.startswith("  skipped")],
                         [f"  skipped (NOT ALLOWED): {test}: {reason}" for test in XF_IDS[:3]])
        self.assertEqual([ln for ln in lines if ln.startswith("PROBLEM: ")],
                         [f"PROBLEM: {problem}" for problem in other]
                         + [f"PROBLEM: shard 1/1: {test} skipped ({reason}) and is not on the allowed-skip list"
                            for test in XF_IDS[:3]])
        self.assertIn("Ran 4 tests over 1 shards (discovered 4; skipped=3, failures=0, errors=0)", lines)
        with contextlib.redirect_stdout(io.StringIO()):   # main() gates a local run with the same call
            local = tp._gate_skips("local", {"skipped": result.skipped, "skips": result.skips})
        self.assertEqual(local, [f"local: {test} skipped ({reason}) and is not on the allowed-skip list" for test in XF_IDS[:3]])

    def test_neg_expected_failure_is_red_and_named(self) -> None:
        result, code, lines = self.run_module("@unittest.expectedFailure", "self.fail('known')")
        self.assertEqual(result.returncode, 0)            # unittest itself calls this run OK
        self.check_refused(result, code, lines, "expected failure")

    def test_neg_unexpected_success_is_red_and_named(self) -> None:
        result, code, lines = self.run_module("@unittest.expectedFailure", "pass")
        self.check_refused(result, code, lines, "unexpected success", "shard 1/1: red")

    def test_neg_a_marker_after_text_without_a_line_end_is_named(self) -> None:
        """XFAIL1FIX form (c)."""
        result, code, lines = self.run_module("@unittest.expectedFailure", "sys.stderr.write('x'); self.fail('known')")
        self.check_refused(result, code, lines, "expected failure")

    def test_neg_an_outcome_that_cannot_be_named_is_still_red(self) -> None:
        """A run without a record: its last line counts the outcomes, and the count alone keeps it red."""
        result, _, _ = self.run_module("@unittest.expectedFailure", "self.fail('known')")
        result = tp.Result(result.unit, [], 0, result.output, 0.1)
        self.assertEqual((result.skipped, result.skips), (3, []))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tp._gate_skips("local", {"skipped": result.skipped, "skips": result.skips}),
                             ["local: 3 skipped, but 0 named"])

    def test_a_passing_module_stays_green(self) -> None:
        result, code, lines = self.run_module("", "pass")
        self.assertEqual((code, lines[-1], result.skips), (0, "OK", []))
        self.assertIn("Ran 4 tests over 1 shards (discovered 4; skipped=0, failures=0, errors=0)", lines)

    def run_noise(self, noise: str, mark: str = "", body: str = "pass", mark_b: str = "") -> tuple:
        return self.run_source(MARKER_MODULE.format(noise=noise, mark=mark, body=body, mark_b=mark_b), MARKER_IDS)

    def test_neg_text_of_a_passing_test_is_no_outcome(self) -> None:
        """XFAIL1FIX forms (a) and (b), and the same text in other shapes."""
        record = "test_b (tests.test_xf.T.test_b) ... "
        for stream in ("stderr", "stdout"):
            for text in ("expected failure\\n", "unexpected success\\n", "x ... expected failure\\n",
                         "x ... skipped 'no'\\n", f"\\n{record}unexpected success\\n", f"\\n{record}skipped 'no'\\n"):
                with self.subTest(stream, text=text):
                    result, code, lines = self.run_noise(f'sys.{stream}.write("{text}")')
                    self.assertEqual((result.skipped, result.skips), (0, []))
                    self.assertEqual((code, lines[-1]), (0, "OK"))

    def test_neg_text_of_a_passing_test_does_not_take_the_name(self) -> None:
        """test_a passes, whatever it writes; the one unexpected success is test_b's."""
        for text in ("expected failure\\n", "x", "unexpected success\\n", "x ... skipped 'no'\\n"):
            with self.subTest(text):
                result, code, _ = self.run_noise(f'sys.stderr.write("{text}")', mark_b=XFAIL)
                self.assertEqual((result.skipped, result.skips), (1, [[MARKER_IDS[1], "unexpected success"]]))
                self.assertEqual(code, 1)

    def test_neg_a_name_the_test_wrote_is_not_the_name(self) -> None:
        """XFAIL1FIX form (d)."""
        name = "test_b (tests.test_xf.T.test_b)"
        for text in (name, f"{name}\\n", f"\\n{name}\\n", f"\\n{name} ... ", "test_o (tests.test_other.T.test_o) ... ok\\n"
                     "test_p (tests.test_other.T.test_p) ... "):
            for mark, body, reason in ((XFAIL, "self.fail('known')", "expected failure"), (XFAIL, "pass", "unexpected success"),
                                       ("", "self.skipTest('no')", "no")):
                with self.subTest(text, reason=reason):
                    result, code, _ = self.run_noise(f'sys.stderr.write("{text}")', mark, body)
                    self.assertEqual((result.skipped, result.skips), (1, [[MARKER_IDS[0], reason]]))
                    self.assertEqual(code, 1)

    def test_every_skipped_subtest_is_named(self) -> None:
        body = "[self.skip_one(i) for i in range(3)]\\n\\n    def skip_one(self, i):\\n        with self.subTest(i=i): self.skipTest(str(i))"
        result, code, _ = self.run_noise("pass", body=body.replace("\\n", chr(10)))
        self.assertEqual((result.skipped, result.skips), (3, [[MARKER_IDS[0], str(i)] for i in range(3)]))
        self.assertEqual(code, 1)

    def test_neg_an_attribute_named_test_case_does_not_take_the_name(self) -> None:
        """XFAIL1FIX2: only unittest's own subtest stands for another test."""
        for mark, body, reason in (("", "self.skipTest('no')", "no"), (XFAIL, "self.fail('known')", "expected failure"),
                                   (XFAIL, "pass", "unexpected success"),
                                   ("", "with self.subTest(i=1): self.skipTest('no')", "no")):
            with self.subTest(body, reason=reason):
                result, code, _ = self.run_noise("self.test_case = unittest.FunctionTestCase(len)", mark, body)
                self.assertEqual((result.skipped, result.skips), (1, [[MARKER_IDS[0], reason]]))
                self.assertEqual(code, 1)

    def test_neg_a_list_of_errors_is_no_outcome(self) -> None:
        """The text of a failure is printed after the last test, which was skipped."""
        result, _, _ = self.run_noise("pass", body="self.fail('x\\nunexpected success')", mark_b="@unittest.skip('no')")
        self.assertIn("unexpected success", result.output.splitlines())
        self.assertEqual((result.failures, result.skipped, result.skips), (1, 1, [[MARKER_IDS[1], "no"]]))

    def test_neg_other_text_around_an_outcome_changes_nothing(self) -> None:
        """XFAIL1FIX: text written outside the test's own body, each with one skip that is allowed."""
        skip, bad, known = "self.skipTest('no tool')", "self.skipTest('bad')", "self.fail('known')"
        a, b = MARKER_IDS
        allowed, xfail = [a, "no tool"], [b, "expected failure"]
        for case, extra, body, mark_b, body_b, code, skips in (
                ("OK at exit", "import atexit; atexit.register(lambda: print('OK', file=sys.stderr))", skip, XFAIL, known, 1, [allowed, xfail]),
                ("a skip in tearDown", "def tearDown(self): print(\"skipped 'no tool'\", file=sys.stderr)", bad, "", "pass", 1, [[a, "bad"]]),
                ("a skip in tearDownClass", "tearDownClass = classmethod(lambda c: print(\"skipped 'no tool'\", file=sys.stderr))",
                 skip, XFAIL, known, 1, [allowed, xfail]),
                ("ok in tearDownClass", "tearDownClass = classmethod(lambda c: print('ok', file=sys.stderr))", skip, "", "pass", 0, [allowed]),
                ("another text for the test", "def __str__(self): return super().__str__() + ' [x]' * ('test_b' in self.id())",
                 "pass", "", skip, 1, [[b, "no tool"]]),
                ("a docstring", "", skip, "", "'''Copy ... skipped files are listed'''", 0, [allowed]),
                ("a log line", "", skip, "", "sys.stderr.write(\"skipped 'x.cfg'\\nloading\")", 0, [allowed])):
            source = MARKER_MODULE.format(noise="pass", mark="", body=body, mark_b=mark_b).replace(
                "class T(unittest.TestCase):\n", f"class T(unittest.TestCase):\n    {extra}\n")
            source = source.rstrip().removesuffix("pass") + body_b + "\n"
            with self.subTest(case), mock.patch.object(tp, "ALLOWED_SKIPS", {a: "no tool"}):
                result, got, _ = self.run_source(source, MARKER_IDS)
                self.assertEqual((result.skipped, result.skips, got), (len(skips), skips, code))

    def test_a_skip_in_a_class_or_module_hook_has_its_name(self) -> None:
        for hook, test in (("setUpClass", "tests.test_xf.T"), ("setUpModule", "tests.test_xf")):
            line = f"def {hook}(*_): raise unittest.SkipTest('no')"
            source = "import unittest\n" + (line if hook == "setUpModule" else "") + "\nclass T(unittest.TestCase):\n" + (
                f"    {hook} = classmethod(lambda c: c.skipTest(c, 'no'))\n" if hook == "setUpClass" else "") + "    def test_a(self): pass\n"
            with self.subTest(hook), tempfile.TemporaryDirectory() as tmp, mock.patch.object(tp, "ROOT", Path(tmp)):
                Path(tmp, "tests").mkdir()
                Path(tmp, "tests", "__init__.py").write_text("", encoding="utf-8")
                Path(tmp, "tests", "test_xf.py").write_text(source, encoding="utf-8")
                result = tp.run_unit(sys.executable, tp.Unit("test_xf", [""], MARKER_IDS[:1], None, False), dict(os.environ), None)
                self.assertEqual((result.skipped, result.skips), (1, [[test, "no"]]))

    def test_neg_a_record_that_cannot_be_read_is_red(self) -> None:
        """Content the child did not write: the unit is red, whatever its text says."""
        good = b'[["tests.test_xf.T.test_a", "no"]]'
        text = "test_a (tests.test_xf.T.test_a) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
        unit = tp.Unit("test_xf", [""], MARKER_IDS[:1], None, False)

        def run(content):
            def popen(command, **_):
                if content is not None:
                    Path(command[3]).write_bytes(content)
                return mock.Mock(returncode=0, stdout=io.BytesIO(), stderr=io.BytesIO(text.encode("utf-8")), poll=lambda: 0)
            with mock.patch.object(tp.subprocess, "Popen", popen), contextlib.redirect_stdout(io.StringIO()) as out:
                return tp.run_unit("py", unit, {}, None), out.getvalue()

        for content in (b"", b"[", b"{}", b"null", b"[1]", b'[["a"]]', b'[["a", 1]]', b'[["a", "b", "c"]]', b'[["\xff", "b"]]',
                        b"[" * 200_000, good + b" " * tp._RECORD_MAX):
            with self.subTest(content[:20], size=len(content)):
                result, printed = run(content)
                self.assertFalse(result.ok)
                self.assertIn("RECORD: tests.test_xf: the outcomes unittest recorded cannot be read (", printed)
                self.assertIn(printed.partition("\n")[0], result.output)
        for content, skips in ((good, [[MARKER_IDS[0], "no"]]), (good.ljust(tp._RECORD_MAX), [[MARKER_IDS[0], "no"]]), (b"[]", []), (None, [])):
            with self.subTest(content and content[:20]):
                result, printed = run(content)
                self.assertEqual(result.unrecorded, content is None)
                self.assertEqual((result.ok, result.skips, result.skipped, printed), (True, skips, len(skips), ""))


class RuleDTests(unittest.TestCase):
    """XFAIL1FIX2: a rerun that passes excuses only units that are red for nothing but the failures they name."""

    PLAIN = "." + "\n" + "-" * 70 + "\nRan 1 test in 0.1s\n\nOK\n"

    def unit(self, name: str = "", *, code: int = 1, count: int = 1, **flags) -> tp.Result:
        """A unit of one test; ``name`` failed, and the last line counts ``count`` failures."""
        line = "-" * 70
        output = (f"FAIL: {name} (tests.test_slow.T.{name})\n{line}\nAssertionError: slow\n\n" if name else "") + (
            f"{line}\nRan 1 test in 0.1s\n\n" + (f"FAILED (failures={count})\n" if name else "OK\n"))
        result = tp.Result(None, [sys.executable, "-m", "unittest", "tests.test_slow"], code, output, 0.1)
        for flag, value in flags.items():
            self.assertFalse(getattr(result, flag))
            setattr(result, flag, value)
        self.assertTrue(result.parsed and result.accounted and not result.ok)
        return result

    def report(self, *broken: tp.Result, no_rerun: bool = False, code: int = 0, stdout: str = "", stderr: str = PLAIN) -> tuple:
        rule_d: list = []
        done = subprocess.CompletedProcess([], code, stdout, stderr)
        with mock.patch.object(tp, "load_sensitive", lambda: {"test_slow.T.test_a", "test_slow.T.test_b"}), \
                mock.patch.object(tp.subprocess, "run", return_value=done) as run, \
                mock.patch.object(tp, "worker_env", return_value={}), contextlib.redirect_stdout(io.StringIO()):
            green = tp._report_failures(list(broken), argparse.Namespace(no_rerun=no_rerun, python="py"), [], rule_d)
        self.assertEqual({entry["alone"] for entry in rule_d}, {"PASS" if green else "FAIL"} if rule_d else set())
        return green, run.call_count, len(rule_d)

    def test_load_sensitive_failures_alone_are_excused(self) -> None:
        self.assertEqual(self.report(self.unit("test_a")), (True, 1, 1))
        self.assertEqual(self.report(self.unit("test_a"), self.unit("test_b")), (True, 2, 2))

    def test_neg_a_unit_that_is_red_for_another_reason_stays_red(self) -> None:
        for case, other in (("record", self.unit(code=0, unread=True)), ("time", self.unit(code=0, timed_out=True)),
                            ("exit code", self.unit(code=3)), ("exit 1 without a failure", self.unit(code=1)),
                            ("record and failure", self.unit("test_b", unread=True)),
                            ("no record and failure", self.unit("test_b", unrecorded=True)),
                            ("unexpected success and failure", self.unit("test_b", skips=[["tests.test_slow.T.test_x", "unexpected success"]])),
                            ("time and failure", self.unit("test_b", timed_out=True)),
                            ("exit code and failure", self.unit("test_b", code=3)),
                            ("a failure without a name", self.unit("test_b", count=2)),
                            ("another test", self.unit("test_c"))):
            for broken in ((self.unit("test_a"), other), (other, self.unit("test_a")), (other,)):
                with self.subTest(case, units=len(broken), first=broken[0] is other):
                    self.assertEqual(self.report(*broken), (False, 0, 0))

    def test_offsetting_unit_counts_refused(self) -> None:
        """PK3CI1: names and counts must agree in each unit; one name too many here hides none missing there."""
        short = self.unit("test_a", count=2)
        one = self.unit("test_b")
        extra = tp.Result(None, one.command, 1, "FAIL: test_a (tests.test_slow.T.test_a)\n" + one.output, 0.1)
        self.assertEqual([(len(u.failed), u.failures + u.errors) for u in (short, extra)], [(1, 2), (2, 1)])
        for broken in ((short, extra), (extra, short), (short,), (extra,)):
            with self.subTest([len(u.failed) for u in broken]):
                self.assertEqual(self.report(*broken), (False, 0, 0))

    def test_neg_a_listed_failure_is_not_excused_without_a_summary_every_test_or_a_rerun(self) -> None:
        for flag in ("parsed", "accounted"):
            other = self.unit("test_b")
            setattr(other, flag, False)
            for broken in ((self.unit("test_a"), other), (other, self.unit("test_a")), (other,)):
                with self.subTest(flag, units=len(broken), first=broken[0] is other):
                    self.assertEqual(self.report(*broken), (False, 0, 0))
        self.assertEqual(self.report(self.unit("test_a"), no_rerun=True), (False, 0, 0))
        self.assertEqual(self.report(), (False, 0, 0))

    def test_neg_a_rerun_that_is_no_plain_pass_is_red(self) -> None:
        """XFAIL1FIX3: exit code 0 alone is no pass."""
        plain = self.PLAIN
        for case, done in (
                ("exit code", {"code": 1}), ("no output", {"stderr": ""}), ("no summary", {"stderr": "OK\n"}),
                ("no last line", {"stderr": plain.replace("OK\n", "")}),
                ("no test", {"stderr": plain.replace("1 test", "0 tests")}),
                ("two tests", {"stderr": plain.replace("1 test", "2 tests")}),
                ("eleven tests", {"stderr": plain.replace("1 test", "11 tests")}),
                ("a skip", {"stderr": plain.replace("OK", "OK (skipped=1)")}),
                ("an expected failure", {"stderr": plain.replace("OK", "OK (expected failures=1)")}),
                ("an unexpected success", {"stderr": plain.replace("OK", "FAILED (unexpected successes=1)")}),
                ("a second summary", {"stderr": plain + plain}),
                ("a skip, then a summary", {"stderr": plain.replace("OK", "OK (skipped=1)") + plain}),
                ("a summary on stdout", {"stdout": "Ran 3 tests in 0.2s"}),
                ("a summary on stdout only", {"stdout": plain, "stderr": ""}),
                ("text after the last line", {"stderr": plain + "Fatal Python error: Aborted\n"})):
            with self.subTest(case):
                self.assertEqual(self.report(self.unit("test_a"), **done), (False, 1, 1))
        self.assertEqual(self.report(self.unit("test_a"), stdout="a log line", stderr="a warning\n" + plain), (True, 1, 1))

    def test_neg_a_flake_in_front_of_a_test_that_does_not_pass_is_red(self) -> None:
        """XFAIL1FIX3: real children. setUp fails in the first run only; alone the test ends as the case says."""
        for case, mark, body, green in (("passes", "", "pass", True), ("expected failure", XFAIL, "self.fail('known')", False),
                                        ("unexpected success", XFAIL, "pass", False), ("skip", "", "self.skipTest('no')", False)):
            source = MARKER_MODULE.format(noise="pass", mark=mark, body=body, mark_b="").partition("    \n    def test_b")[0].replace(
                "class T(unittest.TestCase):\n", "class T(unittest.TestCase):\n    def setUp(self):\n        import pathlib\n"
                "        flag = pathlib.Path(__file__).with_name('ran')\n        if not flag.exists():\n"
                "            flag.touch()\n            raise OSError('load')\n\n")
            with self.subTest(case), tempfile.TemporaryDirectory() as tmp, mock.patch.object(tp, "ROOT", Path(tmp)), \
                    mock.patch.object(tp, "load_sensitive", lambda: {"test_xf.T.test_a"}), \
                    mock.patch.object(tp, "worker_env", lambda *_: dict(os.environ)), contextlib.redirect_stdout(io.StringIO()):
                Path(tmp, "tests").mkdir()
                Path(tmp, "tests", "__init__.py").write_text("", encoding="utf-8")
                Path(tmp, "tests", "test_xf.py").write_text(source, encoding="utf-8")
                first = tp.run_unit(sys.executable, tp.Unit("test_xf", [""], MARKER_IDS[:1], None, False), dict(os.environ), None)
                self.assertEqual((first.returncode, first.errors, first.skips, first.unrecorded), (1, 1, [], False))
                rule_d: list = []
                got = tp._report_failures([first], argparse.Namespace(no_rerun=False, python=sys.executable), [], rule_d)
                self.assertEqual((got, rule_d), (green, [{"test": "test_xf.T.test_a", "alone": "PASS" if green else "FAIL"}]))


if __name__ == "__main__":
    unittest.main()
