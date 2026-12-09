"""N5REFEED1: the brain packet carries the recent turns of the one keyed log (fake ports and TEMP roots only)."""
import unittest
from unittest import mock

import tests.test_face_local_service as base
from jarvis.brain_session import MAX_PACKET_BYTES
from jarvis.face import local_service as ls
from jarvis.talk_boundary import LogLine
from jarvis.talk_packet import DELIMITER
from tests.adversarial import HOSTILE_TEXT

WORD = base.dora_screen.load_deny()[2][0][0]
NEW = "[new utterance]\n" + DELIMITER + "\n"


def fake_port(calls, fail=""):
    def runner(argv, stdin, timeout):
        said = stdin.decode("utf-8")
        calls.append(said)
        if fail and fail in said:
            return (1, b"", "s-1", False)
        return (0, ("ans%d" % len(calls)).encode(), "s-1", False)
    return base.BrainPort(runner, lambda *_: ("brain",), object(), {}, base.Tick().now, 30.0, 1000)


def lines(rows):
    return {key: LogLine(key=key, kind=kind, text=text, time=n) for n, (key, kind, text) in enumerate(rows, 1)}


def replies(svc):
    return [x for x in list(svc._core.lines.values()) if x.key.startswith("reply:")]


class RefeedUnitTests(unittest.TestCase):
    def refeed(self, rows, entry, text):
        return ls._refeed(lines(rows), entry, text, ls._PortBrain(fake_port([])).screen)

    def test_only_answered_text_turns_ride_along_and_the_question_once(self):  # acceptance 5, F2
        got = self.refeed([("in:pc:1", "text", "u1-alpha"), ("reply:1", "reply", "j1-ok"),
                           ("in:pc:2", "text", "u2-bravo"), ("reply:2", "failed", "j2-fail"),
                           ("in:pc:3", "refused", "u3-charlie"), ("reply:3", "refused", "j3-refused"),
                           ("in:pc:4", "text", "u4-delta"), ("reply:4", "reply", ls.DORA_NOTE),
                           ("in:pc:5", "text", "u5-echo"), ("note:6", "note", "n6-recovered"),
                           ("in:pc:7", "retry", "1"), ("reply:7", "reply", "j7-retry"),
                           ("in:pc:8", "text", "q8-now")], "in:pc:8", "q8-now")
        for kept in ("u1-alpha", "j1-ok", "j7-retry"):
            self.assertIn(kept, got)
        for never in ("u2-bravo", "j2-fail", "u3-charlie", "j3-refused", "u4-delta", ls.DORA_NOTE, "u5-echo",
                      "n6-recovered"):
            self.assertNotIn(never, got)
        self.assertEqual(got.count("q8-now"), 1)
        self.assertGreater(got.index(NEW + "q8-now\n" + DELIMITER), got.index("j7-retry"))

    def test_a_dora_hit_drops_that_text_only_and_the_ask_runs(self):  # acceptance 4, ÖN-3
        got = self.refeed([("in:pc:1", "text", "u1 " + WORD), ("reply:1", "reply", "j1-clean"),
                           ("in:pc:2", "text", "u2-kept"), ("reply:2", "reply", "j2-kept"),
                           ("in:pc:3", "text", "q3-ask")], "in:pc:3", "q3-ask")
        self.assertNotIn(WORD, got)
        for kept in ("j1-clean", "u2-kept", "j2-kept", NEW + "q3-ask"):
            self.assertIn(kept, got)

    def test_phone_and_pc_turns_in_the_one_focus_both_ride_along_oldest_first(self):  # acceptance 6
        got = self.refeed([("in:pc:1", "text", "u1-phone"), ("reply:1", "reply", "j1-phone"),
                           ("in:pc:2", "text", "u2-pc"), ("reply:2", "reply", "j2-pc"),
                           ("in:pc:3", "text", "q3")], "in:pc:3", "q3")
        at = [got.index(m) for m in ("user:\n%s\nu1-phone" % DELIMITER, "jarvis:\n%s\nj1-phone" % DELIMITER,
                                     "user:\n%s\nu2-pc" % DELIMITER, "jarvis:\n%s\nj2-pc" % DELIMITER, NEW + "q3")]
        self.assertEqual(at, sorted(at))

    def test_budget_drops_the_oldest_keeps_the_newest_and_refusal_is_typed(self):  # acceptance 3, F3
        rows = []
        for n in (1, 2, 3):
            rows += [("in:pc:%d" % n, "text", "u%d-" % n + "x" * 200), ("reply:%d" % n, "reply", "j%d-" % n + "y" * 200)]
        rows.append(("in:pc:4", "text", "q4"))
        with mock.patch.object(ls, "REFEED_BUDGET_CHARS", 1000):
            got = self.refeed(rows, "in:pc:4", "q4")
        self.assertLessEqual(len(got), 1000)
        self.assertNotIn("u1-", got)
        for kept in ("u3-", "j3-", NEW + "q4"):
            self.assertIn(kept, got)
        with mock.patch.object(ls, "REFEED_BUDGET_CHARS", 10), self.assertRaises(ls._BrainFailed) as caught:
            self.refeed(rows, "in:pc:4", "q4")
        self.assertEqual(caught.exception.code, "bad_packet")

    def test_real_budget_keeps_the_packet_under_the_byte_cap(self):  # acceptance 3, F3
        self.assertEqual((ls.REFEED_BUDGET_CHARS, MAX_PACKET_BYTES), (150_000, 1024 * 1024))
        wide = "\U0001D11E" * 25_000  # six texts: 150,000 four-byte chars
        rows = []
        for n in (1, 2, 3):
            rows += [("in:pc:%d" % n, "text", wide), ("reply:%d" % n, "reply", wide)]
        rows.append(("in:pc:4", "text", "q4"))
        got = self.refeed(rows, "in:pc:4", "q4")
        self.assertLessEqual(len(got), ls.REFEED_BUDGET_CHARS)
        self.assertLess(len(got.encode("utf-8")), MAX_PACKET_BYTES)
        self.assertIn(NEW + "q4", got)

    def test_a_retry_a_missing_line_a_gated_question_and_no_past_turn_stay_raw(self):  # F4
        rows = [("in:pc:1", "text", "u1"), ("reply:1", "reply", "j1"), ("in:pc:2", "retry", "1"),
                ("in:pc:3", "text", "q " + WORD)]
        self.assertEqual(self.refeed(rows, "in:pc:2", "u1"), "u1")
        self.assertEqual(self.refeed(rows, "in:pc:9", "lost"), "lost")
        self.assertEqual(self.refeed(rows, "in:pc:3", "q " + WORD), "q " + WORD)  # _PortBrain.ask ends it on the note
        self.assertEqual(self.refeed([("in:pc:5", "text", "solo")], "in:pc:5", "solo"), "solo")

    def test_hostile_past_text_stays_inside_the_data_blocks(self):
        plain = self.refeed([("in:pc:1", "text", "u1"), ("reply:1", "reply", "j1"), ("in:pc:2", "text", "q2")],
                            "in:pc:2", "q2").count(DELIMITER)
        for value in HOSTILE_TEXT:
            with self.subTest(value=repr(value)[:40]):
                rows = [("in:pc:1", "text", value), ("reply:1", "reply", "j1"), ("in:pc:2", "text", "q2")]
                try:
                    got = self.refeed(rows, "in:pc:2", "q2")
                except ls._BrainFailed as failed:  # a typed failed turn; the raw text is never sent instead
                    self.assertEqual(failed.code, "bad_packet")
                    continue
                self.assertLessEqual(got.count(DELIMITER), plain)  # a copied delimiter is defused
                self.assertEqual(got.count(NEW + "q2\n" + DELIMITER), 1)


