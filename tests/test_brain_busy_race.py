"""BRAINBUSYRACE1: one brain turn at a time under a thread race, and the warm-task set under concurrent add/discard.

Fakes only: no process, no network, no live session; the clock is injected and frozen.
"""

from __future__ import annotations

import builtins
import io
import os
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from jarvis.brain_port import BrainPort, Failure, Reply
from jarvis.connectors import claude_code
from jarvis.connectors.claude_code import ClaudeCodeConnector
from jarvis.contracts import ActionScope, DataClassification, SessionState, Task
from tests.adversarial import HOSTILE_JSON, HOSTILE_TEXT, each
from tests.helpers import safe_cleanup
from tests.test_claude_connector import OAUTH_MAX_AUTH_STATUS, patch_oauth_environment
from tests.test_warmtask import Fake

THREADS = 16
HANG_GUARD = 30.0  # seconds; only stops a hung test, never asserted on


def _guard_io(case: unittest.TestCase) -> list[str]:
    """Record every path opened; sqlite3 cannot connect at all."""
    seen: list[str] = []

    def recorder(real):
        def opened(file, *args, **kwargs):
            seen.append(os.fsdecode(file) if isinstance(file, (str, bytes, os.PathLike)) else repr(file))
            return real(file, *args, **kwargs)
        return opened

    for target, real in (("builtins.open", builtins.open), ("io.open", io.open), ("os.open", os.open)):
        patcher = patch(target, new=recorder(real))
        patcher.start()
        case.addCleanup(patcher.stop)
    sqlite = patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect called"))
    sqlite.start()
    case.addCleanup(sqlite.stop)
    return seen


def _assert_no_protected_open(case: unittest.TestCase, seen: list[str]) -> None:
    for path in seen:
        parts = Path(path).parts
        case.assertFalse(Path(path).name == "jarvis.db" or ".jarvis" in parts
                         or Path(path).name.startswith(".env"), path)


