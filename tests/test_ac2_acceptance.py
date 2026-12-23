"""AC2ACCEPT1: V1 acceptance AC2 - three jobs + a free chat turn + a new job + a status query; one crash
leaves the others running.

Only production modules: job_sources (Sources, WorkRuns, BrainTurns), job_registry, and the window's
status path jobs_view.build(build_view(...)) as jarvis/face/local_service.py:963 builds it. The work-run
child process and the brain port are fakes; the clock is injected; every path is a temp dir.
"""

import os
import tempfile
import threading
import unittest

from jarvis import brain_port, job_sources
from jarvis import job_registry as jr
from jarvis.face import jobs_view

BOOT = "0123456789abcdef"
RUNS = ("r1", "r2", "r3")
TRIES = 2000  # liveness bound for the watcher thread (x 0.01 s); asserts check state, never elapsed time


class FakeChild:
    """The job-object child: alive until it crashes or is closed; never a real process."""

    def __init__(self):
        self.live, self.closed = True, False

    def alive(self):
        return self.live

    def close(self):
        self.closed, self.live = True, False


class FakePort:
    """The brain port: ask() answers a Reply and records the status pane seen while the turn runs."""

    def __init__(self, status):
        self._status, self.seen = status, []

    def ask(self, text):
        self.seen.append(self._status())
        return brain_port.Reply("tamam", False, self.counters())

    def counters(self):
        return brain_port.Counters(1, 0.0, 0, 0)


def ticks():
    now = [1_000_000.0]

    def clock():
        now[0] += 1.0
        return now[0]
    return clock


def wait_until(cond):
    gate = threading.Event()
    for _ in range(TRIES):
        if cond():
            return True
        gate.wait(0.01)
    return cond()


