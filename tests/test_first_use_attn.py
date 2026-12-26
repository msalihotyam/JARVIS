"""FUATTN1: the first use of the attention modules together, from real facts to what Salih would get.

Real: job_sources, work_ledger, board, the attn_* modules, talk_redact, telegram_out and
telegram_client. Fake: the clock, the screen, the outputs at the PC and the network. TEMP files only.
"""
import json
from types import SimpleNamespace

from jarvis import attn_ledger, attn_tg, attn_tiers, job_sources, job_stop, talk_redact
from jarvis.attn_run import Facts, tick
from jarvis.face import board
from jarvis.telegram_client import TelegramClient
from jarvis.work_ledger import RunSize, RunState, WorkRun, advance_run
from tests import test_attn_run as engine
from tests.test_attn_events import NOW, when
from tests.test_job_stop import FakeStore
from tests.test_telegram_client import CHAT, TOKEN, FakeTransport, http_error, ok

HOUR = 3600
NIGHT = NOW + 14 * HOUR  # NOW is noon in Istanbul: 02:00
MORNING = NOW + 22 * HOUR  # 10:00


class Journey(engine.LiveWorld):
    """The loop of E3LOOP1: a pass when a fact is new and at every ``wake_at`` it was given."""

    def setUp(self):
        super().setUp()
        self.wall = NOW - 60.0
        store = job_stop.make_engine(FakeStore(), 5.0, clock=lambda: 1.0)
        self.sources = job_sources.Sources(store, lambda: self.wall)
        self.runs, self.waiting = [], []
        self.pano = {"updated": when(NOW).isoformat(), "usage": {"pct": 40, "reset_at": when(NOW + 30 * HOUR).isoformat()}}
        self.network = FakeTransport(*(ok({}) for _ in range(20)))
        self.problems = []
        self.dora = lambda alert_id: False  # the caller knows: none of these is about Dora

    def job(self, good, at=NOW - 5, kind="work_run"):
        self.wall = float(at)
        name = self.sources.begin(kind, "gizli iş adı", stoppable=False)
        self.sources.end(name, good)

    def run_in(self, *states, at=NOW - 30, size=RunSize.LARGE):
        run = WorkRun("run-7", RunState.PLANNING, when(NOW - 900), when(NOW - 900), size)
        for state in states:
            run = advance_run(run, state, at=when(at))
        self.runs = [run]

    def usage(self, now):
        path = self.path + ".pano.json"
        with open(path, "w", encoding="utf-8") as out:
            json.dump(self.pano, out)
        folder = engine.Path(path).parent
        return board.read(path, when(now), pano_dir=folder)

    def go(self, now=NOW, place="active", telegram=True):
        """One pass with what the sources say just now."""
        self.wall = float(now)
        self.pano["updated"] = when(now).isoformat()
        seen = self.usage(now)
        facts = Facts(self.sources.jobs(), self.runs, self.waiting, seen.usage_pct, seen.reset_at, seen.stale)
        client = TelegramClient(lambda: TOKEN, CHAT, transport=self.network)
        changes = {"chat_id": CHAT, "redact": talk_redact.redact, "send": client.call}
        if not telegram:
            changes = dict.fromkeys(changes)
        got = tick(self.path, now, facts, engine.focus(place), self.outputs(**changes), self.dora, self.MODE)
        self.assertIsInstance(got, engine.attn_run.Result)
        self.problems += got.problems
        return got

    def until(self, got, end, place="active", telegram=True):
        """Follow the wakes up to ``end``; the times at which something was told."""
        told = []
        for _ in range(500):
            now = got.wake_at
            if now is None or now > end:
                return told
            got = self.go(now, place, telegram)
            told += [(now, step.channel) for step in got.steps]
        self.fail("the loop does not come to rest")

    def heard(self):
        """What came out at the PC: (output, sentence)."""
        shown = [name for name in self.calls if name != "telegram"]
        return list(zip(shown, [notice.text for notice in self.notices], strict=True))

    def phone(self):
        return [json.loads(request.data)["text"] for request, _ in self.network.calls]


