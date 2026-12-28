"""FUVOICE1: the voice modules together, with the words speech recognition really writes.

Audio -> the real upload sink and transcriber -> the window's clean and insert -> the real local service ->
the real topic store or the real correction rule. Fakes only at the edge: the engine, the brain, the clock,
the job rows. Every file lives in a TemporaryDirectory.
"""

import itertools
import unittest
from unittest import mock

from jarvis import talk_stt, talk_topics, talk_topics_src
from jarvis.face import dictation, draft_insert, pane_values
from jarvis.face import local_service as ls
from jarvis.face import voice_cmd as vc
from tests import test_face_local_service as fls
from tests import test_face_net_server as net
from tests.test_talk_stt import wav


class TopicFeed(fls.ListFeed):
    """The pane feed over the real topic store, read by the real topic reader."""

    def snapshot(self):
        self.calls += 1
        got = talk_topics_src.loader(self.store)()
        return {"board": fls.VOICE_BOARD, "remaining": None, "topics": pane_values.topics(got)}


class Journey(fls.Case):
    """One user, one window: speak() is everything between the microphone and the sent message."""

    voice_say, voice_chat = fls.VoiceCmdTests.say, fls.VoiceCmdTests.chat
    voice_chat_asked = fls.VoiceCmdTests.chat_asked

    def setUp(self):
        self.root = self.tmp().resolve()
        self.starts = itertools.count()

    def boot(self, *rows, runs=None):
        """What one start of the program builds over the folder on disk."""
        talk_topics._STORES.clear()  # a new process holds no store yet
        self.heard = []  # what the engine will write, one text per recording
        self.ear = talk_stt.Transcriber(lambda _path: self.heard.pop(0), None, lambda: 0.0,
                                        self.root / "talk" / "stt", talk_stt.Limits())
        self.assertIs(type(self.ear), talk_stt.Transcriber)
        self.addCleanup(self.ear.close)
        self.sink = dictation.AudioSink(self.ear)
        self.store = store = talk_topics.open_store(self.root / "topics.json")
        self.brain, self.jobs = fls.Brain(), (fls.WorkJobs if runs else fls.StopJobs)(*rows)
        self.feed = TopicFeed(self.root / str(next(self.starts)), store)
        self.time = [0.0]
        svc = self.service(self.brain, feed=self.feed, feed_clock=lambda: self.time[0],
                           wall=lambda: fls.VOICE_NOW, jobs=self.jobs, runs=runs, focus=store)
        self.assertTrue(fls.until(lambda: svc.view().topics))
        return svc

    def speak(self, words):
        """The message the window sends after the engine heard words."""
        self.heard.append(words)
        blob = self.sink("audio", "a.wav", wav())
        self.assertRegex(blob, r"^[0-9a-f]{32}$")
        self.assertTrue(fls.until(lambda: self.ear.result(blob).status != "pending"))
        item = dictation._item(blob, self.ear.result(blob))
        self.assertEqual((item["state"], item["truncated"]), ("done", False))
        return draft_insert.append("", item["text"]).text

    def say(self, svc, words):
        return self.voice_say(svc, self.speak(words))

    def chat(self, svc, words):
        self.voice_chat(svc, self.speak(words))
        self.assertEqual(self.brain.asked[-1], words.strip())  # no word lost on the way

    def listed(self, svc):
        """The topic titles the window shows once it has read the store again, the current one first."""
        self.time[0] += ls.FEED_SECONDS
        svc._poll_feed()
        return [t["title"] for t in svc.view().topics["topics"]]


