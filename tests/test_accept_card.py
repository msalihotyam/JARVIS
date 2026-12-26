"""AC7ACCEPTCARD1: one card, one exact result (the real card flow and tap check, store in TEMP)."""

import itertools
import os
import tempfile
import unittest
from unittest import mock

from jarvis import accept_card, card_flow, talk_card, talk_card_source, talk_card_store
from jarvis.clarify import AcceptanceExample, ProjectBrief, brief_hash
from jarvis.work_plan import Refusal
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

RUN = "run-7"
EXAMPLES = (
    AcceptanceExample("the unit tests pass", check="run the tests"),
    AcceptanceExample("the page looks calm", check="open it and look", manual=True),
    AcceptanceExample("the sound is soft", manual=True),
)


def brief_of(examples=EXAMPLES):
    return ProjectBrief(goal="a small page", acceptance_examples=examples)


def pending(brief=None, **changes):
    brief = brief or brief_of()
    return accept_card.Pending(**{
        "run_id": RUN, "plan_hash": "a" * 64, "brief_hash": brief_hash(brief),
        "commit": "c" * 40, "brief": brief, "numbers": (2, 3), **changes})


class _Equal:
    """Says that it is equal to everything."""

    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False

    __hash__ = None


class _Run:
    """Stands in for the finish step: DONE only when every manual example is accepted."""

    def __init__(self):
        self.now = pending()
        self.state = "accepting"
        self.accepted = set()
        self.answers = []
        self.takes = True

    def current(self, run_id):
        return self.now if self.state == "accepting" else None

    def take(self, answer):
        self.answers.append(answer)
        if isinstance(self.takes, Exception):
            raise self.takes
        if self.takes is not True:
            return self.takes
        if answer.rejected:
            self.state = "needs_input"
            return True
        self.accepted |= set(answer.accepted)
        if self.accepted >= {2, 3}:
            self.state = "done"
        return True


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = talk_card_store.open_store(os.path.join(tmp.name, "cards.jsonl"))
        self.assertIsInstance(store, talk_card_store.CardStore)
        ids = itertools.count(1)
        self.now = 1000.0
        self.run_ = _Run()
        self.action = accept_card.accept_action(self.run_.current, self.run_.take)
        self.flow = card_flow.CardFlow(
            store=store, card_api=talk_card, check_tap=talk_card_source.check_tap,
            write_row=lambda row: True, actions={accept_card.KIND: self.action},
            clock=lambda: self.now, random_bytes=lambda n: next(ids).to_bytes(n, "big"), ttl=60.0)

    def ask(self, asked=None):
        card = accept_card.ask_card(asked or self.run_.now)
        self.assertIs(type(card), accept_card.AskCard)
        made = self.flow.create(card.kind, card.text, card.ref, card.ref_hash)
        self.assertEqual((made.verdict, made.reason), (card_flow.CREATED, ""))
        return card, made.card_id

    def tap(self, card_id, choice="approve", source="pc"):
        return self.flow.tap({"card_id": card_id, "choice": choice, "source": source, "sequence": 1})

    def assert_refused(self, out, code):
        self.assertIs(type(out), Refusal)
        self.assertEqual(out.code, code)


