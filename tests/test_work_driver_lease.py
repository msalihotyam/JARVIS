"""DRIVERLEASE1: a fenced cross-process driver lease per work run (n6_lease file keyed by run_id).

Two builders with different boot ids over one temp DB and one temp lease dir stand for two
processes. Fake clock only; every path lives under tempfile.mkdtemp.
"""

from __future__ import annotations

import ast
import contextlib
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import memory, n6_lease, work_ports
from jarvis.memory import SQLiteMemoryStore
from jarvis.work_driver import RunState, WorkRun, drive
from jarvis.work_ledger import StepState, WorkLedgerError, WorkStep, step_key
from jarvis.work_ports import build_ports
from jarvis.write_stage import StageError, StageManager
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests.test_work_driver import CHECK, FakePorts, FakeWorker, result

RUN = "run1"
T0 = datetime(2026, 10, 1, tzinfo=timezone.utc)
TTL = timedelta(seconds=work_ports._DRIVER_TTL_S)


class DriverLeaseBase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.db = self.home / "work.db"
        self.lease_dir = self.home / "leases"
        self.now = T0
        self.store = SQLiteMemoryStore(self.db)
        self.step = WorkStep(RUN, step_key(RUN, 1, "one"), 1, "one", StepState.PENDING, T0)

    def clock(self):
        self.now += timedelta(seconds=1)
        return self.now

    def build(self, boot, *, lease_dir="default", run_id=RUN, lease_target=("a.txt", "b/"),
              checks=(("python", "-m", "unittest"),), **ports):
        caller = dict(worker=None, route=None, task=None, budget_exhausted=None,
                      lease=timedelta(minutes=5),
                      needs_input=None, verify_cwd=None, link_rescan=None)
        return build_ports(
            store=SQLiteMemoryStore(self.db), manager=StageManager(self.home / "stages"),
            target=self.home / "project", lease_target=lease_target, run_id=run_id, boot_id=boot,
            clock=self.clock, targets={"a.txt": "file"},
            jarvis_repo=False, checks=[list(argv) for argv in checks], base_result=None,
            locked_fixture_hash="a" * 64, fixture_hash=None, review=None, plan_hash="p" * 64,
            **{**caller, **ports},
            lease_dir=self.lease_dir if lease_dir == "default" else lease_dir)

    def rows(self):
        connection = sqlite3.connect(self.db)
        try:
            return connection.execute("SELECT * FROM work_lease ORDER BY lease_id").fetchall()
        finally:
            connection.close()

    def lease_file(self):
        return self.lease_dir / f"{RUN}.json"


class IsolationTests(DriverLeaseBase):
    def test_db_and_lease_dir_are_temp_only(self):
        temp = Path(tempfile.gettempdir()).resolve()
        for path in (self.db, self.lease_dir):
            self.assertTrue(path.resolve().is_relative_to(temp), path)
            self.assertNotIn("jarvis.db", path.parts)
            self.assertFalse(any(p.casefold() in {"data", ".jarvis", "n6"} for p in path.parts))
        self.build("boot-a").lease_claim(self.step)
        # the run's lease file and n6_lease's own lock beside it, nothing else
        self.assertTrue(self.lease_file().is_file())
        self.assertTrue(all(name.startswith(f"{RUN}.json") for name in os.listdir(self.lease_dir)))

    def test_schema_stays_ten_without_a_new_table_or_alter(self):
        self.assertEqual(memory.SCHEMA_VERSION, 10)
        source = Path(work_ports.__file__).read_text(encoding="utf-8").upper()
        for banned in ("CREATE TABLE", "ALTER ", "SUBPROCESS", "TIME.TIME", "DATETIME.NOW"):
            self.assertNotIn(banned, source)

    # DRIVERLEASE1-PS F2: every part of "no subprocess, network, model call or wall clock" is named here.
    def test_the_lease_cycle_makes_no_subprocess_network_model_or_wall_clock_call(self):
        refuse = mock.Mock(side_effect=AssertionError("outside call"))
        patches = [(subprocess, "Popen"), (socket, "socket"), (socket, "create_connection"),
                   (socket, "getaddrinfo"), (time, "time"), (time, "time_ns"), (os, "system")]
        with contextlib.ExitStack() as stack:
            for owner, name in patches:
                stack.enter_context(mock.patch.object(owner, name, refuse))
            first, second = self.build("boot-a"), self.build("boot-b")
            held = first.lease_claim(self.step)
            with self.assertRaises(n6_lease.Fenced):
                second.lease_claim(self.step)
            self.assertTrue(first.lease_check(held))
            self.assertTrue(first.lease_fenced(held, lambda: None))
            first.lease_release(self.step)
        refuse.assert_not_called()  # a suppressed refusal still counts

    def test_the_lease_modules_import_no_network_or_model_client(self):
        banned = ("socket", "ssl", "urllib", "http", "requests", "httpx", "anthropic", "openai",
                  "jarvis.providers", "jarvis.workers", "jarvis.codex", "jarvis.antigravity")
        for module in (work_ports, n6_lease):
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
                     for alias in node.names}
            names |= {".".join(filter(None, ("jarvis" if node.level else "", node.module, alias.name)))
                      for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                      for alias in node.names}
            for name in names:
                self.assertFalse(any(name == b or name.startswith(b + ".") for b in banned),
                                 (module.__name__, name))
            # dynamic imports and clock/shell calls the static import list cannot see
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in ("import_module", "__import__"):
                    first = node.args[0] if node.args else None
                    self.assertIn(getattr(first, "value", None), {"scripts.slice_precheck"},
                                  (module.__name__, ast.dump(node)))
                self.assertNotIn(name, {"now", "utcnow", "today", "time_ns", "perf_counter",
                                        "system", "startfile", "popen"}, module.__name__)


