"""VZPACK1: "Devam et" for a run a restart cut, his answer for a stuck step, and the plan whose folder is taken.

Everything runs on service_host.build over a temporary root. The children are fakes: no Claude, no Codex, no network."""
import json
import re
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import job_sources
from jarvis.brain_port import BrainPort
from jarvis.face import local_service, net_server, port, service_host
from tests import test_face_service_host as tsh
from tests import test_live_mark
from tests.test_face_net_server import TAIL
from tests.test_face_service_host import HASH, START_NOW, until

ITEMS = tuple(digit * 16 for digit in "abcdef")
RUNS = tuple(f"item-{item}" for item in ITEMS)
RUN = RUNS[0]
CUT_ASK = ("Claude bu işe kaldığı yerden devam edecek ve testlerini bu bilgisayarda çalıştıracak. "
           "Devam etsin mi?")
NAME = "tarif saklamak"  # the goal of the brief: what the row of a cut run is called
TITLE = "Tarif defteri"  # the line of the list that a run started in this service came from
STUCK = [1, 1, "review"]
SECOND = "İkinci kez takıldı, iş durdu"


def report(argv):
    return Path(argv[argv.index("--report") + 1])


class Children(tsh.WorkLaunch):
    """The work children. cut: the runs a restart cut; told[mode]: what resume, again and stop answer; hold: their gate."""

    SIZE = "small"  # of every cut run

    def __init__(self, cut=()):
        super().__init__()
        self.cut, self.told, self.hold, self.asked = list(cut), {}, None, []

    def __call__(self, argv, *a, **k):
        mode = argv[argv.index("--mode") + 1]
        if mode not in ("cut", "resume", "again", "stop"):
            return super().__call__(argv, *a, **k)
        self.calls.append(argv)
        if mode == "cut":
            told = {"end": "done", "cut": [{"run": run, "plan_hash": HASH, "size": self.SIZE} for run in self.cut]}
        else:
            run = argv[argv.index("--run") + 1]
            self.asked.append((mode, run))
            told = self.told.get(mode, {"end": "done", "runs": [run]})
            if self.hold is not None:
                self.hold.wait(30)
        if isinstance(told, Exception):
            raise told
        report(argv).write_text(json.dumps({"runs": [], **told}), encoding="utf-8")
        self.children.append(tsh.OwnedChild())  # over at once
        return self.children[-1]


class ResumeCase(test_live_mark.LiveCase):
    texts = tsh.StartHostTest.texts

    def setUp(self):
        super().setUp()
        self.patch(job_sources, "reviewer_present", return_value=True)

    def cut_boot(self, *runs, briefs=True, **more):
        """The service after "Yeniden Başlat": the ledger names these runs as cut."""
        root = self.temp / f"after{len(list(self.temp.glob('after*')))}"
        (root / "talk" / "state").mkdir(parents=True)
        (root / "talk" / "state" / "remaining.json").write_text(
            json.dumps({"v": 1, "title": "Kalanlar", "updated": START_NOW, "rows": []}), encoding="utf-8")
        self.ledger(root)
        for run in runs if briefs else ():
            tsh.put_brief(root, run[5:])
        self.work = Children(runs)
        self.boot(root=root, work=self.work, **more)
        if runs:
            self.assertTrue(until(lambda: all(self.row(run) for run in runs)), self.texts())

    @staticmethod
    def ledger(root):
        """Only its name counts: the children are fakes and nobody opens it."""
        db = Path(root).joinpath(*job_sources.WORK_DB)
        db.parent.mkdir(parents=True, exist_ok=True)
        db.touch()

    def modes(self):
        return [mode for mode, _run in self.work.asked]

    def jobs(self, run=RUN):
        """The started children that drive this run."""
        return [call for call in self.runs() if run in call]

    def end(self, **told):
        """The running child leaves this report and is over."""
        report(self.runs()[-1]).write_text(json.dumps({"end": "failed", **told}), encoding="utf-8")
        self.work.children[-1].close()

    def cards(self):
        return tuple(self.view().open_cards)

    def question(self, known=()):
        """The one open question that is not in known."""
        self.assertTrue(until(lambda: set(self.cards()) - set(known)), self.texts())
        card, = set(self.cards()) - set(known)
        return card

    def hears(self, words):
        self.assertTrue(until(lambda: any(words in text for text in self.texts())), (words, self.texts()[-3:]))

    def tap(self, card, choice):
        return self.press("card_tap", card_id=card, choice=choice)

    def stuck(self, **more):
        """A real run that came to a stuck step: (run, its question)."""
        self.boot(work=Children(), **more)
        run = self.offered()
        self.click(run)
        self.assertTrue(until(self.runs))
        self.end(runs=[run], reason="live: paused", stuck=STUCK)
        return run, self.question()

    def quiet(self, run, jobs, asked):
        """Nothing more was started or asked, also after the clock of the queue ran."""
        for _ in range(3):
            self.starts._pump()
        self.assertEqual((len(self.jobs(run)), self.modes()), (jobs, asked))


