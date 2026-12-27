"""V2DIALOGTEXT1: the start dialog takes only what is meant for it (F4) and says when it ended unanswered (F9)."""
import threading
from unittest import mock

from jarvis import clarify
from jarvis.face import port, service_host, wire
from tests import test_face_service_host as host
from tests import test_start_chain as chain
from tests.test_face_service_host import NO_BRIEF, READBACK, DialogBox, said_by_dialog, until

DOUBT, LAPSED = service_host.DOUBT_ASK, service_host.LAPSED_NOTE
OTHER, MAYBE = "Bugün ne yaptın?", "bugün hava nasıl"
QUESTION, CHAT = "Hangi platform?", "Sence bu iyi bir fikir mi?"


class DialogCase(host.StartCase):
    """A row without a brief whose dialog stands at a question; told(note): how often answer() had that line said."""
    open_, keep, asked, ended, say = (getattr(host.StartDialogTest, name) for name in ("open", "keep", "asked", "ended", "say"))

    def at(self, stage, *more, **kw):
        first = {"questions": said_by_dialog(QUESTION), "readback": said_by_dialog(*READBACK),
                 "ask": said_by_dialog(clarify.CONFIRM_PROMPT)}[stage]
        starts, box = self.open_(first, *more, **kw)
        self.asked(starts, stage)
        spy = mock.patch.object(starts, "_spawn", wraps=starts._spawn)
        self.spawned = spy.start()
        self.addCleanup(spy.stop)
        return starts, box

    def told(self, note):
        return sum(call.args[1:] == (0, note) for call in self.spawned.call_args_list)

    def sent(self, box):
        """What reached the dialog's turns after the press."""
        return [text for text, _turn in box.texts][1:]

    def doubt(self, starts, text=MAYBE):
        before = self.told(DOUBT)
        self.assertIsNone(self.say(starts, text))
        self.assertEqual((self.told(DOUBT), starts._talk.held), (before + 1, text))
        self.assertTrue(until(lambda: self.said.count(DOUBT) == before + 1), self.said)

    def lapse(self, stage="questions", *more):
        now = [0.0]
        starts, box = self.at(stage, *more, clock=lambda: now[0])
        now[0] += 8 * 3600  # a night of sleep on the service clock
        self.ended(starts, "soru yanıtlanmadı")
        return starts, box, now


