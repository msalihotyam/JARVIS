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
    def __init__(self, rc=None, out=b"", pid=None):
        self.rc, self.stdout, self.calls = rc, io.BytesIO(out), []
        if pid is not None:
            self.pid = pid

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
        self.t = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc).timestamp()  # starts 20:00, 21:00, 22:00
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
        self.assertEqual(datetime.fromtimestamp(self.t, timezone.utc).hour, 23)  # the same UTC date
        self.c.night_tick()  # the 23:00 attempt would be a fourth start
        self.t += 59 * 60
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


def restart(c):  # a new conveyor process: memory is gone, night_run.json stays
    c.night_proc, c.night_fail, c.night_done, c.night_unsaved = None, float("-inf"), None, {}


class TestStateValues(NightHook):
    def put(self, **kv):
        self.spawns.clear()
        self.c.night_proc = None
        (self.base / "night_run.json").write_text(json.dumps(dict(kv, date=DAY)), encoding="utf-8")
        self.c.night_tick()

    def test_malformed_values_no_spawn(self):
        old = NIGHT - 2 * 3600
        for kv in (dict(starts=-1, at=old), dict(starts=True, at=old), dict(starts="1", at=old),
                   dict(starts=1.0, at=old), dict(starts=1, at=float("nan")), dict(starts=1, at=float("inf")),
                   dict(starts=1, at=10 ** 400), dict(starts=1, at="x"), dict(starts=1), dict(starts=1, at=-5.0),
                   dict(starts=1, at=True), dict(starts=1, at=old, fail=float("nan")),
                   dict(starts=1, at=old, fail=10 ** 400), dict(starts=1, at=old, fail="x"),
                   dict(starts=0, fail=True)):
            with self.subTest(kv=kv):
                self.put(**kv)  # never raises (10**400 is no OverflowError)
                self.assertEqual(self.spawns, [])

    def test_deeply_nested_file_no_raise_no_spawn(self):
        (self.base / "night_run.json").write_text("[" * 200000, encoding="utf-8")
        self.c.night_tick()
        self.assertEqual(self.spawns, [])

    def test_future_fail_is_stale(self):
        self.put(starts=0, fail=NIGHT + 30 * 24 * 3600)  # written before the clock jumped back
        self.assertEqual(len(self.spawns), 1)

    def test_well_formed_values_spawn(self):
        for kv in (dict(starts=0), dict(starts=2, at=NIGHT - 2 * 3600, fail=NIGHT - 3600)):
            with self.subTest(kv=kv):
                self.put(**kv)
                self.assertEqual(len(self.spawns), 1)


class TestFailPersisted(NightHook):
    def test_exit2_failure_time_survives_restart(self):
        self.t = NIGHT - 3600  # 20:00 UTC: the retry at 23:00 stays on the same date
        self.c.night_tick()
        self.t += 2 * 3600
        self.c.night_proc[0].rc = 2
        self.c.night_tick()
        self.assertEqual(self.state()["fail"], self.t)
        restart(self.c)
        self.t += 30 * 60
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 1)  # 2.5 h after the start, 30 min after the failure
        self.t += 30 * 60
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 2)

    def test_kill_and_spawn_error_record_failure_time(self):
        self.c.night_tick()
        self.t += 7 * 3600
        self.c.night_tick()
        self.assertEqual(self.state()["fail"], self.t)
        (self.base / "night_run.json").unlink()

        def broken(args, **kw):
            raise OSError("no python")
        self.c.popen, self.c.night_fail = broken, float("-inf")
        self.t = NIGHT
        self.c.night_tick()
        self.assertEqual(self.state()["fail"], NIGHT)


class TestRecordFirst(NightHook):
    def reap_with_raising_event(self, rc):
        self.c.night_tick()
        self.c.night_proc[0].rc = rc

        def bad(*a, **kw):
            raise OSError("events.jsonl locked")
        self.c.event = bad
        with self.assertRaises(OSError):
            self.c.night_tick()

    def test_exit0_recorded_when_event_raises(self):
        self.reap_with_raising_event(0)
        self.assertEqual((self.c.night_done, self.state()["done"]), (DAY, DAY))

    def test_exit2_recorded_when_event_raises(self):
        self.reap_with_raising_event(2)
        self.assertEqual((self.c.night_fail, self.state()["fail"]), (NIGHT, NIGHT))

    def test_failed_done_write_retried_next_pass(self):
        self.c.night_tick()
        self.c.night_proc[0].rc = 0
        orig, fails = self.c.write_atomic, [1]

        def flaky(path, text):
            return False if fails and fails.pop() else orig(path, text)
        self.c.write_atomic = flaky
        self.c.night_tick()
        self.assertNotIn("done", self.state())
        self.c.night_tick()
        self.assertEqual(self.state()["done"], DAY)
        self.assertEqual(self.c.night_unsaved, {})


