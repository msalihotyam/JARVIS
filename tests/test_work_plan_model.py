"""AC7PLANMODEL1: the plan/clarify model call, driven by a fake process runner only."""

import hashlib
import inspect
import json
import os
import re
import tempfile
import unittest
from dataclasses import fields
from functools import partial
from pathlib import Path
from unittest import mock

from jarvis import clarify, work_controls, work_live_ports, work_plan, work_plan_model, work_planner
from jarvis.connectors.claude_code import PROHIBITED_BILLING_ENV_VARS
from jarvis.intent import CLARIFY_SYSTEM_PROMPT
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice, Refusal
from tests import test_work_planner as planner_tests

NOW = 1_800_000_000
CONTEXT = {"brief": {"goal": "tarif saklamak"}, "project_root": "C:/x", "attempt": 1, "refusals": []}


def reply(result, **changes):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": result, **changes})


class FakeRunner:
    """Scripted child; records every start and never starts a process."""

    def __init__(self, output="", codes=(0,), error=None):
        self.text, self.codes, self.error = output, list(codes), error
        self.starts, self.killed = [], []

    def start(self, argv, cwd, env, stdin, verify_cwd):
        verify_cwd()
        self.starts.append({"argv": argv, "cwd": cwd, "env": env, "stdin": stdin,
                            "listing": os.listdir(cwd), "verify": verify_cwd})
        if self.error:
            raise self.error
        return "child"

    def poll(self, handle):
        code = self.codes.pop(0) if len(self.codes) > 1 else self.codes[0]
        if isinstance(code, BaseException):
            raise code
        return code

    def kill(self, handle):
        self.killed.append(handle)

    def output(self, handle):
        return self.text


class AnswerRunner(FakeRunner):
    """One written answer per start, in the envelope the CLI prints; the last one stays."""

    def __init__(self, *answers, **changes):
        super().__init__(**changes)
        self.answers = list(answers)

    def start(self, argv, cwd, env, stdin, verify_cwd):
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        self.text = reply(answer, duration_ms=812, num_turns=1, session_id="s-1", total_cost_usd=0.01)
        return super().start(argv, cwd, env, stdin, verify_cwd)

    def sent(self):
        return [json.loads(start["stdin"].rpartition("\n")[2])["context"] for start in self.starts]


class ModelCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.command = str(Path(tmp.name) / "claude.exe")
        self.ticks = 0

    def tick(self):
        self.ticks += 1
        return float(self.ticks)

    def options(self, runner, **changes):
        return {"runner": runner, "command": self.command, "environ": {}, "timeout_s": 5,
                "clock": self.tick, "sleep": lambda s: None, **changes}

    def ask(self, runner, context=CONTEXT, **changes):
        return work_plan_model.plan_model(context, **self.options(runner, now=lambda: NOW + 0.9, **changes))

    def propose(self, runner, kind="questions", context=None, **changes):
        return work_plan_model.propose(kind, context or {"text": "bir uygulama", "empty": ["users"]},
                                       **self.options(runner, **changes))

    def assertCode(self, result, code):
        self.assertIs(type(result), Refusal)
        self.assertEqual(result.code, code)


