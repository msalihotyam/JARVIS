"""JOBPROC1: a work-run in its own job-object child (jarvis.work_proc), the work_run kind, start-up recovery."""
import ast
import itertools
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import job_registry as jr, job_sources, n6_lease, owned_process, work_ports, work_proc
from jarvis.core import AgentCore
from jarvis.face import net_server, port, service_config, service_host, wire
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from jarvis.work_ledger import RunSize, RunState
from jarvis.work_plan import Plan, PlanBudget, PlanCheck, PlanSlice
from tests import test_face_host_feed as tfhf, test_face_service_host as tfsh
from tests.adversarial import each
from tests.test_face_host_parity import Transcriber
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, FakeConn, req

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
BOOT, BOOT_B = "0123456789abcdef", "fedcba9876543210"
CHILD = (f"import sys;sys.path.insert(0,{str(REPO)!r});"
         "from tests.test_work_proc import child_main;sys.exit(child_main(sys.argv[1:]))")
OWNED = owned_process.ownership_is_available()
try:
    import _winapi
except ImportError:  # not Windows: ChildProcessTest is skipped there
    _winapi = None
SYNCHRONIZE = 0x00100000  # the process access right WaitForSingleObject needs


def seed(db, run_id="r"):
    """One approved project run last touched by boot "old", in a TEMP ledger (never data/jarvis.db)."""
    db.parent.mkdir(parents=True, exist_ok=True)
    memory = SQLiteMemoryStore(db)
    core = AgentCore(ToolRegistry(), memory)
    plan = Plan(goal="repair source", project_root="C:/PM26W1-project",
                slices=(PlanSlice("s1", "repair a", ("src/a.py",), ("c1",)),),
                targets=("src/a.py",), connector_classes=(), operation_classes=(),
                checks=(PlanCheck("c1", ("python", "-m", "unittest", "tests.test_a"), 60, 4096, ()),),
                budgets=PlanBudget(10, 5, 3, 7200, 50), child_count=1, expires_at=4102444800, new_dependencies=())
    core.create_project_run(run_id, plan, project_root="C:/PM26W1-project", jarvis_repo=False,
                            size=RunSize.LARGE, boot_id="old", at=NOW)
    core.advance_project_run(run_id, RunState.AWAITING_APPROVAL, boot_id="old", at=NOW)
    core.approve_project_plan(run_id, plan.plan_hash, approver="operator", boot_id="old", at=NOW,
                              expires_at=NOW + timedelta(days=36500))


def run_state(db, run_id="r"):
    return SQLiteMemoryStore(db).latest_work_run(run_id).state


