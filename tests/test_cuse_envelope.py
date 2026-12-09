"""CUSEENV1: computer-use limits in GrantEnvelope; the service derives, a job narrows only."""
import ast
from dataclasses import FrozenInstanceError
import hashlib
import inspect
import json
from pathlib import Path
import sys
import unittest

from jarvis import work_plan
from jarvis.work_plan import (GrantEnvelope, Plan, PlanSchemaError, Refusal,
                              derive_envelope, load_envelope, narrow)
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each
from tests.test_work_plan import example

DORA = ("dora",)
CLASSES = frozenset({"catalog_app.open", "type-text", "click"})
TARGETS = frozenset({"example.org", "api.example.org:443"})
BAD_NUMBERS = tuple(v for v in HOSTILE_NUMBERS if not (type(v) is int and v > 1)) + (-1,)


def plan():
    return Plan.from_dict(example())


def wide():
    return derive_envelope(plan(), cuse_classes=CLASSES, net_targets=TARGETS,
                           action_cap=5, dora_scope=DORA)


class Case(unittest.TestCase):
    def refused(self, result, code):
        self.assertIs(type(result), Refusal)
        self.assertEqual(code, result.code)
        return result

    def envelope(self, result):
        self.assertIs(type(result), GrantEnvelope, result)
        return result


