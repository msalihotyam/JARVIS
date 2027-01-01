"""VXALERT1: attention_live of service.json takes the alert ladder out of the silent mode; everything else leaves it there.

On the host that service_host.build makes, with the real config reader; only the phone is a fake."""
import dataclasses
import json
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import attn_ledger, attn_plan
from jarvis.face import local_service, service_config, service_host
from tests import test_e3_service as e3

NIGHT = e3.HOST_NOW - 7 * 3600  # 04:00 in Istanbul
NOT_TRUE = ("absent", False, None, 1, 1.0, "true", "True", "live", [True], {"on": True})


def config(value):
    """The config that the real reader makes of a service.json with this attention_live ("absent": no such key)."""
    more = {} if value == "absent" else {"attention_live": value}
    return service_config.parse(json.dumps({"net": {"port": 47123}, **more}).encode("utf-8"))


class LiveCase(e3.HostCase):
    def phone(self):
        """Every ladder made from here on sends to this list instead of to Telegram."""
        sent, real = [], service_host._Attention
        fake = {"chat_id": 7, "redact": lambda text: NS(flagged=False, text=text),
                "client": NS(call=lambda *args, **more: sent.append((args, more)))}

        def made(root, parts, jobs, _tg, *more):
            return real(root, parts, jobs, fake, *more)

        patch = mock.patch.object(service_host, "_Attention", made)
        patch.start()
        self.addCleanup(patch.stop)
        return sent

    def made(self, value, live=False, **more):
        run = self.start(config=config(value), **{"attention_focus": e3.HERE, **more})
        run.ledger = run.root / "talk" / "state" / ("attention_live.jsonl" if live else "attention.jsonl")
        return run

    def passed(self, run):
        """One more whole pass of the loop."""
        loop = run.host._attention._loop
        before = loop.last
        run.host._attention.changed()
        self.assertTrue(e3.until(lambda: loop.last is not before and loop.last is not None), loop.problems)
        return loop.last


class SilentTest(LiveCase):
    def test_neg_absent_false_or_text_true_stays_silent(self):
        for value in NOT_TRUE:
            with self.subTest(value=value):
                sent = self.phone()
                run = self.made(value)
                self.urgent(run)
                self.assertEqual("shadow", self.passed(run).mode)
                self.assertFalse(run.host._attention.live)
                self.assertEqual([("idle", None)] * 2, [(view.ring, view.alert) for view in self.views(run)])
                self.assertEqual([], sent)
                self.assertFalse(run.ledger.with_name("attention_live.jsonl").exists())

    def test_neg_the_built_service_stays_silent_for_every_value_but_true(self):
        """The whole ladder on the built service, he is away: the phone is the only way to him, and it is never called."""
        called, real = [], service_host._Attention

        def call(*args, **_more):
            called.append(args)  # the ladder swallows what an output raises: the assert below says it
            raise AssertionError("the phone was called")
        fake = {"chat_id": 7, "redact": lambda text: NS(flagged=False, text=text), "client": NS(call=call)}
        with mock.patch.object(service_host, "_Attention", lambda root, parts, jobs, _tg, *more: real(root, parts, jobs, fake, *more)):
            for value in ("absent", False, "true", 1, "live"):
                with self.subTest(value=value):
                    run = self.made(value, attention_focus=e3.AWAY)
                    self.urgent(run, step="telegram")  # the silent ledger alone says "would be sent"
                    self.assertEqual(("shadow", False), (self.passed(run).mode, run.host._attention.live))
                    self.assertEqual([], called)
                    self.assertEqual([("idle", None)] * 2, [(view.ring, view.alert) for view in self.views(run)])
                    self.assertFalse(run.ledger.with_name("attention_live.jsonl").exists())
            run = self.made(True, live=True, attention_focus=e3.AWAY)  # the same phone is reached with true
            self.assertIs(True, attn_ledger.raise_alert(run.ledger, e3.ID, "A", e3.HOST_NOW))
            self.assertEqual("live", self.passed(run).mode)
            self.assertTrue(called)

    def test_neg_the_host_itself_takes_only_true(self):
        """Also a config that was not made by the reader: the host does not trust what looks like true."""
        for value in ("true", 1, [True]):
            with self.subTest(value=value):
                run = self.start(config=dataclasses.replace(config(False), attention_live=value), attention_focus=e3.HERE)
                self.assertFalse(run.host._attention.live)
                self.assertEqual("attention.jsonl", run.host._attention._ledger.name)

    def test_a_value_that_is_not_true_or_false_is_counted(self):
        for value in NOT_TRUE:
            with self.subTest(value=value):
                got = config(value)
                self.assertIs(False, got.attention_live)
                self.assertIs(value != "absent" and value is not False, got.attention_live_ignored)
        self.assertEqual((True, False), (config(True).attention_live, config(True).attention_live_ignored))