class RollbackTests(DriverLeaseBase):
    def test_none_keeps_todays_ports_and_writes_no_lease_file(self):
        ports = self.build("boot-a", lease_dir=None)
        self.assertFalse(hasattr(ports, "lease_fenced"))
        self.assertFalse(hasattr(ports, "lease_check"))
        claims = ports.lease_claim(self.step)
        self.assertIsInstance(claims, tuple)
        self.assertEqual(len(claims), 2)
        ports.lease_release(self.step)
        self.assertFalse(self.lease_dir.exists())

    def test_work_lease_alone_lets_both_boots_claim(self):
        # WORKRACEPIN1 flipped: without the driver lease a second boot reaps the first one's rows.
        first = self.build("boot-a", lease_dir=None)
        second = self.build("boot-b", lease_dir=None)
        self.assertTrue(first.lease_claim(self.step))
        self.assertTrue(second.lease_claim(self.step))

    def test_a_lease_dir_that_is_not_a_path_is_refused(self):
        with self.assertRaises(StageError):
            self.build("boot-a", lease_dir=str(self.lease_dir))


class RunIdTests(DriverLeaseBase):
    def test_hostile_run_ids_are_refused_before_any_file(self):
        hostile = [v for v in HOSTILE_PATH_PARTS + HOSTILE_TEXT
                   if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", v)]
        hostile += ["", "..", "a..b", "../x", "x/y", "x\\y", "a" * 129, None, 7]

        def check(value):
            with self.assertRaises(StageError):
                self.build("boot-a", run_id=value)
            self.assertFalse(self.lease_dir.exists())

        each(self, hostile, check)


class RaceTests(DriverLeaseBase):
    def test_two_processes_one_wins_and_the_loser_claims_no_target(self):
        first, second = self.build("boot-a"), self.build("boot-b")
        with mock.patch.object(time, "time", side_effect=AssertionError("wall clock")):
            held = first.lease_claim(self.step)
            self.assertIsInstance(held, n6_lease.Lease)
            self.assertEqual((held.owner, held.slice_id, held.epoch), ("boot-a", RUN, 1))
            before = self.rows()
            with self.assertRaises(n6_lease.Fenced):
                second.lease_claim(self.step)
            self.assertEqual(self.rows(), before)  # no target row for boot-b
            self.assertTrue(first.lease_check(held))

    def test_release_hands_over_at_the_next_epoch_and_fences_the_old_write(self):
        first, second = self.build("boot-a"), self.build("boot-b")
        old = first.lease_claim(self.step)
        first.lease_release(self.step)
        new = second.lease_claim(self.step)
        self.assertEqual((new.owner, new.epoch), ("boot-b", old.epoch + 1))
        writes = []
        self.assertFalse(first.lease_fenced(old, lambda: writes.append("stale")))
        self.assertFalse(first.lease_check(old))
        self.assertEqual(writes, [])
        self.assertTrue(second.lease_fenced(new, lambda: writes.append("live")))
        self.assertEqual(writes, ["live"])

    def test_expiry_hands_over_and_the_next_step_of_the_old_owner_is_fenced(self):
        first, second = self.build("boot-a"), self.build("boot-b")
        old = first.lease_claim(self.step)
        self.now += TTL + timedelta(seconds=1)
        new = second.lease_claim(self.step)  # a new boot reaps the stale target rows too
        self.assertEqual((new.owner, new.epoch), ("boot-b", old.epoch + 1))
        writes = []
        self.assertFalse(first.lease_fenced(old, lambda: writes.append("stale")))
        self.assertEqual(writes, [])
        before = self.rows()
        with self.assertRaises(n6_lease.Fenced):  # renew of the lost lease is refused
            first.lease_claim(self.step)
        self.assertEqual(self.rows(), before)

    def test_the_next_claim_renews_a_still_held_lease(self):
        ports = self.build("boot-a")
        held = ports.lease_claim(self.step)
        for name in ("a.txt", "b/"):  # the targets alone are given back, the driver lease stays
            self.store.release_work_lease(name, RUN, "boot-a", now=self.clock())
        renewed = ports.lease_claim(self.step)
        self.assertEqual(renewed.epoch, held.epoch)
        self.assertGreater(renewed.expires, held.expires)


class AllOrNothingTests(DriverLeaseBase):
    def test_a_refused_target_releases_the_driver_lease(self):
        self.store.claim_work_lease("b/", "other-run", "boot-a", now=self.clock(),
                                    lease=timedelta(minutes=5))
        ports = self.build("boot-a")
        with self.assertRaises(WorkLedgerError):
            ports.lease_claim(self.step)
        self.assertEqual(n6_lease.live_slices(self.lease_file(), self.clock().timestamp()),
                         frozenset())
        self.assertTrue(self.store.claim_work_lease("a.txt", "other-run", "boot-a",
                                                    now=self.clock(), lease=timedelta(minutes=5)))

    def test_release_gives_back_targets_then_the_driver_lease(self):
        ports = self.build("boot-a")
        ports.lease_claim(self.step)
        order = []  # F7: the order itself, not only the end state
        real_target, real_driver = SQLiteMemoryStore.release_work_lease, n6_lease.release

        def target(store, name, *args, **kwargs):
            order.append(name)
            return real_target(store, name, *args, **kwargs)

        def driver(*args, **kwargs):
            order.append("driver")
            return real_driver(*args, **kwargs)

        with mock.patch.object(SQLiteMemoryStore, "release_work_lease", target), \
                mock.patch.object(n6_lease, "release", driver):
            ports.lease_release(self.step)
        self.assertEqual(order, ["a.txt", "b/", "driver"])
        self.assertEqual(n6_lease.live_slices(self.lease_file(), self.clock().timestamp()),
                         frozenset())
        for name in ("a.txt", "b/"):
            self.assertTrue(self.store.claim_work_lease(name, "other-run", "boot-a",
                                                        now=self.clock(), lease=timedelta(minutes=5)))


class CorruptFileTests(DriverLeaseBase):
    def test_a_corrupt_lease_file_fences_and_is_never_taken_over(self):
        for garbage in (b"{not json", b"", b'{"owner": 1}', b"\xff\xfe"):
            with self.subTest(garbage=garbage):
                self.lease_dir.mkdir(exist_ok=True)
                self.lease_file().write_bytes(garbage)
                before = self.rows() if self.db.exists() else []
                with self.assertRaises(n6_lease.Fenced):
                    self.build("boot-a").lease_claim(self.step)
                self.assertEqual(self.lease_file().read_bytes(), garbage)
                self.assertEqual(self.rows(), before)

    def test_an_unreadable_lease_file_fences(self):
        self.lease_file().mkdir(parents=True)  # a directory where the file should be: unreadable
        with self.assertRaises(n6_lease.Fenced):
            self.build("boot-a").lease_claim(self.step)
        self.assertTrue(self.lease_file().is_dir())


class SlowWorker(FakeWorker):
    """Each call blocks 250 fake seconds: the step outlives one 300 s driver TTL (F1)."""

    def __init__(self, case):
        super().__init__([], [result()])
        self.case = case

    def start(self, task):
        self.case.now += timedelta(seconds=250)
        return super().start(task)

    def collect(self, run_id):
        self.case.now += timedelta(seconds=250)
        return super().collect(run_id)


class DriverRenewTests(DriverLeaseBase):
    def test_a_lone_driver_keeps_its_lease_across_a_long_step(self):
        fake, slow = FakePorts({}), SlowWorker(self)
        ports = self.build("boot-a", lease=timedelta(minutes=15),
                           worker=lambda name: slow, route=fake.route, task=fake.task,
                           budget_exhausted=lambda: False, verify_cwd=lambda *a: None,
                           link_rescan=lambda *a: [], needs_input=fake.needs_input)
        # Only the lease ports and the worker stay real; git, store and stage ports are fakes.
        for name in (*FakePorts.DEFAULTS, "append_event", "notify", "boot_scan", "boot_record",
                     "boot_resume", "root_cause", "gate_findings"):
            if name not in ("budget_exhausted", "verify_cwd", "link_rescan"):
                setattr(ports, name, getattr(fake, name))
        with mock.patch.object(work_ports, "_DRIVER_TTL_S", 300.0):
            _, (step,) = drive(WorkRun(RUN, RunState.BUILDING, T0, T0), [self.step], ports)
        self.assertIs(step.state, StepState.ACCEPTED)
        self.assertEqual(len(slow.tasks), 1)
        # released at the end: another owner can take the run at once
        self.assertIsNotNone(n6_lease.acquire(self.lease_file(), "boot-b", RUN, 60.0,
                                              self.clock().timestamp()))


class ScopeFenceTests(DriverLeaseBase):
    def test_a_stale_scope_check_never_touches_the_judged_ref(self):
        first = self.build("boot-a")
        first.lease_claim(self.step)
        self.now += TTL + timedelta(seconds=1)
        self.build("boot-b").lease_claim(self.step)
        with mock.patch.object(work_ports, "_identity", return_value=(RUN, "one")), \
                mock.patch.object(work_ports, "_git") as git:
            with self.assertRaises(n6_lease.Fenced):
                first.scope_check(mock.Mock())
        git.assert_not_called()

    def test_a_live_scope_check_writes_the_ref_under_the_fence(self):
        ports = self.build("boot-a")
        ports.lease_claim(self.step)
        with mock.patch.object(work_ports, "_identity", return_value=(RUN, "one")), \
                mock.patch.object(work_ports, "_git") as git, \
                mock.patch.object(n6_lease, "fenced", wraps=n6_lease.fenced) as fenced:
            with contextlib.suppress(Exception):  # the stub stage stops it after the delete
                ports.scope_check(mock.Mock())
        git.assert_called_once()
        self.assertEqual(fenced.call_count, 1)

    def test_a_takeover_during_the_import_fences_the_judged_ref_update(self):
        # PSFIX F2: the second pin write (update-ref of the judged ref) must keep its own fence.
        ports = self.build("boot-a")
        ports.lease_claim(self.step)

        def take_over(*_args):
            self.now += TTL + timedelta(seconds=1)
            self.build("boot-b").lease_claim(self.step)

        with mock.patch.object(work_ports, "_identity", return_value=(RUN, "one")), \
                mock.patch.object(work_ports, "_git") as git, \
                mock.patch.object(StageManager, "_validate"), \
                mock.patch.object(StageManager, "_claim", return_value="c" * 40), \
                mock.patch.object(work_ports.stage_git, "import_commit", side_effect=take_over) as imp, \
                self.assertRaises(n6_lease.Fenced):
            ports.scope_check(mock.Mock())
        imp.assert_called_once()
        lines = [call.kwargs.get("input") for call in git.call_args_list]
        self.assertEqual(lines, [f"delete refs/jarvis/judged/{RUN}/one\n".encode()])


class ClaimGapTests(DriverLeaseBase):
    def test_a_claimant_stalled_past_the_ttl_rolls_back(self):
        first = self.build("boot-a")
        real, stalled = SQLiteMemoryStore.claim_work_lease, []

        def stall(store, name, *args, **kwargs):
            got = real(store, name, *args, **kwargs)
            if not stalled:  # the claimant sleeps past the TTL; a successor takes the run
                stalled.append(name)
                self.now += TTL + timedelta(seconds=1)
                self.assertIsNotNone(n6_lease.acquire(
                    self.lease_file(), "boot-b", RUN, work_ports._DRIVER_TTL_S,
                    self.clock().timestamp()))
            return got

        with mock.patch.object(SQLiteMemoryStore, "claim_work_lease", stall):
            with self.assertRaises(n6_lease.Fenced):
                first.lease_claim(self.step)
        self.assertEqual(n6_lease.live_slices(self.lease_file(), self.clock().timestamp()),
                         frozenset({RUN}))


class ReleaseRefusalTests(DriverLeaseBase):
    def test_a_refused_release_keeps_the_token_and_says_so(self):
        ports = self.build("boot-a")
        ports.lease_claim(self.step)
        with mock.patch.object(n6_lease, "release", return_value=False) as release, \
                mock.patch.object(work_ports.time, "sleep"):
            with self.assertRaises(n6_lease.Fenced):
                ports.lease_release(self.step)
        self.assertEqual(release.call_count, work_ports._LOCK_TRIES)
        # the token is kept, not silently dropped: the run still shows live
        self.assertEqual(n6_lease.live_slices(self.lease_file(), self.clock().timestamp()),
                         frozenset({RUN}))
        # PSFIX F3: the same builder still holds the token: its next claim renews it (no fresh
        # acquire; the targets went back above) and its release then gives the run back
        with mock.patch.object(n6_lease, "acquire", wraps=n6_lease.acquire) as acquire:
            ports.lease_claim(self.step)
        acquire.assert_not_called()
        ports.lease_release(self.step)
        self.assertEqual(n6_lease.live_slices(self.lease_file(), self.clock().timestamp()),
                         frozenset())


class Boot(str):
    pass


class BootIdTests(DriverLeaseBase):
    # PSFIX F1: a bad owner persisted in the lease file would refuse every later claim of the run.
    def test_a_bad_boot_id_is_refused_before_any_lease(self):
        bad = [None, 7, 0, True, b"boot-a", "", Boot("boot-a"), ["boot-a"]]
        for lease_dir in ("default", None):
            for value in bad:
                with self.subTest(lease_dir=lease_dir, boot=repr(value)):
                    with self.assertRaises(StageError):
                        self.build(value, lease_dir=lease_dir)
                    self.assertFalse(self.lease_dir.exists())
                    self.assertEqual(self.rows(), [])

    def test_a_good_boot_id_still_claims_and_releases(self):
        ports = self.build("boot-a")
        ports.lease_claim(self.step)
        self.assertEqual(n6_lease.live_slices(self.lease_file(), self.clock().timestamp()),
                         frozenset({RUN}))
        ports.lease_release(self.step)
        self.assertEqual(n6_lease.live_slices(self.lease_file(), self.clock().timestamp()),
                         frozenset())


class LeaseDirErrorTests(DriverLeaseBase):
    def test_a_lease_dir_that_is_a_file_is_a_typed_refusal(self):
        self.lease_dir.write_bytes(b"")
        before = self.rows() if self.db.exists() else []
        with self.assertRaises(n6_lease.Fenced):
            self.build("boot-a").lease_claim(self.step)
        self.assertEqual(self.rows() if self.db.exists() else [], before)
        self.assertTrue(self.lease_dir.is_file())

    def test_a_lock_error_in_the_fence_is_typed_but_a_write_error_is_not(self):
        ports = self.build("boot-a")
        held = ports.lease_claim(self.step)
        with mock.patch.object(n6_lease, "fenced", side_effect=PermissionError("lock")):
            with self.assertRaises(n6_lease.Fenced):
                ports.lease_fenced(held, lambda: None)

        def broken():
            raise OSError("disk")
        with self.assertRaises(OSError) as caught:
            ports.lease_fenced(held, broken)
        self.assertNotIsInstance(caught.exception, n6_lease.Fenced)


class ContentionTests(DriverLeaseBase):
    def test_momentary_lock_contention_is_retried(self):
        ports = self.build("boot-a")
        held = ports.lease_claim(self.step)
        real, calls, wrote = n6_lease.fenced, [], []

        def flaky(*args):
            calls.append(1)
            return False if len(calls) == 1 else real(*args)

        with mock.patch.object(n6_lease, "fenced", flaky), \
                mock.patch.object(work_ports.time, "sleep"):
            self.assertTrue(ports.lease_fenced(held, lambda: wrote.append(1)))
        self.assertEqual((len(calls), wrote), (2, [1]))

    def test_a_stale_epoch_is_not_retried(self):
        first = self.build("boot-a")
        held = first.lease_claim(self.step)
        self.now += TTL + timedelta(seconds=1)
        self.build("boot-b").lease_claim(self.step)
        with mock.patch.object(n6_lease, "fenced", wraps=n6_lease.fenced) as fenced:
            self.assertFalse(first.lease_fenced(held, lambda: None))
        self.assertEqual(fenced.call_count, 1)


def _real_run_checks():
    """Keep run_checks real past its git export: the judged pin and the export are stubbed."""
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch.object(work_ports, "_identity", return_value=(RUN, "one")))
    stack.enter_context(mock.patch.object(work_ports, "_git", return_value=b"c" * 40))
    stack.enter_context(mock.patch.object(work_ports.stage_git, "export_commit"))
    return stack


