"""JOBCARD1: the D2 job status card builder (jarvis/job_status.py)."""

import ast
import pathlib
import unicodedata
import unittest

from jarvis import job_status, talk_redact
from jarvis.job_status import ELLIPSIS, FIELD_LIMIT, NOT_CLICKABLE, SECRET_LINE, Evidence, JobCard, Refused, build_card
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "jarvis" / "job_status.py").read_text(encoding="utf-8")
GOOD = Evidence(test_count=12, receipt_id="0123abcd", commit="e43b032")
SECRET = "token ghp_abcdefghijklmnop1234 leaked"
ALLOWED_IMPORTS = {"re", "unicodedata", "collections.abc", "dataclasses", "typing", "jarvis.talk_redact"}
FORBIDDEN_PARTS = ("telegram", "talk_tg", "socket", "http", "urllib", "requests", "sqlite", "record", "store",
                   "os", "pathlib", "subprocess", "project_folders")


def _one(value, field="next_step"):
    return build_card({field: value}).as_dict().get(field)


def _import_problems(source):
    """Imports outside the allowed set or naming a forbidden part, and any talk_redact name but redact."""
    problems = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
            if node.module == "jarvis.talk_redact" and [a.name for a in node.names] != ["redact"]:
                problems.append("talk_redact names: " + ",".join(a.name for a in node.names))
            if node.module == "jarvis" and any(a.name == "talk_redact" for a in node.names):
                problems.append("whole talk_redact module")
        else:
            continue
        for module in modules:
            if module not in ALLOWED_IMPORTS or any(part in module.split(".") for part in FORBIDDEN_PARTS):
                problems.append(module)
    return problems


class AcceptanceTests(unittest.TestCase):
    def test_five_fields_filled(self):
        board = {"last_verified_step": "tests green", "current_blocker": "none", "next_step": "commit",
                 "latest_output": "OK (12 tests)"}
        card = build_card(board, GOOD)
        self.assertIsInstance(card, JobCard)
        self.assertEqual(card.as_dict(), {**board, "verified_what": {
            "test_count": 12, "receipt_id": "0123abcd", "commit": "e43b032"}})

    def test_empty_fields_are_absent(self):
        card = build_card({"next_step": "", "current_blocker": " \u200b\n", "latest_output": None})
        self.assertEqual(card.as_dict(), {})
        self.assertIsNone(card.verified_what)

    def test_evidence_bounds(self):
        for good in (Evidence(0, "a" * 8, "0" * 7), Evidence(3, "f" * 64, "f" * 40)):
            self.assertIs(build_card({}, good).verified_what, good)
        for bad in (Evidence(-1, "a" * 8, "0" * 7), Evidence(1, "a" * 7, "0" * 7), Evidence(1, "a" * 65, "0" * 7),
                    Evidence(1, "A" * 8, "0" * 7), Evidence(1, "g" * 8, "0" * 7), Evidence(1, "a" * 8, "0" * 6),
                    Evidence(1, "a" * 8, "0" * 41), Evidence(1, "a" * 8, "0" * 7 + "\n"),
                    Evidence(1, "a" * 8 + "\n", "0" * 7), Evidence(1.0, "a" * 8, "0" * 7)):
            with self.subTest(bad=bad):
                self.assertIsNone(build_card({}, bad).verified_what)

    def test_controls_dropped(self):
        self.assertEqual(_one("a\x00b\x1b[31m\u202ec\u200bd\r\nnext"), "ab[31mcd next")

    def test_url_and_path_marked_not_clickable(self):
        for text in ("see https://example.invalid/x", "www.example.invalid", "[x](javascript:alert(1))",
                     "C:\\dev\\x", "\\\\host\\share", "jarvis/job_status.py", "/etc/x", "~/x"):
            with self.subTest(text=text):
                self.assertEqual(_one(text), NOT_CLICKABLE + text)
        self.assertEqual(_one("all green"), "all green")

    def test_marker_survives_truncation(self):
        text = _one("https://x.invalid/" + "a" * 400)
        self.assertTrue(text.startswith(NOT_CLICKABLE))
        self.assertEqual(len(text), FIELD_LIMIT)

    def test_secret_line_is_the_redaction_line(self):
        self.assertEqual(SECRET_LINE, talk_redact.FIXED_LINE)

    def test_secret_past_the_limit_still_caught(self):
        self.assertEqual(_one("x" * 300 + " " + SECRET), SECRET_LINE)

    def test_secret_straddling_the_cut_caught(self):
        self.assertEqual(_one("x" * 270 + " " + SECRET), SECRET_LINE)

    def test_redaction_sees_at_most_the_window(self):
        seen = []
        original = job_status.redact
        job_status.redact = lambda text: seen.append(len(text)) or original(text)
        try:
            self.assertEqual(_one("a" * 100_000), "a" * (FIELD_LIMIT - 1) + ELLIPSIS)
        finally:
            job_status.redact = original
        self.assertEqual(seen, [job_status.REDACT_WINDOW])

    def test_board_not_mapping_refused(self):
        each(self, ("text", ["next_step"], None, 1, object()),
             lambda board: self.assertEqual(build_card(board), Refused("board_not_mapping")))

    def test_hostile_board_refused_not_raised(self):
        class Bad(dict):
            def get(self, *args):
                raise RuntimeError("boom")
        self.assertEqual(build_card(Bad()), Refused("build_failed"))

    def test_redaction_refusal_counts_as_secret(self):
        original = job_status.redact
        job_status.redact = lambda text: talk_redact.Refusal("redaction_failed")
        try:
            self.assertEqual(_one("plain"), SECRET_LINE)
        finally:
            job_status.redact = original