class AtThePcTest(Journey):
    def test_finished_job_rings_once_and_is_in_the_summary(self):
        self.job(True)
        got = self.go()
        text = "Bir iş tamamlandı."
        self.assertEqual(sorted(self.heard()), [("ring", text), ("summary", text)])
        self.assertEqual((self.phone(), self.problems, got.wake_at), ([], [], None))
        self.assertEqual(self.go(NOW + 60).steps, ())

    def test_failed_job_says_that_it_failed(self):
        self.job(False)
        self.go()
        text = "Bir iş başarısız oldu."
        self.assertEqual(sorted(self.heard()), [("ring", text), ("summary", text)])
        self.assertEqual(self.problems, [])

    def test_run_that_waits_for_approval_rings_shows_a_toast_and_reaches_the_phone(self):
        self.run_in(RunState.AWAITING_APPROVAL)
        got = self.go()
        text = "Bir çalışma kararını bekliyor."
        self.assertEqual((self.heard(), self.phone()), ([("ring", text), ("toast", text)], [text]))
        self.assertEqual((self.problems, got.wake_at), ([], None))

    def test_run_whose_result_only_salih_can_check_is_told(self):
        self.run_in(RunState.BUILDING, RunState.ACCEPTING, size=RunSize.SMALL)
        self.assertEqual(self.go().steps, ())  # its checks still run
        self.waiting = ["run-7"]
        self.go(NOW + 10)
        self.assertEqual(self.phone(), ["Bir çalışma kararını bekliyor."])

    def test_second_question_of_the_same_run_is_told_again(self):
        self.run_in(RunState.AWAITING_APPROVAL)
        self.go()
        self.runs = [advance_run(self.runs[0], RunState.BUILDING, at=when(NOW + 60))]
        self.assertEqual(self.go(NOW + 60).steps, ())
        self.runs = [advance_run(self.runs[0], RunState.NEEDS_INPUT, at=when(NOW + 120))]
        self.go(NOW + 120)
        self.assertEqual(len(self.phone()), 2)

    def test_quota_limit_is_told_once_until_the_next_reset(self):
        self.pano["usage"] = {"pct": 96.5, "reset_at": when(NOW + HOUR).isoformat()}
        self.go()
        self.assertEqual(self.phone(), ["Kota sınırına gelindi."])
        self.pano["usage"]["reset_at"] = when(NOW + HOUR + 31).isoformat()  # the same reset, read again
        self.assertEqual(self.go(NOW + 120).steps, ())
        self.pano["usage"]["reset_at"] = when(NOW + 6 * HOUR).isoformat()
        self.go(NOW + 2 * HOUR)
        self.assertEqual((len(self.phone()), self.problems), (2, []))

    def test_job_that_ends_in_the_second_of_the_pass_is_not_lost(self):
        self.wall = NOW + 0.7
        self.sources.end(self.sources.begin("work_run", "x", stoppable=False), True)
        self.go()
        self.assertEqual((len(self.heard()), self.problems), (2, []))


class AwayTest(Journey):
    def test_away_decision_goes_to_the_phone_only(self):
        self.run_in(RunState.AWAITING_APPROVAL)
        got = self.go(place="away")
        self.assertEqual((self.heard(), self.phone()), ([], ["Bir çalışma kararını bekliyor."]))
        self.assertEqual((self.until(got, NOW + 3 * HOUR, "away"), self.problems), ([], []))

    def test_away_finished_job_waits_in_the_summary(self):
        self.job(True)
        got = self.go(place="away")
        self.assertEqual((self.heard(), self.phone()), ([("summary", "Bir iş tamamlandı.")], []))
        self.assertEqual(self.until(got, NOW + 900, "away"), [])

    def test_no_command_since_start_must_be_answered_with_an_age(self):
        """command_age_ms None = could not be read: held. An age since the start of the service: away."""
        self.run_in(RunState.AWAITING_APPROVAL)
        idle = (False, 5, 10**7, None)
        with engine.mock.patch.dict(engine.PLACES, {"no answer": idle, "since start": (*idle[:3], 10**7)}):
            self.assertEqual((self.go(place="no answer").focus, self.phone()), ("unknown", []))
            self.assertEqual((self.go(NOW + 60, "since start").focus, len(self.phone())), ("away", 1))


class MeetingTest(Journey):
    def test_meeting_holds_everything_and_tells_it_after_the_meeting(self):
        self.run_in(RunState.AWAITING_APPROVAL)
        self.job(True)
        got = self.go(place="meeting")
        self.assertEqual((self.heard(), self.phone()), ([("summary", "Bir iş tamamlandı.")], []))
        self.assertEqual(self.until(got, NOW + 600, "meeting"), [])
        self.go(NOW + 601)
        self.assertEqual([name for name, _ in self.heard()].count("toast"), 1)
        self.assertEqual((len(self.phone()), self.problems), (1, []))

    def test_urgent_in_a_meeting_makes_no_sound(self):
        self.urgent()
        self.go(place="meeting")
        self.assertEqual([notice.sound for notice in self.notices if notice.sound], [])
        self.assertEqual(self.phone(), [attn_tiers.alert_for("data_loss_risk", False).text])


