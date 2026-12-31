import copy
from dataclasses import FrozenInstanceError, fields
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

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

    def sized(self, pieces, count=None, sessions=None, **given):
        """validate()'s answers for a plan of that many slices, as (code, detail); two sessions a slice."""
        data = example()
        data["slices"] = [{**data["slices"][0], "slice_id": f"s{n}"} for n in range(pieces)]
        data["child_count"] = pieces if count is None else count
        data["budgets"]["worker_sessions"] = 2 * max(pieces, data["child_count"]) if sessions is None else sessions
        return [(r.code, r.detail) for r in validate(Plan.from_dict(data), "projects/demo", jarvis_repo=False, **given)]

    def test_neg_a_small_plan_of_six_slices_is_refused(self):
        refused = [("too_many_children", "6 slices, at most 5")]
        self.assertEqual(refused, self.sized(6, size="small"))
        self.assertEqual(refused, self.sized(1, count=6, size="small"))  # the stated number counts as well
        self.assertEqual(refused, self.sized(6))  # no size named: the small limit
        self.assertEqual([], self.sized(5, size="small"))

    def test_neg_sixteen_slices_are_refused_for_every_size(self):
        self.assertEqual(("small", "medium", "large"), tuple(work_plan.MAX_CHILDREN_BY_SIZE))
        for size, limit in (("small", 5), ("medium", 15), ("large", 15)):
            with self.subTest(size=size):
                refused = [("too_many_children", f"16 slices, at most {limit}")]
                self.assertEqual(refused, self.sized(16, size=size))
                self.assertEqual(refused, self.sized(1, count=16, size=size))
                self.assertEqual(refused, self.sized(16, count=1, size=size))  # a low stated number hides nothing
                self.assertEqual([], self.sized(limit, size=size))
                self.assertEqual([("too_many_children", f"{limit + 1} slices, at most {limit}")],
                                 self.sized(limit + 1, size=size))

    def test_a_medium_or_large_plan_of_fifteen_slices_passes(self):
        for size in ("medium", "large"):
            with self.subTest(size=size):
                self.assertEqual([], self.sized(6, size=size))
                self.assertEqual([], self.sized(15, size=size))
                self.assertEqual([], self.sized(1, count=15, size=size))

    def test_neg_an_unknown_size_is_refused_and_never_widens_the_limit(self):
        odd = ("", "Medium", "medium ", "LARGE", "huge", "sızan ad", None, 15, True, 1.5, b"medium",
               ["medium"], ("medium",), {"medium": 1}, {"medium"})
        for size in odd:
            with self.subTest(size=size):
                self.assertEqual([("unknown_size", "size")], self.sized(5, size=size))  # the value is not repeated
                self.assertEqual([("unknown_size", "size"), ("too_many_children", "6 slices, at most 5")],
                                 self.sized(6, size=size))

    def test_scope_hands_the_size_on(self):
        data = example()
        data["slices"] = [{**data["slices"][0], "slice_id": f"s{n}"} for n in range(10)]
        data["budgets"]["worker_sessions"] = 20
        plan = Plan.from_dict({**data, "child_count": 10})
        self.assertIsNone(work_plan.scope(plan, "projects/demo", jarvis_repo=False))
        self.assertIsNone(work_plan.scope(plan, "projects/demo", jarvis_repo=False, size="huge"))
        self.assertEqual({"a.py": "file"}, work_plan.scope(plan, "projects/demo", jarvis_repo=False, size="medium"))
        five = Plan.from_dict({**data, "slices": data["slices"][:5], "child_count": 5})
        for size in ("huge", "Medium", "", None):  # within the small limit too: scope does not turn it into small
            with self.subTest(size=size):
                self.assertIsNone(work_plan.scope(five, "projects/demo", jarvis_repo=False, size=size))
        self.assertEqual({"a.py": "file"}, work_plan.scope(five, "projects/demo", jarvis_repo=False, size="small"))

    def test_neg_a_plan_with_less_than_two_sessions_a_slice_is_refused(self):
        for size, pieces in (("small", 1), ("small", 5), ("medium", 6), ("medium", 15), ("large", 15)):
            with self.subTest(size=size, pieces=pieces):
                need = 2 * pieces
                self.assertEqual([("too_few_sessions", f"{pieces} slices need at least {need} worker_sessions, "
                                   f"2 per slice; the plan has {need - 1}")],
                                 self.sized(pieces, sessions=need - 1, size=size))
                self.assertEqual([], self.sized(pieces, sessions=need, size=size))
        self.assertEqual(["too_few_sessions"], [code for code, _ in self.sized(1, count=3, sessions=5)])
        self.assertEqual(["too_few_sessions"], [code for code, _ in self.sized(3, count=1, sessions=5)])

    def test_two_slices_with_four_sessions_pass(self):
        self.assertEqual([], self.sized(2, sessions=4))
        self.assertEqual([], self.sized(2, sessions=4, size="small"))

    def test_neg_a_ceiling_too_low_for_two_sessions_a_slice_asks_for_fewer_slices(self):
        # Today every ceiling holds two a slice, so the table is widened here to reach the branch.
        self.assertNotIn("fewer", self.sized(5, sessions=9, size="small")[0][1])
        self.assertNotIn("fewer", self.sized(15, sessions=29, size="medium")[0][1])
        with mock.patch.dict(work_plan.MAX_CHILDREN_BY_SIZE, {"small": 8, "medium": 20, "large": 20}):
            for size, pieces, ceiling in (("small", 6, 10), ("medium", 16, 30)):
                with self.subTest(size=size):
                    self.assertEqual([("too_few_sessions", f"{pieces} slices need at least {2 * pieces} "
                                       f"worker_sessions, 2 per slice; the plan has {ceiling}; the ceiling is "
                                       f"{ceiling}: make fewer slices")],
                                     self.sized(pieces, sessions=ceiling, size=size))
            self.assertNotIn("fewer", self.sized(20, sessions=30, size="large")[0][1])  # it states its own ceiling

    def test_the_session_ceilings_are_the_live_budget_s_own(self):
        from jarvis.work_controls import budget_for
        self.assertEqual({size: budget_for(size, model_calls=0).sessions
                          for size in work_plan.MAX_CHILDREN_BY_SIZE if size != "large"},
                         work_plan.SESSION_CEILING_BY_SIZE)

    def test_neg_an_unknown_size_is_small(self):
        for size in ("small", "medium", "large"):
            self.assertEqual(size, work_plan.known_size(size))
        for size in ("", "Medium", "medium ", "LARGE", "huge", None, 15, True, b"medium", ["medium"], {"medium": 1}):
            with self.subTest(size=size):
                self.assertEqual("small", work_plan.known_size(size))

    def test_the_planner_prompt_states_the_limits_validate_holds(self):
        from jarvis.work_plan_model import PLAN_PROMPT
        self.assertEqual({"small": 5, "medium": 15, "large": 15}, work_plan.MAX_CHILDREN_BY_SIZE)
        self.assertIn("- slices: 1 to 15 objects, in build order,", PLAN_PROMPT)
        # the whole block, up to the next field: a sentence added to it that says otherwise fails here
        block = PLAN_PROMPT[PLAN_PROMPT.index("- budgets:"):PLAN_PROMPT.index("- expires_at:")]
        self.assertEqual("""\
- budgets: {"worker_sessions": number, "revisions_per_slice": number, "failed_slices": number,
  "wall_clock_seconds": number, "model_calls": number}. A small project may use at most
  10 worker_sessions and 7200 wall_clock_seconds, a medium one
  30 and 28800. Every slice needs one writer and one review session:
  worker_sessions is at least 2 times the number of slices. If that is more than the project
  may use, make fewer slices.
  Every budget except revisions_per_slice and failed_slices is at least 1. What they mean:
  worker_sessions counts every writer and every review session of the whole run. revisions_per_slice is
  how often a refused slice is written and reviewed again: 2 gives a second and a third try. So ask for
  2 x (1 + revisions_per_slice) worker_sessions for each slice, 6 for one slice with 2 revisions, but
  never more than the project may use. model_calls counts each writer and each review session too: at
  least worker_sessions. A small project uses revisions_per_slice 2: with one slice 6 worker_sessions and
  6 model_calls, with more slices 10 worker_sessions and 10 model_calls. wall_clock_seconds is the time of the whole run: 7200 is safe for a small
  project. failed_slices is how many slices may fail: 0 to 3.
- child_count: number of slices: at most 5 in a small project, at most
  15 in a medium one and 15 in a large one.
""", block)
        rest = PLAN_PROMPT.replace(block, "").replace("- slices: 1 to 15 objects", "", 1)
        self.assertNotRegex(rest, r"(?i)(at most|up to|may have|1 to) \w+ (slices|objects)")

    def test_neg_the_planner_refuses_the_sixth_slice_the_prompt_forbids(self):
        from jarvis import work_planner
        data = example()
        facts = {"target_folders": ["projects/demo"], "existing_repo": True, "outgoing_actions": False,
                 "money_actions": False, "manual_checks": False, "jarvis_repo": False}

        def check(pieces, sessions, stated=None, **changes):
            slices = [{**example()["slices"][0], "slice_id": f"s{n}"} for n in range(pieces)]
            budgets = {**data["budgets"], "worker_sessions": sessions}
            with mock.patch.object(work_planner, "uncovered", return_value=[]):
                return work_planner._check(json.dumps({**data, **changes, "slices": slices, "budgets": budgets,
                                                       "child_count": stated or pieces}),
                                           None, "projects/demo", facts, [None])
        for pieces in (6, 15):  # the size is known now; the sessions are still those of five slices
            with self.subTest(pieces=pieces):
                self.assertEqual([work_plan.Refusal(
                    "too_few_sessions", f"{pieces} slices need at least {2 * pieces} worker_sessions, 2 per slice; "
                                        "the plan has 10")], check(pieces, 10))
        self.assertEqual([work_plan.Refusal("too_many_children", "16 slices, at most 15")], check(16, 32))
        facts["existing_repo"] = False
        self.assertEqual([work_plan.Refusal("too_many_children", "6 slices, at most 5")],
                         check(5, 10, stated=6, connector_classes=[], operation_classes=[]))
        self.assertEqual(5, len(check(5, 10).plan.slices))  # the prompt's own number goes through

    @staticmethod
    def size_callers(folder):
        """Every use of work_plan's validate() or scope() below folder, as (file, does it name the size).

        Only a call that writes size= itself names it: a **kwargs, or the function handed on as a value, does not.
        """
        import ast
        uses = []
        for path in sorted(folder.rglob("*.py")):
            tree, own = ast.parse(path.read_text(encoding="utf-8")), path == folder / "work_plan.py"
            modules, names = {"jarvis.work_plan"}, {"validate", "scope"} if own else set()
            for node in ast.walk(tree):
                if type(node) is ast.Import:
                    modules |= {word.asname for word in node.names if word.name == "jarvis.work_plan" and word.asname}
                elif type(node) is ast.ImportFrom:
                    source = (node.module or "").removeprefix("jarvis").lstrip(".")
                    for word in node.names:
                        if source == "work_plan" and word.name in ("validate", "scope", "*"):
                            names |= {"validate", "scope"} if word.name == "*" else {word.asname or word.name}
                        elif not source and word.name == "work_plan":
                            modules.add(word.asname or word.name)
            named = {id(node.func) for node in ast.walk(tree)
                     if type(node) is ast.Call and any(word.arg == "size" for word in node.keywords)}
            for node in ast.walk(tree):
                if (type(node) is ast.Name and type(node.ctx) is ast.Load and node.id in names) or (
                        type(node) is ast.Attribute and node.attr in ("validate", "scope")
                        and ast.unparse(node.value) in modules):
                    uses.append((path.relative_to(folder).as_posix(), id(node) in named))
        return sorted(uses)

    def test_neg_every_caller_names_the_size_except_the_two_not_yet(self):
        not_yet: list[str] = []
        uses = self.size_callers(Path(work_plan.__file__).parent)
        self.assertEqual(not_yet, [name for name, named in uses if not named])
        named = [name for name, named in uses if named]
        self.assertEqual((2, 1), (named.count("core.py"), named.count("work_planner.py")))

    def test_neg_the_caller_guard_sees_subpackages_aliases_and_keyword_expansion(self):
        call = "(p, r, jarvis_repo=False)\n"
        hidden = {"import": "from jarvis.work_plan import validate\nvalidate" + call,
                  "alias": "from jarvis.work_plan import validate as v\nv" + call,
                  "scope": "from jarvis.work_plan import scope as v\nv" + call,
                  "star": "from jarvis.work_plan import *\nvalidate" + call,
                  "module": "from jarvis import work_plan\nwork_plan.validate" + call,
                  "module_alias": "from jarvis import work_plan as wp\nwp.validate" + call,
                  "dotted": "import jarvis.work_plan\njarvis.work_plan.validate" + call,
                  "dotted_alias": "import jarvis.work_plan as wp\nwp.scope" + call,
                  "relative": "from .work_plan import validate as v\nv" + call,
                  "relative_module": "from .. import work_plan as wp\nwp.validate" + call,
                  "local": "def f():\n    from jarvis.work_plan import validate as v\n    return v" + call,
                  "expansion": "from jarvis.work_plan import validate\nvalidate(p, r, **kw)\n",
                  "value": "from jarvis.work_plan import validate\ncheck = validate\n"}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "sub" / "deep").mkdir(parents=True)
            for name, text in hidden.items():
                for place in ("", "sub/", "sub/deep/"):
                    with self.subTest(name=name, place=place):
                        path = root / f"{place}{name}.py"
                        path.write_text(text, encoding="utf-8")
                        self.assertEqual([(f"{place}{name}.py", False)], self.size_callers(root))
                        path.write_text(text.replace("r, ", 'r, size="small", '), encoding="utf-8")
                        self.assertEqual([(f"{place}{name}.py", name != "value")], self.size_callers(root))
                        path.unlink()
            (root / "other.py").write_text("from jarvis.memory import validate\nvalidate" + call, encoding="utf-8")
            self.assertEqual([], self.size_callers(root))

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
    r"|run_spec|shell_card|job_sources|talk_redact|app_store|app_switch"
    # AC7PROTECT4: jobs, cards, promotions, lane decisions, the talk service, the way in
    r"|(cap|conv|cuse|job|n6|notify|phone|promote|scheduler|stage|turn|voice)_\w+"
    r"|\w+_(card|jobs?)(_\w+)?|engine_proc|run_registry|correction_target|schedules"
    r"|typed_ops|open_output|output_file|result3|ui_input|brain_serve"
    r"|talk_(box|core|deliver|inbound|loop|outbound|phone|route|tg|turn)\w*"
    r"|(service|local|net|pair)_\w+|devices|keystore|connect|port|wire")
