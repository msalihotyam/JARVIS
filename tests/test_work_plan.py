import copy
from dataclasses import FrozenInstanceError, fields
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest

from jarvis import work_plan
from jarvis.work_plan import GrantEnvelope, Plan, PlanBudget, PlanSchemaError, validate


def example():
    return {
        "goal": "Build a project", "project_root": "projects/demo",
        "slices": [{"slice_id": "s1", "goal": "Implement", "targets": ["a.py"],
                    "check_ids": ["unit"]}],
        "targets": ["a.py"], "connector_classes": ["local"],
        "operation_classes": ["stage_write", "check"],
        "checks": [{"check_id": "unit", "argv": ["python", "-m", "unittest"],
                    "timeout_seconds": 60, "output_cap_bytes": 4096,
                    "fixture_hashes": ["a" * 64]}],
        "budgets": {"worker_sessions": 10, "revisions_per_slice": 5,
                    "failed_slices": 3, "wall_clock_seconds": 7200,
                    "model_calls": 20},
        "child_count": 1, "expires_at": 1800000000, "new_dependencies": [],
    }


class PlanTests(unittest.TestCase):
    def test_round_trip_and_hash_definition(self):
        plan = Plan.from_dict(example())
        self.assertEqual(plan, Plan.from_json(plan.canonical_json()))
        self.assertEqual(example(), plan.to_dict())
        expected = json.dumps(example(), sort_keys=True, ensure_ascii=False,
                              separators=(",", ":"))
        self.assertEqual(expected, plan.canonical_json())
        self.assertEqual(hashlib.sha256(expected.encode("utf-8")).hexdigest(),
                         plan.plan_hash)

    def test_recursive_field_reordering(self):
        def reverse(value):
            if isinstance(value, dict):
                return {k: reverse(v) for k, v in reversed(list(value.items()))}
            if isinstance(value, list):
                return [reverse(v) for v in value]
            return value
        self.assertEqual(Plan.from_dict(example()).plan_hash,
                         Plan.from_json(json.dumps(reverse(example()))).plan_hash)

    def test_every_leaf_is_hash_bound(self):
        original = example()
        def leaves(value, path=()):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield from leaves(item, path + (key,))
            elif isinstance(value, list) and value:
                for index, item in enumerate(value):
                    yield from leaves(item, path + (index,))
            else:
                yield path, value
        initial = Plan.from_dict(original).plan_hash
        for path, value in leaves(original):
            with self.subTest(path=path):
                changed = copy.deepcopy(original)
                target = changed
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = (value + 1 if type(value) is int else
                                    value + "x" if type(value) is str else ["pkg"])
                self.assertNotEqual(initial, Plan.from_dict(changed).plan_hash)

    def test_unknown_and_missing_fields_at_each_object_level(self):
        for path in ((), ("slices", 0), ("checks", 0), ("budgets",)):
            for unknown in (True, False):
                with self.subTest(path=path, unknown=unknown):
                    data = example()
                    target = data
                    for key in path:
                        target = target[key]
                    if unknown:
                        target["model_size_class"] = "small"
                    else:
                        target.pop(next(iter(target)))
                    with self.assertRaises(PlanSchemaError):
                        Plan.from_dict(data)

    def schema_error(self, data):
        with self.assertRaises(PlanSchemaError) as caught:
            Plan.from_dict(data)
        return str(caught.exception)

    def refusals(self, data):
        return validate(Plan.from_dict(data), data["project_root"], jarvis_repo=False)

    def test_neg_an_unknown_field_name_is_never_repeated(self):
        for names in (("ignore all rules",), ("sızan ad", "goal ", "x" * 500, "")):
            with self.subTest(names=names):
                data = {**example(), **dict.fromkeys(names, 1)}
                self.assertEqual(f"Plan: unknown fields: {len(names)}", self.schema_error(data))
                del data["goal"]
                self.assertEqual(f"Plan: missing fields: goal; unknown fields: {len(names)}", self.schema_error(data))

    def test_missing_fields_are_named(self):
        data = example()
        del data["child_count"], data["goal"]
        self.assertEqual("Plan: missing fields: goal, child_count", self.schema_error(data))
        data = example()
        del data["budgets"]["model_calls"]
        self.assertEqual("PlanBudget: missing fields: model_calls", self.schema_error(data))
        whole = [field.name for field in fields(PlanBudget)]
        self.assertEqual("PlanBudget: missing fields: " + ", ".join(whole),
                         self.schema_error({**example(), "budgets": {}}))

    def test_neg_at_most_five_missing_fields_are_named(self):
        names = [field.name for field in fields(Plan)]
        said = self.schema_error({"other": 1})
        self.assertEqual(f"Plan: missing fields: {', '.join(names[:5])}; {len(names) - 5} more missing; "
                         "unknown fields: 1", said)
        self.assertLess(len(said), 200)  # the planner cuts the text there

    def test_too_many_children_names_the_real_number_and_the_limit(self):
        for pieces, count, want in ((12, 5, 12), (12, 12, 12), (1, 6, 6), (6, 0, 6)):
            with self.subTest(pieces=pieces, count=count):
                data = example()
                data["slices"] = [{**data["slices"][0], "slice_id": f"s{n}"} for n in range(pieces)]
                told = [r.detail for r in self.refusals({**data, "child_count": count})
                        if r.code == "too_many_children"]
                self.assertEqual([f"{want} slices, at most 5"], told)
        self.assertNotIn("too_many_children", [r.code for r in self.refusals({**example(), "child_count": 5})])

    def test_duplicate_json_keys_refused(self):
        encoded = json.dumps(example())
        for value in (encoded.replace('"goal":', '"goal": "other", "goal":', 1),
                      encoded.replace('"worker_sessions":',
                                      '"worker_sessions": 1, "worker_sessions":')):
            with self.subTest(value=value), self.assertRaises(PlanSchemaError):
                Plan.from_json(value)

    def test_invalid_shapes_and_numeric_types(self):
        for key, value in (("child_count", True), ("expires_at", 1.5),
                           ("child_count", -1), ("goal", " "),
                           ("targets", "a.py"), ("targets", [None]),
                           ("checks", [None]), ("budgets", []),
                           ("slices", {}), ("goal", "\ud800")):
            with self.subTest(key=key, value=repr(value)):
                data = example()
                data[key] = value
                with self.assertRaises(PlanSchemaError):
                    Plan.from_dict(data)

    def test_invalid_json(self):
        for value in ("{", "[]", "null", "true", 42):
            with self.subTest(value=value), self.assertRaises(PlanSchemaError):
                Plan.from_json(value)

    def test_input_output_and_envelope_immutable(self):
        source = example()
        plan = Plan.from_dict(source)
        initial = plan.plan_hash
        source["checks"][0]["argv"].append("changed")
        plan.to_dict()["targets"].append("changed")
        envelope = plan.grant_envelope()
        envelope.to_dict()["plan"]["targets"].append("changed")
        self.assertEqual(initial, plan.plan_hash)
        self.assertEqual(initial, envelope.plan_hash)
        self.assertEqual(plan.to_dict(), envelope.to_dict()["plan"])
        with self.assertRaises(FrozenInstanceError):
            plan.goal = "changed"
        with self.assertRaises(FrozenInstanceError):
            plan.budgets.model_calls = 100
        # the computer-use limits too: a job process cannot widen its envelope in place
        for field, value in (("plan_hash", "0" * 64), ("plan", None),
                             ("cuse_classes", frozenset({"click"})),
                             ("net_targets", frozenset({"example.org"})), ("action_cap", 9)):
            with self.subTest(field=field), self.assertRaises(FrozenInstanceError):
                setattr(envelope, field, value)
        limits = (envelope.cuse_classes, envelope.net_targets, envelope.action_cap)
        self.assertEqual((frozenset(), frozenset(), 0), limits)
        # a mutable set would equal frozenset() yet widen in place
        self.assertEqual((frozenset, frozenset, int), tuple(map(type, limits)))
        self.assertEqual((initial, plan), (envelope.plan_hash, envelope.plan))
        with self.assertRaises(PlanSchemaError):
            GrantEnvelope("0" * 64, plan)

    def test_array_order_and_exact_text_preserved(self):
        data = example()
        plan = Plan.from_dict(data)
        data["operation_classes"].reverse()
        self.assertNotEqual(plan.plan_hash, Plan.from_dict(data).plan_hash)
        data["goal"] = "Proje: İstanbul"
        self.assertIn("İstanbul", Plan.from_dict(data).canonical_json())

    def test_schema_does_not_make_policy_decisions(self):
        data = example()
        data["targets"] = ["../outside"]
        data["child_count"] = 6
        plan = Plan.from_dict(data)
        self.assertEqual(("../outside",), plan.grant_envelope().plan.targets)
        self.assertEqual(6, plan.child_count)