class CutRowTest(ResumeCase):
    """PART 1: the row of a run that a restart cut."""

    def test_neg_no_click_no_resume(self):
        self.cut_boot(RUN)
        self.assertEqual((self.row(RUN)["go"], "Yarım kaldı" in self.row(RUN)["title"]), (CUT_ASK, True))
        self.assertIn(NAME, self.row(RUN)["title"])
        self.now += 7200.0
        self.quiet(RUN, 0, [])
        self.assertIsNone(self.mark())

    def test_the_click_in_the_built_service_launches_mode_resume(self):
        self.cut_boot(RUN)
        self.work.hold = threading.Event()
        self.addCleanup(self.work.hold.set)
        self.click(RUN)  # comes back while the child still works: it is off this thread
        self.noted(RUN, "Kaldığı yerden başlatılıyor")
        self.assertTrue(until(lambda: self.modes() == ["resume"]))
        self.assertEqual((self.row(RUN).get("go"), self.jobs()), (None, []))
        self.work.hold.set()
        self.assertTrue(until(self.jobs), self.texts())
        self.assertTrue(until(lambda: not self.row(RUN)))
        self.refused(RUN, "running")
        self.quiet(RUN, 1, ["resume"])

    def test_neg_two_clicks_start_one_child(self):
        self.cut_boot(RUN)
        self.work.hold, gate, got = threading.Event(), threading.Barrier(8), []
        self.addCleanup(self.work.hold.set)

        def click():
            gate.wait(10)
            got.append(self.press("work_go", job_id=RUN))
        threads = [threading.Thread(target=click) for _ in range(8)]
        for one in threads:
            one.start()
        for one in threads:
            one.join(30)
        refusals = [one for one in got if isinstance(one, port.Refusal)]
        self.assertEqual((len(got), refusals), (8, [port.Refusal("going")] * 7))
        self.work.hold.set()
        self.assertTrue(until(self.jobs))
        self.quiet(RUN, 1, ["resume"])

    def test_neg_another_paired_window_and_the_phone_have_no_button_and_are_refused(self):
        own = {}
        self.cut_boot(RUN, own=own)
        registry = self.host._registry
        other = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW)
        for device in (other.device.id, None):
            self.assertNotIn("go", self.row(RUN, self.host._service.view(device)))
        self.assertEqual(self.row(RUN, self.host._service.view(own["local"]))["go"], CUT_ASK)
        want = (200, port.Refusal("local_only"))
        for peer in (net_server.LOOPBACK, TAIL):
            self.assertEqual(self.ask(other.key, peer, "work_go", job_id=RUN), want)
            with mock.patch.object(net_server, "REMOTE_COMMANDS", net_server.REMOTE_COMMANDS | net_server._OWN_COMMANDS):
                self.assertEqual(self.ask(other.key, peer, "work_go", job_id=RUN), want)
        self.assertEqual(tuple(self.starts.card_rows()), ())
        self.quiet(RUN, 0, [])

    def test_neg_a_finished_or_stopped_run_has_no_button(self):
        run, card = self.stuck()
        self.tap(card, "reject")
        self.hears(f"“{TITLE}” durduruldu.")
        self.assertEqual(self.row(run), {})
        self.refused(run, "not_offered")
        self.quiet(run, 1, ["stop"])
        self.host.stop(5.0)
        self.cut_boot(RUNS[1])  # the ledger names only the cut one
        self.assertEqual(self.row(RUN), {})
        self.refused(RUN, "not_offered")
        self.click(RUNS[1])
        self.assertTrue(until(lambda: self.jobs(RUNS[1])))
        report(self.jobs(RUNS[1])[0]).write_text(json.dumps({"end": "done", "runs": [RUNS[1]]}), encoding="utf-8")
        self.work.children[-1].close()
        self.assertTrue(until(lambda: not self.host._starts._runs.lives(RUNS[1])))
        self.assertEqual(self.row(RUNS[1]), {})
        self.refused(RUNS[1], "not_offered")

    def test_neg_a_run_that_cannot_go_on_says_why_once_and_has_no_button(self):
        for run, told, words in (
                (RUNS[0], {"end": "failed", "reason": "it is stuck for the second time"}, "İkinci kez takıldı, iş durdu"),
                (RUNS[1], {"end": "unknown_run"}, ""), (RUNS[2], {"end": "failed", "reason": "x"}, "")):
            with self.subTest(told=told):
                self.cut_boot(run)
                self.work.told["resume"] = told
                self.click(run)
                self.assertTrue(until(lambda: self.modes() == ["resume"]))
                self.assertTrue(until(lambda: "go" not in self.row(run) and "Kaldığı yerden" not in self.row(run)["title"]),
                                self.row(run))
                self.assertIn(words, self.row(run)["title"])
                self.assertNotIn("beklenmeyen", self.row(run)["title"])
                self.refused(run, "going")
                self.quiet(run, 0, ["resume"])
                self.host.stop(5.0)
                self.temp = self.temp / "next"
                self.temp.mkdir()

    def test_neg_a_child_that_cannot_be_started_leaves_no_second_way(self):
        self.cut_boot(RUN)
        self.patch(self.starts._runs, "resume_trial", side_effect=OSError("x"))
        self.click(RUN)
        self.noted(RUN, job_sources.LIVE_OTHER.rstrip("."))
        self.assertNotIn("go", self.row(RUN))
        self.refused(RUN, "going")

    def test_a_busy_ledger_leaves_the_button(self):
        self.cut_boot(RUN)
        self.work.told["resume"] = {"end": "busy"}
        before = self.row(RUN)["title"]
        self.click(RUN)  # the button is there again with the sentence of the refusal, never before it
        self.assertTrue(until(lambda: self.row(RUN).get("go") and self.row(RUN)["title"] != before), self.row(RUN))
        self.assertEqual(self.modes(), ["resume"])
        del self.work.told["resume"]
        self.click(RUN)
        self.assertTrue(until(self.jobs), self.texts())

    def test_neg_a_cut_run_without_its_brief_has_no_button(self):
        self.cut_boot(RUN, briefs=False)
        self.noted(RUN, "Planın bilgileri okunamadı; işi Kalanlar'a başka sözlerle yeniden ekle")
        self.assertNotIn("go", self.row(RUN))
        self.refused(RUN, "going")
        self.quiet(RUN, 0, [])

    def test_a_cut_run_taken_off_the_list_stays_where_it_is(self):
        self.cut_boot(RUN)
        self.assertNotIsInstance(self.press("stop_job", job_id=RUN), port.Refusal)
        self.hears("listeden çıkarıldı; kaldığı yerde duruyor")
        self.assertEqual(self.row(RUN), {})
        self.refused(RUN, "not_offered")
        self.quiet(RUN, 0, [])

    def test_a_list_that_cannot_be_read_is_said(self):
        with mock.patch.object(job_sources.WorkRuns, "cut_runs", return_value=job_sources.Refused("cut_failed")):
            self.cut_boot()
            self.hears("Yarım kalan işler listelenemedi")


