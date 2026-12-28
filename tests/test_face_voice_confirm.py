"""V2VOICECONFIRM1 (F1 F2 F3 F8): a spoken or typed confirm is never lost without a word.

Negatives first. Every service here is built by the helpers of tests.test_face_local_service over an isolated TEMP;
the built-host proof (CK13) uses the Harness of tests.test_face_net_server. No wall clock decides a result."""
import threading
import unittest

from jarvis.face.port import LOCAL_DEVICE
from tests import test_face_local_service as base
from tests import test_face_net_server as net

ls, vc, text, until = base.ls, base.vc, base.text, base.until
REMOTE = base.VOICE_REMOTE
RUNNING = ("j1", "A", "running", True)


class Dialog:
    """A start object stand-in with one open dialog; answer() records each message it is given."""

    can_start = True

    def __init__(self, talk=True):
        self._talk, self.open, self.calls = (object() if talk else None), talk, []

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
                        f"{first},{second}", f"{first}\t{second}\n", f"{words}?"):
                self.assertEqual(ls._voice_words(odd), words, odd)

    def test_turkish_capitals_fold_to_their_own_small_letters(self):
        self.assertEqual(ls._voice_words("İI"), "iı")
        self.assertEqual(ls._voice_words("EVET DÜZELT."), "evet düzelt")


class ConfirmFormTests(_Voice):
    """F3: the folded form confirms each kind; anything else confirms nothing."""

    def test_a_longer_sentence_or_another_word_confirms_nothing(self):
        for words in ("evet", "tamam", "evet durdur lütfen", "bence evet durdur", "Evet; durdur"):
            svc, jobs = self.voice(RUNNING)
            self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
            self.chat(svc, words)
            self.assertEqual((jobs.stops, self.pending(svc)), ([], None), words)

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

    def test_evet_without_an_open_dialog_is_chat(self):
        for starts in (None, Dialog(talk=False), BrokenDialog()):
            svc, jobs = self.asked_stop(starts)
            self.chat(svc, "evet")
            self.assertEqual((jobs.stops, self.pending(svc), getattr(starts, "calls", [])), ([], None, []))

    def test_evet_of_another_device_is_chat(self):
        fake = Dialog()
        svc, jobs = self.asked_stop(fake, REMOTE)
        self.chat(svc, "evet", device=REMOTE)  # the dialog is typed on this computer only
        self.assertEqual((jobs.stops, fake.calls), ([], []))

    def test_another_yes_word_is_not_the_bare_evet(self):
        fake = Dialog()
        svc, jobs = self.asked_stop(fake)
        self.chat(svc, "tamam")
        self.assertEqual((jobs.stops, fake.calls, self.pending(svc)), ([], [], None))

    def test_a_question_that_is_no_confirm_takes_evet_as_its_text(self):
        fake = Dialog(talk=False)
        svc, _jobs = self.voice(RUNNING, starts=fake)
        self.assertEqual(self.say(svc, "yeni iş başlat"), vc.ASK_START.text)
        fake._talk = fake.open = object()
        self.assertEqual(self.say(svc, "evet"), ls._START_ASK.format("evet"))
        self.assertEqual(fake.calls, [])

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

    def test_other_words_during_a_reading_stay_the_barge_in(self):
        for words in ("evet yaz", "evet", "evet durdur lütfen"):  # another kind's confirm, a bare yes, a sentence
            svc, jobs, fake, settle = self.gated(LOCAL_DEVICE)
            rows = svc._voice_n
            self.assertRegex(svc.send(text(words)).entry_id, r"^in:pc:", words)
            self.assertEqual((jobs.stops, svc._voice_n, self.pending(svc)), ([], rows, None), words)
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

    def test_a_sentence_around_the_confirm_lists_nothing_on_any_side(self):
        for side, chat in (("phone", lambda w: self.chat_remote(self.run_, self.h, self.phone, w)),
                           ("nitro", lambda w: self.chat_remote(self.run_, self.h, self.nitro, w)),
                           ("local", lambda w: self.chat_local(self.run_, w))):
            self.sides[side]("yeni iş başlat")
            self.assertEqual(self.sides[side](side + " işi"), ls._START_ASK.format(side + " işi"))
            chat("Evet, yaz lütfen.")
            chat("Evet, yaz.")  # the sentence cleared the question
        self.assertEqual(self.added(), [])

    def test_every_side_confirms_with_marks_and_capitals(self):
        for side, words in (("phone", "Evet, yaz."), ("nitro", "EVET YAZ!"), ("local", " evet ,yaz. ")):
            self.sides[side]("yeni iş başlat")
            self.sides[side](side + " işi")
            self.assertEqual(self.sides[side](words), ls._START_LISTED, side)
        self.assertEqual(self.added(), ["phone işi", "nitro işi", "local işi"])


if __name__ == "__main__":
    unittest.main()
