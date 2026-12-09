"""CTLIDEMP1: a control request is applied at most once, even across a crash (scripts/conveyor_ctl.py)."""
import builtins
import io
import json
import os
import shutil
import socket
import stat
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
from jarvis import conv_request  # noqa: E402
from jarvis.face import conv_receipts  # noqa: E402
from tests import adversarial  # noqa: E402

NOW = 1_800_000_000  # injected clock: tick never reads the wall clock
OPEN = {"breaker": False, "usage": 10, "usage_hold": False, "pace_closed": False}
LINE_KEYS = {"id", "action", "result", "reason", "at"}


class Crash(BaseException):
    """A process kill: escapes tick's `except Exception` like a real restart would."""


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ctlidemp-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.folder = self.root / "talk" / "state" / "conveyor_requests"
        self.folder.mkdir(parents=True)
        self.base = self.root / "build" / "conveyor"
        self.base.mkdir(parents=True)
        self.ledger = self.base / "ctl_seen.jsonl"
        self.pause = self.base / "PAUSE"
        self.k = 0

    def req(self, action, *, slice=None, n=None, raw=None):
        self.k += 1
        name = f"{self.k:032x}"
        rec = {"v": 1, "id": name, "action": action, "slice": slice, "n": n, "origin": "local",
               "device": None, "created": NOW - 10, "expires": NOW + 590, "expect": "2027-01-15T08:00:00Z"}
        p = self.folder / f"{name}.json"
        p.write_bytes(raw if raw is not None else json.dumps(rec).encode("utf-8"))
        t = (NOW - 1000 + self.k) * 10**9
        os.utime(p, ns=(t, t))
        return name

    def tick(self):
        return ctl.tick(self.root, NOW, lambda: dict(OPEN), queued=lambda sid: True)

    def backlog(self, *ids):
        (self.base / "backlog.json").write_bytes(json.dumps({"slices": [{"id": i} for i in ids]}).encode("utf-8"))

    def order(self):
        return [s["id"] for s in json.loads((self.base / "backlog.json").read_bytes())["slices"]]

    def lines(self):
        return [json.loads(x) for x in self.ledger.read_bytes().splitlines()]

    def board_says(self, rid, want):
        self.assertEqual(ctl.receipts(self.root)[-1]["id"], rid)
        board = conveyor_board._ctl_receipts(self.root)
        got = conv_receipts.read(json.dumps({"control_receipts": board}).encode("utf-8")).lookup(rid, NOW, NOW - 10)
        self.assertEqual(got, want)


