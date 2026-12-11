"""BRAINOVR1A: pure override resolver (model / effort / budget, turn boundary, origin gate)."""

import ast
import contextlib
import dataclasses
import inspect
import unittest
import weakref
from unittest import mock

from jarvis import brain_override as bo
from jarvis import brain_runtime, settings
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

MODEL = "claude-fable-5-2"
BASE = bo.Effective(MODEL, "high", 1.0)
CEILING = 2.0


def run(override, *, base=BASE, ceiling=CEILING, origin="pc", at_boundary=True):
    return bo.resolve(base, override, ceiling, origin, at_boundary)


class RefusalTableTests(unittest.TestCase):
    def test_every_reason_from_a_table(self):
        table = (
            (bo.Override(model="claude-unknown-1"), "pc", "unknown_model"),
            (bo.Override(model="x" * 65), "pc", "unknown_model"),
            (bo.Override(model=MODEL + "[1m]"), "pc", "unknown_model"),
            (bo.Override(effort="ultra"), "pc", "bad_effort"),
            (bo.Override(effort="HIGH"), "pc", "bad_effort"),
            (bo.Override(budget_usd=0), "pc", "budget_not_positive"),
            (bo.Override(budget_usd=-1.0), "pc", "budget_not_positive"),
            (bo.Override(budget_usd=CEILING + 0.01), "pc", "budget_over_ceiling"),
            (bo.Override(scope="forever"), "pc", "bad_scope"),
            (bo.Override(scope=None), "pc", "bad_scope"),
            (bo.Override(model=MODEL), "brain", "override_origin"),
        )
        for override, origin, reason in table:
            for at_boundary in (True, False):
                with self.subTest(override=override, at_boundary=at_boundary):
                    self.assertEqual(run(override, origin=origin, at_boundary=at_boundary), bo.Refused(reason))

    def test_brain_phone_remote_origins_are_refused(self):
        valid = bo.Override(effort="low", budget_usd=0.5, scope="persistent")
        for origin in ("brain", "phone", "remote", "PC", " pc", "", None, b"pc", 1):
            with self.subTest(origin=origin):
                self.assertEqual(run(valid, origin=origin), bo.Refused("override_origin"))

    def test_origin_is_checked_before_any_field(self):
        hostile = bo.Override(model="evil", effort="ultra", budget_usd=-1, scope="x")
        self.assertEqual(run(hostile, origin="brain"), bo.Refused("override_origin"))

    def test_over_ceiling_is_refused_not_clamped(self):
        self.assertEqual(run(bo.Override(budget_usd=CEILING)).budget_usd, CEILING)
        self.assertEqual(run(bo.Override(budget_usd=CEILING + 0.01)), bo.Refused("budget_over_ceiling"))


class ScopeBoundaryTests(unittest.TestCase):
    def test_scope_by_boundary_table(self):
        table = (
            (None, True, BASE),
            (None, False, BASE),
            ("turn", True, bo.Effective(MODEL, "low", 0.5, "override_turn")),
            ("turn", False, BASE),
            ("persistent", True, bo.Effective(MODEL, "low", 0.5, "override_persistent")),
            ("persistent", False, BASE),
        )
        for scope, at_boundary, expected in table:
            override = None if scope is None else bo.Override(effort="low", budget_usd=0.5, scope=scope)
            with self.subTest(scope=scope, at_boundary=at_boundary):
                self.assertEqual(run(override, at_boundary=at_boundary), expected)

    def test_pending_override_never_changes_running_turn(self):
        pending = bo.Override(effort="max", budget_usd=CEILING, scope="persistent")
        for at_boundary in (False, None, 1, "yes", 0):
            with self.subTest(at_boundary=at_boundary):
                self.assertEqual(run(pending, at_boundary=at_boundary), BASE)
        self.assertEqual(run(pending).applied_from, "override_persistent")

    def test_partial_override_keeps_base_fields(self):
        self.assertEqual(run(bo.Override(effort="max")), bo.Effective(MODEL, "max", 1.0, "override_turn"))
        self.assertEqual(run(bo.Override(budget_usd=2)), bo.Effective(MODEL, "high", 2.0, "override_turn"))

    def test_consume_turn_scope(self):
        persistent = bo.Override(effort="low", scope="persistent")
        self.assertIs(bo.consume_turn_scope(persistent), persistent)
        self.assertIsNone(bo.consume_turn_scope(bo.Override(effort="low")))
        for garbage in (None, "persistent", {"scope": "persistent"}, BASE, bo.Override(scope="x")):
            with self.subTest(garbage=garbage):
                self.assertIsNone(bo.consume_turn_scope(garbage))