class RefeedServiceTests(base.Case):
    def ask(self, svc, question, answered):
        svc.send(base.text(question))
        self.assertTrue(base.until(lambda: len(replies(svc)) >= answered), question)

    def port_service(self, calls, root=None, fail="", clock=None):
        root = root or self.tmp()
        return self.service(ls._PortBrain(fake_port(calls, fail)), log=base.KeyedFile(root / "log.jsonl"), clock=clock)

    def test_the_third_packet_carries_turns_one_and_two_in_order(self):  # acceptance 1
        calls = []
        svc = self.port_service(calls)
        for n, question in enumerate(("one", "two", "three"), 1):
            self.ask(svc, question, n)
        self.assertEqual(calls[0], "one")
        at = [calls[2].index(m) for m in ("user:\n%s\none\n" % DELIMITER, "jarvis:\n%s\nans1\n" % DELIMITER,
                                          "user:\n%s\ntwo\n" % DELIMITER, "jarvis:\n%s\nans2\n" % DELIMITER,
                                          NEW + "three\n" + DELIMITER)]
        self.assertEqual(at, sorted(at))
        self.assertEqual(calls[2].count("three"), 1)

    def test_a_restarted_service_feeds_the_earlier_turns(self):  # acceptance 2
        root, first, second = self.tmp(), [], []
        svc1 = self.port_service(first, root)
        self.ask(svc1, "before restart", 1)
        svc1.stop()
        svc2 = self.port_service(second, root, clock=base.Tick(1000))
        self.ask(svc2, "after restart", 2)
        for kept in ("before restart", "ans1", NEW + "after restart"):
            self.assertIn(kept, second[0])

    def test_gated_and_failed_turns_never_ride_along(self):  # acceptance 5 end to end
        calls = []
        svc = self.port_service(calls, fail="boom")
        for n, question in enumerate(("first", "gated " + WORD, "boom", "last"), 1):
            self.ask(svc, question, n)
        self.assertIn("first", calls[-1])
        self.assertIn(NEW + "last", calls[-1])
        for never in (WORD, "boom", ls.DORA_NOTE):
            self.assertNotIn(never, calls[-1])
        self.assertNotIn(WORD, "".join(calls))

    def test_a_packet_refusal_fails_the_turn_and_sends_nothing(self):  # F3
        calls = []
        svc = self.port_service(calls)
        self.ask(svc, "first", 1)
        with mock.patch.object(ls, "REFEED_BUDGET_CHARS", 10):
            self.ask(svc, "second", 2)
        self.assertEqual(len(calls), 1)
        self.assertEqual([x.kind for x in replies(svc)].count("reply"), 1)

    def test_the_whole_packet_passes_the_dora_gate(self):  # DOKUNULAN KORUMALAR: Dora gate on the whole packet
        calls = []
        svc = self.port_service(calls)
        slipped = [{"focus": ls.REFEED_FOCUS, "role": "user", "text": "slipped " + WORD}]
        with mock.patch.object(ls, "_refeed_turns", return_value=slipped):
            self.ask(svc, "clean question", 1)
        self.assertEqual(calls, [])
        self.assertEqual([x.text for x in replies(svc)], [ls.DORA_NOTE])

    def test_a_brain_without_a_brain_port_still_gets_the_raw_question(self):  # negative: unchanged path
        port = base.Port()
        svc = self.service(ls._PortBrain(port))
        self.ask(svc, "one", 1)
        self.ask(svc, "two", 2)
        self.assertEqual(len(port.asked), 2)
        self.assertFalse(any(DELIMITER in str(a) for a in port.asked))


if __name__ == "__main__":
    unittest.main()