class StuckTest(ResumeCase):
    """PART 2: a stuck project step asks him."""

    def test_again_in_the_built_service_gives_one_more_round(self):
        run, card = self.stuck()
        self.assertTrue(any("bir daha dene" in text and "durdur" in text for text in self.texts()), self.texts()[-2:])
        self.quiet(run, 1, [])
        self.tap(card, "approve")
        self.hears(f"“{TITLE}” bir kez daha deneniyor.")
        self.assertTrue(until(lambda: len(self.jobs(run)) == 2), self.texts())
        self.assertEqual(self.cards(), ())
        self.quiet(run, 2, ["again"])

    def test_a_typed_sentence_goes_with_the_round(self):
        run, _card = self.stuck()
        with mock.patch.object(job_sources.work_inbox, "append", wraps=job_sources.work_inbox.append) as kept:
            self.press("send_text", text="Bir daha dene: önce tarih alanını düzelt")
            self.assertTrue(until(lambda: len(self.jobs(run)) == 2), self.texts())
        (_root, whose, _ident, text), _more = kept.call_args
        self.assertEqual((kept.call_count, whose, text), (1, run, "önce tarih alanını düzelt"))
        self.quiet(run, 2, ["again"])

    def test_stop_ends_the_run(self):
        for typed in (False, True):
            with self.subTest(typed=typed):
                run, card = self.stuck()
                if typed:
                    self.press("send_text", text="durdur")
                else:
                    self.tap(card, "reject")
                self.hears(f"“{TITLE}” durduruldu.")
                self.assertEqual(self.cards(), ())
                self.quiet(run, 1, ["stop"])
                self.host.stop(5.0)

    def test_neg_a_second_again_is_refused(self):
        run, card = self.stuck()
        self.tap(card, "approve")
        self.assertTrue(until(lambda: len(self.jobs(run)) == 2))
        self.end(runs=[run], reason="live: stuck_twice", stuck=STUCK)  # the child ended the run, and says both
        self.assertTrue(until(lambda: not self.starts._runs.lives(run)))
        self.hears(SECOND)
        self.work.told["again"] = {"end": "failed", "reason": "it was tried again already"}  # the ledger's rule
        facts = self.starts._facts[run]
        got = self.starts._runs.again_paused(run, facts["plan_hash"], facts["size"], datetime.fromtimestamp(START_NOW, timezone.utc))
        self.assertEqual(got, job_sources.Refused("it was tried again already"))
        self.tap(card, "approve")
        self.assertEqual(self.cards(), ())
        self.quiet(run, 2, ["again", "again"])  # the second one is the call of this test, not of the card

    def test_neg_a_run_stuck_twice_opens_no_card_and_says_so(self):
        """CLREV F1: the report of the real child holds the reason and the step."""
        run, card = self.stuck()
        self.tap(card, "approve")
        self.assertTrue(until(lambda: len(self.jobs(run)) == 2))
        self.end(runs=[run], reason="live: stuck_twice", stuck=STUCK)
        self.hears(SECOND)
        self.assertEqual((self.cards(), self.starts._stuck, self.starts._halted), ((), {}, {}))
        self.assertEqual(sum(SECOND in text for text in self.texts()), 1)
        self.tap(card, "approve")
        self.assertIsNone(self.starts.answer_stuck("bir daha dene", lambda _text: True))
        self.quiet(run, 2, ["again"])

    def test_every_other_end_at_a_stuck_step_may_ask(self):
        """The run is paused there: what stopped this child does not end it."""
        for why in ("live: paused", "live: time_used", "live: sessions_used", "live: brief_changed", "live: no_reviewer"):
            with self.subTest(why):
                run, card = self.stuck()
                self.tap(card, "approve")
                self.assertTrue(until(lambda: len(self.jobs(run)) == 2))
                self.end(runs=[run], reason=why, stuck=STUCK)
                self.question(known=(card,))
                self.host.stop(5.0)

    def test_neg_stuck_a_second_time_has_no_question_and_says_so(self):
        run, card = self.stuck()
        self.work.told["again"] = {"end": "failed", "reason": "it is stuck for the second time"}
        self.tap(card, "approve")
        self.hears("İkinci kez takıldı, iş durdu")
        self.assertEqual(self.cards(), ())
        self.quiet(run, 1, ["again"])

    def test_neg_an_answer_for_a_closed_card_does_nothing(self):
        run, card = self.stuck()
        self.tap(card, "reject")
        self.hears("durduruldu")
        for choice in ("approve", "reject"):
            self.tap(card, choice)
        self.press("send_text", text="bir daha dene")
        self.quiet(run, 1, ["stop"])

    def test_neg_two_answers_at_once_count_once(self):
        run, card = self.stuck()
        self.work.hold = threading.Event()
        self.addCleanup(self.work.hold.set)
        self.tap(card, "approve")
        self.assertTrue(until(lambda: self.modes() == ["again"]))
        self.tap(card, "reject")
        self.tap(card, "approve")
        self.work.hold.set()
        self.assertTrue(until(lambda: len(self.jobs(run)) == 2))
        self.quiet(run, 2, ["again"])

    def test_neg_another_window_and_the_phone_cannot_answer(self):
        own = {}
        run, card = self.stuck(own=own)
        registry = self.host._registry
        other = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW)
        self.assertNotIn(card, self.host._service.view(other.device.id).open_cards)
        self.assertIn(card, self.host._service.view(own["local"]).open_cards)
        _status, got = self.ask(other.key, TAIL, "card_tap", card_id=card, choice="approve")
        self.assertIsInstance(got, port.Refusal)
        self.assertEqual(tuple(self.starts.card_rows()), ())
        press = {"origin": "phone", "card_id": card, "choice": "approve"}
        self.assertIsNone(self.starts.phone_tap(press, lambda _card: TITLE, lambda: True))
        self.assertEqual(self.cards(), (card,))
        self.quiet(run, 1, [])

    def test_a_refusal_that_can_pass_asks_again(self):
        run, card = self.stuck()
        for choice, mode in (("reject", "stop"), ("approve", "again")):
            self.work.told[mode] = {"end": "busy"}
            self.tap(card, choice)
            card = self.question(known=(card,))
        self.assertNotIn("beklenmeyen", " ".join(self.texts()))
        self.quiet(run, 1, ["stop", "again"])

    def test_neg_a_raise_is_not_asked_again(self):
        run, card = self.stuck()
        self.patch(self.starts._runs, "again_paused", side_effect=OSError("x"))
        self.tap(card, "approve")
        self.hears(job_sources.LIVE_OTHER.rstrip("."))
        self.assertEqual(self.cards(), ())
        self.quiet(run, 1, [])

    def test_a_cut_run_that_waits_at_a_stuck_step_opens_its_question(self):
        self.cut_boot(RUN)
        self.work.told["resume"] = {"end": "failed", "reason": "it waits at a stuck slice"}
        self.click(RUN)
        card = self.question()
        self.assertNotIn("go", self.row(RUN))
        self.tap(card, "approve")
        self.assertTrue(until(self.jobs), self.texts())
        self.quiet(RUN, 1, ["resume", "again"])

    def test_two_stuck_runs_are_not_answered_by_one_word(self):
        self.cut_boot(*RUNS[:2])
        self.work.told["resume"] = {"end": "failed", "reason": "it waits at a stuck slice"}
        self.click(RUNS[0])
        first = self.question()
        self.click(RUNS[1])
        self.question(known=(first,))
        self.press("send_text", text="durdur")
        self.assertEqual(len(self.cards()), 2)
        self.assertEqual(self.modes(), ["resume", "resume"])

    def test_neg_durdur_is_about_the_running_job_while_one_runs(self):
        self.cut_boot(*RUNS[:2])
        self.work.told["resume"] = {"end": "failed", "reason": "it waits at a stuck slice"}
        self.click(RUNS[0])
        card = self.question()
        self.work.told.clear()
        self.click(RUNS[1])
        self.assertTrue(until(lambda: self.jobs(RUNS[1])), self.texts())
        self.assertTrue(until(lambda: self.view().jobs["running"]), self.texts())
        self.press("send_text", text="durdur")
        self.hears("Çalışan işi durdurayım mı?")
        self.assertEqual((self.cards(), self.modes()), ((card,), ["resume", "resume"]))


