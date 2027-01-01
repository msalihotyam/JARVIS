"""V2DIALOGTEXT1: the start dialog takes only what is meant for it (F4) and says when it ended unanswered (F9)."""
import json
import threading
from unittest import mock

from jarvis import brain_port, clarify, job_sources
from jarvis.face import port, service_host, wire
from tests import test_face_service_host as host
from tests import test_own_window as own_window
from tests import test_start_chain as chain
from tests.test_face_service_host import NO_BRIEF, READBACK, said_by_dialog, until

DOUBT, LAPSED = service_host.DOUBT_ASK, service_host.LAPSED_NOTE
NINE = "\n".join(f"{n}. {text}" for n, text in enumerate((
    "kelime saymak", "ben", "Windows, hangi sürüm olursa", "kaç kelime varsa o kadar", "arayüz yok", "nasıl istersen", "yok", "düşük", "hayır"), 1))
OTHER, MAYBE, FIX = "Bugün ne yaptın?", "bugün hava nasıl", "platform Linux mu olsun acaba"
QUESTION, CHAT = "Hangi platform?", "Sence bu iyi bir fikir mi?"
ROW = f"“Tarif defteri”\n{READBACK[0]}"  # the read-back as the window shows it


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
        self.assertFalse([call for call in self.spawned.call_args_list if call.args[1:] == (0, note)])  # F3: no thread says it
        return self.said.count(note)

    def sent(self, box):
        """What reached the dialog's turns after the press."""
        return [text for text, _turn in box.texts][1:]

    def doubt(self, starts, text=MAYBE):
        before = self.told(DOUBT)
        self.assertEqual(self.say(starts, text), "held")  # V2RESTARTKEEP1: the chat gets it only after a "hayır"
        self.assertEqual((self.told(DOUBT), starts._talk.doubts[-1]), (before + 1, text))  # asked before answer() came back

    def lapse(self, stage="questions", *more, **kw):
        now = [0.0]
        starts, box = self.at(stage, *more, clock=lambda: now[0], **kw)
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

    def test_neg_an_open_doubt_question_blocks_every_read_back_yes(self):
        for name, tell, goes, sent in (("paged away", lambda _text: False, "held", MAYBE),
                                       ("no row", mock.Mock(side_effect=OSError("no row")), None, None)):
            with self.subTest(name):
                starts, box = self.at("readback", said_by_dialog(*READBACK), said_by_dialog(*READBACK))
                talk, real = starts._talk, starts._ui
                starts._ui = (tell, *real[1:])
                self.assertEqual(self.say(starts, MAYBE), goes)
                starts._ui = real
                self.assertEqual(self.say(starts, "evet", word=True), "taken")
                self.assertFalse(talk.approves)  # the yes may mean the question about his text
                self.assertTrue(until(lambda: self.sent(box) == ([sent] if sent else [])), box.texts)
                self.asked(starts, "readback")
                self.assertEqual((talk.doubts, self.rows), ([], []))
                self.assertEqual(self.say(starts, "evet", word=True), "taken")  # the read-back shown after it is a question of its own
                self.assertTrue(talk.approves)

    def test_neg_a_text_that_ends_with_a_question_mark_is_no_answer(self):
        for text in ("1. Windows\n2. hangi dil olsun?", "1) bu hangi proje ？", "5 - kaç kişi? "):
            with self.subTest(text):
                starts, box = self.at("questions")
                self.assertIsNone(self.say(starts, text))
                self.assertEqual(("questions", [], [], 0), (starts._talk.stage, starts._talk.doubts, self.sent(box), self.told(DOUBT)))

    def test_neg_one_line_with_a_question_word_is_still_asked_about(self):
        for text in (MAYBE, "1.5 GB mı olsun bilmiyorum", "5-6 kişi, hangi gün belli değil", "3-boyutlu mu düz mü", "\n" + MAYBE + "\n \n",
                     "2026 yılında hangi dil", "a1. hangi dil", "evet\n?", "hayır\n?", "evet?\n."):
            with self.subTest(text):
                starts, box = self.at("questions")
                self.assertEqual("held", self.say(starts, text))
                self.assertEqual(([text], [], 1), (starts._talk.doubts, self.sent(box), self.told(DOUBT)))
                self.said.clear()

    def test_neg_the_read_back_stage_keeps_its_rule(self):
        for text in (NINE, "1. hangi dil yazdım bilmiyorum"):
            with self.subTest(text[:20]):
                starts, box = self.at("readback")
                self.assertEqual("held", self.say(starts, text))
                self.assertEqual(([text], False, []), (starts._talk.doubts, starts._talk.approves, self.sent(box)))

    def test_neg_a_screened_numbered_answer_goes_nowhere(self):
        starts, box = self.at("questions")
        self.assertEqual("screened", starts.answer(NINE, False, lambda _text: False))
        self.assertEqual(([], [], 0), (starts._talk.doubts, self.sent(box), self.told(DOUBT)))

    def test_neg_a_number_alone_starts_no_numbered_answer(self):  # DIALOGDOUBT1
        for text in ("1. a", "1) a", "1)a", "12. a", "5 - a", "5- a", "5 -a", "  3. a", "a\nb"):
            self.assertIs(service_host._listed(text), True, text)
        for text in ("", "a", "a\n\n", "1", "1.", "1 a", "1.5 a", "5-6 a", "3-boyutlu", "123. a", ". a", "- a"):
            self.assertIs(service_host._listed(text), False, text)

    def test_nine_numbered_answers_with_question_words_are_the_answer(self):
        for text in (NINE, "1. hangi dil olursa", "1) kaç olursa", "5 - nasıl istersen", "5- kim isterse", " 2.Windows, hangi sürüm olursa",
                     "Windows\nhangi sürüm olursa"):
            with self.subTest(text[:20]):
                starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
                self.assertEqual("taken", self.say(starts, text))
                self.asked(starts, "questions")
                self.assertEqual(([text], [], 0), (self.sent(box), starts._talk.doubts, self.told(DOUBT)))

    def test_neg_another_text_never_ends_the_doubt(self):
        starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
        self.doubt(starts)
        self.assertIsNone(self.say(starts, "Linux", word=True))  # the window offers every text as a word first
        for word in (True, False):
            self.assertIsNone(self.say(starts, OTHER, word=word))
        self.assertEqual(starts._talk.doubts, [MAYBE])
        self.assertEqual(self.say(starts, "evet"), "taken")  # a yes much later still answers the open question about it
        self.asked(starts, "questions")
        self.assertEqual(self.sent(box), [MAYBE])

    def test_neg_an_unrelated_message_never_drops_a_held_correction(self):
        starts, box = self.at("readback", said_by_dialog(*READBACK))  # CDX F2, in the order of the finding
        talk = starts._talk
        self.doubt(starts, FIX)
        for word in (True, False):
            self.assertIsNone(self.say(starts, OTHER, word=word))
        self.assertEqual((talk.doubts, talk.stage, self.sent(box)), ([FIX], "readback", []))
        self.assertEqual(self.say(starts, "evet", word=True), "taken")
        self.assertFalse(talk.approves)  # the old read-back is not approved: the correction goes in
        self.assertTrue(until(lambda: self.sent(box) == [FIX]), box.texts)
        self.asked(starts, "readback")  # he sees the read-back again first
        self.assertEqual((talk.doubts, talk.approves, self.rows), ([], False, []))

    def test_neg_two_held_texts_are_answered_oldest_first_and_approve_nothing(self):
        starts, box = self.at("readback", said_by_dialog(*READBACK))
        talk = starts._talk
        self.doubt(starts, FIX)
        self.assertIsNone(self.say(starts, OTHER))
        self.doubt(starts)
        self.assertEqual(talk.doubts, [FIX, MAYBE])
        self.assertEqual(self.say(starts, "evet", word=True), "taken")  # answers the question about FIX only
        self.assertTrue(until(lambda: self.sent(box) == [FIX]), box.texts)
        self.asked(starts, "readback")
        self.assertEqual((talk.doubts, talk.approves), ([MAYBE], False))
        self.assertEqual(self.say(starts, "hayır", word=True), "taken")  # MAYBE was another subject
        self.assertEqual((talk.doubts, talk.approves, talk.stage, self.sent(box), self.told(DOUBT)), ([], False, "readback", [FIX], 2))
        self.assertEqual(self.say(starts, "evet", word=True), "taken")  # nothing is held: the read-back he saw last takes its yes
        self.assertTrue(talk.approves)

    def test_neg_a_yes_with_a_question_mark_is_doubt_and_no_yes(self):
        starts, box = self.at("readback", said_by_dialog(*READBACK))  # CDX F1: "evet?", "evet!?" and forms it did not name
        talk = starts._talk
        for text in ("evet?", "evet!?", "evet ?", "tamam?", "Evet!?", "hayır?"):
            with self.subTest(text=text):
                self.assertIsNone(self.say(starts, text, word=True))
                self.doubt(starts, text)
                self.assertEqual((talk.stage, talk.approves, self.sent(box)), ("readback", False, []))
        for text in ("evet？", "Evet ❓", "tamam ❔\ufe0f"):  # CDX F6: another subject, as with "?"
            with self.subTest(text=text):
                for word in (True, False):
                    self.assertIsNone(self.say(starts, text, word=word))
                self.assertEqual((talk.stage, talk.approves, self.sent(box), len(talk.doubts)), ("readback", False, [], 6))

    def again(self, starts, box, count, sent=()):
        """V2DIALOGTEXT1FIX2: the yes to the doubt about a held yes shows the read-back again; no turn gets the held text."""
        self.assertEqual(self.say(starts, "evet", word=True), "taken")
        self.assertTrue(until(lambda: self.said.count(ROW) == count), self.said)
        self.asked(starts, "readback")
        self.assertEqual((starts._talk.approves, self.sent(box), self.rows, self.brief.exists()), (False, list(sent), [], False))

    def test_neg_a_held_yes_never_approves_the_old_readback(self):
        starts, box = self.at("readback")  # CLREV F1: "evet?" then "evet", and the forms it did not name
        talk = starts._talk
        mark = talk.mark
        for count, text in enumerate(("evet?", "Evet!?", "tamam?", "evet ?", "olur?!"), 2):
            with self.subTest(text=text):
                self.doubt(starts, text)
                self.again(starts, box, count)
                self.assertEqual((talk.doubts, talk.mark), ([], mark))
        self.assertEqual(self.say(starts, "evet", word=True), "taken")  # only a new yes, with nothing held, approves it
        self.assertTrue(talk.approves)

    def test_neg_two_held_texts_with_a_yes_approve_nothing(self):
        for first, second in (("evet?", FIX), (FIX, "evet?")):
            with self.subTest(first=first):
                self.said.clear()
                starts, box = self.at("readback", said_by_dialog(*READBACK))
                talk = starts._talk
                self.doubt(starts, first)
                self.doubt(starts, second)
                if first == FIX:
                    self.assertEqual(self.say(starts, "evet", word=True), "taken")
                    self.assertTrue(until(lambda: self.sent(box) == [FIX]), box.texts)
                    self.asked(starts, "readback")
                    self.assertEqual((talk.doubts, talk.approves), (["evet?"], False))
                    self.again(starts, box, 3, [FIX])
                else:
                    self.again(starts, box, 2)
                    self.assertEqual(talk.doubts, [FIX])
                    self.assertEqual(self.say(starts, "evet", word=True), "taken")
                    self.assertTrue(until(lambda: self.sent(box) == [FIX]), box.texts)
                    self.asked(starts, "readback")
                self.assertEqual((talk.doubts, talk.approves, self.rows), ([], False, []))
                starts.close()

    def test_neg_a_yes_held_at_a_question_never_approves_the_readback_that_came_after(self):
        starts, box = self.at("questions", said_by_dialog(*READBACK))
        self.doubt(starts, "evet?")
        self.assertEqual(self.say(starts, "Windows"), "taken")
        self.asked(starts, "readback")
        self.again(starts, box, 2, ["Windows"])

    def test_neg_a_readback_that_could_not_be_shown_again_ends_the_dialog(self):
        hidden = []
        starts, box = self.at("readback", say=lambda text: text not in hidden and self.keep(text))
        self.doubt(starts, "evet?")
        hidden.append(ROW)
        self.assertEqual(self.say(starts, "evet", word=True), "taken")
        self.ended(starts, "soru gösterilemedi")
        self.assertEqual(self.sent(box), [])

    def test_a_held_text_that_is_no_yes_still_goes_to_the_dialog(self):
        starts, box = self.at("readback", said_by_dialog(*READBACK))
        self.doubt(starts, "hayır?")
        self.assertEqual(self.say(starts, "evet", word=True), "taken")
        self.assertTrue(until(lambda: self.sent(box) == ["hayır?"]), box.texts)  # a correction: the dialog answers it
        self.asked(starts, "readback")
        self.assertEqual((starts._talk.again, starts._talk.approves), (False, False))

    def test_a_held_yes_at_a_question_is_its_answer(self):
        starts, box = self.at("questions", said_by_dialog("Kim kullanacak?"))
        self.doubt(starts, "evet?")
        self.assertEqual(self.say(starts, "evet", word=True), "taken")  # no read-back is open: nothing can be approved
        self.asked(starts, "questions")
        self.assertEqual(self.sent(box), ["evet?"])

    def test_two_yeses_to_the_doubt_about_a_held_yes_show_the_readback_once_more(self):
        starts, box = self.at("readback", said_by_dialog(*READBACK))
        self.doubt(starts, "evet?")
        got, barrier = [], threading.Barrier(2)

        def answer():
            barrier.wait(10)
            got.append(self.say(starts, "evet", word=True))
        threads = [threading.Thread(target=answer) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(got), 2, got)
        self.assertIn("taken", got)
        self.assertTrue(until(lambda: self.said.count(ROW) >= 2), self.said)  # shown again before anything could approve
        if got.count("taken") == 1:  # the other yes met no open question: it approved nothing and reached no turn
            self.asked(starts, "readback")
            self.assertEqual((self.said.count(ROW), starts._talk.approves, self.sent(box)), (2, False, []))
        self.assertNotIn("evet?", self.sent(box))  # whichever came first, the held text itself never reaches the dialog

    def test_neg_a_yes_with_a_question_mark_still_answers_the_first_question(self):
        starts, box = self.at("ask", said_by_dialog(QUESTION))
        self.assertEqual(self.say(starts, "evet?", word=True), "taken")  # "is the dialog wanted?": nothing is approved by it
        self.asked(starts, "questions")
        self.assertEqual((self.sent(box), self.told(DOUBT)), (["evet?"], 0))

    def test_neg_a_reply_after_the_time_ran_out_is_not_taken(self):
        here = threading.current_thread()  # CDX F5: only the thread that answers has seen the night pass, the poll has not
        starts, box = self.at("readback", clock=lambda: 8 * 3600.0 if threading.current_thread() is here else 0.0)
        talk = starts._talk
        self.assertIsNone(self.say(starts, "evet", word=True))
        self.assertEqual((talk.approves, talk.stage, self.told(LAPSED), starts._lapsed), (False, None, 1, False))
        self.ended(starts, "soru yanıtlanmadı")
        self.assertIsNone(self.say(starts, "evet"))
        self.assertEqual((self.sent(box), self.told(LAPSED)), ([], 1))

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
        for text, kind in (("", None), ("Windows", None), ("Windows.", None), ("kimse yok", None), ("？", "other"),
                           ("olur mu﹖", "other"), ("ne ❓", "other"), ("ne ❔\ufe0f", "other"), ("ne؟", "other"), ("a？b", "doubt"),
                           ("\ufe0f", None), (long, None), ("?", "other"), (" ? ", "other"), ("tamam mı?", "other"), (long + "?", "other"),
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

    def test_two_doubtful_texts_at_once_are_both_held(self):
        starts, box = self.at("readback", said_by_dialog(*READBACK))
        talk, barrier = starts._talk, threading.Barrier(2)

        def text(said):
            barrier.wait(10)
            self.say(starts, said)
        threads = [threading.Thread(target=text, args=(said,)) for said in (FIX, MAYBE)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual((sorted(talk.doubts), self.told(DOUBT), talk.approves), (sorted([FIX, MAYBE]), 2, False))
        first, second = talk.doubts
        self.assertEqual(self.say(starts, "evet", word=True), "taken")
        self.assertTrue(until(lambda: self.sent(box) == [first]), box.texts)
        self.assertEqual((talk.doubts, talk.approves), ([second], False))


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

    def test_neg_a_start_of_a_row_with_a_brief_keeps_the_note(self):
        starts, _box, _now = self.lapse()  # CDX F12: a valid row, and no dialog opens for it
        self.assertIsNone(starts.start(host.ITEM, "İş"))
        self.assertEqual((starts._talk, starts._lapsed), (None, True))
        self.assertIsNone(self.say(starts, "merhaba"))
        self.assertEqual(self.told(LAPSED), 1)

    def test_neg_a_dialog_that_could_not_begin_keeps_the_note(self):
        starts, _box, _now = self.lapse()  # CDX F11
        with mock.patch.object(starts, "_spawn", return_value=host.job_sources.Refused("not_available")):
            self.refused(starts.start(NO_BRIEF, "Tarif defteri"), "not_available")
        self.assertEqual((starts._talk, starts._lapsed, NO_BRIEF in starts._busy), (None, True, False))
        self.assertIsNone(self.say(starts, "merhaba"))
        self.assertEqual(self.told(LAPSED), 1)

    def test_neg_a_note_the_window_did_not_show_is_still_owed(self):
        hidden = [LAPSED]  # CDX F10
        starts, _box, _now = self.lapse(say=lambda text: text not in hidden and self.keep(text))
        self.assertIsNone(self.say(starts, "merhaba"))
        self.assertEqual((self.told(LAPSED), starts._lapsed), (0, True))
        hidden.clear()
        for word in (True, False):
            self.assertIsNone(self.say(starts, "merhaba", word=word))
        self.assertEqual((self.told(LAPSED), starts._lapsed), (1, False))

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

    def test_neg_an_unrelated_message_never_drops_a_held_correction(self):
        self.to_readback()  # CDX F2 in the order of the finding, from this computer's window and from a phone
        talk, turns = self.host._starts._talk, len(self.kids.turns)
        self.say(MAYBE)
        self.shown(DOUBT)
        self.say(CHAT)
        self.shown("pong")
        self.phone(CHAT)
        self.shown("pong", 2)
        self.assertEqual((len(self.kids.turns), talk.doubts, talk.stage), (turns, [MAYBE], "readback"))
        self.say("evet")
        self.assertTrue(until(lambda: self.kids.turns[-1] == MAYBE), self.kids.turns)
        self.stage("readback")  # the read-back comes again and needs its own yes
        self.assertEqual((talk.approves, self.briefs(), self.kids.intakes, self.view().open_cards), (False, [], [], frozenset()))

    def nothing_approved(self, turns, count):
        """V2DIALOGTEXT1FIX2: the read-back stands again (count times shown), the child ran no turn and nothing was written."""
        self.shown("tarif eklenip aranabiliyor", count)
        self.stage("readback")
        talk = self.host._starts._talk
        self.assertEqual((self.kids.turns[turns:], talk.approves, self.briefs(), self.kids.intakes, self.view().open_cards),
                         ([], False, [], [], frozenset()))

    def test_neg_a_held_yes_shows_the_readback_again_and_leaves_no_brief(self):
        self.to_readback()  # CLREV F1 through the code of the real child, which reads "evet?" as a yes
        turns = len(self.kids.turns)
        self.say("evet?")
        self.shown(DOUBT)
        self.phone("evet")  # a phone's yes is chat: it neither confirms the held text nor approves
        self.shown("pong")
        self.assertEqual((self.host._starts._talk.doubts, self.briefs()), (["evet?"], []))
        self.say("evet")
        self.nothing_approved(turns, 2)
        self.assertEqual(self.host._starts._talk.doubts, [])
        self.say("evet")  # the new yes to the read-back he has just seen again
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())
        self.assertEqual((self.briefs(), self.kids.turns[turns:]), ([f"{self.row}.json"], ["evet"]))

    def test_neg_two_held_texts_with_a_yes_leave_no_brief(self):
        self.to_readback()
        talk, turns = self.host._starts._talk, len(self.kids.turns)
        self.say("Evet!?")
        self.shown(DOUBT)
        self.say(MAYBE)
        self.shown(DOUBT, 2)
        self.assertEqual(talk.doubts, ["Evet!?", MAYBE])
        self.say("evet")  # confirms the oldest, the held yes: shown again, the other text stays held
        self.nothing_approved(turns, 2)
        self.assertEqual(talk.doubts, [MAYBE])
        self.say("evet")  # confirms the second: the child gets that one and reads it as no yes
        self.assertTrue(until(lambda: self.kids.turns[turns:] == [MAYBE]), self.kids.turns)
        self.stage("readback")
        self.assertEqual((talk.doubts, talk.approves, self.briefs(), self.kids.intakes, self.view().open_cards),
                         ([], False, [], [], frozenset()))


class OwnWindowTextTests(own_window.WindowCase):
    """HOSTPACK3 on this PC's own window over 127.0.0.1."""

    def count(self, words):
        return sum(words == row.text for row in self.host._service.view(port.LOCAL_DEVICE).rows)

    def test_neg_a_paged_window_keeps_the_text_held(self):
        small = mock.patch.dict(port.WINDOW_ROWS, {name: 4 for name in port.WINDOW_ROWS if name != "ring"})
        small.start()
        self.addCleanup(small.stop)
        self.serve()
        self.write_row(self.own)
        self.press_start(self.own)
        self.answer(self.own, "evet", "questions")
        self.answer(self.own, own_window.FACTS, "questions")
        self.need(self.own, lambda: self.reads(self.own, "definition_of_done"), "the second round")
        self.answer(self.own, own_window.REST, "readback")
        talk = self.starts._talk
        self.settle(self.own)
        self.own.showOlder()
        self.need(self.own, lambda: self.own._newer, "the older page")
        seen, (say, *rest) = [], self.starts._ui

        def paged(text):  # he pages back while the service adds the row: typing alone brings the newest page back
            inner = self.host._service._inner
            inner._ends[inner._own] = inner._all_entries()[-2]["id"]  # one row back: all but the newest
            seen.append(say(text))
            return seen[-1]
        self.starts._ui = (paged, *rest)
        self.type(self.own, MAYBE)
        self.assertTrue(until(lambda: talk.doubts == [MAYBE]), (talk.doubts, seen))
        self.settle(self.own)
        self.assertEqual([False], seen)  # the row was added, and the page he had open did not show it
        self.assertEqual((0, "readback"), (self.count(MAYBE), self.stage))
        self.type(self.own, "evet")  # of the window that never showed the question
        self.assertTrue(until(lambda: not talk.doubts))
        self.settle(self.own)
        self.assertEqual((False, 0, ()), (talk.approves, self.count(MAYBE), tuple(self.host._service.view(port.LOCAL_DEVICE).open_cards)))

    def test_nine_numbered_answers_over_the_own_window(self):
        real = own_window.Kids.propose
        seen = []

        def propose(kids, kind, context):
            if kind != "questions":
                seen.append(context["text"])
                context = {**context, "text": own_window.FACTS if context["text"] == NINE else context["text"]}
            return real(kids, kind, context)
        with mock.patch.object(own_window.Kids, "propose", propose):
            self.serve()
            self.write_row(self.own)
            self.press_start(self.own)
            self.answer(self.own, "evet", "questions")
            self.type(self.own, NINE)
            self.need(self.own, lambda: self.reads(self.own, "definition_of_done"), "the second round")
            self.settle(self.own)
        self.assertEqual(([NINE], 0, 0), (seen, self.count(DOUBT), self.count(NINE)))
        self.assertEqual("questions", self.stage)



class OwnWindowCardTests(own_window.WindowCase):
    """E2HOST1: "Aç" in this PC's own window over 127.0.0.1, on the service the host builds."""

    def answered(self, *names):
        out = self.temp / "cikti"
        out.mkdir()

        class Writer(host.Brain):
            def ask(me, *_args, **_more):
                for name in names:
                    (out / name).write_bytes(b"# Rapor")
                return brain_port.Reply("yazdim", False, brain_port.Counters(0, 0.0, 0, 0), outputs=names)
        self.serve(brain=Writer, output_folder=str(out))
        self.type(self.own, "yaz")
        self.need(self.own, lambda: any(row.text == "yazdim" for row in self.own._vm.rows), "the answer")
        self.opened = []
        self.own.outputOpenRequested.connect(lambda *args: self.opened.append(args))
        self.own.setOutputReady(True)
        return out, next(row.entry_id for row in self.own._vm.rows if row.text == "yazdim")

    def test_open_on_an_answers_file_shows_the_card_on_the_built_service(self):
        _out, entry = self.answered("rapor.md")
        self.own.outputOpen(entry, 0)
        self.need(self.own, lambda: self.own._vm.holo is not None, "the card")
        self.assertEqual({"kind": "text", "title": "rapor.md", "text": "# Rapor"}, self.own._vm.holo)
        self.assertEqual([], self.opened)

    def test_a_kind_the_card_cannot_show_falls_back_to_windows(self):
        out, entry = self.answered("rapor.docx", "bos.md")
        self.own.outputOpen(entry, 0)
        self.need(self.own, lambda: self.opened == [(entry, 0)], "Windows opens the document")
        (out / "bos.md").write_bytes(b"")  # a text with nothing in it is no card
        self.own.outputOpen(entry, 1)
        self.need(self.own, lambda: self.opened == [(entry, 0), (entry, 1)], "Windows opens the refused file")
        self.assertIsNone(self.own._vm.holo)


class Recovered(own_window.tlr.Children):
    """The sweep at start names the cut runs too, as the real child does: their old jobs become rows of this service."""

    def __call__(self, argv, *a, **k):
        child = super().__call__(argv, *a, **k)
        if argv[argv.index("--mode") + 1] == "recover":
            own_window.tlr.report(argv).write_text(json.dumps({"end": "done", "runs": self.cut}), encoding="utf-8")
        return child


class LiveRowTests(own_window.WindowCase, own_window.tlr.ResumeCase):
    """LIVEROWS1: what the rows of a live job say in this PC's own window, over 127.0.0.1."""

    RUN, NAME = own_window.tlr.RUN, own_window.tlr.NAME
    quiet = own_window.WindowCase.quiet

    def setUp(self):
        super().setUp()
        self.patch(own_window.tlr, "Children", Recovered)

    def cut_window(self, **more):
        self.cut_boot(self.RUN, store=lambda: self.store, **more)
        self.own = self.connect(self.remote(self.keep["key"]))
        self.need(self.own, lambda: self.shown(self.own, self.RUN), "the run's row")

    def rows(self):
        """Every job row the window holds; the window has the same ones as the view of this PC."""
        self.settle(self.own)
        return [row for part in self.own._jobs.values() if isinstance(part, (list, tuple)) for row in part
                if isinstance(row, dict)]

    def titles(self):
        return [row.get("title", "") for row in self.rows()]

    def no_raw_id(self):
        for text in self.titles():
            self.assertNotRegex(text, r"[0-9a-f]{12}|item-|work_run", text[:80])

    def ended(self, word):
        """A job that he started in this service ends with this word -> what its row says after the title."""
        self.boot(work=Recovered(), store=lambda: self.store)
        self.click(self.offered())
        self.assertTrue(until(self.runs))
        self.end(runs=[], reason=f"live: {word}")
        self.own = self.connect(self.remote(self.keep["key"]))
        return self.need(self.own, lambda: self.live(self.own, "done").get("title"), "the ended job").split(" · ")[-1]

    def test_neg_no_row_shows_a_raw_id(self):
        for briefs, name in ((True, self.NAME), (False, "İş")):  # without a brief there is no title to show
            with self.subTest(briefs=briefs):
                self.cut_window(briefs=briefs)
                self.no_raw_id()
                old, = (job for job in self.host._jobs._jobs.values() if job.id in self.host._jobs._cut_rows)
                self.assertEqual(old.title, name)
                self.assertTrue(self.shown(self.own, self.RUN)["title"].startswith(name))
                self.host.stop(5.0)

    def test_neg_an_unknown_end_word_shows_the_general_sentence(self):
        self.assertEqual(self.ended("new_word_of_tomorrow"), job_sources.LIVE_OTHER)
        self.no_raw_id()

    def test_a_changed_brief_says_so(self):
        says = "İşin metni onayından sonra değişti; yeniden ekle ve onayla"
        self.assertEqual(self.ended("brief_changed"), says)
        self.host.stop(5.0)
        self.cut_window()  # and the same when a restart cut the run and the second click finds it
        self.work.told["resume"] = {"end": "failed", "reason": "brief_changed"}
        self.own.goJob(self.RUN)
        row = self.need(self.own, lambda: says in self.shown(self.own, self.RUN).get("title", "")
                        and self.shown(self.own, self.RUN), "the sentence")
        self.assertFalse(row.get("go"))
        self.assertEqual((self.jobs(self.RUN), self.cards()), ([], ()))

    def test_used_up_sessions_say_why(self):
        for word, says in (
                ("sessions_used_up", "Oturumlar bitti; yeniden ekle: küçük adım ya da çok oturum"),
                ("time_used_up", "Süre bitti; yeniden ekle: daha küçük adım ya da çok süre")):
            with self.subTest(word):
                self.assertEqual(self.ended(word), says)
                self.assertFalse(any(row.get("go") for row in self.rows()))
                self.assertEqual(self.cards(), ())
                self.host.stop(5.0)
                self.temp = self.temp / "next"
                self.temp.mkdir()

    def test_a_cut_job_has_one_row(self):
        self.cut_window()
        self.assertEqual(len(self.host._jobs._cut_rows), 1)  # the old job is there, only not as a second row
        row, = self.rows()
        self.assertEqual((row["id"], "Yarım kaldı" in row["title"], bool(row.get("go"))), (self.RUN, True, True))
        self.own.goJob(self.RUN)
        self.need(self.own, lambda: self.live(self.own, "running"), "the job goes on")
        row, = self.rows()
        self.assertEqual((row["kind"], row["title"].startswith(self.NAME)), ("work_run", True))
        self.end(runs=[], reason="live: sessions_used_up")
        self.need(self.own, lambda: self.live(self.own, "done"), "the job ended")
        row, = self.rows()
        self.assertTrue(row["title"].startswith(self.NAME), row["title"][:80])
