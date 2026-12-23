"""TGSTATUS1: whole-message status question and the title-free Turkish answer."""
import unittest

from jarvis import job_registry as jr
from jarvis import tg_status as ts

SECRET = "Gizli proje başlığı"
ONE_MESSAGE = 4096  # Telegram's limit for one text message


def job(n, state="running", kind="work_run", title=SECRET):
    ended = 20 + n if state in jr.ENDED_STATES else None
    if state == "unknown_outcome":
        made = jr.make_unknown_outcome(f"j{n}", kind, title, 10, ended)
    else:
        made = jr.make_job(f"j{n}", kind, title, state, None, False, 10, ended)
    assert type(made) is jr.Job, made
    return made


class QuestionTests(unittest.TestCase):
    def test_neg_sentence_with_durum_is_not_status(self):
        for text in ("durum nedir bu projede", "bugün durum iyi", "durum raporu yaz", "/durum rapor",
                     "ne yapıyorsun orada", "sen ne yapıyorsun", "durumu", "du rum", "dur-um", "//durum",
                     "durum, sonra dosyayı gönder", "durum\nraporu yaz", "durum?rapor"):
            with self.subTest(text=text):
                self.assertIs(ts.is_status(text), False)

    def test_neg_empty_and_marks_only_are_not_status(self):
        for text in ("", "   ", "?", "...", "/", "\n", "\x00", "\ud800", "durum\ud800", "durum\u200b"):
            with self.subTest(text=ascii(text)):
                self.assertIs(ts.is_status(text), False)

    def test_neg_non_text_is_not_status(self):
        class Text(str):
            def __len__(self):
                raise RuntimeError(SECRET)

        for value in (None, 1, True, b"durum", ["durum"], {"durum": 1}, Text("durum")):
            with self.subTest(kind=type(value).__name__):
                self.assertIs(ts.is_status(value), False)

    def test_neg_text_over_the_cap_is_not_status(self):
        self.assertIs(ts.is_status("durum".ljust(ts.QUESTION_CAP)), True)
        self.assertIs(ts.is_status("durum".ljust(ts.QUESTION_CAP + 1)), False)

    def test_whole_message_forms_are_status(self):
        for text in ("durum", "/durum", "ne yapıyorsun", "Durum", "DURUM", "/Durum", "durum?", " durum \n",
                     "Ne yapıyorsun?", "NE YAPIYORSUN", "ne yapiyorsun", "NE YAPİYORSUN", "NE YAPI\u0307YORSUN",
                     "ne  yapıyorsun ?", "durum!", "durum."):
            with self.subTest(text=text):
                self.assertIs(ts.is_status(text), True)


class AnswerTests(unittest.TestCase):
    def test_neg_job_title_never_in_answer(self):
        jobs = [job(n, state) for n, state in enumerate(ts.STATE_WORDS)]
        text = ts.answer(jobs)
        self.assertNotIn(SECRET, text)
        self.assertEqual(text, ts.answer([job(n, state, title="x") for n, state in enumerate(ts.STATE_WORDS)]))
        self.assertNotIn("j0", text)

    def test_neg_bad_job_list_says_unknown(self):
        good = job(1)
        bad_kind = jr.Job("j2", "nope", SECRET, "running", None, False, 10, None)
        scheduled = jr.Job("j3", "work_run", SECRET, "scheduled", None, False, 10, None)
        for name, jobs in {"none": None, "int": 3, "text": "j1", "dict": {"j1": good}, "row": [good, None],
                           "refused": jr.Refused("io"), "twice": [good, good], "kind": [good, bad_kind],
                           "scheduled": [scheduled]}.items():
            with self.subTest(name):
                self.assertEqual(ts.answer(jobs), ts.UNKNOWN)

    def test_neg_only_a_plain_list_or_tuple_is_read(self):
        class Rows(list):
            pass

        for jobs in (iter([job(1)]), Rows([job(1)]), {}, ""):  # a stream could be endless; an empty dict is not "idle"
            with self.subTest(kind=type(jobs).__name__):
                self.assertEqual(ts.answer(jobs), ts.UNKNOWN)

    def test_neg_job_without_fields_says_unknown(self):
        self.assertEqual(ts.answer([object.__new__(jr.Job)]), ts.UNKNOWN)

    def test_neg_unknown_outcome_not_shown_as_done(self):
        self.assertEqual(ts.answer([job(1, "unknown_outcome")]),
                         "Şu an çalışan iş yok.\nSon işler (1):\n- çalışma: 1 sonucu bilinmiyor")

    def test_neg_failed_stop_is_still_open(self):
        self.assertEqual(ts.answer([job(1, "stop_failed")]), "Şu an açık iş: 1\n- çalışma: 1 durdurulamadı")

    def test_every_kind_and_shown_state_has_a_word(self):
        self.assertEqual(set(ts.KIND_WORDS), set(jr.KINDS))
        self.assertEqual(set(ts.STATE_WORDS), set(jr.STATES) - {"scheduled"})  # the registry refuses it today
        self.assertEqual(jr.SCHEDULING_KINDS, frozenset())

    def test_no_jobs_says_idle(self):
        self.assertEqual(ts.answer([]), ts.IDLE)
        self.assertEqual(ts.answer(()), ts.IDLE)

    def test_running_and_failed_counted(self):
        jobs = [job(1), job(2), job(3, kind="brain_turn"), job(4, "failed"), job(5, "done"), job(6, "done")]
        self.assertEqual(ts.answer(jobs), "Şu an açık iş: 3\n- yanıt: 1 sürüyor\n- çalışma: 2 sürüyor\n"
                                          "Son işler (3):\n- çalışma: 2 bitti, 1 başarısız")

    def test_neg_only_a_waiting_job_is_not_idle(self):
        self.assertEqual(ts.answer([job(1, "queued")]), "Sırada bekleyen iş: 1")
        self.assertEqual(ts.answer([job(1, "queued"), job(2, "done")]),
                         "Sırada bekleyen iş: 1\nSon işler (1):\n- çalışma: 1 bitti")

    def test_running_and_waiting_are_counted_apart(self):
        self.assertEqual(ts.answer([job(1, "queued"), job(2)]),
                         "Şu an açık iş: 1\n- çalışma: 1 sürüyor\nSırada bekleyen iş: 1")

    def test_many_waiting_jobs_stay_one_line(self):
        jobs = [job(n, "queued", jr.KINDS[n % 7]) for n in range(jr.JOB_CAP)]
        self.assertEqual(ts.answer(jobs), f"Sırada bekleyen iş: {jr.JOB_CAP}")

    def test_answer_fits_one_message(self):
        live = [s for s in ts.STATE_WORDS if s not in jr.ENDED_STATES]
        ended = [s for s in ts.STATE_WORDS if s in jr.ENDED_STATES]
        jobs = [job(n, live[n // 7 % 3], jr.KINDS[n % 7], "x" * jr.TITLE_CAP) for n in range(jr.JOB_CAP - 28)]
        jobs += [job(len(jobs) + n, ended[n // 7], jr.KINDS[n % 7]) for n in range(28)]
        text = ts.answer(jobs)
        self.assertNotEqual(text, ts.UNKNOWN)
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, ONE_MESSAGE)
        self.assertEqual(ts.answer([*jobs, job(jr.JOB_CAP)]), ts.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