class OtherSubjectTest(DialogCase):
    """F4: in the stages questions and readback another subject is no answer."""

    def test_neg_another_subject_in_questions_is_not_taken(self):
        starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
        self.assertIsNone(self.say(starts, OTHER))  # the map's test: not "taken"
        self.assertEqual((starts._talk.stage, starts._talk.held, self.sent(box), self.told(DOUBT)), ("questions", None, [], 0))
        self.assertEqual(self.say(starts, "Windows"), "taken")  # the question stayed open for its real answer
        self.asked(starts, "questions")
        self.assertEqual(self.sent(box), ["Windows"])

    def test_neg_another_subject_at_the_readback_changes_and_approves_nothing(self):
        starts, box = self.at("readback")
        talk = starts._talk
        mark = talk.mark
        self.assertIsNotNone(mark)
        for text in (OTHER, "Bu ne demek ?", "tamam mı?"):
            self.assertIsNone(self.say(starts, text))
            self.assertIsNone(self.say(starts, text, word=True))
        self.assertEqual((talk.stage, talk.mark, talk.held, talk.approves, self.sent(box), self.told(DOUBT)),
                         ("readback", mark, None, False, [], 0))
        self.assertEqual(self.say(starts, "evet", word=True), "taken")  # the shown read-back still takes its yes
        self.assertTrue(talk.approves)

    def test_neg_a_doubtful_text_is_asked_about_and_not_taken(self):
        starts, box = self.at("questions")
        for text in (MAYBE, "Windows? sanırım", "BUGÜN HAVA NASIL", "olur MU acaba", "nasıl, bilmem"):
            with self.subTest(text=text):
                self.doubt(starts, text)
                self.assertEqual((starts._talk.stage, self.sent(box)), ("questions", []))

    def test_neg_a_no_to_the_doubt_keeps_the_question_open(self):
        starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
        self.doubt(starts)
        self.assertEqual(self.say(starts, "hayır", word=True), "taken")
        self.assertEqual((starts._talk.stage, starts._talk.held, self.sent(box), self.told(DOUBT)), ("questions", None, [], 1))
        self.assertEqual(self.say(starts, "Windows"), "taken")
        self.asked(starts, "questions")
        self.assertEqual(self.sent(box), ["Windows"])

    def test_neg_a_yes_to_the_doubt_never_approves_the_readback(self):
        starts, box = self.at("readback", said_by_dialog(*READBACK))
        talk = starts._talk
        self.doubt(starts)
        self.assertEqual(self.say(starts, "evet", word=True), "taken")
        self.assertFalse(talk.approves)  # the yes answered "is this your answer?", not the read-back
        self.assertTrue(until(lambda: self.sent(box) == [MAYBE]), box.texts)
        self.asked(starts, "readback")
        self.assertEqual((self.rows, self.intake.calls if hasattr(self.intake, "calls") else []), ([], []))

    def test_neg_any_other_text_ends_the_doubt(self):
        starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
        self.doubt(starts)
        self.assertIsNone(self.say(starts, "Linux", word=True))  # the window offers every text as a word first
        self.assertIsNone(starts._talk.held)
        self.assertEqual(self.say(starts, "evet"), "taken")  # a yes much later is an answer of its own
        self.asked(starts, "questions")
        self.assertEqual(self.sent(box), ["evet"])

    def test_neg_a_held_text_is_still_screened(self):
        starts, box = self.at("questions")
        seen = []
        self.doubt(starts)
        self.assertEqual(self.say(starts, "evet", screen=lambda text: seen.append(text)), "screened")
        self.assertEqual((seen, self.sent(box), starts._talk.stage, starts._talk.held), ([MAYBE], [], "questions", None))

    def test_neg_a_cancel_after_the_doubt_ends_the_dialog(self):
        starts, box = self.at("questions", said_by_dialog("Tamam, vazgeçtim."))
        self.doubt(starts)
        self.assertEqual(self.say(starts, "vazgeç", word=True), "taken")
        self.ended(starts, None)
        self.assertEqual(self.sent(box), ["vazgeç"])

    def test_neg_another_subject_at_the_first_question_still_closes_it(self):
        starts, box = self.at("ask")
        self.assertIsNone(self.say(starts, MAYBE))
        self.ended(starts, "soru yanıtlanmadı")
        self.assertEqual((self.sent(box), self.told(DOUBT)), ([], 0))

    def test_neg_an_odd_text_is_refused_and_keeps_the_doubt(self):
        starts, box = self.at("questions")
        self.doubt(starts)
        for text in (None, b"evet", 7, ["evet"], host.NS(strip=str.strip)):
            self.assertIsNone(starts.answer(text, False, lambda text: True))
        self.assertIsNone(starts.answer("evet", False, None))
        self.assertEqual((starts._talk.held, self.sent(box), self.told(DOUBT)), (MAYBE, [], 1))

    def test_the_kind_of_a_text(self):
        long = "a" * 100_000
        for text, kind in (("", None), ("Windows", None), ("Windows.", None), ("kimse yok", None), ("？", None),
                           (long, None), ("?", "other"), (" ? ", "other"), ("tamam mı?", "other"), (long + "?", "other"),
                           ("a?b", "doubt"), ("?a", "doubt"), ("nasıl.", "doubt"), ("NASIL", "doubt"), ("MI", "doubt"),
                           ("olur Mİ", "doubt"), ("neden\tböyle\n", "doubt"), (long + " mi", "doubt")):
            with self.subTest(text=text[:20]):
                self.assertEqual(service_host._subject(text), kind)

    def test_a_yes_to_the_doubt_gives_the_held_answer(self):
        starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
        self.doubt(starts, "hangi sürüm olursa")
        self.assertEqual(self.say(starts, "evet", word=True), "taken")  # the answer he really gave is not lost
        self.asked(starts, "questions")
        self.assertEqual((self.sent(box), self.told(DOUBT)), (["hangi sürüm olursa"], 1))

    def test_a_plain_answer_is_taken_at_once(self):
        starts, box = self.at("readback", said_by_dialog(*READBACK))
        self.assertEqual(self.say(starts, "platform Linux olsun"), "taken")
        self.asked(starts, "readback")
        self.assertEqual((self.sent(box), self.told(DOUBT)), (["platform Linux olsun"], 0))

    def test_two_answers_at_once_one_is_taken(self):
        starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
        box.gate.clear()  # the turn of the winner stays open: the other one meets a running turn
        self.addCleanup(box.gate.set)
        got, barrier = [], threading.Barrier(2)

        def answer(text):
            barrier.wait(10)
            got.append(self.say(starts, text))
        threads = [threading.Thread(target=answer, args=(text,)) for text in ("Windows", "Linux")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(got), ["taken", "wait"])
        self.assertTrue(until(lambda: len(self.sent(box)) == 1), box.texts)

    def test_two_yeses_to_one_doubt_give_the_held_answer_once(self):
        starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
        box.gate.clear()
        self.addCleanup(box.gate.set)
        self.doubt(starts)
        got, barrier = [], threading.Barrier(2)

        def answer():
            barrier.wait(10)
            got.append(self.say(starts, "evet", word=True))
        threads = [threading.Thread(target=answer) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(got), ["taken", "wait"])
        self.assertTrue(until(lambda: self.sent(box) == [MAYBE]), box.texts)