class HostileInputTests(unittest.TestCase):
    def test_hostile_budget_numbers(self):
        def check(value):
            self.assertEqual(run(bo.Override(budget_usd=value)), bo.Refused("budget_not_positive"))

        each(self, [v for v in HOSTILE_NUMBERS if v is not None], check)

    def test_hostile_ceiling_refuses(self):
        def check(value):
            self.assertEqual(run(None, ceiling=value), bo.Refused("budget_over_ceiling"))

        each(self, HOSTILE_NUMBERS, check)

    def test_hostile_text_model_and_effort(self):
        def check(value):
            self.assertEqual(run(bo.Override(model=value)), bo.Refused("unknown_model"))
            self.assertEqual(run(bo.Override(effort=value)), bo.Refused("bad_effort"))

        each(self, HOSTILE_TEXT, check)

    def test_bad_base_and_override_types_never_raise(self):
        self.assertEqual(run(None, base=None), bo.Refused("unknown_model"))
        self.assertEqual(run(None, base=bo.Effective(MODEL, "high", 3.0)), bo.Refused("budget_over_ceiling"))
        self.assertEqual(run(None, base=bo.Effective(MODEL, "nope", 1.0)), bo.Refused("bad_effort"))
        self.assertEqual(run({"model": MODEL}), bo.Refused("bad_scope"))
        self.assertEqual(run(bo.Override(model=["claude-fable-5-2"])), bo.Refused("unknown_model"))


