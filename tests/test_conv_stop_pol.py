"""CONVSTOPPOL1: a window-stopped slice stays stopped via the inbox (F1) and across a restart (F2).

Fakes only: FakeClaude (no claude CLI), a temp root, the injected clock self.t.
"""
import json
from unittest import mock

from tests import adversarial
from tests.test_conveyor import HDR, Base, conveyor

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


class TestInboxStoppedPagerHostile(Base):
    """CONVSTOPPOL1FIX2: a wrong-typed inbox_stopped value in pager.json (hand-edited) never breaks the pass."""

    def test_non_dict_inbox_stopped_is_reset_and_backlog_goes_on(self):
        # truthy non-dicts raised TypeError; a str/list naming the prompt silently skipped its event
        values = (1, True, 1.5, -1, "x", "g.md", ["y"], ["g.md"], [["g.md", 1]], 0, "", [], False, None)

        ids = iter("BCDEFHIJKLMNOPQRSTUVWXYZ")  # a fresh backlog id per value (a dispatched one is not re-dispatched)

        def check(value):
            b = "B" + next(ids)
            self.backlog({"id": "G", "held": True}, {"id": b})
            (self.base / "prompts" / f"{b}.md").write_text(HDR.format(b) + "TASK\n", encoding="utf-8")
            self.c.save_lanes({"G": dict(STOPPED)})
            self.drop("g.md", HDR.format("G") + "x")
            p = self.c.load_pager()
            p["inbox_stopped"] = value
            self.c.save_pager(p)
            before = len([e for e in self.events() if e["event"] == "inbox_stopped"])
            with mock.patch.object(self.c, "pace_gate", return_value=None):
                self.c.pass_once()  # raised TypeError before the fix
            self.assertIn(b, self.lanes())  # backlog dispatch and the end-of-pass save still ran
            self.assertNotIn("G", [c[2] for c in self.fake.bg_calls() if c[:2] == ["--bg", "--name"]])
            self.assertTrue((self.base / "inbox" / "g.md").exists())
            flag = json.loads((self.base / "pager.json").read_text(encoding="utf-8"))["inbox_stopped"]
            self.assertEqual(list(flag), ["g.md"])  # rewritten as a dict
            after = len([e for e in self.events() if e["event"] == "inbox_stopped"])
            self.assertEqual(after, before + 1)
            self.t += 3600
        adversarial.each(self, values, check)

    def test_dict_flag_still_dedupes(self):
        self.c.save_lanes({"G": dict(STOPPED)})
        self.drop("g.md", HDR.format("G") + "x")
        self.c.pager_flag("inbox_stopped", {"g.md": 1})
        self.c.pass_once()
        self.assertEqual([e for e in self.events() if e["event"] == "inbox_stopped"], [])
        self.assertEqual(self.c.pager_flag("inbox_stopped"), {"g.md": 1})


class TestStopMarkPersist(Base):
    """F2: the window_stopped marker is on disk before `claude stop`; undone when the stop fails."""

    def setUp(self):
        super().setUp()
        self.backlog({"id": "G"})
        self.c.save_lanes({"G": {"id": "g1", "slice": True, "worktree": "wG", "started_ts": self.t - 100}})
        self.lanes0 = self.lanes()
        self.seen = []

    def req(self, k=1, action="stop_slice"):
        folder = self.root / "talk" / "state" / "conveyor_requests"
        folder.mkdir(parents=True, exist_ok=True)
        rid, created = f"{k:032x}", int(self.t) - 10
        rec = {"v": 1, "id": rid, "action": action, "slice": "G", "n": None, "origin": "local",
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

    def test_interim_written_during_stop_does_not_wedge(self):
        """CLREV F1 / CDX F1: an interim report the session writes while the stop runs predates the stop."""
        self.req()

        def slow(argv):
            self.report("G", "PASS (interim)", where="wG", mtime=self.t + 2)
            self.t += 3
            return 0, ""
        with mock.patch.object(self.c, "run", side_effect=slow):
            self.assertIsNone(self.c.ctl_tick()[0]["reason"])
        self.assertEqual(self.c.find_report("G")[1], conveyor.INTERIM)
        self.assertEqual(self.c.load_lanes()["G"]["window_stopped"], int(self.t))  # re-stamped after the stop
        self.assertEqual(self.c.slice_hold({"id": "G", "held": True}, self.lanes(), set(), set(), set()),
                         "held: window")
        self.req(2, "release_slice")
        self.assertIsNone(self.c.ctl_tick()[0]["reason"])
        self.assertFalse(self.held())  # release pops the key
        with mock.patch.object(self.c, "route", return_value=("codex", "x")):
            self.c.pass_once()
        self.assertEqual(self.fake.bg_names()[-1], "G")  # re-dispatched

    def test_clock_step_back_during_stop_keeps_marker(self):
        """F2 review: a clock stepped back during the stop never moves the marker before the stop."""
        self.report("G", "PASS (interim)", where="wG", mtime=self.t - 1)
        self.req()
        t0 = int(self.t)

        def back(argv):
            self.t -= 5
            return 0, ""
        with mock.patch.object(self.c, "run", side_effect=back):
            self.assertIsNone(self.c.ctl_tick()[0]["reason"])
        self.assertEqual(self.c.load_lanes()["G"]["window_stopped"], t0)

    def test_bak_only_marker_save_failure_undoes_on_disk(self):
        """CDX F4: lanes.json written but write_atomic False (the .bak failed): the undone lane is saved."""
        self.req()
        real = self.c.write_atomic
        n = []

        def bak_fails(path, text):
            n.append(path)
            ok = real(path, text)
            return False if len(n) == 1 else ok
        with mock.patch.object(self.c, "write_atomic", side_effect=bak_fails), \
                mock.patch.object(self.c, "run", side_effect=AssertionError("stop called")) as run:
            self.assertEqual(self.c.ctl_tick()[0]["reason"], "stop_failed")
        run.assert_not_called()
        self.assertEqual(self.c.load_lanes(), self.lanes0)  # disk, not the in-memory lanes
        self.assertIsNone(self.c.lanes_unsaved)

    def test_raising_marker_save_undoes_and_never_stops(self):
        """CDX F4: a non-PermissionError OSError from the save is a failed save: undo, retry, no stop."""
        for k, fails in ((1, 1), (2, 99)):
            self.req(k)
            real = self.c.write_atomic
            n = []

            def boom(path, text, fails=fails):
                n.append(path)
                if len(n) <= fails:
                    raise OSError(28, "disk full")
                return real(path, text)
            with mock.patch.object(self.c, "write_atomic", side_effect=boom), \
                    mock.patch.object(self.c, "run", side_effect=AssertionError("stop called")) as run:
                self.assertEqual(self.c.ctl_tick()[0]["reason"], "stop_failed")
            run.assert_not_called()
            self.assertEqual(self.c.load_lanes(), self.lanes0)
            self.assertEqual(self.lanes(), self.lanes0)
            self.assertEqual(self.c.lanes_unsaved, None if fails == 1 else self.lanes0)
            self.c.lanes_unsaved = None
