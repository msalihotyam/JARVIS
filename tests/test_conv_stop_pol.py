"""CONVSTOPPOL1: a window-stopped slice stays stopped via the inbox (F1) and across a restart (F2).

Fakes only: FakeClaude (no claude CLI), a temp root, the injected clock self.t.
"""
import json
from unittest import mock

from tests import adversarial
from tests.test_conveyor import HDR, Base

STOPPED = {"id": "g1", "slice": True, "worktree": "wG", "started_ts": 0, "finished": True, "window_stopped": 1}


class TestInboxStopped(Base):
    """F1: a hand-dropped inbox prompt never restarts a window-stopped lane."""

    def g_calls(self):
        return [c for c in self.fake.bg_calls() if c[:3] == ["--bg", "--name", "G"]]

    def test_held_window_stopped_prompt_stays_one_event_backlog_goes_on(self):
        self.backlog({"id": "G", "held": True}, {"id": "B"})
        (self.base / "prompts" / "B.md").write_text(HDR.format("B") + "TASK\n", encoding="utf-8")
        self.c.save_lanes({"G": dict(STOPPED, window_stopped=int(self.t) - 50)})
        self.drop("g.md", HDR.format("G") + "do things")
        for _ in range(3):
            self.c.pass_once()
            self.t += 120
        self.assertEqual(self.g_calls(), [])
        self.assertTrue((self.base / "inbox" / "g.md").exists())
        self.assertEqual(list((self.base / "inbox" / "started").glob("*-G.md")), [])
        (ev,) = [e for e in self.events() if e["event"] == "inbox_stopped"]  # one event over three passes
        self.assertEqual((ev["lane"], ev["file"]), ("G", "g.md"))
        self.assertIn("window_stopped", self.lanes()["G"])
        self.assertIn("B", self.lanes())  # a refused prompt never keeps the backlog waiting

    def test_unstopped_lane_name_still_dispatches(self):
        self.c.save_lanes({"G": {k: v for k, v in STOPPED.items() if k != "window_stopped"}})
        self.drop("g.md", HDR.format("G") + "do things")
        self.c.pass_once()
        self.assertEqual(len(self.g_calls()), 1)
        self.assertFalse((self.base / "inbox" / "g.md").exists())
        self.assertNotIn("inbox_stopped", [e["event"] for e in self.events()])

    def test_hostile_window_stopped_values_refuse_iff_truthy(self):
        """lanes.json is a local operator file: any marker value is read by truthiness, never raises."""
        def check(value):
            self.fake.calls.clear()
            for f in (self.base / "inbox").glob("*.md"):
                f.unlink()
            self.c.save_lanes({"G": dict(STOPPED, window_stopped=value)})
            self.c.pager_flag("inbox_stopped", {})
            self.drop("g.md", HDR.format("G") + "x")
            self.c.pass_once()
            refused = "g.md" in (self.c.pager_flag("inbox_stopped") or {})  # dispatch may wait on pace/busy
            self.assertEqual(refused, bool(value))
            if value:
                self.assertEqual(self.g_calls(), [])
        adversarial.each(self, adversarial.HOSTILE_NUMBERS, check)


class TestStopMarkPersist(Base):
    """F2: the window_stopped marker is on disk before `claude stop`; undone when the stop fails."""

    def setUp(self):
        super().setUp()
        self.backlog({"id": "G"})
        self.c.save_lanes({"G": {"id": "g1", "slice": True, "worktree": "wG", "started_ts": self.t - 100}})
        self.lanes0 = self.lanes()
        self.seen = []

    def req(self, k=1):
        folder = self.root / "talk" / "state" / "conveyor_requests"
        folder.mkdir(parents=True, exist_ok=True)
        rid, created = f"{k:032x}", int(self.t) - 10
        rec = {"v": 1, "id": rid, "action": "stop_slice", "slice": "G", "n": None, "origin": "local",
               "device": None, "created": created, "expires": created + 600, "expect": "2026-12-06T10:00:00Z"}
        (folder / f"{rid}.json").write_text(json.dumps(rec), encoding="utf-8")

    def held(self):
        return json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"][0].get("held")

    def stop_ok(self, argv):
        self.seen.append(self.lanes()["G"].get("window_stopped"))  # the disk while `claude stop` runs
        return 0, ""

    def test_marker_on_disk_during_stop_and_survives_failed_later_save(self):
        """The race: a restart while (or after) the stop runs reads the marker; a later failed save loses nothing."""
        self.req()
        real = self.c.write_atomic
        writes = []

        def flaky(path, text):
            writes.append(path)
            return real(path, text) if len(writes) == 1 else False
        with mock.patch.object(self.c, "write_atomic", side_effect=flaky), \
                mock.patch.object(self.c, "run", side_effect=self.stop_ok):
            self.assertIsNone(self.c.ctl_tick()[0]["reason"])
        self.assertEqual(self.seen, [int(self.t)])
        reloaded = self.c.load_lanes()["G"]  # a restart reads lanes.json
        self.assertEqual((reloaded["finished"], reloaded["window_stopped"]), (True, int(self.t)))
        self.assertIs(self.held(), True)
        self.c.pass_once()
        self.assertEqual([c for c in self.fake.bg_calls() if "G" in c[:3]], [])  # never respawned

    def test_stop_failure_leaves_lane_untouched(self):
        for k, kw in ((1, {"return_value": (1, "x")}), (2, {"side_effect": OSError("boom")})):
            self.req(k)
            self.seen.clear()

            def fail(argv, kw=kw):
                self.seen.append(self.lanes()["G"].get("window_stopped"))
                if "side_effect" in kw:
                    raise kw["side_effect"]
                return kw["return_value"]
            with mock.patch.object(self.c, "run", side_effect=fail):
                self.assertEqual(self.c.ctl_tick()[0]["reason"], "stop_failed")
            self.assertEqual(self.seen, [int(self.t)])
            self.assertEqual(self.lanes(), self.lanes0)
            self.assertEqual(self.c.load_lanes(), self.lanes0)

    def test_marker_save_failure_never_stops(self):
        """Fail-closed: no `claude stop` without a persisted marker; the lane is untouched in memory too."""
        self.req()
        with mock.patch.object(self.c, "write_atomic", return_value=False), \
                mock.patch.object(self.c, "run", side_effect=AssertionError("stop called")) as run:
            self.assertEqual(self.c.ctl_tick()[0]["reason"], "stop_failed")
        run.assert_not_called()
        self.assertEqual(self.lanes(), self.lanes0)
        self.assertEqual(self.c.lanes_unsaved, self.lanes0)

    def test_late_final_report_still_finishes_lane(self):
        """CDX F5 kept: a final report written while the stop ran wins; the marker is undone on disk."""
        self.req()

        def late(argv):
            self.seen.append(self.lanes()["G"].get("window_stopped"))
            self.report("G", "PASS", where="wG", mtime=self.t)
            return 0, ""
        with mock.patch.object(self.c, "run", side_effect=late):
            self.assertEqual(self.c.ctl_tick()[0]["reason"], "not_running")
        self.assertEqual(self.seen, [int(self.t)])
        self.assertEqual(self.lanes(), self.lanes0)
        self.assertEqual(self.c.find_report("G")[1], "PASS")
        self.c.pass_once()
        self.assertTrue(self.lanes()["G"].get("finished"))
        self.assertNotIn("window_stopped", self.lanes()["G"])
