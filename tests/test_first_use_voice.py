"""FUVOICE1: the voice modules together, with the words speech recognition really writes.

Audio -> the real upload sink and transcriber -> the window's clean and insert -> the real local service ->
the real topic store or the real correction rule. Fakes only at the edge: the engine, the brain, the clock,
the job rows. Every file lives in a TemporaryDirectory.
"""

import itertools
from unittest import mock

from jarvis import talk_stt, talk_topics, talk_topics_src
from jarvis.face import dictation, draft_insert, pane_values
from jarvis.face import local_service as ls
from jarvis.face import voice_cmd as vc
from tests import test_face_local_service as fls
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
