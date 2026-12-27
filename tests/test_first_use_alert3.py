"""FUALERT2: the silent three-day trial of the alerts, walked through the host that service_host.build makes.

Every minute here is simulated: the clock, the screen and the conveyor's board file are the outer edge, all between them is
the real service (jobs, focus, plan, ledger, day summary). The alert loop's thread is left out; its pass is called by hand.
"""
import json
from collections import Counter
from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import attn_ledger, attn_service, telegram_client
from jarvis.face import port, service_host
from jarvis.face import local_service as ls
from tests import test_e3_service as e3
from tests import test_face_host_parity as parity_mod

STEP = 300
HOUR = 3600
DAY = 24 * HOUR
MIDNIGHT = e3.HOST_NOW - 11 * HOUR  # 00:00 in Istanbul, a Friday
WORK, AWAY, MEETING = (1000, False, 5), (10**7, True, 5), (1000, False, 2)
GOOD_DAY = ((10, WORK), (13, AWAY), (14, MEETING), (15, WORK), (23, AWAY))  # lunch at 13, a meeting at 14


def at(day, hour, minute=0):
    return MIDNIGHT + day * DAY + hour * HOUR + minute * 60


def iso(when):
    return datetime.fromtimestamp(when, timezone.utc).isoformat()


class Trial(e3.HostCase):
    """Salih's PC for some days: one root that outlives restarts, his presence, the conveyor's board."""

    def setUp(self):
        super().setUp()
        self.now, self.here, self.usage = at(0, 9), AWAY, (20, at(0, 18))
        self.run_, self.root, self.ended, self.steps, self.problems = None, None, [], [], []
        self.sent = []  # (body, when) of each message that left for Telegram
        self.shown = []  # (channel, alert id without its time) of each call that puts an alert on the screen
        settings = partial(parity_mod.service_config.ServiceConfig, telegram_enabled=True)
        make_root = parity_mod.make_root

        def one_root(case):
            self.root = self.root or make_root(case, board=None)
            return self.root

        for target, name, value in ((parity_mod, "make_root", one_root),
                                    (parity_mod, "service_config", NS(ServiceConfig=settings)),
                                    (attn_service.AttnService, "start", lambda _self: True),
                                    (service_host._Attention, "_ring", self.recorded("ring")),
                                    (service_host._Attention, "_toast", self.recorded("toast"))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def recorded(self, channel):
        """The real output, with each call noted: the view itself forgets an alert at the next changed()."""
        real = getattr(service_host._Attention, "_" + channel)

        def output(attention, notice):
            self.shown.append((channel, notice.alert_id.rsplit(":", 1)[0]))
            return real(attention, notice)
        return output

    def board(self):
        """What the conveyor writes: the plan's use and its finished slices, the newest first."""
        pct, reset = self.usage
        body = {"updated": iso(self.now), "usage": {"pct": pct, "reset_at": iso(reset)}, "lanes": [], "events": [
            {"kind": "bitti", "lane": lane, "status": status, "time": iso(when)} for when, lane, status in self.ended[::-1]]}
        (self.root / "build" / "pano" / ls.BOARD_NAME).write_text(json.dumps(body), encoding="utf-8")

    def send(self, _method, body):
        self.sent.append((body, self.now))
        return telegram_client.Ok({"message_id": len(self.sent)})

    def pc_on(self, mode="shadow"):
        tg = dict.fromkeys(service_host.TELEGRAM_KEYS)
        tg.update(client=NS(call=self.send), chat_id=4242, redact=lambda text: NS(flagged=False, text=text))
        focus = tuple((lambda i=i: self.here[i]) for i in range(3))
        self.run_ = self.up(mode, focus, wall=lambda: self.now, clock=lambda: float(self.now), day_interval=10**6,
                            tz=lambda _now: 180, telegram=lambda *_a: tg, phone_step=lambda *_a, **_k: None,
                            phone_interval=HOUR)
        self.run_.host._jobs._clock = lambda: self.now  # the host's own job list, on the simulated clock

    def pc_off(self):
        self.run_.host.stop(5.0)
        self.run_ = None

    def finish(self, lane, status="PASS"):
        self.ended.append((self.now, lane, status))

    def live(self, end, plan, cut=()):
        """The days go by in steps of five minutes; plan: (when, what happens). cut: the board stands still."""
        plan = sorted(plan, key=lambda item: item[0])
        while self.now <= end:
            while plan and plan[0][0] <= self.now:
                plan.pop(0)[1]()
            if self.run_ is not None:
                if not (cut and cut[0] <= self.now < cut[1]):
                    self.board()
                attention = self.run_.host._attention
                got, problems = attention._loop._pass(self.now)
                attention.changed()
                self.steps += [(self.now, step) for step in (got.steps if got else ())]
                self.problems += problems
                self.run_.host._day_tick()
            self.now += STEP

    def days(self, first, count, plan=GOOD_DAY):
        def sit(what):
            return lambda: setattr(self, "here", what)
        return [(at(day, hour), sit(what)) for day in range(first, first + count) for hour, what in plan]

    def ledger(self):
        return attn_ledger.load(self.root / "talk" / "state" / "attention.jsonl")

    def told(self, *channels):
        """(alert id without its time, channel, day, hour) of each alert that would have reached him."""
        return [(step.alert_id.rsplit(":", 1)[0], step.channel, (when - MIDNIGHT) // DAY, (when - MIDNIGHT) % DAY / HOUR)
                for when, step in self.steps if not channels or step.channel in channels]

    def count(self):
        return Counter(step.channel for _, step in self.steps)

    def quota(self, pct, reset):
        return lambda: setattr(self, "usage", (pct, reset))

    def on_screen(self):
        view = self.run_.host._service.view(port.LOCAL_DEVICE)
        return view.ring, view.alert

    def summaries(self):
        return [line["text"] for line in self.run_.host._log.read() if str(line.get("key")).startswith("reply:daysum-")]


class SilentTrialTests(Trial):
    """The four journeys. What he would have met is compared whole, so one alert more or less fails."""

    def test_ordinary_days_bring_nothing_at_lunch_in_a_meeting_at_night_or_twice(self):
        self.pc_on()
        self.live(at(2, 9), self.days(0, 2) + [
            (at(0, 11, 30), lambda: self.finish("A")), (at(0, 13, 20), lambda: self.finish("B")),  # B: he is at lunch
            (at(0, 14, 20), lambda: self.finish("C")),  # he is in a meeting
            (at(0, 16), self.quota(97, at(0, 18))), (at(0, 18), self.quota(3, at(2, 23))),  # the window renews
            (at(0, 20), lambda: (self.pc_off(), self.pc_on())),  # a restart
            (at(1, 11), lambda: self.finish("D")),
            (at(1, 23, 30), self.pc_off), (at(2, 8), self.pc_on)], cut=(at(0, 17), at(0, 17, 10)))
        self.assertEqual([("job_done:conv:A", "ring", 0, 11.5), ("job_done:conv:A", "summary", 0, 11.5),
                          ("job_done:conv:C", "ring", 0, 15.0), ("job_done:conv:C", "summary", 0, 15.0),  # B and C as one
                          ("quota_limit", "ring", 0, 16.0), ("quota_limit", "toast", 0, 16.0),
                          ("quota_limit", "telegram", 0, 16.0),
                          ("job_done:conv:D", "ring", 1, 11.0), ("job_done:conv:D", "summary", 1, 11.0)], self.told())
        self.assertEqual([], self.problems)
        self.assertEqual(["Bugün 3 iş: 3 bitti\n• A — bitti\n• B — bitti\n• C — bitti", "Bugün 1 iş: 1 bitti\n• D — bitti"],
                         self.summaries())

    def test_a_failed_job_and_a_full_quota_are_each_told_once_and_the_night_stays_quiet(self):
        e3.ladder_live(self)
        self.pc_on("live")
        self.live(at(1, 12), self.days(0, 2) + [
            (at(0, 11), lambda: self.finish("BAD1", "FAIL")),
            (at(0, 13, 30), self.quota(97, at(0, 18))), (at(0, 17, 55), self.quota(5, at(2, 2))),  # full while he is away
            (at(1, 3), lambda: self.finish("BAD2", "FAIL"))])
        self.assertEqual([("job_failed:conv:BAD1", "ring", 0, 11.0), ("job_failed:conv:BAD1", "summary", 0, 11.0),
                          ("quota_limit", "telegram", 0, 13.5),
                          ("job_failed:conv:BAD2", "ring", 1, 10.0), ("job_failed:conv:BAD2", "summary", 1, 10.0)], self.told())
        self.assertEqual([("Kota sınırına gelindi.", True, at(0, 13, 30))],
                         [(body["text"], body["disable_notification"], when) for body, when in self.sent])
        self.assertEqual([("ring", "job_failed:conv:BAD1"), ("ring", "job_failed:conv:BAD2")], self.shown)
        ring, alert = self.on_screen()
        self.assertEqual(("needs_you", "Bir iş başarısız oldu."), (ring, alert["text"]))
        self.assertEqual([], self.problems)

    def test_three_silent_days_show_and_send_nothing_and_the_ledger_alone_gives_their_summary(self):
        self.pc_on()
        self.usage = (20, at(4, 0))
        seen = []
        self.live(at(2, 23), self.days(0, 3) + [
            (at(0, 11), lambda: self.finish("A")), (at(1, 12), lambda: self.finish("BAD", "FAIL")),
            (at(1, 16), self.quota(97, at(1, 20))), (at(1, 19, 55), self.quota(5, at(4, 0))),
            (at(2, 15), lambda: self.finish("B"))] + [
            (at(day, hour, 5), lambda: seen.append(self.on_screen())) for day in range(3) for hour in (11, 12, 16)])
        self.assertEqual([], self.shown)
        self.assertEqual([("idle", None)] * 9, seen)
        self.assertEqual([], self.sent)
        self.assertNotIn("Görmediğin uyarılar", "\n".join(self.summaries()))
        ledger = self.ledger()  # from here on only the file speaks
        days = [attn_ledger.daily(ledger, at(day, 0), at(day + 1, 0)) for day in range(3)]
        self.assertEqual([(0, 1), (1, 1), (0, 1)], [(day["raised"].get("B", 0), day["raised"].get("C", 0)) for day in days])
        told = Counter(name for alert in ledger.values() for name, _ in alert.steps)
        self.assertEqual({"ring": 4, "summary": 3, "toast": 1, "telegram": 1}, told)
        self.assertEqual(self.count(), told)

    def test_the_real_mode_with_its_own_ledger_starts_without_the_alerts_of_the_trial(self):
        self.usage = (20, at(9, 0))
        self.pc_on()
        self.live(at(2, 22), self.days(0, 3) + [
            (at(0, 11), lambda: self.finish("OLD1")), (at(0, 12), lambda: self.finish("OLD2", "FAIL")),
            (at(1, 11), lambda: self.finish("OLD3"))])
        self.assertEqual({"ring": 3, "summary": 3}, self.count())  # the trial had something to flood with
        self.pc_off()
        state = self.root / "talk" / "state"
        for path in list(state.glob("attention*")):  # attn_run: a mode that sends starts with another ledger file
            path.rename(state / ("trial_" + path.name))
        self.steps, self.now = [], at(3, 10)
        e3.ladder_live(self)
        self.pc_on("live")
        self.live(at(3, 15, 55), self.days(3, 1))
        self.assertEqual(([], [], ("idle", None)), (self.told(), self.sent, self.on_screen()))
        self.live(at(3, 22), [(at(3, 16), lambda: self.finish("NEW"))])
        self.assertEqual([("job_done:conv:NEW", "ring", 3, 16.0), ("job_done:conv:NEW", "summary", 3, 16.0)], self.told())
        self.assertTrue(self.summaries()[-1].endswith("• NEW — bitti\nGörmediğin uyarılar:\n• Bir iş tamamlandı."))