class RunChecksRenewTests(DriverLeaseBase):
    """PSFIX2 F1: the driver lease is renewed per check, so a batch may outlast one TTL."""

    def slow_check(self, argv, stage, jarvis_repo):
        self.now += timedelta(seconds=250)
        return CHECK

    def test_a_check_batch_past_the_ttl_keeps_the_lease_through_drive(self):
        # A quick worker: the 15 min target leases (D1b) must outlast the 750 s of checks.
        fake, quick = FakePorts({}), FakeWorker([], [result()])
        ports = self.build("boot-a", lease=timedelta(minutes=15), checks=[("python", "-V")] * 3,
                           run_check=self.slow_check,
                           worker=lambda name: quick, route=fake.route, task=fake.task,
                           budget_exhausted=lambda: False, verify_cwd=lambda *a: None,
                           link_rescan=lambda *a: [], needs_input=fake.needs_input)
        # run_checks, the lease ports and the worker stay real; the rest are fakes.
        for name in (*FakePorts.DEFAULTS, "append_event", "notify", "boot_scan", "boot_record",
                     "boot_resume", "root_cause", "gate_findings"):
            if name not in ("budget_exhausted", "verify_cwd", "link_rescan", "run_checks"):
                setattr(ports, name, getattr(fake, name))
        with mock.patch.object(work_ports, "_DRIVER_TTL_S", 300.0), _real_run_checks():
            _, (step,) = drive(WorkRun(RUN, RunState.BUILDING, T0, T0), [self.step], ports)
        self.assertIs(step.state, StepState.ACCEPTED)
        self.assertIn(("evidence",), fake.log)

    def test_each_check_is_renewed_before_and_after(self):
        ports = self.build("boot-a", checks=[("python", "-V")] * 3, run_check=self.slow_check)
        held = ports.lease_claim(self.step)
        with mock.patch.object(work_ports, "_DRIVER_TTL_S", 300.0), _real_run_checks(), \
                mock.patch.object(n6_lease, "renew", wraps=n6_lease.renew) as renew:
            self.assertEqual(len(ports.run_checks(mock.Mock())), 3)
        self.assertEqual(renew.call_count, 2 + 2 * 3)  # around the port, then around each check
        self.assertTrue(ports.lease_check(held))

    def test_no_driver_lease_runs_the_checks_without_renewal(self):
        ports = self.build("boot-a", lease_dir=None, checks=[("python", "-V")] * 2,
                           run_check=self.slow_check)
        with _real_run_checks(), mock.patch.object(n6_lease, "renew") as renew:
            self.assertEqual(len(ports.run_checks(mock.Mock())), 2)
        renew.assert_not_called()


