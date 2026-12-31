"""APILANE2: the overflow (api) lane launcher in scripts/conveyor.py.

Fakes only: a fake credential reader, a fake child (no claude, no network), a fixed clock; the real
Windows Credential Manager and data/jarvis.db are never touched."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests import adversarial
from tests.test_conveyor import MAIN, Base, conveyor

pol, cost_mod, api = conveyor.api_lane_policy, conveyor.api_lane_cost, conveyor.conveyor_api
NOW = datetime(2026, 12, 10, tzinfo=timezone.utc).timestamp()
KEY = "sk-" + "ant-" + "t" * 24  # never a real key
MARK = "sk-" + "ant"
REPO = Path(__file__).resolve().parents[1]


class Pipe:
    def __init__(self):
        self.data, self.closed = b"", False

    def write(self, b):
        self.data += b

    def close(self):
        self.closed = True


class FakeProc:
    def __init__(self, lines=(), rc=None, ignore=False):
        self.pid, self.stdin, self.stdout, self.rc = 4242, Pipe(), list(lines), rc
        self.ignore, self.calls = ignore, []

    def poll(self):
        return self.rc

    def terminate(self):
        self.calls.append("terminate")
        if not self.ignore:
            self.rc = -15

    def kill(self):
        self.calls.append("kill")
        self.rc = -9


def usage_line(n=1000):
    return json.dumps({"type": "assistant", "session_id": "sess-1", "message": {
        "id": "m1", "model": "claude-sonnet-5-5", "usage": {"input_tokens": n, "output_tokens": n}}}).encode() + b"\n"


class ApiLane(Base):
    def setUp(self):
        super().setUp()
        self.t = NOW  # the fixed clock: Conveyor(now=lambda: self.t)
        pin = mock.patch.object(api, "CREDIT_STARTS", {})  # APICREDIT4FIX: this clock (10 December) is before
        pin.start()  # the grant of 24 December began, so these readings are judged without a start, as before
        self.addCleanup(pin.stop)
        self.spawned, self.reads, self.proc = [], 0, FakeProc([usage_line()])
        self.c.read_key = self.read
        self.c.api_spawn = self.spawn
        self.c.pid_created = lambda pid: 777  # no powershell: the child's creation stamp
        self.c.pid_image = lambda pid: "claude.exe"  # no tasklist: the child is alive
        self.key_value = KEY
        self.base.mkdir(parents=True, exist_ok=True)
        self.switch({"enabled": True, "per_slice_cap_usd": 5.0, "decided_by": "test", "at": "2026-12-09T00:00:00Z"})
        self.snapshot("2026-12-09T23:55:00Z")
        self.c.pace_raw = ("paced", 10.0, 50.0, {"ramp_starts": 2, "ramp_window_min": 15, "ramp_margin_pct": 1.0})
        self.lanes = {}
        self.wt_fail, self.wt_calls = {}, []  # PSFIX F3: "add" / "top" / "head" -> (rc, out) answered instead
        self.c.cmd = self.cmd

    def snapshot(self, at="2026-11-25T00:00:00Z"):  # APICREDIT3: the default is 15 days old: CLOSED/STOP
        (self.base / api.CREDITS_NAME).write_text(json.dumps(
            {"version": 1, "at": at, "remaining": {k: v[0] for k, v in api.CREDIT_GRANTS.items()}}))

    def cmd(self, args, timeout=120):  # a fake `git worktree add` + its verification; the rest is FakeGit
        a = list(args)
        if a[:3] == ["git", "worktree", "add"] or a[:2] == ["git", "-C"]:
            self.wt_calls.append(a)
        if a[:3] == ["git", "worktree", "remove"] and Path(a[3]).is_dir() and not any(Path(a[3]).iterdir()):
            Path(a[3]).rmdir()  # like git without --force: only a clean (here: empty) worktree goes
        if a[:3] == ["git", "worktree", "add"]:
            if "add" in self.wt_fail:
                return self.wt_fail["add"]
            Path(a[5]).mkdir(parents=True)
            return 0, ""
        if a[:2] == ["git", "-C"] and a[3:] == ["rev-parse", "--show-toplevel"]:
            return self.wt_fail.get("top", (0, a[2].replace("\\", "/") + "\n"))
        if a[:2] == ["git", "-C"] and a[3:] == ["rev-parse", "HEAD"]:
            return self.wt_fail.get("head", (0, MAIN + "\n"))
        return self.git(args, timeout)

    def read(self):
        self.reads += 1
        if isinstance(self.key_value, Exception):
            raise self.key_value
        return self.key_value

    def spawn(self, argv, **kw):
        self.spawned.append((argv, kw))
        return self.proc

    def switch(self, obj):
        p = self.base / "api_lane.json"
        if obj is None:
            p.unlink(missing_ok=True)
        else:
            p.write_text(obj if isinstance(obj, str) else json.dumps(obj))

    def slice_(self, sid="S1", **kw):
        p = self.root / "build" / "conveyor" / "prompts" / f"{sid}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"@jarvis lane={sid} model=sonnet effort=high base=main\nDo the slice.\n")
        return {"id": sid, "tier": "T1", "class": "B", "files": ["jarvis/x.py"],
                "prompt": f"build/conveyor/prompts/{sid}.md", "model": "sonnet", "effort": "high", "api_ok": True, **kw}

    def launch(self, s, model="sonnet"):
        d = pol.Decision("OPEN", "test", model, "high", s["id"])
        with mock.patch.object(pol, "decide", return_value=d):
            return self.c.api_launch(self.lanes, [s], {s["id"]: "ready"}, set())

    def envelope(self):  # an overflow envelope above 0, so a healthy running lane gets HOLD, not STOP
        (self.base / api.ENVELOPES_NAME).write_text(json.dumps(
            {**api.ENVELOPES_DEFAULT, "monthly_usd": api.ENVELOPES_DEFAULT["monthly_usd"] + 100}))

    def ledger_rows(self):
        return api.read_ledger(self.base / api.LEDGER_NAME)

    def assert_requeued(self, why):
        """A stop/orphan: one overflow ledger row however often it is tracked, slot free, slice not done."""
        for _ in range(3):
            self.c.api_track(self.lanes)
        rows = self.ledger_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["purpose"], rows[0]["slice"]), ("overflow", "S1"))
        self.assertEqual(self.c.api_proc, {})
        self.assertNotIn("S1", self.lanes)  # back in the queue, not finished
        self.assertEqual(self.c.pager_flag("api_stop")["S1"]["reason"], why)
        self.assertEqual([e["reason"] for e in self.events() if e["event"] == "api_lane_requeue"], [why])
        self.assertIn(("STOP", why), [(e.get("verdict"), e.get("reason")) for e in self.events() if e["event"] == "api_lane"])
        self.assertFalse(self.launch(self.slice_()))  # the api lane never re-burns a stopped slice
        self.proc = FakeProc([usage_line()])
        self.assertTrue(self.launch(self.slice_("S2")))  # the slot is free again
        self.assertNotIn(MARK, self.disk_text())  # events, status flags, ledger, prompt

    def disk_text(self):
        out = []
        for p in self.root.rglob("*"):
            try:
                out.append(p.read_text(encoding="utf-8", errors="replace") if p.is_file() else "")
            except PermissionError:  # only the conveyor's own held instance lock
                self.assertEqual(p.name, "conveyor.instance")
        return "".join(out)


class TestSwitch(ApiLane):
    def test_off_absent_string_or_junk_never_launch(self):
        for obj in (None, {"enabled": False, "per_slice_cap_usd": 5.0}, {"enabled": "true", "per_slice_cap_usd": 5.0},
                    {"enabled": 1, "per_slice_cap_usd": 5.0}, "not json", "[true]"):
            with self.subTest(obj=obj):
                self.switch(obj)
                self.assertFalse(self.launch(self.slice_()))
        self.assertEqual((self.spawned, self.reads), ([], 0))


class TestRefusals(ApiLane):
    def test_bad_key_closes_without_launch_or_leak(self):
        for v in ("nope", None, 123, KEY + " ", RuntimeError(f"vault said {KEY}")):
            with self.subTest(v=type(v).__name__):
                self.key_value, self.c.api_last = v, None
                self.assertFalse(self.launch(self.slice_()))
                self.assertEqual(self.c.api_last, ("CLOSED", "credential unreadable"))
        self.assertEqual(self.spawned, [])
        self.assertNotIn(MARK, self.disk_text())  # events, status (lanes.json) and any report

    def test_t2_protected_fable_and_int_are_refused_before_the_key(self):
        cases = [(self.slice_(tier="T2", files=["jarvis/dora_screen.py"]), "sonnet"), (self.slice_(files=["scripts/conveyor.py"]), "sonnet"),
                 (self.slice_(cls_=None, **{"class": "A"}), "sonnet"), (self.slice_(), "fable"),
                 (self.slice_(), "claude-fable-5-2"), (self.slice_("INT9"), "sonnet"), (self.slice_("CLREV-S1"), "sonnet")]
        for s, model in cases:
            with self.subTest(s=s["id"], model=model):
                self.assertFalse(self.launch(s, model))
        self.assertEqual((self.spawned, self.reads), ([], 0))


class TestLaunch(ApiLane):
    def test_env_audit_only_the_overflow_child_gets_the_key(self):
        runs = []

        def run(argv, **kw):
            runs.append(kw["env"])
            return mock.Mock(returncode=0, stdout=b"", stderr=b"")

        with mock.patch.dict(os.environ, {conveyor.METERED_VAR: "env-" + KEY}):
            before = dict(os.environ)
            with mock.patch.object(conveyor.subprocess, "run", run):
                for name in ("S2", "S3", "CLREV-S2", "INT9"):  # 2 lanes, 1 review, 1 INT in the same round
                    conveyor.real_runner(["--bg", "--name", name, "--model", "sonnet", "prompt"])
            self.assertTrue(self.launch(self.slice_()))
            self.assertEqual(dict(os.environ), before)  # the conveyor's own env is untouched
        self.assertEqual(len(runs), 4)
        for env in runs:
            self.assertFalse({k for k in env if k.upper() == conveyor.METERED_VAR})
        (argv, kw), = self.spawned
        self.assertEqual(kw["env"][conveyor.METERED_VAR], KEY)  # from the reader, never from os.environ
        self.assertNotIn(MARK, " ".join(argv))
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        ln = self.lanes["S1"]
        self.assertEqual((ln["worker"], ln["model"], ln["state"]), ("api", "sonnet", "working"))
        self.c.api_proc["S1"][2].join(timeout=5)
        self.assertIn(b"WORKER: api", self.proc.stdin.data)
        self.assertTrue(self.proc.stdin.closed)
        self.assertNotIn(MARK, self.disk_text())  # lanes.json, events, started prompt

    def test_the_api_start_records_the_stack_files(self):  # STACKLOCK1FIX F1
        read = "jarvis/read.py"
        self.assertTrue(self.launch(self.slice_(files=["jarvis/x.py", read], stack=["d" * 40], stack_files=[read])))
        ln = self.lanes["S1"]
        self.assertEqual((ln["worker"], ln["stack_files"], conveyor.lock_files(ln)), ("api", [read], ["jarvis/x.py"]))

    def test_at_most_one_overflow_lane(self):
        self.assertTrue(self.launch(self.slice_()))
        self.assertFalse(self.launch(self.slice_("S2")))
        self.assertEqual(len(self.spawned), 1)

    def test_crash_books_one_ledger_row_and_releases_the_slot(self):
        self.envelope()
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_track(self.lanes)  # still running: nothing booked
        ledger = self.base / api.LEDGER_NAME
        self.assertFalse(ledger.exists())
        self.proc.rc = 1  # the child crashed: no "result" event
        self.c.api_track(self.lanes)
        self.c.api_track(self.lanes)
        rows = api.read_ledger(ledger)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["purpose"], rows[0]["slice"]), ("overflow", "S1"))
        self.assertIn("no_final", rows[0]["flags"])
        self.assertGreater(rows[0]["usd"], 0)
        ln = self.lanes["S1"]
        self.assertEqual((ln["finished"], ln["status"]), (True, "MISSING"))
        self.assertEqual(self.c.api_proc, {})
        self.proc = FakeProc([usage_line()])
        self.assertTrue(self.launch(self.slice_("S2")))  # the slot is free again

    def test_restart_kills_the_orphan_and_requeues(self):
        self.assertTrue(self.launch(self.slice_()))
        self.assertEqual(self.lanes["S1"]["api_pid"], [4242, 777])
        self.c.api_proc.clear()  # a new conveyor process: the child is known only by its recorded pid
        with mock.patch.object(conveyor.os, "kill") as kill:
            self.assert_requeued("conveyor restart")
        kill.assert_called_once_with(4242, 9)
        self.assertIn("orphan", self.ledger_rows()[0]["flags"])
        self.assertEqual([e["killed"] for e in self.events() if e["event"] == "api_lane_orphan"], [True])

    def test_restart_never_kills_a_reused_pid(self):
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_proc.clear()
        self.c.pid_created = lambda pid: 778  # the pid now belongs to another process
        with mock.patch.object(conveyor.os, "kill") as kill:
            self.assert_requeued("conveyor restart")
        kill.assert_not_called()

    def test_restart_releases_a_gone_pid_without_a_kill(self):
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_proc.clear()
        self.c.pid_image = lambda pid: ""  # tasklist: no such process
        with mock.patch.object(conveyor.os, "kill") as kill:
            self.assert_requeued("conveyor restart")
        kill.assert_not_called()
        self.assertEqual([e["killed"] for e in self.events() if e["event"] == "api_lane_orphan"], [False])

    def test_restart_holds_the_slot_when_identity_is_unknown(self):
        """APILANE2BFIX: unknown identity never frees the slot: no kill, no row, no requeue, no second lane."""
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_proc.clear()
        cases = [("tasklist failed", [4242, 777], None, 777, None),
                 ("birth stamp unreadable", [4242, 777], "claude.exe", None, None),
                 ("no birth stamp recorded", [4242, None], "claude.exe", 777, None),
                 ("kill failed", [4242, 777], "claude.exe", 777, OSError("denied"))]
        cases += [(f"junk api_pid {ap!r}", ap, "claude.exe", 777, None)
                  for ap in (None, [], [0, 777], ["4242", 777], [True, 777], [4242, "777"], [4242, 777, 1], {"pid": 4242})]
        for why, ap, image, born, err in cases:
            with self.subTest(why):
                self.lanes["S1"]["api_pid"] = ap
                self.c.pid_image, self.c.pid_created = (lambda pid, v=image: v), (lambda pid, v=born: v)
                with mock.patch.object(conveyor.os, "kill", side_effect=err) as kill:
                    for _ in range(3):
                        self.c.api_track(self.lanes)
                if why == "kill failed":
                    kill.assert_called_with(4242, 9)
                else:
                    kill.assert_not_called()
                self.assertIn("S1", self.lanes)  # still held, not requeued
                self.assertFalse((self.base / api.LEDGER_NAME).exists())
                self.assertFalse(self.launch(self.slice_("S2")))  # the slot stays taken
                self.assertEqual(len(self.spawned), 1)
        self.assertEqual([e["event"] for e in self.events() if e["event"].startswith("api_lane_")
                          and e["event"] != "api_lane"], ["api_lane_orphan_held"])  # once, not per round
        self.assertNotIn("S1", [i[0] for i in self.c.attention(self.lanes)])
        self.t = NOW + conveyor.BLOCKED_ATTENTION_S  # held this long: it pages, it is never silent
        self.c.api_track(self.lanes)
        self.assertIn("S1", [i[0] for i in self.c.attention(self.lanes)])
        self.assertEqual([e["event"] for e in self.events()].count("blocked_attention"), 1)
        self.t = NOW
        self.lanes["S1"]["api_pid"] = [4242, None]  # later provably gone, even with no stamp: released once
        self.c.pid_image = lambda pid: ""
        self.assert_requeued("conveyor restart")

    def test_launch_refuses_a_child_whose_identity_is_unreadable(self):
        self.c.pid_created = lambda pid: None
        self.assertFalse(self.launch(self.slice_()))
        self.assertEqual(self.proc.calls, ["kill"])  # the spawned child is ended, never left unmetered
        self.assertEqual(self.c.api_last, ("CLOSED", "launch failed: child identity unreadable"))
        self.assertEqual((self.lanes, self.c.api_proc), ({}, {}))
        self.c.pid_created = lambda pid: 777
        self.proc = FakeProc([usage_line()])
        self.assertFalse(self.launch(self.slice_("S2")))  # backoff: no spawn-and-kill every pass
        self.assertEqual(len(self.spawned), 1)
        self.t = NOW + conveyor.API_STOP_GRACE_S * 10
        self.assertTrue(self.launch(self.slice_("S2")))  # the slot was never taken


class TestStop(ApiLane):
    def setUp(self):
        super().setUp()
        self.envelope()

    def started(self, proc):
        self.proc = proc
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_proc["S1"][2].join(timeout=5)  # the reader thread fed the meter
        return self.c.api_proc["S1"][1]

    def stops(self):
        return [e["reason"] for e in self.events() if e["event"] == "api_lane_stop"]

    def test_healthy_lane_gets_the_live_meter_and_keeps_running(self):
        meter = self.started(FakeProc([usage_line()]))
        with mock.patch.object(pol, "decide", wraps=pol.decide) as spy:
            self.c.api_track(self.lanes)
        self.assertGreater(meter.usd(), 0)
        self.assertAlmostEqual(spy.call_args[0][0]["running_cost_usd"], meter.usd())
        self.assertEqual((self.proc.calls, self.stops(), self.ledger_rows()), ([], [], []))
        self.assertIn("S1", self.lanes)

    def test_over_cap_stops_and_requeues(self):
        meter = self.started(FakeProc([usage_line(5_000_000)]))  # far above the $5 cap at sonnet prices
        self.assertTrue(meter.over_cap())
        self.c.api_track(self.lanes)
        self.assertEqual(self.proc.calls, ["terminate"])
        self.assertEqual(self.stops(), ["per-slice cap reached"])
        self.assert_requeued("per-slice cap reached")
        self.assertIn("no_final", self.ledger_rows()[0]["flags"])

    def test_decide_stop_while_running_stops_and_requeues(self):
        meter = self.started(FakeProc([usage_line()]))
        self.snapshot()  # APICREDIT3: the hand snapshot is now 15 days old
        with mock.patch.object(pol, "decide", wraps=pol.decide) as spy:
            self.c.api_track(self.lanes)
        self.assertFalse(meter.over_cap())
        self.assertAlmostEqual(spy.call_args[0][0]["running_cost_usd"], meter.usd())
        self.assertEqual(self.proc.calls, ["terminate"])
        self.assertEqual(self.stops(), ["credit snapshot older than 14 days"])
        self.assert_requeued("credit snapshot older than 14 days")

    def test_child_ignoring_the_stop_is_killed_after_the_grace(self):
        self.started(FakeProc([usage_line()], ignore=True))
        self.snapshot()
        self.c.api_track(self.lanes)
        self.c.api_track(self.lanes)
        self.assertEqual(self.proc.calls, ["terminate"])  # inside the grace: still waiting
        self.assertIn("S1", self.c.api_proc)
        self.assertEqual(self.ledger_rows(), [])
        self.t += conveyor.API_STOP_GRACE_S
        self.c.api_track(self.lanes)
        self.assertEqual(self.proc.calls, ["terminate", "kill"])
        self.assertEqual(len([e for e in self.events() if e["event"] == "api_lane_kill"]), 1)
        self.assert_requeued("credit snapshot older than 14 days")


class TestState(ApiLane):
    def test_state_from_real_sources(self):
        old = cost_mod.Meter(cap=5.0, session="old", clock=lambda: 0.0)
        old.feed(json.loads(usage_line(100000)))
        cost = old.final({"type": "result", "total_cost_usd": 1.5})
        cost_mod.write(self.base / api.LEDGER_NAME, "OLD", cost, clock=lambda: NOW - 3600)
        s = self.slice_()
        st = self.c.api_state(self.lanes, [s], 5.0)
        self.assertEqual(set(st), pol.KEYS)
        self.assertEqual(st["subscription_blocked"], "no")
        self.assertAlmostEqual(st["envelope_remaining_usd"], max(api.envelopes()["overflow"] - cost.usd, 0.0))
        self.assertEqual((st["per_slice_cap_usd"], st["lanes_open"], st["snapshot_age_s"], st["ledger_ok"]),
                         (5.0, 0, 300.0, True))
        self.assertEqual(st["today"], datetime(2026, 12, 10).date())
        self.assertEqual(st["ready_slices"], [s])
        self.assertEqual({c["remaining_usd"] for c in st["credits"]}, {v[0] for v in api.CREDIT_GRANTS.values()})
        self.assertIsInstance(pol.decide(st), pol.Decision)
        self.c.pace_raw = None
        self.assertEqual(self.c.api_state(self.lanes, [s], 5.0)["subscription_blocked"], "unknown")

    def test_unreadable_credits_close(self):
        (self.base / api.CREDITS_NAME).write_text("{")
        self.assertIsNone(self.c.api_state(self.lanes, [], 5.0))
        self.assertEqual(self.c.api_last[0], "CLOSED")


class TestStatic(ApiLane):
    def test_metered_name_only_in_the_launcher_and_refusal_lists(self):
        hits = {}
        for d in ("jarvis", "scripts"):
            for p in (REPO / d).rglob("*.py"):
                n = p.read_text(encoding="utf-8", errors="replace").count(conveyor.METERED_VAR)
                if n:
                    hits[p.relative_to(REPO).as_posix()] = n
        self.assertEqual(set(hits), {"scripts/conveyor.py", "jarvis/brain_port.py", "jarvis/connectors/claude_code.py"})
        self.assertEqual(hits["scripts/conveyor.py"], 1)


class Stuck(FakeProc):
    def kill(self):  # the kill "succeeds" but the child is still alive
        self.calls.append("kill")


class TestFix2(ApiLane):
    """APILANE2BFIX2: one test per review finding (F1-F9)."""
    started, stops = TestStop.started, TestStop.stops  # not inherited: TestStop's tests run once

    def setUp(self):
        super().setUp()
        self.envelope()

    def test_f1_settings_refusal_closes_before_the_key(self):
        with mock.patch.object(conveyor, "settings_refusal", return_value="deny missing") as sr:
            self.assertFalse(self.launch(self.slice_()))
        sr.assert_called_once_with(self.c.root)
        self.assertEqual((self.spawned, self.reads, self.lanes), ([], 0, {}))
        self.assertEqual(self.c.api_last, ("CLOSED", "deny missing"))

    def test_f2_fresh_n6_lease_holds_the_launch(self):
        with mock.patch.object(self.c, "n6_fresh", return_value=True):
            self.assertFalse(self.launch(self.slice_()))
        self.assertEqual((self.spawned, self.reads, self.lanes), ([], 0, {}))
        self.assertEqual(self.c.api_last, ("CLOSED", "N6 held"))

    def test_f2_n6_claim_not_held_holds_the_launch(self):
        @contextlib.contextmanager
        def refused(answer=False):
            yield False
        with mock.patch.object(self.c, "n6_claim", refused):
            self.assertFalse(self.launch(self.slice_()))
        self.assertEqual((self.spawned, self.reads, self.lanes), ([], 0, {}))
        self.assertEqual(self.c.api_last, ("CLOSED", "N6 held"))

    def test_f8_killed_orphan_sets_its_report_aside(self):
        self.started(FakeProc([usage_line()]))
        rep = self.c.reports / "S1.md"
        rep.parent.mkdir(parents=True, exist_ok=True)
        rep.write_text("STATUS: PASS\n")
        self.c.api_proc.clear()  # a restart; the child is still it (image + birth stamp match): killed
        with mock.patch.object(conveyor.os, "kill"):
            self.assert_requeued("conveyor restart")
        self.assertFalse(rep.exists())
        self.assertEqual(len(list(rep.parent.glob("S1.*.api-stopped.md"))), 1)

    # Guard for review hit H1, not an F8 negative: it passes on base cc0a02d too (no set-aside there at all).
    def test_f8_orphan_that_exited_itself_keeps_its_report(self):
        self.started(FakeProc([usage_line()]))
        rep = self.c.reports / "S1.md"
        rep.parent.mkdir(parents=True, exist_ok=True)
        rep.write_text("STATUS: PASS\n")
        self.c.api_proc.clear()  # a restart; the child finished on its own and is provably gone
        self.c.pid_image = lambda pid: ""
        self.assert_requeued("conveyor restart")
        self.assertTrue(rep.exists())

    def test_f3_running_cost_counts_as_today_spend(self):
        meter = self.started(FakeProc([usage_line()]))
        with mock.patch.object(pol, "decide", wraps=pol.decide) as spy:  # the real policy decides
            self.c.api_track(self.lanes)
        st = spy.call_args[0][0]
        self.assertGreater(meter.usd(), 0)
        self.assertAlmostEqual(st["today_spent_usd"], meter.usd())  # nothing booked yet: all live

    def test_f3_booked_plus_running_reaches_the_daily_stop(self):
        meter = self.started(FakeProc([usage_line()]))
        target = self.c.api_state(self.lanes, [], 5.0)["daily_target_usd"]
        old = cost_mod.Meter(cap=1e9, session="old", clock=lambda: 0.0)
        old.feed(json.loads(usage_line(10)))
        booked = 2 * target - meter.usd() / 2  # below 2x alone, at or above it with the live meter
        cost_mod.write(self.base / api.LEDGER_NAME, "OLD", old.final({"type": "result", "total_cost_usd": booked}),
                       clock=lambda: NOW)
        self.c.api_track(self.lanes)  # the real policy
        self.assertEqual(self.stops(), ["daily stop: 2x target"])

    def test_f4_not_owner_at_spawn_never_spawns(self):
        claimed = []  # ownership is lost only once the N6 claim is held: a check before it cannot see it
        with mock.patch.object(self.c, "n6_fresh", side_effect=lambda n: claimed.append(n) and False), \
                mock.patch.object(self.c, "not_owner", side_effect=lambda n: bool(claimed)):
            self.assertFalse(self.launch(self.slice_()))
        self.assertEqual((self.spawned, self.reads, self.lanes), ([], 0, {}))

    def test_f5_kill_raising_keeps_the_slot(self):
        class Raising(Stuck):
            def kill(self):
                self.calls.append("kill")
                raise OSError("access denied")
        self.started(Raising([usage_line()], ignore=True))
        self.snapshot()
        self.c.api_track(self.lanes)
        self.t += conveyor.API_STOP_GRACE_S
        self.c.api_track(self.lanes)
        self.c.api_track(self.lanes)
        self.assertIn("kill", self.proc.calls)
        self.assertEqual((list(self.c.api_proc), self.ledger_rows()), (["S1"], []))
        self.assertIn("S1", self.lanes)

    def test_f7_lanes_bad_pass_still_stops_an_over_cap_child(self):
        self.started(FakeProc([usage_line(5_000_000)]))
        def bad():  # lanes.json unreadable: pass_once returns early
            self.c.lanes_bad = "Expecting value"
            return {}
        with mock.patch.object(self.c, "load_lanes", side_effect=bad):
            self.c.pass_once()
        self.assertTrue(self.c.lanes_bad)
        self.assertEqual(self.proc.calls, ["terminate"])
        self.t += conveyor.API_STOP_GRACE_S  # still alive after the grace: the guard escalates once more
        with mock.patch.object(self.c, "load_lanes", side_effect=bad):
            self.c.pass_once()
        self.assertEqual(self.proc.calls, ["terminate", "kill"])

    def test_f5_slot_held_until_the_child_is_proven_dead(self):
        self.started(Stuck([usage_line()], ignore=True))
        self.snapshot()  # 15-day-old snapshot: STOP
        self.c.api_track(self.lanes)
        self.t += conveyor.API_STOP_GRACE_S
        for _ in range(3):
            self.c.api_track(self.lanes)
        self.assertIn("kill", self.proc.calls)
        self.assertIn("S1", self.c.api_proc)
        self.assertIn("S1", self.lanes)
        self.assertEqual(self.ledger_rows(), [])
        self.assertEqual(len([e for e in self.events() if e["event"] == "api_lane_kill"]), 1)
        self.proc.rc = -9  # now dead
        self.assert_requeued("credit snapshot older than 14 days")

    def test_f6_failed_booking_is_kept_retried_and_holds_launches(self):
        self.assertTrue(self.launch(self.slice_()))
        self.proc.rc = 1
        with mock.patch.object(cost_mod, "write", side_effect=OSError("disk full")):
            self.c.api_track(self.lanes)
            self.c.api_track(self.lanes)
        self.assertIn("S1", self.c.api_pending)
        self.assertEqual(self.ledger_rows(), [])
        self.proc = FakeProc([usage_line()])
        self.assertFalse(self.launch(self.slice_("S2")))
        self.assertEqual(self.c.api_last, ("CLOSED", "ledger write pending"))
        self.c.api_track(self.lanes)  # the write works again: booked once, launches resume
        self.assertEqual([r["slice"] for r in self.ledger_rows()], ["S1"])
        self.assertEqual(self.c.api_pending, {})
        self.assertTrue(self.launch(self.slice_("S2")))

    def test_f7_non_owner_pass_still_stops_an_over_cap_child(self):
        self.started(FakeProc([usage_line(5_000_000)]))
        self.c.owner = lambda: False
        self.c.pass_once()
        self.assertEqual(self.proc.calls, ["terminate"])
        self.c.owner = lambda: True
        self.c.api_track(self.lanes)  # the owner books it as a cap stop
        self.assertEqual(self.stops(), ["per-slice cap reached"])

    def test_f8_requeue_sets_the_stopped_report_aside(self):
        self.started(FakeProc([usage_line(5_000_000)]))
        rep = self.c.reports / "S1.md"
        rep.parent.mkdir(parents=True, exist_ok=True)
        rep.write_text("STATUS: PASS\n")
        wt = self.c.root / ".claude" / "worktrees" / "S1" / "build" / "reports" / "S1.md"
        wt.parent.mkdir(parents=True, exist_ok=True)
        wt.write_text("STATUS: PASS\n")
        self.c.api_track(self.lanes)
        self.assert_requeued("per-slice cap reached")
        self.assertIsNone(self.c.find_report("S1"))
        self.assertEqual(len(list(rep.parent.glob("S1.*.api-stopped.md"))), 1)
        self.assertEqual(len(list(wt.parent.glob("S1.*.api-stopped.md"))), 1)

    def test_f9_child_subprocess_env_is_scrubbed(self):
        self.assertTrue(self.launch(self.slice_()))
        (argv, kw), = self.spawned
        self.assertEqual(kw["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"], "1")
        self.assertEqual(kw["env"][conveyor.METERED_VAR], KEY)
        self.assertNotIn("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", conveyor.lane_env())  # subscription lanes unchanged


class TestPsFix(ApiLane):
    """APILANE2-PSFIX: F3 a verified worktree of its own, F1 an allow-listed env, F6 an over-cap exit."""

    def wt(self, name="S1"):
        return self.root / ".claude" / "worktrees" / name

    def test_f3_child_runs_in_a_verified_worktree_at_the_slice_base(self):
        self.assertTrue(self.launch(self.slice_()))
        wt = self.wt()
        self.assertEqual(self.wt_calls, [["git", "worktree", "add", "-b", "worktree-S1", str(wt), MAIN],
                                         ["git", "-C", str(wt), "rev-parse", "--show-toplevel"],
                                         ["git", "-C", str(wt), "rev-parse", "HEAD"]])
        (argv, kw), = self.spawned
        self.assertEqual(Path(kw["cwd"]), wt)  # never the canonical checkout
        settings = argv[argv.index("--settings") + 1]
        self.assertEqual(Path(settings), self.root / conveyor.SETTINGS)  # resolves from the worktree cwd
        self.assertTrue(Path(settings).is_absolute())
        self.assertEqual(self.lanes["S1"]["worktree"], str(wt))
        self.c.api_proc["S1"][2].join(timeout=5)
        self.assertIn(str(wt).encode(), self.proc.stdin.data)  # the child is told where it already is

    def test_f3_a_pinned_base_is_checked_out_and_verified(self):
        sha = "b" * 40
        s = self.slice_()
        (self.root / s["prompt"]).write_text(f"@jarvis lane=S1 model=sonnet effort=high base={sha}\nDo it.\n")
        self.wt_fail["head"] = (0, sha + "\n")
        self.c.main_sha = None  # main unread: BASEAUTO1 keeps the pinned base (no move to main)
        self.assertTrue(self.launch(s))
        self.assertEqual(self.wt_calls[0][-1], sha)

    def test_f3_refuses_when_the_worktree_cannot_be_created_or_verified(self):
        cases = [("add failed", {"add": (128, "fatal: already exists")}, None),
                 ("toplevel unreadable", {"top": (128, "fatal")}, None),
                 ("toplevel is the canonical checkout", {"top": (0, "")}, "root"),
                 ("HEAD not at the base", {"head": (0, "c" * 40 + "\n")}, None),
                 ("HEAD unreadable", {"head": (128, "")}, None),
                 ("path already exists", {}, "exists"),
                 ("main unknown", {}, "nomain")]
        for why, fail, extra in cases:
            with self.subTest(why):
                self.wt_fail = dict(fail)
                if extra == "root":
                    self.wt_fail["top"] = (0, str(self.root) + "\n")
                if extra == "exists":
                    self.wt().mkdir(parents=True)
                self.git.fail = {("git", "rev-parse", "--verify", "refs/heads/main"): (128, "")} if extra == "nomain" else {}
                self.c.main_sha, self.c.api_last, self.reads, self.git.calls = False, None, 0, []
                self.assertFalse(self.launch(self.slice_()))
                self.assertEqual(self.spawned, [])  # no child at all
                self.assertEqual(self.c.api_last[0], "CLOSED")
                self.assertTrue(self.c.api_last[1].startswith("worktree"), self.c.api_last)
                self.assertEqual(self.reads, 0)  # the key is never read for a refused launch
                self.assertFalse(self.c.started_path("S1").exists())
                self.assertEqual((self.lanes, self.c.api_proc), ({}, {}))
                created = extra not in ("exists", "nomain") and "add" not in fail
                self.assertEqual(["git", "worktree", "remove", str(self.wt())] in self.git.calls, created)
                self.assertEqual(any(c[:2] == ["git", "worktree"] and "--force" in c for c in self.git.calls), False)
                if self.wt().exists():
                    self.wt().rmdir()

    def test_f3_a_failed_spawn_drops_the_fresh_worktree(self):
        def boom(argv, **kw):
            raise OSError("no claude")
        self.c.api_spawn = boom
        self.assertFalse(self.launch(self.slice_()))
        self.assertEqual(self.c.api_last, ("CLOSED", "launch failed: OSError"))
        self.assertIn(["git", "worktree", "remove", str(self.wt())], self.git.calls)
        self.assertIn(["git", "branch", "-D", "worktree-S1"], self.git.calls)

    def test_f1_endpoint_overrides_never_reach_the_child(self):
        bad = {"ANTHROPIC_BASE_URL": "https://evil.example", "anthropic_auth_token": "x", "ANTHROPIC_MODEL": "x",
               "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1", "HTTPS_PROXY": "http://p:1",
               "NODE_OPTIONS": "--require x", "FOO_X": "1"}
        with mock.patch.dict(os.environ, {**bad, "SystemRoot": "C:\\Windows", "PATH": "C:\\bin"}):
            self.assertTrue(self.launch(self.slice_()))
        (argv, kw), = self.spawned
        env = {k.upper() for k in kw["env"]}
        self.assertFalse(env & {k.upper() for k in bad})
        self.assertTrue({"SYSTEMROOT", "PATH"} <= env)
        self.assertEqual(kw["env"][conveyor.METERED_VAR], KEY)
        self.assertEqual(kw["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"], "1")

    def test_f6_an_exit_over_the_cap_is_a_cap_stop(self):
        self.envelope()
        self.proc = FakeProc([usage_line(5_000_000)], rc=0)  # over the $5 cap and already gone
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_proc["S1"][2].join(timeout=5)
        self.c.api_track(self.lanes)
        self.assertEqual([e["reason"] for e in self.events() if e["event"] == "api_lane_stop"],
                         ["per-slice cap reached"])
        self.assert_requeued("per-slice cap reached")


def result_line(turns=0, text="nothing to do"):
    return json.dumps({"type": "result", "num_turns": turns, "result": text, "total_cost_usd": 0,
                       "session_id": "sess-1"}).encode() + b"\n"


class TestHeaderModel(ApiLane):
    """APILANEMODEL1: the prompt an api lane sends names the model it runs; a 0-turn run is requeued."""

    def test_a_opus_prompt_on_a_sonnet_decision_is_sent_as_sonnet(self):
        self.assertTrue(self.launch(self.slice_(model="opus"), model="sonnet"))
        self.c.api_proc["S1"][2].join(timeout=5)
        first = self.proc.stdin.data.decode().split("\n", 1)[0]
        self.assertIn("model=sonnet", first)
        self.assertNotIn("model=opus", first)
        self.assertEqual(conveyor.check_header(first)[0]["model"], "sonnet")  # still one valid header
        (argv, _), = self.spawned
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        ev, = [e for e in self.events() if e["event"] == "api_header_model"]
        self.assertEqual((ev["lane"], ev["old"], ev["new"]), ("S1", "opus", "sonnet"))
        self.assertTrue(ev["at"])

    def test_a_matching_header_is_sent_unchanged(self):
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_proc["S1"][2].join(timeout=5)
        self.assertNotIn("api_header_model", [e["event"] for e in self.events()])

    def test_c_an_unreadable_header_is_never_launched(self):
        def check(model):
            self.spawned, self.reads, self.c.api_last = [], 0, None
            self.assertFalse(self.launch(self.slice_(model=model)))
            self.assertEqual((self.spawned, self.reads), ([], 0))  # no spawn, the key never read
            self.assertNotIn("S1", self.lanes)  # stays ready for a claude lane
        adversarial.each(self, ("gpt", "son net", "") + adversarial.HOSTILE_TEXT, check)
        self.c.api_last = None
        self.launch(self.slice_(model="gpt"))
        self.assertEqual(self.c.api_last, ("CLOSED", "header unreadable"))

    def test_b_a_zero_turn_run_goes_back_to_ready_and_is_api_stopped(self):
        self.envelope()
        self.proc = FakeProc([result_line(0, "nothing to do " + "x" * 5000)], rc=0)
        self.assertTrue(self.launch(self.slice_()))
        self.c.api_proc["S1"][2].join(timeout=5)
        self.c.api_track(self.lanes)
        self.assertNotIn("S1", self.lanes)  # ready again, not finished / MISSING
        self.assertFalse([e for e in self.events() if e["event"] == "finish"])
        self.assertEqual(self.c.pager_flag("api_stop")["S1"]["reason"], "api_noop")
        ev, = [e for e in self.events() if e["event"] == "api_noop"]
        self.assertTrue(ev["text"].startswith("nothing to do"))
        self.assertLess(len(ev["text"]), 5000)  # clipped by api_cap
        self.assertFalse(self.launch(self.slice_()))  # never re-burned by the api lane
        self.assertNotIn(MARK, self.disk_text())

    def test_b_hostile_turn_counts_are_not_a_no_op(self):
        n = iter(range(100))

        def check(turns):
            sid, self.lanes = f"H{next(n)}", {}
            self.proc = FakeProc([result_line(turns)], rc=0)
            self.assertTrue(self.launch(self.slice_(sid)))
            self.c.api_proc[sid][2].join(timeout=5)
            self.c.api_track(self.lanes)
            self.assertEqual(self.lanes[sid]["status"], "MISSING")
        adversarial.each(self, adversarial.HOSTILE_NUMBERS + (1, "0"), check)


class TestClaudeHeaderModel(Base):
    def test_a_claude_lane_refuses_a_header_naming_another_model(self):
        self.backlog({"id": "A"})
        real = self.c.slice_text

        def swapped(s, lanes=None):
            text, base = real(s, lanes) if lanes is not None else real(s)
            return text.replace("model=sonnet", "model=opus", 1), base
        self.c.slice_text = swapped
        self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), [])  # never started
        ev, = [e for e in self.events() if e["event"] == "dispatch_refused"]
        self.assertEqual((ev["lane"], ev["reason"], ev["header"], ev["model"]),
                         ("A", "header model mismatch", "opus", "sonnet"))
        self.assertNotIn("A", self.lanes())  # no lane, not finished: picked again next pass
        self.c.slice_text = real
        self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), ["A"])  # a matching header starts as before


class TestApiFirst(ApiLane):  # APIFIRST1: api_first slices go to the overflow lane first
    def pick(self, *slices):
        return self.c.pick_slice(list(slices), self.lanes, set())

    def falls(self):
        return [(e["slice"], e["reason"]) for e in self.events() if e["event"] == "api_route_fallback"]

    def test_api_first_skipped_by_pick_and_launched_by_the_api_lane(self):
        s = self.slice_(api_first=True)
        self.assertEqual(self.pick(s), (None, {"S1": "ready"}))  # ready, but never the subscription's
        self.assertTrue(self.launch(s))
        self.assertEqual((len(self.spawned), self.lanes["S1"]["worker"]), (1, "api"))
        self.assertEqual(self.falls(), [])

    def test_absent_api_first_unchanged(self):
        s = self.slice_()
        self.assertEqual(self.pick(s), (s, {"S1": "ready"}))
        r = self.slice_("S2", api_first=True)
        self.assertEqual(self.pick(r, s)[0], s)  # the next unmarked slice is picked past it

    def test_route_field_is_not_read(self):  # the free-text "route" never reserves or holds a slice
        for v in ("api", "source model", True):
            with self.subTest(route=v):
                s = self.slice_(route=v)
                self.assertEqual(self.pick(s), (s, {"S1": "ready"}))
                self.assertFalse(self.c.api_reserved(s))

    def test_api_first_with_strict_file_or_review_int_id_held(self):
        for sid, kw in (("S1", {"files": ["scripts/conveyor.py"]}), ("S2", {"tier": "T3"}),
                        ("INT9", {}), ("CLREV-A", {}), ("S3", {"class": "A"})):
            with self.subTest(sid=sid):
                s = self.slice_(sid, api_first=True, **kw)
                self.assertEqual(self.pick(s), (None, {sid: "held: api_first slice not eligible for the API lane"}))

    def test_bad_api_first_value_held(self):
        def check(v):
            s = self.slice_(api_first=v)
            self.assertEqual(self.pick(s), (None, {"S1": "held: api_first must be absent or true"}))
        adversarial.each(self, (False, 1, 0, 1.0, "true", "True", "api", ["api"], [True], {"api": 1}, "", None)
                         + tuple(adversarial.HOSTILE_TEXT), check)

    def test_fallback_on_each_credit_reason_once(self):
        for reason in sorted(conveyor.API_FALLBACK):
            for kind in ("CLOSED", "STOP"):
                with self.subTest(reason=reason, kind=kind):
                    self.c.api_last, self.c.api_fallen = (kind, reason), set()
                    before = len(self.falls())
                    s = self.slice_(api_first=True)
                    self.assertEqual(self.pick(s)[0], s)
                    self.assertEqual(self.pick(s)[0], s)  # picked again, still one event
                    self.assertEqual(self.falls()[before:], [("S1", reason)])

    def test_other_closed_reasons_keep_the_slice_reserved(self):
        s = self.slice_(api_first=True)
        for last in (None, ("OPEN", "test"), ("CLOSED", "subscription running"), ("CLOSED", "switch off"),
                     ("CLOSED", "daily target reached"), ("HOLD", "credit exhausted")):
            with self.subTest(last=last):
                self.c.api_last = last
                self.assertEqual(self.pick(s)[0], None)
        self.assertEqual(self.falls(), [])

    def test_api_reserved_answers_api_first_only(self):  # the predicate pick_slice and n6_take share
        self.assertTrue(self.c.api_reserved(self.slice_(api_first=True)))
        self.assertFalse(self.c.api_reserved(self.slice_()))


_SEALS = []  # the open seal's event log; the audit hook records only while a seal is open (all threads)
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
READ_EVENTS = frozenset({"os.listdir", "os.scandir"})
PATH_EVENTS = READ_EVENTS | {"open", "os.rename", "os.remove", "os.rmdir", "os.mkdir", "os.truncate", "os.chmod",
                             "os.link", "os.symlink", "shutil.rmtree", "shutil.copyfile", "shutil.move"}
FORBIDDEN = frozenset({"refused", "socket.connect", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo",
                       "socket.gethostbyname", "socket.gethostbyaddr", "urllib.Request", "http.client.connect",
                       "subprocess.Popen", "os.system", "os.spawn", "os.exec", "os.posix_spawn", "os.startfile",
                       "_winapi.CreateProcess", "sqlite3.connect", "ctypes.dlopen"})
GIT_READ = frozenset({"rev-parse", "show", "diff", "log", "status", "ls-files", "merge-base", "cat-file",
                      "for-each-ref", "symbolic-ref", "worktree"})


def _audit(event, args):  # never raises: a production `except Exception` cannot swallow what is recorded here
    if _SEALS and (event in PATH_EVENTS or event in FORBIDDEN):
        for log in _SEALS[-1:]:
            log.append((event, args))


sys.addaudithook(_audit)


def _paths(event, args):  # (path, is_write) for each file-system path an audited event names
    if event == "open":
        path, mode, flags = (tuple(args) + (None, 0))[:3]
        write = bool(set(mode if isinstance(mode, str) else "") & set("wax+")) or bool((flags or 0) & WRITE_FLAGS)
        return [(path, write)] if isinstance(path, (str, bytes, os.PathLike)) else []
    return [(a, event not in READ_EVENTS and not (event == "shutil.copyfile" and i == 0))
            for i, a in enumerate(tuple(args)[:2]) if isinstance(a, (str, bytes, os.PathLike))]


def _git_read_only(args):  # allowlist: git with -C/-c only, a read verb, `worktree add|list`; anything else fails
    if isinstance(args, tuple) and args and isinstance(args[0], (list, tuple)):
        args = args[0]  # (argv, timeout)
    a = [str(x) for x in args]
    if not a or Path(a[0]).stem.lower() != "git":
        return False
    a = a[1:]
    while a[:1] in (["-C"], ["-c"]):
        a = a[2:]
    return bool(a) and a[0] in GIT_READ and (a[0] != "worktree" or a[1:2] in (["add"], ["list"]))


class TestApiFirstSealed(ApiLane):
    """APIFIRST1R-PS: the spec NEG line as asserts on the api_first paths: no network, no live API/process,
    no sqlite, no data/ or jarvis.db, ~/.jarvis or .env* access, every write inside the temp checkout, only
    read-only git (the code-level side of "git status limited to owned files"). A Python audit hook records
    every thread's C-level file, socket, process and sqlite events, so a swallowed refusal still fails."""

    @contextlib.contextmanager
    def sealed(self):
        events = []

        def refuse(what):
            def no(*a, **kw):
                events.append(("refused", (what,)))
                raise AssertionError(f"{what} on the api_first path")
            return no
        patches = [mock.patch("os.startfile", refuse("os.startfile"), create=True)]
        patches += [mock.patch(t, refuse(t)) for t in (
            "socket.socket.connect", "socket.create_connection", "socket.getaddrinfo", "urllib.request.urlopen",
            "sqlite3.connect", "subprocess.Popen", "subprocess.run", "os.system")]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            _SEALS.append(events)
            stack.callback(_SEALS.remove, events)
            yield events
        self.check_sealed(events, self.git.calls + self.wt_calls)

    def check_sealed(self, events, git_calls):
        root, home = Path(os.path.abspath(self.root)), Path.home()
        for event, args in events:
            self.assertNotIn(event, FORBIDDEN, str(args)[:80])
            for path, write in _paths(event, args):
                p = Path(os.path.abspath(os.fsdecode(path)))
                self.assertFalse(p.name.lower().startswith(".env") or p.name.lower() == "jarvis.db", str(p)[-80:])
                self.assertFalse(any(p.is_relative_to(d) for d in (REPO / "data", root / "data", home / ".jarvis")),
                                 str(p)[-80:])
                self.assertTrue(not write or p.is_relative_to(root), f"{event} {str(p)[-80:]}")  # writes stay in temp
        for args in git_calls:
            self.assertTrue(_git_read_only(args), str(args)[:120])
        self.assertEqual((self.api_cred, self.api_net), ([], []))  # credential store / https never reached
        self.assertEqual((self.posts, self.pushes, self.ledger_procs), ([], [], []))

    def test_neg_pick_and_api_lane_launch_sealed(self):
        s = self.slice_(api_first=True)
        with self.sealed() as events:
            self.assertEqual(self.c.pick_slice([s], self.lanes, set()), (None, {"S1": "ready"}))
            self.assertTrue(self.launch(s))
        self.assertEqual((len(self.spawned), self.lanes["S1"]["worker"]), (1, "api"))  # the fake child only
        self.assertIn("open", [e for e, _ in events])  # the hook saw the run's own file traffic

    def test_neg_fallback_and_bad_value_hold_sealed(self):
        with self.sealed():
            self.c.api_last = ("CLOSED", "credit exhausted")
            s = self.slice_(api_first=True)
            self.assertEqual(self.c.pick_slice([s], self.lanes, set())[0], s)
            for v in (False, 1, "true", ".env", "data/jarvis.db") + tuple(adversarial.HOSTILE_TEXT):
                b = self.slice_("S2", api_first=v)
                self.assertEqual(self.c.pick_slice([b], self.lanes, set()),
                                 (None, {"S2": "held: api_first must be absent or true"}))
                self.assertFalse(pol.is_api_first(b))
        self.assertEqual(self.spawned, [])

    def test_neg_seal_catches_each_variant(self):  # the seal is not vacuous: every NEG variant trips it
        root, home = Path(os.path.abspath(self.root)), Path.home()
        outside = str(root.parent / "outside.txt")

        def in_thread(fn):  # a pump-like thread that swallows its own error
            def run():
                with contextlib.suppress(Exception):
                    fn()
            t = threading.Thread(target=run)
            t.start()
            t.join()
        # real calls (missing temp paths, in-memory sqlite) inside `except Exception`, as production swallows
        for what, call in (("socket", lambda: __import__("socket").create_connection(("127.0.0.1", 9))),
                           ("dns", lambda: __import__("socket").getaddrinfo("example.invalid", 443)),
                           ("http", lambda: __import__("urllib.request").request.urlopen("https://example.invalid")),
                           ("process", lambda: __import__("subprocess").run(["claude", "--version"])),
                           ("sqlite alias", lambda: sqlite3.dbapi2.connect(":memory:").close()),
                           ("FileIO", lambda: io.FileIO(str(root / "jarvis.db"))),
                           ("open_code", lambda: io.open_code(str(root / ".env"))),
                           ("rename src", lambda: os.rename(str(root / ".env.local"), str(root / "ok"))),
                           ("remove", lambda: os.remove(str(root / "data" / "x.json"))),
                           ("thread", lambda: in_thread(lambda: io.FileIO(str(root / "JARVIS.DB"))))):
            with self.subTest(what=what), self.assertRaises(AssertionError):
                with self.sealed():
                    with contextlib.suppress(Exception):
                        call()
        for ev in (("socket.connect", (None, ("127.0.0.1", 9))), ("socket.sendto", (None, ("127.0.0.1", 9))),
                   ("urllib.Request", ("https://x", None, {}, "GET")), ("subprocess.Popen", ("claude", [], None, None)),
                   ("os.system", (b"x",)), ("os.spawn", (0, "x", [], None)), ("os.exec", ("x", [], None)),
                   ("_winapi.CreateProcess", ("x", "x", None)), ("os.startfile", ("x", None)),
                   ("ctypes.dlopen", ("x",)), ("open", (str(REPO / "data" / "x.json"), "r", 0)),
                   ("open", (str(home / ".JARVIS" / "k"), "r", 0)), ("open", (str(root / ".ENV"), None, 0)),
                   ("open", (outside, "w", 0)), ("open", (outside, None, os.O_WRONLY | os.O_CREAT)),
                   ("os.rename", (str(root / "a"), outside, -1, -1)), ("os.mkdir", (outside, 0o777, -1)),
                   ("shutil.rmtree", (outside, None)), ("os.listdir", (str(root / "data"),))):
            with self.subTest(event=ev[0], args=str(ev[1])[-40:]), self.assertRaises(AssertionError):
                self.check_sealed([ev], [])
        for git in (["git", "add", "x"], ["git", "-C", "w", "commit", "-m", "m"], (["git", "stash", "push"], 120),
                    ["git", "-C", "a", "-C", "b", "reset", "--hard"], ["git", "push"], ["git", "clean", "-fd"],
                    [*conveyor.GIT_PIN, "-C", "w", "add", "-A"], ["git", "--no-pager", "log"], ["gh", "pr", "list"],
                    ["curl", "https://x"], ["powershell", "-c", "x"], [r"C:\Program Files\Git\cmd\git.exe", "commit"],
                    ("git", "commit"), ["git", "--work-tree", "w", "commit"], ["git", "revert", "HEAD"],
                    ["git", "worktree", "remove", "w"], ["git", "branch", "-D", "x"], ["git", "update-ref", "-d", "r"],
                    ["git"], ["git", "-C"]):
            with self.subTest(git=git), self.assertRaises(AssertionError):
                self.check_sealed([], [git])
        for attr in ("posts", "pushes", "ledger_procs"):
            with self.subTest(attr=attr), self.assertRaises(AssertionError), \
                    mock.patch.object(self, attr, ["x"]):
                self.check_sealed([], [])
        with self.sealed():  # allowed: a real write in the temp checkout
            (root / "ok.txt").write_text("x", encoding="utf-8")
        self.check_sealed([("open", (str(root / "events.jsonl"), "a", 0)), ("open", (sys.executable, "r", 0)),
                           ("os.listdir", (str(REPO),))],
                          [["git", "-C", "w", "rev-parse", "HEAD"], ["git", "worktree", "add", "-b", "x", "p"],
                           ([*conveyor.GIT_PIN, "-C", "w", "diff", "--name-only"], 60),
                           [r"C:\Program Files\Git\cmd\git.exe", "status"]])


