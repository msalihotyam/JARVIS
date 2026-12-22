"""N6CLAIMTICK1: Conveyor.n6_limited starts a tick at once when the open claim was answered, when its
lane has finished and once after the settle, and settles with the switch off (temp root, fake clock)."""
import contextlib
import json
import unittest
from unittest import mock

from tests import test_conveyor as tc
from tests.test_n6_limited_run import _sit, lr, write_signed

conveyor = tc.conveyor
S = conveyor.N6_LIMITED_S


class _Tick(tc.Base):
    def setUp(self):
        super().setUp()
        self.n6 = self.root / "build" / "n6"
        self.n6.mkdir(parents=True, exist_ok=True)
        self.switch(True)
        self.c.n6_limited()  # the tick that makes the claim
        self.assertEqual(self.ticks(), 1)
        self.end()

    def switch(self, on):
        if on:
            write_signed(self.n6)
        else:
            for p in self.n6.glob("LIMITED_ON*"):
                p.unlink()
            self.assertFalse(conveyor.n6_limited_on(self.root))

    def ticks(self):
        return len(self.ledger_procs)

    def end(self, rc=0):
        self.ledger_procs[-1].rc = rc

    def calls(self, n=3):
        """n loop passes 15 s apart, each started tick ends before the next one; new ticks."""
        before = self.ticks()
        for _ in range(n):
            self.t += 15
            self.c.n6_limited()
            self.end()
        return self.ticks() - before

    def claim(self, epoch=4, sid="A-1"):
        (self.n6 / "claim.json").write_text(json.dumps(
            {"owner": "n6", "slice_id": sid, "epoch": epoch, "expires": self.t + 900}), encoding="utf-8")

    def answer(self, state="started", epoch=4, sid="A-1"):
        (self.n6 / "claim_result.json").write_text(json.dumps(
            {"epoch": epoch, "slice_id": sid, "state": state, "reason": ""}), encoding="utf-8")

    def lane(self, finished=True, sid="A-1"):
        self.c.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.c.state_file.write_text(json.dumps({sid: {"finished": finished}}), encoding="utf-8")

    def settle(self):
        for name in ("claim.json", "claim_result.json"):
            (self.n6 / name).unlink(missing_ok=True)

    def restart(self):
        self.c.n6_lim_proc, self.c.n6_lim_ts = None, None

    @property
    def mark(self):
        return self.base / "n6_early.json"

    def errors(self):
        return [e.get("error") for e in self.events() if e["event"] == "n6_limited"]