class EnvelopeDefaultsTests(Case):
    def test_defaults_are_the_narrowest_profile(self):
        p = plan()
        for env in (p.grant_envelope(), GrantEnvelope(p.plan_hash, p),
                    derive_envelope(p, dora_scope=DORA)):
            self.assertEqual((frozenset(), frozenset(), 0),
                             (env.cuse_classes, env.net_targets, env.action_cap))
            self.assertEqual({"plan_hash": p.plan_hash, "plan": p.to_dict()}, env.to_dict())

    def test_plan_hash_rules_unchanged(self):
        p, env = plan(), self.envelope(wide())
        expected = hashlib.sha256(json.dumps(example(), sort_keys=True, ensure_ascii=False,
                                             separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(expected, p.plan_hash)
        self.assertEqual((expected, p), (env.plan_hash, env.plan))
        self.assertNotIn("cuse", p.canonical_json())
        with self.assertRaises(PlanSchemaError):
            GrantEnvelope("0" * 64, p, CLASSES)

    def test_wide_to_dict_is_sorted_and_detached(self):
        env = self.envelope(wide())
        data = env.to_dict()
        self.assertEqual(sorted(CLASSES), data["cuse_classes"])
        self.assertEqual(sorted(TARGETS), data["net_targets"])
        self.assertEqual(5, data["action_cap"])
        data["cuse_classes"].append("delete")
        self.assertEqual(CLASSES, env.cuse_classes)
        with self.assertRaises(FrozenInstanceError):
            env.action_cap = 99

    def test_constructor_validates_fields(self):
        p = plan()
        for args in (({"click"},), (frozenset({"Click"}),), (["click"],),
                     (frozenset(), frozenset({"a b"})), (frozenset(), frozenset(), True),
                     (frozenset(), frozenset(), -1), (frozenset(), frozenset(), 1.0)):
            with self.subTest(args=args), self.assertRaises(PlanSchemaError):
                GrantEnvelope(p.plan_hash, p, *args)


class NarrowTests(Case):
    def test_subset_on_every_field(self):
        env = self.envelope(wide())
        for name, value in (("cuse_classes", frozenset({"click"})),
                            ("net_targets", frozenset()), ("action_cap", 3),
                            ("action_cap", 5), ("action_cap", 0)):
            with self.subTest(name=name, value=value):
                result = self.envelope(narrow(env, {name: value}))
                self.assertEqual(value, getattr(result, name))
                for other in {"cuse_classes", "net_targets", "action_cap"} - {name}:
                    self.assertEqual(getattr(env, other), getattr(result, other))
                self.assertEqual((env.plan_hash, env.plan), (result.plan_hash, result.plan))
        self.assertEqual(env, narrow(env, {}))
        everything = {"cuse_classes": [], "net_targets": (), "action_cap": 0}
        self.assertEqual(plan().grant_envelope(), narrow(env, everything))

    def test_widen_refused_on_every_field(self):
        env = self.envelope(wide())
        for request in ({"cuse_classes": CLASSES | {"delete"}}, {"cuse_classes": ["other"]},
                        {"net_targets": TARGETS | {"evil.example"}}, {"action_cap": 6},
                        {"action_cap": 10**400},
                        {"cuse_classes": ["click"], "action_cap": 6}):
            with self.subTest(request=request):
                self.refused(narrow(env, request), "widen")
        self.assertEqual(self.envelope(wide()), env)
        default = plan().grant_envelope()
        for request in ({"cuse_classes": ["click"]}, {"net_targets": ["example.org"]},
                        {"action_cap": 1}):
            with self.subTest(default=request):
                self.refused(narrow(default, request), "widen")

    def test_narrowed_envelope_cannot_grow_back(self):
        smaller = self.envelope(narrow(self.envelope(wide()), {"action_cap": 1,
                                                               "cuse_classes": ["click"]}))
        self.refused(narrow(smaller, {"action_cap": 5}), "widen")
        self.refused(narrow(smaller, {"cuse_classes": CLASSES}), "widen")

    def test_no_widen_api(self):
        public = {name for name in vars(work_plan) if not name.startswith("_")}
        self.assertFalse({n for n in public if any(w in n.lower() for w in
                                                    ("widen", "broaden", "expand", "grow"))})
        methods = {n for n in vars(GrantEnvelope) if callable(getattr(GrantEnvelope, n))
                   and not n.startswith("_")}
        self.assertEqual({"to_dict"}, methods)

    def test_request_shape_refused(self):
        env = self.envelope(wide())
        for request in ({"plan": example()}, {"plan_hash": "0" * 64}, {"extra": 1}, {1: 2},
                        None, [], "action_cap", (("action_cap", 0),)):
            with self.subTest(request=repr(request)[:60]):
                self.refused(narrow(env, request), "input")
        for envelope in (None, plan(), env.to_dict()):
            with self.subTest(envelope=type(envelope)):
                self.refused(narrow(envelope, {}), "input")


class InputContractTests(Case):
    def test_hostile_text_ids_refused(self):
        env = self.envelope(wide())
        def check(value):
            for name in ("cuse_classes", "net_targets"):
                result = self.refused(derive_envelope(plan(), **{name: [value]},
                                                      dora_scope=DORA), "input")
                self.assertNotIn(value, result.detail)
                self.refused(narrow(env, {name: [value]}), "input")
        each(self, HOSTILE_TEXT, check)

    def test_ids_are_bounded_lowercase_ascii(self):
        for value in ("", "A", "Click", "a" * 129, "-a", "a-", "a.", ".a", "a b", "a/b",
                      "é", "a\n", "a\\b", "a@b"):
            with self.subTest(value=value):
                self.refused(derive_envelope(plan(), net_targets=[value], dora_scope=DORA),
                             "input")
        for value in ("a", "0", "a" * 128, "a.b", "a:b", "a-b", "a_b"):
            with self.subTest(value=value):
                env = self.envelope(derive_envelope(plan(), cuse_classes=[value],
                                                    dora_scope=DORA))
                self.assertEqual(frozenset({value}), env.cuse_classes)

    def test_set_shapes(self):
        for value in ("click", b"click", {"click": 1}, None, 5, ["click", "click"],
                      [f"c{i}" for i in range(65)], [None], [["click"]]):
            with self.subTest(value=repr(value)[:40]):
                self.refused(derive_envelope(plan(), cuse_classes=value, dora_scope=DORA),
                             "input")
        for value in ({"click"}, frozenset({"click"}), ["click"], ("click",)):
            with self.subTest(value=value):
                self.envelope(derive_envelope(plan(), cuse_classes=value, dora_scope=DORA))
        self.envelope(derive_envelope(plan(), cuse_classes=[f"c{i}" for i in range(64)],
                                      dora_scope=DORA))

    def test_cap_must_be_nonnegative_int(self):
        env = self.envelope(wide())
        def check(value):
            self.refused(derive_envelope(plan(), action_cap=value, dora_scope=DORA), "input")
            self.refused(narrow(env, {"action_cap": value}), "input")
        each(self, BAD_NUMBERS, check)
        self.assertEqual(10**400, self.envelope(
            derive_envelope(plan(), action_cap=10**400, dora_scope=DORA)).action_cap)

    def test_derive_needs_a_plan(self):
        for value in (None, example(), plan().grant_envelope()):
            with self.subTest(value=type(value)):
                self.refused(derive_envelope(value, dora_scope=DORA), "input")


class DoraScopeTests(Case):
    def test_dora_ids_refused_at_derivation(self):
        for value in ("dora", "app:dora", "crm.dora.example", "dora-crm", "dora_files",
                      "my-dora"):
            for name in ("cuse_classes", "net_targets"):
                with self.subTest(value=value, name=name):
                    result = self.refused(derive_envelope(plan(), **{name: ["click", value]},
                                                          dora_scope=DORA), "dora")
                    self.assertNotIn(value, result.detail)
        self.refused(derive_envelope(plan(), cuse_classes=["dora-crm-sync"],
                                     dora_scope=["Dora CRM"]), "dora")

    def test_near_misses_pass(self):
        for value in ("adorable", "pandora", "doramas", "dora-x-crm"):
            with self.subTest(value=value):
                self.envelope(derive_envelope(plan(), cuse_classes=[value],
                                              dora_scope=["dora-crm", "adorab"]))

    def test_scope_is_required_and_well_formed(self):
        parameter = inspect.signature(derive_envelope).parameters["dora_scope"]
        self.assertEqual((inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.empty),
                         (parameter.kind, parameter.default))
        parameter = inspect.signature(load_envelope).parameters["dora_scope"]
        self.assertEqual(inspect.Parameter.empty, parameter.default)
        for scope in (None, "dora", b"dora", {"dora": 1}, [""], ["--"], [1], [None]):
            with self.subTest(scope=repr(scope)):
                self.refused(derive_envelope(plan(), dora_scope=scope), "input")
                self.refused(load_envelope(plan().grant_envelope().to_dict(),
                                           dora_scope=scope), "input")

    def test_load_screens_dora(self):
        data = self.envelope(wide()).to_dict()
        data["net_targets"] = sorted(TARGETS | {"files.dora.example"})
        self.refused(load_envelope(data, dora_scope=DORA), "dora")
        self.refused(load_envelope(json.dumps(data), dora_scope=DORA), "dora")


class LoadTests(Case):
    def test_old_envelope_loads_as_narrowest_and_unchanged(self):
        p = plan()
        old = {"plan_hash": p.plan_hash, "plan": p.to_dict()}
        text = json.dumps(old, sort_keys=True)
        for raw in (old, text, text.encode("utf-8")):
            with self.subTest(raw=type(raw)):
                env = self.envelope(load_envelope(raw, dora_scope=DORA))
                self.assertEqual(p.grant_envelope(), env)
                self.assertEqual(old, env.to_dict())
                self.assertEqual(text, json.dumps(env.to_dict(), sort_keys=True))

    def test_wide_round_trip(self):
        env = self.envelope(wide())
        text = json.dumps(env.to_dict())
        for raw in (env.to_dict(), text, text.encode("utf-8")):
            with self.subTest(raw=type(raw)):
                self.assertEqual(env, load_envelope(raw, dora_scope=DORA))

    def test_hostile_json_refused(self):
        def check(value):
            self.refused(load_envelope(value, dora_scope=DORA), "load")
            self.refused(load_envelope(value.encode("utf-8"), dora_scope=DORA), "load")
        each(self, HOSTILE_JSON + (deep_json(), "", "{", "null", "[]"), check)

    def test_invalid_bytes_refused(self):
        good = json.dumps(plan().grant_envelope().to_dict())
        for raw in (b"\xff", b"\xef\xbb\xbf" + good.encode(), good.encode("utf-16"),
                    b"", b" " * ((1 << 20) + 1), None, 5, [good], bytearray(good.encode())):
            with self.subTest(raw=repr(raw)[:40]):
                self.refused(load_envelope(raw, dora_scope=DORA), "load")

    def test_keys_hash_and_plan_checked(self):
        p = plan()
        good = self.envelope(wide()).to_dict()
        cases = [{k: v for k, v in good.items() if k != "plan_hash"},
                 {k: v for k, v in good.items() if k != "plan"},
                 {**good, "widen": True}, {**good, "plan_hash": "0" * 64},
                 {**good, "plan": {**p.to_dict(), "goal": " "}},
                 {**good, "plan": p.to_dict() | {"extra": 1}}]
        for data in cases:
            with self.subTest(keys=sorted(data)):
                self.refused(load_envelope(data, dora_scope=DORA), "load")
        text = json.dumps(good)
        duplicate = text.replace('"action_cap":', '"action_cap": 0, "action_cap":', 1)
        self.refused(load_envelope(duplicate, dora_scope=DORA), "load")

    def test_stored_limits_validated(self):
        good = self.envelope(wide()).to_dict()
        def check(value):
            self.refused(load_envelope({**good, "action_cap": value}, dora_scope=DORA), "load")
        each(self, BAD_NUMBERS, check)
        for value in (["b", "a", "a"], ["A"], "click", [1], {"click": 1}):
            with self.subTest(value=value):
                self.refused(load_envelope({**good, "cuse_classes": value},
                                           dora_scope=DORA), "load")
        # A non-finite constant is refused while parsing, never coerced into a value.
        for key in ("action_cap", "plan_hash"):
            with self.subTest(key=key):
                result = load_envelope(json.dumps({**good, key: float("nan")}),
                                       dora_scope=DORA)
                self.assertEqual("envelope is not valid serialised data",
                                 self.refused(result, "load").detail)

    def test_huge_plan_int_refused_not_raised(self):
        # from_dict accepts an int over 4300 digits; hashing the dict plan must not raise.
        def plan_with(path, value):
            data = json.loads(json.dumps(example()))
            cur = data
            for key in path[:-1]:
                cur = cur[key]
            cur[path[-1]] = value
            return data
        for path in (("expires_at",), ("child_count",), ("budgets", "model_calls"),
                     ("checks", 0, "timeout_seconds")):
            for value in (10 ** 5000, -(10 ** 5000)):
                with self.subTest(path=path, positive=value > 0):
                    raw = {"plan_hash": "0" * 64, "plan": plan_with(path, value)}
                    result = load_envelope(raw, dora_scope=DORA)
                    self.assertEqual("envelope is not valid serialised data",
                                     self.refused(result, "load").detail)
        # The recheck, now inside the try, still names a plain mismatch.
        good = self.envelope(wide()).to_dict()
        result = load_envelope({**good, "plan_hash": "0" * 64}, dora_scope=DORA)
        self.assertEqual("envelope hash does not match plan",
                         self.refused(result, "load").detail)

        # A stored hash that is not exactly str never reaches the comparison.
        class Liar(str):
            def __ne__(self, other):
                return False
            __eq__ = __ne__
            __hash__ = str.__hash__

        class Boom:
            def __ne__(self, other):
                raise RuntimeError("compared")
            __eq__ = __ne__
            __hash__ = object.__hash__

        for stored in (Liar("0" * 64), Liar(good["plan_hash"]), Boom(),
                       good["plan_hash"].encode(), 10 ** 5000):
            with self.subTest(stored=type(stored).__name__):
                result = load_envelope({**good, "plan_hash": stored}, dora_scope=DORA)
                self.assertEqual("envelope hash does not match plan",
                                 self.refused(result, "load").detail)
        # A huge stored cap is never turned into text on load: load agrees with derive.
        p = plan()
        big = self.envelope(derive_envelope(p, action_cap=10 ** 5000, dora_scope=DORA))
        loaded = load_envelope({"plan_hash": p.plan_hash, "plan": p.to_dict(),
                                "action_cap": 10 ** 5000}, dora_scope=DORA)
        self.assertTrue(big == loaded)

    def test_size_cap_is_one_mib(self):
        # Valid JSON padded with whitespace: only the cap can refuse it.
        good = json.dumps(self.envelope(wide()).to_dict())
        at_cap = good + " " * ((1 << 20) - len(good))
        for at, over in ((at_cap, at_cap + " "),
                         (at_cap.encode("utf-8"), at_cap.encode("utf-8") + b" ")):
            with self.subTest(type=type(at).__name__):
                self.assertEqual(wide(), load_envelope(at, dora_scope=DORA))
                self.assertEqual("envelope too large",
                                 self.refused(load_envelope(over, dora_scope=DORA), "load").detail)


class GuardTests(unittest.TestCase):
    def test_work_plan_imports_stdlib_only(self):
        tree = ast.parse(Path(work_plan.__file__).read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(0, node.level)
                names.add(node.module.split(".")[0])
        self.assertTrue(names)
        self.assertLessEqual(names, set(sys.stdlib_module_names))


if __name__ == "__main__":
    unittest.main()
