"""V2VOICECONFIRM1 (F1 F2 F3 F8): a spoken or typed confirm is never lost without a word.

Negatives first. Every service here is built by the helpers of tests.test_face_local_service over an isolated TEMP;
the built-host proof (CK13) uses the Harness of tests.test_face_net_server. No wall clock decides a result."""
import threading
import unittest
from unittest import mock

from jarvis.face.port import LOCAL_DEVICE
from tests import test_face_local_service as base
from tests import test_face_net_server as net

ls, vc, text, until = base.ls, base.vc, base.text, base.until
REMOTE = base.VOICE_REMOTE
RUNNING = ("j1", "A", "running", True)


class Talk:
    """The dialog of a start object: stage None until its question was shown."""

    def __init__(self, stage="ask"):
        self.stage = stage


class Dialog:
    """A start object stand-in with one open dialog; answer() records each message it is given."""

    can_start = True

    def __init__(self, talk=True, stage="ask"):
        self._talk, self.open, self.calls = (Talk(stage) if talk else None), talk, []

    def bind(self, *_a):
        return None

    def start(self, *_a):
        return None

    def tap(self, *_a):
        return None

    def waiting(self):
        return ()

    def answer(self, words, word, _screen):
        if not self.open:
            return None
        self.calls.append((words, word))
        return "taken"


class BrokenDialog(Dialog):
    @property
    def _talk(self):
        raise RuntimeError("no")

    @_talk.setter
    def _talk(self, _value):
        self.open = False


class _Voice(base.Case):
    voice, say, chat, reading = (base.VoiceCmdTests.voice, base.VoiceCmdTests.say, base.VoiceCmdTests.chat,
                                 base.VoiceCmdTests.reading)
    asks = staticmethod(base.VoiceCmdTests.asks)

    def pending(self, svc, device=LOCAL_DEVICE):
        return svc._voice_pending.get(ls._voice_key(device))

    def asked_stop(self, starts, device=None):
        """A service whose device was asked the stop question while the start dialog is as starts has it."""
        svc, jobs = self.voice(RUNNING, starts=starts)
        svc._voice_pending[ls._voice_key(device or LOCAL_DEVICE)] = ("cancel", "j1")
        return svc, jobs


class WordsTests(unittest.TestCase):
    """F3/F8: the one form every confirm is compared in."""

    def test_words_that_are_no_confirm_stay_no_confirm(self):
        for words in ("evet", "tamam", "evet yaz lütfen", "bence evet yaz", "evetyaz", "evet-yaz", "evet yaz mı", "yaz evet",
                      "evet; yaz", "e,vet yaz", "evet durdurma", ""):
            self.assertNotIn(ls._voice_words(words), ls._VOICE_CONFIRMS, words)

    def test_marks_and_capitals_are_folded_for_every_confirm(self):
        self.assertEqual(ls._voice_words("EVET YAZ,"), ls._voice_words("evet yaz"))  # F8, the map's own case
        for kind, words in ls._CONFIRM_SAY.items():
            self.assertEqual(ls._VOICE_CONFIRMS[words], kind)
            first, second = words.split()
            for odd in (words.upper(), f"{first.title()}, {second}.", f"  {first} ,  {second} !", f"...{first}.{second}!!",
                        f"{first},{second}", f"{first}\t{second}\n"):
                self.assertEqual(ls._voice_words(odd), words, odd)

    def test_a_question_mark_is_never_folded_for_a_confirm(self):  # FIX F7
        for words in ls._VOICE_CONFIRMS:
            for odd in (f"{words}?", f"{words} ?", f"{words}?!", f"?{words}", words.replace(" ", "? "), f"{words.upper()}?."):
                self.assertNotIn(ls._voice_words(odd), ls._VOICE_CONFIRMS, odd)

    def test_turkish_capitals_fold_to_their_own_small_letters(self):
        self.assertEqual(ls._voice_words("İI"), "iı")
        self.assertEqual(ls._voice_words("EVET DÜZELT."), "evet düzelt")


