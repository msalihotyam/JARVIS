"""N5REFEED1: the brain packet carries the recent turns of the one keyed log (fake ports and TEMP roots only)."""
import itertools
import threading
import unittest
from types import SimpleNamespace as NS
from unittest import mock

import tests.test_face_local_service as base
from jarvis import job_sources
from jarvis.brain_session import MAX_PACKET_BYTES
from jarvis.face import local_service as ls
from jarvis.face import net_server, port, service_config, service_host, wire
from jarvis.talk_boundary import LogLine
from jarvis.talk_packet import DELIMITER
from tests.adversarial import HOSTILE_TEXT
from tests.test_face_host_feed import NOW
from tests.test_face_host_parity import Transcriber, _speaking_tts
from tests.test_face_net_server import TAIL, FakeConn, req
from tests.test_talk_attach_intake import PNG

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

    def history(self, pairs, size):
        rows = []
        for n in range(1, pairs + 1):
            rows += [("in:pc:%d" % n, "text", "u%d-" % n + "x" * size), ("reply:%d" % n, "reply", "j%d-" % n + "y" * size)]
        rows.append(("in:pc:%d" % (pairs + 1), "text", "qlast"))
        return rows, "in:pc:%d" % (pairs + 1)

    def test_a_300k_history_is_capped_at_150k_and_keeps_the_newest_turns(self):  # REFEED150K1 a
        rows, entry = self.history(10, 14_990)  # 20 texts of about 15k: 300k characters in all
        self.assertGreater(sum(len(r[2]) for r in rows), 299_000)
        got = self.refeed(rows, entry, "qlast")
        self.assertLessEqual(len(got), ls.REFEED_BUDGET_CHARS)
        self.assertNotIn("u1-", got)
        for kept in ("u10-", "j10-", NEW + "qlast"):
            self.assertIn(kept, got)

    def test_a_dora_hit_turn_is_dropped_before_the_trim_and_never_comes_back(self):  # REFEED150K1 b
        rows, entry = self.history(10, 14_990)
        rows[-2] = ("reply:10", "reply", "j10-" + WORD)  # the newest turn: the trim alone would keep it
        with mock.patch.object(ls, "build_packet", wraps=ls.build_packet) as built:
            got = self.refeed(rows, entry, "qlast")
        self.assertFalse(any(WORD in t["text"] for t in built.call_args.args[0]["turns"]))  # gone before the trim
        self.assertNotIn(WORD, got)
        self.assertIn("u10-", got)  # that text only
        self.assertLessEqual(len(got), ls.REFEED_BUDGET_CHARS)

    def test_under_the_cap_the_packet_is_what_the_builder_gives(self):  # REFEED150K1 c
        rows = [("in:pc:1", "text", "u1"), ("reply:1", "reply", "j1"), ("in:pc:2", "text", "q2")]
        turns = [{"focus": ls.REFEED_FOCUS, "role": "user", "text": "u1"},
                 {"focus": ls.REFEED_FOCUS, "role": "jarvis", "text": "j1"}]
        want = ls.build_packet({"focus": ls.REFEED_FOCUS, "utterance": "q2", "budget": 150_000,
                                "max_turns": 100_000, "turns": turns}).text
        self.assertEqual(self.refeed(rows, "in:pc:2", "q2"), want)

    def test_negative_an_over_cap_utterance_or_packet_is_refused_never_returned(self):
        rows = [("in:pc:1", "text", "u1"), ("reply:1", "reply", "j1"), ("in:pc:2", "text", "q2")]
        big = "q" * (ls.REFEED_BUDGET_CHARS + 1)
        for held in (rows, [("in:pc:2", "text", big)]):  # with past turns and alone
            with self.assertRaises(ls._BrainFailed) as caught:
                self.refeed(held, "in:pc:2", big)
            self.assertEqual(caught.exception.code, "bad_packet")
        self.assertEqual(len(self.refeed([("in:pc:2", "text", big[:-1])], "in:pc:2", big[:-1])), ls.REFEED_BUDGET_CHARS)
        over = ls.Packet("p" * (ls.REFEED_BUDGET_CHARS + 1))
        with mock.patch.object(ls, "build_packet", return_value=over), self.assertRaises(ls._BrainFailed) as caught:
            self.refeed(rows, "in:pc:2", "q2")
        self.assertEqual(caught.exception.code, "bad_packet")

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

    def test_negative_an_over_cap_packet_never_reaches_the_brain(self):  # REFEED150K1 (the core caps a typed text at 4000)
        calls = []
        svc = self.port_service(calls)
        self.ask(svc, "first", 1)
        over = ls.Packet("p" * (ls.REFEED_BUDGET_CHARS + 1))
        with mock.patch.object(ls, "build_packet", return_value=over):
            self.ask(svc, "third", 2)
        self.assertEqual(calls, ["first"])
        self.assertEqual([x.kind for x in replies(svc)].count("reply"), 1)

    def test_negative_a_dora_hit_question_builds_no_packet(self):  # REFEED150K1
        calls = []
        svc = self.port_service(calls)
        self.ask(svc, "first", 1)
        with mock.patch.object(ls, "build_packet") as built:
            self.ask(svc, "hit " + WORD, 2)
        built.assert_not_called()
        self.assertEqual(calls, ["first"])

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


