"""RISKTABLE1: the versioned risk class table and its fail-closed resolver."""

from __future__ import annotations

import ast
import itertools
import unittest
from pathlib import Path
from unittest import mock

from jarvis import risk_table
from jarvis.contracts import PermissionMode, RiskLevel
from jarvis.risk_table import TABLE, TABLE_VERSION, Lane, resolve
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests.test_service_host_reach import FORBIDDEN, ROOT, closure

LEVELS = (None, *RiskLevel)
SHUT = (RiskLevel.HIGH, Lane.ALWAYS_CARD, TABLE_VERSION)
ENVELOPE = [c for c, (_, lane) in TABLE.items() if lane is Lane.SILENT_IN_ENVELOPE]
STRICT = [c for c, (_, lane) in TABLE.items() if lane in (Lane.FORBIDDEN, Lane.ALWAYS_CARD)]


class _Boom:
    """Every dunder a careless resolver might touch raises."""

    def _raise(self, *_args):
        raise RuntimeError("touched")

    __eq__ = __lt__ = __gt__ = __le__ = __ge__ = __hash__ = __bool__ = _raise
    __index__ = __int__ = __len__ = __str__ = __iter__ = _raise


class _Str(str):
    pass


HOSTILE_RISK = [v for v in HOSTILE_NUMBERS if v is not None] + [3, 4, "high", 3.0, object(), _Boom()]
HOSTILE_FLAG = [1, 0, "true", None, 1.0, [True], _Boom()]


class TableShapeTests(unittest.TestCase):
    def test_version_and_entries(self):
        self.assertIs(type(TABLE_VERSION), int)
        self.assertGreaterEqual(TABLE_VERSION, 1)
        for name, (risk, lane) in TABLE.items():
            self.assertIs(type(risk), RiskLevel, name)
            self.assertIs(type(lane), Lane, name)
            self.assertTrue(risk_table._CLASS_ID.fullmatch(name), name)
        with self.assertRaises(TypeError):
            TABLE["x"] = (RiskLevel.LOW, Lane.SILENT_IN_ENVELOPE)

    def test_spec_categories(self):
        self.assertEqual(TABLE["dora_scope"][1], Lane.FORBIDDEN)
        for name in ("egress_send", "irreversible_delete", "money_payment", "main_push"):
            self.assertIs(TABLE[name][1], Lane.ALWAYS_CARD, name)
        for name, (_, lane) in TABLE.items():
            if "dora" in name:
                self.assertIs(lane, Lane.FORBIDDEN, name)

    def test_smart_auto_low_does_not_apply_to_job_process(self):
        self.assertIs(risk_table.SMART_AUTO_LOW_AUTO_APPROVE_IN_JOB_PROCESS, False)
        self.assertIsInstance(PermissionMode.SMART_AUTO, PermissionMode)  # the mode it names exists


class ResolveRuleTests(unittest.TestCase):
    def test_unknown_class_is_high_and_card(self):
        for flag in (True, False):
            self.assertEqual(resolve("no_such_class", None, None, flag), SHUT)
            self.assertEqual(resolve("no_such_class", RiskLevel.LOW, RiskLevel.LOW, flag), SHUT)
        got = resolve("no_such_class", RiskLevel.CRITICAL, None, True)
        self.assertEqual(got, (RiskLevel.CRITICAL, Lane.ALWAYS_CARD, TABLE_VERSION))

    def test_risk_is_max_of_three_and_lane_follows(self):
        for name in ENVELOPE:
            base = TABLE[name][0]
            for m, c, flag in itertools.product(LEVELS, LEVELS, (True, False)):
                risk, lane, version = resolve(name, m, c, flag)
                want = max(x for x in (base, m, c) if x is not None)
                self.assertIs(risk, want, (name, m, c))
                self.assertEqual(version, TABLE_VERSION)
                if want >= RiskLevel.HIGH:
                    self.assertIs(lane, Lane.ALWAYS_CARD, (name, m, c))
                elif flag:
                    self.assertIs(lane, Lane.SILENT_IN_ENVELOPE, (name, m, c))
                else:
                    self.assertIs(lane, Lane.CARD_OUTSIDE_ENVELOPE, (name, m, c))

    def test_high_boundary(self):
        self.assertEqual(resolve("screen_read", RiskLevel.HIGH, None, True)[1], Lane.ALWAYS_CARD)
        self.assertEqual(resolve("screen_read", None, RiskLevel.HIGH, True)[1], Lane.ALWAYS_CARD)
        self.assertEqual(resolve("screen_read", RiskLevel.MEDIUM, None, True)[1], Lane.SILENT_IN_ENVELOPE)

    def test_model_claim_low_never_lowers(self):
        for name, m in itertools.product([*TABLE, "no_such_class"], LEVELS):
            self.assertEqual(resolve(name, m, RiskLevel.LOW, True), resolve(name, m, None, True))
            self.assertGreaterEqual(resolve(name, m, RiskLevel.LOW, True)[0], m or RiskLevel.LOW)

    def test_forbidden_and_always_card_never_silent(self):
        for name in STRICT:
            kind = TABLE[name][1]
            for m, c, flag in itertools.product(LEVELS, LEVELS, (True, False, 1, None)):
                risk, lane, _ = resolve(name, m, c, flag)
                self.assertIs(lane, kind, (name, m, c, flag))
                self.assertGreaterEqual(risk, TABLE[name][0])