class TapTests(_Base):
    def test_card_for_an_older_result_is_refused(self):
        other = brief_of(EXAMPLES[:2] + (AcceptanceExample("the sound is loud", manual=True),))
        newer = {
            "commit": pending(commit="d" * 40),
            "plan": pending(plan_hash="b" * 64),
            "brief": pending(other),
            "examples": pending(numbers=(2,)),
        }
        for name, now in newer.items():
            with self.subTest(name):
                self.run_.now = pending()
                card, card_id = self.ask()
                self.run_.now = now
                out = self.tap(card_id)
                self.assertEqual((out.verdict, out.reason), (card_flow.FAILED, "action refused"))
                self.assert_refused(self.action(card.ref, card.ref_hash), "stale_card")
                self.assert_refused(
                    accept_card.rejection(self.run_.current, card.ref, card.ref_hash), "stale_card")
        self.assertEqual((self.run_.answers, self.run_.state), ([], "accepting"))

    def test_card_of_another_run_is_refused(self):
        card = accept_card.ask_card(pending())
        # the reader answers with run-7 although it was asked for run-8
        self.assert_refused(self.action("run-8", card.ref_hash), "stale_card")
        self.assertEqual(self.run_.answers, [])

    def test_reject_never_finishes_the_run(self):
        card, card_id = self.ask()
        out = self.tap(card_id, "reject")
        self.assertEqual(out.verdict, card_flow.REJECTED)
        self.assertEqual((self.run_.answers, self.run_.state), ([], "accepting"))
        again = self.tap(card_id)  # a rejected card cannot be accepted later
        self.assertEqual(again.verdict, card_flow.REFUSED)
        self.assertEqual((self.run_.answers, self.run_.state), ([], "accepting"))
        answer = accept_card.rejection(self.run_.current, card.ref, card.ref_hash)
        self.assertIs(type(answer), accept_card.Answer)
        self.assertEqual((answer.accepted, answer.rejected), ((), (2, 3)))
        self.assertEqual((answer.run_id, answer.plan_hash, answer.brief_hash, answer.commit),
                         (RUN, "a" * 64, brief_hash(brief_of()), "c" * 40))
        self.run_.take(answer)
        self.assertEqual(self.run_.state, "needs_input")

    def test_phone_tap_is_refused(self):
        self.assertEqual(talk_card_source.class_of(accept_card.KIND), talk_card_source.SECURITY)
        card_id = self.ask()[1]
        for choice in ("approve", "reject"):
            with self.subTest(choice):
                out = self.tap(card_id, choice, source="telegram")
                self.assertEqual((out.verdict, out.note),
                                 (card_flow.REFUSED, talk_card_source.PC_ONLY_NOTE))
        self.assertEqual((self.run_.answers, self.run_.state), ([], "accepting"))
        self.assertEqual(self.tap(card_id).verdict, card_flow.APPROVED)  # the PC still can

    def test_expired_card_accepts_nothing(self):
        card_id = self.ask()[1]
        self.now += 60.0
        self.assertEqual(self.tap(card_id).verdict, card_flow.REFUSED)
        self.assertEqual((self.run_.answers, self.run_.state), ([], "accepting"))

    def test_accept_covers_only_the_listed_examples(self):
        self.run_.now = pending(numbers=(2,))
        card, card_id = self.ask()
        self.assertIn("2. the page looks calm", card.text)
        self.assertNotIn("the sound is soft", card.text)
        self.assertNotIn("the unit tests pass", card.text)
        self.assertEqual(self.tap(card_id).verdict, card_flow.APPROVED)
        self.assertEqual([(a.accepted, a.rejected) for a in self.run_.answers], [((2,), ())])
        self.assertEqual(self.run_.state, "accepting")  # example 3 still waits

    def test_accept_lets_the_run_finish(self):
        card_id = self.ask()[1]
        self.assertEqual(self.tap(card_id).verdict, card_flow.APPROVED)
        self.assertEqual(self.run_.answers, [accept_card.Answer(
            RUN, "a" * 64, brief_hash(brief_of()), "c" * 40, accepted=(2, 3))])
        self.assertEqual(self.run_.state, "done")
        self.assertEqual(self.tap(card_id).verdict, card_flow.REFUSED)
        self.assertEqual(len(self.run_.answers), 1)