#: "jarvis/<path>.py" -> why a self-development plan may touch it. Empty on purpose: today
#: every module with such a name is refused; an entry here opens one, so it needs a reason.
CHAIN_EXCEPTIONS = {}
#: AC7PROTECT4: the window folder holds commands, approvals and connections under names no
#: pattern can foresee, so there EVERY module is refused unless this says why it is harmless.
FACE = "jarvis/face/"
FACE_EXCEPTIONS = {
    "jarvis/face/capture.py": "one screenshot on Salih's click; the intake decides about it",
    "jarvis/face/holo_view.py": "draws the ring",
    "jarvis/face/shot_samples.py": "sample values for screenshots",
    "jarvis/face/svg_check.py": "checks a drawing",
    "jarvis/face/svg_paint.py": "paints a drawing",
    "jarvis/face/tg_render.py": "draws a table as a picture",
}
#: Hard-coded, not derived from the module: a name that leaves the list turns this red.
LIVE_CHAIN = tuple(f"jarvis/{name}.py" for name in """
    attn_events attn_focus attn_ledger attn_plan attn_run attn_service attn_tg attn_tiers
    card_flow card_grant card_grant_store card_job cmd_guard cmd_run dora_shot dora_window
    job_sources run_spec shell_card work_brief_store work_card work_ci_watch work_fuse
    work_inbox work_intake work_live_finish work_live_ports work_live_review work_live_writer
    work_preview work_proc work_provider work_queue work_usage face/card_view start_dialog
    accept_store work_live_boot
    """.split())