class ConfirmFormTests(_Voice):
    """F3: the folded form confirms each kind; anything else confirms nothing."""

    def test_a_longer_sentence_or_another_word_confirms_nothing(self):
        for words in ("evet durdur lütfen", "bence evet durdur", "Evet; durdur", "evet tamam", "olur mu", "evetolur"):
            svc, jobs = self.voice(RUNNING)
            self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
            self.chat(svc, words)
            self.assertEqual((jobs.stops, self.pending(svc)), ([], None), words)

    def test_a_question_mark_after_the_confirm_stops_nothing(self):  # FIX F7
        for device in (LOCAL_DEVICE, REMOTE):
            svc, jobs = self.voice(RUNNING)
            self.say(svc, "iptal", device=device)
            self.chat(svc, "evet durdur?", device=device)
            self.assertEqual((jobs.stops, self.asks(svc, device)), ([], []))

    def test_a_bare_yes_keeps_the_question_and_names_the_exact_words(self):  # FIX F5
        for device in (LOCAL_DEVICE, REMOTE):
            svc, jobs = self.voice(RUNNING)
            self.say(svc, "iptal", device=device)
            for bare in ("evet", "tamam", "olur", "Tamam.", " OLUR! ", "Evet,"):
                said = ls._voice_words(bare)
                self.assertEqual(self.say(svc, bare, device=device), ls._VOICE_EXACT.format(said, "evet durdur"), bare)
                self.assertEqual((jobs.stops, self.pending(svc, device)), ([], ("cancel", "j1")), bare)
            self.assertEqual(self.brain.asked, [])
            self.assertEqual(self.say(svc, "evet durdur", device=device), ls._VOICE_STOPPED)  # it was never dropped
            self.assertEqual(jobs.stops, ["j1"])

    def test_a_bare_yes_with_no_question_or_a_text_question_is_not_held(self):  # FIX F5, the other side
        svc, jobs = self.voice(RUNNING, starts=Dialog(talk=False))
        for bare in ls._BARE_YES:
            self.chat(svc, bare)  # nothing waits: plain words
        self.assertEqual(self.say(svc, "yeni iş başlat"), vc.ASK_START.text)
        self.assertEqual(self.say(svc, "tamam"), ls._START_ASK_GO.format("tamam"))  # a text question takes it as its text
        self.assertEqual(jobs.stops, [])

    def test_evet_yaz_with_marks_lists_the_start(self):  # F3, the map's own case
        for words in ("Evet, yaz.", "EVET YAZ,", "evet,yaz!"):
            svc = base.VoiceWireTests.wired(self, base.ONE)
            self.say(svc, "yeni iş başlat")
            self.assertEqual(self.say(svc, "raporu yaz"), ls._START_ASK.format("raporu yaz"))
            self.assertEqual(self.say(svc, words), ls._START_LISTED, words)
            self.assertEqual((self.feed.listed(), self.jobs.stops), (["raporu yaz"], []))
            self.chat(svc, words)  # one yes, one row
            self.assertEqual(self.feed.listed(), ["raporu yaz"])

    def test_evet_durdur_and_evet_devam_with_marks_confirm(self):
        for device in (LOCAL_DEVICE, REMOTE):
            svc, jobs = self.voice(RUNNING)
            self.say(svc, "iptal", device=device)
            self.assertEqual(self.say(svc, "Evet, durdur.", device=device), ls._VOICE_STOPPED)
            self.assertEqual(jobs.stops, ["j1"])
            self.assertEqual(self.say(svc, "devam", device=device), ls._VOICE_ASK_RESUME)
            self.assertEqual(self.say(svc, "EVET, DEVAM!", device=device), ls._VOICE_RESUMED)
            self.assertEqual(self.asks(svc, device), ["resume"])


