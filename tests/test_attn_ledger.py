"""E3LEDGER1: the alert ledger on disk. Temp folders and fixed times only."""

import ast
import inspect
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import attn_ledger
from jarvis.attn_ledger import Refused, claim_step, daily, load, mark_seen, raise_alert, release_step
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

T0 = 1_800_000_000
DAY = 86400


class _Str(str):
    pass


class _BadPath:
    def __fspath__(self):
        raise RuntimeError("private words")


def rec(event="raised", **change):
    base = {"key": "job:1", "at": T0}
    if event == "raised":
        base.update(tier="A", replaces=None)
    elif event != "seen":
        base.update(step="ring", n=1)
    return {"event": event, **base, "mode": "shadow", **change}


def lines(*records):
    return b"".join(map(attn_ledger._line, records))


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.path = self.root / "alerts.jsonl"
        self.lock = self.root / "alerts.jsonl.lock"

    def ok(self, result):
        self.assertIs(result, True, result)

    def no(self, result, reason):
        self.assertEqual(result, Refused(reason))

    def alert(self, key="job:1"):
        alerts = load(self.path)
        self.assertIs(type(alerts), dict, alerts)
        return alerts[key]

    def all_refuse(self, reason):
        """Every function that opens the ledger gives this reason and leaves the bytes as they were."""
        before = self.path.read_bytes() if self.path.is_file() else None
        self.no(load(self.path), reason)
        self.no(raise_alert(self.path, "job:9", "A", T0), reason)
        self.no(claim_step(self.path, "job:1", "ring", 1, T0), reason)
        self.no(release_step(self.path, "job:1", "ring", 1, T0), reason)
        self.no(mark_seen(self.path, "job:1", T0), reason)
        self.assertEqual(self.path.read_bytes() if self.path.is_file() else None, before)