class SpokenTopicTests(Journey):
    def test_a_spoken_turn_a_new_topic_and_the_way_back(self):
        svc = self.boot()
        self.chat(svc, " Merhaba, bugün ne yapalım?")
        self.assertEqual(self.say(svc, "Yeni konu."), vc.ASK_TOPIC.text)
        self.assertEqual(self.say(svc, "Tatil planı"), ls._VOICE_TOPIC)
        self.chat(svc, "Otel bak.")
        self.assertEqual(self.listed(svc), ["Tatil planı", "Genel"])
        self.assertEqual(self.say(svc, "Konu değiştir."), vc.ASK_CHANGE.text)
        self.assertEqual(self.say(svc, "Genel."), ls._VOICE_TOPIC)
        self.assertEqual(self.listed(svc)[0], "Genel")

    def test_konuyu_degistir_is_the_command(self):
        svc = self.boot()
        for words in ("Konuyu değiştir.", "konuyu değiştir", "KONUYU DEĞİŞTİR!"):
            self.assertEqual(self.say(svc, words), vc.ASK_CHANGE.text, words)
            self.assertEqual(self.say(svc, "Genel."), ls._VOICE_TOPIC, words)
        self.chat(svc, "Bu konuyu değiştirmek istemiyorum.")

    def test_new_topic_with_its_title_in_one_sentence(self):
        svc = self.boot()
        for words, title in (("Yeni konu, tatil planı.", "tatil planı"), ("Yeni konu: İzmir, Çeşme", "İzmir, Çeşme"),
                             ("YENİ KONU AÇ, bütçe 1.5", "bütçe 1.5")):
            self.assertEqual(self.say(svc, words), ls._VOICE_TOPIC, words)
            self.assertEqual((svc._voice_pending, self.listed(svc)[0]), ({}, title))
        count = len(self.listed(svc))
        self.assertEqual(self.say(svc, "Yeni konu, Tatil Planı!"), ls._VOICE_TOPIC)  # a listed one is opened again
        self.assertEqual((len(self.listed(svc)), self.listed(svc)[0]), (count, "tatil planı"))
        for words in ("Yeni konu", "Yeni konu.", "Yeni konu,", "Yeni konu, .", "Yeni konu, lütfen."):
            self.assertEqual(self.say(svc, words), vc.ASK_TOPIC.text, words)  # the command alone asks as before
            self.assertEqual(self.say(svc, "Yeni konu, mutfak"), ls._VOICE_TOPIC)  # and its question may be open
            self.assertEqual((svc._voice_pending, self.listed(svc)[0]), ({}, "mutfak"))
        self.assertEqual(self.brain.asked, [])

    def test_a_listed_title_that_looks_like_the_command_answers_the_question(self):
        svc = self.boot()
        self.say(svc, "yeni konu")
        self.store.open("Yeni konu, tatil")
        self.say(svc, "Genel")
        self.say(svc, "Konu değiştir.")
        before = self.listed(svc)
        self.assertEqual(self.say(svc, "Yeni konu, tatil."), ls._VOICE_TOPIC)
        self.assertEqual(sorted(self.listed(svc)), sorted(before))

    def test_neg_a_sentence_that_only_starts_like_the_command_is_chat(self):
        svc = self.boot()
        for words in ("Yeni konu bulmamız lazım.", "Yeni konu bulmamız lazım, yarın konuşalım.",
                      "Yeni konular, eski konular.", "Bana yeni konu, yeni fikir lazım.", "Merhaba, yeni konu: tatil",
                      "Yeni konu, iptal.", "Yeni konu; tatil"):
            self.chat(svc, words)
            self.assertEqual((svc._voice_pending, self.listed(svc)), ({}, ["Genel"]), words)

    def test_a_refused_title_in_one_sentence_opens_nothing(self):
        svc = self.boot()
        with mock.patch.object(self.brain, "screen", lambda words: "gizli" not in words, create=True):
            self.assertEqual(self.say(svc, "Yeni konu, gizli rapor."), ls.DORA_NOTE)
        self.assertEqual((svc._voice_pending, self.listed(svc)), ({}, ["Genel"]))

    def test_dotted_and_dotless_i_name_the_same_topic(self):
        svc = self.boot()
        for title, others in (("Işık listesi", ("IŞIK LİSTESİ", "ışık listesi.", "İşik lıstesi!")),
                              ("İstanbul gezisi", ("ISTANBUL GEZISI", "istanbul  gezisi", "İSTANBUL GEZİSİ?"))):
            self.say(svc, "yeni konu")
            self.say(svc, title)
            count = len(self.listed(svc))
            for other in others:
                for ask, answer in (("Konuyu değiştir.", other), ("Yeni konu.", other), (None, "Yeni konu, " + other)):
                    self.assertEqual(self.say(svc, "yeni konu, genel"), ls._VOICE_TOPIC)
                    if ask:
                        self.say(svc, ask)
                    self.assertEqual(self.say(svc, answer), ls._VOICE_TOPIC, (ask, answer))
                    self.assertEqual((len(self.listed(svc)), self.listed(svc)[0]), (count, title), (ask, answer))

    def test_a_title_said_again_without_capital_and_full_stop_opens_the_same_topic(self):
        svc = self.boot()
        for first, again in (("İstanbul gezisi.", "istanbul gezisi"), ("ışık listesi", "Işık listesi.")):
            before = len(self.listed(svc))
            for title in (first, "Genel", again):
                self.assertEqual(self.say(svc, "yeni konu"), vc.ASK_TOPIC.text)
                self.assertEqual(self.say(svc, title), ls._VOICE_TOPIC)
            self.assertEqual((len(self.listed(svc)), self.listed(svc)[0]), (before + 1, first))

    def test_a_title_with_numbers_as_words_is_kept_word_for_word(self):
        svc = self.boot()
        self.say(svc, "Yeni konu.")
        self.assertEqual(self.say(svc, "İki bin yirmi altı bütçesi, ikinci tur"), ls._VOICE_TOPIC)
        self.assertEqual(self.listed(svc)[0], "İki bin yirmi altı bütçesi, ikinci tur")


