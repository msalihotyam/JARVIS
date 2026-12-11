import ast
import dataclasses
import itertools
import sys
import threading
import unittest
from pathlib import Path

from jarvis import brain_autoup as a
from jarvis.brain_port import FAILURES
from jarvis.settings import CLAUDE_EFFORT_VALUES
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
OK = dict(effort="medium", escalated_already=False, override_effort_set=False, ceiling_allows_next=True)
FLAG_VALUES = (True, False, None, 0, 1, "", "yes", [], object())


def run(code, **kw):
    args = {**OK, **kw}
    return a.decide(code, args["effort"], args["escalated_already"],
                    args["override_effort_set"], args["ceiling_allows_next"])


class TableTests(unittest.TestCase):
    EXPECTED = {
        "empty": a.ESCALATE, "exit": a.ESCALATE, "runner_failed": a.ESCALATE,
        "timeout": a.OFFER_RETRY, "quota": a.STOP_QUOTA, "unknown_outcome": a.NEVER_RETRY,
        "zzz_not_a_code": a.GIVE_UP,
    }

    def test_every_failure_key_and_extras_with_permissive_inputs(self):
        codes = sorted(FAILURES) + ["unknown_outcome", "quota", "zzz_not_a_code"]
        for code in codes:
            with self.subTest(code=code):
                d = run(code)
                self.assertEqual(d.action, self.EXPECTED.get(code, a.GIVE_UP))
                self.assertEqual(d.reason, a.REASONS[d.action])
                self.assertEqual(d.next_effort, "high" if d.action == a.ESCALATE else None)

    def test_escalate_codes_are_failure_keys(self):
        self.assertEqual(a.ESCALATE_CODES, {"empty", "exit", "runner_failed"})