class BothWaitTests(_Voice):
    """F1: a voice question and a start dialog both wait; a bare "evet" answers neither and is told so."""

    def test_evet_without_a_shown_dialog_names_one_question_only(self):  # FIX F9: stage None is a dialog not asked yet
        for starts in (None, Dialog(talk=False), BrokenDialog(), Dialog(stage=None)):
            svc, jobs = self.asked_stop(starts)
            self.assertEqual(self.say(svc, "evet"), ls._VOICE_EXACT.format("evet", "evet durdur"))
            self.assertEqual((jobs.stops, self.pending(svc), getattr(starts, "calls", [])), ([], ("cancel", "j1"), []))

    def test_evet_of_another_device_names_one_question_only(self):
        fake = Dialog()
        svc, jobs = self.asked_stop(fake, REMOTE)  # the dialog is typed on this computer only
        self.assertEqual(self.say(svc, "evet", device=REMOTE), ls._VOICE_EXACT.format("evet", "evet durdur"))
        self.assertEqual((jobs.stops, fake.calls, self.pending(svc, REMOTE)), ([], [], ("cancel", "j1")))

    def test_another_yes_word_is_not_the_bare_evet(self):
        fake = Dialog()
        svc, jobs = self.asked_stop(fake)
        self.assertEqual(self.say(svc, "tamam"), ls._VOICE_EXACT.format("tamam", "evet durdur"))  # not the both-sentence
        self.assertEqual((jobs.stops, fake.calls, self.pending(svc)), ([], [], ("cancel", "j1")))

    def test_a_dialog_not_asked_yet_leaves_evet_to_the_text_question(self):  # FIX F9
        fake = Dialog(talk=False)
        svc, _jobs = self.voice(RUNNING, starts=fake)
        self.assertEqual(self.say(svc, "yeni iş başlat"), vc.ASK_START.text)
        fake._talk, fake.open = Talk(None), True
        self.assertEqual(self.say(svc, "evet"), ls._START_ASK_GO.format("evet"))
        self.assertEqual(fake.calls, [])

    def test_evet_with_a_text_question_and_a_shown_dialog_names_both(self):  # FIX F6: every kind
        for stage in ("ask", "readback"):
            fake = Dialog(talk=False)
            svc, jobs = self.voice(RUNNING, starts=fake)
            self.assertEqual(self.say(svc, "yeni iş başlat"), vc.ASK_START.text)
            fake._talk, fake.open = Talk(stage), True
            self.assertEqual(self.say(svc, "Evet."), ls._VOICE_BOTH_ASK.format(vc.ASK_START.text), stage)
            self.assertEqual((jobs.stops, fake.calls, self.brain.asked, self.pending(svc)), ([], [], [], ("start_text",)))
            self.assertEqual(self.say(svc, "raporu yaz"), ls._START_ASK_GO.format("raporu yaz"))  # the question was kept

    def test_the_both_sentence_knows_every_pending_kind(self):  # FIX F6
        asked = (("a", "j1"), ("b", "j2"))
        for pending in (("cancel", "j1"), ("resume",), ("start", "x"), ("fix", "j1", False, "x"), ("topic",), ("change",),
                        ("start_text",), ("fix_text",), ("fix_which", "x", asked, 2), ("correct", "x", asked, 2)):
            row = ls._both(pending)
            self.assertTrue(row.startswith("İki soru bekliyor"), pending)
            self.assertNotIn("{}", row)
            named = ls._CONFIRM_SAY.get(pending[0]) or ls._asked(pending)
            self.assertTrue(named and named in row, pending)

    def test_evet_with_a_pending_and_an_open_dialog_reaches_no_inbox(self):  # F1, the map's own case
        fake = Dialog()
        svc, jobs = self.asked_stop(fake)
        for words in ("evet", "Evet.", " EVET! "):
            self.assertEqual(self.say(svc, words), ls._VOICE_BOTH.format("evet durdur"), words)
            self.assertEqual((jobs.stops, fake.calls, self.brain.asked), ([], [], []), words)
            self.assertEqual(self.pending(svc), ("cancel", "j1"), words)
        self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_STOPPED)  # the exact confirm works at once
        self.assertEqual((jobs.stops, fake.calls), (["j1"], []))
        self.assertEqual(self.say(svc, "evet"), ls._ANSWER_TAKEN)  # and now the yes is the dialog's
        self.assertEqual((fake.calls, self.brain.asked), ([("evet", True)], []))


