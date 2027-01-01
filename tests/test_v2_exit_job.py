"""VYJOBE2E1: one whole job on the service of service_host.build, from his words to the delivery folder.

The window is this PC's own one (a FaceView over a RemoteService on loopback, with the key that the service paired for it),
the dialog, the contract, the planner, the approval, the run, the checks and the delivery are the product's code. The child of
the work module is a real process. Given are only the model answers of the dialog and of the plan, and the two provider programs
(tests.test_live_chain has them). Every folder is under the test's own temp folder.
"""
import contextlib
import json
import sqlite3
import sys
import unittest
from pathlib import Path

from jarvis import job_sources, owned_process, work_deliver, work_intake
from jarvis.face import port
from jarvis.memory import SQLiteMemoryStore
from tests import test_face_service_host as tsh
from tests import test_live_chain as chain
from tests import test_own_window as own_window
from tests import test_start_chain as real
from tests.test_work_planner import FakePlanner
from tests.test_work_proc import write_usage

CODE = ("def say(metin):\n    sayilar = {}\n    for kelime in metin.split():\n"
        "        sayilar[kelime] = sayilar.get(kelime, 0) + 1\n    return sayilar\n")
TEST = ("import unittest\nfrom kelime_say import say\n\n\nclass T(unittest.TestCase):\n    def test_say(self):\n"
        "        self.assertEqual({\"bir\": 2, \"iki\": 1}, say(\"bir iki bir\"))\n")
TARGETS = ("kelime_say.py", "tests/test_kelime_say.py")
BY_HAND = "sözlük okunaklı görünür"


class Kids(own_window.Kids):
    """The walk's children, with a plan that the fake writer can carry out; the work module's child is the real one."""

    def __init__(self, test, target):
        super().__init__(target)
        self.test, self.by_hand = test, False

    def propose(self, kind, context):
        got = super().propose(kind, context)
        if self.by_hand and type(got) is dict and "acceptance_examples" in got:
            got["acceptance_examples"].append({"text": BY_HAND, "check": "aç ve bak", "manual": True})
        return got

    def plan(self):
        return {"goal": "kelime saymak", "project_root": self.target,
                "slices": [{"slice_id": "s1", "goal": "say() ve testi", "targets": list(TARGETS), "check_ids": ["contract-1"]}],
                "targets": list(TARGETS), "connector_classes": [], "operation_classes": [],
                "checks": [{"check_id": "contract-1", "argv": ["python", "-m", "unittest", "tests.test_kelime_say"],
                            "timeout_seconds": 60, "output_cap_bytes": 4096, "fixture_hashes": []}],
                "budgets": {"worker_sessions": 3, "revisions_per_slice": 2, "failed_slices": 1, "wall_clock_seconds": 7200,
                            "model_calls": 9},
                "child_count": 1, "expires_at": tsh.START_NOW + 7 * 86_400, "new_dependencies": []}

    def __call__(self, argv):
        code, rest = argv[3], argv[4:]
        if code == job_sources.WORK_CODE:
            return self.test.work(argv)
        if code in (job_sources.GO_CODE, job_sources.DIALOG_CODE):
            return super().__call__(argv)
        work_intake.main(rest, plan_model=FakePlanner(json.dumps(self.plan())), clock=lambda: real.NOW)
        return tsh.OwnedChild()


class Work(real.RealRun):
    """The real child, started by the product's own launcher: a writer that still works ends with the child that is cut."""

    def __call__(self, argv, *_a, **_k):
        assert argv[:4] == [sys.executable, "-I", "-c", job_sources.WORK_CODE], argv[:4]
        proc = owned_process.launch_owned(
            [*argv[:3], self.AHEAD, str(self.temp), str(tsh.START_NOW), job_sources._TRUSTED_ROOT, *argv[4:]])
        self.calls.append(argv)
        self.procs.append(proc)
        return proc