def wait_for(pred, timeout=60.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not pred():
        time.sleep(0.02)
    return pred()


def child_main(argv):
    """The test child: work_proc.main with a fake project_drive and two fake steps that wait on a gate file."""
    state = Path(argv[argv.index("--state") + 1])

    def step():
        with open(state / "steps.log", "a", encoding="ascii") as f:
            f.write("step\n")
        wait_for((state / "gate").exists, 30.0)
    return work_proc.main(argv, drive=lambda *_a: {}, steps=lambda _core, _run: [step, step])


class Tmp(unittest.TestCase):
    clock = time.time  # must share the child's real time frame: work_proc / n6_lease.release use the real now

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db, self.state = self.root.joinpath(*job_sources.WORK_DB), self.root / "talk" / "state"
        self.leases, self.report = self.root / "build" / "work_leases", self.root / "rep.json"

    def argv(self, mode="run", run="r", job="work_run-1", boot=BOOT, db=None):
        got = ["--mode", mode, "--db", str(db or self.db), "--state", str(self.state),
               "--lease-dir", str(self.leases), "--boot", boot, "--report", str(self.report)]
        return got + (["--run", run, "--job", job] if mode == "run" else [])

    def main(self, steps, **kw):
        code = work_proc.main(self.argv(**kw), drive=lambda *_a: {}, steps=lambda _c, _r: steps)
        return code, job_sources.read_work_report(self.report)

    def other_lease(self, run_id="r"):
        return n6_lease.acquire(self.leases / f"{run_id}.json", "other", run_id, 60.0, self.clock())


class ChildMainTest(Tmp):
    def setUp(self):
        super().setUp()
        seed(self.db)

    def test_pins_match_the_service_side(self):
        self.assertEqual(work_proc.ENDS, job_sources.WORK_ENDS)
        self.assertEqual(work_proc.RUNS_CAP, job_sources.RUNS_CAP)
        self.assertEqual(work_proc.DRIVER_TTL_S, work_ports._DRIVER_TTL_S)

    def test_done_holds_the_lease_during_each_step_and_releases_it(self):
        seen = []
        got = self.main([lambda: seen.append(self.other_lease()), lambda: seen.append(1)])
        self.assertEqual(got, (0, {"end": "done", "runs": []}))
        self.assertEqual(seen, [None, 1])
        self.assertIsNotNone(self.other_lease())

    def test_busy_when_another_driver_holds_the_run(self):
        self.assertIsNotNone(self.other_lease())
        seen = []
        self.assertEqual(self.main([lambda: seen.append(1)]), (1, {"end": "busy", "runs": []}))
        self.assertEqual(seen, [])

    def test_stop_mark_ends_interrupted_at_the_next_boundary(self):
        seen = []
        self.state.mkdir(parents=True)  # the service's talk state folder exists before a mark is written
        marks = jr.FileStopMarkStore(self.state)
        got = self.main([lambda: seen.append(marks.append("work_run-1")), lambda: seen.append(2)])
        self.assertEqual(got, (1, {"end": "interrupted", "runs": []}))
        self.assertEqual(seen, [None])
        self.assertIs(run_state(self.db), RunState.INTERRUPTED)
        self.assertIsNotNone(self.other_lease())

    def test_unreadable_marks_and_failing_steps_end_failed_and_release(self):
        with mock.patch.object(jr.FileStopMarkStore, "load", return_value=jr.Refused("corrupt")):
            self.assertEqual(self.main([lambda: 1 / 0]), (1, {"end": "failed", "runs": []}))
        self.assertEqual(self.main([lambda: 1 / 0]), (1, {"end": "failed", "runs": []}))
        self.assertIsNotNone(self.other_lease())

    def test_refusals_before_any_driving(self):
        self.assertEqual(self.main([], run="nope"), (1, {"end": "unknown_run", "runs": []}))
        missing = self.root / "none" / "jarvis.db"
        self.assertEqual(self.main([], db=missing), (1, {"end": "no_db", "runs": []}))
        self.assertFalse(missing.exists())
        code = work_proc.main(self.argv())  # production: no project_drive/steps provider yet
        self.assertEqual((code, job_sources.read_work_report(self.report)), (1, {"end": "no_drive", "runs": []}))

    def test_bad_values_write_bad_args(self):
        cases = [{"boot": "XYZ"}, {"boot": BOOT.upper()}, {"run": "../r"}, {"run": "a b"}, {"run": "r" * 65},
                 {"job": "a b"}, {"job": "-x"}, {"mode": "recover", "boot": "0" * 17}]
        each(self, cases, lambda kw: self.assertEqual(self.main([], **kw), (1, {"end": "bad_args", "runs": []})))

    def test_bad_structure_writes_nothing(self):
        good = self.argv()
        cases = [None, "x", tuple(good), good[:-1], good + ["--x", "1"], good[:-2] + ["--run", "r"],
                 good[:-4], ["--mode", "nope"] + good[2:], good[:-1] + [""], good[:-1] + ["a\x00b"],
                 good[:-1] + [7], good[:-6] + ["--report", str(self.root / "rep.txt")] + good[-4:]]
        each(self, cases, lambda argv: self.assertEqual(work_proc.main(argv), 2))
        self.assertEqual(list(self.root.glob("rep*")), [])

    def test_recover_mode_interrupts_other_boots_runs(self):
        code = work_proc.main(self.argv(mode="recover"))
        self.assertEqual((code, job_sources.read_work_report(self.report)), (0, {"end": "done", "runs": ["r"]}))
        self.assertIs(run_state(self.db), RunState.INTERRUPTED)
        self.assertFalse(work_proc._report(self.report / "x.json", "done", []))  # parent is a file


def job(sources, job_id):
    return next((j for j in sources.jobs() if j.id == job_id), None)


def ended(sources, job_id):
    wait_for(lambda: getattr(job(sources, job_id), "state", None) in jr.ENDED_STATES)
    return getattr(job(sources, job_id), "state", None)


@unittest.skipUnless(OWNED, "needs a kill-on-close job object (Windows)")
class ChildProcessTest(Tmp):
    def setUp(self):
        super().setUp()
        self.children = []
        seed(self.db)

    def runs(self, boot=BOOT, state=None):
        state = state or self.state
        sources = job_sources.make(state)
        work = job_sources.WorkRuns(sources, self.root, state, boot, code=CHILD, launch=self.launch)
        self.addCleanup(work.close_all)
        return sources, work

    def launch(self, argv):
        """The real launch, plus our own wait handle on the child so a test can wait for its exit."""
        proc = owned_process.launch_owned(argv)
        handle = _winapi.OpenProcess(SYNCHRONIZE, False, proc.pid)
        self.addCleanup(_winapi.CloseHandle, handle)
        self.children.append(handle)
        return proc

    def all_children_exited(self):
        """Wait (bounded) until every child launched so far has really exited; a live one fails the test."""
        self.assertTrue(self.children, "no child was launched")
        for handle in self.children:
            self.assertEqual(_winapi.WaitForSingleObject(handle, 30_000), _winapi.WAIT_OBJECT_0,
                             "a child outlived its closed job object")

    def steps(self, state=None):
        try:
            return ((state or self.state) / "steps.log").read_text(encoding="ascii").count("step")
        except OSError:
            return 0

    def gate(self):
        (self.state / "gate").write_text("open", encoding="ascii")

    def test_one_driver_per_run_then_done(self):
        sources, work = self.runs()
        job_id = work.start("r")
        self.assertTrue(wait_for(lambda: self.steps() == 1))
        self.assertEqual(job(sources, job_id).kind, "work_run")
        self.assertIsNone(self.other_lease())  # the child holds the DRIVERLEASE1 lease for run "r"
        self.assertEqual(work.start("r").reason, "busy")
        other_state = self.root / "talk2" / "state"
        other_sources, other = self.runs(BOOT_B, other_state)  # a second service, same DB and lease file
        self.assertEqual(ended(other_sources, other.start("r")), "failed")
        self.assertEqual(self.steps(other_state), 0)
        self.gate()
        self.assertEqual(ended(sources, job_id), "done")
        self.assertEqual(self.steps(), 2)
        self.assertIsNotNone(self.other_lease())

    def test_stop_mark_interrupts_at_the_next_step_boundary(self):
        sources, work = self.runs()
        job_id = work.start("r")
        self.assertTrue(wait_for(lambda: self.steps() == 1))
        sources.stop(job_id)
        self.assertIn(job_id, jr.FileStopMarkStore(self.state).load())
        self.gate()
        self.assertEqual(ended(sources, job_id), "stopped")
        self.assertEqual(self.steps(), 1)
        self.assertIs(run_state(self.db), RunState.INTERRUPTED)

    def test_closing_the_job_object_kills_the_child(self):
        sources, work = self.runs()
        job_id = work.start("r")
        self.assertTrue(wait_for(lambda: self.steps() == 1))
        work.close_all()
        self.assertEqual(ended(sources, job_id), "failed")
        self.all_children_exited()  # with no child left, opening the gate cannot add a step
        self.gate()
        self.assertEqual(self.steps(), 1)  # a live child would have run step two and released the lease
        self.assertIsNone(self.other_lease())  # a killed driver's lease stands until its TTL
        self.assertEqual(work.start("r").reason, "closed")

    def test_restart_mid_run_ends_unknown_outcome_never_two_drivers(self):
        _sources, first = self.runs()
        self.assertIs(type(first.start("r")), str)
        self.assertTrue(wait_for(lambda: self.steps() == 1))
        first.close_all()  # the service dies mid-run; its job object kills the child
        sources, second = self.runs(BOOT_B)
        self.assertEqual(second.recover(), ["r"])
        self.assertIs(run_state(self.db), RunState.INTERRUPTED)
        self.assertIn(("work_run", "unknown_outcome"), {(j.kind, j.state) for j in sources.jobs()})
        self.assertEqual(ended(sources, second.start("r")), "failed")  # never retried, never a second driver
        self.all_children_exited()  # with no child left, opening the gate cannot add a step
        self.gate()
        self.assertEqual(self.steps(), 1)


class WorkRunsRefusalTest(Tmp):
    def make(self, **kw):
        sources = job_sources.make(self.state)
        kw.setdefault("available", lambda: True)
        return sources, job_sources.WorkRuns(sources, self.root, self.state, BOOT, **kw)

    def test_spawn_failure_is_refused_and_leaves_no_child(self):
        def boom(_argv):
            raise OSError("no job object")
        for launch in (boom, lambda _argv: object()):
            sources, work = self.make(launch=launch)
            self.assertEqual(work.start("r").reason, "spawn_failed")
            self.assertEqual(work._live, {})
            self.assertEqual({(j.kind, j.state) for j in sources.jobs()}, {("work_run", "failed")})
        seed(self.db)
        self.assertEqual(work.recover().reason, "spawn_failed")

    def test_refusals_before_any_child(self):
        launched = []
        sources, work = self.make(launch=launched.append, available=lambda: False)
        self.assertEqual(work.start("r").reason, "not_available")
        each(self, [None, 7, "", "../r", "a b", "r" * 65, "r\x00"],
             lambda bad: self.assertEqual(work.start(bad).reason, "bad run id"))
        self.assertEqual(work.recover(), [])  # no ledger yet: nothing to recover, no child
        bad = job_sources.WorkRuns(sources, self.root, self.state, "XYZ", launch=launched.append)
        self.assertEqual(bad.start("r").reason, "bad argument")
        self.assertEqual(launched, [])
        self.assertEqual(list(sources.jobs()), [])


class WorkRecover1Test(Tmp):
    """WORKRECOVER1: a lost recover record is refused, the report fits its reader, stop check before step one."""

    def setUp(self):
        super().setUp()
        seed(self.db)

    def recover(self, runs, recorded=None):
        def launch(argv):  # a recovery child that ran: its report is on disk, it has exited
            Path(argv[argv.index("--report") + 1]).write_text(json.dumps({"end": "done", "runs": runs}), "ascii")
            child = FakeChild()
            child.live = False
            return child
        sources = job_sources.make(self.state)
        work = job_sources.WorkRuns(sources, self.root, self.state, BOOT, launch=launch, available=lambda: True)
        if recorded is None:
            return sources, work.recover()
        with mock.patch.object(sources, "recovered_work", return_value=recorded) as spy:
            got = work.recover()
        spy.assert_called_once_with(runs)
        return sources, got

    def test_f1_refused_record_is_refused(self):
        for reason in ("bad runs", "clock_error"):
            _sources, got = self.recover(["r"], job_sources.Refused(reason))
            self.assertIs(type(got), job_sources.Refused)
            self.assertEqual(got.reason, "recover_record_failed")

    def test_f1_good_list_returns_the_list_and_records_rows(self):
        sources, got = self.recover(["r", "s"])
        self.assertEqual(got, ["r", "s"])
        self.assertEqual([(j.kind, j.state) for j in sources.jobs()], [("work_run", "unknown_outcome")] * 2)
        self.assertEqual(self.recover(["r"], 1)[1], ["r"])

    def test_f2_full_run_list_fits_the_reader_and_keeps_the_newest(self):
        self.assertEqual(work_proc.REPORT_CAP, job_sources.REPORT_CAP)
        ids = [f"{i:02d}" + "a" * 62 for i in range(work_proc.RUNS_CAP)]
        self.assertTrue(work_proc._report(self.report, "done", ids))
        size = self.report.stat().st_size
        self.assertLessEqual(size, job_sources.REPORT_CAP)
        got = job_sources.read_work_report(self.report)
        self.assertIsNotNone(got)
        kept = got["runs"]
        self.assertTrue(0 < len(kept) < len(ids))
        self.assertEqual(kept, ids[-len(kept):])
        one_more = json.dumps({"end": "done", "runs": ids[-len(kept) - 1:]}) + "\n"
        self.assertGreater(len(one_more), job_sources.REPORT_CAP)  # the newest that fit, not fewer
        self.assertTrue(work_proc._report(self.report, "done", ids[:3]))
        self.assertEqual(job_sources.read_work_report(self.report)["runs"], ids[:3])

    def test_f2_line_of_exactly_the_cap_is_the_same_bytes_on_disk(self):
        ids = [f"{i:02d}" + "a" * 62 for i in range(58)] + [f"x{i:02d}" + "b" * 56 for i in range(2)]
        line = json.dumps({"end": "done", "runs": ids}) + "\n"
        self.assertEqual((len(line), len(ids)), (job_sources.REPORT_CAP, 60))
        self.assertTrue(work_proc._report(self.report, "done", ids))
        raw = self.report.read_bytes()
        self.assertEqual(raw, line.encode("ascii"))  # no "\r\n" translation, so exactly REPORT_CAP bytes
        self.assertEqual(job_sources.read_work_report(self.report), {"end": "done", "runs": ids})
        self.assertTrue(work_proc._report(self.report, "done", ["old"] + ids))  # one char over: the oldest drops
        self.assertEqual(self.report.read_bytes(), raw)
        self.assertTrue(work_proc._report(self.report, "done", ["b"] * 3))
        self.assertEqual(self.report.read_bytes(), b'{"end": "done", "runs": ["b", "b", "b"]}\n')

    def test_f3_empty_steps_check_the_stop_mark_and_state(self):
        self.assertEqual(self.main([]), (0, {"end": "done", "runs": []}))
        with mock.patch.object(jr.FileStopMarkStore, "load", return_value=jr.Refused("corrupt")):
            self.assertEqual(self.main([]), (1, {"end": "failed", "runs": []}))
        self.state.mkdir(parents=True)
        jr.FileStopMarkStore(self.state).append("work_run-1")
        with mock.patch.object(AgentCore, "advance_project_run", autospec=True,
                               side_effect=AgentCore.advance_project_run) as spy:
            self.assertEqual(self.main([]), (1, {"end": "interrupted", "runs": []}))
        self.assertEqual(spy.call_count, 1)
        self.assertIs(run_state(self.db), RunState.INTERRUPTED)
        self.assertEqual(self.main([], job="work_run-2"), (1, {"end": "interrupted", "runs": []}))  # run interrupted


class ServiceHostTest(Tmp):
    @unittest.skipUnless(OWNED, "needs a kill-on-close job object (Windows)")
    def test_start_runs_one_recovery_child(self):
        seed(self.db)
        argvs = []

        def launch(argv):
            argvs.append(argv)
            return owned_process.launch_owned(argv)
        parts, _ = tfsh.fakes([], work=lambda s, r, st, b: job_sources.WorkRuns(s, r, st, b, launch=launch))
        host = service_host.build(self.root, tfsh.config(remote_bind=tfsh.REMOTE), parts)
        try:
            self.assertIsNone(host.start())
            self.assertEqual([a[a.index("--mode") + 1] for a in argvs], ["recover"])
            self.assertIn(("work_run", "unknown_outcome"), {(j.kind, j.state) for j in host._jobs.jobs()})
        finally:
            host.stop(1.0)
        self.assertIs(run_state(self.db), RunState.INTERRUPTED)

    @unittest.skipUnless(OWNED, "needs a kill-on-close job object (Windows)")
    def test_the_service_process_never_loads_the_work_side(self):
        seed(self.db)
        code = ("import json,sys;sys.path.insert(0,sys.argv[1]);from jarvis.face import service_host;"
                "from jarvis import job_sources;s=job_sources.make(sys.argv[2]);"
                "w=job_sources.WorkRuns(s,sys.argv[3],sys.argv[2],'0123456789abcdef');print(w.recover());"
                "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[:2] in (['jarvis','core'],"
                "['jarvis','app'],['jarvis','work_driver'],['jarvis','dispatch'],['jarvis','work_proc']))))")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(REPO), str(self.state), str(self.root)],
                             capture_output=True, text=True, timeout=120, check=False)
        lines = out.stdout.strip().splitlines()
        self.assertEqual(lines[0], "['r']", out.stderr)  # a real recovery child ran from this process
        self.assertEqual(json.loads(lines[-1]), [], out.stderr)

    def test_service_side_imports_no_work_side_module(self):
        banned = ("jarvis.core", "jarvis.app", "jarvis.work_driver", "jarvis.dispatch", "jarvis.work_proc")
        paths = [REPO / "jarvis" / "face" / "service_host.py", REPO / "jarvis" / "job_sources.py",
                 *REPO.glob("jarvis/**/local_service.py")]
        for path in paths:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
                self.assertEqual([n for n in names if n.startswith(banned)], [], path)

    def test_no_wire_or_phone_start_path(self):
        self.assertIn("work_run", jr.KINDS)
        holders = sorted(p.name for p in (REPO / "jarvis").rglob("*.py")
                         if "WorkRuns" in p.read_text(encoding="utf-8", errors="replace"))
        self.assertEqual(holders, ["job_sources.py", "service_host.py", "work_proc.py"])
        host = (REPO / "jarvis" / "face" / "service_host.py").read_text(encoding="utf-8")
        self.assertNotIn("_work.start", host)  # the service only recovers and closes work-runs


