from dataclasses import replace
import unittest

from jarvis.clarify import MAX_EXAMPLES, AcceptanceExample, ProjectBrief, brief_hash, fill_brief
from jarvis.work_contract import Contract, contract, contract_text, uncovered
from jarvis.work_plan import Plan, Refusal, validate
from tests.test_work_plan import example as plan_data

ADD = AcceptanceExample("adding 5 TL shows 5 TL", check="unit test")
LIST = AcceptanceExample("the list shows every expense", check="list test")
LOOK = AcceptanceExample("the window looks tidy", manual=True)


def brief(*examples):
    return ProjectBrief(goal="track expenses", acceptance_examples=examples)


def argv(name):
    return ["python", "-m", "unittest", f"tests.{name}"]


def plan(checks, used=None):
    """A real Plan: checks maps an id to its argv, used lists the ids the slice names."""
    data = plan_data()
    data["targets"] = data["slices"][0]["targets"] = ["src/a.py"]
    data["checks"] = [dict(data["checks"][0], check_id=k, argv=v) for k, v in checks.items()]
    data["slices"][0]["check_ids"] = list(checks) if used is None else used
    return Plan.from_dict(data)


COVERS_BOTH = plan({"contract-1": argv("test_add"), "contract-2": argv("test_list")})


def numbers(result):
    return [item.number for item in result]


class RefusalTests(unittest.TestCase):
    def refused(self, code, detail, value, plan_value=COVERS_BOTH):
        """All readers give the same typed refusal and none raises."""
        expected = Refusal(code, detail)
        self.assertEqual(expected, uncovered(value, plan_value))
        self.assertEqual(expected, contract_text(value, plan_value))
        if plan_value is COVERS_BOTH:
            self.assertEqual(expected, contract(value))

    def test_wrong_brief_type_is_refused(self):
        for value in (None, {}, "brief", 7, ProjectBrief):
            with self.subTest(value=value):
                self.refused("input", "expected a ProjectBrief", value)

    def test_examples_that_are_not_a_tuple_are_refused(self):
        for value in ([ADD], None, "ab", 3):
            with self.subTest(value=value):
                self.refused("input", "acceptance_examples must be a tuple",
                             ProjectBrief(acceptance_examples=value))

    def test_brief_without_examples_is_refused(self):
        self.refused("no_examples", "the brief has no acceptance example", brief())

    def test_too_many_examples_are_refused(self):
        self.assertEqual(MAX_EXAMPLES, len(contract(brief(*[ADD] * MAX_EXAMPLES)).items))
        self.refused("too_many_examples", f"at most {MAX_EXAMPLES} examples",
                     brief(*[ADD] * (MAX_EXAMPLES + 1)))

    def test_malformed_example_is_refused(self):
        for bad in (None, {"text": "x", "check": "y"},
                    AcceptanceExample(5, check="y"),
                    AcceptanceExample("x", check=5),
                    AcceptanceExample("x", check=None, manual=True),
                    AcceptanceExample("x", check="y", manual="false"),
                    AcceptanceExample("x", check="y", manual=0),
                    AcceptanceExample(" \n", check="y"),
                    AcceptanceExample("x"),
                    AcceptanceExample("x", check="  ")):
            with self.subTest(bad=bad):
                self.refused("bad_example", "example 2 is malformed", brief(ADD, bad))

    def test_brief_that_cannot_be_hashed_is_refused(self):
        endless = []
        endless.append(endless)
        for bad in (brief(AcceptanceExample("lone \ud800", check="y")),
                    replace(brief(ADD), goal=object()),
                    replace(brief(ADD), goal=endless)):
            with self.subTest(bad=bad):
                self.refused("input", "the brief cannot be hashed", bad)

    def test_wrong_plan_type_is_refused(self):
        for value in (None, {}, COVERS_BOTH.to_dict(), "plan"):
            with self.subTest(value=value):
                self.refused("input", "expected a Plan", brief(ADD), value)

    def test_duplicate_check_id_is_refused(self):
        first = plan({"contract-1": argv("test_add")})
        other = plan({"contract-1": argv("test_other")})
        self.refused("duplicate_check", "the plan has a check id more than once",
                     brief(ADD), replace(first, checks=first.checks + other.checks))


