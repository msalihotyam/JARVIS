"""N6TAKEREC1: only a complete record signed by Salih, bound to a READY gate output, cedes a group.

Every negative starts from a fully valid folder and changes one thing, so the exact reason names
the one guard that refused it. Temp folders only.
"""

from __future__ import annotations

import _winapi
import contextlib
import enum
import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import n6_gate, n6_takeover
from jarvis.n6_takeover import GROUPS, is_taken_over
from scripts import n6_group_gate
from tests import adversarial

FIRST, SECOND, LAST = GROUPS[0], GROUPS[1], GROUPS[-1]


def gate_output(i: int) -> bytes:
    """The real gate's output at the moment group i is READY and only the earlier ones are ceded."""
    ready = GROUPS[:i + 1]
    shadow = [{"group": g, "event_id": f"{g}-{n}", "n6_decision": "go", "conveyor_decision": "go",
               "safe": True, "origin": "live"} for g in ready for n in range(n6_group_gate.MIN_EVENTS)]
    result = n6_group_gate.check(shadow, {g: {"slices": n6_group_gate.E8_WINDOW, "worse": [],
                                              "false_pass": [], "security": 0} for g in ready},
                                 [{"group": g, "passed": True} for g in ready], GROUPS[:i])
    return n6_group_gate.render(result).encode()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder, self.gates = self.root / "takeover", self.root / "gates"
        self.folder.mkdir()
        self.gates.mkdir()
        for i, g in enumerate(GROUPS):
            self.gate(g, gate_output(i))

    def record(self, group, /, **changes):
        rec = {"group": group, "gate_sha256": hashlib.sha256(self.gate_path(group).read_bytes()).hexdigest(),
               "approved_by": "Salih", "ts": "2026-12-27T09:00:00Z", "revoked": False, **changes}
        self.record_path(group).write_text(json.dumps(rec), encoding="utf-8")

    def gate(self, group, raw, **changes):
        """Store a gate output and a record that signs exactly these bytes."""
        self.gate_path(group).write_bytes(raw)
        self.record(group, **changes)

    def record_path(self, group):
        return self.folder / f"{group}.json"

    def gate_path(self, group):
        return self.gates / f"{group}.txt"

    def ask(self, group=FIRST):
        return is_taken_over(group, self.folder, self.gate_path(group))

    def assert_off(self, reason, group=FIRST):
        got = self.ask(group)
        self.assertEqual((got.on, got.reason), (False, reason))
        self.assertFalse(got)


class RecordTest(Base):
    def test_neg_missing_record_off(self):
        self.record_path(FIRST).unlink()
        self.assert_off("record_missing")

    def test_neg_unsigned_record_off(self):
        rec = json.loads(self.record_path(FIRST).read_bytes())
        del rec["approved_by"]
        self.record_path(FIRST).write_text(json.dumps(rec), encoding="utf-8")
        self.assert_off("record_keys")
        for blank in ("", None):
            with self.subTest(blank=blank):
                self.record(FIRST, approved_by=blank)
                self.assert_off("record_signer")

    def test_neg_wrong_signer_off(self):
        for name in ("orchestrator (ESKI)", "orchestrator", "salih", "Salih ", "Salih 13 Ara", True, ["Salih"]):
            with self.subTest(name=name):
                self.record(FIRST, approved_by=name)
                self.assert_off("record_signer")

    def test_neg_unknown_key_off(self):
        self.record(FIRST, note="x")
        self.assert_off("record_keys")

    def test_neg_group_name_mismatch_off(self):
        self.record(FIRST, group=SECOND)
        self.assert_off("record_group_mismatch")

    def test_neg_bad_ts_off(self):
        for ts in ("", "2026-12-27", "2026-12-27T09:00:00", "2026-12-27T09:00:00+03:00", 1, None):
            with self.subTest(ts=ts):
                self.record(FIRST, ts=ts)
                self.assert_off("record_ts")

    def test_neg_revoked_goes_back_to_conveyor(self):
        self.assertTrue(self.ask())
        self.record(FIRST, revoked=True)
        self.assert_off("revoked")

    def test_neg_revoked_not_a_bool_off(self):
        for value in (0, 1, None, "false", ""):
            with self.subTest(value=value):
                self.record(FIRST, revoked=value)
                self.assert_off("record_revoked_type")

    def test_neg_hostile_record_bytes_off(self):
        good = self.record_path(FIRST).read_bytes()
        rows = [(b"\xef\xbb\xbf" + good, "record_bom"), (good + b" " * n6_gate.CAP, "record_oversize"),
                (b"\xff" + good, "record_not_utf8"), (b"", "record_empty"),
                (good[:-1] + b', "revoked": false}', "record_duplicate_key")]
        for raw, reason in rows:
            with self.subTest(reason=reason):
                self.record_path(FIRST).write_bytes(raw)
                self.assert_off(reason)

        def check(text):
            self.record_path(FIRST).write_text(text, encoding="utf-8")
            self.assertFalse(self.ask())
        adversarial.each(self, adversarial.HOSTILE_JSON, check)

    def test_valid_record_on(self):
        for g in GROUPS:
            with self.subTest(group=g):
                got = self.ask(g)
                self.assertEqual((got.on, got.reason), (True, "signed"))
                self.assertTrue(got)


