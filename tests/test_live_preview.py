"""VXPREVIEW1: the snapshot of a running job shows its changed files.

The child is the real one with what _production gives it: its git runner, redactor and snapshot path. Only its drive
and its steps are fakes, so no program and no model is started. The repositories are real ones in TEMP."""
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import job_sources, stage_git, work_card, work_preview, work_proc
from jarvis.core import AgentCore
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.talk_redact import redact
from jarvis.work_ledger import EventKind, RunSize, RunState, StepState, WorkEvent, WorkStep, step_key
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice
from tests import (test_own_window as tow, test_work_preview as twp,
                   test_work_proc as twproc)
from tests.test_face_service_host import START_NOW

NOW = twproc.NOW
OLD, NEW = {"satış.md": "iyi\n"}, {"satış.md": "iyi\ngünler\n"}
SHOWN = ("1 dosya, +1 -0", "satış.md +1 -0", "+günler")


def make_repo(case, *trees):
    """A real repository with one commit per tree: its real path and the id of the last commit."""
    class Repo(twp._RepoTest):
        pass
    Repo.setUpClass()
    case.addCleanup(Repo.doClassCleanups)
    made = Repo()
    made.commit(*trees)
    return Path(os.path.realpath(made.repo)), made.git("rev-parse", twp.REF).decode().strip()


def seed(db, folder, run_id="r"):
    """One approved run on folder with one step, in a TEMP ledger."""
    db.parent.mkdir(parents=True, exist_ok=True)
    memory = SQLiteMemoryStore(db)
    core = AgentCore(ToolRegistry(), memory)
    plan = Plan(goal="repair", project_root=str(folder), slices=(PlanSlice("s1", "repair a", ("a.py",), ("c1",)),),
                targets=("a.py",), connector_classes=(), operation_classes=(),
                checks=(PlanCheck("c1", ("python", "-m", "unittest", "tests.test_a"), 60, 4096, ()),),
                budgets=PlanBudget(10, 5, 3, 7200, 50), child_count=1, expires_at=4102444800, new_dependencies=())
    core.create_project_run(run_id, plan, project_root=str(folder), jarvis_repo=False, size=RunSize.LARGE,
                            boot_id="old", at=NOW)
    core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id="old", at=NOW)
    core.approve_project_plan(run_id, plan.plan_hash, approver="operator", boot_id="old", at=NOW,
                              expires_at=NOW + timedelta(days=36500))
    memory.append_work_step(WorkStep(run_id, step_key(run_id, 1, "s1"), 1, "s1", StepState.PENDING, NOW))


def applied(memory, run_id, commit):
    """The event that work_driver stores once a judged commit is in the job's folder."""
    memory.append_work_event(WorkEvent(
        run_id, len(memory.work_events(run_id)) + 1000, EventKind.PROGRESS, NOW, step_key=step_key(run_id, 1, "s1"),
        payload_json=json.dumps({"gate": "apply", "passed": True, "ref": commit}, sort_keys=True,
                                separators=(",", ":"))))


def child(argv, *acts, **more):
    """The real child of these arguments; its slices are acts."""
    return work_proc.main(argv, **{**work_proc._production(argv), "drive": lambda *_a: {},
                                   "steps": lambda _core, _run: acts, "live": None, "finish": None, **more})