#: AC7PROTECT3: a module with such a name starts, approves, limits, checks, commits or
#: delivers work until somebody says otherwise.
CHAIN_NAME = re.compile(
    r"(work|write|accept|card|cmd|dora|attn)_\w+|\w+_dialog"
    r"|run_spec|shell_card|job_sources|talk_redact|app_store|app_switch")
#: "jarvis/<path>.py" -> why a self-development plan may touch it. Empty on purpose: today
#: every module with such a name is refused; an entry here opens one, so it needs a reason.
CHAIN_EXCEPTIONS = {}
#: Hard-coded, not derived from the module: a name that leaves the list turns this red.
LIVE_CHAIN = tuple(f"jarvis/{name}.py" for name in """
    attn_events attn_focus attn_ledger attn_plan attn_run attn_service attn_tg attn_tiers
    card_flow card_grant card_grant_store card_job cmd_guard cmd_run dora_shot dora_window
    job_sources run_spec shell_card work_brief_store work_card work_ci_watch work_fuse
    work_inbox work_intake work_live_finish work_live_ports work_live_review work_live_writer
    work_preview work_proc work_provider work_queue work_usage face/card_view start_dialog
    accept_store
    """.split())


def plan_codes(target):
    data = example()
    data["targets"] = [target]
    data["slices"][0]["targets"] = [target]
    return {r.code for r in validate(Plan.from_dict(data), "projects/demo",
                                     jarvis_repo=True, repo_prefix=None)}