class ContractTests(unittest.TestCase):
    def test_escalates_exactly_one_step_on_every_rung(self):
        for low, high in zip(a.EFFORT_LADDER, a.EFFORT_LADDER[1:]):
            self.assertEqual(run("exit", effort=low), a.Decision(a.ESCALATE, a.REASONS[a.ESCALATE], high))

    def test_second_failure_after_escalation_gives_up(self):
        for code in a.ESCALATE_CODES:
            self.assertEqual(run(code, escalated_already=True).action, a.GIVE_UP)

    def test_top_of_ladder_gives_up(self):
        self.assertEqual(run("empty", effort="max").action, a.GIVE_UP)

    def test_timeout_only_offers_retry_whatever_the_flags(self):
        for flags in itertools.product((True, False), repeat=3):
            d = run("timeout", escalated_already=flags[0], override_effort_set=flags[1], ceiling_allows_next=flags[2])
            self.assertEqual((d.action, d.next_effort), (a.OFFER_RETRY, None))

    def test_quota_stops(self):
        self.assertEqual(run("quota"), a.Decision(a.STOP_QUOTA, a.REASONS[a.STOP_QUOTA]))

    def test_unknown_outcome_never_retried_even_when_all_else_allows(self):
        for effort, flags in itertools.product(a.EFFORT_LADDER + (None, "bogus"),
                                               itertools.product(FLAG_VALUES, repeat=3)):
            d = a.decide("unknown_outcome", effort, *flags)
            self.assertEqual((d.action, d.next_effort), (a.NEVER_RETRY, None))

    def test_override_blocks_and_wins_over_ceiling(self):
        self.assertEqual(run("exit", override_effort_set=True).action, a.BLOCKED_BY_OVERRIDE)
        self.assertEqual(run("exit", override_effort_set=True, ceiling_allows_next=False).action,
                         a.BLOCKED_BY_OVERRIDE)

    def test_ceiling_blocks(self):
        self.assertEqual(run("runner_failed", ceiling_allows_next=False).action, a.BLOCKED_BY_CEILING)

    def test_unknown_or_non_escalating_codes_give_up(self):
        for code in sorted(set(FAILURES) - a.ESCALATE_CODES - {"timeout"}) + ["", "EXIT", "exit ", "ceiling"]:
            self.assertEqual(run(code).action, a.GIVE_UP, code)

    def test_reasons_fixed_turkish_one_per_action(self):
        actions = {a.ESCALATE, a.GIVE_UP, a.OFFER_RETRY, a.STOP_QUOTA, a.NEVER_RETRY,
                   a.BLOCKED_BY_OVERRIDE, a.BLOCKED_BY_CEILING}
        self.assertEqual(set(a.REASONS), actions)
        self.assertEqual(len(set(a.REASONS.values())), len(actions))
        for text in a.REASONS.values():
            self.assertTrue(text and len(text) < 120 and text.isprintable())

    def test_decision_is_frozen(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            run("exit").action = a.ESCALATE  # type: ignore[misc]

    def test_ladder_matches_settings_vocabulary(self):
        self.assertEqual(a.EFFORT_LADDER, CLAUDE_EFFORT_VALUES)


class HostileInputTests(unittest.TestCase):
    VALUES = HOSTILE_TEXT + HOSTILE_NUMBERS + (b"exit", ["exit"], {"exit": 1}, object())

    def _never_escalates(self, d):
        self.assertIsInstance(d, a.Decision)
        self.assertNotEqual(d.action, a.ESCALATE)
        self.assertIsNone(d.next_effort)
        self.assertIn(d.reason, a.REASONS.values())

    def test_hostile_code(self):
        each(self, self.VALUES, lambda v: self._never_escalates(run(v)))

    def test_hostile_effort(self):
        each(self, self.VALUES, lambda v: self._never_escalates(run("exit", effort=v)))

    def test_hostile_flags(self):
        for name in ("escalated_already", "override_effort_set", "ceiling_allows_next"):
            each(self, tuple(v for v in self.VALUES if type(v) is not bool) + (1, 0, "True", None),
                 lambda v, name=name: self._never_escalates(run("exit", **{name: v})))

    def test_reason_never_carries_the_input(self):
        d = run("evil‮code")
        self.assertNotIn("evil", d.reason)


class PurityTests(unittest.TestCase):
    def test_no_io_clock_or_os_imports(self):
        tree = ast.parse((ROOT / "jarvis" / "brain_autoup.py").read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for alias in n.names}
        imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(imported, {"dataclasses", "jarvis"})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertFalse(names & {"open", "eval", "exec", "__import__"})


_EVENTS = []  # filled only while NoSideEffectTests records; audit hooks cannot be removed
_RECORDING = []


def _audit(event, args):
    # only the recording thread counts: another test's thread must not leak events in
    if _RECORDING and _RECORDING[0] == threading.get_ident():
        _EVENTS.append(event)


sys.addaudithook(_audit)


class NoSideEffectTests(unittest.TestCase):
    r"""Spec NEG: no model/auth/network call; data\jarvis.db, ~\.jarvis, .env* never opened.

    Static gate: the module may only use the names, attributes, imports and node kinds it uses
    today, so no call can reach a file, env var, socket, process or model (direct or obfuscated).
    Runtime gate: a fresh exec of the module plus decide() over a hostile grid raises no audit event.
    """

    PATH = ROOT / "jarvis" / "brain_autoup.py"
    SOURCE = PATH.read_text(encoding="utf-8")
    NAMES = {"BLOCKED_BY_CEILING", "BLOCKED_BY_OVERRIDE", "Decision", "EFFORT_LADDER", "ESCALATE",
             "ESCALATE_CODES", "FAILURES", "GIVE_UP", "NEVER_RETRY", "OFFER_RETRY", "REASONS", "STOP_QUOTA",
             "_say", "action", "ceiling_allows_next", "code", "dataclass", "effort", "escalated_already",
             "frozenset", "next_effort", "override_effort_set", "reason", "str", "type"}
    NODES = {"Add", "AnnAssign", "Assign", "Attribute", "BinOp", "BitAnd", "BitOr", "BoolOp", "Call", "ClassDef",
             "Compare", "Constant", "Dict", "Eq", "Expr", "FunctionDef", "If", "ImportFrom", "IsNot", "Load",
             "Module", "Name", "NotIn", "Or", "Return", "Set", "Store", "Subscript", "Tuple", "USub", "UnaryOp",
             "alias", "arg", "arguments", "keyword"}

    def _record(self, fn):
        before = threading.active_count()
        _EVENTS.clear()
        _RECORDING.append(threading.get_ident())
        try:
            fn()
        finally:
            _RECORDING.clear()
        events, _EVENTS[:] = set(_EVENTS), []
        self.assertEqual(threading.active_count(), before)
        return events

    def test_source_uses_only_the_allowed_names_and_node_kinds(self):
        tree = ast.parse(self.SOURCE)
        nodes = list(ast.walk(tree))
        self.assertLessEqual({type(n).__name__ for n in nodes}, self.NODES)  # no Import, loop, try, with, lambda
        self.assertLessEqual({n.id for n in nodes if isinstance(n, ast.Name)}, self.NAMES)
        self.assertLessEqual({n.attr for n in nodes if isinstance(n, ast.Attribute)}, {"index"})
        self.assertEqual({n.name for n in nodes if isinstance(n, (ast.FunctionDef, ast.ClassDef))},
                         {"Decision", "_say", "decide"})
        self.assertEqual({(n.module, al.name, al.asname) for n in nodes if isinstance(n, ast.ImportFrom)
                          for al in n.names},
                         {("dataclasses", "dataclass", None), ("jarvis.brain_port", "FAILURES", None)})

    def test_module_load_and_decide_raise_no_audit_event(self):
        # every open, os.*, socket, subprocess, urllib, ctypes, winreg or sqlite3 call raises an audit event;
        # the module is executed fresh inside the window, so import-time and first-call effects count too
        compiled = compile(self.SOURCE, str(self.PATH), "exec")
        ns = {"__name__": "jarvis.brain_autoup"}
        hostile = HOSTILE_TEXT + HOSTILE_NUMBERS
        codes = sorted(FAILURES) + ["unknown_outcome", "quota", "ceiling", None, b"exit", object()]

        def body():
            exec(compiled, ns)
            for code, effort in itertools.product(codes + list(hostile), a.EFFORT_LADDER + hostile):
                ns["decide"](code, effort, False, False, True)
            for code, flags in itertools.product(codes, itertools.product(FLAG_VALUES, repeat=3)):
                ns["decide"](code, "medium", *flags)

        events = self._record(body)
        # only the exec itself and @dataclass building its methods (compile, type attribute set/get, id)
        self.assertLessEqual(events, {"exec", "compile", "object.__setattr__", "object.__getattr__", "builtins.id"})

    def test_audit_hook_sees_a_file_open(self):
        # proves the recorder is live: an open() inside the window is caught
        self.assertIn("open", self._record(self.PATH.read_bytes))

    def test_source_names_no_protected_path_env_network_or_model(self):
        low = self.SOURCE.lower()
        for word in ("jarvis.db", ".jarvis", ".env", "environ", "getenv", "sqlite", "socket", "http",
                     "urllib", "subprocess", "ctypes", "winreg", "keyring", "credential", "anthropic",
                     "codex", "connector", "token", "auth", "data/", "data\\"):
            self.assertNotIn(word, low, word)


if __name__ == "__main__":
    unittest.main()