class LivePreviewTest(twproc.Tmp):
    def setUp(self):
        super().setUp()
        self.folder, self.commit = make_repo(self, OLD, NEW)

    def runner(self):
        return work_proc._production(self.argv())["git"]

    def ran(self):
        """The child with one applied commit: the preview in its snapshot, once the job itself is done."""
        seed(self.db, self.folder)
        applied(SQLiteMemoryStore(self.db), "r", self.commit)
        steps, argv = [], self.argv()
        self.assertEqual(child(argv, lambda: steps.append(1), lambda: steps.append(2)), 0)
        self.assertEqual((steps, job_sources.read_work_report(self.report)["end"]), ([1, 2], "done"))
        file = Path(argv[argv.index("--snapshot") + 1])
        row = work_card.read_snapshot(file, run_id="r", job_id="work_run-1", max_age_s=86400, redact=redact,
                                      now=datetime.fromtimestamp(file.stat().st_mtime + 1, timezone.utc))
        self.assertIs(type(row), dict, row)
        return row["preview"]

    def refused(self, git, *args, why="the preview only reads"):
        with mock.patch.object(stage_git, "run", side_effect=AssertionError("git was started")) as run:
            with self.assertRaisesRegex(ValueError, why):
                git(*args)
        run.assert_not_called()

    def test_neg_the_runner_refuses_a_folder_outside_the_job(self):
        seed(self.db, self.folder)
        other, commit = make_repo(self, OLD, {"satış.md": "gizli\n"})
        git = self.runner()
        with self.assertRaises(stage_git.StageGitError):
            git("cat-file", "-s", commit)  # a commit of the other folder is not there
        for args in (("-C", str(other), "rev-parse", "HEAD"), (f"--git-dir={other}", "rev-parse", "HEAD"),
                     ("rev-parse", f"--git-dir={other}"), ("diff-tree", "--no-index", str(self.folder), str(other))):
            with self.subTest(args):
                self.refused(git, *args)

    @unittest.skipIf(twproc._winapi is None, "junctions are a Windows thing")
    def test_neg_a_job_folder_that_became_a_link_is_refused(self):
        folder = Path(os.path.realpath(self.root)) / "proje"
        seed(self.db, folder)
        git = self.runner()
        with self.assertRaises((OSError, ValueError, stage_git.StageGitError)):
            git("cat-file", "-s", self.commit)  # the runner knows its folder now, and nothing is there yet
        twproc._winapi.CreateJunction(str(self.folder), str(folder))
        self.addCleanup(os.rmdir, folder)
        self.refused(git, "cat-file", "-s", self.commit, why="not the folder of the job")
        self.refused(self.runner(), "cat-file", "-s", self.commit, why="not the folder of the job")

    def test_neg_the_runner_refuses_a_writing_git_command(self):
        seed(self.db, self.folder)
        git = self.runner()
        for args in ((), ("update-ref", "refs/heads/x", self.commit), ("index-pack", "--stdin"), ("worktree", "prune"),
                     ("pack-objects", "x"), ("archive", self.commit), ("commit", "-m", "x"), ("gc",),
                     ("config", "user.name", "x"), ("cat-file", "--batch"), ("cat-file", "-p", self.commit)):
            with self.subTest(args):
                self.refused(git, *args)
        with self.assertRaises(stage_git.StageGitError):
            git("rev-parse", "--verify", "refs/heads/x")

    def test_neg_an_option_in_the_place_of_an_object_name_is_refused(self):
        seed(self.db, self.folder)
        git = self.runner()
        for args in (("rev-parse", "--show-toplevel"), ("ls-tree", "-r", "-z", "--full-tree", "--name-only"),
                     ("diff-tree", "-p", "-r", "--no-renames", "--output=x", self.commit)):
            with self.subTest(args):
                self.refused(git, *args)

    def test_neg_a_wrong_number_of_object_names_is_refused(self):
        seed(self.db, self.folder)
        git = self.runner()
        for args in (("rev-parse",), ("rev-parse", self.commit, self.commit), ("cat-file", "blob"),
                     ("diff-tree", "-p", "-r", "--no-renames", self.commit)):
            with self.subTest(args):
                self.refused(git, *args)

    def test_neg_a_missing_ledger_is_refused_and_not_made(self):
        self.refused(self.runner(), "rev-parse", self.commit, why="no ledger")
        self.assertFalse(self.db.exists())

    def test_neg_a_ledger_without_a_plain_folder_is_refused(self):
        seed(self.db, self.folder)
        for root in (None, 7, [str(self.folder)], "", ".", "\\\\pc\\share", str(self.folder) + os.sep):
            with self.subTest(root), mock.patch.object(work_proc, "_latest", return_value={"project_root": root}):
                self.refused(self.runner(), "rev-parse", self.commit, why="not the folder of the job")

    def test_neg_a_failing_git_leaves_the_preview_empty_and_the_job_running(self):
        with mock.patch.object(stage_git, "run", side_effect=stage_git.StageGitError("git failed")) as run:
            self.assertEqual(self.ran(), "")
        run.assert_called()

    def test_neg_a_job_folder_without_a_repository_leaves_the_preview_empty(self):
        self.folder = Path(os.path.realpath(self.root))
        self.assertEqual(self.ran(), "")

    def test_a_changed_file_shows_in_the_snapshot(self):
        preview = self.ran()
        for text in SHOWN:
            self.assertIn(text, preview)

    def test_every_read_of_the_preview_is_taken(self):
        seed(self.db, self.folder)
        asked, git = [], self.runner()

        def seen(*args):
            asked.append(next(form for form in sorted(work_proc._READS, key=len, reverse=True)
                              if args[:len(form)] == form))
            return git(*args)
        self.assertIs(type(work_preview.build_preview(self.commit, seen, redact)), work_preview.Preview)
        self.assertEqual(set(asked), set(work_proc._READS))  # and the table names nothing more


class LivePreviewWindowTest(tow.WindowCase):
    def test_this_pcs_window_shows_the_changed_file_of_its_running_job(self):
        # One hour for the service that judges the age of a snapshot and the child that writes it, as on a real PC.
        now = datetime.fromtimestamp(START_NOW, timezone.utc) + timedelta(minutes=1)
        with mock.patch.dict(job_sources.WorkRuns.__init__.__kwdefaults__, now=lambda: now):
            self.serve()
        window = self.own
        self.to_the_real_button(window)
        nitro, _paired = self.nitro()
        window.goJob(self.run_id)
        self.need(window, self.runs, "the run")
        row = self.need(window, lambda: self.live(window, "running"), "the running row")
        argv = list(self.runs()[0][4:])
        # What the workers of this run would have left: the applied commit in the job's folder and its event.
        memory = SQLiteMemoryStore(self.root / "data" / "jarvis.db")
        made, commit = make_repo(self, OLD, NEW)
        folder = Path(work_proc._latest(mock.Mock(memory=memory), self.run_id, "plan")["project_root"])
        self.assertEqual(folder, self.temp / "projeler" / "kelime-sayaci")
        os.rename(made, folder)
        made.mkdir()  # its own cleanup finds a folder
        memory.append_work_step(WorkStep(self.run_id, step_key(self.run_id, 1, "s1"), 1, "s1", StepState.PENDING, NOW))
        applied(memory, self.run_id, commit)
        with mock.patch.object(work_proc, "_now_after", return_value=now):
            ends = child(argv, lambda: None)
        self.assertEqual(ends, 0)

        def preview(of):
            return of.jobDetail.get(row["id"], {}).get("preview", "")
        self.need(window, lambda: preview(window), "the preview")
        for text in SHOWN:
            self.assertIn(text, preview(window))
        # As before, a running job's detail row is for every paired window: the other PC gets the same row, no more.
        self.need(nitro, lambda: preview(nitro), "the preview")
        self.assertEqual(nitro.jobDetail, window.jobDetail)


if __name__ == "__main__":
    unittest.main()