class TakenFolderTest(ResumeCase):
    """PART 3: an approved plan whose project folder is there already."""

    def test_neg_a_plan_for_an_existing_folder_has_no_button_and_says_why(self):
        self.boot(work=Children())
        run = self.offered()
        folder = self.root / "tarif-defteri"
        folder.mkdir()
        self.starts._refresh()
        self.noted(run, "Bu adda bir klasör zaten var; yeni bir klasör seçip işi yeniden ekle")
        self.assertNotIn("go", self.row(run))
        self.refused(run, "not_offered")
        self.nothing_runs()
        folder.rmdir()
        self.starts._refresh()
        self.assertTrue(until(lambda: self.row(run).get("go")), self.row(run))
        folder.write_text("x", encoding="utf-8")  # a file of that name takes the place too
        self.starts._refresh()
        self.assertTrue(until(lambda: "go" not in self.row(run)), self.row(run))

    def test_every_answer_of_the_two_methods_has_its_own_turkish_text(self):
        for word in ("not_paused", "stop_failed", "lease_held", "once", "stuck_twice", "ledger_refused", "unknown_run",
                     "resume_failed", "cut_failed", "no_reviewer", *job_sources.PAUSED_WHY):
            self.assertNotIn("beklenmeyen", service_host._row_why(word), word)