class JobCase(own_window.WindowCase):
    """The harness; it holds no test."""

    def setUp(self):
        super().setUp()
        self.patch(job_sources, "reviewer_present", return_value=True)  # a PC without codex runs these tests too
        self.out, self.fakes = self.temp / "outputs", self.temp / "fakes"
        self.delivered = Path(self.folders["live_delivery_root"])
        for name in ("outputs", "jarvis", "scratch", "fakes"):
            (self.temp / name).mkdir()
        (self.fakes / "claude.py").write_text(chain.FAKE_CLAUDE, encoding="utf-8")
        (self.fakes / "codex.py").write_text(chain.FAKE_CODEX, encoding="utf-8")
        self.scenario(hang=False)
        self.usage = write_usage(self.temp, tsh.START_NOW)
        status = json.loads(self.usage[0].read_text(encoding="utf-8"))  # the quota week began on Thursday 22:00, 13 hours ago
        status["pace"]["window_start"] = "2027-01-14T19:00:00+00:00"
        self.usage[0].write_text(json.dumps(status), encoding="utf-8")
        self.target = self.temp / "projeler" / "kelime-sayaci"
        self.kids, self.work = Kids(self, str(self.target)), Work(self.temp)
        self.addCleanup(self.end_children)

    def scenario(self, hang):
        (self.fakes / "scenario.json").write_text(json.dumps(
            {"files": dict(zip(TARGETS, (CODE, TEST))), "review": chain.PASS, "hang": hang}), encoding="utf-8")

    def end_children(self):
        for proc in self.work.procs:
            proc.close()

    def parts(self, intake, work):
        """LiveCase's, and the usage files as service_host's own runner is given them."""
        got = own_window.WindowCase.parts(intake, work)
        made = got["work"]
        return {**got, "work": lambda *a, **kw: made(*a, **{**kw, "usage": self.usage})}

    def serve(self, **more):
        """The service, built; its root is kept for the next start. The window is this PC's own over loopback."""
        self.boot(**{"intake": self.kids, "work": self.work, "names": (), "store": lambda: self.store, "output_folder": self.out,
                     **more})
        if "root" not in more:
            SQLiteMemoryStore(self.root / "data" / "jarvis.db")  # the temp root's own
        self.own = self.connect(self.remote(self.keep["key"]))
        return self.own

    def pump(self, window, check, seconds=120.0):  # real processes on a busy machine; used up only when a test fails
        return super().pump(window, check, seconds)

    def restart(self):
        """The service ends and is built again on the same folders; a new own window comes to it."""
        self.quiet()  # the old window asks nothing any more
        self.host.stop(5.0)
        return self.serve(root=self.root)

    def writers(self):
        """How often the writer program was started, as it wrote it down itself."""
        return len(self.log("claude.log"))

    def results(self):
        return sorted(p.name for p in self.delivered.iterdir())

    def log(self, name):
        path = self.fakes / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def nothing_made(self):
        """No worker was started and no result is anywhere."""
        self.assertEqual((self.writers(), self.log("codex.log")), (0, []))
        self.assertEqual((self.results(), list(self.out.iterdir()), self.target.exists()), ([], [], False))

    def approved(self):
        """From his words to the waiting row, all in the own window."""
        window = self.serve()
        self.assertEqual(type(window._service).__name__, "RemoteService")
        question = self.to_the_real_button(window)
        self.assertIn("3 oturum, parça başına en çok 2 düzeltme", question)  # the budget of the plan he approved
        return window

    def click(self, window):
        """"Gerçekten çalıştır"; what the service said to it."""
        window.last_refusal = None
        self.assertEqual(self.runs(), [])  # nothing runs before it
        window.goJob(self.run_id)
        self.need(window, lambda: self.runs() or window.last_refusal, "the click is answered")
        return window.last_refusal

    def accept_card(self, window):
        """The open card that holds his example."""
        return next((r.card_id for r in window._vm.rows if r.card_id in window._vm.open_cards and BY_HAND in r.text), None)

    def to_the_result(self):
        """Run with the click; the checks are green and the run waits for his word on what only he can judge."""
        self.kids.by_hand = self.folders["trial_passed"] = True  # a check by hand makes it a job of the large size
        window = self.approved()
        self.assertIsNone(self.click(window))
        card = self.need(window, lambda: self.accept_card(window), "the accept card")
        self.checks_passed()
        return window, card

    def checks_passed(self):
        """The ledger holds one round, and every gate of it is green: the checks, the review and the delivery."""
        with contextlib.closing(sqlite3.connect(self.root / "data" / "jarvis.db")) as db:
            rows = [json.loads(text) for text, in db.execute(
                "SELECT payload_json FROM work_event WHERE run_id = ? ORDER BY rowid", (self.run_id,))]
        self.assertEqual([(row["gate"], row["passed"]) for row in rows if "passed" in row],
                         [(gate, True) for gate in ("scope", "checks", "regression", "review", "apply")])

    def again(self, window):
        """One more "Gerçekten çalıştır" for a job that is under way or done: the service says no and starts nothing."""
        calls = len(self.runs())
        got = window._service.submit({"name": "work_go", "job_id": self.run_id})
        self.assertEqual(got, port.Refusal("not_offered"))
        self.settle(window)
        self.assertEqual(len(self.runs()), calls)

    def delivered_once(self, window, writers=1, reviews=1):
        """The row, its page and the one folder, with the files that the writer wrote."""
        row = self.need(window, lambda: next((r for r in window._vm.rows if "teslim edildi" in r.text and r.chips), None), "delivered")
        folder, = self.delivered.iterdir()
        self.assertEqual([(folder / work_deliver.RESULT / name).read_text(encoding="utf-8") for name in TARGETS], [CODE, TEST])
        page = f"teslim-{self.run_id}.md"
        self.assertEqual([c.name for c in row.chips], [page])
        self.assertEqual((self.out / page).read_bytes(), (folder / work_deliver.PAGE).read_bytes())
        got = window._service.send({"name": "output_get", "entry_id": row.entry_id, "index": 0, "job": tsh.OUTPUT_JOB})
        self.assertNotIsInstance(got, port.Refusal)
        self.assertEqual((self.writers(), len(self.log("codex.log"))), (writers, reviews))