class RefeedHopTests(unittest.TestCase):
    """N5REFEED1FIX2: the Refeed hop beneath job_sources.BrainTurns; one use, its own entry, its own thread."""

    def chain(self, calls):
        bp = fake_port(calls)
        return bp, ls._PortBrain(job_sources.BrainTurns(ls.Refeed(bp), NS(register=lambda *_a: None)))

    def test_a_handed_packet_reaches_the_port_once_and_for_its_entry_only(self):
        sent = []
        feed = ls.Refeed(NS(ask=lambda text, entry="": sent.append(text)))
        feed.hand("e1", "PACKET")
        feed.ask("q2", entry="e2")  # another entry: the raw question, and the slot is spent
        feed.ask("q1", entry="e1")
        feed.hand("e1", "PACKET")
        feed.ask("q1", entry="e1")
        feed.ask("q1", entry="e1")  # one use
        feed.hand("e1", "PACKET")
        feed.ask("bare")  # no entry: never the packet
        feed.hand("", "PACKET")
        feed.hand("e1", b"PACKET")  # only text is ever handed on
        feed.ask("q1", entry="e1")
        self.assertEqual(sent, ["q2", "q1", "PACKET", "q1", "bare", "q1"])

    def test_negative_another_threads_ask_never_gets_the_packet(self):
        sent = []
        feed = ls.Refeed(NS(ask=lambda text, entry="": sent.append(text)))
        feed.hand("e1", "PACKET")
        other = threading.Thread(target=feed.ask, args=("other",), kwargs={"entry": "e1"})
        other.start()
        other.join(5)
        feed.ask("mine", entry="e1")
        self.assertEqual(sent, ["other", "PACKET"])

    def test_stop_and_busy_still_reach_the_port_through_the_hop(self):
        runner = NS(cancel=lambda: True)
        feed = ls.Refeed(NS(_runner=runner, counters=lambda: "counted"))
        self.assertIs(feed._runner, runner)
        self.assertEqual(feed.counters(), "counted")
        self.assertTrue(job_sources.BrainTurns(feed, NS(register=lambda *_a: None))._stoppable)
        with self.assertRaises(AttributeError):
            ls.Refeed.__new__(ls.Refeed).missing  # a half-built hop never recurses

    def test_negative_a_raised_or_refused_ask_leaves_no_packet_behind(self):
        calls = []
        bp = fake_port(calls)
        feed = ls.Refeed(bp)

        def boom(text, entry=""):
            raise RuntimeError("boom")

        for ask in (boom, lambda text, entry="": job_sources.Refused("busy")):
            with self.assertRaises(Exception):
                ls._PortBrain(NS(_port=feed, ask=ask)).ask("q", entry="e1", packet="PACKET q")
            feed.ask("q", entry="e1")
            self.assertEqual(calls[-1], "q")
        self.assertNotIn("PACKET q", calls)

    def test_negative_a_job_wrapper_with_no_refeed_beneath_gets_the_question_alone(self):
        bp = fake_port([])
        self.assertFalse(ls._PortBrain(NS(_port=bp, ask=bp.ask)).refeeds())  # fail closed: nothing hands it
        self.assertFalse(ls._PortBrain(NS(_port=ls.Refeed(NS()), ask=bp.ask)).refeeds())
        for brain in (bp, ls.Refeed(bp), NS(_port=ls.Refeed(bp), ask=bp.ask)):
            self.assertTrue(ls._PortBrain(brain).refeeds())

    def test_the_dora_screen_reaches_the_port_through_both_hops_and_screens_the_packet(self):
        calls = []
        bp, brain = self.chain(calls)
        with mock.patch.object(bp, "screen", side_effect=lambda t: "PACKET" not in t) as screen:
            self.assertTrue(brain.screen("q"))
            self.assertEqual(brain.ask("q", entry="e1", packet="PACKET q"), ls.DORA_NOTE)
        self.assertEqual([c.args[0] for c in screen.call_args_list], ["q", "q", "PACKET q"])
        self.assertEqual(calls, [])
        self.assertTrue(brain.refeeds())