class RefusalTests(ModelCase):
    def test_api_key_environment_is_refused(self):
        for name in PROHIBITED_BILLING_ENV_VARS:
            for spelling, value in ((name, "sk-not-real"), (name.lower(), "x"), (name, "")):
                with self.subTest(name=spelling, value=value):
                    runner = FakeRunner(reply("{}"))
                    result = self.ask(runner, environ={spelling: value})
                    self.assertCode(result, "billing_env_present")
                    self.assertNotIn("sk-not-real", repr(result))
                    self.assertCode(self.propose(runner, environ={spelling: value}), "billing_env_present")
                    self.assertEqual(runner.starts, [])

    def test_the_process_environment_is_checked_by_default(self):
        runner = FakeRunner(reply("{}"))
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-not-real"}):
            self.assertCode(self.ask(runner, environ=None), "billing_env_present")
        self.assertEqual(runner.starts, [])

    def test_write_tools_are_never_offered(self):
        runner = FakeRunner(reply("{}"))
        self.ask(runner)
        self.propose(runner)
        self.assertEqual(len(runner.starts), 3)  # the clarify answer "{}" is asked for once more
        for start in runner.starts:
            argv = start["argv"]
            self.assertEqual(argv.count("--tools"), 1)
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            denied = argv[argv.index("--disallowedTools") + 1].split(",")
            self.assertEqual(sorted(denied), ["Bash", "Edit", "Glob", "Grep", "NotebookEdit", "Read", "Task",
                                              "WebFetch", "WebSearch", "Write"])
            self.assertEqual(argv.count("--output-format"), 1)
            self.assertEqual(argv[argv.index("--output-format") + 1], "json")
            self.assertEqual(json.loads(argv[argv.index("--mcp-config") + 1]), {"mcpServers": {}})
            for flag in ("-p", "--safe-mode", "--strict-mcp-config", "--disable-slash-commands", "--no-chrome",
                         "--no-session-persistence"):
                self.assertIn(flag, argv)
            self.assertEqual(argv[argv.index("--max-turns") + 1], "1")
            self.assertGreater(float(argv[argv.index("--max-budget-usd") + 1]), 0)
            joined = " ".join(argv)
            for flag in ("--allowedTools", "--add-dir", "--permission-mode", "dangerously", "--resume", "--continue"):
                self.assertNotIn(flag, joined)

    def test_non_json_answer_is_refused(self):
        fenced = "```json\n{}\n```"
        for text in ("", "Here is the plan", fenced, "{} trailing", "[]", "null", '"x"', "[" * 200_000):
            with self.subTest(text=text[:20]):
                self.assertCode(self.ask(FakeRunner(reply(text))), "non_json_answer")
                self.assertCode(self.propose(FakeRunner(reply(text))), "non_json_answer")

    def test_timeout_is_a_typed_failure(self):
        # the child would finish on its own later, so a lost deadline fails here instead of hanging
        runner = FakeRunner(reply("{}"), codes=[None] * 50 + [0])
        self.assertCode(self.ask(runner), "model_timeout")
        self.assertEqual(runner.killed, ["child"])
        self.assertEqual(len(runner.starts), 1)
        self.assertFalse(os.path.exists(runner.starts[0]["cwd"]))

    def test_unusable_timeout_never_starts_a_child(self):
        for value in (0, -1, float("nan"), float("inf"), True, "5", None):
            with self.subTest(value=value):
                runner = FakeRunner(reply("{}"))
                self.assertCode(self.ask(runner, timeout_s=value), "bad_timeout")
                self.assertEqual(runner.starts, [])

    def test_timeout_is_bounded_before_the_child_starts(self):
        limit = work_plan_model.MAX_TIMEOUT_S
        for value in (10 ** 400, limit + 1, int(limit) + 1):
            for ask in (self.ask, self.propose):
                with self.subTest(value=str(value)[:9], ask=ask.__name__):
                    runner = FakeRunner(reply('{"questions": []}'))
                    self.assertCode(ask(runner, timeout_s=value), "bad_timeout")
                    self.assertEqual(runner.starts, [])
        runner = FakeRunner(reply("{}"))
        self.assertEqual(self.ask(runner, timeout_s=limit), "{}")  # the bound itself is allowed

    def test_propose_refuses_duplicate_keys(self):
        good = '{"slot": "goal", "text": "Amaç?"}'
        context = {"text": "bir uygulama", "empty": ["goal", "users"]}
        self.assertIsNot(type(self.propose(FakeRunner(reply('{"questions": [%s]}' % good)), context=context)), Refusal)
        for text in ('{"questions": [], "questions": [%s]}' % good,
                     '{"questions": [{"slot": "users", "slot": "goal", "text": "Amaç?"}]}',
                     '{"questions": [{"slot": "goal", "text": "a", "te\\u0078t": "Amaç?"}]}'):
            with self.subTest(text=text):
                self.assertCode(self.propose(FakeRunner(reply(text)), context=context), "duplicate_key")

    def test_command_must_be_an_absolute_path(self):
        for value in ("claude", "bin/claude.exe", "", None, Path(self.command)):
            with self.subTest(value=value):
                runner = FakeRunner(reply("{}"))
                self.assertCode(self.ask(runner, command=value), "command_not_absolute")
                self.assertEqual(runner.starts, [])

    def test_context_must_be_a_plain_json_object(self):
        class Sub(dict):
            pass

        loop = {}
        loop["self"] = loop
        deep = {}
        for _ in range(200_000):
            deep = {"a": deep}
        for value in (None, [], "x", Sub(a=1), {"a": object()}, {"a": float("nan")}, loop, deep):
            with self.subTest(value=type(value).__name__):
                runner = FakeRunner(reply("{}"))
                self.assertCode(self.ask(runner, value), "bad_context")
                self.assertEqual(runner.starts, [])

    def test_neg_questions_without_a_list_of_empty_slots_never_start_a_child(self):
        for context in ({"text": "x"}, *({"text": "x", "empty": value}
                                         for value in (None, "users", {"users": 1}, 1, True))):
            with self.subTest(context=context):
                runner = FakeRunner(reply(GOOD["questions"]))
                self.assertCode(self.propose(runner, context=context), "bad_context")
                self.assertEqual(runner.starts, [])
        self.assertEqual(self.propose(FakeRunner(reply(GOOD["answers"])), "answers", {"text": "x"}),
                         {"outgoing_or_money": False})  # the other kinds ask for no slot

    def test_unknown_clarify_kind_never_starts_a_child(self):
        for kind in ("plan", "", None, ["questions"]):
            with self.subTest(kind=kind):
                runner = FakeRunner(reply('{"questions": []}'))
                self.assertCode(self.propose(runner, kind), "unknown_kind")
                self.assertEqual(runner.starts, [])

    def test_oversized_output_is_refused_before_parsing(self):
        runner = FakeRunner(reply("{}") + " " * work_plan_model.MAX_OUTPUT_CHARS)
        with mock.patch.object(work_plan_model.ClaudeCodeConnector, "_parse_payload",
                               side_effect=AssertionError("parsed")):
            self.assertCode(self.ask(runner), "oversized")

    def test_only_a_successful_call_counts(self):
        good = reply("{}")
        cases = {
            "exit code": (good, 1), "error flag": (reply("{}", is_error=True), 0),
            "error flag not a bool": (reply("{}", is_error=0), 0),
            "subtype": (reply("{}", subtype="error_max_turns"), 0),
            "result not text": (reply({}), 0), "no payload": ("not json", 0), "empty": ("", 0),
        }
        for name, (output, code) in cases.items():
            with self.subTest(name):
                self.assertCode(self.ask(FakeRunner(output, codes=[code])), "model_failed")

    def test_runner_errors_are_typed_and_never_quoted(self):
        for runner in (FakeRunner(error=OSError("secret detail")), FakeRunner(codes=[OSError("secret detail")])):
            result = self.ask(runner)
            self.assertEqual(result, Refusal("call_failed", "OSError"))
            self.assertFalse(os.path.exists(runner.starts[0]["cwd"]))
        self.assertEqual(runner.killed, ["child"])  # a failing poll never leaves the child running

    def test_an_interrupt_kills_the_child_and_still_propagates(self):
        runner = FakeRunner(codes=[KeyboardInterrupt()])
        with self.assertRaises(KeyboardInterrupt):
            self.ask(runner)
        self.assertEqual(runner.killed, ["child"])
        self.assertFalse(os.path.exists(runner.starts[0]["cwd"]))

    def test_wrong_proposal_shape_is_refused(self):
        for kind, text in (("questions", '{"values": {}}'), ("questions", '{"questions": {}}'),
                           ("answers", '{"questions": []}'), ("correction", '{"values": {}, "x": 1}')):
            with self.subTest(kind=kind, text=text):
                self.assertCode(self.propose(FakeRunner(reply(text)), kind), "bad_proposal")