class RenewContentionTests(DriverLeaseBase):
    """PSFIX2 F2: a contended renew is retried; a still-current token is never dropped."""

    def flaky(self, fails):
        real, calls = n6_lease.renew, []

        def renew(*args):
            calls.append(1)
            return None if len(calls) <= fails else real(*args)
        return mock.patch.object(n6_lease, "renew", renew), calls

    def reclaimable(self):
        # A claimed builder whose target leases are given back: only its driver lease stays.
        ports = self.build("boot-a")
        ports.lease_claim(self.step)
        for name in ("a.txt", "b/"):
            self.store.release_work_lease(name, RUN, "boot-a", now=self.clock())
        return ports

    def test_a_contended_renew_in_a_claim_is_retried(self):
        ports = self.reclaimable()
        patch, calls = self.flaky(1)
        with patch, mock.patch.object(work_ports.time, "sleep") as sleep:
            again = ports.lease_claim(self.step)
        self.assertEqual((len(calls), sleep.call_count), (2, 1))
        self.assertTrue(ports.lease_check(again))

    def test_a_still_current_token_survives_a_refused_renew(self):
        ports = self.reclaimable()
        patch, calls = self.flaky(99)
        with patch, mock.patch.object(work_ports.time, "sleep"):
            with self.assertRaises(n6_lease.Fenced):
                ports.lease_claim(self.step)
        self.assertEqual(len(calls), work_ports._LOCK_TRIES)
        # kept: the next claim renews the same lease instead of being fenced out by it
        self.assertTrue(ports.lease_check(ports.lease_claim(self.step)))

    def test_keep_retries_a_contended_renew(self):
        ports = self.build("boot-a", run_check=lambda *a, **k: CHECK)
        ports.lease_claim(self.step)
        patch, calls = self.flaky(1)
        with _real_run_checks(), patch, mock.patch.object(work_ports.time, "sleep") as sleep:
            ports.run_checks(mock.Mock())
        self.assertEqual((len(calls), sleep.call_count), (2 + 2 + 1, 1))

    def test_a_stale_epoch_is_not_retried_and_drops_the_token(self):
        first = self.build("boot-a")
        first.lease_claim(self.step)
        self.now += TTL + timedelta(seconds=1)
        self.build("boot-b").lease_claim(self.step)
        with mock.patch.object(n6_lease, "renew", wraps=n6_lease.renew) as renew, \
                mock.patch.object(work_ports.time, "sleep") as sleep:
            with self.assertRaises(n6_lease.Fenced):
                first.lease_claim(self.step)
            with self.assertRaises(n6_lease.Fenced):
                first.lease_claim(self.step)  # dropped: this one tries acquire, not renew
        self.assertEqual((renew.call_count, sleep.call_count), (1, 0))