#: AC7PROTECT4: what the measurement found open. Hard-coded for the same reason.
MEASURED = tuple(f"jarvis/{name}.py" for name in """
    cap_card engine_proc cuse_job cuse_verify conv_jobs conv_job_source voice_job
    correction_target run_registry ui_input brain_serve promote_card promote_flow
    promote_store phone_card_source notify_sink open_output output_file result3
    talk_box_store talk_core talk_turn talk_loop talk_route talk_inbound talk_outbound
    talk_delivery n6_act_ci n6_act_clean n6_act_reader n6_act_seq n6_cifix n6_cleanup
    n6_intseq n6_kpi n6_reader n6_reader2 n6_root n6_sensors n6_shadow n6_stop n6_takeover
    face/service_host face/local_service face/service_config face/view face/port face/wire
    face/net_server face/net_client face/devices face/local_pair face/keystore
    face/pair_form face/pair_show face/connect face/launch face/watch face/autostart
    face/shell face/tray face/outbox face/voice_cmd face/dictation face/composer
    face/jobs_view face/proposals face/notice_view face/conv_receipts face/pane_feed
    face/pane_values face/board face/board_src face/board_view ui/__main__ ui/app ui/tray
    """.split())

#: Refused only because a listed module imports them: a test forbids work_plan.py the name.
CLOSURE_ONLY = ("jarvis/conv_request.py", "jarvis/face/local_service.py")