class SpokenCorrectionTests(Journey):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(ls, "DETAIL_SECONDS", 0.01))

    def test_a_correction_for_two_jobs_asks_which_and_keeps_the_words(self):
        svc = self.boot(*fls.TWO)
        self.assertEqual(self.say(svc, "İşi düzelt."), vc.ASK_CORRECT.text)
        self.assertEqual(self.say(svc, "On beşinci satırı sil, başlığı kısalt."), ls._FIX_ASK.format("Rapor, Tablo"))
        want = "Düzeltme (j2): On beşinci satırı sil, başlığı kısalt."
        self.assertEqual(self.say(svc, "tablo"), ls._FIX_CONFIRM.format("Tablo", want))
        self.assertEqual((self.jobs.stops, self.feed.listed()), ([], []))
        self.assertEqual(self.say(svc, "Evet düzelt."), ls._FIX_LISTED)
        self.assertEqual((self.jobs.stops, self.feed.listed(), self.brain.asked), (["j2"], [want], []))

    def test_a_correction_in_one_sentence_reaches_the_named_job(self):
        runs = fls.Runs()
        svc = self.boot(*fls.TWO, runs=runs)
        self.assertEqual(self.say(svc, "Düzelt: on beşinci satırı sil."), ls._FIX_ASK.format("Rapor, Tablo"))
        self.assertEqual(self.say(svc, "Tablo."), ls._FIX_SENDING)
        self.assertTrue(fls.until(lambda: runs.calls))
        self.assertEqual([(job, words) for job, _id, words in runs.calls], [("j2", "on beşinci satırı sil.")])

    def fix_asked(self, svc, words="Başlığı kısalt.", name="Rapor", job="j1"):
        """The open question of a correction; nothing is done yet."""
        self.assertEqual(self.say(svc, "İşi düzelt."), vc.ASK_CORRECT.text)
        ask = ls._FIX_CONFIRM.format(name, f"Düzeltme ({job}): {words}")
        self.assertEqual(self.say(svc, words), ask)
        return ask

    def nothing_done(self):
        self.assertEqual((self.jobs.stops, self.feed.listed()), ([], []))

    def test_evet_comma_duzelt_confirms(self):
        for words in ("Evet, düzelt.", "evet, düzelt", "EVET, DÜZELT!", "Evet , düzelt."):
            self.root = self.tmp().resolve()
            svc = self.boot(fls.ONE)
            self.fix_asked(svc)
            self.assertEqual(self.say(svc, words), ls._FIX_LISTED, words)
            self.assertEqual((self.jobs.stops, self.feed.listed()), (["j1"], ["Düzeltme (j1): Başlığı kısalt."]))
            self.chat(svc, words)  # one yes, one correction
            self.assertEqual((self.jobs.stops, len(self.feed.listed())), (["j1"], 1))

    def test_neg_evet_inside_a_longer_sentence_never_confirms(self):
        svc = self.boot(fls.ONE)
        for words in ("Evet, düzelt onu.", "Evet, düzelt ama yarın.", "Bence evet, düzelt.", "Düzelt, evet.",
                      "Evet; düzelt.", "Evet: düzelt.", "Hayır, evet, düzelt.", "Evet, düzeltme.", "Düzelt."):
            ask = self.fix_asked(svc)
            self.voice_chat_asked(svc, self.speak(words), ask)  # it is chat, and the question is asked once more
            self.nothing_done()
            self.chat(svc, words)  # once only
            self.assertEqual(svc._voice_pending, {}, words)
            self.chat(svc, "Evet, düzelt.")
            self.nothing_done()

    def test_neg_a_bare_evet_never_confirms_and_never_drops_the_question(self):  # V2VOICECONFIRM1FIX F5
        svc = self.boot(fls.ONE)
        self.fix_asked(svc)
        for words in ("Evet.", "evet", "Tamam.", "OLUR!"):
            self.assertEqual(self.say(svc, words), ls._VOICE_EXACT.format(ls._voice_words(words), "evet düzelt"), words)
            self.nothing_done()
            self.assertEqual([p[0] for p in svc._voice_pending.values()], ["fix"], words)  # never dropped
        self.assertEqual(self.say(svc, "Evet, düzelt."), ls._FIX_LISTED)  # the kept question takes its yes
        self.assertEqual((self.jobs.stops, self.feed.listed()), (["j1"], ["Düzeltme (j1): Başlığı kısalt."]))

    def test_the_question_asked_once_more_still_takes_its_yes(self):
        svc = self.boot(fls.ONE)
        ask = self.fix_asked(svc)
        self.voice_chat_asked(svc, self.speak("Bir dakika, bakıyorum."), ask)
        self.assertEqual(self.say(svc, "Evet, düzelt."), ls._FIX_LISTED)
        self.assertEqual((self.jobs.stops, self.feed.listed()), (["j1"], ["Düzeltme (j1): Başlığı kısalt."]))

    def test_a_comma_confirms_a_start_and_a_stop_like_no_comma(self):  # V2VOICECONFIRM1 F3: marks fold for every confirm
        svc = self.boot(fls.ONE)
        for words in ("Yeni iş başlat.", "Raporu yaz"):
            self.say(svc, words)
        self.assertEqual(self.say(svc, "Evet, yaz."), ls._START_LISTED)
        self.assertEqual((self.jobs.stops, self.feed.listed()), ([], ["Raporu yaz"]))
        self.say(svc, "iptal")
        self.assertEqual(self.say(svc, "Evet, durdur."), ls._VOICE_STOPPED)
        self.assertEqual((self.jobs.stops, self.feed.listed()), (["j1"], ["Raporu yaz"]))
        self.chat(svc, "Evet, durdur.")  # once only
        self.assertEqual(self.jobs.stops, ["j1"])

    def test_neg_a_comma_confirm_with_nothing_asked_is_chat(self):
        svc = self.boot(fls.ONE)
        self.say(svc, "duraklat")  # it pauses at once and asks nothing
        for yes in ("Evet, devam.", "Evet, yaz.", "Evet, durdur."):
            self.chat(svc, yes)
            self.nothing_done()

    def test_an_answer_that_fits_no_job_keeps_the_correction(self):
        svc = self.boot(*fls.TWO)
        which = ls._FIX_ASK.format("Rapor, Tablo")
        for wrong in ((), ("Sunum.",), ("Sunum.", "Öbürü, ikincisi."), ("...", "Evet, düzelt.")):
            self.say(svc, "İşi düzelt.")
            self.assertEqual(self.say(svc, "Başlığı kısalt."), which)
            for words in wrong:
                self.assertEqual(self.say(svc, words), which, words)
            self.assertEqual(self.say(svc, "Tablo."),
                             ls._FIX_CONFIRM.format("Tablo", "Düzeltme (j2): Başlığı kısalt."), wrong)
            self.nothing_done()
        self.say(svc, "İşi düzelt.")
        self.say(svc, "Başlığı kısalt.")
        for answer in (which, which, ls._FIX_NO_MATCH):  # twice more, then it says that nothing was changed
            self.assertEqual(self.say(svc, "Sunum."), answer)
        self.assertEqual((svc._voice_pending, self.brain.asked), ({}, []))
        self.chat(svc, "Tablo.")
        self.nothing_done()

    def test_an_answer_that_fits_no_job_keeps_a_correction_said_in_one_sentence(self):
        runs = fls.Runs()
        svc = self.boot(*fls.TWO, runs=runs)
        which = ls._FIX_ASK.format("Rapor, Tablo")
        self.say(svc, "Düzelt: başlığı kısalt.")
        for answer in (which, which, ls._FIX_NO_MATCH):
            self.assertEqual(self.say(svc, "Sunum."), answer)
        self.assertEqual((runs.calls, svc._voice_pending), ([], {}))
        self.say(svc, "Düzelt: başlığı kısalt.")
        self.say(svc, "Sunum.")
        self.assertEqual(self.say(svc, "TABLO!"), ls._FIX_SENDING)
        self.assertTrue(fls.until(lambda: runs.calls))
        self.assertEqual([(job, words) for job, _id, words in runs.calls], [("j2", "başlığı kısalt.")])

    def test_two_jobs_of_one_name_are_told_apart_by_their_order(self):
        rows = (("j1", "Işık", "running", True), ("j2", "Tablo", "running", True), ("j3", "ışık", "running", True))
        svc = self.boot(*rows)
        all_, both = (ls._FIX_ASK.format(names) for names in ("Işık (ilki), Tablo, ışık (ikincisi)",
                                                              "Işık (ilki), ışık (ikincisi)"))
        for answers, name, job in ((("İlki.",), "Işık", "j1"), (("IKINCISI",), "ışık", "j3"),
                                   (("Işık ilki",), "Işık", "j1"), (("Işık (ikincisi).",), "ışık", "j3"),
                                   (("IŞIK.", "İkincisi."), "ışık", "j3"), (("Tablo",), "Tablo", "j2")):
            self.say(svc, "İşi düzelt.")
            self.assertEqual(self.say(svc, "Kısalt."), all_)
            for words in answers[:-1]:
                self.assertEqual(self.say(svc, words), both, words)
            self.assertEqual(self.say(svc, answers[-1]), ls._FIX_CONFIRM.format(name, f"Düzeltme ({job}): Kısalt."))
        self.nothing_done()

    def test_an_order_word_is_no_answer_for_jobs_of_two_names(self):
        svc = self.boot(*fls.TWO)
        self.say(svc, "İşi düzelt.")
        self.say(svc, "Kısalt.")
        self.assertEqual(self.say(svc, "İkincisi."), ls._FIX_ASK.format("Rapor, Tablo"))

    def test_neg_bare_marks_name_no_job(self):
        svc = self.boot(("j1", "?!", "running", True), ("j2", "Tablo", "running", True))
        self.say(svc, "İşi düzelt.")
        which = self.say(svc, "Kısalt.")
        self.assertEqual(self.say(svc, "..."), which)
        self.nothing_done()

    def test_words_during_a_reading_do_not_lose_the_question_which_job(self):
        svc = self.boot(*fls.TWO)
        self.say(svc, "İşi düzelt.")
        self.say(svc, "Kısalt.")
        with mock.patch.dict(svc._speech, {"phone": "s1"}):  # FIX2: an ordinary sentence is his message, the question stays
            rows = svc._voice_n
            self.chat(svc, "Dur biraz.")
            self.chat(svc, "Bir dakika, bakıyorum.")
            self.assertEqual((svc._voice_n, [p[0] for p in svc._voice_pending.values()]), (rows, ["fix_which"]))
            which = self.say(svc, "Evet.")  # words that would answer run nothing and ask the question again
            self.assertIn("Rapor, Tablo", which)
            self.assertTrue(which.startswith(ls._AGAIN_HEAD), which)
        self.nothing_done()
        self.assertEqual(self.say(svc, "Rapor"), ls._FIX_CONFIRM.format("Rapor", "Düzeltme (j1): Kısalt."))


