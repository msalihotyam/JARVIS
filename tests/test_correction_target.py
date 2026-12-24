"""AC3TARGET1: which running job a text belongs to (pure; one temp dir for the real job sources)."""

import pathlib
import tempfile
import threading
import unicodedata
import unittest
from unittest import mock

from jarvis import job_registry as jr
from jarvis import job_sources
from jarvis import job_stop as js
from jarvis import work_inbox
from jarvis.correction_target import Action, Decision, Refused, decide

FIX = "düzelt: başlığı kısalt"


def job(job_id, kind="work_run", state="running", started=1):
    ended = started + 1 if state in jr.ENDED_STATES else None
    if state == "unknown_outcome":
        got = jr.make_unknown_outcome(job_id, kind, f"title {job_id}", started, ended)
    else:
        got = jr.make_job(job_id, kind, f"title {job_id}", state, None, True, started, ended)
    assert isinstance(got, jr.Job), got
    return got


class NotATargetTests(unittest.TestCase):
    def test_plain_question_is_never_attached(self):
        two = [job("a"), job("b")]
        for text in ("hava nasıl?", "", ":", ": x", "düzelt", "düzelt şu cümleyi", "düzelt şunu: x",
                     "lütfen düzelt: x", "düzeltme: x", "çalışan iş: x", "çalışan işe bak", "not: düzelt: x"):
            for jobs in ([job("a")], two, [], None, [object()]):
                with self.subTest(text=text, jobs=jobs):
                    self.assertEqual(decide(text, jobs), Decision(Action.NORMAL, text))

    def test_no_running_job_is_a_normal_turn(self):
        for text in (FIX, "Çalışan işe:  x ", "düzelt:"):
            with self.subTest(text=text):
                self.assertEqual(decide(text, []), Decision(Action.NORMAL, text))

    def test_two_running_jobs_ask_and_do_not_guess(self):
        old, new = job("b", started=1), job("a", started=2)
        for jobs in ([old, new], [new, old]):
            got = decide(FIX, jobs)
            self.assertEqual(got, Decision(Action.ASK, "başlığı kısalt", (old, new)))
            self.assertEqual([j.title for j in got.jobs], ["title b", "title a"])

    def test_finished_or_stopping_job_is_not_a_target(self):
        live = job("live")
        states = [s for s in jr.STATES if s not in ("running", "scheduled", "stop_failed")]
        self.assertLessEqual({"done", "failed", "stopping", "stopped", "unknown_outcome"}, set(states))
        for state in states:
            other = job("other", state=state)
            with self.subTest(state=state):
                self.assertEqual(decide(FIX, [other]), Decision(Action.NORMAL, FIX))
                self.assertEqual(decide(FIX, [other, live]), Decision(Action.ATTACH, "başlığı kısalt", (live,)))

    def test_stop_failed_with_one_running_asks(self):
        stuck, live = job("stuck", state="stop_failed", started=1), job("live", started=2)
        for jobs in ([stuck, live], [live, stuck]):
            self.assertEqual(decide(FIX, jobs), Decision(Action.ASK, "başlığı kısalt", (stuck, live)))
        self.assertEqual(decide(FIX, [stuck]), Decision(Action.ATTACH, "başlığı kısalt", (stuck,)))
        for kind in ("brain_turn", "speech"):  # still work runs only
            other = job("other", kind, "stop_failed")
            self.assertEqual(decide(FIX, [other, live]), Decision(Action.ATTACH, "başlığı kısalt", (live,)))

    def test_brain_turn_is_not_a_target(self):
        live = job("live")
        for kind in jr.KINDS:
            if kind == "work_run":
                continue
            other = job("other", kind)
            with self.subTest(kind=kind):
                self.assertEqual(decide(FIX, [other]), Decision(Action.NORMAL, FIX))
                self.assertEqual(decide(FIX, [other, live]).jobs, (live,))