class IdempotentTests(Base):
    def test_second_apply_map(self):
        # acceptance 0: every action but the relative prio moves is a no-op when applied twice
        stops = []
        cases = (("pause", {}), ("resume", {}), ("set_lanes", {"n": 2}), ("hold_slice", {"slice": "A"}),
                 ("release_slice", {"slice": "A"}), ("stop_slice", {"slice": "B"}),
                 ("prio_up", {"slice": "C"}), ("prio_down", {"slice": "A"}))
        for action, kw in cases:
            with self.subTest(action=action):
                self.pause.unlink(missing_ok=True)
                if action == "resume":
                    self.pause.write_text("pencere: x")
                if action == "release_slice":
                    (self.base / "backlog.json").write_bytes(b'{"slices":[{"id":"A","held":true},{"id":"B"},{"id":"C"}]}')
                else:
                    self.backlog("A", "B", "C")
                (self.base / "pace.json").write_bytes(b'{"max_lanes":4}')
                r = SimpleNamespace(id="f" * 32, action=action, slice=kw.get("slice"), n=kw.get("n"))
                states = []
                for _ in range(2):
                    why = ctl._apply(r, self.root, lambda: dict(OPEN), lambda sid: True, stops.append)
                    self.assertIsNone(why)
                    states.append({p.name: p.read_bytes() for p in self.base.iterdir()})
                if action.startswith("prio_"):
                    self.assertNotEqual(states[0], states[1])  # moves again: needs the write-ahead receipt
                else:
                    self.assertEqual(states[0], states[1])
        self.assertEqual(stops, ["B", "B"])  # stop_slice re-asks stop(); its own state decides (not_running)

    def test_applying_line_lands_before_the_change(self):
        rid = self.req("pause")
        real, at_apply = ctl._apply, []

        def spy(*a, **kw):
            at_apply.append((self.lines()[-1], self.pause.exists()))
            return real(*a, **kw)
        with mock.patch.object(ctl, "_apply", spy):
            out = self.tick()
        self.assertEqual(at_apply, [({"id": rid, "action": "pause", "result": "applying", "reason": None,
                                      "at": "2027-01-15T08:00:00Z"}, False)])
        self.assertEqual([r["result"] for r in out], ["applied"])
        self.assertEqual([r["result"] for r in self.lines()], ["applying", "applied"])
        self.assertTrue(all(r["result"] != "applying" for r in ctl.receipts(self.root)))
        self.assertTrue(all(r["result"] != "applying" for r in conveyor_board._ctl_receipts(self.root)))
        self.board_says(rid, conv_receipts.Applied())

    def test_crash_between_apply_and_receipt_prio_up_not_repeated(self):
        # negative 4: the swap landed, the receipt did not; the restart must not swap again
        self.backlog("A", "B", "C")
        rid = self.req("prio_up", slice="C")
        real = ctl._rewrite

        def write_then_die(*a):
            real(*a)
            raise Crash()
        with mock.patch.object(ctl, "_rewrite", write_then_die), self.assertRaises(Crash):
            self.tick()
        self.assertEqual(self.order(), ["A", "C", "B"])
        self.assertEqual(self.lines()[-1]["result"], "applying")
        out = self.tick()
        self.assertEqual([(r["id"], r["action"], r["result"], r["reason"]) for r in out],
                         [(rid, "prio_up", "refused", ctl.INTERRUPTED)])
        self.assertEqual(self.order(), ["A", "C", "B"])  # one swap, not two
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.order(), ["A", "C", "B"])
        self.assertLessEqual(len(ctl.INTERRUPTED), conv_receipts.MAX_REASON)
        self.board_says(rid, conv_receipts.Refused(ctl.INTERRUPTED))
        self.assertEqual(set(ctl.receipts(self.root)[-1]), set(conv_receipts.KEYS))  # acceptance 4

    def test_crash_before_apply_is_never_applied_later(self):
        self.backlog("A", "B", "C")
        rid = self.req("prio_down", slice="A")
        with mock.patch.object(ctl, "_apply", side_effect=Crash()), self.assertRaises(Crash):
            self.tick()
        self.assertEqual([r["result"] for r in self.tick()], ["refused"])
        self.assertEqual(self.order(), ["A", "B", "C"])  # fail-closed: refused, never applied
        self.assertEqual(self.tick(), [])
        self.board_says(rid, conv_receipts.Refused("interrupted"))

    def test_predator_restart_mid_round_window_prio_not_repeated(self):
        # GERÇEK KURULUM: Predator conveyor restarted mid-round while a window prio request is pending
        self.backlog("A", "B", "C")
        a = self.req("prio_up", slice="C")
        b = self.req("prio_down", slice="A")
        real, calls = ctl._rewrite, []

        def die_on_first(*args):
            real(*args)
            calls.append(1)
            if len(calls) == 1:
                raise Crash()
        with mock.patch.object(ctl, "_rewrite", die_on_first), self.assertRaises(Crash):
            self.tick()
        self.assertEqual(self.order(), ["A", "C", "B"])
        out = self.tick()  # the restarted conveyor's first round
        self.assertEqual([(r["id"], r["result"], r["reason"]) for r in out],
                         [(a, "refused", ctl.INTERRUPTED), (b, "applied", None)])
        self.assertEqual(self.order(), ["C", "A", "B"])
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.order(), ["C", "A", "B"])
        self.assertEqual(sorted(r["id"] for r in ctl.receipts(self.root)), sorted([a, b]))

    def test_ledger_line_contract(self):
        # GİRDİ SÖZLEŞMESİ: every line is {"id","action","result","reason","at"}; "applying" is the only addition
        self.backlog("A", "B", "C")
        self.req("pause")
        self.req("prio_up", slice="C")
        self.req("hold_slice", slice="Z")
        with mock.patch.object(ctl, "_apply", side_effect=Crash()), self.assertRaises(Crash):
            self.tick()
        self.tick()
        self.req("resume")
        self.tick()
        rows = self.lines()
        self.assertTrue(rows)
        for r in rows:
            self.assertEqual(set(r), LINE_KEYS)
            self.assertIn(r["result"], ("applying", "applied", "refused"))
            self.assertIn(r["action"], conv_request.ACTIONS)
            self.assertEqual(r["at"], "2027-01-15T08:00:00Z")

    def test_request_file_contract(self):
        # GİRDİ SÖZLEŞMESİ: files parse refuses get one refused receipt, no applying line, never again
        def check(text):
            self.ledger.unlink(missing_ok=True)
            for p in self.folder.iterdir():
                p.unlink()
            rid = self.req("pause", raw=text.encode("utf-8", "surrogatepass"))
            out = self.tick()
            self.assertEqual([(r["id"], r["result"]) for r in out], [(rid, "refused")])
            self.assertNotIn("applying", [r["result"] for r in self.lines()])
            self.assertEqual(self.tick(), [])
            self.assertFalse(self.pause.exists())
        adversarial.each(self, adversarial.HOSTILE_JSON + (adversarial.deep_json(),), check)


