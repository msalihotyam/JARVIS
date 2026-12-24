"""CONVCTLAPPLY1: the conveyor applies window control requests (scripts/conveyor_ctl.py)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import conveyor_board  # noqa: E402
import conveyor_ctl as ctl  # noqa: E402
from jarvis.face import conv_receipts  # noqa: E402
from tests import adversarial  # noqa: E402

NOW = 1_800_000_000
OPEN = {"breaker": False, "usage": 10, "usage_hold": False, "pace_closed": False}


def crlf(obj):
    return json.dumps(obj, indent=2).replace("\n", "\r\n").encode("utf-8") + b"\r\n"


class CtlTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="convctl-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.folder = self.root / "talk" / "state" / "conveyor_requests"
        self.folder.mkdir(parents=True)
        self.base = self.root / "build" / "conveyor"
        self.base.mkdir(parents=True)
        self.pause = self.base / "PAUSE"
        self.k = 0

    def req(self, action, *, slice=None, n=None, created=NOW - 10, rid=None, expect="2027-01-15T08:00:00Z"):
        self.k += 1
        name = f"{self.k:032x}"
        rec = {"v": 1, "id": rid or name, "action": action, "slice": slice, "n": n, "origin": "local",
               "device": None, "created": created, "expires": created + 600, "expect": expect}
        p = self.folder / f"{name}.json"
        p.write_bytes(json.dumps(rec).encode("utf-8"))
        t = (NOW - 1000 + self.k) * 10**9
        os.utime(p, ns=(t, t))
        return name

    def tick(self, gates=None, queued=lambda sid: True):
        return ctl.tick(self.root, NOW, gates or (lambda: dict(OPEN)), queued=queued)

    def one(self, **kw):
        out = self.tick(**kw)
        self.assertEqual(len(out), 1, out)
        return out[0]

    def test_pause_writes_window_pause(self):
        rid = self.req("pause")
        r = self.one()
        self.assertEqual((r["id"], r["action"], r["result"], r["reason"]), (rid, "pause", "applied", None))
        self.assertEqual(self.pause.read_text(), f"pencere: {rid}")

    def test_two_windows_pause_then_resume_in_order(self):
        a, b = self.req("pause"), self.req("resume")
        out = self.tick()
        self.assertEqual([(r["id"], r["result"]) for r in out], [(a, "applied"), (b, "applied")])
        self.assertFalse(self.pause.exists())

    def test_resume_refused_when_paused_by_other(self):
        self.pause.write_text("bot: usage")
        self.req("resume")
        self.assertEqual(self.one()["reason"], "paused_by_other")
        self.assertEqual(self.pause.read_text(), "bot: usage")

    def test_resume_gates(self):
        def boom():
            raise RuntimeError("x")
        cases = [({"breaker": True}, "breaker_open"), ({"breaker": None}, "breaker_open"),
                 ({"usage": 95}, "usage"), ({"usage": "10"}, "usage"), ({"usage_hold": True}, "usage"),
                 ({"pace_closed": True}, "pace_closed")]
        for extra, why in cases:
            with self.subTest(extra=extra):
                self.pause.write_text("pencere: x")
                self.req("resume")
                self.assertEqual(self.one(gates=lambda: {**OPEN, **extra})["reason"], why)
                self.assertTrue(self.pause.exists())
        for gates in (lambda: None, boom):
            with self.subTest(gates=gates):
                self.req("resume")
                self.assertEqual(self.one(gates=gates)["reason"], "gate")
        n6 = self.root / "build" / "n6"
        n6.mkdir(parents=True)
        (n6 / "stop.json").write_text('{"id": "s1"}')
        self.req("resume")
        self.assertEqual(self.one()["reason"], "n6_stop")
        (n6 / "stop_rootcause.md").write_text("root cause of s1")
        (n6 / "stop_go").write_text("s1\n")
        self.req("resume")
        self.assertEqual(self.one()["result"], "applied")
        self.assertFalse(self.pause.exists())

    def test_set_lanes(self):
        pace = self.base / "pace.json"
        pace.write_bytes(crlf({"mode": "full_burn", "max_lanes": 4, "codex_max": 2}))
        self.req("set_lanes", n=2)  # reducing: accepted even with the breaker open
        self.assertEqual(self.one(gates=lambda: {**OPEN, "breaker": True})["result"], "applied")
        raw = pace.read_bytes()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        self.assertEqual(json.loads(raw), {"mode": "full_burn", "max_lanes": 2, "codex_max": 2})
        self.req("set_lanes", n=8)
        self.assertEqual(self.one(gates=lambda: {**OPEN, "breaker": True})["reason"], "breaker_open")
        self.pause.write_text("bot: mem")
        self.req("set_lanes", n=8)
        self.assertEqual(self.one()["reason"], "paused_by_other")
        self.pause.unlink()
        self.req("set_lanes", n=8)
        self.assertEqual(self.one()["result"], "applied")
        self.assertEqual(json.loads(pace.read_bytes())["max_lanes"], 8)
        self.req("set_lanes", n=0)
        self.one()
        self.assertEqual(json.loads(pace.read_bytes()), {"mode": "full_burn", "max_lanes": 1, "codex_max": 2})
        pace.unlink()
        self.req("set_lanes", n=1)
        self.assertEqual(self.one()["reason"], "no_pace")

    def test_set_lanes_nine_to_twelve_reach_pace_unclamped(self):  # ORCH-LANECAP2FIX2 F1
        pace = self.base / "pace.json"
        for n in (9, 10, 11, 12):
            with self.subTest(n=n):
                pace.write_bytes(crlf({"mode": "full_burn", "max_lanes": 8, "codex_max": 2}))
                self.req("set_lanes", n=n)
                self.assertEqual(self.one()["result"], "applied")
                self.assertEqual(json.loads(pace.read_bytes()),
                                 {"mode": "full_burn", "max_lanes": n, "codex_max": 2})

    def test_neg_set_lanes_nine_to_twelve_stay_gated(self):
        pace = self.base / "pace.json"
        before = crlf({"mode": "full_burn", "max_lanes": 8, "codex_max": 2})
        pace.write_bytes(before)
        for n in (9, 12):
            with self.subTest(n=n):
                self.req("set_lanes", n=n)
                self.assertEqual(self.one(gates=lambda: {**OPEN, "breaker": True})["reason"], "breaker_open")
                self.assertEqual(pace.read_bytes(), before)

    def test_neg_thirteen_negative_and_bool_lanes_leave_pace_alone(self):
        pace = self.base / "pace.json"
        before = crlf({"mode": "full_burn", "max_lanes": 4, "codex_max": 2})
        pace.write_bytes(before)
        for n in (13, 10**6, -1, True, False, "12", None):
            with self.subTest(n=n):
                self.req("set_lanes", n=n)
                got = self.one()
                self.assertEqual((got["result"], got["reason"]), ("refused", "n"))
                self.assertEqual(pace.read_bytes(), before)

    def test_neg_a_target_below_min_lanes_leaves_the_file_unchanged(self):  # CDX-LANECAP2FIX2R2 F2
        pace = self.base / "pace.json"
        before = crlf({"mode": "full_burn", "max_lanes": 12, "min_lanes": 10, "codex_max": 2})
        pace.write_bytes(before)
        for n in (9, 1, 0):
            with self.subTest(n=n):
                rid = self.req("set_lanes", n=n)
                got = self.one()
                self.assertEqual((got["result"], got["reason"]), ("refused", "below_min_lanes"))
                self.assertEqual(pace.read_bytes(), before)
                board = json.dumps({"control_receipts": ctl.receipts(self.root)}).encode("utf-8")
                self.assertEqual(conv_receipts.read(board).lookup(rid, NOW, NOW - 10),
                                 conv_receipts.Refused("below_min_lanes"))
        self.req("set_lanes", n=10)               # the minimum itself is allowed
        self.assertEqual(self.one()["result"], "applied")
        self.assertEqual(json.loads(pace.read_bytes()),
                         {"mode": "full_burn", "max_lanes": 10, "min_lanes": 10, "codex_max": 2})

    def test_min_lanes_is_read_as_the_conveyor_reads_it(self):  # int part, capped at 12; other kinds are no minimum
        pace = self.base / "pace.json"
        for low, n, reason in ((10.9, 10, None), (10.9, 9, "below_min_lanes"), (20, 12, None), (20, 11, "below_min_lanes"),
                               (0, 1, None), (-3, 1, None), (True, 1, None), ("10", 9, None), (None, 9, None),
                               (float("nan"), 9, None)):
            with self.subTest(low=low, n=n):
                pace.write_bytes(crlf({"mode": "full_burn", "max_lanes": 12, "min_lanes": low, "codex_max": 2}))
                self.req("set_lanes", n=n)
                self.assertEqual(self.one()["reason"], reason)

    def test_set_lanes_13_refused_by_parse_and_receipt_on_board(self):
        rid = self.req("set_lanes", n=13)
        self.req("push")
        out = self.tick()
        self.assertEqual((out[0]["action"], out[0]["result"], out[0]["reason"]), ("set_lanes", "refused", "n"))
        self.assertIsNone(out[1]["action"])
        board = ctl.receipts(self.root)
        self.assertEqual([r["id"] for r in board], [rid])
        self.assertEqual(conveyor_board._ctl_receipts(self.root), board)
        self.assertEqual(set(conveyor_board._CTL_ACTIONS), ctl.conv_request.ACTIONS)
        got = conv_receipts.read(json.dumps({"control_receipts": board}).encode("utf-8"))
        self.assertEqual(got.lookup(rid, NOW, NOW - 10), conv_receipts.Refused("n"))

    def test_board_keeps_last_20(self):
        for _ in range(25):
            self.req("pause")
        self.tick()
        board = ctl.receipts(self.root)
        self.assertEqual(len(board), 20)
        self.assertEqual(board[-1]["id"], f"{25:032x}")
        self.assertTrue(all(set(r) == {"id", "action", "result", "reason", "at"} for r in board))

    def test_backlog_actions_keep_crlf(self):
        backlog = self.base / "backlog.json"
        backlog.write_bytes(crlf({"other": 1, "slices": [{"id": "A"}, {"id": "B"}, {"id": "C"}]}))

        def ids():
            raw = backlog.read_bytes()
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
            return [(s["id"], s.get("held")) for s in json.loads(raw)["slices"]]
        steps = [("hold_slice", [("A", None), ("B", True), ("C", None)]),
                 ("prio_up", [("B", True), ("A", None), ("C", None)]),
                 ("prio_up", [("B", True), ("A", None), ("C", None)]),  # at the edge: applied, nothing moves
                 ("prio_down", [("A", None), ("B", True), ("C", None)]),
                 ("release_slice", [("A", None), ("B", None), ("C", None)])]
        for action, want in steps:
            self.req(action, slice="B")
            self.assertEqual(self.one()["result"], "applied", action)
            self.assertEqual(ids(), want, action)
        self.req("hold_slice", slice="Z")
        self.assertEqual(self.one()["reason"], "not_in_queue")
        self.req("prio_up", slice="C")
        self.assertEqual(self.one(queued=lambda sid: False)["reason"], "not_in_queue")
        self.req("stop_slice", slice="A")
        self.assertEqual(self.one()["reason"], "not_supported")
        self.assertEqual(json.loads(backlog.read_bytes())["other"], 1)

    def test_id_mismatch_and_expired(self):
        self.req("pause", rid="f" * 32)
        self.assertEqual(self.one()["reason"], "id_mismatch")
        self.req("pause", created=NOW - 700)
        self.assertEqual(self.one()["reason"], "expired")
        self.assertEqual(self.tick(), [])
        self.assertFalse(self.pause.exists())

    def test_second_round_ignores_same_id(self):
        self.req("pause")
        self.one()
        self.pause.unlink()
        self.assertEqual(self.tick(), [])
        self.assertFalse(self.pause.exists())

    def test_33rd_waits_for_next_round(self):
        for _ in range(33):
            self.req("pause")
        self.assertEqual(len(self.tick()), 32)
        self.assertEqual(self.one()["id"], f"{33:032x}")
        self.assertEqual(self.tick(), [])

    def test_missing_folder_and_folder_untouched(self):
        self.req("pause")
        self.req("resume", created=NOW - 700)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.folder.iterdir()}
        self.assertEqual(len(self.tick()), 2)
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.folder.iterdir()}, before)
        shutil.rmtree(self.folder)
        self.assertEqual(self.tick(), [])

    def test_links_refused(self):
        name = self.req("pause")
        os.link(self.folder / f"{name}.json", self.root / "elsewhere.json")
        r = self.one()
        self.assertEqual((r["action"], r["reason"]), (None, "link"))
        target = self.root / "target.json"
        target.write_bytes(b"{}")
        try:
            os.symlink(target, self.folder / f"{'e' * 32}.json")
        except OSError:
            self.skipTest("no symlink privilege")
        self.assertEqual(self.one()["reason"], "link")

    def test_swap_between_lstat_and_open_refused(self):
        self.req("pause")
        with mock.patch.object(ctl.os, "fstat", lambda fd: SimpleNamespace(st_ino=-1, st_dev=0, st_nlink=1)):
            r = self.one()
        self.assertEqual(r["reason"], "link")
        self.assertFalse(self.pause.exists())

    def test_hostile_json_one_refused_receipt_each(self):
        def check(value):
            self.k += 1
            (self.folder / f"{self.k:032x}.json").write_bytes(value.encode("utf-8", "surrogatepass"))
            r = self.one()
            self.assertEqual(r["result"], "refused")
        adversarial.each(self, adversarial.HOSTILE_JSON, check)
        self.assertFalse(self.pause.exists())

    def test_ledger_bounded(self):
        for _ in range(5):
            self.req("pause")
        with mock.patch.object(ctl, "MAX_SEEN", 3):
            self.assertEqual(len(self.tick()), 5)
            # CTLIDEMP1: live request files keep their ids; gone files trim to MAX_SEEN
            self.assertEqual(len((self.base / "ctl_seen.jsonl").read_bytes().splitlines()), 5)
            for p in self.folder.iterdir():
                p.unlink()
            self.req("pause")
            self.assertEqual(len(self.tick()), 1)
        self.assertEqual(len((self.base / "ctl_seen.jsonl").read_bytes().splitlines()), 3 + 1)

    # CONVCTLAPPLY1-PS: acceptance items 5 and 6, one named test each

    def snapshot(self, skip=()):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*")
                if p.is_file() and p.name not in skip and self.folder not in p.parents}

    def order(self):
        return [(s["id"], s.get("held")) for s in json.loads((self.base / "backlog.json").read_bytes())["slices"]]

    def test_expect_is_freshness_only(self):
        # acceptance 5a: expect is never compared with any state; a stale or odd stamp still applies
        (self.base / "pace.json").write_bytes(crlf({"max_lanes": 4}))
        for expect in ("2000-01-01T00:00:00Z", "0", "9999-12-31T23:59:59Z"):
            with self.subTest(expect=expect):
                self.req("pause", expect=expect)
                self.assertEqual(self.one()["result"], "applied")
                self.assertTrue(self.pause.exists())
                self.pause.unlink()
                self.req("set_lanes", n=2, expect=expect)
                self.assertEqual(self.one()["result"], "applied")
                self.assertEqual(json.loads((self.base / "pace.json").read_bytes())["max_lanes"], 2)
                (self.base / "pace.json").write_bytes(crlf({"max_lanes": 4}))

    def test_prio_applies_once_per_id(self):
        # acceptance 5b: a prio request moves the slice once; the same id never moves it again
        backlog = self.base / "backlog.json"
        for action, want in (("prio_up", ["A", "C", "B"]), ("prio_down", ["A", "C", "B"])):
            with self.subTest(action=action):
                backlog.write_bytes(crlf({"slices": [{"id": "A"}, {"id": "B"}, {"id": "C"}]}))
                rid = self.req(action, slice="C" if action == "prio_up" else "B")
                self.assertEqual(self.one()["result"], "applied")
                self.assertEqual([i for i, _ in self.order()], want)
                backlog.write_bytes(crlf({"slices": [{"id": "A"}, {"id": "B"}, {"id": "C"}]}))
                t = (NOW + 5) * 10**9
                os.utime(self.folder / f"{rid}.json", ns=(t, t))  # touched: still the same id
                self.assertEqual(self.tick(), [])
                self.assertEqual([i for i, _ in self.order()], ["A", "B", "C"])
                self.req(action, slice="C" if action == "prio_up" else "B")  # a new id moves it again
                self.assertEqual(self.one()["result"], "applied")
                self.assertEqual([i for i, _ in self.order()], want)

    def test_authority_never_changes(self):
        # acceptance 6a (B1): every action reaches only PAUSE, pace.max_lanes and backlog held/order
        pace0 = {"mode": "full_burn", "max_lanes": 4, "codex_max": 2, "opus_max": 3, "model": "opus"}
        (self.base / "pace.json").write_bytes(crlf(pace0))
        back0 = {"other": 1, "slices": [{"id": "A", "tier": "T2", "model": "opus", "approved": False},
                                        {"id": "B", "tier": "T1"}, {"id": "C", "tier": "T1"}]}
        (self.base / "backlog.json").write_bytes(crlf(back0))
        for rel in ("build/conveyor/breaker.json", "build/conveyor/lanes.json", "build/conveyor/approvals/A.ok",
                    "build/conveyor/key1", ".claude/settings.json", "talk/state/board.json"):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'{"sentinel": true}')
        before = self.snapshot(skip=("pace.json", "backlog.json"))
        for action, kw in (("pause", {}), ("resume", {}), ("set_lanes", {"n": 8}), ("set_lanes", {"n": 1}),
                           ("hold_slice", {"slice": "A"}), ("release_slice", {"slice": "A"}),
                           ("prio_up", {"slice": "C"}), ("prio_down", {"slice": "A"}), ("stop_slice", {"slice": "B"})):
            self.req(action, **kw)
        out = self.tick()
        self.assertEqual(len(out), 9)
        self.assertEqual({r["action"] for r in out}, ctl.conv_request.ACTIONS)
        after = self.snapshot(skip=("pace.json", "backlog.json", "ctl_seen.jsonl"))
        self.assertEqual(after, {k: v for k, v in before.items() if not k.endswith("ctl_seen.jsonl")})
        pace = json.loads((self.base / "pace.json").read_bytes())
        self.assertEqual({k: v for k, v in pace.items() if k != "max_lanes"},
                         {k: v for k, v in pace0.items() if k != "max_lanes"})
        back = json.loads((self.base / "backlog.json").read_bytes())
        strip = lambda s: {k: v for k, v in s.items() if k != "held"}  # noqa: E731
        self.assertEqual(back["other"], 1)
        self.assertEqual(sorted(map(json.dumps, map(strip, back["slices"]))),
                         sorted(map(json.dumps, back0["slices"])))

    def test_non_enum_actions_refused_off_board(self):
        # acceptance 6b: a word outside the action enum is refused by parse and never reaches the board
        before = self.snapshot()
        words = ("key1", "push", "breaker", "set_pace", "codex_max", "model", "tier", "api_lane", "approve",
                 "Pause", "pause ", "")
        for w in words:
            self.req(w)
        out = self.tick()
        self.assertEqual([(r["action"], r["result"], r["reason"]) for r in out], [(None, "refused", "action")] * len(words))
        self.assertEqual(ctl.receipts(self.root), [])
        self.assertEqual(conveyor_board._ctl_receipts(self.root), [])
        self.assertEqual({k: v for k, v in self.snapshot().items() if not k.endswith("ctl_seen.jsonl")}, before)


class StopSliceTests(unittest.TestCase):
    """CONVSTOPSLICE1: stop_slice goes to the stop(sid) callback; reducing, never gated."""
    setUp, req, tick, one = CtlTests.setUp, CtlTests.req, CtlTests.tick, CtlTests.one

    def stop_tick(self, stop, gates=None):
        return ctl.tick(self.root, NOW, gates or (lambda: dict(OPEN)), stop=stop)

    def test_without_callback_not_supported(self):
        self.req("stop_slice", slice="A")
        self.assertEqual(self.one()["reason"], "not_supported")

    def test_callback_words(self):
        seen = []
        for ret, want in ((None, ("applied", None)), ("not_running", ("refused", "not_running")),
                          ("not_stoppable", ("refused", "not_stoppable")), ("stop_failed", ("refused", "stop_failed"))):
            self.req("stop_slice", slice="A")
            out = self.stop_tick(lambda sid, r=ret: seen.append(sid) or r)
            self.assertEqual([(r["action"], r["result"], r["reason"]) for r in out], [("stop_slice", *want)], ret)
        self.assertEqual(seen, ["A"] * 4)

    def test_hostile_returns_and_raises_are_stop_failed(self):
        for v in adversarial.HOSTILE_TEXT + adversarial.HOSTILE_NUMBERS + (0, False, "", ["not_running"]):
            with self.subTest(v=repr(v)[:40]):
                self.req("stop_slice", slice="A")
                self.assertEqual(self.stop_tick(lambda sid, v=v: v)[0]["reason"], None if v is None else "stop_failed")
        for exc in (OSError("x"), ValueError("x"), RuntimeError("x"), KeyError("x")):
            self.req("stop_slice", slice="A")

            def boom(sid, e=exc):
                raise e
            self.assertEqual(self.stop_tick(boom)[0]["reason"], "stop_failed")

    def test_accepted_paused_by_other_breaker_usage_pace_never_gated(self):
        self.pause.write_text("bot: usage")
        for g in ({"breaker": True}, {"usage_hold": True, "usage": 99}, {"pace_closed": True}):
            gates = mock.Mock(return_value={**OPEN, **g})
            self.req("stop_slice", slice="A")
            r = self.stop_tick(lambda sid: None, gates=gates)[0]
            self.assertEqual((r["result"], r["reason"]), ("applied", None), g)
            gates.assert_not_called()
        self.assertEqual(self.pause.read_text(), "bot: usage")


if __name__ == "__main__":
    unittest.main()