class WholeJobTest(JobCase):
    def test_neg_without_the_click_no_worker_starts(self):
        window = self.approved()
        self.settle(window)
        self.assertEqual((self.runs(), self.mark()), ([], None))
        self.nothing_made()
        window = self.restart()  # a start of the service is no click either
        self.need(window, lambda: self.shown(window, self.run_id).get("go"), "the button is there again")
        self.settle(window)
        self.assertEqual((self.runs(), self.mark()), ([], None))
        self.nothing_made()

    def change(self, old, new):
        """One text of the stored plan, in every row of the run that has it; its hash stays."""
        with contextlib.closing(sqlite3.connect(self.root / "data" / "jarvis.db")) as db, db:
            return db.execute("UPDATE work_event SET payload_json = replace(payload_json, ?, ?) WHERE run_id = ?"
                              " AND instr(payload_json, ?)", (old, new, self.run_id, old)).rowcount

    def test_neg_a_changed_plan_is_not_run(self):
        window = self.approved()
        self.assertGreater(self.change("tests.test_kelime_say", "tests.test_baska"), 0)
        self.assertIsNone(self.click(window))  # the click is good; the child reads the plan again and refuses it
        ended = self.need(window, lambda: self.live(window, "done"), "the run ended")
        self.assertEqual(ended["state"], "başarısız")
        self.assertTrue(ended["title"].endswith(job_sources.LIVE_WHY["unfinished"]), ended["title"])
        self.settle(window)
        self.assertEqual(len(self.runs()), 1)
        self.nothing_made()

    def test_neg_a_changed_brief_is_not_run(self):
        """His approval is of this brief: another definition of done, written later, starts no worker."""
        window = self.approved()
        path = self.state / "work_briefs" / f"{self.item_id}.json"
        brief = json.loads(path.read_text(encoding="utf-8"))
        brief["definition_of_done"] = "baska bir is"
        path.write_text(json.dumps(brief, ensure_ascii=False), encoding="utf-8")
        self.assertIsNone(self.click(window))  # the click is good; the child compares the brief and refuses it
        ended = self.need(window, lambda: self.live(window, "done"), "the run ended")
        self.assertEqual(ended["state"], "başarısız")
        self.assertTrue(ended["title"].endswith(job_sources.LIVE_WHY["brief_changed"]), ended["title"])
        self.settle(window)
        self.assertEqual(len(self.runs()), 1)
        self.nothing_made()

    def test_neg_a_restart_does_not_run_the_job_twice(self):
        _, first = self.to_the_result()
        self.assertEqual((self.writers(), self.results()), (1, []))
        window = self.restart()  # while the result waits for him
        self.assertEqual(len(self.runs()), 1)
        card = self.need(window, lambda: self.accept_card(window), "the accept card again")
        self.assertNotEqual(card, first)
        self.again(window)
        self.assertEqual((self.writers(), self.results()), (1, []))
        window.cardTap(card, "approve")
        self.delivered_once(window)
        made = self.results()
        runs = len(self.runs())
        window = self.restart()  # after the delivery
        self.assertEqual(len(self.runs()), runs)
        self.again(window)
        self.assertEqual((self.writers(), self.results()), (1, made))
        self.assertFalse(window._vm.open_cards)

    def test_neg_a_cut_job_goes_on_only_with_his_click(self):
        self.scenario(hang=True)
        window = self.approved()
        self.assertIsNone(self.click(window))
        self.need(window, self.writers, "the writer works")
        self.scenario(hang=False)  # a second writer would be quick
        window = self.restart()
        ask = self.need(window, lambda: self.shown(window, self.run_id).get("go"), "Devam et")
        self.assertIn("kaldığı yerden devam", ask)
        self.settle(window)
        self.assertEqual((len(self.runs()), self.writers(), self.results()), (1, 1, []))
        window.goJob(self.run_id)
        self.delivered_once(window, writers=2)

    def test_a_job_with_a_check_by_hand_goes_from_words_to_the_delivery_folder(self):
        window, card = self.to_the_result()
        self.assertEqual((self.results(), list(self.out.iterdir())), ([], []))  # shown, not taken: nothing is delivered
        self.assertFalse(job_sources.answers_path(self.state, self.run_id).exists())
        window.cardTap(card, "approve")
        self.delivered_once(window)
        self.assertIsNone(window.last_refusal)
        answers = json.loads(job_sources.answers_path(self.state, self.run_id).read_text(encoding="utf-8"))
        (*_hashes, accepted, rejected), = answers.pop("results")
        self.assertEqual((answers, accepted, rejected), ({"form": 1, "run_id": self.run_id}, [2], []))  # the check by hand alone
        self.assertFalse(window._vm.open_cards)

    def test_a_job_of_the_small_size_needs_no_word_on_its_result(self):
        window = self.approved()
        self.assertNotIn("trial_passed", self.folders)
        self.assertIsNone(self.click(window))
        self.assertEqual(self.mark()["size"], "small")
        self.delivered_once(window)
        self.assertEqual((self.accept_card(window), dict(window._vm.open_cards)), (None, {}))
        self.assertFalse(job_sources.answers_path(self.state, self.run_id).exists())


if __name__ == "__main__":
    unittest.main()