BORN = int((NIGHT + 11644473600) * 10 ** 7)  # FILETIME of a child created at NIGHT


class TestRestartKill(NightHook):
    def setUp(self):
        super().setUp()
        self.born, self.image, self.kills, self.kill_err = {4242: BORN}, os.path.basename(sys.executable), [], False
        self.c.pid_created = lambda pid: self.born.get(pid)
        self.c.pid_image = lambda pid: self.image

        def kill(pid, sig):
            self.kills.append((pid, sig))
            if self.kill_err:
                raise OSError("denied")
        patch = mock.patch.object(conveyor.os, "kill", kill)
        patch.start()
        self.addCleanup(patch.stop)

    def start_then_restart(self):
        self.next = [FakeRunner(pid=4242)]
        self.c.night_tick()
        self.assertEqual((self.state()["pid"], self.state()["born"]), (4242, BORN))
        restart(self.c)

    def test_restart_kills_after_7h(self):
        self.start_then_restart()
        self.t += 7 * 3600 - 1
        self.c.night_tick()
        self.assertEqual(self.kills, [])
        self.t += 1
        self.c.night_tick()
        self.assertEqual(self.kills, [(4242, 9)])
        self.assertEqual((self.state()["pid"], self.state()["fail"]), (None, self.t))
        self.assertEqual(self.events()[-1]["state"], "killed")

    def test_unknown_identity_never_killed(self):
        self.start_then_restart()
        self.t += 7 * 3600
        for image, born in ((None, BORN), (self.image, None)):
            with self.subTest(image=image, born=born):
                self.image, self.born[4242] = image, born
                self.c.night_tick()
                self.assertEqual(self.kills, [])
                self.assertEqual(self.state()["pid"], 4242)

    def test_gone_or_reused_pid_cleared_never_killed(self):
        for image, born in (("", BORN), ("notepad.exe", BORN + 1)):
            with self.subTest(image=image, born=born):
                self.born[4242] = BORN
                self.t = NIGHT
                (self.base / "night_run.json").unlink(missing_ok=True)
                self.start_then_restart()
                self.t += 7 * 3600
                self.image, self.born[4242] = image, born
                self.c.night_tick()
                self.assertEqual(self.kills, [])
                self.assertIsNone(self.state()["pid"])

    def test_failed_kill_kept_and_retried(self):
        self.start_then_restart()
        self.t += 7 * 3600
        self.kill_err = True
        self.c.night_tick()
        self.assertEqual(self.state()["pid"], 4242)
        self.kill_err = False
        self.c.night_tick()
        self.assertEqual(len(self.kills), 2)
        self.assertIsNone(self.state()["pid"])

    def test_foreign_image_with_unreadable_stamp_cleared(self):
        self.start_then_restart()
        self.t += 7 * 3600
        self.image, self.born[4242] = "svchost.exe", None  # the pid now belongs to a SYSTEM service
        self.c.night_tick()
        self.assertEqual(self.kills, [])
        self.assertIsNone(self.state()["pid"])

    def test_raising_pid_note_keeps_the_handle(self):
        orig, calls = self.c.write_atomic, []

        def second_raises(path, text):
            calls.append(1)
            if len(calls) == 2:
                raise OSError(28, "no space")
            return orig(path, text)
        self.c.write_atomic = second_raises
        self.next = [FakeRunner(pid=4242)]
        with self.assertRaises(OSError):
            self.c.night_tick()
        self.assertIsNotNone(self.c.night_proc)
        self.t += 2 * 3600
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 1)

    def test_own_reap_clears_pid(self):
        self.next = [FakeRunner(pid=4242)]
        self.c.night_tick()
        self.c.night_proc[0].rc = 0
        self.c.night_tick()
        self.assertIsNone(self.state()["pid"])

    def test_duplicate_keeps_the_older_runners_record(self):
        self.start_then_restart()
        self.t += 3600
        self.born[5555] = BORN + 1
        self.next = [FakeRunner(rc=0, out=b"night 2026-12-10: already ran (locked) idle\n", pid=5555)]
        self.c.night_tick()
        self.c.night_tick()
        self.assertEqual(len(self.spawns), 2)
        self.assertEqual((self.state()["pid"], self.state()["born"], self.state()["done"]), (4242, BORN, DAY))
