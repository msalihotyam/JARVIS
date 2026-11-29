"""Weekly plan line contract and boundary cases."""

import ast
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from jarvis import work_planline as plan
from tests.adversarial import HOSTILE_NUMBERS, each


_RESET = 1795719600
_NEXT_RESET = 1796324400
_SUNDAY = 1795914960
_INVALID_NUMBERS = tuple(value for value in HOSTILE_NUMBERS
                         if type(value) is not float or value != 0.0)


class _Text(str):
    pass


class PlanLineTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(
            (plan.WINDOW_SECONDS, plan.RESET_WEEKDAY, plan.RESET_HOUR,
             plan.TZ_MINUTES, plan.CAP, plan.MARGIN),
            (604800, 3, 22, 180, 95.0, 3.0),
        )

    def test_window_and_line_exact_cases(self):
        cases = (
            (0, -536400, 88.6),
            (68399, -536400, 95.0),
            (68400, 68400, 0.0),
            (4102444800, 4102426800, 2.9),
            (_RESET - 1, 1795114800, 95.0),
            (_RESET, _RESET, 0.0),
            (_RESET + 1, _RESET, 0.0),
            (_RESET + 1.25, _RESET, 0.0),
            (_RESET + 3599, _RESET, 0.5),
            (_RESET + 3600, _RESET, 0.5),
            (_SUNDAY, _RESET, 32.3),
            (1796021999.75, _RESET, 49.9),
            (1796022000, _RESET, 50.0),
            (1796022000.25, _RESET, 50.0),
            (1796294159, _RESET, 94.9),
            (1796294160, _RESET, 95.0),
            (1796294161, _RESET, 95.0),
            (_NEXT_RESET - 1, _RESET, 95.0),
            (_NEXT_RESET - 0.25, _RESET, 95.0),
            (_NEXT_RESET, _NEXT_RESET, 0.0),
            (_NEXT_RESET + 1, _NEXT_RESET, 0.0),
        )
        for now, start, line_value in cases:
            with self.subTest(now=now):
                actual_start = plan.window_start(now)
                actual_line = plan.line(now)
                self.assertIs(type(actual_start), int)
                self.assertIs(type(actual_line), float)
                self.assertEqual((actual_start, actual_line), (start, line_value))

    def test_status_exact_cases(self):
        cases = (
            (0, -32.3, "under"),
            (29.2, -3.1, "under"),
            (29.25, -3.1, "under"),
            (29.3, -3.0, "on"),
            (32.25, -0.1, "on"),
            (32.26, 0.0, "on"),
            (32.35, 0.1, "on"),
            (35.3, 3.0, "on"),
            (35.34, 3.0, "on"),
            (35.35, 3.1, "over"),
            (35.4, 3.1, "over"),
            (94.9, 62.6, "over"),
            (95.0, 62.7, "stop"),
            (200, 167.7, "stop"),
        )
        for usage, delta, band in cases:
            with self.subTest(usage=usage):
                self.assertEqual(
                    plan.status(usage, _SUNDAY),
                    {"line": 32.3, "delta": delta, "band": band},
                )
        self.assertEqual(
            plan.status(95.0, 1796294160),
            {"line": 95.0, "delta": 0.0, "band": "stop"},
        )

    def test_projection_exact_cases(self):
        cases = (
            (1, _RESET, None),
            (0, _RESET + 3599, None),
            (1, _RESET + 3599.75, None),
            (0, _RESET + 3600, 0.0),
            (0.7, _RESET + 3600, 117.6),
            (1, _RESET + 3600, 168.0),
            (1, _RESET + 3600.25, 167.9),
            (200, _RESET + 3600, 999.0),
            (32.3, _SUNDAY, 99.9),
            (0.3, 1796022000, 0.6),
            (1, _NEXT_RESET, None),
        )
        for usage, now, expected in cases:
            with self.subTest(usage=usage, now=now):
                self.assertEqual(plan.projected(usage, now), expected)

    def test_invalid_now_takes_precedence_and_returns_frozen_refusal(self):
        def check(now):
            refusal = plan.window_start(now)
            self.assertIs(type(refusal), plan.Refused)
            self.assertEqual(refusal.reason, "now")
            self.assertEqual(plan.line(now), refusal)
            self.assertEqual(plan.status(None, now), refusal)
            self.assertEqual(plan.projected(100, now), refusal)
            with self.assertRaises(FrozenInstanceError):
                refusal.reason = "changed"

        each(self, (*_INVALID_NUMBERS, -1, 4102444801, _Text("0")), check)

    def test_invalid_usage_and_valid_negative_zero(self):
        def check(usage):
            self.assertEqual(plan.status(usage, _SUNDAY),
                             {"line": 32.3, "delta": None, "band": "unknown"})
            self.assertIsNone(plan.projected(usage, _SUNDAY))

        each(self, (*_INVALID_NUMBERS, -1, 200.01, _Text("0")), check)
        self.assertEqual(plan.status(-0.0, _SUNDAY), plan.status(0, _SUNDAY))
        self.assertEqual(plan.projected(-0.0, _SUNDAY), 0.0)
        self.assertEqual(plan.window_start(-0.0), -536400)

    def test_same_inputs_repeat_across_reset(self):
        def snapshot(usage, now):
            return (plan.window_start(now), plan.line(now),
                    plan.status(usage, now), plan.projected(usage, now))

        before = snapshot(34.6, _NEXT_RESET - 1)
        after = snapshot(34.6, _NEXT_RESET)
        self.assertNotEqual(before, after)
        self.assertEqual(snapshot(34.6, _NEXT_RESET - 1), before)
        self.assertEqual(snapshot(34.6, _NEXT_RESET), after)

    def test_imports_are_pure(self):
        tree = ast.parse(Path(plan.__file__).read_text(encoding="utf-8"))
        allowed = {"math", "dataclasses"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertTrue(all(alias.name in allowed for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module, allowed)
            elif isinstance(node, ast.Name):
                self.assertNotIn(node.id, {"__import__", "open", "eval", "exec"})