SECRET = "kiraz-reçeli"
QUESTION = {"slot": "users", "text": "Kim kullanacak?"}
GOOD = {"questions": json.dumps({"questions": [QUESTION]}),
        "answers": '{"values": {"outgoing_or_money": false}}', "correction": '{"values": {"users": "ben"}}'}


def values(**changes):
    return json.dumps({"values": changes}, ensure_ascii=False)


#: (kind, answer) -> the code of the refusal, the word of the repeat
WRONG = (
    ("answers", f"Tabii! {SECRET}", "non_json_answer", "not_a_json_object"),
    ("questions", f'["{SECRET}"]', "non_json_answer", "not_a_json_object"),
    ("answers", f'{{"values": {{"users": "{SECRET}", "users": "x"}}}}', "duplicate_key", "wrong_shape"),
    ("answers", f'{{"users": "{SECRET}"}}', "bad_proposal", "wrong_shape"),
    ("correction", f'{{"values": {{}}, "{SECRET}": 1}}', "bad_proposal", "wrong_shape"),
    ("questions", json.dumps({"questions": [SECRET]}), "bad_proposal", "wrong_shape"),
    ("questions", json.dumps({"questions": [{"slot": SECRET, "text": "?"}]}), "bad_proposal", "wrong_shape"),
    ("answers", values(outgoing_or_money="Hayır", users=SECRET), "bad_value", "wrong_value"),
    ("answers", values(acceptance_examples=SECRET), "bad_value", "wrong_value"),
    ("answers", values(**{SECRET: "x"}), "bad_value", "wrong_value"),
    ("correction", values(users=[SECRET]), "bad_value", "wrong_value"),
)