class MalformedInputTests(unittest.TestCase):
    def test_malformed_class_fails_closed(self):
        bad = [*HOSTILE_TEXT, "", "Screen_read", "screen_read\n", " screen_read", "screen-read",
               "1abc", "a" * 49, "ѕcreen_read", b"screen_read", None, 1, ["screen_read"],
               _Str("screen_read"), _Boom()]
        each(self, bad, lambda v: self.assertEqual(resolve(v, None, None, True), SHUT))

    def test_class_id_rule_is_enforced_before_lookup(self):
        rejected = ["a" * 49, "Screen_read", "screen_read\n", "1abc", "ѕcreen", ""]
        accepted = ["a" * 48, "a"]
        table = {k: (RiskLevel.LOW, Lane.SILENT_IN_ENVELOPE) for k in rejected + accepted}
        with mock.patch.object(risk_table, "TABLE", table):
            each(self, rejected, lambda v: self.assertEqual(resolve(v, None, None, True), SHUT))
            each(self, accepted, lambda v: self.assertEqual(
                resolve(v, None, None, True), (RiskLevel.LOW, Lane.SILENT_IN_ENVELOPE, TABLE_VERSION)))

    def test_malformed_risk_fails_closed(self):
        each(self, HOSTILE_RISK, lambda v: self.assertEqual(resolve("screen_read", v, None, True), SHUT))
        each(self, HOSTILE_RISK, lambda v: self.assertEqual(resolve("screen_read", None, v, True), SHUT))

    def test_malformed_flag_fails_closed(self):
        each(self, HOSTILE_FLAG, lambda v: self.assertEqual(resolve("screen_read", None, None, v), SHUT))

    def test_malformed_input_never_weakens(self):
        forbidden = (RiskLevel.CRITICAL, Lane.FORBIDDEN, TABLE_VERSION)
        critical = (RiskLevel.CRITICAL, Lane.ALWAYS_CARD, TABLE_VERSION)

        def check(v):
            self.assertEqual(resolve("dora_scope", None, None, v), forbidden)
            self.assertEqual(resolve("dora_scope", v, v, True), forbidden)
            self.assertEqual(resolve("money_payment", None, None, v), critical)
            self.assertEqual(resolve("screen_read", RiskLevel.CRITICAL, v, True), critical)
            self.assertEqual(resolve("no_such_class", RiskLevel.CRITICAL, v, v), critical)

        each(self, HOSTILE_RISK + HOSTILE_FLAG, check)


class PurityTests(unittest.TestCase):
    def test_direct_imports_are_stdlib_and_contracts_only(self):
        tree = ast.parse(Path(risk_table.__file__).read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module)
        self.assertLessEqual(names, {"__future__", "re", "enum", "types", "jarvis.contracts"})

    def test_static_closure_reaches_no_executor(self):
        seen, errors = closure(ROOT, "jarvis.risk_table")
        self.assertFalse(errors)
        self.assertIn("jarvis.contracts", seen)
        # jarvis.contracts already reaches jarvis.core statically (pre-existing); the pin is the executor set
        self.assertFalse(set(seen) & FORBIDDEN)


# RISKTABLE2/CMDGUARD2: table v3, written out by hand (not read from TABLE) so a changed
# row cannot pass by echoing the data. K160/K162/K163 command and app classes.
_FORB = (RiskLevel.CRITICAL, Lane.FORBIDDEN)
_CARD = (RiskLevel.HIGH, Lane.ALWAYS_CARD)
SPEC_V4 = {
    "dora_scope": _FORB,
    "egress_send": _CARD,
    "irreversible_delete": _CARD,
    "money_payment": (RiskLevel.CRITICAL, Lane.ALWAYS_CARD),
    "main_push": (RiskLevel.CRITICAL, Lane.ALWAYS_CARD),
    "screen_read": (RiskLevel.LOW, Lane.SILENT_IN_ENVELOPE),
    "ui_input": (RiskLevel.MEDIUM, Lane.SILENT_IN_ENVELOPE),
    "trial_folder_write": (RiskLevel.MEDIUM, Lane.SILENT_IN_ENVELOPE),
    **dict.fromkeys(
        ("cmd_jarvis_area", "cmd_security_off", "cmd_secret_read", "cmd_disk_format", "cmd_persistence",
         "cmd_download_exec", "cmd_unparseable", "admin_identity", "admin_self_modify", "admin_driver",
         "admin_boot"), _FORB),
    **dict.fromkeys(
        ("cmd_delete_outside_workdir", "cmd_egress_post", "cmd_power", "cmd_uninstall", "admin_task",
         "app_taskmgr", "app_regedit_gui"), _CARD),
    "cmd_plain": (RiskLevel.MEDIUM, Lane.ALWAYS_CARD),  # CMDGUARD2: off the allowlist is a card
    "cmd_silent_allow": (RiskLevel.MEDIUM, Lane.ALWAYS_CARD),  # CMDGUARD4FIX (v4): shell text never silent
    "app_explorer": (RiskLevel.MEDIUM, Lane.SILENT_IN_ENVELOPE),
}
EXTRAS = (*LEVELS, *HOSTILE_RISK)
FLAGS = (True, False, *HOSTILE_FLAG)