class LapsedTest(DialogCase):
    """F9: a question that ran out of time while nobody was there says so on the next text, once."""

    def test_neg_a_question_that_ran_out_says_so_on_the_next_text(self):
        starts, box, _now = self.lapse()
        self.assertEqual(self.told(LAPSED), 0)  # nothing before he writes
        self.assertIsNone(self.say(starts, "Windows"))  # the map's test: it goes to the chat and he is told why
        self.assertEqual(self.told(LAPSED), 1)
        self.assertTrue(until(lambda: self.said.count(LAPSED) == 1), self.said)
        for word in (True, False):
            self.assertIsNone(self.say(starts, "evet", word=word))
        self.assertEqual((self.told(LAPSED), self.sent(box), self.said.count(LAPSED)), (1, [], 1))

    def test_neg_the_note_comes_with_the_first_offer_of_a_text(self):
        starts, _box, _now = self.lapse("readback")
        self.assertIsNone(self.say(starts, "evet", word=True))  # the window offers a text as a word first
        self.assertIsNone(self.say(starts, "evet"))
        self.assertEqual(self.told(LAPSED), 1)

    def test_neg_a_dialog_that_ended_another_way_says_nothing(self):
        starts, _box = self.at("questions", said_by_dialog("Tamam, vazgeçtim."))
        self.assertIsNone(self.say(starts, "merhaba", word=True))
        self.assertEqual(self.say(starts, "vazgeç"), "taken")
        self.ended(starts, None)
        self.assertIsNone(self.say(starts, "merhaba"))
        self.assertEqual((self.told(LAPSED), starts._lapsed), (0, False))

    def test_neg_a_new_dialog_clears_the_note(self):
        starts, _box, _now = self.lapse("questions", said_by_dialog(QUESTION), said_by_dialog("Tamam, vazgeçtim."))
        self.assertIsNone(starts.start(NO_BRIEF, "Tarif defteri"))
        self.asked(starts, "questions")
        self.assertFalse(starts._lapsed)
        self.assertEqual(self.say(starts, "vazgeç"), "taken")
        self.assertTrue(until(lambda: starts._talk is None and NO_BRIEF not in starts._busy), self.said)
        self.assertIsNone(self.say(starts, "merhaba"))
        self.assertEqual(self.told(LAPSED), 0)

    def test_neg_a_start_that_opens_no_dialog_keeps_the_note(self):
        starts, _box, _now = self.lapse()
        self.refused(starts.start("not an id", "İş"), starts.start("not an id", "İş").reason)
        self.assertTrue(starts._lapsed)
        self.assertIsNone(self.say(starts, "merhaba"))
        self.assertEqual(self.told(LAPSED), 1)

    def test_neg_a_stopped_service_says_nothing(self):
        starts, _box = self.at("questions")
        talk = starts._talk
        starts.close()
        self.assertTrue(until(lambda: talk.stage is None))
        self.assertFalse(starts._lapsed)  # the service stopped: no time ran out
        self.assertIsNone(self.say(starts, "merhaba"))
        self.assertEqual((self.told(LAPSED), self.said.count(LAPSED)), (0, 0))

    def test_neg_a_closed_service_keeps_the_note_unsaid(self):
        starts, _box, _now = self.lapse()
        starts.close()
        self.assertIsNone(self.say(starts, "merhaba"))
        self.assertEqual((self.told(LAPSED), self.said.count(LAPSED)), (0, 0))

    def test_two_texts_at_once_are_told_once(self):
        starts, _box, _now = self.lapse()
        barrier = threading.Barrier(2)

        def text():
            barrier.wait(10)
            self.say(starts, "merhaba")
        threads = [threading.Thread(target=text) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(self.told(LAPSED), 1)
        self.assertTrue(until(lambda: self.said.count(LAPSED) == 1), self.said)


class WindowTest(chain.ChainCase):
    """CK13: the same through service_host.build - this computer's window (port.LOCAL_DEVICE) and a phone's (net_server)."""

    def to_question(self):
        self.start()
        self.say("evet")
        self.shown("Hangi platformda çalışacak?")
        self.stage("questions")

    def phone(self, *texts):
        registry = self.host._registry
        phone = registry.pair(registry.issue_code(chain.START_NOW), "phone", chain.START_NOW)
        for text in texts:
            conn = host.FakeConn(host.req("POST", "/command", wire.encode_command(port.Command("send_text", text=text)), phone.key))
            self.own["server"].handle_connection(conn, chain.TAIL)
            self.assertEqual(conn.sent.split(b" ")[1], b"200")

    def test_neg_another_subject_goes_to_the_chat_and_the_question_stays(self):
        self.to_question()
        self.say(OTHER)  # the voice router knows this one: it answers, the dialog never sees it
        self.shown("Bugün kayıtlı iş yok.")
        self.say(CHAT)
        self.shown("pong")  # the chat answered it
        self.assertEqual((len(self.kids.turns), self.host._starts._talk.stage, self.host._starts._talk.held), (2, "questions", None))
        self.assertFalse(any(DOUBT in text for text in self.texts()))
        self.say(chain.PART1)  # and the real answer is still taken
        self.shown("definition_of_done?")
        self.assertEqual(self.kids.turns[-1], chain.PART1)

    def test_neg_a_doubtful_text_is_asked_about_and_a_no_keeps_the_question(self):
        self.to_question()
        self.say(MAYBE)
        self.shown(DOUBT)
        self.assertEqual((len(self.kids.turns), self.host._starts._talk.held), (2, MAYBE))
        self.say("hayır")
        self.assertTrue(until(lambda: self.host._starts._talk.held is None))
        self.assertEqual((len(self.kids.turns), self.host._starts._talk.stage), (2, "questions"))
        self.say(MAYBE)
        self.shown(DOUBT, 2)
        self.say("evet")
        self.assertTrue(until(lambda: self.kids.turns[-1] == MAYBE), self.kids.turns)

    def test_neg_a_phone_text_neither_answers_nor_ends_a_doubt(self):
        self.to_question()
        self.say(MAYBE)
        self.shown(DOUBT)
        self.phone(CHAT, "evet", "hayır")
        self.shown("pong", 3)  # a phone's text is chat: the dialog belongs to this computer's window
        self.assertEqual((len(self.kids.turns), self.host._starts._talk.stage, self.host._starts._talk.held), (2, "questions", MAYBE))