class LedgerTests(Base):
    def test_torn_last_line_is_counted_not_new(self):
        # acceptance 3: a kill mid-append leaves a torn tail; its id is seen, and the next record is not glued on
        rid = self.req("pause")
        torn = ('{"id":"%s","action":"pause","result":"apply' % rid).encode("ascii")
        self.ledger.write_bytes(b'{"id":"' + b"e" * 32 + b'","action":"pause","result":"applied","reason":null,'
                                b'"at":"x"}\n' + torn)
        recs, ids, bad, clean = ctl._scan(self.ledger)
        self.assertEqual((len(recs), ids, bad, clean), (1, {rid: "pause"}, 1, False))
        out = self.tick()
        self.assertEqual([(r["id"], r["result"], r["reason"]) for r in out], [(rid, "refused", ctl.INTERRUPTED)])
        self.assertFalse(self.pause.exists())
        raw = self.ledger.read_bytes()
        self.assertTrue(raw.startswith(b'{"id":"' + b"e" * 32) and torn + b"\n" in raw)
        recs, _ids, bad, clean = ctl._scan(self.ledger)
        self.assertEqual((len(recs), bad, clean), (2, 1, True))
        self.assertEqual(self.tick(), [])

    def test_hostile_ledger_lines_apply_once(self):
        def check(line):
            self.ledger.write_bytes(line + b"\n")
            self.pause.unlink(missing_ok=True)
            for p in self.folder.iterdir():
                p.unlink()
            self.req("pause")
            self.assertEqual(ctl._scan(self.ledger)[2], 1)
            self.assertEqual([r["result"] for r in self.tick()], ["applied"])
            self.assertEqual(self.tick(), [])
        hostile = [t.encode("utf-8") for t in adversarial.HOSTILE_JSON + (adversarial.deep_json(),)]
        hostile += [b"\xff\xfe\x00bad", b'{"id": ["x"]}', b'{"id": 7}', b"[1, 2]"]
        adversarial.each(self, hostile, check)

    def test_unreadable_ledger_applies_nothing(self):
        self.req("pause")
        self.ledger.mkdir()  # cannot be opened as a file
        self.assertEqual(self.tick(), [])
        self.assertFalse(self.pause.exists())
        self.ledger.rmdir()
        self.ledger.write_bytes(b"x" * 64 + b"\n")
        with mock.patch.object(ctl, "MAX_LEDGER_BYTES", 32):
            self.assertIsNone(ctl._scan(self.ledger))
            self.assertEqual(self.tick(), [])
        self.assertFalse(self.pause.exists())
        self.assertEqual(self.ledger.read_bytes(), b"x" * 64 + b"\n")
        with mock.patch.object(ctl.os, "open", side_effect=PermissionError("locked")):
            self.assertIsNone(ctl._scan(self.ledger))

    def test_trim_keeps_live_ids(self):
        # acceptance 2: every live request id survives the trim; gone ids trim to MAX_SEEN
        with mock.patch.object(ctl, "MAX_SEEN", 3):
            for _ in range(10):
                self.req("pause")
            self.tick()
            for p in self.folder.iterdir():
                p.unlink()
            live = [self.req("pause") for _ in range(conv_request.MAX_PENDING)]
            self.assertEqual(len(self.tick()), conv_request.MAX_PENDING)
            ids = [r["id"] for r in self.lines()]
            self.assertEqual(len(ids), conv_request.MAX_PENDING + 3)
            self.assertLessEqual(set(live), set(ids))
            self.assertEqual(self.tick(), [])

    def test_trim_bound_with_overfull_folder(self):
        with mock.patch.object(ctl, "MAX_SEEN", 3):
            for _ in range(conv_request.MAX_PENDING + 8):
                self.req("hold_slice", slice="nope")
            for _ in range(3):
                self.tick()
                self.assertLessEqual(len(self.lines()), 3 + conv_request.MAX_PENDING)