# DRIVERLEASE1-PSFIX2-PS: the PSFIX3 findings are CI type-gate errors (basedpyright is not installed
# locally), so each one is pinned on the source of build_ports with the stdlib ast module.
def _build_ports_node(source):
    tree = ast.parse(source)
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build_ports")


def refused_params_not_object(source):
    """F1: params build_ports refuses with `not isinstance(p, ...)` but annotates narrower than object."""
    fn = _build_ports_node(source)
    guards = [n.operand for n in ast.walk(fn) if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not)]
    guards += [n.test for n in ast.walk(fn) if isinstance(n, ast.Assert)]
    refused = {c.args[0].id for g in guards for c in ast.walk(g)
               if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "isinstance"
               and c.args and isinstance(c.args[0], ast.Name)}
    params = {a.arg: a.annotation for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs}
    return sorted(p for p in refused & params.keys()
                  if not (isinstance(params[p], ast.Name) and params[p].id == "object"))


def bare_optional_lease_args(source):
    """F2: lines where an n6_lease function gets the Optional `driver` without a cast."""
    tree = ast.parse(source)
    imported = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                and (n.module or "").endswith("n6_lease") for a in n.names}

    def lease_call(f):
        return ((isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "n6_lease")
                or (isinstance(f, ast.Name) and f.id in imported))

    def uncast_driver(arg):
        return not (isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name) and arg.func.id == "cast") \
            and any(isinstance(x, ast.Name) and x.id == "driver" for x in ast.walk(arg))
    return sorted(n.lineno for n in ast.walk(_build_ports_node(source))
                  if isinstance(n, ast.Call) and lease_call(n.func)
                  and any(uncast_driver(a) for a in [*n.args, *(k.value for k in n.keywords)]))