class BuiltVoiceTests(unittest.TestCase):
    """The same sentences on the service service_host.build makes: a phone and Nitro over the wire, the local window."""

    setUp = net.VoiceWireBuiltTests.setUp
    built, newest = net.VoiceWireBuiltTests.built, net.VoiceWireBuiltTests.newest
    say, say_local = net.VoiceWireBuiltTests.say, net.VoiceWireBuiltTests.say_local
    chat, chat_local = net.VoiceWireBuiltTests.chat, net.VoiceWireBuiltTests.chat_local
    chat_remote = net.VoiceWireBuiltTests.chat_remote
    rows, added, job = net.VoiceWireBuiltTests.rows, net.VoiceWireBuiltTests.added, net.VoiceWireBuiltTests.job
    topics, lands_on = net.VoiceWireBuiltTests.topics, net.VoiceWireBuiltTests.lands_on
    at_once = net.VoiceWireBuiltTests.at_once

    def test_every_side_names_and_changes_its_topic_in_plain_sentences(self):
        for side, say in self.sides.items():
            title = side + " ışığı"
            self.assertEqual(say(f"Yeni konu, {title}."), ls._VOICE_TOPIC, side)
            self.lands_on(title, side)
            self.assertEqual(say("Konuyu değiştir."), vc.ASK_CHANGE.text, side)
            self.assertEqual(say("GENEL."), ls._VOICE_TOPIC, side)
            self.lands_on("Genel", side)
            self.assertEqual(say("yeni konu"), vc.ASK_TOPIC.text, side)
            self.assertEqual(say(side + " IŞIĞI!"), ls._VOICE_TOPIC, side)
            self.lands_on(title, side)
        self.assertEqual(len(self.topics()), 1 + len(self.sides))

    def test_every_side_keeps_its_correction_until_its_own_yes(self):
        want = []
        for side, say in self.sides.items():
            ids = {name: net.live_run(self.run_, name) for name in (f"{side}-a", f"{side}-b")}
            say("İşi düzelt.")
            asked = say("Başlığı kısalt.")
            self.assertTrue(all(name in asked for name in ids), asked)
            self.assertEqual(say("Sunum."), asked, side)
            row = f"Düzeltme ({ids[side + '-b']}): Başlığı kısalt."
            self.assertEqual(say(f"{side}-B."), ls._FIX_CONFIRM.format(side + "-b", row))
            self.assertEqual((self.job(ids[side + "-b"]), self.added()), (["sürüyor"], want), side)
            self.assertEqual(say("Evet, düzelt."), ls._FIX_LISTED, side)
            want.append(row)
            self.assertEqual((self.added(), self.job(ids[side + "-a"])), (want, ["sürüyor"]), side)
            self.assertNotEqual(self.job(ids[side + "-b"]), ["sürüyor"], side)

    def test_every_side_says_the_comma_yes_at_once_and_one_correction_is_written(self):
        job_id = net.live_run(self.run_, "r1")
        for side, say in self.sides.items():
            say("İşi düzelt.")
            say(side + " başlık")
        self.at_once("Evet, düzelt.")
        self.assertEqual(len([row for row in self.added() if row.startswith(f"Düzeltme ({job_id}): ")]), 1)
        self.assertEqual(len(self.added()), 1)
        self.assertNotEqual(self.job(job_id), ["sürüyor"])

    def test_a_yes_from_a_side_that_was_asked_nothing_confirms_nothing(self):
        job_id = net.live_run(self.run_, "r1")
        self.sides["phone"]("İşi düzelt.")
        self.sides["phone"]("Başlığı kısalt.")
        self.chat_remote(self.run_, self.h, self.nitro, "Evet, düzelt.")
        self.chat_local(self.run_, "Evet, düzelt.")
        self.assertEqual((self.job(job_id), self.added()), (["sürüyor"], []))
        self.assertEqual(self.sides["phone"]("Evet, düzelt."), ls._FIX_LISTED)


