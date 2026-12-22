"""AC2PAR1: three real work-run children on one TEMP ledger; one is killed hard, the other two finish."""
import os
import signal
import unittest
from pathlib import Path

from jarvis import job_sources, owned_process, work_proc
from jarvis.memory import SQLiteMemoryStore
from jarvis.work_ledger import StepState, WorkStep, step_key
from tests import test_work_proc as twp  # the module, not its classes: unittest would run them here again

RUNS = ("ra", "rb", "rc")
HALF = 12  # ledger rows each child writes on either side of the second gate
CHILD = twp.CHILD.replace("tests.test_work_proc", "tests.test_ac2_parallel")


def row(run_id, n):
    slug = f"row{n}"
    return WorkStep(run_id, step_key(run_id, n, slug), n, slug, StepState.PENDING, twp.NOW)


def child_main(argv):
    """The test child: row 1, gate 1, HALF rows, gate 2, HALF rows. Its files in --state are named by run id."""
    state, run_id = Path(argv[argv.index("--state") + 1]), argv[argv.index("--run") + 1]

    def park(mark, gate):
        (state / f"{run_id}.{mark}").touch()
        if not twp.wait_for((state / f"{run_id}.{gate}").exists, 300.0):
            raise TimeoutError(gate)  # a closed gate is never passed, however slow the machine is

    def steps(core, _run):
        def write(first, count):
            for n in range(first, first + count):
                core.memory.append_work_step(row(run_id, n))

        def one():
            write(1, 1)
            park("up", "gate1")

        def two():
            write(2, HALF)
            park("half", "gate2")
            write(2 + HALF, HALF)

        def noted(step):
            def run():
                try:
                    step()
                except Exception as exc:  # work_proc reports only "failed": keep the reason for the test
                    (state / f"{run_id}.err").write_text(repr(exc), encoding="utf-8")
                    raise
            return run
        return [noted(one), noted(two)]
    return work_proc.main(argv, drive=lambda *_a: {}, steps=steps)


@unittest.skipUnless(twp.OWNED, "needs a kill-on-close job object (Windows)")
class ThreeChildrenTest(twp.Tmp):
    all_children_exited = twp.ChildProcessTest.all_children_exited

    def setUp(self):
        super().setUp()
        self.children, self.launched = [], {}
        for run_id in RUNS:
            twp.seed(self.db, run_id)
        self.sources = job_sources.make(self.state)
        self.work = job_sources.WorkRuns(self.sources, self.root, self.state, twp.BOOT, code=CHILD, launch=self.launch)
        self.addCleanup(self.work.close_all)

    def launch(self, argv):
        """The real launch, plus our own wait handle per run id (it also keeps the pid from being reused)."""
        proc = owned_process.launch_owned(argv)
        handle = twp._winapi.OpenProcess(twp.SYNCHRONIZE, False, proc.pid)
        self.addCleanup(twp._winapi.CloseHandle, handle)
        self.children.append(handle)
        self.launched.setdefault(argv[argv.index("--run") + 1], []).append((proc.pid, handle))
        return proc

    def errors(self):
        return {p.name: p.read_text(encoding="utf-8") for p in self.state.glob("*.err")}

    def reached(self, mark, runs=RUNS):
        self.assertTrue(twp.wait_for(lambda: all((self.state / f"{r}.{mark}").exists() for r in runs)),
                        (mark, self.errors()))

    def open(self, gate, runs=RUNS):
        for run_id in runs:
            (self.state / f"{run_id}.{gate}").touch()

    def start(self, runs=RUNS):
        """Start the runs and wait until each child is parked at its first gate; {run id: job id}."""
        jobs = {run_id: self.work.start(run_id) for run_id in runs}
        for job_id in jobs.values():
            self.assertIs(type(job_id), str, job_id)
        self.reached("up", runs)
        return jobs

    def states(self, jobs):
        now = {j.id: j.state for j in self.sources.jobs()}  # one snapshot, not one read per run
        return {run_id: now.get(job_id) for run_id, job_id in jobs.items()}

    def alive(self, run_id):
        [(_pid, handle)] = self.launched[run_id]
        return twp._winapi.WaitForSingleObject(handle, 0) == twp._winapi.WAIT_TIMEOUT

    def kill(self, run_id):
        """TerminateProcess by pid: no report, no cleanup in the child, and WorkRuns is not told."""
        [(pid, handle)] = self.launched[run_id]
        os.kill(pid, signal.SIGTERM)
        self.assertEqual(twp._winapi.WaitForSingleObject(handle, 30_000), twp._winapi.WAIT_OBJECT_0)

    def rows(self, run_id):
        return [s.ordinal for s in SQLiteMemoryStore(self.db).work_steps(run_id) if s.slug.startswith("row")]

    def test_killed_child_ends_only_its_own_row(self):
        jobs = self.start()
        self.kill("rb")
        self.assertEqual(twp.ended(self.sources, jobs["rb"]), "failed")
        self.assertEqual(self.states(jobs), {"ra": "running", "rb": "failed", "rc": "running"})
        self.assertEqual([self.alive(r) for r in RUNS], [True, False, True])

    def test_killed_child_does_not_stop_the_other_two(self):
        jobs = self.start()
        self.kill("rb")
        self.assertEqual(twp.ended(self.sources, jobs["rb"]), "failed")
        for gate in ("gate1", "gate2"):  # opened for the dead one too: it must not write again
            self.open(gate)
        for run_id in ("ra", "rc"):
            self.assertEqual(twp.ended(self.sources, jobs[run_id]), "done", self.errors())
            self.assertEqual(self.rows(run_id), list(range(1, 2 + 2 * HALF)))
        self.all_children_exited()
        self.assertEqual(self.rows("rb"), [1])
        self.assertEqual(self.states(jobs), {"ra": "done", "rb": "failed", "rc": "done"})

    def test_same_run_id_twice_is_busy(self):
        jobs = self.start(("ra",))
        self.assertEqual(self.work.start("ra").reason, "busy")
        self.assertEqual(len(self.launched["ra"]), 1)
        self.assertEqual([j.id for j in self.sources.jobs()], [jobs["ra"]])
        jobs.update(self.start(("rb",)))  # another run id is not held back
        self.assertEqual(self.states(jobs), {"ra": "running", "rb": "running"})

    def test_three_children_write_one_ledger_without_a_lock_error(self):
        jobs = self.start()
        self.open("gate1")
        self.reached("half")  # every child is in the middle of its rows before any may finish
        self.open("gate2")
        got = {run_id: twp.ended(self.sources, job_id) for run_id, job_id in jobs.items()}
        self.assertEqual(self.errors(), {})
        self.assertEqual(got, dict.fromkeys(RUNS, "done"))
        for run_id in RUNS:
            self.assertEqual(self.rows(run_id), list(range(1, 2 + 2 * HALF)), run_id)

    def test_three_running_rows_at_the_same_time(self):
        jobs = self.start()
        self.assertEqual(self.states(jobs), dict.fromkeys(RUNS, "running"))
        self.assertEqual(len(set(jobs.values())), 3)
        self.assertEqual([self.alive(r) for r in RUNS], [True] * 3)
        self.assertEqual(len({self.launched[r][0][0] for r in RUNS}), 3)


if __name__ == "__main__":
    unittest.main()