class TornActionTests(Base):
    """CTLIDEMP1-ESKI F1: an id seen only in a torn ledger line still reaches the window with its action."""

    def fresh(self, action="pause", **kw):
        self.ledger.unlink(missing_ok=True)
        self.pause.unlink(missing_ok=True)
        for p in self.folder.iterdir():
            p.unlink()
        return self.req(action, **kw)

    def interrupted(self, rid, action, also=()):
        out = self.tick()
        self.assertEqual([(r["id"], r["action"], r["result"], r["reason"]) for r in out],
                         [(rid, action, "refused", ctl.INTERRUPTED)] + [(o, None, "refused", ctl.INTERRUPTED)
                                                                        for o in also])
        self.assertFalse(self.pause.exists())  # never applied
        self.assertEqual(self.tick(), [])

    def test_torn_applying_line_reaches_the_window(self):
        rid = self.req("pause")
        self.ledger.write_bytes(b'{"id":"%s","action":"pause","result":"apply' % rid.encode())
        self.interrupted(rid, "pause")
        self.board_says(rid, conv_receipts.Refused(ctl.INTERRUPTED))

    def test_torn_before_action_takes_it_from_the_request_file(self):
        rid = self.req("pause")
        self.ledger.write_bytes(b'{"id":"%s","act' % rid.encode())
        self.interrupted(rid, "pause")
        self.board_says(rid, conv_receipts.Refused(ctl.INTERRUPTED))

    def test_torn_line_action_survives_a_pruned_file(self):
        rid = self.req("pause")
        (self.folder / f"{rid}.json").unlink()
        self.req("hold_slice", slice="Z")  # a live file in the same round
        self.ledger.write_bytes(b'{"id":"%s","action":"pause","res' % rid.encode())
        out = self.tick()
        self.assertEqual((out[0]["id"], out[0]["action"], out[0]["reason"]), (rid, "pause", ctl.INTERRUPTED))
        self.assertIn(rid, [r["id"] for r in ctl.receipts(self.root)])
        self.assertFalse(self.pause.exists())  # POLISHC7 F3: never applied
        self.assertEqual(self.tick(), [])  # and no second receipt
        self.assertEqual(self.ledger.read_bytes().count(rid.encode()), 2)  # the torn line + one receipt

    def test_torn_line_is_receipted_with_an_empty_folder(self):
        # POLISHC7 F1: recovery runs with no request file at all: one receipt next tick, none after
        rid = "a" * 32

        def check(line):
            self.fresh()
            for p in self.folder.iterdir():
                p.unlink()
            self.ledger.write_bytes(line)
            out = self.tick()
            self.assertEqual([(r["id"], r["result"], r["reason"]) for r in out], [(rid, "refused", ctl.INTERRUPTED)])
            self.assertFalse(self.pause.exists())
            self.assertEqual(self.tick(), [])
            self.assertEqual(self.ledger.read_bytes().count(rid.encode()), 2)  # the old line + one receipt
        adversarial.each(self, [b'{"id":"%s","action":"pause","res' % rid.encode(), b'{"id":"%s","act' % rid.encode(),
                                json.dumps({"id": rid, "action": "pause", "result": "applying"}).encode() + b"\n"],
                         check)

    def test_empty_folder_recovery_keeps_the_round_cap(self):
        ids = [f"{i:032x}" for i in range(1, ctl.MAX_PER_ROUND + 4)]
        self.ledger.write_bytes(b"".join(json.dumps({"id": i, "action": "pause", "result": "applying"}).encode()
                                         + b"\n" for i in ids))
        self.assertEqual(len(self.tick()), ctl.MAX_PER_ROUND)
        self.assertEqual(len(self.tick()), 3)
        self.assertEqual(self.tick(), [])
        self.assertFalse(self.pause.exists())

    def padded(self, size, **over):
        """A request file of exactly `size` bytes whose first MAX_BYTES + 1 bytes are a valid request."""
        rid = self.fresh()
        p = self.folder / f"{rid}.json"
        rec = dict(json.loads(p.read_bytes()), **over)
        body = json.dumps(rec).encode("utf-8")
        body += b" " * (min(size, conv_request.MAX_BYTES + 1) - len(body))
        p.write_bytes(body + b"x" * (size - len(body)))  # tail past the read cap: never valid JSON
        return rid

    def test_oversize_file_is_refused_whole(self):
        # POLISHC7 F2: the first 513 bytes parse, the file does not: no action is taken from them
        def check(size):
            rid = self.padded(size)
            out = self.tick()
            self.assertEqual([(r["id"], r["action"], r["reason"]) for r in out], [(rid, None, "too_large")])
            self.assertFalse(self.pause.exists())
            self.assertNotIn(rid, [r["id"] for r in ctl.receipts(self.root)])
            self.assertEqual(self.tick(), [])
        adversarial.each(self, [conv_request.MAX_BYTES + 1, conv_request.MAX_BYTES + 2, 4096], check)

    def test_oversize_file_gives_a_torn_id_no_action(self):
        rid = self.padded(conv_request.MAX_BYTES + 40)
        self.ledger.write_bytes(b'{"id":"%s","act' % rid.encode())
        self.interrupted(rid, None)
        self.assertNotIn(rid, [r["id"] for r in ctl.receipts(self.root)])

    def test_refused_file_at_the_cap_keeps_its_action(self):
        rid = self.padded(conv_request.MAX_BYTES, expires=NOW - 1)  # exactly MAX_BYTES: not oversize
        out = self.tick()
        self.assertEqual([(r["id"], r["action"], r["result"]) for r in out], [(rid, "pause", "refused")])
        self.assertNotEqual(out[0]["reason"], "too_large")
        self.assertFalse(self.pause.exists())

    def test_unknown_action_and_file_gone_stays_off_the_window(self):
        # today's behaviour kept: no enum action anywhere -> ledger receipt with action None, no window receipt
        rid = self.req("pause")
        (self.folder / f"{rid}.json").unlink()
        self.req("hold_slice", slice="Z")
        self.ledger.write_bytes(b'{"id":"%s","act' % rid.encode())
        out = self.tick()
        self.assertEqual((out[0]["id"], out[0]["action"], out[0]["reason"]), (rid, None, ctl.INTERRUPTED))
        self.assertNotIn(rid, [r["id"] for r in ctl.receipts(self.root)])
        self.assertFalse(self.pause.exists())
        self.assertEqual(self.tick(), [])  # POLISHC7 F3: no second receipt

    def test_untrusted_torn_action_falls_back_to_the_file(self):
        other = b"f" * 32
        variants = [b'{"id":"%s","action":"evil","res',  # not in the enum
                    b'{"id":"%s","action":"PAUSE","res',  # case
                    b'{"id":"%s","action":"pause_x","res',  # enum prefix
                    b'{"id":"%s","action":"pause","id":"' + other + b'","r',  # two ids: whose action?
                    b'{"id":"%s","action":"pause","action":"stop_slice","r',  # two actions
                    b'{"id":"%s","action":"pause","r\n{"id":"%s","action":"resume","r']  # torn lines disagree

        def check(line):
            rid = self.fresh("prio_up", slice="Z").encode()
            self.ledger.write_bytes(line % ((rid,) * line.count(b"%s")))
            self.interrupted(rid.decode(), "prio_up", [other.decode()] if other in line else [])
        adversarial.each(self, variants, check)

    def test_untrusted_request_file_gives_no_action(self):
        def check(raw):
            rid = self.fresh(raw=raw)
            self.ledger.write_bytes(b'{"id":"%s","act' % rid.encode())
            self.interrupted(rid, None)
            self.assertNotIn(rid, [r["id"] for r in ctl.receipts(self.root)])
        adversarial.each(self, [b'{"action":"evil"}', b'{"action":["pause"]}', b"[1]", b"\xff\xfe",
                                b'{"action":"pause"' + b" " * conv_request.MAX_BYTES + b"}"], check)

    def test_odd_ledger_id_never_reaches_the_filesystem(self):
        # F2 review: an "applying" id that is no request id (path, drive, UNC, NUL) is never opened
        (self.folder.parent / "outside.json").write_bytes(b'{"action":"pause"}')

        def check(odd):
            self.fresh("hold_slice", slice="Z")  # a live file keeps the round running
            self.ledger.write_bytes(json.dumps({"id": odd, "action": None, "result": "applying"}).encode() + b"\n")
            with mock.patch.object(ctl, "_read", wraps=ctl._read) as read:
                out = self.tick()
            self.assertIn((odd, None, ctl.INTERRUPTED), [(r["id"], r["action"], r["reason"]) for r in out])
            self.assertNotIn(odd + ".json", [c.args[1] for c in read.call_args_list])
            self.assertFalse(self.pause.exists())
            self.assertEqual(self.tick(), [])
        adversarial.each(self, ["../outside", "..\\outside", "C:\\Windows\\win", "\\\\evil\\share\\x",
                                "a\x00b", "A" * 32], check)

    def test_linked_request_file_is_not_read(self):
        rid = self.req("pause")
        self.ledger.write_bytes(b'{"id":"%s","act' % rid.encode())
        with mock.patch.object(conv_request, "_linked", side_effect=lambda st: stat.S_ISREG(st.st_mode)):
            self.interrupted(rid, None)