IDS = ("att_a1b2c3d4e5f6a7b8", "att_b2c3d4e5f6a7b8c9", "att_c3d4e5f6a7b8c9d0")
DIGITS = "att_" + "1" * 16  # a digit run the Dora screen refuses
DOC = "att_" + "d" * 16


def rec(aid, kind):
    return NS(attachment_id=aid, kind=kind, name="f." + kind, bytes=10, origin="pc", phone="")


class Images:
    """Attachment index stand-in: the same bound records on every PC turn, no pending drafts."""

    def __init__(self, records=(), boom=False):
        self.records, self.boom, self.asked = tuple(records), boom, []

    def for_entry(self, entry):
        self.asked.append(entry)
        if self.boom:
            raise RuntimeError("index down")
        return self.records

    def pending(self, device):
        return ()

    def bind(self, device, entry):
        return ()


class Seen:
    """A two-argument port that is no BrainPort: records what reaches it."""

    def __init__(self):
        self.asked = []

    def ask(self, text, entry=""):
        self.asked.append(text)
        return base.Reply("ok", False, base.Counters(1, 0.0, 0, 0))


def attach_block(ids):
    return "[attachments]\n" + DELIMITER + "\n" + "\n".join(ids) + "\n" + DELIMITER + "\n"


class RefeedAttachUnitTests(unittest.TestCase):
    """ATTBRAIN1: the image ids bound to the turn ride in the packet's attachment list."""

    def refeed(self, rows, entry, text, ids=()):
        return ls._refeed(lines(rows), entry, text, ls._PortBrain(fake_port([])).screen, ids)

    def test_kinds_and_cap_match_the_brains_view(self):
        from jarvis.brain_turn_manifest import KIND_MAP
        from jarvis.brain_view import MAX_ATTACHMENTS
        self.assertEqual(ls._ATT_KINDS, set(KIND_MAP))
        self.assertEqual(ls._ATT_MAX, MAX_ATTACHMENTS)

    def test_only_image_ids_are_taken_deduped_and_capped(self):
        source = Images([rec(IDS[0], "png"), rec(DOC, "docx"), rec(IDS[1], "jpg"), rec("att_" + "e" * 16, "txt"),
                         rec(IDS[2], "webp"), rec(IDS[0], "png"), rec(None, "png")])
        self.assertEqual(ls._attach_ids(source, "in:pc:1"), IDS)
        many = Images([rec("att_%016x" % n, "png") for n in range(ls._ATT_MAX + 6)])
        self.assertEqual(len(ls._attach_ids(many, "in:pc:1")), ls._ATT_MAX)
        self.assertEqual(ls._attach_ids(source, ""), ())
        self.assertEqual(ls._attach_ids(None, "in:pc:1"), ())

    def test_no_earlier_turn_and_an_image_gives_a_packet_with_the_id(self):  # map case 1
        got = self.refeed([("in:pc:1", "text", "solo")], "in:pc:1", "solo", IDS[:1])
        self.assertIn(NEW + "solo\n" + DELIMITER, got)
        self.assertTrue(got.endswith(attach_block(IDS[:1])))
        self.assertNotIn("user:\n", got)

    def test_earlier_turns_and_an_image_give_the_turns_and_the_ids(self):  # map case 2
        got = self.refeed([("in:pc:1", "text", "u1-alpha"), ("reply:1", "reply", "j1-ok"),
                           ("in:pc:2", "text", "q2")], "in:pc:2", "q2", IDS)
        for kept in ("user:\n" + DELIMITER + "\nu1-alpha\n", "jarvis:\n" + DELIMITER + "\nj1-ok\n", NEW + "q2\n"):
            self.assertIn(kept, got)
        self.assertTrue(got.endswith(attach_block(IDS)))

    def test_no_bound_image_is_byte_identical_to_before(self):  # map case 3 and the docx-only case
        rows = [("in:pc:1", "text", "u1"), ("reply:1", "reply", "j1"), ("in:pc:2", "text", "q2")]
        docx = ls._attach_ids(Images([rec(DOC, "docx")]), "in:pc:2")
        self.assertEqual(docx, ())
        self.assertEqual(self.refeed(rows, "in:pc:2", "q2", docx), ls._refeed(lines(rows), "in:pc:2", "q2",
                                                                               ls._PortBrain(fake_port([])).screen))
        self.assertEqual(self.refeed([("in:pc:1", "text", "solo")], "in:pc:1", "solo", docx), "solo")
        self.assertTrue(self.refeed(rows, "in:pc:2", "q2").endswith(attach_block(())))

    def test_an_id_the_screen_refuses_is_left_out_not_the_turn(self):
        self.assertEqual(self.refeed([("in:pc:1", "text", "solo")], "in:pc:1", "solo", (DIGITS,)), "solo")
        got = self.refeed([("in:pc:1", "text", "solo")], "in:pc:1", "solo", (DIGITS, IDS[0]))
        self.assertTrue(got.endswith(attach_block(IDS[:1])))
        self.assertNotIn(DIGITS, got)

    def test_a_retry_or_gated_question_with_an_image_stays_raw(self):
        self.assertEqual(self.refeed([("in:pc:1", "retry", "0")], "in:pc:1", "again", IDS), "again")
        hit = "hit " + WORD
        self.assertEqual(self.refeed([("in:pc:1", "text", hit)], "in:pc:1", hit, IDS), hit)

    def test_a_raising_source_gives_no_ids(self):
        for source in (Images(boom=True), NS(for_entry=lambda e: 5), NS(for_entry=lambda e: (object(),)), NS()):
            self.assertEqual(ls._attach_ids(source, "in:pc:1"), ())

    def test_hostile_ids_are_refused_typed_or_sent_as_data(self):
        for bad in HOSTILE_TEXT:
            with self.subTest(bad=bad[:20]):
                try:
                    got = self.refeed([("in:pc:1", "text", "q")], "in:pc:1", "q", (bad,))
                except ls._BrainFailed as exc:
                    self.assertEqual(exc.code, "bad_packet")
                    continue
                if got == "q":  # the screen refused the id: it is left out
                    continue
                self.assertEqual(got.count(NEW + "q\n" + DELIMITER), 1)
                self.assertTrue(got.endswith(DELIMITER + "\n"))