class RestartTests(Journey):
    def test_a_restart_keeps_the_topics_and_forgets_the_open_question(self):
        svc = self.boot()
        self.say(svc, "yeni konu")
        self.say(svc, "Tatil planı.")
        turn = self.voice_turn(svc, "otel bak")
        self.say(svc, "konu değiştir")  # the question is open when the program goes
        self.heard.append("yarım kalan")
        lost = self.sink("audio", "a.wav", wav())
        self.ear.close()
        svc.stop()
        left = self.root / "talk" / "stt" / ("0" * 32 + ".wav")
        left.write_bytes(wav())  # a crash leaves its recording

        old = self.store
        svc = self.boot()
        self.assertIsNot(self.store, old)
        self.assertEqual(self.listed(svc), ["Tatil planı.", "Genel"])
        self.assertEqual(self.store.topic_of(turn), "Tatil planı.")
        self.assertFalse(left.exists())
        self.assertEqual(self.ear.result(lost).status, "unknown")  # the window is told, it does not wait on
        self.chat(svc, "Genel")  # an answer to no question is a message
        self.assertEqual(self.say(svc, "yeni konu"), vc.ASK_TOPIC.text)
        self.assertEqual(self.say(svc, "tatil planı"), ls._VOICE_TOPIC)
        self.assertEqual(self.listed(svc), ["Tatil planı.", "Genel"])

    def voice_turn(self, svc, words):
        """The entry id of one sent message."""
        entry = svc.send(fls.text(self.speak(words))).entry_id
        self.assertRegex(entry, r"^in:pc:")
        return entry
