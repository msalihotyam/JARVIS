"""E3TIER1: the fixed attention table (event type -> tier and text)."""
import dataclasses
import inspect
import unittest

from jarvis import attn_tiers as at

# Written out a second time on purpose: moving an event to another tier is Salih's decision (C11).
TIERS = {
    "security_incident": "A",
    "data_loss_risk": "A",
    "deadline_within_hour": "A",
    "money": "A",
    "low_disk": "A",  # open question S4
    "job_blocked": "B",
    "decision_needed": "B",
    "quota_warning": "B",
    "job_ended": "C",
    # the kinds of attn_events
    "job_done": "C",
    "job_failed": "C",
    "job_stopped": "C",
    "job_unknown_outcome": "C",
    "run_blocked": "B",
    "run_decision": "B",
    "quota_limit": "B",
}
# Every sentence that may leave the machine for a Dora event.
DORA_TEXTS = {
    "Dora'da acil bir durum var.",
    "Dora'da bekleyen bir iş var.",
    "Dora'da karar bekleyen bir iş var.",
    "Dora'da bir iş sona erdi.",
    "Dora'da bilmen gereken bir durum var.",
}


class _Str(str):
    pass


class _Hostile:
    def __hash__(self):
        raise RuntimeError("private words")

    __eq__ = __bool__ = __str__ = __repr__ = __hash__


class AttnTiersTests(unittest.TestCase):
    def test_neg_unknown_event_type_is_refused(self):
        for name in ("", "A", "acil", "urgent", "JOB_ENDED", " job_ended", "job_ended\n",
                     "job_ended:A", "job-ended", "job_ended\x00", "\ud800", "x" * 100_000):
            for dora in (False, True):
                with self.subTest(name=name[:20], dora=dora):
                    self.assertEqual(at.alert_for(name, dora), at.Refused("unknown_event_type"))

    def test_neg_event_type_that_is_not_a_plain_str_is_refused(self):
        for value in (None, 1, True, b"job_ended", ["job_ended"], {"job_ended": "A"}, ("job_ended",),
                      _Str("job_ended"), _Hostile()):
            with self.subTest(kind=type(value).__name__):
                self.assertEqual(at.alert_for(value, False), at.Refused("bad_event_type"))

    def test_neg_dora_flag_that_is_not_a_bool_is_refused(self):
        for value in (None, 0, 1, "", "false", [], _Hostile()):
            with self.subTest(kind=type(value).__name__):
                self.assertEqual(at.alert_for("job_ended", value), at.Refused("bad_dora"))

    def test_neg_caller_cannot_raise_a_tier(self):
        # no way in for a tier, an urgency word or free text
        self.assertEqual(list(inspect.signature(at.alert_for).parameters), ["event_type", "dora"])
        with self.assertRaises(TypeError):
            at.TABLE["job_ended"] = at.TABLE["money"]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            at.TABLE["job_ended"].tier = "A"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            at.alert_for("job_ended", False).tier = "A"
        for dora in (False, True):
            self.assertEqual({name: at.alert_for(name, dora).tier for name in at.TABLE}, TIERS)

    def test_neg_dora_text_has_no_title_or_name(self):
        for name, row in at.TABLE.items():
            with self.subTest(name=name):
                text = at.alert_for(name, True).text
                self.assertIn(text, DORA_TEXTS)
                self.assertEqual(text, row.dora_text)
                self.assertNotEqual(text, row.text)
        self.assertEqual(at.alert_for("decision_needed", True).text, "Dora'da karar bekleyen bir iş var.")
        # what happened stays inside: two urgent events cannot be told apart
        self.assertEqual(len({at.alert_for(n, True).text for n, t in TIERS.items() if t == "A"}), 1)

    def test_every_type_has_tier_and_text(self):
        self.assertEqual({name: row.tier for name, row in at.TABLE.items()}, TIERS)
        for name, row in at.TABLE.items():
            with self.subTest(name=name):
                self.assertEqual(at.alert_for(name, False), at.Alert(name, row.tier, row.text))
                for text in (row.text, row.dora_text):
                    self.assertRegex(text, r"\A[^{}%<>\n]{10,80}\.\Z")  # a full sentence, no slot to fill
                self.assertNotIn("Dora", row.text)
        self.assertEqual(len({row.text for row in at.TABLE.values()}), len(at.TABLE))


if __name__ == "__main__":
    unittest.main()