class GateFileTest(Base):
    def test_neg_gate_hash_mismatch_off(self):
        self.gate_path(FIRST).write_bytes(gate_output(1))  # another genuine output that says READY
        self.assert_off("gate_hash_mismatch")
        good = hashlib.sha256(gate_output(1)).hexdigest()
        for value in ("", None, good.upper(), good[:-1]):
            with self.subTest(value=value):
                self.record(FIRST, gate_sha256=value)
                self.assert_off("gate_hash_mismatch")

    def test_neg_not_ready_gate_off(self):
        self.gate(SECOND, gate_output(0))  # the signature matches, but this output says NOT_READY
        self.assert_off("gate_not_ready", SECOND)

    def test_neg_gate_missing_off(self):
        self.gate_path(FIRST).unlink()
        self.assert_off("gate_missing")

    def test_neg_gate_oversize_off(self):
        self.gate(FIRST, gate_output(0) + b" " * n6_takeover.GATE_CAP)
        self.assert_off("gate_oversize")

    def test_neg_gate_not_utf8_off(self):
        self.gate(FIRST, gate_output(0) + b"\xff")
        self.assert_off("gate_not_utf8")
        self.gate(FIRST, gate_output(0).decode().encode("utf-16"))  # PowerShell 5.1 `>`
        self.assert_off("gate_not_utf8")

    def test_neg_gate_malformed_off(self):
        good = gate_output(0)
        ready = f"{FIRST}: READY\n".encode()
        self.assertTrue(good.startswith(ready))
        rows = {"empty": b"", "refused": b"REFUSED: ledger\n", "twice": good + good, "only_one": ready,
                "ready_with_reason": good.replace(ready, ready + b"  REASON: few_events\n"),
                "not_ready_without_reason": good.replace(ready, f"{FIRST}: NOT_READY\n".encode()),
                "repeated_group": ready + good, "leading_text": b"x\n" + good, "bom": b"\xef\xbb\xbf" + good,
                "no_last_newline": good[:-1],
                "empty_reason": good.replace(b"  REASON: no E8 reading\n", b"  REASON: \n", 1),
                "bare_cr_in_reason": good.replace(b"no E8 reading", b"no E8\rreading", 1)}
        for name, raw in rows.items():
            with self.subTest(name=name):
                self.assertNotEqual(raw, good)
                self.gate(FIRST, raw)
                self.assert_off("gate_malformed")

    def test_neg_gate_unreadable_off(self):
        real = n6_gate._lstat

        def denied(path):
            if Path(path) == self.gate_path(FIRST):
                raise PermissionError(13, "denied")
            return real(path)
        with mock.patch.object(n6_gate, "_lstat", denied):
            self.assert_off("gate_unreadable")
        self.gate_path(FIRST).unlink()
        self.gate_path(FIRST).mkdir()
        self.assert_off("gate_unreadable")

    def test_crlf_gate_output_on(self):
        self.gate(FIRST, gate_output(0).replace(b"\n", b"\r\n"))  # what a redirected stdout writes on Windows
        self.assertTrue(self.ask())


class OrderTest(Base):
    def test_neg_out_of_order_off(self):
        for earlier in GROUPS[:-1]:
            with self.subTest(missing=earlier):
                kept = self.record_path(earlier).read_bytes()
                self.record_path(earlier).unlink()
                self.assert_off(f"out_of_order_{earlier}_record_missing", LAST)
                self.record_path(earlier).write_bytes(kept)
        self.assertTrue(self.ask(LAST))

    def test_neg_earlier_group_invalid_off(self):
        self.record(FIRST, revoked=True)
        self.assert_off(f"out_of_order_{FIRST}_revoked", SECOND)
        self.record(FIRST, approved_by="orchestrator")
        self.assert_off(f"out_of_order_{FIRST}_record_signer", LAST)
        self.record(FIRST)
        self.gate_path(FIRST).write_bytes(gate_output(1))
        self.assert_off(f"out_of_order_{FIRST}_gate_hash_mismatch", SECOND)
        self.gate_path(FIRST).unlink()
        self.assert_off(f"out_of_order_{FIRST}_gate_missing", SECOND)

    def test_order_is_the_gates_order(self):
        self.assertEqual(GROUPS, n6_group_gate.GROUPS)