class RefeedAttachServiceTests(base.Case):
    """ATTBRAIN1 end to end: the bound image ids reach the port; the job record keeps the raw question."""

    def ask(self, svc, question, answered):
        svc.send(base.text(question))
        self.assertTrue(base.until(lambda: len(replies(svc)) >= answered), question)

    def jobs(self, begun):
        return NS(register=lambda *_a: None, begin=lambda kind, text, stoppable=False: begun.append(text) or "j1",
                  end=lambda *_a: None, _links=NS(append=lambda *_a: None))

    def test_a_job_chain_over_a_non_port_brain_gets_the_ids_and_records_the_raw_text(self):
        seen, begun = Seen(), []
        brain = ls._PortBrain(job_sources.BrainTurns(ls.Refeed(seen), self.jobs(begun)))
        self.assertFalse(brain.refeeds())  # the wants gate alone would send the question bare
        svc = self.service(brain, attachments=Images([rec(IDS[0], "png"), rec(DOC, "docx")]))
        self.ask(svc, "what is this", 1)
        self.assertEqual(begun, ["what is this"])
        self.assertIn(NEW + "what is this\n", seen.asked[0])
        self.assertTrue(seen.asked[0].endswith(attach_block(IDS[:1])))
        self.assertNotIn(DOC, seen.asked[0])

    def test_a_brain_port_turn_with_an_image_and_no_past_turn_gets_a_packet(self):
        calls = []
        svc = self.service(ls._PortBrain(fake_port(calls)), attachments=Images([rec(IDS[1], "jpg")]))
        self.ask(svc, "look", 1)
        self.assertTrue(calls[0].endswith(attach_block(IDS[1:2])))
        self.ask(svc, "again", 2)
        self.assertIn("user:\n" + DELIMITER + "\nlook\n", calls[1])
        self.assertTrue(calls[1].endswith(attach_block(IDS[1:2])))

    def test_a_bare_port_with_an_image_gets_the_packet(self):
        port = base.Port()
        svc = self.service(ls._PortBrain(port), attachments=Images([rec(IDS[2], "webp")]))
        self.ask(svc, "bare", 1)
        self.assertTrue(port.asked[0].endswith(attach_block(IDS[2:])))

    def test_negative_no_image_a_raising_index_or_no_index_asks_the_raw_question(self):
        for attach in (Images([rec(DOC, "docx")]), Images(boom=True), None):
            with self.subTest(attach=attach):
                calls = []
                svc = self.service(ls._PortBrain(fake_port(calls)), attachments=attach)
                self.ask(svc, "plain", 1)
                self.assertEqual(calls, ["plain"])
                svc.stop()

    def test_negative_an_unknown_wrapper_with_no_refeed_gets_the_question_alone(self):
        seen = Seen()
        svc = self.service(ls._PortBrain(NS(_port=seen, ask=seen.ask)), attachments=Images([rec(IDS[0], "png")]))
        self.ask(svc, "wrapped", 1)
        self.assertEqual(seen.asked, ["wrapped"])

    def test_the_dora_screen_runs_on_the_whole_packet_with_ids(self):
        calls = []
        svc = self.service(ls._PortBrain(fake_port(calls)), attachments=Images([rec(IDS[0], "png")]))
        slipped = [{"focus": ls.REFEED_FOCUS, "role": "user", "text": "slipped " + WORD}]
        with mock.patch.object(ls, "_refeed_turns", return_value=slipped):
            self.ask(svc, "clean question", 1)
        self.assertEqual(calls, [])
        self.assertEqual([x.text for x in replies(svc)], [ls.DORA_NOTE])