class ParallelLaunchTests(ApiLane):  # APIPAR1: up to max_lanes overflow children, one per slice id
    def setUp(self):
        super().setUp()
        self.envelope()
        self.procs = []

    def spawn(self, argv, **kw):  # a fresh fake child per launch
        self.spawned.append((argv, kw))
        sess = f"sess-p{len(self.procs) + 1}".encode()  # real children are distinct sessions; the ledger books one row per session
        n = 1000 * (len(self.procs) + 1)  # APIPAR1FIX F2: unequal meters per child
        self.procs.append(FakeProc([usage_line(n).replace(b"sess-1", sess)]))
        self.procs[-1].pid = 5000 + len(self.procs)
        return self.procs[-1]

    def max_lanes(self, v):
        self.switch({"enabled": True, "per_slice_cap_usd": 5.0, "max_lanes": v, "decided_by": "test",
                     "at": "2026-12-09T00:00:00Z"})

    def join(self, *names):
        for n in names:
            self.c.api_proc[n][2].join(timeout=5)

    def test_two_lanes_launch_and_a_third_waits(self):
        self.max_lanes(2)
        self.assertTrue(self.launch(self.slice_("S1")))
        self.assertTrue(self.launch(self.slice_("S2")))
        self.assertFalse(self.launch(self.slice_("S3")))
        self.join("S1", "S2")
        self.assertEqual(len(self.spawned), 2)
        self.assertEqual(sorted(self.c.api_proc), ["S1", "S2"])
        self.assertEqual({self.lanes[n]["worker"] for n in ("S1", "S2")}, {"api"})
        self.assertNotIn("S3", self.lanes)

    def test_same_slice_is_never_launched_twice(self):
        self.max_lanes(4)
        self.assertTrue(self.launch(self.slice_("S1")))
        self.assertFalse(self.launch(self.slice_("S1")))  # running on the api
        self.join("S1")
        self.c.api_pending["S2"] = 1.0  # an unbooked charge for S2: never relaunched
        self.assertFalse(self.launch(self.slice_("S2")))
        self.assertEqual(len(self.spawned), 1)

    def test_each_child_gets_the_key_in_its_own_env_only(self):
        self.max_lanes(2)
        before = dict(os.environ)
        self.assertTrue(self.launch(self.slice_("S1")))
        self.assertTrue(self.launch(self.slice_("S2")))
        self.join("S1", "S2")
        self.assertEqual(dict(os.environ), before)  # the conveyor's own env is untouched
        (a1, k1), (a2, k2) = self.spawned
        self.assertIsNot(k1["env"], k2["env"])
        for argv, kw in self.spawned:
            self.assertEqual(kw["env"][conveyor.METERED_VAR], KEY)
            self.assertNotIn(MARK, " ".join(argv))
        self.assertNotIn(MARK, self.disk_text())

    def test_each_exit_books_its_own_ledger_row(self):
        self.max_lanes(2)
        self.assertTrue(self.launch(self.slice_("S1")))
        self.assertTrue(self.launch(self.slice_("S2")))
        self.join("S1", "S2")
        self.c.api_track(self.lanes)  # both healthy at max: HOLD, nothing booked
        self.assertEqual((self.ledger_rows(), [p.calls for p in self.procs]), ([], [[], []]))
        for p in self.procs:
            p.rc = 1
        for _ in range(3):
            self.c.api_track(self.lanes)
        rows = self.ledger_rows()
        self.assertEqual(sorted((r["purpose"], r["slice"]) for r in rows), [("overflow", "S1"), ("overflow", "S2")])
        self.assertEqual(self.c.api_proc, {})

    def test_cap_is_per_lane_not_the_sum(self):
        self.max_lanes(2)
        self.assertTrue(self.launch(self.slice_("S1")))
        self.assertTrue(self.launch(self.slice_("S2")))
        self.join("S1", "S2")
        meters = [self.c.api_proc[n][1].usd() for n in self.c.api_proc]  # the order api_track walks them
        self.assertEqual(len(set(meters)), 2)  # F2: a max() or sum() leak would show
        with mock.patch.object(pol, "decide", wraps=pol.decide) as spy:
            self.c.api_track(self.lanes)
        self.assertEqual([c[0][0]["running_cost_usd"] for c in spy.call_args_list], meters)  # each its own lane's
        self.assertEqual([p.calls for p in self.procs], [[], []])

    def test_second_lane_waits_while_the_envelope_covers_one_cap(self):  # APIPAR1FIX F1
        self.max_lanes(2)
        self.assertTrue(self.launch(self.slice_("S1")))
        self.join("S1")
        live = sum(self.c.api_costs())
        self.assertGreater(live, 0.0)
        booked = self.c.api_state(self.lanes, [], 5.0)["today_spent_usd"]
        seen, real = [], pol.decide

        def only_envelope(env):  # every other open-path input passes; the envelope alone decides
            def run(st):
                seen.append(dict(st))
                return real({**st, "envelope_remaining_usd": env, "subscription_blocked": "yes",
                             "today_spent_usd": 0.0, "daily_target_usd": 30.0})
            return run

        # S1 running; S1 only in api_proc (left running()); control: two caps covered -> opens
        for env, lanes, want in ((9.99, self.lanes, False), (9.99, {}, False), (10.0, self.lanes, True)):
            with self.subTest(env=env, lanes=sorted(lanes)), mock.patch.object(pol, "decide", side_effect=only_envelope(env)):
                self.assertEqual(self.c.api_launch(lanes, [self.slice_("S2")], {"S2": "ready"}, set()), want)
                self.assertEqual(seen[-1]["lanes_open"], 1)
                self.assertAlmostEqual(seen[-1]["today_spent_usd"], booked + live)  # live spend at launch
                if not want:
                    self.assertEqual(self.c.api_last, ("CLOSED", pol.HOLD))
        self.assertEqual(len(self.spawned), 2)

    def test_absent_or_bad_max_lanes_is_one_lane(self):
        for i, v in enumerate((None, "2", True, 0, 5, 2.0, -1)):
            with self.subTest(v=v):
                if v is None:
                    self.switch({"enabled": True, "per_slice_cap_usd": 5.0})
                else:
                    self.max_lanes(v)
                self.assertTrue(self.launch(self.slice_(f"A{i}")))
                self.assertFalse(self.launch(self.slice_(f"B{i}")))
                self.join(f"A{i}")
                self.c.api_proc.pop(f"A{i}")
                self.lanes.pop(f"A{i}")

    def test_oversized_or_non_utf8_switch_never_launches(self):  # CK09: byte level before JSON
        for raw in (b"{" + b" " * conveyor.API_SWITCH_MAX + b'"enabled": true}', b'{"enabled": true, "x": "\xff"}'):
            with self.subTest(n=len(raw)):
                (self.base / "api_lane.json").write_bytes(raw)
                self.assertIsNone(self.c.api_switch())
                self.assertFalse(self.launch(self.slice_("S1")))
        self.assertEqual(self.spawned, [])

    def test_nesting_bomb_switch_never_launches(self):  # APIPAR1FIX2: RecursionError is no ValueError
        for raw in (b"[" * 60000, b'{"a":' * 13000, b'{"enabled": true, "x": ' + b"[" * 50000, b'[{"a":' * 10000):
            with self.subTest(head=raw[:12]):
                self.assertLessEqual(len(raw), conveyor.API_SWITCH_MAX)  # under the byte cap: depth, not size
                with self.assertRaises(RecursionError):
                    json.loads(raw)
                (self.base / "api_lane.json").write_bytes(raw)
                self.assertIsNone(self.c.api_switch())
                self.assertFalse(self.launch(self.slice_("S1")))
        self.assertEqual((self.spawned, self.reads), ([], 0))

    def test_nesting_bomb_settings_refuses_launch(self):  # the deny list read on the same launch path
        p = self.root / conveyor.SETTINGS
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"[" * 60000)
        self.assertIn("RecursionError", conveyor.settings_refusal(self.root))
        self.assertFalse(self.launch(self.slice_("S1")))
        self.assertEqual(self.c.api_last, ("CLOSED", conveyor.settings_refusal(self.root)))  # refused there, not earlier
        self.assertEqual(self.spawned, [])