class AC2AcceptanceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.state = os.path.join(tmp.name, "root"), os.path.join(tmp.name, "state")
        os.makedirs(self.root)
        os.makedirs(self.state)
        self.sources = job_sources.make(self.state, clock=ticks())
        self.assertIsInstance(self.sources, job_sources.Sources)
        self.children = {}  # run id -> FakeChild
        self.before, self.runs = set(threading.enumerate()), []
        self.addCleanup(self.stop_watchers)  # runs before tmp.cleanup: the watchers end first

        def launch(argv):
            child = FakeChild()
            self.children[argv[argv.index("--run") + 1]] = child
            return child
        self.work = self.work_runs(launch, True)
        self.ids = {}  # run id -> job id

    def work_runs(self, launch, available):
        work = job_sources.WorkRuns(self.sources, self.root, self.state, BOOT, launch=launch,
                                    available=lambda: available, poll=0.01)
        self.runs.append(work)
        return work

    def watchers(self):
        """The WorkRuns watcher threads this test started (Thread names carry the target: "(_watch)")."""
        return [t for t in set(threading.enumerate()) - self.before if t.name.endswith("(_watch)")]

    def stop_watchers(self):
        """close_all every WorkRuns of this test, then join its watchers; none may outlive the test."""
        for work in self.runs:
            work.close_all()
        for thread in self.watchers():
            thread.join(TRIES * 0.01)  # liveness bound only
        self.assertEqual([t.name for t in self.watchers() if t.is_alive()], [])

    def status(self):
        """The status query the window runs: the jobs pane over the registry view."""
        pane = jobs_view.build(jr.build_view(self.sources.jobs()))
        self.assertIs(type(pane), dict)
        self.assertEqual(pane["skipped"], 0)
        return pane

    def start(self, run_id):
        job_id = self.work.start(run_id)
        self.assertIs(type(job_id), str, job_id)
        self.ids[run_id] = job_id
        return job_id

    def three(self):
        for run_id in RUNS:
            self.start(run_id)

    def running(self, pane):
        return {item["id"]: item["state"] for item in pane["running"]}

    def chat(self):
        port = FakePort(self.status)
        turns = job_sources.BrainTurns(port, self.sources)
        got = turns.ask("merhaba, nasılsın?")
        return port, got

    def test_ac2_three_jobs_and_chat(self):
        self.three()
        pane = self.status()
        self.assertEqual(self.running(pane), {self.ids[r]: "sürüyor" for r in RUNS})
        port, got = self.chat()
        self.assertIs(type(got), brain_port.Reply)  # the chat turn is answered while three jobs run
        during = port.seen[0]
        turn = [item for item in during["running"] if item["kind"] == "brain_turn"]
        self.assertEqual(len(turn), 1)
        self.assertEqual(len(during["running"]), 4)  # the live turn beside the three jobs
        work = sorted((i["id"], i["kind"], i["title"], i["state"]) for i in during["running"]
                      if i["kind"] != "brain_turn")
        self.assertEqual(work, sorted((self.ids[r], "work_run", r, "sürüyor") for r in RUNS))
        self.assertEqual(turn[0]["state"], "sürüyor")
        after = self.status()
        self.assertEqual(self.running(after), {self.ids[r]: "sürüyor" for r in RUNS})
        self.assertEqual([(i["id"], i["state"]) for i in after["done"]], [(turn[0]["id"], "bitti")])
        self.assertTrue(all(c.live and not c.closed for c in self.children.values()))

    def test_ac2_new_job_while_running(self):
        self.three()
        self.chat()
        self.start("r4")
        self.assertEqual(sorted(self.children), ["r1", "r2", "r3", "r4"])
        self.assertEqual(len(set(self.ids.values())), 4)
        self.assertEqual(self.running(self.status()), {job_id: "sürüyor" for job_id in self.ids.values()})
        self.assertTrue(all(c.live and not c.closed for c in self.children.values()))

    def test_ac2_status_lists_all_honestly(self):
        self.three()
        self.chat()
        self.start("r4")
        pane = self.status()
        by_id = {item["id"]: item for item in pane["running"]}
        self.assertEqual(len(pane["running"]), 4)  # no duplicate row hides behind by_id
        self.assertEqual(set(by_id), set(self.ids.values()))  # all four, nothing else shown running
        for run_id, job_id in self.ids.items():
            item = by_id[job_id]
            self.assertEqual((item["kind"], item["title"], item["state"]), ("work_run", run_id, "sürüyor"))
            self.assertTrue(self.children[run_id].alive())  # "sürüyor" is shown only over a live child
        self.assertEqual([i["state"] for i in pane["done"]], ["bitti"])  # the finished chat turn
        self.assertNotIn("scheduled", pane)  # no scheduling source: nothing waits under another name
        view = jr.build_view(self.sources.jobs())
        self.assertEqual((view.scheduled, view.scheduled_hidden), ((), True))

    def test_neg_queued_record_is_never_shown_as_running(self):
        """AC2VIEW1: beside three running jobs, a waiting one is only "sırada" in its own pane."""
        self.three()
        job_id = "work_run-0123456789abcdef"
        queued = jr.make_job(job_id, "work_run", "r9", "queued", None, True, 1_000_000, None)
        self.assertIs(type(queued), jr.Job)
        view = jr.build_view(tuple(self.sources.jobs()) + (queued,))
        self.assertEqual(view.queued, (queued,))
        self.assertEqual({job.id for job in view.running}, set(self.ids.values()))
        self.assertEqual(view.done, ())
        pane = jobs_view.build(view)
        self.assertEqual([(i["id"], i["state"]) for i in pane["queued"]], [(job_id, "sırada")])
        self.assertEqual(self.running(pane), {self.ids[r]: "sürüyor" for r in RUNS})
        self.assertEqual((pane["done"], pane["skipped"]), ([], 0))

    def test_neg_queued_job_not_shown_running(self):
        job_id, now = "work_run-0123456789abcdef", 1_000_000
        queued = jr.make_job(job_id, "work_run", "r9", "queued", None, True, now, None)
        self.assertIs(type(queued), jr.Job)  # AC2VIEW1: the record exists, and it only waits
        view = jr.build_view((queued,))
        self.assertEqual((view.queued, view.running, view.done), ((queued,), (), ()))
        waiting = jr.make_job(job_id, "work_run", "r9", "scheduled", None, True, now, None)
        self.assertEqual(getattr(waiting, "reason", None), "no scheduling source")
        self.three()
        before = self.sources.jobs()
        again = self.work.start("r1")  # a run that cannot start now is refused, never listed as running
        self.assertEqual(getattr(again, "reason", None), "busy")
        offline = self.work_runs(self.fail_launch, False)
        self.assertEqual(getattr(offline.start("r5"), "reason", None), "not_available")
        self.assertEqual(self.sources.jobs(), before)  # neither refusal added a row
        broken = self.work_runs(self.fail_launch, True)
        self.assertEqual(getattr(broken.start("r6"), "reason", None), "spawn_failed")
        pane = self.status()
        self.assertEqual(self.running(pane), {self.ids[r]: "sürüyor" for r in RUNS})
        self.assertEqual([(i["title"], i["state"]) for i in pane["done"]], [("r6", "başarısız")])

    def fail_launch(self, argv):
        raise OSError("no child in this test")

    def test_assert_mismatch_is_assertion_error(self):
        """F6: no helper shadows TestCase.fail, so a dict/list mismatch stays an AssertionError."""
        with self.assertRaises(AssertionError):
            self.assertDictEqual({"r1": "sürüyor"}, {"r1": "bitti"})
        with self.assertRaises(AssertionError):
            self.assertSequenceEqual(["r1"], ["r2"])

    def test_close_joins_watchers(self):
        """F1: the cleanup closes every child and joins every watcher, so no job is left running."""
        self.three()
        self.assertEqual(len(self.watchers()), 3)
        self.stop_watchers()
        self.assertEqual([t.name for t in self.watchers() if t.is_alive()], [])
        self.assertTrue(all(c.closed for c in self.children.values()))
        pane = self.status()
        self.assertEqual(pane["running"], [])  # each joined watcher already ended its job
        self.assertEqual(sorted((i["id"], i["state"]) for i in pane["done"]),
                         sorted((job_id, "başarısız") for job_id in self.ids.values()))

    def test_ac2_crash_isolated(self):
        self.three()
        self.chat()
        self.start("r4")
        crashed = self.ids["r2"]
        self.children["r2"].live = False  # the child dies with no report file
        self.assertTrue(wait_until(lambda: crashed not in self.running(self.status())))
        pane = self.status()
        self.assertIn((crashed, "başarısız"), [(i["id"], i["state"]) for i in pane["done"]])
        others = {r: self.ids[r] for r in ("r1", "r3", "r4")}
        self.assertEqual(self.running(pane), {job_id: "sürüyor" for job_id in others.values()})
        self.assertTrue(all(item["stoppable"] for item in pane["running"]))
        self.assertEqual({r for r, c in self.children.items() if c.closed}, {"r2"})  # only its child was closed
        self.assertTrue(all(self.children[r].alive() for r in others))
        job5 = self.start("r5")  # still takes work: a new id, its own live child and a running row
        self.assertNotIn(job5, (crashed, *others.values()))
        self.assertTrue(self.children["r5"].alive() and not self.children["r5"].closed)
        self.assertEqual(self.running(self.status()),
                         {job_id: "sürüyor" for job_id in (*others.values(), job5)})
        # Today's other rule: unknown_outcome only from start-up recovery after a service crash.
        fresh = job_sources.make(os.path.join(self.state, "next-boot"), clock=ticks())
        self.assertEqual(fresh.recovered_work(["r3"]), 1)
        after = jobs_view.build(jr.build_view(fresh.jobs()))
        self.assertEqual(after["running"], [])
        self.assertEqual([(i["title"], i["state"], i["stoppable"]) for i in after["done"]],
                         [("r3", "Sonuç bilinmiyor", False)])