class RefusalTests(unittest.TestCase):
    def test_empty_correction_is_refused(self):
        for jobs in ([job("a")], [job("a"), job("b")]):
            for text in ("düzelt:", "düzelt: \n\t", "çalışan işe:"):
                with self.subTest(text=text, count=len(jobs)):
                    self.assertEqual(decide(text, jobs), Refused("bad correction"))

    def test_correction_the_inbox_would_refuse_is_refused(self):
        cap = work_inbox.TEXT_CAP
        for body in ("x" * (cap + 1), "ş" * (cap // 2 + 1), "a\x00b", "a\x1b[2Jb", "a\ud800b"):
            with self.subTest(body=body[:8]):
                self.assertEqual(decide("düzelt:" + body, [job("a")]), Refused("bad correction"))
        self.assertEqual(decide("düzelt:" + "x" * cap, [job("a")]).action, Action.ATTACH)

    def test_text_that_is_not_a_string_is_refused(self):
        class Text(str):
            pass

        for text in (None, 7, b"d\xc3\xbczelt: x", ["düzelt: x"], Text(FIX)):
            with self.subTest(text=text):
                self.assertEqual(decide(text, [job("a")]), Refused("bad text"))

    def test_an_invalid_job_record_refuses_a_correction_and_is_not_skipped(self):
        live = job("live")
        for jobs in (None, 7, [live, object()], [live, None], [live, live], [live, {"id": "x", "kind": "work_run"}]):
            with self.subTest(jobs=jobs):
                self.assertIsInstance(decide(FIX, jobs), Refused)


class AttachTests(unittest.TestCase):
    def test_one_running_job_attaches(self):
        one = job("a")
        for text in (FIX, "DÜZELT: başlığı kısalt", "Düzelt:başlığı kısalt\n", "çalışan işe: başlığı kısalt",
                     "ÇALIŞAN İŞE: başlığı kısalt"):
            with self.subTest(text=text):
                self.assertEqual(decide(text, [one]), Decision(Action.ATTACH, "başlığı kısalt", (one,)))
        self.assertEqual(decide("düzelt: saat 10:30 olsun", [one]).text, "saat 10:30 olsun")

    def test_nfd_prefix_is_a_correction(self):
        one, body = job("a"), unicodedata.normalize("NFD", "başlığı kısalt")
        for prefix in ("düzelt", "DÜZELT", "çalışan işe", "ÇALIŞAN İŞE"):
            nfd = unicodedata.normalize("NFD", prefix)
            self.assertNotEqual(nfd, prefix)
            with self.subTest(prefix=prefix):  # the text itself stays as typed
                self.assertEqual(decide(f"{nfd}: {body}", [one]), Decision(Action.ATTACH, body, (one,)))
        for text in ("du\u0301zelt: x", "u\u0308düzelt: x", "ｄüzelt: x"):  # another accent, a stray mark, a wide letter
            with self.subTest(text=text):
                self.assertEqual(decide(text, [one]), Decision(Action.NORMAL, text))

    def test_records_of_the_real_job_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            sources = job_sources.make(tmp, clock=lambda: 1000.0)
            sources.register("work_run", lambda _job: js.PENDING)
            sources.register("brain_turn", lambda _job: js.PENDING)
            self.assertIsInstance(sources.begin("brain_turn", "soru", stoppable=True), str)
            self.assertEqual(decide(FIX, sources.jobs()).action, Action.NORMAL)
            first = sources.begin("work_run", "run-1", stoppable=True)
            got = decide(FIX, sources.jobs())
            self.assertEqual((got.action, [(j.id, j.title) for j in got.jobs]), (Action.ATTACH, [(first, "run-1")]))
            second = sources.begin("work_run", "run-2", stoppable=True)
            got = decide(FIX, sources.jobs())
            self.assertEqual((got.action, {j.id for j in got.jobs}), (Action.ASK, {first, second}))
            sources.end(first, True)
            self.assertEqual([j.id for j in decide(FIX, sources.jobs()).jobs], [second])

    def test_the_run_whose_stop_failed_stores_the_correction(self):
        here, looked = threading.current_thread(), threading.Event()

        class Child:
            live = True

            def alive(self):
                got = self.live
                if threading.current_thread() is not here:  # correct() asks too
                    looked.set()
                return got

            def close(self):
                self.live = False
        child, answer = Child(), ["no known answer"]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sources = job_sources.make(tmp, clock=lambda: 1000.0)
            with mock.patch.object(job_sources.WorkRuns, "_stopper", lambda *_a: answer[0]):
                runs = job_sources.WorkRuns(sources, root, root / "state", "0123456789abcdef", launch=lambda _argv: child,
                                            available=lambda: True, poll=60)  # the watcher does not look again
            self.addCleanup(runs.close_all)
            job_id = runs.start("run-1")
            self.assertTrue(looked.wait(30))  # a late first look at the dead child would remove the run
            self.assertEqual(sources.stop(job_id).state, "stop_failed")
            got = decide(FIX, sources.jobs())
            self.assertEqual((got.action, [(j.id, j.state) for j in got.jobs]), (Action.ATTACH, [(job_id, "stop_failed")]))
            self.assertIsNone(runs.correct(job_id, "c1", got.text))
            reports = root / "state" / "work_runs"
            self.assertEqual([(c.id, c.text) for c in work_inbox.read(reports, "run-1")], [("c1", "başlığı kısalt")])
            child.live = False  # a dead child stays refused in this state too
            self.assertEqual(runs.correct(job_id, "c2", got.text), job_sources.Refused("not_running"))
            child.live, answer[0] = True, js.PENDING  # the second stop is taken
            self.assertEqual(sources.stop(job_id).state, "stopping")
            self.assertEqual(decide(FIX, sources.jobs()).action, Action.NORMAL)
            self.assertEqual(runs.correct(job_id, "c2", got.text), job_sources.Refused("not_running"))
            self.assertEqual(len(work_inbox.read(reports, "run-1")), 1)
            runs.close_all()


if __name__ == "__main__":
    unittest.main()