class InputTests(_Base):
    def test_neg_no_default_path(self):
        for fn in (load, raise_alert, claim_step, release_step, mark_seen):
            first = next(iter(inspect.signature(fn).parameters.values()))
            self.assertEqual((first.name, first.default), ("path", inspect.Parameter.empty))
            with self.assertRaises(TypeError):
                fn()
        tree = ast.parse(Path(attn_ledger.__file__).read_text(encoding="utf-8"))
        docs = {ast.get_docstring(n, clean=False) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))}
        words = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and type(n.value) is str]
        for word in words:
            if word not in docs:
                self.assertNotRegex(word, r"(?i)data|talk|\.jarvis|n6|kpi|home|appdata")

    def test_neg_bad_path_is_refused(self):
        bad = [None, 3, b"C:/x/a", "", "a.jsonl", "./a", "//host/share/a", _BadPath(), _Str(self.path), "C:/x\0y"]
        if os.name == "nt":
            bad += ["C:a", "/x/a", r"\\host\share\a", r"\\?\C:\a", f"{self.path}:s", f"{self.path}.", f"{self.path} ",
                    f"{self.path}\\"]
        with mock.patch.object(os.path, "realpath", side_effect=AssertionError("the disk was asked")):
            each(self, bad, lambda p: self.no(load(p), "bad_path"))
            each(self, bad, lambda p: self.no(raise_alert(p, "job:1", "A", T0), "bad_path"))

    def test_neg_bad_key_is_refused(self):
        bad = [*HOSTILE_TEXT, *HOSTILE_NUMBERS[:-2], None, "", " a", "a b", "a\n", "a/b", "é", "a" * 121, _Str("a"),
               [], {}]
        each(self, bad, lambda k: self.no(raise_alert(self.path, k, "A", T0), "bad_key"))
        each(self, bad, lambda k: self.no(mark_seen(self.path, k, T0), "bad_key"))
        each(self, [b for b in bad if b is not None],
             lambda k: self.no(raise_alert(self.path, "job:1", "A", T0, replaces=k), "bad_key"))
        self.assertEqual(list(self.root.iterdir()), [])
        self.ok(raise_alert(self.path, "a" * 120, "A", T0))

    def test_neg_bad_time_is_refused(self):
        bad = [*HOSTILE_NUMBERS, 0, -1, T0 * 1000, "now", [], 1e11]
        each(self, bad, lambda at: self.no(raise_alert(self.path, "job:1", "A", at), "bad_time"))
        each(self, bad, lambda at: self.no(daily({}, at, T0), "bad_time"))
        each(self, bad, lambda at: self.no(daily({}, T0, at), "bad_time"))
        self.no(daily({}, T0, T0), "bad_time")

    def test_neg_bad_tier_step_and_number_are_refused(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        each(self, ["", "a", "E", "AB", None, 1, [], _Str("A")],
             lambda t: self.no(raise_alert(self.path, "job:2", t, T0), "bad_tier"))
        for fn in (claim_step, release_step):
            each(self, ["", "Ring", "sms", None, 1, {}, _Str("ring")],
                 lambda s, fn=fn: self.no(fn(self.path, "job:1", s, 1, T0), "bad_step"))
            each(self, [*HOSTILE_NUMBERS, 0, -1, 1.0, 10000],
                 lambda n, fn=fn: self.no(fn(self.path, "job:1", "ring", n, T0), "bad_number"))

    def test_neg_daily_refuses_what_load_did_not_give(self):
        each(self, [None, [], Refused("x"), {"a": 1}, {"a": None}], lambda a: self.no(daily(a, 1, 2), "malformed"))
        odd = attn_ledger.Alert("a", "Z", T0)
        self.no(daily({"a": odd}, 1, 2), "internal_error")

    def test_every_line_is_in_shadow_mode(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(claim_step(self.path, "job:1", "voice", 1, T0))
        self.assertEqual({json.loads(x)["mode"] for x in self.path.read_text().splitlines()}, {"shadow"})
        for fn in (load, raise_alert, claim_step, release_step, mark_seen, daily):
            self.assertNotIn("mode", inspect.signature(fn).parameters)


class FileTests(_Base):
    def test_neg_broken_file_is_not_read_as_all_seen(self):
        good = lines(rec())
        bad = {
            "half line": good + lines(rec("seen"))[:-9], "no newline": good[:-1], "blank line": good + b"\n",
            "crlf": good.replace(b"\n", b"\r\n"), "spaces": json.dumps(rec()).encode() + b"\n", "zeros": good + b"\0" * 40,
            "not ascii": good + b'"\xff"\n', "bom": b"\xef\xbb\xbf" + good, "list": good + b"[]\n",
            "deep": deep_json().encode() + b"\n",
            "twice raised": good * 2, "seen before raised": lines(rec("seen")) + good,
            "step after seen": lines(rec(), rec("seen"), rec("step")),
            "released only": lines(rec(), rec("released")),
            "other mode": lines(rec(mode="live")), "no mode": lines({k: v for k, v in rec().items() if k != "mode"}),
            "more fields": lines(rec(text="x")), "other event": lines(rec(event="gone")),
            "event is a list": lines(rec(event=["raised"])),
            "bad key": lines(rec(key="a b")), "bad tier": lines(rec(tier="Z")), "bad time": lines(rec(at=True)),
            "key twice": good.replace(b'"key":"job:1"', b'"key":"job:1","key":"job:1"'),
        }
        bad.update({f"hostile {i}": good + text.encode() + b"\n" for i, text in enumerate(HOSTILE_JSON)})
        for name, raw in bad.items():
            with self.subTest(name):
                self.path.write_bytes(raw)
                self.all_refuse("corrupt_file")

    def test_neg_unreadable_file_is_not_read_as_empty(self):
        real = os.lstat
        with mock.patch.object(os, "lstat", side_effect=lambda p, **k: (_ for _ in ()).throw(PermissionError("x"))
                               if str(p).endswith(".jsonl") else real(p, **k)):
            self.no(load(self.path), "unreadable")  # no lock file yet: only lstat can tell
        self.path.mkdir()
        self.no(load(self.path), "unreadable")

    def test_neg_lost_lines_are_noticed(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        one = self.path.read_bytes()
        self.ok(raise_alert(self.path, "job:2", "A", T0))
        self.path.write_bytes(one)
        self.all_refuse("lost_lines")
        self.path.unlink()
        self.all_refuse("lost_lines")
        self.lock.write_bytes(b"12\n")
        self.all_refuse("corrupt_lock")

    def test_neg_size_caps(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        size = self.path.stat().st_size
        with mock.patch.object(attn_ledger, "MAX_BYTES", size):
            self.no(mark_seen(self.path, "job:1", T0), "store_full")
            self.assertEqual(self.alert().state, "open")
        with mock.patch.object(attn_ledger, "MAX_BYTES", size - 1):
            self.all_refuse("too_large")

    def test_neg_second_name_is_refused(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        os.link(self.path, self.root / "other")
        self.all_refuse("not_plain_file")
        (self.root / "other").unlink()
        os.link(self.lock, self.root / "other")
        self.all_refuse("not_plain_file")

    def test_neg_link_is_refused(self):
        real = os.path.realpath
        for end in (".jsonl", ".lock"):
            with self.subTest(end), mock.patch.object(
                    os.path, "realpath", side_effect=lambda p, end=end: real(p) + ("x" if p.endswith(end) else "")):
                self.all_refuse("not_plain_file")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_ledger_yet_is_empty_and_reading_makes_no_file(self):
        self.assertEqual(load(self.path), {})
        self.assertEqual(list(self.root.iterdir()), [])
        self.no(raise_alert(self.root / "none" / "a.jsonl", "job:1", "A", T0), "unreadable")

    def test_stopped_before_the_first_line_goes_on(self):
        self.lock.touch()
        self.assertEqual(load(self.path), {})
        self.ok(raise_alert(self.path, "job:1", "A", T0))

    def test_failed_size_note_does_not_undo_the_record(self):
        real, calls = os.fsync, []

        def second_fails(fd):
            calls.append(fd)
            if len(calls) == 2:
                raise OSError("disk")
            real(fd)
        with mock.patch.object(os, "fsync", side_effect=second_fails):
            self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(mark_seen(self.path, "job:1", T0 + 1))

    def test_no_handle_or_lock_is_left(self):
        opened, closed, real_open, real_close = [], [], os.open, os.close
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        os.link(self.lock, self.root / "other")
        with mock.patch.object(os, "open", side_effect=lambda *a: opened.append(real_open(*a)) or opened[-1]), \
                mock.patch.object(os, "close", side_effect=lambda fd: closed.append(fd) or real_close(fd)):
            self.no(mark_seen(self.path, "job:1", T0), "not_plain_file")
            (self.root / "other").unlink()
            with mock.patch.object(attn_ledger, "_read", side_effect=RuntimeError("private words")):
                self.no(mark_seen(self.path, "job:1", T0), "internal_error")
        self.assertEqual((len(opened), closed), (2, opened))
        self.ok(mark_seen(self.path, "job:1", T0))


class AlertTests(_Base):
    def test_neg_same_event_is_not_raised_twice(self):
        self.ok(raise_alert(self.path, "job:1", "B", T0))
        for tier, at in (("B", T0), ("A", T0 + DAY)):
            self.no(raise_alert(self.path, "job:1", tier, at), "already_raised")
        self.ok(mark_seen(self.path, "job:1", T0 + 5))
        self.no(raise_alert(self.path, "job:1", "B", T0 + 9), "already_raised")
        self.assertEqual(len(self.path.read_bytes().splitlines()), 2)

    def test_neg_unknown_alert_is_refused(self):
        self.no(mark_seen(self.path, "job:1", T0), "unknown_key")
        self.no(claim_step(self.path, "job:1", "ring", 1, T0), "unknown_key")
        self.no(release_step(self.path, "job:1", "ring", 1, T0), "not_claimed")
        self.no(raise_alert(self.path, "job:1", "A", T0, replaces="job:0"), "unknown_key")
        self.no(raise_alert(self.path, "job:1", "A", T0, replaces="job:1"), "unknown_key")
        self.assertEqual(load(self.path), {})

    def test_neg_closed_alert_takes_no_step(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(raise_alert(self.path, "job:2", "A", T0 + 1, replaces="job:1"))
        self.ok(mark_seen(self.path, "job:2", T0 + 2))
        for key, why in (("job:1", "already_replaced"), ("job:2", "already_seen")):
            self.no(claim_step(self.path, key, "voice", 1, T0 + 3), why)
            self.no(mark_seen(self.path, key, T0 + 3), why)
            self.no(raise_alert(self.path, "job:3", "A", T0 + 3, replaces=key), why)

    def test_neg_update_does_not_lower_an_urgent_alert(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.no(raise_alert(self.path, "job:2", "B", T0, replaces="job:1"), "lowers_urgent")
        self.assertEqual(self.alert().state, "open")
        self.ok(raise_alert(self.path, "job:3", "B", T0))
        self.ok(raise_alert(self.path, "job:4", "C", T0, replaces="job:3"))

    def test_seen_survives_restart(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0 + 1))
        self.ok(mark_seen(self.path, "job:1", T0 + 90.5))
        # the module keeps nothing between calls, so a new process knows just this file
        self.assertEqual([k for k, v in vars(attn_ledger).items()
                          if type(v) in (dict, list, set) and not k.startswith("__")], ["_FIELDS"])
        got = self.alert()
        self.assertEqual((got.state, got.closed_at, got.seen_after), ("seen", T0 + 90.5, 90.5))
        self.assertEqual(got.steps, {("ring", 1): T0 + 1})

    def test_update_replaces_old_alert(self):
        self.ok(raise_alert(self.path, "quota:80", "B", T0))
        self.ok(raise_alert(self.path, "quota:90", "A", T0 + 60, replaces="quota:80"))
        old, new = self.alert("quota:80"), self.alert("quota:90")
        self.assertEqual((old.state, old.replaced_by, old.closed_at, old.seen_after),
                         ("replaced", "quota:90", T0 + 60, None))
        self.assertEqual((new.state, new.replaces, new.tier), ("open", "quota:80", "A"))
        self.assertEqual(len(self.path.read_bytes().splitlines()), 2)  # one line does both: no half update

    def test_open_or_set_back_clock_has_no_seen_time(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.assertIsNone(self.alert().seen_after)
        self.ok(mark_seen(self.path, "job:1", T0 - 60))  # he did see it, so this is not refused
        self.assertEqual((self.alert().state, self.alert().seen_after), ("seen", None))
        got = daily(load(self.path), T0 - DAY, T0 + DAY)
        self.assertEqual((got["seen"]["A"], got["seen_after"]["A"]), (1, []))

    def test_daily_counts_and_time_until_seen(self):
        for key, tier, at in (("a", "A", T0 - 1), ("b", "A", T0), ("c", "C", T0 + DAY - 1), ("d", "C", T0 + DAY)):
            self.ok(raise_alert(self.path, key, tier, at))
        self.ok(raise_alert(self.path, "e", "D", T0 + 7, replaces="c"))
        for step, n, at in (("ring", 1, T0), ("voice", 1, T0 + 5), ("voice", 2, T0 + 9), ("toast", 1, T0 + DAY)):
            self.ok(claim_step(self.path, "a", step, n, at))
        self.ok(release_step(self.path, "a", "voice", 2, T0 + 10))
        self.ok(mark_seen(self.path, "a", T0 + 19))
        self.ok(mark_seen(self.path, "b", T0 + DAY))
        got = daily(load(self.path), T0, T0 + DAY)
        zero = {"ring": 0, "toast": 0, "telegram": 0, "voice": 0}
        self.assertEqual(got, {
            "raised": {"A": 1, "B": 0, "C": 1, "D": 1}, "seen": {"A": 1, "B": 0, "C": 0, "D": 0},
            "replaced": {"A": 0, "B": 0, "C": 1, "D": 0},
            "steps": {"A": {**zero, "ring": 1, "voice": 1}, "B": zero, "C": zero, "D": zero},
            "seen_after": {"A": [20], "B": [], "C": [], "D": []}})

    def test_three_days_of_real_use(self):
        """The silent trial as a file: 40 alerts a day and an urgent one that repeats every 5 minutes, unseen."""
        records = [rec(key="disk:full")]
        records += [rec("step", key="disk:full", step="voice", n=n, at=T0 + 300 * n) for n in range(1, 865)]
        for i in range(120):
            key, at = f"job:E3LEDGER1:{i}", T0 + 2000 * i + 0.25
            records += [rec(key=key, tier="C", at=at), rec("step", key=key, at=at),
                        rec("seen", key=key, at=at + 60)]
        self.path.write_bytes(lines(*records))
        self.assertLess(self.path.stat().st_size * 30, attn_ledger.MAX_BYTES * 2)  # about a month fits
        got = daily(load(self.path), T0, T0 + DAY)
        self.assertEqual((got["steps"]["A"]["voice"], got["raised"]["C"], got["seen_after"]["C"]),
                         (287, 44, [60.0] * 44))
        self.ok(claim_step(self.path, "disk:full", "voice", 865, T0 + 3 * DAY))


class OnceTests(_Base):
    def setUp(self):
        super().setUp()
        self.ok(raise_alert(self.path, "job:1", "A", T0))

    def claim(self):
        return claim_step(self.path, "job:1", "voice", 1, T0 + 1)

    def test_neg_step_is_claimed_once(self):
        self.ok(self.claim())
        self.no(self.claim(), "already_claimed")
        self.ok(claim_step(self.path, "job:1", "voice", 2, T0 + 1))
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0 + 1))

    def test_neg_second_caller_between_check_and_write(self):
        real, second = attn_ledger._append, []

        def late(*args):
            second.append(self.claim())
            real(*args)
        with mock.patch.object(attn_ledger, "_WAIT_S", 0), mock.patch.object(attn_ledger, "_append", late):
            self.ok(self.claim())
        self.assertEqual(second, [Refused("locked")])
        self.no(self.claim(), "already_claimed")

    def test_neg_many_callers_one_claim(self):
        got = []
        with mock.patch.object(attn_ledger, "_WAIT_S", 120):
            threads = [threading.Thread(target=lambda: got.append(self.claim())) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(sorted(map(repr, got)), sorted([repr(Refused("already_claimed"))] * 7 + ["True"]))

    def test_neg_store_that_raises_after_the_write_keeps_the_claim(self):
        for n, error in ((1, OSError("disk")), (2, RuntimeError("private words"))):
            with self.subTest(n), mock.patch.object(os, "fsync", side_effect=error):
                self.no(claim_step(self.path, "job:1", "voice", n, T0), "unknown")
            self.no(claim_step(self.path, "job:1", "voice", n, T0), "already_claimed")

    def test_neg_half_write_is_taken_back(self):
        real, before = os.write, self.path.read_bytes()

        def half(fd, data):
            real(fd, data[:20])
            return 20

        def half_then_error(fd, data):
            real(fd, data[:20])
            raise OSError("disk full")
        for fake in (half, half_then_error):
            with self.subTest(fake.__name__), mock.patch.object(os, "write", side_effect=fake):
                self.no(self.claim(), "write_failed")
            self.assertEqual(self.path.read_bytes(), before)
        self.ok(self.claim())

    def test_neg_half_write_that_stays_is_unknown(self):
        real = os.write
        with mock.patch.object(os, "write", side_effect=lambda fd, data: real(fd, data[:20])), \
                mock.patch.object(os, "ftruncate", side_effect=OSError("disk")):
            self.no(self.claim(), "unknown")
        self.no(load(self.path), "corrupt_file")

    def test_released_step_can_be_claimed_again(self):
        self.ok(self.claim())
        self.ok(release_step(self.path, "job:1", "voice", 1, T0 + 2))
        self.no(release_step(self.path, "job:1", "voice", 1, T0 + 2), "not_claimed")
        self.ok(self.claim())
        self.ok(mark_seen(self.path, "job:1", T0 + 3))
        self.ok(release_step(self.path, "job:1", "voice", 1, T0 + 4))  # a late answer, after he saw it
        self.assertEqual((self.alert().state, self.alert().steps), ("seen", {}))


if __name__ == "__main__":
    unittest.main()
