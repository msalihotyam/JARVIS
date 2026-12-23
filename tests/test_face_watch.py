"""SVCWATCH1: the service watcher - restart policy, Ctrl+C, watch.json, static and race negatives.

Fake runner / clock / sleep only: no real process, no network, TEMP roots only (launch.ROOT patched).
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import runpy
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis.face import launch, watch  # noqa: E402
from jarvis import run_registry  # noqa: E402
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each, narrow_stdout  # noqa: E402

FACE = Path(watch.__file__).resolve().parent
SRC = Path(watch.__file__).read_text(encoding="utf-8")
AT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
CRASH = 1
_SEEN: list[str] = []
_ROOT = [""]  # recording is on while this holds the TEMP root under test


def _audit(event: str, args: tuple) -> None:
    root = _ROOT[0]
    if not root:
        return
    if event == "open":
        path, mode = str(args[0]), str(args[1] or "")
        if any(s in path.lower() for s in ("jarvis.db", ".env", ".jarvis", "conversation")) or (
                any(c in mode for c in "wax+") and not path.startswith(root)):
            _SEEN.append(f"open {path!r} {mode!r}")
    elif event in ("os.mkdir", "os.replace", "os.remove", "os.rename", "os.rmdir"):
        paths = [str(a) for a in args[:2] if isinstance(a, (str, bytes, os.PathLike))]
        if not all(p.startswith(root) for p in paths):
            _SEEN.append(f"{event} {paths!r}")
    elif event.split(".")[0] in ("socket", "subprocess", "winreg") or event in ("os.kill", "os.system", "os.startfile"):
        _SEEN.append(event)


sys.addaudithook(_audit)


class Proc:
    """poll() walks codes (the last one repeats; None = still running); kill/terminate are recorded."""

    def __init__(self, *codes):
        self.codes, self.stopped = list(codes), []

    def poll(self):
        code = self.codes.pop(0) if len(self.codes) > 1 else self.codes[0]
        if isinstance(code, Exception):
            raise code
        return code

    def kill(self):
        self.stopped.append("kill")

    def terminate(self):
        self.stopped.append("terminate")


class Rig:
    """Fake runner (one Proc or exception per start), clock and sleep; on_sleep(rig) runs inside sleep."""

    def __init__(self, procs, lived=0.0, on_sleep=None):
        self.procs, self.lived, self.on_sleep = list(procs), lived, on_sleep
        self.started, self.slept, self.now, self.given = [], [], 0.0, []

    def runner(self, argv):
        self.started.append(list(argv))
        self.now += self.lived  # how long this service ran before it exits
        proc = self.procs.pop(0)
        if isinstance(proc, Exception):
            raise proc
        self.given.append(proc)
        return proc

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep(self)


def ctrl_c(name="SIGINT"):
    """A fake sleep hook that delivers the console signal once, through the watcher's own handler."""
    sig = getattr(signal, name)
    fired = []

    def hook(rig):
        if not fired:
            fired.append(rig.now)
            signal.getsignal(sig)(sig, None)
    return hook, fired


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.assertTrue(str(self.root).startswith(str(Path(tempfile.gettempdir()).resolve())))
        patcher = mock.patch.object(launch, "ROOT", self.root)  # never the repo root, so never the real talk/
        patcher.start()
        self.addCleanup(patcher.stop)
        self.child = [sys.executable, "-m", "jarvis.face.service_host", "--root", str(self.root)]
        self.state_file = self.root / "talk" / "state" / "watch.json"
        self.run_regs = []

        def _register(root, kind, **_kw):
            self.run_regs.append((root, kind))
            return run_registry.Ok()
        run_patch = mock.patch.object(run_registry, "register", side_effect=_register)
        self.run_reg = run_patch.start()
        self.addCleanup(run_patch.stop)

    def go(self, rig, argv=None):
        out = io.StringIO()
        handlers = {s: signal.getsignal(s) for s in self.sigs()}
        _SEEN.clear()
        _ROOT[0] = str(self.root)
        try:
            with contextlib.redirect_stdout(out):
                code = watch.main(["--root", str(self.root)] if argv is None else argv, runner=rig.runner,
                                  clock=rig.clock, sleep=rig.sleep)
        finally:
            _ROOT[0] = ""
        self.assertEqual(_SEEN, [])  # no db / env / ~/.jarvis / log, no write outside R, no process, no socket
        self.assertEqual({s: signal.getsignal(s) for s in self.sigs()}, handlers)  # restored
        self.assertTrue(all(p.stopped == [] for p in rig.given))  # never kills or terminates
        return code, out.getvalue()

    @staticmethod
    def sigs():
        return [getattr(signal, n) for n in ("SIGINT", "SIGBREAK") if hasattr(signal, n)]

    def state(self):
        raw = self.state_file.read_bytes()
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(set(body), {"version", "state", "restarts", "last_code"})
        self.assertEqual(body["version"], 1)
        self.assertIn(body["state"], ("running", "stopped", "gave_up", "start_failure"))
        self.assertTrue(body["last_code"] is None or type(body["last_code"]) is int)
        self.assertLessEqual(len(body["restarts"]), 10)
        for row in body["restarts"]:
            self.assertEqual(set(row), {"at", "code"})
            self.assertRegex(row["at"], AT)
            self.assertIs(type(row["code"]), int)
        return body