def untyped_lambdas(source):
    """F3: a lambda or def with untyped *args/**kwargs, or any lambda handed to _renewing."""
    tree = ast.parse(source)
    wrapped = {id(a) for n in ast.walk(tree) if isinstance(n, ast.Call)
               and isinstance(n.func, ast.Name) and n.func.id == "_renewing"
               for a in [*n.args, *(k.value for k in n.keywords)]}
    def star(s):
        return s is not None and s.annotation is None
    return sorted(n.lineno for n in ast.walk(tree)
                  if isinstance(n, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef))
                  and (star(n.args.vararg) or star(n.args.kwarg)
                       or (isinstance(n, ast.Lambda) and id(n) in wrapped)))


class TypeGateFixTests(DriverLeaseBase):
    def setUp(self):
        super().setUp()
        self.source = Path(work_ports.__file__).read_text(encoding="utf-8")

    def test_f1_every_runtime_refused_param_is_annotated_object(self):
        self.assertEqual(refused_params_not_object(self.source), [])
        # the refusal the object annotation keeps reachable still holds at runtime
        for bad in (str(self.lease_dir), os.fsencode(self.lease_dir), 0, False):
            with self.subTest(bad=type(bad).__name__), self.assertRaises(StageError):
                self.build("boot-a", lease_dir=bad)

    def test_f2_no_n6_lease_call_gets_the_optional_driver_bare(self):
        self.assertEqual(bare_optional_lease_args(self.source), [])
        # the cast is safe: without a lease dir the fence port is never exposed
        ports = self.build("boot-a", lease_dir=None)
        self.assertFalse(hasattr(ports, "lease_fenced"))
        self.assertTrue(hasattr(self.build("boot-b"), "lease_fenced"))

    def test_f3_no_untyped_lambda_wraps_a_port(self):
        self.assertEqual(untyped_lambdas(self.source), [])

    def test_the_checks_catch_each_pre_fix_shape(self):
        old = ("def build_ports(*, run_id: object, lease_dir: Path | None = None):\n"
               "    if not isinstance(lease_dir, PurePath): pass\n"
               "    def f(): return n6_lease.fenced(driver, 1, now=driver)\n"
               "    w = _renewing(lambda *a, **k: _Kept(worker(*a, **k), keep), keep)\n"
               "    v = _renewing(lambda: 1, keep)\n")
        self.assertEqual(refused_params_not_object(old), ["lease_dir"])
        self.assertEqual(bare_optional_lease_args(old), [3])
        self.assertEqual(untyped_lambdas(old), [4, 5])
        for kind in ("lease_dir: Any = None", "lease_dir: PurePath | None = None", "lease_dir=None"):
            with self.subTest(kind=kind):
                variant = old.replace("lease_dir: Path | None = None", kind)
                self.assertEqual(refused_params_not_object(variant), ["lease_dir"])

    def test_the_checks_catch_the_probe_variants(self):
        f1 = ("def build_ports(*, lease_dir: Path | None = None):\n"
              "    if not (isinstance(lease_dir, PurePath) or lease_dir is None): pass\n")
        self.assertEqual(refused_params_not_object(f1), ["lease_dir"])
        self.assertEqual(refused_params_not_object(f1.replace("*, ", "").replace("):\n", ", /):\n", 1)),
                         ["lease_dir"])
        self.assertEqual(refused_params_not_object(
            "def build_ports(*, lease_dir: Path | None = None):\n    assert isinstance(lease_dir, PurePath)\n"),
            ["lease_dir"])
        f2 = ("from jarvis.n6_lease import fenced\n"
              "def build_ports(*, run_id: object):\n"
              "    fenced(driver, 1)\n"
              "    n6_lease.fenced(driver if driver else d, 1)\n"
              "    n6_lease.fenced(cast(Path, driver), 1)\n")
        self.assertEqual(bare_optional_lease_args(f2), [3, 4])
        f3 = ("def w(*a, **k): pass\n"
              "def ok(*a: object, **k: object) -> object: pass\n"
              "v = _renewing(fn=lambda: 1, keep=k)\n")
        self.assertEqual(untyped_lambdas(f3), [1, 3])


if __name__ == "__main__":
    unittest.main()