class Drafts:
    """ATTBRAIN1FIX: a stateful index: chips pend on the device until bind moves them onto the turn's entry."""

    def __init__(self, records=(), bind=None):
        self.pend, self.bound, self.binds, self._bind = list(records), {}, [], bind

    def pending(self, device):
        return tuple(self.pend)

    def bind(self, device, entry):
        self.binds.append((device, entry))
        if self._bind is not None:
            return self._bind()
        moved, self.pend = tuple(self.pend), []
        self.bound[entry] = moved
        return moved

    def for_entry(self, entry):
        return self.bound.get(entry, ())


class RaceInbox(ls.Inbox):
    """The worker takes the turn and asks the brain before put returns: the widest send/take race."""

    def __init__(self, drafts, calls):
        super().__init__()
        self.drafts, self.calls, self.bound_at_put, self.asked_in_put = drafts, calls, [], []

    def put(self, item):
        self.bound_at_put.append(bool(self.drafts.bound))
        got = super().put(item)
        base.until(lambda: self.calls)
        self.asked_in_put.append(bool(self.calls))
        return got


class RefeedAttachRaceTests(base.Case):
    """ATTBRAIN1FIX F1/F2/F5: chips are bound before the put; screened ids decide the route."""

    def ask(self, svc, question, answered, device=""):
        got = svc.send(base.text(question), device=device)
        self.assertTrue(base.until(lambda: len(replies(svc)) >= answered), question)
        return got

    def test_race_worker_takes_the_turn_as_put_returns_and_still_gets_the_ids(self):  # V1
        calls, drafts = [], Drafts([rec(IDS[0], "png")])
        inbox = RaceInbox(drafts, calls)
        svc = self.service(ls._PortBrain(fake_port(calls)), inbox=inbox, attachments=drafts)
        got = self.ask(svc, "race", 1)
        self.assertEqual((inbox.bound_at_put, inbox.asked_in_put), ([True], [True]))  # the worker did ask inside put
        self.assertEqual(drafts.binds, [(port.LOCAL_DEVICE, got.entry_id)])
        self.assertTrue(calls[0].endswith(attach_block(IDS[:1])))

    def test_negative_a_raising_or_refusing_bind_still_answers_the_raw_question(self):  # V2 V3
        def boom():
            raise RuntimeError("index down")
        for bind in (boom, lambda: NS(reason="too_many")):
            with self.subTest(bind=bind):
                calls, drafts = [], Drafts([rec(IDS[0], "png")], bind=bind)
                svc = self.service(ls._PortBrain(fake_port(calls)), attachments=drafts)
                got = self.ask(svc, "plain", 1)
                self.assertEqual(got.entry_id, drafts.binds[0][1])
                self.assertEqual(calls, ["plain"])
                svc.stop()

    def test_negative_a_failed_put_after_the_bind_refuses_the_turn(self):  # V4: see OPEN ISSUES (no unbind)
        drafts = Drafts([rec(IDS[0], "png")])
        svc = self.service(ls._PortBrain(fake_port([])), inbox=base.Raising(ls.Inbox(), "put"), attachments=drafts)
        got = svc.send(base.text("lost"))
        self.assertEqual((type(got), got.reason), (port.Refusal, "inbox_unavailable"))
        self.assertEqual(len(drafts.binds), 1)
        self.assertEqual(svc._queued, set())

    def test_negative_all_refused_ids_ask_exactly_as_no_ids(self):  # V5 F2
        asked = []
        for attach in (Images([rec(DIGITS, "png")]), Images([])):
            seen = Seen()
            brain = ls._PortBrain(job_sources.BrainTurns(ls.Refeed(seen), RefeedAttachServiceTests.jobs(None, [])))
            brain.screen = lambda text: DIGITS not in text  # a non-port chain passes all; refuse the digit run
            svc = self.service(brain, attachments=attach)
            self.ask(svc, "one", 1)
            self.ask(svc, "two", 2)
            asked.append(seen.asked)
            svc.stop()
        self.assertEqual(asked, [["one", "two"], ["one", "two"]])

    def test_negative_a_partly_refused_list_keeps_only_the_passing_ids(self):  # V6
        seen = Seen()
        brain = ls._PortBrain(job_sources.BrainTurns(ls.Refeed(seen), RefeedAttachServiceTests.jobs(None, [])))
        brain.screen = lambda text: DIGITS not in text
        svc = self.service(brain, attachments=Images([rec(DIGITS, "png"), rec(IDS[0], "png")]))
        self.ask(svc, "mixed", 1)
        self.assertTrue(seen.asked[0].endswith(attach_block(IDS[:1])))
        self.assertNotIn(DIGITS, seen.asked[0])

    def test_negative_a_non_device_sender_never_binds(self):  # V7
        calls, drafts = [], Drafts([rec(IDS[0], "png")])
        svc = self.service(ls._PortBrain(fake_port(calls)), attachments=drafts)
        self.ask(svc, "odd", 1, device="not-a-device")
        self.assertEqual((drafts.binds, calls), ([], ["odd"]))

    def test_negative_a_raising_or_odd_screen_gives_no_ids(self):  # V8
        def boom(_i):
            raise RuntimeError("screen down")
        source = Images([rec(IDS[0], "png"), rec(IDS[1], "png")])
        self.assertEqual(ls._attach_ids(source, "in:pc:1", boom), ())
        self.assertEqual(ls._attach_ids(source, "in:pc:1", lambda _i: 1), ())
        self.assertEqual(ls._attach_ids(source, "in:pc:1", lambda i: i == IDS[1]), IDS[1:2])