class GuardTest(ResumeCase):
    """VZGUARD1: one test per guard line of VZPACK1 that could be removed without a red test."""

    AT = datetime.fromtimestamp(START_NOW, timezone.utc)
    DENY = (1, [re.compile("zzqqxx")], [])  # made up, so that the real list of the screen is never read

    def waits_at_a_stuck_step(self, *runs):
        """Cut runs whose resume child says that they stand at a stuck step: their questions, in this order."""
        self.cut_boot(*runs)
        self.work.told["resume"] = {"end": "failed", "reason": "it waits at a stuck slice"}
        known = []
        for run in runs:
            self.click(run)
            known.append(self.question(known=known))
        return known

    def holding(self, secret):
        """The files under the temporary root that hold this text."""
        found = []
        for path in self.temp.rglob("*"):
            try:
                if path.is_file() and secret.encode("utf-8") in path.read_bytes():
                    found.append(path.name)
            except FileNotFoundError:  # the service replaced it meanwhile
                continue
        return found

    def test_neg_a_secret_in_the_typed_sentence_goes_nowhere(self):
        asked = []  # what the brain's child was started with: a real port, its runner a fake
        brain = BrainPort(lambda *a: (asked.append(a), (1, b"", "", False))[1], lambda *_: ("brain",), object(), {},
                          lambda: 0.0, 30.0, 1000)
        brain._deny = self.DENY
        run, card = self.stuck(brain=lambda: brain)
        kept = self.patch(job_sources.work_inbox, "append", wraps=job_sources.work_inbox.append)
        for name, secret in (("key", "sk-" + "ant-" + "x1" * 10), ("password", "pass" + "word" + "=" + "q7" * 20)):
            with self.subTest(name):
                before = self.texts().count(local_service.DORA_NOTE)
                self.press("send_text", text=f"bir daha dene: önce şunu kullan {secret}")
                self.assertTrue(until(lambda: self.texts().count(local_service.DORA_NOTE) == before + 1),
                                [text[:80] for text in self.texts()[-3:]])
                self.assertEqual((self.cards(), self.starts._said_more, kept.call_count), ((card,), {}, 0))
                self.quiet(run, 1, [])
                self.assertFalse([call for call in self.work.calls if secret in " ".join(map(str, call))])
                self.assertFalse(any(secret in text for text in self.texts()), name)
                self.assertEqual((self.holding(secret), asked), ([], []))
        self.press("send_text", text="bir daha dene: önce tarih alanını düzelt")  # a clean one still goes
        self.assertTrue(until(lambda: self.modes() == ["again"]), self.texts()[-2:])

    def test_neg_a_typed_answer_is_not_taken_during_a_talk(self):
        _run, card = self.stuck()
        with mock.patch.object(self.starts, "_talk", service_host._Talk()):
            self.assertIsNone(self.starts.answer_stuck("durdur", lambda _text: True))
        self.assertEqual((self.cards(), self.starts._tapping, self.modes()), ((card,), set(), []))

    def test_neg_a_typed_answer_needs_exactly_one_stuck_card(self):
        cards = self.waits_at_a_stuck_step(*RUNS[:2])
        for words in ("durdur", "bir daha dene"):
            self.assertIsNone(self.starts.answer_stuck(words, lambda _text: True), words)
        self.assertEqual((set(self.cards()), self.starts._tapping), (set(cards), set()))
        self.assertEqual(self.modes(), ["resume", "resume"])
        self.host.stop(5.0)
        self.cut_boot()
        self.assertIsNone(self.starts.answer_stuck("durdur", lambda _text: True))

    def test_neg_an_answer_whose_card_another_answer_took_is_not_taken(self):
        _run, card = self.stuck()
        real = self.starts._reserve

        def late(card_id, choice):
            self.assertIs(type(real(card_id, "reject")), int)  # a tap came between the look and the claim
            return real(card_id, choice)
        self.patch(self.starts, "_reserve", side_effect=late)
        self.assertEqual(self.starts.answer_stuck("bir daha dene: önce tarih", lambda _text: True), "wait")
        self.assertEqual((self.starts._tapping, self.starts._said_more, self.modes()), ({card}, {}, []))

    def test_neg_two_answers_to_one_stuck_card_start_one_round(self):
        """F17, F12: the tap of a window, then the row, the other button and the keyboard, while its child still works."""
        run, card = self.stuck()
        self.work.hold = threading.Event()
        self.addCleanup(self.work.hold.set)
        real, seen = self.starts._stuck_answer, []

        def between(*a):  # the card is closed and its answer has not begun
            with self.starts._lock:
                seen.append((card in self.starts._stuck, run in self.starts._answering, run in self.starts._halted))
            seen.append(self.starts.start(run[5:21], "iş"))
            seen.extend(self.starts.answer_stuck(words, lambda _text: True) for words in ("durdur", "bir daha dene"))
            return real(*a)
        self.patch(self.starts, "_stuck_answer", side_effect=between)
        self.tap(card, "approve")
        self.assertTrue(until(lambda: self.modes() == ["again"]))
        self.assertEqual(seen, [(False, True, False), job_sources.Refused("busy"), "wait", "wait"])
        self.tap(card, "reject")
        for words in ("durdur", "bir daha dene: önce tarih"):
            self.assertEqual(self.starts.answer_stuck(words, lambda _text: True), "wait")
        self.assertEqual(self.starts.start(run[5:21], "iş"), job_sources.Refused("busy"))
        self.starts._stuck_again(run[5:21], run)  # a press from before the answer, whose thread comes only now
        self.assertEqual(self.cards(), ())
        self.work.hold.set()
        self.assertTrue(until(lambda: len(self.jobs(run)) == 2))
        self.assertTrue(until(lambda: not self.starts._answering))
        self.assertEqual((self.cards(), self.starts._halted), ((), {}))  # it went on: it stands nowhere
        self.quiet(run, 2, ["again"])

    def test_neg_another_card_is_not_answered_by_a_word_while_one_is_at_work(self):
        one, _two = self.waits_at_a_stuck_step(*RUNS[:2])
        self.work.told["again"] = {"end": "done", "runs": [RUNS[0]]}
        self.work.hold = threading.Event()
        self.addCleanup(self.work.hold.set)
        self.tap(one, "approve")
        self.assertTrue(until(lambda: self.modes()[-1] == "again"))
        self.assertEqual(self.starts.answer_stuck("durdur", lambda _text: True), "wait")
        self.assertEqual(self.modes(), ["resume", "resume", "again"])
        self.work.hold.set()

    def test_neg_a_round_that_can_be_tried_again_leaves_the_run_at_its_step(self):
        run, card = self.stuck()
        self.work.told["again"] = {"end": "busy", "runs": []}
        ask, stood = self.starts._ask_stuck, []
        self.patch(self.starts, "_ask_stuck", side_effect=lambda *a: (stood.append(run in self.starts._halted), ask(*a)))
        self.tap(card, "approve")
        self.question(known=(card,))
        self.assertEqual(stood, [True])  # also before its new card is made: a press in between makes no new plan
        self.assertEqual((set(self.starts._halted), self.starts._answering), ({run}, {}))

    def test_neg_a_large_plan_shows_the_fixed_word(self):
        """F14: for a large plan the child does not say that the brief is the approved one."""
        for size, title in (("large", "İş"), ("small", NAME)):
            with self.subTest(size), mock.patch.object(Children, "SIZE", size):
                self.cut_boot(RUN)
                self.assertEqual(self.starts._titles[RUN], title)
                self.host.stop(5.0)

    def test_neg_an_answer_whose_thread_cannot_start_gives_the_card_back(self):
        _run, card = self.stuck()
        with mock.patch.object(self.starts, "_spawn", return_value=job_sources.Refused("not_available")):
            self.assertIsNone(self.starts.answer_stuck("bir daha dene: önce tarih", lambda _text: True))
        self.assertEqual((self.starts._tapping, self.starts._said_more, self.cards()), (set(), {}, (card,)))

    def test_neg_another_sentence_is_no_answer_to_a_stuck_card(self):
        _run, card = self.stuck()
        for words in ("merhaba", "bir daha", "durdur: şimdi"):
            self.assertIsNone(self.starts.answer_stuck(words, lambda _text: True), words)
        self.assertEqual((self.cards(), self.starts._tapping, self.modes()), ((card,), set(), []))

    def test_neg_a_plan_whose_brief_names_no_folder_has_no_button_and_says_why(self):
        self.boot(work=Children())
        self.patch(job_sources, "brief_folder", return_value=None)
        run = self.approve()
        self.noted(run, "Planın bilgileri okunamadı; işi Kalanlar'a başka sözlerle yeniden ekle")
        self.assertNotIn("go", self.row(run))
        self.refused(run, "not_offered")
        self.nothing_runs()

    def test_neg_a_cut_run_that_waits_or_began_is_not_listed_twice(self):
        self.cut_boot(RUN)
        listed = self.starts._runs.cut_runs()
        self.assertEqual([one["run"] for one in listed], [RUN])
        self.work.told["resume"] = {"end": "busy"}
        before = self.row(RUN)["title"]
        self.click(RUN)
        self.assertTrue(until(lambda: self.row(RUN).get("go") and self.row(RUN)["title"] != before), self.row(RUN))
        row = self.row(RUN)
        self.starts._cuts_read()
        self.assertEqual(self.row(RUN), row)  # its sentence stays
        self.work.told.clear()
        self.click(RUN)
        self.assertTrue(until(self.jobs), self.texts())
        self.assertTrue(until(lambda: not self.row(RUN)))
        with mock.patch.object(self.starts._runs, "cut_runs", return_value=listed):  # the child read it before the click
            self.starts._cuts_read()
        self.assertEqual((self.row(RUN), self.starts._waits), ({}, {}))  # a job now, and no row that waits behind it

    def test_neg_a_stuck_run_is_asked_once_and_not_by_a_closed_service(self):
        run, card = self.stuck()
        made = self.patch(self.starts._flow, "create", wraps=self.starts._flow.create)
        self.starts._ask_stuck(run)
        self.assertEqual((made.call_count, self.cards()), (0, (card,)))
        self.host.stop(5.0)
        self.cut_boot(RUN)
        made = self.patch(self.starts._flow, "create", wraps=self.starts._flow.create)
        with mock.patch.object(self.starts, "_closed", True):
            self.starts._ask_stuck(RUN)
        self.assertEqual((made.call_count, self.starts._halted, self.cards()), (0, {}, ()))

    def test_neg_a_question_that_cannot_be_opened_is_said(self):
        self.cut_boot(RUN)
        self.patch(self.starts._flow, "create", return_value=mock.Mock(verdict="refused", reason="io"))
        self.starts._ask_stuck(RUN)
        self.hears("takıldı ama sorusu açılamadı")

    def test_the_reason_stays_on_the_row_only_while_it_waits(self):
        second = {"end": "failed", "reason": "it is stuck for the second time"}
        run, _card = self.stuck()
        self.work.told["again"] = second
        self.starts._stuck_answer(run, True, None)  # on this thread: it is over when it comes back
        self.assertEqual(self.modes(), ["again"])
        self.assertNotIn(run, self.starts._clicked)
        self.host.stop(5.0)
        self.waits_at_a_stuck_step(RUN)
        self.work.told["again"] = second
        self.starts._stuck_answer(RUN, True, None)
        self.assertIn("İkinci kez takıldı, iş durdu", self.row(RUN)["title"])

    def test_neg_a_stop_child_that_cannot_start_is_a_typed_refusal(self):
        run, _card = self.stuck()
        self.work.told["stop"] = OSError("x")
        self.assertEqual(self.starts._runs.stop_paused(run), job_sources.Refused("spawn_failed"))
        self.assertIsNone(self.starts._runs._resuming)

    def test_neg_a_service_that_closes_before_the_lock_gives_no_round(self):
        run, _card = self.stuck()
        runs, facts = self.starts._runs, self.starts._facts[run]
        kept = self.patch(job_sources.work_inbox, "append", wraps=job_sources.work_inbox.append)
        looked = self.patch(job_sources, "reviewer_present", return_value=True)
        mark = self.mark()
        with mock.patch.object(runs, "_closed", True):
            got = runs.again_paused(run, facts["plan_hash"], facts["size"], self.AT, "önce tarih")
        self.assertEqual(got, job_sources.Refused("closed"))
        self.assertEqual((kept.call_count, looked.call_count, self.mark() == mark), (0, 0, True))
        self.quiet(run, 1, [])

    def test_durdur_says_one_thing(self):
        ask = "Hangi işi durdurayım?"
        run, _card = self.stuck()
        self.press("send_text", text="durdur")
        self.hears("Yanıtın alındı.")
        self.hears(f"“{TITLE}” durduruldu.")
        self.assertFalse(any(ask in text for text in self.texts()), self.texts()[-3:])
        self.press("send_text", text="durdur")  # no stuck card any more and no job
        self.hears(ask)
        self.quiet(run, 1, ["stop"])

    def test_neg_durdur_leaves_the_stuck_card_while_a_job_runs_that_cannot_be_stopped(self):
        self.cut_boot(*RUNS[:2])
        self.work.told["resume"] = {"end": "failed", "reason": "it waits at a stuck slice"}
        self.click(RUNS[0])
        card = self.question()
        self.work.told.clear()
        self.click(RUNS[1])
        self.assertTrue(until(lambda: self.view().jobs["running"]), self.texts())
        real = local_service.LocalService._voice_jobs

        def held(service):
            pane = real(service)
            return dict(pane, running=[dict(one, stoppable=False) for one in pane["running"]])

        with mock.patch.object(local_service.LocalService, "_voice_jobs", held):
            self.press("send_text", text="durdur")
            self.hears("Hangi işi durdurayım?")
        self.assertEqual((self.cards(), self.modes()), ((card,), ["resume", "resume"]))

    def test_a_bare_answer_is_taken_whatever_the_secret_screen_says(self):
        """The screen is for a sentence of his own; the two fixed words hold none."""
        for words, asked in (("durdur", "stop"), ("bir daha dene", "again")):
            with self.subTest(words):
                run, _card = self.stuck()
                screen = mock.Mock(return_value=False)
                self.assertEqual(self.starts.answer_stuck(words, screen), "taken")
                screen.assert_not_called()
                self.assertTrue(until(lambda: self.modes() == [asked]), self.texts()[-3:])
                self.host.stop(5.0)
                self.temp = self.temp / "next"
                self.temp.mkdir()

    def test_neg_durdur_during_another_question_leaves_the_stuck_card(self):
        run, card = self.stuck()
        self.press("send_text", text="devam et")
        self.hears("Konveyöre devam edeyim mi?")
        self.press("send_text", text="durdur")
        self.hears("Hangi işi durdurayım?")
        self.assertEqual(self.cards(), (card,))
        self.quiet(run, 1, [])

    def test_neg_another_word_that_asks_back_is_not_offered_to_the_stuck_card(self):
        run, card = self.stuck()
        offered = self.patch(self.starts, "answer_stuck", wraps=self.starts.answer_stuck)
        self.press("send_text", text="yeni konu")
        self.hears("Yeni konunun adı ne olsun?")
        offered.assert_not_called()
        self.assertEqual(self.cards(), (card,))
        self.quiet(run, 1, [])

    def test_neg_a_cut_run_whose_brief_was_changed_says_a_general_sentence(self):
        """LIVEBIND1: the child's word is new; this host has no sentence for it yet, and that is no error."""
        self.cut_boot(RUN)
        self.work.told["resume"] = {"end": "failed", "reason": "brief_changed"}
        self.click(RUN)
        self.assertTrue(until(lambda: "sürdürülemedi" in self.row(RUN)["title"]), self.row(RUN))
        self.assertIn("İş kaldığı yerden sürdürülemedi", self.row(RUN)["title"])
        self.assertNotIn("go", self.row(RUN))
        self.quiet(RUN, 0, ["resume"])

    def test_the_new_words_of_a_used_up_plan_show_the_general_sentence(self):
        for word in ("brief_changed", "sessions_used_up", "time_used_up"):
            with self.subTest(word):
                self.boot(work=Children())
                self.click(self.offered())
                self.assertTrue(until(self.runs))
                self.end(runs=[], reason=f"live: {word}")
                self.assertTrue(until(lambda: any(row.get("title", "").endswith(job_sources.LIVE_OTHER)
                                                  for row in self.view().jobs["done"])), self.view().jobs["done"])
                self.host.stop(5.0)
                self.temp = self.temp / "next"
                self.temp.mkdir()


if __name__ == "__main__":
    unittest.main()
