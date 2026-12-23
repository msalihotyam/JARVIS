"""E3WORDS1: the four alert modules use the same words. Fixed times and fakes only."""
import ast
import unittest
from pathlib import Path

from jarvis import attn_events as ae
from jarvis import attn_focus as af
from jarvis import attn_plan as ap
from jarvis import attn_tiers as at

NOON = 20000 * 86400 - 3 * 3600 + 12 * 3600  # in Istanbul
KINDS = {"job_done": "C", "job_failed": "C", "job_stopped": "C", "job_unknown_outcome": "C",
         "run_blocked": "B", "run_decision": "B", "quota_limit": "B"}


class _Hostile:
    def __bool__(self):
        raise RuntimeError("private words")

    __eq__ = __hash__ = __str__ = __repr__ = __bool__


class _Claims:
    def __init__(self):
        self.keys = set()

    def claim(self, key):
        if key in self.keys:
            return False
        self.keys.add(key)
        return True

    def release(self, key):
        self.keys.discard(key)


def focus(idle=0, locked=False, screen=5, age=None):
    return af.read_focus(af.FocusCalls(lambda: idle, lambda: locked, lambda: screen, lambda: age)).state


def steps(state):
    """What the plan does at noon with one alert of each tier, none told yet."""
    rows = [ap.Alert("a", "A", NOON - 3600), ap.Alert("b", "B", NOON), ap.Alert("c", "C", NOON)]
    return [(s.alert_id, s.channel, s.sound) for s in ap.plan(rows, state, NOON, 0).steps]


class AttnWordsTest(unittest.TestCase):
    def test_neg_unknown_presence_word_stays_unknown(self):
        unknown = steps("unknown")
        for word in ("present", "ACTIVE", " active", "active\n", ""):
            with self.subTest(kind=type(word).__name__):
                self.assertEqual(steps(word), unknown)
        for word in (None, 1, True, b"active", ["active"], _Hostile()):
            with self.subTest(kind=type(word).__name__):
                self.assertEqual(ap.plan([], word, NOON, 0), ap.Refusal("bad_focus"))
        self.assertNotEqual(steps("active"), unknown)
        self.assertNotIn(("a", "toast", True), unknown)

    def test_neg_kind_without_a_row_is_refused(self):
        acted = []
        for kind in ("ghost", "JOB_DONE", "", "job_done "):
            with self.subTest(kind=kind):
                claims = _Claims()
                event = ae.Event(f"{kind}:1", kind, "C", NOON)
                self.assertEqual(ae.raise_once(event, claims, acted.append), ae.Refusal("bad_event"))
                self.assertEqual(claims.keys, set())
                self.assertEqual(at.alert_for(kind, False), at.Refused("unknown_event_type"))
        # a row that no source makes is not an event either
        for kind in sorted(set(at.TABLE) - set(ae.TIER_OF)):
            event = ae.Event(f"{kind}:1", kind, at.TABLE[kind].tier, NOON)
            self.assertEqual(ae.raise_once(event, _Claims(), acted.append), ae.Refusal("bad_event"), kind)
        self.assertEqual(acted, [])

    def test_neg_missing_dora_flag_shows_no_content(self):
        self.assertIs(at.dora_flag(), True)
        for known in (None, True, 0, 0.0, 1, "", "false", "False", [], _Hostile()):
            with self.subTest(kind=type(known).__name__):
                self.assertIs(at.dora_flag(known), True)
        self.assertIs(at.dora_flag(False), False)
        for kind, tier in KINDS.items():
            said = []

            def act(event):
                said.append(at.alert_for(event.kind, at.dora_flag()))
                return True

            event = ae.Event(f"{kind}:1", kind, tier, NOON)
            self.assertEqual(ae.raise_once(event, _Claims(), act), event)
            self.assertEqual(said, [at.Alert(kind, tier, at.TABLE[kind].dora_text)])
            # the raw "not known" is still refused, never taken for "not Dora"
            self.assertEqual(at.alert_for(kind, None), at.Refused("bad_dora"))

    def test_every_focus_state_is_known_to_the_plan(self):
        got = {focus(), focus(idle=af.IDLE_LIMIT_MS, age=0), focus(locked=True), focus(screen=2), focus(locked=None)}
        self.assertEqual(got, {"active", "away", "meeting", "unknown"})
        self.assertLessEqual(got, set(ap.FOCUS))
        self.assertEqual(ap.FOCUS, ("active", "away", "talking", "meeting", "unknown"))
        # the list lives in attn_plan only: attn_focus gives none of the words a second time
        tree = ast.parse(Path(af.__file__).read_text(encoding="utf-8"))
        words = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and type(n.value) is str}
        self.assertEqual(words & {*ap.FOCUS, "present"}, set())

    def test_every_event_kind_has_one_tier_and_text(self):
        self.assertEqual(ae.TIER_OF, KINDS)
        for kind, tier in KINDS.items():
            with self.subTest(kind=kind):
                row = at.TABLE[kind]
                self.assertEqual(at.alert_for(kind, False), at.Alert(kind, tier, row.text))
                self.assertEqual(at.alert_for(kind, True), at.Alert(kind, tier, row.dora_text))
        self.assertFalse(any(hasattr(module, "LOW_DISK_TIER") for module in (ap, ae, at)))

    def test_quota_text_for_dora_names_no_job(self):
        for kind in ("quota_warning", "quota_limit"):
            self.assertEqual(at.alert_for(kind, True).text, "Dora'da bilmen gereken bir durum var.")

    def test_only_the_urgent_alert_has_sound_when_somebody_is_there(self):
        self.assertEqual(steps(focus()), [
            ("a", "ring", False), ("a", "toast", True), ("a", "telegram", True),
            ("b", "ring", False), ("b", "toast", False), ("b", "telegram", False),
            ("c", "ring", False), ("c", "summary", False)])


if __name__ == "__main__":
    unittest.main()