class LinkTest(Base):
    def fake_mode(self, target, mode, attributes=0):
        real = n6_gate._lstat
        fake = os.stat_result((mode | 0o644, 0, 0, 1, 0, 0, 100, 0, 0, 0), {"st_file_attributes": attributes})
        return mock.patch.object(n6_gate, "_lstat", lambda p: fake if Path(p) == target else real(p))

    def symlink(self, target):
        moved = self.root / "moved"
        target.replace(moved)
        try:
            os.symlink(moved, target)
        except OSError:  # no symlink right on this machine
            moved.replace(target)
            return self.fake_mode(target, stat.S_IFLNK)
        return contextlib.nullcontext()

    def junction(self, target):
        target.unlink()
        real = self.root / "real_dir"
        real.mkdir()
        _winapi.CreateJunction(str(real), str(target))
        return contextlib.nullcontext()

    def test_neg_linked_record_off(self):
        rows = [("symlink", self.symlink, "link"), ("junction", self.junction, "link"),
                ("link_mode_only", lambda t: self.fake_mode(t, stat.S_IFLNK), "link"),
                ("reparse", lambda t: self.fake_mode(t, stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT), "link"),
                ("char_device", lambda t: self.fake_mode(t, stat.S_IFCHR), "unreadable")]
        for tag, path in (("record", self.record_path(FIRST)), ("gate", self.gate_path(FIRST))):
            for name, make, reason in rows:
                with self.subTest(file=tag, kind=name):
                    good = path.read_bytes()
                    with make(path):
                        self.assert_off(f"{tag}_{reason}")
                    if name == "junction":
                        path.rmdir()  # removes the junction, not its target
                        (self.root / "real_dir").rmdir()
                    else:
                        path.unlink()
                    path.write_bytes(good)
                    self.assertTrue(self.ask())


class ArgumentTest(Base):
    def test_neg_unknown_group_off(self):
        for group in ("", "R99", "r17r18", f"../takeover/{FIRST}", FIRST + "\0", None, 1, [FIRST]):
            with self.subTest(group=group):
                got = is_taken_over(group, self.folder, self.gate_path(FIRST))
                self.assertEqual((got.on, got.reason), (False, "unknown_group"))

    def test_neg_str_subclass_reads_the_groups_own_record(self):
        class Formats(str):
            def __format__(self, spec):
                return "other"

        for name in (FIRST, LAST):
            for group in (enum.Enum("G", {"X": name}, type=str).X, Formats(name)):
                with self.subTest(name=name, kind=type(group).__name__):
                    self.assertEqual(group, name)
                    self.assertNotEqual(f"{group}", name)
                    decoy = self.folder / f"{group}.json"
                    decoy.write_bytes(self.record_path(name).read_bytes())
                    self.record(name, revoked=True)
                    got = is_taken_over(group, self.folder, self.gate_path(name))
                    self.assertEqual((got.on, got.reason), (False, "revoked"))
                    decoy.unlink()
                    self.record(name)
                    got = is_taken_over(group, self.folder, self.gate_path(name))
                    self.assertEqual((got.on, got.reason), (True, "signed"))

    def test_neg_gate_file_of_another_name_off(self):
        other = self.gates / "ready.txt"
        other.write_bytes(self.gate_path(FIRST).read_bytes())
        got = is_taken_over(FIRST, self.folder, other)
        self.assertEqual((got.on, got.reason), (False, "gate_file_name"))

    def test_neg_bad_paths_never_raise(self):
        for folder, gate in ((None, self.gate_path(FIRST)), (self.folder, None), (1, 1), ("a\0b", self.gate_path(FIRST))):
            with self.subTest(folder=folder, gate=gate):
                got = is_taken_over(FIRST, folder, gate)
                self.assertFalse(got.on)
                self.assertRegex(got.reason, r"^(error_(TypeError|ValueError)|record_missing|record_unreadable)$")

    def test_str_paths_on(self):
        self.assertTrue(is_taken_over(FIRST, str(self.folder), str(self.gate_path(FIRST))))

    def test_reading_changes_no_file(self):
        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        self.ask(LAST)
        self.assertEqual(snapshot(), before)


if __name__ == "__main__":
    unittest.main()
