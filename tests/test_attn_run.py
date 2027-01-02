"""E3RUN1: the attention engine with the real modules, a TEMP ledger and fake outputs. No clock, no network."""
import ast
import inspect
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import attn_events, attn_focus, attn_ledger, attn_plan, attn_run, attn_tg, attn_tiers
from jarvis import job_registry as jr
from jarvis.attn_run import Done, Facts, Outputs, Refusal, tick
from jarvis.telegram_client import Failed, Ok, Refused
from jarvis.work_ledger import RunState, WorkRun
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS
from tests.test_attn_events import MS, NOW, RESET, job, when, work_run

DAY = 86400
A = "data_loss_risk:disk1"
ROUTE = ["ring", "toast", "telegram"]
PLACES = {  # locked, notification state, idle ms, command age ms
    "active": (False, 5, 1000, None), "command": (False, 5, 10**7, 1000), "away": (True, 5, 10**7, 10**7),
    "meeting": (False, 3, 1000, 1000), "unknown": (None, None, None, None)}


def facts(jobs=(), runs=(), waiting=(), usage=10, reset=RESET, stale=False):
    return Facts(list(jobs), list(runs), waiting, usage, reset, stale)


def focus(place):
    locked, screen, idle, age = PLACES[place]
    return attn_focus.FocusCalls(lambda: idle, lambda: locked, lambda: screen, lambda: age)


def clean(text):
    return SimpleNamespace(flagged=False, text=text)


class World(unittest.TestCase):
    """One ledger file and outputs that write down each call; ``answer`` is what an output does."""
    MODE = "shadow"

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="E3RUN1-")
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "attention.jsonl")
        self.calls, self.notices, self.bodies = [], [], []
        self.answer = {"ring": True, "toast": True, "summary": True, "telegram": Ok({})}

    def _say(self, channel, seen, value):
        self.calls.append(channel)
        seen.append(value)
        answer = self.answer[channel]
        if isinstance(answer, BaseException):
            raise answer
        return answer(value) if callable(answer) else answer

    def outputs(self, **changes):
        def notice(channel):
            return lambda value: self._say(channel, self.notices, value)
        row = dict(ring=notice("ring"), toast=notice("toast"), summary=notice("summary"), chat_id=4242,
                   redact=clean, send=lambda method, body: self._say("telegram", self.bodies, dict(body)))
        return Outputs(**{**row, **changes})

    def tick(self, now=NOW, place="active", found=None, dora=lambda _: False, mode=None, **outputs):
        return tick(self.path, now, facts() if found is None else found, focus(place),
                    self.outputs(**outputs), dora, self.MODE if mode is None else mode)

    def urgent(self, key=A, at=NOW, tier="A"):
        self.assertIs(attn_ledger.raise_alert(self.path, key, tier, at), True)

    def ledger(self):
        return attn_ledger.load(self.path)

    def took(self, result):
        return [step.channel for step in result.steps]


class ShadowTest(World):
    def test_neg_shadow_calls_no_output(self):
        self.urgent()
        found = facts([job()], [work_run(RunState.NEEDS_INPUT)], usage=97)
        got = tick(self.path, NOW, found, focus("active"), self.outputs(), lambda _: False)
        self.assertEqual((got.mode, self.calls), ("shadow", []))
        self.assertEqual({step.state for step in got.steps}, {"shadow"})
        self.assertEqual({(step.alert_id.partition(":")[0], step.channel) for step in got.steps},
                         {(kind, channel) for kind in ("data_loss_risk", "run_decision", "quota_limit")
                          for channel in ROUTE} | {("job_done", "ring"), ("job_done", "summary")})
        self.assertEqual({step for step, _ in self.ledger()[A].steps}, set(ROUTE))
        self.assertEqual(self.tick().steps, ())

    def test_neg_unknown_mode_is_shadow(self):
        self.assertEqual(attn_run.MODES, ("shadow", "live"))
        for n, mode in enumerate(("LIVE", "live ", "SHADOW", "", None, 1, ["shadow"], ["live"], True, *HOSTILE_JSON)):
            with self.subTest(n=n):
                self.urgent(f"money:{n}", NOW + n)
                got = self.tick(NOW + n, mode=mode)
                self.assertEqual((got.mode, self.took(got), self.calls), ("shadow", ROUTE, []))

    def test_neg_shadow_reports_a_message_that_would_not_go(self):
        self.urgent()
        got = self.tick(redact=lambda text: SimpleNamespace(flagged=True, text=text))
        self.assertEqual(self.took(got), ["ring", "toast"])
        self.assertTrue(any(word.startswith("telegram:") for word in got.problems), got.problems)
        self.assertEqual(got.wake_at, NOW + attn_plan.RECHECK_S)


class LiveWorld(World):
    """The live mode, for the fake outputs only."""
    MODE = "live"

    def setUp(self):
        super().setUp()
        for module in (attn_run, attn_tg):
            patcher = mock.patch.object(module, "MODES", ("shadow", "live"))
            patcher.start()
            self.addCleanup(patcher.stop)


class LadderTest(LiveWorld):
    def test_neg_failed_output_does_not_count_as_seen(self):
        self.urgent()
        self.answer.update(ring=False, toast=OSError("private"), telegram=Refused(400))
        got = self.tick()
        self.assertEqual([step.state for step in got.steps], ["not_sent", "unknown", "not_sent"])
        self.assertEqual(self.ledger()[A].state, "open")
        self.assertEqual([step for step, _ in self.ledger()[A].steps], ["toast"])
        self.assertEqual(got.wake_at, NOW + attn_run.RETRY_S)
        self.assertEqual(self.tick(NOW + attn_run.RETRY_S - 1).steps, ())
        self.answer.update(ring=True, telegram=Ok({}))
        self.assertEqual(self.took(self.tick(NOW + attn_run.RETRY_S)), ["ring", "telegram"])

    def test_neg_failed_step_sets_the_next_wake(self):
        self.urgent("job_done:1", tier="C")
        self.answer["ring"] = False
        self.assertEqual(self.tick().wake_at, NOW + attn_run.RETRY_S)
        got = self.tick(NOW + 10)
        self.assertNotIn("ring", self.took(got))
        self.assertEqual(got.wake_at, NOW + attn_run.RETRY_S)

    def test_neg_output_answer_that_is_not_true_or_false_is_unknown(self):
        for n, answer in enumerate((None, 1, 0, "ok", [])):
            with self.subTest(n=n):
                self.urgent(f"money:{n}", NOW + n)
                self.answer["ring"] = answer
                got = self.tick(NOW + n)
                self.assertEqual(got.steps[0], Done(f"money:{n}", "ring", False, "unknown"))

    def test_neg_restart_does_not_repeat_a_sent_step(self):
        self.urgent()
        found = facts([job()], [work_run(RunState.NEEDS_INPUT)])
        self.tick(found=found)
        before = list(self.calls)
        for later in (0, 1, 299):  # nothing but the file is kept between two calls
            self.assertEqual(self.tick(NOW + later, found=found).steps, ())
        self.assertEqual(self.calls, before)

    def test_neg_unknown_telegram_result_waits_for_the_next_repeat(self):
        self.urgent()
        self.answer["telegram"] = Failed("timeout", None)
        self.assertEqual(self.tick().steps[-1].state, "unknown")
        self.assertEqual(self.tick(NOW + 299).steps, ())
        self.assertEqual(self.took(self.tick(NOW + 300)), ["telegram"])

    def test_neg_second_caller_during_a_step_repeats_nothing(self):
        self.urgent()
        inner = []

        def ring(_):
            inner.append(self.tick())
            return True
        self.answer["ring"] = ring
        got = self.tick()
        self.assertEqual(self.calls, ROUTE)
        self.assertEqual((self.took(got), got.problems), (ROUTE, ()))
        self.assertEqual(inner, [Refusal("busy")])

    def test_neg_pass_on_old_facts_does_not_ring_again(self):
        self.urgent()
        self.answer["ring"] = False
        real, inner = attn_plan.plan, []

        def plan(*args):  # the outer pass has read the ledger; now another one comes
            if not inner:
                inner.append(None)
                inner.append(self.tick(NOW))
            return real(*args)
        with mock.patch.object(attn_plan, "plan", side_effect=plan):
            self.tick(NOW + 1)
        self.assertEqual(self.calls.count("ring"), 1)
        self.assertEqual(inner[1], Refusal("busy"))

    def test_pass_on_another_ledger_is_not_busy(self):
        self.urgent()
        other = self.path + "2"
        inner = []

        def ring(_):
            inner.append(tick(other, NOW, facts(), focus("active"), self.outputs(), None, "live"))
            return True
        self.answer["ring"] = ring
        self.tick()
        self.assertEqual(inner[0].problems, ())

    def test_neg_sure_refusal_is_tried_three_times_then_given_up(self):
        for tier, key in (("A", A), ("B", "run_decision:r1:1")):
            for channel, answer in (("telegram", Refused(403)), ("ring", False), ("toast", False)):
                with self.subTest(tier=tier, channel=channel):
                    self.path += "x"
                    self.calls.clear()
                    self.answer.update(ring=True, toast=True, telegram=Ok({}))
                    self.answer[channel] = answer
                    self.urgent(key, tier=tier)
                    found = [self.tick(NOW + 300 * n) for n in range(13)]
                    self.assertEqual(self.calls.count(channel), attn_run.TRIES)
                    self.assertEqual([f"{channel}:given_up" in got.problems for got in found[:3]], [False, False, True])
                    self.assertEqual([got.wake_at for got in found[:2]], [NOW + 300, NOW + 600])
                    if tier == "B":
                        self.assertEqual({got.wake_at for got in found[2:]}, {None})
                    else:  # it is still open, so the gap stays in view
                        self.assertTrue(all(f"{channel}:given_up" in got.problems for got in found[2:]))

    def test_neg_step_that_went_starts_the_tries_again(self):
        self.urgent()
        for turn, answer in enumerate((Refused(403), Refused(403), Ok({}), Refused(403), Refused(403), Ok({}))):
            self.answer["telegram"] = answer
            self.assertNotIn("telegram:given_up", self.tick(NOW + 300 * turn).problems)
        self.assertEqual(self.calls.count("telegram"), 6)

    def test_neg_release_that_failed_is_done_in_the_next_pass(self):
        self.urgent()
        self.answer["ring"] = False
        locked = mock.patch.object(attn_ledger, "release_step", return_value=attn_ledger.Refused("locked"))
        with locked:
            self.assertEqual(self.tick().wake_at, NOW + attn_plan.RECHECK_S)
            got = self.tick(NOW + 60)
            self.assertEqual((got.steps, got.problems, got.wake_at), ((), ("ring:locked",), NOW + 120))
        self.assertIn(("ring", 1), self.ledger()[A].steps)
        self.assertEqual(self.tick(NOW + 120).steps, ())
        self.assertNotIn(("ring", 1), self.ledger()[A].steps)
        self.answer["ring"] = True
        self.assertEqual(self.took(self.tick(NOW + 301)), ["ring", "telegram"])

    def test_neg_last_try_with_a_failed_release_is_named_too(self):
        self.urgent("run_decision:r1:1", tier="B")
        self.answer["ring"] = False
        self.tick()
        self.tick(NOW + 300)
        with mock.patch.object(attn_ledger, "release_step", return_value=attn_ledger.Refused("locked")):
            self.assertEqual(self.tick(NOW + 600).problems, ("ring:locked",))
        self.assertEqual(self.tick(NOW + 660).problems, ("ring:given_up",))
        self.assertEqual((self.tick(NOW + 900).problems, self.calls.count("ring")), ((), 3))

    def test_neg_last_try_is_named_also_after_a_pass_that_could_not_read(self):
        self.urgent("run_decision:r1:1", tier="B")
        self.answer["ring"] = False
        self.tick()
        self.tick(NOW + 300)
        with mock.patch.object(attn_ledger, "release_step", return_value=attn_ledger.Refused("locked")):
            self.tick(NOW + 600)
        with mock.patch.object(attn_ledger, "load", return_value=attn_ledger.Refused("locked")):
            self.assertEqual(self.tick(NOW + 660), Refusal("ledger", "locked"))
        self.assertEqual(self.tick(NOW + 720).problems, ("ring:given_up",))
        self.assertEqual((self.tick(NOW + 900).problems, self.calls.count("ring")), ((), 3))

    def test_neg_meeting_that_begins_during_a_step_silences_the_rest(self):
        self.urgent()
        place = ["active"]
        calls = attn_focus.FocusCalls(*(lambda i=i: PLACES[place[0]][i] for i in (2, 0, 1, 3)))
        self.answer["ring"] = lambda _: place.__setitem__(0, "meeting") or True
        got = tick(self.path, NOW, facts(), calls, self.outputs(), None, "live")
        self.assertEqual([(step.channel, step.sound) for step in got.steps], [(name, False) for name in ROUTE])
        self.assertEqual([notice.sound for notice in self.notices], [False, False])
        self.assertIs(self.bodies[-1].get("disable_notification", False), True)

    def test_neg_claim_that_is_not_recorded_does_nothing(self):
        self.urgent()
        with mock.patch.object(attn_ledger, "claim_step", return_value=attn_ledger.Refused("locked")):
            got = self.tick()
        self.assertEqual((got.steps, self.calls), ((), []))
        self.assertEqual(got.problems, ("ring:locked", "toast:locked", "telegram:locked"))
        self.assertEqual(got.wake_at, NOW + attn_plan.RECHECK_S)

    def test_neg_release_that_fails_is_reported(self):
        self.urgent()
        self.answer["ring"] = False
        with mock.patch.object(attn_ledger, "release_step", return_value=attn_ledger.Refused("locked")):
            got = self.tick()
        self.assertEqual((got.steps[0].state, got.problems), ("not_sent", ("ring:locked",)))

    def test_neg_missing_output_does_not_stop_the_phone(self):
        self.urgent()
        got = self.tick(ring=None)
        self.assertEqual((self.took(got), got.problems), (["toast", "telegram"], ("ring:no_output",)))
        self.assertEqual({step for step, _ in self.ledger()[A].steps}, {"toast", "telegram"})

    def test_full_ladder_ring_toast_telegram_voice_then_seen(self):
        self.urgent()
        first = self.tick()
        self.assertEqual(first.steps, (Done(A, "ring", False, "sent"), Done(A, "toast", True, "sent"),
                                       Done(A, "telegram", True, "sent")))
        self.assertEqual(first.wake_at, NOW + 300)
        for turn in (1, 2, 3):
            got = self.tick(NOW + 300 * turn)
            self.assertEqual((self.took(got), got.wake_at), (["telegram"], NOW + 300 * (turn + 1)))
        steps = self.ledger()[A].steps
        self.assertEqual(sorted(n for step, n in steps if step == "telegram"), [1, 2, 3, 4])
        self.assertNotIn("voice", {step for step, _ in steps})  # Salih, 23 Dec: no voice step in the room
        self.assertIs(attn_ledger.mark_seen(self.path, A, NOW + 950), True)
        got = self.tick(NOW + 1200)
        self.assertEqual((got.steps, got.wake_at), ((), None))

    def test_neg_alert_seen_during_the_pass_gets_no_more_steps(self):
        self.urgent()
        self.answer["ring"] = lambda _: attn_ledger.mark_seen(self.path, A, NOW)
        got = self.tick()
        self.assertEqual((self.calls, got.problems), (["ring"], ()))

    def test_every_setup_gets_its_route(self):
        setups = {"Predator window": ("active", ROUTE), "Nitro window": ("command", ROUTE),
                  "phone (Telegram)": ("away", ["telegram"]), "service process": ("unknown", ROUTE)}
        for n, (name, (place, route)) in enumerate(setups.items()):
            with self.subTest(name):
                key = f"money:{n}"
                self.urgent(key, NOW + n)
                got = self.tick(NOW + n, place)
                self.assertEqual([step.channel for step in got.steps if step.alert_id == key], route)
                self.assertIs(attn_ledger.mark_seen(self.path, key, NOW + n), True)

    def test_wake_is_never_early(self):
        """A ledger time can hold a part of a second (another caller wrote it); the wake is a whole second."""
        def given_back(path):
            self.assertIs(attn_ledger.release_step(path, A, "telegram", 1, NOW + .25, NOW + .5), True)
        for name, after, wait in (("given back", given_back, attn_run.RETRY_S),
                                  ("sent", lambda path: None, attn_plan.TELEGRAM_EVERY_S)):
            with self.subTest(name):
                self.path = str(Path(self.path).with_name(f"{name}.jsonl"))
                self.urgent()
                for step in ROUTE:
                    self.assertIs(attn_ledger.claim_step(self.path, A, step, 1, NOW + .25), True)
                after(self.path)
                got = self.tick(NOW + 1)
                self.assertEqual((self.took(got), got.wake_at), ([], NOW + 1 + wait))
                self.assertEqual(self.took(self.tick(NOW + wait)), [])  # a part of a second too early
                self.assertEqual(self.took(self.tick(got.wake_at)), ["telegram"])


