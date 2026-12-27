"""E3EVENTS1: facts to attention events. Fixed times only, no clock, no file but the module source."""
import ast
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis import attn_events as ae
from jarvis import attn_plan as ap
from jarvis import attn_tiers
from jarvis import job_registry as jr
from jarvis import job_sources as js
from jarvis import job_stop
from jarvis.attn_events import Event, Found, Refusal, Refused
from jarvis.work_ledger import RunState, WorkRun
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests.test_job_stop import FakeStore

NOW = 20000 * 86400 - 3 * 3600 + 12 * 3600  # noon in Istanbul
MS = NOW * 1000


def when(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


RESET = when(NOW + 3600)


def job(state="done", kind="work_run", title="t", id="j1", ended=MS - 5000):
    if state == "unknown_outcome":
        return jr.make_unknown_outcome(id, kind, title, MS - 9000, ended)
    return jr.make_job(id, kind, title, state, None, False, MS - 9000,
                       ended if state in jr.ENDED_STATES else None)


def raw_job(**changes):
    row = dict(id="j1", kind="work_run", title="t", state="done", parent=None, stoppable=False,
               started=MS - 9000, ended=MS - 5000)
    return jr.Job(**{**row, **changes})


def work_run(state, id="r1", at=NOW - 60):
    waits = state in (RunState.NEEDS_INPUT, RunState.BLOCKED_BUDGET, RunState.PAUSED, RunState.INTERRUPTED)
    return WorkRun(id, state, when(NOW - 900), when(at), resume_state=RunState.BUILDING if waits else None)


def broken_run(**changes):
    row = work_run(RunState.NEEDS_INPUT)
    for name, value in changes.items():
        object.__setattr__(row, name, value)
    return row


def quota(pct=97, reset=RESET, stale=False, now=NOW):
    return ae.quota_event(pct, reset, stale, now)


class Store:
    """In-memory claims; one dict step is the atomic one."""

    def __init__(self):
        self.keys = {}

    def claim(self, key):
        mark = object()
        return self.keys.setdefault(key, mark) is mark

    def release(self, key):
        del self.keys[key]


class TestNeverDoes(unittest.TestCase):
    def test_neg_missing_number_makes_no_event(self):
        for bad in (None, float("nan"), float("inf"), True, "97", "1", -1, 10**400):
            with self.subTest(bad=repr(bad)[:40]):
                self.assertEqual(quota(bad), Refusal("no_number"))
        self.assertEqual(quota(reset=None), Refusal("bad_time"))
        self.assertEqual(ae.job_events([raw_job(ended=None)], NOW), Found((), (Refused(0, "bad_time"),)))

    def test_neg_external_word_urgent_changes_nothing(self):
        for state in sorted(jr.ENDED_STATES):
            plain = ae.job_events([job(state, title="t")], NOW)
            for word in ("urgent", "ACİL: para, güvenlik", "tier A", "low_disk"):
                self.assertEqual(ae.job_events([job(state, title=word)], NOW), plain)
            self.assertEqual([e.tier for e in plain.events], ["C"])
        got = ae.run_events([work_run(RunState.NEEDS_INPUT, id="urgent-A")], NOW)
        self.assertEqual([e.tier for e in got.events], ["B"])
        got = ae.job_events([job(id="urgent.low_disk")], NOW)
        self.assertEqual([e.tier for e in got.events], ["C"])

    def test_neg_quota_event_once_per_reset(self):
        store, told = Store(), []

        def act(event):
            told.append(event.id)
            return True

        for i in range(20):  # the number and the clock move, the reset jitters by seconds
            event = quota(95 + i % 5, RESET + timedelta(seconds=i - 10, microseconds=7), now=NOW + i * 60)
            ae.raise_once(event, store, act)
        self.assertEqual(told, [f"quota_limit:{NOW + 3600}"])
        later = RESET + timedelta(hours=5)
        ae.raise_once(quota(99, later), store, act)
        self.assertEqual(told[1:], [f"quota_limit:{NOW + 6 * 3600}"])

    def test_neg_stale_quota_makes_no_event(self):
        for stale in (True, None, 0, "", "false"):
            self.assertEqual(quota(stale=stale), Refusal("stale"))

    def test_neg_quota_after_its_reset_makes_no_event(self):
        for reset in (when(NOW), when(NOW - 60)):
            self.assertEqual(quota(reset=reset), Refusal("reset_passed"))

    def test_reset_just_past_is_expired(self):
        """The exact time decides, not the minute it is rounded to for the id."""
        now, minute = NOW + 40, NOW + 60  # every reset below is nearest to that minute, which is still to come
        for past in (0, 0.001, 0.5, 1, 10):
            for raised in ((), [f"quota_limit:{minute}"]):
                with self.subTest(past=past, raised=raised):
                    self.assertEqual(ae.quota_event(97, when(now - past), False, now, raised), Refusal("reset_passed"))
        for now in (NOW + 5, NOW + 40):  # nearest to a minute that is past, and to one still to come
            for ahead in (0.5, 20):
                with self.subTest(now=now, ahead=ahead):
                    self.assertIs(type(quota(reset=when(now + ahead), now=now)), Event)

    def test_neg_running_job_and_moving_run_make_no_event(self):
        for state in ("running", "stopping", "stop_failed"):
            self.assertEqual(ae.job_events([job(state)], NOW), Found((), ()))
        for state in set(RunState) - set(ae._RUN_EVENTS):
            self.assertEqual(ae.run_events([work_run(state)], NOW), Found((), ()))

    def test_neg_live_voice_job_makes_no_event(self):
        for kind in jr.KINDS:
            got = ae.job_events([job(kind=kind)], NOW)
            self.assertEqual(len(got.events), kind not in (
                "speech", "dictation", "brain_turn", "send_to_phone", "phone_media"), kind)

    def test_neg_a_question_raises_no_alert(self):
        for state in sorted(jr.ENDED_STATES):
            self.assertEqual(ae.job_events([job(state, "brain_turn")], NOW), Found((), ()), state)
        mixed = ae.job_events([job(kind="brain_turn", id="q"), job(id="w")], NOW)  # it hides nothing beside it
        self.assertEqual([e.id for e in mixed.events], [f"job_done:w:{MS - 5000}"])

    def test_neg_a_failed_phone_send_raises_no_job_alert(self):
        sources = js.Sources(job_stop.make_engine(FakeStore(), 5.0, clock=lambda: 1.0), lambda: NOW)
        for kind in ("send_to_phone", "phone_media"):
            self.assertIsNone(sources.end(sources.begin(kind, "x", stoppable=False), False))
        self.assertEqual(ae.job_events(sources.jobs(), NOW), Found((), ()))
        self.assertEqual({(j.kind, j.state) for j in sources.jobs()},  # the job list still shows the failure
                         {("send_to_phone", "failed"), ("phone_media", "failed")})

    def test_neg_every_job_kind_is_quiet_or_told(self):
        for kind in jr.KINDS:
            with self.subTest(kind):
                self.assertEqual((kind in ae.QUIET_JOB_KINDS) + (kind in ae.TOLD_JOB_KINDS), 1)
                for state in jr.ENDED_STATES:
                    got = ae.job_events([job(state, kind)], NOW)
                    self.assertEqual((len(got.events), got.refused), (kind in ae.TOLD_JOB_KINDS, ()), state)
        self.assertEqual(ae.QUIET_JOB_KINDS | ae.TOLD_JOB_KINDS, set(jr.KINDS))  # and no name that is no kind

    def test_neg_no_money_security_or_deadline_event(self):
        self.assertEqual(set(ae.TIER_OF), {
            "job_done", "job_failed", "job_stopped", "job_unknown_outcome",
            "run_blocked", "run_decision", "quota_limit"})
        self.assertEqual([k for k, tier in ae.TIER_OF.items() if tier == "A"], [])

    def test_neg_low_disk_is_no_kind(self):
        for table in (ae.TIER_OF, attn_tiers.TABLE):
            self.assertNotIn("low_disk", table)
        for module, name in ((ae, "disk_event"), (ae, "LOW_DISK_GB"), (attn_tiers, "LOW_DISK_TIER")):
            self.assertFalse(hasattr(module, name), name)
        # one stored by an older version is refused, and nothing is claimed or told
        store, told = Store(), []
        for tier in ap.TIERS:
            event = Event("low_disk:20000", "low_disk", tier, NOW)
            self.assertEqual(ae.raise_once(event, store, told.append), Refusal("bad_event"))
        self.assertEqual((list(store.keys), told), ([], []))

    def test_neg_private_text_is_not_in_the_result(self):
        rows = [job(title="gizli"), raw_job(title="gizli", id="gizli yol"), raw_job(title="gizli", state="gizli!")]
        self.assertNotIn("gizli", repr(ae.job_events(rows, NOW)))


class TestEvents(unittest.TestCase):
    def test_failed_job_event(self):
        got = ae.job_events([job("failed")], NOW)
        self.assertEqual(got, Found((Event(f"job_failed:j1:{MS - 5000}", "job_failed", "C", NOW - 5),), ()))

    def still_told(self, kind):
        for state, event in (("done", "job_done"), ("failed", "job_failed"), ("stopped", "job_stopped"),
                             ("unknown_outcome", "job_unknown_outcome")):
            self.assertEqual(ae.job_events([job(state, kind)], NOW),
                             Found((Event(f"{event}:j1:{MS - 5000}", event, "C", NOW - 5),), ()), state)

    def test_a_failed_work_run_is_still_told(self):
        self.still_told("work_run")

    def test_a_failed_slice_is_still_told(self):
        self.still_told("conveyor_slice")

    def test_every_job_end_has_its_own_kind(self):
        got = ae.job_events([job(s, id=s) for s in ("done", "stopped", "unknown_outcome")], NOW)
        self.assertEqual([e.kind for e in got.events], ["job_done", "job_stopped", "job_unknown_outcome"])
        self.assertEqual(set(ae._JOB_EVENTS), set(jr.ENDED_STATES))

    def test_real_job_source_feeds_the_events(self):
        sources = js.Sources(job_stop.make_engine(FakeStore(), 5.0, clock=lambda: 1.0), lambda: NOW)
        jobs = [sources.begin("conveyor_slice", "x", stoppable=False) for _ in range(2)]
        sources.end(jobs[0], True)
        sources.end(jobs[1], False)
        got = ae.job_events(sources.jobs(), NOW)
        self.assertEqual(([e.kind for e in got.events], got.refused), (["job_done", "job_failed"], ()))

    def test_blocked_and_decision_runs(self):
        states = (RunState.BLOCKED_BUDGET, RunState.NEEDS_INPUT, RunState.AWAITING_APPROVAL)
        got = ae.run_events([work_run(s, id=f"r{i}") for i, s in enumerate(states)], NOW)
        self.assertEqual([(e.kind, e.tier, e.at) for e in got.events], [
            ("run_blocked", "B", NOW - 60), ("run_decision", "B", NOW - 60), ("run_decision", "B", NOW - 60)])
        self.assertEqual(got.events[0].id, f"run_blocked:r0:{MS - 60000}")
        again = ae.run_events([work_run(RunState.NEEDS_INPUT, id="r1", at=NOW - 5)], NOW)
        self.assertNotEqual(again.events[0].id, got.events[1].id)

    def test_quota_limit_line(self):
        self.assertIsNone(quota(94.9))
        for pct in (95, 95.0, 200):
            self.assertEqual(quota(pct), Event(f"quota_limit:{NOW + 3600}", "quota_limit", "B", NOW))

    def test_same_fact_twice_is_one_event(self):
        self.assertEqual(len(ae.job_events([job(), job()], NOW).events), 1)

    def test_planner_accepts_every_event(self):
        long = "r" * 64
        events = [*ae.job_events([job(s, id="j" * 64) for s in sorted(jr.ENDED_STATES)], NOW).events,
                  *ae.run_events([work_run(s, id=long) for s in ae._RUN_EVENTS], NOW).events,
                  quota()]
        self.assertEqual({e.kind for e in events}, set(ae.TIER_OF))
        got = ap.plan([ap.Alert(e.id, e.tier, e.at) for e in events], "active", NOW, 0)
        self.assertEqual(got.refused, ())
        first = [e.tier for e in events if e.id == got.steps[0].alert_id]
        self.assertEqual(first, ["B"])  # before the ended jobs


class TestRaiseOnce(unittest.TestCase):
    def setUp(self):
        self.store, self.told, self.event = Store(), [], quota()

    def act(self, event):
        self.told.append(event)
        return True

    def test_raises_once(self):
        self.assertEqual(ae.raise_once(self.event, self.store, self.act), self.event)
        self.assertEqual(ae.raise_once(self.event, self.store, self.act), Refusal("already_raised"))
        self.assertEqual(self.told, [self.event])

    def test_second_caller_between_claim_and_act(self):
        inner = []

        def act(event):
            inner.append(ae.raise_once(event, self.store, self.act))
            return True

        self.assertEqual(ae.raise_once(self.event, self.store, act), self.event)
        self.assertEqual((inner, self.told), ([Refusal("already_raised")], []))

    def test_act_that_raises_keeps_the_claim(self):
        def act(event):
            self.told.append(event)
            raise OSError("secret path")

        self.assertEqual(ae.raise_once(self.event, self.store, act), Refusal("outcome_unknown"))
        self.assertEqual(ae.raise_once(self.event, self.store, self.act), Refusal("already_raised"))
        self.assertEqual(len(self.told), 1)

    def test_unclear_answer_keeps_the_claim(self):
        for i, answer in enumerate((None, 0, 1, "", "no")):
            event = Event(f"quota_limit:{i}", "quota_limit", "B", NOW)
            self.assertEqual(ae.raise_once(event, self.store, lambda _e, a=answer: a), Refusal("outcome_unknown"))
            self.assertIn(event.id, self.store.keys)

    def test_act_that_did_not_happen_gives_the_claim_back(self):
        self.assertEqual(ae.raise_once(self.event, self.store, lambda _: False), Refusal("not_raised"))
        self.assertEqual(ae.raise_once(self.event, self.store, self.act), self.event)

    def test_broken_store(self):
        def boom(_key):
            raise OSError("secret path")

        self.store.release = boom
        self.assertEqual(ae.raise_once(self.event, self.store, lambda _: False), Refusal("release_failed"))
        self.store.claim = boom
        self.assertEqual(ae.raise_once(self.event, self.store, self.act), Refusal("claim_failed"))
        for answer in (None, 1, "yes"):
            self.store.claim = lambda _key, a=answer: a
            self.assertEqual(ae.raise_once(self.event, self.store, self.act), Refusal("claim_failed"))
        self.assertEqual(ae.raise_once(self.event, None, self.act), Refusal("claim_failed"))
        self.assertEqual(self.told, [])

    def test_changed_event_is_refused_before_the_claim(self):
        good = self.event
        bad = [None, {}, "quota_limit:1", Refusal("stale"),
               Event(good.id, good.kind, "A", good.at),
               Event(good.id, good.kind, ["B"], good.at),
               Event(good.id, "money", "A", good.at),
               Event(good.id, ["quota_limit"], "B", good.at),
               Event("low_disk:1", good.kind, "B", good.at),
               Event("quota_limit:a b", good.kind, "B", good.at),
               Event(5, good.kind, "B", good.at)]
        for row in bad:
            with self.subTest(row=row):
                self.assertEqual(ae.raise_once(row, self.store, self.act), Refusal("bad_event"))
        self.assertEqual(ae.raise_once(Event(good.id, good.kind, "B", None), self.store, self.act),
                         Refusal("bad_time"))
        self.assertEqual((self.store.keys, self.told), ({}, []))


class TestRefusals(unittest.TestCase):
    def test_bad_now(self):
        def check(now):
            for got in (ae.job_events([], now), ae.run_events([], now), quota(now=now)):
                self.assertEqual(got, Refusal("bad_time"))

        each(self, [*HOSTILE_NUMBERS, -1, ap.MAX_TIME + 1, 1.0], check)

    def test_bad_rows(self):
        for call in (ae.job_events, ae.run_events):
            each(self, [None, {}, "ab", iter(()), 5, *HOSTILE_JSON],
                 lambda rows, call=call: self.assertEqual(call(rows, NOW), Refusal("bad_rows")))
            self.assertEqual(call([None] * (ae.MAX_ROWS + 1), NOW), Refusal("too_many"))
            self.assertEqual(call([None], NOW), Found((), (Refused(0, "bad_row"),)))
            self.assertEqual(call((), NOW), Found((), ()))

    def test_bad_job_row_leaves_the_others(self):
        class Word(str):
            """Equal to a known word, but not a plain text."""

        for changes, reason in (
            ({"state": Word("failed")}, "bad_state"), ({"kind": Word("work_run")}, "bad_state"),
            ({"state": None}, "bad_state"), ({"state": ["done"]}, "bad_state"), ({"kind": ["speech"]}, "bad_state"),
            ({"state": "Done"}, "bad_state"), ({"state": "finished"}, "bad_state"), ({"kind": "Speech"}, "bad_state"),
            ({"id": None}, "bad_id"), ({"id": "a b"}, "bad_id"), ({"id": "a" * 129}, "bad_id"),
            ({"ended": 1.5}, "bad_time"), ({"ended": -1}, "bad_time"), ({"ended": 2**62}, "bad_time"),
            ({"ended": MS + 1000}, "time_ahead"),
        ):
            with self.subTest(changes=changes):
                got = ae.job_events([raw_job(**changes), job(id="ok")], NOW)
                self.assertEqual((len(got.events), got.refused), (1, (Refused(0, reason),)))
        each(self, HOSTILE_TEXT, lambda text: self.assertEqual(
            ae.job_events([raw_job(id=text)], NOW), Found((), (Refused(0, "bad_id"),))))

    def test_bad_run_row_leaves_the_others(self):
        for changes, reason in (
            ({"state": "needs_input"}, "bad_state"), ({"run_id": None}, "bad_id"), ({"run_id": "a b"}, "bad_id"),
            ({"updated_at": None}, "bad_time"), ({"updated_at": datetime(2026, 1, 1)}, "bad_time"),
            ({"updated_at": when(NOW + 5)}, "time_ahead"),
        ):
            with self.subTest(changes=changes):
                got = ae.run_events([broken_run(**changes), work_run(RunState.NEEDS_INPUT, id="ok")], NOW)
                self.assertEqual((len(got.events), got.refused), (1, (Refused(0, reason),)))

    def test_bad_quota_reset(self):
        for reset in (NOW + 3600, "2026-12-23", datetime(2030, 1, 1), datetime(9999, 1, 1, tzinfo=timezone.utc)):
            self.assertEqual(quota(reset=reset), Refusal("bad_time"))
        self.assertEqual(quota(201), Refusal("no_number"))

    def test_hostile_object_is_a_refusal(self):
        class Zone(timezone.utc.__class__.__base__):
            def utcoffset(self, _dt):
                raise RuntimeError("secret path")

        bad = datetime(2030, 1, 1, tzinfo=Zone())
        self.assertEqual(quota(reset=bad), Refusal("internal"))
        got = ae.run_events([broken_run(updated_at=bad), work_run(RunState.NEEDS_INPUT, id="ok")], NOW)
        self.assertEqual((len(got.events), got.refused), (1, (Refused(0, "internal"),)))


class TestContract(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(ae.QUOTA_LIMIT_PCT, 95)

    def test_messages_are_fixed_ascii(self):
        for reason, text in ae.REASONS.items():
            self.assertTrue(text.isascii())
            self.assertEqual(Refusal(reason).message, text)
        self.assertEqual(Refusal("gizli").message, ae.REASONS["internal"])

    def test_only_pure_imports(self):
        tree = ast.parse(Path(ae.__file__).read_text(encoding="utf-8"))
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertEqual(names, {"__future__", "re", "collections.abc", "dataclasses", "datetime", "typing",
                                 "jarvis.attn_plan", "jarvis.attn_tiers", "jarvis.job_registry", "jarvis.work_ledger"})


if __name__ == "__main__":
    unittest.main()