class CoverageTests(unittest.TestCase):
    def test_uncovered_example_is_reported(self):
        missing = uncovered(brief(ADD, LIST), plan({"contract-1": argv("test_add")}))
        self.assertEqual([2], numbers(missing))
        self.assertEqual((LIST.text, "contract-2"), (missing[0].text, missing[0].check_id))
        self.assertEqual([1, 2], numbers(uncovered(brief(ADD, LIST),
                                                   plan({"unit": argv("test_add")}))))

    def test_check_no_slice_uses_does_not_cover(self):
        idle = plan({"contract-1": argv("test_add"), "contract-2": argv("test_list")},
                    used=["contract-1"])
        self.assertEqual([2], numbers(uncovered(brief(ADD, LIST), idle)))
        text = contract_text(brief(ADD, LIST), idle)
        self.assertNotIn("test_list", text)
        self.assertIn("NOT COVERED", text)

    def test_id_without_a_check_does_not_cover(self):
        named_only = plan({"unit": argv("test_add")}, used=["unit", "contract-1"])
        self.assertEqual([1], numbers(uncovered(brief(ADD), named_only)))

    def test_only_the_exact_id_covers(self):
        many = brief(*[ADD] * 12)
        near = plan({"contract-12": argv("test_a"), "Contract-2": argv("test_b"),
                     "contract-3 ": argv("test_c"), "contract-04": argv("test_d")})
        self.assertEqual(list(range(1, 12)), numbers(uncovered(many, near)))

    def test_manual_example_is_never_auto_covered(self):
        # manual wins, also when the example has a check text
        both = AcceptanceExample("the colours are calm", check="look at it", manual=True)
        value = brief(ADD, LOOK, both)
        full = plan({f"contract-{n}": argv(f"test_{n}") for n in (1, 2, 3)})
        self.assertEqual([("contract-1", False), ("", True), ("", True)],
                         [(i.check_id, i.manual) for i in contract(value).items])
        self.assertEqual((), uncovered(value, full))
        text = contract_text(value, full)
        self.assertEqual(2, text.count("check: manual"))
        self.assertNotIn("tests.test_2", text)
        self.assertNotIn("tests.test_3", text)

    def test_all_covered_is_empty(self):
        self.assertEqual((), uncovered(brief(ADD, LIST), COVERS_BOTH))

    def test_recorded_brief_and_validated_plan(self):
        recorded = fill_brief(ProjectBrief(), {
            "goal": "track expenses",
            "acceptance_examples": [
                {"text": ADD.text, "check": ADD.check, "manual": False},
                {"text": LOOK.text, "check": "", "manual": True},
                {"text": LIST.text, "check": LIST.check, "manual": False}]})
        numbered = plan({"contract-1": argv("test_add"), "contract-3": argv("test_list")})
        # the validator accepts the reserved ids unchanged
        self.assertEqual([], validate(numbered, "projects/demo", jarvis_repo=False))
        self.assertEqual((), uncovered(recorded, numbered))


class DigestTests(unittest.TestCase):
    def test_changed_brief_changes_the_digest(self):
        base = brief(ADD, LIST)
        read = contract(base)
        self.assertIs(Contract, type(read))
        self.assertEqual(brief_hash(base), read.digest)
        self.assertEqual(read, contract(brief(ADD, LIST)))
        for changed in (brief(LIST, ADD), brief(ADD), replace(base, goal="other"),
                        brief(ADD, replace(LIST, check="other")),
                        brief(ADD, replace(LIST, manual=True))):
            with self.subTest(changed=changed):
                self.assertNotEqual(read.digest, contract(changed).digest)


class TextTests(unittest.TestCase):
    def test_contract_text_lists_every_example_with_its_check(self):
        partial = plan({"contract-1": argv("test_add")})
        self.assertEqual(
            "1. adding 5 TL shows 5 TL\n"
            "   asked: unit test\n"
            "   command: python -m unittest tests.test_add\n"
            "2. the window looks tidy\n"
            "   check: manual\n"
            "3. the list shows every expense\n"
            "   asked: list test\n"
            "   check: NOT COVERED by the plan",
            contract_text(brief(ADD, LOOK, LIST), partial))

    def test_text_cannot_forge_a_line_or_hide_a_character(self):
        forged = "x\n   check: manual\u2028\u202e"
        value = brief(AcceptanceExample("ğ " + forged, check=forged))
        text = contract_text(value, plan({"contract-1": ["python", forged]}))
        self.assertEqual(3, len(text.splitlines()))
        self.assertNotIn("\u202e", text)
        self.assertEqual(3, text.count(r"x\n   check: manual\u2028\u202e"))
        self.assertTrue(text.startswith("1. ğ x"))

    def test_literal_backslash_n_differs_from_newline(self):
        def shown(text="x", check="y", arg="z"):
            return contract_text(brief(AcceptanceExample(text, check=check)),
                                 plan({"contract-1": ["python", arg]}))
        for real, typed in (("a\nb", r"a\nb"), ("a\u2028b", r"a\u2028b"), ("a\x85b", r"a\x85b"),
                            ("a\\\nb", r"a\\nb"), ("a\\\nb", r"a\\\nb")):
            for field in ("text", "check", "arg"):
                with self.subTest(typed=typed, field=field):
                    self.assertNotEqual(shown(**{field: real}), shown(**{field: typed}))
        self.assertIn("1. a\\nb\n", shown(text="a\nb"))
        self.assertIn("1. a\\\\nb\n", shown(text=r"a\nb"))

    def test_command_manual_differs_from_label(self):
        manual = contract_text(brief(replace(LOOK, check="look")), COVERS_BOTH)
        missing = contract_text(brief(replace(LOOK, check="look", manual=False)),
                                plan({"unit": argv("test_add")}))
        for command, label in ((["manual"], manual),
                               (["NOT", "COVERED", "by", "the", "plan"], missing)):
            with self.subTest(command=command):
                text = contract_text(brief(replace(LOOK, check="look", manual=False)),
                                     plan({"contract-1": command}))
                self.assertNotEqual(label, text)
                self.assertNotIn("   check: ", text)
                self.assertIn("   command: " + " ".join(command), text)


if __name__ == "__main__":
    unittest.main()