class RepeatTests(ModelCase):
    """CLARIFYSHAPE1: an answer clarify.py would refuse is asked for once more, nothing else is."""

    def test_neg_a_second_wrong_shape_is_the_refusal_of_today(self):
        for kind, text, code, _ in WRONG:
            # another failure comes first: the refusal is that of the second answer
            first = "{}" if code == "non_json_answer" else "no"
            with self.subTest(kind=kind, text=text):
                self.assertCode(self.propose(AnswerRunner(first), kind),
                                "bad_proposal" if first == "{}" else "non_json_answer")
                runner = AnswerRunner(first, text, GOOD[kind])
                self.assertEqual(self.propose(runner, kind), Refusal(code, "plan model call refused"))
                self.assertEqual(len(runner.starts), 2)  # the good third answer is never asked for

    def test_neg_no_repeat_after_a_timeout_or_a_billing_refusal(self):
        bad = "no"
        cases = {
            "timeout": (AnswerRunner(bad, codes=[None]), {}, "model_timeout", 1),
            "billing": (AnswerRunner(bad), {"environ": {"ANTHROPIC_API_KEY": "x"}}, "billing_env_present", 0),
            "missing program": (AnswerRunner(bad, error=FileNotFoundError("x")), {}, "call_failed", 1),
            # a ValueError is the class a wrong value has too: the runner's own is no wrong answer
            "runner ValueError": (AnswerRunner(bad, error=ValueError("x")), {}, "call_failed", 1),
            "exit code": (AnswerRunner(bad, codes=[1]), {}, "model_failed", 1),
            "oversized": (AnswerRunner("x" * (work_plan_model.MAX_OUTPUT_CHARS + 1)), {}, "oversized", 1),
        }
        for name, (runner, changes, code, starts) in cases.items():
            with self.subTest(name):
                self.assertCode(self.propose(runner, "answers", **changes), code)
                self.assertEqual(len(runner.starts), starts)

    def test_neg_the_repeat_carries_no_user_text_in_its_reason(self):
        for kind, text, _, word in WRONG:
            with self.subTest(kind=kind, text=text):
                runner = AnswerRunner(text)
                result = self.propose(runner, kind)
                self.assertNotIn(SECRET, repr(result))
                first, second = runner.sent()
                self.assertNotIn("clarify_retry", first)
                self.assertEqual(second, {**first, "clarify_retry": word})
                self.assertNotIn(SECRET, runner.starts[1]["stdin"])
                self.assertEqual(runner.starts[0]["argv"], runner.starts[1]["argv"])

    def test_the_prompt_names_every_word_of_the_repeat(self):
        self.assertEqual({word for *_, word in WRONG}, set(work_plan_model.REPEAT_WORDS.values()))
        for word in ("context.clarify_retry", *work_plan_model.REPEAT_WORDS.values()):
            self.assertIn(word, CLARIFY_SYSTEM_PROMPT)

    def test_a_wrong_first_answer_and_a_right_second_one_fill_the_brief(self):
        for kind, text, *_ in WRONG:
            with self.subTest(kind=kind, text=text):
                runner = AnswerRunner(text, GOOD[kind])
                result = self.propose(runner, kind)
                self.assertEqual(result, next(iter(json.loads(GOOD[kind]).values())))
                self.assertEqual(len(runner.starts), 2)
                if kind != "questions":
                    clarify.fill_brief(clarify.ProjectBrief(), result)

    def asked_again(self, kind, text, code, word, context=None):
        """The wrong ``text`` is asked for once more, with ``word``; twice wrong is ``code``."""
        runner = AnswerRunner(text, GOOD[kind])
        self.assertEqual(self.propose(runner, kind, context), next(iter(json.loads(GOOD[kind]).values())))
        self.assertEqual([sent.get("clarify_retry") for sent in runner.sent()], [None, word])
        runner = AnswerRunner(text)
        self.assertEqual(self.propose(runner, kind, context), Refusal(code, "plan model call refused"))
        self.assertEqual(len(runner.starts), 2)

    def test_neg_two_questions_for_one_slot_are_asked_again_once(self):
        for second in (QUESTION, {**QUESTION, "text": "Kaç kişi?"}):
            with self.subTest(second=second):
                self.asked_again("questions", json.dumps({"questions": [QUESTION, second]}),
                                 "bad_proposal", "wrong_shape")

    def test_neg_a_question_for_a_slot_that_is_not_empty_is_asked_again_once(self):
        text = json.dumps({"questions": [QUESTION, {"slot": "goal", "text": "Amaç?"}]})
        self.asked_again("questions", text, "bad_proposal", "wrong_shape")
        taken = self.propose(AnswerRunner(text), context={"text": "x", "empty": ["goal", "users"]})
        self.assertEqual([item["slot"] for item in taken], ["users", "goal"])

    def test_neg_a_lone_surrogate_is_refused(self):
        example = {"text": "x", "check": "\ud83d", "manual": False}
        for kind, data in (("answers", {"values": {"users": "a\ud800"}}),
                           ("correction", {"values": {"users": "\udc00\ud800"}}),  # the halves in the wrong order
                           ("answers", {"values": {"definition_of_done": "x", "acceptance_examples": [example]}}),
                           ("questions", {"questions": [{"slot": "users", "text": "Kim\udfff?"}]})):
            for escaped in (True, False):
                with self.subTest(kind=kind, data=ascii(data), escaped=escaped):
                    self.asked_again(kind, json.dumps(data, ensure_ascii=escaped), "bad_value", "wrong_value")
        whole = self.propose(AnswerRunner('{"values": {"users": "\\ud83d\\ude00"}}'), "answers")
        self.assertEqual(whole, {"users": "\U0001f600"})  # a whole pair is one character

    def test_neg_both_calls_share_one_deadline_from_before_the_start(self):
        # the start itself takes the time: 3 s of 5 for the first one, then 2 s are left for the second
        result, runner, end = self.timed(3, [0, None], second_s=1)
        self.assertCode(result, "model_timeout")
        self.assertEqual((len(runner.starts), end), (2, 5.0))
        # one call alone: the time of its start counts too
        result, runner, end = self.timed(3, [None])
        self.assertCode(result, "model_timeout")
        self.assertEqual((len(runner.starts), end), (1, 5.0))

    def timed(self, first_s, codes, second_s=0):
        """Two asks with a limit of 5 s; the first start takes ``first_s``. -> result, runner, end."""
        now = [0.0]
        runner = AnswerRunner("no", GOOD["answers"], codes=codes)
        start = runner.start

        def slow(*args):
            now[0] += first_s if not runner.starts else second_s
            return start(*args)

        runner.start = slow
        result = self.propose(runner, "answers", clock=lambda: now[0],
                              sleep=lambda s: now.__setitem__(0, now[0] + 0.5))
        return result, runner, now[0]

    def test_neg_no_repeat_when_the_time_is_used_up(self):
        result, runner, _ = self.timed(5, [0])
        self.assertCode(result, "non_json_answer")
        self.assertEqual(len(runner.starts), 1)

    def test_neg_an_answer_after_the_deadline_is_refused(self):
        # 5.5 s of 5: the child ended with a right answer before the first poll, but too late
        for name, call, text in (("plan", self.ask, "{}"), ("proposal", self.propose, GOOD["questions"])):
            for code in (0, 1):
                with self.subTest(name, code=code):
                    now = [0.0]
                    runner = AnswerRunner(text, codes=[None, code])
                    result = call(runner, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + 5.5))
                    self.assertEqual(result, Refusal("model_timeout", "plan model call refused"))
                    self.assertEqual((len(runner.starts), runner.killed), (1, []))  # no repeat; nothing left to end
                    self.assertFalse(os.path.exists(runner.starts[0]["cwd"]))

    def test_neg_a_second_answer_after_the_shared_deadline_is_refused(self):
        result, runner, end = self.timed(3, [0], second_s=2.5)
        self.assertCode(result, "model_timeout")
        self.assertEqual((len(runner.starts), end), (2, 5.5))

    def test_an_answer_up_to_the_deadline_is_taken(self):
        for second_s in (1.5, 2):
            with self.subTest(second_s=second_s):
                result, runner, end = self.timed(3, [0], second_s=second_s)
                self.assertEqual(result, {"outgoing_or_money": False})
                self.assertEqual((len(runner.starts), end), (2, 3 + second_s))

    def test_neg_both_calls_stay_inside_one_time_limit(self):
        result, runner, end = self.timed(3, [0, None])
        self.assertCode(result, "model_timeout")
        self.assertEqual((len(runner.starts), runner.killed, end), (2, ["child"], 5.0))


