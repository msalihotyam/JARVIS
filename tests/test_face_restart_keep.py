"""V2RESTARTKEEP1: what waited before a restart is there after it, or one line says that it is gone (F5, F6, F7)."""
import json
import threading
from types import SimpleNamespace
from unittest import mock

from jarvis import job_sources, talk_attach_index, talk_topics
from jarvis.face import file_blobs
from jarvis.face import local_service as ls
from jarvis.face import port, service_host, wire
from jarvis.face.port import Command
from tests import test_face_local_service as local
from tests import test_face_service_host as host
from tests import test_live_mark as live
from tests import test_own_window as own_window
from tests import test_start_chain as chain
from tests import test_work_starts_dialog as dialog
from tests.test_face_net_server import Harness, req
from tests.test_face_service_host import ITEM, until

ON, OFF, BACK = "phone_approve_on", "phone_approve_off", ls._PHONE_OFF_AGAIN
FIXED = sorted(ls._KEPT_LINES - {BACK})
PRIVATE = "Kira borcum 4200 lira"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
OWN, PHONE = "b" * 16, "c" * 16


class RecordCase(local.Case):
    """LocalService over one record file; again() is the next start over it."""

    def setUp(self):
        self.path, self.clock = self.tmp() / "pc_keyed.jsonl", local.Tick()  # one clock: a later start is later

    def again(self):
        return self.service(log=ls.KeyedFile(self.path), clock=self.clock)

    def lines(self):
        if not self.path.exists():
            return []
        return [json.loads(raw) for raw in self.path.read_text("utf-8").split("\n") if raw]

    def put(self, *lines):
        with self.path.open("a", encoding="ascii", newline="\n") as out:
            for n, line in enumerate(lines, len(self.lines())):
                out.write(json.dumps({"key": f"x:{n}", **line} if type(line) is dict else line) + "\n")

    def receipt(self, text, **more):
        return {"who": "system", "note": "voice", "text": text, "after": "", **more}


class PhoneLineTests(RecordCase):
    """F5: the switch is off after every start and only one line, once, says that it was on."""

    def test_neg_the_switch_is_off_after_a_restart_and_nothing_sets_it_from_the_record(self):
        first = self.again()
        self.assertIsInstance(first.send({"name": ON}), Command)
        self.assertIs(True, first.phone_approve_on())
        first.stop()
        second = self.again()  # the map's test: a second service over the same folder
        self.assertIs(False, second.phone_approve_on())
        self.assertEqual([BACK], self.texts(second))

    def test_neg_the_line_comes_once(self):
        first = self.again()
        first.send({"name": ON})
        first.stop()
        for _start in range(3):
            svc = self.again()
            self.assertEqual([BACK], self.texts(svc))
            svc.stop()
        self.assertEqual(1, sum(line.get("text") == BACK for line in self.lines()))

    def test_neg_no_line_when_it_was_off_or_never_used(self):
        self.assertEqual([], self.texts(self.again()))
        first = self.again()
        first.send({"name": ON})
        first.send({"name": OFF})
        first.stop()
        self.assertEqual([], self.texts(self.again()))

    def test_neg_a_repeated_press_writes_nothing_new(self):
        svc = self.again()
        for name in (OFF, ON, ON, OFF, OFF):
            svc.send({"name": name})
        self.assertEqual([True, False], [line["on"] for line in self.lines() if line.get("note") == "phone"])

    def test_neg_an_odd_note_says_nothing_and_opens_nothing(self):
        for on in ("true", 1, "on", [True], None):
            self.put({"who": "system", "note": "phone", "on": on})
        svc = self.again()
        self.assertEqual(([], False), (self.texts(svc), svc.phone_approve_on()))
        for line in self.lines():  # each alone: only the last one of a record counts
            self.assertEqual(([], "", False), ls._kept(SimpleNamespace(read=lambda line=line: [line])), line)

    def test_neg_a_note_that_cannot_be_written_never_stops_the_switch(self):
        svc = self.again()
        for failing in (mock.Mock(side_effect=OSError("full")), mock.Mock(return_value="unknown")):
            with mock.patch.object(svc._record, "append", failing):
                svc.send({"name": ON})
                self.assertIs(True, svc.phone_approve_on())
                svc.send({"name": OFF})
                self.assertIs(False, svc.phone_approve_on())
            self.assertEqual(2, failing.call_count)

    def test_neg_a_line_that_could_not_be_written_is_owed_to_the_next_start(self):
        first = self.again()
        first.send({"name": ON})
        first.stop()
        with mock.patch.object(ls.KeyedFile, "append", side_effect=OSError("full")):
            second = self.again()
            self.assertEqual([BACK], self.texts(second))  # shown all the same
            second.stop()
        self.assertEqual([BACK], self.texts(self.again()))

    def test_on_again_after_the_line_is_said_again_at_the_next_start(self):
        for count in (1, 2):
            svc = self.again()
            svc.send({"name": ON})
            svc.stop()
            nxt = self.again()
            self.assertEqual([BACK] * count, self.texts(nxt))
            nxt.stop()


