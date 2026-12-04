"""NIGHTRUN2: the conveyor's nightly lessons hook (Conveyor.night_tick in scripts/conveyor.py).

Fakes only: a fake spawn (no real child), a fixed clock, the temp root of tests.test_conveyor.Base;
no network, no credential store, no data/jarvis.db."""
import io
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from unittest import mock

from tests.test_conveyor import Base, conveyor

NIGHT = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc).timestamp()  # 21:00 UTC, past NIGHT_HOUR
DAY = "2026-12-10"


class FakeRunner:
    def __init__(self, rc=None, out=b""):
        self.rc, self.stdout, self.calls = rc, io.BytesIO(out), []

    def poll(self):
        return self.rc

    def kill(self):
        self.calls.append("kill")
        self.rc = -9


class NightHook(Base):
    def setUp(self):
        super().setUp()
        self.t = NIGHT
        self.base.mkdir(parents=True, exist_ok=True)
        self.spawns, self.next = [], []
        self.c.popen = self.spawn
        self.c.free_gb = 100.0  # set by a pass in production; None (no pass yet) is a disk hold

    def spawn(self, args, **kw):
        self.spawns.append((args, kw))
        return self.next.pop(0) if self.next else FakeRunner()

    def events(self):
        path = self.base / "events.jsonl"
        rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return [r for r in rows if r["event"] == "night_run"]

    def state(self):
        return json.loads((self.base / "night_run.json").read_text(encoding="utf-8"))


class TestStart(NightHook):
    def test_spawns_runner_with_args_cwd_pipe_no_window(self):
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 1)
        args, kw = self.spawns[0]
        self.assertEqual(args, [sys.executable, str(self.root / "scripts" / "night_lessons_run.py")])
        self.assertEqual(kw["cwd"], self.root)
        self.assertEqual(kw["stdout"], subprocess.PIPE)
        self.assertEqual(kw["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual([(e["state"], e["date"]) for e in self.events()], [("started", DAY)])

    def test_before_night_hour_no_spawn(self):
        self.t = NIGHT - 2 * 3600  # 19:00 UTC
        self.c.night_tick()
        self.assertEqual(self.spawns, [])

    def test_env_has_no_api_key(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-not-a-key", "Anthropic_Api_Key": "x"}):
            self.c.night_tick()
        env = self.spawns[0][1]["env"]
        self.assertFalse([k for k in env if k.upper() == "ANTHROPIC_API_KEY"])

    def test_two_passes_one_spawn(self):
        self.c.night_tick()
        self.c.night_tick()  # the child is alive
        self.t += 2 * 3600
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 1)

    def test_exit0_records_date_done(self):
        self.next = [FakeRunner(out=b"night 2026-12-10: written 3\n")]
        self.c.night_tick()
        self.c.night_proc[0].rc = 0
        self.c.night_tick()
        self.assertEqual(self.state()["done"], DAY)
        ex = self.events()[-1]
        self.assertEqual((ex["state"], ex["rc"], ex["summary"]), ("exited", 0, "night 2026-12-10: written 3"))
        self.c.night_done = None  # a restart forgets memory: the file still says done
        self.t += 2 * 3600
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 1)

    def test_done_is_the_start_date_past_midnight(self):
        self.t = datetime(2026, 12, 10, 23, 30, tzinfo=timezone.utc).timestamp()
        self.c.night_tick()
        self.c.night_proc[0].rc = 0
        self.t += 2 * 3600  # 01:30 next day
        self.c.night_tick()
        self.assertEqual(self.state()["done"], DAY)
        self.t = datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc).timestamp()
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 2)


class TestRetry(NightHook):
    def test_exit2_retry_after_60_min_at_most_3(self):
        for n in range(1, 4):
            self.next = [FakeRunner(rc=2, out=b"night 2026-12-10: refused\n")]
            self.c.night_tick()
            self.assertEqual(len(self.spawns), n)
            self.c.night_tick()  # reaps the exit 2: nothing recorded as done
            self.assertNotIn("done", self.state())
            self.t += 59 * 60
            self.c.night_tick()
            self.assertEqual(len(self.spawns), n)
            self.t += 60
        for _ in range(3):
            self.t += 3600
            self.c.night_tick()
        self.assertEqual(len(self.spawns), 3)
        self.assertEqual(self.state()["starts"], 3)

    def test_retry_waits_from_the_failure_not_the_start(self):
        self.c.night_tick()
        self.t += 2 * 3600
        self.c.night_proc[0].rc = 2
        self.c.night_tick()
        self.t += 30 * 60
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 1)


class TestHold(NightHook):
    def test_pause_no_spawn(self):
        (self.base / "PAUSE").write_text("")
        self.c.night_tick()
        self.assertEqual(self.spawns, [])

    def test_cut_set_no_spawn(self):
        with mock.patch.object(conveyor.conveyor_api, "cut_set", lambda: True):
            self.c.night_tick()
        self.assertEqual(self.spawns, [])

    def test_hold_no_spawn(self):
        self.c.usage_hold = True
        self.c.night_tick()
        self.assertEqual(self.spawns, [])

    def test_unreadable_state_fails_closed(self):
        (self.base / "night_run.json").write_text("{not json")
        self.c.night_tick()
        self.assertEqual(self.spawns, [])


class TestRestart(NightHook):
    def test_restart_while_child_runs_lock_gives_already_ran(self):
        lock = {"held": False}

        def spawn(args, **kw):  # a fake run.lock: the second runner refuses and exits 0 "already ran"
            self.spawns.append((args, kw))
            if lock["held"]:
                return FakeRunner(rc=0, out=b"night 2026-12-10: already ran (locked) idle\n")
            lock["held"] = True
            return FakeRunner()
        self.c.popen = spawn
        self.c.night_tick()
        old = self.c.night_proc[0]
        self.c.night_proc, self.c.night_fail, self.c.night_done = None, float("-inf"), None  # restart
        self.t += 3600
        self.c.night_tick()  # the duplicate starts, meets the lock, exits 0
        self.c.night_tick()
        self.assertEqual(self.state()["done"], DAY)
        self.assertIn("already ran", self.events()[-1]["summary"])
        self.t += 3600
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 2)
        self.assertIsNone(old.poll())  # the lock holder was never touched


class TestSummaryAndKill(NightHook):
    def test_summary_ascii_200(self):
        self.next = [FakeRunner(rc=0, out=("gece ğüşıöç \x1b[31m ".encode("utf-8") + b"x" * 10240))]
        self.c.night_tick()
        self.c.night_tick()
        s = self.events()[-1]["summary"]
        self.assertLessEqual(len(s), 200)
        self.assertTrue(all(" " <= ch <= "~" for ch in s))
        self.assertTrue(s.startswith("gece "))

    def test_killed_after_7h(self):
        self.c.night_tick()
        proc = self.c.night_proc[0]
        self.t += 7 * 3600 - 1
        self.c.night_tick()
        self.assertEqual(proc.calls, [])
        self.t += 1
        self.c.night_tick()
        self.assertEqual(proc.calls, ["kill"])
        self.assertIsNone(self.c.night_proc)
        self.assertEqual(self.events()[-1]["state"], "killed")

    def test_failed_kill_kept_and_retried(self):
        self.c.night_tick()
        proc = self.c.night_proc[0]

        def bad_kill():
            raise OSError("denied")
        proc.kill = bad_kill
        self.t += 7 * 3600
        self.c.night_tick()
        self.assertIs(self.c.night_proc[0], proc)