class CallTests(ModelCase):
    def test_child_runs_in_an_empty_private_directory(self):
        runner = FakeRunner(reply("{}"))
        self.ask(runner, environ={"PATH": "x", "OTHER_API_KEY": "sk-not-real"})
        start = runner.starts[0]
        self.assertEqual(start["listing"], [])
        self.assertTrue(os.path.basename(start["cwd"]).startswith(work_plan_model.RUN_DIR_PREFIX))
        self.assertFalse(os.path.exists(start["cwd"]))
        with self.assertRaises(work_plan_model.WorkerRefused):  # the recheck looks at the real directory
            start["verify"]()
        self.assertNotIn("sk-not-real", json.dumps(start["env"]))

    def test_context_goes_on_stdin_with_the_time_and_without_credentials(self):
        runner = FakeRunner(reply("{}"))
        secret = "sk-ant-api03-" + "A1b2C3d4" * 6
        self.ask(runner, {**CONTEXT, "note": f"key {secret}"})
        start = runner.starts[0]
        prompt, _, payload = start["stdin"].rpartition("\n")
        self.assertEqual(prompt, work_plan_model.PLAN_PROMPT)
        payload = json.loads(payload)
        self.assertEqual(payload["now_epoch"], NOW)
        self.assertEqual(payload["context"]["brief"], CONTEXT["brief"])
        self.assertNotIn(secret, start["stdin"])
        self.assertNotIn("tarif", " ".join(start["argv"]))

    def test_prompt_names_every_plan_field(self):
        for cls in (Plan, PlanSlice, PlanCheck, PlanBudget):
            for field in fields(cls):
                with self.subTest(cls=cls.__name__, field=field.name):
                    self.assertRegex(work_plan_model.PLAN_PROMPT, rf'(- {field.name}:|"{field.name}":)')

    def test_valid_proposal_is_returned_as_plain_data(self):
        question = {"slot": "users", "text": "Kim kullanacak?"}
        for kind, text, want in (("questions", json.dumps({"questions": [question]}), [question]),
                                 ("answers", '{"values": {"users": "ben"}}', {"users": "ben"}),
                                 ("correction", '{"values": {}}', {})):
            with self.subTest(kind=kind):
                runner = FakeRunner(reply(text))
                self.assertEqual(self.propose(runner, kind), want)
                self.assertEqual(len(runner.starts), 1)
                payload = json.loads(runner.starts[0]["stdin"].rpartition("\n")[2])
                self.assertEqual(payload, {"context": {
                    "clarify_kind": kind, "clarify": {"text": "bir uygulama", "empty": ["users"]}}})

    def test_a_refused_proposal_cannot_pass_as_plain_data(self):
        result = self.propose(FakeRunner(reply("no")))
        with self.assertRaises(TypeError):  # what Core's clarify seam does with it
            json.dumps(result)