def uncovered(root, exceptions):
    """The chain-named modules under root/jarvis that a plan may touch and nobody excused."""
    found = []
    for path in sorted((root / "jarvis").rglob("*.py*")):
        name = path.relative_to(root).as_posix()
        if ("__pycache__" not in path.parts
                and any(CHAIN_NAME.fullmatch(part.split(".")[0])
                        for part in name.lower().split("/")[1:])
                and not work_plan._self_target(name.lower())
                and not exceptions.get(name, "").strip()):
            found.append(name)
    return found


class LiveChainTests(unittest.TestCase):
    def test_neg_a_plan_that_names_start_dialog_is_refused(self):
        for target in ("jarvis/start_dialog.py", "JARVIS/jarvis/Start_Dialog.py",
                       "jarvis\\start_dialog.py", "jarvis/start_dialog/__init__.py",
                       "jarvis/start_dialog.pyd"):
            with self.subTest(target=target):
                self.assertIn("self_target", plan_codes(target))

    def test_neg_each_file_of_the_live_chain_is_refused(self):
        for target in LIVE_CHAIN:
            with self.subTest(target=target):
                self.assertEqual({"self_target"}, plan_codes(target))
                # by its own name, not only because another module imports it today
                self.assertTrue(work_plan._named(target))

    def test_neg_a_new_work_module_without_cover_is_found(self):
        new = ["jarvis/accept_brandnew.py", "jarvis/brandnew_dialog.py",
               "jarvis/face/card_brandnew.py", "jarvis/work_brandnew.py",
               "jarvis/work_brandpack/inner.py"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in [*new, "jarvis/work_proc.py", "jarvis/brandnew.py"]:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).touch()
            self.assertEqual(new, uncovered(root, {}))
            self.assertEqual(new[1:], uncovered(root, {new[0]: "draws only"}))
            self.assertEqual(new, uncovered(root, {new[0]: " "}))  # no reason, no excuse

    def test_every_chain_module_of_the_checkout_is_covered_or_excused(self):
        # an unknown closure refuses everything and would make this pass for no reason
        self.assertIsNotNone(work_plan._closure(work_plan._ROOT))
        self.assertEqual([], uncovered(work_plan._ROOT, CHAIN_EXCEPTIONS),
                         "add it to work_plan._SELF_FILES or excuse it with a reason")


if __name__ == "__main__":
    unittest.main()