class ShapeTests(unittest.TestCase):
    def test_fields_have_no_persona(self):
        self.assertEqual([f.name for f in dataclasses.fields(bo.Override)], ["model", "effort", "budget_usd", "scope"])
        self.assertEqual(
            [f.name for f in dataclasses.fields(bo.Effective)], ["model", "effort", "budget_usd", "applied_from"]
        )

    def test_values_map_to_existing_sources(self):
        self.assertEqual(bo.EFFORT_LADDER, settings.CLAUDE_EFFORT_VALUES)
        self.assertIn(brain_runtime.MODEL, bo.MODEL_ALLOWLIST)
        for model in bo.MODEL_ALLOWLIST:
            self.assertEqual(settings.validate_claude_model(model), model)

    def test_results_are_frozen(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            BASE.model = "x"


class ExactAmountTests(unittest.TestCase):
    """PSFIX: budget <= ceiling is compared exactly; a budget is never rounded into Effective."""

    def test_amounts_above_2_53_are_exact_from_a_table(self):
        big = 2**53
        table = (  # (budget, ceiling, expected stored budget or refusal reason)
            (big + 1, 2**60, "budget_not_positive"),  # not float-exact: refused, never rounded to 2**53
            (big + 1, big, "budget_not_positive"),
            (big + 5, big + 3, "budget_not_positive"),
            (big + 4, big + 3, "budget_over_ceiling"),  # float(ceiling) rounds up to big + 4
            (float(big + 4), big + 3, "budget_over_ceiling"),
            (big, big + 1, float(big)),
            (float(big), big, float(big)),
            (big, float(big), float(big)),
            (2**1000, 2**1000, float(2**1000)),
        )
        for budget, ceiling, expected in table:
            for at_boundary in (True, False):
                with self.subTest(budget=budget, ceiling=ceiling, at_boundary=at_boundary):
                    result = run(bo.Override(budget_usd=budget), ceiling=ceiling, at_boundary=at_boundary)
                    if isinstance(expected, str):
                        self.assertEqual(result, bo.Refused(expected))
                    elif at_boundary:
                        self.assertIs(type(result.budget_usd), float)
                        self.assertEqual(result.budget_usd, budget)
                        self.assertEqual(result, bo.Effective(MODEL, "high", expected, "override_turn"))
                    else:
                        self.assertEqual(result, BASE)

    def test_base_budget_above_2_53_is_exact(self):
        self.assertEqual(run(None, base=bo.Effective(MODEL, "high", 2**53 + 1), ceiling=2**60),
                         bo.Refused("budget_not_positive"))
        self.assertEqual(run(None, base=bo.Effective(MODEL, "high", 2**53 + 4), ceiling=2**53 + 3),
                         bo.Refused("budget_over_ceiling"))
        self.assertEqual(run(None, base=bo.Effective(MODEL, "high", 2**53), ceiling=2**53 + 1),
                         bo.Effective(MODEL, "high", float(2**53)))


class ExactTypeTests(unittest.TestCase):
    """PSFIX: resolve and consume_turn_scope agree on exact types; no public function raises."""

    def test_subclasses_are_not_trusted(self):
        class S(str):
            pass

        class SubOverride(bo.Override):
            pass

        class SubEffective(bo.Effective):
            pass

        self.assertIsNone(bo.consume_turn_scope(bo.Override(scope=S("persistent"))))
        self.assertEqual(run(bo.Override(scope=S("persistent"))), bo.Refused("bad_scope"))
        self.assertIsNone(bo.consume_turn_scope(SubOverride(scope="persistent")))
        self.assertEqual(run(SubOverride(scope="persistent")), bo.Refused("bad_scope"))
        self.assertEqual(run(None, base=SubEffective(MODEL, "high", 1.0)), bo.Refused("unknown_model"))

    def test_expired_weakref_proxy_never_raises(self):
        for make in (lambda: bo.Override(scope="persistent"), lambda: bo.Effective(MODEL, "high", 1.0)):
            proxy = weakref.proxy(make())  # the referent dies at once
            with self.subTest(make=make):
                with self.assertRaises(ReferenceError):
                    proxy.scope  # noqa: B018 - proves the proxy is expired
                self.assertIsNone(bo.consume_turn_scope(proxy))
                self.assertEqual(run(proxy), bo.Refused("bad_scope"))
                self.assertEqual(run(None, base=proxy), bo.Refused("unknown_model"))


# Spec NEG: no model / auth / network call, no open of data\jarvis.db, ~\.jarvis or .env*.
NETWORK = ("socket.socket", "socket.getaddrinfo", "socket.create_connection")
MODEL_CALL = ("subprocess.Popen", "os.system", "os.startfile", "os.spawnv", "os.execv")
DATA_OPEN = (
    "builtins.open", "io.open", "os.open", "os.stat", "os.scandir", "os.listdir", "sqlite3.connect", "os.getenv",
)


def imported_names(tree):
    """Names the module binds by import (math, dataclass, Any, ...)."""
    return {
        (a.asname or a.name).split(".")[0]
        for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names
    }


def _every_input():
    """Valid, pending, refused and hostile calls of every public function."""
    overrides = [None, {"model": MODEL}, bo.Override(effort="max", budget_usd=CEILING, scope="persistent")]
    overrides += [bo.Override(model=v) for v in HOSTILE_TEXT] + [bo.Override(budget_usd=v) for v in HOSTILE_NUMBERS]
    overrides += [bo.Override(scope="x"), bo.Override(effort="ultra"), bo.Override(budget_usd=CEILING + 1)]
    bases = (BASE, None, bo.Effective(MODEL, "nope", 1.0), bo.Effective(MODEL, "high", 3.0))
    for override in overrides:
        for origin in ("pc", "brain", None):
            for at_boundary in (True, False):
                yield bo.resolve, (BASE, override, CEILING, origin, at_boundary)
    for base in bases:
        yield bo.resolve, (base, bo.Override(effort="low"), CEILING, "pc", True)
    for ceiling in HOSTILE_NUMBERS:
        yield bo.resolve, (BASE, None, ceiling, "pc", True)
    for state in overrides + list(bases):
        yield bo.consume_turn_scope, (state,)


class SideEffectTests(unittest.TestCase):
    def guarded_calls(self, targets):
        """Run every input with each target replaced by a raising mock; return the touched targets."""
        calls = list(_every_input())
        self.assertGreater(len(calls), 100)
        with contextlib.ExitStack() as stack:
            mocks = {t: stack.enter_context(mock.patch(t, side_effect=RuntimeError(t), create=True)) for t in targets}
            results = [fn(*args) for fn, args in calls]  # a touched target raises out of here
        for result in results:
            self.assertIsInstance(result, (bo.Effective, bo.Refused, bo.Override, type(None)))
        return [t for t, m in mocks.items() if m.called]

    def test_no_network_call(self):
        self.assertEqual(self.guarded_calls(NETWORK), [])

    def test_no_model_or_auth_call(self):
        self.assertEqual(self.guarded_calls(MODEL_CALL), [])

    def test_no_data_open_db_home_dir_or_env_file(self):
        self.assertEqual(self.guarded_calls(DATA_OPEN), [])

    def test_module_imports_and_names_are_pure(self):
        tree = ast.parse(inspect.getsource(bo))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        # No socket/http/subprocess/sqlite3/os/ctypes/keyring/winreg/importlib and no jarvis module at all.
        self.assertEqual(imported, {"__future__", "math", "dataclasses", "typing"})
        banned = {"open", "eval", "exec", "compile", "getattr", "globals", "vars", "breakpoint", "input", "help"}
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertEqual((names | attrs) & banned, set())
        # Introspection escapes (__subclasses__, __globals__, __builtins__, __import__) and module hops
        # such as dataclasses.sys.modules["os"] are refused: only math.isfinite is reached through a module.
        self.assertEqual({n for n in names | attrs if n.startswith("__")}, set())
        hops = {
            n.value.id + "." + n.attr for n in ast.walk(tree)
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in imported_names(tree)
        }
        self.assertEqual(hops, {"math.isfinite"})
        texts = [n.value.lower() for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        for needle in ("jarvis.db", ".jarvis", ".env", "data/", "data\\", "sqlite", "://", "credential"):
            with self.subTest(needle=needle):
                self.assertFalse([t[:80] for t in texts if needle in t])

    def test_guard_catches_a_planted_open(self):
        # The runtime guard is live: a resolver that opens a file is reported, not missed.
        with mock.patch.object(bo, "consume_turn_scope", lambda state: open(".env")):
            with self.assertRaises(RuntimeError):
                self.guarded_calls(DATA_OPEN)


if __name__ == "__main__":
    unittest.main()