class PlannerSeamTests(ModelCase):
    """The real ``plan_project`` around the model call."""

    _p = planner_tests.PlannerTests
    plan, brief = _p.plan, _p.brief

    def setUp(self):
        super().setUp()
        self._p.setUp(self)
        self.ticks = 0

    def run_planner(self, runner):
        model = partial(work_plan_model.plan_model, **self.options(runner, now=lambda: NOW))
        brief = self.brief()
        root, facts = work_planner.brief_facts(brief, large_forced=False)
        return work_planner.plan_project(brief, root, facts, model)

    def test_valid_answer_reaches_the_planner(self):
        runner = FakeRunner(reply(self.plan()))
        planned = self.run_planner(runner)
        self.assertIs(type(planned), work_planner.Planned)
        self.assertEqual(planned.plan_hash, Plan.from_json(self.plan()).plan_hash)
        self.assertEqual(len(runner.starts), 1)
        sent = json.loads(runner.starts[0]["stdin"].rpartition("\n")[2])
        self.assertEqual(sent["context"]["project_root"], self.root)

    def test_a_refusal_never_becomes_a_plan(self):
        runner = FakeRunner(reply("no"))
        failed = self.run_planner(runner)
        self.assertIs(type(failed), work_planner.PlanFailed)
        self.assertEqual([r.code for r in failed.refusals], ["model_error"])
        self.assertEqual(len(runner.starts), work_planner.MAX_REASKS + 1)

    def test_duplicate_fields_still_reach_the_strict_parser(self):
        text = '{"goal": "x", ' + self.plan()[1:]
        self.assertEqual(self.ask(FakeRunner(reply(text))), text)
        failed = self.run_planner(FakeRunner(reply(text)))
        self.assertIs(type(failed), work_planner.PlanFailed)
        self.assertEqual([r.code for r in failed.refusals], ["schema"])