class ReceiptTests(RecordCase):
    """F7: the fixed receipts stand in the record; nothing he said or that names his work does."""

    def test_seven_receipts_are_all_there_and_there_again_after_a_restart(self):
        svc = self.again()
        for text in FIXED[:7]:  # the map's test: with the cap of six the first one was gone
            svc._say_row(text)
        self.assertEqual(FIXED[:7], self.texts(svc))
        svc.stop()
        self.assertEqual(FIXED[:7], self.texts(self.again()))

    def test_the_screened_receipt_survives_a_restart(self):
        svc = self.again()
        svc._say_row(ls.DORA_NOTE)
        svc.stop()
        self.assertEqual([ls.DORA_NOTE], self.texts(self.again()))

    voice, say = local.VoiceCmdTests.voice, local.VoiceCmdTests.say

    def test_seven_spoken_commands_leave_seven_receipts(self):
        svc, jobs = self.voice(("j1", "A", "running", True), log=ls.KeyedFile(self.path), clock=self.clock)
        for _n in range(7):
            self.say(svc, "iptal")  # its question is not kept: after a restart nothing waits for that answer
            self.assertEqual(ls._VOICE_NO_PENDING, self.say(svc, "evet devam"))
        svc.stop()
        self.assertEqual(([ls._VOICE_NO_PENDING] * 7, []), (self.texts(self.again()), jobs.stops))

    def test_neg_a_private_line_never_reaches_the_record(self):
        svc = self.again()
        svc._say_row(PRIVATE)
        svc._say_row(FIXED[0])
        self.assertEqual([PRIVATE, FIXED[0]], self.texts(svc))
        self.assertNotIn("4200", self.path.read_text("utf-8"))
        svc.stop()
        self.assertEqual([FIXED[0]], self.texts(self.again()))

    def test_neg_no_kept_line_is_a_question_or_has_a_place_for_his_words(self):
        for text in ls._KEPT_LINES:
            self.assertNotRegex(text, r"[{}]|%s|\?\s*$")
        for name in ("_START_ASK", "_FIX_CONFIRM", "_FIX_ASK", "_FIX_SENDING"):
            self.assertNotIn(getattr(ls, name), ls._KEPT_LINES)

    def test_neg_a_line_outside_the_closed_list_or_of_a_wrong_type_is_left_out(self):
        self.put([1], "x", 3, None, self.receipt(PRIVATE), self.receipt(None), self.receipt([FIXED[0]]), self.receipt(7),
                 self.receipt(FIXED[0] + " "), self.receipt(FIXED[1], after=5), self.receipt(FIXED[2], after=["in:pc:1"]))
        with mock.patch.object(ls.KeyedFile, "read", return_value=[[1], "x", 3, None, *(
                line for line in self.lines() if type(line) is dict)]):
            rows, last, owed = ls._kept(ls.KeyedFile(self.path))
        self.assertEqual(([FIXED[1], FIXED[2]], "", False), ([row["text"] for row in rows], last, owed))
        self.assertEqual(["", ""], [row["after"] for row in rows])

    def test_neg_a_foreign_key_is_no_place_for_a_receipt(self):
        lines = [{"key": "in:pc:a"}, {"key": "x:9"}, {"who": "system", "note": "voice", "text": FIXED[0]}]
        rows, last, _owed = ls._kept(SimpleNamespace(read=lambda: lines))
        self.assertEqual((["in:pc:a"], "in:pc:a"), ([row["after"] for row in rows], last))

    def test_neg_an_unreadable_record_keeps_nothing_and_blocks_nothing(self):
        for error in (OSError("locked"), ValueError("bad"), RuntimeError("x")):
            self.assertEqual(([], "", False), ls._kept(SimpleNamespace(read=mock.Mock(side_effect=error))))

    def test_neg_only_the_last_fifty_are_loaded_and_shown(self):
        many = [FIXED[n % len(FIXED)] for n in range(ls._KEPT_ROWS + 7)]
        self.put(*(self.receipt(text) for text in many))
        svc = self.again()
        self.assertEqual(ls._KEPT_ROWS, len(ls._kept(svc._record)[0]))
        self.assertEqual(many[-ls._KEPT_ROWS:], [row["text"] for row in svc._voice_rows])
        self.assertEqual(many[-len(self.texts(svc)):], self.texts(svc))  # the window has its own cap
        svc._say_row(FIXED[0])
        self.assertEqual((many + [FIXED[0]])[-ls._KEPT_ROWS:], [row["text"] for row in svc._voice_rows])

    def test_neg_other_lines_stay_the_last_six_and_push_no_receipt_out(self):
        svc = self.again()
        svc._say_row(FIXED[0])
        for n in range(ls._VOICE_ROWS + 3):
            svc._say_row(f"soru {n}")
        self.assertEqual([FIXED[0], *(f"soru {n}" for n in range(3, ls._VOICE_ROWS + 3))], self.texts(svc))

    def test_neg_a_receipt_that_cannot_be_written_is_still_shown(self):
        svc = self.again()
        with mock.patch.object(svc._record, "append", side_effect=OSError("full")):
            self.assertTrue(svc._say_row(FIXED[0]))
        self.assertEqual([FIXED[0]], self.texts(svc))

    def test_a_kept_receipt_stands_at_its_place_among_the_turns(self):
        svc = self.again()
        ids = [svc.send(local.text("merhaba")).entry_id]
        self.assertTrue(until(lambda: len(svc.view().rows) >= 2 and not svc._waiting()))
        svc._say_row(FIXED[0])
        ids.append(svc.send(local.text("nasıl gidiyor")).entry_id)
        self.assertTrue(until(lambda: len(svc.view().rows) >= 5 and not svc._waiting()))
        before = self.texts(svc)
        svc.stop()
        nxt = self.again()
        self.assertEqual(before, self.texts(nxt))
        nxt.send(local.text("yeni"))
        self.assertTrue(until(lambda: len(nxt.view().rows) >= len(before) + 2))
        self.assertEqual(before, self.texts(nxt)[:len(before)])  # a new turn moves no old receipt


class CardCase(host.StartCase):
    """WorkStarts over one state folder; run() is a start whose lines the window shows (or not) as shown says."""

    def run_(self, shown=True, texts=lambda item_id: "Tarif defteri", **kw):
        self.lost = []  # what this run said by itself
        with mock.patch.object(service_host.WorkStarts, "bind"):
            starts = self.make(**kw)
        starts.bind(lambda text: self.lost.append(text) or shown, self.show, lambda: self.changes.append(1), texts)
        return starts

    @property
    def waits(self):
        return self.folder / "start_waits"

    def marks(self):
        return sorted(p.name for p in self.waits.iterdir()) if self.waits.exists() else []

    def mark(self, *names):
        self.waits.mkdir(exist_ok=True)
        for name in names:
            (self.waits / name).touch()

    def gone(self):
        """The lines about a restart, once one is there."""
        self.assertTrue(until(lambda: self.lines()), self.lost)
        return self.lines()

    def lines(self):
        return [text for text in self.lost if text.startswith("Jarvis yeniden başladı")]


class CardGoneTests(CardCase):
    """F6: a card that waited is gone after a restart, never half approved, and one line names it and the way back."""

    def test_neg_an_open_card_is_named_as_gone_and_its_old_id_starts_nothing(self):
        first = self.run_()
        card = self.card(first)  # the map's test: an open card, close, a new WorkStarts over the same folder
        self.assertEqual([ITEM], self.marks())
        first.close()
        calls = len(self.runs.started)
        second = self.run_()
        self.assertEqual([service_host._gone_line(["Tarif defteri"], 1)], self.gone())
        self.assertIn("“Tarif defteri”", self.lost[0])
        self.assertIn("Başlat", self.lost[0])  # how to get it again
        self.refused(second.tap(card, "approve"), "unknown card")
        self.assertEqual(calls, len(self.runs.started))
        self.assertTrue(until(lambda: self.marks() == []))

    def test_neg_only_a_card_shown_again_in_this_run_takes_the_yes(self):
        first = self.run_()
        old = self.card(first)
        first.close()
        second = self.run_()
        self.gone()
        new = self.card(second)
        self.assertNotEqual(old, new)
        self.refused(second.tap(old, "approve"), "unknown card")
        self.assertEqual(([], ()), (self.runs.started, tuple(second.waiting())))
        self.assertIsNone(second.tap(new, "approve"))
        self.assertTrue(until(lambda: second.waiting()))  # approved; it waits for the quota reading this folder has not
        self.assertEqual("item-" + ITEM, second.waiting()[0][0])

    def test_neg_the_line_comes_once(self):
        first = self.run_()
        self.card(first)
        first.close()
        second = self.run_()
        self.gone()
        self.assertTrue(until(lambda: self.marks() == []))
        second.close()
        self.run_()
        self.assertEqual([], self.lost)

    def test_neg_a_directory_under_start_waits_is_not_announced(self):
        (self.waits / ITEM).mkdir(parents=True)
        self.mark("0" * 16)
        self.run_()
        self.assertTrue(until(self.lines))
        self.assertEqual([service_host._gone_line(["Tarif defteri"], 1)], self.lines())  # the file alone, not two jobs
        self.assertTrue((self.waits / ITEM).is_dir())

    def test_neg_an_answered_card_is_not_named(self):
        for choice in ("reject", "approve"):
            with self.subTest(choice):
                starts = self.run_()
                starts.tap(self.card(starts), choice)
                self.assertTrue(until(lambda: self.marks() == []), choice)
                starts.close()

    def test_neg_a_line_that_was_not_shown_stays_owed(self):
        self.mark(ITEM)
        over, tell_gone = threading.Event(), service_host.WorkStarts._tell_gone

        def told(starts, gone):
            tell_gone(starts, gone)
            over.set()
        with mock.patch.object(service_host.WorkStarts, "_tell_gone", told):
            first = self.run_(shown=False)
        self.assertTrue(over.wait(20))  # it had its chance to touch the file
        self.assertEqual(1, len(self.gone()))
        self.assertEqual([ITEM], self.marks())
        first.close()
        self.run_()
        self.assertEqual(1, len(self.gone()))

    def test_neg_a_card_the_window_did_not_show_leaves_no_file(self):
        starts, self.showing = self.run_(), False
        with mock.patch.object(starts, "_keep_mark", wraps=starts._keep_mark) as kept:
            self.assertIsNone(starts.start(ITEM, "Tarif defteri"))
            self.assertTrue(until(lambda: self.rows and kept.call_count >= 2 and self.marks() == []), self.marks())

    def test_neg_a_card_of_no_row_writes_no_file(self):
        starts = self.run_()
        for n, run in enumerate(("item-" + "G" * 16, "other", "")):
            self.assertTrue(starts._show({"card_id": f"c{n}", "state": "PENDING", "text": f"plan {run}\n{'0' * 64}\nx"}))
        self.assertEqual([], self.marks())

    def test_neg_a_closed_service_changes_no_file(self):
        starts = self.run_()
        self.card(starts)
        starts.close()
        self.mark("0" * 16)  # nothing of this row waits: an open service would take its file away
        starts._keep_mark(ITEM)
        starts._keep_mark("0" * 16)
        self.assertEqual(["0" * 16, ITEM], self.marks())

    def test_neg_a_row_asked_again_before_the_line_keeps_its_file(self):
        self.mark(ITEM)
        go = threading.Event()
        starts = self.run_(texts=lambda item_id: "Tarif defteri" if go.wait(20) else None)
        with mock.patch.object(starts, "_keep_mark", wraps=starts._keep_mark) as kept:
            card = self.card(starts)  # shown again while the line still waits for its text
            before = kept.call_count
            go.set()
            self.gone()
            self.assertTrue(until(lambda: kept.call_count > before))
        self.assertEqual([ITEM], self.marks())
        self.assertIsNone(starts.tap(card, "reject"))