def _run_threads(targets) -> list:
    """Start every target behind one Barrier; return hung threads and worker exceptions (empty = clean)."""
    barrier, errors = threading.Barrier(len(targets), timeout=HANG_GUARD), []

    def wrap(target):
        def body():
            try:
                barrier.wait()
                target()
            except BaseException as error:  # noqa: BLE001 - a worker error must reach the test
                errors.append(error)
        return body

    threads = [threading.Thread(target=wrap(target), daemon=True) for target in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(HANG_GUARD)
    return [thread.name for thread in threads if thread.is_alive()] + errors


class BrainBusyRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.opened = _guard_io(self)
        popen = patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen called"))
        self.popen = popen.start()
        self.addCleanup(popen.stop)
        self.calls: list[bytes] = []
        self.release = threading.Event()
        self.outcome = (0, b"ok", None, False)

    def tearDown(self) -> None:
        self.popen.assert_not_called()
        _assert_no_protected_open(self, self.opened)

    def runner(self, argv, stdin, timeout):
        self.calls.append(stdin)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def port(self, runner=None, argv_for=None) -> BrainPort:
        return BrainPort(runner or self.runner, argv_for or (lambda session, server: ["brain"]),
                         object(), {}, lambda: 100.0, 60.0, 100_000)

    def test_sixteen_threads_one_turn_rest_busy(self) -> None:
        results: queue.Queue = queue.Queue()

        def blocking(argv, stdin, timeout):
            self.calls.append(stdin)
            self.release.wait(HANG_GUARD)
            return (0, b"ok", None, False)

        port = self.port(runner=blocking)
        packets = ["hello"] + [str(text) for text in HOSTILE_TEXT]
        targets = [lambda p=packets[i % len(packets)]: results.put(port.ask(p)) for i in range(THREADS)]
        problems: list = []
        holder = threading.Thread(target=lambda: problems.extend(_run_threads(targets)), daemon=True)
        holder.start()
        try:
            # The winner holds the lock in the runner until every loser has returned.
            losers = [results.get(timeout=HANG_GUARD) for _ in range(THREADS - 1)]
        finally:
            self.release.set()
        winner = results.get(timeout=HANG_GUARD)
        holder.join(HANG_GUARD)
        self.assertFalse(holder.is_alive())
        self.assertEqual([], problems)
        self.assertEqual(["busy"] * (THREADS - 1), [type(r) is Failure and r.code for r in losers])
        self.assertIs(Reply, type(winner))
        self.assertEqual(1, len(self.calls))
        self.assertEqual(1, port.counters().turns)
        self.assertEqual(0, port.counters().failures)

    def test_lock_released_after_success(self) -> None:
        port = self.port()
        self.assertIs(Reply, type(port.ask("one")))
        self.assertIs(Reply, type(port.ask("two")))
        self.assertEqual(2, len(self.calls))

    def test_lock_released_after_runner_exception(self) -> None:
        port = self.port()
        self.outcome = RuntimeError("runner broke")
        self.assertEqual("runner_failed", port.ask("one").code)
        self.outcome = (0, b"ok", None, False)
        self.assertIs(Reply, type(port.ask("two")))

    def test_lock_released_after_argv_builder_exception(self) -> None:
        def broken(session, server):
            raise ValueError("builder broke")

        port = self.port(argv_for=broken)
        self.assertEqual("internal", port.ask("one").code)
        port._argv_for = lambda session, server: ["brain"]
        self.assertIs(Reply, type(port.ask("two")))

    def test_lock_released_after_hostile_runner_results(self) -> None:
        port = self.port()

        def check(value):
            self.outcome = value
            self.assertIs(Failure, type(port.ask("one")))
            self.outcome = (0, b"ok", None, False)
            self.assertIs(Reply, type(port.ask("two")))

        each(self, HOSTILE_JSON, check)


class WarmSetRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(safe_cleanup, temp)
        self.root = Path(temp.name).resolve()
        self.connector = ClaudeCodeConnector(
            allowed_roots=(self.root,), default_working_directory=self.root, max_budget_usd=1.0)
        self.connector._clock = lambda: 1000.0
        self.connector.warm_run = "run-1"
        for patcher in (
            patch_oauth_environment(),
            patch.object(ClaudeCodeConnector, "_argv0", return_value="C:/fake/bin/claude.exe"),
            patch.object(ClaudeCodeConnector, "_auth_config_fingerprint", return_value=((1, 100),)),
            patch.object(ClaudeCodeConnector, "_auth_status", return_value=OAUTH_MAX_AUTH_STATUS),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.processes: list[Fake] = []
        self.refused: list[list[str]] = []
        self.spawn_lock = threading.Lock()
        self.hold_first, self.held = 0, 0
        self.arrived, self.gate = threading.Semaphore(0), threading.Event()
        self.addCleanup(self.gate.set)  # never leave a held step hanging
        # Popen fails for anything but the scripted stream-json fake: a real process can never start.
        popen = patch("jarvis.connectors.claude_code.subprocess.Popen", side_effect=self.spawn)
        popen.start()
        self.addCleanup(popen.stop)
        self.addCleanup(claude_code.close_warm_task_processes)
        self.opened = _guard_io(self)
        self.assertEqual(set(), claude_code._WARM_TASK_PROCESSES)

    def tearDown(self) -> None:
        self.assertEqual([], self.refused)
        _assert_no_protected_open(self, self.opened)

    def spawn(self, args, **kwargs) -> Fake:
        args = list(args)
        if "--input-format" not in args or args[args.index("--input-format") + 1] != "stream-json":
            self.refused.append(args)
            raise AssertionError("subprocess.Popen called outside the warm fake")
        process = Fake(self, args)
        with self.spawn_lock:
            self.processes.append(process)
        return process

    def respond(self, process: Fake) -> None:
        # Fake.write calls this while the step owns a live process that is in the set.
        with self.spawn_lock:
            hold = self.held < self.hold_first
            self.held += hold
        if hold:
            self.arrived.release()
            self.gate.wait(HANG_GUARD)
        process.emit({"type": "system", "subtype": "init", "apiKeySource": "none",
                      "tools": [], "mcp_servers": [], "permissionMode": "plan", "model": "claude-test"})
        process.total += 0.01
        process.emit({"type": "result", "subtype": "success", "is_error": False, "result": "Plan ready",
                      "total_cost_usd": process.total, "usage": {"input_tokens": 10, "output_tokens": 4},
                      "modelUsage": {"claude-test": {}}})

    def step(self) -> None:
        self.connector.execute(Task(
            objective="Analyze without changing files", capability="code_planning",
            scope=ActionScope(action="analyze", target=str(self.root), destination="anthropic/claude-code",
                              data_classification=DataClassification.SENSITIVE),
            context={}), SessionState())

    def hold_steps(self, count: int) -> tuple[threading.Thread, list]:
        """Start ``count`` steps and return once each is held mid-turn with its process in the set."""
        self.hold_first, problems = count, []
        holder = threading.Thread(target=lambda: problems.extend(_run_threads([self.step] * count)), daemon=True)
        holder.start()
        for _ in range(count):
            self.assertTrue(self.arrived.acquire(timeout=HANG_GUARD))
        return holder, problems

    def finish(self, holder: threading.Thread, problems: list) -> None:
        """Release the held steps: each finds its process killed and reaps it a second time."""
        self.gate.set()
        holder.join(HANG_GUARD)
        self.assertFalse(holder.is_alive())
        self.assertEqual([], problems)
        self.connector.close_warm()
        claude_code.close_warm_task_processes()
        self.assertEqual(set(), claude_code._WARM_TASK_PROCESSES)
        self.assertEqual({}, self.connector._warm_tasks)
        self.assertEqual([], [p for p in self.processes if p.poll() is None])

    def test_concurrent_add_and_discard_leave_the_set_empty(self) -> None:
        # run-0 ends with its warm session kept, so end_warm_run/close_warm have a real process to discard.
        self.connector.warm_run = "run-0"
        self.step()
        seeded = self.connector._warm_tasks["run-0"].process
        self.connector.warm_run = "run-1"
        holder, problems = self.hold_steps(THREADS // 2)
        live = set(claude_code._WARM_TASK_PROCESSES)
        self.assertEqual(THREADS // 2 + 1, len(live))
        self.assertIn(seeded, live)
        # Discards through every public entry point race each other and fresh adds (ungated steps).
        discards = [lambda: self.connector.end_warm_run("run-0"), self.connector.close_warm,
                    claude_code.close_warm_task_processes, claude_code.close_warm_task_processes]
        self.assertEqual([], _run_threads(discards * 2 + [self.step] * 4))
        self.assertEqual(set(), live & claude_code._WARM_TASK_PROCESSES)
        self.assertEqual([], [p for p in live if p.poll() is None])
        self.finish(holder, problems)
        # Wave steps may reuse a session another wave step put back, so only held + seeded are certain.
        self.assertGreaterEqual(len(self.processes), THREADS // 2 + 1)

    def test_discard_of_an_unknown_run_or_twice_is_quiet(self) -> None:
        holder, problems = self.hold_steps(1)
        (seeded,) = claude_code._WARM_TASK_PROCESSES
        targets = ([lambda: self.connector.end_warm_run("no-such-run")] * (THREADS // 2)
                   + [claude_code.close_warm_task_processes] * (THREADS // 2))
        self.assertEqual([], _run_threads(targets))
        self.assertEqual(set(), claude_code._WARM_TASK_PROCESSES)
        self.assertEqual(-9, seeded.poll())
        self.finish(holder, problems)