class PlanSizeTests(ModelCase):
    """PLANSIZE1: the first real plan, one module and one test file, came out large by the words of the prompt."""

    run_planner = PlannerSeamTests.run_planner

    def setUp(self):
        super().setUp()
        self.root = str(Path(self.command).parent / "kelime-sayaci")

    def brief(self):
        return clarify.fill_brief(clarify.ProjectBrief(), {
            **planner_tests.REST, "goal": "metindeki kelimeleri sayan program", "users": "ben",
            "platform": "Windows", "target_location": self.root,
            "acceptance_examples": [{"text": "Elma, elma! icin elma 2 olur", "check": "test_elma"},
                                    {"text": "bos metin bos sozluk verir", "check": "test_bos"}]})

    def answer(self, **changes):
        """What an honest model writes by the prompt; one compact JSON object without a fence, as the CLI gives it."""
        files = ["kelime_say.py", "tests/test_kelime_say.py"]
        ids = ["contract-1", "contract-2"]
        return json.dumps({
            "goal": "Metindeki kelimeleri sayan bir modul.", "project_root": self.root,
            "slices": [{"slice_id": "kelime-say", "goal": "Modul ve testi", "targets": files, "check_ids": ids}],
            "targets": files, "connector_classes": [], "operation_classes": [],
            "checks": [{"check_id": name, "argv": ["python", "-m", "unittest", "tests.test_kelime_say"],
                        "timeout_seconds": 60, "output_cap_bytes": 65536, "fixture_hashes": []} for name in ids],
            "budgets": {"worker_sessions": 6, "revisions_per_slice": 2, "failed_slices": 0,
                        "wall_clock_seconds": 7200, "model_calls": 6},
            "child_count": 1, "expires_at": NOW + 86400, "new_dependencies": [], **changes},
            ensure_ascii=False, separators=(",", ":"))

    def test_neg_a_plan_that_declares_a_class_is_still_large(self):
        for changes in ({"connector_classes": ["local"]}, {"operation_classes": ["stage_write"]},
                        {"operation_classes": ["check"]},
                        {"connector_classes": ["local"], "operation_classes": ["stage_write", "check"]}):
            with self.subTest(changes=changes):
                planned = self.run_planner(AnswerRunner(self.answer(**changes)))
                self.assertEqual((planned.size, planned.reasons), ("large", ("declared action classes",)))

    def test_neg_a_plan_that_names_network_or_install_is_refused_or_large(self):
        for field, word in (("connector_classes", "network"), ("operation_classes", "install"),
                            ("operation_classes", "program"), ("operation_classes", "elsewhere"),
                            ("operation_classes", "Check"), ("connector_classes", " local")):
            with self.subTest(field=field, word=word):
                text = self.answer(**{field: [word]})
                failed = self.run_planner(AnswerRunner(text))
                self.assertIs(type(failed), work_planner.PlanFailed)
                self.assertIn("unknown_class", [r.code for r in failed.refusals])
                _, facts = work_planner.brief_facts(self.brief(), large_forced=False)
                self.assertEqual(work_plan.classify(facts, Plan.from_json(text))[0], "large")

    def test_neg_the_guard_file_is_unchanged(self):
        self.assertEqual((work_plan.CONNECTOR_CLASSES, work_plan.OPERATION_CLASSES),
                         (("local",), ("stage_write", "check")))
        for guard, digest in ((work_plan.classify, "2de2f68dd060b3a7ffc29401ddd71468b20464e3713091c91c589a7b5352390f"),
                              (work_plan.validate, "4b471f227d386c42511682640bbbafaf4ff84c0bf7c27e21df5af48d7a7136fb")):
            with self.subTest(guard=guard.__name__):
                self.assertEqual(hashlib.sha256(inspect.getsource(guard).encode()).hexdigest(), digest)

    def test_the_prompt_says_that_writing_targets_and_running_checks_are_not_listed(self):
        text = " ".join(work_plan_model.PLAN_PROMPT.split())
        for words in ("only what the plan needs BEYOND writing its own listed targets inside project_root and "
                      "running its own listed checks",
                      "they are not listed, so an ordinary plan has two empty lists",
                      "A plan that needs more must say so here, in one short word for each need",
                      "Never leave such a need out to get a smaller size",
                      "never keep the need and stop naming it"):
            with self.subTest(words=words):
                self.assertIn(words, text)
        for name in (*work_plan.CONNECTOR_CLASSES, *work_plan.OPERATION_CLASSES):
            self.assertNotIn(f'"{name}"', text)  # nothing to copy into the two lists

    def test_the_prompt_gives_a_safe_number_for_each_budget(self):
        text = " ".join(work_plan_model.PLAN_PROMPT.split())
        for words in ("Every check is used by a slice.", "each through its own check_id",
                      "60 to 600", "at least 65536",
                      "Every budget except revisions_per_slice and failed_slices is at least 1",
                      "2 x (1 + revisions_per_slice) worker_sessions for each slice, 6 for one slice with 2 revisions",
                      "at least worker_sessions", "7200 is safe for a small project"):
            with self.subTest(words=words):
                self.assertIn(words, text)

    def test_the_prompt_asks_a_small_project_for_two_revisions(self):
        text = " ".join(work_plan_model.PLAN_PROMPT.split())
        found = re.search(r"A small project uses revisions_per_slice (\d+): with one slice (\d+) worker_sessions and "
                          r"(\d+) model_calls, with more slices (\d+) worker_sessions and (\d+) model_calls\.", text)
        self.assertIsNotNone(found)
        revisions, *numbers = map(int, found.groups())
        self.assertEqual((revisions, numbers), (2, [6, 6, 10, 10]))
        one = json.loads(self.answer())
        most = work_plan.MAX_CHILDREN_BY_SIZE["small"]
        for count in range(1, most + 1):
            sessions, calls = numbers[:2] if count == 1 else numbers[2:]
            with self.subTest(slices=count):
                slices = [{**one["slices"][0], "slice_id": f"s{n}"} for n in range(count)]
                budgets = {**one["budgets"], "revisions_per_slice": revisions,
                           "worker_sessions": sessions, "model_calls": calls}
                plan = Plan.from_json(self.answer(slices=slices, child_count=count, budgets=budgets))
                self.assertEqual([], list(work_plan.validate(plan, self.root, jarvis_repo=False, size="small")))
                work_live_ports._plan(plan, self.root, "small")
                self.assertGreaterEqual(min(sessions, calls), 2 * count)

    def test_the_prompt_asks_for_few_slices_because_retries_share_the_sessions(self):
        text = " ".join(work_plan_model.PLAN_PROMPT.split())
        found = re.search(r"Make as few slices as the goal allows: every retry of a refused slice takes (\d+) more of the "
                          r"same worker_sessions\. A small project has (\d+) worker_sessions: (\d+) slice with "
                          r"(\d+) retries needs (\d+), (\d+) such slices would need (\d+), and (\d+) slices use all "
                          r"(\d+) without one retry\.", text)
        self.assertIsNotNone(found)
        pair, limit, one, retries, needs_one, two, needs_two, most, use_all = map(int, found.groups())
        small = work_controls.budget_for("small", model_calls=0)
        self.assertEqual((pair, limit, most), (work_plan.SESSIONS_PER_SLICE, small.sessions,
                                               work_plan.MAX_CHILDREN_BY_SIZE["small"]))
        self.assertEqual((one, retries, two), (1, 2, 2))
        self.assertEqual((needs_one, needs_two, use_all), (pair * 3, two * pair * 3, most * pair))
        self.assertLessEqual(needs_one, limit)
        self.assertGreater(needs_two, limit)
        self.assertEqual(use_all, limit)

    def test_a_plan_in_the_words_of_the_prompt_for_one_module_and_one_test_is_small(self):
        runner = AnswerRunner(self.answer())
        planned = self.run_planner(runner)
        self.assertIs(type(planned), work_planner.Planned)
        self.assertEqual((planned.size, planned.attempts, len(runner.starts)), ("small", 1, 1))
        work_live_ports._plan(planned.plan, self.root, planned.size)  # and the live run takes it


if __name__ == "__main__":
    unittest.main()