class GoneLineTests(CardCase):
    """The line itself: what is no row name is not read, and it stays one short line."""

    def test_neg_a_file_of_another_name_is_not_named(self):
        self.mark("notes.txt", "A" * 16, "f" * 15, "f" * 17)
        self.run_()
        self.mark(ITEM)
        self.run_()
        self.assertEqual([service_host._gone_line(["Tarif defteri"], 1)], self.gone())
        self.assertTrue(until(lambda: ITEM not in self.marks()))
        self.assertEqual(4, len(self.marks()))  # a foreign file is left alone

    def test_neg_a_folder_that_cannot_be_read_stops_no_start(self):
        self.waits.write_bytes(b"x")  # a file where the folder belongs
        starts = self.run_()
        self.card(starts)  # and a mark that cannot be written stops no card
        self.assertEqual([], self.lines())
        self.assertEqual(b"x", self.waits.read_bytes())

    def test_neg_many_rows_are_counted_and_not_listed(self):
        self.mark(*(f"{n:016x}" for n in range(7)))
        self.run_(texts=lambda item_id: f"iş {int(item_id, 16)}")
        self.assertIn("“iş 0”, “iş 1”, “iş 2” ve 4 iş daha.", self.gone()[0])

    def test_neg_a_long_text_is_cut_and_stays_one_line(self):
        self.mark(ITEM)
        self.run_(texts=lambda item_id: "a\n\n" + "b" * 500)
        self.assertEqual([service_host._gone_line(["a " + "b" * 78], 1)], self.gone())

    def test_neg_unknown_texts_are_waited_for_and_then_only_counted(self):
        asked = []
        self.mark(ITEM)
        self.run_(texts=lambda item_id: asked.append(item_id))
        self.assertIn(": 1 iş.", self.gone()[0])
        self.assertEqual(service_host.GONE_TRIES, len(asked))

    def test_a_text_that_comes_with_the_first_feed_is_named(self):
        asked = []
        self.mark(ITEM)
        self.run_(texts=lambda item_id: asked.append(item_id) or ("Tarif defteri" if len(asked) > 2 else None))
        self.assertIn("“Tarif defteri”", self.gone()[0])

    def test_neg_a_close_while_the_texts_are_waited_for_says_nothing(self):
        self.mark(ITEM)
        asked = threading.Event()
        starts = self.run_(texts=lambda item_id: asked.set())
        self.assertTrue(asked.wait(20))
        starts.close()
        self.assertEqual([ITEM], self.marks())

    def test_neg_a_closed_service_asks_for_no_text_again(self):
        starts, parts = self.run_(), []
        closed = SimpleNamespace(wait=lambda seconds: True, is_set=lambda: True, set=lambda: None)
        with mock.patch.object(starts, "_halt", closed), \
                mock.patch.object(starts, "_tell", lambda part, *_args: parts.append(part)):
            starts._tell_gone([ITEM])
        self.assertEqual(1, parts.count(3))