class RefeedHostTests(base.Case):
    """CK13: the same acceptance through the real service_host.build, the phone over the net_server
    Harness (FakeConn + handle_connection) and the window as port.LOCAL_DEVICE; fake brain port only."""

    def host(self, calls, fail=""):
        servers, ticks = [], itertools.count(1000, 10)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": lambda: fake_port(calls, fail),
                 "clock": lambda: float(next(ticks)), "wall": lambda: NOW,
                 "dictation": lambda _talk: Transcriber(), "tts": _speaking_tts, "serve": serve}
        host = service_host.build(self.tmp(), service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=lambda _l: None))
        self.addCleanup(host.stop, 5.0)
        key = host._registry.pair(host._registry.issue_code(NOW), "phone", NOW).key
        if host._attach is not None:  # ATTBRAIN1FIX F6: a fixed id the Dora screen passes (a random one may not)
            host._attach._token = lambda _n: IDS[0][4:]
        return host, servers[0], key

    def attach_and_ask(self, side, question):  # ATTBRAIN1FIX F6 / C12b: a bound png reaches the brain packet
        calls = []
        host, server, key = self.host(calls)
        svc = host._service._inner
        if side == "remote":
            extra = "".join(f"{k}: {v}\r\n" for k, v in wire.encode_blob_headers("file", "a.png").items())
            conn = FakeConn(req("POST", "/blob", PNG, key, net_server.BLOB_TYPE, extra))
            server.handle_connection(conn, TAIL)
            _err, blob = wire.decode_blob_response(conn.sent.split(b"\r\n\r\n", 1)[1])
            for cmd in (port.Command("attach_blob", blob_id=blob), port.Command("send_text", text=question)):
                conn = FakeConn(req("POST", "/command", wire.encode_command(cmd), key))
                server.handle_connection(conn, TAIL)
                self.assertTrue(conn.sent.startswith(b"HTTP/1.1 200"), conn.sent[:40])
        else:
            blob, reason = host._service.put_file("a.png", PNG)
            self.assertEqual(reason, "")
            self.assertIsNot(type(host._service.send({"name": "attach_blob", "blob_id": blob},
                                                     device=port.LOCAL_DEVICE)), port.Refusal)
            host._service.send(base.text(question), device=port.LOCAL_DEVICE)
        self.assertTrue(base.until(lambda: len(replies(svc)) >= 1), question)
        self.assertTrue(calls[-1].endswith(attach_block(IDS[:1])), calls[-1][-200:])
        self.assertIn(NEW + question + "\n", calls[-1])
        self.assert_titles(svc, (question,))

    def test_ck13_local_window_bound_png_reaches_the_brain_packet(self):
        self.attach_and_ask("local", "what is in the window image")

    def test_ck13_remote_phone_bound_png_reaches_the_brain_packet(self):
        self.attach_and_ask("remote", "what is in the phone image")

    def ask_all(self, sides, questions, calls, fail=""):
        host, server, key = self.host(calls, fail)
        svc = host._service._inner
        self.assertIs(type(svc._brain._port), job_sources.BrainTurns)  # the real host's one wrapper hop is in the path
        for n, (side, question) in enumerate(zip(sides, questions), 1):
            if side == "remote":
                conn = FakeConn(req("POST", "/command", wire.encode_command(port.Command("send_text", text=question)),
                                    key))
                server.handle_connection(conn, TAIL)
                self.assertTrue(conn.sent.startswith(b"HTTP/1.1 200"), conn.sent[:40])
            else:
                host._service.send(base.text(question), device=port.LOCAL_DEVICE)
            self.assertTrue(base.until(lambda: len(replies(svc)) >= n), question)
        return svc

    def assert_titles(self, svc, questions):  # N5REFEED1FIX2: each brain_turn job keeps its raw question
        jobs = svc._brain._port._sources.jobs()
        self.assertEqual([j.title for j in jobs if j.kind == "brain_turn"], list(questions))

    def assert_turns_in_order(self, calls, svc):
        self.assert_titles(svc, ("one", "two", "three"))
        self.assertEqual(calls[0], "one")
        marks = ("user:\n%s\none\n" % DELIMITER, "jarvis:\n%s\nans1\n" % DELIMITER,
                 "user:\n%s\ntwo\n" % DELIMITER, "jarvis:\n%s\nans2\n" % DELIMITER, NEW + "three\n" + DELIMITER)
        self.assertEqual([calls[2].count(m) for m in marks], [1] * 5)  # no turn duplicated
        at = [calls[2].index(m) for m in marks]
        self.assertEqual(at, sorted(at))
        self.assertEqual(calls[2].count("three"), 1)

    def test_ck13_remote_phone_third_packet_carries_turns_one_and_two_in_order(self):
        calls = []
        svc = self.ask_all(("remote",) * 3, ("one", "two", "three"), calls)
        self.assert_turns_in_order(calls, svc)

    def test_ck13_local_window_third_packet_carries_turns_one_and_two_in_order(self):
        calls = []
        svc = self.ask_all(("local",) * 3, ("one", "two", "three"), calls)
        self.assert_turns_in_order(calls, svc)

    def test_ck13_phone_and_window_share_the_one_log(self):
        calls = []
        svc = self.ask_all(("remote", "local", "remote"), ("one", "two", "three"), calls)
        self.assert_turns_in_order(calls, svc)

    def test_ck13_an_over_cap_packet_from_phone_or_window_never_reaches_the_brain(self):  # REFEED150K1
        calls = []
        over = ls.Packet("p" * (ls.REFEED_BUDGET_CHARS + 1))
        with mock.patch.object(ls, "build_packet", return_value=over):
            svc = self.ask_all(("remote", "local", "remote"), ("one", "two", "three"), calls)
        self.assertEqual(calls, ["one"])
        self.assertEqual([x.kind for x in replies(svc)].count("reply"), 1)

    def test_negative_a_failed_host_turn_never_rides_along(self):
        calls = []
        svc = self.ask_all(("local", "remote", "local"), ("one", "fail-me", "three"), calls, fail="fail-me")
        self.assert_titles(svc, ("one", "fail-me", "three"))
        self.assertTrue(any("fail-me" in c for c in calls[1:-1]))  # the failed ask did reach the port
        self.assertIn("user:\n%s\none\n" % DELIMITER, calls[-1])
        self.assertIn(NEW + "three\n" + DELIMITER, calls[-1])
        self.assertNotIn("fail-me", calls[-1])


if __name__ == "__main__":
    unittest.main()