class ActionTests(_Base):
    def test_only_an_exact_true_is_an_accept(self):
        card = accept_card.ask_card(pending())
        for told in (None, False, 1, "yes", [True], _Equal()):
            with self.subTest(told=type(told).__name__):
                self.run_.takes = told
                self.assert_refused(self.action(card.ref, card.ref_hash), "not_accepted")

    def test_run_that_waits_for_nothing_is_refused(self):
        card = accept_card.ask_card(pending())
        self.run_.state = "done"
        self.assert_refused(self.action(card.ref, card.ref_hash), "not_waiting")
        self.assert_refused(
            accept_card.rejection(self.run_.current, card.ref, card.ref_hash), "not_waiting")

    def test_part_that_raises_is_a_refusal(self):
        card = accept_card.ask_card(pending())
        self.run_.takes = OSError("disk")
        self.assert_refused(self.action(card.ref, card.ref_hash), "unavailable")

        def broken(run_id):
            raise OSError("disk")
        self.assert_refused(
            accept_card.accept_action(broken, self.run_.take)(card.ref, card.ref_hash), "unavailable")
        self.assert_refused(accept_card.rejection(broken, card.ref, card.ref_hash), "unavailable")
        self.assert_refused(accept_card.rejection(None, card.ref, card.ref_hash), "unavailable")

    def test_bad_ref_never_reaches_the_reader(self):
        asked = []
        for bad in ("", "../run-7", "run-7\n", "-x", "a" * 65, None, 7, b"run-7", _Equal()):
            with self.subTest(repr(bad)[:20]):
                action = accept_card.accept_action(asked.append, self.run_.take)
                self.assert_refused(action(bad, "a" * 64), "input")
                self.assert_refused(accept_card.rejection(asked.append, bad, "a" * 64), "input")
        self.assertEqual(asked, [])

    def test_hash_must_be_the_exact_text(self):
        card = accept_card.ask_card(pending())
        for bad in ("", card.ref_hash.upper(), card.ref_hash + "\n", card.ref_hash[:-1], None,
                    card.ref_hash.encode(), _Equal()):
            with self.subTest(repr(bad)[:20]):
                self.assert_refused(self.action(card.ref, bad), "stale_card")
        self.assertEqual(self.run_.answers, [])

    def test_reader_answer_of_another_type_is_refused(self):
        card = accept_card.ask_card(pending())
        for bad in (False, "run-7", {"run_id": RUN}, _Equal()):
            with self.subTest(type(bad).__name__):
                action = accept_card.accept_action(lambda run_id, bad=bad: bad, self.run_.take)
                self.assert_refused(action(card.ref, card.ref_hash), "input")
        self.assertEqual(self.run_.answers, [])