class ApiPauseTests(ApiLane):  # APIPAUSE1: run_while_paused lets only the api lane start under PAUSE
    def setUp(self):
        super().setUp()
        self.c.free_gb = 100.0  # a pass reads the disk first; dispatch is called directly here
        (self.base / "PAUSE").touch()
        self.n6_take = mock.patch.object(self.c, "n6_take", return_value=False).start()
        self.backlog = mock.patch.object(self.c, "dispatch_backlog", return_value=False).start()
        self.addCleanup(mock.patch.stopall)

    def on(self, value=True):
        self.switch({"enabled": True, "per_slice_cap_usd": 5.0, "run_while_paused": value})

    def run_dispatch(self, *slices):  # one dispatch pass over this backlog; decide() OPEN for the first slice
        slices = list(slices) or [self.slice_()]
        d = pol.Decision("OPEN", "test", "sonnet", "high", slices[0]["id"])
        with mock.patch.object(pol, "decide", return_value=d), \
                mock.patch.object(self.c, "load_backlog", return_value=(slices, [])):
            self.c.dispatch(self.lanes, [])
        return len(self.spawned)

    def band(self):
        self.c.write_status(self.lanes, [])
        return self.status()["band"]

    def test_neg_pause_blocks_api_by_default(self):
        for sw in ({"enabled": True, "per_slice_cap_usd": 5.0}, {"enabled": True, "run_while_paused": False}):
            with self.subTest(sw=sw):
                self.switch(sw)
                self.assertEqual(self.run_dispatch(), 0)
                self.assertFalse(self.c.api_only_pause())
        self.assertEqual((self.n6_take.call_count, self.backlog.call_count), (0, 0))  # APIPAUSE1FIX F6

    def test_neg_switch_truthy_string_ignored(self):
        for v in ("true", "True", 1, 1.0, "yes", [True], {"on": True}, None):
            with self.subTest(v=v):
                self.on(v)
                self.assertEqual(self.run_dispatch(), 0)
                self.assertFalse(self.c.api_only_pause())
        self.assertEqual((self.n6_take.call_count, self.backlog.call_count), (0, 0))  # APIPAUSE1FIX F6

    def test_neg_duplicate_key_refused(self):  # APIPAUSE1FIX F1: json last-wins never decides the switch
        head = '{"enabled": true, "per_slice_cap_usd": 5.0, '
        for text in (head + '"run_while_paused": false, "run_while_paused": true}',
                     head + '"run_while_paused": true, "run_while_paused": true}',  # same value twice: still refused
                     head + '"run_while_paused": true, "run_while_pause\\u0064": true}',  # escaped spelling of the key
                     '{"enabled": false, "enabled": true, "per_slice_cap_usd": 5.0, "run_while_paused": true}',
                     head + '"run_while_paused": true, "x": {"a": 1, "a": 2}}'):  # nested duplicate
            with self.subTest(text=text[-40:]):
                self.switch(text)
                self.assertIsNone(self.c.api_switch())
                self.assertFalse(self.c.api_only_pause())
                self.assertEqual(self.run_dispatch(), 0)
                self.assertNotIn(conveyor.API_ONLY_PAUSE, self.band())
        self.on()
        self.assertEqual(self.run_dispatch(), 1)  # the same fixture without a duplicate launches

    def test_neg_switch_turned_off_mid_pass(self):  # APIPAUSE1FIX F2: api_launch re-reads the pair itself
        real, seen = self.c.api_only_pause, []

        def flip():
            seen.append(real())
            self.on(False)  # the operator turns run_while_paused off after the check, enabled stays true
            return seen[-1]
        self.on()
        with mock.patch.object(self.c, "api_only_pause", side_effect=flip):
            self.assertEqual(self.run_dispatch(), 0)
        self.assertEqual(seen, [True])
        self.on()
        self.assertEqual(self.run_dispatch(), 1)  # the same pass with the switch left on launches

    def test_neg_enabled_false_no_api_only_band(self):  # APIPAUSE1FIX F5: band only when api_launch could start
        for sw in ({"run_while_paused": True}, {"enabled": False, "run_while_paused": True},
                   {"enabled": "true", "run_while_paused": True}, {"enabled": 1, "run_while_paused": True}):
            with self.subTest(sw=sw), mock.patch.object(self.c, "other_hold", return_value=False) as other:
                self.switch(sw)
                self.assertFalse(self.c.api_only_pause())
                self.assertNotIn(conveyor.API_ONLY_PAUSE, self.band())
                self.assertEqual(other.call_count, 0)  # no cc_hold `claude --version` from write_status
                self.assertEqual(self.run_dispatch(), 0)

    def test_neg_other_hold_still_blocks_api(self):
        lease = self.root / "build" / "n6" / "lease.json"
        lease.parent.mkdir(parents=True, exist_ok=True)
        cut = mock.patch.object(conveyor.conveyor_api, "cut_set", return_value=True)
        holds = {
            "breaker": (lambda: setattr(self.c, "breaker", {"reason": "x", "since": NOW}),
                        lambda: setattr(self.c, "breaker", None)),
            "disk": (lambda: setattr(self.c, "free_gb", 0.5), lambda: setattr(self.c, "free_gb", 100.0)),
            "usage": (lambda: setattr(self.c, "usage_hold", True), lambda: setattr(self.c, "usage_hold", False)),
            "memory": (lambda: setattr(self.c, "mem_hold", True), lambda: setattr(self.c, "mem_hold", False)),
            "outage": (lambda: self.c.pager_flag("outage", {"since": NOW}), lambda: self.c.pager_flag("outage", False)),
            "auth": (lambda: self.c.pager_flag("auth", {"since": NOW}), lambda: self.c.pager_flag("auth", False)),
            "lease claim": (lambda: setattr(self.c, "lease_hold", "lease_held"),
                            lambda: setattr(self.c, "lease_hold", None)),
            "n6 lease held": (lambda: lease.write_text("{not json"), lambda: lease.unlink()),
            # APIPAUSE1FIX F7: the rest of other_hold()
            "cc version": (lambda: setattr(self.c, "cc_hold", lambda: True), lambda: delattr(self.c, "cc_hold")),
            "api cut": (cut.start, cut.stop),
            "uv prune": (lambda: self.c.pager_flag("uv_prune_run", {"since": NOW}),
                         lambda: self.c.pager_flag("uv_prune_run", False)),
            "post-release throttle": (lambda: (setattr(self.c, "mem_released", NOW), setattr(self.c, "last_start", NOW)),
                                      lambda: (setattr(self.c, "mem_released", None), setattr(self.c, "last_start", 0))),
        }
        self.on()
        for name, (apply, undo) in holds.items():
            with self.subTest(hold=name):
                apply()
                try:
                    self.assertEqual(self.run_dispatch(), 0)
                    self.assertNotIn(conveyor.API_ONLY_PAUSE, self.band())
                finally:
                    undo()
        self.assertEqual(self.run_dispatch(), 1)  # the same fixture launches once every other hold is gone

    def test_neg_pause_still_blocks_claude_lanes_and_chains(self):
        self.on()
        (self.base / "inbox").mkdir(parents=True, exist_ok=True)
        prompt = self.drop("L1.md", "@jarvis lane=L1 model=sonnet effort=high base=main\nDo it.\n")
        for sid in ("CLREV-S1", "CDX-S1", "INT2"):
            with self.subTest(sid=sid):
                self.assertEqual(self.run_dispatch(self.slice_(sid)), 0)  # no chain step, even with decide() OPEN
        self.assertEqual(self.run_dispatch(), 1)  # the api lane alone
        self.assertEqual((self.n6_take.call_count, self.backlog.call_count), (0, 0))  # no N6 claim, no claude backlog
        self.assertTrue(prompt.exists())  # the inbox is not read: no claude lane started from it
        self.assertEqual((self.c.hold(), self.pushes), (True, []))  # PAUSE itself is unchanged

    def test_switch_true_runs_api_lane_under_pause(self):
        self.on()
        self.assertTrue(self.c.api_only_pause())
        self.assertEqual(self.run_dispatch(), 1)
        self.assertEqual(self.lanes["S1"]["worker"], "api")
        (self.base / "PAUSE").unlink()
        self.assertFalse(self.c.api_only_pause())  # without PAUSE the mode never applies (normal dispatch)

    def test_status_shows_api_only_pause(self):
        self.assertNotIn(conveyor.API_ONLY_PAUSE, self.band())  # switch without the key
        self.on()
        self.assertIn(conveyor.API_ONLY_PAUSE, self.band())
        (self.base / "PAUSE").unlink()
        self.assertNotIn(conveyor.API_ONLY_PAUSE, self.band())