class BoundaryTests(Base):
    def test_no_network_and_temp_root_only(self):
        # negatives 2-3: no socket; every path touched is under the temp root (never data/ or the real talk/)
        self.backlog("A", "B", "C")
        (self.base / "pace.json").write_bytes(b'{"max_lanes":4}')
        for action, kw in (("pause", {}), ("set_lanes", {"n": 2}), ("prio_up", {"slice": "C"}), ("resume", {})):
            self.req(action, **kw)
        touched = []

        def rec(real):
            def inner(p, *a, **kw):
                if not isinstance(p, int):
                    touched.append(Path(os.fsdecode(p)))
                return real(p, *a, **kw)
            return inner

        def no_net(*a, **kw):
            raise AssertionError("network")
        with mock.patch.object(socket, "socket", no_net), mock.patch.object(socket, "create_connection", no_net), \
                mock.patch.object(builtins, "open", rec(builtins.open)), mock.patch.object(io, "open", rec(io.open)), \
                mock.patch.object(os, "open", rec(os.open)), mock.patch.object(os, "scandir", rec(os.scandir)), \
                mock.patch.object(os, "lstat", rec(os.lstat)):
            out = self.tick()
        self.assertEqual([r["result"] for r in out], ["applied"] * 4)
        self.assertTrue(touched)
        root = self.root.resolve()
        for p in touched:
            self.assertTrue(p.resolve().is_relative_to(root), p)
            self.assertNotIn("jarvis.db", p.name)
        self.assertFalse(any(p.resolve().is_relative_to((ROOT / "talk").resolve()) for p in touched))


if __name__ == "__main__":
    unittest.main()