class NegativeTests(unittest.TestCase):
    def test_str_instead_of_evidence(self):
        each(self, ("tests=12 receipt=0123abcd commit=e43b032", repr(GOOD), "",
                    {"test_count": 12, "receipt_id": "0123abcd", "commit": "e43b032"}, (12, "0123abcd", "e43b032")),
             lambda value: self.assertNotIn("verified_what", build_card({}, value).as_dict()))

    def test_281_chars_cut_with_ellipsis(self):
        text = _one("a" * 281)
        self.assertEqual(text, "a" * (FIELD_LIMIT - 1) + ELLIPSIS)
        self.assertEqual(len(text), FIELD_LIMIT)
        self.assertEqual(_one("a" * 280), "a" * 280)

    def test_secret_text_replaced(self):
        for field in job_status.TEXT_FIELDS:
            with self.subTest(field=field):
                self.assertEqual(_one(SECRET, field), "[gizli i\u00e7erik var; PC'de bak]")


class AdversarialTests(unittest.TestCase):
    def _safe(self, text):
        if text is not None:
            self.assertLessEqual(len(text), FIELD_LIMIT)
            for ch in text:
                self.assertNotIn(unicodedata.category(ch), ("Cc", "Cf", "Cs"))

    def test_hostile_text_fields(self):
        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS + HOSTILE_JSON, lambda value: self._safe(_one(value)))

    def test_hostile_values_in_text_fields(self):
        non_text = tuple(v for v in HOSTILE_NUMBERS if not isinstance(v, str)) + (b"bytes", ["x"], {"x": 1})
        each(self, non_text, lambda value: self.assertIsNone(_one(value)))

    def test_hostile_test_count(self):
        # Only a real non-negative int passes (10**400 is one); bool, float, str and None do not.
        def check(value):
            evidence = Evidence(value, "0123abcd", "e43b032")
            expected = evidence if type(value) is int and value >= 0 else None
            self.assertIs(build_card({}, evidence).verified_what, expected)
        each(self, HOSTILE_NUMBERS, check)

    def test_hostile_receipt_and_commit(self):
        hostile = HOSTILE_TEXT + HOSTILE_JSON + HOSTILE_PATH_PARTS + HOSTILE_NUMBERS
        each(self, hostile, lambda value: self.assertIsNone(build_card({}, Evidence(1, value, "e43b032")).verified_what))
        each(self, hostile, lambda value: self.assertIsNone(build_card({}, Evidence(1, "0123abcd", value)).verified_what))


class StaticTests(unittest.TestCase):
    def test_imports_only_redact_no_telegram_network_or_record(self):
        self.assertEqual(_import_problems(SOURCE), [])

    def test_import_check_catches_offenders(self):
        for source in ("import socket", "from jarvis.talk_redact import redact, FIXED_LINE", "import jarvis.talk_tg_out",
                       "from jarvis import talk_redact", "from jarvis.telegram_client import x", "import os",
                       "from jarvis.record_writer import w", "import urllib.request"):
            with self.subTest(source=source):
                self.assertNotEqual(_import_problems(source), [])

    def test_no_file_or_reports_access(self):
        names = {node.id for node in ast.walk(ast.parse(SOURCE)) if isinstance(node, ast.Name)}
        self.assertFalse(names & {"open", "Path", "os", "exec", "eval", "__import__"})
        for text in ("build/reports", "build\\\\reports", "def heartbeat", "project_folders"):
            self.assertNotIn(text, SOURCE)


if __name__ == "__main__":
    unittest.main()
