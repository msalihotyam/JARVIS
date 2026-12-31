"""N6CEDEWIRE1: the six places of scripts/conveyor.py that ask scripts/n6_cede.py who acts.

Every test runs the conveyor of tests.test_conveyor (temp root, fake claude and git, own clock). Takeover
records and gate files are written under that temp root; the signed Phase 3 is a patch, nothing else is."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import n6_act_push, n6_presence as presence, n6_reader
from jarvis.n6_ffrehearse import sandbox_git
from scripts import n6_cede
from scripts.n6_phase3_gate import Phase3
from tests import test_conveyor as tc
from tests import test_n6_act_push as ap
from tests import test_n6_push_wire as pw
from tests import test_n6_takeover as tk

LIVE_RUNNER, LIVE_REMOTE = n6_cede.PUSH_RUNNER, n6_cede.PUSH_REMOTE  # what ships, before any test replaces it
conveyor = tc.conveyor  # the copy the shared setUp builds; `from scripts import conveyor` is another one

setUpModule = tc.setUpModule
WIRED = ("R17R18", "R21", "R31", "R26")
TID = "tests.test_alpha.AlphaTests.test_one"
# the ci field ci_step leaves on a red lane, its failed log already read (failed_a1)
RED_URL = "https://github.com/x/y/actions/runs/10"
RED = {"state": "failed", "conclusion": "failure", "sha": tc.SHA_A, "failed_a1": [TID],
       "failed_of": [RED_URL, None], "url": RED_URL}  # failed_of: main (TRAINSLOT1) reads the log again without it

# What main's conveyor at 3b234c8, not wired to n6_cede, wrote for the three runs of the no-record tests: recorded
# with Wire.log_lines() on that tree (against bf1eaea only early_stop in "pass" is new, main's CONVLAND1).
# A wanted change of these events is recorded again on such a tree.
BASE_LOG = {
    "pass": r'''
{"effort": "high", "event": "dispatch", "file": "<at>-A.md", "id": "00000001", "lane": "A", "model": "opus", "ts": "<t+0>"}
{"event": "collect", "lane": "A", "src": "<root>/.claude/worktrees/wt/build/reports/A.md", "ts": "<t+0>"}
{"event": "finish", "id": "00000001", "lane": "A", "report": "<root>/build/reports/A.md", "status": "PASS", "ts": "<t+0>"}
{"event": "reader", "lane": "A", "reading": {"kind": "pass", "next": "entegre et", "summary": "testler yeşil"}, "ts": "<t+0>"}
{"event": "reader_n6", "lane": "A", "n6": {"kind": "pass", "report": "00000001", "status": "PASS"}, "ts": "<t+0>"}
{"event": "presence", "idle_s": 600, "n6": {"away_after_min": 10, "idle_s": 600, "now": "<t+120>", "pending_since": "<t+0>"}, "state": "away", "ts": "<t+120>", "was": "present"}
{"event": "power_switch", "output": "ok", "presence": "away", "rc": 0, "ts": "<t+120>"}
{"band": "full_burn", "days": 7, "error": null, "event": "pace", "limit_pct": 98, "max_lanes": 5, "mode": "full_burn", "pace_line": null, "presence": "away", "ts": "<t+120>", "usage_pct": null, "usage_source": null, "window_start": null}
{"event": "phone_restart_confirm_skipped", "reason": "no-marker", "ts": "<t+120>"}
{"candidates": [{"age_s": 20, "base": "main", "files": ["@main-checkout"], "id": "INT-2", "key": "manual", "patch_ids": ["6666666666666666666666666666666666666666"], "picks": ["2222222222222222222222222222222222222222"], "protected": false}, {"age_s": 30, "files": ["@main-checkout"], "id": "INT-3", "key": "manual", "patch_ids": ["7777777777777777777777777777777777777777"], "picks": ["3333333333333333333333333333333333333333"], "protected": false}], "chosen": "INT-2", "event": "intseq_snapshot", "main_sha": "1234567aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "ts": "<t+180>"}
{"backlog": true, "effort": "medium", "event": "dispatch", "file": "<at>-INT-2.md", "id": "00000002", "lane": "INT-2", "model": "sonnet", "route": "slice model", "tier": "T1", "ts": "<t+180>"}
{"event": "early_stop", "lane": "A", "steps": [{"id": "00000001", "output": "stopped", "rc": 0}], "ts": "<t+180>"}
lanes: A INT-2
''',
    "red": r'''
{"candidates": [{"base": "main", "id": "INT1"}], "chosen": "INT1", "event": "intseq_snapshot", "main_sha": "1234567aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "ts": "<t+0>"}
{"effort": "medium", "event": "dispatch", "file": "<at>-INT1.md", "id": "00000001", "lane": "INT1", "model": "sonnet", "ts": "<t+0>"}
{"event": "collect", "lane": "INT1", "src": "<root>/.claude/worktrees/wt/build/reports/INT1.md", "ts": "<t+60>"}
{"event": "finish", "id": "00000001", "lane": "INT1", "report": "<root>/build/reports/INT1.md", "status": "CI_PENDING", "ts": "<t+60>"}
{"branch": "ci/int1", "event": "ci_pending", "lane": "INT1", "sha": "<sha>", "ts": "<t+60>"}
{"event": "ci_rerun", "lane": "INT1", "rc": 1, "reason": "first failure", "sha": "<sha>", "ts": "<t+120>", "url": "https://github.com/x/y/actions/runs/10"}
{"event": "ci_result", "lane": "INT1", "result": "failure", "sha": "<sha>", "ts": "<t+120>", "url": "https://github.com/x/y/actions/runs/10"}
{"event": "finish", "id": "00000001", "lane": "INT1", "reason": "CI: https://github.com/x/y/actions/runs/10 failure", "status": "BLOCKED", "ts": "<t+120>"}
{"event": "reader_disabled", "ts": "<t+120>"}
{"event": "auto_fix", "files": ["jarvis/core.py", "scripts/conveyor.py"], "fix": "INT1-AFX", "lane": "INT1", "rerun": "INT1-R", "tests": 0, "ts": "<t+120>"}
{"event": "phone_restart_confirm_skipped", "reason": "no-marker", "ts": "<t+120>"}
{"candidates": [{"base": "main", "files": ["jarvis/core.py", "scripts/conveyor.py"], "id": "INT1-AFX"}], "chosen": "INT1-AFX", "event": "intseq_snapshot", "main_sha": "<sha>", "ts": "<t+120>"}
{"backlog": true, "effort": "high", "event": "dispatch", "file": "<at>-INT1-AFX.md", "id": "00000002", "lane": "INT1-AFX", "model": "opus", "route": "slice model", "tier": "T1", "ts": "<t+120>"}
{"event": "priority", "failed": [], "lane": "INT1-AFX", "pids": 0, "presence": "present", "ts": "<t+180>"}
lanes: INT1 INT1-AFX
''',
    "clean": r'''
{"effort": "high", "event": "dispatch", "file": "<at>-A.md", "id": "00000001", "lane": "A", "model": "opus", "ts": "<t+0>"}
{"event": "collect", "lane": "A", "src": "<root>/.claude/worktrees/wt/build/reports/A.md", "ts": "<t+0>"}
{"event": "finish", "id": "00000001", "lane": "A", "report": "<root>/build/reports/A.md", "status": "PASS", "ts": "<t+0>"}
{"event": "reader_disabled", "ts": "<t+0>"}
{"event": "cleanup", "lane": "A", "result": "removed", "steps": [{"cmd": "stop", "id": "00000001", "output": "stopped", "rc": 0}, {"cmd": "rm", "id": "00000001", "output": "removed", "rc": 0}], "ts": "<t+3600>"}
{"branch": "lane-a", "event": "worktree_removed", "lane": "A", "path": "<root>/.claude/worktrees/a", "ts": "<t+3600>"}
{"branch": "lane-a", "event": "branch_deleted", "lane": "A", "ts": "<t+3600>"}
{"branch": "lane-a", "decision": {"event": "cleanup", "result": "removed"}, "event": "cleanup_snapshot", "evidence": {"merged": true, "picks": {}, "receipt": "daceff495307e2fc85bbb40cb531bff1c81745bd1e6a5c1c2619397c1b4ed2a3", "report": true}, "finished_ts": "<t+0>", "head": "<sha>", "lane": "A", "main_shas": ["<sha>"], "now": "<t+3600>", "proof": {"how": "ancestor", "ref": "main"}, "status": "PASS", "timeout_s": 3600, "ts": "<t+3600>", "worktree": ".claude/worktrees/a"}
{"event": "phone_restart_confirm_skipped", "reason": "no-marker", "ts": "<t+90001>"}
lanes: A
''',
}


class Wire:
    """Mixed into a conveyor Base: a signed Phase 3, a fresh memory and records under the temp root."""

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(n6_cede, "_CONVEYOR_ACTED", OrderedDict()),
                  mock.patch.object(n6_cede, "phase3_open", lambda *a, **k: Phase3(True, "signed"))):
            p.start()
            self.addCleanup(p.stop)
        self.n6 = self.root / "build" / "n6"

    def sign(self, *groups):
        """A valid takeover record for each of `groups`: gate output, its hash, Salih's name, before now."""
        for d in ("takeover", "gates"):
            (self.n6 / d).mkdir(parents=True, exist_ok=True)
        ts = datetime.fromtimestamp(self.t - 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for i, g in enumerate(tk.GROUPS):
            if g in groups:
                gate = tk.gate_output(i)
                (self.n6 / "gates" / f"{g}.txt").write_bytes(gate)
                (self.n6 / "takeover" / f"{g}.json").write_text(json.dumps(
                    {"group": g, "gate_sha256": hashlib.sha256(gate).hexdigest(), "approved_by": "Salih",
                     "ts": ts, "revoked": False}), encoding="utf-8")

    def ev(self, kind):
        return [e for e in self.events() if e["event"] == kind]

    def log_lines(self):
        """Every event of this run with its whole payload, one JSON line each, then the background lanes.
        Clock values become seconds after the first event, the temp root <root>, a real commit <sha>."""
        evs = self.events()
        t0 = datetime.fromisoformat(evs[0]["ts"]).timestamp()
        roots = sorted({str(self.root), str(self.root.resolve())}, key=len, reverse=True)

        def norm(v):
            if isinstance(v, dict):
                return {k: norm(x) for k, x in v.items()}
            if isinstance(v, list):
                return [norm(x) for x in v]
            if isinstance(v, float) and abs(v - t0) < 86400:
                return f"<t{v - t0:+.0f}>"
            if not isinstance(v, str):
                return v
            if re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+(Z|[+-]\d\d:\d\d)?", v):
                return f"<t{datetime.fromisoformat(v).timestamp() - t0:+.0f}>"
            for r in roots:
                v = re.sub(re.escape(r), "<root>", v, flags=re.I)
            v = re.sub(r"\b[0-9a-f]{40}\b", lambda m: m[0] if m[0] == tc.MAIN or len(set(m[0])) == 1 else "<sha>", v)
            return re.sub(r"\d{8}-\d{6}-", "<at>-", v).replace("\\", "/")
        return [json.dumps(norm(e), sort_keys=True, ensure_ascii=False) for e in evs] + [
            "lanes: " + " ".join(self.fake.bg_names())]

    def same_as_base(self, scenario):
        """The run just made left what the conveyor of the base commit left (BASE_LOG), payloads included,
        and no trace of n6_cede."""
        new, old = self.log_lines(), BASE_LOG[scenario].strip().split("\n")
        for i, (a, b) in enumerate(zip(new, old)):
            at = next((k for k, (x, y) in enumerate(zip(a, b)) if x != y), 0)
            self.assertTrue(a == b, f"line {i}, char {at}: {a[at:at + 80]!r} was {b[at:at + 80]!r}")
        self.assertEqual(len(new), len(old))
        self.assertFalse((self.n6 / "cede").exists())

    def turns(self):
        """(group, who) of every n6_cede event."""
        return [(e["group"], e["who"]) for e in self.ev("n6_cede")]

    def read_a_report(self, status="PASS", kind="pass"):
        """R26: lane A ends with `status` and the reader answers `kind`."""
        self.key = tc.KEY
        self.reply = tc.answer({"kind": kind, "summary": "testler yeşil", "next": "entegre et"})
        self.drop("a.md", tc.HDR.format("A"))
        self.c.pass_once()
        self.report("A", status)
        self.c.pass_once()
        return self.lanes()["A"].get("reading")

    def go_away(self):
        """R10: the power switch is on and Salih leaves."""
        (self.base / "pace.json").write_text(json.dumps({
            "power_switch": True, "power_switch_cmd": ["LC.exe", "--activate", "{plan}"],
            "power_switch_query_cmd": ["LCQ.exe", "--status"]}), encoding="utf-8")
        self.git.fail[("LC.exe",)] = (0, "ok")
        self.git.fail[("LCQ.exe",)] = (0, tc.OWN_ACTIVE)
        self.git.fail[("powercfg",)] = (0, tc.OWN_ACTIVE)
        self.idle = 600
        for _ in range(3):
            self.c.pass_once()
            self.t += 60
        self.assertEqual(self.status()["presence"]["state"], "away")

    def switched(self):
        return [c for c in self.git.calls if c[0] == "LC.exe"]

    def red_ci(self, **ci):
        """R17R18: the blocked branch of one integration lane whose own CI run is red."""
        ln = {"finished_ts": 7.0, "ci": {**RED, **ci}}
        chains = {}

        def fix(name, ln, chains, _ap):
            chains[name] = "queued"
            ln["auto_fix"] = "auto-fix queued"
        with mock.patch.object(self.c, "auto_fix", side_effect=fix) as fixed:
            self.c.fix_or_cede("INT1", ln, chains, {})
            self.c.fix_or_cede("INT1", ln, chains, {})  # a lost state file: the same red comes again
        return fixed.call_count, ln, chains

    def int_rows(self, **second):
        """R31: two ready integration slices; backlog order is INT-2 then INT-3, N6's order INT-3 first."""
        def row(i, age, **kw):
            return {"id": f"INT-{i}", "picks": [str(i) * 40], "files": ["@main-checkout"], "key": "manual",
                    "protected": False, "patch_ids": [str(i + 4) * 40], "age_s": age, **kw}
        self.backlog(row(2, 20), row(3, 30, **second))


class WireTests(Wire, tc.Base):

    def test_neg_no_record_pass_is_unchanged(self):
        """R26, R10 and R31: same events, payloads and lanes as the base commit left."""
        self.assertEqual(self.read_a_report()["kind"], "pass")
        self.go_away()
        self.int_rows()
        self.c.pass_once()
        self.same_as_base("pass")
        self.assertEqual(self.c.fix_or_cede("X", {}, {}, {}), None)
        self.assertEqual((self.turns(), self.ev("error")), ([], []))

    def test_neg_one_group_record_leaves_the_others(self):
        self.sign("R17R18")
        self.assertEqual(self.read_a_report()["kind"], "pass")
        self.go_away()
        self.assertEqual(self.switched(), [["LC.exe", "--activate", "JarvisFocus"]])
        self.int_rows()
        self.c.pass_once()
        self.assertIn("INT-2", self.fake.bg_names())
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.red_ci()[0], 1)
        self.assertEqual({g for g, _ in self.turns()}, {"R17R18"})

    def test_neg_r31_no_record_conveyor_sequences(self):
        self.int_rows()
        self.c.pass_once()
        self.assertIn("INT-2", self.fake.bg_names())  # backlog order, not N6's age order
        self.assertNotIn("INT-3", self.fake.bg_names())
        self.assertIsNone(self.c.int_open)

    def test_neg_r26_no_record_conveyor_reads(self):
        with mock.patch.dict(n6_cede.WIRED, {"R26": self.fail}):
            r = self.read_a_report("BLOCKED", "blocked")
        self.assertEqual((r["kind"], r["summary"]), ("blocked", "testler yeşil"))
        self.assertEqual([e["lane"] for e in self.ev("reader")], ["A"])

    def test_neg_r10_no_record_conveyor_keeps_power(self):
        with mock.patch.dict(n6_cede.WIRED, {"R10": self.fail}):
            self.go_away()
        self.assertEqual(self.switched(), [["LC.exe", "--activate", "JarvisFocus"]])

    def test_each_ceded_group_acts_once(self):
        """R21 has its own test on a real worktree (WireCleanTests)."""
        self.sign(*WIRED)
        self.assertEqual(self.read_a_report("BLOCKED", "blocked")["kind"], "blocked")
        self.assertEqual(len(self.ev("reader")), 1)
        plan = presence.PowerProposal(presence.AWAY, "JarvisFocus", True)
        with mock.patch.object(self.c, "power_approval",
                               lambda ref: (presence.PowerApproval(plan, ref), self.t)):
            self.go_away()
        self.assertEqual(self.switched(), [["LC.exe", "--activate", "JarvisFocus"]])
        fixes, ln, chains = self.red_ci()
        self.assertEqual((fixes, chains, ln["auto_fix"]), (1, {"INT1": "queued"}, "auto-fix queued"))
        self.int_rows()
        self.c.pass_once()
        self.assertIn("INT-3", self.fake.bg_names())  # N6's order: the older one first
        self.assertNotIn("INT-2", self.fake.bg_names())
        self.assertIsNone(self.c.int_open)  # it became a lane: N6's claim on it is not given back
        acted = [g for g, who in self.turns() if who == "n6"]
        self.assertEqual(sorted(acted), ["R17R18", "R26", "R31"])
        self.assertEqual(self.ev("error"), [])

    def test_neg_a_signed_r10_cedes_nothing(self):
        """N6R10OUT1: with every group ceded and a hand-made R10 signature the conveyor keeps the power plan."""
        self.sign(*tk.GROUPS)
        gate = tk.gate_output(len(tk.GROUPS) - 1).replace(b"R19R20: ", b"R10: READY\nR19R20: ")
        (self.n6 / "gates" / "R10.txt").write_bytes(gate)
        rec = json.loads((self.n6 / "takeover" / "R26.json").read_text(encoding="utf-8"))
        rec |= {"group": "R10", "gate_sha256": hashlib.sha256(gate).hexdigest()}
        (self.n6 / "takeover" / "R10.json").write_text(json.dumps(rec), encoding="utf-8")
        with mock.patch.dict(n6_cede.WIRED, {"R10": self.fail}):
            self.go_away()
        self.assertEqual(self.switched(), [["LC.exe", "--activate", "JarvisFocus"]])
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.ev("error"), [])

    def test_ceded_power_without_an_approval_switches_nothing(self):
        """R10 is retired; were it still ceded, no approval would mean no switch."""
        self.sign(*WIRED)
        real = n6_cede.ceded
        with mock.patch.object(n6_cede, "ceded",
                               lambda g, d: n6_cede.Ceded(True, "signed") if g == "R10" else real(g, d)):
            self.go_away()
        self.assertEqual(self.switched(), [])
        self.assertEqual(self.turns(), [("R10", "n6")])

    def test_unusable_module_leaves_the_act_with_the_conveyor(self):
        self.sign(*WIRED)
        with mock.patch.object(n6_cede, "desk_at", side_effect=ValueError("no desk")):
            self.assertEqual(self.read_a_report("BLOCKED", "blocked")["kind"], "blocked")
        (ev,) = self.ev("error")
        self.assertIn("n6_cede R26: ValueError: no desk", json.dumps(ev))

    def test_raising_facts_start_nothing_and_are_reported(self):
        self.sign(*WIRED)
        act = mock.Mock()
        who, answer = self.c.cede("R26", ("A", 1), act, mock.Mock(side_effect=OSError("gone")))
        self.assertEqual((who, answer, act.call_count), ("n6", None, 0))
        self.assertEqual(self.turns(), [("R26", "n6")])

    def test_neg_ceded_reader_leaves_other_reports_with_the_conveyor(self):
        """N6 speaks on blocked and stalled reports only: a PASS keeps its reading as before."""
        self.assertEqual(set(conveyor.N6_READS), set(n6_reader.STATUS_WORDS))
        self.sign(*WIRED)
        self.assertEqual(self.read_a_report()["kind"], "pass")
        self.assertEqual((len(self.ev("reader")), self.turns()), (1, []))

    def test_neg_invalid_reader_output_stays_with_the_conveyor(self):
        self.sign(*WIRED)
        ln = {"status": "BLOCKED", "finished_ts": 1.0}
        self.c.reading_or_cede("A", ln, {"kind": "needs_orchestrator"}, {"raw": "?"})
        self.assertEqual((ln["reading"]["kind"], self.turns()), ("needs_orchestrator", []))

    def test_neg_blocked_without_a_red_ci_goes_the_old_way(self):
        self.sign(*WIRED)
        for ci in ({"state": "success"}, {"sha": None}):
            with self.subTest(ci=ci):
                self.assertEqual(self.red_ci(**ci)[0], 2)  # auto_fix itself says "never a second"
        self.assertEqual(self.turns(), [])

    def test_red_ci_that_n6_refuses_is_noted_on_the_lane(self):
        self.sign(*WIRED)
        fixes, ln, chains = self.red_ci(failed_a1=[])
        self.assertEqual((fixes, chains), (0, {}))
        self.assertIn("N6 has this group and queued no fix", ln["auto_fix"])

    def test_a_red_lane_without_test_ids_gets_the_conveyors_own_fix(self):
        """A lint or setup failure: the log was read and names no test. The same red twice is one fix."""
        self.sign("R17R18")
        fixes, ln, chains = self.red_ci(failed_a1=[], log_read=True)
        self.assertEqual((fixes, chains, ln["auto_fix"]), (1, {"INT1": "queued"}, "auto-fix queued"))
        told = [(e["group"], e["who"], e["reason"]) for e in self.ev("n6_cede")]
        self.assertEqual(told[:2], [("R17R18", "n6", "signed; nothing: not_proposed: no_failing_ids"),
                                    ("R17R18", "conveyor", "passed_back_by_n6: no_failing_ids")])
        self.assertEqual([who for _, who, _ in told[2:]], ["nobody"])

    def test_neg_only_the_marker_of_a_read_log_passes_back(self):
        self.sign("R17R18")
        for n, read in enumerate((False, 1, "yes", None)):
            with self.subTest(read=read):
                self.assertEqual(self.red_ci(failed_a1=[], log_read=read, sha=str(n) * 40)[0], 0)

    def test_neg_a_run_without_a_log_of_its_own_ignores_an_old_marker(self):
        """A stacked or cancelled run: the marker belongs to the lane's own failed run, like the ids."""
        self.sign("R17R18")
        for n, end in enumerate(("cancelled", None)):
            with self.subTest(end=end):
                self.assertEqual(self.red_ci(failed_a1=[], log_read=True, conclusion=end, sha=str(n) * 40)[0], 0)

    def test_the_marker_is_set_only_for_a_log_that_was_read_now(self):
        fresh = {k: v for k, v in RED.items() if not k.startswith("failed_")}
        for name, any_lane, log, read in (("INT1", True, (0, "ruff failed\n"), True),
                                          ("INT2", True, (1, "HTTP 502"), None), ("INT3", True, (0, " "), None),
                                          ("INT-TRAIN1", False, (0, "ruff failed\n"), None)):
            with self.subTest(name=name, log=log), mock.patch.object(self.c, "cmd", return_value=log) as asked:
                ci = {**fresh, "log_read": True}  # left from an earlier attempt
                self.assertEqual(self.c.ci_failed_log(name, ci, RED_URL, any_lane=any_lane), [])
                asked.assert_called_once()
                self.assertEqual(ci.get("log_read"), read)

    def test_neg_a_ci_field_that_is_no_mapping_goes_the_old_way(self):
        self.sign(*WIRED)
        for ci in ("failed", ["failed"], 5):
            with self.subTest(ci=ci), mock.patch.object(self.c, "auto_fix") as fixed:
                self.c.fix_or_cede("INT1", {"finished_ts": 7.0, "ci": ci}, {}, {})
                fixed.assert_called_once()
        self.assertEqual(self.turns(), [])

    def test_neg_no_record_leaves_no_note_of_n6_on_the_lane(self):
        ln = {"finished_ts": 7.0, "ci": dict(RED)}
        with mock.patch.object(self.c, "auto_fix") as fixed:
            self.c.fix_or_cede("INT1", ln, {}, {})
        fixed.assert_called_once()
        self.assertEqual(ln, {"finished_ts": 7.0, "ci": RED})

    def test_neg_a_fix_that_was_not_queued_is_not_told_as_queued(self):
        """auto_fix that skips, or finds the lane's one chain already there, queued nothing."""
        self.sign(*WIRED)
        reasons = []
        for sha, had, queues in ((tc.SHA_A, {}, True), (tc.SHA_B, {}, False), ("c" * 40, {"INT1": "old"}, False)):
            chains = dict(had)
            with mock.patch.object(self.c, "auto_fix",
                                   side_effect=lambda n, _l, ch, _a, q=queues: ch.update({n: "new"}) if q else None):
                self.c.fix_or_cede("INT1", {"finished_ts": 7.0, "ci": {**RED, "sha": sha}}, chains, {})
            reasons.append(self.ev("n6_cede")[-1]["reason"])
        self.assertEqual(reasons, ["signed; queued: queued"] + ["signed; refused: queue_failed"] * 2)

    def test_neg_stacked_red_ci_is_refused_with_its_reason(self):
        """A stacked failure has no test ids (ci_step): N6 refuses, nobody acts for it, the event says why."""
        self.sign(*WIRED)
        ln = {"finished_ts": 7.0, "ci": {"state": "failed", "sha": tc.SHA_A, "stacked_on": "INT0"}}
        with mock.patch.object(self.c, "auto_fix") as fixed:
            self.c.fix_or_cede("INT1", ln, {}, {})
        fixed.assert_not_called()
        (ev,) = self.ev("n6_cede")
        self.assertEqual((ev["group"], ev["who"]), ("R17R18", "n6"))
        self.assertIn("no_failing_ids", ev["reason"])
        self.assertIn("N6 has this group and queued no fix", ln["auto_fix"])

    def test_neg_a_cancelled_run_reads_no_log_and_is_refused(self):
        self.sign(*WIRED)
        self.assertEqual(self.red_ci(conclusion="cancelled")[0], 0)
        self.assertIn("no_failing_ids", self.ev("n6_cede")[0]["reason"])

    def test_neg_a_crash_after_the_claim_keeps_the_sha_until_a_new_one(self):
        """N6 queued the fix and the process died before the state was saved: the same sha stays claimed
        for good, as an event with a reason; the sha of the next attempt is a new key."""
        self.sign(*WIRED)

        def red(sha, finished_ts):
            chains = {}
            ln = {"finished_ts": finished_ts, "ci": {**RED, "sha": sha}}
            with mock.patch.object(self.c, "auto_fix", side_effect=lambda n, _l, ch, _a: ch.update({n: 1})) as fixed:
                self.c.fix_or_cede("INT1", ln, chains, {})
            return fixed.call_count, self.ev("n6_cede")[-1]["who"], self.ev("n6_cede")[-1]["reason"]

        self.assertEqual(red(tc.SHA_A, 7.0)[:2], (1, "n6"))
        self.t += 30 * 86400
        self.sign(*WIRED)
        for finished_ts, who in ((7.0, "nobody"), (8.0, "n6")):  # the same key, then a new finished_ts
            with self.subTest(finished_ts=finished_ts):
                fixes, by, reason = red(tc.SHA_A, finished_ts)
                self.assertEqual((fixes, by), (0, who))
                self.assertIn("already_claimed", reason)
        self.assertEqual(red("b" * 40, 9.0)[:2], (1, "n6"))
        self.assertIn("a new candidate sha", " ".join(n6_cede.__doc__.split()))

    def test_ceded_order_without_a_choice_starts_no_integration(self):
        self.sign(*WIRED)
        self.int_rows()
        with mock.patch.dict(n6_cede.WIRED, {"R31": lambda _desk, **_kw: n6_cede.Acted(False, "nothing")}):
            self.c.pass_once()
        self.assertEqual([n for n in self.fake.bg_names() if n.startswith("INT")], [])
        self.assertIsNone(self.c.int_open)

    def test_order_without_a_choice_asks_once_per_slice_and_lets_other_lanes_go(self):
        self.sign(*WIRED)
        self.int_rows()
        ints = json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"]
        self.backlog(*ints, {"id": "B", "files": ["b.py"]})
        with mock.patch.dict(n6_cede.WIRED, {"R31": lambda _desk, **_kw: n6_cede.Acted(False, "nothing")}):
            self.c.pass_once()
        self.assertEqual([n for n in self.fake.bg_names() if n in ("INT-2", "INT-3", "B")], ["B"])
        self.assertEqual(self.turns(), [("R31", "n6")] * 2)

    def test_neg_order_never_offers_a_capped_or_waiting_slice(self):
        self.sign(*WIRED)
        self.int_rows()
        rows = json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"]
        for state, capped in (("ready", {"INT-3"}), ("waits: files", set())):  # INT-3 would be N6's first
            with self.subTest(state=state):
                got = self.c.int_choice(rows[0], rows, {"INT-2": "ready", "INT-3": state}, {}, capped)
                self.assertEqual((got or {}).get("id"), "INT-2")
                self.c.int_release()

    def test_choice_that_did_not_start_is_asked_again(self):
        self.sign(*WIRED)
        rows, view = self.two_ready()
        for _ in range(2):  # the first choice never became a lane
            self.c.int_release()  # as every turn of dispatch_backlog begins
            self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")
        self.c.int_open = None  # it started
        self.c.int_release()
        self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-2")

    def two_ready(self):
        self.int_rows()
        return (json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"],
                {"INT-2": "ready", "INT-3": "ready"})

    def held(self):
        """The INT claims on disk, by INT."""
        return sorted(p.read_text(encoding="utf-8").split(" ")[0] for p in (self.n6 / "cede" / "seq").glob("*.claim"))

    def int_told(self):
        return [(e["state"], e["lane"], e.get("reason")) for e in self.ev("n6_int_claim")]

    def restart(self):
        self.c.release_lock()
        self.t += 1
        self.c = conveyor.Conveyor(
            self.root, self.fake, now=lambda: self.t, send=lambda text, **kw: self.pushes.append(text) or "sent",
            post=self.fake_post, key=lambda: self.key, cmd=self.git, disk=self.fake_disk,
            projects=self.root / "projects", mem=lambda: self.memory, idle=lambda: self.idle, procs=self.procs,
            net=lambda: self.net, popen=self.fake_popen)
        self.assertTrue(self.c.acquire_lock())

    def test_a_restart_frees_the_claim_of_an_int_that_never_started(self):
        """F1: the conveyor died between N6's claim and the start; the next one frees it, once."""
        self.sign(*WIRED)
        rows, view = self.two_ready()
        self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")
        self.assertEqual(self.held(), ["INT-3"])
        self.restart()
        self.c.pass_once()
        self.assertIn("INT-3", self.fake.bg_names())
        self.assertEqual(self.int_told(), [("released", "INT-3", None), ("starting", "INT-3", None)])
        self.assertEqual(self.held(), ["INT-3"])  # its own claim now
        self.restart()
        self.t += 60
        self.c.pass_once()
        self.assertEqual([x for x in self.int_told() if x[0] == "released"], [("released", "INT-3", None)])
        self.assertIn("INT-3", self.held())

    def test_neg_a_restart_keeps_a_claim_whose_int_may_have_started(self):
        """F1, the safe side: a dispatch, a begun start, a doubt or an events file nobody can read."""
        main = self.c.main_head()
        for kind, kw in (("dispatch", {}), ("n6_int_claim", {"state": "starting", "main": main}),
                         ("n6_int_claim", {"state": "in_doubt", "main": main}), (None, {})):
            with self.subTest(kind=kind, **kw):
                self.sign(*WIRED)
                rows, view = self.two_ready()
                self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")
                if kind:
                    self.c.event(kind, lane="INT-3", **kw)
                self.restart()
                with mock.patch.object(conveyor, "EVENTS_SCAN_MAX_BYTES", 1 << 20 if kind else 1):
                    self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-2")
                self.assertEqual(self.held(), ["INT-2", "INT-3"])
                self.assertNotIn("released", [x[0] for x in self.int_told()])
                self.tearDown()
                self.doCleanups()
                self.setUp()

    def test_neg_a_restart_keeps_a_claim_when_a_bad_log_line_names_its_int(self):
        """F1: a dispatch line glued to a torn one, or over the line cap, is no proof that nothing started."""
        good = '{"event": "dispatch", "lane": "INT-3"'
        for name, line in (("torn", '{"event": "pa' + good + "}"),
                           ("long", good + ', "pad": "' + "x" * conveyor.EVENTS_LINE_MAX + '"}')):
            with self.subTest(name):
                self.sign(*WIRED)
                rows, view = self.two_ready()
                self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")
                with open(self.c.base / "events.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                self.restart()
                self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-2")
                self.assertEqual(self.held(), ["INT-2", "INT-3"])
                self.tearDown()
                self.doCleanups()
                self.setUp()

    def test_neg_a_released_start_does_not_hold_the_claim_of_a_later_one(self):
        self.sign(*WIRED)
        rows, view = self.two_ready()
        self.c.event("n6_int_claim", state="starting", lane="INT-3", main=self.c.main_head())
        self.c.event("n6_int_claim", state="released", lane="INT-3", main=self.c.main_head())
        self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")
        self.restart()
        self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")

    def test_every_way_out_without_a_start_frees_the_claim(self):
        """F1: capped, prompt gone, header refused, N6 took the files, start failed: nothing stays on disk."""
        real, run, header = self.c.slice_text, self.c.run, conveyor.check_header

        def gone(s, *a):  # readable for the choice, gone for the dispatch
            if self.c.int_open:
                raise FileNotFoundError("prompt")
            return real(s, *a)

        def no_process(error):
            def start(args, **kw):
                if "--bg" in args:
                    raise error("claude.exe")
                return run(args, **kw)
            return start
        ways = {"capped": (self.c, "cap_full", lambda _lanes, _worker: True), "prompt": (self.c, "slice_text", gone),
                "header": (conveyor, "check_header",  # another model than the backlog was judged with
                           lambda text, *a: ({"model": "x"}, []) if self.c.int_open else header(text, *a)),
                "n6 lease": (self.c, "n6_fresh", lambda _name: True),
                "failed": (self.c, "run", lambda args, **kw: (1, "no") if "--bg" in args else run(args, **kw)),
                "no program": (self.c, "run", no_process(FileNotFoundError)),
                "locked program": (self.c, "run", no_process(PermissionError)),
                "refused arguments": (self.c, "run", no_process(ValueError))}
        self.sign(*WIRED)
        self.int_rows()
        for way, (owner, name, fake) in ways.items():
            with self.subTest(way=way):
                with mock.patch.object(owner, name, side_effect=fake) as faked:
                    self.c.pass_once()
                self.assertTrue(faked.called)
                self.assertEqual((self.held(), self.c.int_open), ([], None))
                self.assertEqual(self.fake.bg_names(), [])
                self.t += 60
        self.assertEqual({x[1] for x in self.int_told() if x[0] == "released"}, {"INT-2", "INT-3"})
        self.t += 60
        self.c.pass_once()
        self.assertIn("INT-3", self.fake.bg_names())

    def test_neg_a_start_that_may_have_made_a_session_keeps_its_claim(self):
        """F1, the safe side: the start call timed out, or answered without an id."""
        run = self.c.run
        for way in ("timeout", "no id"):
            with self.subTest(way=way):
                self.sign(*WIRED)
                self.int_and({"id": "B", "files": ["b.py"]}, skip=1)

                def start(args, **kw):
                    if "--bg" not in args or "INT-3" not in args:
                        return run(args, **kw)
                    if way == "timeout":
                        raise conveyor.subprocess.TimeoutExpired(args, 60)
                    return 0, "started"
                with mock.patch.object(self.c, "run", side_effect=start):
                    self.c.pass_once()
                self.assertEqual(self.held(), ["INT-3"])
                self.assertEqual([x[0] for x in self.int_told()], ["starting", "in_doubt"])
                self.t += 60
                self.c.pass_once()
                self.assertNotIn("INT-3", self.fake.bg_names())  # never a second one on this main
                self.tearDown()
                self.doCleanups()
                self.setUp()
                run = self.c.run

    def test_the_reader_agreement_row_keeps_the_readers_own_word(self):
        """RLFIX F6: N6's word is a second fact: it stands next to the reader's, never in the word that is counted."""
        for status, word in (("BLOCKED", "blocked"), ("STUCK", "stalled")):
            with self.subTest(status=status):
                self.sign(*WIRED)
                reading = self.read_a_report(status, "pass")
                (row,) = self.ev("reader_n6")
                self.assertEqual((row["n6"]["kind"], row["n6"]["status"]), ("pass", status))
                (told,) = self.ev("reader")
                self.assertEqual((reading["kind"], told["reading"]["kind"], reading["n6"]), ("pass", "pass", word))
            self.fresh()

    def read_without_report(self, _status, kind):
        """R26 on the idle watchdog's path: lane A writes no report, is nudged once and ends STUCK."""
        self.key = tc.KEY
        self.reply = tc.answer({"kind": kind, "summary": "ilerlemiyor", "next": "bak"})
        self.drop("a.md", tc.HDR.format("A"))
        self.c.pass_once()
        agent = self.fake.agent("A")
        for _ in range(2):  # the nudge, then STUCK
            agent.update(status="idle")
            self.c.pass_once()
            self.t += conveyor.IDLE_NO_REPORT_S
            self.c.pass_once()
        self.assertEqual((self.lanes()["A"]["status"], self.lanes()["A"].get("report")), ("STUCK", None))
        return self.lanes()["A"].get("reading")

    def read_column(self, status, kind, *signed, read=None):
        """One run of the reader: (reading, events but N6's own, N6's own events, Salih's ids, attention items).
        The reading's "at" is left out: each run has its own clock, and the events carry it as an offset."""
        self.sign(*signed)
        reading = (read or self.read_a_report)(status, kind)
        self.assertIsNotNone(reading, "the reader's reading is lost")
        reading.pop("at")
        own = [e for e in self.ev("n6_cede") if e["group"] == "R26"]
        lines = [x for x in self.log_lines() if '"event": "n6_cede"' not in x]
        items = self.c.attention(self.lanes())
        got = reading, lines, own, set(self.c.salih), [(i[0], i[1]) for i in items]
        self.fresh()
        return got

    def test_the_readers_reading_is_the_same_with_and_without_a_record(self):
        """RLFIX2 F1: every reader kind on both statuses N6 judges. Signed adds reading["n6"] and N6's own event."""
        for status, word in (("BLOCKED", "blocked"), ("STUCK", "stalled")):
            for kind in conveyor.READER_KINDS:
                with self.subTest(status=status, kind=kind):
                    reading, lines, own, salih, items = self.read_column(status, kind)
                    self.assertEqual((reading["kind"], own, "n6" in reading), (kind, [], False))
                    self.assertEqual("A" in salih, kind == "needs_salih")  # Salih's own page for it
                    signed = self.read_column(status, kind, *WIRED)
                    self.assertEqual({k: v for k, v in signed[0].items() if k != "n6"}, reading)
                    self.assertEqual(signed[0]["n6"], word)
                    self.assertEqual(signed[1], lines)  # the "reader" and "reader_n6" payloads included
                    ((who, reason),) = [(e["who"], e["reason"]) for e in signed[2]]
                    self.assertEqual((who, reason), ("n6", f"signed; forwarded: {word}"))
                    self.assertEqual(signed[3:], (salih, items))

    def test_neg_a_refusal_or_failure_of_n6_never_costs_the_reading(self):
        """RLFIX2 F1: N6 gives no word on it: all is as without a record, but for N6's own event."""
        real = n6_cede.WIRED["R26"]

        def rewrites(desk, **kw):
            Path(kw["path"]).write_text("STATUS: BLOCKED\n", encoding="utf-8")
            return real(desk, **kw)

        for way, status, read, act, why in (
                ("no report", "STUCK", self.read_without_report, real, "report not exact"),
                ("rewritten", "BLOCKED", None, rewrites, "report changed"),
                ("raises", "BLOCKED", None, mock.Mock(side_effect=OSError("x")), "act raised OSError"),
                ("no status", "STUCK", None, lambda desk, **kw: real(desk, **{**kw, "status": "?"}), "refused")):
            for kind in ("pass", "needs_salih"):  # every kind: the test above
                with self.subTest(way=way, kind=kind):
                    plain = self.read_column(status, kind, read=read)
                    self.assertEqual((plain[0]["kind"], "A" in plain[3]), (kind, kind == "needs_salih"))
                    with mock.patch.dict(n6_cede.WIRED, {"R26": act}):
                        signed = self.read_column(status, kind, *WIRED, read=read)
                    ((told, reason),) = [(e["who"], e["reason"]) for e in signed[2]]
                    self.assertEqual(told, "n6")
                    self.assertIn(why, reason)
                    self.assertEqual((signed[:2], signed[3:]), (plain[:2], plain[3:]))  # no "n6" in the reading

    def worker(self, kind, start):
        """The ready INT-3 for the worker `kind`, whose start call is `start`."""
        self.sign(*WIRED)
        self.int_rows(worker=kind, **({"linux_ok": True} if kind == "jules" else {}))
        rows = json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"]
        self.backlog(*[r for r in rows if r["id"] == "INT-3"])
        self.git.fail[("git", "worktree", "add")] = (0, "")
        fake = mock.Mock(procs={"old": 1})
        fake.admit.return_value = (15, None)
        fake.start.side_effect = start
        setattr(self.c, kind, fake)
        return fake

    def fresh(self):
        self.tearDown()
        self.doCleanups()
        self.setUp()

    def test_a_worker_launch_that_did_not_happen_frees_the_claim(self):
        """RLFIX F10: one rule for every worker: raised before a process or a session existed."""
        for kind in ("codex", "jules"):
            for error in (FileNotFoundError, PermissionError, ValueError):
                with self.subTest(kind=kind, error=error.__name__):
                    fake = self.worker(kind, error("no program"))
                    self.c.pass_once()
                    fake.start.assert_called_once()
                    self.assertEqual((self.held(), self.c.int_open, self.c.start_doubt), ([], None, set()))
                    self.assertEqual([x[0] for x in self.int_told()], ["starting", "released"])
                    self.t += 60
                    self.c.pass_once()
                    self.assertEqual(fake.start.call_count, 2)  # tried again on the same main
                self.fresh()

    def test_neg_a_worker_launch_that_may_have_happened_keeps_its_claim(self):
        """RLFIX F10, the safe side: an unsure error, no id, or an error after the process was made."""
        def made(error):
            def start(*_a, **_kw):
                self.c.codex.procs["new"] = 1
                raise error("taskkill")
            return start
        ways = [(kind, name, start) for kind in ("codex", "jules") for name, start in (
            ("unsure", RuntimeError("no id")), ("plain OSError", OSError("log not closed")),
            ("timeout", conveyor.subprocess.TimeoutExpired("x", 60)), ("no id", lambda *_a, **_kw: None))]
        ways += [("codex", "made " + e.__name__, made(e)) for e in (FileNotFoundError, PermissionError, ValueError)]
        for kind, name, start in ways:
            with self.subTest(kind=kind, way=name):
                fake = self.worker(kind, start)
                self.c.pass_once()
                self.assertEqual(self.held(), ["INT-3"])
                self.assertEqual([x[0] for x in self.int_told()], ["starting", "in_doubt"])
                self.t += 60
                self.c.pass_once()
                fake.start.assert_called_once()  # never a second one on this main
            self.fresh()

    def test_neg_a_start_whose_timed_out_process_cannot_be_killed_keeps_its_claim(self):
        """RLFIX F10: subprocess.run kills after a timeout; a refused kill is an error of a live process."""
        real = self.c.run

        def run(args, **kw):
            if "--bg" not in args:
                return real(args, **kw)
            try:
                raise conveyor.subprocess.TimeoutExpired("claude", 120)
            except conveyor.subprocess.TimeoutExpired:
                raise PermissionError("kill refused")
        self.sign(*WIRED)
        self.int_rows()
        with mock.patch.object(self.c, "run", run):
            self.c.pass_once()
        self.assertIn("INT-3", self.held())
        self.assertIn("INT-3", self.c.start_doubt)

    def test_a_claimed_int_is_left_out_and_the_next_one_goes_in_the_same_pass(self):
        """F3: N6's first is claimed on this main; the free INT starts at once, told by one event."""
        self.sign(*WIRED)
        self.int_rows()
        self.c.event("dispatch", lane="INT-3")
        n6_cede.desk_at(self.root, self.c.now, self.c.event)  # makes the folders
        self.assertEqual(n6_cede.Claims(self.n6 / "cede" / "seq").claim(n6_cede.event_key("INT-3", self.c.main_head())), True)
        self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), ["INT-2"])
        self.t += 60
        self.c.pass_once()
        self.assertEqual([x for x in self.int_told() if x[0] == "left_out"],
                         [("left_out", "INT-3", "already_claimed")])

    def test_an_unreadable_prompt_leaves_out_only_its_own_int(self):
        """F4: the prompt of N6's first is gone after the backlog was judged; the other INT starts."""
        self.sign(*WIRED)
        rows, view = self.two_ready()
        real = self.c.slice_text
        for error in (FileNotFoundError("x"), PermissionError("x"), UnicodeDecodeError("utf-8", b"x", 0, 1, "x"),
                      ValueError("x")):
            with self.subTest(error=type(error).__name__):
                def text(s, *a, error=error):
                    if s["id"] == "INT-3":
                        raise error
                    return real(s, *a)
                with mock.patch.object(self.c, "slice_text", side_effect=text):
                    for _ in range(2):
                        self.c.int_release()
                        self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-2")
                self.assertEqual([x for x in self.int_told() if x[0] == "left_out"][-1],
                                 ("left_out", "INT-3", "prompt: " + type(error).__name__))
        self.assertEqual(len([x for x in self.int_told() if x[0] == "left_out"]), 4)

    def test_neg_a_report_rewritten_while_it_is_read_is_not_forwarded(self):
        """F6: N6 gets the digest of the text the reader saw, not of the file as it is afterwards."""
        self.sign(*WIRED)
        real, seen = n6_cede.WIRED["R26"], []

        def reader(desk, **kw):
            seen.append(kw["sha256"])
            Path(kw["path"]).write_text("STATUS: BLOCKED\n", encoding="utf-8")
            return real(desk, **kw)
        with mock.patch.dict(n6_cede.WIRED, {"R26": reader}):
            self.assertNotIn("n6", self.read_a_report("BLOCKED", "blocked"))
        (ev,) = self.ev("n6_cede")
        self.assertEqual((len(seen), len(seen[0]), ev["who"]), (1, 64, "n6"))
        self.assertIn("refused", ev["reason"])

    def int_and(self, other, skip=0):
        """The ready INT slices from `skip` on, then one more slice. With INT-3 alone no second question of
        the same pass gives the claim back first."""
        self.int_rows()
        ints = json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))["slices"]
        self.backlog(*ints[skip:], other)

    def test_neg_a_capped_choice_is_given_back_though_a_codex_lane_started(self):
        self.sign(*WIRED)
        self.int_and({"id": "CX1", "worker": "codex"}, skip=1)
        with mock.patch.object(self.c, "start_codex", side_effect=lambda n, b, t, row=None: "cx-" + n) as codex, \
                mock.patch.object(self.c, "cap_full", side_effect=lambda _lanes, worker: worker == "claude"):
            self.c.pass_once()
        self.assertEqual([c.args[0] for c in codex.call_args_list], ["CX1"])
        self.assertEqual(self.fake.bg_names(), [])
        self.t += 60
        self.c.pass_once()
        self.assertIn("INT-3", self.fake.bg_names())  # a Claude place came free on the same main
        self.assertIsNone(self.c.int_open)

    def test_neg_a_failed_start_is_given_back_though_another_lane_started(self):
        self.sign(*WIRED)
        self.int_and({"id": "B", "files": ["b.py"]}, skip=1)
        start = self.c.start
        with mock.patch.object(self.c, "start", side_effect=lambda n, *a, **kw:
                               None if n.startswith("INT") else start(n, *a, **kw)):
            self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), ["B"])
        self.t += 60
        self.c.pass_once()
        self.assertIn("INT-3", self.fake.bg_names())
        self.assertIsNone(self.c.int_open)

    def test_neg_a_claim_that_cannot_be_released_yet_is_given_back_later(self):
        """F2: the pending release waits on its own; the other INT is offered meanwhile."""
        self.sign(*WIRED)
        rows, view = self.two_ready()
        self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")
        with mock.patch.object(n6_cede.Claims, "release", side_effect=PermissionError):  # held by another handle
            for _ in range(3):
                self.c.int_release()
            self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-2")
        self.assertEqual(self.int_told(), [("release_failed", "INT-3", "PermissionError"),
                                           ("left_out", "INT-3", "already_claimed")])
        self.c.int_release()
        self.assertEqual(self.held(), [])
        self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")

    def test_neg_a_second_failed_release_is_told_again(self):
        """F1: "starting" after a release would be the last word: a restart would keep a claim nobody uses."""
        self.sign(*WIRED)
        rows, view = self.two_ready()
        for _ in range(2):
            self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")
            self.c.event("n6_int_claim", state="starting", lane="INT-3", main=self.c.main_head())
            with mock.patch.object(n6_cede.Claims, "release", side_effect=PermissionError):
                self.c.int_release()
            self.assertEqual(self.held(), ["INT-3"])
            self.assertEqual(self.int_told()[-1], ("release_failed", "INT-3", "PermissionError"))
            self.c.int_release()
            self.assertEqual(self.held(), [])

    def test_neg_a_release_whose_event_was_lost_is_told_later(self):
        """F1: the event log is locked while "released" is written: the release stays open until it is told."""
        self.sign(*WIRED)
        rows, view = self.two_ready()
        self.assertEqual(self.c.int_choice(rows[0], rows, view, {}, set())["id"], "INT-3")
        with mock.patch.object(self.c, "event", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.c.int_release()
        self.assertEqual((self.held(), self.int_told()), ([], []))
        self.c.int_release()
        self.assertEqual([x[:2] for x in self.int_told()], [("released", "INT-3")])
        self.assertEqual(self.c.int_pending, [])

    def test_neg_a_started_choice_keeps_its_claim_when_another_lane_starts_too(self):
        self.sign(*WIRED)
        self.int_and({"id": "B", "files": ["b.py"]})
        with mock.patch.object(n6_cede, "reopen", side_effect=n6_cede.reopen) as back:
            self.c.pass_once()
            self.t += 60
            self.c.pass_once()
        self.assertEqual(sorted(self.fake.bg_names()), ["B", "INT-3"])
        back.assert_not_called()


REPOS = []  # the folder with the two repositories every TempRemote test copies, made once


def repos():
    """src (its main and the bare remote.git's main are the start, the candidate is on another branch, as before
    the conveyor's fast-forward) and remote.git."""
    if not REPOS:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        unittest.addModuleCleanup(REPOS.clear)
        unittest.addModuleCleanup(tmp.cleanup)
        place = Path(tmp.name).resolve()
        run = sandbox_git(place)

        def git(cwd, *args):
            rc, out = run(cwd, *args)
            if rc != 0:
                raise AssertionError(f"git {args}: rc={rc} {out[-80:]}")
            return out.strip()
        src, remote = place / "src", place / "remote.git"
        (src / "jarvis").mkdir(parents=True)
        git(place, "init", "-q", "--bare", "-b", "main", str(remote))
        git(src, "init", "-q", "-b", "main")
        for name, text in (("memory.py", "x = 1\nSCHEMA_VERSION = 10\n"), ("core.py", "y = 1\n")):
            (src / "jarvis" / name).write_text(text, encoding="utf-8")
            git(src, "add", "-A")
            git(src, "commit", "-q", "-m", f"docs: {name}")
            if name == "memory.py":
                git(src, "push", "-q", str(remote), "main:refs/heads/main")
                git(src, "checkout", "-q", "-b", "integration")
        git(remote, "repack", "-adkq")
        REPOS.append((place, git(src, "rev-parse", "HEAD~1"), git(src, "rev-parse", "HEAD"),
                      int(git(src, "show", "-s", "--format=%ct", "HEAD"))))
    return REPOS[0]


class WrittenRowTests(Wire, tc.AutopilotBase):
    """N6SEQROW1: the row of an INT is written whole by the conveyor, on a real git repo with real commits; a row
    that says what it lacks is started by the conveyor itself, once, and N6 is not asked about it."""

    def setUp(self):
        super().setUp()
        tpl = self.root / "scripts" / "chain_templates"
        tpl.mkdir(parents=True)
        for f in (Path(conveyor.__file__).parent / "chain_templates").glob("*.md"):
            (tpl / f.name).write_bytes(f.read_bytes())
        self.base.mkdir(parents=True, exist_ok=True)
        self.place = Path(tempfile.mkdtemp(prefix="n6row-"))
        self.addCleanup(shutil.rmtree, self.place, True)
        self.real = sandbox_git(self.place)  # its empty config; the repo is the conveyor's own temp root
        self.run_git("init", "-q", "-b", "main")
        self.main0 = self.commit("base.txt", "base\n")
        self.origin(self.main0)
        self.wire_git()
        self.c.chain_pending = []

    def run_git(self, *args):
        rc, out = self.real(self.root, *args)
        self.assertEqual(rc, 0, f"git {args}: {out}")
        return out

    def commit(self, path, text):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
        self.run_git("add", "--", path)
        self.run_git("commit", "-q", "-m", path)
        return self.run_git("rev-parse", "HEAD")

    def origin(self, sha):
        self.run_git("update-ref", "refs/remotes/origin/main", sha)

    def wire_git(self):
        """Every local git call of the conveyor meets the real repo; a push or a fetch never does."""
        fake = self.git

        def cmd(args, *a, **kw):
            if args[0] != "git" or {"push", "fetch", "ls-remote"} & set(args) or any(
                    tuple(args[:len(k)]) == k for k in fake.fail):
                return fake(args, *a, **kw)
            return self.real(self.root, *args[1:])
        self.c.cmd = cmd

    def member(self, src, path, text, **kw):
        """A reviewed slice with one real commit on its own branch from main."""
        self.run_git("checkout", "-q", "-b", src, self.main0)
        sha = self.commit(path, text)
        self.run_git("checkout", "-q", "main")
        rep = self.root / "build" / "reports" / f"CLREV-{src}.md"  # the train waits for its last review
        rep.parent.mkdir(parents=True, exist_ok=True)
        rep.write_text("STATUS: PASS\n", encoding="utf-8")
        return {**tc.TestTrainHold.mem(src, 1, [path], self.t - 90, **kw), "key": f"{src}@{sha}", "sha": sha,
                "picks": [sha]}

    def boarded(self, *members):
        """The members ready, one pass of the train builder, its state saved: (state, the row it wrote)."""
        ap = {"since": self.t, "train_ready": list(members)}
        self.c.chain_train({}, ap, set())
        self.save(ap)
        return ap, ap["chain_slices"][-1]

    def save(self, ap):
        self.c.auto_file.write_text(json.dumps(ap), encoding="utf-8")

    def choice(self, lanes=None):
        rows, _g = self.c.load_backlog()
        rows = [r for r in rows if r["id"].startswith("INT")]
        return self.c.int_choice(rows[0], rows, {r["id"]: "ready" for r in rows}, lanes or {}, set())

    def dispatched(self, lane):
        return [e for e in self.ev("dispatch") if e.get("lane") == lane]

    def test_a_train_the_conveyor_wrote_is_started_by_n6(self):
        """The live INT-TRAIN889 of 29 December: ready, R31 signed, and refused 39 times for want of patch_ids."""
        self.sign(*WIRED)
        ap, row = self.boarded(self.member("A", "jarvis/a.py", "a\n"), self.member("B", "jarvis/b.py", "b\n"))
        self.assertEqual(len(row["picks"]), 2)
        self.assertNotIn("n6_missing", row)
        for _ in range(3):
            self.c.pass_once()
            self.t += 60
        self.assertEqual([(e["group"], e["who"]) for e in self.ev("n6_cede") if e["group"] == "R31"],
                         [("R31", "n6")])
        self.assertEqual(len(self.dispatched("INT-TRAIN1")), 1)
        self.assertEqual(self.fake.bg_names().count("INT-TRAIN1"), 1)

    held, int_told = WireTests.held, WireTests.int_told

    def restarted(self):
        WireTests.restart(self)
        self.wire_git()
        self.c.chain_pending = []

    def r31(self):
        return [(e["who"], e["reason"]) for e in self.ev("n6_cede") if e["group"] == "R31"]

    def empty_member(self, src):
        """A member whose commit has no diff, so git gives it no patch-id."""
        self.run_git("checkout", "-q", "-b", src, self.main0)
        self.run_git("commit", "-q", "--allow-empty", "-m", "nothing")
        sha = self.run_git("rev-parse", "HEAD")
        self.run_git("checkout", "-q", "main")
        return {**self.member(src + "x", f"jarvis/{src}.py", "x\n"), "src": src, "key": f"{src}@{sha}", "sha": sha,
                "picks": [sha]}

    def doubled_member(self, src):
        """A member that adds a file, takes it back and adds it again: two of its picks have one patch-id."""
        first = self.member(src, f"jarvis/{src}.py", "x\n")
        self.run_git("checkout", "-q", src)
        self.run_git("rm", "-q", "--", f"jarvis/{src}.py")
        self.run_git("commit", "-q", "-m", "back")
        picks = [first["sha"], self.run_git("rev-parse", "HEAD"), self.commit(f"jarvis/{src}.py", "x\n")]
        self.run_git("checkout", "-q", "main")
        return {**first, "key": f"{src}@{picks[-1]}", "sha": picks[-1], "picks": picks}

    def lacking(self):
        """R31 signed, and a train whose row says that it has no patch-ids."""
        self.sign(*WIRED)
        ap, row = self.boarded(self.doubled_member("A"))
        self.assertEqual((row["n6_missing"], "patch_ids" in row), (["patch_ids"], False))
        return ap, row

    def test_neg_a_row_with_a_missing_field_is_started_by_the_conveyor_once(self):
        self.lacking()
        for _ in range(3):
            self.c.pass_once()
            self.t += 60
        self.assertEqual(self.r31(), [("conveyor", "n6_missing: patch_ids")])
        self.assertEqual(len(self.dispatched("INT-TRAIN1")), 1)
        self.assertEqual(self.fake.bg_names().count("INT-TRAIN1"), 1)
        self.assertEqual(self.held(), ["INT-TRAIN1"])
        self.assertIsNone(self.choice())  # asked again although it runs: the claim answers
        self.restarted()  # the claim outlives the process
        self.assertIsNone(self.choice())
        self.assertEqual(self.r31()[1:], [("nobody", n6_cede.ALREADY)] * 2)

    def test_a_missing_field_row_that_did_not_start_is_free_and_starts_later(self):
        self.lacking()
        with mock.patch.object(self.c, "cap_full", side_effect=lambda *_a: True):
            self.c.pass_once()
        self.assertEqual(self.r31()[0], ("conveyor", "n6_missing: patch_ids"))  # it was claimed, then given back
        self.assertEqual((self.held(), self.c.int_open), ([], None))
        self.assertNotIn("INT-TRAIN1", self.fake.bg_names())
        for _ in range(2):
            self.t += 60
            self.c.pass_once()
        self.assertEqual(self.fake.bg_names().count("INT-TRAIN1"), 1)
        self.assertEqual(self.held(), ["INT-TRAIN1"])

    def test_an_older_doubt_does_not_keep_the_claim_of_a_start_that_never_was(self):
        self.lacking()
        self.c.start_doubt.add("INT-TRAIN1")
        self.assertEqual(self.choice()["id"], "INT-TRAIN1")
        self.assertEqual(self.held(), ["INT-TRAIN1"])
        self.c.int_release()  # the turn ended without a start
        self.assertEqual(self.held(), [])

    def test_a_claim_a_dead_process_left_before_the_start_is_freed_for_a_missing_field_row(self):
        self.lacking()
        self.assertEqual(self.choice()["id"], "INT-TRAIN1")
        self.assertEqual(self.held(), ["INT-TRAIN1"])
        self.restarted()  # it died between the claim and the start
        self.assertEqual(self.choice()["id"], "INT-TRAIN1")
        self.assertEqual(self.r31(), [("conveyor", "n6_missing: patch_ids")] * 2)

    def test_a_desk_that_cannot_be_read_leaves_the_start_with_the_conveyor_and_is_reported(self):
        """The fallback of cede(), as for every other row: no exception leaves the choice, nothing is claimed."""
        self.lacking()
        with mock.patch.object(n6_cede, "desk_at", side_effect=OSError("disk")):
            self.assertEqual(self.choice()["id"], "INT-TRAIN1")
        self.assertEqual((self.held(), self.r31()), ([], []))
        (ev,) = self.ev("error")
        self.assertIn("n6_cede R31: OSError: disk", json.dumps(ev))

    def test_an_old_row_without_patch_ids_is_started_by_the_conveyor(self):
        self.sign(*WIRED)
        ap, row = self.boarded(self.member("A", "jarvis/a.py", "a\n"))
        del row["patch_ids"]  # as every row before this change; the other fields stand
        self.assertNotIn("n6_missing", row)
        self.save(ap)
        for _ in range(3):
            self.c.pass_once()
            self.t += 60
        self.assertEqual(self.r31(), [("conveyor", "n6_missing: patch_ids")])
        self.assertEqual(len(self.dispatched("INT-TRAIN1")), 1)

    def test_neg_a_second_caller_between_the_check_and_the_start_gets_nothing(self):
        self.lacking()
        real, first = n6_cede.conveyor_first, []

        def raced(desk, key, *a):
            if not first:
                first.append(real(desk, (*key, "other") if isinstance(key, tuple) else f"{key}-other", *a).who)
            return real(desk, key, *a)
        with mock.patch.object(n6_cede, "conveyor_first", raced):
            self.assertIsNone(self.choice())
            self.assertEqual(first, ["conveyor"])
            self.assertIsNone(self.choice())  # known in memory now: not claimed, not told again
        self.assertEqual(self.r31(), [("conveyor", "n6_missing: patch_ids"), ("nobody", n6_cede.ALREADY)])
        self.assertEqual(self.int_told(), [("left_out", "INT-TRAIN1", n6_cede.ALREADY)])

    def test_neg_no_claim_no_start(self):
        self.lacking()
        with mock.patch.object(n6_cede.Claims, "claim", side_effect=OSError("disk")):
            self.assertIsNone(self.choice())
        self.assertEqual(self.r31(), [("nobody", "claim_OSError")])
        with mock.patch.object(self.c, "main_head", lambda: ""):
            self.assertIsNone(self.choice())
        self.assertEqual(self.r31()[1:], [("nobody", "main_unknown")])
        self.assertEqual(self.held(), [])
        self.assertEqual(self.choice()["id"], "INT-TRAIN1")  # nothing was taken: the next turn starts it

    def test_neg_an_event_store_that_raises_after_the_claim_starts_it_once(self):
        self.lacking()
        real = self.c.event

        def broken(kind, **kw):
            if kind == "n6_cede":
                raise OSError("disk")
            return real(kind, **kw)
        with mock.patch.object(self.c, "event", broken):
            self.assertEqual(self.choice()["id"], "INT-TRAIN1")
            self.assertEqual(self.held(), ["INT-TRAIN1"])
        self.restarted()
        self.assertIsNone(self.choice())

    def test_a_missing_field_changes_nothing_while_r31_is_not_signed(self):
        self.boarded(self.doubled_member("A"))
        with mock.patch.object(n6_cede, "conveyor_first", side_effect=AssertionError("asked")):
            self.assertEqual(self.choice()["id"], "INT-TRAIN1")
        self.assertEqual(self.held(), [])

    def test_the_row_says_what_it_lacks_in_any_form(self):
        ids = {"patch_ids": ["a" * 40]}
        for row, want in (({}, ["patch_ids"]), ({"patch_ids": []}, ["patch_ids"]), (ids, []),
                          ({**ids, "n6_missing": []}, []), ({**ids, "n6_missing": ["age_s", "key"]}, ["key", "age_s"]),
                          ({**ids, "n6_missing": "age_s"}, ["unreadable n6_missing"]),
                          ({**ids, "n6_missing": {"age_s": 1}}, ["unreadable n6_missing"]),
                          ({**ids, "n6_missing": ["evil\ntext", 7]}, ["unreadable n6_missing"])):
            with self.subTest(row=row):
                self.assertEqual(self.c.int_missing(row), want)

    def test_neg_a_whole_row_that_n6_refuses_stays_refused(self):
        self.sign(*WIRED)
        ap, row = self.boarded(self.member("A", "jarvis/a.py", "a\n"))
        good = json.loads(json.dumps(row))
        for name, change in (("unknown", {"key": "odd"}), ("two ids for one pick", {"patch_ids": ["a" * 40, "b" * 40]}),
                             ("needs_rebase", {"base": self.main0})):
            with self.subTest(name):
                row.clear()
                row.update({**good, **change})
                self.save(ap)
                if name == "needs_rebase":  # main went on; the row and its prompt still name the old one
                    prompt = self.c.slice_text
                    with mock.patch.object(self.c, "slice_text", lambda x, ln: (prompt(x, ln)[0], "c" * 40)):
                        self.assertIsNone(self.choice())
                else:
                    self.assertIsNone(self.choice())
                self.assertEqual(self.held(), [])
        self.assertNotIn("conveyor", [who for who, _r in self.r31()])

    def test_the_written_patch_ids_equal_the_shadow_ones(self):
        from scripts import n6_shadow_run
        _ap, row = self.boarded(self.member("A", "jarvis/a.py", "a\n"), self.member("B", "jarvis/b.py", "b\n"))
        self.assertEqual(row["patch_ids"], n6_shadow_run._patch_ids(self.root, row["picks"], 60.0, lambda: 0.0))
        by_hand = []
        for p in row["picks"]:
            diff = subprocess.run(["git", "-C", str(self.root), "diff-tree", "-p", p], capture_output=True, check=True)
            out = subprocess.run(["git", "patch-id", "--stable"], input=diff.stdout, capture_output=True, check=True)
            by_hand.append(out.stdout.decode().split()[0])
        self.assertEqual(row["patch_ids"], by_hand)
        self.assertEqual(len(set(by_hand)), 2)

    def test_the_shadow_judges_the_row_the_conveyor_wrote(self):
        from scripts import n6_shadow_run
        self.sign(*WIRED)
        (self.n6 / "SHADOW_ON").touch()  # in the test's own root
        _ap, row = self.boarded(self.member("A", "jarvis/a.py", "a\n"))
        self.c.pass_once()
        self.assertEqual(n6_shadow_run.intseq_inbox(self.root), 1)
        lines = (self.n6 / n6_shadow_run.PHASE4_INBOX).read_text(encoding="utf-8").splitlines()
        given = json.loads(lines[-1])["inputs"]["intseq"]
        self.assertEqual(given["candidates"][0]["patch_ids"], row["patch_ids"])
        self.assertNotIn("n6_missing", given["candidates"][0])
        self.assertIsNotNone(n6_shadow_run._intseq(given))

    def test_neg_the_writer_names_every_field_it_cannot_make(self):
        a = self.member("A", "jarvis/a.py", "same\n")["sha"]
        self.run_git("checkout", "-q", "-b", "twin", self.main0)
        (self.root / "jarvis").mkdir(exist_ok=True)
        (self.root / "jarvis" / "a.py").write_text("same\n", encoding="utf-8", newline="\n")
        self.run_git("add", "--", "jarvis/a.py")
        self.run_git("commit", "-q", "-m", "another message")
        twin = self.run_git("rev-parse", "HEAD")
        self.run_git("checkout", "-q", "main")
        self.assertNotEqual(a, twin)
        empty, at = self.empty_member("E")["sha"], [{"at": self.t - 5}]
        code, state = ["jarvis/a.py"], conveyor.STATE_DOC
        for name, picked, picks, files, want in (
                ("whole", at, [a], code, None),
                ("a pick without a diff", at, [a, empty], code, ["patch_ids"]),
                ("two picks, one patch-id", at, [a, twin], code, ["patch_ids"]),
                ("git knows no such commit", at, ["d" * 40], code, ["patch_ids"]),
                ("no pick", at, [], code, ["picks", "patch_ids"]),
                ("picks that are no list", at, None, code, ["picks", "patch_ids"]),
                ("no time", [{}], [a], code, ["age_s"]),
                ("a time that is no number", [*at, {"at": "12:00"}], [a], code, ["age_s"]),
                ("a time that is true", [{"at": True}], [a], code, ["age_s"]),
                ("a time to come", [{"at": self.t + 60}], [a], code, ["age_s"]),
                ("the state doc alone", at, [a], [state], ["key", "protected"]),
                ("the state doc and a key-1 file", at, [a], [state, "scripts/conveyor.py"], None)):
            with self.subTest(name):
                row = self.c.train_judge_fields(picked, picks, files)
                self.assertEqual(row.get("n6_missing"), want)
                self.assertEqual({"key", "protected", "patch_ids", "age_s"} - set(row), set(want or []) - {"picks"})

    def test_neg_a_git_that_raises_leaves_the_ids_missing(self):
        from scripts import n6_shadow_run
        for fault in (mock.Mock(side_effect=OSError("git")), mock.Mock(return_value=None),
                      mock.Mock(return_value=[])):
            with self.subTest(fault=fault), mock.patch.object(n6_shadow_run, "_patch_ids", fault):
                self.assertIsNone(self.c.row_patch_ids([self.main0]) or None)
                _r = self.c.train_judge_fields([{"at": self.t}], [self.main0], ["jarvis/a.py"])
                self.assertEqual((_r["n6_missing"], "patch_ids" in _r), (["patch_ids"], False))

    def test_neg_a_root_without_a_repository_starts_no_git(self):
        from scripts import n6_shadow_run
        pick = self.commit("one.txt", "1\n")
        self.assertEqual(len(self.c.row_patch_ids([pick])), 1)
        (self.root / ".git").rename(self.root / "gone")
        with mock.patch.object(n6_shadow_run, "_patch_ids", return_value=["d" * 40]) as ids:
            self.assertIsNone(self.c.row_patch_ids([pick]))
            self.assertEqual(ids.call_count, 0)
            (self.root / ".git").write_text("gitdir: gone\n", encoding="utf-8")  # a worktree has a file
            self.assertEqual(self.c.row_patch_ids([pick]), ["d" * 40])

    def trains(self, ap):
        return [r["id"] for r in ap["chain_slices"]
                if isinstance(r, dict) and r["id"].startswith("INT-TRAIN")]

    def main_moves(self):
        self.moves = getattr(self, "moves", 0) + 1
        self.origin(self.commit(f"main{self.moves}.txt", "2\n"))

    def test_neg_a_superseded_train_leaves_no_second_ready_row(self):
        self.sign(*WIRED)
        ap, _row = self.boarded(self.member("A", "jarvis/a.py", "a\n"))
        ap["chain_slices"].insert(0, {"id": "OTHER", "depends_on": []})
        ap["chain_slices"].insert(0, "odd")  # one row that is no row stops no drop
        self.main_moves()
        for _ in range(3):
            self.c.chain_train({}, ap, set())
            self.assertLessEqual(len(self.trains(ap)), 1)  # in no state that is written are there two
            self.t += 60
        self.assertEqual(self.trains(ap), ["INT-TRAIN2"])
        self.assertEqual(ap["chain_slices"].pop(0), "odd")
        self.assertIn("OTHER", [r["id"] for r in ap["chain_slices"]])
        self.assertIn("TRAIN-INVALID", json.dumps([str(x) for x in self.c.chain_pending]))
        self.save(ap)
        self.c.pass_once()
        self.assertEqual(self.dispatched("INT-TRAIN1"), [])

    def test_neg_a_train_that_started_or_may_have_keeps_its_row(self):
        for name, lanes, doubt in (("started", {"INT-TRAIN1": {"name": "INT-TRAIN1", "started_at": self.t}}, False),
                                   ("in doubt", {}, True)):
            with self.subTest(name):
                self.c.start_doubt.clear()
                self.origin(self.main0)
                src = "S" + str(len(name))
                ap, row = self.boarded(self.member(src, f"jarvis/{src}.py", "a\n"))
                tid = row["id"]
                if doubt:
                    self.c.start_doubt.add(tid)
                lanes = {tid: {**ln, "name": tid} for ln in lanes.values()}
                self.main_moves()
                self.c.chain_train(lanes, ap, set())
                self.assertIn(tid, self.trains(ap))

    def test_neg_rows_that_are_no_list_stop_no_drop(self):
        ap, _row = self.boarded(self.member("A", "jarvis/a.py", "a\n"))
        ap["chain_slices"] = {"odd": 1}
        self.main_moves()
        self.c.chain_train({}, ap, set())
        self.assertIsNone(ap["train_open"])
        self.assertEqual(ap["chain_slices"], {"odd": 1})


class TempRemote:
    """Mixed in next to Wire: N6's own push goes to a real bare repository in TEMP and to nothing else.
    The conveyor's push stays an argv of the fake git (``self.git``)."""

    patches = ()

    def fresh(self):
        """The same start once more in one test: a fresh root and a fresh remote."""
        for p in reversed(self.patches):
            p.stop()
        self.tearDown()
        self.setUp()
        self.temp_remote()

    def temp_remote(self):
        for p in reversed(self.patches):
            p.stop()
        made, self.start, self.sha, at = repos()
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.place = Path(tmp.name).resolve()
        for name in ("src", "remote.git"):
            shutil.copytree(made / name, self.place / name)
        (self.place / "tmp").mkdir()
        self.remote, self.run_git = self.place / "remote.git", sandbox_git(self.place)
        self.rec, self.clones, self.on_clone = ap.Rec(ap.temp_git(self.place)), [], None
        self.switches = []  # what the hook handed to its runner, one entry for each runner it asked for
        self.origin_url = (0, n6_act_push.PINNED_REMOTE + "\n")  # what the checkout's config says; never called
        self.t = float(at + 3600)
        self.git.main, self.git.origin = self.sha, self.start
        self.git.memory = {self.start: tc.SCHEMA, self.sha: tc.SCHEMA}
        self.git.runs[0]["headSha"] = self.sha
        pw.answer_facts(self.git, at)
        self.c.cmd = self.cmd
        (self.base / "lanes.json").write_text(json.dumps({pw.TRAIN: {
            "id": "", "name": pw.TRAIN, "status": "GREEN", "finished": True,
            "ci": {"sha": self.sha, "branch": "ci/p2b", "state": "success"}}}), encoding="utf-8")
        pw.manifest(self.root, "AUTHOR1", start=self.start)
        self.patches = (
                  mock.patch.object(tempfile, "tempdir", str(self.place / "tmp")),
                  mock.patch.object(n6_cede, "PUSH_REMOTE", self.remote),
                  mock.patch.object(n6_cede, "PUSH_RUNNER", self.runner),
                  mock.patch.object(n6_act_push, "_OURS", set()))
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def runner(self, _root, *, remote_calls):
        self.switches.append(remote_calls)
        return self.rec

    def cmd(self, args, timeout=120):
        if args[:2] == ["git", "clone"]:
            self.clones.append(args)
            if self.on_clone:
                self.on_clone()
            return self.run_git(self.place, *[str(self.place / "src") if a == str(self.root) else a for a in args[1:]])
        if args == ["git", "config", "--get", "remote.origin.url"]:
            return self.origin_url
        if args[:2] == ["git", "-C"]:  # the clone's own config
            return self.run_git(Path(args[2]), *args[3:])
        if args[:2] == ["git", "fetch"] and self.rec.pushes():
            self.git.origin = self.remote_main()
        return self.git(args, timeout)

    def remote_main(self):
        rc, out = self.run_git(self.remote, "rev-parse", "refs/heads/main")
        self.assertEqual(rc, 0)
        return out.strip()

    def approve(self, sha=None, ci="ci/p2b", lane="INT1"):
        return conveyor.write_key1(self.root / "build" / "approvals", sha or self.sha, ci, lane, "conveyor",
                                   ("ci",), now=self.t - 60)

    def assert_n6_pushed_once(self, name):
        self.assertEqual(self.remote_main(), self.sha)
        self.assertEqual(len(self.rec.pushes()), 1)
        self.assertIs(self.switches[0], True)
        self.assertEqual(self.git.pushes(), [])
        (ev,) = self.ev("push")
        self.assertEqual((ev["sha"], ev["approval"]), (self.sha, name))
        self.assertTrue((self.root / "build" / "approvals" / "done" / name).is_file())

    def assert_conveyor_pushed_once(self):
        self.assertEqual(self.git.pushes(), [tc.push_argv(self.sha, self.start)])
        self.assertEqual((self.rec.calls, self.clones, self.switches), ([], [], []))
        self.assertEqual(self.remote_main(), self.start)
        self.assertEqual(len(self.ev("push")), 1)

    def assert_nobody_pushed(self):
        self.assertEqual((self.rec.pushes(), self.git.pushes()), ([], []))
        self.assertEqual(self.remote_main(), self.start)

    def wrong_keys(self):
        """Every way in which a key is missing or is for something else."""
        def no_key1():
            pass

        def red_ci():
            self.git.runs[0]["conclusion"] = "failure"
            self.approve()

        def other_sha():
            self.approve(sha=self.start)

        def renamed_sha():  # the name is right, the key inside is for the other commit
            other = self.approve(sha=self.start)
            other.rename(other.with_name(other.name.replace(self.start, self.sha)))

        def other_branch():
            self.approve(ci="ci/p3c")

        def other_train():
            pw.manifest(self.root, "AUTHOR1", start="9" * 40)
            self.approve()

        def lane_text():
            self.approve().write_text("integration report read, ok\n", encoding="utf-8")
        return no_key1, red_ci, other_sha, renamed_sha, other_branch, other_train, lane_text

    def refused_with_r19r20_ceded(self):
        """Guard c: six signed groups open nothing that a missing or foreign key keeps shut."""
        for case in self.wrong_keys():
            with self.subTest(case.__name__):
                self.fresh()
                self.sign(*tk.GROUPS)
                case()
                for _ in range(3):
                    self.c.pass_once()
                    self.t += 3600
                self.assert_nobody_pushed()
                self.assertEqual(self.ev("push"), [])
                if case.__name__ != "no_key1":  # and it is said
                    self.assertTrue(self.ev("push_blocked") + self.ev("push_refused"))


class RealPushTests(TempRemote, Wire, tc.Base):
    """N6CEDEPUSH2: who pushes the two-key commit, with a real push into a temp remote on N6's side."""

    def setUp(self):
        super().setUp()
        self.temp_remote()

    def test_r19r20_ceded_pushes_once_to_temp_remote(self):
        self.sign(*tk.GROUPS)
        name = self.approve().name
        self.c.pass_once()
        self.assert_n6_pushed_once(name)
        for _ in range(3):  # and never again
            self.t += 3600
            self.c.pass_once()
        self.assert_n6_pushed_once(name)
        self.assertEqual(list((self.place / "tmp").iterdir()), [])  # the clone is gone

    def again(self, *groups):
        self.fresh()
        self.sign(*groups)
        return self.approve().name

    def passes(self, n=3):
        for _ in range(n):
            self.c.pass_once()
            self.t += 3600

    def reasons(self):
        return [e["reason"] for e in self.ev("push_blocked")]

    def claim(self):
        return self.n6 / "cede" / "push" / f"{self.sha}.claim"

    def test_neg_r19r20_no_record_conveyor_pushes(self):
        for groups in ((), WIRED, ("R19R20",)):
            with self.subTest(groups=groups):
                self.again(*groups)
                self.passes()
                self.assert_conveyor_pushed_once()
                self.assertEqual([w for g, w in self.turns() if g == "R19R20" and w != "conveyor"], [])

    def test_neg_r19r20_missing_earlier_group_conveyor_pushes(self):
        for missing in WIRED:
            with self.subTest(missing=missing):
                self.again(*(g for g in tk.GROUPS if g != missing))
                self.passes()
                self.assert_conveyor_pushed_once()

    def test_neg_a_damaged_record_leaves_the_push_to_the_conveyor(self):
        def good(rec):
            return json.dumps(rec).encode()
        for name, change in (
                ("empty", lambda _r: b""), ("cut", lambda r: good(r)[:-9]), ("not utf-8", lambda r: b"\xff" + good(r)),
                ("too big", lambda r: good(r) + b" " * 2_000_000), ("list", lambda r: good([r])),
                ("foreign group", lambda r: good(r | {"group": "R10"})),
                ("foreign gate", lambda r: good(r | {"gate_sha256": "0" * 64})),
                ("foreign signer", lambda r: good(r | {"approved_by": "INT1"})),
                ("revoked", lambda r: good(r | {"revoked": True})), ("gone", None)):
            with self.subTest(name):
                self.again(*tk.GROUPS)
                path = self.n6 / "takeover" / "R19R20.json"
                if change is None:
                    path.unlink()
                else:
                    path.write_bytes(change(json.loads(path.read_bytes())))
                self.passes()
                self.assert_conveyor_pushed_once()

    def test_neg_r19r20_ceded_still_two_key(self):
        self.refused_with_r19r20_ceded()

    def test_neg_ci_red_after_the_conveyors_look_is_refused_by_n6(self):
        """N6 asks for the CI state itself: the conveyor's answer from before the clone does not count."""
        self.sign(*tk.GROUPS)
        self.approve()
        self.on_clone = lambda: self.git.runs[0].update(conclusion="failure")
        self.c.pass_once()
        self.assertEqual(len(self.clones), 1)
        self.assert_nobody_pushed()
        (why,) = self.reasons()
        self.assertTrue(why.startswith("N6: refused: "), why)

    def new_process(self):
        n6_act_push._OURS.clear()
        self.addCleanup(setattr, n6_cede, "_OWNER", n6_cede._OWNER)
        n6_cede._OWNER = "f" * 32

    def test_neg_unknown_outcome_is_not_repeated(self):
        def lost(after):
            """The push raises before or after it reached the remote: the caller cannot tell."""
            real = self.rec.git

            def git(cwd, *args):
                if args[0] != "push":
                    return real(cwd, *args)
                if after:
                    real(cwd, *args)
                raise TimeoutError("push")
            self.rec.git = git
        for after in (False, True):
            for then in ("same process", "both"):  # both: a new process, and the takeover record is gone
                with self.subTest(after=after, then=then):
                    self.again(*tk.GROUPS)
                    lost(after)
                    self.c.pass_once()
                    self.assertEqual(len(self.rec.pushes()), 1)
                    self.assertTrue(self.claim().is_file())
                    kept = [json.loads(p.read_bytes()) for p in (self.n6 / "cede").glob("*.json")]
                    self.assertEqual([r["who"] for r in kept if r["group"] == "R19R20"], ["n6"])  # unknown: not released
                    if not after:
                        self.assertEqual(self.reasons(), ["N6: unknown: push outcome unknown: TimeoutError"])
                    if then == "both":
                        self.new_process()
                        (self.n6 / "takeover" / "R19R20.json").unlink()
                    self.t += 3600
                    self.passes()
                    self.assertEqual((len(self.rec.pushes()), self.git.pushes()), (1, []))
                    self.assertEqual(self.remote_main(), self.sha if after else self.start)
                    self.assertEqual(len(self.ev("push")), 1 if after else 0)  # what origin/main shows is recorded
                    if not after:  # and every later look says so again
                        self.assertGreater(len(self.reasons()), 1)
                        self.assertTrue(self.claim().is_file())

    def test_neg_a_store_that_raises_after_the_push_does_not_repeat_it(self):
        for method in ("settle", "settled"):
            with self.subTest(method):
                self.again(*tk.GROUPS)
                with mock.patch.object(n6_cede._PushClaims, method, side_effect=OSError("disk")):
                    self.passes()
                self.passes()
                self.assertEqual((len(self.rec.pushes()), self.git.pushes()), (1, []))
                self.assertEqual(self.remote_main(), self.sha)
                self.assertEqual(len(self.ev("push")), 1)

    def test_neg_an_act_that_raises_keeps_the_push_unknown(self):
        self.sign(*tk.GROUPS)
        self.approve()
        with mock.patch.object(n6_act_push, "act", side_effect=RuntimeError("bug")) as act:
            self.c.pass_once()
        act.assert_called_once()
        self.assertEqual(self.reasons(), ["N6: no result, it may be pushed (see the n6_cede row)"])
        self.assert_nobody_pushed()

    def test_neg_never_both_push(self):
        def second_caller():
            """Another process claims this sha between the conveyor's check and N6's act."""
            with mock.patch.object(n6_cede, "_OWNER", "e" * 32):
                self.assertTrue(n6_cede._PushClaims(self.claim().parent).claim(self.sha, str(self.remote)))
        with self.subTest("a second caller between check and act"):
            self.again(*tk.GROUPS)
            self.on_clone = second_caller
            self.c.pass_once()
            self.on_clone = None
            self.t += 3600
            self.passes()
            self.assert_nobody_pushed()
            self.assertIn("claim", self.reasons()[0])
        with self.subTest("the claim of N6 outlives its record"):
            self.again()
            self.claim().parent.mkdir(parents=True)
            second_caller()
            self.passes()
            self.assert_nobody_pushed()
            self.assertIn("N6 holds a claim on this push", self.reasons()[0])
        with self.subTest("a claim that cannot be looked at"):
            self.again()
            real = os.lstat

            def lstat(path, **kw):
                if str(path).endswith(".claim"):
                    raise PermissionError("held")
                return real(path, **kw)
            with mock.patch.object(os, "lstat", lstat):
                self.passes()
            self.assert_nobody_pushed()
            self.assertIn("N6's push claim cannot be read: PermissionError", self.reasons()[0])
        with self.subTest("the conveyor's own push has no known outcome, then the group is signed"):
            self.again(*WIRED)
            self.git.raise_on = ("git", "push")
            self.c.pass_once()
            self.git.raise_on = None
            self.assertEqual(len(self.git.pushes()), 1)
            self.sign(*tk.GROUPS)
            self.t += 3600
            self.passes()
            self.assertEqual((len(self.git.pushes()), self.rec.pushes(), self.clones), (1, [], []))
            self.assertIn("the conveyor sent this commit itself, outcome unknown", self.reasons()[-1])

    def test_neg_a_failed_clone_sends_nothing_and_says_so(self):
        self.sign(*tk.GROUPS)
        self.approve()
        real = self.run_git
        with mock.patch.object(self, "run_git", lambda cwd, *a: (128, "fatal: no") if a[0] == "clone" else real(cwd, *a)):
            self.c.pass_once()
        self.assert_nobody_pushed()
        self.assertEqual(self.rec.calls, [])
        self.assertEqual(self.reasons(), ["N6: nothing sent: RuntimeError: git clone rc=128: fatal: no"])
        self.again(*tk.GROUPS)
        self.origin_url = (1, "")  # a checkout without an origin
        self.c.pass_once()
        self.assert_nobody_pushed()
        self.assertEqual(self.reasons(), ["N6: nothing sent: RuntimeError: git clone rc=1: "])

    def test_neg_nobody_is_said_in_the_push_row(self):
        self.sign(*tk.GROUPS)
        self.approve()
        with mock.patch.object(n6_cede, "decide", return_value=n6_cede.Turn("nobody", "no_receipt")):
            self.c.pass_once()
        self.assert_nobody_pushed()
        self.assertEqual(self.reasons(), ["N6: nobody may push now (see the n6_cede row)"])

    def live(self):
        """The runner that ships and the pinned address, with a starter that starts nothing: -> (runner spy, argvs)."""
        starts = []

        def start(argv, _env, _cwd):
            starts.append(argv)
            if any("github" in part for part in argv):
                raise n6_act_push.CheckRefused("spawn_failed")
            return self.start_local(argv, _env, _cwd)

        real = n6_act_push.resolve_trusted_executable
        spy = mock.Mock(side_effect=lambda _root, **kw: n6_act_push.pinned_git(self.place, **kw))
        for p in (mock.patch.object(n6_act_push, "_spawn_owned", start),
                  mock.patch.object(n6_act_push, "resolve_trusted_executable", lambda name, **how: (
                      mock.Mock(path=n6_act_push._GH) if name == "gh" else real(name, **how))),
                  mock.patch.object(n6_cede, "PUSH_REMOTE", n6_act_push.PINNED_REMOTE),
                  mock.patch.object(n6_cede, "PUSH_RUNNER", spy)):
            p.start()
            self.patches += (p,)  # `fresh` stops them
            self.addCleanup(p.stop)
        return spy, starts

    start_local = staticmethod(n6_act_push._spawn_owned)

    def test_neg_the_live_runner_is_still_shut(self):
        """With the runner that ships: fewer than five valid records never reach it, and with a wrong key it starts
        nothing. (N6CEDEPUSH2 held here that it is shut with all the records too.)"""
        self.assertIs(LIVE_RUNNER, n6_act_push.pinned_git)
        self.assertEqual(LIVE_REMOTE, n6_act_push.PINNED_REMOTE)
        for groups in ((), WIRED, ("R19R20",), *(tuple(g for g in tk.GROUPS if g != gone) for gone in WIRED)):
            with self.subTest(groups=groups):
                self.again(*groups)
                spy, starts = self.live()
                self.passes()
                spy.assert_not_called()
                self.assertEqual(starts, [])
                self.assert_conveyor_pushed_once()
        for case in self.wrong_keys():
            with self.subTest(case.__name__):
                self.fresh()
                self.sign(*tk.GROUPS)
                case()
                _spy, starts = self.live()
                self.passes()
                self.assertEqual(starts, [])
                self.assert_nobody_pushed()

    def test_neg_the_live_runner_calls_only_the_pinned_remote(self):
        """Six records and both keys: the first call out is the fetch from the pinned address; nobody else sends."""
        self.again(*tk.GROUPS)
        spy, starts = self.live()
        self.c.pass_once()
        self.assertEqual([call.kwargs for call in spy.call_args_list], [{"remote_calls": True}])
        self.assertEqual([argv[-4:] for argv in starts if any("github" in part for part in argv)],
                         [["fetch", "--no-tags", n6_act_push.PINNED_REMOTE, "refs/heads/main"]])
        self.assert_nobody_pushed()
        self.again(*tk.GROUPS)
        self.origin_url = (0, "https://example.invalid/x.git\n")
        _spy, starts = self.live()
        self.passes()
        self.assertEqual([argv for argv in starts if any("github" in part or "example" in part for part in argv)], [])
        self.assert_nobody_pushed()
        self.assertEqual(set(self.reasons()), {"N6: refused: origin fetch URL is not exactly the pinned remote"})

    def test_neg_the_switch_needs_six_records_and_both_keys(self):
        """The hook hands in the switch only when all of it is valid in the same call."""
        self.again(*tk.GROUPS)
        seen, wire = [], n6_cede.WIRED["R19R20"]

        def hook(desk, **kw):
            seen.append((desk, kw))
            return wire(desk, **kw)
        with mock.patch.dict(n6_cede.WIRED, {"R19R20": hook}):
            self.c.pass_once()
        self.assertEqual(self.switches, [True])
        ((desk, given),) = seen
        real, facts = n6_cede.ceded, given["facts"]
        header = given["approval"]

        def switch(**other):
            """The hook alone, with one thing changed; the push after it is not part of this."""
            self.switches.clear()
            with mock.patch.object(n6_cede, "_push", return_value=None):
                wire(desk, **{**given, **other})
            (got,) = self.switches
            return got
        self.assertIs(switch(), True)
        for off in tk.GROUPS:
            for answer in (n6_cede.Ceded(False, "takeover_revoked"), n6_cede.Ceded(1, "ceded")):
                with self.subTest(off=off, answer=answer), mock.patch.object(
                        n6_cede, "ceded", lambda g, d, off=off, answer=answer: answer if g == off else real(g, d)):
                    self.assertIs(switch(), False)
        other = "9" * 40
        foreign = header.replace(self.sha.encode() if isinstance(header, bytes) else self.sha,
                                 other.encode() if isinstance(header, bytes) else other)
        self.assertNotEqual(foreign, header)
        name = given["approval_name"].replace(self.sha, other)
        for told, change in (("no key 1", {"approval": None}), ("empty key 1", {"approval": type(header)()}),
                             ("lane text", {"approval": type(header)() + header[:9]}),
                             ("foreign key 1", {"approval": foreign}), ("foreign name", {"approval_name": name}),
                             ("whole key for another commit", {"approval": foreign, "approval_name": name}),
                             ("another candidate", {"candidate": other}), ("no facts", {"facts": None}),
                             ("paused", {"facts": {**facts, "pause": True}}),
                             ("breaker", {"facts": {**facts, "breaker": True}}),
                             ("stacked CI", {"facts": {**facts, "ci_scope": "stacked"}}),
                             ("another branch", {"facts": {**facts, "ci_branch": "ci/p3c"}})):
            with self.subTest(told):
                self.assertIs(switch(**change), False)


class WirePushTests(TempRemote, Wire, tc.AutopilotBase):

    def test_neg_main_push_still_two_key(self):
        """Every group signed, R19R20 too: no key 1 = no push, a lane-shaped key 1 is refused; so is a red
        CI, a key for another sha and a key for another train."""
        self.sign(*tk.GROUPS)
        self.c.pass_once()
        self.assertEqual(self.git.pushes(), [])
        d = self.root / "build" / "approvals"
        d.mkdir(parents=True, exist_ok=True)
        name = f"push-{tc.MAIN}-p2b"
        (d / name).write_text("integration report read, ok\n", encoding="utf-8")
        self.c.pass_once()
        self.assertEqual(self.git.pushes(), [])
        self.assertTrue((d / "done" / f"{name}.refused").is_file())
        (ev,) = self.ev("push_refused")
        self.assertIn("not a KEY1 v1 header", ev["reason"])
        self.assertIn("R19R20", n6_cede.WIRED)
        self.refused_with_r19r20_ceded()

    def test_ceded_groups_leave_the_keyed_push_to_the_conveyor(self):
        """Five signed groups: the conveyor pushes. Six: N6 pushes once and the conveyor does not."""
        self.sign(*WIRED)
        self.int_lane()
        self.finish("INT9", "GREEN", tc.GREEN)
        self.assertEqual(self.approvals(), [f"done/push-{tc.MAIN}-p2b"])
        self.assertEqual(self.git.pushes(), [tc.push_argv(tc.MAIN)])
        self.fresh()
        self.sign(*tk.GROUPS)
        name = self.approve().name
        for _ in range(3):
            self.c.pass_once()
            self.t += 3600
        self.assert_n6_pushed_once(name)

    def real_red_ci(self, log=(0, f"ERROR: test_one ({TID})\n")):
        """R17R18 end to end: INT1 pushes its ci branch, GitHub says failure, the pass reads that itself."""
        self.git = self.c.cmd = tc.StackGit([tc.ORIGIN, tc.SHA_A, tc.SHA_B])
        self.git.diff = "jarvis/core.py\nscripts/conveyor.py\n"
        self.git.fail[("gh", "run", "view")] = log
        self.drop("INT1.md", tc.INT_HDR.format("INT1") + "INTEGRATE\n")
        self.c.pass_once()
        self.git.main = tc.SHA_A
        self.t += 60
        self.finish("INT1", "CI_PENDING", f"NEW MAIN SHA: {tc.SHA_A}\nCI: pushed ci/int1, run in progress\n")
        self.git.ci(tc.SHA_A, "failure")
        for _ in range(3):  # later passes see the same red run again
            self.c.pass_once()
            self.t += 60
        self.assertEqual(self.lanes()["INT1"]["status"], "BLOCKED")
        return [c for c in self.git.calls if c[:3] == ["gh", "run", "view"]]

    def test_a_real_red_ci_gets_its_fix_lane_from_n6_once(self):
        """The ids come from the failed log: nothing on the way to this hook has put them in the lane."""
        self.sign("R17R18")
        self.assertEqual(self.real_red_ci(), [["gh", "run", "view", "10", "--log-failed"]])
        self.assertEqual(self.turns(), [("R17R18", "n6")])
        (ev,) = self.ev("auto_fix")
        self.assertEqual((ev["lane"], ev["fix"], ev["rerun"]), ("INT1", "INT1-AFX", "INT1-R"))
        self.assertEqual(self.fake.bg_names().count("INT1-AFX"), 1)

    def test_neg_a_real_red_ci_without_a_record_reads_no_log(self):
        self.assertEqual(self.real_red_ci(), [])
        self.assertEqual((self.turns(), len(self.ev("auto_fix"))), ([], 1))
        self.assertEqual(self.fake.bg_names().count("INT1-AFX"), 1)
        self.assertFalse((self.base / "ci" / "INT1-a1.txt").exists())
        self.assertNotIn("failed_tests", self.ev("ci_result")[-1])

    def test_neg_no_record_red_ci_is_unchanged(self):
        self.real_red_ci()
        self.same_as_base("red")

    def test_neg_a_real_red_ci_with_an_unreadable_log_is_refused_visibly(self):
        self.sign("R17R18")
        self.assertEqual(len(self.real_red_ci(log=(1, "HTTP 502"))), 1)
        (ev,) = self.ev("n6_cede")
        self.assertEqual((ev["group"], ev["who"]), ("R17R18", "n6"))
        self.assertIn("no_failing_ids", ev["reason"])
        self.assertEqual(self.ev("auto_fix"), [])
        self.assertNotIn("INT1-AFX", self.fake.bg_names())
        self.assertIn("N6 has this group and queued no fix", self.lanes()["INT1"]["auto_fix"])

    def test_a_real_red_ci_without_test_ids_gets_the_conveyors_fix_once(self):
        """The gap N6GATEDRY5 found, end to end: a lint failure, three passes, one fix lane."""
        self.sign("R17R18")
        self.assertEqual(len(self.real_red_ci(log=(0, "ruff failed: E501 line too long\n"))), 1)
        self.assertEqual(self.turns(), [("R17R18", "n6"), ("R17R18", "conveyor")])
        (ev,) = self.ev("auto_fix")
        self.assertEqual((ev["lane"], ev["fix"]), ("INT1", "INT1-AFX"))
        self.assertEqual(self.fake.bg_names().count("INT1-AFX"), 1)


class WireCleanTests(Wire, tc.Base):
    """R21 on a real repository and worktree under the temp root."""

    fake_ledger, finished, cli = tc.TestCleanup.fake_ledger, tc.TestCleanup.finished, tc.TestCleanup.cli
    g, run_git, run_cleanup = tc.TestPreserved.g, tc.TestPreserved.run_git, tc.TestPreserved.run_cleanup

    def setUp(self):
        super().setUp()
        self.ledger_runs, self.ledger_error, self.ledger_skip = 0, None, set()
        self.c.usage_ledger = self.fake_ledger
        self.ledger = self.root / "build" / "ledger" / "usage.json"
        self.c.stop_finished = lambda *a: None
        self.git_fail, self.git_fail_on = None, ["git"]
        self.c.cmd = self.run_git
        self.g("init", "-q", "-b", "main")
        (self.root / "f.txt").write_text("base\n")
        self.g("add", "f.txt")
        self.g("commit", "-q", "-m", "base")
        self.wt = self.root / ".claude" / "worktrees" / "A"
        self.g("worktree", "add", "-q", "-b", "lane-a", str(self.wt))

    def clean_up(self):
        with mock.patch.object(self.c, "remove_worktree", wraps=self.c.remove_worktree) as removed:
            self.run_cleanup()
            for _ in range(3):
                self.t += conveyor.CLEANUP_RETRY_S + 1
                self.c.pass_once()
        return removed.call_count

    def test_neg_no_record_cleanup_is_unchanged(self):
        self.assertEqual(self.clean_up(), 1)
        self.same_as_base("clean")

    def work(self, *files):
        """One commit on lane-a per file; main then goes on by itself, so the tip is no ancestor of it."""
        shas = []
        for f in files:
            (self.wt / f).write_text(f"{f} of the lane\n")
            self.g("add", f, cwd=self.wt)
            self.g("commit", "-q", "-m", f"add {f}", cwd=self.wt)
            shas.append(self.g("rev-parse", "HEAD", cwd=self.wt))
        self.on_main("other.txt", "other work\n", "other work")
        return shas

    def on_main(self, name, text, message):
        (self.root / name).write_text(text)
        self.g("add", name)
        self.g("commit", "-q", "-m", message)

    def merged(self):
        """cleanup_facts of lane A as they are read, and as N6 gets them."""
        read = self.c.cleanup_facts({"cleanup": {"branch": "lane-a"}, "worktree": str(self.wt)})
        return read, self.c.merged_facts(read)

    def stays(self):
        """The conveyor's own gate marks the lane; with that mark and gate gone N6 is asked, and it refuses too."""
        self.sign(*WIRED)
        self.assertEqual(self.clean_up(), 0)
        self.assertIn("preserved", self.lanes()["A"])
        lanes = self.lanes()
        del lanes["A"]["preserved"]  # as the orchestrator does by hand
        (self.base / "lanes.json").write_text(json.dumps(lanes))
        with mock.patch.object(self.c, "unintegrated", return_value=None), \
                mock.patch.object(self.c, "remove_worktree", wraps=self.c.remove_worktree) as removed:
            for _ in range(2):
                self.t += conveyor.CLEANUP_RETRY_S + 1
                self.c.pass_once()
        self.assertEqual(removed.call_count, 0)
        self.assertIn("no evidence: merged", self.lanes()["A"]["cleanup"]["reason"])
        self.assertTrue(self.wt.is_dir())
        self.assertIn("lane-a", self.g("branch", "--list", "lane-a"))
        self.assertEqual(self.ev("error"), [])

    def test_a_picked_lane_is_removed_once_by_n6(self):
        shas = self.work("g.txt", "h.txt")
        self.g("cherry-pick", *shas)
        read, got = self.merged()
        picks = dict(zip(shas, self.g("rev-list", "--reverse", "-2", "main").split()))
        self.assertEqual((read["ancestry"], read["evidence"]["merged"], read["main_shas"]), (1, False, []))
        self.assertEqual((got["evidence"]["merged"], got["evidence"]["picks"], got["commits"], got["main_shas"]),
                         (True, picks, shas, list(picks.values())))
        self.sign(*WIRED)
        self.assertEqual(self.clean_up(), 1)
        self.assertFalse(self.wt.exists())
        self.assertEqual(self.g("branch", "--list", "lane-a"), "")
        self.assertEqual([t for t in self.turns() if t[0] == "R21"][-1], ("R21", "n6"))
        self.assertEqual((len(self.ev("worktree_removed")), self.ev("error")), (1, []))

    def test_a_lane_whose_lines_main_edited_since_is_removed_by_n6(self):
        """off_main says no, merged_equivalent proves it on origin/main: the second half of the same proof."""
        self.g("cherry-pick", *self.work("g.txt"))
        self.on_main("g.txt", "g.txt of the lane\nand a later line\n", "later")
        self.assertIsNotNone(self.c.off_main("lane-a"))
        self.g("update-ref", "refs/remotes/origin/main", "main")
        self.sign(*WIRED)
        self.assertEqual(self.clean_up(), 1)
        self.assertFalse(self.wt.exists())

    def test_neg_one_commit_off_main_keeps_the_folder(self):
        self.g("cherry-pick", self.work("g.txt", "h.txt")[0])
        self.stays()

    def test_neg_a_changed_patch_keeps_the_folder(self):
        self.g("cherry-pick", "-n", *self.work("g.txt"))
        self.on_main("g.txt", "g.txt of somebody else\n", "add g.txt")
        self.g("update-ref", "refs/remotes/origin/main", "main")
        self.stays()

    def test_neg_an_equal_message_with_other_content_is_no_proof(self):
        self.work("g.txt")
        self.on_main("k.txt", "g.txt of the lane\n", "add g.txt")
        self.g("update-ref", "refs/remotes/origin/main", "main")
        self.stays()

    def test_neg_a_git_error_keeps_the_folder(self):
        self.g("cherry-pick", *self.work("g.txt"))
        self.git_fail, self.git_fail_on = (128, "injected"), ["git", "cherry"]
        self.stays()

    def test_neg_a_proof_that_is_no_full_yes_leaves_the_facts(self):
        """Each way the proof can end without a complete answer: the facts N6 gets are those that were read."""
        self.g("cherry-pick", *self.work("g.txt"))
        read, got = self.merged()
        self.assertIs(got["evidence"]["merged"], True)
        self.assertIs(read["evidence"]["merged"], False)  # a copy: the snapshot keeps what was read

        def unpaired(_branch, _tip, pairs, said):
            pairs[:] = [None]
        for off in (unpaired, OSError("x"), conveyor.subprocess.TimeoutExpired("git", 1)):
            with self.subTest(off=repr(off)[:60]), mock.patch.object(self.c, "off_main", side_effect=off):
                self.assertIs(self.c.merged_facts(read), read)
        with mock.patch.object(self.c, "off_main", return_value=None) as asked:
            for facts in (None, {}, *({**read, "ancestry": rc} for rc in (0, 128, "TimeoutExpired", None))):
                with self.subTest(ancestry=(facts or {}).get("ancestry", facts)):
                    self.assertIs(self.c.merged_facts(facts), facts)
        self.assertEqual(asked.call_count, 0)

    def test_no_record_asks_for_no_second_proof(self):
        self.g("cherry-pick", *self.work("g.txt"))
        with mock.patch.object(self.c, "merged_facts", side_effect=self.fail):
            self.assertEqual(self.clean_up(), 1)
        self.assertFalse(self.wt.exists())
        self.assertEqual((self.turns(), self.ev("error")), ([], []))

    def waiting(self):
        return [i["reason"] for i in self.status()["attention"] if i["id"] == conveyor.WAITING_ID]

    def test_the_waiting_folders_are_one_line_with_a_number(self):
        (self.wt / "note.txt").write_text("work\n")
        self.sign(*WIRED)
        self.run_cleanup()
        first = conveyor.iso(self.t)[:10]
        line = "finished worktrees waiting after a cleanup refusal: 1, oldest since " + first
        self.assertEqual(self.waiting(), [line])
        self.assertIn(conveyor.WAITING_ID, self.c.quiet)
        ack = self.base / "ack" / conveyor.ack_name(conveyor.WAITING_ID)
        ack.parent.mkdir(exist_ok=True)
        ack.write_text("")
        os.utime(ack, (self.t, self.t))
        self.c.pass_once()
        self.assertEqual(self.waiting(), [])  # seen today
        self.t += 24 * 3600
        self.c.pass_once()
        self.assertEqual(self.waiting(), [line])  # once more the next day, still counted from the first

    def test_waiting_worktrees_counts_only_refused_folders(self):
        at, old = conveyor.iso(self.t - 5 * 86400), self.t - 9 * 86400
        row = {"step": "worktree", "retry_ts": self.t + 9, "at": at}
        none = {"a": {}, "b": {"cleanup": None}, "c": {"cleanup": "worktree"}, "d": {"cleanup": {**row, "step": "rm"}},
                "e": {"cleanup": {**row, "retry_ts": None}}}
        self.assertIsNone(self.c.waiting_worktrees(none))

        def since(*rows):
            _id, text, day = self.c.waiting_worktrees({**none, **{
                f"w{i}": {"cleanup": r, "worktree": str(self.wt)} for i, r in enumerate(rows)}})
            self.assertEqual(conveyor.iso(day), conveyor.iso(self.t)[:10] + "T00:00:00")
            self.assertIn(f"refusal: {len(rows)}, oldest since ", text)
            return text.rpartition("since ")[2]
        self.assertEqual(since(row, {**row, "at": conveyor.iso(self.t)}), at[:10])
        self.assertEqual(since(row, {**row, "at": "soon", "ts": old}), conveyor.iso(old)[:10])
        for ts in (None, "x", True, float("nan"), float("inf"), -1, self.t + 86400):
            with self.subTest(ts=ts):
                self.assertEqual(since({**row, "at": None, "ts": ts}), "an unknown date")

    def refused(self, worktree, **c):
        return {"cleanup": {"step": "worktree", "retry_ts": self.t + 9, "at": conveyor.iso(self.t), **c},
                "worktree": worktree}

    def counted(self, *lanes):
        """The number in the waiting line, 0 when there is no line."""
        item = self.c.waiting_worktrees({f"w{i}": ln for i, ln in enumerate(lanes)})
        return int(item[1].partition("refusal: ")[2].partition(",")[0]) if item else 0

    def not_waiting(self, on):
        """remove_worktree took the folder and then stopped at the branch: that is no waiting worktree."""
        self.fails_on_the_branch(on)
        cleanup = self.lanes()["A"]["cleanup"]
        self.assertEqual((cleanup["step"], bool(cleanup["retry_ts"])), ("worktree", True))
        self.assertEqual(self.waiting(), [])
        self.assertIn("cleanup:A", [i["id"] for i in self.status()["attention"]])  # its own item stays
        self.later()
        self.assertEqual(self.g("branch", "--list", "lane-a"), "")

    def test_neg_a_removed_folder_whose_branch_gives_no_tip_is_not_waiting(self):
        self.not_waiting(["git", "rev-parse", "--verify", "--quiet", "refs/heads/lane-a"])

    def test_neg_a_removed_folder_whose_branch_is_no_plain_ref_is_not_waiting(self):
        self.not_waiting(["git", "symbolic-ref"])

    def test_neg_a_removed_folder_whose_branch_was_not_deleted_is_not_waiting(self):
        self.sign(*WIRED)
        self.not_waiting(["git", "update-ref"])

    def test_only_the_folders_that_are_there_are_counted(self):
        old = conveyor.iso(self.t - 5 * 86400)
        gone = self.refused(str(self.wt.parent / "gone"), branch="lane-b", at=old)
        self.assertEqual(self.counted(gone, self.refused(str(self.wt)), self.refused(None), self.refused("")), 1)
        self.assertNotIn(old[:10], self.c.waiting_worktrees({"g": gone, "w": self.refused(str(self.wt))})[1])
        self.assertEqual(self.counted(gone, self.refused(str(self.root))), 0)  # no lane worktree at all

    @unittest.skipUnless(sys.platform == "win32", "a junction is a Windows link")
    def test_a_dangling_link_counts_as_a_waiting_folder(self):
        self.dangle()
        self.assertEqual(self.counted(self.refused(str(self.wt), branch="lane-a")), 1)

    def test_a_folder_that_is_not_surely_gone_is_counted(self):
        ln = self.refused(str(self.wt.parent / "gone"), branch="lane-a")
        for error, n in ((PermissionError, 1), (NotADirectoryError, 1), (OSError, 1), (ValueError, 1),
                         (FileNotFoundError, 0)):
            with self.subTest(error=error.__name__), mock.patch.object(conveyor.os, "lstat", side_effect=error("x")):
                self.assertEqual(self.counted(ln), n)

    def test_neg_a_worktree_value_that_is_no_path_ends_no_pass(self):
        for bad in (7, True, ["x"], {"a": 1}):
            with self.subTest(bad=bad):
                self.assertEqual(self.counted(self.refused(bad)), 1)  # no answer is not "gone"

    def test_neg_newer_loud_items_never_push_the_waiting_line_out(self):
        lanes = {"A": self.refused(str(self.wt))}
        for quiet in (0, 5):  # the quiet ones still go first
            loud = [(f"l{i}", "x", self.t + i) for i in range(conveyor.ATTENTION_CAP + 20)]
            items = [*((f"q{i}", "x", self.t + 999) for i in range(quiet)), *loud, self.c.waiting_worktrees(lanes)]
            self.c.quiet = {f"q{i}" for i in range(quiet)} | {conveyor.WAITING_ID}
            with self.subTest(quiet=quiet), mock.patch.object(self.c, "attention", return_value=items):
                self.c.pass_once()
                got = [i["id"] for i in self.status()["attention"]]
                newest = [i[0] for i in loud[::-1]][:conveyor.ATTENTION_CAP - 1]
                self.assertEqual(got, [conveyor.WAITING_ID, *newest])

    def test_a_long_attention_list_keeps_the_waiting_line(self):
        lanes = {"A": self.refused(str(self.wt))}
        quiet = [(f"q{i}", "x", self.t) for i in range(conveyor.ATTENTION_CAP + 1)]
        self.c.quiet = {i[0] for i in quiet} | {conveyor.WAITING_ID}
        with mock.patch.object(self.c, "attention", return_value=[*quiet, self.c.waiting_worktrees(lanes)]):
            self.c.pass_once()
        self.assertEqual(self.status()["attention"][0]["id"], conveyor.WAITING_ID)
        self.assertEqual(len(self.status()["attention"]), conveyor.ATTENTION_CAP)

    def test_neg_r21_no_record_conveyor_cleans(self):
        with mock.patch.dict(n6_cede.WIRED, {"R21": self.fail}):
            self.assertEqual(self.clean_up(), 1)
        self.assertFalse(self.wt.exists())
        self.assertEqual((self.turns(), self.ev("error")), ([], []))

    def test_ceded_cleanup_removes_once(self):
        self.sign(*WIRED)
        self.assertEqual(self.clean_up(), 1)
        self.assertFalse(self.wt.exists())
        self.assertEqual([t for t in self.turns() if t[0] == "R21"][-1], ("R21", "n6"))
        self.assertEqual(self.ev("error"), [])

    def test_ceded_cleanup_keeps_a_dirty_worktree_and_says_so(self):
        self.sign(*WIRED)
        (self.wt / "note.txt").write_text("work\n")
        self.assertEqual(self.clean_up(), 0)
        self.assertTrue((self.wt / "note.txt").is_file())
        self.assertIn("N6 did not remove the worktree", json.dumps(self.lanes()["A"]["cleanup"]))

    def test_neg_a_no_of_n6_after_the_removal_is_a_reason(self):
        self.sign(*WIRED)

        def half(_desk, *, remove, **_kw):
            remove("wt", "branch")
            return n6_cede.Acted(False, "half")
        ln = {"cleanup": {"branch": "lane-a"}, "worktree": str(self.wt)}
        with mock.patch.dict(n6_cede.WIRED, {"R21": half}), \
                mock.patch.object(self.c, "remove_worktree", return_value=None):
            self.assertEqual(self.c.remove_or_cede("A", ln, {}, {}), "N6 did not remove the worktree: half")

    def test_neg_nothing_to_remove_asks_nobody(self):
        self.sign(*WIRED)
        with mock.patch.object(self.c, "remove_worktree", return_value=None) as removed:
            self.assertIsNone(self.c.remove_or_cede("A", {"cleanup": {}}, {}, {}))
        self.assertEqual((removed.call_count, self.turns()), (1, []))

    def fail_once(self, on):
        """git `on` fails one time (rc 128), then git answers again."""
        real, left = self.run_git, [1]

        def cmd(args, **kw):
            plain = ["git", *args[len(conveyor.GIT_PIN):]] if args[:len(conveyor.GIT_PIN)] == conveyor.GIT_PIN else args
            if left and plain[:len(on)] == on and not self.wt.exists():  # the branch step comes after the folder
                left.pop()
                return 128, "injected"
            return real(args, **kw)
        self.c.cmd = cmd
        return left

    def branch_only(self):
        """The first attempt removes the folder and then fails on the branch: what the lane keeps."""
        self.fails_on_the_branch(["git", "symbolic-ref"])

    def fails_on_the_branch(self, on):
        left = self.fail_once(on)
        self.run_cleanup()
        if left:  # N6 lets a lane that ended just now wait
            self.later()
        self.assertEqual(left, [])
        self.assertFalse(self.wt.exists())
        self.assertEqual(self.lanes()["A"]["cleanup"]["branch"], "lane-a")
        self.assertIn("lane-a", self.g("branch", "--list", "lane-a"))

    def later(self):
        self.t += conveyor.CLEANUP_RETRY_S + 1
        self.c.pass_once()

    def finishes(self):
        self.branch_only()
        self.later()
        self.assertEqual(self.g("branch", "--list", "lane-a"), "")
        left = self.lanes()["A"]["cleanup"]
        self.assertEqual({k: left.get(k) for k in ("branch", "step", "reason", "retry_ts")},
                         dict.fromkeys(("branch", "step", "reason", "retry_ts")))
        self.assertEqual((len(self.ev("worktree_removed")), len(self.ev("branch_deleted"))), (1, 1))

    def test_branch_only_retry_finishes_without_a_record(self):
        self.finishes()

    def test_branch_only_retry_finishes_with_a_record(self):
        self.sign(*WIRED)
        self.finishes()

    def test_neg_branch_only_retry_keeps_a_branch_that_is_not_on_main(self):
        self.sign(*WIRED)
        self.branch_only()
        tip = self.g("commit-tree", "-p", "lane-a", "-m", "late work", self.g("write-tree").strip()).strip()
        self.g("update-ref", "refs/heads/lane-a", tip)
        self.later()
        self.assertEqual(self.g("rev-parse", "lane-a").strip(), tip)
        self.assertIn("not provably on main", self.lanes()["A"]["cleanup"]["reason"])

    def test_neg_a_folder_that_is_not_surely_gone_is_n6s(self):
        """Only FileNotFoundError says gone: a folder nobody can read stays N6's question."""
        self.sign(*WIRED)
        self.g("worktree", "remove", str(self.wt))
        real = os.lstat
        for error in (PermissionError, NotADirectoryError, OSError, ValueError):
            def lstat(p, *a, _error=error, **kw):
                if os.path.normcase(str(p)) == os.path.normcase(str(self.wt)):
                    raise _error("no answer")
                return real(p, *a, **kw)
            ln = {"cleanup": {"branch": "lane-a", "ts": error.__name__}, "worktree": str(self.wt)}
            with self.subTest(error=error.__name__), mock.patch.object(conveyor.os, "lstat", lstat), \
                    mock.patch.object(self.c, "remove_worktree", return_value=None) as removed:
                self.assertIn("N6 did not remove the worktree", self.c.remove_or_cede("A", ln, None, {}) or "")
                self.assertEqual(removed.call_count, 0)

    def dangle(self):
        """A link whose target is gone stands where the worktree was."""
        import _winapi
        self.sign(*WIRED)
        self.g("worktree", "remove", str(self.wt))
        target = self.root / "target"
        target.mkdir()
        _winapi.CreateJunction(str(target), str(self.wt))
        target.rmdir()

    def test_neg_a_path_no_system_call_takes_ends_no_pass(self):
        """A NUL in the kept path: a reason or a removal, never an error that stops the cleanup of all lanes."""
        ln = {"cleanup": {"branch": "lane-a"}, "worktree": str(self.wt) + "\0x"}
        with mock.patch.object(self.c, "remove_worktree", return_value=None) as removed:
            self.assertIsNone(self.c.remove_or_cede("A", ln, None, {}))
        self.assertEqual(removed.call_count, 1)

    def test_a_branch_without_a_worktree_path_goes_direct(self):
        self.sign(*WIRED)
        with mock.patch.object(self.c, "remove_worktree", return_value=None) as removed:
            self.assertIsNone(self.c.remove_or_cede("A", {"cleanup": {"branch": "lane-a"}}, None, {}))
        self.assertEqual((removed.call_count, self.turns()), (1, []))

    @unittest.skipUnless(sys.platform == "win32", "a junction is a Windows link")
    def test_a_dangling_link_with_no_branch_kept_goes_direct(self):
        """No attempt has begun: remove_worktree answers for the link, as before."""
        self.dangle()
        ln = {"cleanup": {}, "worktree": str(self.wt)}
        with mock.patch.object(self.c, "remove_worktree", return_value=None) as removed:
            self.assertIsNone(self.c.remove_or_cede("A", ln, None, {}))
        self.assertEqual((removed.call_count, self.turns()), (1, []))

    @unittest.skipUnless(sys.platform == "win32", "a junction is a Windows link")
    def test_neg_a_dangling_link_is_not_a_gone_folder(self):
        self.dangle()
        ln = {"cleanup": {"branch": "lane-a"}, "worktree": str(self.wt)}
        with mock.patch.object(self.c, "remove_worktree", return_value=None) as removed:
            self.assertIn("N6 did not remove the worktree", self.c.remove_or_cede("A", ln, None, {}) or "")
        self.assertEqual(removed.call_count, 0)