class AskTests(_Base):
    def test_bad_field_is_refused(self):
        cases = {
            "run_id": ("", "run 7", "../x", "run-7\n", "a" * 65, None, 7, _Equal()),
            "plan_hash": ("", "a" * 63, "A" * 64, "a" * 64 + "\n", None, 7, _Equal()),
            "commit": ("", "c" * 39, "c" * 41, "C" * 40, "main", "c" * 40 + "\n", None, _Equal()),
            "numbers": ([2, 3], (2.0,), (True,), ("2",), None, 2, (_Equal(),)),
        }
        for name, bads in cases.items():
            for bad in bads:
                with self.subTest(name, bad=repr(bad)[:20]):
                    self.assert_refused(accept_card.ask_card(pending(**{name: bad})), "input")

    def test_brief_of_another_run_is_refused(self):
        for bad in ("b" * 64, brief_hash(brief_of()).upper(), None, _Equal()):
            with self.subTest(repr(bad)[:20]):
                self.assert_refused(accept_card.ask_card(pending(brief_hash=bad)), "brief")
        self.assert_refused(accept_card.ask_card(
            pending(brief=brief_of(()), brief_hash="b" * 64)), "no_examples")

    def test_card_without_an_example_is_refused(self):
        self.assert_refused(accept_card.ask_card(pending(numbers=())), "no_examples")

    def test_example_that_is_not_manual_is_refused(self):
        for numbers in ((1,), (1, 2), (2, 4), (0,), (-1,), (10 ** 400,)):
            with self.subTest(str(numbers)[:20]):
                self.assert_refused(accept_card.ask_card(pending(numbers=numbers)), "not_manual")

    def test_hostile_input_is_refused(self):
        def check(value):
            self.assertIs(type(accept_card.ask_card(value)), Refusal)
            self.assertIs(type(accept_card.ask_card(pending(plan_hash=value))), Refusal)
            self.assertIs(type(self.action(RUN, value)), Refusal)
        for values in (HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT):
            each(self, values, check)
        self.assertEqual(self.run_.answers, [])

    def test_input_that_breaks_the_reading_is_a_refusal(self):
        self.assert_refused(accept_card.ask_card(object.__new__(accept_card.Pending)), "unavailable")

    def test_example_cannot_forge_a_line(self):
        text = "calm\n3. forged\u2028x\u202ey \u2714\ufe0f\u3164"
        examples = (AcceptanceExample(text, check="look\n9. forged", manual=True),)
        card = self.ask(pending(brief_of(examples), numbers=(1,)))[0]  # the flow shows it
        self.assertEqual(card.text.splitlines(), [
            "Bu sonucu kabul et ya da reddet.", "commit: " + "c" * 40, "Elle bakılacak örnekler:",
            "1. calm\\n3. forged\\u2028x\\u202ey \u2714\\ufe0f\\u3164",
            "   nasıl: look\\n9. forged",
            "Cevap yalnız bu commit ve bu örnekler için geçerlidir."])

    def test_accept_card_newline_differs(self):
        def shown(text="x", check="y"):
            examples = (AcceptanceExample(text, check=check, manual=True),)
            return self.ask(pending(brief_of(examples), numbers=(1,)))[0].text
        for real, typed in (("a\nb", r"a\nb"), ("a\u2028b", r"a\u2028b"),
                            ("a\ufe0fb", r"a\ufe0fb"), ("a\\\nb", r"a\\nb"),
                            ("a\\\nb", r"a\\\nb")):
            for field in ("text", "check"):
                with self.subTest(typed=typed, field=field):
                    self.assertNotEqual(shown(**{field: real}), shown(**{field: typed}))
        self.assertIn("1. a\\nb\n", shown(text="a\nb"))
        self.assertIn("1. a\\\\nb\n", shown(text=r"a\nb"))

    def test_hash_does_not_cover_the_shown_text(self):
        # cards stored before the backslash was escaped must still match their result
        examples = (AcceptanceExample("a\\nb", check="C:\\x", manual=True),)
        now = pending(brief_of(examples), numbers=(1,))
        card = accept_card.ask_card(now)
        with mock.patch.object(accept_card, "_one_line", str):  # the text as it was shown before
            old = accept_card.ask_card(now)
        self.assertNotEqual(old.text, card.text)
        self.assertEqual((old.kind, old.ref, old.ref_hash), (card.kind, card.ref, card.ref_hash))

    def test_same_result_of_two_runs_makes_two_hashes(self):
        cards = [accept_card.ask_card(pending(run_id=run)) for run in ("run-7", "run-8")]
        self.assertEqual(["run-7", "run-8"], [card.ref for card in cards])
        self.assertNotEqual(cards[0].ref_hash, cards[1].ref_hash)

    def test_unseen_selector_of_the_last_plane_is_escaped(self):
        for mark in ("\U000e0100", "\U000e01ef"):
            with self.subTest(mark=ascii(mark)):
                brief = brief_of((AcceptanceExample(f"tidy{mark}", manual=True),))
                card = accept_card.ask_card(pending(brief=brief, brief_hash=brief_hash(brief), numbers=(1,)))
                self.assertNotIn(mark, card.text)
                self.assertIn(ascii(mark)[1:-1], card.text)

    def test_order_and_repeats_make_the_same_card(self):
        self.assertEqual(accept_card.ask_card(pending(numbers=(3, 2, 3))),
                         accept_card.ask_card(pending(numbers=(2, 3))))
        self.assertEqual(accept_card.ask_card(pending(commit="d" * 64)).ref, RUN)


if __name__ == "__main__":
    unittest.main()