def plan_codes(target):
    data = example()
    data["targets"] = [target]
    data["slices"][0]["targets"] = [target]
    return {r.code for r in validate(Plan.from_dict(data), "projects/demo",
                                     jarvis_repo=True, repo_prefix=None)}


def uncovered(root, exceptions):
    """The chain-named and window modules under root/jarvis that a plan may touch and
    nobody excused."""
    found = []
    for path in sorted((root / "jarvis").rglob("*.py*")):
        name = path.relative_to(root).as_posix()
        if ("__pycache__" not in path.parts
                and (name.lower().startswith(FACE)
                     or any(CHAIN_NAME.fullmatch(part.split(".")[0])
                            for part in name.lower().split("/")[1:]))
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
        self.assertEqual([], uncovered(work_plan._ROOT,
                                       {**FACE_EXCEPTIONS, **CHAIN_EXCEPTIONS}),
                         "add it to work_plan._SELF_FILES or excuse it with a reason")


class SurfaceChainTests(unittest.TestCase):
    """AC7PROTECT4: the service, the way in for a second device and the job modules."""

    def assert_refused(self, name):
        folder, stem = name.rsplit("/", 1)
        for target in (f"{name}.py", f"JARVIS/{folder}/{stem.title()}.py",
                       f"{name}.py".replace("/", "\\"), f"{name}/__init__.py", f"{name}.pyd"):
            with self.subTest(target=target):
                self.assertIn("self_target", plan_codes(target))

    def test_neg_a_plan_that_names_the_service_host_is_refused(self):
        self.assert_refused("jarvis/face/service_host")

    def test_neg_a_plan_that_names_the_pairing_code_is_refused(self):
        for name in ("local_pair", "pair_show", "pair_form", "devices", "keystore"):
            self.assert_refused(f"jarvis/face/{name}")

    def test_neg_each_measured_file_is_refused(self):
        self.assertEqual(77, len(set(MEASURED)))
        for target in MEASURED:
            with self.subTest(target=target):
                self.assertEqual({"self_target"}, plan_codes(target))
                # by its own name, not only because another module imports it today
                self.assertEqual(target not in CLOSURE_ONLY, work_plan._named(target))

    def test_neg_a_module_whose_name_is_forbidden_is_refused_through_its_importers(self):
        # test_conv_request and test_face_port forbid work_plan.py to write these names, so
        # the cover is the import closure; the walk finds the file if that is ever lost
        self.assertIsNotNone(work_plan._closure(work_plan._ROOT))
        for name in CLOSURE_ONLY:
            self.assert_refused(name.removesuffix(".py"))
            self.assertTrue(name.startswith(FACE)
                            or CHAIN_NAME.fullmatch(name.split("/")[-1].split(".")[0]))

    def test_the_landed_and_measured_files_are_in_the_file_list(self):
        # not among the names still waited for: a checkout without one refuses everything
        # "n6_*" and "talk_*" are rules: test_n6_root, test_talk_loop and others forbid
        # work_plan.py to write such a name
        by_rule = [name for name in MEASURED if name.startswith(("jarvis/n6_", "jarvis/talk_"))]
        self.assertEqual(23, len(by_rule))
        for name in ("jarvis/start_dialog.py", "jarvis/accept_store.py",
                     *(name for name in MEASURED if name not in (*by_rule, *CLOSURE_ONLY))):
            self.assertIn(name, work_plan._SELF_FILES)

    def test_neg_a_takeover_module_is_refused_before_it_is_listed(self):
        self.assert_refused("jarvis/n6_brandnew")
        self.assertTrue(work_plan._named("jarvis/n6_brandnew.py"))
        # only the start of a name counts: a folder that merely holds the letters stays open
        self.assertFalse(work_plan._named("jarvis/run6_notes.py"))
        self.assertTrue(work_plan._named("jarvis/agents_brandnew.py"))

    def test_neg_a_talk_module_is_refused_before_it_is_listed(self):
        self.assert_refused("jarvis/talk_brandnew")
        self.assertTrue(work_plan._named("jarvis/talk_brandnew.py"))
        self.assertTrue(work_plan._named("jarvis/talk_logger.py"))  # not the log itself
        for name in ("jarvis/talk_log.py", "jarvis/smalltalk_notes.py"):
            self.assertFalse(work_plan._named(name))

    def test_neg_a_new_window_or_job_module_without_cover_is_found(self):
        new = ["jarvis/brandnew_card.py", "jarvis/conv_brandnew.py",
               "jarvis/cuse_brandnew.py", "jarvis/face/brandnew.py",
               "jarvis/face/brandpack/inner.py", "jarvis/job_brandnew.py",
               "jarvis/net_brandnew.py", "jarvis/promote_brandnew.py",
               "jarvis/voice_brandnew_job.py"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in [*new, "jarvis/face/devices.py", "jarvis/n6_brandnew.py",
                         "jarvis/talk_brandnew.py", "jarvis/brandnew.py"]:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).touch()
            self.assertEqual(new, uncovered(root, {}))
            self.assertEqual(new[1:], uncovered(root, {new[0]: "draws only"}))

    def test_every_measured_file_is_seen_by_the_walk(self):
        # a file that leaves the list AND the closure must be found by name again
        listed_only = {"jarvis/ui/__main__.py", "jarvis/ui/app.py", "jarvis/ui/tray.py"}
        unseen = {name for name in MEASURED if not name.startswith(FACE)
                  and not any(CHAIN_NAME.fullmatch(part.split(".")[0])
                              for part in name.split("/")[1:])}
        self.assertEqual(listed_only, unseen)

    def test_every_window_excuse_names_a_file_and_a_reason(self):
        for name, reason in FACE_EXCEPTIONS.items():
            with self.subTest(name=name):
                self.assertTrue(name.startswith(FACE) and reason.strip())
                self.assertTrue((work_plan._ROOT / name).is_file())
                self.assertNotIn(name, MEASURED)


if __name__ == "__main__":
    unittest.main()