class NightTest(Journey):
    def test_night_is_silent_and_the_morning_tells_it_once(self):
        self.job(True, NIGHT + 60)
        self.run_in(RunState.AWAITING_APPROVAL, at=NIGHT + 60)
        self.pano["usage"] = {"pct": 97, "reset_at": when(MORNING + HOUR).isoformat()}
        got = self.go(NIGHT + 120)
        self.assertEqual((self.heard(), self.phone()), ([("summary", "Bir iş tamamlandı.")], []))
        told = self.until(got, MORNING + HOUR // 2)
        self.assertEqual({at for at, _ in told}, {MORNING})
        self.assertEqual(sorted(self.phone()), ["Bir çalışma kararını bekliyor.", "Kota sınırına gelindi."])
        self.assertEqual([name for name, _ in self.heard()].count("ring"), 3)
        self.assertEqual(self.problems, [])

    def test_last_second_before_the_night_still_rings(self):
        self.job(True, NIGHT - 2)
        self.go(NIGHT - 1)
        self.assertIn(("ring", "Bir iş tamamlandı."), self.heard())

    def test_urgent_at_night_reaches_the_phone_every_five_minutes_until_seen(self):
        self.urgent(at=NIGHT + 60)
        got = self.go(NIGHT + 60, "away")
        told = self.until(got, NIGHT + 60 + 900, "away")
        self.assertEqual([at - NIGHT - 60 for at, _ in told], [300, 600, 900])
        self.assertIs(attn_ledger.mark_seen(self.path, engine.A, NIGHT + 1000), True)
        self.assertEqual(self.go(NIGHT + 1300, "away").steps, ())


class PhoneTest(Journey):
    def test_telegram_off_still_rings_and_says_why_the_phone_got_nothing(self):
        self.run_in(RunState.AWAITING_APPROVAL)
        self.go(telegram=False)
        self.assertEqual([name for name, _ in self.heard()], ["ring", "toast"])
        self.assertEqual((self.phone(), len(self.problems)), ([], 1))
        self.assertRegex(self.problems[0], "^telegram:")

    def test_every_sentence_passes_the_real_filter_and_the_real_client(self):
        for kind, row in attn_tiers.TABLE.items():
            for dora in (False, True):
                if row.tier not in attn_tg.TIERS:
                    continue
                with self.subTest(kind=kind, dora=dora):
                    self.network = FakeTransport(ok({}))
                    text = attn_tiers.alert_for(kind, dora).text
                    alert = attn_tg.Alert(f"{kind}:1", row.tier, text, dora, kind)
                    store = SimpleNamespace(claim=lambda key: True, release=lambda key: None)
                    call = TelegramClient(lambda: TOKEN, CHAT, transport=self.network).call
                    got = attn_tg.send_alert(alert, CHAT, talk_redact.redact, store, call, "live",
                                             sound=row.tier == "A")
                    self.assertEqual((getattr(got, "state", got), self.phone()), ("sent", [text]))

    def test_refused_message_is_sent_again_and_a_lost_answer_is_not(self):
        for answer, sent in ((http_error(403), 2), (TimeoutError(), 1)):
            with self.subTest(answer=repr(answer)):
                self.path += "x"
                self.network = FakeTransport(answer, ok({}))
                self.run_in(RunState.AWAITING_APPROVAL)
                got = self.go(place="away")
                self.until(got, NOW + HOUR, "away")
                self.assertEqual(len(self.phone()), sent)


class RestartTest(Journey):
    def test_restart_in_the_middle_of_the_night_loses_nothing_and_repeats_nothing(self):
        self.run_in(RunState.AWAITING_APPROVAL, at=NIGHT + 60)
        self.go(NIGHT + 120)
        engine.attn_run._PENDING.clear()  # a new process: only the ledger file is left
        self.sources = job_sources.Sources(job_stop.make_engine(FakeStore(), 5.0, clock=lambda: 1.0), lambda: self.wall)
        got = self.go(NIGHT + 7200)
        self.assertEqual((got.raised, got.steps, got.wake_at), ((), (), MORNING))
        self.go(MORNING)
        engine.attn_run._PENDING.clear()
        self.assertEqual(self.go(MORNING + 60).steps, ())
        self.assertEqual((len(self.phone()), self.problems), (1, []))
