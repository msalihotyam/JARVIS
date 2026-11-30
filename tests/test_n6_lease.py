"""N6-08: single-owner lease with a fencing epoch (temp dirs and explicit clocks only)."""

import dataclasses
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from jarvis import n6_lease
from jarvis.n6_lease import HELD_ALL, Fenced, acquire, apply_event, live_slices, release, renew
from jarvis.n6_lease import Manager, Refused
from tests import adversarial

NOW = 1_000_000.0


class N6LeaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "n6" / "lease.json"
        # NEG: nothing in this module may open a database (data/jarvis.db least of all).
        patcher = mock.patch.object(sqlite3, "connect", side_effect=AssertionError("db opened"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_neg_two_managers_exactly_one_wins(self):
        a = acquire(self.path, "mgr-a", "S1", 60, NOW)
        b = acquire(self.path, "mgr-b", "S1", 60, NOW + 1)
        self.assertIsNotNone(a)
        self.assertIsNone(b)
        self.assertEqual(a.epoch, 1)
        self.assertEqual(json.loads(self.path.read_text())["owner"], "mgr-a")

    def test_neg_lock_held_elsewhere_refuses_acquire(self):
        with n6_lease._locked(self.path) as got:
            self.assertTrue(got)
            self.assertIsNone(acquire(self.path, "mgr-b", "S1", 60, NOW))
        self.assertFalse(self.path.exists())

    def test_neg_stale_epoch_write_refused(self):
        old = acquire(self.path, "mgr-a", "S1", 10, NOW)
        new = acquire(self.path, "mgr-b", "S1", 10, NOW + 11)
        self.assertEqual(new.epoch, old.epoch + 1)
        self.assertIsNone(renew(self.path, old, 10, NOW + 12))
        self.assertFalse(release(self.path, old, NOW + 12))
        with self.assertRaises(Fenced):
            apply_event(self.path, old, "ev-1", NOW + 12)
        self.assertFalse(n6_lease.check(self.path, old, NOW + 12))
        self.assertTrue(n6_lease.check(self.path, new, NOW + 12))
        self.assertEqual(json.loads(self.path.read_text())["owner"], "mgr-b")

    def test_neg_renew_never_shortens_the_expiry(self):
        # N6-HARD2 H2: a shorter, zero or negative ttl keeps the longer expiry already on file.
        lease = acquire(self.path, "mgr-a", "S1", 600, NOW)
        for ttl in (10, 0, -50):
            with self.subTest(ttl=ttl):
                got = renew(self.path, lease, ttl, NOW + 1)
                self.assertEqual(got.expires, NOW + 600)
                self.assertEqual(json.loads(self.path.read_text())["expires"], NOW + 600)
        self.assertEqual(renew(self.path, lease, 900, NOW + 1).expires, NOW + 901)

    def test_neg_renew_non_finite_ttl_refused_and_file_stays_readable(self):
        lease = acquire(self.path, "mgr-a", "S1", 60, NOW)
        for ttl in (float("inf"), float("nan"), float("-inf"), 10 ** 400):
            with self.subTest(ttl=ttl):
                self.assertIsNone(renew(self.path, lease, ttl, NOW + 1))
                self.assertEqual(live_slices(self.path, NOW + 1), frozenset({"S1"}))
                self.assertEqual(json.loads(self.path.read_text())["expires"], NOW + 60)

    def test_neg_event_replayed_twice_applies_once(self):
        lease = acquire(self.path, "mgr-a", "S1", 60, NOW)
        self.assertTrue(apply_event(self.path, lease, "ev-1", NOW + 1))
        self.assertFalse(apply_event(self.path, lease, "ev-1", NOW + 2))
        self.assertTrue(apply_event(self.path, lease, "ev-2", NOW + 3))
        lease = renew(self.path, lease, 60, NOW + 4)
        self.assertFalse(apply_event(self.path, lease, "ev-1", NOW + 5))
        self.assertEqual(json.loads(self.path.read_text())["applied"],
                         [[1, "ev-1"], [1, "ev-2"]])

    def test_neg_expired_lease_taken_with_higher_epoch(self):
        a = acquire(self.path, "mgr-a", "S1", 10, NOW)
        self.assertIsNone(acquire(self.path, "mgr-b", "S2", 10, NOW + 9))
        b = acquire(self.path, "mgr-b", "S2", 10, NOW + 10)
        self.assertEqual((b.owner, b.slice_id, b.epoch), ("mgr-b", "S2", a.epoch + 1))
        self.assertTrue(release(self.path, b, NOW + 11))
        c = acquire(self.path, "mgr-a", "S1", 10, NOW + 11)
        self.assertEqual(c.epoch, b.epoch + 1)
        self.assertEqual(live_slices(self.path, NOW + 12), frozenset({"S1"}))

    def test_neg_malformed_lease_file_is_held_all(self):
        bad = [b"{not json", b"[]", b"\xff\xfe",
               json.dumps({"epoch": True, "owner": "a", "slice_id": "S", "expires": 1.0,
                           "applied": []}).encode(),
               json.dumps({"epoch": 1, "owner": "a", "slice_id": "S", "applied": []}).encode(),
               b'{"epoch": 1, "owner": "a", "slice_id": "S", "expires": NaN, "applied": []}',
               json.dumps({"epoch": 1, "owner": "a", "slice_id": "S", "expires": 1.0,
                           "applied": [[1]]}).encode()]
        self.path.parent.mkdir(parents=True)
        for raw in bad:
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                self.assertIs(live_slices(self.path, NOW), HELD_ALL)
                self.assertIsNone(acquire(self.path, "mgr-a", "S1", 60, NOW))
                self.assertEqual(self.path.read_bytes(), raw)

    def test_neg_apply_event_with_pre_renew_lease_keeps_renewed_expiry(self):
        # N6-08FIX F2: writes keep the file's state, never the caller's stale Lease copy.
        old = acquire(self.path, "mgr-a", "S1", 60, 0)
        self.assertEqual(renew(self.path, old, 120, 50).expires, 170)
        self.assertTrue(apply_event(self.path, old, "ev-1", 55))
        self.assertEqual(json.loads(self.path.read_text())["expires"], 170)
        self.assertIsNone(acquire(self.path, "mgr-b", "S2", 60, 70))
        self.assertEqual(live_slices(self.path, 70), frozenset({"S1"}))
        self.assertTrue(release(self.path, old, 80))
        self.assertEqual(json.loads(self.path.read_text())["expires"], 80)

    def test_neg_absurd_expires_numbers_are_held_all(self):
        # N6-08FIX F5: overflowing / non-finite / bool expires and deep nesting never raise.
        tmpl = '{"epoch": 1, "owner": "a", "slice_id": "S", "expires": %s, "applied": []}'
        bad = [tmpl % ("1" + "0" * 400), tmpl % ("-1" + "0" * 400), tmpl % "1e400",
               tmpl % "Infinity", tmpl % "-Infinity", tmpl % "NaN",
               tmpl % '"inf"', tmpl % '"nan"', tmpl % "true", tmpl % "false",
               tmpl % "null", "[" * 100000 + "]" * 100000]
        self.path.parent.mkdir(parents=True)
        for raw in bad:
            with self.subTest(raw=raw[:60]):
                self.path.write_text(raw, encoding="utf-8")
                self.assertIs(live_slices(self.path, NOW), HELD_ALL)
                self.assertIsNone(acquire(self.path, "mgr-a", "S1", 60, NOW))
        # epoch + 1 past the int digit limit: acquire refuses instead of raising
        self.path.write_text(tmpl.replace('"epoch": 1', '"epoch": ' + "9" * 4300) % "1.0",
                             encoding="utf-8")
        self.assertIsNone(acquire(self.path, "mgr-a", "S1", 60, NOW))

    def test_neg_unreadable_lease_file_is_held_all(self):
        self.path.mkdir(parents=True)  # a directory where the file should be
        self.assertIs(live_slices(self.path, NOW), HELD_ALL)

    def test_no_file_is_no_lease_and_reading_creates_nothing(self):
        self.assertEqual(live_slices(self.path, NOW), frozenset())
        self.assertFalse(self.path.parent.exists())
        lease = acquire(self.path, "mgr-a", "S1", 60, NOW)
        self.assertEqual(live_slices(self.path, NOW + 59), frozenset({"S1"}))
        self.assertEqual(live_slices(self.path, NOW + 60), frozenset())
        self.assertTrue(release(self.path, lease, NOW + 1))
        self.assertEqual(live_slices(self.path, NOW + 2), frozenset())
        leftovers = [p for p in os.listdir(self.path.parent) if p.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    # N6GAPLEASE: pins for the MUTPRUNE2 survivors (all clocks explicit, no waits).
    # Not asserted: the OS lock byte offset / byte count (msvcrt vs fcntl differ, no portable probe).
    def _write_state(self, **over):
        state = {"epoch": 1, "owner": "o", "slice_id": "S1", "expires": NOW + 10, "applied": []}
        state.update(over)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(state), encoding="utf-8")

    def test_lease_is_immutable(self):
        lease = acquire(self.path, "mgr-a", "S1", 60, NOW)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            lease.epoch = 9  # type: ignore[misc]

    def test_acquire_creates_missing_nested_dirs(self):
        deep = self.path.parent / "x" / "y" / "lease.json"
        self.assertIsNotNone(acquire(deep, "mgr-a", "S1", 60, NOW))
        self.assertTrue(deep.is_file())

    def test_lock_is_released_with_the_unlock_call(self):
        with mock.patch.object(n6_lease, "_os_lock", wraps=n6_lease._os_lock) as spy:
            with n6_lease._locked(self.path) as got:
                self.assertTrue(got)
        self.assertEqual(len(spy.call_args_list), 2)
        self.assertFalse(spy.call_args_list[0].kwargs.get("unlock", False))
        self.assertIs(spy.call_args_list[1].kwargs.get("unlock"), True)

    def test_lock_not_acquired_skips_unlock(self):
        with mock.patch.object(n6_lease, "_os_lock", side_effect=OSError("busy")) as spy:
            with n6_lease._locked(self.path) as got:
                self.assertFalse(got)
        self.assertEqual(spy.call_count, 1)

    def test_epoch_zero_is_a_valid_lease_file(self):
        self._write_state(epoch=0)
        self.assertEqual(live_slices(self.path, NOW), frozenset({"S1"}))
        self._write_state(epoch=-1)
        self.assertIs(live_slices(self.path, NOW), HELD_ALL)

    def test_epoch_zero_file_acquires_as_epoch_one_once_expired(self):
        self._write_state(epoch=0)
        lease = acquire(self.path, "mgr-b", "S1", 10, NOW + 10)
        self.assertEqual(lease.epoch, 1)

    def test_expiry_equal_to_now_is_expired(self):
        lease = acquire(self.path, "mgr-a", "S1", 10, NOW)
        self.assertTrue(n6_lease.check(self.path, lease, NOW + 9))
        self.assertFalse(n6_lease.check(self.path, lease, NOW + 10))
        self.assertIsNone(renew(self.path, lease, 10, NOW + 10))
        self.assertFalse(release(self.path, lease, NOW + 10))
        with self.assertRaises(Fenced):
            apply_event(self.path, lease, "ev", NOW + 10)
        self.assertEqual(live_slices(self.path, NOW + 10), frozenset())

    def test_acquire_at_the_exact_expiry_of_the_old_lease_succeeds(self):
        acquire(self.path, "mgr-a", "S1", 10, NOW)
        self.assertIsNone(acquire(self.path, "mgr-b", "S1", 10, NOW + 9))
        self.assertEqual(acquire(self.path, "mgr-b", "S1", 10, NOW + 10).epoch, 2)

    def test_acquire_refuses_zero_or_negative_ttl_and_writes_nothing(self):
        for ttl in (0, -1):
            with self.subTest(ttl=ttl):
                self.assertIsNone(acquire(self.path, "mgr-a", "S1", ttl, NOW))
        self.assertFalse(self.path.exists())

    def test_acquire_refuses_non_finite_clock_or_ttl(self):
        nan, inf = float("nan"), float("inf")
        for now, ttl in ((nan, 10), (NOW, nan), (inf, 10), (NOW, inf)):
            with self.subTest(now=now, ttl=ttl):
                self.assertIsNone(acquire(self.path, "mgr-a", "S1", ttl, now))
        self.assertFalse(self.path.exists())

    def test_fenced_runs_write_only_for_the_live_lease(self):
        lease = acquire(self.path, "mgr-a", "S1", 10, NOW)
        calls = []
        self.assertTrue(n6_lease.fenced(self.path, lease, NOW + 1, lambda: calls.append(1)))
        self.assertEqual(calls, [1])
        self.assertFalse(n6_lease.fenced(self.path, lease, NOW + 10, lambda: calls.append(2)))
        stale = n6_lease.Lease("mgr-a", "S1", lease.epoch + 1, lease.expires)
        self.assertFalse(n6_lease.fenced(self.path, stale, NOW + 1, lambda: calls.append(3)))
        self.assertEqual(calls, [1])

    def test_lock_held_elsewhere_refuses_every_lease_operation(self):
        lease = acquire(self.path, "mgr-a", "S1", 100, NOW)
        calls = []
        with n6_lease._locked(self.path) as got:
            self.assertTrue(got)
            self.assertIsNone(renew(self.path, lease, 100, NOW + 1))
            self.assertFalse(release(self.path, lease, NOW + 1))
            with self.assertRaises(Fenced):
                apply_event(self.path, lease, "ev", NOW + 1)
            self.assertFalse(n6_lease.fenced(self.path, lease, NOW + 1, lambda: calls.append(1)))
        self.assertEqual(calls, [])
        self.assertTrue(n6_lease.check(self.path, lease, NOW + 1))
        self.assertTrue(release(self.path, lease, NOW + 1))

    def test_apply_event_write_failure_surfaces_as_fenced(self):
        lease = acquire(self.path, "mgr-a", "S1", 100, NOW)
        for exc in (OSError("disk"), ValueError("digits")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(n6_lease, "_write", side_effect=exc):
                    with self.assertRaises(Fenced):
                        apply_event(self.path, lease, "ev-1", NOW + 1)
        self.assertEqual(json.loads(self.path.read_text())["applied"], [])
        self.assertTrue(apply_event(self.path, lease, "ev-1", NOW + 1))

    def test_neg_module_names_no_database(self):
        src = Path(n6_lease.__file__).read_text(encoding="utf-8")
        self.assertNotIn("sqlite3", src)
        self.assertNotIn("jarvis.db", src)


class ManagerLeaseTest(unittest.TestCase):
    """N6LEASE2 (G08): generations, typed refusals, two racing managers (explicit clocks)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "n6" / "lease.json"
        patcher = mock.patch.object(sqlite3, "connect", side_effect=AssertionError("db opened"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_take_generation_grows_on_every_take(self):
        a, b = Manager(self.path, "mgr-a"), Manager(self.path, "mgr-b")
        self.assertEqual(a.take(10, NOW), 1)
        self.assertIs(a.release(NOW + 1), True)
        self.assertEqual(b.take(10, NOW + 2), 2)
        self.assertEqual(a.take(10, NOW + 13), 3)  # b's lease expired, never released
        self.assertEqual(json.loads(self.path.read_text())["epoch"], 3)

    def test_neg_paused_holder_resumes_after_takeover_write_refused(self):
        a, b = Manager(self.path, "mgr-a"), Manager(self.path, "mgr-b")
        self.assertEqual(a.take(10, NOW), 1)
        self.assertEqual(b.take(10, NOW + 11), 2)  # a paused past its expiry; b took over
        before = self.path.read_bytes()
        ran = []
        self.assertEqual(a.write(NOW + 12, lambda: ran.append("a")), Refused("stale_generation"))
        self.assertEqual(ran, [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIs(b.write(NOW + 12, lambda: ran.append("b")), True)
        self.assertEqual(ran, ["b"])

    def test_neg_only_holder_releases_stale_release_does_nothing(self):
        a, b = Manager(self.path, "mgr-a"), Manager(self.path, "mgr-b")
        self.assertEqual(a.take(10, NOW), 1)
        self.assertEqual(b.take(10, NOW + 11), 2)
        before = self.path.read_bytes()
        self.assertEqual(a.release(NOW + 12), Refused("stale_generation"))
        self.assertEqual(Manager(self.path, "mgr-b").release(NOW + 12), Refused("not_holder"))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIs(b.write(NOW + 12, lambda: None), True)
        self.assertIs(b.release(NOW + 12), True)
        self.assertEqual(b.release(NOW + 12), Refused("not_holder"))
        self.assertEqual(b.write(NOW + 12, lambda: None), Refused("not_holder"))

    def test_neg_two_instances_one_file_second_is_held(self):
        a, b = Manager(self.path, "mgr-a"), Manager(self.path, "mgr-b")
        self.assertEqual(a.take(60, NOW), 1)
        self.assertEqual(b.take(60, NOW + 1), Refused("held"))
        self.assertEqual(b.write(NOW + 1, lambda: None), Refused("not_holder"))
        self.assertEqual(a.write(NOW + 61, lambda: None), Refused("expired"))
        with n6_lease._locked(self.path) as got:  # the other process is mid-operation
            self.assertTrue(got)
            self.assertEqual(b.take(60, NOW + 100), Refused("held"))
        self.assertEqual(b.take(60, NOW + 100), 2)

        def boom():
            raise RuntimeError("caller write failed")
        self.assertEqual(b.write(NOW + 101, boom), Refused("write_failed"))

    def test_neg_fifty_rounds_racing_takers_never_two_holders(self):
        holders, peak, guard = [0], [0], threading.Lock()
        loser_done, real_write = [threading.Event()], n6_lease._write

        def held_write(*args):  # the taker inside the lock waits for the other's attempt: forced overlap
            loser_done[0].wait(120)
            real_write(*args)
        self.enterContext(mock.patch.object(n6_lease, "_write", held_write))
        for rnd in range(50):
            now = NOW + rnd * 100
            managers = [Manager(self.path, f"mgr-{i}") for i in range(2)]
            results = [None, None]
            barrier = threading.Barrier(2)
            loser_done[0] = threading.Event()

            def run(i, now=now, managers=managers, results=results, barrier=barrier, done=loser_done[0]):
                barrier.wait(120)
                results[i] = managers[i].take(30, now)
                if isinstance(results[i], int):
                    with guard:
                        holders[0] += 1
                        peak[0] = max(peak[0], holders[0])
                else:
                    done.set()
            threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(120)
            self.assertEqual([t.is_alive() for t in threads], [False, False])  # a timeout fails loudly here
            with self.subTest(round=rnd):
                self.assertEqual(sorted(results, key=repr), sorted([rnd + 1, Refused("held")], key=repr))
                self.assertEqual(holders[0], 1)
            winner = managers[results.index(rnd + 1)] if rnd + 1 in results else managers[0]
            self.assertIs(winner.release(now + 1), True)
            holders[0] = 0
        self.assertEqual(peak[0], 1)

    def test_neg_unreadable_lease_file_take_refused_typed(self):
        counter = iter(range(10_000))

        def file_with(raw):
            path = self.root / f"c{next(counter)}" / "lease.json"
            path.parent.mkdir(parents=True)
            if isinstance(raw, bytes):
                path.write_bytes(raw)
            else:
                path.write_text(raw, encoding="utf-8")
            return path

        def refused_unreadable(path):
            before = path.read_bytes() if path.is_file() else None
            self.assertEqual(Manager(path, "mgr-a").take(60, NOW), Refused("unreadable"))
            self.assertEqual(path.read_bytes() if path.is_file() else None, before)

        shaped = '{"epoch": %s, "owner": "o", "slice_id": "s", "expires": %s, "applied": []}'
        corpus = ["", "{", "null", "[]", '{"epoch": 1}', adversarial.deep_json(),
                  shaped % ("true", "1"), shaped % ("-1", "1"), shaped % ("1", "1e400"),
                  shaped % ("1", "NaN"), shaped % ("1", "1" + "0" * 400),
                  *adversarial.HOSTILE_JSON]
        adversarial.each(self, corpus, lambda raw: refused_unreadable(file_with(raw)))
        refused_unreadable(file_with(b"\xff\xfe\x00"))
        directory = self.root / "dir" / "lease.json"
        directory.mkdir(parents=True)
        refused_unreadable(directory)
        blocked = self.root / "file-parent"
        blocked.write_text("x", encoding="utf-8")
        self.assertEqual(Manager(blocked / "lease.json", "mgr-a").take(60, NOW), Refused("write_failed"))
        for ttl in (0, -1, float("nan"), float("inf"), None, "60"):
            with self.subTest(ttl=ttl):
                self.assertEqual(Manager(self.path, "mgr-a").take(ttl, NOW), Refused("bad_ttl"))
        self.assertFalse(self.path.exists())


    def test_neg_deleted_file_retake_same_owner_fences_old_manager(self):
        old, new = Manager(self.path, "n6"), Manager(self.path, "n6")
        self.assertEqual(old.take(10, NOW), 1)
        self.path.unlink()  # an operator "repair" restarts the epoch at 1
        self.assertEqual(new.take(10, NOW + 1), 1)
        before, ran = self.path.read_bytes(), []
        self.assertEqual(old.write(NOW + 2, lambda: ran.append("old")), Refused("not_holder"))
        self.assertEqual(old.release(NOW + 2), Refused("not_holder"))
        self.assertEqual((ran, self.path.read_bytes()), ([], before))
        self.assertIs(new.write(NOW + 2, lambda: ran.append("new")), True)

    def test_neg_hostile_now_and_owner_refused_typed_file_unchanged(self):
        m = Manager(self.path, "mgr-a")
        self.assertEqual(m.take(10, NOW), 1)
        before, ran = self.path.read_bytes(), []

        def check(now):
            self.assertEqual(m.write(now, lambda: ran.append(now)), Refused("bad_now"))
            self.assertEqual(m.release(now), Refused("bad_now"))
            self.assertEqual((ran, self.path.read_bytes()), ([], before))

        adversarial.each(self, (True, float("nan"), float("inf"), float("-inf"), -10**400, None, "1"), check)
        self.assertIs(m.release(NOW + 1), True)
        self.assertEqual(Manager(self.path, None).take(10, NOW + 2), Refused("bad_owner"))
        self.assertEqual(Manager(self.path, "x", 7).take(10, NOW + 2), Refused("bad_owner"))
        self.assertEqual(Manager(self.path, "mgr-b").take(10, NOW + 2), 2)  # file still valid
        self.assertFalse(Refused("held"))

    def test_neg_take_hostile_now_ttl_owner_refused_typed_never_raises(self):
        def take_refused(now, ttl, reason, owner="mgr-a", slice_id="manager"):
            self.assertEqual(Manager(self.path, owner, slice_id).take(ttl, now), Refused(reason))
            self.assertFalse(self.path.exists())

        bad = (True, False, Decimal("sNaN"), Decimal("NaN"), Decimal("1"), None, "1",
               float("nan"), float("inf"), float("-inf"), -10**400, 10**400)
        adversarial.each(self, bad, lambda now: take_refused(now, 10, "bad_now"))
        adversarial.each(self, bad, lambda ttl: take_refused(NOW, ttl, "bad_ttl"))
        adversarial.each(self, (0, -1, -0.0), lambda ttl: take_refused(NOW, ttl, "bad_ttl"))
        take_refused(1e308, 1e308, "bad_ttl")  # now + ttl overflows to inf

        class Str(str):
            pass
        for owner, slice_id in ((mock.Mock(spec=str), "s"), ("o", mock.Mock(spec=str)),
                                (Str("o"), "s"), ("o", Str("s")), (b"o", "s")):
            with self.subTest(owner=type(owner).__name__, slice_id=type(slice_id).__name__):
                take_refused(NOW, 10, "bad_owner", owner, slice_id)
        self.assertEqual(Manager(self.path, "mgr-a").take(10, NOW), 1)

    def test_manager_renew_keeps_its_lease_equal_to_the_file(self):
        a, b = Manager(self.path, "mgr-a"), Manager(self.path, "mgr-b")
        self.assertEqual(a.take(10, NOW), 1)
        self.assertIs(a.renew(30, NOW + 5), True)
        self.assertEqual(json.loads(self.path.read_text())["expires"], NOW + 35)
        self.assertIs(a.write(NOW + 20, lambda: None), True)  # past the first expiry
        self.assertEqual(b.take(10, NOW + 20), Refused("held"))
        before = self.path.read_bytes()
        for ttl in (0, -1, True, None, Decimal("sNaN"), float("inf")):
            with self.subTest(ttl=ttl):
                self.assertEqual(a.renew(ttl, NOW + 21), Refused("bad_ttl"))
        self.assertEqual(a.renew(10, Decimal("sNaN")), Refused("bad_now"))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(a.renew(10, NOW + 36), Refused("expired"))
        self.assertEqual(b.take(10, NOW + 36), 2)
        self.assertEqual(a.renew(10, NOW + 37), Refused("stale_generation"))
        self.assertEqual(b.renew(10, NOW + 37), True)

    def test_neg_hostile_metaclass_and_absorbed_ttl_refused_never_raise(self):
        class Meta(type):
            def __eq__(cls, other):
                raise RuntimeError("meta eq")
            __hash__ = type.__hash__

        class Hostile(metaclass=Meta):
            pass
        evil = Hostile()
        m = Manager(self.path, "mgr-a")
        # float(2**53 + 3) rounds up, so now + 0 used to pass "expires > now"
        for ttl, now in ((evil, NOW), (0, 2**53 + 3), (-0.0, 2**53 + 3), (-1, 2**53 + 3), (5e-324, NOW)):
            with self.subTest(ttl=repr(ttl), now=now):
                self.assertEqual(m.take(ttl, now), Refused("bad_ttl"))
        self.assertEqual(m.take(10, evil), Refused("bad_now"))
        self.assertFalse(self.path.exists())
        self.assertEqual(m.take(10, NOW), 1)
        before, ran = self.path.read_bytes(), []
        self.assertEqual(m.renew(evil, NOW + 1), Refused("bad_ttl"))
        self.assertEqual(m.write(evil, lambda: ran.append(1)), Refused("bad_now"))
        self.assertEqual(m.release(evil), Refused("bad_now"))
        self.assertEqual((ran, self.path.read_bytes()), ([], before))
        self.assertIs(m.release(NOW + 1), True)

    def test_neg_bad_path_refused_symlink_alias_shares_the_lock(self):
        class Fspath:
            def __fspath__(self):
                raise RuntimeError("fspath")
        for path in (None, 7, b"lease.json", Fspath()):
            with self.subTest(path=type(path).__name__):
                m = Manager(path, "mgr-a")
                self.assertEqual(
                    [m.take(10, NOW), m.renew(10, NOW), m.write(NOW, lambda: None), m.release(NOW)],
                    [Refused("bad_path")] * 4)
        self.assertEqual(Manager(self.path, "mgr-a").path, self.path.resolve())
        self.path.parent.mkdir(parents=True)
        alias = self.root / "alias.json"
        try:
            alias.symlink_to(self.path)
        except OSError:  # no symlink privilege on this machine: the resolve() equality above still holds
            return
        self.assertEqual(Manager(alias, "mgr-b").path, self.path.resolve())
        with n6_lease._locked(self.path.resolve()):
            self.assertEqual(Manager(alias, "mgr-b").take(10, NOW), Refused("held"))

    def test_neg_lock_close_oserror_after_replace_keeps_the_committed_take(self):
        real_close = os.close

        def close_then_fail(fd):
            real_close(fd)
            raise OSError("close failed")
        m = Manager(self.path, "mgr-a")
        with mock.patch.object(n6_lease.os, "close", close_then_fail):
            self.assertEqual(m.take(10, NOW), 1)
            self.assertIs(m.write(NOW + 1, lambda: None), True)
        self.assertEqual(json.loads(self.path.read_text())["epoch"], 1)


if __name__ == "__main__":
    unittest.main()