class ReadingTests(_Voice):
    """F2: a confirm that comes while a reading runs is kept and asked again; it never runs then, and never twice."""

    def gated(self, device):
        svc, jobs, fake, read, settle = self.reading(device)
        fake.gate, fake.entered = threading.Event(), threading.Event()
        self.addCleanup(fake.gate.set)
        read()
        self.assertTrue(fake.entered.wait(10))
        return svc, jobs, fake, settle

    def test_an_ordinary_sentence_during_a_reading_is_his_message_and_keeps_the_question(self):  # FIX2 decision 2
        for device in (LOCAL_DEVICE, REMOTE):
            for words in ("merhaba", "evet durdur lütfen", "Bunu yarın konuşalım mı?", "evet durdur?"):
                svc, jobs, fake, settle = self.gated(device)
                rows = svc._voice_n
                self.chat(svc, words, device=device)  # one entry with his text, one answer
                self.assertEqual((jobs.stops, svc._voice_n, self.pending(svc, device)), ([], rows, ("cancel", "j1")), words)
                self.assertEqual((self.brain.asked.count(words), svc.view(device).speech["state"]), (1, "stopped"), words)
                said = [r.text for r in svc.view(device).rows]
                self.assertEqual([t for t in said if t.startswith(ls._AGAIN_HEAD)], [], words)  # never the "again" row
                fake.gate.set()
                settle()
                self.assertEqual(self.say(svc, "evet durdur", device=device), ls._VOICE_STOPPED, words)  # still there
                self.chat(svc, "evet durdur", device=device)  # and it runs once
                self.assertEqual(jobs.stops, ["j1"], words)
                self.brain.asked.clear()

    def test_an_ordinary_sentence_during_a_reading_keeps_the_dialog_and_a_text_question(self):  # FIX2 decision 2
        svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)
        svc._voice_pending[ls._voice_key(LOCAL_DEVICE)] = ("start_text",)
        svc._starts = dialog = Dialog()
        self.chat(svc, "merhaba")
        self.assertEqual((dialog.calls, self.pending(svc), self.brain.asked.count("merhaba")), ([], ("start_text",), 1))
        fake.gate.set()
        settle()
        self.assertEqual(self.say(svc, "Evet."), ls._VOICE_BOTH_ASK.format(vc.ASK_START.text))  # both are still open

    def test_neg_words_that_act_during_a_reading_never_reach_the_inbox(self):  # FIX2: the other half of the rule
        for words in ("evet durdur", "Evet, yaz.", "evet", "Tamam.", "OLUR!", "iptal", "duraklat", "durum", "yeni iş başlat"):
            svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)
            self.assertEqual(self.say(svc, words), ls._VOICE_AGAIN.format("evet durdur"), words)
            self.assertEqual((jobs.stops, self.asks(svc, LOCAL_DEVICE), self.pending(svc)), ([], [], ("cancel", "j1")), words)
            self.assertNotIn(words, self.brain.asked)
            fake.gate.set()
            settle()

    def test_any_words_during_a_reading_keep_the_question(self):  # FIX F4: the one rule
        for words in ("evet yaz", "evet", "tamam"):
            svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)
            rows = svc._voice_n
            self.assertEqual(self.say(svc, words), ls._VOICE_AGAIN.format("evet durdur"), words)
            self.assertEqual((jobs.stops, svc._voice_n, self.pending(svc)), ([], rows + 1, ("cancel", "j1")), words)
            self.assertEqual((words in self.brain.asked, svc.view(LOCAL_DEVICE).speech["state"]), (False, "stopped"), words)
            fake.gate.set()
            settle()
            self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_STOPPED, words)  # judged as if no reading had run
            self.assertEqual(jobs.stops, ["j1"], words)

    def test_a_text_question_during_a_reading_is_kept_and_asked_again(self):  # FIX F4, a kind outside the confirms
        svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)
        svc._voice_pending[ls._voice_key(LOCAL_DEVICE)] = ("start_text",)
        self.assertEqual(self.say(svc, "Tamam."), ls._VOICE_AGAIN_ASK.format(vc.ASK_START.text))
        self.assertEqual((self.pending(svc), "Tamam." in self.brain.asked), (("start_text",), False))
        fake.gate.set()
        settle()
        svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)  # a new reading: the first text ends one
        svc._voice_pending[ls._voice_key(LOCAL_DEVICE)] = ("start_text",)
        self.chat(svc, "raporu yaz")  # FIX2: plain words are his message during a reading; the question stays
        self.assertEqual((self.pending(svc), self.brain.asked.count("raporu yaz")), (("start_text",), 1))
        fake.gate.set()
        settle()
        self.assertEqual(self.say(svc, "raporu yaz"), ls._START_ASK.format("raporu yaz"))

    def test_evet_with_both_questions_during_a_reading_keeps_both(self):  # FIX F4, with a start dialog open
        for words in ("evet", "evet durdur", "evet yaz"):
            svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)
            svc._starts = dialog = Dialog()
            self.assertEqual(self.say(svc, words), f"{ls._VOICE_AGAIN.format('evet durdur')} {ls._VOICE_AGAIN_DIALOG}")
            self.assertEqual((jobs.stops, dialog.calls, self.pending(svc)), ([], [], ("cancel", "j1")), words)
            self.assertNotIn(words, self.brain.asked)
            fake.gate.set()
            settle()
            self.assertEqual(self.say(svc, "evet"), ls._VOICE_BOTH.format("evet durdur"), words)

    def test_evet_for_the_dialog_during_a_reading_is_kept_and_asked_again(self):  # FIX F10
        svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)
        svc._voice_pending.clear()
        svc._starts = dialog = Dialog()
        self.assertEqual(self.say(svc, "evet"), f"{ls._AGAIN_HEAD} {ls._VOICE_AGAIN_DIALOG}")
        self.assertEqual((dialog.calls, "evet" in self.brain.asked, svc.view(LOCAL_DEVICE).speech["state"]), ([], False, "stopped"))
        fake.gate.set()
        settle()
        self.assertEqual(self.say(svc, "evet"), ls._ANSWER_TAKEN)
        self.assertEqual((dialog.calls, "evet" in self.brain.asked), ([("evet", True)], False))

    def test_a_dialog_not_shown_or_of_this_computer_is_no_question_during_a_reading(self):  # FIX F9 / F10 negative
        for device, dialog in ((LOCAL_DEVICE, Dialog(stage=None)), (LOCAL_DEVICE, Dialog(talk=False)), (REMOTE, Dialog())):
            svc, jobs, fake, settle = self.gated(device)
            svc._voice_pending.clear()
            svc._starts = dialog
            self.assertRegex(svc.send(text("evet"), device=device).entry_id, r"^in:pc:")  # the plain barge-in
            self.assertEqual(dialog.calls, [])
            fake.gate.set()
            settle()

    def test_a_confirm_with_no_question_during_a_reading_is_the_barge_in(self):
        svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)
        svc._voice_pending.clear()
        self.assertRegex(svc.send(text("evet durdur")).entry_id, r"^in:pc:")
        self.assertEqual((jobs.stops, self.pending(svc)), ([], None))
        fake.gate.set()
        settle()

    def test_a_confirm_during_a_reading_keeps_the_pending(self):  # F2, the map's own case
        for device in (LOCAL_DEVICE, REMOTE):
            svc, jobs, fake, settle = self.gated(device)
            svc._voice_pending[ls._voice_key(device)] = ("start", "raporu yaz")
            self.assertEqual(self.say(svc, "Evet, yaz.", device=device), ls._VOICE_AGAIN.format("evet yaz"))
            self.assertEqual(self.pending(svc, device), ("start", "raporu yaz"))
            self.assertEqual((jobs.stops, [w for w in self.brain.asked if "yaz" in w.casefold()]), ([], []))
            fake.gate.set()
            settle()

    def test_a_confirm_during_a_reading_runs_once_after_it(self):
        for device in (LOCAL_DEVICE, REMOTE):
            svc, jobs, fake, settle = self.gated(device)
            rows = svc._voice_n
            self.assertEqual(self.say(svc, "evet durdur", device=device), ls._VOICE_AGAIN.format("evet durdur"))
            self.assertEqual((jobs.stops, self.asks(svc, device), svc._voice_n), ([], [], rows + 1))
            self.assertEqual(svc.view(device).speech["state"], "stopped")  # the reading is over either way
            fake.gate.set()
            settle()
            self.assertEqual(self.say(svc, "evet durdur", device=device), ls._VOICE_STOPPED)
            self.chat(svc, "evet durdur", device=device)  # never twice
            self.assertEqual((jobs.stops, self.brain.asked.count("evet durdur")), (["j1"], 1))

    def test_confirms_racing_a_reading_stop_once_per_question(self):  # CK10: local and remote send into the same service
        svc, jobs, fake, settle = self.gated(REMOTE)
        svc._voice_pending[ls._voice_key(LOCAL_DEVICE)] = ("cancel", "j1")
        start, got, errors = threading.Barrier(4), [], []

        def confirm(device):
            try:
                start.wait(5)
                got.append(svc.send(text("evet durdur"), device=device))
            except Exception as error:  # noqa: BLE001 - a thread's failure must fail the test
                errors.append(error)
        threads = [threading.Thread(target=confirm, args=(d,)) for d in (LOCAL_DEVICE, REMOTE) * 2]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        fake.gate.set()
        settle()
        self.assertEqual((errors, [t.is_alive() for t in threads]), ([], [False] * 4))
        said = [r.text for r in svc.view(LOCAL_DEVICE).rows if str(r.entry_id).startswith("voice:")]
        self.assertEqual(said.count(ls._VOICE_AGAIN.format("evet durdur")), 1)  # the first of all: it ended the reading
        self.assertEqual((jobs.stops, said.count(ls._VOICE_STOPPED)), (["j1", "j1"], 2))  # then one stop per question
        self.assertEqual(sorted(r.entry_id is None for r in got), [False, True, True, True])  # the fourth is plain text