class WatchTests(Base):
    def test_exit_0_3_and_2_never_restart(self):
        for code, state in ((0, "stopped"), (3, "stopped"), (2, "start_failure")):
            with self.subTest(code=code):
                rig = Rig([Proc(code)])
                self.assertEqual(self.go(rig), (code, ""))
                self.assertEqual(rig.started, [self.child])
                self.assertEqual(rig.slept, [])
                body = self.state()
                self.assertEqual((body["state"], body["restarts"], body["last_code"]), (state, [], code))

    def test_three_crashes_inside_the_window_give_up_with_exit_4(self):
        rig = Rig([Proc(CRASH) for _ in range(4)])
        code, out = self.go(rig)
        self.assertEqual(code, 4)
        self.assertEqual(out.splitlines(), [watch.RESTARTED.format(n, CRASH) for n in (1, 2, 3)] + [watch.GAVE_UP_LINE])
        self.assertEqual(out.splitlines()[0], "servis yeniden başlatıldı (1/3, kod 1)")
        self.assertEqual(watch.GAVE_UP_LINE, "servis durdu: 10 dakikada 3 çökme")
        self.assertEqual(rig.started, [self.child] * 4)
        body = self.state()
        self.assertEqual((body["state"], len(body["restarts"]), body["last_code"]), ("gave_up", 3, CRASH))
        self.assertEqual((watch.MAX_RESTARTS, watch.WINDOW_S, watch.RESTART_DELAY_S), (3, 600.0, 2.0))

    def test_crashes_spread_over_more_than_the_window_keep_restarting(self):
        rig = Rig([Proc(CRASH) for _ in range(12)] + [Proc(0)], lived=250.0)  # each service lives 250 s
        code, out = self.go(rig)
        self.assertEqual(code, 0)
        self.assertEqual(len(rig.started), 13)
        self.assertNotIn(watch.GAVE_UP_LINE, out)
        self.assertEqual(len(out.splitlines()), 12)
        body = self.state()
        self.assertEqual((body["state"], len(body["restarts"]), body["last_code"]), ("stopped", 10, 0))

    def test_a_spawn_failure_first_or_on_restart_ends_with_start_failure(self):
        for procs, started, last in (([OSError("x")], 1, None), ([Proc(CRASH), OSError("x")], 2, CRASH)):
            with self.subTest(started=started):
                rig = Rig(procs)
                self.assertEqual(self.go(rig), (2, ""))
                self.assertEqual(len(rig.started), started)
                body = self.state()
                self.assertEqual((body["state"], body["last_code"]), ("start_failure", last))

    def test_a_failed_state_write_never_stops_supervising(self):
        (self.root / "talk").mkdir()
        (self.root / "talk" / "state").write_bytes(b"x")  # a file where the folder should be
        rig = Rig([Proc(CRASH), Proc(0)])
        code, out = self.go(rig)
        self.assertEqual(code, 0)
        self.assertEqual(rig.started, [self.child] * 2)
        self.assertEqual(out.splitlines(), [watch.WRITE_FAILED.format(1), watch.RESTARTED.format(1, CRASH),
                                            watch.WRITE_FAILED.format(2), watch.WRITE_FAILED.format(3)])
        self.assertEqual((self.root / "talk" / "state").read_bytes(), b"x")

    def test_root_is_parsed_and_refused_like_the_launcher(self):
        def check(value):
            rig = Rig([])
            code, out = self.go(rig, ["--root", value])
            self.assertEqual(code, 2)
            self.assertEqual(rig.started, [])
            self.assertTrue(out.startswith("izleyici başlamadı: "))
            self.assertFalse(self.state_file.exists())
        each(self, HOSTILE_TEXT, check)
        each(self, HOSTILE_PATH_PARTS, check)
        for argv in (["--root"], [str(self.root)], ["--x", str(self.root)], ["--root", str(self.root), "x"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.go(Rig([]), argv), (2, watch.REFUSED.format("argv") + "\n"))

    def test_running_the_module_exits_with_mains_code(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["watch", "--x"]), contextlib.redirect_stdout(out), \
                self.assertRaises(SystemExit) as raised:
            runpy.run_module("jarvis.face.watch", run_name="__main__")
        self.assertEqual((raised.exception.code, out.getvalue()), (2, watch.REFUSED.format("argv") + "\n"))

    def test_hostile_poll_values_stay_inside_the_policy_and_the_schema(self):
        def check(value):
            rig = Rig([Proc(value, 0), Proc(0)])
            code, _ = self.go(rig)
            self.assertIn(code, (0, 2, 3))
            self.assertIs(type(self.state()["last_code"]), int)
        each(self, list(HOSTILE_NUMBERS) + [OSError("poll"), "1", None], check)

    def test_a_console_that_cannot_encode_the_line_still_gets_it(self):
        rig = Rig([Proc(CRASH), Proc(0)])
        with narrow_stdout():
            code = watch.main(["--root", str(self.root)], runner=rig.runner, clock=rig.clock, sleep=rig.sleep)
        self.assertEqual((code, len(rig.started)), (0, 2))


class RegistryTests(Base):
    def test_registers_once_as_watch(self):
        self.assertEqual(self.go(Rig([Proc(0)])), (0, ""))
        self.assertEqual([k for _, k in self.run_regs], ["watch"])
        self.assertEqual(type(self.root)(self.run_regs[0][0]).resolve(), self.root.resolve())

    def test_failing_register_does_not_stop_main(self):
        self.run_reg.side_effect = lambda root, kind, **_kw: run_registry.Refused("io")
        code, out = self.go(Rig([Proc(0)]))
        self.assertEqual((code, self.run_reg.call_count), (0, 1))
        self.assertIn("run_registry: io", out)


class SignalTests(Base):
    def test_ctrl_c_during_the_restart_delay_means_no_restart(self):
        for name in [n for n in ("SIGINT", "SIGBREAK") if hasattr(signal, n)]:
            with self.subTest(signal=name):
                hook, fired = ctrl_c(name)
                rig = Rig([Proc(CRASH), Proc(0)], on_sleep=hook)
                self.assertEqual(self.go(rig), (CRASH, ""))
                self.assertEqual(len(fired), 1)
                self.assertEqual(rig.started, [self.child])
                self.assertEqual(rig.slept, [watch.POLL_S])  # the delay was cut short at its first step
                body = self.state()
                self.assertEqual((body["state"], body["restarts"], body["last_code"]), ("stopped", [], CRASH))

    def test_ctrl_c_that_reaches_the_child_first_is_not_a_crash(self):
        hook, _ = ctrl_c()
        rig = Rig([Proc(None, None, 3221225786), Proc(0)], on_sleep=hook)
        self.assertEqual(self.go(rig), (3221225786, ""))
        self.assertEqual(rig.started, [self.child])
        self.assertEqual(self.state()["state"], "stopped")

    def test_stop_wins_over_give_up(self):
        for name in [n for n in ("SIGINT", "SIGBREAK") if hasattr(signal, n)]:
            with self.subTest(signal=name):
                hook, fired = ctrl_c(name)
                # the stop order arrives while the last allowed child still runs; its exit would be the give-up crash
                procs = [Proc(CRASH) for _ in range(watch.MAX_RESTARTS)] + [Proc(None, CRASH), Proc(0)]
                rig = Rig(procs, on_sleep=lambda r: hook(r) if len(r.started) == watch.MAX_RESTARTS + 1 else None)
                code, out = self.go(rig)
                self.assertEqual(code, CRASH)  # the child's code, not GAVE_UP
                self.assertNotIn(watch.GAVE_UP_LINE, out)
                self.assertEqual(len(out.splitlines()), watch.MAX_RESTARTS)  # only the restart lines
                self.assertEqual(len(fired), 1)
                self.assertEqual(len(rig.started), watch.MAX_RESTARTS + 1)
                body = self.state()
                self.assertEqual((body["state"], len(body["restarts"]), body["last_code"]),
                                 ("stopped", watch.MAX_RESTARTS, CRASH))

    def test_a_child_alive_after_the_grace_period_is_left_running(self):
        hook, _ = ctrl_c()
        rig = Rig([Proc(None)], on_sleep=hook)
        self.assertEqual(self.go(rig), (3, ""))  # go() asserts it was never killed or terminated
        self.assertGreaterEqual(rig.now, watch.GRACE_S)
        self.assertLess(rig.now, watch.GRACE_S + 1)
        body = self.state()
        self.assertEqual((body["state"], body["last_code"]), ("stopped", None))


class StateFileTests(Base):
    def test_watch_json_is_only_under_the_temp_root_and_holds_nothing_else(self):
        rig = Rig([Proc(CRASH), Proc(0)])
        self.assertEqual(self.go(rig)[0], 0)
        self.assertEqual(sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*")),
                         ["talk", "talk/state", "talk/state/watch.json"])
        self.assertTrue(str(self.state_file.resolve()).startswith(str(Path(tempfile.gettempdir()).resolve())))
        raw = self.state_file.read_bytes().decode("utf-8")
        for secret in [str(self.root), self.root.as_posix(), sys.executable, "service_host", "--root", "jarvis",
                       "\\"] + [v for v in os.environ.values() if len(v) >= 8]:
            self.assertNotIn(secret, raw)
        body = self.state()
        self.assertEqual((body["state"], [r["code"] for r in body["restarts"]], body["last_code"]),
                         ("stopped", [CRASH], 0))


class StaticTests(unittest.TestCase):
    EXPECTED = {"__future__": {"annotations"}, "json": {"json"}, "os": {"os"}, "signal": {"signal"},
                "sys": {"sys"}, "time": {"time"}, "uuid": {"uuid"}, "pathlib": {"Path"},
                "jarvis.face.launch": {"jarvis.face.launch"},
                "jarvis.run_registry": {"jarvis.run_registry"}}

    @staticmethod
    def imports(source):
        found = {}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.setdefault(alias.name, set()).add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                found.setdefault(node.module or "", set()).update(a.name for a in node.names)
        return found

    def test_the_watcher_imports_exactly_its_list_and_nothing_networked(self):
        found = self.imports(SRC)
        self.assertEqual(found, self.EXPECTED)
        for module in found:
            self.assertNotIn(module.split(".")[0], ("socket", "urllib", "http", "telegram", "subprocess"))
            self.assertNotIn("talk_tg", module)

    def test_no_kill_no_shell_no_forbidden_names(self):
        for word in (".kill(", ".terminate(", "os.kill", "shell=True", "subprocess", "datetime", "jarvis.face.port",
                     "def heartbeat", "project_folders", "talk_tg", "urlopen", "socket"):
            self.assertNotIn(word, SRC)

    def test_watcher_and_launcher_add_no_offset_writer_site(self):
        # INT-TRAIN455 CI red: Watch.save put 9 sites into the pinned single-writer scan
        from tests.test_talk_tg_in_offset import _sites
        for name in ("watch.py", "launch.py"):
            with self.subTest(file=name):
                self.assertEqual(_sites((FACE / name).read_text(encoding="utf-8")), [])

    def test_no_face_module_imports_the_watcher(self):
        exempt = {"watch.py", "pair_form.py", "wire.py", "board_view.py"}  # CK07 exemptions + the watcher itself
        for file in sorted(FACE.glob("*.py")):
            if file.name in exempt:
                continue
            with self.subTest(file=file.name):
                found = self.imports(file.read_text(encoding="utf-8"))
                self.assertNotIn("jarvis.face.watch", found)
                self.assertNotIn("watch", found.get("jarvis.face", set()))


class RaceTests(Base):
    def test_two_watchers_on_one_root_race(self):
        """Two launches racing while the service is down: both watchers write one watch.json."""
        gate, errors, results = threading.Barrier(2), [], {}

        def reader(rig):
            time.sleep(0.001)  # a real yield so the other watcher's writes interleave
            try:
                raw = self.state_file.read_bytes()
            except OSError:  # not written yet, or mid-replace on Windows
                return
            try:
                if json.loads(raw.decode("utf-8"))["version"] != 1:
                    errors.append(raw)
            except Exception as exc:  # a torn write would land here
                errors.append(repr(exc))

        def gated(rig):
            first = rig.runner

            def runner(argv):
                if not rig.started:
                    gate.wait(5)  # both watchers start their service at the same moment
                return first(argv)
            return runner

        a, b = Rig([Proc(2)]), Rig([Proc(CRASH) for _ in range(3)] + [Proc(0)], on_sleep=reader)
        results_of = {"a": a, "b": b}

        def run(name):
            rig = results_of[name]
            results[name] = watch.main(["--root", str(self.root)], runner=gated(rig), clock=rig.clock,
                                       sleep=rig.sleep)
        handlers = {s: signal.getsignal(s) for s in self.sigs()}
        threads = [threading.Thread(target=run, args=(n,)) for n in ("a", "b")]
        _SEEN.clear()
        _ROOT[0] = str(self.root)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(30)
        finally:
            _ROOT[0] = ""
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(results, {"a": 2, "b": 0})
        self.assertEqual(errors, [])
        self.assertEqual(_SEEN, [])
        self.assertEqual((a.started, b.started), ([self.child], [self.child] * 4))
        self.assertEqual({s: signal.getsignal(s) for s in self.sigs()}, handlers)  # off the main thread: untouched
        self.assertEqual(list(self.state_file.parent.glob("*.tmp")), [])
        self.state()


if __name__ == "__main__":
    unittest.main()