class TestN6EarlyTick(_Tick):
    def test_answered_early_tick_exactly_once(self):
        self.claim()
        self.answer("started")
        self.lane(finished=False)
        self.t += 15
        self.c.n6_limited()  # reaps the claiming tick and starts the next in the same call
        self.assertEqual(self.ticks(), 2)
        self.end()
        self.assertEqual(self.calls(10), 0)
        self.t += S
        self.assertEqual(self.calls(1), 1)  # the claim stays: the normal rhythm goes on
        self.assertEqual(self.errors(), [])

    def test_refused_early_tick_exactly_once_and_none_after_its_settle(self):
        self.claim()
        self.answer("refused")
        self.assertEqual(self.calls(10), 1)
        self.settle()
        self.assertEqual(self.calls(), 0)

    def test_not_answered_no_early_tick(self):
        self.claim()
        self.assertEqual(self.calls(10), 0)

    def test_answer_for_another_claim_no_early_tick(self):
        self.claim()
        for kw in ({"epoch": 3}, {"sid": "B-1"}, {"state": "maybe"}, {"state": None}, {"state": ["started"]},
                   {"epoch": 4.0}, {"epoch": "4"}):
            with self.subTest(kw=kw):
                self.answer(**kw)
                self.assertEqual(self.calls(1), 0)

    def test_wrong_typed_claim_no_early_tick(self):
        for epoch, sid in ((True, "A-1"), (1.0, "A-1"), (None, "A-1"), (1, 7), (1, None)):
            with self.subTest(epoch=epoch, sid=sid):
                self.claim(epoch, sid)
                self.answer(epoch=1, sid=sid)
                self.assertEqual(self.calls(1), 0)

    def test_new_claim_gets_its_own_early_tick(self):
        self.claim()
        self.answer("refused")
        self.assertEqual(self.calls(), 1)
        self.claim(5)  # its answer is still the old one
        self.assertEqual(self.calls(), 0)
        self.answer("refused", 5)
        self.assertEqual(self.calls(), 1)

    def test_lane_finished_once_then_settled_once_more_then_the_window(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.assertEqual(self.calls(), 1)  # the answer
        self.lane()
        self.assertEqual(self.calls(10), 1)  # finished, also when the claim stays
        key = [4, "A-1", "started"]
        self.assertEqual(self.c.n6_early({"epoch": 4, "slice_id": "A-1"}), (key, None))
        self.settle()
        self.assertEqual(self.c.n6_early(None), (key, "settled"))
        self.assertEqual(self.calls(1), 1)  # the pick
        self.assertEqual(self.c.n6_early(None), (None, None))
        self.assertEqual(self.calls(19), 0)
        self.assertEqual(self.calls(1), 1)  # 300 s after the pick

    def test_finished_lane_of_a_refused_claim_or_another_slice_no_early_tick(self):
        self.claim()
        self.answer("refused")
        self.lane()
        self.assertEqual(self.calls(), 1)  # the answer only
        self.claim(5)
        self.answer(epoch=5)
        self.lane(finished=False)
        self.assertEqual(self.calls(), 1)
        self.lane(sid="B-1")
        self.assertEqual(self.calls(), 0)

    def test_crashed_early_tick_is_an_event_and_not_repeated(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.t += 15
        self.c.n6_limited()
        self.end(3)
        self.assertEqual(self.calls(), 0)
        self.assertEqual(self.errors(), ["exit 3"])


class TestN6EarlySwitchAndKeeps(_Tick):
    def test_switch_off_open_claim_ticks_in_the_window_and_early(self):
        self.switch(False)
        self.claim()
        self.assertEqual(self.calls(3), 0)
        self.t += S
        self.assertEqual(self.calls(1), 1)
        self.answer()
        self.lane(finished=False)
        self.assertEqual(self.calls(3), 1)
        self.lane()
        self.assertEqual(self.calls(3), 1)

    def test_switch_off_no_claim_no_tick(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.assertEqual(self.calls(1), 1)
        self.settle()
        self.switch(False)  # "settled" is open, but a pick needs the switch
        self.t += 10 * S
        self.assertEqual(self.calls(), 0)

    def test_pause_no_early_tick_and_nothing_used_up(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        (self.base / "PAUSE").write_text("", encoding="utf-8")
        self.assertEqual(self.calls(), 0)
        self.assertFalse(self.mark.exists())
        (self.base / "PAUSE").unlink()
        self.assertEqual(self.calls(), 1)

    def test_running_tick_no_second_one(self):
        self.ledger_procs[-1].rc = None
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.t += 15
        self.c.n6_limited()
        self.assertEqual(self.ticks(), 1)
        self.t += conveyor.N6_TIMEOUT_S
        self.c.n6_limited()  # killed; this call starts nothing
        self.assertTrue(self.ledger_procs[0].killed)
        self.assertEqual(self.ticks(), 1)
        self.assertEqual(self.errors(), [f"killed after {conveyor.N6_TIMEOUT_S}s"])

    def test_own_manager_lease_released_before_an_early_tick(self):
        mgr = mock.Mock(lease=object())
        mgr.release.side_effect = lambda now: self.assertEqual(self.ticks(), 1)
        self.claim()
        self.answer()
        self.lane(finished=False)
        with mock.patch.object(self.c, "mgr", mgr):
            self.assertEqual(self.calls(1), 1)
        mgr.release.assert_called_once()

    def test_restart_costs_one_normal_tick_and_no_second_early_one(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.assertEqual(self.calls(), 1)
        self.restart()
        self.assertEqual(self.calls(), 1)  # the normal one: no start time is known
        self.lane()
        self.restart()
        self.assertEqual(self.calls(), 1)  # "finished" is that first tick, no other follows
        self.settle()
        self.restart()
        self.assertEqual(self.calls(), 1)


class TestN6EarlyBadFiles(_Tick):
    BAD = (b"{", b"\xff\xfe{}", b"[]", b"null", b"7", b"", b"{}", b"[" * 60000)

    def bad(self, path, good):
        """Every bad form of path gives no early tick; the good one does."""
        for raw in (*self.BAD, good + b" " * conveyor.N6_CLAIM_MAX_BYTES):
            with self.subTest(file=path.name, raw=raw[:12]):
                path.write_bytes(raw)
                self.assertEqual(self.calls(2), 0)
        path.unlink()
        path.mkdir()
        self.assertEqual(self.calls(2), 0)
        path.rmdir()
        self.assertEqual(self.errors(), [])
        self.c.n6_lim_ts = self.t
        path.write_bytes(good)
        self.assertEqual(self.calls(2), 1)

    def test_unreadable_claim_no_early_tick(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.c.n6_lim_ts = self.t + 10 ** 6  # the window stays shut for the many calls
        self.bad(self.n6 / "claim.json", (self.n6 / "claim.json").read_bytes())

    def test_unreadable_result_no_early_tick(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.c.n6_lim_ts = self.t + 10 ** 6
        self.bad(self.n6 / "claim_result.json", (self.n6 / "claim_result.json").read_bytes())

    def test_unreadable_lanes_no_early_tick(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.assertEqual(self.calls(1), 1)
        self.lane()
        self.c.n6_lim_ts = self.t + 10 ** 6
        with mock.patch.object(conveyor, "N6_LANES_MAX_BYTES", conveyor.N6_CLAIM_MAX_BYTES):
            self.bad(self.c.state_file, self.c.state_file.read_bytes())

    def test_odd_lane_entry_no_early_tick(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.assertEqual(self.calls(1), 1)
        for lane in (None, [1], "finished", 1, {}):
            with self.subTest(lane=lane):
                self.c.state_file.write_text(json.dumps({"A-1": lane}), encoding="utf-8")
                self.assertEqual(self.calls(1), 0)
        self.assertEqual(self.errors(), [])

    def test_started_answer_unreadable_lanes_no_early_tick(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        self.c.n6_lim_ts = self.t + 10 ** 6
        with mock.patch.object(conveyor, "N6_LANES_MAX_BYTES", conveyor.N6_CLAIM_MAX_BYTES):
            self.bad(self.c.state_file, self.c.state_file.read_bytes())

    def test_started_answer_without_an_entry_waits_and_uses_nothing_up(self):
        self.claim()
        self.answer()
        self.assertFalse(self.c.state_file.exists())
        self.assertEqual(self.calls(2), 0)
        for lanes in ({"A-1": None}, {"A-1": [1]}, {"A-1": "working"}, {"A-1": 1}, {"A-1": True},
                      {"a-1": {}}, {"A-1 ": {}}, {"B-1": {"finished": False}}):
            with self.subTest(lanes=lanes):
                self.c.state_file.write_text(json.dumps(lanes), encoding="utf-8")
                self.assertEqual(self.calls(1), 0)
        self.assertFalse(self.mark.exists())
        self.assertEqual(self.errors(), [])
        self.t += S
        self.assertEqual(self.calls(2), 1)  # the normal rhythm goes on and uses nothing up either
        self.assertFalse(self.mark.exists())
        self.lane(finished=False)
        self.assertEqual(self.calls(), 1)

    def test_refused_answer_needs_no_lanes_entry(self):
        self.claim()
        self.answer("refused")
        self.c.state_file.write_bytes(b"{")
        self.c.lanes_unsaved = {}
        self.assertEqual(self.calls(), 1)

    def test_unsaved_lanes_no_early_tick_from_the_older_entry(self):
        self.claim()
        self.answer()
        self.lane()  # an earlier, stopped lane of the same slice: finished on disk
        self.c.lanes_unsaved = {"A-1": {"finished": False}}
        self.assertEqual(self.calls(), 0)
        self.assertFalse(self.mark.exists())
        self.c.lanes_unsaved = None
        self.lane(finished=False)
        self.assertEqual(self.calls(), 1)
        self.lane()
        self.c.lanes_unsaved = {"A-1": {"finished": False}}
        self.assertEqual(self.calls(), 0)
        self.c.lanes_unsaved = None
        self.assertEqual(self.calls(), 1)

    def test_unreadable_claim_with_the_switch_off_is_present(self):
        self.switch(False)
        (self.n6 / "claim.json").write_bytes(b"{")
        self.assertEqual(self.calls(2), 0)
        self.t += S
        self.assertEqual(self.calls(2), 1)

    def test_damaged_mark_no_early_tick_until_a_normal_one_has_replaced_it(self):
        self.claim()
        self.answer()
        self.lane(finished=False)
        for raw in (*self.BAD, b'{"claim": [4, "A-1"], "used": []}', b'{"claim": [4, "A-1", "started"]}',
                    b'{"claim": "abc", "used": []}'):
            with self.subTest(raw=raw[:30]):
                self.mark.write_bytes(raw)
                self.c.n6_lim_ts = self.t
                self.assertEqual(self.calls(2), 0)
        self.assertEqual(self.errors(), [])
        self.t += S
        self.assertEqual(self.calls(4), 1)  # the normal tick, no early one for this claim after it
        self.lane()
        self.assertEqual(self.calls(2), 0)
        self.claim(5)
        self.answer("refused", 5)
        self.assertEqual(self.calls(2), 1)

    def test_damaged_mark_without_a_claim_is_replaced_and_with_an_unread_answer_kept(self):
        self.claim()  # not answered
        self.mark.write_bytes(b"{")
        self.t += S
        self.assertEqual(self.calls(1), 1)
        self.assertEqual(self.mark.read_bytes(), b"{")
        self.settle()
        self.t += S
        self.assertEqual(self.calls(2), 1)
        self.claim(5)
        self.answer("started", 5)
        self.lane(finished=False)
        self.assertEqual(self.calls(2), 1)


class TestN6EarlyReserve(_Tick):
    def setUp(self):
        super().setUp()
        self.claim()
        self.answer()
        self.lane(finished=False)

    def test_mark_is_on_disk_before_the_tick_starts(self):
        seen = []
        real = self.c.popen
        self.c.popen = lambda *a, **k: (seen.append(json.loads(self.mark.read_text(encoding="utf-8"))),
                                        real(*a, **k))[1]
        self.assertEqual(self.calls(1), 1)
        self.assertEqual(seen, [{"claim": [4, "A-1", "started"], "used": ["answered"]}])

    def test_mark_not_written_no_early_tick(self):
        with mock.patch.object(self.c, "write_atomic", return_value=False):
            self.assertEqual(self.calls(), 0)
        with mock.patch.object(self.c, "write_atomic", side_effect=OSError("disk")):
            self.assertEqual(self.calls(), 0)
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.calls(), 1)

    def test_store_that_raises_after_the_write_keeps_the_mark(self):
        real = self.c.write_atomic

        def boom(path, text):
            real(path, text)
            raise OSError("after")
        with mock.patch.object(self.c, "write_atomic", boom):
            self.assertEqual(self.calls(1), 0)
        self.assertEqual(self.calls(), 0)  # nobody knows: not once more

    def test_start_that_raises_keeps_the_mark(self):
        self.fake_popen_error = OSError("no")
        self.assertEqual(self.calls(1), 0)
        self.fake_popen_error = None
        self.assertEqual(self.calls(), 0)
        self.assertEqual(len(self.errors()), 1)

    def test_lock_held_by_another_no_early_tick(self):
        with mock.patch.object(conveyor.time, "sleep"), conveyor.file_lock(self.base / "n6_early.lock"):
            self.assertEqual(self.calls(1), 0)
        self.assertEqual(self.calls(1), 1)

    def between(self, act):
        """act() runs between the check and the reservation of the next call; the new ticks."""
        real = self.c.n6_early_take

        def late(key, kind):
            act()
            return real(key, kind)
        with mock.patch.object(self.c, "n6_early_take", late):
            return self.calls(1)

    def test_second_caller_between_check_and_reservation_gets_the_only_one(self):
        won = []
        take = self.c.n6_early_take
        self.assertEqual(self.between(lambda: won.append(take([4, "A-1", "started"], "answered"))), 0)
        self.assertEqual(won, [True])

    def test_mark_of_a_newer_claim_is_not_overwritten_by_a_late_settled(self):
        self.assertEqual(self.calls(1), 1)
        self.settle()
        newer = {"claim": [5, "B-1", "refused"], "used": ["answered"]}
        self.assertEqual(self.between(lambda: self.mark.write_text(json.dumps(newer), encoding="utf-8")), 0)
        self.assertEqual(json.loads(self.mark.read_text(encoding="utf-8")), newer)

    def test_mark_damaged_between_check_and_reservation_no_early_tick(self):
        self.assertEqual(self.between(lambda: self.mark.write_bytes(b"{")), 0)
        self.assertEqual(self.mark.read_bytes(), b"{")


class TestN6StartNotSaved(tc.Base):
    """The real claim-start pass and the real tick while another process holds lanes.json open."""

    def start_pass(self, stopped=None):
        self.backlog({"id": "A-1", "tier": "T1", "n6": True})
        self.n6 = self.root / "build" / "n6"
        self.n6.mkdir(parents=True, exist_ok=True)
        write_signed(self.n6)
        self.c.lease = conveyor.n6_manager
        self.ports = lr.Ports(now=lambda: self.t, verify=lambda sha: True, tier=lambda s: "T1",
                              situation=lambda sid: _sit(), run=lambda sid, lease: lr.write_claim(self.n6, lease),
                              ttl_s=900.0)
        self.notes = []
        self.turn()  # makes the claim
        self.assertTrue((self.n6 / "claim.json").exists())
        if stopped:
            self.c.state_file.write_text(json.dumps({"A-1": stopped}), encoding="utf-8")
        real = conveyor.os.replace

        def held(src, dst):
            if str(dst) == str(self.c.state_file):
                raise PermissionError(13, "open in another process")
            return real(src, dst)
        with mock.patch.object(conveyor.os, "replace", held), mock.patch.object(conveyor.time, "sleep"):
            self.turn()
        self.assertEqual(self.fake.bg_names(), ["A-1"])  # the lane runs
        res = json.loads((self.n6 / "claim_result.json").read_text(encoding="utf-8"))
        self.assertEqual(res["state"], "started")

    def turn(self):
        """One loop pass, then the started tick runs to its end; True = a tick was started."""
        self.t += 15
        self.c.pass_once()
        before = len(self.ledger_procs)
        self.c.n6_limited()
        if len(self.ledger_procs) == before:
            return False
        self.notes += lr.tick(self.root, self.ports) or []
        self.ledger_procs[-1].rc = 0
        return True

    def check_waits_then_one(self):
        self.assertEqual(len(self.ledger_procs), 1)  # only the claiming tick
        self.assertFalse((self.base / "n6_early.json").exists())
        self.assertTrue((self.n6 / "claim.json").exists())
        self.assertTrue(self.turn())  # this pass saved the entry
        self.assertIs(type(json.loads(self.c.state_file.read_text(encoding="utf-8"))["A-1"]), dict)
        self.assertFalse(self.turn())
        self.assertTrue((self.n6 / "claim.json").exists())  # running, not settled
        self.assertIn("A-1: running", self.notes)
        self.assertNotIn("BLOCKED", " ".join(self.notes))
        self.assertFalse((self.n6 / "breaker.json").exists())

    def test_running_lane_is_not_recorded_as_gone(self):
        self.start_pass()
        self.check_waits_then_one()

    def test_restarted_lane_is_not_settled_by_its_stopped_entry(self):
        self.start_pass({"id": "old00001", "finished": True, "status": "BLOCKED", "slice": True,
                         "window_stopped": int(self.t) - 60})
        self.check_waits_then_one()


class TestN6LeaseHoldPasses(tc.Base):
    """The real claim, answer and settle: how many 15 s passes stop at lease_n6_claim."""

    def held(self, early):
        self.backlog({"id": "A-1", "tier": "T1", "n6": True})
        n6 = self.root / "build" / "n6"
        n6.mkdir(parents=True, exist_ok=True)
        write_signed(n6)
        self.c.lease = conveyor.n6_manager
        ports = lr.Ports(now=lambda: self.t, verify=lambda sha: True, tier=lambda s: "T1",
                         situation=lambda sid: _sit(), run=lambda sid, lease: lr.write_claim(n6, lease),
                         ttl_s=900.0)
        off = contextlib.nullcontext() if early else mock.patch.object(self.c, "n6_early", return_value=(None, None))
        passes = 0
        with off:
            for _ in range(40):
                self.c.pass_once()
                passes += self.c.lease_hold == conveyor.LEASE_CLAIM
                self.c.n6_limited()
                if self.ledger_procs and self.ledger_procs[-1].rc is None:
                    lr.tick(self.root, ports)
                    self.ledger_procs[-1].rc = 0
                self.t += 15
        self.assertEqual(self.fake.bg_names(), ["A-1"])
        return passes

    def test_hold_with_the_early_tick(self):
        self.assertEqual(self.held(True), 1)

    def test_hold_with_the_window_only(self):
        self.assertEqual(self.held(False), S // 15)


if __name__ == "__main__":
    unittest.main()