class BuiltTests(unittest.TestCase):
    """CK13: the folded confirm on the host's own build, from the phone, the second computer and this one."""

    built, newest, say, say_local = (net.VoiceCmdRemoteTests.built, net.VoiceCmdRemoteTests.newest,
                                     net.VoiceCmdRemoteTests.say, net.VoiceCmdRemoteTests.say_local)
    chat, chat_remote, chat_local = (net.VoiceCmdRemoteTests.chat, net.VoiceCmdRemoteTests.chat_remote,
                                     net.VoiceCmdRemoteTests.chat_local)
    setUp, rows, added = net.VoiceWireBuiltTests.setUp, net.VoiceWireBuiltTests.rows, net.VoiceWireBuiltTests.added
    start_over, confirmed = net.VoiceWireBuiltTests.start_over, net.VoiceWireBuiltTests.confirmed

    def test_a_sentence_around_the_confirm_lists_nothing_on_any_side(self):
        for side, chat in (("phone", lambda w: self.chat_remote(self.run_, self.h, self.phone, w)),
                           ("nitro", lambda w: self.chat_remote(self.run_, self.h, self.nitro, w)),
                           ("local", lambda w: self.chat_local(self.run_, w))):
            self.sides[side]("yeni iş başlat")
            ask = {"phone": ls._START_ASK, "nitro": ls._START_ASK, "local": ls._START_ASK_GO}[side]  # VOICESTART1
            self.assertEqual(self.sides[side](side + " işi"), ask.format(side + " işi"))
            chat("Evet, yaz lütfen.")
            chat("Evet, yaz.")  # the sentence cleared the question
        self.assertEqual(self.added(), [])

    def test_a_bare_yes_keeps_the_question_on_every_side(self):  # FIX F5 / F7 on the built host
        for side, bare in (("phone", "evet"), ("nitro", "Tamam."), ("local", "OLUR!")):
            self.sides[side]("yeni iş başlat")
            self.sides[side](side + " işi")
            self.assertEqual(self.sides[side](bare), ls._VOICE_EXACT.format(ls._voice_words(bare), "evet yaz"), side)
            self.assertEqual(self.added(), [n + " işi" for n in ("phone", "nitro", "local")[:("phone", "nitro", "local").index(side)]])
            self.confirmed(side, "evet yaz")  # the question was kept
        self.assertEqual(self.added(), ["phone işi", "nitro işi", "local işi"])

    def test_an_ordinary_sentence_during_a_reading_is_a_message_on_every_side(self):  # FIX2 decision 2, built host
        for side, chat in (("phone", lambda w: self.chat_remote(self.run_, self.h, self.phone, w)),
                           ("nitro", lambda w: self.chat_remote(self.run_, self.h, self.nitro, w)),
                           ("local", lambda w: self.chat_local(self.run_, w))):
            self.sides[side]("yeni iş başlat")
            self.sides[side](side + " işi")
            with mock.patch.dict(self.run_.svc._speech, {"phone": "s1"}):  # a reading runs
                chat("Bunu sonra konuşalım.")  # an entry, never the "again" row; it ends the reading
            self.confirmed(side, "evet yaz")  # the question was kept, it runs once
            chat("evet yaz")
        self.assertEqual(self.added(), ["phone işi", "nitro işi", "local işi"])

    def test_every_side_confirms_with_marks_and_capitals(self):
        for side, words in (("phone", "Evet, yaz."), ("nitro", "EVET YAZ!"), ("local", " evet ,yaz. ")):
            self.sides[side]("yeni iş başlat")
            self.sides[side](side + " işi")
            self.confirmed(side, words)
        self.assertEqual(self.added(), ["phone işi", "nitro işi", "local işi"])


if __name__ == "__main__":
    unittest.main()