class DialogGoneTests(CardCase, dialog.DialogCase):
    """F6 and OPEN ISSUE 1 on WorkStarts: an open question is named as gone; a held text goes to one place, once."""

    def test_neg_an_open_question_is_named_as_gone_after_a_restart(self):
        for stage in ("ask", "questions", "readback"):
            with self.subTest(stage):
                first, _box = self.at(stage)
                self.assertEqual([host.NO_BRIEF], self.marks())
                first.close()
                second = self.run_()
                self.assertEqual([service_host._gone_line(["Tarif defteri"], 1)], self.gone())
                self.assertIsNone(second._talk)  # the question itself is not back: nothing takes a yes
                self.assertIsNone(second.answer("evet", True, lambda text: True))
                self.assertTrue(until(lambda: self.marks() == []))
                second.close()

    def test_neg_an_ended_question_leaves_no_file(self):
        self.lapse()
        self.assertTrue(until(lambda: self.marks() == []))

    def test_neg_a_no_gives_the_text_out_once_and_not_to_the_dialog(self):
        starts, box = self.at("questions")
        self.assertIsNone(starts.released())
        self.doubt(starts)
        self.assertIsNone(starts.released())  # the question is open: nothing for the chat yet
        self.assertEqual("taken", self.say(starts, "hayır", word=True))
        self.assertEqual(dialog.MAYBE, starts.released())
        self.assertIsNone(starts.released())
        self.assertEqual(([], "questions"), (self.sent(box), starts._talk.stage))

    def test_neg_a_yes_gives_the_text_to_the_dialog_once_and_not_out(self):
        starts, box = self.at("questions", host.said_by_dialog("Kim kullanacak?"))
        self.doubt(starts)
        self.assertEqual("taken", self.say(starts, "evet", word=True))
        self.assertTrue(until(lambda: self.sent(box) == [dialog.MAYBE]), self.sent(box))
        self.assertIsNone(starts.released())

    def test_neg_two_held_texts_come_out_one_per_no(self):
        starts, box = self.at("questions")
        self.doubt(starts)
        self.doubt(starts, "yarın hava nasıl")
        out = []
        for _answer in range(2):
            self.assertEqual("taken", self.say(starts, "hayır", word=True))
            out.append(starts.released())
        self.assertEqual(([dialog.MAYBE, "yarın hava nasıl"], []), (sorted(out), self.sent(box)))
        self.assertIsNone(starts.released())

    def test_neg_a_question_nobody_saw_holds_nothing(self):
        starts, box = self.at("questions")
        starts._ui = (mock.Mock(side_effect=OSError("no row")), *starts._ui[1:])
        self.assertIsNone(self.say(starts, dialog.MAYBE))  # so the chat answers it
        self.assertEqual(([], []), (starts._talk.doubts, self.sent(box)))
        self.assertIsNone(starts.released())
        starts._ui = (lambda text: False, *starts._ui[1:])  # HOSTPACK3 F3: the row stands, he only paged away from it
        self.assertEqual("held", self.say(starts, dialog.MAYBE))
        self.assertEqual(([dialog.MAYBE], []), (starts._talk.doubts, self.sent(box)))

    def test_neg_a_text_held_at_the_end_of_the_dialog_is_named_as_lost(self):
        now = [0.0]
        starts, box = self.at("questions", clock=lambda: now[0])
        self.doubt(starts)
        now[0] += 8 * 3600
        self.ended(starts, "soru yanıtlanmadı")
        self.assertTrue(until(lambda: service_host.HELD_LOST in self.said), self.said)
        self.assertEqual(1, self.said.count(service_host.HELD_LOST))
        self.assertEqual((None, []), (starts.released(), self.sent(box)))

    def test_neg_a_text_lost_while_its_question_is_said_does_not_go_to_the_chat_too(self):
        now, said = [0.0], []
        starts, box = self.at("questions", clock=lambda: now[0])
        talk = starts._talk

        def tell(text):
            said.append(text)
            if text != service_host.DOUBT_ASK:
                return True
            now[0] += 8 * 3600  # the dialog ends just now and names the text as lost
            self.assertTrue(until(lambda: service_host.HELD_LOST in said and not talk.doubts), said)
            return False
        starts._ui = (tell, *starts._ui[1:])
        self.assertEqual("held", self.say(starts, dialog.MAYBE))
        self.assertEqual((1, None, []), (said.count(service_host.HELD_LOST), starts.released(), self.sent(box)))

    def test_neg_a_dialog_that_ends_with_nothing_held_names_no_loss(self):
        self.lapse()
        self.assertNotIn(service_host.HELD_LOST, self.said)

    def test_neg_two_noes_at_once_give_the_text_out_once(self):
        starts, _box = self.at("questions", *[host.said_by_dialog("Kim kullanacak?")] * 4)  # a later "hayır" is an answer
        self.doubt(starts)
        gate, out = threading.Barrier(4), []

        def no():
            gate.wait(20)
            self.say(starts, "hayır", word=True)
            out.append(starts.released())
        threads = [threading.Thread(target=no) for _n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(([dialog.MAYBE], 4), ([text for text in out if text], len(out)))


class HeldChatTests(RecordCase):
    """OPEN ISSUE 1 on LocalService: held is no chat turn; a "hayır" sends the text once."""
    voice, started = local.VoiceCmdTests.voice, local.StartCommandTests.started

    def ready(self, answer="held", freed=(), **kw):
        svc, fake = self.started(**kw)
        left = list(freed)
        fake.answer = lambda text, word, screen: answer
        fake.released = lambda: left.pop(0) if left else None
        return svc, fake

    def test_neg_a_held_text_is_no_chat_turn(self):
        svc, _fake = self.ready()
        got = svc.send(local.text(PRIVATE))
        self.assertIsNone(got.entry_id)
        self.assertEqual("send_text", got.name)
        self.assertFalse(svc._waiting())
        self.assertEqual(([], []), (self.brain.asked, self.texts(svc)))

    def test_neg_a_released_text_is_sent_once(self):
        svc, _fake = self.ready("taken", [PRIVATE])
        got = svc.send(local.text("hayır"))
        self.assertTrue(got.entry_id.startswith("in:pc:"), got)
        self.assertTrue(until(lambda: len(self.brain.asked) == 1))
        self.assertIsNone(svc.send(local.text("hayır")).entry_id)
        self.assertEqual(1, len(self.brain.asked))
        self.assertEqual((1, 1), (self.texts(svc).count(ls._HELD_SENT), self.texts(svc).count(PRIVATE)))

    def test_neg_a_broken_release_sends_nothing(self):
        def broken():
            raise RuntimeError("x")
        for name, released in (("raises", broken), ("number", lambda: 7), ("bytes", lambda: b"x"), ("missing", None)):
            with self.subTest(name):
                svc, fake = self.ready("taken")
                fake.released = released
                self.assertIsNone(svc.send(local.text("hayır")).entry_id)
                self.assertEqual([], self.brain.asked)
                self.assertNotIn(ls._HELD_SENT, self.texts(svc))

    def test_neg_a_refused_text_is_named_and_not_called_sent(self):
        svc, _fake = self.ready("taken", [PRIVATE])
        with mock.patch.object(svc, "_put", return_value=port.Refusal("inbox_unavailable")):
            svc.send(local.text("hayır"))
        texts = self.texts(svc)
        self.assertEqual((1, 0, 0), (texts.count(ls._HELD_NOT_SENT), texts.count(ls._HELD_SENT), texts.count(PRIVATE)))
        self.assertEqual([], self.brain.asked)

    def full(self, before=lambda svc, fake: None, freed=(PRIVATE,), **kw):
        """(svc, gate): one turn is asked, QUEUE_DEPTH turns wait behind it and his "hayır" has freed PRIVATE; before() runs
        just ahead of that "hayır"."""
        fake = local.StartFake()
        fake.answer, fake.released = (lambda text, word, screen: None), (lambda: None)
        svc, _jobs = self.voice(feed=local.FakeFeed(local.START_PANE), starts=fake, log=ls.KeyedFile(self.path), clock=self.clock, **kw)
        gate = self.brain.gate = threading.Event()
        self.unblock(gate)
        svc.send(local.text("soru 0"))
        self.assertTrue(until(lambda: len(self.brain.asked) == 1))
        for n in range(1, ls.QUEUE_DEPTH + 1):
            self.assertIsInstance(svc.send(local.text(f"soru {n}")), Command)
        self.assertEqual("busy", svc.send(local.text("fazla")).reason)
        before(svc, fake)
        left = list(freed)
        fake.answer = lambda text, word, screen: "taken"
        fake.released = lambda: left.pop(0) if left else None
        got = svc.send(local.text("hayır"))
        self.assertEqual(("send_text", None), (got.name, got.entry_id))  # no turn yet: the window waits for nothing
        return svc, gate

    def said(self, svc):
        texts = self.texts(svc)
        return [texts.count(t) for t in (PRIVATE, ls._HELD_WAITS, ls._HELD_SENT, ls._HELD_NOT_SENT, ls._HELD_CLOSED)]

    def test_neg_a_full_queue_loses_no_held_text(self):
        svc, gate = self.full()
        self.assertEqual([0, 1, 0, 0, 0], self.said(svc))
        gate.set()
        self.assertTrue(until(lambda: len(self.brain.asked) == ls.QUEUE_DEPTH + 2 and not svc._waiting()))
        self.assertEqual([f"soru {n}" for n in range(ls.QUEUE_DEPTH + 1)] + [PRIVATE], self.brain.asked)
        self.assertTrue(until(lambda: self.said(svc) == [1, 1, 1, 0, 0]), self.said(svc))
        svc.stop()
        self.assertEqual([1, 0, 1, 0, 0], self.said(self.again()))  # "it waits" is no kept line: after a start nothing does

    def test_neg_a_close_names_a_text_that_was_still_held(self):
        svc, gate = self.full()
        svc._stop.set()
        svc._send_owed()  # what stop() does first, while the turn still runs
        gate.set()
        svc.stop()
        svc.stop()
        self.assertNotIn(PRIVATE, self.brain.asked)
        nxt = self.again()
        self.assertEqual([0, 0, 0, 0, 1], self.said(nxt))
        self.assertNotIn(PRIVATE, self.brain.asked)

    def test_neg_stop_itself_gives_the_held_text_up(self):
        svc, gate = self.full()
        with mock.patch.object(svc, "_send_owed", side_effect=lambda: gate.set()) as owed:
            svc.stop()
        self.assertTrue(owed.called)  # before the worker is joined: else the gate stays shut for 30 s

    def test_neg_an_inbox_that_raises_gets_the_text_no_second_time(self):
        svc, _fake = self.ready("taken", [PRIVATE])
        with mock.patch.object(svc, "_put", side_effect=OSError("x")) as put:
            self.assertIsNone(svc.send(local.text("hayır")).entry_id)
            svc._send_owed()
        self.assertEqual(1, put.call_count)
        self.assertEqual([0, 0, 0, 1, 0], self.said(svc))

    def test_neg_two_callers_send_a_held_text_once(self):
        svc, gate = self.full()
        inside, go, puts, put = threading.Event(), threading.Event(), [], svc._put
        def slow(command, *args):
            puts.append(command.text)
            inside.set()
            go.wait(30)
            return put(command, *args)
        with mock.patch.object(svc, "_put", slow), mock.patch.object(ls, "QUEUE_DEPTH", 9):
            pair = [threading.Thread(target=svc._send_owed) for _ in range(2)]  # the worker and a second sender
            for one in pair:
                one.start()
            self.assertTrue(inside.wait(30))
            go.set()
            for one in pair:
                one.join(30)
        self.assertEqual([PRIVATE], puts)
        gate.set()


class HeldFilesTests(RecordCase):
    """V2RESTARTKEEP3FIX: the files, the topic and the window of a held text are settled before it waits; its lines stand in order."""
    voice, full, said = HeldChatTests.voice, HeldChatTests.full, HeldChatTests.said

    def setUp(self):
        super().setUp()
        root = self.tmp()
        (root / "store").mkdir()
        self.index = talk_attach_index.AttachIndex(root / "store", root / "attachments.jsonl", lambda: 1_700_000_000.0)
        self.topics = talk_topics.open_store(root.resolve() / "topics.json")
        self.files = file_blobs.FileBlobs()
        self.parts = {"attachments": self.index, "files": self.files, "focus": self.topics, "own_device": OWN}

    def add(self, svc, name, device=port.LOCAL_DEVICE):
        blob, reason = self.files.put(device, name, PNG)
        self.assertEqual("", reason)
        self.assertIsInstance(svc.send({"name": "attach_blob", "blob_id": blob}, device=device), Command)

    def waiting(self, device=port.LOCAL_DEVICE):
        return [record.name for record in self.index.pending(device)]

    def watch(self, svc):
        """The entry of every text that goes into the inbox from now on, by its text."""
        put, seen = svc._inbox.put, {}

        def keep(item):
            seen.setdefault(item.get("text"), []).append("in:pc:" + item["id"])
            return put(item)
        patch = mock.patch.object(svc._inbox, "put", keep)
        patch.start()
        self.addCleanup(patch.stop)
        return seen

    def hold(self, svc, fake, text=PRIVATE, device=port.LOCAL_DEVICE):
        fake.answer = lambda text, word, screen: "held"
        self.assertIsNone(svc.send(local.text(text), device=device).entry_id)

    def open_queue(self, svc, gate, turns=1):
        gate.set()
        self.assertTrue(until(lambda: len(self.brain.asked) == ls.QUEUE_DEPTH + 1 + turns and not svc._waiting()))

    def names(self, entry):
        return [record.name for record in self.index.for_entry(entry)]

    def order(self, svc):
        held = (ls._HELD_WAITS, ls._HELD_SENT, ls._HELD_NOT_SENT, ls._HELD_CLOSED, ls._HELD_FILES_LOST)
        return [text for text in self.texts(svc) if text in held]

    def test_neg_a_file_added_while_a_text_waits_stays_for_the_next_message(self):
        svc, gate = self.full(lambda svc, fake: self.add(svc, "kira.png"), **self.parts)
        seen = self.watch(svc)
        self.assertEqual([], self.waiting())  # settled by the "hayır", not by the put
        self.add(svc, "sonra.png")
        self.open_queue(svc, gate)
        self.assertEqual(["kira.png"], self.names(seen[PRIVATE][0]))
        self.assertEqual(["sonra.png"], self.waiting())
        self.assertEqual(1, len(svc.view(port.LOCAL_DEVICE).draft_chips))
        svc._starts.answer = lambda text, word, screen: None  # the dialog is over
        svc.send(local.text("sonraki"))
        self.assertEqual((["sonra.png"], []), (self.names(seen["sonraki"][0]), self.waiting()))

    def test_neg_a_text_that_had_no_file_takes_none_that_came_later(self):
        svc, gate = self.full(**self.parts)
        seen = self.watch(svc)
        self.add(svc, "sonra.png")
        self.open_queue(svc, gate)
        self.assertEqual(([], ["sonra.png"]), (self.names(seen[PRIVATE][0]), self.waiting()))

    def test_neg_the_waiting_line_never_stands_last(self):
        """A second sender finds room just as the line "it waits" is about to be said."""
        done, locked = [], []

        def before(svc, fake):
            say = svc._say_row

            def late(text, *args, **kw):
                if text == ls._HELD_WAITS and not done:
                    locked.append(svc._owed_lock.locked())
                    with mock.patch.object(ls, "QUEUE_DEPTH", 99):
                        other = threading.Thread(target=svc._send_owed)
                        done.append(other)
                        other.start()
                        other.join(0.5)  # said outside the step, "sent" would stand here now
                        return say(text, *args, **kw)
                return say(text, *args, **kw)
            patch = mock.patch.object(svc, "_say_row", late)
            patch.start()
            self.addCleanup(patch.stop)
        svc, gate = self.full(before, **self.parts)
        done[0].join(30)
        self.open_queue(svc, gate)
        self.assertEqual([True], locked)
        self.assertTrue(until(lambda: len(self.order(svc)) == 2))
        self.assertEqual([ls._HELD_WAITS, ls._HELD_SENT], self.order(svc))

    def test_neg_a_close_never_puts_the_waiting_line_after_the_lost_line(self):
        svc, gate = self.full(**self.parts)
        svc._stop.set()
        svc._send_owed()
        self.assertEqual([ls._HELD_WAITS, ls._HELD_CLOSED], self.order(svc))
        gate.set()

    def test_neg_each_waiting_text_says_it_once(self):
        svc, gate = self.full(freed=(PRIVATE, "ikinci"), **self.parts)
        svc.send(local.text("hayır"))
        for _again in range(3):
            svc._send_owed()
        self.assertEqual([ls._HELD_WAITS] * 2, self.order(svc))
        self.open_queue(svc, gate, turns=2)
        self.assertEqual([PRIVATE, "ikinci"], self.brain.asked[-2:])
        self.assertTrue(until(lambda: len(self.order(svc)) == 4))
        self.assertEqual([ls._HELD_WAITS] * 2 + [ls._HELD_SENT] * 2, self.order(svc))

    def test_neg_a_lost_text_names_its_file_and_keeps_the_later_one(self):
        svc, gate = self.full(lambda svc, fake: self.add(svc, "kira.png"), **self.parts)
        self.add(svc, "sonra.png")
        svc._stop.set()
        svc._send_owed()
        gate.set()
        svc.stop()
        lost = [ls._HELD_CLOSED, ls._HELD_FILES_LOST]
        self.assertEqual([ls._HELD_WAITS] + lost, self.order(svc))
        self.assertEqual(["sonra.png"], self.waiting())
        self.assertEqual(lost, self.order(self.again()))
        self.assertNotIn(PRIVATE, self.brain.asked)

    def test_neg_no_file_line_for_a_lost_text_without_a_file(self):
        svc, gate = self.full(**self.parts)
        svc._stop.set()
        svc._send_owed()
        gate.set()
        self.assertEqual([ls._HELD_WAITS, ls._HELD_CLOSED], self.order(svc))

    def test_neg_a_no_after_the_stop_takes_no_file(self):
        def before(svc, fake):
            self.add(svc, "kira.png")
            freed = svc._freed
            patch = mock.patch.object(svc, "_freed", lambda: (freed(), svc._stop.set())[0])  # the stop lands in between
            patch.start()
            self.addCleanup(patch.stop)
        svc, gate = self.full(before, **self.parts)
        gate.set()
        self.assertEqual(([ls._HELD_CLOSED], ["kira.png"]), (self.order(svc), self.waiting()))

    def test_neg_a_bind_that_fails_drops_no_text_and_is_tried_once(self):
        for name, how in (("raises", {"side_effect": OSError("x")}), ("refuses", {"return_value": port.Refusal("x")}),
                          ("list", {"return_value": []})):
            with self.subTest(name):
                self.setUp()
                binds = []

                def before(svc, fake):
                    patch = mock.patch.object(self.index, "bind", **how)
                    binds.append(patch.start())
                    self.addCleanup(patch.stop)
                svc, gate = self.full(before, **self.parts)
                seen, flagged = self.watch(svc), []
                add = svc._no_local.add
                with mock.patch.object(svc, "_no_local", SimpleNamespace(add=lambda one: (flagged.append(one), add(one)),
                                                                         discard=svc._no_local.discard,
                                                                         __contains__=svc._no_local.__contains__)):
                    with mock.patch.object(ls, "QUEUE_DEPTH", 99):
                        svc._send_owed()
                self.assertEqual(1, binds[0].call_count)
                self.assertEqual(seen[PRIVATE], ["in:pc:" + one for one in flagged])  # never answered without the brain
                self.open_queue(svc, gate)
                self.assertEqual(PRIVATE, self.brain.asked[-1])

    def test_neg_the_topic_and_the_window_are_those_of_the_typing(self):
        def before(svc, fake):
            self.topics.open("Kira")
            self.hold(svc, fake, device=OWN)
            self.topics.open("Araba")
            self.add(svc, "yerel.png")
            self.add(svc, "kendi.png", OWN)
        svc, gate = self.full(before, **self.parts)  # the "hayır" comes from the other window
        seen = self.watch(svc)
        self.topics.open("Bahçe")
        self.open_queue(svc, gate)
        entry = seen[PRIVATE][0]
        self.assertEqual(("Kira", ["kendi.png"]), (self.topics.topic_of(entry), self.names(entry)))
        self.assertEqual((["yerel.png"], []), (self.waiting(), self.waiting(OWN)))

    def test_neg_an_equal_text_of_an_ended_question_is_not_taken_for_it(self):
        first, second = ("".join(["Kira ", "borcum"]) for _n in range(2))
        self.assertIsNot(first, second)

        def before(svc, fake):
            self.topics.open("Eski")
            self.hold(svc, fake, first)  # its dialog ends without a "hayır"
            self.topics.open("Yeni")
            self.hold(svc, fake, second)
        svc, gate = self.full(before, freed=(second,), **self.parts)
        seen = self.watch(svc)
        self.open_queue(svc, gate)
        self.assertEqual("Yeni", self.topics.topic_of(seen[second][0]))
        self.assertEqual([], svc._typed)  # the older one is gone with it

    def test_neg_a_text_nobody_remembers_takes_the_window_of_the_no(self):
        def before(svc, fake):
            self.topics.open("Kira")
            for n in range(ls._TYPED_MAX + 1):
                self.hold(svc, fake, PRIVATE if n == 0 else f"metin {n}", OWN)
            self.assertEqual(ls._TYPED_MAX, len(svc._typed))  # the oldest fell out
            self.topics.open("Araba")
        svc, gate = self.full(before, **self.parts)
        seen = self.watch(svc)
        self.open_queue(svc, gate)
        self.assertEqual("Araba", self.topics.topic_of(seen[PRIVATE][0]))

    def test_neg_the_file_of_another_device_stays_its_own(self):
        svc, gate = self.full(lambda svc, fake: self.add(svc, "telefon.png", PHONE), **self.parts)
        seen = self.watch(svc)
        self.add(svc, "telefon2.png", PHONE)
        self.open_queue(svc, gate)
        self.assertEqual(([], ["telefon.png", "telefon2.png"]), (self.names(seen[PRIVATE][0]), self.waiting(PHONE)))

    def test_neg_a_text_from_no_known_device_asks_for_no_files(self):
        svc, _jobs = self.voice(**self.parts)
        seen = self.watch(svc)
        self.add(svc, "kira.png")
        with mock.patch.object(self.index, "bind", wraps=self.index.bind) as bind:
            for n, device in enumerate(("telefon", "0123456789ABCDEF", "0" * 17)):
                with self.subTest(device):
                    self.assertIsInstance(svc.send(local.text(f"soru {n}"), device=device), Command)
                    self.assertTrue(until(lambda: not svc._waiting()))
            self.assertEqual((0, 3), (bind.call_count, len(seen)))
        self.assertEqual(["kira.png"], self.waiting())

    def test_neg_two_senders_bind_and_put_it_once(self):
        svc, gate = self.full(lambda svc, fake: self.add(svc, "kira.png"), **self.parts)
        seen = self.watch(svc)
        self.add(svc, "sonra.png")
        with mock.patch.object(ls, "QUEUE_DEPTH", 99), mock.patch.object(self.index, "bind", wraps=self.index.bind) as bind:
            pair = [threading.Thread(target=svc._send_owed) for _ in range(2)]
            for one in pair:
                one.start()
            for one in pair:
                one.join(30)
        self.assertEqual((0, 1), (bind.call_count, len(seen[PRIVATE])))
        self.open_queue(svc, gate)
        self.assertEqual((["kira.png"], ["sonra.png"]), (self.names(seen[PRIVATE][0]), self.waiting()))

    def test_the_files_of_the_held_text_go_with_it(self):
        def before(svc, fake):
            self.add(svc, "once.png")
            self.hold(svc, fake)
            self.add(svc, "soruda.png")  # added while the question is open: before his "hayır"
        svc, gate = self.full(before, **self.parts)
        seen = self.watch(svc)
        self.open_queue(svc, gate)
        self.assertEqual(["once.png", "soruda.png"], sorted(self.names(seen[PRIVATE][0])))
        self.assertEqual([], self.waiting())
        self.assertEqual([], [one for one in self.order(svc) if one == ls._HELD_FILES_LOST])


class WindowRestartTests(chain.ChainCase):
    """CK13: the service that service_host.build makes, seen from this computer (LOCAL_DEVICE) and from another (Harness)."""
    to_question, phone, open_card = (dialog.WindowTest.to_question, dialog.WindowTest.phone, host.StartHostTest.open_card)

    def restart(self):
        self.host.stop(5.0)
        self.boot(root=self.root, own=self.own, intake=self.kids, work=self.work)

    def remote(self):
        harness = Harness(self, service=self.host._service)
        _device, key = harness.pair("Nitro")

        def ask(command=None):
            if command is None:
                return wire.decode_view(harness.ask(req("GET", "/view?since=0", key=key))[1])[2]
            return wire.decode_command_response(harness.ask(req("POST", "/command", wire.encode_command(command), key=key))[1])[0]
        return ask

    def gone(self):
        return [text for text in self.texts() if text.startswith("Jarvis yeniden başladı")]

    def test_neg_an_open_question_and_its_held_text_are_named_as_gone_on_both_windows(self):
        self.to_question()
        self.say(dialog.MAYBE)
        self.shown(dialog.DOUBT)
        turns = len(self.kids.turns)
        self.restart()
        self.assertTrue(until(self.gone), self.texts())
        self.assertIn("Tarif defteri", self.gone()[0])
        self.assertEqual(self.gone(), [row.text for row in self.remote()().rows if row.text in self.gone()])
        self.assertEqual((turns, None, frozenset()), (len(self.kids.turns), self.host._starts._talk, self.view().open_cards))
        self.say("evet")  # an answer typed after the restart meets no question: nothing starts
        runs = [argv for argv in self.work.calls if argv[argv.index("--mode") + 1] != "recover"]  # the sweep of every start
        self.assertEqual(([], [], [], frozenset()), (self.briefs(), self.kids.intakes, runs, self.view().open_cards))

    def test_neg_a_held_text_reaches_the_chat_once_after_a_no(self):
        self.to_question()
        self.say(dialog.MAYBE)
        self.shown(dialog.DOUBT)
        self.phone(dialog.CHAT)  # the chat ran in between: the held text was not in it
        self.shown("pong")
        self.assertEqual((1, 0), (self.texts().count("pong"), self.texts().count(dialog.MAYBE)))
        self.say("hayır")
        self.shown("pong", 2)
        self.shown(ls._HELD_SENT)
        self.assertEqual((2, 1), (len(self.kids.turns), self.texts().count(dialog.MAYBE)))
        self.assertEqual("questions", self.host._starts._talk.stage)

    def test_neg_a_held_text_takes_its_own_files_on_the_built_service(self):
        """F1 on service_host.build: this window over LOCAL_DEVICE, a second window (Nitro) over the Harness."""
        svc, index = self.host._service._inner, self.host._attach
        harness = Harness(self, service=self.host._service)
        nitro, key = harness.pair("Nitro")

        def add(name, device=port.LOCAL_DEVICE):
            blob, reason = svc._files.put(device, name, PNG)
            self.assertEqual("", reason)
            if device == port.LOCAL_DEVICE:
                return self.assertIsInstance(self.press("attach_blob", blob_id=blob), Command)
            body = wire.encode_command(Command("attach_blob", blob_id=blob))
            got = wire.decode_command_response(harness.ask(req("POST", "/command", body, key=key))[1])[0]
            self.assertIsNone(got)  # accepted

        def waiting(device):
            return [record.name for record in index.pending(device)]
        self.to_question()
        add("kira.png")
        add("nitro.png", nitro)
        self.say(dialog.MAYBE)
        self.shown(dialog.DOUBT)
        with mock.patch.object(ls, "QUEUE_DEPTH", 0):  # no room
            self.say("hayır")
            self.shown(ls._HELD_WAITS)
            self.assertEqual([], waiting(port.LOCAL_DEVICE))
            add("sonra.png")
            add("nitro2.png", nitro)
        svc._send_owed()
        self.shown("pong")
        self.shown(ls._HELD_SENT)
        sent = [entry for entry in {record.entry_id for record in index._records.values()} if entry]
        self.assertEqual([["kira.png"]], [[record.name for record in index.for_entry(entry)] for entry in sent])
        self.assertEqual((["sonra.png"], ["nitro.png", "nitro2.png"]), (waiting(port.LOCAL_DEVICE), waiting(nitro)))
        view = wire.decode_view(harness.ask(req("GET", "/view?since=0", key=key))[1])[2]
        for rows in (self.view().rows, view.rows):
            self.assertEqual([ls._HELD_WAITS, ls._HELD_SENT],
                             [row.text for row in rows if row.text in (ls._HELD_WAITS, ls._HELD_SENT)])
        self.assertEqual(1, self.texts().count(dialog.MAYBE))

    def test_neg_a_held_text_reaches_only_the_dialog_after_a_yes(self):
        self.to_question()
        self.say(dialog.MAYBE)
        self.shown(dialog.DOUBT)
        self.say("evet")
        self.assertTrue(until(lambda: self.kids.turns[-1] == dialog.MAYBE), self.kids.turns)
        self.phone(dialog.CHAT)
        self.shown("pong")
        self.assertEqual((1, 1, 0), (self.kids.turns.count(dialog.MAYBE), self.texts().count("pong"),
                                     self.texts().count(ls._HELD_SENT)))

    def test_neg_a_phone_and_this_window_at_once_send_the_held_text_once(self):
        self.to_question()
        self.say(dialog.MAYBE)
        self.shown(dialog.DOUBT)
        gate = threading.Barrier(2)

        def run(act):
            gate.wait(20)
            act()
        threads = [threading.Thread(target=run, args=(act,)) for act in (lambda: self.phone("hayır"), lambda: self.say("hayır"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.shown("pong", 2)  # the phone's own word and the held text
        self.assertEqual((1, 1), (self.texts().count(dialog.MAYBE), self.texts().count(ls._HELD_SENT)))
        self.assertEqual(2, len(self.kids.turns))


class CardRestartTests(host.StartHostTest):
    """CK13 for the card: gone and named on both windows; the old card takes no yes from either."""
    remote, gone = WindowRestartTests.remote, WindowRestartTests.gone

    def texts(self):
        return [row.text for row in self.view().rows]

    def test_neg_an_open_card_is_named_as_gone_and_takes_no_yes_from_any_window(self):
        self.boot()
        card = self.open_card()
        self.host.stop(5.0)
        self.boot(root=self.root)
        self.assertTrue(until(self.gone), self.texts())
        ask = self.remote()
        self.assertEqual(self.gone(), [row.text for row in ask().rows if row.text in self.gone()])
        self.assertEqual((frozenset(), frozenset()), (self.view().open_cards, ask().open_cards))
        self.assertIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertEqual(port.Refusal("local_only"), ask(port.Command("card_tap", card_id=card, choice="approve")))
        self.assertEqual([], self.work.started if hasattr(self.work, "started") else [])


# only this module's own test runs here, not the ones it takes over from the class
for _name in [name for name in dir(host.StartHostTest) if name.startswith("test_")]:
    setattr(CardRestartTests, _name, None)


WAITED, LAPSED, WAITS = "listeden düştü", "onayının süresi doldu", "şimdi başlayamıyor"


def taken(mode, facts):
    """The ledger has the run already: a new intake of the same row is refused, a check still finds the approval."""
    return {"end": "already_taken"} if mode in ("intake", "show") else facts


class WaitingYesTests(live.LiveCase):
    """V2RESTARTKEEP3 4 and 5b on service_host.build: an approved run that did not start yet."""

    def lines(self, words):
        return [row.text for row in self.view().rows if words in row.text]

    def told(self, words, count=1):
        self.assertTrue(until(lambda: len(self.lines(words)) == count), [row.text for row in self.view().rows])
        return self.lines(words)[-1]

    def file(self, run):
        return self.state / "start_waits" / run[5:21]

    def again(self, change=taken):
        self.host.stop(5.0)
        self.boot(root=self.root, intake=live.LiveIntake(change))

    def listed(self, run):
        self.assertTrue(until(lambda: run[5:] in (self.view().remaining_ids or ())))

    def back(self, run):
        """"Başlat" on the same row brings the run back with its button; nothing ran."""
        self.listed(run)
        self.press("remaining_start", item_id=run[5:21])
        self.assertTrue(until(lambda: self.row(run) is not None and "go" in str(self.row(run))), self.row(run))
        self.nothing_runs()

    def waiting(self):
        self.boot()
        run = self.offered()
        self.assertTrue(self.file(run).is_file())
        return run

    def test_neg_a_restart_offers_and_starts_nothing_by_itself(self):
        run = self.waiting()
        self.again()
        self.told(WAITED)
        self.refused(run, "not_offered")
        self.nothing_runs()
        self.assertEqual([], [args for args in self.intake.calls if args["--mode"] not in ("recover", "waiting")])  # both only read

    def test_a_job_waiting_for_the_real_run_is_named_after_a_restart(self):
        run = self.waiting()
        self.again()
        line = self.told(WAITED)
        self.assertIn("Tarif defteri", line)
        self.assertIn("“Başlat” onu geri getirir", line)
        self.assertEqual([], self.lines(LAPSED))
        self.back(run)
        self.assertEqual([], self.lines("bu iş daha önce alınmış"))
        self.click(run)
        self.assertTrue(until(self.runs))

    def test_the_line_is_said_once_and_the_start_works_after_a_second_restart(self):
        run = self.waiting()
        self.again()
        self.told(WAITED)
        self.assertTrue(until(lambda: json.loads(self.file(run).read_text(encoding="utf-8"))["told"]))
        self.again()
        self.listed(run)
        self.back(run)
        self.assertEqual([], self.lines(WAITED) + self.lines(LAPSED) + self.lines("Jarvis yeniden başladı"))

    def test_neg_a_yes_that_ran_out_is_named_as_lapsed_and_does_not_come_back(self):
        run = self.waiting()
        self.now = live.START_NOW + 3600
        self.again()
        self.assertIn("Tarif defteri", self.told(LAPSED))
        self.assertEqual([], self.lines(WAITED))
        self.listed(run)
        self.press("remaining_start", item_id=run[5:21])
        self.told("bu iş daha önce alınmış")
        self.nothing_runs()
        self.assertTrue(until(lambda: not self.file(run).exists()))

    def test_neg_a_yes_the_ledger_does_not_confirm_is_forgotten(self):
        for end in ("still_waiting", "rejected"):
            with self.subTest(end):
                run = self.waiting()
                self.again(lambda mode, facts, end=end: {**facts, "end": end} if mode == "check" else taken(mode, facts))
                self.told(WAITED)
                self.listed(run)
                self.press("remaining_start", item_id=run[5:21])
                self.assertTrue(until(lambda: any(args["--mode"] == "intake" for args in self.intake.calls)))  # an ordinary start
                self.assertNotIn(run[5:21], self.starts._yes)
                self.assertFalse(self.file(run).is_file() and job_sources.waiting_yes(self.file(run)))
                self.nothing_runs()
                self.host.stop(5.0)

    def test_neg_a_run_that_started_or_that_he_took_out_leaves_no_yes(self):
        run = self.waiting()
        self.click(run)
        self.assertTrue(until(self.runs))
        self.assertTrue(until(lambda: not self.file(run).exists()))
        self.host.stop(5.0)
        run = self.waiting()
        self.press("stop_job", job_id=run)
        self.assertTrue(until(lambda: not self.file(run).exists()))

    def test_neg_a_start_that_may_have_begun_leaves_no_yes(self):
        run = self.waiting()
        with mock.patch.object(self.starts._queue, "submit", side_effect=OSError("disk")):
            self.click(run)
            self.noted(run, job_sources.LIVE_OTHER)
        self.assertFalse(self.file(run).exists())

    def test_neg_a_file_that_is_no_yes_says_only_that_it_is_gone(self):
        run = self.waiting()
        self.host.stop(5.0)
        self.file(run).write_text("{}", encoding="utf-8")
        self.boot(root=self.root, intake=live.LiveIntake(taken))
        self.told("Jarvis yeniden başladı")
        self.assertEqual([], self.lines(WAITED) + self.lines(LAPSED))
        self.refused(run, "not_offered")
        self.nothing_runs()

    def test_neg_a_line_that_was_not_shown_is_still_owed(self):
        run = self.waiting()
        starts, rec = self.starts, dict(self.starts._yes[self.file(run).name])
        gone = {self.file(run).name: starts._yes[self.file(run).name]}
        for shown, told in ((False, False), (True, True)):
            with self.subTest(shown), mock.patch.object(starts, "_tell", lambda n, *_a, ok=shown: "İş" if n == 3 else ok):
                starts._tell_gone(gone, service_host._waited_line)
                self.assertEqual({**rec, "told": told}, json.loads(self.file(run).read_text(encoding="utf-8")))

    def test_neg_a_yes_that_changed_while_the_line_was_said_is_not_written_back(self):
        run = self.waiting()
        name, starts = self.file(run).name, self.starts
        old = {name: starts._yes[name]}
        starts._yes_now(run)  # the run started meanwhile
        with mock.patch.object(starts, "_tell", lambda n, *_a: "İş" if n == 3 else True):
            starts._tell_gone(old, service_host._waited_line)
        self.assertFalse(self.file(run).exists())
        self.assertNotIn(name, starts._yes)

    def test_neg_a_card_of_the_row_does_not_touch_a_kept_yes(self):
        run = self.waiting()
        before = self.file(run).read_bytes()
        self.starts._keep_mark(self.file(run).name)
        self.assertEqual(before, self.file(run).read_bytes())

    def test_neg_a_closed_service_still_forgets_a_run_that_started(self):
        run = self.waiting()
        self.host.stop(5.0)
        self.assertTrue(self.file(run).is_file())
        self.starts._yes_now(run)
        self.assertFalse(self.file(run).exists())

    def test_a_click_that_must_wait_names_the_reason_at_once(self):
        host.known_usage(self, 96)
        run = self.waiting()
        self.click(run)
        line = self.told(WAITS)
        self.assertIn(f"Tarif defteri” {WAITS}: {service_host._HOLD['reserve']}. ", line)
        self.assertIn("Jarvis açık kaldıkça ve onayın geçerli oldukça sırası gelince kendiliğinden başlar.", line)
        self.noted(run, service_host._HOLD["reserve"])
        self.nothing_ran()

    def nothing_ran(self):
        for _ in range(3):
            self.starts._pump()
        self.assertEqual([], self.runs())

    def test_neg_a_click_that_starts_says_no_waiting_line(self):
        run = self.waiting()
        self.click(run)
        self.assertTrue(until(self.runs))
        self.assertEqual([], self.lines(WAITS))

    def test_neg_waiting_in_the_queue_never_lengthens_the_yes(self):
        host.known_usage(self, 96)
        run = self.waiting()
        self.click(run)
        self.told(WAITS)
        self.now = live.START_NOW + 3599
        self.nothing_ran()
        self.assertIsNotNone(self.mark())
        self.assertEqual(str(live.START_NOW + 3600), json.loads(self.file(run).read_text(encoding="utf-8"))["until"])
        self.now = live.START_NOW + 3600
        host.known_usage(self, 10)  # the gate is open now, the yes is over
        self.noted(run, "süresi doldu")
        self.nothing_runs()


class OwnWindowHeldTests(own_window.WindowCase):
    """V2RESTARTKEEP3 1: the held text of this PC's own window over loopback, as WindowRestartTests for the in-process one."""

    def test_the_own_window_over_loopback_holds_and_releases_its_text(self):
        self.serve()
        self.write_row(self.own)
        self.press_start(self.own)
        self.answer(self.own, "evet", "questions")
        self.type(self.own, dialog.MAYBE)
        self.need(self.own, lambda: self.reads(self.own, dialog.DOUBT), "the question about the text")

        def rows(words):
            return sum(words == row.text for row in self.host._service.view(port.LOCAL_DEVICE).rows)
        self.assertEqual(0, rows(dialog.MAYBE))
        self.type(self.own, "hayır")
        self.need(self.own, lambda: self.reads(self.own, ls._HELD_SENT), "the released text")
        self.settle(self.own)
        self.assertEqual((1, 1, "questions"), (rows(dialog.MAYBE), rows(ls._HELD_SENT), self.stage))

    def test_neg_a_file_the_own_window_adds_while_its_text_waits_is_for_the_next_one(self):
        self.serve()
        self.write_row(self.own)
        self.press_start(self.own)
        self.answer(self.own, "evet", "questions")
        svc, index = self.host._service._inner, self.host._attach
        device = svc._own

        def add(name):
            blob, reason = svc._files.put(device, name, PNG)
            self.assertEqual("", reason)
            self.assertIsInstance(svc.send({"name": "attach_blob", "blob_id": blob}, device), Command)
        self.type(self.own, dialog.MAYBE)
        self.need(self.own, lambda: self.reads(self.own, dialog.DOUBT), "the question about the text")
        add("kira.png")
        with mock.patch.object(ls, "QUEUE_DEPTH", 0):
            self.type(self.own, "hayır")
            self.need(self.own, lambda: self.reads(self.own, ls._HELD_WAITS), "the waiting line")
            add("sonra.png")
        svc._send_owed()
        self.need(self.own, lambda: self.reads(self.own, ls._HELD_SENT), "the released text")
        self.assertEqual(["sonra.png"], [record.name for record in index.pending(device)])
