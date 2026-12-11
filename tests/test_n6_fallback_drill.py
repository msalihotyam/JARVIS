"""N6ROLLDRILL1: the fallback-switch rehearsal runs only in its own temp copy, loses or doubles
no slice, resolves a flip between intent and receipt as UNKNOWN_OUTCOME, and leaves one manager."""

from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if "n6_fallback_drill" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("n6_fallback_drill", ROOT / "scripts" / "n6_fallback_drill.py")
    sys.modules["n6_fallback_drill"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["n6_fallback_drill"])
drill = sys.modules["n6_fallback_drill"]
lr, n6_lease = drill.lr, drill.n6_lease
LIVE_SWITCH = ROOT / "build" / "n6" / "LIMITED_ON"


class FallbackDrillTests(unittest.TestCase):
    def setUp(self):
        self.live_before = LIVE_SWITCH.exists()
        self.root, self.token = drill.make_root()
        self.addCleanup(drill.cleanup, self.root, self.token)
        self.d = drill.Drill(self.root, self.token)

    def tearDown(self):
        self.assertEqual(LIVE_SWITCH.exists(), self.live_before)  # the live switch is never touched

    def _accept(self):
        receipt = self.d.run()
        self.assertEqual(receipt["verdict"], "PASS")
        self.assertEqual(receipt["counts"], {"conveyor_starts": {"S1": 1}, "n6_claims": {"S1": 1, "S2": 1}})
        self.assertEqual((receipt["before"]["switch"], receipt["after"]["switch"],
                          receipt["restored"]["switch"]), ("N6", "conveyor", "N6"))
        self.assertEqual(receipt["after"]["lanes"]["S1"], {"finished": True, "status": "PASS"})
        self.assertEqual(len(receipt["after"]["started"]), 1)
        self.assertGreater(receipt["restored"]["lease"]["epoch"], receipt["before"]["lease"]["epoch"])
        self.assertTrue((self.d.n6 / "drill_receipt.json").is_file())
        self.assertNotIn(str(self.root), str(receipt))  # no absolute temp path or token in the receipt
        self.assertNotIn(self.token, str(receipt))
        return receipt

    def test_flip_conveyor_finishes_once(self):
        r = self._accept()
        self.assertEqual(r["after"]["deps"]["S1"], "done")
        self.assertIn("n6: S1: PASS", r["steps"])
        # N6EVT1: the finish lands one n6_limited record under the conveyor's receipt id
        events = lr.n6_kpi.limited_events(self.d.n6 / "kpi.db")
        self.assertEqual([(e.slice_id, e.verdict, e.receipt_id) for e in events],
                         [("S1", "PASS", drill.receipt_id("S1"))])

    def test_a_flip_between_intent_and_receipt_is_unknown_outcome(self):
        d = self.d
        d.switch(True)
        self.assertEqual(d.tick(), ["S1: claimed for the conveyor"])
        epoch = drill._get(d.n6 / "claim.json")["epoch"]
        self.assertEqual(d.resolve("S1", epoch), drill.NOT_STARTED)
        self.assertIsNone(d.take(crash_before_answer=True))  # started, no receipt
        d.switch(False)
        d.clock = drill.T0 + drill.TTL + 1  # the lease has expired too
        self.assertEqual(d.resolve("S1", epoch), "unknown_outcome")
        self.assertEqual(d.tick(), ["S1: claim pending"])  # the real _settle: no blind hand-back
        self.assertIsNone(d.dispatch())  # never a blind retry
        self.assertEqual(len(d.started("S1")), 1)
        self.assertEqual(d.take(), "refused")  # the late answer, against the real state
        self.assertEqual(d.tick(), ["S1: handed back (switch off)"])
        d.switch(True)
        d.clock += 60
        d.tick()
        self.assertEqual(d.claims["S1"], 1)  # S1 is never re-claimed
        self.assertEqual((d.starts["S1"], len(d.started("S1"))), (1, 1))

    def test_a_bare_limited_on_file_ticks_nothing(self):  # N6GATE2 (K183)
        d = self.d
        (d.n6 / "LIMITED_ON").write_text("on 2026-11-14 by orchestrator\n", encoding="utf-8")
        self.assertEqual(d.tick(), [])
        self.assertFalse((d.n6 / "claim.json").exists())
        self.assertEqual(d.claims.get("S1", 0), 0)

    def test_b_two_managers_after_the_flip_one_wins(self):
        d = self.d
        d.switch(True)
        d.tick()
        claim = drill._get(d.n6 / "claim.json")
        old = n6_lease.Lease(**claim)
        d.switch(False)
        d.take()
        d.tick()  # handed back: the pre-flip lease is released
        path = d.n6 / "lease.json"
        now = d.clock + 1
        a = n6_lease.acquire(path, "manager-a", "S1", drill.TTL, now)
        b = n6_lease.acquire(path, "manager-b", "S1", drill.TTL, now)
        self.assertEqual(sum(x is not None for x in (a, b)), 1)
        self.assertFalse(n6_lease.check(path, old, now))
        with self.assertRaises(n6_lease.Fenced):
            n6_lease.apply_event(path, old, "late-write", now)

    def test_e_n6_stopped_mid_run_conveyor_takes_over(self):  # N6ROWG29: G29
        r = self.d.stop()
        self.assertEqual((r["mode"], r["verdict"]), ("stop", "PASS"))
        self.assertEqual(r["counts"], {"conveyor_starts": {"S1": 1, "S3": 1}, "n6_claims": {"S1": 1, "S2": 1}})
        self.assertEqual((r["before"]["switch"], r["after"]["switch"], r["restored"]["switch"]),
                         ("N6", "conveyor", "N6"))
        self.assertFalse(r["after"]["lease"]["live"])  # N6 stopped: its lease expired unrenewed
        self.assertEqual([s for s in r["steps"] if s.startswith("n6:")],
                         ["n6: S1: claimed for the conveyor", "n6: S1: PASS", "n6: S2: claimed for the conveyor"])
        self.assertIn("conveyor: S3: dispatched by the fallback conveyor", r["steps"])
        self.assertEqual(sorted(p.name[16:] for p in self.d.started_dir.iterdir()), ["S1.md", "S3.md"])
        self.assertEqual(r["restored"]["deps"], {"S1": "done", "S2": "started"})
        events = lr.n6_kpi.limited_events(self.d.n6 / "kpi.db")
        self.assertEqual([(e.slice_id, e.verdict) for e in events], [("S1", "PASS")])
        self.assertNotIn(str(self.root), str(r))
        self.assertNotIn(self.token, str(r))

    def _stopped(self):
        """The stop mode up to N6's stop: S1 started by a claim, switch off, lease expired."""
        d = self.d
        backlog = drill._get(d.conv / "backlog.json")
        backlog["slices"].append({"id": "S3", "tier": "T1", "n6": False, "depends_on": []})
        lr._put(d.conv / "backlog.json", backlog)
        d.switch(True)
        d.tick()
        self.assertEqual(d.take(), "started")
        d.switch(False)
        d.clock += drill.TTL + 1
        return d

    def test_e_neg_corrupt_or_wrong_type_lease_starts_nothing(self):
        for bad in ("{not json", "[]", '"S1"', "", '{"owner": "n6", "slice_id": "S1", "epoch": true, "expires": 1e18, "applied": []}'):  # CDX F3: only epoch bad
            with self.subTest(lease=bad):
                d = self._stopped() if not self.d.claims else self.d
                (d.n6 / "lease.json").write_text(bad, encoding="utf-8")
                self.assertIsNone(d.dispatch())  # unreadable lease: fail closed, held all
                self.assertEqual(d.starts, {"S1": 1})

    def test_e_neg_lock_race_starts_nothing(self):
        d = self._stopped()
        with n6_lease._locked(d.n6 / "lease.json") as got:  # N6 (or a 2nd conveyor) mid-write
            self.assertTrue(got)
            self.assertIsNone(d.dispatch())
        self.assertEqual(d.starts, {"S1": 1})
        self.assertEqual(d.dispatch(), "S3")
        self.assertIsNone(d.dispatch())
        self.assertEqual(d.starts, {"S1": 1, "S3": 1})
        d.finish("S3")
        self.assertIsNone(d.dispatch())  # CDX F2: a finished lane still holds its slice

    def test_e_neg_wrong_type_claim_never_doubles(self):
        d = self._stopped()
        lr._put(d.n6 / "claim.json", ["S1"])  # a non-dict claim: no claim, the conveyor record still holds S1
        self.assertEqual(d.dispatch(), "S3")
        self.assertIsNone(d.dispatch())
        self.assertEqual((d.starts, len(d.started("S1"))), ({"S1": 1, "S3": 1}, 1))

    def test_e_neg_stop_refuses_an_in_flight_s3_before_touching_state(self):  # N6ROWG29FIX: CDX F1 class
        for sid, lane in (("S3", {"status": None, "finished": False}), ("S3", "running"),
                          ("s3", {"finished": False}), (" S3", {"finished": False})):
            with self.subTest(sid=sid, lane=lane):
                lr._put(self.d.conv / "lanes.json", {sid: lane})
                backlog = (self.d.conv / "backlog.json").read_bytes()
                with self.assertRaises(drill.DrillRefused):
                    self.d.stop()
                self.assertEqual((self.d.conv / "backlog.json").read_bytes(), backlog)  # no S3 entry added
                self.assertFalse(lr.switch_on(self.root))  # the switch never flipped
                self.assertEqual((self.d.starts, self.d.claims), ({}, {}))
        lr._put(self.d.conv / "backlog.json", {"slices": [  # an S3 entry already there (T2): kept, refused
            {"id": "S1", "tier": "T1", "n6": True, "depends_on": []},
            {"id": "S3", "tier": "T2", "n6": False, "depends_on": []}]})
        lr._put(self.d.conv / "lanes.json", {"S3": {"finished": False}})
        with self.assertRaisesRegex(drill.DrillRefused, "S3: a T2 lane"):
            self.d.stop()
        self.assertEqual(self.d.tiers(), {"S1": "T1", "S3": "T2"})
        backlog = self.d.conv / "backlog.json"  # duplicate id: the first entry (T2) wins, like the conveyor
        lr._put(backlog, {"slices": [*drill._get(backlog)["slices"], {"id": "S3", "tier": "T1", "n6": False}]})
        with self.assertRaisesRegex(drill.DrillRefused, "S3: a T2 lane"):
            self.d.stop()
        self.assertFalse(lr.switch_on(self.root))

    def test_e_neg_stop_never_restarts_a_finished_or_started_s3(self):  # N6ROWG29FIX: CDX F1 class
        for kind in ("finished lane", "started marker"):
            with self.subTest(kind=kind):
                if kind == "finished lane":
                    lr._put(self.d.conv / "lanes.json", {"S3": {"status": "PASS", "finished": True}})
                else:
                    lr._put(self.d.conv / "lanes.json", {})
                    (self.d.started_dir / "000000000000000-S3.md").write_text("x", encoding="utf-8")
                backlog = (self.d.conv / "backlog.json").read_bytes()
                with self.assertRaisesRegex(drill.DrillRefused, "S3: the conveyor already has it"):
                    self.d.stop()  # refused before any write
                self.assertEqual((self.d.conv / "backlog.json").read_bytes(), backlog)
                self.assertFalse(lr.switch_on(self.root))
                self.assertEqual((self.d.starts, self.d.claims), ({}, {}))

    def test_c_refuses_with_t2_or_protected_lane_in_flight(self):
        lr._put(self.d.conv / "backlog.json", {"slices": [
            {"id": "S1", "tier": "T1", "n6": True, "depends_on": []},
            {"id": "BIG", "tier": "T2", "n6": False, "depends_on": []}]})
        lr._put(self.d.conv / "lanes.json", {"BIG": {"status": None, "finished": False}})
        with self.assertRaisesRegex(drill.DrillRefused, "BIG"):
            self.d.run()
        lr._put(self.d.conv / "lanes.json", {"S1": {"status": None, "finished": False,
                                                   "files": ["scripts/conveyor.py"]}})
        with self.assertRaisesRegex(drill.DrillRefused, "protected"):
            self.d.run()
        self.assertFalse((self.d.n6 / "LIMITED_ON").exists())  # refused before any switch

    def test_c_refuses_an_unreadable_files_value(self):  # N6ROLLDRILL1FIX2: CDX F2 class
        backlog = {"id": "S1", "tier": "T1", "n6": True, "depends_on": []}
        bad = ("riotx", "", {"data/x": 1}, 5, ["ok.md", ["data/x"]], ["ok.md", 7], ["ok.md", None], True)
        for where in ("lane", "backlog"):
            for files in bad:
                with self.subTest(where=where, files=files):
                    lane = {"status": None, "finished": False}
                    (lane if where == "lane" else backlog)["files"] = files
                    lr._put(self.d.conv / "backlog.json", {"slices": [backlog]})
                    lr._put(self.d.conv / "lanes.json", {"S1": lane})
                    with self.assertRaisesRegex(drill.DrillRefused, "unreadable files"):
                        self.d.preflight()
                    backlog.pop("files", None)
        lr._put(self.d.conv / "backlog.json", {"slices": [backlog]})
        lr._put(self.d.conv / "lanes.json", {"S1": "running"})
        with self.assertRaisesRegex(drill.DrillRefused, "unreadable lane"):
            self.d.preflight()
        lr._put(self.d.conv / "lanes.json", {"S1": {"finished": False, "files": None}})
        self.d.preflight()  # absent/None files: no paths, not refused
        self.assertFalse((self.d.n6 / "LIMITED_ON").exists())

    def test_d_refuses_a_path_it_did_not_create(self):
        with self.assertRaises(drill.DrillRefused):
            drill.Drill(ROOT, self.token)
        with self.assertRaises(drill.DrillRefused):
            drill.cleanup(ROOT, self.token)
        plain = tempfile.mkdtemp(prefix="n6drill-plain-")
        try:
            with self.assertRaisesRegex(drill.DrillRefused, "marker"):
                drill.Drill(plain, self.token)
        finally:
            shutil.rmtree(plain)
        with self.assertRaisesRegex(drill.DrillRefused, "mismatch"):
            drill.Drill(self.root, "0" * 32)

    def test_protected_paths(self):
        for p in ("scripts/conveyor.py", ".claude/x", "data\\jarvis.db", "a/.env.local", "k.pem", "./uv.lock"):
            self.assertTrue(drill._protected(p), p)
        for p in ("scripts/n6_fallback_drill.py", "jarvis/n6_lease.py", "dev/notes.md", "jarvis/tariot.md",
                  "docs/jarvis/x.md", "tests/test_env.py", "dev/data/x.md"):
            self.assertFalse(drill._protected(p), p)

    def test_protected_paths_match_conveyor_class(self):  # N6ROLLDRILL1FIX: CDX F1 variants
        cases = {
            "case": ("Scripts/Conveyor.py", ".Claude/x", "DATA/x", "K.PEM", "Dev/Dashboard/a.js", "UV.LOCK"),
            "separators": ("scripts\\ci.ps1", ".github\\workflows/ci.yml", ".\\./scripts/quality.ps1"),
            "folding": ("a/../data/x", "./././.claude/x", "jarvis/../scripts/test_parallel.py"),
            "win32 trailing": ("scripts./conveyor.py", ".claude ./x", "scripts/conveyor.py. ", "uv.lock."),
            ".jarvis": (".jarvis/config", "a/.jarvis/x", ".JARVIS/k"),
            "riot": ("riot/vgk.sys", "Riot Vanguard/x", "a/riotx/y"),
            "uv.lock anywhere": ("sub/uv.lock", "a/b/uv.lock"),
            ".env": (".env", "cfg/.env.prod", ".ENV.local"),
            "ext": ("certs/client.crt", "c.cer", "k.p12", "x.sqlite3", "a.key", "b.pfx", "c.sqlite", "d.db"),
            "fail closed": ("", " ", ".", "..", "../x", "/etc/x", "C:/x", "scripts/conveyor.py:s", "data:x"),
            "8.3 and glob": ("scr~1/conveyor.py", "scripts/CONVEY~1.PY", "scripts/*", "data/[a]", "dat?/x"),
            "dir or ancestor": ("data", ".claude", ".github/workflows", ".github", "dev/dashboard", "scripts", "scripts/"),
            "trailing slash": ("data/", ".claude/", ".github/workflows/", "dev/dashboard/", "data/ ", "data/.", "data/x/../"),
            "dot segments": ("a/.. /data/x", "x/.. ./data/x", ".. /data/x", "x/. /data/y", "a/.../b"),
            "unicode": ("R\u0130OT/x", "\uff24\uff21\uff34\uff21/x", "\u212a.pem", "k.pem\u200b", "uv\u00adlock".replace("\u00ad", ".")
                        + "\u200d"),
        }
        for variant, paths in cases.items():
            for p in paths:
                self.assertTrue(drill._protected(p), f"{variant}: {p!r}")

    def test_protected_covers_conveyor_raw_view(self):  # N6ROLLDRILL1FIX2: CDX F1, folding must not split
        cases = {
            "fullwidth solidus": (".env／x", "a/.env／x", ".ENV／x"),
            "fullwidth reverse solidus": (".env＼x", "a\\.env＼x"),
            "small reverse solidus": (".env﹨x",),
            "fullwidth colon/dot": (".env：x", ".env．"),
            "casefold vs lower": (".envß", "uv.lock", "x.DB"),
        }
        for variant, paths in cases.items():
            for p in paths:
                self.assertTrue(drill._conveyor_protected(p), f"{variant}: {p!r}")
                self.assertTrue(drill._protected(p), f"{variant}: {p!r}")
        self.assertFalse(drill._conveyor_protected("jarvis/n6_lease.py"))


if __name__ == "__main__":
    unittest.main()