class CommandClassTests(unittest.TestCase):
    def test_version_and_rows(self):
        self.assertEqual(TABLE_VERSION, 4)
        self.assertEqual(len(TABLE), 29)
        self.assertEqual(dict(TABLE), SPEC_V4)  # RISKTABLE1 rows unchanged, new rows exact

    def test_every_class_resolves_to_its_lane(self):
        for name, (risk, kind) in SPEC_V4.items():
            for flag in (True, False):
                want = kind
                if kind is Lane.SILENT_IN_ENVELOPE and not flag:
                    want = Lane.CARD_OUTSIDE_ENVELOPE
                self.assertEqual(resolve(name, None, None, flag), (risk, want, 4), (name, flag))

    def test_card_and_forbidden_rows_hold_at_every_input(self):
        strict = {n: row for n, row in SPEC_V4.items() if row[1] is not Lane.SILENT_IN_ENVELOPE}
        self.assertEqual(len(strict), 25)
        self.assertEqual(set(strict), set(STRICT))
        for name, (base, kind) in strict.items():
            for m, c, flag in itertools.product(EXTRAS, EXTRAS, FLAGS):
                risk, lane, version = resolve(name, m, c, flag)
                self.assertIs(lane, kind, (name, m, c, flag))
                self.assertGreaterEqual(risk, base, (name, m, c, flag))
                if name not in ("cmd_plain", "cmd_silent_allow"):  # the two MEDIUM card rows
                    self.assertGreaterEqual(risk, RiskLevel.HIGH, (name, m, c, flag))
                self.assertEqual(version, 4)

    def test_envelope_classes_follow_the_max_rule(self):
        for name in ("app_explorer",):
            self.assertEqual(resolve(name, None, RiskLevel.HIGH, True), (RiskLevel.HIGH, Lane.ALWAYS_CARD, 4))
            self.assertEqual(resolve(name, RiskLevel.CRITICAL, None, True), (RiskLevel.CRITICAL, Lane.ALWAYS_CARD, 4))
            self.assertEqual(resolve(name, None, RiskLevel.LOW, True), resolve(name, None, None, True))
            self.assertEqual(resolve(name, RiskLevel.LOW, RiskLevel.LOW, False),
                             (RiskLevel.MEDIUM, Lane.CARD_OUTSIDE_ENVELOPE, 4))
            each(self, HOSTILE_RISK, lambda v, n=name: self.assertEqual(resolve(n, None, v, True), SHUT))
            each(self, HOSTILE_FLAG, lambda v, n=name: self.assertEqual(resolve(n, None, None, v), SHUT))

    def test_cmd_plain_is_a_card_even_in_the_envelope(self):
        for name in ("cmd_plain", "cmd_silent_allow"):
            for flag in (True, False):
                self.assertEqual(resolve(name, None, None, flag), (RiskLevel.MEDIUM, Lane.ALWAYS_CARD, 4))
            self.assertEqual(resolve(name, None, RiskLevel.HIGH, True), (RiskLevel.HIGH, Lane.ALWAYS_CARD, 4))

    def test_no_class_classify_returns_is_silent_k184(self):
        """K184: every cmd_* class in TABLE and every class classify returns (SILENT included) is never silent."""
        from jarvis import cmd_guard
        names = {c for c in TABLE if c.startswith("cmd_")} | set(cmd_guard.ORDER)
        self.assertLessEqual(names, set(TABLE))
        for name in sorted(names):
            self.assertIsNot(TABLE[name][1], Lane.SILENT_IN_ENVELOPE, name)
            for flag in (True, False):
                self.assertNotEqual(resolve(name, None, None, flag)[1], Lane.SILENT_IN_ENVELOPE, (name, flag))

    def test_near_miss_names_are_unknown(self):
        near = ["CMD_PLAIN", "Cmd_plain", "cmd_plain ", " cmd_plain", "cmd_plain\n", "cmd-plain", "cmd_plai",
                "cmd_plainx", "cmd_", "cmd", "app_explorer.exe", "аpp_explorer", "cmd_рlain", "admin_task\x00",
                "admin task", "cmd_power;", "app_taskmgr2", "cmd_jarvis_area_x", "cmd_unparseable_",
                _Str("cmd_plain"), b"cmd_plain", ["admin_task"]]
        each(self, near, lambda v: self.assertEqual(resolve(v, None, None, True), SHUT))

    def test_class_ids_are_ascii_and_bounded(self):
        for name in SPEC_V4:
            self.assertTrue(name.isascii(), name)
            self.assertTrue(risk_table._CLASS_ID.fullmatch(name), name)


if __name__ == "__main__":
    unittest.main()
