"""E3RUN1: the attention engine with the real modules, a TEMP ledger and fake outputs. No clock, no network."""
import tempfile
import unittest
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
        self.assertEqual(attn_run.MODES, ("shadow",))
        for n, mode in enumerate(("live", "SHADOW", "", None, 1, ["shadow"], *HOSTILE_JSON)):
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
    """Opens the mode that production cannot reach, for the fake outputs only."""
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
        self.assertEqual(sorted(self.calls), sorted(ROUTE))
        self.assertEqual((self.took(got), got.problems), (["ring"], ()))
        self.assertEqual(self.took(inner[0]), ["toast", "telegram"])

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

    def test_neg_decision_told_on_the_phone_is_not_told_again_at_the_pc(self):
        found = facts(runs=self.runs(1))
        self.assertEqual(self.took(self.tick(place="away", found=found)), ["telegram"])
        self.assertEqual(self.tick(NOW + 60, found=found).steps, ())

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
        self.urgent(at=NOW + 3)
        got = self.tick()
        self.assertEqual((got.steps, got.problems), ((), ("plan:time_ahead",)))
        self.assertEqual(got.wake_at, NOW + attn_plan.RECHECK_S)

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


if __name__ == "__main__":
    unittest.main()
