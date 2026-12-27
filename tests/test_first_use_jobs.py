"""FUJOBS1: whole job journeys through the real modules, in the order and with the values of the window service.

Fakes only at the outer edge: the child processes (model), the usage reading, the memory reading, the clock and the
window (say/show_card). The registry, the stop marks, the queue, the inbox and the card flow are the real ones."""

import itertools
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import correction_target, job_registry as jr, job_sources, work_inbox
from jarvis.face import jobs_view, service_host
from jarvis.n6_usage import Reading

BOOT, NEXT_BOOT = "0123456789abcdef", "fedcba9876543210"
WALL = 1_800_000_000
A, B, C, D = (letter * 16 for letter in "abcd")
TRIES = 2000


def run_of(item):
    return f"item-{item}"


def room():
    return service_host.n6_sensors.Reading(free_ram_gb=64.0, commit_pct=10.0, free_disk_gb=500.0)


class Child:
    """A child process as the service sees it: alive() and close()."""

    def __init__(self, live):
        self.live, self.closed = live, threading.Event()

    def alive(self):
        return self.live and not self.closed.is_set()

    def close(self):
        self.closed.set()


class RunChild(Child):
    """A work run child: reads its stop marks and its inbox as the real child does, and writes one report."""

    def __init__(self, argv):
        super().__init__(True)
        self.args = dict(zip(argv[argv.index("--mode")::2], argv[argv.index("--mode") + 1::2]))

    def told_to_stop(self):
        return self.args["--job"] in jr.FileStopMarkStore(Path(self.args["--state"])).load()

    def corrections(self):
        return work_inbox.read(self.args["--inbox"], self.args["--run"])

    def finish(self, end):
        text = json.dumps({"end": end, "runs": [self.args["--run"]]})
        Path(self.args["--report"]).write_text(text, encoding="utf-8")
        if job_sources.read_work_report(self.args["--report"]) is None:
            raise AssertionError(f"no real child reports {end!r}")
        self.live = False


def intake(argv):
    """The intake, the card text and the approve child: each writes its report and is gone."""
    args = dict(zip(argv[4::2], argv[5::2]))
    if argv[3] == job_sources.DIALOG_CODE:  # the plan card shows the text of the plan it asks for
        report = {"end": "text", "run": args["--text-of"], "plan_hash": args["--plan-hash"], "text": "PLAN"}
    elif args["--mode"] == "intake":
        report = {"end": "awaiting_approval", "run": run_of(args["--item"]), "plan_hash": "5" * 64, "plan_size": "small"}
    else:
        report = {"end": "building", "run": args["--run"], "plan_hash": args["--plan-hash"], "session": "s1"}
    Path(args["--report"]).write_text(json.dumps(report), encoding="utf-8")
    return Child(False)


class FirstUseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root.joinpath(*job_sources.WORK_DB)
        self.state = self.root / "talk" / "state"
        (self.state / "work_briefs").mkdir(parents=True)
        for item in (A, B, C, D):
            (self.state / "work_briefs" / f"{item}.json").write_text("{}", encoding="utf-8")
        self.usage = 10.0
        reading = mock.patch.object(service_host.work_usage, "read_usage", side_effect=self.read_usage)
        reading.start()
        self.addCleanup(reading.stop)
        self.children, self.recovered, self.broken, self.dbs = {}, [], False, []
        self.boot(BOOT)

    def read_usage(self, *_paths, now):
        written = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat()
        return (Reading(self.usage, now, "ledger+status", written),)

    # -- the service, once per boot ----------------------------------------------------------------------------

    def boot(self, boot):
        """The order of service_host: the runs, their recovery, then the queue over them."""
        self.said, self.rows, self.starts = [], [], None
        ticks = itertools.count(1_000_000)
        before = set(threading.enumerate())
        self.sources = job_sources.make(self.state, clock=lambda: float(next(ticks)))
        self.runs = job_sources.WorkRuns(self.sources, self.root, self.state, boot, launch=self.launch,
                                         available=lambda: True, poll=0.01)
        found = self.runs.recover()
        self.starts = service_host.WorkStarts(
            self.runs, self.state, self.db, boot, (self.root / "status.json", self.root / "slices.jsonl"),
            wall=lambda: WALL, clock=lambda: float(next(ticks)), redact=lambda text: SimpleNamespace(text=text, flagged=False),
            cards=service_host._card_pieces(self.state / "plan_cards.jsonl"), spawn=self.intake, sense=room, every=0.01)
        self.starts.bind(self.said.append, lambda row: self.rows.append(row) or True, lambda: None,
                         lambda item_id: None)
        self.addCleanup(self.shut, self.starts, self.runs, before)
        self.assertEqual(found, self.recovered)

    def shut(self, starts, runs, before):
        closed = (starts.close(), runs.close_all())
        threads = set(threading.enumerate()) - before
        for thread in threads:
            thread.join(10)
        self.assertEqual((closed, [t.name for t in threads if t.is_alive()]), ((True, True), []))

    def intake(self, argv):
        self.dbs.append(argv[argv.index("--db") + 1])
        return intake(argv)

    def launch(self, argv):
        self.dbs.append(argv[argv.index("--db") + 1])
        if argv[argv.index("--mode") + 1] == "recover":
            self.assertIsNone(self.starts)  # the queue comes after; a failure here makes recover() refuse
            report = Path(argv[argv.index("--report") + 1])
            report.write_text(json.dumps({"end": "done", "runs": self.recovered}), encoding="utf-8")
            return Child(False)
        if self.broken:
            raise OSError("no child")
        child = RunChild(argv)
        self.children[child.args["--run"]] = child
        return child

    def until(self, what, check):
        for _ in range(TRIES):
            if check():
                return
            threading.Event().wait(0.01)
        self.fail(f"never: {what}; said {str(self.said)[:80]} {str(self.starts.waiting())[:80]}")

    def approve(self, item, title):
        """Başlat on the row, then the yes on its plan card."""
        seen = len(self.rows)
        self.until("the start is taken", lambda: self.starts.start(item, title) is None)
        self.until("a plan card", lambda: any(r["state"] == "PENDING" for r in self.rows[seen:]))
        card = next(r for r in self.rows[seen:] if r["state"] == "PENDING")
        self.until("the tap is taken", lambda: self.starts.tap(card["card_id"], "approve") is None)

    def begin(self, item, title):
        self.approve(item, title)
        self.until("the job runs", lambda: self.running(item))
        return self.children[run_of(item)]

    # -- what the window shows (local_service._job_pane) -------------------------------------------------------

    def pane(self):
        jobs = self.sources.jobs()
        for run_id, title, since in self.starts.waiting():
            jobs.append(jr.make_job(run_id, "work_run", title[:jr.TITLE_CAP], "queued", None, False, since, None))
        got = jobs_view.build(jr.build_view(jobs))
        self.assertIsInstance(got, dict)
        self.assertEqual(got["skipped"], 0)
        return got

    def state_of(self, item):
        """What the row of the item's child shows; None before that child is launched."""
        pane, job = self.pane(), self.job_id(item) if run_of(item) in self.children else None
        return next((row["state"] for row in (*pane["running"], *pane["done"]) if row["id"] == job), None)

    def running(self, item):
        """The row runs and its child lives: the row alone is there before the launch."""
        return self.state_of(item) == "sürüyor" and self.children[run_of(item)].alive()

    def job_id(self, item):
        return self.children[run_of(item)].args["--job"]

    def correct(self, number, text):
        """A typed message, as the service passes it on; the Decision and what the inbox said."""
        got = correction_target.decide(text, self.sources.jobs())
        if got.action is not correction_target.Action.ATTACH:
            return got, None
        return got, self.runs.correct(got.jobs[0].id, f"{BOOT}-c{number:09d}", got.text)

    # -- the journeys ------------------------------------------------------------------------------------------

    def test_an_approved_job_runs_and_ends_as_done(self):
        child = self.begin(A, "Rapor yaz")
        self.assertEqual(self.starts.waiting(), ())
        self.assertEqual(self.dbs, [str(self.db)] * 4)  # intake, card text, approve and run read one ledger
        child.finish("done")
        self.until("the job is done", lambda: self.state_of(A) == "bitti")
        self.assertEqual(self.pane()["running"], [])
        self.assertEqual(self.runs.live_count(), 0)

    def test_two_jobs_run_while_the_third_says_it_waits_for_the_quota_and_then_starts(self):
        self.begin(A, "Bir")
        self.begin(B, "İki")
        self.usage = 99.0
        self.approve(C, "Üç")
        self.until("the third waits", lambda: self.pane().get("queued"))
        self.until("the reason shows", lambda: "kota sınıra yakın" in self.pane()["queued"][0]["title"])
        waiting = self.pane()["queued"]
        self.assertEqual([(row["state"], row["title"].split(" · ")[0]) for row in waiting], [("sırada", "Üç")])
        self.assertNotIn(run_of(C), self.children)
        self.usage = 10.0
        self.until("the third runs", lambda: self.running(C))
        self.until("the waiting row is gone", lambda: self.starts.waiting() == ())
        self.assertEqual(len(self.pane()["running"]), 3)

    def test_a_fourth_job_says_three_are_running_and_starts_when_one_ends(self):
        for item in (A, B, C):
            self.begin(item, item)
        self.approve(D, "Dört")
        self.until("the reason shows", lambda: "üç iş" in str(self.pane().get("queued")))
        self.assertNotIn(run_of(D), self.children)
        self.children[run_of(A)].finish("done")
        self.until("the fourth runs", lambda: self.running(D))

    def test_a_stopped_job_shows_stopped_and_the_others_go_on(self):
        child, other = self.begin(A, "Bir"), self.begin(B, "İki")
        result = self.sources.stop(self.job_id(A))
        self.assertNotIsInstance(result, job_sources.Refused)
        self.assertTrue(child.told_to_stop())  # the mark one module writes is the one the child reads
        self.assertFalse(other.told_to_stop())
        child.finish("interrupted")  # what the real child reports after a stop
        self.until("the job shows stopped", lambda: self.state_of(A) == "durduruldu")
        self.until("its slot is free", lambda: self.runs.live_count() == 1)
        self.assertEqual(self.state_of(B), "sürüyor")

    def test_a_failed_job_shows_failed_and_its_slot_goes_to_the_waiting_one(self):
        for item in (A, B, C):
            self.begin(item, item)
        self.approve(D, "Dört")
        self.until("the fourth waits", lambda: self.pane().get("queued"))
        self.children[run_of(B)].finish("failed")
        self.until("the job shows failed", lambda: self.state_of(B) == "başarısız")
        self.until("the fourth runs", lambda: self.running(D))
        self.assertEqual([self.state_of(A), self.state_of(C)], ["sürüyor", "sürüyor"])

    def test_a_row_is_found_by_the_job_id_of_its_child_not_by_its_title(self):
        self.begin(A, "Bir").finish("failed")
        self.begin(B, "İki")
        self.until("the job shows failed", lambda: self.state_of(A) == "başarısız")
        listed, titles = self.sources.jobs, {self.job_id(A): run_of(B), self.job_id(B): run_of(A)}
        swapped = mock.patch.object(self.sources, "jobs", lambda: [replace(j, title=titles[j.id]) for j in listed()])
        with swapped:
            self.assertEqual({row["title"] for row in self.pane()["running"]}, {run_of(A)})
            self.assertEqual((self.state_of(A), self.state_of(B)), ("başarısız", "sürüyor"))
            self.assertTrue(self.running(B))

    def test_a_job_that_cannot_be_started_is_told_and_shows_failed(self):
        self.broken = True
        self.approve(A, "Bir")
        self.until("the failure is told", lambda: self.said)
        self.assertIn("“Bir” başlatılamadı", self.said[0])
        self.assertNotIn("spawn_failed", self.said[0])
        self.until("no waiting row", lambda: self.starts.waiting() == ())
        self.assertEqual((self.pane()["running"], self.runs.live_count()), ([], 0))
        self.assertEqual([row["state"] for row in self.pane()["done"]], ["başarısız"])  # it left the queue, not the pane

    def test_a_correction_reaches_the_running_job_word_for_word(self):
        child = self.begin(A, "Bir")
        got, refused = self.correct(1, "düzelt: başlığı “Şubat” yap,\nsonra dur")
        self.assertEqual((got.action, refused), (correction_target.Action.ATTACH, None))
        (first,) = child.corrections()
        self.assertEqual(first.text, "başlığı “Şubat” yap,\nsonra dur")
        self.assertIsNone(work_inbox.ack(child.args["--inbox"], run_of(A), first.id))
        self.assertEqual(self.correct(2, "çalışan işe: kısa tut")[1], None)
        self.assertEqual([c.text for c in child.corrections()], ["kısa tut"])
        child.finish("done")
        self.until("the job is done", lambda: self.state_of(A) == "bitti")
        self.assertIsNot(self.correct(3, "düzelt: geç kaldı")[0].action, correction_target.Action.ATTACH)

    def test_a_correction_asks_which_job_when_two_run(self):
        self.begin(A, "Bir")
        self.begin(B, "İki")
        got, _refused = self.correct(1, "düzelt: kısa tut")
        self.assertIs(got.action, correction_target.Action.ASK)
        self.assertEqual({job.id for job in got.jobs}, {self.job_id(A), self.job_id(B)})
        self.assertIsNone(self.runs.correct(self.job_id(B), f"{BOOT}-c000000002", got.text))
        self.assertEqual([len(self.children[run_of(item)].corrections()) for item in (A, B)], [0, 1])

    def test_after_a_restart_the_cut_job_shows_unknown_and_nothing_starts_by_itself(self):
        self.begin(A, "Bir")
        self.begin(B, "İki")
        self.sources.stop(self.job_id(B))
        self.assertIsNone(self.correct(1, "düzelt: kısa tut")[1])
        self.usage = 99.0
        self.approve(C, "Üç")
        self.until("the third waits", lambda: self.pane().get("queued"))
        self.assertTrue(self.starts.close())
        self.assertIs(self.runs.close_all(), True)
        old = dict(self.children)
        self.children.clear()

        self.usage = 10.0
        self.db.parent.mkdir()
        self.db.write_bytes(b"")  # recover() looks only whether the file is there
        self.recovered = [run_of(A)]
        self.boot(NEXT_BOOT)
        run_key = old[run_of(A)].args["--job"].rpartition("-")[0]  # each job id of one run starts with it
        self.assertEqual([(row["id"].rpartition("-")[0], row["state"]) for row in self.pane()["done"]],
                         [(run_key, "Sonuç bilinmiyor")])
        self.assertEqual(self.pane()["running"], [])
        self.assertEqual((self.starts.waiting(), self.children), ((), {}))
        inbox = old[run_of(A)].args["--inbox"]
        self.assertEqual([c.text for c in work_inbox.read(inbox, run_of(A))], ["kısa tut"])  # the text is not lost

        child = self.begin(D, "Dört")
        self.assertFalse(child.told_to_stop())  # the old stop mark is for the old job only
        self.assertTrue(old[run_of(B)].told_to_stop())
        child.finish("done")
        self.until("the new job is done", lambda: self.state_of(D) == "bitti")


if __name__ == "__main__":
    unittest.main()