class AtOnceTest(LiveWorld):
    """Outputs.at_once: of more alerts than this that would begin on the phone in one pass, one urgent one is sent."""

    def raised(self, *keys, tier="A", at=NOW - 900):
        for n, key in enumerate(keys):
            self.urgent(key, at + n, tier)

    def steps(self):
        return {key: {name for name, _ in row.steps} for key, row in self.ledger().items()}

    def texts(self):
        return [body["text"] for body in self.bodies]

    def test_neg_of_four_only_the_newest_goes(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        for later in (0, 1, 60):
            self.assertEqual(self.tick(NOW + later, "away", at_once=3).problems, ())
        self.assertEqual(self.calls, ["summary"] * 3 + ["telegram"])
        self.assertEqual(self.steps(), {"money:a": {"summary"}, "money:b": {"summary"}, "money:c": {"summary"},
                                        "security_incident:d": {"telegram"}})
        for later in range(300, 1500, 300):  # its own repeats go on, the others never begin
            self.tick(NOW + later, "away", at_once=3)
        self.assertEqual(len(set(self.texts())), 1)
        self.assertEqual([key for key, names in self.steps().items() if "telegram" in names], ["security_incident:d"])

    def test_three_go_as_before(self):
        self.raised("money:a", "money:b", "security_incident:d")
        self.tick(place="away", at_once=3)
        self.assertEqual(self.calls, ["telegram"] * 3)

    def test_no_bound_is_as_before(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        self.tick(place="away")
        self.assertEqual(self.calls, ["telegram"] * 4)

    def test_neg_shadow_writes_down_the_ladder_without_the_bound(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        got = self.tick(place="away", mode="shadow", at_once=3)
        self.assertEqual((self.took(got), self.calls), (["telegram"] * 4, []))

    def test_neg_the_held_lines_are_written_before_the_send(self):
        """A pass that dies in the send leaves nothing that would go out in the next one."""
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        found = []

        def send(_):
            found.append(self.steps())
            raise KeyboardInterrupt
        self.answer["telegram"] = send
        with self.assertRaises(KeyboardInterrupt):
            self.tick(place="away", at_once=3)
        self.assertEqual([found[0][key] for key in ("money:a", "money:b", "money:c")], [{"summary"}] * 3)
        self.answer["telegram"] = Ok({})
        self.tick(NOW + 1, "away", at_once=3)
        self.assertEqual([self.steps()[key] for key in ("money:a", "money:b", "money:c")], [{"summary"}] * 3)

    def test_neg_a_second_pass_during_the_send_sends_nothing(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        inner = []

        def send(_):
            if not inner:
                inner.append(None)
                inner.append(self.tick(NOW, "away", at_once=3))
            return Ok({})
        self.answer["telegram"] = send
        self.tick(place="away", at_once=3)
        self.assertEqual((inner[1], self.calls), (Refusal("busy"), ["summary"] * 3 + ["telegram"]))

    def test_neg_a_held_urgent_one_still_rings_at_the_pc_and_never_goes_to_the_phone(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        self.tick(at_once=3)
        for later in (1, 400, 4000):
            self.tick(NOW + later, at_once=3)
            self.tick(NOW + later + 1, "away", at_once=3)
        steps = self.steps()
        self.assertEqual([steps[key] for key in ("money:a", "money:b", "money:c")], [{"ring", "toast", "summary"}] * 3)
        self.assertEqual(steps["security_incident:d"], {"ring", "toast", "telegram"})
        self.assertEqual(len(set(self.texts())), 1)

    def test_neg_an_important_one_never_goes_in_place_of_an_urgent_one(self):
        self.raised("money:a", "security_incident:b")
        self.raised("job_blocked:c", "job_blocked:d", tier="B", at=NOW - 100)  # newer, and less urgent
        for later in (0, 1, 60):
            self.tick(NOW + later, "away", at_once=3)
        self.assertEqual(self.steps(), {"money:a": {"summary"}, "security_incident:b": {"telegram"},
                                        "job_blocked:c": {"summary"}, "job_blocked:d": {"summary"}})

    def test_neg_a_group_without_an_urgent_alert_sends_nothing(self):
        """Six are over the limit of the day too, four are not."""
        for names in ("abcd", "efghij"):
            with self.subTest(names=names):
                day = 0 if names == "abcd" else DAY
                keys = [f"job_blocked:{name}" for name in names]
                self.raised(*keys, tier="B", at=NOW + day - 900)
                self.calls.clear()
                for later in (0, 1, 60, 300):
                    self.tick(NOW + day + later, "away", at_once=3)
                self.assertEqual(self.calls, ["summary"] * len(keys))
                self.assertEqual([self.steps()[key] for key in keys], [{"summary"}] * len(keys))

    def test_neg_a_bounded_pass_keeps_the_limit_of_the_day(self):
        """Four important ones told at the PC only fill the day; then the phone is there and a fifth comes."""
        keys = [f"job_blocked:{name}" for name in "abcd"]
        self.raised(*keys, tier="B")
        self.tick(chat_id=None, at_once=3)
        self.assertEqual(self.steps(), {key: {"ring", "toast"} for key in keys})
        self.calls.clear()
        self.urgent("job_blocked:e", NOW + 1, "B")
        for later in (2, 3, 400):
            self.tick(NOW + later, at_once=3)
        self.assertEqual(self.calls, ["summary"] * 5)
        self.assertEqual(self.steps(), {**{key: {"ring", "toast", "summary"} for key in keys},
                                        "job_blocked:e": {"summary"}})

    def test_neg_the_line_of_one_without_a_place_of_the_day_is_written_before_the_send(self):
        self.raised("money:a")
        self.raised(*(f"job_blocked:{name}" for name in "bcdef"), tier="B")
        found = []

        def send(_):
            found.append(self.steps())
            return Ok({})
        self.answer["telegram"] = send
        self.tick(place="away", at_once=3)
        self.assertEqual(found, [{"money:a": {"telegram"}, **{f"job_blocked:{name}": {"summary"} for name in "bcdef"}}])

    def test_neg_a_waiting_retry_holds_no_urgent_alert(self):
        """One was refused for sure; three that come a second later are three, and the one goes after its wait."""
        for tier, kind in (("A", "money"), ("B", "job_blocked")):
            with self.subTest(tier=tier):
                day = 0 if tier == "A" else DAY
                first, *more = (f"{kind}:{name}" for name in ("a", "b", "c", "d"))
                self.urgent(first, NOW + day - 900, tier)
                self.answer["telegram"] = Refused(400)
                self.tick(NOW + day, "away", at_once=3)
                self.answer["telegram"] = Ok({})
                self.raised(*more, tier=tier, at=NOW + day - 10)
                self.calls.clear()
                self.tick(NOW + day + 1, "away", at_once=3)
                self.assertEqual(self.calls, ["telegram"] * 3)
                self.assertEqual([self.steps()[key] for key in (first, *more)], [set(), *[{"telegram"}] * 3])
                for key in more:  # seen, so that only the one is left
                    self.assertIs(True, attn_ledger.mark_seen(self.path, key, NOW + day + 2))
                self.tick(NOW + day + 299, "away", at_once=3)
                self.assertEqual(self.steps()[first], set())
                self.tick(NOW + day + 300, "away", at_once=3)
                self.assertEqual(self.steps()[first], {"telegram"})
                self.assertIs(True, attn_ledger.mark_seen(self.path, first, NOW + day + 301))

    def test_neg_a_bounded_pass_leaves_a_waiting_retry_alone(self):
        """Four are too many in this pass; the one that waits is not one of them and goes after its wait."""
        self.raised("money:a")
        self.answer["telegram"] = Refused(400)
        self.tick(place="away", at_once=3)
        self.answer["telegram"] = Ok({})
        self.raised("money:b", "money:c", "money:d", "money:e", at=NOW - 10)
        self.tick(NOW + 1, "away", at_once=3)
        held = {"money:b": {"summary"}, "money:c": {"summary"}, "money:d": {"summary"}, "money:e": {"telegram"}}
        self.assertEqual(self.steps(), {"money:a": set(), **held})
        self.tick(NOW + 300, "away", at_once=3)
        self.assertEqual(self.steps(), {"money:a": {"telegram"}, **held})

    def test_a_due_retry_counts_as_one_of_three(self):
        for tier, kind in (("A", "money"), ("B", "job_blocked")):
            with self.subTest(tier=tier):
                day = 0 if tier == "A" else DAY
                retry = f"{kind}:retry"
                self.urgent(retry, NOW + day - 900, tier)
                self.answer["telegram"] = Refused(400)
                self.tick(NOW + day, "away", at_once=3)
                self.answer["telegram"] = Ok({})
                keys = [f"security_incident:{tier}{n}" for n in range(3)]
                self.raised(*keys, at=NOW + day + 200)
                self.tick(NOW + day + 300, "away", at_once=3)
                self.assertEqual([self.steps()[key] for key in (retry, *keys)], [{"summary"}] * 3 + [{"telegram"}])
                for key in (retry, *keys):
                    self.assertIs(True, attn_ledger.mark_seen(self.path, key, NOW + day + 301))

    def test_neg_an_urgent_one_told_at_the_pc_only_counts_as_a_new_one(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        self.tick(chat_id=None, at_once=3)
        self.assertEqual(list(self.steps().values()), [{"ring", "toast"}] * 4)
        self.tick(NOW + 1, "away", at_once=3)
        self.assertEqual(self.steps(), {**{f"money:{name}": {"ring", "toast", "summary"} for name in "abc"},
                                        "security_incident:d": {"ring", "toast", "telegram"}})

    def test_neg_those_told_in_the_summary_are_not_counted_again(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        self.tick(place="away", at_once=3)
        self.raised("money:e", "money:f", "money:g", at=NOW + 1)
        self.tick(NOW + 10, "away", at_once=3)
        self.assertEqual(self.steps(), {**{f"money:{name}": {"summary"} for name in "abc"},
                                        **{f"money:{name}": {"telegram"} for name in "efg"},
                                        "security_incident:d": {"telegram"}})

    def test_repeats_of_what_is_on_the_phone_are_not_counted(self):
        self.raised("money:a", "money:b", "security_incident:d")
        self.tick(place="away", at_once=3)
        self.urgent("data_loss_risk:e", NOW + 1)
        self.tick(NOW + 300, "away", at_once=3)
        self.assertEqual(self.calls, ["telegram"] * 7)
        self.assertEqual(list(self.steps().values()), [{"telegram"}] * 4)

    def test_neg_without_a_phone_nothing_is_held_back(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        self.tick(send=None, at_once=3)
        self.assertEqual(set(map(frozenset, self.steps().values())), {frozenset({"ring", "toast"})})

    def test_neg_one_that_is_given_up_on_the_phone_is_neither_counted_nor_chosen(self):
        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        self.assertIs(True, attn_ledger.give_up_step(self.path, "security_incident:d", "telegram", NOW - 1))
        self.tick(place="away", at_once=3)
        self.assertEqual(self.steps(), {"money:a": {"telegram"}, "money:b": {"telegram"}, "money:c": {"telegram"},
                                        "security_incident:d": set()})

    def test_neg_one_whose_text_is_refused_is_neither_counted_nor_chosen(self):
        def redact(text):
            return SimpleNamespace(flagged="güvenlik" in text.lower(), text=text)

        self.raised("money:a", "money:b", "money:c", "security_incident:d")
        self.tick(place="away", at_once=3, redact=redact)
        self.assertEqual(self.steps(), {"money:a": {"telegram"}, "money:b": {"telegram"}, "money:c": {"telegram"},
                                        "security_incident:d": set()})
        self.raised("money:e", "money:f", "money:g", "money:h", at=NOW - 60)
        self.tick(NOW + 1, "away", at_once=3, redact=redact)
        self.assertEqual({key: took for key, took in self.steps().items() if key[-1] in "defgh"},
                         {"money:e": {"summary"}, "money:f": {"summary"}, "money:g": {"summary"},
                          "money:h": {"telegram"}, "security_incident:d": set()})

    def test_neg_a_finished_job_told_in_the_summary_is_not_held_back(self):
        self.raised("job_done:1", tier="C")
        self.tick(place="away", at_once=3)
        self.assertEqual(self.steps(), {"job_done:1": {"summary"}})
        self.assertFalse(attn_run.held_back(self.ledger()["job_done:1"]))


class CallerDutyTest(LiveWorld):
    """What attn_plan asks of its caller (CDX-E3PLAN1 F3, F5, F6) and CROSSREV2 F3-F7."""

    def test_new_focus_gives_a_new_plan(self):
        found = facts(runs=[work_run(RunState.NEEDS_INPUT)])
        held = self.tick(place="meeting", found=found)
        self.assertEqual((held.focus, held.steps), ("meeting", ()))
        self.assertEqual(held.wake_at, NOW + attn_plan.RECHECK_S)
        moved = self.tick(NOW + 1, "away", found)
        self.assertEqual((moved.focus, self.took(moved)), ("away", ["telegram"]))

    def test_urgent_alert_rings_when_he_is_back(self):
        self.urgent()
        self.assertEqual(self.took(self.tick(place="away")), ["telegram"])
        self.assertEqual(self.took(self.tick(NOW + 60, "active")), ["ring", "toast"])

    def test_neg_job_told_in_the_summary_rings_when_he_is_back(self):
        offset = attn_plan.ISTANBUL_OFFSET_S
        night = (NOW + offset) // DAY * DAY + DAY + 3 * 3600 - offset
        for name, place, at, back in (("away", "away", NOW, NOW + 60), ("meeting", "meeting", NOW, NOW + 60),
                                      ("unknown", "unknown", NOW, NOW + 60),
                                      ("night", "active", night, night + 8 * 3600)):
            with self.subTest(name):
                self.path += "x"
                self.urgent("job_done:1", at, tier="C")
                focus_words = ("focus:lock_unreadable",) if place == "unknown" else ()
                found = facts(reset=when(back + DAY))
                got = self.tick(at, place, found)
                self.assertEqual((self.took(got), got.problems), (["summary"], focus_words))
                got = self.tick(at + 30, place, found)  # still not back: no second line, no problem
                self.assertEqual((got.steps, got.problems), ((), focus_words))
                got = self.tick(back, found=found)
                self.assertEqual((self.took(got), got.problems), (["ring"], ()))
                got = self.tick(back + 60, found=found)
                self.assertEqual((got.steps, got.problems), ((), ()))

    def test_neg_ring_refused_after_the_summary_is_tried_again_until_given_up(self):
        self.urgent("job_done:1", tier="C")
        self.assertEqual(self.took(self.tick(place="away")), ["summary"])
        self.answer["ring"] = False
        got = [self.tick(NOW + 300 * n) for n in range(1, attn_run.TRIES + 2)]
        self.assertEqual([self.took(one) for one in got], [["ring"]] * attn_run.TRIES + [[]])
        self.assertEqual([one.problems for one in got], [(), (), ("ring:given_up",), ()])

    def test_neg_summary_line_of_an_urgent_alert_does_not_stop_it(self):
        self.urgent()
        self.assertIs(attn_ledger.claim_step(self.path, A, "summary", 1, NOW), True)
        got = self.tick(NOW + 1)
        self.assertEqual((self.took(got), got.problems), (ROUTE, ()))

    def test_neg_half_done_route_asks_for_the_missing_step_only(self):
        for place, missing in (("active", ["toast", "telegram"]), ("away", ["telegram"])):
            with self.subTest(place):
                run = work_run(RunState.NEEDS_INPUT, id=place)
                key = attn_events.run_events([run], NOW).events[0].id
                self.urgent(key, tier="B")
                self.assertIs(attn_ledger.claim_step(self.path, key, "ring", 1, NOW), True)
                self.assertEqual(self.took(self.tick(place=place)), missing)
                self.assertEqual(self.took(self.tick(NOW + 400, place)), [])

    def test_neg_same_job_twice_is_one_row(self):
        for jobs in ([job(), job()], [job(), job("failed")]):
            got = self.tick(found=facts(jobs))
            self.assertFalse([word for word in got.problems if "duplicate" in word], got.problems)
        self.assertEqual(len(self.ledger()), len({alert.key for alert in self.ledger().values()}))
        self.assertEqual(self.calls.count("ring"), len(self.ledger()))

    def test_neg_quota_warning_is_never_a_dora_job(self):
        self.urgent("quota_warning:1", tier="B")
        self.tick(found=facts(usage=97), dora=lambda _: True)
        texts = {notice.text for notice in self.notices} | {body["text"] for body in self.bodies}
        self.assertEqual(texts, {attn_tiers.alert_for(kind, False).text for kind in ("quota_warning", "quota_limit")})
        self.assertFalse([text for text in texts if "Dora" in text])

    def test_dora_sentence_of_the_tier_reaches_the_phone(self):
        self.urgent()
        self.tick(dora=lambda _: True)
        self.assertEqual({notice.text for notice in self.notices} | {body["text"] for body in self.bodies},
                         {attn_tiers.TABLE["data_loss_risk"].dora_text})

    def test_neg_unknown_dora_answer_uses_the_fixed_sentence(self):
        for n, dora in enumerate((None, lambda _: None, lambda _: 0, lambda: False)):
            with self.subTest(n=n):
                self.urgent(f"money:{n}", NOW + n)
                self.tick(NOW + n, dora=dora)
                self.assertEqual(self.bodies[-1]["text"], attn_tiers.TABLE["money"].dora_text)

    def test_phone_rings_only_when_the_step_has_sound(self):
        for n, (place, silent) in enumerate((("active", False), ("meeting", True))):
            with self.subTest(place):
                self.urgent(f"money:{n}", NOW + n)
                got = self.tick(NOW + n, place)
                self.assertEqual((got.steps[-1].channel, got.steps[-1].sound), ("telegram", not silent))
                self.assertIs(self.bodies[-1].get("disable_notification", False), silent)

    def test_pc_makes_a_sound_only_when_the_step_has_sound(self):
        offset = attn_plan.ISTANBUL_OFFSET_S
        night = (NOW + offset) // DAY * DAY + DAY + 3 * 3600 - offset
        for n, (now, place, toast) in enumerate(((NOW, "active", True), (NOW + 1, "meeting", False),
                                                 (night, "active", False))):
            with self.subTest(n=n):
                key = f"money:{n}"
                self.urgent(key, now)
                got = self.tick(now, place)
                self.assertEqual([(step.channel, step.sound) for step in got.steps if step.alert_id == key][:2],
                                 [("ring", False), ("toast", toast)])
                said = [notice.sound for notice in self.notices if notice.alert_id == key]
                self.assertEqual(said, [False, toast])
                self.assertIs(attn_ledger.mark_seen(self.path, key, now), True)

    def test_run_that_waits_for_his_acceptance_is_told(self):
        runs = [work_run(RunState.ACCEPTING, id="r1"), work_run(RunState.ACCEPTING, id="r2")]
        got = self.tick(found=facts(runs=runs, waiting={"r2"}))
        self.assertEqual((len(got.raised), self.took(got)), (1, ROUTE))
        self.assertTrue(got.raised[0].startswith("run_decision:r2"), got.raised)

    def test_neg_unknown_waiting_runs_are_reported(self):
        got = self.tick(found=facts(runs=[work_run(RunState.ACCEPTING), work_run(RunState.NEEDS_INPUT, id="r2")],
                                    waiting=None))
        self.assertEqual((len(got.raised), got.problems), (1, ("waiting:unknown",)))


class PassTest(LiveWorld):
    def runs(self, count, at=NOW - 60, prefix="r"):
        return [WorkRun(f"{prefix}{n}", RunState.NEEDS_INPUT, when(at - 60), when(at),
                        resume_state=RunState.BUILDING) for n in range(count)]

    def test_neg_daily_cap_counts_what_was_told_today(self):
        early = self.runs(1, NOW - DAY - 60, "old")
        self.tick(NOW - DAY, found=facts(runs=early))
        self.tick(found=facts(runs=self.runs(3)))
        self.assertEqual(self.calls.count("telegram"), 4)
        got = self.tick(NOW + 5, found=facts(runs=self.runs(5)))
        self.assertEqual(self.took(got), [*ROUTE, "summary"])
        self.assertEqual(self.tick(NOW + 6, found=facts(runs=self.runs(5))).steps, ())

        self.assertEqual(self.tick(NOW + DAY).steps, ())  # one line in the summary was all

    def test_neg_half_told_decision_counts_once(self):
        key = attn_events.run_events(self.runs(1, prefix="half"), NOW).events[0].id
        self.urgent(key, tier="B")
        self.assertIs(attn_ledger.claim_step(self.path, key, "ring", 1, NOW), True)
        got = self.tick(found=facts(runs=self.runs(attn_plan.B_PER_DAY - 1)))
        self.assertEqual(self.took(got).count("telegram"), attn_plan.B_PER_DAY)

    def of(self, got, run):
        return [step.channel for step in got.steps if step.alert_id.startswith(f"run_decision:{run}")]

    def test_neg_unfinished_decisions_of_yesterday_leave_the_new_day_alone(self):
        for name, answer, mode, more in (("403", {"telegram": Refused(403)}, "live", {}),
                                         ("no ring", {"ring": False}, "live", {}),
                                         ("no chat id", {}, "shadow", {"chat_id": None}), ("control", {}, "live", {})):
            with self.subTest(name):
                self.path += "x"
                self.answer.update(ring=True, toast=True, telegram=Ok({}))
                self.answer.update(answer)
                self.tick(found=facts(runs=self.runs(4)), mode=mode, **more)
                got = self.tick(NOW + 1, found=facts(runs=self.runs(1, prefix="more")), mode=mode, **more)
                self.assertEqual(self.of(got, "more0"), ["summary"])
                got = self.tick(NOW + DAY, found=facts(runs=self.runs(4, NOW + DAY, "next")), mode=mode, **more)
                told = [name for name in ROUTE if not (more and name == "telegram")]
                for n in range(4):
                    self.assertEqual(self.of(got, f"next{n}"), told)

    def test_neg_failed_steps_at_the_pc_are_asked_again_after_the_phone_went(self):
        self.answer.update(ring=False, toast=False)
        found = facts(runs=self.runs(1))
        self.assertEqual(self.tick(found=found).wake_at, NOW + 300)
        self.answer.update(ring=True, toast=True)
        self.assertEqual(self.took(self.tick(NOW + 300, found=found)), ["ring", "toast"])
        self.assertEqual(self.tick(NOW + 600, found=found).steps, ())

    def test_neg_half_told_decision_of_today_keeps_its_place_under_the_cap(self):
        self.answer.update(toast=False, telegram=Refused(403))
        self.tick(found=facts(runs=self.runs(1, prefix="z")))
        self.answer.update(toast=True, telegram=Ok({}))
        self.assertEqual(len(self.tick(found=facts(runs=self.runs(3, prefix="b"))).steps), 9)
        self.assertEqual(self.took(self.tick(found=facts(runs=self.runs(1, prefix="e")))), ["summary"])
        self.assertEqual(self.of(self.tick(NOW + 300), "z0"), ["toast", "telegram"])

    def test_neg_decision_that_began_yesterday_takes_no_place_today(self):
        self.answer["telegram"] = Refused(403)
        self.tick(found=facts(runs=self.runs(1, prefix="w")))
        self.answer["telegram"] = Ok({})
        got = self.tick(NOW + DAY, found=facts(runs=self.runs(5, NOW + DAY, "x")))
        self.assertEqual(self.of(got, "w0"), ["telegram"])
        self.assertEqual([self.of(got, f"x{n}") for n in range(5)], [ROUTE] * 4 + [["summary"]])

    def midnight(self):
        """The first second of the next Istanbul day."""
        offset = attn_plan.ISTANBUL_OFFSET_S
        return (NOW + offset) // DAY * DAY + DAY - offset

    def written(self, prefix="old", place="away", at=None, count=4, **more):
        """Important alerts whose route was written just before midnight and got no step."""
        at = self.midnight() - 60 if at is None else at
        got = self.tick(at, place, facts(runs=self.runs(count, at - 60, prefix)), **more)
        self.assertEqual((got.steps, len(got.raised)), ((), count))
        rows = [alert for alert in self.ledger().values() if alert.key.startswith(f"run_decision:{prefix}")]
        self.assertEqual([(alert.steps, alert.released) for alert in rows], [({}, frozenset())] * count)
        self.assertTrue(all(alert.route and alert.planned_at == at for alert in rows))

    def locked(self, *steps):
        """The ledger cannot take a claim of these steps now."""
        real = attn_ledger.claim_step

        def claim(path, key, step, *rest, **clock):
            return attn_ledger.Refused("locked") if step in steps else real(path, key, step, *rest, **clock)
        return mock.patch.object(attn_ledger, "claim_step", side_effect=claim)

    def test_neg_an_alert_that_can_never_be_sent_gives_its_place_back(self):
        flagged = {"redact": lambda text: SimpleNamespace(flagged="kota" not in text.lower(), text=text)}
        self.assertIn("kota", attn_tiers.alert_for("quota_limit", False).text.lower())
        self.assertNotIn("kota", attn_tiers.alert_for("run_decision", False).text.lower())
        for name, answer, more, code in (("text", Ok({}), flagged, "telegram:not_clean"),
                                         ("403", Refused(403), {}, "telegram:given_up")):
            with self.subTest(name):
                self.path += "x"
                self.calls.clear()
                self.answer["telegram"] = answer
                full = facts(runs=self.runs(attn_plan.B_PER_DAY))
                for n in range(attn_run.TRIES):
                    got = self.tick(NOW + 300 * n, "away", full, **more)
                self.assertEqual([word for word in got.problems if word.startswith("telegram:")], [code])
                now = NOW + 300 * attn_run.TRIES
                self.answer["telegram"] = Ok({})
                got = self.tick(now, "away", facts(usage=97), **more)
                self.assertEqual([(step.alert_id.partition(":")[0], step.channel) for step in got.steps],
                                 [("quota_limit", "telegram")])
                for later in (now + 60, now + DAY, self.midnight() + 3 * 3600):  # the last one is in the night
                    got = self.tick(later, "away", **more)
                    self.assertEqual(got.steps, ())
                    self.assertEqual([word for word in got.problems if not word.startswith("quota:")], [code])

    def test_neg_an_alert_that_can_still_be_sent_keeps_its_place(self):
        self.answer["telegram"] = Refused(403)
        for n in range(attn_run.TRIES - 1):
            self.tick(NOW + 300 * n, "away", facts(runs=self.runs(attn_plan.B_PER_DAY)))
        self.assertEqual(self.took(self.tick(NOW + 301, "away", facts(usage=97))), ["summary"])

    def test_neg_a_refused_step_whose_text_is_refused_later_keeps_its_place(self):
        flagged = {"redact": lambda text: SimpleNamespace(flagged="kota" not in text.lower(), text=text)}
        for name, more, code in (("text", flagged, "telegram:not_clean"),
                                 ("no chat id", {"chat_id": None}, "telegram:not_buildable")):
            with self.subTest(name):
                self.path += "x"
                self.calls.clear()
                self.tick(place="away", found=facts(runs=self.runs(attn_plan.B_PER_DAY - 1)))
                self.answer["telegram"] = Refused(403)
                self.tick(NOW + 1, "away", facts(runs=self.runs(1, prefix="z")))
                self.answer["telegram"] = Ok({})
                got = self.tick(NOW + 60, "away", facts(usage=97), **more)
                self.assertEqual((self.took(got), got.problems), (["summary"], (code,)))
                self.assertEqual(self.of(self.tick(NOW + 301, "away"), "z0"), ["telegram"])  # the refusal ended
                self.assertEqual(self.calls.count("telegram"), attn_plan.B_PER_DAY + 1)  # with the one refused
                self.assertEqual(attn_run._told_today(self.ledger(), NOW), attn_plan.B_PER_DAY)

    def test_neg_a_refused_telegram_step_is_named_while_it_waits(self):
        with self.locked("telegram"):
            self.assertEqual(self.took(self.tick(found=facts(runs=self.runs(1)))), ["ring", "toast"])
        for n, place in enumerate(("meeting", "unknown", "active", "away")):
            with self.subTest(place):
                got = self.tick(NOW + 60 + n, place, chat_id=None)
                self.assertEqual(got.steps, ())
                self.assertEqual([word for word in got.problems if word.startswith("telegram:")], ["telegram:not_buildable"])
        self.assertEqual(self.took(self.tick(NOW + 90)), ["telegram"])
        self.assertEqual(self.tick(NOW + 91, chat_id=None).problems, ())

    def test_neg_a_refused_telegram_step_is_not_named_while_others_are_left(self):
        with self.locked("toast", "telegram"):
            self.assertEqual(self.took(self.tick(found=facts(runs=self.runs(1)))), ["ring"])
        self.assertEqual(self.tick(NOW + 60, "meeting", chat_id=None).problems, ())

    def test_neg_a_told_alert_keeps_its_place_when_its_text_is_refused_later(self):
        self.tick(found=facts(runs=self.runs(attn_plan.B_PER_DAY)))
        got = self.tick(NOW + 60, found=facts(usage=97), redact=lambda text: SimpleNamespace(
            flagged="kota" not in text.lower(), text=text))
        self.assertEqual((self.took(got), got.problems), (["summary"], ()))

    def test_rows_follow_the_time_of_the_event(self):
        count = attn_plan.B_PER_DAY + 1
        for name, step in (("own dates", 1), ("one ledger date", 0)):
            with self.subTest(name):
                self.path += "x"
                if not step:  # the ledger dates every event of this pass alike: its last record is later
                    self.urgent("money:1", NOW - 5)
                found = [run for n in range(count) for run in self.runs(1, NOW - 600 - n, f"z{n}")]
                got = self.tick(found=facts(runs=found))
                for n in range(count):  # the highest number is the oldest; ids say the opposite
                    self.assertEqual(self.of(got, f"z{n}"), ROUTE if n else ["summary"])
                told = [step.alert_id for step in got.steps
                        if step.channel == "ring" and step.alert_id.startswith("run_decision:")]
                self.assertEqual(told, sorted(told, reverse=True))

    def test_neg_routes_without_a_step_compete_for_the_new_day(self):
        flagged = {"redact": lambda text: SimpleNamespace(flagged=True, text=text)}
        for name, more in (("no chat id", {"chat_id": None}), ("flagged", flagged)):
            with self.subTest(name):
                self.path += "x"
                self.calls.clear()
                self.written(**more)
                now = self.midnight() + 60
                got = self.tick(now, "away", facts(runs=self.runs(4, now - 30, "new")))
                self.assertEqual([self.of(got, f"old{n}") for n in range(4)], [["telegram"]] * 4)
                self.assertEqual([self.of(got, f"new{n}") for n in range(4)], [["summary"]] * 4)
                self.assertEqual(self.calls.count("telegram"), attn_plan.B_PER_DAY)
                for later in (now + 60, now + DAY):
                    self.assertEqual(self.tick(later, "away").steps, ())

    def test_neg_route_without_a_step_over_the_cap_gets_one_line_only(self):
        self.written(chat_id=None)
        now = self.midnight() + 60
        with self.locked("telegram"):  # still no step: they hold the places of this pass only
            self.assertEqual(self.tick(now, "away").steps, ())
        with mock.patch.object(attn_run, "_told_today", return_value=3):
            got = self.tick(now + 60, "away")
        self.assertEqual([self.of(got, f"old{n}") for n in range(4)], [["telegram"]] + [["summary"]] * 3)
        self.assertEqual(attn_run._told_today(self.ledger(), now + 60), 1)
        for later in (now + 120, now + DAY):  # the written telegram step is not asked again
            self.assertEqual(self.tick(later).steps, ())

    def test_neg_refused_line_over_the_cap_is_tried_again_as_a_line(self):
        self.written(count=1, chat_id=None)
        now = self.midnight() + 60
        self.answer["summary"] = False
        with mock.patch.object(attn_run, "_told_today", return_value=4):
            self.assertEqual(self.took(self.tick(now, "away")), ["summary"])
        self.answer["summary"] = True
        self.assertEqual(self.took(self.tick(now + 300)), ["summary"])
        self.assertEqual(self.tick(now + 600).steps, ())

    def test_neg_a_line_over_the_cap_that_is_given_up_does_not_bring_the_old_route_back(self):
        self.written(count=1, chat_id=None)
        now = self.midnight() + 60
        with mock.patch.object(attn_run, "_told_today", return_value=4):
            got = self.tick(now, "away", summary=None)
        self.assertEqual((got.steps, got.problems[-1:]), ((), ("summary:no_output",)))
        for later in (now + 60, now + DAY):  # as after a line that was told: no telegram a day late
            self.assertEqual(self.tick(later, "away").steps, ())
        self.assertEqual(self.calls.count("telegram"), 0)

    def test_neg_route_without_a_step_stays_as_it_was_written(self):
        self.written(count=1, chat_id=None)
        self.assertEqual(self.took(self.tick(self.midnight() + 60)), ["telegram"])  # he is at the PC now

    def test_neg_summary_route_without_a_step_takes_no_place(self):
        before = self.midnight() - 120
        self.tick(before, found=facts(runs=self.runs(4, before - 60, "full")))
        with self.locked("summary"):
            self.written(place="active", count=1)
        now = self.midnight() + 60
        got = self.tick(now, found=facts(runs=self.runs(5, now - 30, "new")))
        self.assertEqual(self.of(got, "old0"), ["summary"])
        self.assertEqual([self.of(got, f"new{n}") for n in range(5)], [ROUTE] * 4 + [["summary"]])

    def test_neg_missing_step_after_midnight_takes_no_place_of_the_new_day(self):
        before, now = self.midnight() - 60, self.midnight() + 300
        self.answer["telegram"] = Refused(403)
        self.assertEqual(self.took(self.tick(before, found=facts(runs=self.runs(1, before - 60, "old")))), ROUTE)
        self.answer["telegram"] = Ok({})
        self.assertEqual(self.took(self.tick(now)), ["telegram"])
        got = self.tick(now + 60, found=facts(runs=self.runs(5, now, "new")))
        self.assertEqual([self.of(got, f"new{n}") for n in range(5)], [ROUTE] * 4 + [["summary"]])

    def test_neg_claim_given_back_after_midnight_keeps_its_first_day(self):
        before, now = self.midnight() - 60, self.midnight() + 300
        self.answer["telegram"] = Refused(403)
        with mock.patch.object(attn_ledger, "release_step", return_value=attn_ledger.Refused("locked")):
            self.tick(before, "away", facts(runs=self.runs(1, before - 60, "old")))
        self.answer["telegram"] = Ok({})
        self.assertEqual(self.took(self.tick(now, "away")), ["telegram"])
        alert, = self.ledger().values()
        self.assertEqual([at for _, _, at in alert.released], [before])
        got = self.tick(now + 60, "away", facts(runs=self.runs(5, now, "new")))
        self.assertEqual([self.of(got, f"new{n}") for n in range(5)], [["telegram"]] * 4 + [["summary"]])

    def test_returned_claim_counts_as_begun(self):
        self.answer["telegram"] = Refused(403)
        self.tick(place="away", found=facts(runs=self.runs(1, prefix="z")))
        alert, = self.ledger().values()
        self.assertEqual((alert.steps, [step for step, _, _ in alert.released]), ({}, ["telegram"]))
        self.answer["telegram"] = Ok({})
        got = self.tick(place="away", found=facts(runs=self.runs(4, prefix="b")))
        self.assertEqual(self.took(got), ["telegram"] * 3 + ["summary"])  # it holds one of the four places, not two
        self.assertEqual(self.took(self.tick(NOW + 300, "away")), ["telegram"])  # not one line in the summary

    def test_neg_written_route_decides_when_ring_and_toast_could_not_be_claimed(self):
        with self.locked("ring", "toast"):
            self.assertEqual(self.took(self.tick(found=facts(runs=self.runs(1)))), ["telegram"])
        self.assertEqual(self.took(self.tick(NOW + 60)), ["ring", "toast"])
        self.assertEqual(self.tick(NOW + 120).steps, ())
        self.assertEqual(self.calls, ["telegram", "ring", "toast"])

    def test_neg_two_passes_at_once_keep_the_cap(self):
        inner = []

        def ring(_):
            if not inner:
                inner.append(self.tick(found=facts(runs=self.runs(3, prefix="b"))))
            return True
        self.answer["ring"] = ring
        self.tick(found=facts(runs=self.runs(3, prefix="a")))
        self.assertEqual(inner, [Refusal("busy")])
        self.tick(NOW + 1, found=facts(runs=self.runs(3, prefix="b")))
        self.assertEqual([self.calls.count(name) for name in (*ROUTE, "summary")], [4, 4, 4, 2])

    def test_neg_route_stays_as_the_first_pass_wrote_it(self):
        self.answer["telegram"] = Refused(403)
        self.assertEqual(self.took(self.tick(place="away", found=facts(runs=self.runs(1)))), ["telegram"])
        self.answer["telegram"] = Ok({})
        self.assertEqual(self.took(self.tick(NOW + 300)), ["telegram"])  # he is at the PC now
        self.assertEqual([alert.route for alert in self.ledger().values()], [("telegram",)])

    def test_neg_missing_pc_steps_wait_until_he_is_back(self):
        self.answer["ring"] = False
        self.tick(found=facts(runs=self.runs(1)))
        self.answer["ring"] = True
        got = self.tick(NOW + 300, "away")
        self.assertEqual((got.steps, got.wake_at), ((), NOW + 300 + attn_plan.RECHECK_S))
        self.assertEqual(self.took(self.tick(NOW + 360)), ["ring"])

    def test_neg_route_that_is_not_recorded_starts_nothing(self):
        for reason, problems in (("locked", ("route:locked",)), ("already_seen", ())):
            with self.subTest(reason), mock.patch.object(attn_ledger, "plan_route",
                                                         return_value=attn_ledger.Refused(reason)) as write:
                got = self.tick(found=facts(runs=self.runs(1)))
                self.assertEqual((got.steps, got.problems, self.calls), ((), problems, []))
                self.assertEqual(write.call_count, 1)
        self.assertEqual(self.took(self.tick()), ROUTE)

    def test_neg_records_without_a_route_are_read_by_their_steps(self):
        for steps, left in ((("telegram",), []), (("summary",), []), (("ring", "toast"), ["telegram"]),
                            (("toast", "telegram"), ["ring"])):
            with self.subTest(steps=steps):
                self.path += "x"
                self.urgent("run_decision:old:1", tier="B")
                for step in steps:
                    self.assertIs(attn_ledger.claim_step(self.path, "run_decision:old:1", step, 1, NOW), True)
                self.assertEqual(self.took(self.tick(NOW + 1)), left)

    def test_neg_recorded_step_the_plan_does_not_know_stops_nothing(self):
        for tier, key in (("A", A), ("B", "run_decision:old:1")):
            with self.subTest(tier=tier):
                self.path += "x"
                self.urgent(key, tier=tier)
                self.assertIs(attn_ledger.claim_step(self.path, key, "voice", 1, NOW), True)
                got = self.tick(NOW + 1)
                self.assertEqual((self.took(got), got.problems), (ROUTE, ()))

    def test_neg_decision_told_on_the_phone_is_not_told_again_at_the_pc(self):
        found = facts(runs=self.runs(1))
        self.assertEqual(self.took(self.tick(place="away", found=found)), ["telegram"])
        self.assertEqual(self.tick(NOW + 60, found=found).steps, ())

    def raised(self):
        return {key.partition(":")[0]: alert.raised_at for key, alert in self.ledger().items()}

    def test_each_event_claimed_at_its_time(self):
        old = replace(job(), started=MS - 400_000, ended=MS - 300_000)
        got = self.tick(found=facts([old], self.runs(1), usage=97))
        self.assertEqual(self.raised(), {"job_done": NOW - 300, "run_decision": NOW - 60, "quota_limit": NOW})
        self.assertEqual([key.partition(":")[0] for key in got.raised], ["run_decision", "quota_limit", "job_done"])
        for key in self.ledger():  # the older record did not come after a newer one
            self.assertIs(attn_ledger.mark_seen(self.path, key, NOW + 10), True)
        self.assertEqual({key.partition(":")[0]: alert.seen_after for key, alert in self.ledger().items()},
                         {"job_done": 310, "run_decision": 70, "quota_limit": 10})

    def test_neg_event_is_not_dated_before_the_last_record(self):
        def step():
            self.assertIs(attn_ledger.claim_step(self.path, A, "ring", 1, NOW - 20), True)

        def seen():
            self.assertIs(attn_ledger.mark_seen(self.path, A, NOW - 10), True)

        def released():
            step()
            self.assertIs(attn_ledger.mark_seen(self.path, A, NOW - 15), True)
            self.assertIs(attn_ledger.release_step(self.path, A, "ring", 1, NOW - 20, NOW - 5), True)
        for name, record, at in (("raised", lambda: None, NOW - 50), ("step", step, NOW - 20),
                                 ("seen", seen, NOW - 10), ("released after seen", released, NOW - 5)):
            with self.subTest(name):
                self.path += "x"
                self.urgent("money:1", NOW - 90)
                self.urgent(at=NOW - 50)
                record()
                self.tick(found=facts(runs=self.runs(1)))
                self.assertEqual(self.raised()["run_decision"], at)
                self.assertIs(attn_ledger.mark_seen(self.path, "money:1", NOW + 10), True)
                self.assertEqual(self.ledger()["money:1"].seen_after, 100)

    def test_neg_event_is_not_dated_before_a_record_written_during_the_pass(self):
        """He marks another alert as seen after the pass read the ledger and before it writes the event."""
        self.urgent("money:1", NOW - 90)
        self.urgent(at=NOW - 80)
        real = attn_run.attn_events.run_events

        def late(*args):
            self.assertIs(attn_ledger.mark_seen(self.path, A, NOW - 10), True)
            return real(*args)
        with mock.patch.object(attn_run.attn_events, "run_events", side_effect=late):
            self.tick(found=facts(runs=self.runs(1)))
        self.assertEqual(self.raised()["run_decision"], NOW - 10)
        self.assertIs(attn_ledger.mark_seen(self.path, "money:1", NOW + 10), True)
        self.assertEqual(self.ledger()["money:1"].seen_after, 100)

    def test_neg_event_is_not_dated_after_now_when_the_clock_was_set_back(self):
        self.urgent(at=NOW + 100)
        self.tick(found=facts(runs=self.runs(1)))
        self.assertEqual(self.raised()["run_decision"], NOW)

    def test_neg_event_at_time_zero_is_still_recorded(self):
        run = WorkRun("r0", RunState.NEEDS_INPUT, when(0), when(0), resume_state=RunState.BUILDING)
        got = self.tick(found=facts(runs=[run]))
        self.assertEqual((len(got.raised), self.raised(), got.problems), (1, {"run_decision": 1}, ()))

    def test_neg_known_event_is_not_written_again(self):
        self.tick(found=facts([job()]))
        with mock.patch.object(attn_ledger, "raise_alert") as write:
            self.tick(NOW + 60, found=facts([job()]))
        write.assert_not_called()

    def test_neg_old_job_end_is_not_told(self):
        start, day_ago = MS - 2 * DAY * 1000, MS - DAY * 1000
        rows = [jr.make_job(name, "work_run", "t", "done", None, False, start, day_ago + late)
                for name, late in (("old", 0), ("new", 1000))]
        self.assertEqual(self.tick(found=facts(rows)).raised,
                         (f"job_done:new:{day_ago + 1000}",))

    def test_old_decision_is_still_told(self):
        self.assertEqual(len(self.tick(found=facts(runs=self.runs(1, NOW - 3 * DAY))).raised), 1)

    def test_neg_bad_facts_are_reported_and_the_rest_goes_on(self):
        self.urgent()
        got = self.tick(found=Facts(None, "x", (), "97", None, None))
        self.assertEqual(self.took(got), ROUTE)
        self.assertEqual({word.partition(":")[0] for word in got.problems}, {"jobs", "runs", "quota"})

    def test_neg_bad_row_is_reported_and_the_rest_goes_on(self):
        got = self.tick(found=facts([job(), None], [work_run(RunState.NEEDS_INPUT), 7]))
        self.assertEqual(len(got.raised), 2)
        self.assertEqual({word.partition(":")[0] for word in got.problems}, {"jobs", "runs"})

    def test_neg_event_that_is_not_recorded_is_reported(self):
        with mock.patch.object(attn_ledger, "raise_alert", return_value=attn_ledger.Refused("store_full")):
            got = self.tick(found=facts([job()]))
        self.assertEqual((got.raised, got.steps, got.problems), ((), (), ("raise:store_full",)))
        self.assertEqual(got.wake_at, NOW + attn_plan.RECHECK_S)

    def test_neg_event_of_a_second_caller_is_not_a_problem(self):
        with mock.patch.object(attn_ledger, "raise_alert", return_value=attn_ledger.Refused("already_raised")):
            got = self.tick(found=facts([job()]))
        self.assertEqual((got.raised, got.problems, got.wake_at), ((), (), None))

    def test_neg_unknown_kind_or_tier_in_the_ledger_is_reported(self):
        self.urgent("strange:1")
        self.urgent("money:1", tier="B")
        self.urgent()
        got = self.tick()
        self.assertEqual({step.alert_id for step in got.steps}, {A})
        self.assertEqual(got.problems, ("ledger:unknown_kind",))

    def test_neg_too_many_alerts_keep_the_urgent_ones(self):
        self.urgent("job_done:1", tier="C")
        self.urgent("job_done:2", tier="C")
        self.urgent()
        with mock.patch.object(attn_plan, "MAX_ALERTS", 2):
            got = self.tick()
        self.assertEqual({step.alert_id for step in got.steps}, {A, "job_done:1"})
        self.assertEqual(got.problems, ("ledger:too_many",))

    def test_finished_alerts_leave_room_under_the_cap(self):
        self.tick(found=facts([job()], self.runs(1)))
        self.urgent(at=NOW + 1)
        with mock.patch.object(attn_plan, "MAX_ALERTS", 1):
            got = self.tick(NOW + 1)
        self.assertEqual((self.took(got), got.problems), (ROUTE, ()))

    def test_neg_row_that_the_plan_refuses_is_reported(self):
        self.urgent(at=NOW + 6)
        got = self.tick()
        self.assertEqual((got.steps, got.problems), ((), ("plan:time_ahead",)))
        self.assertEqual(got.wake_at, NOW + attn_plan.RECHECK_S)

    def test_neg_alert_dated_a_moment_after_now_is_shown(self):
        self.urgent(at=NOW + 3)
        got = self.tick()
        self.assertEqual((self.took(got), got.problems), (ROUTE, ()))

    def test_neg_ledger_that_cannot_be_read_at_the_start_ends_the_pass(self):
        self.urgent()
        with mock.patch.object(attn_ledger, "last_at", return_value=attn_ledger.Refused("locked")):
            self.assertEqual(self.tick(), Refusal("ledger", "locked"))
        self.assertEqual((self.calls, [dict(alert.steps) for alert in self.ledger().values()]), ([], [{}]))

    def test_neg_seen_time_survives_a_record_written_during_the_pass(self):
        """He marks another alert as seen while the pass runs: before an event is raised, or during the ring."""
        real = attn_run.attn_events.run_events
        for late in (3, 6, 120):
            for where in ("events", "ring"):
                with self.subTest(late=late, where=where):
                    self.path = f"{self.path}.{late}{where}"
                    self.calls.clear()
                    self.urgent("money:1")
                    self.urgent("money:2", tier="C")

                    def seen(got, late=late):
                        if self.ledger()["money:2"].state == "open":
                            self.assertIs(attn_ledger.mark_seen(self.path, "money:2", NOW + late), True)
                        return got
                    self.answer["ring"] = (lambda _, seen=seen: seen(True)) if where == "ring" else True
                    during = (lambda *args, seen=seen: seen(real(*args))) if where == "events" else real
                    with mock.patch.object(attn_run.attn_events, "run_events", side_effect=during):
                        got = self.tick(found=facts([job()], self.runs(1)))
                    self.assertEqual([step.channel for step in got.steps if step.alert_id == "money:1"], ROUTE)
                    self.assertNotIn("plan:time_ahead", got.problems)
                    self.assertIs(attn_ledger.mark_seen(self.path, "money:1", NOW + 130), True)
                    self.assertEqual(self.ledger()["money:1"].seen_after, 130)

    def test_neg_step_claimed_after_a_later_record_is_given_back(self):
        """The claim is dated later than now, so it must be given back at that time, at once or in the next pass."""
        for locked in (False, True):
            with self.subTest(locked=locked):
                self.path = f"{self.path}.{locked}"
                self.calls.clear()
                self.urgent()
                self.urgent("money:2", tier="C")
                self.answer["ring"] = lambda _: attn_ledger.mark_seen(self.path, "money:2", NOW + 6)
                self.answer["telegram"] = Refused(400)
                real, held = attn_ledger.release_step, attn_ledger.Refused("locked")
                with mock.patch.object(attn_ledger, "release_step", side_effect=lambda *a, **k: held if locked else real(*a, **k)):
                    self.tick()
                self.answer.update(ring=True, telegram=Ok({}))
                self.assertEqual(self.took(self.tick(NOW + 60)), [])
                self.assertNotIn(("telegram", 1), self.ledger()[A].steps)
                self.assertEqual(self.took(self.tick(NOW + 366)), ["telegram"])

    def test_neg_unknown_focus_is_reported(self):
        self.urgent()
        self.assertEqual(self.tick(place="unknown").problems, ("focus:lock_unreadable",))
        got = tick(self.path, NOW + 300, facts(), None, self.outputs(), None, "live")
        self.assertEqual((self.took(got), got.problems), (["telegram"], ("focus:bad_calls",)))


class RefusalTest(LiveWorld):
    def test_neg_bad_time_is_refused(self):
        for value in (0, -1, True, None, float(NOW), str(NOW), attn_plan.MAX_TIME + 1, *HOSTILE_NUMBERS):
            if type(value) is int and 0 < value <= attn_plan.MAX_TIME:
                continue
            with self.subTest(kind=type(value).__name__):
                self.assertEqual(self.tick(value), Refusal("bad_time"))

    def test_neg_bad_facts_and_outputs_are_refused(self):
        for value in (None, {}, [], "x"):
            self.assertEqual(self.tick(found=value or 0), Refusal("bad_facts"))
            self.assertEqual(tick(self.path, NOW, facts(), focus("active"), value, None), Refusal("bad_outputs"))

    def test_neg_broken_ledger_does_nothing(self):
        Path(self.path).write_text("{broken\n", encoding="utf-8")
        got = self.tick(found=facts([job()]))
        self.assertEqual((got.reason, self.calls), ("ledger", []))
        self.assertTrue(got.detail)
        self.assertNotIn("broken", got.message + got.detail)
        for path in (None, 7, "", b"x"):
            self.assertEqual(tick(path, NOW, facts(), focus("active"), self.outputs(), None).reason, "ledger")

    def test_neg_refused_plan_is_a_refusal(self):
        self.urgent()
        with mock.patch.object(attn_plan, "plan", return_value=attn_plan.Refusal("too_many")):
            self.assertEqual(self.tick(), Refusal("plan", "too_many"))
        self.assertEqual(self.calls, [])

    def test_neg_no_exception_escapes_and_no_text_leaks(self):
        self.urgent()
        with mock.patch.object(attn_plan, "plan", side_effect=ValueError("private")):
            got = self.tick()
        self.assertEqual(got, Refusal("internal"))
        self.assertNotIn("private", got.message)
        self.assertEqual({Refusal(reason).message for reason in attn_run.REASONS}, set(attn_run.REASONS.values()))


class QuotaTest(LiveWorld):
    """KNOWN (review of E3EVENTS1): expiry on the unrounded reset, a key that is steady around second 30."""

    def test_reset_that_moves_around_second_30_is_told_once(self):
        reset = NOW + 3600
        for n, second in enumerate((29, 31, 30, 29)):
            got = self.tick(NOW + n, found=facts(usage=97, reset=when(reset + second)))
            self.assertEqual(len(got.raised), 1 if n == 0 else 0)
        self.assertEqual(self.calls, ROUTE)
        self.assertEqual(len(self.tick(NOW + 9, found=facts(usage=97, reset=when(reset + 200))).raised), 1)

    def test_neg_two_passes_at_once_raise_one_quota_alert(self):
        near = [facts(usage=97, reset=when(NOW + 3600 + second)) for second in (29, 31)]
        inner = []

        def ring(_):
            inner.append(self.tick(found=near[1]))
            return True
        self.answer["ring"] = ring
        real = attn_events.quota_event

        def quota(*args, **known):  # the outer pass has read which ids are known; now another one comes
            if not inner:
                inner.append(None)
                inner.append(self.tick(found=near[1]))
            return real(*args, **known)
        with mock.patch.object(attn_events, "quota_event", side_effect=quota):
            self.tick(found=near[0])
        self.assertEqual((self.calls, len(self.ledger())), (ROUTE, 1))
        self.assertEqual(inner[1:], [Refusal("busy")] * 2)

    def test_neg_expiry_uses_the_unrounded_reset(self):
        def quota(seconds):
            return attn_events.quota_event(97, when(NOW + seconds), False, NOW)
        self.assertIsInstance(quota(1), attn_events.Event)  # rounds down to NOW, but is still ahead
        self.assertNotIsInstance(quota(-1), attn_events.Event)

    def test_neg_known_ids_must_be_words(self):
        for raised in (None, "abc", 7, [1], {"a": 1}, [None]):
            with self.subTest(raised=repr(raised)):
                self.assertEqual(attn_events.quota_event(97, RESET, False, NOW, raised=raised),
                                 attn_events.Refusal("bad_ids"))
        self.assertEqual(attn_events.run_events([], NOW, waiting="r1"), attn_events.Refusal("bad_ids"))


class TodayTest(LiveWorld):
    """E3SERVICE1, the points (a) to (c) of FUATTN1: absent outputs, facts that no longer hold, rows a second ahead."""

    def run_alert(self, state=RunState.NEEDS_INPUT, waiting=()):
        """The run r1 is told once, a minute before NOW. Returns the key of its alert."""
        self.tick(NOW - 30, found=facts(runs=[work_run(state)], waiting=waiting))
        key, = self.ledger()
        self.assertEqual(self.ledger()[key].state, "open")
        return key

    def state_after(self, found, now=NOW):
        got = self.tick(now, found=found)
        self.assertFalse([p for p in got.problems if p.startswith("close:")])
        return next(iter(self.ledger().values())).state

    # (a) an output that is not configured

    def test_neg_telegram_that_is_off_is_named_once_and_not_sent_hours_later(self):
        self.urgent("run_blocked:r1:1", tier="B")
        first = self.tick(place="away", send=None)
        self.assertEqual(first.problems, ("telegram:no_output",))
        second = self.tick(NOW + 60, place="away", send=None)
        later = self.tick(NOW + 3 * 3600, place="away")
        self.assertNotIn("telegram:no_output", second.problems + later.problems)
        self.assertNotIn("telegram", self.calls)

    def test_neg_telegram_that_is_off_does_not_wake_the_loop_each_minute(self):
        self.urgent("run_blocked:r1:1", tier="B")
        got = self.tick(place="away", send=None)
        self.assertFalse(got.wake_at is not None and got.wake_at <= NOW + 60, got.wake_at)

    def test_neg_missing_chat_id_is_not_an_absent_output(self):
        self.urgent()
        self.tick(send=self.outputs().send, chat_id=None)
        self.assertFalse([n for name, n, _ in self.ledger()[A].released if name == "telegram" and n >= attn_run.TRIES])
        self.assertEqual(self.ledger()[A].given_up, {})

    def test_neg_a_pass_that_ends_around_a_give_up_leaves_nothing_or_all_of_it(self):
        real, key = attn_ledger._commit, "run_blocked:r1:1"
        for after in (False, True):
            with self.subTest(after=after):
                self.setUp()
                self.urgent(key, tier="B")

                def dies(path, record, *more, after=after):
                    if record.get("step") != "telegram":
                        return real(path, record, *more)
                    if after:
                        real(path, record, *more)
                    raise SystemExit(3)
                with mock.patch.object(attn_ledger, "_commit", dies), self.assertRaises(SystemExit):
                    self.tick(place="away", send=None)
                attn_run._PENDING.clear()  # the process is gone and its memory with it
                self.assertEqual(self.telegram_lines(), ["given_up"] * after)
                for later in (60, 120, 3600):
                    self.tick(NOW + later, place="away", send=None)
                self.tick(NOW + 7200, place="away")  # Telegram is set up now: what was given up stays so
                self.assertEqual((self.telegram_lines(), self.calls.count("telegram")), (["given_up"], 0))
                counts = attn_ledger.daily(self.ledger(), NOW - 1, NOW + 86400)
                self.assertEqual((counts["steps"]["B"]["telegram"], counts["raised"]["B"]), (0, 1))

    def telegram_lines(self):
        """The events of the ledger that name the telegram step, in order."""
        rows = map(json.loads, Path(self.path).read_text(encoding="utf-8").splitlines())
        return [row["event"] for row in rows if row.get("step") == "telegram"]

    def test_neg_a_give_up_that_is_not_recorded_is_named_and_asked_again(self):
        self.urgent()
        for name, value in (("give_up_step", attn_ledger.Refused("locked")), ("give_up_step", OSError("private")),
                            ("give_up_step", None)):
            how = {"side_effect": value} if isinstance(value, Exception) else {"return_value": value}
            with self.subTest(name, value=repr(value)), mock.patch.object(attn_ledger, name, **how):
                got = self.tick(ring=None, toast=None, send=None)
                self.assertTrue([p for p in got.problems if p.startswith("telegram:") and p != "telegram:no_output"],
                                got.problems)
                self.assertNotIn("private", repr(got))
                self.assertLessEqual(got.wake_at, NOW + attn_plan.RECHECK_S)

    # (b) an alert whose fact no longer holds

    def test_neg_a_decision_that_was_given_is_not_told_at_ten(self):
        for state in (RunState.NEEDS_INPUT, RunState.BLOCKED_BUDGET):
            with self.subTest(state):
                self.setUp()
                key = self.run_alert(state)
                self.calls.clear()
                self.assertEqual(self.state_after(facts(runs=[work_run(RunState.BUILDING, at=NOW - 5)])), "over")
                self.assertEqual((self.calls, set(self.ledger())), ([], {key}))

    def test_neg_a_run_closes_nothing_when_nobody_knows(self):
        other = work_run(RunState.BUILDING, id="r2")
        broken = work_run(RunState.BUILDING)
        object.__setattr__(broken, "state", "x")
        for name, found in (
                ("still holds", facts(runs=[work_run(RunState.NEEDS_INPUT)])),
                ("not in the facts", facts(runs=[other])),
                ("no runs at all", facts()),
                ("unreadable row", facts(runs=[broken])),
                ("one of two rows unreadable", facts(runs=[work_run(RunState.BUILDING), broken])),
                ("waiting unknown", facts(runs=[work_run(RunState.BUILDING)], waiting=None)),
                ("runs refused", Facts([], "x", (), 10, RESET, False)),
                ("waiting refused", facts(runs=[work_run(RunState.BUILDING)], waiting="x"))):
            with self.subTest(name):
                self.setUp()
                self.run_alert()
                self.assertEqual(self.state_after(found), "open")

    def test_a_blocked_run_closes_also_when_waiting_is_unknown(self):
        self.run_alert(RunState.BLOCKED_BUDGET)
        self.assertEqual(self.state_after(facts(runs=[work_run(RunState.BUILDING)], waiting=None)), "over")

    def test_a_quota_that_was_reset_is_closed(self):
        for name, found, now, want in (
                ("fresh and low", facts(usage=10), NOW + 60, "over"),
                ("another window", facts(usage=97, reset=when(NOW + 9 * 3600)), NOW + 60, "over"),
                ("reset passed, stale", facts(usage=97, stale=True), NOW + 3700, "over"),
                ("reset passed, now told a little later", facts(usage=97, reset=when(NOW + 3630)), NOW + 3610, "over"),
                ("still at the limit", facts(usage=97), NOW + 60, "open"),
                ("stale before the reset", facts(usage=10, stale=True), NOW + 60, "open"),
                ("unreadable number", facts(usage="x"), NOW + 60, "open")):
            with self.subTest(name):
                self.setUp()
                self.tick(found=facts(usage=97))
                key, = self.ledger()
                self.tick(now, found=found)
                self.assertEqual(self.ledger()[key].state, want)

    def test_neg_only_open_b_alerts_are_closed(self):
        key = f"quota_limit:{NOW - 60}"
        for tier, want in (("A", "open"), ("C", "open"), ("B", "over")):
            with self.subTest(tier):
                self.setUp()
                self.urgent(key, tier=tier, at=NOW - 600)
                self.tick()
                self.assertEqual(self.ledger()[key].state, want)

    def test_neg_an_alert_that_is_seen_is_not_closed_again(self):
        self.urgent(f"quota_limit:{NOW - 60}", tier="B", at=NOW - 600)
        self.assertIs(attn_ledger.mark_seen(self.path, f"quota_limit:{NOW - 60}", NOW - 30), True)
        with mock.patch.object(attn_ledger, "mark_over") as marked:
            self.tick()
        marked.assert_not_called()

    def test_neg_an_alert_that_is_not_closed_is_named_and_asked_again(self):
        self.urgent(f"quota_limit:{NOW - 60}", tier="B", at=NOW - 600)
        for reason, named in (("locked", True), ("already_seen", False), ("already_over", False)):
            with self.subTest(reason), mock.patch.object(attn_ledger, "mark_over",
                                                         return_value=attn_ledger.Refused(reason)):
                got = self.tick()
                self.assertEqual(f"close:{reason}" in got.problems, named)
                if named:
                    self.assertLessEqual(got.wake_at, NOW + attn_plan.RECHECK_S)
                self.assertEqual((got.steps, self.calls), ((), []))  # its fact is over: nothing is told in this pass
        self.tick(NOW + 60)
        self.assertEqual((self.ledger()[f"quota_limit:{NOW - 60}"].state, self.calls), ("over", []))

    def test_neg_an_alert_whose_fact_is_over_does_not_count_as_seen(self):
        self.tick(found=facts(usage=97))
        self.tick(NOW + 3700, found=facts(usage=97, stale=True))
        self.tick(NOW + 3760, found=facts(usage=97, stale=True))
        day = attn_ledger.daily(attn_ledger.load(self.path), NOW - 86400, NOW + 86400)
        self.assertEqual((day["seen"]["B"], day["over"]["B"], day["seen_after"]["B"]), (0, 1, []))

    def test_neg_only_alerts_about_runs_are_closed_by_the_runs(self):
        self.urgent("data_loss_risk:r1:1", tier="B", at=NOW - 60)
        self.tick(found=facts(runs=[work_run(RunState.BUILDING)]))
        self.assertEqual(self.ledger()["data_loss_risk:r1:1"].state, "open")

    def test_neg_an_absent_output_of_an_urgent_alert_is_named_once_while_he_is_told_elsewhere(self):
        self.urgent()
        found = [self.tick(NOW + 300 * n, send=None).problems for n in range(4)]
        self.assertEqual(found, [("telegram:no_output",), (), (), ()])

    def test_neg_an_urgent_alert_that_nobody_can_be_told_of_stays_named(self):
        self.urgent()
        self.tick(ring=None, toast=None, send=None)
        self.assertIn("telegram:given_up", self.tick(NOW + 300, ring=None, toast=None, send=None).problems)

    # (c) a row stamped a second after the pass began

    def test_neg_a_row_a_second_ahead_is_asked_for_again_and_told(self):
        for name, found in (("job", facts([job(ended=MS + 1000)])),
                            ("run", facts(runs=[work_run(RunState.NEEDS_INPUT, at=NOW + 1)]))):
            with self.subTest(name):
                self.setUp()
                got = self.tick(found=found)
                self.assertEqual((self.ledger(), got.wake_at), ({}, NOW + attn_plan.RECHECK_S))
                self.tick(got.wake_at, found=found)
                self.assertEqual(len(self.ledger()), 1)
                self.assertIn("ring", self.calls)

    # every record of a pass is dated by the one Clock of the pass

    def test_neg_no_record_of_a_pass_is_written_without_its_clock(self):
        tree = ast.parse(Path(attn_run.__file__).read_text(encoding="utf-8"))
        named = [node for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                 and isinstance(node.value, ast.Name) and node.value.id == "attn_ledger"]
        writers = {name for name, found in vars(attn_ledger).items() if inspect.isfunction(found)
                   and not name.startswith("_") and "at" in inspect.signature(found).parameters}
        used = {node.attr for node in named} & writers
        self.assertEqual(used, {"raise_alert", "plan_route", "claim_step", "release_step", "give_up_step", "mark_over"})
        self.assertFalse([node.attr for node in named if node.attr.startswith("_")])
        self.assertFalse([node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                          and (node.module or "").endswith("attn_ledger")])
        helped = {id(node.args[0]) for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_record"}
        for node in named:
            if node.attr in writers:
                with self.subTest(node.attr, line=node.lineno):
                    self.assertIn(id(node), helped)
                    self.assertIn("clock", inspect.signature(getattr(attn_ledger, node.attr)).parameters)

    def test_neg_an_acknowledgement_during_the_pass_does_not_turn_the_ledger_back(self):
        kinds = ("raised", "planned", "step", "released", "given_up", "over")
        real, spare, over = attn_ledger._commit, "data_loss_risk:spare", f"quota_limit:{NOW - 60}"
        for kind in kinds:
            with self.subTest(kind):
                self.setUp()
                self.answer["ring"] = False
                self.urgent(over, NOW - 600, "B")
                self.urgent(at=NOW - 30)
                self.urgent(spare, NOW - 30)
                written, clocks = [], []

                def commit(path, record, clock=None):
                    if record["event"] == kind and kind not in written:
                        written.append(kind)  # first: mark_seen comes through here too
                        self.assertIs(attn_ledger.mark_seen(self.path, spare, NOW + 20), True)
                    if record["event"] != "seen":
                        written.append(record["event"])
                        clocks.append(clock)
                    return real(path, record, clock)
                with mock.patch.object(attn_ledger, "_commit", commit):
                    self.tick(found=facts(usage=97), send=None)
                self.assertEqual(set(written), set(kinds))
                self.assertEqual((len(set(map(id, clocks))), type(clocks[0])), (1, attn_ledger.Clock))
                self.assertIs(attn_ledger.mark_seen(self.path, A, NOW + 300), True)
                rows = self.ledger()
                self.assertEqual({key for key, alert in rows.items() if alert.chain.back}, set())
                self.assertEqual((rows[over].state, rows[A].seen_after, rows[spare].seen_after), ("over", 330, 50))

    # what is written of the groups is what the reader takes

    def cut(self, groups, cap):
        path = Path(self.path).with_name("groups.json")
        with mock.patch.object(attn_run, "GROUPS_CAP", cap):
            self.assertIs(attn_run.save_groups(path, groups), True)
            self.assertLessEqual(path.stat().st_size, cap)
            return list(attn_run.load_groups(path).items())

    def test_neg_groups_over_the_cap_keep_the_newest_and_are_named_once(self):
        self.addCleanup(attn_run._GROUPS_CUT.clear)
        attn_run._GROUPS_CUT.clear()
        groups = {f"job_done:ş{n}:1": [f"job_done:ö{n}:1"] for n in range(4)}
        rows, whole = list(groups.items()), len(json.dumps(groups))
        self.assertEqual(self.cut(groups, whole), rows)
        self.assertEqual(self.tick().problems, ())
        with mock.patch.object(attn_run, "GROUPS_CAP", whole - 1), mock.patch.object(attn_run.os, "replace", side_effect=PermissionError):
            self.assertFalse(attn_run.save_groups(Path(self.path).with_name("groups.json"), groups))
        self.assertEqual(self.tick().problems, ())  # not written, so nothing was cut
        self.assertEqual(self.cut(groups, whole - 1), rows[1:])
        with attn_ledger.pass_lock(self.path):
            self.assertEqual(self.tick().reason, "busy")  # a pass that did not run names nothing
        self.assertEqual(self.tick().problems, ("groups:too_large",))
        self.assertEqual(self.cut(groups, whole // 2), rows[2:])
        self.assertEqual(self.tick().problems, ())
        self.assertEqual(self.cut({**groups, "job_done:big:1": ["x" * whole]}, whole), rows)  # one that never fits

    # a file of groups that cannot be read now is not an empty one

    def unread(self, path):
        """A start of the host while the file cannot be read."""
        self.addCleanup(attn_run._GROUPS_KEPT.clear)
        self.addCleanup(attn_run._GROUPS_LOST.clear)
        with mock.patch("builtins.open", side_effect=PermissionError):
            self.assertEqual(attn_run.load_groups(path), {})

    def test_read_error_never_empties_the_groups(self):
        path = Path(self.path).with_name("groups.json")
        old, new = {"job_done:a:1": ["job_done:b:1"], "job_done:c:1": ["job_done:d:1"]}, {"job_done:e:1": ["job_done:f:1"]}
        self.assertIs(attn_run.save_groups(path, old), True)
        before = path.read_bytes()
        self.unread(path)
        with mock.patch("builtins.open", side_effect=PermissionError):
            self.assertIs(attn_run.save_groups(path, new), False)  # still not readable: not written
        self.assertEqual((path.read_bytes(), list(path.parent.glob("*.tmp"))), (before, []))
        self.assertIs(attn_run.save_groups(path, new), True)
        self.assertEqual(json.loads(path.read_bytes()), {**old, **new})
        later = {"job_done:c:1": ["job_done:g:1"]}  # the host never saw the old rows; its own word is the newer one
        self.assertIs(attn_run.save_groups(path, later), True)
        self.assertEqual(json.loads(path.read_bytes()), {**old, **later})

    def test_neg_a_read_error_of_the_groups_is_named_once_and_said_until_it_is_read(self):
        path = Path(self.path).with_name("groups.json")
        self.assertIs(attn_run.groups_unread(path), False)
        self.assertEqual((attn_run.load_groups(path), attn_run.groups_unread(path)), ({}, False))  # no file: no groups
        self.assertNotIn("groups:not_read", self.tick().problems)
        self.assertIs(attn_run.save_groups(path, {"job_done:a:1": ["job_done:b:1"]}), True)
        for _ in range(2):
            self.unread(path)
            self.assertIs(attn_run.groups_unread(path), True)
        self.assertEqual([list(self.tick().problems).count("groups:not_read") for _ in range(3)], [1, 0, 0])
        self.assertEqual(attn_run.load_groups(path), {"job_done:a:1": ["job_done:b:1"]})
        self.assertIs(attn_run.groups_unread(path), False)

    def test_neg_the_time_is_asked_under_the_lock_of_the_pass(self):
        held = []

        def clock():
            with attn_ledger.pass_lock(self.path) as mine:
                held.append(mine)
            return NOW
        self.assertIsInstance(self.tick(now=clock), attn_run.Result)
        self.assertEqual(held, [attn_ledger.Refused("busy")])

    def test_groups_that_were_read_or_are_not_there_are_written_as_given(self):
        path, new = Path(self.path).with_name("groups.json"), {"job_done:e:1": ["job_done:f:1"]}
        for damage in (None, b"", b"{", b"\xff", b"[]"):
            with self.subTest(damage=damage):
                self.assertIs(attn_run.save_groups(path, {"job_done:a:1": ["job_done:b:1"]}), True)
                self.unread(path)
                if damage is None:
                    path.unlink()
                else:
                    path.write_bytes(damage)
                self.assertIs(attn_run.save_groups(path, new), True)
                self.assertEqual(attn_run.load_groups(path), new)
        self.unread(path)
        self.assertEqual(attn_run.load_groups(path), new)  # a start that read it: its rows are the host's again
        self.assertIs(attn_run.save_groups(path, {}), True)
        self.assertEqual(attn_run.load_groups(path), {})


if __name__ == "__main__":
    unittest.main()
