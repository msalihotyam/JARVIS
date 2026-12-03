"""APILANE2: the overflow (api) lane launcher in scripts/conveyor.py.

Fakes only: a fake credential reader, a fake child (no claude, no network), a fixed clock; the real
Windows Credential Manager and data/jarvis.db are never touched."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests.test_conveyor import Base, conveyor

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
        self.spawned, self.reads, self.proc = [], 0, FakeProc([usage_line()])
        self.c.read_key = self.read
        self.c.api_spawn = self.spawn
        self.c.pid_created = lambda pid: 777  # no powershell: the child's creation stamp
        self.c.pid_image = lambda pid: "claude.exe"  # no tasklist: the child is alive
        self.key_value = KEY
        self.base.mkdir(parents=True, exist_ok=True)
        self.switch({"enabled": True, "per_slice_cap_usd": 5.0, "decided_by": "test", "at": "2026-12-09T00:00:00Z"})
        (self.base / api.CREDITS_NAME).write_text(json.dumps(
            {"version": 1, "at": "2026-12-09T23:55:00Z", "remaining": {k: v[0] for k, v in api.CREDIT_GRANTS.items()}}))
        self.c.pace_raw = ("paced", 10.0, 50.0, {"ramp_starts": 2, "ramp_window_min": 15, "ramp_margin_pct": 1.0})
        self.lanes = {}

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
                "prompt": f"build/conveyor/prompts/{sid}.md", "model": "sonnet", "effort": "high", **kw}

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
        cases = [(self.slice_(tier="T2"), "sonnet"), (self.slice_(files=["scripts/conveyor.py"]), "sonnet"),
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
        self.t = NOW + 900  # the credit reading is now 1200 s old: stale
        with mock.patch.object(pol, "decide", wraps=pol.decide) as spy:
            self.c.api_track(self.lanes)
        self.assertFalse(meter.over_cap())
        self.assertAlmostEqual(spy.call_args[0][0]["running_cost_usd"], meter.usd())
        self.assertEqual(self.proc.calls, ["terminate"])
        self.assertEqual(self.stops(), ["credit reading stale"])
        self.assert_requeued("credit reading stale")

    def test_child_ignoring_the_stop_is_killed_after_the_grace(self):
        self.started(FakeProc([usage_line()], ignore=True))
        self.t = NOW + 900
        self.c.api_track(self.lanes)
        self.c.api_track(self.lanes)
        self.assertEqual(self.proc.calls, ["terminate"])  # inside the grace: still waiting
        self.assertIn("S1", self.c.api_proc)
        self.assertEqual(self.ledger_rows(), [])
        self.t += conveyor.API_STOP_GRACE_S
        self.c.api_track(self.lanes)
        self.assertEqual(self.proc.calls, ["terminate", "kill"])
        self.assertEqual(len([e for e in self.events() if e["event"] == "api_lane_kill"]), 1)
        self.assert_requeued("credit reading stale")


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
        self.assertEqual((st["per_slice_cap_usd"], st["lanes_open"], st["reading_age_s"]), (5.0, 0, 300.0))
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