class LiveTest(LiveCase):
    def test_neg_between_02_and_10_only_the_phone_is_used(self):
        sent = self.phone()
        run = self.made(True, live=True, wall=lambda: NIGHT, attention_focus=e3.AWAY)  # he sleeps: nobody is at the PC
        self.assertIs(True, attn_ledger.raise_alert(run.ledger, e3.ID, "A", NIGHT))
        self.passed(run)
        self.assertEqual(1, len(sent))
        steps = {name for name, _ in attn_ledger.load(run.ledger)[e3.ID].steps}
        self.assertEqual({"telegram"}, steps)
        self.assertEqual([("idle", None)] * 2, [(view.ring, view.alert) for view in self.views(run)])

    def test_neg_no_alert_is_spoken_in_the_room(self):
        self.assertNotIn("voice", attn_plan.CHANNELS)
        self.phone()
        said = []
        run = self.made(True, live=True)
        with mock.patch.object(local_service.LocalService, "_say_row", lambda *args, **more: said.append(args)):
            self.urgent(run, step="toast")
            self.passed(run)
        self.assertEqual([], said)
        self.assertNotIn("voice", {name for name, _ in attn_ledger.load(run.ledger)[e3.ID].steps})

    def test_live_sends_one_urgent_line_to_the_fake_phone(self):
        sent = self.phone()
        run = self.made(True, live=True)
        self.urgent(run)
        for _ in range(3):
            self.assertEqual("live", self.passed(run).mode)
        self.assertEqual(1, len(sent), sent)
        self.assertEqual(["needs_you"] * 2, [view.ring for view in self.views(run)])

    def test_neg_the_first_live_start_does_not_flood_the_phone(self):
        sent = self.phone()
        run = self.made(True, live=True, attention_focus=e3.AWAY)
        self.passed(run)
        old = {"money:a": "A", "money:b": "A", "security_incident:c": "A", "job_blocked:d": "B", "job_blocked:e": "B"}
        with attn_ledger.pass_lock(run.ledger):  # no pass between two of them: they all stand open at the start
            for n, (key, tier) in enumerate(old.items()):
                self.assertIs(True, attn_ledger.raise_alert(run.ledger, key, tier, e3.HOST_NOW - 900 + n))
        for _ in range(3):
            self.passed(run)
        self.assertEqual(1, len(sent), sent)
        self.assertEqual({"money:a": {"summary"}, "money:b": {"summary"}, "security_incident:c": {"telegram"},
                          "job_blocked:d": {"summary"}, "job_blocked:e": {"summary"}},
                         {key: {name for name, _ in row.steps} for key, row in attn_ledger.load(run.ledger).items()})
        lines = run.host._attention.unseen_lines(e3.HOST_NOW)
        self.assertEqual(2, len(lines), lines)
        self.assertEqual("4 uyarı daha açık; telefona tek tek gönderilmedi.", lines[-1])

    def test_neg_one_held_alert_keeps_its_own_line(self):
        """The summary collapses from two on: one alert alone is named, never counted."""
        self.phone()
        run = self.made(True, live=True, attention_focus=e3.AWAY)
        self.passed(run)
        self.assertIs(True, attn_ledger.raise_alert(run.ledger, "money:a", "A", e3.HOST_NOW))
        self.assertIs(True, attn_ledger.claim_step(run.ledger, "money:a", "summary", 1, e3.HOST_NOW))
        lines = run.host._attention.unseen_lines(e3.HOST_NOW)
        self.assertEqual(1, len(lines), lines)
        self.assertNotIn("telefona tek tek", lines[0])

    def test_an_alert_that_the_silent_trial_told_is_told_in_live(self):
        sent = self.phone()
        run = self.made(True, live=True)
        silent = run.ledger.with_name("attention.jsonl")
        self.assertIs(True, attn_ledger.raise_alert(silent, e3.ID, "A", e3.HOST_NOW))
        before = silent.read_bytes()
        self.urgent(run)
        self.passed(run)
        self.assertEqual((1, before), (len(sent), silent.read_bytes()))


if __name__ == "__main__":
    unittest.main()