class FakeChild:
    """A work-run child that runs no code: alive until the test ends it or the service closes it."""

    def __init__(self):
        self.live = True

    def alive(self):
        return self.live

    def close(self):
        self.live = False
        return True


def pane(jobs, name):
    """(kind, state) per item of one jobs pane, or None when the view carries no jobs dict."""
    return [(i["kind"], i["state"]) for i in jobs[name]] if type(jobs) is dict and name in jobs else None


class JobsViewAcceptanceTest(Tmp):
    """JOBPROC1R3FIX / C12b, acceptance 4: the real service service_host.build builds shows a "work_run" job
    in the existing jobs field, remote through the net_server Harness and local through port.LOCAL_DEVICE."""

    RUNNING, FAILED = [("work_run", "sürüyor")], [("work_run", "başarısız")]

    def start_host(self):
        servers, child, ticks = [], FakeChild(), itertools.count(1000, 10)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: tfhf.NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": tfsh.Brain, "clock": lambda: float(next(ticks)),
                 "wall": lambda: tfhf.NOW, "dictation": lambda _talk: Transcriber(),
                 "tts": lambda: (NS(speak=lambda _text: b""), ""), "serve": serve,
                 "work": lambda s, r, st, b: job_sources.WorkRuns(s, r, st, b, launch=lambda _argv: child,
                                                                  available=lambda: True)}
        host = service_host.build(self.root, service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=lambda _line: None))
        self.addCleanup(host.stop, 5.0)
        paired = host._registry.pair(host._registry.issue_code(tfhf.NOW), "phone", tfhf.NOW)

        def ask(raw):
            conn = FakeConn(raw)
            servers[0].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), body

        def remote():
            status, body = ask(req("GET", "/view?since=0", key=paired.key))
            return wire.decode_view(body)[2].jobs if status == 200 else status

        return NS(host=host, child=child, ask=ask, key=paired.key, sides=(("remote", remote), ("local", lambda: (
            host._service.view(port.LOCAL_DEVICE).jobs))))

    def started(self):
        run = self.start_host()
        for name, side in run.sides:
            self.assertTrue(until(lambda: pane(side(), "running") == []), name)  # nothing before the start
        self.assertIs(type(run.host._work.start("r")), str)
        for name, side in run.sides:
            self.assertTrue(until(lambda: pane(side(), "running") == self.RUNNING), name)
        return run

    def test_running_work_run_shows_on_both_sides(self):
        run = self.started()
        self.assertEqual([pane(side(), "running") for _n, side in run.sides], [self.RUNNING] * 2)

    def test_ended_work_run_shows_in_done_on_both_sides(self):
        run = self.started()
        run.child.live = False  # the child exits with no report: the job ends failed
        for name, side in run.sides:
            self.assertTrue(until(lambda: (pane(side(), "running"), pane(side(), "done")) == ([], self.FAILED)), name)

    def test_second_start_is_busy_and_both_sides_keep_one_item(self):
        run = self.started()
        self.assertEqual(run.host._work.start("r").reason, "busy")
        self.assertEqual([pane(side(), "running") for _n, side in run.sides], [self.RUNNING] * 2)

    def test_ck10_remote_and_local_read_together_see_one_work_run(self):
        run = self.started()
        seen, problems = [], []

        def read():
            try:
                for _ in range(10):
                    seen.append([pane(side(), "running") for _n, side in run.sides])
            except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
                problems.append(repr(exc))

        workers = [threading.Thread(target=read) for _ in range(2)]  # two readers at once, remote and local each
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(30)
        self.assertEqual([], problems)
        self.assertEqual([[self.RUNNING] * 2] * 20, seen)

    def test_unpaired_remote_read_sees_no_work_run(self):
        run = self.started()
        bad = run.key[:-1] + ("1" if run.key[-1] == "0" else "0")
        for key in (bad, None):
            status, body = run.ask(req("GET", "/view?since=0", key=key))
            self.assertNotEqual(status, 200, key)
            self.assertNotIn(b"work_run", body)

    def test_no_window_command_starts_a_work_run(self):
        run = self.started()
        self.assertEqual([], [name for name in port.COMMANDS if "work" in name])  # no window or phone start
        self.assertEqual([j.kind for j in run.host._jobs.jobs()].count("work_run"), 1)
